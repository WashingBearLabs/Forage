"""The bounded byte pump, over real AF_UNIX socketpairs and sub-second bounds."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
import time
from dataclasses import dataclass
from typing import Any, Literal, cast

import pytest

from egress.bounds import Bounds
from egress.pump import (
    BodyDone,
    PumpOutcome,
    PumpStop,
    Send,
    Streams,
    pump,
)

Pair = tuple[asyncio.StreamReader, asyncio.StreamWriter]


async def _link(limit: int = 2**16) -> tuple[Pair, Pair]:
    """Return (pump side, test side) of one connected stream pair."""
    a, b = socket.socketpair()
    pump_side = await asyncio.open_connection(sock=a, limit=limit)
    test_side = await asyncio.open_connection(sock=b, limit=limit)
    return pump_side, test_side


@dataclass
class Rig:
    client: Streams
    upstream: Streams
    peer_client: Pair
    peer_upstream: Pair
    counts: dict[str, int]

    def on_bytes(self, direction: str, n: int) -> None:
        self.counts[direction] = self.counts.get(direction, 0) + n


async def _rig() -> Rig:
    c, pc = await _link()
    u, pu = await _link()
    return Rig(c, u, pc, pu, {})


def _bounds(**kw: Any) -> Bounds:
    base: dict[str, Any] = {
        "idle_timeout": 0.2,
        "max_lifetime": 5,
        "max_tunnel_bytes": 1 << 20,
        "max_request_line": 8192,
    }
    base.update(kw)
    return Bounds(**base)


def _start(
    rig: Rig, bounds: Bounds, request_body: Any = None
) -> asyncio.Task[PumpOutcome]:
    return asyncio.ensure_future(
        pump(
            rig.client,
            rig.upstream,
            bounds,
            on_bytes=cast(Any, rig.on_bytes),
            request_body=request_body,
        )
    )


def _close(*pairs: Pair) -> None:
    for _, w in pairs:
        w.transport.abort()


async def test_download_with_silent_upload_is_not_idle() -> None:
    rig = await _rig()
    task = _start(rig, _bounds())
    _, uw = rig.peer_upstream
    for _ in range(20):
        uw.write(b"x" * 10)
        await uw.drain()
        await asyncio.sleep(0.05)
    assert not task.done()
    uw.close()
    got = await rig.peer_client[0].read(1000)
    assert len(got) > 0
    _, cw = rig.peer_client
    cw.close()
    assert (await asyncio.wait_for(task, 2)).reason is None
    _close(rig.peer_client, rig.peer_upstream)


async def test_silent_tunnel_is_idle_timeout() -> None:
    rig = await _rig()
    t0 = time.monotonic()
    outcome = await asyncio.wait_for(_start(rig, _bounds()), 2)
    assert outcome.reason == "idle_timeout"
    assert time.monotonic() - t0 < 0.5
    _close(rig.peer_client, rig.peer_upstream)


async def test_each_direction_is_capped_independently() -> None:
    cap = 4096
    for direction in ("downstream", "upstream"):
        rig = await _rig()
        task = _start(rig, _bounds(max_tunnel_bytes=cap))
        source = (
            rig.peer_upstream[1] if direction == "downstream" else rig.peer_client[1]
        )
        source.write(b"a" * (cap + 1))
        outcome = await asyncio.wait_for(task, 2)
        assert outcome.reason == "byte_cap"
        assert rig.counts[direction] == cap
        _close(rig.peer_client, rig.peer_upstream)


async def test_exactly_the_cap_in_both_directions_passes() -> None:
    cap = 4096
    rig = await _rig()
    task = _start(rig, _bounds(max_tunnel_bytes=cap))
    rig.peer_upstream[1].write(b"d" * cap)
    rig.peer_client[1].write(b"u" * cap)
    assert await rig.peer_client[0].readexactly(cap) == b"d" * cap
    assert await rig.peer_upstream[0].readexactly(cap) == b"u" * cap
    rig.peer_upstream[1].write_eof()
    rig.peer_client[1].write_eof()
    outcome = await asyncio.wait_for(task, 2)
    assert outcome.reason is None
    assert rig.counts == {"downstream": cap, "upstream": cap}
    _close(rig.peer_client, rig.peer_upstream)


async def test_slow_reader_receives_every_byte_on_a_normal_finish() -> None:
    total = 1_000_000
    payload = bytes(i % 251 for i in range(total))
    rig = await _rig()
    task = _start(rig, _bounds(idle_timeout=2, max_tunnel_bytes=2_000_000))
    rig.peer_upstream[1].write(payload)
    rig.peer_upstream[1].write_eof()
    rig.peer_client[1].write_eof()
    received = bytearray()
    reader = rig.peer_client[0]
    while len(received) < total:
        chunk = await reader.read(50_000)
        if not chunk:
            break
        received += chunk
        await asyncio.sleep(0.01)
    assert bytes(received) == payload
    assert (await asyncio.wait_for(task, 3)).reason is None
    _close(rig.peer_client, rig.peer_upstream)


async def test_client_that_stops_reading_is_a_slow_reader_and_is_aborted() -> None:
    rig = await _rig()
    task = _start(rig, _bounds(max_tunnel_bytes=1 << 30))
    t0 = time.monotonic()
    uw = rig.peer_upstream[1]

    async def flood() -> None:
        with contextlib.suppress(OSError):
            while True:
                uw.write(b"z" * 65536)
                await uw.drain()

    feeder = asyncio.ensure_future(flood())
    outcome = await asyncio.wait_for(task, 2)
    assert outcome.reason == "slow_reader"
    assert time.monotonic() - t0 < 0.2 + 1
    assert rig.client[1].transport.is_closing()
    assert rig.upstream[1].transport.is_closing()
    feeder.cancel()
    _close(rig.peer_client, rig.peer_upstream)


async def test_lifetime_closes_an_active_tunnel() -> None:
    rig = await _rig()
    task = _start(rig, _bounds(idle_timeout=1, max_lifetime=0.4))
    uw = rig.peer_upstream[1]
    for _ in range(20):
        uw.write(b"x")
        await asyncio.sleep(0.05)
        if task.done():
            break
    outcome = await asyncio.wait_for(task, 2)
    assert outcome.reason == "lifetime_exceeded"
    _close(rig.peer_client, rig.peer_upstream)


async def test_tunnel_propagates_half_close_in_each_direction() -> None:
    rig = await _rig()
    task = _start(rig, _bounds(idle_timeout=2))
    rig.peer_client[1].write(b"req")
    rig.peer_client[1].write_eof()
    assert await rig.peer_upstream[0].read() == b"req"  # EOF seen: write_eof arrived
    assert not task.done()
    rig.peer_upstream[1].write(b"resp")
    rig.peer_upstream[1].write_eof()
    assert await rig.peer_client[0].read() == b"resp"
    assert (await asyncio.wait_for(task, 2)).reason is None
    _close(rig.peer_client, rig.peer_upstream)


async def test_reset_from_reader_maps_to_gone_tokens(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)

    class Boom(asyncio.StreamReader):
        async def read(self, n: int = -1) -> bytes:
            raise ConnectionResetError

    for side, expected in (("client", "client_gone"), ("upstream", "upstream_gone")):
        rig = await _rig()
        boom = Boom()
        if side == "client":
            rig.client = (boom, rig.client[1])
        else:
            rig.upstream = (boom, rig.upstream[1])
        outcome = await asyncio.wait_for(_start(rig, _bounds()), 2)
        assert outcome.reason == expected
        _close(rig.peer_client, rig.peer_upstream)
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


async def _forward_length(n: int) -> Any:
    async def forwarder(
        reader: asyncio.StreamReader, send: Send, done: BodyDone
    ) -> Literal["bad_request"] | None:
        left = n
        while left:
            chunk = await reader.read(min(left, 4096))
            if not chunk:
                return None
            await send(chunk)
            left -= len(chunk)
        done()
        if await reader.read(1):
            return "bad_request"
        return None

    return forwarder


async def test_framed_mode_reads_response_while_body_pending_no_half_close() -> None:
    rig = await _rig()
    task = _start(rig, _bounds(idle_timeout=2), await _forward_length(10))
    cr, cw = rig.peer_client
    ur, uw = rig.peer_upstream
    cw.write(b"01234")
    await cw.drain()
    assert await ur.readexactly(5) == b"01234"
    uw.write(b"HTTP/1.1 100 Continue\r\n\r\n")
    assert await cr.readexactly(25) == b"HTTP/1.1 100 Continue\r\n\r\n"
    cw.write(b"56789")
    cw.write_eof()
    assert await ur.readexactly(5) == b"56789"
    # The client half-closed after the body; upstream must not see EOF yet.
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(ur.read(1), 0.3)
    uw.write(b"HTTP/1.1 200 OK\r\n\r\n")
    uw.close()
    assert await cr.read() == b"HTTP/1.1 200 OK\r\n\r\n"
    assert (await asyncio.wait_for(task, 2)).reason is None
    _close(rig.peer_client, rig.peer_upstream)


async def test_framed_trailing_byte_is_bad_request_and_never_forwarded() -> None:
    rig = await _rig()
    task = _start(rig, _bounds(idle_timeout=2), await _forward_length(3))
    rig.peer_client[1].write(b"abcG")
    outcome = await asyncio.wait_for(task, 2)
    assert outcome.reason == "bad_request"
    rig.peer_upstream[1].close()
    assert await rig.peer_upstream[0].read() == b"abc"
    _close(rig.peer_client, rig.peer_upstream)


def _ignore(direction: str, n: int) -> None:
    del direction, n


class _Writer:
    """A writer whose wait_closed never returns."""

    def __init__(self) -> None:
        class _T:
            aborted = False

            def abort(self) -> None:
                self.aborted = True

        self.transport = _T()
        self.closed = False

    def write(self, data: bytes) -> None:
        del data

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        await asyncio.Event().wait()

    def can_write_eof(self) -> bool:
        return False


async def test_wait_closed_that_never_returns_is_slow_reader() -> None:
    rig = await _rig()
    stub = _Writer()
    client = (rig.client[0], cast(asyncio.StreamWriter, stub))
    rig.peer_upstream[1].write(b"hi")
    rig.peer_upstream[1].write_eof()
    rig.peer_client[1].write_eof()
    t0 = time.monotonic()
    outcome = await asyncio.wait_for(
        pump(client, rig.upstream, _bounds(), on_bytes=_ignore), 2
    )
    assert outcome.reason == "slow_reader"
    assert time.monotonic() - t0 < 0.2 + 0.2
    assert stub.transport.aborted
    _close(rig.peer_client, rig.peer_upstream)


async def test_early_413_and_close_is_delivered_without_reset_or_forwarding() -> None:
    rig = await _rig()
    task = _start(rig, _bounds(idle_timeout=2), await _forward_length(100_000))
    cr, cw = rig.peer_client
    ur, uw = rig.peer_upstream
    response = b"HTTP/1.1 413 Payload Too Large\r\nContent-Length: 0\r\n\r\n"
    uw.write(response)
    await uw.drain()
    uw.close()
    got = await asyncio.wait_for(cr.readexactly(len(response)), 2)
    assert got == response
    # The client is still sending its body: it is discarded, never forwarded.
    cw.write(b"b" * 3000)
    await cw.drain()
    cw.write(b"b" * 3000)
    cw.write_eof()
    outcome = await asyncio.wait_for(task, 3)
    assert outcome.reason is None
    forwarded = await ur.read()
    assert forwarded == b""
    assert rig.counts.get("upstream", 0) == 0
    _close(rig.peer_client, rig.peer_upstream)


async def test_pending_drain_is_slow_reader_and_silent_tunnel_is_idle_timeout() -> None:
    # Pending drain at idle expiry: slow_reader even though the other side's
    # activity was recent (the watchdog saw a drain in flight).
    rig = await _rig()
    task = _start(rig, _bounds(idle_timeout=0.3, max_tunnel_bytes=1 << 30))
    uw = rig.peer_upstream[1]

    async def flood() -> None:
        with contextlib.suppress(OSError):
            while True:
                uw.write(b"q" * 65536)
                await uw.drain()

    feeder = asyncio.ensure_future(flood())
    assert (await asyncio.wait_for(task, 2)).reason == "slow_reader"
    feeder.cancel()
    _close(rig.peer_client, rig.peer_upstream)

    rig = await _rig()
    assert (await asyncio.wait_for(_start(rig, _bounds()), 2)).reason == "idle_timeout"
    _close(rig.peer_client, rig.peer_upstream)


def test_pump_stop_carries_its_reason() -> None:
    assert PumpStop("byte_cap").reason == "byte_cap"
