"""``ImpersonateTransport`` through a fake curl session, and the parity suite.

The parity suite runs one scenario table over both transports. The httpx side
patches ``httpx.AsyncClient.stream``; the impersonate side replaces
``fetch_transport.new_curl_session``. Neither touches a socket.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import threading
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import brotli
import httpx
import pytest
from curl_cffi import CurlHttpVersion, CurlOpt

from pipeline import fetch_transport
from pipeline.bounded_body import RAW_BODY_CAP_FACTOR
from pipeline.fetch_transport import (
    FetchTransport,
    FetchTransportError,
    HttpxTransport,
    ImpersonateTransport,
    PinnedRequest,
)
from pipeline.stage5_url_audit import (
    ContentTooLargeError,
    TooManyRedirectsError,
    fetch_url,
)
from tests.fakes import default_policy, make_response, make_stream_cm
from url_validator import BlockedDomainError, PrivateIPError

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator

MAX_BYTES = 1000
PUBLIC = "93.184.216.34"
PUBLIC_V6 = "2606:4700::1111"


# ---------------------------------------------------------------------------
# DNS
# ---------------------------------------------------------------------------


def _addrinfo(ip: str) -> list[tuple[Any, ...]]:
    family = 10 if ":" in ip else 2
    return [(family, 1, 6, "", (ip, 0))]


@pytest.fixture
def dns(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Hostname -> IP table behind ``validate_url``'s ``getaddrinfo``."""
    table: dict[str, str] = {}

    def fake(host: str, *_args: object, **_kw: object) -> list[tuple[Any, ...]]:
        return _addrinfo(table.get(host, PUBLIC))

    monkeypatch.setattr("url_validator.socket.getaddrinfo", fake)
    return table


# ---------------------------------------------------------------------------
# Fake curl session
# ---------------------------------------------------------------------------


class FakeCurlHeaders:
    def __init__(self, headers: dict[str, str]) -> None:
        self._h = {k.lower(): v for k, v in headers.items()}

    def get(self, key: str, default: Any = None) -> Any:
        return self._h.get(key.lower(), default)

    def get_list(self, key: str) -> list[str | None]:
        value = self._h.get(key.lower())
        return [] if value is None else [value]


@dataclass
class Hop:
    """One scripted hop, shared by both transports' fakes."""

    status: int = 200
    headers: dict[str, str] = field(default_factory=dict[str, str])
    chunks: list[bytes] = field(default_factory=lambda: [b"ok"])
    primary_ip: str | None = None  # None: the validated IP, whatever it is
    stalled_body: bool = False  # the body never arrives
    set_cookie: tuple[str, str] | None = None  # a cookie this hop's server sets
    slow_drip: bool = False  # the body trickles forever
    close_hangs: bool = False  # session.close() never returns
    close_raises: bool = False  # session.close() raises, with curl-style text
    # (stage, error): fail at "construct", "request", "body" or "close"
    fail: tuple[str, Exception] | None = None


