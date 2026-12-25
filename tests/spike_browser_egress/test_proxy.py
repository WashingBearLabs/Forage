"""Hermetic tests for the spike's egress proxy.

DNS is a patched ``socket.getaddrinfo``; the client and the upstream are
in-memory stream pairs; the one real-socket test uses a unix socket, which the
autouse guard allows.

test_mapping:
  spikes/browser_egress/proxy.py: tests/spike_browser_egress/test_proxy.py
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import socket
import tempfile
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from spikes.browser_egress import proxy
from spikes.browser_egress.proxy import (
    REFUSE_REASONS,
    Bounds,
    ConfigError,
    EgressProxy,
    Listeners,
    ProxyConfig,
    Writer,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_PUBLIC = "93.184.216.34"
_TABLE: dict[str, list[str]] = {
    "example.com": [_PUBLIC],
    "other.example": ["93.184.216.35"],
    "internal.example": ["10.0.0.5"],
    "mixed.example": [_PUBLIC, "192.168.1.1"],
    "localhost": ["127.0.0.1"],
    "foo.local": ["10.1.1.1"],
    "evil.example": [_PUBLIC],
    "xn--bcher-kva.example": [_PUBLIC],
    "169.254.169.254": ["169.254.169.254"],
    "127.0.0.1": ["127.0.0.1"],
    "::1": ["::1"],
    "::ffff:127.0.0.1": ["::ffff:127.0.0.1"],
}


class FakeWriter:
    def __init__(self) -> None:
        self.buffer = bytearray()
        self.closed = False
        self.eof_written = False

    def write(self, data: bytes, /) -> None:
        self.buffer += data

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        return None

    def can_write_eof(self) -> bool:
        return True

    def write_eof(self) -> None:
        self.eof_written = True


class Upstream:
    """A connector that records every dial and hands back an in-memory pair."""

    def __init__(self, response: bytes = b"", *, hold_open: bool = False) -> None:
        self.dials: list[tuple[str, int]] = []
        self.reader = asyncio.StreamReader()
        self.writer = FakeWriter()
        if response:
            self.reader.feed_data(response)
        if not hold_open:
            self.reader.feed_eof()

    async def __call__(self, ip: str, port: int) -> tuple[asyncio.StreamReader, Writer]:
        self.dials.append((ip, port))
        return self.reader, self.writer


class Resolver:
    def __init__(self, table: dict[str, list[str]] | None = None) -> None:
        self.table = _TABLE if table is None else table
        self.calls: list[str] = []
        self.then: dict[str, list[str]] = {}

    def __call__(self, host: str, *_args: Any) -> list[tuple[Any, ...]]:
        self.calls.append(host)
        answers = (
            self.then.get(host) if len(self.calls) > 1 and host in self.then else None
        )
        answers = answers or self.table.get(host)
        if answers is None:
            raise socket.gaierror(-2, "RESOLVER-SENTINEL")
        return [
            (
                socket.AF_INET6 if ":" in ip else socket.AF_INET,
                socket.SOCK_STREAM,
                6,
                "",
                (ip, 0, 0, 0) if ":" in ip else (ip, 0),
            )
            for ip in answers
        ]


@pytest.fixture
def resolver(monkeypatch: pytest.MonkeyPatch) -> Resolver:
    fake = Resolver()
    monkeypatch.setattr("url_validator.socket.getaddrinfo", fake)
    return fake


@pytest.fixture(autouse=True)
def validator_at_info() -> Iterator[None]:
    """As the entrypoint does: ``url_validator``'s URL-bearing debug line stays off."""
    log = logging.getLogger("url_validator")
    before = log.level
    log.setLevel(logging.INFO)
    yield
    log.setLevel(before)


def _config(
    allowlist: str | None = "example.com",
    *,
    blocked: tuple[str, ...] = (),
    bounds: Bounds | None = None,
) -> ProxyConfig:
    return ProxyConfig(proxy.parse_allowlist(allowlist), blocked, bounds or Bounds())


class Exchange:
    def __init__(self, writer: FakeWriter) -> None:
        self.writer = writer

    @property
    def response(self) -> bytes:
        return bytes(self.writer.buffer)

    @property
    def status_line(self) -> str:
        return self.response.split(b"\r\n", 1)[0].decode()


