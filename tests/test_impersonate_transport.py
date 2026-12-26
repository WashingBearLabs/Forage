"""``ImpersonateTransport`` through a fake curl session, and the parity suite.

The parity suite runs one scenario table over both transports. The httpx side
patches ``httpx.AsyncClient.stream``; the impersonate side replaces
``fetch_transport.new_curl_session``. Neither touches a socket.
"""

from __future__ import annotations

import asyncio
import ipaddress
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
from tests.fakes import make_response, make_stream_cm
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


class FakeCurlResponse:
    def __init__(self, hop: Hop, ip: str) -> None:
        self.status_code = hop.status
        self.headers = FakeCurlHeaders(hop.headers)
        self.primary_ip = ip if hop.primary_ip is None else hop.primary_ip
        self._chunks = hop.chunks
        self.chunks_read = 0
        self.closed = False

    async def aiter_content(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            self.chunks_read += 1
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


class FakeCurlSession:
    def __init__(self, owner: FakeCurl, options: dict[str, Any]) -> None:
        self.owner = owner
        self.options = options
        self.requests: list[tuple[str, str, dict[str, Any]]] = []
        self.closed = False

    async def request(self, method: str, url: str, **kwargs: Any) -> FakeCurlResponse:
        self.requests.append((method, url, kwargs))
        hop = self.owner.script.pop(0)
        if hop.stalled_body:
            # curl_cffi's stream mode returns at the first body byte, not at
            # the headers: a body that never starts means no response at all.
            await asyncio.Event().wait()
        ip = _resolve_ip(self.options)
        response = FakeCurlResponse(hop, ip)
        self.owner.responses.append(response)
        return response

    async def close(self) -> None:
        self.closed = True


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

    def __call__(self, **options: Any) -> FakeCurlSession:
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
    assert all(r.closed for r in fake.responses)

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
            CurlOpt.MAXFILESIZE_LARGE: 4 * MAX_BYTES,
            CurlOpt.CONNECTTIMEOUT: 8,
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
    assert options[CurlOpt.MAXFILESIZE_LARGE] == 4 * 2500
    assert options[CurlOpt.CONNECTTIMEOUT] == 30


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
    assert excinfo.value.reason == "pin_mismatch"
    assert str(excinfo.value) == "pin_mismatch"  # no address, no curl text
    assert fake.responses[0].chunks_read == 0
    assert fake.responses[0].closed
    assert fake.sessions[0].closed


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