class FakeCurlResponse:
    def __init__(self, hop: Hop, ip: str) -> None:
        self.status_code = hop.status
        self.headers = FakeCurlHeaders(hop.headers)
        self.primary_ip = ip if hop.primary_ip is None else hop.primary_ip
        self._chunks = hop.chunks
        self._fail = hop.fail
        self.chunks_read = 0
        self.slow_drip = hop.slow_drip
        self.quit_now = threading.Event()
        self.aclose_calls = 0

    async def aiter_content(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            self.chunks_read += 1
            yield chunk
        if self._fail is not None and self._fail[0] == "body":
            raise self._fail[1]
        while self.slow_drip:
            await asyncio.sleep(0.01)
            self.chunks_read += 1
            yield b"x"

    async def aclose(self) -> None:
        # Awaits the whole body in curl_cffi: the transport must never call it.
        self.aclose_calls += 1


class FakeCurlSession:
    def __init__(self, owner: FakeCurl, options: dict[str, Any]) -> None:
        self.owner = owner
        self.options = options
        self.requests: list[tuple[str, str, dict[str, Any]]] = []
        self.close_calls = 0
        self.close_hangs = False
        self.close_raises = False
        self.fail: tuple[str, Exception] | None = None
        self.quit_now_at_close: bool | None = None
        self.cookies: dict[str, str] = dict(options.get("cookies") or {})

    @property
    def closed(self) -> bool:
        return self.close_calls > 0

    async def request(self, method: str, url: str, **kwargs: Any) -> FakeCurlResponse:
        self.requests.append((method, url, kwargs))
        hop = self.owner.script.pop(0)
        self.close_hangs = hop.close_hangs
        self.close_raises = hop.close_raises
        self.fail = hop.fail
        if hop.fail is not None and hop.fail[0] == "request":
            raise hop.fail[1]
        if hop.set_cookie is not None:
            self.cookies[hop.set_cookie[0]] = hop.set_cookie[1]
        if self.owner.connect_hangs:
            await asyncio.Event().wait()
        if hop.stalled_body:
            # curl_cffi's stream mode returns at the first body byte, not at
            # the headers: a body that never starts means no response at all.
            await asyncio.Event().wait()
        ip = _resolve_ip(self.options)
        response = FakeCurlResponse(hop, ip)
        self.owner.responses.append(response)
        return response

    async def close(self) -> None:
        self.close_calls += 1
        if self.owner.responses:
            self.quit_now_at_close = self.owner.responses[-1].quit_now.is_set()
        if self.close_hangs:
            await asyncio.Event().wait()
        if self.close_raises:
            raise RuntimeError("curl text 10.0.0.5")
        if self.fail is not None and self.fail[0] == "close":
            raise self.fail[1]


def _resolve_ip(options: dict[str, Any]) -> str:
    entry: str = options["curl_options"][CurlOpt.RESOLVE][0]
    if entry.startswith("["):  # an IPv6-literal host key
        entry = entry[entry.index("]") + 1 :]
        return entry.split(":", 2)[2].strip("[]")
    return entry.split(":", 2)[2].strip("[]")


class FakeCurl:
    def __init__(self, script: list[Hop]) -> None:
        self.script = list(script)
        self.sessions: list[FakeCurlSession] = []
        self.responses: list[FakeCurlResponse] = []
        self.connect_hangs = False

    def __call__(self, **options: Any) -> FakeCurlSession:
        failure = self.script[0].fail if self.script else None
        if failure is not None and failure[0] == "construct":
            self.script.pop(0)
            raise failure[1]
        session = FakeCurlSession(self, options)
        self.sessions.append(session)
        return session


@pytest.fixture
def curl(monkeypatch: pytest.MonkeyPatch) -> Callable[[list[Hop]], FakeCurl]:
    def install(script: list[Hop]) -> FakeCurl:
        fake = FakeCurl(script)
        monkeypatch.setattr(fetch_transport, "new_curl_session", fake)
        return fake

    return install


def _transport() -> ImpersonateTransport:
    return ImpersonateTransport(max_content_bytes=MAX_BYTES)


# ---------------------------------------------------------------------------
# Session shape
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_one_session_per_hop_with_exactly_the_listed_arguments(
    curl: Callable[[list[Hop]], FakeCurl], dns: dict[str, str]
) -> None:
    fake = curl(
        [
            Hop(302, {"Location": "https://b.example:8443/next"}),
            Hop(200, chunks=[b"done"]),
        ]
    )
    dns["a.example"] = PUBLIC
    dns["b.example"] = PUBLIC_V6
    result = await fetch_url(
        "https://a.example/start?q=1",
        transport=_transport(),
        timeout=7.5,
        max_content_bytes=MAX_BYTES,
        user_agents=["Should/Be-Ignored"],
    )
    assert result.response_body == b"done"
    assert len(fake.sessions) == 2
    assert all(s.closed for s in fake.sessions)
    assert all(r.aclose_calls == 0 for r in fake.responses)

    first, second = fake.sessions
    assert first.options == {
        "impersonate": "chrome",
        "trust_env": False,
        "allow_redirects": False,
        "verify": True,
        "http_version": CurlHttpVersion.V2TLS,
        "curl_options": {
            CurlOpt.RESOLVE: [f"a.example:443:{PUBLIC}"],
            CurlOpt.HTTP_CONTENT_DECODING: 0,
            CurlOpt.PROTOCOLS_STR: "http,https",
            CurlOpt.REDIR_PROTOCOLS_STR: "http,https",
            CurlOpt.NETRC: 0,
            CurlOpt.MAXFILESIZE_LARGE: RAW_BODY_CAP_FACTOR * MAX_BYTES,
            CurlOpt.CONNECTTIMEOUT: 8,
            CurlOpt.TIMEOUT_MS: 7500,
            CurlOpt.PROXY: "",
            CurlOpt.NOPROXY: "*",
        },
    }
    assert second.options["curl_options"][CurlOpt.RESOLVE] == [
        f"b.example:8443:[{PUBLIC_V6}]"
    ]
    # The request carries no header override and no Accept-Encoding of its own:
    # the profile owns both.
    for session in fake.sessions:
        ((method, _url, kwargs),) = session.requests
        assert method == "GET"
        assert kwargs == {"stream": True}
        assert "User-Agent" not in str(session.options)
        assert "headers" not in session.options


@pytest.mark.asyncio
async def test_maxfilesize_is_the_raw_limit_and_connecttimeout_the_open_timeout(
    curl: Callable[[list[Hop]], FakeCurl], dns: dict[str, str]
) -> None:
    fake = curl([Hop()])
    await fetch_url(
        "http://a.example/",
        transport=ImpersonateTransport(max_content_bytes=2500),
        timeout=30,
        max_content_bytes=2500,
    )
    options = fake.sessions[0].options["curl_options"]
    assert options[CurlOpt.MAXFILESIZE_LARGE] == RAW_BODY_CAP_FACTOR * 2500
    assert options[CurlOpt.CONNECTTIMEOUT] == 30
    assert options[CurlOpt.TIMEOUT_MS] == 30_000


@pytest.mark.asyncio
async def test_the_total_timeout_rounds_up_never_to_zero(
    curl: Callable[[list[Hop]], FakeCurl], dns: dict[str, str]
) -> None:
    """TIMEOUT_MS 0 would mean no limit, so a tiny timeout becomes 1 ms."""
    fake = curl([Hop(), Hop()])
    await fetch_url("http://a.example/", transport=_transport(), timeout=0.0001)
    await fetch_url("http://a.example/", transport=_transport(), timeout=0.2501)
    assert [s.options["curl_options"][CurlOpt.TIMEOUT_MS] for s in fake.sessions] == [
        1,
        251,
    ]


@pytest.mark.asyncio
async def test_a_fractional_connect_timeout_rounds_up_never_to_zero(
    curl: Callable[[list[Hop]], FakeCurl], dns: dict[str, str]
) -> None:
    fake = curl([Hop(), Hop()])
    await fetch_url("http://a.example/", transport=_transport(), timeout=0.2)
    await fetch_url("http://a.example/", transport=_transport(), timeout=2.1)
    assert [
        s.options["curl_options"][CurlOpt.CONNECTTIMEOUT] for s in fake.sessions
    ] == [
        1,
        3,
    ]


# ---------------------------------------------------------------------------
# URL and RESOLVE key
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "host", "port"),
    [
        ("http://Example.COM/Path?Q=1#frag", "example.com", 80),
        ("http://example.com./x", "example.com", 80),
        ("https://example.com:8443/x", "example.com", 8443),
        ("http://user:pw@example.com/x", "example.com", 80),
        ("http://user:pw@Example.COM.:8080/x#f", "example.com", 8080),
        ("https://bücher.example/x", "xn--bcher-kva.example", 443),
        ("http://[2606:4700::1111]/x", "[2606:4700::1111]", 80),
    ],
)
@pytest.mark.asyncio
async def test_url_host_equals_the_resolve_key_and_carries_no_userinfo(
    curl: Callable[[list[Hop]], FakeCurl],
    dns: dict[str, str],
    url: str,
    host: str,
    port: int,
) -> None:
    if host.startswith("["):  # an IP literal resolves to itself
        dns[host.strip("[]")] = host.strip("[]")
    fake = curl([Hop()])
    await fetch_url(url, transport=_transport())
    (session,) = fake.sessions
    ((_, requested, _),) = session.requests
    (entry,) = session.options["curl_options"][CurlOpt.RESOLVE]
    assert entry.startswith(f"{host}:{port}:")
    assert requested.startswith(f"{url.split(':', 1)[0]}://{host}:{port}/")
    assert "@" not in requested
    assert "#" not in requested
    assert "pw" not in requested
    # the key's host is the URL's host, byte for byte
    key_host = entry.rsplit(f":{port}:", 1)[0]
    assert key_host == host
    assert requested.split("://", 1)[1].startswith(f"{key_host}:{port}/")
    assert key_host.isascii()


