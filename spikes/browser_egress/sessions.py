"""Session table and registration protocol for the browser-control spike (throwaway).

Spec 2 US-002. Pure: no sockets, no logging, no Playwright. The proxy owns the
transport and the log lines; this module owns *what a session is* and *which
registration messages are acceptable*.

A session is an opaque id, a secret (held only as a SHA-256 digest, compared
with ``hmac.compare_digest``), a host allowlist and a lease. The table enforces:

* at most ``MAX_SESSIONS`` live sessions and ``MAX_HOSTS`` hosts per session;
* **narrow-only**: a session's hosts must be a subset of the global allowlist
  (``registration_widens`` otherwise);
* ids are never reused in a run: a live **or closed** id is ``session_exists``;
* a closed (revoked or lapsed) session is remembered as a *tombstone* so its
  credential answers ``session_closed`` rather than ``no_session``. Tombstones
  hold the digest, never the secret, and are bounded.

Registration messages are one JSON object, at most ``MAX_MESSAGE`` bytes, each
authenticated by ``mac`` = HMAC-SHA256 over the other fields with a per-run key.
There is no replay protection (the socket is reachable only by the controller
and the proxy); that is a recorded residual, not a gap.

**Port per session (spec 2 US-003).** In port mode a ``register`` carries no
secret (one is refused as ``malformed``): the session's identity is the listener
the proxy opens for it. ``PortAllocator`` draws that listener's port (topology A,
from a configured range, never reused within a run) or pool slot (topology B,
``sess-N.sock`` behind the relay's ``3200+N``; the fixed pool forces a closed
slot to be reused) at random, and ``reply`` returns it.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import random
import re
import secrets
import time
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal, cast

MAX_SESSIONS = 64
MAX_HOSTS = 64
MAX_MESSAGE = 16 * 1024
LEASE_SECONDS = 15 * 60.0
MAX_TOMBSTONES = 1024
MIN_KEY_BYTES = 16
PORT_POOL_BASE = 3200
"""Topology B: the relay's loopback port for slot N is ``PORT_POOL_BASE + N``."""
PORT_POOL_SIZE = 64
MAX_PORT_RANGE = 4096

REGISTRY_REASONS: frozenset[str] = frozenset(
    {
        "bad_mac",
        "malformed",
        "no_port",
        "oversize",
        "registration_widens",
        "session_exists",
        "too_many_hosts",
        "too_many_sessions",
        "unknown_session",
    }
)
"""The closed set of ``registry refuse reason=`` tokens."""

_ID_RE = re.compile(r"[0-9a-f]{16}")
_SECRET_RE = re.compile(r"[A-Za-z0-9_-]{16,128}")
_OPS = frozenset({"register", "renew", "revoke"})


class RegistryError(Exception):
    """A registration refused with a closed token, never with message text."""

    def __init__(self, reason: str, session_id: str | None = None) -> None:
        super().__init__(reason)
        self.reason = reason if reason in REGISTRY_REASONS else "malformed"
        self.session_id = session_id


def digest(secret: str) -> bytes:
    return hashlib.sha256(secret.encode("utf-8")).digest()


@dataclass(frozen=True, slots=True)
class Session:
    session_id: str
    secret_digest: bytes
    hosts: frozenset[str]
    expires: float


@dataclass(frozen=True, slots=True)
class AuthResult:
    """``ok`` (``session`` set), ``closed`` (a closed credential) or ``unknown``."""

    kind: Literal["ok", "closed", "unknown"]
    session: Session | None = None


