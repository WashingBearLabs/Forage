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
* **Library logs are not trusted.** The SDK and HTTP client loggers quote upstream
  bytes, so the single stderr handler rewrites every record that is not the
  relay's own to a fixed line.

The module is flat (CLAUDE.md invariant 3) and is deliberately not named
``mcp.py``, which would shadow the SDK.
"""

from __future__ import annotations

import argparse
import io
import ipaddress
import logging
import os
import sys
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import TYPE_CHECKING, Any, NoReturn, cast
from urllib.parse import urlsplit

if TYPE_CHECKING:
    import httpx2
    from mcp import ClientSession, types
    from mcp.server.lowlevel import Server

#: Process exit status for a refused argument or an unreachable upstream.
EXIT_USAGE = 2

#: The token's environment variable: the service's own name, so a relay run via
#: ``docker exec`` inherits the secret with nothing on a command line.
API_TOKEN_ENV_VAR = "FORAGE_API_TOKEN"
#: A length floor, not an entropy check — the server's own number.
API_TOKEN_MIN_BYTES = 32

#: The relay's own name on the wire. It advertises the ``tools`` capability only.
RELAY_SERVER_NAME = "forage-mcp-relay"

# -- the closed message vocabulary --------------------------------------------

USAGE = "usage: python -m mcp_relay --url http://HOST:PORT/mcp"
MSG_BAD_ARGUMENTS = "mcp_relay: invalid arguments"
MSG_URL_SCHEME = "mcp_relay: --url must be an http:// or https:// URL with a host"
MSG_URL_USERINFO = "mcp_relay: --url must not contain credentials (user:pass@)"
MSG_URL_QUERY = "mcp_relay: --url must not contain a query string"
MSG_URL_FRAGMENT = "mcp_relay: --url must not contain a fragment"
MSG_STARTUP_FAILED = "mcp_relay: could not list tools from the Forage MCP endpoint"
MSG_RUN_FAILED = "mcp_relay: the relay stopped on an unexpected error"
MSG_TOKEN_MALFORMED = f"mcp_relay: {API_TOKEN_ENV_VAR} is malformed"
MSG_TOKEN_TOO_SHORT = f"mcp_relay: {API_TOKEN_ENV_VAR} is too short"
LOG_TOKEN_IN_CLEAR = (
    "token_over_plain_http — the token crosses the network in clear; Forage "
    "has no TLS, so the private network is the control"
)
#: The text of every MCP error the relay returns for a failed upstream call.
TEXT_UPSTREAM_ERROR = "upstream error"
TEXT_UNSUPPORTED_RESULT = "upstream returned an unsupported result"
TEXT_CONNECTION_LOST = "connection to Forage lost or timed out"
TEXT_UNAUTHORIZED = (
    f"Forage refused the request (401): {API_TOKEN_ENV_VAR} is missing or wrong"
)
TEXT_HOST_REFUSED = (
    "Forage refused the request (421): the relay's host is not in mcp.allowed_hosts"
)
TEXT_ORIGIN_REFUSED = "Forage refused the request (403): origin refused"
TEXT_MCP_DISABLED = "Forage has MCP disabled (404); set FORAGE_MCP_ENABLED=1"
TEXT_TOO_LARGE = "Forage refused the request (413): request too large"
TEXT_FORAGE_ERROR = "Forage error"

#: JSON-RPC internal error.
_INTERNAL_ERROR_CODE = -32603

logger = logging.getLogger("mcp_relay")

#: The only logger whose records reach stderr as written (see ``LibraryLogFilter``).
RELAY_LOGGER = logger.name

#: Matches the SDK's own defaults; an injected client otherwise gets httpx2's 5 s.
CONNECT_TIMEOUT_SECONDS = 30.0
READ_TIMEOUT_SECONDS = 300.0


class LibraryLogFilter(logging.Filter):
    """Replace any record but the relay's own with a fixed line: level and logger.

    An allowlist, because naming the libraries is not enough: the SDK's client
    session logs as plain ``client`` and quotes upstream bytes in tracebacks.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        name = record.name
        if name != RELAY_LOGGER:
            record.msg = f"upstream_library_log level={record.levelname} logger={name}"
            record.args = None
            record.exc_info = None
            record.exc_text = None
            record.stack_info = None
        return True


