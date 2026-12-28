"""A stdio MCP relay for Forage's ``/mcp`` endpoint (``feature-mcp-stdio-relay``).

Some MCP clients can only launch a server as a stdio subprocess. This module is
that subprocess: it speaks MCP over stdin/stdout to the client and Streamable
HTTP to a *running* Forage. It loads no model and holds no policy — every call
is answered by the service, so the operator policy, sanitizers, token and
metrics stay in one place.

    python -m mcp_relay --url http://127.0.0.1:8020/mcp

Two rules shape the file:

* **Stdout carries protocol messages only.** ``main()`` moves fd 1 onto stderr
  before anything else runs and keeps a private duplicate for the protocol
  stream, so a stray ``print``, a ``sys.stdout.buffer`` write, a raw
  ``os.write(1, ...)`` or a C-level write cannot corrupt the wire — including
  at interpreter exit. The module's top-level imports are therefore standard
  library only; ``mcp`` and ``httpx2`` are imported inside functions, after the
  diversion and the logging filter are in place.
* **Library logs are not trusted.** The ``mcp`` and ``httpx`` logger trees quote
  upstream bytes, so the single stderr handler rewrites their records to a fixed
  line.

The module is flat (CLAUDE.md invariant 3) and is deliberately not named
``mcp.py``, which would shadow the SDK.
"""

from __future__ import annotations

import argparse
import io
import logging
import os
import sys
from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import TYPE_CHECKING, Any, NoReturn
from urllib.parse import urlsplit

if TYPE_CHECKING:
    import httpx2
    from mcp import ClientSession, types
    from mcp.server.lowlevel import Server

#: Process exit status for a refused argument or an unreachable upstream.
EXIT_USAGE = 2

#: The relay's own name on the wire. It advertises the ``tools`` capability only.
RELAY_SERVER_NAME = "forage-mcp-relay"

# -- the closed message vocabulary --------------------------------------------

USAGE = "usage: python -m mcp_relay --url http://HOST:PORT/mcp"
MSG_BAD_ARGUMENTS = "mcp_relay: invalid arguments"
MSG_URL_SCHEME = "mcp_relay: --url must be an http:// or https:// URL with a host"
MSG_URL_USERINFO = "mcp_relay: --url must not contain credentials (user:pass@)"
MSG_URL_QUERY = "mcp_relay: --url must not contain a query string"
MSG_URL_FRAGMENT = "mcp_relay: --url must not contain a fragment"
MSG_STARTUP_FAILED = (
    "mcp_relay: could not list tools from the Forage MCP endpoint; check that "
    "Forage is running with FORAGE_MCP_ENABLED=1 and that the --url host is in "
    "mcp.allowed_hosts"
)
MSG_RUN_FAILED = "mcp_relay: the relay stopped on an unexpected error"
#: The text of every MCP error the relay returns for a failed upstream call.
TEXT_UPSTREAM_ERROR = "upstream error"
TEXT_UNSUPPORTED_RESULT = "upstream returned an unsupported result"

#: JSON-RPC internal error.
_INTERNAL_ERROR_CODE = -32603

#: Logger trees whose records are rewritten to a fixed line (see ``LibraryLogFilter``).
LIBRARY_LOGGERS = ("mcp", "httpx2", "httpx", "httpcore2", "httpcore")

#: Matches the SDK's own defaults; an injected client otherwise gets httpx2's 5 s.
CONNECT_TIMEOUT_SECONDS = 30.0
READ_TIMEOUT_SECONDS = 300.0


class LibraryLogFilter(logging.Filter):
    """Replace a library record with a fixed line carrying only level and logger."""

    def filter(self, record: logging.LogRecord) -> bool:
        name = record.name
        if name.split(".", 1)[0] in LIBRARY_LOGGERS:
            record.msg = f"upstream_library_log level={record.levelname} logger={name}"
            record.args = None
            record.exc_info = None
            record.exc_text = None
            record.stack_info = None
        return True


def configure_logging() -> None:
    """Send every log record to stderr through the filter, replacing any handler."""
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
    handler.addFilter(LibraryLogFilter())
    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(logging.WARNING)


# -- arguments -----------------------------------------------------------------


class _RelayArgumentParser(argparse.ArgumentParser):
    """An argparse parser whose errors never echo the offending argument."""

    def error(self, message: str) -> NoReturn:
        print(USAGE, file=sys.stderr)
        print(MSG_BAD_ARGUMENTS, file=sys.stderr)
        raise SystemExit(EXIT_USAGE)


def build_parser() -> argparse.ArgumentParser:
    parser = _RelayArgumentParser(
        prog="python -m mcp_relay",
        usage=USAGE,
        description="Relay Forage's /mcp endpoint to an MCP client over stdio.",
        allow_abbrev=False,
    )
    parser.add_argument("--url", required=True, help="Forage's /mcp URL")
    return parser


def check_url(url: str) -> str | None:
    """Return a fixed refusal message for a bad ``--url``, or ``None`` if it is fine.

    The SDK logs the full request URL, so a URL carrying credentials, a query
    or a fragment is refused outright. No message echoes the value.
    """
    try:
        parts = urlsplit(url)
        host = parts.hostname
        _ = parts.port  # raises ValueError on a malformed port
    except ValueError:
        return MSG_URL_SCHEME
    if parts.scheme not in ("http", "https") or not host:
        return MSG_URL_SCHEME
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return MSG_URL_USERINFO
    if parts.query or "?" in url:
        return MSG_URL_QUERY
    if parts.fragment or "#" in url:
        return MSG_URL_FRAGMENT
    return None


# -- the upstream --------------------------------------------------------------


