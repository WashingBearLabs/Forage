"""Test-only entry for the SIGTERM test: never shipped, no flags, no env hooks.

Usage: ``python -m tests.egress_serve_stub <socket-dir>``. It builds the proxy with
an allow-all authenticator and a resolver whose lookup never returns, prints
``ready``, and runs the same signal and shutdown code as ``serve``.
"""

from __future__ import annotations

import asyncio
import sys
import threading
from collections.abc import Sequence
from pathlib import Path

from egress.logs import configure_logging
from egress.resolve import Resolver
from tests.egress_helpers import make_server


def _block_forever(host: str, port: int) -> Sequence[tuple[str, int]]:
    del host, port
    threading.Event().wait()
    return []


def main() -> int:
    configure_logging()
    server = make_server(
        Path(sys.argv[1]), resolver=Resolver(_block_forever, max_concurrency=2)
    )
    return asyncio.run(
        server.run_until_signal(on_ready=lambda: print("ready", flush=True))
    )


if __name__ == "__main__":
    sys.exit(main())
