"""``python -m egress``: the proxy's command line.

Argument errors print a fixed usage line and never echo the argument (the same
rule as ``mcp_relay``). This module imports nothing heavy: not the API, not
torch or transformers, not the MCP SDK.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from typing import NoReturn

from egress.config import EgressConfigError, ProxyConfig, load_proxy_config
from egress.logs import configure_logging

USAGE = "usage: python -m egress serve"
MSG_BAD_ARGUMENTS = "egress: invalid arguments"
EXIT_USAGE = 2
EXIT_BOOT_REFUSED = 2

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


def main(argv: list[str] | None = None) -> int:
    build_parser().parse_args(argv)
    return serve()


if __name__ == "__main__":
    sys.exit(main())