def build_http_client(
    transport: httpx2.AsyncBaseTransport | None = None,
) -> httpx2.AsyncClient:
    """Build the one HTTP client the relay uses to reach Forage.

    ``trust_env=False``: with ``HTTP_PROXY`` set, a loopback request otherwise
    went to the proxy. ``follow_redirects=False`` is explicit (the SDK also
    refuses cross-origin redirects). ``transport`` is the test seam: tests pass
    an ASGI transport so no socket is opened.
    """
    import httpx2

    return httpx2.AsyncClient(
        transport=transport,
        trust_env=False,
        follow_redirects=False,
        timeout=httpx2.Timeout(CONNECT_TIMEOUT_SECONDS, read=READ_TIMEOUT_SECONDS),
    )


@asynccontextmanager
async def open_upstream(
    url: str, transport: httpx2.AsyncBaseTransport | None = None
) -> AsyncGenerator[ClientSession]:
    """Open and initialise a session to ``url``, then probe it with one ``tools/list``.

    Eager on purpose: a relay that cannot list tools fails here, before the
    client ever sees a half-started server. ``validate_tool_results`` is off so
    results pass through unchanged; ``keep_open_on_network_error`` keeps the
    transport alive across a dropped connection, so the next call can succeed
    once the upstream is back (the upstream is stateless — no reconnect logic).
    """
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async with (
        build_http_client(transport) as http_client,
        streamable_http_client(
            url, http_client=http_client, keep_open_on_network_error=True
        ) as (read, write),
        ClientSession(read, write, validate_tool_results=False) as session,
    ):
        await session.initialize()
        await session.list_tools()
        yield session


def build_relay_server(session: ClientSession) -> Server[Any]:
    """Build the low-level ``Server`` forwarding ``tools/list`` and ``tools/call``."""
    from mcp import types
    from mcp.server.context import ServerRequestContext
    from mcp.server.lowlevel import Server
    from mcp.shared.exceptions import MCPError

    async def on_list_tools(
        ctx: ServerRequestContext[Any], params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        cursor = params.cursor if params is not None else None
        upstream_params = (
            types.PaginatedRequestParams(cursor=cursor) if cursor is not None else None
        )
        try:
            result = await session.list_tools(params=upstream_params)
        except Exception:
            raise MCPError(_INTERNAL_ERROR_CODE, TEXT_UPSTREAM_ERROR) from None
        return types.ListToolsResult(tools=result.tools, next_cursor=result.next_cursor)

    async def on_call_tool(
        ctx: ServerRequestContext[Any], params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        try:
            result = await session.call_tool(
                params.name,
                params.arguments,
                meta=params.meta,
                allow_input_required=True,
                allow_claimed=True,
            )
        except Exception:
            raise MCPError(_INTERNAL_ERROR_CODE, TEXT_UPSTREAM_ERROR) from None
        if not isinstance(result, types.CallToolResult):
            raise MCPError(_INTERNAL_ERROR_CODE, TEXT_UNSUPPORTED_RESULT)
        return result

    return Server(
        RELAY_SERVER_NAME, on_list_tools=on_list_tools, on_call_tool=on_call_tool
    )


# -- running -------------------------------------------------------------------


async def _serve(
    url: str,
    transport: httpx2.AsyncBaseTransport | None,
    scope: Callable[[], AbstractAsyncContextManager[object]] | None,
    protocol_in: Any,
    protocol_out: Any,
) -> int:
    from mcp.server.stdio import stdio_server

    started = False
    try:
        async with _optional_scope(scope), open_upstream(url, transport) as session:
            started = True
            server = build_relay_server(session)
            async with stdio_server(stdin=protocol_in, stdout=protocol_out) as (
                read,
                write,
            ):
                await server.run(read, write, server.create_initialization_options())
    except Exception:
        # Fixed text only: an SDK error can embed upstream bytes or the URL.
        print(MSG_RUN_FAILED if started else MSG_STARTUP_FAILED, file=sys.stderr)
        return 1 if started else EXIT_USAGE
    return 0


@asynccontextmanager
async def _optional_scope(
    scope: Callable[[], AbstractAsyncContextManager[object]] | None,
) -> AsyncGenerator[None]:
    if scope is None:
        yield
        return
    async with scope():
        yield


def main(
    argv: list[str] | None = None,
    *,
    transport: httpx2.AsyncBaseTransport | None = None,
    scope: Callable[[], AbstractAsyncContextManager[object]] | None = None,
) -> int:
    """Run the relay until the client closes stdin; return the process exit status.

    ``transport`` and ``scope`` are test seams. ``scope`` is an async context
    manager factory entered inside the relay's event loop, around the whole run
    — the subprocess harness uses it to hold an in-process Forage app's
    lifespan open on the loop its ASGI transport runs on.
    """
    # 1-3. Claim the wire before anything can write to it. fd 1 now points at
    # stderr for every writer (Python, raw os.write, C); the protocol stream
    # keeps the original stdout through a private duplicate.
    proto_fd = os.dup(1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    # 4. Logging, before argparse and before mcp/httpx2 are imported.
    configure_logging()

    args = build_parser().parse_args(argv)
    refusal = check_url(args.url)
    if refusal is not None:
        print(refusal, file=sys.stderr)
        return EXIT_USAGE

    import anyio

    protocol_out = anyio.wrap_file(
        io.TextIOWrapper(
            os.fdopen(proto_fd, "wb"),
            encoding="utf-8",
            newline="\n",
            write_through=True,
        )
    )
    protocol_in = anyio.wrap_file(
        io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8", errors="replace")
    )
    return anyio.run(_serve, args.url, transport, scope, protocol_in, protocol_out)


if __name__ == "__main__":
    sys.exit(main())
