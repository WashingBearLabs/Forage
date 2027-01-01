"""A typed client for the registration socket.

It signs, sends and parses one registry message per call, so no caller
hand-rolls the protocol. It imports only the standard library,
``pipeline.session_policy`` and ``egress.registry_protocol``, and it logs
nothing: a failure is an :class:`EgressRegistryError` carrying one closed
token, never the key, a MAC, a secret or a snapshot.

``build_line`` and ``send_line`` are the raw-line hook: replaying a captured
line is calling ``send_line`` twice with the same bytes. ``send_line`` does no
size check, so a test can put an oversize line on the wire; ``build_line``
(and so ``register``, ``renew`` and ``revoke``) refuses one locally.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
import time
from collections.abc import Callable
from typing import Final, cast

from egress.registry_protocol import (
    CLIENT_REASONS,
    MAX_LINE_BYTES,
    OPS,
    REGISTRY_REASONS,
    SessionCredential,
    canonical,
    generate_key,
    key_from_file,
    sign,
)
from pipeline import session_policy
from pipeline.session_policy import SessionPolicy

__all__ = [
    "EgressRegistryClient",
    "EgressRegistryError",
    "SessionCredential",
    "generate_key",
    "key_from_file",
]

_ALL_REASONS: Final[frozenset[str]] = frozenset(REGISTRY_REASONS) | frozenset(
    CLIENT_REASONS
)


class EgressRegistryError(Exception):
    """A registry call failed. ``reason`` is a closed token."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason: str = reason


def _bad_reply() -> EgressRegistryError:
    return EgressRegistryError("registry_bad_reply")


class EgressRegistryClient:
    """Register, renew and revoke sessions over the registry unix socket."""

    def __init__(
        self,
        socket_path: str,
        key: bytes,
        *,
        clock: Callable[[], float] = time.time,
        timeout: float = 5.0,
    ) -> None:
        self._socket_path = socket_path
        self._key = key
        self._clock = clock
        self._timeout = timeout

    # -- the raw-line hook -------------------------------------------------

    def build_line(self, op: str, **fields: object) -> bytes:
        """The exact signed, newline-terminated line a call would send."""
        if op not in OPS:
            raise ValueError("unknown op")
        body: dict[str, object] = {
            "op": op,
            "nonce": secrets.token_hex(16),
            "ts": int(self._clock()),
            **fields,
        }
        line = canonical({**body, "mac": sign(self._key, body)})
        if len(line) > MAX_LINE_BYTES:
            raise EgressRegistryError("oversize")
        return line + b"\n"

    async def send_line(self, line: bytes) -> dict[str, object]:
        """Send a prebuilt line and return the parsed reply object."""
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(
                    self._socket_path, limit=MAX_LINE_BYTES + 2
                ),
                self._timeout,
            )
        except TimeoutError:
            raise EgressRegistryError("registry_timeout") from None
        except OSError:
            raise EgressRegistryError("registry_unreachable") from None
        try:
            raw = await self._exchange(reader, writer, line)
        finally:
            with contextlib.suppress(Exception):
                writer.close()
        return self._parse(raw)

    async def _exchange(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        line: bytes,
    ) -> bytes:
        try:
            async with asyncio.timeout(self._timeout):
                # A refusal may arrive while we are still writing, so a failed
                # write is not final: one reply line is still read.
                with contextlib.suppress(OSError):
                    writer.write(line)
                    await writer.drain()
                try:
                    raw = await reader.readline()
                except (OSError, asyncio.LimitOverrunError, ValueError):
                    raw = b""
        except TimeoutError:
            raise EgressRegistryError("registry_timeout") from None
        if not raw:
            raise EgressRegistryError("registry_unreachable")
        if not raw.endswith(b"\n"):
            raise _bad_reply()
        return raw

    @staticmethod
    def _parse(raw: bytes) -> dict[str, object]:
        try:
            loaded: object = json.loads(raw)
        except (ValueError, RecursionError):
            raise _bad_reply() from None
        if not isinstance(loaded, dict):
            raise _bad_reply()
        reply = cast(dict[str, object], loaded)
        ok = reply.get("ok")
        if ok is False:
            reason = reply.get("reason")
            if isinstance(reason, str) and reason in REGISTRY_REASONS:
                return reply
            raise _bad_reply()
        if ok is not True:
            raise _bad_reply()
        return reply

    async def _call(self, op: str, **fields: object) -> dict[str, object]:
        reply = await self.send_line(self.build_line(op, **fields))
        if reply["ok"] is False:
            raise EgressRegistryError(cast(str, reply["reason"]))
        return reply

    # -- operations --------------------------------------------------------

    async def register(
        self, snapshot: SessionPolicy, lease_seconds: int
    ) -> SessionCredential:
        reply = await self._call(
            "register",
            lease=lease_seconds,
            snapshot=json.loads(session_policy.serialise(snapshot)),
        )
        session_id, secret, expires = (
            reply.get("id"),
            reply.get("secret"),
            reply.get("expires"),
        )
        if (
            not isinstance(session_id, str)
            or not isinstance(secret, str)
            or type(expires) is not int
        ):
            raise _bad_reply()
        return SessionCredential(session_id, secret, expires)

    async def renew(self, session_id: str, lease_seconds: int) -> int:
        reply = await self._call("renew", id=session_id, lease=lease_seconds)
        expires = reply.get("expires")
        if type(expires) is not int:
            raise _bad_reply()
        return expires

    async def revoke(self, session_id: str) -> None:
        await self._call("revoke", id=session_id)