def _error_type(error: BaseException) -> str:
    """The exception's type name only, never its message (invariant 6).

    A group of exactly one is unwrapped, so the name says what actually failed.
    """
    current = error
    while isinstance(current, BaseExceptionGroup):
        group = cast("BaseExceptionGroup[BaseException]", current)
        if len(group.exceptions) != 1:
            break
        current = group.exceptions[0]
    name: str = type(cast(BaseException, current)).__name__
    return name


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
    # Warnings go through the same filter instead of straight to stderr.
    logging.captureWarnings(True)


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


# -- the token -----------------------------------------------------------------


class TokenError(ValueError):
    """The token variable is set to a value that cannot be a token.

    ``str(error)`` is one of the fixed ``MSG_TOKEN_*`` lines; it never carries
    the value.
    """


def resolve_token(environ: Mapping[str, str] | None = None) -> str | None:
    """Read ``FORAGE_API_TOKEN`` once and apply the server's whole token rule.

    A copy of ``retrieval_app._resolve_api_token_digest`` (importing it would
    load the service); ``tests/test_mcp_relay_auth.py`` runs a shared table of
    inputs through both. Strip only space, tab and newline; a blank value is
    absent; every character must be printable ASCII ``!``..``~``; at least 32
    bytes. The shape check matters beyond parity: an interior newline or NUL
    makes httpx raise an error quoting the whole header, and a non-ASCII token
    raises one quoting a character from it.
    """
    source = os.environ if environ is None else environ
    raw = source.get(API_TOKEN_ENV_VAR)
    if raw is None:
        return None
    token = raw.strip(" \t\n")
    if not token:
        return None
    if any(not "!" <= char <= "~" for char in token):
        raise TokenError(MSG_TOKEN_MALFORMED)
    if len(token) < API_TOKEN_MIN_BYTES:
        raise TokenError(MSG_TOKEN_TOO_SHORT)
    return token


def is_loopback_host(host: str) -> bool:
    """``localhost``, ``127.0.0.0/8`` and ``::1`` — nothing else."""
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def warn_if_token_in_clear(url: str, token: str | None) -> bool:
    """Log one WARNING when a token would cross a non-loopback network over http.

    Not a refusal: a compose service name such as ``http://forage:8020/mcp`` is
    a supported deployment, and the private network is the control. Returns
    whether it warned.
    """
    if token is None:
        return False
    parts = urlsplit(url)
    if parts.scheme != "http" or not parts.hostname:
        return False
    if is_loopback_host(parts.hostname):
        return False
    logger.warning(LOG_TOKEN_IN_CLEAR)
    return True


# -- the upstream --------------------------------------------------------------


class UpstreamStatus:
    """The relay's single slot for the last non-2xx status the upstream sent.

    The SDK hides the HTTP status (401, 403, 421 and 500 all surface as the
    same ``MCPError``), so two httpx2 event hooks keep it here. Only a
    non-2xx *integer* is stored — never a header, URL or body — and neither
    hook reads ``request.content`` (requests stream; it raises). Concurrent
    calls share the slot, so a concurrent failure can be labelled with
    another call's status; every label is fixed text, so that costs accuracy,
    never a leak.
    """

    def __init__(self) -> None:
        self.code: int | None = None

    def reset(self) -> None:
        self.code = None

    async def on_request(self, request: httpx2.Request) -> None:
        self.code = None

    async def on_response(self, response: httpx2.Response) -> None:
        if not 200 <= response.status_code < 300:
            self.code = response.status_code