def test_url_by_name_and_by_ip_share_everything_but_the_host() -> None:
    v4 = PinnedRequest("https", "a.example", "1.2.3.4", 443, "/p?q=1")
    v6 = PinnedRequest("http", "a.example", "2606:4700::1", 80, "/")
    assert v4.url() == "https://1.2.3.4:443/p?q=1"
    assert v4.url(by_name=True) == "https://a.example:443/p?q=1"
    assert v6.url() == "http://[2606:4700::1]:80/"
    assert v6.url(by_name=True) == "http://a.example:80/"
    literal = PinnedRequest("http", "2606:4700::1", "2606:4700::1", 80, "/")
    assert literal.url(by_name=True) == "http://[2606:4700::1]:80/"


@pytest.mark.asyncio
async def test_resolve_entries_use_the_bracketed_form_for_ipv4_and_ipv6(
    curl: Callable[[list[Hop]], FakeCurl], dns: dict[str, str]
) -> None:
    dns["v4.example"] = "93.184.216.1"
    dns["v6.example"] = PUBLIC_V6
    fake = curl([Hop(), Hop()])
    await fetch_url("http://v4.example/", transport=_transport())
    await fetch_url("http://v6.example/", transport=_transport())
    assert [s.options["curl_options"][CurlOpt.RESOLVE] for s in fake.sessions] == [
        ["v4.example:80:93.184.216.1"],
        [f"v6.example:80:[{PUBLIC_V6}]"],
    ]


@pytest.mark.asyncio
async def test_an_idn_host_keys_the_resolve_entry_by_its_punycode_form(
    curl: Callable[[list[Hop]], FakeCurl], dns: dict[str, str]
) -> None:
    fake = curl([Hop()])
    await fetch_url("https://bücher.example/", transport=_transport())
    (entry,) = fake.sessions[0].options["curl_options"][CurlOpt.RESOLVE]
    key_host = entry.split(":", 1)[0]
    assert key_host == "xn--bcher-kva.example"
    assert key_host.isascii()


@pytest.mark.asyncio
async def test_every_request_url_is_pinned_request_url(
    curl: Callable[[list[Hop]], FakeCurl], dns: dict[str, str]
) -> None:
    fake = curl([Hop(301, {"Location": "/two"}), Hop()])
    seen: list[PinnedRequest] = []
    real = _transport()

    class Recording:
        accepted_encodings = real.accepted_encodings

        @asynccontextmanager
        async def open(self, **kw: Any) -> AsyncGenerator[Any]:
            async with real.open(**kw) as opener:
                outer = opener

                class Wrap:
                    @asynccontextmanager
                    async def hop(self, request: PinnedRequest) -> AsyncGenerator[Any]:
                        seen.append(request)
                        async with outer.hop(request) as r:
                            yield r

                yield Wrap()

    await fetch_url("http://Example.COM./one", transport=Recording())
    urls = [s.requests[0][1] for s in fake.sessions]
    assert urls == [r.url(by_name=True) for r in seen]
    assert urls == ["http://example.com:80/one", "http://example.com:80/two"]


# ---------------------------------------------------------------------------
# Pin backstop
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_different_primary_ip_is_pin_mismatch_and_no_body_is_read(
    curl: Callable[[list[Hop]], FakeCurl], dns: dict[str, str]
) -> None:
    fake = curl([Hop(primary_ip="10.0.0.5")])
    with pytest.raises(FetchTransportError) as excinfo:
        await fetch_url("http://a.example/", transport=_transport())
    assert excinfo.value.token == "pin_mismatch"
    assert str(excinfo.value) == "pin_mismatch"  # no address, no curl text
    assert fake.responses[0].chunks_read == 0
    assert fake.responses[0].aclose_calls == 0
    assert fake.sessions[0].close_calls == 1


