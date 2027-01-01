"""Assemble the session machinery and mount it on the listener.

``serve`` builds one :class:`SessionsWiring` from the effective config: the
table, the key (a missing one degrades, it does not refuse boot), the
authenticator, the registry and the reaper. It reaches the server only through
spec 2's extension points.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path

from egress.config import ProxyConfig
from egress.registry import RegistryServer
from egress.registry_protocol import MAX_LINE_BYTES, ProtocolError, key_from_file
from egress.server import EgressServer
from egress.session_auth import Reaper, SessionAuthenticator
from egress.sessions import SessionsStatus, SessionTable, effective_session_cap

__all__ = ["SessionsWiring"]


def _load_key(path: Path) -> bytes | None:
    try:
        return key_from_file(path)
    except ProtocolError:
        return None


class SessionsWiring:
    """The table, authenticator, registry and reaper, built from one config."""

    def __init__(
        self,
        cfg: ProxyConfig,
        *,
        clock_wall: Callable[[], float] = time.time,
        clock_mono: Callable[[], float] = time.monotonic,
    ) -> None:
        sessions = cfg.sessions
        self._cfg = cfg
        self._clock = clock_mono
        self.table = SessionTable(sessions.max_sessions, sessions.max_lease_seconds)
        key_path = Path(sessions.registry_key_file)
        self.authenticator = SessionAuthenticator(
            self.table,
            clock_mono,
            max_connections_per_session=effective_session_cap(cfg),
        )
        self.registry = RegistryServer(
            self.table,
            _load_key(key_path),
            on_close=self.authenticator.connections.abort_and_wait,
            clock_wall=clock_wall,
            clock_mono=clock_mono,
            started_at_wall=clock_wall(),
            key_path=key_path,
        )
        self.reaper = Reaper(self.table, self.authenticator.connections, clock_mono)

    @property
    def clamped(self) -> bool:
        return (
            self._cfg.sessions.max_connections_per_session
            > self._cfg.bounds.max_connections
        )

    def sessions_status(self) -> SessionsStatus:
        return SessionsStatus(
            live=self.table.live_count(self._clock()),
            max_sessions=self.table.max_sessions,
            key_available=self.registry.key_available,
            reaper_age_s=self._clock() - self.reaper.last_tick_mono,
            clock_regressed=self.registry.clock_regressed,
        )

    def registry_counters(self) -> dict[str, int]:
        return self.registry.counters

    def mount(self, server: EgressServer) -> None:
        server.add_listener(
            Path(self._cfg.sessions.registry_socket_path),
            self.registry.handle_connection,
            limit=MAX_LINE_BYTES + 2,
        )
        server.on_shutdown(self.registry.close)
        server.add_background_task(self.reaper.run)
        server.add_started_fields(
            lambda: {"session_cap": "clamped" if self.clamped else "ok"}
        )
