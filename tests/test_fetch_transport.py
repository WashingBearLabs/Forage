"""The transport seam: ``fetch_url``'s rules against a fake transport."""

from __future__ import annotations

import subprocess
import sys
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from pipeline import fetch_transport
from pipeline.bounded_body import HTTPX_ENCODINGS
from pipeline.fetch_transport import (
    HTTPX,
    IMPERSONATE,
    HttpxTransport,
    PinnedRequest,
)
from pipeline.stage5_url_audit import TooManyRedirectsError, fetch_url
from tests.fakes import assert_frozen, make_response, make_stream_cm

if TYPE_CHECKING:
    from collections.abc import (
        AsyncGenerator,
        AsyncIterator,
        Awaitable,
        Callable,
        Sequence,
    )

    from pipeline.fetch_transport import HopOpener, HopResponse


class FakeHopResponse:
    def __init__(
        self,
        status_code: int = 200,
        headers: dict[str, str] | None = None,
        body: bytes = b"ok",
    ) -> None:
        self.status_code = status_code
        self._headers = {k.lower(): v for k, v in (headers or {}).items()}
        self._body = body

    def header(self, name: str) -> str | None:
        return self._headers.get(name.lower())

    def header_values(self, name: str) -> list[str]:
        value = self.header(name)
        return [] if value is None else [value]

    async def aiter_raw(self) -> AsyncIterator[bytes]:
        yield self._body


class FakeTransport:
    """Serves queued responses and records every open and hop."""

    accepted_encodings = HTTPX_ENCODINGS

    def __init__(self, responses: list[FakeHopResponse]) -> None:
        self._responses = list(responses)
        self.opens: list[tuple[float, tuple[str, ...]]] = []
        self.requests: list[PinnedRequest] = []
        self.events: list[str] = []

    @asynccontextmanager
    async def open(
        self, *, timeout: float, user_agents: Sequence[str]
    ) -> AsyncGenerator[HopOpener]:
        self.opens.append((timeout, tuple(user_agents)))
        yield self

    @asynccontextmanager
    async def hop(self, request: PinnedRequest) -> AsyncGenerator[HopResponse]:
        self.events.append(f"hop:{request.ip}")
        self.requests.append(request)
        yield self._responses.pop(0)


def _validator(
    ips: dict[str, str], events: list[str] | None = None
) -> Callable[..., Awaitable[tuple[str, str]]]:
    async def validate(url: str, _blocked: list[str] | None = None) -> tuple[str, str]:
        host = url.split("//", 1)[1].split("/", 1)[0].split(":")[0]
        if events is not None:
            events.append(f"validate:{host}")
        return ips[host], host

    return validate


@pytest.mark.asyncio
async def test_three_hop_chain_one_pinned_hop_each() -> None:
    transport = FakeTransport(
        [
            FakeHopResponse(301, {"Location": "https://b.example/two?x=1#frag"}),
            FakeHopResponse(302, {"Location": "http://c.example:8080/three"}),
            FakeHopResponse(200, {"Content-Type": "text/plain"}, b"final"),
        ]
    )
    ips = {
        "a.example": "93.184.216.1",
        "b.example": "2606:4700::1",
        "c.example": "93.184.216.3",
    }
    validate = _validator(ips, transport.events)
    with patch("pipeline.stage5_url_audit.validate_url", validate):
        result = await fetch_url(
            "https://a.example/one",
            transport=transport,
            timeout=7.5,
            user_agents=["UA/1"],
        )

    assert len(transport.opens) == 1
    assert transport.opens[0] == (7.5, ("UA/1",))
    assert transport.events == [
        "validate:a.example",
        "hop:93.184.216.1",
        "validate:b.example",
        "hop:2606:4700::1",
        "validate:c.example",
        "hop:93.184.216.3",
    ]
    assert transport.requests == [
        PinnedRequest("https", "a.example", "93.184.216.1", 443, "/one"),
        PinnedRequest("https", "b.example", "2606:4700::1", 443, "/two?x=1"),
        PinnedRequest("http", "c.example", "93.184.216.3", 8080, "/three"),
    ]
    assert transport.requests[1].url() == "https://[2606:4700::1]:443/two?x=1"
    assert result.response_body == b"final"
    assert result.redirect_chain == [
        "https://a.example/one",
        "https://b.example/two?x=1#frag",
    ]
    assert result.content_type == "text/plain"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "redirects"),
    [
        (300, False),
        (304, False),
        (301, True),
        (302, True),
        (303, True),
        (307, True),
        (308, True),
    ],
)
async def test_redirect_status_parity(status: int, redirects: bool) -> None:
    transport = FakeTransport(
        [
            FakeHopResponse(status, {"Location": "https://b.example/next"}),
            FakeHopResponse(200, body=b"next"),
        ]
    )
    validate = _validator({"a.example": "93.184.216.1", "b.example": "93.184.216.2"})
    with patch("pipeline.stage5_url_audit.validate_url", validate):
        result = await fetch_url("https://a.example/", transport=transport)

    if redirects:
        assert len(transport.requests) == 2
        assert result.final_url == "https://b.example/next"
    else:
        assert len(transport.requests) == 1
        assert result.final_url == "https://a.example/"
        assert result.status_code == status
        assert result.redirect_chain == []