@pytest.mark.parametrize("seen", ["", "not-an-ip", "93.184.216.35"])
@pytest.mark.asyncio
async def test_an_empty_or_unparseable_primary_ip_fails_closed(
    curl: Callable[[list[Hop]], FakeCurl], dns: dict[str, str], seen: str
) -> None:
    curl([Hop(primary_ip=seen)])
    with pytest.raises(FetchTransportError, match="pin_mismatch"):
        await fetch_url("http://a.example/", transport=_transport())


@pytest.mark.parametrize(
    "seen",
    ["2606:4700:0:0:0:0:0:1111", "2606:4700::1111"],
)
@pytest.mark.asyncio
async def test_ipv6_primary_ip_is_compared_normalised(
    curl: Callable[[list[Hop]], FakeCurl], dns: dict[str, str], seen: str
) -> None:
    dns["v6.example"] = PUBLIC_V6
    assert ipaddress.ip_address(seen) == ipaddress.ip_address(PUBLIC_V6)
    curl([Hop(primary_ip=seen)])
    result = await fetch_url("http://v6.example/", transport=_transport())
    assert result.response_body == b"ok"


@pytest.mark.asyncio
async def test_a_mismatch_on_a_later_hop_reads_no_body(
    curl: Callable[[list[Hop]], FakeCurl], dns: dict[str, str]
) -> None:
    fake = curl(
        [Hop(302, {"Location": "http://b.example/"}), Hop(primary_ip="1.1.1.1")]
    )
    with pytest.raises(FetchTransportError, match="pin_mismatch"):
        await fetch_url("http://a.example/", transport=_transport())
    assert [r.chunks_read for r in fake.responses] == [0, 0]
    assert all(s.closed for s in fake.sessions)


# ---------------------------------------------------------------------------
# Parity: one scenario table, both transports
# ---------------------------------------------------------------------------


class _HttpxHarness:
    name = "httpx"

    def __init__(self, script: list[Hop]) -> None:
        self.script = list(script)
        self.urls: list[str] = []

    def transport(self) -> FetchTransport:
        return HttpxTransport()

    def __enter__(self) -> _HttpxHarness:
        def stream(_self: object, _method: str, url: str, **_kw: Any) -> Any:
            self.urls.append(url)
            hop = self.script.pop(0)
            headers = dict(hop.headers)
            return make_stream_cm(
                make_response(hop.status, b"".join(hop.chunks), headers)
            )

        self._patch = patch.object(httpx.AsyncClient, "stream", stream)
        self._patch.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._patch.stop()


class _CurlHarness:
    name = "impersonate"

    def __init__(self, script: list[Hop], monkeypatch: pytest.MonkeyPatch) -> None:
        self.fake = FakeCurl(script)
        self._mp = monkeypatch

    @property
    def urls(self) -> list[str]:
        return [s.requests[0][1] for s in self.fake.sessions]

    def transport(self) -> FetchTransport:
        return _transport()

    def __enter__(self) -> _CurlHarness:
        self._mp.setattr(fetch_transport, "new_curl_session", self.fake)
        return self

    def __exit__(self, *_exc: object) -> None:
        return None


