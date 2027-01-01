"""CONNECT tunnels over the in-process server and a socketpair fake upstream."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import socket
from pathlib import Path
from typing import Any

import pytest

import egress.server as server_module
from egress.auth import ConnectionHandle, Refusal
from egress.bounds import Bounds
from egress.tunnel import is_tls_record_header
from egress.types import Pinned, Refused
from tests.egress_helpers import (
    PUBLIC_ADDRESS,
    AllowAllAuthenticator,
    AllowAllContext,
    default_egress_config,
    make_server,
)
from tests.test_egress_server import SENTINEL, messages, running, until

TLS_HEAD = b"\x16\x03\x01\x00\x10"
Pair = tuple[asyncio.StreamReader, asyncio.StreamWriter]


def connect(host: str = "a.example", port: int = 443) -> bytes:
    return f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode()


class FakeUpstream:
    """An ``open_upstream`` that hands out one socketpair end per dial."""

    def __init__(self) -> None:
        self.pins: list[Any] = []
        self.peers: list[Pair] = []
        self.order: list[str] = []

    async def __call__(self, pin: Pinned, *, timeout: float) -> Pair:
        del timeout
        self.order.append("dial")
        self.pins.append(pin)
        a, b = socket.socketpair()
        self.peers.append(await asyncio.open_connection(sock=b))
        return await asyncio.open_connection(sock=a)


async def open_client(server: Any) -> Pair:
    return await asyncio.open_unix_connection(server.listener_config.socket_path)


async def established(reader: asyncio.StreamReader) -> bytes:
    return await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)


@pytest.fixture(autouse=True)
def info_level(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)


def test_tls_record_header_rules() -> None:
    assert is_tls_record_header(TLS_HEAD)
    assert is_tls_record_header(b"\x16\x03\x00\x00\x01")
    assert is_tls_record_header(b"\x16\x03\x04\x48\x00")
    assert not is_tls_record_header(b"\x16\x03\x05\x00\x10")
    assert not is_tls_record_header(b"\x17\x03\x01\x00\x10")
    assert not is_tls_record_header(b"\x16\x02\x01\x00\x10")
    assert not is_tls_record_header(b"\x16\x03\x01\x00\x00")
    assert not is_tls_record_header(b"\x16\x03\x01\x48\x01")
    assert not is_tls_record_header(b"GET /")  # five bytes, not a record
    assert not is_tls_record_header(b"\x16\x03\x01\x00")


async def test_connect_tunnels_both_ways_to_the_pinned_address(
    short_socket_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fake = FakeUpstream()
    allow = AllowAllAuthenticator()
    server = make_server(short_socket_dir, authenticator=allow, open_upstream=fake)
    async with running(server):
        reader, writer = await open_client(server)
        writer.write(connect())
        assert (await established(reader)).startswith(
            b"HTTP/1.1 200 Connection Established\r\n"
        )
        writer.write(TLS_HEAD + b"hello")
        up_reader, up_writer = fake.peers[0]
        got = await asyncio.wait_for(up_reader.readexactly(10), 5)
        assert got == TLS_HEAD + b"hello"
        up_writer.write(b"world")
        assert await asyncio.wait_for(reader.readexactly(5), 5) == b"world"
        writer.close()
        up_writer.close()
        await until(lambda: not server.tracked_handles())
    (pin,) = fake.pins
    assert isinstance(pin, Pinned)
    assert str(pin.ip) == PUBLIC_ADDRESS
    assert pin.port == 443
    assert server.metrics.bytes["upstream"] == 10
    assert server.metrics.bytes["downstream"] == 5
    allows = [m for m in messages(caplog) if m.startswith("allow ")]
    assert allows == [
        f"allow session=s-test host=a.example ip={PUBLIC_ADDRESS} port=443 kind=connect"
    ]


async def test_a_refused_decision_never_dials(
    short_socket_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fake = FakeUpstream()
    cfg = dataclasses.replace(default_egress_config(), ports=frozenset({443}))
    server = make_server(short_socket_dir, egress=cfg, open_upstream=fake)
    async with running(server):
        reader, writer = await open_client(server)
        writer.write(connect(f"{SENTINEL}.example", 8443))
        head = await established(reader)
        writer.close()
    assert head.startswith(b"HTTP/1.1 403 ")
    assert b"X-Egress-Refused: bad_port\r\n" in head
    assert fake.pins == []
    assert "refuse reason=bad_port session=s-test" in messages(caplog)
    assert SENTINEL not in caplog.text


async def test_decide_internal_error_is_500_once(
    short_socket_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = FakeUpstream()

    async def broken(*args: object, **kwargs: object) -> Refused:
        return Refused("internal_error", exc_type="KeyError")

    monkeypatch.setattr(server_module, "decide", broken)
    server = make_server(short_socket_dir, open_upstream=fake)
    async with running(server):
        reader, writer = await open_client(server)
        writer.write(connect())
        head = await established(reader)
        writer.close()
    assert head.startswith(b"HTTP/1.1 500 ")
    assert b"X-Egress-Refused: internal_error\r\n" in head
    assert messages(caplog).count("internal_error type=KeyError") == 1
    assert not [m for m in messages(caplog) if m.startswith("refuse reason")]
    assert server.metrics.refusals["internal_error"] == 1
    assert fake.pins == []


@pytest.mark.parametrize(
    ("exc", "status", "token"),
    [
        (TimeoutError, b"504", b"connect_timeout"),
        (ConnectionRefusedError, b"502", b"connect_failed"),
    ],
)
async def test_dial_failures_are_client_visible_and_send_no_200(
    short_socket_dir: Path, exc: type[Exception], status: bytes, token: bytes
) -> None:
    async def failing(pin: Pinned, *, timeout: float) -> Pair:
        raise exc

    allow = AllowAllAuthenticator()
    server = make_server(short_socket_dir, authenticator=allow, open_upstream=failing)
    async with running(server):
        reader, writer = await open_client(server)
        writer.write(connect())
        head = await established(reader)
        writer.close()
        await until(lambda: not server.tracked_handles())
    assert head.startswith(b"HTTP/1.1 " + status + b" ")
    assert b"200" not in head.split(b"\r\n")[0]
    assert b"X-Egress-Refused: " + token + b"\r\n" in head
    assert server.metrics.refusals[token.decode()] == 1
    assert allow.context.released == allow.context.admitted


async def _expect_not_tls(
    server: Any, fake: FakeUpstream, caplog: pytest.LogCaptureFixture, data: bytes
) -> None:
    reader, writer = await open_client(server)
    port = 443
    writer.write(connect(port=port))
    await established(reader)
    if data:
        writer.write(data)
    await until(lambda: server.metrics.refusals["not_tls"] == 1)
    tail = await asyncio.wait_for(reader.read(-1), 5)
    assert tail == b""
    up_reader, _ = fake.peers[0]
    assert await asyncio.wait_for(up_reader.read(-1), 5) == b""  # nothing forwarded
    writer.close()
    await until(lambda: not server.tracked_handles())
    assert "close reason=not_tls session=s-test kind=connect" in messages(caplog)


async def test_a_non_tls_first_record_aborts_both_sides(
    short_socket_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fake = FakeUpstream()
    server = make_server(short_socket_dir, open_upstream=fake)
    async with running(server):
        await _expect_not_tls(server, fake, caplog, b"GET / HTTP/1.1\r\n\r\n")


async def test_no_five_bytes_within_the_first_byte_timeout_is_not_tls(
    short_socket_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fake = FakeUpstream()
    server = make_server(
        short_socket_dir, open_upstream=fake, bounds=Bounds(first_byte_timeout=0.2)
    )
    async with running(server):
        await _expect_not_tls(server, fake, caplog, b"\x16\x03")


async def test_a_non_tls_header_on_a_configured_non_80_port(
    short_socket_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fake = FakeUpstream()
    cfg = dataclasses.replace(default_egress_config(), ports=frozenset({80, 8443}))
    server = make_server(short_socket_dir, egress=cfg, open_upstream=fake)
    async with running(server):
        reader, writer = await open_client(server)
        writer.write(connect(port=8443))
        await established(reader)
        writer.write(b"SSH-2.0-x\r\n")
        await until(lambda: server.metrics.refusals["not_tls"] == 1)
        up_reader, _ = fake.peers[0]
        assert await asyncio.wait_for(up_reader.read(-1), 5) == b""
        writer.close()
    assert fake.pins[0].port == 8443


async def test_port_80_connect_tunnels_raw_bytes(short_socket_dir: Path) -> None:
    fake = FakeUpstream()
    server = make_server(short_socket_dir, open_upstream=fake)
    upgrade = b"GET /ws HTTP/1.1\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n"
    async with running(server):
        reader, writer = await open_client(server)
        writer.write(connect(port=80))
        await established(reader)
        writer.write(upgrade)
        up_reader, up_writer = fake.peers[0]
        assert await asyncio.wait_for(up_reader.readexactly(len(upgrade)), 5) == upgrade
        up_writer.write(b"HTTP/1.1 101 Switching Protocols\r\n\r\n")
        got = await asyncio.wait_for(reader.readexactly(35), 5)
        assert got.startswith(b"HTTP/1.1 101")
        writer.close()
        up_writer.close()
    assert server.metrics.refusals["not_tls"] == 0
    assert server.metrics.bytes["upstream"] == len(upgrade)


async def test_admit_precedes_dial_and_release_follows_close(
    short_socket_dir: Path,
) -> None:
    fake = FakeUpstream()

    class Ordered(AllowAllContext):
        def admit(self, handle: ConnectionHandle) -> Refusal | None:
            fake.order.append("admit")
            return super().admit(handle)

    allow = AllowAllAuthenticator()
    allow.context = Ordered()
    server = make_server(short_socket_dir, authenticator=allow, open_upstream=fake)
    async with running(server):
        reader, writer = await open_client(server)
        writer.write(connect())
        await established(reader)
        assert allow.context.released == []
        writer.write(TLS_HEAD)
        _, up_writer = fake.peers[0]
        writer.close()
        up_writer.close()
        await until(lambda: not server.tracked_handles())
    assert fake.order == ["admit", "dial"]
    assert allow.context.admitted == allow.context.released
    assert len(allow.context.released) == 1


async def test_a_refusing_admit_never_dials(
    short_socket_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fake = FakeUpstream()

    class Refusing(AllowAllContext):
        def admit(self, handle: ConnectionHandle) -> Refusal | None:
            del handle
            # spec 3 adds session_closed/session_busy; ``busy`` stands in until then
            return Refusal("busy", 503)

    allow = AllowAllAuthenticator()
    allow.context = Refusing()
    server = make_server(short_socket_dir, authenticator=allow, open_upstream=fake)
    async with running(server):
        reader, writer = await open_client(server)
        writer.write(connect())
        head = await established(reader)
        writer.close()
    assert fake.pins == []
    assert b"X-Egress-Refused: busy\r\n" in head
    assert "refuse reason=busy session=s-test" in messages(caplog)
