"""The stand-in runner: one token line per owned case, on stdout.

``python -m scripts.egress_conformance.standin`` runs every ``standin`` case.
``--nogroup`` runs the ``nogroup`` source (``group-isolation``) instead, from the
service that has the same uid but no ``group_add``.

Exit code. 0 whenever a line was printed for every owned case, including lines
that say ``fail:``: the failures are carried by the lines and gated by
``check_tokens``, so a red case never hides the cases after it. 1 only when it
could not do that (a bad argument, an import error).

Nothing here prints the key, a session secret or a response body.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from typing import NoReturn

from egress.bounds import (
    DEFAULT_BACKGROUND_SOCKET_PATH,
    DEFAULT_REGISTRY_KEY_FILE,
    DEFAULT_REGISTRY_SOCKET_PATH,
    DEFAULT_SOCKET_PATH,
)
from egress.registry_protocol import ProtocolError, key_from_file
from scripts.egress_conformance import registry
from scripts.egress_conformance.cases import (
    Conformance,
    Endpoints,
    run_cases,
)


class _UsageError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise _UsageError(message)


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="standin", add_help=False)
    parser.add_argument("--nogroup", action="store_true")
    parser.add_argument("--proxy-sock", default=DEFAULT_SOCKET_PATH)
    parser.add_argument("--background-sock", default=DEFAULT_BACKGROUND_SOCKET_PATH)
    parser.add_argument("--registry-sock", default=DEFAULT_REGISTRY_SOCKET_PATH)
    parser.add_argument("--key-file", default=DEFAULT_REGISTRY_KEY_FILE)
    parser.add_argument("--proxy-b-sock")
    parser.add_argument("--registry-b-sock")
    parser.add_argument("--admin-b-sock")
    return parser


async def _run(args: argparse.Namespace) -> list[str]:
    if args.nogroup:
        names = registry.owned_by(registry.NOGROUP)
        # The key is unreadable here by design: it is only a path to try.
        endpoints = Endpoints(
            args.proxy_sock, args.background_sock, args.registry_sock, b""
        )
        conformance = Conformance(endpoints)

        async def isolation() -> str | None:
            return await conformance.group_isolation(args.key_file)

        return await run_cases({"group-isolation": isolation}, names)
    names = registry.owned_by(registry.STANDIN)
    try:
        key = key_from_file(args.key_file)
    except ProtocolError:
        # Every case that needs the key reports ``internal``; the rest still run.
        key = b""
    endpoints = Endpoints(
        args.proxy_sock,
        args.background_sock,
        args.registry_sock,
        key,
        proxy_b_sock=args.proxy_b_sock,
        registry_b_sock=args.registry_b_sock,
        admin_b_sock=args.admin_b_sock,
    )
    return await run_cases(Conformance(endpoints).cases(), names)


def main(argv: Sequence[str] | None = None) -> int:
    try:
        args = _parser().parse_args(list(sys.argv[1:] if argv is None else argv))
    except _UsageError:
        return 1
    lines = asyncio.run(_run(args))
    owned = registry.owned_by(registry.NOGROUP if args.nogroup else registry.STANDIN)
    if len(lines) != len(owned):
        return 1
    for line in lines:
        print(line, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