async def _drive(
    config: ProxyConfig,
    request: bytes,
    *,
    upstream: Upstream | None = None,
    background: bool = False,
    eof: bool = True,
) -> tuple[Exchange, Upstream]:
    upstream = upstream or Upstream(b"")
    egress = EgressProxy(config, upstream)
    reader = asyncio.StreamReader()
    reader.feed_data(request)
    if eof:
        reader.feed_eof()
    writer = FakeWriter()
    handler = egress.handle_background if background else egress.handle
    await asyncio.wait_for(handler(reader, writer), 5)
    assert writer.closed
    return Exchange(writer), upstream


def _connect(target: str, extra: str = "") -> bytes:
    return f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n{extra}\r\n".encode()


def _records(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [m for name, _level, m in caplog.record_tuples if name == "egress_proxy"]


# ---------------------------------------------------------------------------
# DNS pin and the allow path
# ---------------------------------------------------------------------------


async def test_connect_dials_the_ip_validate_url_returned_never_a_fresh_resolution(
    resolver: Resolver, caplog: pytest.LogCaptureFixture
) -> None:
    resolver.then["example.com"] = ["10.0.0.1"]  # a second lookup would answer private
    caplog.set_level(logging.DEBUG)
    exchange, upstream = await _drive(_config(), _connect("example.com:80"))
    assert upstream.dials == [(_PUBLIC, 80)]
    assert resolver.calls == ["example.com"]
    assert exchange.status_line == "HTTP/1.1 200 Connection Established"
    assert caplog.record_tuples == [
        ("egress_proxy", logging.INFO, f"allow host=example.com ip={_PUBLIC} port=80")
    ]


async def test_a_tunnel_carries_bytes_both_ways_and_half_closes_upstream(
    resolver: Resolver,
) -> None:
    upstream = Upstream(b"HTTP/1.1 204 No Content\r\n\r\n")
    request = _connect("example.com:80") + b"ping"
    exchange, upstream = await _drive(_config(), request, upstream=upstream)
    assert bytes(upstream.writer.buffer) == b"ping"
    assert upstream.writer.eof_written
    assert exchange.response.endswith(b"HTTP/1.1 204 No Content\r\n\r\n")
    assert upstream.writer.closed


async def test_a_trailing_dot_and_case_canonicalise_to_the_allowlisted_name(
    resolver: Resolver, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    _, upstream = await _drive(_config(), _connect("EXAMPLE.com.:80"))
    assert upstream.dials == [(_PUBLIC, 80)]
    assert _records(caplog) == [f"allow host=example.com ip={_PUBLIC} port=80"]


# ---------------------------------------------------------------------------
# Refusal classes, mapped by exception type
# ---------------------------------------------------------------------------

_ALLOW_ALL = ",".join((*_TABLE, "nxdomain.example"))


@pytest.mark.parametrize(
    ("target", "reason"),
    [
        ("internal.example:443", "private_ip"),
        ("mixed.example:80", "private_ip"),  # ANY private answer refuses
        ("localhost:80", "private_ip"),
        ("foo.local:80", "private_ip"),
        ("169.254.169.254:80", "private_ip"),
        ("127.0.0.1:80", "private_ip"),
        ("[::1]:80", "private_ip"),
        ("[::ffff:127.0.0.1]:80", "private_ip"),
        ("evil.example:80", "blocklisted"),
        ("bücher.example:80", "blocklisted"),  # IDN canonicalises to a blocked name
        ("nxdomain.example:80", "dns_failure"),
        ("example.com:22", "bad_port"),
        ("example.com:8080", "bad_port"),
        ("example.com:0", "bad_port"),
        ("example.com:99999", "bad_port"),
        ("unlisted.example:80", "not_allowlisted"),
        ("a.example.com:80", "not_allowlisted"),  # exact match, not suffix
        ("user@127.0.0.1:80", "bad_request"),
        ("2130706433:80", "bad_request"),
        ("0x7f.1:80", "bad_request"),
        ("example.com", "bad_request"),  # CONNECT needs a port
        ("[::1]x:80", "bad_request"),
        ("example.com:8:0", "bad_request"),
        ("example.com/x:80", "bad_request"),
    ],
)
async def test_each_refused_class_gets_its_closed_token(
    resolver: Resolver, caplog: pytest.LogCaptureFixture, target: str, reason: str
) -> None:
    caplog.set_level(logging.DEBUG)
    config = _config(_ALLOW_ALL, blocked=("evil.example", "xn--bcher-kva.example"))
    exchange, upstream = await _drive(config, _connect(target))
    assert upstream.dials == []
    assert _records(caplog) == [f"refuse reason={reason}"]
    assert f"X-Egress-Refused: {reason}".encode() in exchange.response
    assert not exchange.response.startswith(b"HTTP/1.1 200")


async def test_a_name_off_the_allowlist_is_never_resolved(resolver: Resolver) -> None:
    await _drive(_config(), _connect("unlisted.example:80"))
    assert resolver.calls == []


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        "   ",
        ",",
        "a.example,,b.example",
        ".example.com",
        "*.example.com",
        "ex ample.com",
        "a_b.example",
    ],
)
async def test_an_empty_or_unparsable_allowlist_refuses_everything(
    resolver: Resolver, caplog: pytest.LogCaptureFixture, raw: str | None
) -> None:
    assert proxy.parse_allowlist(raw) is None
    caplog.set_level(logging.DEBUG)
    for request in (_connect("example.com:80"), b"garbage\r\n\r\n", b""):
        exchange, upstream = await _drive(_config(raw), request)
        assert upstream.dials == []
        assert b"X-Egress-Refused: allowlist_invalid" in exchange.response
    assert _records(caplog) == ["refuse reason=allowlist_invalid"] * 3
    assert resolver.calls == []