@pytest.mark.asyncio
async def test_empty_location_is_final() -> None:
    transport = FakeTransport([FakeHopResponse(302, {"Location": ""})])
    validate = _validator({"a.example": "93.184.216.1"})
    with patch("pipeline.stage5_url_audit.validate_url", validate):
        result = await fetch_url("https://a.example/", transport=transport)
    assert result.status_code == 302
    assert len(transport.requests) == 1


@pytest.mark.asyncio
async def test_over_limit_location_reaches_neither_validator_nor_transport() -> None:
    transport = FakeTransport(
        [
            FakeHopResponse(302, {"Location": "https://b.example/"}),
            FakeHopResponse(302, {"Location": "https://c.example/"}),
        ]
    )
    events = transport.events
    validate = _validator(
        {"a.example": "93.184.216.1", "b.example": "93.184.216.2"}, events
    )
    with (
        patch("pipeline.stage5_url_audit.validate_url", validate),
        pytest.raises(TooManyRedirectsError),
    ):
        await fetch_url("https://a.example/", transport=transport, max_redirects=1)

    assert len(transport.requests) == 2
    assert "validate:c.example" not in events


@pytest.mark.asyncio
async def test_default_transport_is_httpx() -> None:
    cm = make_stream_cm(make_response(200, b"hi", url="https://93.184.216.1/"))
    validate = _validator({"a.example": "93.184.216.1"})
    with (
        patch("pipeline.stage5_url_audit.validate_url", validate),
        patch("httpx.AsyncClient.stream", return_value=cm) as stream,
    ):
        result = await fetch_url("https://a.example/p?q=1")
    assert result.response_body == b"hi"
    assert stream.call_args.args == ("GET", "https://93.184.216.1:443/p?q=1")
    assert stream.call_args.kwargs["headers"]["Host"] == "a.example"
    assert stream.call_args.kwargs["headers"]["Accept-Encoding"] == "gzip, deflate"
    assert stream.call_args.kwargs["extensions"] == {"sni_hostname": "a.example"}


def test_pinned_request_is_frozen() -> None:
    assert_frozen(PinnedRequest("https", "a.example", "1.2.3.4", 443, "/"), "ip", "x")


def test_name_constants() -> None:
    assert (HTTPX, IMPERSONATE) == ("httpx", "impersonate")
    assert isinstance(HttpxTransport(), object)
    assert hasattr(fetch_transport, "FetchTransport")


