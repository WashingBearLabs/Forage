"""Test-only helpers for building an in-process egress proxy.

Specs 3, 4 and 5 build proxies only through ``make_server``. Nothing here ships.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from pathlib import Path

from egress.auth import Authenticator, ConnectionHandle, Refusal, SessionContext
from egress.bounds import Bounds, ListenerConfig
from egress.metrics import EgressMetrics
from egress.resolve import Resolver
from egress.server import EgressServer, OpenUpstream
from egress.types import ANY_HOST, AddressClassSwitches, EgressConfig, Pinned

PUBLIC_ADDRESS = "93.184.216.34"


class AllowAllContext:
    """A session context that admits everything and records what it was asked."""

    def __init__(self, session_id: str = "s-test") -> None:
        self.session_id = session_id
        self.denied_hosts: frozenset[str] = frozenset()
        self.admitted: list[ConnectionHandle] = []
        self.released: list[ConnectionHandle] = []

    def admit(self, handle: ConnectionHandle) -> Refusal | None:
        self.admitted.append(handle)
        return None

    def release(self, handle: ConnectionHandle) -> None:
        self.released.append(handle)


class AllowAllAuthenticator:
    """Authenticates every request as the one shared ``AllowAllContext``."""

    def __init__(self) -> None:
        self.context = AllowAllContext()

    def authenticate(
        self, headers: Sequence[tuple[str, str]]
    ) -> SessionContext | Refusal:
        del headers
        return self.context


async def refuse_all_open_upstream(
    pin: Pinned, *, timeout: float
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    del pin, timeout
    raise ConnectionRefusedError


def stub_resolver(address: str = PUBLIC_ADDRESS) -> Resolver:
    """A resolver that answers every name with one fixed address."""
    return Resolver(lambda host, port: [(address, 0)], max_concurrency=2)


def default_egress_config() -> EgressConfig:
    return EgressConfig(
        hosts=ANY_HOST,
        ports=frozenset({80, 443}),
        switches=AddressClassSwitches(
            private=True, loopback=False, link_local=False, metadata=False
        ),
        denied=(),
        dns_timeout=5.0,
    )


def make_server(
    socket_dir: Path,
    *,
    egress: EgressConfig | None = None,
    bounds: Bounds | None = None,
    authenticator: Authenticator | None = None,
    open_upstream: OpenUpstream | None = None,
    resolver: Resolver | None = None,
) -> EgressServer:
    """Build an unstarted proxy whose sockets live in ``socket_dir``."""
    return EgressServer(
        egress if egress is not None else default_egress_config(),
        ListenerConfig(
            socket_path=str(socket_dir / "proxy.sock"),
            background_socket_path=str(socket_dir / "background.sock"),
        ),
        bounds if bounds is not None else Bounds(),
        authenticator=authenticator or AllowAllAuthenticator(),
        open_upstream=open_upstream or refuse_all_open_upstream,
        resolver=resolver if resolver is not None else stub_resolver(),
        metrics=EgressMetrics(),
    )