# ---------------------------------------------------------------------------
# TLS first-byte filter
# ---------------------------------------------------------------------------


async def test_a_first_byte_other_than_0x16_is_refused_before_any_upstream_connection(
    resolver: Resolver, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    exchange, upstream = await _drive(
        _config(), _connect("example.com:443") + b"GET / HTTP/1.1\r\n\r\n"
    )
    assert upstream.dials == []
    assert exchange.status_line == "HTTP/1.1 200 Connection Established"
    assert _records(caplog) == ["refuse reason=not_tls"]


async def test_a_tls_shaped_first_byte_is_forwarded_and_counted(
    resolver: Resolver,
) -> None:
    upstream = Upstream(b"\x16server-hello")
    exchange, upstream = await _drive(
        _config(), _connect("example.com:443") + b"\x16\x03\x01hello", upstream=upstream
    )
    assert upstream.dials == [(_PUBLIC, 443)]
    assert bytes(upstream.writer.buffer) == b"\x16\x03\x01hello"
    assert exchange.response.endswith(b"\x16server-hello")


# ---------------------------------------------------------------------------
# Absolute-form HTTP
# ---------------------------------------------------------------------------


async def test_absolute_form_is_rewritten_and_dials_the_pinned_ip(
    resolver: Resolver,
) -> None:
    upstream = Upstream(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
    request = (
        b"GET http://example.com/a/b?q=1#frag HTTP/1.1\r\n"
        b"Host: attacker.example\r\nProxy-Authorization: Basic c2VjcmV0\r\n"
        b"Proxy-Connection: keep-alive\r\nConnection: keep-alive\r\nAccept: */*\r\n\r\n"
    )
    exchange, upstream = await _drive(_config(), request, upstream=upstream)
    assert upstream.dials == [(_PUBLIC, 80)]
    assert bytes(upstream.writer.buffer) == (
        b"GET /a/b?q=1 HTTP/1.1\r\nHost: example.com\r\nAccept: */*\r\n"
        b"Connection: close\r\n\r\n"
    )
    assert exchange.response.startswith(b"HTTP/1.1 200 OK")


@pytest.mark.parametrize(
    ("target", "reason"),
    [
        ("http://internal.example/", "private_ip"),
        ("http://127.0.0.1/", "private_ip"),
        ("http://169.254.169.254/latest/meta-data", "private_ip"),
        ("http://evil.example/", "blocklisted"),
        ("http://unlisted.example/", "not_allowlisted"),
        ("http://a.example.com/", "not_allowlisted"),
        ("http://nxdomain.example/", "dns_failure"),
        ("http://example.com:22/", "bad_port"),
        ("http://example.com:8080/", "bad_port"),
        ("http://example.com:443/", "bad_port"),  # plaintext to 443 is refused
        ("http://user@127.0.0.1/", "bad_request"),
        ("http://2130706433/", "bad_request"),
        ("https://example.com/", "bad_request"),
        ("/origin-form", "bad_request"),
        ("ftp://example.com/", "bad_request"),
    ],
)
async def test_absolute_form_gets_the_same_checks_as_connect(
    resolver: Resolver, caplog: pytest.LogCaptureFixture, target: str, reason: str
) -> None:
    caplog.set_level(logging.DEBUG)
    config = _config(_ALLOW_ALL, blocked=("evil.example",))
    exchange, upstream = await _drive(config, f"GET {target} HTTP/1.1\r\n\r\n".encode())
    assert upstream.dials == []
    assert _records(caplog) == [f"refuse reason={reason}"]
    assert f"X-Egress-Refused: {reason}".encode() in exchange.response


# ---------------------------------------------------------------------------
# Bounds
# ---------------------------------------------------------------------------


def test_the_default_bounds_are_the_ones_recorded_for_t43() -> None:
    bounds = Bounds()
    assert bounds.max_request_line == 8 * 1024
    assert bounds.max_header_bytes == 32 * 1024
    assert bounds.max_header_lines == 100
    assert bounds.connect_timeout == 10
    assert bounds.idle_timeout == 60
    assert bounds.max_lifetime == 600
    assert bounds.max_tunnel_bytes == 64 * 1024 * 1024
    assert bounds.max_connections == 256


async def test_an_oversized_request_line_is_refused(resolver: Resolver) -> None:
    long_target = "example.com:80" + "9" * (8 * 1024)
    exchange, upstream = await _drive(_config(), _connect(long_target))
    assert b"X-Egress-Refused: request_too_large" in exchange.response
    assert upstream.dials == []
    # a request line exactly at the bound is still served; one byte more is not
    prefix, suffix = "GET http://example.com/", " HTTP/1.1\r\n"
    pad = "a" * (8 * 1024 - len(prefix) - len(suffix))
    at_bound = f"{prefix}{pad}{suffix}\r\n".encode()
    assert len(at_bound.split(b"\r\n")[0]) + 2 == 8 * 1024
    _, upstream = await _drive(_config(), at_bound)
    assert upstream.dials == [(_PUBLIC, 80)]
    exchange, upstream = await _drive(_config(), at_bound.replace(b"/aaa", b"/aaaa", 1))
    assert b"X-Egress-Refused: request_too_large" in exchange.response
    assert upstream.dials == []


async def test_a_line_beyond_the_stream_limit_is_refused(resolver: Resolver) -> None:
    reader = asyncio.StreamReader(limit=1024)
    reader.feed_data(b"CONNECT " + b"a" * 4096 + b":80 HTTP/1.1\r\n\r\n")
    reader.feed_eof()
    writer = FakeWriter()
    await EgressProxy(_config(), Upstream()).handle(reader, writer)
    assert b"X-Egress-Refused: request_too_large" in bytes(writer.buffer)


async def test_oversized_header_blocks_and_too_many_header_lines_are_refused(
    resolver: Resolver,
) -> None:
    big = "".join(f"X-{i}: {'v' * 7000}\r\n" for i in range(5))  # ~35 KiB total
    exchange, _ = await _drive(_config(), _connect("example.com:80", big))
    assert b"X-Egress-Refused: request_too_large" in exchange.response
    many = "".join(f"X-{i}: v\r\n" for i in range(101))
    exchange, _ = await _drive(_config(), _connect("example.com:80", many))
    assert b"X-Egress-Refused: request_too_large" in exchange.response
    exactly = "".join(f"X-{i}: v\r\n" for i in range(99))  # plus Host: 100 lines
    exchange, upstream = await _drive(_config(), _connect("example.com:80", exactly))
    assert upstream.dials == [(_PUBLIC, 80)]


async def test_a_connect_that_never_completes_times_out(resolver: Resolver) -> None:
    async def never(_ip: str, _port: int) -> tuple[asyncio.StreamReader, Writer]:
        await asyncio.sleep(3600)
        raise AssertionError

    egress = EgressProxy(_config(bounds=Bounds(connect_timeout=0.05)), never)
    reader = asyncio.StreamReader()
    reader.feed_data(_connect("example.com:80"))
    writer = FakeWriter()
    await egress.handle(reader, writer)
    assert b"X-Egress-Refused: connect_timeout" in bytes(writer.buffer)
    assert b"HTTP/1.1 200" not in bytes(writer.buffer)


async def test_a_refused_connection_is_connect_failed(resolver: Resolver) -> None:
    async def refused(_ip: str, _port: int) -> tuple[asyncio.StreamReader, Writer]:
        raise ConnectionRefusedError("SECRET-OSERROR-TEXT")

    egress = EgressProxy(_config(), refused)
    reader = asyncio.StreamReader()
    reader.feed_data(_connect("example.com:80"))
    writer = FakeWriter()
    await egress.handle(reader, writer)
    assert b"X-Egress-Refused: connect_failed" in bytes(writer.buffer)
    assert b"SECRET-OSERROR-TEXT" not in bytes(writer.buffer)


async def test_a_silent_client_hits_the_idle_timeout_in_the_head_and_in_the_tunnel(
    resolver: Resolver, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    bounds = Bounds(idle_timeout=0.05)
    exchange, _ = await _drive(
        _config(bounds=bounds), b"CONNECT example.com:80 HTTP/1.1\r\n", eof=False
    )
    assert b"X-Egress-Refused: idle_timeout" in exchange.response
    held = Upstream(hold_open=True)
    exchange, _ = await _drive(
        _config(bounds=bounds), _connect("example.com:80"), upstream=held, eof=False
    )
    assert _records(caplog) == [
        "refuse reason=idle_timeout",
        f"allow host=example.com ip={_PUBLIC} port=80",
        "refuse reason=idle_timeout",
    ]


async def test_a_tunnel_past_its_lifetime_is_ended(
    resolver: Resolver, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    bounds = Bounds(max_lifetime=0.1, idle_timeout=30)
    await _drive(
        _config(bounds=bounds),
        _connect("example.com:80"),
        upstream=Upstream(hold_open=True),
        eof=False,
    )
    assert _records(caplog)[-1] == "refuse reason=lifetime_exceeded"


async def test_a_tunnel_past_its_byte_cap_is_ended(
    resolver: Resolver, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    config = _config(bounds=Bounds(max_tunnel_bytes=10))
    _, upstream = await _drive(config, _connect("example.com:80") + b"x" * 11)
    assert (
        bytes(upstream.writer.buffer) == b""
    )  # the chunk that crossed the cap is dropped
    assert _records(caplog)[-1] == "refuse reason=byte_cap"
    caplog.clear()
    _, upstream = await _drive(config, _connect("example.com:80") + b"x" * 10)
    assert bytes(upstream.writer.buffer) == b"x" * 10  # exactly at the cap is allowed
    assert _records(caplog) == [f"allow host=example.com ip={_PUBLIC} port=80"]


async def test_connections_beyond_the_limit_are_refused_busy(
    resolver: Resolver, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    held = Upstream(hold_open=True)
    egress = EgressProxy(_config(bounds=Bounds(max_connections=1)), held)
    first_reader = asyncio.StreamReader()
    first_reader.feed_data(_connect("example.com:80"))
    first = asyncio.create_task(egress.handle(first_reader, FakeWriter()))
    while egress.active_connections < 1 or not held.dials:
        await asyncio.sleep(0.01)
    second_reader = asyncio.StreamReader()
    second_reader.feed_data(_connect("example.com:80"))
    second_writer = FakeWriter()
    await egress.handle(second_reader, second_writer)
    assert b"X-Egress-Refused: busy" in bytes(second_writer.buffer)
    assert second_writer.closed
    first_reader.feed_eof()
    held.reader.feed_eof()
    await asyncio.wait_for(first, 5)
    assert egress.active_connections == 0
    assert _records(caplog) == [
        f"allow host=example.com ip={_PUBLIC} port=80",
        "refuse reason=busy",
    ]


# ---------------------------------------------------------------------------
# Nothing sensitive is logged or returned
# ---------------------------------------------------------------------------

_SENTINELS = (
    "SECRET-PATH",
    "SECRET-QUERY",
    "SECRET-CREDENTIAL",
    "RESOLVER-SENTINEL",
    "SECRET-OSERROR-TEXT",
)


@pytest.mark.parametrize(
    "host", ["example.com", "nxdomain.example", "internal.example"]
)
async def test_no_url_header_or_exception_text_reaches_any_log_record_or_response(
    resolver: Resolver, caplog: pytest.LogCaptureFixture, host: str
) -> None:
    caplog.set_level(logging.DEBUG)  # root, DEBUG: url_validator's own line is included
    logging.getLogger("url_validator").setLevel(logging.DEBUG)
    request = (
        f"GET http://{host}/SECRET-PATH?token=SECRET-QUERY HTTP/1.1\r\n"
        "Proxy-Authorization: Basic SECRET-CREDENTIAL\r\n\r\n"
    ).encode()
    allow = "example.com,nxdomain.example,internal.example"
    exchange, upstream = await _drive(_config(allow), request)
    rendered = [record.getMessage() for record in caplog.records]
    for sentinel in _SENTINELS:
        assert sentinel not in caplog.text
        assert all(sentinel not in message for message in rendered)
        assert sentinel.encode() not in exchange.response
    assert all(record.exc_info is None for record in caplog.records)
    # url_validator's debug line (when it fires) is path-free: scheme://host:port/ only
    assert all("/SECRET" not in message for message in rendered)
    if host != "example.com":
        assert upstream.dials == []


async def test_only_closed_vocabulary_lines_come_from_the_proxy(
    resolver: Resolver, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    request = (
        b"GET http://nxdomain.example/SECRET-PATH HTTP/1.1\r\n"
        b"Proxy-Authorization: x SECRET-CREDENTIAL\r\n\r\n"
    )
    await _drive(_config("nxdomain.example"), request)
    assert caplog.record_tuples == [
        ("egress_proxy", logging.INFO, "refuse reason=dns_failure")
    ]


def test_every_token_the_proxy_can_emit_is_in_the_closed_set() -> None:
    spec_tokens = {
        "private_ip", "blocklisted", "dns_failure", "bad_request", "not_allowlisted",
        "allowlist_invalid", "bad_port", "not_tls", "background", "request_too_large",
        "connect_timeout", "idle_timeout", "lifetime_exceeded", "byte_cap", "busy",
    }  # fmt: skip
    assert spec_tokens <= REFUSE_REASONS
    assert isinstance(REFUSE_REASONS, frozenset)
    assert proxy.Refusal("not-a-token").reason == "internal_error"


async def test_an_unexpected_validator_failure_is_an_internal_error_with_no_text(
    resolver: Resolver,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def boom(*_args: object, **_kwargs: object) -> tuple[str, str]:
        raise RuntimeError("SECRET-PATH")

    monkeypatch.setattr("url_validator.validate_url", boom)
    caplog.set_level(logging.DEBUG)
    exchange, _ = await _drive(_config(), _connect("example.com:80"))
    assert caplog.record_tuples == [
        ("egress_proxy", logging.INFO, "refuse reason=internal_error")
    ]
    assert b"SECRET-PATH" not in exchange.response


# ---------------------------------------------------------------------------
# Listeners
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        "0.0.0.0:3128",
        "[::]:3128",
        ":3128",
        "proxy:3128",
        "10.0.0.2",
        "10.0.0.2:x",
        "10.0.0.2:70000",
        "",
    ],
)
def test_a_bind_must_name_one_interface_address(raw: str) -> None:
    with pytest.raises(ConfigError):
        proxy.parse_bind(raw)


def test_binds_parse_for_v4_and_v6() -> None:
    assert proxy.parse_bind("10.20.0.2:3128") == ("10.20.0.2", 3128)
    assert proxy.parse_bind("[fd00::2]:3128") == ("fd00::2", 3128)


def test_listeners_come_from_the_four_environment_names() -> None:
    env = {
        "SPIKE_PROXY_BIND": "10.20.0.2:3128",
        "SPIKE_PROXY_SOCKET": "/run/proxy/p.sock",
        "SPIKE_PROXY_BACKGROUND_BIND": "10.20.0.2:3129",
        "SPIKE_PROXY_BACKGROUND_SOCKET": "/run/proxy/bg.sock",
    }
    assert proxy.listeners_from_env(env) == Listeners(
        ("10.20.0.2", 3128),
        "/run/proxy/p.sock",
        ("10.20.0.2", 3129),
        "/run/proxy/bg.sock",
    )
    assert not proxy.listeners_from_env({}).any()
    assert proxy.config_from_env({"SPIKE_ALLOWLIST": "Example.COM"}).allowlist == (
        "example.com",
    )
    assert proxy.config_from_env({}).allowlist is None
    with pytest.raises(ConfigError):
        proxy.config_from_env(
            {"SPIKE_ALLOWLIST": "a.example", "SPIKE_BLOCKED_DOMAINS": "a b"}
        )


async def test_the_tcp_listener_binds_only_the_configured_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Any, ...]] = []

    async def fake_start_server(handler: object, *args: Any, **kwargs: Any) -> object:
        calls.append((handler, args, kwargs))
        return object()

    monkeypatch.setattr(asyncio, "start_server", fake_start_server)
    egress = EgressProxy(_config())
    servers = await proxy.start_listeners(
        egress, Listeners(tcp=("10.20.0.2", 3128), background_tcp=("10.20.0.2", 3129))
    )
    assert len(servers) == 2
    (main_call, background_call) = calls
    assert main_call[0] == egress.handle
    assert (main_call[2]["host"], main_call[2]["port"]) == ("10.20.0.2", 3128)
    assert background_call[0] == egress.handle_background
    assert (background_call[2]["host"], background_call[2]["port"]) == (
        "10.20.0.2",
        3129,
    )
    assert all(call[2]["host"] not in ("0.0.0.0", "::", "") for call in calls)
    calls.clear()
    assert await proxy.start_listeners(egress, Listeners()) == []
    assert calls == []


@pytest.fixture
def short_dir() -> Iterator[Path]:
    # AF_UNIX paths are short (104 bytes on macOS); pytest's tmp_path is not.
    path = Path(tempfile.mkdtemp(prefix="egp", dir="/tmp"))
    yield path
    shutil.rmtree(path, ignore_errors=True)


async def test_the_unix_listener_serves_the_same_handler_and_background_refuses_all(
    resolver: Resolver, short_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    upstream = Upstream(b"pong")
    egress = EgressProxy(_config(), upstream)
    main_path, background_path = str(short_dir / "p.sock"), str(short_dir / "b.sock")
    servers = await proxy.start_listeners(
        egress, Listeners(unix=main_path, background_unix=background_path)
    )
    caplog.set_level(logging.DEBUG)
    try:
        reader, writer = await asyncio.open_unix_connection(main_path)
        writer.write(_connect("example.com:80") + b"ping")
        await writer.drain()
        writer.write_eof()
        received = await asyncio.wait_for(reader.read(), 5)
        writer.close()
        assert received.startswith(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        assert received.endswith(b"pong")
        assert upstream.dials == [(_PUBLIC, 80)]

        for request in (
            _connect("example.com:80"),
            b"GET http://example.com/ HTTP/1.1\r\n\r\n",
        ):
            reader, writer = await asyncio.open_unix_connection(background_path)
            writer.write(request)
            await writer.drain()
            refused = await asyncio.wait_for(reader.read(), 5)
            writer.close()
            assert b"X-Egress-Refused: background" in refused
        assert upstream.dials == [
            (_PUBLIC, 80)
        ]  # the background listener never dialled
    finally:
        for server in servers:
            server.close()
            await server.wait_closed()
    assert _records(caplog) == [
        f"allow host=example.com ip={_PUBLIC} port=80",
        "refuse reason=background host=example.com",
        "refuse reason=background host=example.com",
    ]


async def test_a_stale_socket_file_is_replaced_but_a_regular_file_is_never_unlinked(
    short_dir: Path,
) -> None:
    stale = short_dir / "s.sock"
    first = await proxy.start_listeners(
        EgressProxy(_config()), Listeners(unix=str(stale))
    )
    first[0].close()
    await first[0].wait_closed()
    assert stale.exists()
    again = await proxy.start_listeners(
        EgressProxy(_config()), Listeners(unix=str(stale))
    )
    again[0].close()
    await again[0].wait_closed()
    regular = short_dir / "keep"
    regular.write_text("data")
    with pytest.raises(ConfigError):
        await proxy.start_listeners(
            EgressProxy(_config()), Listeners(unix=str(regular))
        )
    assert regular.read_text() == "data"


@pytest.mark.parametrize(
    ("request_bytes", "logged"),
    [
        (_connect("Example.COM.:443"), "refuse reason=background host=example.com"),
        (_connect("[::1]:80"), "refuse reason=background host=::1"),
        (
            b"GET http://evil.example:80/p?q=SECRET-QUERY HTTP/1.1\r\n\r\n",
            "refuse reason=background host=evil.example",
        ),
        (b"GET http://user@host/ HTTP/1.1\r\n\r\n", "refuse reason=background"),
        (b"garbage\r\n", "refuse reason=background"),
    ],
)
async def test_the_background_handler_refuses_everything_and_logs_the_canonical_host(
    resolver: Resolver,
    caplog: pytest.LogCaptureFixture,
    request_bytes: bytes,
    logged: str,
) -> None:
    caplog.set_level(logging.DEBUG)
    exchange, upstream = await _drive(_config(), request_bytes, background=True)
    assert upstream.dials == []
    assert resolver.calls == []
    assert b"X-Egress-Refused: background" in exchange.response
    assert caplog.record_tuples == [("egress_proxy", logging.INFO, logged)]
    assert "SECRET-QUERY" not in caplog.text


async def test_the_background_listener_refuses_even_with_an_invalid_allowlist(
    resolver: Resolver,
) -> None:
    exchange, _ = await _drive(
        _config(None), _connect("example.com:80"), background=True
    )
    assert b"X-Egress-Refused: background" in exchange.response


# ---------------------------------------------------------------------------
# The proxy image
# ---------------------------------------------------------------------------


def _locked_idna() -> tuple[str, set[str]]:
    lock = tomllib.loads((_REPO_ROOT / "uv.lock").read_text())
    (package,) = (p for p in lock["package"] if p["name"] == "idna")
    hashes = {package["sdist"]["hash"]} | {w["hash"] for w in package["wheels"]}
    return package["version"], hashes


def test_the_proxy_image_installs_idna_at_the_locked_version_with_its_hashes() -> None:
    version, hashes = _locked_idna()
    requirements = (
        _REPO_ROOT / "spikes/browser_egress/proxy.requirements.txt"
    ).read_text()
    assert f"idna=={version}" in requirements
    assert {
        line.split("--hash=")[1].split()[0]
        for line in requirements.splitlines()
        if "--hash=" in line
    } == hashes


def test_the_proxy_dockerfile_is_pinned_unprivileged_and_takes_no_arguments() -> None:
    text = (_REPO_ROOT / "spikes/browser_egress/proxy.Dockerfile").read_text()
    lines = [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.startswith("#")
    ]
    root_from = next(
        line
        for line in (_REPO_ROOT / "Dockerfile").read_text().splitlines()
        if line.startswith("FROM python:3.12-slim@sha256:")
    )
    assert lines[0] == root_from
    assert not [line for line in lines if line.split()[0].upper() == "ARG"]
    assert "--require-hashes" in text
    copies = [line.split()[1:] for line in lines if line.upper().startswith("COPY")]
    # sessions.py rides on the multi-line COPY of the two package __init__ files
    assert sorted(c[0] for c in copies) == [
        "spikes/__init__.py",
        "spikes/browser_egress/__init__.py",
        "spikes/browser_egress/proxy.py",
        "spikes/browser_egress/proxy.requirements.txt",
        "url_validator.py",
    ]
    assert "spikes/browser_egress/sessions.py" in text
    user = [line.split()[1] for line in lines if line.upper().startswith("USER")]
    assert user and user[-1] not in ("root", "0")


def test_the_log_file_holds_only_the_proxy_vocabulary(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "proxy.log"
    before = list(proxy.logger.handlers)
    caplog.set_level(logging.INFO)
    try:
        proxy.add_log_file(str(path))
        logging.getLogger("url_validator").warning("SENTINEL-OTHER-LOGGER")
        proxy.logger.info("refuse reason=%s", "bad_port")
    finally:
        for handler in [h for h in proxy.logger.handlers if h not in before]:
            proxy.logger.removeHandler(handler)
            handler.close()
    assert path.read_text().endswith(" refuse reason=bad_port\n")
    assert "SENTINEL" not in path.read_text()
