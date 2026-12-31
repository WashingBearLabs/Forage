"""The proxy's session table: who may use it, until when, and what they may reach.

Pure. No logging, no sockets, no clock reads: every method takes an injected
**monotonic** ``now`` (float seconds) for leases and the reaper, and the two
that put an expiry on the wire (``register`` and ``renew``) also take
``wall_now``, from which the reply's ``expires`` is computed once as
``int(wall_now + remaining_lease)``.

Identity is proxy-issued. ``register`` draws the id (``secrets.token_hex(16)``,
redrawn while it collides with a live id or a tombstone, so an id is never
reissued while the table remembers it) and the secret
(``secrets.token_urlsafe(32)``). The table keeps only ``sha256(secret)``,
compared with ``hmac.compare_digest``; a tombstone keeps the digest too.

``authenticate`` checks the secret first in **every** state, so a wrong secret
for a live or a closed id is ``unknown``: the reply never reveals that an id
exists (ids are not secret; they appear in every ``allow`` log line).

Enforcement. Of the parsed :class:`SessionPolicy` the table keeps
``denied_hosts`` (a frozenset) for ``decide()`` to union with the operator's
denylist. The origin sets, threshold and the rest are stored but **not
enforced** here: per-session origin sets are T4.5.

A session whose ``now >= expires_at`` is closed whether or not :meth:`expire`
has run yet; ``expire`` only moves it to the bounded tombstone set and reports
its id so the caller can abort its connections. Sessions are never persisted:
a fresh table refuses every earlier credential as ``unknown``.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from collections import OrderedDict
from dataclasses import dataclass
from typing import Final, Literal

from egress.bounds import SessionsConfig
from egress.config import ProxyConfig
from egress.registry_protocol import SessionCredential
from egress.sessions_config import sessions_settings_from_config
from pipeline.session_policy import SessionPolicy

__all__ = [
    "MIN_LEASE_SECONDS",
    "TOMBSTONES_PER_SESSION",
    "AuthState",
    "SessionRefusedError",
    "SessionTable",
    "SessionsConfig",
    "SessionsStatus",
    "effective_session_cap",
    "sessions_settings_from_config",
]

MIN_LEASE_SECONDS: Final = 30
"""The shortest lease one call may ask for. Not configurable."""

TOMBSTONES_PER_SESSION: Final = 4
"""The tombstone set holds this many entries per ``max_sessions``."""

AuthState = Literal["live", "closed", "unknown"]

SessionRefusal = Literal[
    "bad_lease", "too_many_sessions", "unknown_session", "session_closed"
]


class SessionRefusedError(Exception):
    """A table operation refused, carrying only a closed registry token."""

    def __init__(self, reason: SessionRefusal) -> None:
        super().__init__(reason)
        self.reason: SessionRefusal = reason


@dataclass(frozen=True, slots=True)
class SessionsStatus:
    """What spec 4 reports about the session machinery. Carries no credential."""

    live: int
    max_sessions: int
    key_available: bool
    reaper_age_s: float
    clock_regressed: bool


def effective_session_cap(cfg: ProxyConfig) -> int:
    """Connections one session may hold: its cap, clamped to the global one."""
    return min(cfg.sessions.max_connections_per_session, cfg.bounds.max_connections)


def _digest(secret: str) -> bytes:
    return hashlib.sha256(secret.encode("utf-8")).digest()


# Compared against when an id is unknown, so a miss costs what a hit costs.
_NO_SUCH_DIGEST: Final = _digest(secrets.token_urlsafe(32))


@dataclass(frozen=True, slots=True)
class Session:
    """One registered session. Holds a digest of the secret, never the secret."""

    id: str
    secret_digest: bytes
    expires_at: float
    denied_hosts: frozenset[str]
    policy: SessionPolicy

    def __repr__(self) -> str:
        return f"Session(id={self.id!r})"


class SessionTable:
    """Live sessions plus bounded tombstones. One event loop, no locks."""

    def __init__(self, max_sessions: int, max_lease_seconds: int) -> None:
        self._max_sessions = max_sessions
        self._max_lease = max_lease_seconds
        self._live: dict[str, Session] = {}
        self._tombstones: OrderedDict[str, bytes] = OrderedDict()

    def __repr__(self) -> str:
        return (
            f"SessionTable(sessions={len(self._live)}, "
            f"tombstones={len(self._tombstones)})"
        )

    @property
    def max_sessions(self) -> int:
        return self._max_sessions

    def live_count(self, now: float) -> int:
        """Sessions whose lease has not lapsed, reaped or not."""
        return sum(1 for s in self._live.values() if now < s.expires_at)

    def _check_lease(self, lease_seconds: int) -> None:
        if (
            type(lease_seconds) is not int
            or not MIN_LEASE_SECONDS <= lease_seconds <= self._max_lease
        ):
            raise SessionRefusedError("bad_lease")

    def _fresh_id(self) -> str:
        while True:
            candidate = secrets.token_hex(16)
            if candidate not in self._live and candidate not in self._tombstones:
                return candidate

    def register(
        self,
        snapshot: SessionPolicy,
        lease_seconds: int,
        now: float,
        wall_now: float,
    ) -> SessionCredential:
        """Admit a session and return the only copy of its secret."""
        self._check_lease(lease_seconds)
        if self.live_count(now) >= self._max_sessions:
            raise SessionRefusedError("too_many_sessions")
        session_id = self._fresh_id()
        secret = secrets.token_urlsafe(32)
        self._live[session_id] = Session(
            id=session_id,
            secret_digest=_digest(secret),
            expires_at=now + lease_seconds,
            denied_hosts=frozenset(snapshot.denied_hosts),
            policy=snapshot,
        )
        return SessionCredential(session_id, secret, int(wall_now + lease_seconds))

    def authenticate(self, session_id: str, secret: str, now: float) -> AuthState:
        """Classify a presented credential; a wrong secret is always ``unknown``."""
        presented = _digest(secret)
        session = self._live.get(session_id)
        if session is not None:
            if not hmac.compare_digest(presented, session.secret_digest):
                return "unknown"
            return "live" if now < session.expires_at else "closed"
        tombstone = self._tombstones.get(session_id)
        if tombstone is None:
            hmac.compare_digest(presented, _NO_SUCH_DIGEST)
            return "unknown"
        return "closed" if hmac.compare_digest(presented, tombstone) else "unknown"

    def live_session(self, session_id: str, now: float) -> Session | None:
        """The session while it is live, else ``None``. No secret is involved."""
        session = self._live.get(session_id)
        if session is None or now >= session.expires_at:
            return None
        return session

    def is_live(self, session_id: str, now: float) -> bool:
        return self.live_session(session_id, now) is not None

    def renew(
        self, session_id: str, lease_seconds: int, now: float, wall_now: float
    ) -> int:
        """Set the expiry to ``now + lease`` and return the wire ``expires``."""
        self._check_lease(lease_seconds)
        session = self._live.get(session_id)
        if session is None:
            if session_id in self._tombstones:
                raise SessionRefusedError("session_closed")
            raise SessionRefusedError("unknown_session")
        if now >= session.expires_at:
            raise SessionRefusedError("session_closed")
        self._live[session_id] = Session(
            id=session.id,
            secret_digest=session.secret_digest,
            expires_at=now + lease_seconds,
            denied_hosts=session.denied_hosts,
            policy=session.policy,
        )
        return int(wall_now + lease_seconds)

    def revoke(self, session_id: str, now: float) -> None:
        """Close a live session; a closed one is a no-op, an unknown one refused."""
        session = self._live.get(session_id)
        if session is None:
            if session_id in self._tombstones:
                return
            raise SessionRefusedError("unknown_session")
        if now >= session.expires_at:
            # Lapsed but unreaped: already closed, and `expire` still reports it.
            return
        self._bury(session)

    def expire(self, now: float) -> list[str]:
        """Move every lapsed session to the tombstones; return their ids."""
        lapsed = [s for s in self._live.values() if now >= s.expires_at]
        for session in lapsed:
            self._bury(session)
        return [s.id for s in lapsed]

    def _bury(self, session: Session) -> None:
        del self._live[session.id]
        self._tombstones[session.id] = session.secret_digest
        limit = TOMBSTONES_PER_SESSION * self._max_sessions
        while len(self._tombstones) > limit:
            self._tombstones.popitem(last=False)