@pytest.fixture(params=["httpx", "impersonate"])
def harness(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Callable[[list[Hop]], _HttpxHarness | _CurlHarness]:
    def build(script: list[Hop]) -> _HttpxHarness | _CurlHarness:
        if request.param == "httpx":
            return _HttpxHarness(script)
        return _CurlHarness(script, monkeypatch)

    return build


_Harness = Callable[[list[Hop]], _HttpxHarness | _CurlHarness]


@pytest.mark.asyncio
async def test_parity_private_ip_on_hop_two(
    harness: _Harness, dns: dict[str, str]
) -> None:
    dns["internal.example"] = "10.1.2.3"
    with harness([Hop(302, {"Location": "http://internal.example/"})]) as h:
        with pytest.raises(PrivateIPError):
            await fetch_url("http://a.example/", transport=h.transport())
        assert len(h.urls) == 1  # hop 2 was never connected to


@pytest.mark.asyncio
async def test_parity_blocked_domain_on_a_redirect(
    harness: _Harness, dns: dict[str, str]
) -> None:
    with harness([Hop(302, {"Location": "http://evil.example/x"})]) as h:
        with pytest.raises(BlockedDomainError):
            await fetch_url(
                "http://a.example/",
                transport=h.transport(),
                blocked_domains=["evil.example"],
            )
        assert len(h.urls) == 1


@pytest.mark.asyncio
async def test_parity_relative_redirect(harness: _Harness, dns: dict[str, str]) -> None:
    with harness([Hop(302, {"Location": "../up?x=1"}), Hop(200, chunks=[b"ok"])]) as h:
        result = await fetch_url("http://a.example/d/e/f", transport=h.transport())
    assert result.final_url == "http://a.example/d/up?x=1"
    assert result.redirect_chain == ["http://a.example/d/e/f"]


@pytest.mark.parametrize("status", [300, 304])
@pytest.mark.asyncio
async def test_parity_300_and_304_with_location_are_final(
    harness: _Harness, dns: dict[str, str], status: int
) -> None:
    with harness([Hop(status, {"Location": "http://b.example/"})]) as h:
        result = await fetch_url("http://a.example/", transport=h.transport())
    assert result.status_code == status
    assert result.redirect_chain == []
    assert len(h.urls) == 1


@pytest.mark.asyncio
async def test_parity_the_exact_redirect_bound(
    harness: _Harness, dns: dict[str, str]
) -> None:
    hops = [Hop(302, {"Location": f"http://a.example/{i}"}) for i in range(3)]
    with harness([*hops, Hop(200)]) as h:
        result = await fetch_url(
            "http://a.example/", transport=h.transport(), max_redirects=3
        )
    assert len(result.redirect_chain) == 3
    with harness([*hops, Hop(302, {"Location": "http://a.example/over"})]) as h:
        with pytest.raises(TooManyRedirectsError):
            await fetch_url(
                "http://a.example/", transport=h.transport(), max_redirects=3
            )
        assert len(h.urls) == 4  # the over-limit Location is never connected to


@pytest.mark.parametrize(
    ("header", "value", "attr"),
    [
        ("cf-mitigated", "challenge", "cf_challenge"),
        ("x-amzn-waf-action", "captcha", "waf_challenge"),
    ],
)
@pytest.mark.asyncio
async def test_parity_challenge_headers(
    harness: _Harness, dns: dict[str, str], header: str, value: str, attr: str
) -> None:
    with harness([Hop(403, {header: value})]) as h:
        result = await fetch_url("http://a.example/", transport=h.transport())
    assert getattr(result, attr) is True


@pytest.mark.asyncio
async def test_parity_oversized_content_length(
    harness: _Harness, dns: dict[str, str]
) -> None:
    with (
        harness([Hop(200, {"Content-Length": str(MAX_BYTES + 1)})]) as h,
        pytest.raises(ContentTooLargeError),
    ):
        await fetch_url(
            "http://a.example/",
            transport=h.transport(),
            max_content_bytes=MAX_BYTES,
        )


@pytest.mark.asyncio
async def test_parity_an_encoding_outside_the_transports_set(
    harness: _Harness, dns: dict[str, str]
) -> None:
    from pipeline.bounded_body import UnsupportedEncoding

    with (
        harness([Hop(200, {"Content-Encoding": "compress"})]) as h,
        pytest.raises(UnsupportedEncoding),
    ):
        await fetch_url("http://a.example/", transport=h.transport())


@pytest.mark.asyncio
async def test_parity_brotli_is_decoded_by_forage_on_impersonate_only(
    harness: _Harness, dns: dict[str, str]
) -> None:
    body = b"<html>" + b"brotli " * 20 + b"</html>"
    with harness([Hop(200, {"Content-Encoding": "br"}, [brotli.compress(body)])]) as h:
        if h.name == "impersonate":
            result = await fetch_url("http://a.example/", transport=h.transport())
            assert result.response_body == body
        else:
            from pipeline.bounded_body import UnsupportedEncoding

            with pytest.raises(UnsupportedEncoding):
                await fetch_url("http://a.example/", transport=h.transport())


@pytest.mark.asyncio
async def test_parity_a_stalled_redirect_body_is_the_one_divergence(
    harness: _Harness, dns: dict[str, str]
) -> None:
    """httpx follows a redirect at the headers; curl_cffi's stream waits for a
    body byte, so a redirect whose body stalls is a timeout there (the
    orchestrator's absolute deadline turns it into ``fetch_timeout``)."""
    script = [
        Hop(302, {"Location": "http://b.example/"}, stalled_body=True),
        Hop(200, chunks=[b"landed"]),
    ]
    with harness(script) as h:
        call = fetch_url("http://a.example/", transport=h.transport())
        if h.name == "httpx":
            result = await asyncio.wait_for(call, 1)
            assert result.response_body == b"landed"
        else:
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(call, 0.2)
            assert isinstance(h, _CurlHarness)
            assert h.fake.responses == []  # request() never returned a response


@pytest.mark.parametrize(
    ("url", "host", "port"),
    [
        ("http://Example.COM/x", "example.com", 80),
        ("http://example.com./x", "example.com", 80),
        ("https://example.com:8443/x", "example.com", 8443),
        ("http://user:pw@example.com/x#frag", "example.com", 80),
        ("https://bücher.example/x", "xn--bcher-kva.example", 443),
    ],
)
@pytest.mark.asyncio
async def test_parity_url_forms_and_userinfo(
    harness: _Harness,
    dns: dict[str, str],
    url: str,
    host: str,
    port: int,
) -> None:
    with harness([Hop()]) as h:
        result = await fetch_url(url, transport=h.transport())
        (requested,) = h.urls
    assert result.response_body == b"ok"
    assert "@" not in requested
    assert "pw" not in requested
    assert "#" not in requested
    assert requested.endswith(":" + str(port) + "/x")
    if h.name == "impersonate":
        assert requested.split("://", 1)[1].startswith(f"{host}:{port}")
    else:
        # httpx connects to the validated IP and names the host in Host/SNI.
        assert requested.split("://", 1)[1].startswith(f"{PUBLIC}:{port}")


@pytest.mark.asyncio
async def test_the_session_options_are_accepted_by_a_real_session() -> None:
    """Real ``AsyncSession`` construction with the real options; no request."""
    from tests.conftest import REAL_NEW_CURL_SESSION

    opener = fetch_transport._ImpersonateOpener(timeout=5, max_content_bytes=MAX_BYTES)
    request = PinnedRequest("https", "a.example", PUBLIC, 443, "/")
    session = REAL_NEW_CURL_SESSION(**opener._session_options(request))
    try:
        assert type(session).__name__ == "AsyncSession"
    finally:
        await session.close()


def test_every_curl_option_is_accepted_by_a_real_handle() -> None:
    """Session construction defers ``curl_options`` to the first request, so
    set each one on a real libcurl handle here (no transfer is performed): a
    wrong value type for PROXY, NOPROXY or TIMEOUT_MS fails here, not live."""
    from curl_cffi import Curl

    opener = fetch_transport._ImpersonateOpener(timeout=5, max_content_bytes=MAX_BYTES)
    request = PinnedRequest("https", "a.example", PUBLIC, 443, "/")
    handle = Curl()
    try:
        for option, value in opener._session_options(request)["curl_options"].items():
            handle.setopt(option, value)
    finally:
        handle.close()


# ---------------------------------------------------------------------------
# Hop lifecycle: abort, cancellation, bounded close, cookies
# ---------------------------------------------------------------------------


def _assert_aborted_once(fake: FakeCurl) -> None:
    """Every session closed exactly once, with ``quit_now`` set first, and no
    response ever ``aclose()``d (which would drain the body)."""
    assert fake.sessions
    assert [s.close_calls for s in fake.sessions] == [1] * len(fake.sessions)
    assert all(s.quit_now_at_close is True for s in fake.sessions if fake.responses)
    assert all(r.aclose_calls == 0 for r in fake.responses)


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        pytest.param([Hop()], None, id="normal-end"),
        pytest.param(
            [Hop(302, {"Location": "http://b.example/"}), Hop()], None, id="redirect"
        ),
        pytest.param(
            [Hop(headers={"Content-Length": str(MAX_BYTES + 1)})],
            ContentTooLargeError,
            id="content-length-precheck",
        ),
        pytest.param(
            [Hop(chunks=[b"x" * 600, b"x" * 600])],
            ContentTooLargeError,
            id="body-too-large",
        ),
        pytest.param(
            [Hop(headers={"Content-Encoding": "gzip"}, chunks=[b"not gzip at all"])],
            Exception,
            id="decoding-error",
        ),
        pytest.param(
            [Hop(primary_ip="10.0.0.5")], FetchTransportError, id="pin-mismatch"
        ),
    ],
)
@pytest.mark.asyncio
async def test_every_exit_path_closes_the_session_once_and_never_drains(
    curl: Callable[[list[Hop]], FakeCurl],
    dns: dict[str, str],
    script: list[Hop],
    expected: type[Exception] | None,
) -> None:
    fake = curl(script)
    if expected is None:
        await fetch_url("http://a.example/", transport=_transport())
    else:
        with pytest.raises(expected):
            await fetch_url(
                "http://a.example/", transport=_transport(), max_content_bytes=MAX_BYTES
            )
    _assert_aborted_once(fake)


