"""Connection caps, refusal-counter parity and the closed log vocabulary."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import dataclasses
import io
import logging
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from egress.auth import NoSessionAuthenticator, Refusal, SessionContext
from egress.bounds import Bounds
from egress.logs import LOG_FORMATS, configure_logging
from egress.resolve import Resolver
from egress.server import EgressServer, OpenUpstream
from egress.tokens import REFUSAL_TOKENS
from egress.types import INVALID, Pinned
from tests.egress_helpers import (
    AllowAllAuthenticator,
    default_egress_config,
    make_server,
    stub_resolver,
)
from tests.test_egress_server import SENTINEL, running, until
from tests.test_egress_tunnel import (
    TLS_HEAD,
    FakeUpstream,
    Pair,
    connect,
    established,
    open_client,
)

_ROOT = Path(__file__).resolve().parent.parent
PLAIN_OK = b"GET http://a.example/x HTTP/1.1\r\nHost: a.example\r\n\r\n"
RESPONSE = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"


@pytest.fixture(autouse=True)
def info_level(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)


async def open_background(server: EgressServer) -> Pair:
    return await asyncio.open_unix_connection(
        server.listener_config.background_socket_path
    )


async def head_of(reader: asyncio.StreamReader) -> bytes:
    return await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)


async def read_to_end(reader: asyncio.StreamReader) -> bytes:
    with contextlib.suppress(OSError, asyncio.IncompleteReadError):
        return await asyncio.wait_for(reader.read(-1), 5)
    return b""


# -- the two caps ------------------------------------------------------------


async def test_a_fifth_unfinished_head_is_busy_and_a_freed_slot_is_reusable(
    short_socket_dir: Path,
) -> None:
    server = make_server(
        short_socket_dir, bounds=Bounds(max_pending=4, header_timeout=0.6)
    )
    async with running(server):
        parked = [await open_client(server) for _ in range(4)]
        await until(lambda: server.metrics.active["pending"] == 4)
        reader, writer = await open_client(server)
        t0 = time.monotonic()
        head = await head_of(reader)
        assert time.monotonic() - t0 < 0.1
        writer.close()
        assert head.startswith(b"HTTP/1.1 503 ")
        assert b"X-Egress-Refused: busy\r\n" in head
        assert server.metrics.refusals["busy"] == 1
        # The parked heads time out, which frees every slot.
        for p_reader, _ in parked:
            assert b"X-Egress-Refused: header_timeout\r\n" in await head_of(p_reader)
        await until(lambda: server.metrics.active["pending"] == 0)
        again, again_writer = await open_client(server)
        again_writer.write(PLAIN_OK)
        assert (await head_of(again)).startswith(b"HTTP/1.1 502 ")
        again_writer.close()
        for _, p_writer in parked:
            p_writer.close()
        await until(lambda: not server.tracked_handles())
    assert server.metrics.refusals["busy"] == 1


async def test_a_completed_head_frees_its_pending_slot_for_the_next(
    short_socket_dir: Path,
) -> None:
    fake = FakeUpstream()
    server = make_server(
        short_socket_dir,
        bounds=Bounds(max_pending=1, max_connections=8),
        open_upstream=fake,
    )
    async with running(server):
        reader, writer = await open_client(server)
        writer.write(connect())
        await established(reader)  # authenticated: the pending slot is free
        assert server.metrics.active == {"open": 1, "pending": 0}
        r2, w2 = await open_client(server)
        w2.write(connect())
        await established(r2)
        assert server.metrics.refusals["busy"] == 0
        writer.close()
        w2.close()
        await until(lambda: not server.tracked_handles())
    assert server.metrics.active == {"open": 0, "pending": 0}


async def test_background_connections_share_the_pending_cap(
    short_socket_dir: Path,
) -> None:
    server = make_server(short_socket_dir, bounds=Bounds(max_pending=1))
    async with running(server):
        parked = await open_client(server)
        await until(lambda: server.metrics.active["pending"] == 1)
        reader, writer = await open_background(server)
        head = await head_of(reader)
        writer.close()
        parked[1].close()
        await until(lambda: not server.tracked_handles())
    assert b"X-Egress-Refused: busy\r\n" in head
    assert server.metrics.refusals["busy"] == 1
    assert server.metrics.active["pending"] == 0


async def test_a_fifth_authenticated_request_is_busy_until_one_closes(
    short_socket_dir: Path,
) -> None:
    fake = FakeUpstream()
    server = make_server(
        short_socket_dir,
        bounds=Bounds(max_connections=4, max_pending=16),
        open_upstream=fake,
    )
    async with running(server):
        tunnels: list[Pair] = []
        for _ in range(4):
            reader, writer = await open_client(server)
            writer.write(connect())
            await established(reader)
            tunnels.append((reader, writer))
        assert server.metrics.active["open"] == 4
        reader, writer = await open_client(server)
        writer.write(connect())
        t0 = time.monotonic()
        head = await head_of(reader)
        assert time.monotonic() - t0 < 0.5
        writer.close()
        assert head.startswith(b"HTTP/1.1 503 ")
        assert b"X-Egress-Refused: busy\r\n" in head
        assert server.metrics.refusals["busy"] == 1
        assert len(fake.pins) == 4  # the refused one never dialled
        tunnels[0][1].close()
        await until(lambda: server.metrics.active["open"] == 3)
        reader, writer = await open_client(server)
        writer.write(connect())
        assert (await established(reader)).startswith(b"HTTP/1.1 200 ")
        writer.close()
        for _, tunnel_writer in tunnels:
            tunnel_writer.close()
        await until(lambda: not server.tracked_handles())
    assert server.metrics.refusals["busy"] == 1
    assert server.metrics.active == {"open": 0, "pending": 0}


# -- every refusal token is counted exactly once -----------------------------

Hook = Callable[[EgressServer], Awaitable[list[Pair]]]


class _Raising:
    def authenticate(
        self, headers: Sequence[tuple[str, str]]
    ) -> SessionContext | Refusal:
        del headers
        raise ValueError(SENTINEL)


class _Refusing:
    def __init__(self, refusal: Refusal) -> None:
        self._refusal = refusal

    def authenticate(
        self, headers: Sequence[tuple[str, str]]
    ) -> SessionContext | Refusal:
        del headers
        return self._refusal


async def _refusing_dial(pin: Pinned, *, timeout: float) -> Pair:
    del pin, timeout
    raise TimeoutError


async def _failing_dial(pin: Pinned, *, timeout: float) -> Pair:
    del pin, timeout
    raise ConnectionRefusedError


def _slow_lookup(host: str, port: int) -> list[tuple[str, int]]:
    del host, port
    time.sleep(0.5)
    return [("93.184.216.34", 0)]


def _failing_lookup(host: str, port: int) -> list[tuple[str, int]]:
    del host, port
    raise OSError("nxdomain")


async def _park_one(server: EgressServer) -> list[Pair]:
    parked = await open_client(server)
    await until(lambda: server.metrics.active["pending"] == 1)
    return [parked]


@dataclass
class Trigger:
    """How to make a token happen, and how many connections stay parked."""

    send: bytes = b""
    config: dict[str, Any] = field(default_factory=lambda: {})
    bounds: Bounds = field(default_factory=Bounds)
    address: str | None = None
    lookup: Callable[[str, int], list[tuple[str, int]]] | None = None
    authenticator: Any = None
    dial: OpenUpstream | None = None
    background: bool = False
    before: Hook | None = None
    parked: int = 0
    reads: bool = True
    after: Callable[[FakeUpstream, Pair], Awaitable[None]] | None = None


def _decision(address: str | None = None, **config: Any) -> Trigger:
    return Trigger(send=connect(), config=config, address=address)


async def _flood(fake: FakeUpstream, client: Pair) -> None:
    del client
    await until(lambda: bool(fake.peers))
    up_writer = fake.peers[0][1]
    with contextlib.suppress(OSError):
        for _ in range(200):
            up_writer.write(b"z" * 65536)
            await up_writer.drain()


_TUNNEL = connect()


def _switches(**kw: bool) -> dict[str, Any]:
    return {"switches": dataclasses.replace(default_egress_config().switches, **kw)}


TRIGGERS: dict[str, Trigger] = {
    "allowlist_invalid": _decision(hosts=INVALID),
    "ports_invalid": _decision(ports=INVALID),
    "bad_port": Trigger(send=connect("a.example", 8443)),
    "bad_host": Trigger(send=connect("ex!ample.example", 443)),
    "denied_host": _decision(denied=("a.example",)),
    "not_allowlisted": _decision(hosts=("only.example",)),
    "dns_timeout": Trigger(
        send=connect(), config={"dns_timeout": 0.1}, lookup=_slow_lookup
    ),
    "dns_failure": Trigger(send=connect(), lookup=_failing_lookup),
    "address_metadata": _decision("169.254.169.254"),
    "address_unspecified": _decision("0.0.0.0"),
    "address_multicast": _decision("224.0.0.1"),
    "address_reserved": _decision("240.0.0.1"),
    "address_loopback": _decision("127.0.0.1"),
    "address_link_local": _decision("169.254.1.1"),
    "address_private": _decision("10.0.0.1", **_switches(private=False)),
    "internal_error": Trigger(send=connect(), authenticator=_Raising()),
    "bad_request": Trigger(send=b"\x00\x01 garbage\r\n\r\n"),
    "use_connect": Trigger(
        send=b"GET https://a.example/ HTTP/1.1\r\nHost: a.example\r\n\r\n"
    ),
    "request_too_large": Trigger(
        send=b"GET http://a.example/" + b"x" * 9000 + b" HTTP/1.1\r\n\r\n"
    ),
    "header_timeout": Trigger(send=b"CONNECT a.exa", bounds=Bounds(header_timeout=0.2)),
    "busy": Trigger(
        send=PLAIN_OK, bounds=Bounds(max_pending=1), before=_park_one, parked=1
    ),
    "background": Trigger(send=PLAIN_OK, background=True),
    "no_session": Trigger(send=connect(), authenticator=NoSessionAuthenticator()),
    "session_closed": Trigger(
        send=connect(), authenticator=_Refusing(Refusal("session_closed", 403))
    ),
    "session_busy": Trigger(
        send=connect(), authenticator=_Refusing(Refusal("session_busy", 503))
    ),
    "connect_timeout": Trigger(send=connect(), dial=_refusing_dial),
    "connect_failed": Trigger(send=connect(), dial=_failing_dial),
    "not_tls": Trigger(send=_TUNNEL + b"GET / HTTP/1.1\r\n"),
    "byte_cap": Trigger(
        send=_TUNNEL + TLS_HEAD + b"x" * 200, bounds=Bounds(max_tunnel_bytes=8)
    ),
    "idle_timeout": Trigger(send=_TUNNEL + TLS_HEAD, bounds=Bounds(idle_timeout=0.3)),
    "lifetime_exceeded": Trigger(
        send=_TUNNEL + TLS_HEAD, bounds=Bounds(idle_timeout=5, max_lifetime=0.3)
    ),
    "slow_reader": Trigger(
        send=_TUNNEL + TLS_HEAD,
        bounds=Bounds(idle_timeout=0.3, max_tunnel_bytes=1 << 30),
        reads=False,
        after=_flood,
    ),
}


def test_every_token_has_a_trigger() -> None:
    assert set(TRIGGERS) == set(REFUSAL_TOKENS)


@pytest.mark.parametrize("token", REFUSAL_TOKENS)
async def test_each_trigger_changes_refusals_by_exactly_its_token(
    token: str, short_socket_dir: Path
) -> None:
    trig = TRIGGERS[token]
    fake = FakeUpstream()
    resolver = (
        Resolver(trig.lookup, max_concurrency=2)
        if trig.lookup is not None
        else stub_resolver(trig.address or "93.184.216.34")
    )
    server = make_server(
        short_socket_dir,
        egress=dataclasses.replace(default_egress_config(), **trig.config),
        bounds=trig.bounds,
        authenticator=trig.authenticator or AllowAllAuthenticator(),
        open_upstream=trig.dial or fake,
        resolver=resolver,
    )
    async with running(server):
        parked = await trig.before(server) if trig.before is not None else []
        before = server.metrics.snapshot()["refusals"]
        client = (
            await open_background(server)
            if trig.background
            else await open_client(server)
        )
        client[1].write(trig.send)
        if trig.after is not None:
            await trig.after(fake, client)
        if trig.reads:
            await read_to_end(client[0])
        await until(lambda: len(server.tracked_handles()) <= trig.parked)
        client[1].close()
        after = server.metrics.snapshot()["refusals"]
        for _, parked_writer in parked:
            parked_writer.close()
    delta = {k: after[k] - before[k] for k in after if after[k] != before[k]}
    assert delta == {token: 1}


# -- no browsing content in any log line --------------------------------------


class _MixAuthenticator:
    """Allows everyone, but challenges a request that offers credentials."""

    def __init__(self) -> None:
        self.allow = AllowAllAuthenticator()

    def authenticate(
        self, headers: Sequence[tuple[str, str]]
    ) -> SessionContext | Refusal:
        if any(name.lower() == "proxy-authorization" for name, _ in headers):
            return Refusal("no_session", 407, challenge=True)
        return self.allow.authenticate(headers)


async def test_a_request_mix_with_sentinels_leaves_none_in_the_log(
    short_socket_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    restore_logging: None,
) -> None:
    stderr = io.StringIO()
    monkeypatch.setattr(sys, "stderr", stderr)
    configure_logging()
    fake = FakeUpstream()
    server = make_server(
        short_socket_dir, authenticator=_MixAuthenticator(), open_upstream=fake
    )
    s = SENTINEL
    mix: list[tuple[bool, bytes]] = [
        (False, connect(f"{s}.example", 8443)),
        (False, f"GET http://{s}.example:8443/{s}p?q={s} HTTP/1.1\r\n\r\n".encode()),
        (False, f"BOGUS {s} HTTP/9.9\r\nX: {s}\r\n\r\n".encode()),
        (False, f"GET https://{s}.example/{s} HTTP/1.1\r\n\r\n".encode()),
        (True, f"GET http://{s}.example/{s}?q={s} HTTP/1.1\r\n\r\n".encode()),
        (
            False,
            (
                f"GET http://a.example/{s}?q={s} HTTP/1.1\r\n"
                f"Proxy-Authorization: Basic {s}\r\nX-Hdr: {s}\r\n\r\n"
            ).encode(),
        ),
        (
            False,
            (
                f"CONNECT a.example:443 HTTP/1.1\r\nProxy-Authorization: {s}\r\n\r\n"
            ).encode(),
        ),
    ]
    async with running(server):
        for background, data in mix:
            reader, writer = await (
                open_background(server) if background else open_client(server)
            )
            writer.write(data)
            await head_of(reader)
            writer.close()
        # An allowed plain request, with sentinels everywhere but its host.
        reader, writer = await open_client(server)
        writer.write(
            (
                f"GET http://a.example/{s}path?q={s} HTTP/1.1\r\n"
                f"Host: a.example\r\nX-Hdr: {s}\r\n\r\n"
            ).encode()
        )
        await until(lambda: bool(fake.peers))
        up_writer = fake.peers[0][1]
        up_writer.write(RESPONSE)
        await up_writer.drain()
        up_writer.close()
        await read_to_end(reader)
        writer.close()
        await until(lambda: not server.tracked_handles())
    out = stderr.getvalue()
    assert SENTINEL not in out
    assert "allow session=" in out
    assert "refuse reason=bad_port" in out
    assert "challenge reason=no_session" in out


# -- the log vocabulary is closed ---------------------------------------------

_LOG_METHODS = frozenset({"debug", "info", "warning", "error", "critical", "exception"})
_LOGGER_NAMES = frozenset({"_log", "log", "logger", "LOGGER", "LOG"})
# Every argument expression a log call may interpolate, each of which is a
# closed value: a token, a session id, a canonical host, an IP, a port, a kind,
# an exception's type name, or a count.
_CLOSED_ARGUMENTS = frozenset(
    {
        "line",  # egress_started: built from switch states and counts only
        "reason",  # a refusal token
        "token",  # a refusal token
        "key",  # an outcome key
        "kind",  # an exception type name, or "none"
        "exc",  # a boot refusal: its str is a closed token, never an input
        "type(exc).__name__",
        "exc_type or 'none'",
        "handle.session_id",
        "handle.session_id or '-'",
        "handle.kind or '-'",
        "allowed.host",
        "pin.ip",
        "pin.port",
        "op",  # a registry operation: register, renew or revoke
        "session_id",  # a 32-hex session id
        "count",  # session_reaped: how many connections were aborted
    }
)


def scan_log_calls(source: str, name: str = "<source>") -> list[str]:
    """Return one message per log call that leaves the closed vocabulary."""
    problems: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in _LOG_METHODS
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in _LOGGER_NAMES
        ):
            continue
        where = f"{name}:{node.lineno}"
        first = node.args[0] if node.args else None
        if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
            problems.append(f"{where}: the format is not a string literal")
            continue
        if not first.value.startswith(LOG_FORMATS):
            problems.append(f"{where}: format outside LOG_FORMATS")
        if node.keywords:
            problems.append(f"{where}: keyword arguments (exc_info, extra, ...)")
        for arg in node.args[1:]:
            text = ast.unparse(arg)
            if text not in _CLOSED_ARGUMENTS:
                problems.append(f"{where}: argument {text!r} is not a closed value")
    return problems


def test_every_log_call_in_egress_stays_in_the_closed_vocabulary() -> None:
    problems: list[str] = []
    sources = sorted((_ROOT / "egress").glob("*.py"))
    assert len(sources) > 10
    calls = 0
    for path in sources:
        text = path.read_text()
        calls += text.count("_log.")
        problems += scan_log_calls(text, path.name)
    assert calls > 10
    assert problems == []


@pytest.mark.parametrize(
    "bad",
    [
        '_log.info("allow session=%s", handle.session_id)\n_log.info("hello")',
        '_log.info("refuse reason=%s", request.path)',
        '_log.info(f"refuse reason={token}")',
        '_log.error("internal_error type=%s", str(exc))',
        '_log.info("refuse reason=%s", token, exc_info=True)',
        'LOGGER.warning("something unlisted %s", token)',
        "_log.info(message)",
    ],
)
def test_the_scan_fails_on_a_bad_fixture(bad: str) -> None:
    assert scan_log_calls(bad)


def test_the_scan_passes_on_a_good_fixture() -> None:
    good = '_log.info("refuse reason=%s session=%s", token, handle.session_id)'
    assert scan_log_calls(good) == []
