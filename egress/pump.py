"""The bounded byte pump: one implementation for CONNECT tunnels and plain HTTP.

``pump()`` moves bytes between a client and an upstream under one idle clock, a
byte cap per direction, a lifetime limit and a slow-reader limit. A limit, a
reset or a protocol violation aborts both transports; a normal finish drains and
closes, so every byte already accepted reaches the peer.

Two modes:

* **Tunnel** (``request_body is None``): both directions are raw; half-close
  propagates with ``write_eof``; the pump ends when both directions saw EOF.
* **Framed request** (``request_body`` given): the client-to-upstream direction
  is the *body forwarder* (US-008). It never half-closes upstream. The
  upstream-to-client direction runs from the start, so an early answer reaches
  the client while the body is pending. The pump ends at upstream EOF.

Timing uses the loop clock only. Nothing here logs, and no exception text leaves
the module: a failure is a closed ``PumpReason`` token.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Final, Literal

from egress.bounds import Bounds

PumpReason = Literal[
    "byte_cap",
    "idle_timeout",
    "lifetime_exceeded",
    "slow_reader",
    "client_gone",
    "upstream_gone",
    "bad_request",
]
Direction = Literal["upstream", "downstream"]
Streams = tuple[asyncio.StreamReader, asyncio.StreamWriter]
OnBytes = Callable[[Direction, int], None]

# ``send(data)`` forwards bytes to upstream: it counts them against the
# upstream byte cap, drains under the slow-reader limit and resets the idle
# clock. It raises ``PumpStop`` when the pump must end; a forwarder must let
# that propagate.
Send = Callable[[bytes], Awaitable[None]]
# ``body_done()`` is called once, when the framed body has been forwarded in
# full. Until then, client input still unread at upstream EOF is discarded.
BodyDone = Callable[[], None]
# The forwarder returns ``"bad_request"`` when a byte follows the framed body
# (or the framing is malformed), else ``None`` once the client closes.
BodyForwarder = Callable[
    [asyncio.StreamReader, Send, BodyDone], Awaitable["Literal['bad_request'] | None"]
]

_CHUNK: Final = 65536
DISCARD_GRACE_SECONDS: Final = 1.0


@dataclass(frozen=True, slots=True)
class PumpOutcome:
    """``reason`` is ``None`` for a normal finish, else the closing token."""

    reason: PumpReason | None


class PumpStop(Exception):  # noqa: N818 - a control-flow signal, not an error
    """Raised inside a direction to end the pump with ``reason``."""

    def __init__(self, reason: PumpReason) -> None:
        super().__init__(reason)
        self.reason: PumpReason = reason


class _Pump:
    def __init__(
        self,
        client: Streams,
        upstream: Streams,
        bounds: Bounds,
        on_bytes: OnBytes,
        request_body: BodyForwarder | None,
        upstream_sent: int = 0,
    ) -> None:
        self._cr, self._cw = client
        self._ur, self._uw = upstream
        self._bounds = bounds
        self._on_bytes = on_bytes
        self._forwarder = request_body
        self._loop = asyncio.get_running_loop()
        self._last = self._loop.time()
        self._drains = 0
        self._reason: PumpReason | None = None
        self._stopped = asyncio.Event()
        self._counts: dict[Direction, int] = {
            "upstream": upstream_sent,
            "downstream": 0,
        }
        self._body_done = False

    # -- shared state -------------------------------------------------------

    def _fail(self, reason: PumpReason) -> None:
        if self._reason is None:
            self._reason = reason
            self._stopped.set()

    def _touch(self) -> None:
        self._last = self._loop.time()

    def _count(self, direction: Direction, data: bytes) -> bytes:
        """Count ``data`` against the cap; return what may still be forwarded."""
        room = self._bounds.max_tunnel_bytes - self._counts[direction]
        over = len(data) > room
        if over:
            data = data[: max(room, 0)]
        self._counts[direction] += len(data)
        if data:
            self._on_bytes(direction, len(data))
        if over:
            raise _CapExceeded(data)
        return data

    async def _drain(self, writer: asyncio.StreamWriter) -> None:
        self._drains += 1
        try:
            async with asyncio.timeout(self._bounds.idle_timeout):
                await writer.drain()
        except TimeoutError:
            raise PumpStop("slow_reader") from None
        finally:
            self._drains -= 1
        self._touch()

    async def _write(
        self,
        writer: asyncio.StreamWriter,
        direction: Direction,
        data: bytes,
        gone: PumpReason,
    ) -> None:
        """Count, write and drain ``data``; a reset on the peer is ``gone``."""
        try:
            allowed = self._count(direction, data)
        except _CapExceeded as cap:
            allowed = cap.allowed
            try:
                if allowed:
                    writer.write(allowed)
                    await self._drain(writer)
            except (PumpStop, OSError):
                pass
            raise PumpStop("byte_cap") from None
        try:
            writer.write(allowed)
            await self._drain(writer)
        except PumpStop:
            raise
        except OSError:
            raise PumpStop(gone) from None

    async def _send_upstream(self, data: bytes) -> None:
        await self._write(self._uw, "upstream", data, "upstream_gone")

    # -- directions ---------------------------------------------------------

    async def _raw(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        direction: Direction,
        read_gone: PumpReason,
        write_gone: PumpReason,
        *,
        half_close: bool,
    ) -> None:
        while True:
            try:
                data = await reader.read(_CHUNK)
            except OSError:
                raise PumpStop(read_gone) from None
            if not data:
                break
            self._touch()
            await self._write(writer, direction, data, write_gone)
        if half_close and writer.can_write_eof():
            with contextlib.suppress(OSError):
                writer.write_eof()

    async def _upload(self) -> None:
        try:
            if self._forwarder is None:
                await self._raw(
                    self._cr,
                    self._uw,
                    "upstream",
                    "client_gone",
                    "upstream_gone",
                    half_close=True,
                )
                return
            try:
                result = await self._forwarder(
                    self._cr, self._send_upstream, self._mark_body_done
                )
            except OSError:
                raise PumpStop("client_gone") from None
            if result == "bad_request":
                raise PumpStop("bad_request")
        except PumpStop as stop:
            # An upstream that answered early and closed is not a failure of the
            # connection: stop forwarding and let the response reach the client.
            if self._forwarder is not None and stop.reason == "upstream_gone":
                return
            self._fail(stop.reason)

    def _mark_body_done(self) -> None:
        self._body_done = True

    async def _download(self) -> None:
        try:
            await self._raw(
                self._ur,
                self._cw,
                "downstream",
                "upstream_gone",
                "client_gone",
                half_close=self._forwarder is None,
            )
        except PumpStop as stop:
            self._fail(stop.reason)

    async def _watchdog(self) -> None:
        deadline_life = self._loop.time() + self._bounds.max_lifetime
        while True:
            now = self._loop.time()
            deadline = min(self._last + self._bounds.idle_timeout, deadline_life)
            if deadline > now:
                await asyncio.sleep(deadline - now)
                continue
            if now >= deadline_life:
                self._fail("lifetime_exceeded")
            elif self._drains:
                self._fail("slow_reader")
            else:
                self._fail("idle_timeout")
            return

    # -- lifecycle ----------------------------------------------------------

    def _abort(self) -> None:
        for writer in (self._cw, self._uw):
            with contextlib.suppress(Exception):
                writer.transport.abort()

    async def run(self) -> PumpOutcome:
        framed = self._forwarder is not None
        up = asyncio.ensure_future(self._upload())
        down = asyncio.ensure_future(self._download())
        dog = asyncio.ensure_future(self._watchdog())
        stopped = asyncio.ensure_future(self._stopped.wait())
        tasks = (up, down, dog, stopped)
        try:
            while self._reason is None:
                if down.done() and (framed or up.done()):
                    break
                waiting = {t for t in (up, down, stopped) if not t.done()}
                await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._reason is not None:
            self._abort()
            return PumpOutcome(self._reason)
        return await self._finish(framed)

    async def _discard_client_input(self) -> None:
        """Read and drop client input so closing does not reset the peer."""
        remaining = self._bounds.max_request_line
        with contextlib.suppress(TimeoutError, OSError):
            async with asyncio.timeout(DISCARD_GRACE_SECONDS):
                while remaining > 0:
                    chunk = await self._cr.read(min(remaining, _CHUNK))
                    if not chunk:
                        break
                    remaining -= len(chunk)

    async def _finish(self, framed: bool) -> PumpOutcome:
        if framed and not self._body_done:
            await self._discard_client_input()
        try:
            async with asyncio.timeout(self._bounds.idle_timeout):
                await self._cw.drain()
                self._cw.close()
                await self._cw.wait_closed()
                self._uw.close()
                with contextlib.suppress(OSError):
                    await self._uw.wait_closed()
        except TimeoutError:
            self._abort()
            return PumpOutcome("slow_reader")
        except OSError:
            self._abort()
            return PumpOutcome("client_gone")
        return PumpOutcome(None)


class _CapExceeded(Exception):  # noqa: N818 - internal signal
    def __init__(self, allowed: bytes) -> None:
        super().__init__()
        self.allowed = allowed


async def pump(
    client: Streams,
    upstream: Streams,
    bounds: Bounds,
    *,
    on_bytes: OnBytes,
    request_body: BodyForwarder | None = None,
    upstream_sent: int = 0,
) -> PumpOutcome:
    """Move bytes until a normal finish or a limit; see the module docstring.

    ``upstream_sent`` is the bytes the caller already forwarded upstream (the
    tunnel's TLS record header); they count against the upstream byte cap.
    """
    return await _Pump(
        client, upstream, bounds, on_bytes, request_body, upstream_sent
    ).run()
