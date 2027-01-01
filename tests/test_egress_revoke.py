"""Revoke and lease expiry abort a session's connections, even a stalled one's."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import socket
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any, cast

import pytest

from egress.auth import ConnectionHandle
from egress.registry import RegistryServer
from egress.registry_protocol import MAX_LINE_BYTES
from egress.resolve import Resolver
from egress.session_auth import Reaper, SessionConnections
from egress.sessions import SessionTable
from egress.sockets import bind_unix_socket
from tests.egress_helpers import PUBLIC_ADDRESS, make_server
from tests.test_egress_plain import upstream_head
from tests.test_egress_registry import KEY, START_WALL, STARTED, line
from tests.test_egress_server import exchange, messages, running, until
from tests.test_egress_session_auth import (
    Clock,
    World,
    _policy,
    basic,
    plain_with_auth,
    with_auth,
)
from tests.test_egress_tunnel import FakeUpstream, Pair, established, open_client

GATED_ADDRESS = "93.184.216.35"
PARTIAL = b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\npartial-"


@pytest.fixture(autouse=True)
def info_level(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)


def gated_resolver() -> Resolver:
    """``gated.example`` resolves to the address whose dial waits on the gate."""

    def lookup(host: str, port: int) -> list[tuple[str, int]]:
        return [(GATED_ADDRESS if host == "gated.example" else PUBLIC_ADDRESS, 0)]

    return Resolver(lookup, max_concurrency=2)


class GatedUpstream(FakeUpstream):
    """A fake upstream whose dial to the gated address waits on an event."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()
        self.gated_dials = 0

    async def __call__(self, pin: Any, *, timeout: float) -> Pair:
        if str(pin.ip) == GATED_ADDRESS:
            self.gated_dials += 1
            await self.gate.wait()
        return await super().__call__(pin, timeout=timeout)


def connect_to(host: str, sid: str, secret: str) -> bytes:
    return with_auth(basic(sid, secret)).replace(b"a.example", host.encode())