class SessionTable:
    """Live sessions plus bounded tombstones. Single-threaded (one event loop)."""

    def __init__(
        self,
        global_allowlist: Sequence[str],
        *,
        clock: Callable[[], float] = time.monotonic,
        lease_seconds: float = LEASE_SECONDS,
        max_sessions: int = MAX_SESSIONS,
        max_hosts: int = MAX_HOSTS,
    ) -> None:
        self._global = frozenset(global_allowlist)
        self._clock = clock
        self._lease = lease_seconds
        self._max_sessions = max_sessions
        self._max_hosts = max_hosts
        self._live: dict[str, Session] = {}
        self._closed: OrderedDict[str, bytes] = OrderedDict()

    def __len__(self) -> int:
        return len(self._live)

    def live_ids(self) -> list[str]:
        return list(self._live)

    def register(self, session_id: str, secret: str, hosts: Sequence[str]) -> None:
        """Add a session; ``hosts`` are already canonical."""
        if session_id in self._live or session_id in self._closed:
            raise RegistryError("session_exists", session_id)
        unique = frozenset(hosts)
        if len(unique) > self._max_hosts:
            raise RegistryError("too_many_hosts", session_id)
        if not unique <= self._global:
            raise RegistryError("registration_widens", session_id)
        if len(self._live) >= self._max_sessions:
            raise RegistryError("too_many_sessions", session_id)
        self._live[session_id] = Session(
            session_id, digest(secret), unique, self._clock() + self._lease
        )

    def renew(self, session_id: str) -> None:
        session = self._live.get(session_id)
        if session is None or session.expires <= self._clock():
            raise RegistryError("unknown_session", session_id)
        self._live[session_id] = Session(
            session_id,
            session.secret_digest,
            session.hosts,
            self._clock() + self._lease,
        )

    def revoke(self, session_id: str) -> None:
        """Close a live session; a closed or unknown id is ``unknown_session``."""
        session = self._live.pop(session_id, None)
        if session is None:
            raise RegistryError("unknown_session", session_id)
        self._bury(session)

    def expire(self) -> list[str]:
        """Close every session whose lease has lapsed; return their ids."""
        now = self._clock()
        lapsed = [s for s in self._live.values() if s.expires <= now]
        for session in lapsed:
            del self._live[session.session_id]
            self._bury(session)
        return [s.session_id for s in lapsed]

    def _bury(self, session: Session) -> None:
        self._closed[session.session_id] = session.secret_digest
        while len(self._closed) > MAX_TOMBSTONES:
            self._closed.popitem(last=False)

    def is_live(self, session_id: str) -> bool:
        """True while the session exists and its lease has not lapsed."""
        return self.live(session_id) is not None

    def live(self, session_id: str) -> Session | None:
        """The session while it exists and its lease has not lapsed, else ``None``."""
        session = self._live.get(session_id)
        if session is None or session.expires <= self._clock():
            return None
        return session

    def authenticate(self, session_id: str, secret: str) -> AuthResult:
        """Classify a presented credential. A wrong secret is ``unknown``."""
        presented = digest(secret)
        session = self._live.get(session_id)
        if session is not None:
            if not hmac.compare_digest(presented, session.secret_digest):
                return AuthResult("unknown")
            if session.expires <= self._clock():
                return AuthResult("closed")
            return AuthResult("ok", session)
        tombstone = self._closed.get(session_id)
        if tombstone is not None and hmac.compare_digest(presented, tombstone):
            return AuthResult("closed")
        return AuthResult("unknown")


# ---------------------------------------------------------------------------
# Registration messages
# ---------------------------------------------------------------------------


def _signed_bytes(body: dict[str, Any]) -> bytes:
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sign(key: bytes, body: dict[str, Any]) -> str:
    """Hex HMAC-SHA256 of ``body`` (without ``mac``) in canonical JSON."""
    return hmac.new(key, _signed_bytes(body), hashlib.sha256).hexdigest()


def encode_message(key: bytes, body: dict[str, Any]) -> bytes:
    """One newline-terminated, signed message (the controller's client uses this)."""
    return json.dumps({**body, "mac": sign(key, body)}).encode("utf-8") + b"\n"


def _verified_body(key: bytes, raw: bytes) -> dict[str, Any]:
    if len(raw) > MAX_MESSAGE:
        raise RegistryError("oversize")
    try:
        parsed: object = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise RegistryError("malformed") from None
    if not isinstance(parsed, dict):
        raise RegistryError("malformed")
    items = cast("dict[Any, Any]", parsed)
    message: dict[str, Any] = {str(k): v for k, v in items.items()}
    mac = message.pop("mac", None)
    if not isinstance(mac, str):
        raise RegistryError("bad_mac")
    expected = sign(key, message)
    if not hmac.compare_digest(mac.encode("utf-8"), expected.encode("ascii")):
        raise RegistryError("bad_mac")
    return message