def test_module_imports_without_curl_cffi() -> None:
    code = (
        "import sys; sys.modules['curl_cffi'] = None; "
        "import pipeline.fetch_transport as m; print(m.HTTPX)"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert out.stdout.strip() == "httpx"


# --- curl_cffi pin, version floor and the hermetic session guard (US-002) ---


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("0.17.0", ((0, 17, 0), False)),
        ("0.17.1", ((0, 17, 1), False)),
        ("0.9.10", ((0, 9, 10), False)),
        ("1", ((1,), False)),
        ("0.17.0+local", ((0, 17, 0), False)),
        ("0.17.0.post1", ((0, 17, 0), False)),
        ("0.18.0b1", ((0, 18, 0), True)),
        ("0.17.0rc1", ((0, 17, 0), True)),
        ("0.17.0.dev0", ((0, 17, 0), True)),
    ],
)
def test_parse_version_splits_release_and_pre_release(
    text: str, expected: tuple[tuple[int, ...], bool]
) -> None:
    assert fetch_transport.parse_version(text) == expected


@pytest.mark.parametrize("text", ["", "a.b", "-1.0", "+local", "v0.17.0"])
def test_parse_version_rejects_strings_with_no_release_number(text: str) -> None:
    with pytest.raises(ValueError, match="no release number"):
        fetch_transport.parse_version(text)


def test_version_at_least_compares_numerically_not_lexically() -> None:
    floor = fetch_transport.CURL_CFFI_FLOOR
    assert fetch_transport.version_at_least("0.17.0", floor)
    assert fetch_transport.version_at_least("0.17.0.0", floor)
    assert fetch_transport.version_at_least("0.100.0", floor)
    assert fetch_transport.version_at_least("1.0", floor)
    assert not fetch_transport.version_at_least("0.16.9", floor)
    assert not fetch_transport.version_at_least("0.9.0", floor)
    assert not fetch_transport.version_at_least("0.15", floor)


@pytest.mark.parametrize(
    ("text", "passes"),
    [
        ("0.17.0rc1", False),
        ("0.17.0b1", False),
        ("0.17.0.dev0", False),
        ("0.16.99b1", False),
        ("0.18.0b1", True),
        ("0.17.1rc1", True),
        ("0.17.0+local", True),
        ("0.17.0.post1", True),
    ],
)
def test_a_pre_release_is_below_its_own_release(text: str, passes: bool) -> None:
    """One policy for boot and smoke: a pre-release of the floor fails it."""
    assert (
        fetch_transport.version_at_least(text, fetch_transport.CURL_CFFI_FLOOR)
        is passes
    )


def test_curl_cffi_floor_value() -> None:
    assert fetch_transport.CURL_CFFI_FLOOR == (0, 17, 0)


def test_installed_curl_cffi_meets_the_floor() -> None:
    from importlib.metadata import version

    installed = version("curl_cffi")
    assert fetch_transport.version_at_least(
        installed, fetch_transport.CURL_CFFI_FLOOR
    ), f"curl_cffi {installed} is below the floor"


def test_pyproject_declares_curl_cffi_at_the_floor() -> None:
    import tomllib
    from pathlib import Path

    data = tomllib.loads(
        (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text()
    )
    deps = data["project"]["dependencies"]
    floor = ".".join(str(n) for n in fetch_transport.CURL_CFFI_FLOOR)
    assert f"curl_cffi>={floor}" in deps


def test_uninjected_curl_session_raises_under_the_guard() -> None:
    from tests.conftest import CurlSessionBlockedError

    with pytest.raises(CurlSessionBlockedError, match="real curl_cffi session"):
        fetch_transport.new_curl_session(impersonate="chrome")


def test_a_test_can_inject_its_own_curl_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, object] = {}
    sentinel = object()

    def fake(**options: object) -> object:
        seen.update(options)
        return sentinel

    monkeypatch.setattr(fetch_transport, "new_curl_session", fake)
    assert fetch_transport.new_curl_session(impersonate="chrome") is sentinel
    assert seen == {"impersonate": "chrome"}


@pytest.mark.asyncio
async def test_the_real_factory_builds_a_session_without_network() -> None:
    """The unguarded factory constructs an ``AsyncSession``; no request is made."""
    from tests.conftest import REAL_NEW_CURL_SESSION

    session = REAL_NEW_CURL_SESSION(trust_env=False)
    try:
        assert type(session).__name__ == "AsyncSession"
    finally:
        await session.close()