async def _until(predicate: Callable[[], bool]) -> None:
    for _ in range(500):
        if predicate():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition never became true")


async def _cancel(task: asyncio.Task[Any]) -> None:
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_cancellation_during_connect_closes_the_session_and_propagates(
    curl: Callable[[list[Hop]], FakeCurl], dns: dict[str, str]
) -> None:
    fake = curl([Hop()])
    fake.connect_hangs = True
    task = asyncio.ensure_future(fetch_url("http://a.example/", transport=_transport()))
    await _until(lambda: bool(fake.sessions and fake.sessions[0].requests))
    await _cancel(task)
    # Cancelled before headers: no response exists, the session still closes.
    assert [s.close_calls for s in fake.sessions] == [1]
    assert fake.responses == []


@pytest.mark.asyncio
async def test_cancellation_while_awaiting_headers_closes_the_session(
    curl: Callable[[list[Hop]], FakeCurl], dns: dict[str, str]
) -> None:
    fake = curl([Hop(stalled_body=True)])
    task = asyncio.ensure_future(fetch_url("http://a.example/", transport=_transport()))
    await _until(lambda: bool(fake.sessions and fake.sessions[0].requests))
    await _cancel(task)
    assert [s.close_calls for s in fake.sessions] == [1]


@pytest.mark.asyncio
async def test_cancellation_during_a_body_read_aborts_without_draining(
    curl: Callable[[list[Hop]], FakeCurl], dns: dict[str, str]
) -> None:
    fake = curl([Hop(slow_drip=True)])
    task = asyncio.ensure_future(
        fetch_url("http://a.example/", transport=_transport(), max_content_bytes=10**9)
    )
    await _until(lambda: bool(fake.responses and fake.responses[0].chunks_read > 1))
    await _cancel(task)
    _assert_aborted_once(fake)


