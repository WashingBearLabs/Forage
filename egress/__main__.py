"""``python -m egress``: the proxy's command line.

Argument errors print a fixed usage line and never echo the argument (the same
rule as ``mcp_relay``). This module imports nothing heavy: not the API, not
torch or transformers, not the MCP SDK.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import socket
import sys
import time
from typing import NoReturn

from egress.bounds import DEFAULT_ADMIN_SOCKET_PATH
from egress.config import EgressConfigError, ProxyConfig, load_proxy_config
from egress.logs import configure_logging

USAGE = "usage: python -m egress serve"
MSG_BAD_ARGUMENTS = "egress: invalid arguments"
EXIT_USAGE = 2
EXIT_BOOT_REFUSED = 2
MSG_STATUS_UNAVAILABLE = "egress status: unavailable"
EXIT_STATUS_UNAVAILABLE = 1
STATUS_TIMEOUT_SECONDS = 2.0
STATUS_MAX_BYTES = 1 << 20
_STATUS_REQUEST = b"GET /status HTTP/1.1\r\nHost: egress\r\nConnection: close\r\n\r\n"

_log = logging.getLogger("egress")


class _EgressArgumentParser(argparse.ArgumentParser):
    """An argparse parser whose errors never echo the offending argument."""

    def error(self, message: str) -> NoReturn:
        print(USAGE, file=sys.stderr)
        print(MSG_BAD_ARGUMENTS, file=sys.stderr)
        raise SystemExit(EXIT_USAGE)


def build_parser() -> argparse.ArgumentParser:
    parser = _EgressArgumentParser(
        prog="python -m egress",
        usage=USAGE,
        description="Forage's egress proxy.",
        allow_abbrev=False,
    )
    commands = parser.add_subparsers(
        dest="command",
        required=True,
        parser_class=_EgressArgumentParser,
    )
    commands.add_parser(
        "serve",
        usage=USAGE,
        help="run the proxy",
        allow_abbrev=False,
    )
    status_parser = commands.add_parser(
        "status",
        usage=USAGE,
        help="probe the admin socket (the container healthcheck)",
        allow_abbrev=False,
    )
    status_parser.add_argument("--socket", default=None)
    keygen_parser = commands.add_parser(
        "keygen",
        usage=USAGE,
        help="create or rotate the registry key file",
        allow_abbrev=False,
    )
    keygen_parser.add_argument("--out", required=True)
    keygen_parser.add_argument("--owner-only", action="store_true")
    modes = keygen_parser.add_mutually_exclusive_group()
    modes.add_argument("--if-missing", action="store_true")
    modes.add_argument("--rotate", action="store_true")
    return parser


async def _run(cfg: ProxyConfig) -> int:
    """Build the one resolver and the server, and serve until a signal."""
    from egress.admin import AdminEndpoint
    from egress.config import SocketPathTooLong
    from egress.metrics import EgressMetrics
    from egress.resolve import Resolver
    from egress.server import EgressServer, default_open_upstream
    from egress.sockets import SocketPathOccupiedError
    from egress.wiring import SessionsWiring

    resolver = Resolver()
    wiring = SessionsWiring(cfg)
    metrics = EgressMetrics()
    server = EgressServer(
        cfg.egress,
        cfg.listener,
        cfg.bounds,
        authenticator=wiring.authenticator,
        open_upstream=default_open_upstream,
        resolver=resolver,
        metrics=metrics,
        overlay_keys=cfg.overlay_keys,
    )
    wiring.mount(server)
    AdminEndpoint(
        config=cfg.egress,
        metrics=metrics,
        sessions_status=wiring.sessions_status,
        registry_counters=wiring.registry_counters,
    ).mount(server, cfg.admin_socket_path)
    try:
        return await server.run_until_signal()
    except (SocketPathOccupiedError, SocketPathTooLong) as exc:
        _log.error("egress_refused_boot reason=%s", exc)
        return EXIT_BOOT_REFUSED
    except OSError as exc:
        _log.error("internal_error type=%s", type(exc).__name__)
        return 1
    finally:
        resolver.close()


def _serve(cfg: ProxyConfig) -> int:
    """Run the proxy on ``cfg`` until SIGTERM or SIGINT."""
    return asyncio.run(_run(cfg))


def serve() -> int:
    """Load the effective configuration once, then serve on it."""
    configure_logging()
    try:
        cfg = load_proxy_config()
    except EgressConfigError as exc:
        _log.error("egress_refused_boot reason=%s", exc)
        return EXIT_BOOT_REFUSED
    return _serve(cfg)


def _admin_socket_path(explicit: str | None) -> str:
    """``--socket``, else the effective config's path, else the shipped default.

    The healthcheck must not depend on an overlay being valid.
    """
    if explicit is not None:
        return explicit
    try:
        return load_proxy_config().admin_socket_path
    except Exception:
        return DEFAULT_ADMIN_SOCKET_PATH


def _fetch_status(path: str) -> str:
    """One ``GET /status`` under a single deadline; the body text or an error."""
    deadline = time.monotonic() + STATUS_TIMEOUT_SECONDS
    chunks: list[bytes] = []
    size = 0
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(STATUS_TIMEOUT_SECONDS)
        sock.connect(path)
        sock.sendall(_STATUS_REQUEST)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            sock.settimeout(remaining)
            chunk = sock.recv(65536)
            if not chunk:
                break
            size += len(chunk)
            if size > STATUS_MAX_BYTES:
                raise ValueError
            chunks.append(chunk)
    head, sep, body = b"".join(chunks).partition(b"\r\n\r\n")
    if not sep or not head.startswith((b"HTTP/1.1 200 ", b"HTTP/1.0 200 ")):
        raise ValueError
    return body.decode("utf-8")


def status(explicit_socket: str | None) -> int:
    """Liveness probe: exit 0 on any valid document (degraded included)."""
    from egress.status import StatusView

    try:
        body = _fetch_status(_admin_socket_path(explicit_socket))
        StatusView.model_validate_json(body)
    except Exception:
        print(MSG_STATUS_UNAVAILABLE, file=sys.stderr)
        return EXIT_STATUS_UNAVAILABLE
    print(body)
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "status":
        return status(args.socket)
    if args.command == "keygen":
        from egress.keygen import keygen

        return keygen(
            args.out,
            owner_only=args.owner_only,
            if_missing=args.if_missing,
            rotate=args.rotate,
        )
    return serve()


if __name__ == "__main__":
    sys.exit(main())