@dataclass(frozen=True, slots=True)
class Applied:
    """A registration that took effect: ``op`` and the session it concerned."""

    op: str
    session_id: str


def apply_message(
    table: SessionTable,
    key: bytes,
    raw: bytes,
    canonical: Callable[[str], str | None],
    *,
    port_mode: bool = False,
) -> Applied:
    """Verify, validate and apply one message; raise ``RegistryError`` otherwise.

    The MAC is checked before any field is interpreted. Nothing in the message
    (secret included) reaches an exception. With ``port_mode`` a ``register``
    must carry **no** secret; the table holds the digest of a throwaway one, so
    no credential can ever authenticate a port-mode session.
    """
    message = _verified_body(key, raw)
    op = message.get("op")
    session_id = message.get("id")
    if (
        not isinstance(op, str)
        or op not in _OPS
        or not isinstance(session_id, str)
        or not _ID_RE.fullmatch(session_id)
    ):
        raise RegistryError("malformed")
    if op == "renew":
        table.renew(session_id)
    elif op == "revoke":
        table.revoke(session_id)
    else:
        secret = message.get("secret")
        hosts_raw: object = message.get("hosts")
        if port_mode:
            if "secret" in message:
                raise RegistryError("malformed", session_id)
            secret = secrets.token_urlsafe(32)
        if (
            not isinstance(secret, str)
            or not _SECRET_RE.fullmatch(secret)
            or not isinstance(hosts_raw, list)
        ):
            raise RegistryError("malformed", session_id)
        entries = cast("list[Any]", hosts_raw)
        if len(entries) > MAX_HOSTS:
            raise RegistryError("too_many_hosts", session_id)
        hosts: list[str] = []
        for entry in entries:
            host = canonical(entry) if isinstance(entry, str) else None
            if host is None:
                raise RegistryError("malformed", session_id)
            hosts.append(host)
        table.register(session_id, secret, hosts)
    return Applied(op, session_id)


def reply(error: RegistryError | None, extra: dict[str, int] | None = None) -> bytes:
    """The one-line reply: ``{"ok": true}`` or ``{"ok": false, "reason": token}``.

    ``extra`` (port mode) adds the session's ``port`` or ``slot`` to a success.
    """
    body: dict[str, Any] = {"ok": True, **(extra or {})}
    if error is not None:
        body = {"ok": False, "reason": error.reason}
    return json.dumps(body).encode("utf-8") + b"\n"


# ---------------------------------------------------------------------------
# Port per session (spec 2 US-003)
# ---------------------------------------------------------------------------


def parse_port_range(raw: str) -> range:
    """``low-high`` inclusive, unprivileged, at most ``MAX_PORT_RANGE`` ports."""
    low_text, sep, high_text = raw.strip().partition("-")
    if not sep or not low_text.isdigit() or not high_text.isdigit():
        raise ValueError("port range")
    low, high = int(low_text), int(high_text)
    if not 1024 <= low <= high <= 65535 or high - low + 1 > MAX_PORT_RANGE:
        raise ValueError("port range")
    return range(low, high + 1)


class PortAllocator:
    """Draw session ports (or pool slots) at random from a fixed candidate set.

    ``reuse=False`` (topology A): a value is handed out at most once per run,
    even after its session closes, so a stale port can never name a new
    session. ``reuse=True`` (topology B's fixed pool): a released slot may be
    drawn again. Exhaustion is ``no_port``. The draw uses ``SystemRandom`` by
    default, so the next port is not predictable from earlier ones.
    """

    def __init__(
        self,
        candidates: Sequence[int],
        *,
        reuse: bool,
        rng: random.Random | None = None,
    ) -> None:
        self._candidates = tuple(dict.fromkeys(candidates))
        self._reuse = reuse
        self._rng = rng or random.SystemRandom()
        self._in_use: set[int] = set()
        self._spent: set[int] = set()

    @property
    def in_use(self) -> frozenset[int]:
        return frozenset(self._in_use)

    @property
    def spent(self) -> frozenset[int]:
        """Every value ever handed out (or burnt by a failed bind)."""
        return frozenset(self._spent)

    def allocate(self) -> int:
        blocked = self._in_use if self._reuse else self._in_use | self._spent
        free = [c for c in self._candidates if c not in blocked]
        if not free:
            raise RegistryError("no_port")
        value = self._rng.choice(free)
        self._in_use.add(value)
        self._spent.add(value)
        return value

    def release(self, value: int) -> None:
        self._in_use.discard(value)


