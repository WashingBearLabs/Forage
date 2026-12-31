"""Session credentials on the main socket: who is asking, and may they connect.

Two steps, both synchronous, both before any dial:

* :meth:`SessionAuthenticator.authenticate` runs before ``decide()`` and checks
  the credential only: ``Proxy-Authorization: Basic base64(<id>:<secret>)``.
* :meth:`_SessionContext.admit` runs after ``decide()`` and before the dial. It
  checks liveness again (a revoke may have landed during DNS), the per-session
  cap, and records the connection, with no ``await`` between the three. A
  revoke acknowledged before ``admit`` therefore refuses here, and one after
  it finds the connection tracked and aborts it: no SYN leaves after a revoke.

The header value is parsed into locals only. Neither the context nor a refusal
holds it or the secret, and no exception or log line here carries either.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import re
from collections.abc import Callable, Sequence
from typing import Final

from egress.auth import ConnectionHandle, Refusal, SessionContext
from egress.sessions import SessionTable

__all__ = ["Reaper", "SessionAuthenticator", "SessionConnections"]

_log = logging.getLogger("egress")

ABORT_WAIT_SECONDS: Final = 0.5
"""Bound on waiting for aborted handlers to unwind."""

_MAX_DECODED_BYTES: Final = 256
# base64 of 256 bytes is 344 characters; anything longer cannot decode to a fit.
_MAX_ENCODED_CHARS: Final = 344
_ID_PATTERN: Final = re.compile(r"[0-9a-f]{32}")
_SECRET_PATTERN: Final = re.compile(r"[A-Za-z0-9_-]+")

_NO_HEADER: Final = Refusal("no_session", 407, challenge=True)
_BAD_CREDENTIAL: Final = Refusal("no_session", 403)
_CLOSED: Final = Refusal("session_closed", 403)
_BUSY: Final = Refusal("session_busy", 503)


class SessionConnections:
    """``session id -> the handles currently admitted for it``."""

    def __init__(self) -> None:
        self._by_session: dict[str, set[ConnectionHandle]] = {}

    def __repr__(self) -> str:
        return f"SessionConnections(sessions={len(self._by_session)})"

    def count(self, session_id: str) -> int:
        return len(self._by_session.get(session_id, ()))

    def add(self, session_id: str, handle: ConnectionHandle) -> None:
        self._by_session.setdefault(session_id, set()).add(handle)

    def discard(self, session_id: str, handle: ConnectionHandle) -> None:
        """Idempotent: a handle that is not tracked is a no-op."""
        handles = self._by_session.get(session_id)
        if handles is None:
            return
        handles.discard(handle)
        if not handles:
            del self._by_session[session_id]

    def pop(self, session_id: str) -> set[ConnectionHandle]:
        """Remove and return a session's set, for a revoke to abort."""
        return self._by_session.pop(session_id, set())

    def total(self) -> int:
        return sum(len(h) for h in self._by_session.values())

    def abort_session(self, session_id: str) -> list[asyncio.Task[object]]:
        """Abort every connection of a session; return the handler tasks.

        Synchronous, and it logs and counts nothing: the listener writes the
        ``close`` line and counts it once per connection, in its cancellation
        path. ``abort`` is a transport abort, never a graceful ``close()``,
        which would wait for a non-reading peer's buffer to drain.
        """
        tasks: list[asyncio.Task[object]] = []
        for handle in self.pop(session_id):
            handle.abort("session_closed")
            task = handle.task
            if task is not None:
                tasks.append(task)
        return tasks

    async def abort_and_wait(self, session_id: str) -> int:
        """Abort a session's connections and wait until they are really closed.

        Returns the number aborted. The one caller-facing home of the sequence:
        the registry's ``on_close`` and the reaper both use it.
        """
        tasks = self.abort_session(session_id)
        # transport.abort() releases the fd on the next loop iteration.
        await asyncio.sleep(0)
        if tasks:
            await asyncio.wait(tasks, timeout=ABORT_WAIT_SECONDS)
        return len(tasks)