def _chain(error: BaseException) -> list[BaseException]:
    """Every exception reachable through ``__cause__``, ``__context__`` and groups."""
    found: list[BaseException] = []
    seen: set[int] = set()
    pending = [error]
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        found.append(current)
        pending.extend(getattr(current, "exceptions", ()))
        for link in (current.__cause__, current.__context__):
            if link is not None:
                pending.append(link)
    return found


def _endpoint_label(url: str) -> str:
    """Scheme, host and port only — never the path, query or credentials."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return "the configured URL"
    if not host or parts.scheme not in ("http", "https"):
        return "the configured URL"
    shown = f"[{host}]" if ":" in host else host
    return f"{parts.scheme}://{shown}" + (f":{port}" if port is not None else "")


_STATUS_TEXT = {
    401: TEXT_UNAUTHORIZED,
    403: TEXT_ORIGIN_REFUSED,
    404: TEXT_MCP_DISABLED,
    413: TEXT_TOO_LARGE,
    421: TEXT_HOST_REFUSED,
}


class Upstream:
    """What the relay knows about its upstream: the URL and the status slot."""

    def __init__(self, url: str = "") -> None:
        self.url = url
        self.status = UpstreamStatus()

    def describe(self, error: BaseException) -> str:
        """Turn any failure into one fixed line; the exception's text is never used.

        Order matters. (1) A connect failure anywhere in the chain wins, so an
        older status cannot relabel a refusal. (2) The status slot. (3) Any
        other transport failure — the SDK wraps read timeouts, protocol
        errors and mid-stream cuts in ``ConnectionClosedError``. (4) Anything
        else, such as a malformed 2xx body.
        """
        import httpx2
        from mcp.shared.exceptions import ConnectionClosedError

        chain = _chain(error)
        if any(
            isinstance(e, httpx2.ConnectError | httpx2.ConnectTimeout) for e in chain
        ):
            return f"Forage not reachable at {_endpoint_label(self.url)}"
        code = self.status.code
        if code is not None:
            if code in _STATUS_TEXT:
                return _STATUS_TEXT[code]
            if 500 <= code <= 599:
                return TEXT_FORAGE_ERROR
            return f"unexpected upstream status {code}"
        if any(
            isinstance(e, ConnectionClosedError | httpx2.TransportError) for e in chain
        ):
            return TEXT_CONNECTION_LOST
        return TEXT_UPSTREAM_ERROR


def build_http_client(
    transport: httpx2.AsyncBaseTransport | None = None,
    *,
    token: str | None = None,
    status: UpstreamStatus | None = None,
) -> httpx2.AsyncClient:
    """Build the one HTTP client the relay uses to reach Forage.

    ``trust_env=False``: with ``HTTP_PROXY`` set, a loopback request otherwise
    went to the proxy. ``follow_redirects=False`` is explicit (the SDK also
    refuses cross-origin redirects). ``transport`` is the test seam: tests pass
    an ASGI transport so no socket is opened. ``token`` becomes
    ``Authorization: Bearer`` on every request; ``status`` is wired to the
    request/response event hooks (the request hook fires on every hop, so the
    slot is reset before each forwarded request).
    """
    import httpx2

    hooks: dict[str, list[Any]] = {"request": [], "response": []}
    if status is not None:
        hooks["request"].append(status.on_request)
        hooks["response"].append(status.on_response)
    return httpx2.AsyncClient(
        transport=transport,
        headers={"Authorization": f"Bearer {token}"} if token is not None else None,
        event_hooks=hooks,
        trust_env=False,
        follow_redirects=False,
        timeout=httpx2.Timeout(CONNECT_TIMEOUT_SECONDS, read=READ_TIMEOUT_SECONDS),
    )


@asynccontextmanager
async def open_upstream(
    url: str,
    transport: httpx2.AsyncBaseTransport | None = None,
    *,
    token: str | None = None,
    upstream: Upstream | None = None,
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
        build_http_client(
            transport, token=token, status=upstream.status if upstream else None
        ) as http_client,
        streamable_http_client(
            url, http_client=http_client, keep_open_on_network_error=True
        ) as (read, write),
        ClientSession(read, write, validate_tool_results=False) as session,
    ):
        await session.initialize()
        await session.list_tools()
        yield session


def build_relay_server(
    session: ClientSession, upstream: Upstream | None = None
) -> Server[Any]:
    """Build the low-level ``Server`` forwarding ``tools/list`` and ``tools/call``."""
    from mcp import types
    from mcp.server.context import ServerRequestContext
    from mcp.server.lowlevel import Server
    from mcp.shared.exceptions import MCPError

    known = upstream if upstream is not None else Upstream()

    def refuse(error: Exception) -> MCPError:
        # Fixed text only: an SDK MCPError can embed upstream bytes, and the
        # low-level Server sends a raised MCPError's message to the client.
        try:
            text = known.describe(error)
        except Exception:
            text = TEXT_UPSTREAM_ERROR
        return MCPError(_INTERNAL_ERROR_CODE, text)

    async def on_list_tools(
        ctx: ServerRequestContext[Any], params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        cursor = params.cursor if params is not None else None
        upstream_params = (
            types.PaginatedRequestParams(cursor=cursor) if cursor is not None else None
        )
        known.status.reset()
        try:
            result = await session.list_tools(params=upstream_params)
        except Exception as error:
            raise refuse(error) from None
        return types.ListToolsResult(tools=result.tools, next_cursor=result.next_cursor)

    async def on_call_tool(
        ctx: ServerRequestContext[Any], params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        known.status.reset()
        try:
            result = await session.call_tool(
                params.name,
                params.arguments,
                meta=params.meta,
                allow_input_required=True,
                allow_claimed=True,
            )
        except Exception as error:
            raise refuse(error) from None
        if not isinstance(result, types.CallToolResult):
            raise MCPError(_INTERNAL_ERROR_CODE, TEXT_UNSUPPORTED_RESULT)
        return result

    return Server(
        RELAY_SERVER_NAME, on_list_tools=on_list_tools, on_call_tool=on_call_tool
    )


# -- running -------------------------------------------------------------------


async def _serve(
    url: str,
    token: str | None,
    transport: httpx2.AsyncBaseTransport | None,
    scope: Callable[[], AbstractAsyncContextManager[object]] | None,
    protocol_in: Any,
    protocol_out: Any,
) -> int:
    from mcp.server.stdio import stdio_server

    started = False
    upstream = Upstream(url)
    try:
        async with (
            _optional_scope(scope),
            open_upstream(url, transport, token=token, upstream=upstream) as session,
        ):
            started = True
            server = build_relay_server(session, upstream)
            async with stdio_server(stdin=protocol_in, stdout=protocol_out) as (
                read,
                write,
            ):
                await server.run(read, write, server.create_initialization_options())
    except Exception as error:
        # Fixed text only: an SDK error can embed upstream bytes or the URL.
        if started:
            print(f"{MSG_RUN_FAILED} ({_error_type(error)})", file=sys.stderr)
            return 1
        try:
            reason = upstream.describe(error)
        except Exception:
            reason = TEXT_UPSTREAM_ERROR
        print(f"{MSG_STARTUP_FAILED}: {reason}", file=sys.stderr)
        return EXIT_USAGE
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
    # The whole token rule runs before any request: a malformed token must
    # never reach httpx, whose header errors quote it.
    try:
        token = resolve_token()
    except TokenError as error:
        print(str(error), file=sys.stderr)
        return EXIT_USAGE
    warn_if_token_in_clear(args.url, token)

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
    try:
        return anyio.run(
            _serve, args.url, token, transport, scope, protocol_in, protocol_out
        )
    except Exception as error:
        # No ExceptionGroup traceback may reach stderr: the type name only.
        print(f"{MSG_RUN_FAILED} ({_error_type(error)})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