# ---------------------------------------------------------------------------
# The scenario fixture (tests/spike_browser_egress/fixtures/sessions.yaml)
# ---------------------------------------------------------------------------

REQUEST_KINDS: frozenset[str] = frozenset({"navigation", "subresource", "fetch"})
SCENARIOS = ("isolation", "same_host")


class FixtureError(Exception):
    """A malformed scenario fixture. Carries no fixture text."""


@dataclass(frozen=True, slots=True)
class FixtureRequest:
    host: str
    kind: str


@dataclass(frozen=True, slots=True)
class FixtureSession:
    name: str
    hosts: tuple[str, ...]
    requests: tuple[FixtureRequest, ...]


@dataclass(frozen=True, slots=True)
class Scenario:
    sessions: tuple[FixtureSession, ...]
    allowed: frozenset[tuple[str, str]]
    refuse: dict[str, int]
    challenge: int


@dataclass(frozen=True, slots=True)
class Fixture:
    global_allowlist: tuple[str, ...]
    scenarios: dict[str, Scenario]


def _mapping(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise FixtureError("expected a mapping")
    return {str(k): v for k, v in cast("dict[Any, Any]", value).items()}


def _sequence(value: object) -> list[Any]:
    if not isinstance(value, list):
        raise FixtureError("expected a list")
    return list(cast("list[Any]", value))


def _text(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise FixtureError("expected a non-empty string")
    return value


def _parse_scenario(block: dict[str, Any]) -> Scenario:
    parsed: list[FixtureSession] = []
    for raw in _sequence(block.get("sessions")):
        item = _mapping(raw)
        requests: list[FixtureRequest] = []
        for request in _sequence(item.get("requests")):
            entry = _mapping(request)
            kind = _text(entry.get("kind"))
            if kind not in REQUEST_KINDS:
                raise FixtureError("unknown request kind")
            requests.append(FixtureRequest(_text(entry.get("host")), kind))
        parsed.append(
            FixtureSession(
                _text(item.get("name")),
                tuple(_text(h) for h in _sequence(item.get("hosts"))),
                tuple(requests),
            )
        )
    expected = _mapping(block.get("expected"))
    allowed = frozenset(
        (_text(pair[0]), _text(pair[1]))
        for pair in (_sequence(p) for p in _sequence(expected.get("allowed")))
        if len(pair) == 2
    )
    refuse = {k: int(v) for k, v in _mapping(expected.get("refuse")).items()}
    challenge = expected.get("challenge")
    if not isinstance(challenge, int):
        raise FixtureError("challenge must be an integer")
    names = [s.name for s in parsed]
    if len(set(names)) != len(names) or set(refuse) != set(names):
        raise FixtureError("session names must be unique and all have a refuse count")
    return Scenario(tuple(parsed), allowed, refuse, challenge)


def parse_fixture(data: object) -> Fixture:
    """Validate the fixture's shape (the file itself is read by the caller)."""
    top = _mapping(data)
    scenarios = {
        "isolation": _parse_scenario(top),
        "same_host": _parse_scenario(_mapping(top.get("same_host"))),
    }
    allowlist = tuple(_text(h) for h in _sequence(top.get("global_allowlist")))
    for scenario in scenarios.values():
        for session in scenario.sessions:
            if not set(session.hosts) <= set(allowlist):
                raise FixtureError("a session widens the global allowlist")
    return Fixture(allowlist, scenarios)