class _SessionContext:
    """One authenticated session, as the listener sees it."""

    __slots__ = (
        "_cap",
        "_clock",
        "_connections",
        "_table",
        "denied_hosts",
        "session_id",
    )

    def __init__(
        self,
        session_id: str,
        denied_hosts: frozenset[str],
        table: SessionTable,
        connections: SessionConnections,
        clock_mono: Callable[[], float],
        cap: int,
    ) -> None:
        self.session_id = session_id
        self.denied_hosts = denied_hosts
        self._table = table
        self._connections = connections
        self._clock = clock_mono
        self._cap = cap

    def __repr__(self) -> str:
        return f"SessionContext(session_id={self.session_id!r})"

    def admit(self, handle: ConnectionHandle) -> Refusal | None:
        # No await between the checks and the add: a revoke cannot interleave.
        if not self._table.is_live(self.session_id, self._clock()):
            return _CLOSED
        if self._connections.count(self.session_id) >= self._cap:
            return _BUSY
        self._connections.add(self.session_id, handle)
        return None

    def release(self, handle: ConnectionHandle) -> None:
        self._connections.discard(self.session_id, handle)


class SessionAuthenticator:
    """Implements the listener's ``Authenticator`` seam over a session table."""

    def __init__(
        self,
        table: SessionTable,
        clock_mono: Callable[[], float],
        *,
        max_connections_per_session: int,
    ) -> None:
        self._table = table
        self._clock = clock_mono
        self._cap = max_connections_per_session
        self.connections = SessionConnections()

    def __repr__(self) -> str:
        return f"SessionAuthenticator(cap={self._cap})"

    def authenticate(
        self, headers: Sequence[tuple[str, str]]
    ) -> SessionContext | Refusal:
        value = _header_value(headers)
        if value is None:
            return _NO_HEADER
        parsed = _parse_basic(value)
        if parsed is None:
            return _BAD_CREDENTIAL
        session_id, secret = parsed
        now = self._clock()
        state = self._table.authenticate(session_id, secret, now)
        if state == "unknown":
            return _BAD_CREDENTIAL
        if state == "closed":
            return _CLOSED
        session = self._table.live_session(session_id, now)
        if session is None:
            return _CLOSED
        return _SessionContext(
            session_id,
            session.denied_hosts,
            self._table,
            self.connections,
            self._clock,
            self._cap,
        )


def _header_value(headers: Sequence[tuple[str, str]]) -> str | None:
    for name, value in headers:
        if name.lower() == "proxy-authorization":
            return value
    return None


def _parse_basic(value: str) -> tuple[str, str] | None:
    """Return ``(id, secret)`` from a well-formed Basic value, else ``None``."""
    scheme, sep, encoded = value.partition(" ")
    if not sep or scheme.lower() != "basic":
        return None
    if not encoded or len(encoded) > _MAX_ENCODED_CHARS:
        return None
    try:
        raw = base64.b64decode(encoded, validate=True)
    except ValueError:
        return None
    if base64.b64encode(raw).decode("ascii") != encoded:
        return None
    if len(raw) > _MAX_DECODED_BYTES:
        return None
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError:
        return None
    if text.count(":") != 1:
        return None
    session_id, _, secret = text.partition(":")
    if _ID_PATTERN.fullmatch(session_id) is None:
        return None
    if _SECRET_PATTERN.fullmatch(secret) is None:
        return None
    return session_id, secret


class Reaper:
    """Closes lapsed sessions' connections on a timer.

    ``last_tick_mono`` starts at construction and advances only after a tick
    that raised nothing, so a reaper failing every tick shows a growing age.
    """

    def __init__(
        self,
        table: SessionTable,
        connections: SessionConnections,
        clock_mono: Callable[[], float],
        interval: float = 1.0,
    ) -> None:
        self._table = table
        self._connections = connections
        self._clock = clock_mono
        self._interval = interval
        self.last_tick_mono: float = clock_mono()

    def __repr__(self) -> str:
        return f"Reaper(interval={self._interval})"

    async def tick(self) -> None:
        """One pass. Raises after attempting every lapsed session."""
        failure: Exception | None = None
        for session_id in self._table.expire(self._clock()):
            try:
                count = await self._connections.abort_and_wait(session_id)
            except Exception as exc:
                failure = failure or exc
                continue
            _log.info("session_reaped session=%s count=%d", session_id, count)
        if failure is not None:
            raise failure

    async def run(self) -> None:
        while True:
            try:
                await self.tick()
                self.last_tick_mono = self._clock()
            except Exception as exc:
                _log.error("internal_error type=%s", type(exc).__name__)
            await asyncio.sleep(self._interval)