@contextlib.asynccontextmanager
async def mounted(
    world: World, short_socket_dir: Path
) -> AsyncGenerator[tuple[RegistryServer, Path]]:
    """The registry on the world's table, with ``on_close`` = ``abort_and_wait``."""
    server = RegistryServer(
        world.table,
        KEY,
        on_close=world.auth.connections.abort_and_wait,
        clock_wall=lambda: START_WALL,
        clock_mono=world.clock,
        started_at_wall=STARTED,
        key_path=short_socket_dir / "missing.key",
    )
    path = short_socket_dir / "r.sock"

    async def accept(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        await server.handle_connection(
            reader, writer, ConnectionHandle(writer.transport)
        )

    listener = await asyncio.start_unix_server(
        accept, sock=bind_unix_socket(path), limit=MAX_LINE_BYTES + 2
    )
    try:
        yield server, path
    finally:
        listener.close()
        await server.close()


async def revoke(path: Path, sid: str) -> dict[str, Any]:
    reader, writer = await asyncio.open_unix_connection(path)
    try:
        writer.write(line("revoke", int(START_WALL), id=sid))
        await writer.drain()
        reply = await asyncio.wait_for(reader.readline(), 5)
    finally:
        writer.close()
    return cast(dict[str, Any], json.loads(reply))


async def ends(reader: asyncio.StreamReader) -> None:
    """Read until EOF or a reset; a timeout fails the test."""
    with contextlib.suppress(ConnectionResetError):
        while await asyncio.wait_for(reader.read(1 << 16), 5):
            pass


def assert_fds_released(handles: list[ConnectionHandle]) -> None:
    for handle in handles:
        for transport in (handle._client, handle._upstream):
            if transport is None:
                continue
            sock = transport.get_extra_info("socket")
            assert sock.fileno() == -1


async def open_tunnel(server: Any, sid: str, secret: str) -> Pair:
    reader, writer = await open_client(server)
    writer.write(connect_to("a.example", sid, secret))
    assert (await established(reader)).startswith(b"HTTP/1.1 200")
    return reader, writer


async def open_plain_mid_response(
    server: Any, fake: FakeUpstream, sid: str, secret: str, index: int
) -> Pair:
    reader, writer = await open_client(server)
    writer.write(plain_with_auth(basic(sid, secret), "http://b.example/x"))
    await upstream_head(fake, index)
    up_writer = fake.peers[index][1]
    up_writer.write(PARTIAL)
    await up_writer.drain()
    assert await asyncio.wait_for(reader.readexactly(len(PARTIAL)), 5) == PARTIAL
    return reader, writer


def no_errors_and_no_secret(
    caplog: pytest.LogCaptureFixture, secret: str, sid: str
) -> None:
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []
    for record in caplog.records:
        text = f"{record.getMessage()} {record.args}"
        assert secret not in text
        assert basic(sid, secret).split(" ")[1] not in text
        assert KEY.decode() not in text


async def test_revoke_aborts_tunnel_plain_and_dialling_before_the_reply(
    short_socket_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    world = World(cap=8)
    sid, secret = world.register()
    fake = GatedUpstream()
    server = make_server(
        short_socket_dir,
        authenticator=world.auth,
        open_upstream=fake,
        resolver=gated_resolver(),
    )
    async with running(server), mounted(world, short_socket_dir) as (_, rpath):
        r1, _w1 = await open_tunnel(server, sid, secret)
        r2, _w2 = await open_plain_mid_response(server, fake, sid, secret, 1)
        r3, w3 = await open_client(server)
        w3.write(connect_to("gated.example", sid, secret))
        await until(lambda: fake.gated_dials == 1)
        assert world.auth.connections.count(sid) == 3
        handles = server.tracked_handles()
        assert len(handles) == 3

        assert await revoke(rpath, sid) == {"ok": True}

        # Everything is already gone when the reply arrives.
        assert server.tracked_handles() == []
        assert world.auth.connections.total() == 0
        assert_fds_released(handles)
        for reader in (r1, r2, r3):
            await ends(reader)
        fake.gate.set()
        await asyncio.sleep(0.05)
        assert len(fake.peers) == 2  # the dialler never completed

        seen = messages(caplog)
        assert (
            len([m for m in seen if m.startswith("close reason=session_closed ")]) == 3
        )
        assert not any(m.startswith("refuse reason=") for m in seen)

        head = await exchange(
            server.listener_config.socket_path, connect_to("a.example", sid, secret)
        )
        assert head.startswith(b"HTTP/1.1 403 ")
        assert b"X-Egress-Refused: session_closed" in head
    no_errors_and_no_secret(caplog, secret, sid)


async def test_a_stalled_reader_is_cut_off_at_once_30_of_30(
    short_socket_dir: Path,
) -> None:
    world = World(cap=8)
    fake = FakeUpstream()
    server = make_server(short_socket_dir, authenticator=world.auth, open_upstream=fake)
    async with running(server), mounted(world, short_socket_dir) as (_, rpath):
        for _ in range(30):
            sid, secret = world.register()
            reader, writer = await open_client(server)
            sock = writer.get_extra_info("socket")
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            writer.write(connect_to("a.example", sid, secret))
            assert (await established(reader)).startswith(b"HTTP/1.1 200")
            (handle,) = server.tracked_handles()
            client = cast(Any, handle._client)
            client.write(b"x" * (9 * 1024 * 1024))  # the peer is not reading
            assert client.get_write_buffer_size() >= 8 * 1024 * 1024

            assert await revoke(rpath, sid) == {"ok": True}

            assert_fds_released([handle])
            await ends(reader)
            await until(lambda: server.tracked_handles() == [])
            writer.close()


async def test_a_lapsed_lease_aborts_tunnel_and_plain_within_2s(
    short_socket_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    world = World(cap=8)
    sid, secret = world.register()
    fake = FakeUpstream()
    server = make_server(short_socket_dir, authenticator=world.auth, open_upstream=fake)
    reaper = Reaper(world.table, world.auth.connections, world.clock, interval=0.05)
    async with running(server):
        r1, _w1 = await open_tunnel(server, sid, secret)
        r2, _w2 = await open_plain_mid_response(server, fake, sid, secret, 1)
        handles = server.tracked_handles()
        task = asyncio.create_task(reaper.run())
        try:
            world.clock.now = 601.0  # past the 600 s lease
            await until(lambda: server.tracked_handles() == [], timeout=2.0)
            assert_fds_released(handles)
            await ends(r1)
            await ends(r2)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        seen = messages(caplog)
        closes = [m for m in seen if m.startswith("close reason=session_closed ")]
        assert len(closes) == 2
        assert {f"kind={k}" for k in ("connect", "plain")} <= {
            part for m in closes for part in m.split()
        }
        assert all(f"session={sid} " in m + " " for m in closes)
        assert [m for m in seen if m.startswith("session_reaped ")] == [
            f"session_reaped session={sid} count=2"
        ]
        assert not any(m.startswith("refuse reason=") for m in seen)
        assert server.metrics.refusals["session_closed"] == 2
    no_errors_and_no_secret(caplog, secret, sid)


class FlakyTable(SessionTable):
    """A table whose ``expire`` fails while ``failing`` is set."""

    failing = False

    def expire(self, now: float) -> list[str]:
        if self.failing:
            raise RuntimeError("boom with a secret in it")
        return super().expire(now)


async def test_a_failing_tick_logs_the_type_and_does_not_advance(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = Clock()
    clock.now = 5.0
    table = FlakyTable(8, 3600)
    connections = SessionConnections()
    cred = table.register(_policy(), 30, 5.0, 1000.0)
    parked = asyncio.ensure_future(asyncio.sleep(60))
    handle = ConnectionHandle(None)
    handle.bind_task(parked)
    connections.add(cred.id, handle)

    reaper = Reaper(table, connections, clock, interval=0.01)
    assert reaper.last_tick_mono == 5.0  # the construction-time clock

    clock.now = 100.0
    table.failing = True
    task = asyncio.create_task(reaper.run())
    try:
        await until(
            lambda: (
                len(
                    [
                        m
                        for m in messages(caplog)
                        if m == "internal_error type=RuntimeError"
                    ]
                )
                >= 2
            )
        )
        assert reaper.last_tick_mono == 5.0
        assert not parked.done()
        assert "boom" not in " ".join(messages(caplog))

        table.failing = False
        await until(lambda: reaper.last_tick_mono == 100.0)
        await asyncio.wait({parked}, timeout=1)
        assert parked.cancelled()
        assert f"session_reaped session={cred.id} count=1" in messages(caplog)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_abort_and_wait_counts_and_abort_session_logs_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    connections = SessionConnections()
    tasks = [asyncio.ensure_future(asyncio.sleep(60)) for _ in range(2)]
    for task in tasks:
        handle = ConnectionHandle(None)
        handle.bind_task(task)
        connections.add("s", handle)
    caplog.clear()
    assert connections.abort_session("nobody") == []
    assert await connections.abort_and_wait("nobody") == 0
    returned = connections.abort_session("s")
    assert set(returned) == set(tasks)
    assert caplog.records == []

    for _ in tasks:
        handle = ConnectionHandle(None)
        handle.bind_task(asyncio.ensure_future(asyncio.sleep(60)))
        connections.add("t", handle)
    assert await connections.abort_and_wait("t") == 2
    assert caplog.records == []


async def test_on_close_is_abort_and_wait(short_socket_dir: Path) -> None:
    world = World()
    async with mounted(world, short_socket_dir) as (server, _):
        assert server._on_close == world.auth.connections.abort_and_wait


async def test_revoking_a_lapsed_unreaped_session_still_aborts_its_tunnel(
    short_socket_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    world = World(cap=8)
    sid, secret = world.register()
    fake = FakeUpstream()
    server = make_server(short_socket_dir, authenticator=world.auth, open_upstream=fake)
    async with running(server), mounted(world, short_socket_dir) as (_, rpath):
        reader, _writer = await open_tunnel(server, sid, secret)
        handles = server.tracked_handles()
        world.clock.now = 601.0  # lapsed; no reaper has run
        assert world.auth.connections.count(sid) == 1

        assert await revoke(rpath, sid) == {"ok": True}

        assert server.tracked_handles() == []
        assert_fds_released(handles)
        await ends(reader)
        closes = [
            m for m in messages(caplog) if m.startswith("close reason=session_closed ")
        ]
        assert len(closes) == 1
    no_errors_and_no_secret(caplog, secret, sid)
