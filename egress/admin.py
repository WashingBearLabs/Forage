"""The admin socket: ``GET /status`` and nothing else.

A minimal exact-match reader, not the proxy's request parser (which rejects
origin-form). The head is read through the listener's 4 KiB stream limit; only
``GET /status HTTP/1.0`` or ``HTTP/1.1`` is served. Refusals log
``admin_refuse reason=<token>`` with a token from the closed tuple below, which
is local to this module: these are not proxy refusal tokens and never key
``refusals``.

The document never carries a host, a session id, a secret or a path.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Final

from egress.auth import ConnectionHandle
from egress.metrics import EgressMetrics
from egress.server import EgressServer
from egress.sessions import SessionsStatus
from egress.status import StatusDocument, degraded_reasons_for
from egress.types import EgressConfig

__all__ = [
    "ADMIN_HEAD_LIMIT",
    "ADMIN_HEAD_TIMEOUT_SECONDS",
    "ADMIN_MAX_CONNECTIONS",
    "ADMIN_REFUSE_REASONS",
    "AdminEndpoint",
]

ADMIN_REFUSE_REASONS: Final[tuple[str, ...]] = (
    "not_found",
    "head_too_large",
    "head_timeout",
    "admin_busy",
)

ADMIN_HEAD_LIMIT: Final = 4096
ADMIN_HEAD_TIMEOUT_SECONDS: Final = 2.0
ADMIN_MAX_CONNECTIONS: Final = 16

_STATUS_LINES: Final = (b"GET /status HTTP/1.0", b"GET /status HTTP/1.1")
_EMPTY: Final = b"Content-Length: 0\r\nConnection: close\r\n\r\n"

_log = logging.getLogger("egress")


def _refuse(reason: str) -> None:
    _log.info("admin_refuse reason=%s", reason)


class AdminEndpoint:
    """Builds the status document and serves it on connections it is handed."""

    def __init__(
        self,
        *,
        config: EgressConfig,
        metrics: EgressMetrics,
        sessions_status: Callable[[], SessionsStatus],
        registry_counters: Callable[[], dict[str, int]],
        clock: Callable[[], float] = time.monotonic,
        head_timeout: float = ADMIN_HEAD_TIMEOUT_SECONDS,
        max_connections: int = ADMIN_MAX_CONNECTIONS,
    ) -> None:
        self._config = config
        self._metrics = metrics
        self._sessions_status = sessions_status
        self._registry_counters = registry_counters
        self._clock = clock
        self._started = clock()
        self._head_timeout = head_timeout
        self._max_connections = max_connections
        self._serving = 0

    # -- the document ------------------------------------------------------

    def document(self) -> StatusDocument:
        """Compose the current status; strict validation guards the vocabulary."""
        cfg = self._config
        config_reasons = tuple(cfg.degraded_reasons())
        sessions = self._sessions_status()
        reasons = degraded_reasons_for(
            config_reasons,
            key_available=sessions.key_available,
            reaper_age_s=sessions.reaper_age_s,
            clock_regressed=sessions.clock_regressed,
        )
        snap = self._metrics.snapshot()
        sw = cfg.switches
        return StatusDocument.model_validate(
            {
                "schema_version": 1,
                "status": "degraded" if reasons else "healthy",
                "degraded_reasons": reasons,
                "config": {
                    "hosts": cfg.hosts_label(),
                    "ports": "invalid"
                    if "ports_invalid" in config_reasons
                    else "listed",
                    "private": sw.private,
                    "loopback": sw.loopback,
                    "link_local": sw.link_local,
                    "metadata": sw.metadata,
                },
                "sessions": {
                    "live": sessions.live,
                    "max_sessions": sessions.max_sessions,
                    "key_available": sessions.key_available,
                    "reaper_age_s": round(sessions.reaper_age_s, 3),
                    "clock_regressed": sessions.clock_regressed,
                },
                "active": snap["active"],
                "connections": snap["connections"],
                "outcomes": snap["outcomes"],
                "refusals": snap["refusals"],
                "registry": self._registry_counters(),
                "bytes": snap["bytes"],
                "uptime_seconds": int(self._clock() - self._started),
            }
        )

    # -- the socket --------------------------------------------------------

    def mount(self, server: EgressServer, path: str) -> None:
        """Register the admin listener and mark it on the startup line."""
        server.add_listener(
            Path(path), self.handle_connection, mode=0o660, limit=ADMIN_HEAD_LIMIT
        )
        server.add_started_fields(lambda: {"admin": "on"})

    async def handle_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        handle: ConnectionHandle,
    ) -> None:
        """Serve one admin connection. The listener's extension-handler signature."""
        del handle
        if self._serving >= self._max_connections:
            _refuse("admin_busy")
            return
        self._serving += 1
        try:
            await self._serve(reader, writer)
        finally:
            self._serving -= 1
            with contextlib.suppress(Exception):
                writer.close()

    async def _read_head(self, reader: asyncio.StreamReader) -> bytes | None:
        """The request head, or ``None`` once a refusal has been decided."""
        try:
            async with asyncio.timeout(self._head_timeout):
                return await reader.readuntil(b"\r\n\r\n")
        except TimeoutError:
            _refuse("head_timeout")
        except (asyncio.LimitOverrunError, ValueError):
            raise _HeadTooLargeError from None
        except asyncio.IncompleteReadError:
            pass
        return None

    async def _serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            head = await self._read_head(reader)
        except _HeadTooLargeError:
            _refuse("head_too_large")
            await self._send(
                writer, b"HTTP/1.1 431 Request Header Fields Too Large\r\n" + _EMPTY
            )
            return
        if head is None:
            return
        request_line = head.split(b"\r\n", 1)[0]
        if request_line not in _STATUS_LINES:
            _refuse("not_found")
            await self._send(writer, b"HTTP/1.1 404 Not Found\r\n" + _EMPTY)
            return
        body = self.document().model_dump_json().encode("ascii")
        await self._send(
            writer,
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            b"Content-Length: %d\r\nConnection: close\r\n\r\n" % len(body) + body,
        )

    async def _send(self, writer: asyncio.StreamWriter, data: bytes) -> None:
        try:
            async with asyncio.timeout(self._head_timeout):
                writer.write(data)
                await writer.drain()
        except (TimeoutError, OSError):
            return


class _HeadTooLargeError(Exception):
    """The head outgrew the reader's limit."""
