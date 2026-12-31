"""Plain HTTP: forward exactly one request to the address ``decide()`` pinned.

Order, after the server has parsed, authenticated and decided: admit the
connection to its session, dial the pinned address, log ``allow``, write a
rewritten head (origin-form target, our own ``Host``, our own framing header,
``Connection: close``, hop-by-hop headers removed), then run ``pump()`` in
framed mode with ``egress.body``'s forwarder.

The URL's path and query are never logged; the one ``allow`` line is
deliberate operator audit data. The proxy never follows redirects.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from typing import Final

from egress.auth import ConnectionHandle, SessionContext
from egress.body import BadFraming, body_forwarder, read_chunk_size
from egress.bounds import Bounds
from egress.metrics import EgressMetrics
from egress.pump import Direction, PumpReason, pump
from egress.request import Chunked, Length, ProxyRequest
from egress.tokens import RefusalToken
from egress.types import Allowed, Pinned

_log = logging.getLogger("egress")

DEFAULT_PORT: Final = 80
DROPPED_FORWARD_HEADERS: Final = frozenset(
    {
        "host",
        "proxy-authorization",
        "proxy-connection",
        "connection",
        "keep-alive",
        "te",
        "trailer",
        "upgrade",
        "content-length",
        "transfer-encoding",
    }
)

OpenUpstream = Callable[
    ..., Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]
]
Refuse = Callable[[str, int, bool], Awaitable[None]]


def host_authority(host: str, port: int) -> str:
    """``Host`` header value: IPv6 literals bracketed, port only when not 80."""
    text = f"[{host}]" if ":" in host else host
    return text if port == DEFAULT_PORT else f"{text}:{port}"


def rewrite_head(request: ProxyRequest, allowed: Allowed) -> bytes:
    """The head sent upstream; every header it carries is one we chose."""
    named: set[str] = set()
    for name, value in request.headers:
        if name.lower() == "connection":
            named.update(t.strip().lower() for t in value.split(","))
    lines = [
        f"{request.method} {request.path} HTTP/1.1",
        f"Host: {host_authority(allowed.host, allowed.pin.port)}",
    ]
    for name, value in request.headers:
        lowered = name.lower()
        if lowered in DROPPED_FORWARD_HEADERS or lowered in named:
            continue
        lines.append(f"{name}: {value}")
    framing = request.framing
    if isinstance(framing, Length):
        lines.append(f"Content-Length: {framing.n}")
    elif isinstance(framing, Chunked):
        lines.append("Transfer-Encoding: chunked")
    lines.append("Connection: close")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")


def _expects_continue(request: ProxyRequest) -> bool:
    return any(name.lower() == "expect" for name, _ in request.headers)


async def _end(handle: ConnectionHandle, reason: RefusalToken) -> None:
    """Abort with ``reason``; the server logs and counts it."""
    handle.abort(reason)
    await asyncio.sleep(0)


def _outcome_close(handle: ConnectionHandle, metrics: EgressMetrics, key: str) -> None:
    metrics.record_outcome(key)
    _log.info("close reason=%s session=%s kind=plain", key, handle.session_id or "-")


async def serve_plain(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    handle: ConnectionHandle,
    ctx: SessionContext,
    request: ProxyRequest,
    allowed: Allowed,
    *,
    bounds: Bounds,
    metrics: EgressMetrics,
    open_upstream: OpenUpstream,
    refuse: Refuse,
    on_response_sent: Callable[[], None],
) -> None:
    """Run one allowed plain request to the end. ``ctx.release`` always runs."""
    upstream: tuple[asyncio.StreamReader, asyncio.StreamWriter] | None = None
    pumped = False
    try:
        refusal = ctx.admit(handle)
        if refusal is not None:
            await refuse(refusal.token, refusal.status, refusal.challenge)
            return
        pin: Pinned = allowed.pin
        try:
            upstream = await open_upstream(pin, timeout=bounds.connect_timeout)
        except TimeoutError:
            await refuse("connect_timeout", 504, False)
            return
        except OSError:
            await refuse("connect_failed", 502, False)
            return
        upstream_reader, upstream_writer = upstream
        handle.attach_upstream(upstream_writer.transport)
        _log.info(
            "allow session=%s host=%s ip=%s port=%d kind=plain",
            handle.session_id or "-",
            allowed.host,
            pin.ip,
            pin.port,
        )
        first_size: int | None = None
        framing = request.framing
        if isinstance(framing, Chunked) and not _expects_continue(request):
            # Nothing has reached upstream yet, so a malformed first chunk-size
            # line can still be a clean 400. (With ``Expect`` the client may wait
            # for the response before sending, so the pump handles it instead.)
            try:
                async with asyncio.timeout(bounds.idle_timeout):
                    first_size = await read_chunk_size(reader)
            except BadFraming:
                await refuse("bad_request", 400, False)
                return
            except TimeoutError:
                await _end(handle, "idle_timeout")
                return
            except (OSError, asyncio.IncompleteReadError):
                _outcome_close(handle, metrics, "client_gone")
                return
        head = rewrite_head(request, allowed)
        try:
            upstream_writer.write(head)
            async with asyncio.timeout(bounds.idle_timeout):
                await upstream_writer.drain()
        except (TimeoutError, OSError):
            await refuse("connect_failed", 502, False)
            return
        metrics.record_bytes("upstream", len(head))

        def count(direction: Direction, n: int) -> None:
            if direction == "downstream":
                on_response_sent()
            metrics.record_bytes(direction, n)

        pumped = True
        outcome = await pump(
            (reader, writer),
            (upstream_reader, upstream_writer),
            bounds,
            on_bytes=count,
            request_body=body_forwarder(framing, bounds, first_size),
            upstream_sent=len(head),
        )
        await _finish(handle, metrics, outcome.reason)
    finally:
        if upstream is not None and not pumped:
            with contextlib.suppress(Exception):
                upstream[1].transport.abort()
        ctx.release(handle)


async def _finish(
    handle: ConnectionHandle, metrics: EgressMetrics, reason: PumpReason | None
) -> None:
    if reason is None:
        return
    if reason in ("client_gone", "upstream_gone"):
        _outcome_close(handle, metrics, reason)
        return
    await _end(handle, reason)
