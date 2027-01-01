"""The authenticated registration socket: register, renew and revoke sessions.

One message per connection: a newline-terminated JSON line, read within a
deadline, answered by one reply line. The server does not bind its own socket;
:meth:`RegistryServer.handle_connection` has the signature of the listener's
extension handler, and the listener (or a test helper) owns binding, mode and
unlinking.

Verification order. Each step runs only if the previous one passed, and nothing
touches the nonce store or the table before step 3:

1. strict decode, ``mac`` shape, then the HMAC over every other field;
2. field types, then the time checks on the wall clock with a high-water mark
   (``wall_hw``) so a backward clock step cannot make a captured message fresh;
3. the nonce store (purged by the high-water mark, bounded, never evicting);
4. the operation, against the session table.

Replies carry closed tokens only. Logs carry the operation, a session id or a
token, never the key, a secret, a MAC, a nonce, a timestamp or a snapshot.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import re
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Final, cast

from egress.auth import ConnectionHandle
from egress.registry_protocol import (
    MAX_LINE_BYTES,
    REGISTRY_COUNTER_KEYS,
    ProtocolError,
    canonical,
    decode_line,
    key_from_file,
    snapshot_bytes,
    validate_fields,
    verify,
)
from egress.sessions import SessionRefusedError, SessionTable
from pipeline import session_policy

__all__ = [
    "MAX_DISCARDING",
    "MAX_REGISTRY_CONNECTIONS",
    "RegistryServer",
]

_log = logging.getLogger("egress")

MAX_REGISTRY_CONNECTIONS: Final = 16
"""Registry connections served at once; bounds pre-MAC buffering to 4 MiB."""

MAX_DISCARDING: Final = 16
"""Connections in read-and-discard (busy or oversize refusals) at once."""

NONCE_CAPACITY: Final = 4096
WINDOW_SECONDS: Final = 30
NONCE_MARGIN_SECONDS: Final = 5
READ_DEADLINE_SECONDS: Final = 5.0
ON_CLOSE_TIMEOUT_SECONDS: Final = 1.0
CLOSE_TIMEOUT_SECONDS: Final = 0.8
KEY_RETRY_SECONDS: Final = 1.0

_MAC_SHAPE: Final = re.compile(r"[0-9a-f]{64}")
_DISCARD_CHUNK: Final = 65536

Reply = dict[str, object]


class _RefusedError(Exception):
    """Internal control flow: a refusal with its closed registry token."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class RegistryServer:
    """Serve registration messages against a :class:`SessionTable`."""

    def __init__(
        self,
        table: SessionTable,
        key: bytes | None,
        *,
        on_close: Callable[[str], Awaitable[int]],
        clock_wall: Callable[[], float] = time.time,
        clock_mono: Callable[[], float] = time.monotonic,
        started_at_wall: float,
        key_path: Path,
        read_deadline: float = READ_DEADLINE_SECONDS,
    ) -> None:
        self._table = table
        self._key = key
        self._on_close = on_close
        self._clock_wall = clock_wall
        self._clock_mono = clock_mono
        self._started_floor = math.floor(started_at_wall)
        self._key_path = key_path
        self._read_deadline = read_deadline
        self._wall_hw = started_at_wall
        self._nonces: dict[str, int] = {}
        self._counters: dict[str, int] = dict.fromkeys(REGISTRY_COUNTER_KEYS, 0)
        self._last_key_try = clock_mono()
        self._serving = 0
        self._discarding = 0
        self._tasks: set[asyncio.Task[object]] = set()
        self._closed = False

    # -- read-only views ---------------------------------------------------

    @property
    def key_available(self) -> bool:
        return self._key is not None

    @property
    def clock_regressed(self) -> bool:
        """True while the wall clock is more than the window behind its mark."""
        return self._clock_wall() < self._wall_hw - WINDOW_SECONDS

    @property
    def counters(self) -> dict[str, int]:
        """One int per ``REGISTRY_COUNTER_KEYS`` entry (a copy)."""
        return dict(self._counters)

    @property
    def nonce_count(self) -> int:
        return len(self._nonces)

    # -- connection handling -----------------------------------------------

    async def handle_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        handle: ConnectionHandle,
    ) -> None:
        """Serve one connection. The listener's extension-handler signature."""
        del handle
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        try:
            if self._closed:
                return
            await self._admit(reader, writer)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _log.error("internal_error type=%s", type(exc).__name__)
        finally:
            if task is not None:
                self._tasks.discard(task)
            with contextlib.suppress(Exception):
                writer.close()

    async def close(self) -> None:
        """Cancel every handler task and wait for them under one bound."""
        self._closed = True
        current = asyncio.current_task()
        pending = [t for t in self._tasks if t is not current]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.wait(pending, timeout=CLOSE_TIMEOUT_SECONDS)

    async def _admit(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._read_deadline
        if self._serving >= MAX_REGISTRY_CONNECTIONS:
            await self._early_refusal(reader, writer, "registry_busy", deadline)
            return
        self._serving += 1
        try:
            try:
                async with asyncio.timeout_at(deadline):
                    raw = await reader.readuntil(b"\n")
            except (TimeoutError, asyncio.IncompleteReadError):
                await self._send(writer, self._refuse("malformed"), deadline)
                return
            except asyncio.LimitOverrunError:
                raw = None
            if raw is not None and len(raw) - 1 <= MAX_LINE_BYTES:
                reply = await self._process(raw[:-1])
                await self._send(writer, reply, deadline)
                return
        finally:
            self._serving -= 1
        # Past the length cap: the serving slot is given up for a discard slot.
        await self._early_refusal(reader, writer, "oversize", deadline)

    # -- replies -----------------------------------------------------------

    def _count(self, key: str) -> None:
        self._counters[key] += 1

    def _refuse(self, reason: str) -> Reply:
        self._count(reason)
        _log.info("registry refuse reason=%s", reason)
        return {"ok": False, "reason": reason}

    def _accept(self, op: str, session_id: str, body: Reply) -> Reply:
        self._count("ok")
        _log.info("registry ok op=%s session=%s", op, session_id)
        return {"ok": True, **body}

    async def _send(
        self, writer: asyncio.StreamWriter, reply: Reply, deadline: float
    ) -> None:
        writer.write(canonical(reply) + b"\n")
        await self._drain(writer, deadline)

    async def _drain(self, writer: asyncio.StreamWriter, deadline: float) -> None:
        with contextlib.suppress(ConnectionError, TimeoutError, OSError):
            async with asyncio.timeout_at(deadline):
                await writer.drain()

    async def _early_refusal(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        reason: str,
        deadline: float,
    ) -> None:
        """Reply, drain, then read-and-discard until EOF or the deadline.

        Discarding lets a client still writing finish and read the reply
        instead of seeing a broken pipe. The pool is bounded: when it is full
        the reply is written without waiting and the connection closes.
        """
        reply = self._refuse(reason)
        if self._discarding >= MAX_DISCARDING:
            with contextlib.suppress(Exception):
                writer.write(canonical(reply) + b"\n")
            return
        self._discarding += 1
        try:
            await self._send(writer, reply, deadline)
            with contextlib.suppress(ConnectionError, TimeoutError, OSError):
                async with asyncio.timeout_at(deadline):
                    while await reader.read(_DISCARD_CHUNK):
                        pass
        finally:
            self._discarding -= 1

    # -- verification ------------------------------------------------------

    def _current_key(self) -> bytes | None:
        if self._key is not None:
            return self._key
        now = self._clock_mono()
        if now - self._last_key_try < KEY_RETRY_SECONDS:
            return None
        self._last_key_try = now
        # Never logged: the outcome is only whether a key now exists.
        with contextlib.suppress(ProtocolError):
            self._key = key_from_file(self._key_path)
        return self._key

    async def _process(self, line: bytes) -> Reply:
        wall_now = self._clock_wall()
        self._wall_hw = max(self._wall_hw, wall_now)
        key = self._current_key()
        if key is None:
            return self._refuse("registry_unavailable")
        try:
            message = self._authenticate(key, line)
            fields = validate_fields(message)
        except ProtocolError:
            return self._refuse("malformed")
        except _RefusedError as refusal:
            return self._refuse(refusal.reason)
        except Exception as exc:
            _log.error("internal_error type=%s", type(exc).__name__)
            return self._refuse("malformed")
        try:
            ts = cast(int, fields["ts"])
            self._check_time(ts, wall_now)
            self._take_nonce(cast(str, fields["nonce"]), ts)
            return await self._interpret(fields, wall_now)
        except _RefusedError as refusal:
            return self._refuse(refusal.reason)
        except Exception as exc:
            _log.error("internal_error type=%s", type(exc).__name__)
            return self._refuse("malformed")

    @staticmethod
    def _authenticate(key: bytes, line: bytes) -> dict[str, object]:
        message = decode_line(line)
        mac = message.get("mac")
        if not isinstance(mac, str) or _MAC_SHAPE.fullmatch(mac) is None:
            raise ProtocolError("malformed")
        signed = {k: v for k, v in message.items() if k != "mac"}
        if not verify(key, signed, mac):
            raise _RefusedError("bad_mac")
        return message

    def _check_time(self, ts: int, wall_now: float) -> None:
        if ts < self._started_floor:
            raise _RefusedError("stale")
        if ts < self._wall_hw - WINDOW_SECONDS or ts > wall_now + WINDOW_SECONDS:
            raise _RefusedError("stale")

    def _take_nonce(self, nonce: str, ts: int) -> None:
        horizon = self._wall_hw
        expired = [
            n
            for n, stamp in self._nonces.items()
            if stamp + WINDOW_SECONDS + NONCE_MARGIN_SECONDS < horizon
        ]
        for old in expired:
            del self._nonces[old]
        if nonce in self._nonces:
            raise _RefusedError("replay")
        if len(self._nonces) >= NONCE_CAPACITY:
            raise _RefusedError("registry_busy")
        self._nonces[nonce] = ts

    # -- operations --------------------------------------------------------

    async def _interpret(self, fields: dict[str, object], wall_now: float) -> Reply:
        op = str(fields["op"])
        now = self._clock_mono()
        lease = int(str(fields.get("lease", 0)))
        try:
            if op == "register":
                return self._register(fields, lease, now, wall_now)
            session_id = str(fields["id"])
            if op == "renew":
                expires = self._table.renew(session_id, lease, now, wall_now)
                return self._accept("renew", session_id, {"expires": expires})
            return await self._revoke(session_id, now)
        except SessionRefusedError as error:
            raise _RefusedError(error.reason) from None

    def _register(
        self, fields: dict[str, object], lease: int, now: float, wall_now: float
    ) -> Reply:
        snapshot = fields["snapshot"]
        if not isinstance(snapshot, dict):
            raise _RefusedError("malformed")
        try:
            policy = session_policy.parse(
                snapshot_bytes(cast(dict[str, object], snapshot))
            )
        except session_policy.SessionPolicyError:
            raise _RefusedError("bad_snapshot") from None
        credential = self._table.register(policy, lease, now, wall_now)
        return self._accept(
            "register",
            credential.id,
            {
                "id": credential.id,
                "secret": credential.secret,
                "expires": credential.expires_at,
            },
        )

    async def _revoke(self, session_id: str, now: float) -> Reply:
        self._table.revoke(session_id, now)
        try:
            await asyncio.wait_for(
                self._on_close(session_id), timeout=ON_CLOSE_TIMEOUT_SECONDS
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # The table already refuses the session, so the reply still goes.
            _log.error("internal_error type=%s", type(exc).__name__)
        return self._accept("revoke", session_id, {})