@pytest.mark.asyncio
async def test_cancellation_between_hops_propagates_with_hop_one_already_closed(
    curl: Callable[[list[Hop]], FakeCurl],
    dns: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pipeline import stage5_url_audit

    fake = curl([Hop(302, {"Location": "http://b.example/"}), Hop()])
    real = stage5_url_audit.validate_url
    calls = 0

    async def slow_second(url: str, blocked: Any = None) -> Any:
        nonlocal calls
        calls += 1
        if calls == 2:
            await asyncio.Event().wait()
        return await real(url, blocked)

    monkeypatch.setattr(stage5_url_audit, "validate_url", slow_second)
    task = asyncio.ensure_future(fetch_url("http://a.example/", transport=_transport()))
    await _until(lambda: calls == 2)
    await _cancel(task)
    _assert_aborted_once(fake)
    assert len(fake.sessions) == 1


@pytest.fixture
def abandoned() -> Any:
    """The module's abandoned-close set, emptied and cancelled after the test."""
    fetch_transport._abandoned_closes.clear()
    yield fetch_transport._abandoned_closes
    for task in list(fetch_transport._abandoned_closes):
        task.cancel()
    fetch_transport._abandoned_closes.clear()


@pytest.mark.asyncio
async def test_cancellation_during_close_propagates_and_keeps_the_close_referenced(
    curl: Callable[[list[Hop]], FakeCurl], dns: dict[str, str], abandoned: Any
) -> None:
    fake = curl([Hop(close_hangs=True)])
    task = asyncio.ensure_future(fetch_url("http://a.example/", transport=_transport()))
    await _until(lambda: bool(fake.sessions and fake.sessions[0].close_calls))
    await _cancel(task)
    assert len(abandoned) == 1
    assert fake.responses[0].quit_now.is_set()


@pytest.mark.asyncio
async def test_a_close_that_never_returns_is_abandoned_at_the_bound(
    curl: Callable[[list[Hop]], FakeCurl],
    dns: dict[str, str],
    abandoned: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert fetch_transport.CLOSE_BOUND_SECONDS == 5
    monkeypatch.setattr(fetch_transport, "CLOSE_BOUND_SECONDS", 0.05)
    fake = curl([Hop(close_hangs=True)])
    with caplog.at_level("WARNING", logger="pipeline.fetch_transport"):
        result = await asyncio.wait_for(
            fetch_url("http://a.example/", transport=_transport()), timeout=2
        )
    assert result.response_body == b"ok"  # fetch_url still returned
    assert fake.responses[0].quit_now.is_set()
    assert fake.sessions[0].quit_now_at_close is True
    assert [r.getMessage() for r in caplog.records] == ["fetch_transport_close_timeout"]
    (task,) = abandoned  # strongly referenced while it has not finished
    assert not task.done()


@pytest.mark.asyncio
async def test_a_failing_close_is_logged_by_token_and_does_not_mask_the_error(
    curl: Callable[[list[Hop]], FakeCurl],
    dns: dict[str, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    curl([Hop(primary_ip="10.0.0.5", close_raises=True)])
    with (
        caplog.at_level("WARNING", logger="pipeline.fetch_transport"),
        pytest.raises(FetchTransportError, match="pin_mismatch"),
    ):
        await fetch_url("http://a.example/", transport=_transport())
    assert [r.getMessage() for r in caplog.records] == ["fetch_transport_close_failed"]


@pytest.mark.asyncio
async def test_a_slow_drip_body_ends_by_the_absolute_deadline_not_a_hang(
    curl: Callable[[list[Hop]], FakeCurl], dns: dict[str, str]
) -> None:
    fake = curl([Hop(slow_drip=True)])
    # The orchestrator's shape: asyncio.wait_for(fetch_url(...), DEFAULT_TIMEOUT).
    # The fake ignores TIMEOUT_MS (libcurl enforces it live), so here the
    # deadline's cancellation is what stops the drip, and the abort holds.
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(
            fetch_url(
                "http://a.example/", transport=_transport(), max_content_bytes=10**9
            ),
            timeout=0.2,
        )
    assert fake.responses[0].chunks_read > 1
    _assert_aborted_once(fake)


@pytest.mark.asyncio
async def test_a_cookie_set_on_a_302_is_in_the_next_hops_session(
    curl: Callable[[list[Hop]], FakeCurl], dns: dict[str, str]
) -> None:
    fake = curl(
        [
            Hop(302, {"Location": "http://a.example/next"}, set_cookie=("sid", "1")),
            Hop(),
        ]
    )
    await fetch_url("http://a.example/", transport=_transport())
    first, second = fake.sessions
    assert "cookies" not in first.options  # the first hop starts empty
    assert second.options["cookies"] == {"sid": "1"}


@pytest.mark.asyncio
async def test_a_second_fetch_url_call_starts_with_an_empty_jar(
    curl: Callable[[list[Hop]], FakeCurl], dns: dict[str, str]
) -> None:
    fake = curl(
        [
            Hop(302, {"Location": "http://a.example/next"}, set_cookie=("sid", "1")),
            Hop(),
            Hop(),
        ]
    )
    transport = _transport()  # the same transport object serves both calls
    await fetch_url("http://a.example/", transport=transport)
    await fetch_url("http://a.example/", transport=transport)
    assert "cookies" not in fake.sessions[2].options
    assert fake.sessions[2].cookies == {}


# ---------------------------------------------------------------------------
# Closed-vocabulary transport errors (US-005)
# ---------------------------------------------------------------------------

_CURL_TEXT = (
    "curl: (7) Failed to connect to secret.internal.example port 8443 "
    "(10.1.2.3) after 3 ms; see https://curl.se/libcurl/c/libcurl-errors.html"
)
_LEAKS = ("secret.internal", "10.1.2.3", "8443", "curl.se", "libcurl")


class FakeCurlError(Exception):
    """A curl_cffi-shaped error: curl text in the message, a numeric code."""

    def __init__(self, code: int) -> None:
        super().__init__(_CURL_TEXT)
        self.code = code


def _no_leak(text: str) -> None:
    for leak in _LEAKS:
        assert leak not in text


async def _retrieve_through(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> dict[str, str]:
    from unittest.mock import AsyncMock

    from models import RetrieveRequest
    from pipeline import orchestrator
    from pipeline.extraction_limits import ExtractionSettings
    from pipeline.retrieve_limits import RetrieveSettings
    from retrieval_app import ExtractionAdmissionController, RetrieveMetrics
    from tests.fakes import make_mock_classifier

    settings = RetrieveSettings(admission_queue_depth=0, fetch_transport="impersonate")
    metrics = RetrieveMetrics()
    admission = ExtractionAdmissionController.from_retrieve_settings(settings, metrics)
    monkeypatch.setattr(orchestrator, "validate_url", AsyncMock())

    async def real_fetch(target: str, **kw: Any) -> Any:
        # The orchestrator selects the impersonating transport from settings;
        # it is swapped for the fake-session one this test drives.
        assert isinstance(kw.pop("transport"), ImpersonateTransport)
        return await fetch_url(target, transport=_transport(), **kw)

    monkeypatch.setattr(orchestrator, "fetch_url", real_fetch)
    with pytest.raises(orchestrator.PipelineError) as excinfo:
        await orchestrator.run_retrieve_pipeline(
            RetrieveRequest(url=url),
            cache=None,
            classifier=make_mock_classifier(),
            config={},
            sanitizer_revision="a" * 64,
            policy=default_policy(),
            settings=settings,
            retrieve_metrics=metrics,
            classification_semaphore=asyncio.Semaphore(1),
            extraction_settings=ExtractionSettings(),
            admission=admission,
        )
    return excinfo.value.to_dict()


def test_the_token_set_is_closed_and_str_is_the_token() -> None:
    assert {
        "connect_failed",
        "dns_failed",
        "tls_failed",
        "protocol_error",
        "pin_mismatch",
        "other",
    } == fetch_transport.TOKENS
    assert str(FetchTransportError("dns_failed")) == "dns_failed"
    assert str(FetchTransportError("anything else")) == "other"


@pytest.mark.parametrize(
    "code",
    [6, 7, 35, 60, 56, 92, 18, 999],
)
@pytest.mark.parametrize("stage", ["construct", "request", "body", "close"])
@pytest.mark.asyncio
async def test_a_curl_error_at_every_site_serves_only_the_token(
    curl: Callable[[list[Hop]], FakeCurl],
    dns: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    stage: str,
    code: int,
) -> None:
    url = "http://a.example/page"
    curl([Hop(fail=(stage, FakeCurlError(code)))])
    with caplog.at_level("DEBUG"):
        body = await _retrieve_through(monkeypatch, url) if stage != "close" else None
    if stage == "close":
        # A close failure is swallowed by the bounded close (US-004) so it
        # cannot mask an in-flight error; nothing leaks either way.
        result = await fetch_url(url, transport=_transport())
        assert result.response_body == b"ok"
    else:
        assert body is not None
        token = fetch_transport._CURL_CODE_TOKENS.get(code, "other")
        assert body["error"] == "fetch_error"
        assert body["reason"] == f"Failed to fetch {url}: {token}"
    for record in caplog.records:
        _no_leak(record.getMessage())


@pytest.mark.parametrize("stage", ["construct", "request", "body"])
@pytest.mark.asyncio
async def test_the_transport_error_has_no_cause_or_context(
    curl: Callable[[list[Hop]], FakeCurl], dns: dict[str, str], stage: str
) -> None:
    curl([Hop(fail=(stage, FakeCurlError(7)))])
    with pytest.raises(FetchTransportError) as excinfo:
        await fetch_url("http://a.example/", transport=_transport())
    assert excinfo.value.__cause__ is None
    assert excinfo.value.__suppress_context__ is True
    assert str(excinfo.value) == "connect_failed"


@pytest.mark.parametrize("stage", ["construct", "request", "body"])
@pytest.mark.parametrize("kind", ["curl_cffi", "code28"])
@pytest.mark.asyncio
async def test_a_curl_timeout_becomes_the_builtin_timeout_error(
    curl: Callable[[list[Hop]], FakeCurl],
    dns: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    kind: str,
) -> None:
    from curl_cffi.requests.exceptions import Timeout

    error: Exception = Timeout(_CURL_TEXT) if kind == "curl_cffi" else FakeCurlError(28)
    curl([Hop(fail=(stage, error))])
    body = await _retrieve_through(monkeypatch, "http://a.example/page")
    assert body["error"] == "fetch_timeout"
    _no_leak(body["reason"])
    with pytest.raises(TimeoutError) as excinfo:
        curl([Hop(fail=(stage, error))])
        await fetch_url("http://a.example/", transport=_transport())
    assert excinfo.value.__cause__ is None
    _no_leak(str(excinfo.value))


@pytest.mark.asyncio
async def test_pass_through_errors_keep_their_codes(
    curl: Callable[[list[Hop]], FakeCurl],
    dns: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dns["private.example"] = "10.0.0.5"
    dns["blocked.example"] = PUBLIC
    cases: list[tuple[str, list[Hop], str]] = [
        ("http://private.example/", [], "private_ip"),
        (
            "http://a.example/",
            [Hop(302, {"Location": "http://private.example/"})],
            "private_ip",
        ),
        (
            "http://a.example/",
            [Hop(302, {"Location": "/next"})] * 30,
            "fetch_error",  # TooManyRedirectsError has no dedicated code
        ),
        (
            "http://a.example/",
            [Hop(headers={"Content-Length": str(10**12)})],
            "content_too_large",
        ),
    ]
    for url, script, error in cases:
        curl(list(script))
        body = await _retrieve_through(monkeypatch, url)
        assert body["error"] == error, url
    assert issubclass(BlockedDomainError, Exception)
    assert issubclass(TooManyRedirectsError, Exception)
    assert issubclass(ContentTooLargeError, Exception)
    assert issubclass(PrivateIPError, Exception)


@pytest.mark.asyncio
async def test_no_warning_or_above_record_carries_curl_text(
    curl: Callable[[list[Hop]], FakeCurl],
    dns: dict[str, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    for stage in ("construct", "request", "body", "close"):
        curl([Hop(fail=(stage, FakeCurlError(7)))])
        with caplog.at_level("WARNING"), contextlib.suppress(FetchTransportError):
            await fetch_url("http://a.example/", transport=_transport())
    curl([Hop(primary_ip="10.0.0.5", fail=("close", FakeCurlError(7)))])
    with caplog.at_level("WARNING"), contextlib.suppress(FetchTransportError):
        await fetch_url("http://a.example/", transport=_transport())
    for record in caplog.records:
        _no_leak(record.getMessage())
        assert record.exc_info is None
