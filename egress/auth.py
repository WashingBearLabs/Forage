"""The session seam: what the listener asks of whoever owns sessions.

Defined by the listener, filled by the sessions spec. Until then ``serve`` wires
``NoSessionAuthenticator``, so the proxy is never open without sessions.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol

from egress.tokens import TOKEN_DELIVERY, TOKEN_STATUSES, RefusalToken

if TYPE_CHECKING:
    from asyncio import transports


@dataclass(frozen=True, slots=True)
class Refusal:
    """A closed refusal: the token, the status it is sent with, and a challenge."""

    token: RefusalToken
    status: int
    challenge: bool = False

    def __post_init__(self) -> None:
        if self.status not in TOKEN_STATUSES.get(self.token, frozenset()):
            raise ValueError("status not allowed for token")


class ConnectionHandle:
    """One accepted connection, as the listener and the session owner see it.

    ``abort`` is synchronous and idempotent. The first call's reason is kept;
    the listener (not the caller) logs and counts it, in the handler's
    cancellation path.
    """

    def __init__(self, client: transports.WriteTransport | None) -> None:
        self._client = client
        self._upstream: transports.WriteTransport | None = None
        self._task: asyncio.Task[object] | None = None
        self._aborted = False
        self._abort_reason: RefusalToken | None = None
        # Filled by the listener once known; used only to label the close line.
        self.session_id: str | None = None
        self.kind: Literal["connect", "plain"] | None = None

    @property
    def task(self) -> asyncio.Task[object] | None:
        """The handler's task. Set once, by the server, at accept."""
        return self._task

    @property
    def aborted(self) -> bool:
        return self._aborted

    @property
    def abort_reason(self) -> RefusalToken | None:
        return self._abort_reason

    def bind_task(self, task: asyncio.Task[object]) -> None:
        """Record the handler task. A second call raises ``RuntimeError``."""
        if self._task is not None:
            raise RuntimeError("handler task already set")
        self._task = task

    def attach_upstream(self, transport: transports.WriteTransport) -> None:
        """Remember the upstream transport so ``abort`` can tear it down."""
        self._upstream = transport
        if self._aborted:
            transport.abort()

    def abort(self, reason: RefusalToken | None = None) -> None:
        """Abort both transports and cancel the handler. Safe to repeat."""
        if reason is not None and "post_response" not in TOKEN_DELIVERY.get(
            reason, frozenset()
        ):
            raise ValueError("token is not delivered after a response")
        if not self._aborted:
            self._aborted = True
            self._abort_reason = reason
        for transport in (self._client, self._upstream):
            if transport is not None:
                with contextlib.suppress(Exception):
                    transport.abort()
        task = self._task
        if task is not None and not task.done():
            task.cancel()


class SessionContext(Protocol):
    """What the listener needs from one authenticated session."""

    session_id: str
    denied_hosts: frozenset[str]

    def admit(self, handle: ConnectionHandle) -> Refusal | None:
        """Liveness, per-session cap and registration, before the dial."""
        ...

    def release(self, handle: ConnectionHandle) -> None:
        """Idempotent; a no-op for a handle never admitted."""
        ...


class Authenticator(Protocol):
    """Runs after the head is parsed and before ``decide()``."""

    def authenticate(
        self, headers: Sequence[tuple[str, str]]
    ) -> SessionContext | Refusal: ...


class NoSessionAuthenticator:
    """Refuses everything: no session exists yet."""

    def authenticate(
        self, headers: Sequence[tuple[str, str]]
    ) -> SessionContext | Refusal:
        del headers
        return Refusal("no_session", 403)
