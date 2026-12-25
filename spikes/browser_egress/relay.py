"""Loopback <-> unix-socket relays for topology B (throwaway spike).

In topology B the browser has ``network_mode: none``: only ``lo`` exists. This
relay bridges loopback to the outside over unix sockets on shared volumes:

* ``browser`` mode (inside the browser container, started by ``browser_launch``
  before Chromium):

  - ``127.0.0.1:3128`` -> ``/run/forage/proxy-sock/proxy.sock`` (Chromium's
    ``--proxy-server`` points at the loopback end);
  - ``/run/forage/cdp-sock/cdp.sock`` -> ``127.0.0.1:9222`` (Chromium's
    loopback-only DevTools port). The socket is created in the volume's setgid
    directory, so it takes the volume's group, and is ``chmod 0660``.

* ``client`` mode (inside a CDP client): ``127.0.0.1:<port>`` ->
  ``cdp.sock``, because Playwright's ``connect_over_cdp`` cannot dial a unix
  socket. With ``-- <command...>`` it starts the relay as a child, waits for the
  port, then ``exec``s the command.

Bytes are piped unchanged in both directions; the ``Host`` header is never
rewritten. Trade-off (recorded in the README): the relay and CDP listen on
loopback beside the page, which can address ``127.0.0.1:3128`` directly
(US-007's ``relay-direct`` case).
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import os
import socket
import stat
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

PROXY_SOCKET = "/run/forage/proxy-sock/proxy.sock"
CDP_SOCKET = "/run/forage/cdp-sock/cdp.sock"
PROXY_LISTEN = ("127.0.0.1", 3128)
CDP_UPSTREAM = ("127.0.0.1", 9222)
BACKGROUND_SOCKET = "/run/forage/proxy-sock/proxy-bg.sock"
BACKGROUND_LISTEN = ("127.0.0.1", 3129)
SOCKET_MODE = 0o660
SESSION_POOL_BASE = 3200
SESSION_POOL_SIZE = 64
SESSION_SOCKET_DIR = "/run/forage/proxy-sock"
_CHUNK = 65536


class RelayError(Exception):
    """Bad relay arguments. Carries no environment text."""


class _Reader(Protocol):
    async def read(self, n: int = -1) -> bytes: ...


class _Writer(Protocol):
    def write(self, data: bytes) -> None: ...

    async def drain(self) -> None: ...

    def close(self) -> None: ...


def parse_loopback(raw: str) -> tuple[str, int]:
    """``127.0.0.1:<port>`` -> ``(host, port)``; refuses all but IPv4 loopback."""
    host, sep, port_text = raw.strip().rpartition(":")
    if not sep or not port_text.isdigit() or not 0 < int(port_text) < 65536:
        raise RelayError("bad port")
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        raise RelayError("not an IP literal") from None
    if addr.version != 4 or not addr.is_loopback:
        raise RelayError("relay listens on IPv4 loopback only")
    return str(addr), int(port_text)


def parse_socket_path(raw: str) -> str:
    if not raw.startswith("/") or "\0" in raw:
        raise RelayError("socket path must be absolute")
    return raw


@dataclass(frozen=True)
class ClientArgs:
    listen: tuple[str, int]
    socket_path: str
    command: tuple[str, ...]


def parse_client_args(argv: Sequence[str]) -> ClientArgs:
    """``--listen 127.0.0.1:<port> [--socket <path>] [-- command...]``."""
    args = list(argv)
    command: tuple[str, ...] = ()
    if "--" in args:
        idx = args.index("--")
        command = tuple(args[idx + 1 :])
        args = args[:idx]
        if not command:
            raise RelayError("empty command after --")
    listen: tuple[str, int] | None = None
    path = CDP_SOCKET
    it = iter(args)
    for arg in it:
        value = next(it, None)
        if value is None:
            raise RelayError("missing value")
        if arg == "--listen":
            listen = parse_loopback(value)
        elif arg == "--socket":
            path = parse_socket_path(value)
        else:
            raise RelayError("unknown argument")
    if listen is None:
        raise RelayError("--listen is required")
    return ClientArgs(listen, path, command)


async def pipe(reader: _Reader, writer: _Writer) -> None:
    """Copy until EOF or a connection error, then close the writer."""
    try:
        while data := await reader.read(_CHUNK):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, OSError):
        pass
    finally:
        with contextlib.suppress(Exception):
            writer.close()


async def splice(
    client_r: _Reader,
    client_w: _Writer,
    up_r: _Reader,
    up_w: _Writer,
) -> None:
    await asyncio.gather(pipe(client_r, up_w), pipe(up_r, client_w))


async def _to_unix(
    path: str, client_r: asyncio.StreamReader, client_w: asyncio.StreamWriter
) -> None:
    try:
        up_r, up_w = await asyncio.open_unix_connection(path)
    except OSError:
        client_w.close()
        return
    await splice(client_r, client_w, up_r, up_w)


async def _to_tcp(
    target: tuple[str, int],
    client_r: asyncio.StreamReader,
    client_w: asyncio.StreamWriter,
) -> None:
    try:
        up_r, up_w = await asyncio.open_connection(*target)
    except OSError:
        client_w.close()
        return
    await splice(client_r, client_w, up_r, up_w)


def _prepare_unix_path(path: str) -> None:
    """Remove a stale socket; refuse to unlink anything that is not one."""
    try:
        mode = os.stat(path).st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(mode):
        raise RelayError("socket path exists and is not a socket")
    os.unlink(path)


async def tcp_to_unix(listen: tuple[str, int], path: str) -> asyncio.Server:
    async def handle(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        await _to_unix(path, r, w)

    return await asyncio.start_server(handle, listen[0], listen[1])


async def unix_to_tcp(path: str, target: tuple[str, int]) -> asyncio.Server:
    async def handle(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        await _to_tcp(target, r, w)

    _prepare_unix_path(path)
    server = await asyncio.start_unix_server(handle, path=path)
    os.chmod(path, SOCKET_MODE)
    return server


def session_pool(
    base: int = SESSION_POOL_BASE,
    size: int = SESSION_POOL_SIZE,
    socket_dir: str = SESSION_SOCKET_DIR,
) -> list[tuple[tuple[str, int], str]]:
    """Spec 2 US-003, topology B: loopback ``base+N`` -> ``sess-N.sock``.

    Chromium's proxy setting cannot name a unix socket, so the pool is opened
    up front; a slot whose socket the proxy has not bound (no live session)
    accepts and closes at once.
    """
    return [
        (("127.0.0.1", base + n), f"{socket_dir}/sess-{n}.sock") for n in range(size)
    ]


async def _serve(servers: list[asyncio.Server]) -> None:
    await asyncio.gather(*(s.serve_forever() for s in servers))


async def run_browser_side(
    with_cdp: bool = True, background: bool = False, pool: bool = False
) -> None:
    # TCP side first: once cdp.sock exists, both listeners are up
    # (browser_launch waits for that path before exec'ing Chromium).
    # ``--no-cdp`` (spec 2 US-001): the launcher serves cdp.sock from the pipe.
    # ``--background`` (spec 2 US-002): a second loopback port in front of the
    # proxy's background listener, which the launch-level --proxy-server uses.
    servers = [await tcp_to_unix(PROXY_LISTEN, PROXY_SOCKET)]
    if background:
        servers.append(await tcp_to_unix(BACKGROUND_LISTEN, BACKGROUND_SOCKET))
    if pool:  # spec 2 US-003: port per session over the fixed pool
        for listen, path in session_pool():
            servers.append(await tcp_to_unix(listen, path))
    if with_cdp:
        servers.append(await unix_to_tcp(CDP_SOCKET, CDP_UPSTREAM))
    await _serve(servers)


async def run_client_side(listen: tuple[str, int], path: str) -> None:
    await _serve([await tcp_to_unix(listen, path)])


def wait_for_port(addr: tuple[str, int], timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with contextlib.suppress(OSError), socket.create_connection(addr, 0.5):
            return True
        time.sleep(0.05)
    return False


def main(argv: Sequence[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        if args[:1] == ["browser"] and set(args[1:]) <= {
            "--no-cdp",
            "--background",
            "--session-pool",
        }:
            asyncio.run(
                run_browser_side(
                    with_cdp="--no-cdp" not in args,
                    background="--background" in args,
                    pool="--session-pool" in args,
                )
            )
            return
        if not args or args[0] != "client":
            raise RelayError("usage: relay browser | relay client --listen ...")
        client = parse_client_args(args[1:])
    except RelayError as exc:
        print(f"relay: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    if not client.command:
        asyncio.run(run_client_side(client.listen, client.socket_path))
        return
    host, port = client.listen
    subprocess.Popen(
        [
            sys.executable,
            "-m",
            "spikes.browser_egress.relay",
            "client",
            "--listen",
            f"{host}:{port}",
            "--socket",
            client.socket_path,
        ]
    )
    if not wait_for_port(client.listen):
        print("relay: client listener did not come up", file=sys.stderr)
        raise SystemExit(1)
    os.execvp(client.command[0], list(client.command))


if __name__ == "__main__":
    main()
