"""Test-only harness for the conformance cases: an in-process proxy and stubs.

Nothing here ships. The proxy is the real ``EgressServer`` with the real session
machinery, bound under ``short_socket_dir``; upstreams are socketpairs served by
an echo task, because pytest-socket blocks loopback TCP.
"""

from __future__ import annotations

import asyncio
import dataclasses
import socket
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

from egress.bounds import SessionsConfig
from egress.config import ProxyConfig, load_proxy_config
from egress.metrics import EgressMetrics
from egress.registry_protocol import generate_key
from egress.resolve import Resolver
from egress.server import EgressServer
from egress.types import (
    ANY_HOST,
    AddressClassSwitches,
    EgressConfig,
    Pinned,
)
from egress.wiring import SessionsWiring
from scripts.egress_conformance.cases import Endpoints
from scripts.egress_conformance.registry import PLAIN_BODY
from tests.test_egress_server import running

LAN_ADDRESS = "10.0.0.5"
KEY = generate_key()[:-1]
ConnPair = tuple[asyncio.StreamReader, asyncio.StreamWriter]

_PLAIN_REPLY = (
    b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s"
    % (len(PLAIN_BODY), PLAIN_BODY)
)


async def _serve_upstream(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    try:
        first = await reader.read(4096)
        if first.startswith(b"GET "):
            writer.write(_PLAIN_REPLY)
            await writer.drain()
            return
        while first:
            writer.write(first)
            await writer.drain()
            first = await reader.read(4096)
    except (OSError, asyncio.CancelledError):
        pass
    finally:
        writer.close()


class EchoUpstreams:
    """An ``open_upstream`` whose every dial reaches an in-memory echo target."""

    def __init__(self) -> None:
        self._tasks: set[asyncio.Task[None]] = set()

    async def __call__(self, pin: Pinned, *, timeout: float) -> ConnPair:
        del pin, timeout
        a, b = socket.socketpair()
        reader, writer = await asyncio.open_connection(sock=b)
        task = asyncio.ensure_future(_serve_upstream(reader, writer))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return await asyncio.open_connection(sock=a)


def conformance_config() -> EgressConfig:
    """Shipped defaults, plus the one operator denial the cases use."""
    return EgressConfig(
        hosts=ANY_HOST,
        ports=frozenset({80, 443}),
        switches=AddressClassSwitches(
            private=True, loopback=False, link_local=False, metadata=False
        ),
        denied=("denied.test",),
        dns_timeout=5.0,
    )


def proxy_config(root: Path) -> ProxyConfig:
    (root / "reg").mkdir(exist_ok=True)
    (root / "adm").mkdir(exist_ok=True)
    key_file = root / "registry.key"
    key_file.write_bytes(KEY + b"\n")
    key_file.chmod(0o600)
    base = load_proxy_config()
    return dataclasses.replace(
        base,
        listener=dataclasses.replace(
            base.listener,
            socket_path=str(root / "proxy.sock"),
            background_socket_path=str(root / "background.sock"),
        ),
        admin_socket_path=str(root / "adm" / "a.sock"),
        sessions=SessionsConfig(
            registry_socket_path=str(root / "reg" / "r.sock"),
            registry_key_file=str(key_file),
        ),
    )


def endpoints_for(cfg: ProxyConfig, *, timeout: float = 5.0) -> Endpoints:
    return Endpoints(
        cfg.listener.socket_path,
        cfg.listener.background_socket_path,
        cfg.sessions.registry_socket_path,
        KEY,
        timeout=timeout,
    )


@asynccontextmanager
async def conformance_proxy(
    root: Path, *, timeout: float = 5.0
) -> AsyncGenerator[Endpoints]:
    """The real proxy and registry, running; yields where to reach them."""
    cfg = proxy_config(root)
    wiring = SessionsWiring(cfg)
    server = EgressServer(
        conformance_config(),
        cfg.listener,
        cfg.bounds,
        authenticator=wiring.authenticator,
        open_upstream=EchoUpstreams(),
        resolver=Resolver(lambda host, port: [(LAN_ADDRESS, 0)], max_concurrency=2),
        metrics=EgressMetrics(),
    )
    wiring.mount(server)
    async with running(server):
        yield endpoints_for(cfg, timeout=timeout)


async def _stub_client(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, *, refuse: bool
) -> None:
    try:
        head = await reader.readuntil(b"\r\n\r\n")
        if refuse:
            writer.write(
                b"HTTP/1.1 403 Forbidden\r\nX-Egress-Refused: denied_host\r\n"
                b"Content-Length: 0\r\nConnection: close\r\n\r\n"
            )
            await writer.drain()
            return
        if head.startswith(b"GET "):
            writer.write(_PLAIN_REPLY)
            await writer.drain()
            return
        writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        await writer.drain()
        while data := await reader.read(4096):
            writer.write(data)
            await writer.drain()
    except (OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        pass
    finally:
        writer.close()


@asynccontextmanager
async def stub_proxy(path: Path, *, refuse: bool) -> AsyncGenerator[str]:
    """A proxy double on *path*: ``refuse`` says 403 to all, else accepts all."""

    async def handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        await _stub_client(reader, writer, refuse=refuse)

    server = await asyncio.start_unix_server(handle, path=str(path))
    try:
        yield str(path)
    finally:
        server.close()
        await server.wait_closed()
