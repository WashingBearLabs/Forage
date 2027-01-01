"""What ``CONNECT`` and plain HTTP share: the dial, the ``allow`` line and the close.

Both serving paths admit the connection to its session, dial the pinned address,
attach the upstream transport to the handle and log the one ``allow`` line, in
that order; ``dial`` is that sequence. After it they end the same ways: a normal
close the connection itself counts (``outcome_close``), or an abort the server
logs and counts (``end``); ``finish`` picks between them for a pump outcome.

The ``kind=`` on every line here is ``handle.kind``, which the server sets to
``connect`` or ``plain`` before either path runs.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from egress.auth import ConnectionHandle, SessionContext
from egress.bounds import Bounds
from egress.metrics import EgressMetrics
from egress.pump import PumpReason
from egress.tokens import RefusalToken
from egress.types import Allowed

_log = logging.getLogger("egress")

Upstream = tuple[asyncio.StreamReader, asyncio.StreamWriter]
OpenUpstream = Callable[..., Awaitable[Upstream]]
Refuse = Callable[[str, int, bool], Awaitable[None]]


async def dial(
    handle: ConnectionHandle,
    ctx: SessionContext,
    allowed: Allowed,
    *,
    bounds: Bounds,
    open_upstream: OpenUpstream,
    refuse: Refuse,
) -> Upstream | None:
    """Admit, dial the pin, attach and log ``allow``; ``None`` once refused.

    Every refusal here is written to the client through *refuse* before it
    returns, so the caller only has to stop.
    """
    refusal = ctx.admit(handle)
    if refusal is not None:
        await refuse(refusal.token, refusal.status, refusal.challenge)
        return None
    pin = allowed.pin
    try:
        upstream = await open_upstream(pin, timeout=bounds.connect_timeout)
    except TimeoutError:
        await refuse("connect_timeout", 504, False)
        return None
    except OSError:
        await refuse("connect_failed", 502, False)
        return None
    handle.attach_upstream(upstream[1].transport)
    _log.info(
        "allow session=%s host=%s ip=%s port=%d kind=%s",
        handle.session_id or "-",
        allowed.host,
        pin.ip,
        pin.port,
        handle.kind or "-",
    )
    return upstream


async def end(handle: ConnectionHandle, reason: RefusalToken) -> None:
    """Abort this connection with ``reason``; the server logs and counts it.

    The yield lets the cancellation that ``abort`` requested land here, where
    the server's wrapper treats it as a normal close.
    """
    handle.abort(reason)
    await asyncio.sleep(0)


def outcome_close(handle: ConnectionHandle, metrics: EgressMetrics, key: str) -> None:
    """Count and log a close that is not a refusal (a side went away)."""
    metrics.record_outcome(key)
    _log.info(
        "close reason=%s session=%s kind=%s",
        key,
        handle.session_id or "-",
        handle.kind or "-",
    )


async def finish(
    handle: ConnectionHandle, metrics: EgressMetrics, reason: PumpReason | None
) -> None:
    """End the connection the way the pump's outcome says to."""
    if reason is None:
        return
    if reason in ("client_gone", "upstream_gone"):
        outcome_close(handle, metrics, reason)
        return
    await end(handle, reason)
