"""``CONNECT``: a byte tunnel to the one address ``decide()`` pinned.

Order, after the server has parsed, authenticated and decided: admit the
connection to its session, dial the pinned address, answer ``200``, check that
a non-80 tunnel starts with a TLS record header, then hand both streams to the
pump. The dial happens before the ``200`` so an unreachable address is a
client-visible 502/504 with a token and the pump is never entered.

Nothing here logs a host except the one ``allow`` line, which is deliberate
operator audit data; a refused host is never logged.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from typing import Final

from egress.auth import ConnectionHandle, SessionContext
from egress.bounds import Bounds
from egress.forward import (
    OpenUpstream,
    Refuse,
    Upstream,
    dial,
    end,
    finish,
    outcome_close,
)
from egress.metrics import EgressMetrics
from egress.pump import pump
from egress.types import Allowed

CONNECT_ESTABLISHED: Final = b"HTTP/1.1 200 Connection Established\r\n\r\n"
RAW_PORT: Final = 80
HEADER_BYTES: Final = 5
MAX_TLS_RECORD: Final = 18432


def is_tls_record_header(head: bytes) -> bool:
    """A handshake-looking record: type 0x16, version 3.0-3.4, length 1-18432."""
    if len(head) != HEADER_BYTES:
        return False
    length = int.from_bytes(head[3:5], "big")
    return (
        head[0] == 0x16
        and head[1] == 0x03
        and head[2] <= 0x04
        and 1 <= length <= MAX_TLS_RECORD
    )


async def serve_connect(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    handle: ConnectionHandle,
    ctx: SessionContext,
    allowed: Allowed,
    *,
    bounds: Bounds,
    metrics: EgressMetrics,
    open_upstream: OpenUpstream,
    refuse: Refuse,
    on_response_sent: Callable[[], None],
) -> None:
    """Run one allowed ``CONNECT`` to the end. ``ctx.release`` always runs."""
    upstream: Upstream | None = None
    pumped = False
    try:
        upstream = await dial(
            handle,
            ctx,
            allowed,
            bounds=bounds,
            open_upstream=open_upstream,
            refuse=refuse,
        )
        if upstream is None:
            return
        upstream_reader, upstream_writer = upstream
        pin = allowed.pin
        try:
            writer.write(CONNECT_ESTABLISHED)
            on_response_sent()
            await writer.drain()
        except OSError:
            outcome_close(handle, metrics, "client_gone")
            return
        sent = 0
        if pin.port != RAW_PORT:
            try:
                async with asyncio.timeout(bounds.first_byte_timeout):
                    head = await reader.readexactly(HEADER_BYTES)
            except TimeoutError:
                await end(handle, "not_tls")
                return
            except asyncio.IncompleteReadError as short:
                if short.partial:
                    await end(handle, "not_tls")
                else:
                    outcome_close(handle, metrics, "client_gone")
                return
            except OSError:
                outcome_close(handle, metrics, "client_gone")
                return
            if not is_tls_record_header(head):
                await end(handle, "not_tls")
                return
            try:
                upstream_writer.write(head)
                async with asyncio.timeout(bounds.idle_timeout):
                    await upstream_writer.drain()
            except (TimeoutError, OSError):
                outcome_close(handle, metrics, "upstream_gone")
                return
            sent = HEADER_BYTES
            metrics.record_bytes("upstream", sent)
        pumped = True
        outcome = await pump(
            (reader, writer),
            (upstream_reader, upstream_writer),
            bounds,
            on_bytes=metrics.record_bytes,
            upstream_sent=sent,
        )
        await finish(handle, metrics, outcome.reason)
    finally:
        if upstream is not None and not pumped:
            with contextlib.suppress(Exception):
                upstream[1].transport.abort()
        ctx.release(handle)
