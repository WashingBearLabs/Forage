"""The optional MCP surface (``/mcp``), enabled by ``FORAGE_MCP_ENABLED=1``.

This module owns the boot-time resolution of the gate and the transport
allowlists. The ``mcp`` SDK is an optional extra and must only ever be imported
from here, lazily: nothing at module level, and nothing at all while the gate
is closed. Every refusal is a closed reason that never echoes the offending
value, because an operator's typo must not reach a log verbatim.
"""

from __future__ import annotations

import importlib
import ipaddress
import json
import logging
import re
from collections.abc import Callable, Iterable, Mapping
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, cast

from pydantic import BaseModel, ValidationError
from starlette.datastructures import State
from starlette.types import ASGIApp

from models import RetrievedContent, RetrieveRequest, SearchRequest, SearchResponse
from pipeline import contract
from pipeline.orchestrator import PipelineError

if TYPE_CHECKING:
    from mcp import types as mcp_types
    from mcp.server.lowlevel import Server

logger = logging.getLogger(__name__)

MCP_ENV_VAR = "FORAGE_MCP_ENABLED"

McpSource = Literal["env", "config", "default"]

MAX_ENTRIES_PER_LIST = 64
MAX_ENTRY_CHARS = 300

DEFAULT_ALLOWED_HOSTS: tuple[str, ...] = (
    "127.0.0.1",
    "127.0.0.1:*",
    "localhost",
    "localhost:*",
    "[::1]",
    "[::1]:*",
)

SDK_MISSING_MESSAGE = (
    "FORAGE_MCP_ENABLED is on but the 'mcp' package is not installed; "
    "install Forage with the 'mcp' extra"
)

_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_DNS_NAME = re.compile(rf"{_LABEL}(?:\.{_LABEL})*", re.ASCII)
_PORT = re.compile(r"[0-9]{1,5}", re.ASCII)
_SCHEMES = ("http", "https")


class McpConfigurationError(ValueError):
    """Raised at boot for a malformed gate, allowlist or missing SDK."""


@dataclass(frozen=True)
class McpSettings:
    """The resolved MCP gate and transport allowlists."""

    enabled: bool
    source: McpSource
    allowed_hosts: tuple[str, ...]
    allowed_origins: tuple[str, ...]


def _check_block(raw: object) -> None:
    """Refuse a non-mapping ``mcp`` value."""
    if not isinstance(raw, Mapping):
        raise McpConfigurationError("mcp must be a mapping")


def resolve_mcp_enabled(
    config: Mapping[str, Any], environ: Mapping[str, str]
) -> tuple[bool, McpSource]:
    """Resolve the MCP release gate and say where the value came from.

    Precedence is ``FORAGE_MCP_ENABLED`` (exactly ``1`` or ``0``), then
    ``config.yaml``'s ``mcp.enabled``, then ``False``. The config key is
    validated even when the environment overrides it. Neither refusal echoes
    the offending value.
    """
    raw: object = config.get("mcp", {})
    _check_block(raw)
    block = cast(Mapping[str, Any], raw)
    present = "enabled" in block
    configured: object = block.get("enabled", False)
    if not isinstance(configured, bool):
        raise McpConfigurationError("mcp.enabled must be a boolean")
    env_value = environ.get(MCP_ENV_VAR, "").strip()
    if env_value == "1":
        return True, "env"
    if env_value == "0":
        return False, "env"
    if env_value:
        raise McpConfigurationError(f"{MCP_ENV_VAR} must be '1' or '0'")
    return configured, "config" if present else "default"


def _valid_port(port: str, *, wildcard: bool) -> bool:
    if wildcard and port == "*":
        return True
    return bool(_PORT.fullmatch(port)) and 1 <= int(port) <= 65535


def _valid_authority(authority: str) -> bool:
    """Check ``host``, ``host:port`` or ``host:*`` (host: DNS, IPv4, ``[IPv6]``)."""
    if authority.startswith("["):
        close = authority.find("]")
        if close == -1:
            return False
        try:
            ipaddress.IPv6Address(authority[1:close])
        except ValueError:
            return False
        rest = authority[close + 1 :]
        return rest == "" or (
            rest.startswith(":") and _valid_port(rest[1:], wildcard=True)
        )
    host, sep, port = authority.partition(":")
    if not _DNS_NAME.fullmatch(host) or len(host) > 253:
        return False
    return not sep or _valid_port(port, wildcard=True)


def _valid_origin(entry: str) -> bool:
    scheme, sep, authority = entry.partition("://")
    return bool(sep) and scheme in _SCHEMES and _valid_authority(authority)


def _entries(
    key: str, raw: object, check: Callable[[str], bool], kind: str
) -> tuple[str, ...]:
    if not isinstance(raw, list):
        raise McpConfigurationError(f"mcp.{key} must be a list of strings")
    items = cast(list[object], raw)
    if len(items) > MAX_ENTRIES_PER_LIST:
        raise McpConfigurationError(
            f"mcp.{key} has more than {MAX_ENTRIES_PER_LIST} entries"
        )
    out: list[str] = []
    for index, item in enumerate(items):
        if not isinstance(item, str) or not item or len(item) > MAX_ENTRY_CHARS:
            raise McpConfigurationError(
                f"mcp.{key}[{index}] must be a non-empty string of at most "
                f"{MAX_ENTRY_CHARS} characters"
            )
        if not check(item):
            raise McpConfigurationError(f"mcp.{key}[{index}] is not a valid {kind}")
        out.append(item)
    return tuple(out)


def resolve_mcp_settings(
    config: Mapping[str, Any], environ: Mapping[str, str]
) -> McpSettings:
    """Resolve the gate and validate both allowlists, always, in one pass.

    The allowlists are validated whether or not the gate is open so a malformed
    block never waits for the day someone flips the switch. An empty
    ``allowed_hosts`` only refuses boot with the gate open, where it would
    refuse every request.
    """
    enabled, source = resolve_mcp_enabled(config, environ)
    raw: object = config.get("mcp", {})
    _check_block(raw)
    block = cast(Mapping[str, Any], raw)
    hosts = _entries(
        "allowed_hosts",
        block.get("allowed_hosts", list(DEFAULT_ALLOWED_HOSTS)),
        _valid_authority,
        "host entry",
    )
    origins = _entries(
        "allowed_origins",
        block.get("allowed_origins", []),
        _valid_origin,
        "origin entry",
    )
    if enabled and not hosts:
        raise McpConfigurationError(
            "mcp.allowed_hosts is empty while the MCP surface is enabled; "
            "every request would be refused"
        )
    return McpSettings(enabled, source, hosts, origins)


def require_sdk() -> None:
    """Refuse boot with a fixed message if the ``mcp`` SDK cannot be imported."""
    try:
        importlib.import_module("mcp")
    except ImportError:
        raise McpConfigurationError(SDK_MISSING_MESSAGE) from None


# -- the tools (US-003) -------------------------------------------------------

#: The one tool table: name -> (HTTP route, request model, response model).
#: Registration, the schemas and the spec-3 mirror test all read this.
TOOL_ROUTES: dict[str, tuple[str, type[BaseModel], type[BaseModel]]] = {
    "search": ("/search", SearchRequest, SearchResponse),
    "retrieve": ("/retrieve", RetrieveRequest, RetrievedContent),
}

#: Served text. Network controls are guarantees; content verdicts are detection.
TOOL_DESCRIPTIONS: dict[str, str] = {
    "search": (
        "Search the web through Forage's configured provider chain. Arguments "
        "are the POST /search request body; the result is the POST /search "
        "response body. Every result is sanitized and carries injection "
        "signals: they are detection, not a guarantee the content is safe."
    ),
    "retrieve": (
        "Fetch and sanitize one URL through Forage's pipeline. Arguments are "
        "the POST /retrieve request body; the result is the POST /retrieve "
        "response body. Fetching is bounded by Forage's network controls; a "
        "quarantine verdict is detection, not a guarantee the content is safe."
    ),
}

TOOL_ERROR_KINDS = ("invalid_arguments", "unknown_tool", "internal")

#: Every ``/metrics.mcp.tool_errors`` key, in wire order: the three kinds above,
#: then each ``PipelineError`` code ``perform_retrieve`` / ``perform_search`` can
#: raise, read from the contract's constant sets and never from runtime strings.
METRIC_TOOL_ERROR_KEYS: tuple[str, ...] = (
    *TOOL_ERROR_KINDS,
    *sorted(contract.RETRIEVE_ERROR_CODES | contract.SEARCH_ERROR_CODES),
)

#: ``/metrics.mcp.calls`` keys: the tool names, in wire order.
METRIC_CALL_KEYS: tuple[str, ...] = tuple(TOOL_ROUTES)

#: HTTP status -> ``/metrics.mcp.refusals`` key, for statuses the surface itself
#: answers. ``auth`` (401) is counted by the bearer middleware instead.
REFUSAL_STATUS_KEYS: dict[int, str] = {
    413: "too_large",
    400: "bad_request",
    421: "host",
    403: "origin",
    405: "method_not_allowed",
    406: "not_acceptable",
    404: "not_found",
}

#: ``/metrics.mcp.refusals`` keys, in wire order.
METRIC_REFUSAL_KEYS: tuple[str, ...] = (
    "auth",
    *REFUSAL_STATUS_KEYS.values(),
)

_TEXT_UNKNOWN_TOOL = "unknown tool"
_TEXT_INVALID_ARGUMENTS = "invalid arguments"
_TEXT_INTERNAL_ERROR = "internal error"


def tool_definitions() -> list[mcp_types.Tool]:
    """The served tool list, built from ``TOOL_ROUTES`` and ``TOOL_DESCRIPTIONS``.

    Pure and synchronous: no session, no event loop and no ``state``.
    """
    from mcp import types

    return [
        types.Tool(
            name=name,
            description=TOOL_DESCRIPTIONS[name],
            input_schema=request.model_json_schema(mode="validation"),
            output_schema=response.model_json_schema(mode="serialization"),
        )
        for name, (_route, request, response) in TOOL_ROUTES.items()
    ]


def _error_result(
    text: str, structured: dict[str, Any] | None = None
) -> mcp_types.CallToolResult:
    from mcp import types

    return types.CallToolResult(
        content=[types.TextContent(type="text", text=text)],
        structured_content=structured,
        is_error=True,
    )


def build_mcp_server(
    state: State,
    *,
    on_tool_error: Callable[[str], None] | None = None,
    on_call: Callable[[str], None] | None = None,
) -> Server[Any]:
    """Build the low-level MCP ``Server`` that serves ``search`` and ``retrieve``.

    ``mcp`` is imported here, never at module level. Listing tools never
    touches ``state``. ``on_tool_error`` receives the closed kind of each
    tool-level error (``invalid_arguments``, ``unknown_tool``, ``internal``, or
    a pipeline error code) so the caller owns the counters. ``on_call``
    receives the name of every call to a known tool, at dispatch.
    """
    from mcp import types
    from mcp.server.context import ServerRequestContext
    from mcp.server.lowlevel import Server

    def count(kind: str) -> None:
        if on_tool_error is not None:
            on_tool_error(kind)

    async def on_list_tools(
        ctx: ServerRequestContext[Any], params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        return types.ListToolsResult(tools=tool_definitions())

    async def on_call_tool(
        ctx: ServerRequestContext[Any], params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        entry = TOOL_ROUTES.get(params.name)
        if entry is None:
            count("unknown_tool")
            return _error_result(_TEXT_UNKNOWN_TOOL)
        route, request_model, _response_model = entry
        if on_call is not None:
            on_call(params.name)
        try:
            body = request_model.model_validate(params.arguments or {})
        except ValidationError as exc:
            # Imported here: retrieval_app imports this module at load time.
            from retrieval_app import redact_validation_errors

            count("invalid_arguments")
            return _error_result(
                _TEXT_INVALID_ARGUMENTS,
                {"detail": redact_validation_errors(exc.errors(), route)},
            )
        try:
            from retrieval_app import perform_retrieve, perform_search

            result: BaseModel
            if params.name == "search":
                result = await perform_search(state, cast(SearchRequest, body))
            elif params.name == "retrieve":
                result = await perform_retrieve(state, cast(RetrieveRequest, body))
            else:
                # A TOOL_ROUTES entry with no branch here: fail as `internal`
                # rather than route it to some other tool.
                raise RuntimeError("tool has no dispatch branch")
        except PipelineError as exc:
            count(exc.error)
            return _error_result(
                f"{exc.error}: {exc.reason}",
                {
                    "error": exc.error,
                    "reason": exc.reason,
                    "request_id": exc.request_id,
                },
            )
        except Exception as exc:
            # The type only: the message may carry caller bytes (invariant 6).
            logger.warning("mcp_tool_internal_error — %s", type(exc).__name__)
            count("internal")
            return _error_result(_TEXT_INTERNAL_ERROR)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=result.model_dump_json())],
            structured_content=result.model_dump(mode="json"),
            is_error=False,
        )

    return Server(
        "forage",
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
    )


# -- serving (US-004) ---------------------------------------------------------

#: The path the SDK sub-app serves at. The dispatcher rewrites to it.
MCP_STREAMABLE_PATH = "/"

#: Content type of every non-error response the sub-app produces.
JSON_CONTENT_TYPE = "application/json"

#: The closed table of JSON-RPC error texts. The SDK's own message can echo
#: caller bytes (an unknown method name, a field value), so no SDK text is
#: ever served; an unknown code gets ``_GENERIC_ERROR_TEXT``.
ERROR_TEXTS: dict[int, str] = {
    -32700: "Parse error",
    -32600: "Invalid request",
    -32601: "Method not found",
    -32602: "Invalid params",
    -32603: "Internal error",
    -32022: "Unsupported protocol version",
    -32001: "Request timeout",
    -32800: "Request cancelled",
}
_GENERIC_ERROR_TEXT = "Request failed"
_UNSUPPORTED_VERSION_CODE = -32022
_INTERNAL_CODE = -32603
#: The only shape of a caller-proposed protocol version a -32022 echoes.
_VERSION_SHAPE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def fixed_internal_error_body() -> bytes:
    """The fail-closed JSON-RPC body: ``-32603`` with the fixed text, id null."""
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": _INTERNAL_CODE, "message": ERROR_TEXTS[_INTERNAL_CODE]},
        },
        separators=(",", ":"),
    ).encode()


def _scrub_error(error: object) -> dict[str, Any]:
    """Rebuild one JSON-RPC ``error`` object from the closed table."""
    raw = cast(dict[str, Any], error) if isinstance(error, dict) else {}
    code = raw.get("code")
    if not isinstance(code, int) or isinstance(code, bool):
        code = _INTERNAL_CODE
    scrubbed: dict[str, Any] = {
        "code": code,
        "message": ERROR_TEXTS.get(code, _GENERIC_ERROR_TEXT),
    }
    if code == _UNSUPPORTED_VERSION_CODE:
        data = raw.get("data")
        supported = (
            cast(dict[str, Any], data).get("supported")
            if isinstance(data, dict)
            else None
        )
        if isinstance(supported, list):
            versions = [v for v in cast(list[Any], supported) if isinstance(v, str)]
            requested = cast(dict[str, Any], data).get("requested")
            # The SDK client's error-data model requires `requested`; without
            # it `mode="auto"` falls back to legacy initialize (measured). It is
            # the caller's echo, so it survives only as a bare `YYYY-MM-DD`
            # date (no room for caller bytes) and is otherwise the fixed "".
            if not isinstance(requested, str) or not _VERSION_SHAPE.fullmatch(
                requested
            ):
                requested = ""
            scrubbed["data"] = {"supported": versions, "requested": requested}
    return scrubbed


def _scrub_message(message: object) -> tuple[object, bool]:
    """Scrub the top-level ``error`` member only; report whether it changed."""
    unchanged: object = message
    if not isinstance(message, dict):
        return unchanged, False
    fields = cast(dict[str, Any], message)
    if "error" not in fields:
        return unchanged, False
    return {**fields, "error": _scrub_error(fields["error"])}, True


def scrub_response_body(body: bytes) -> bytes:
    """Return ``body`` with every JSON-RPC ``error`` rebuilt from the fixed table.

    A body with no error member is returned byte-identical. A body that is not
    valid JSON fails closed to the fixed ``-32603`` error. Only the top-level
    ``error`` member of each message (or batch entry) is touched, never an
    ``error`` key inside a result. The JSON-RPC ``id`` is echoed untouched: it
    is the one caller-supplied value a response carries, bounded by the 4 MiB
    body cap.
    """
    try:
        parsed: object = json.loads(body)
    except ValueError:
        # A fixed line: the body itself is never logged.
        logger.warning("mcp_response_replaced — invalid JSON body")
        return fixed_internal_error_body()
    changed = False
    out: object
    if isinstance(parsed, list):
        items: list[object] = []
        for item in cast(list[object], parsed):
            new, hit = _scrub_message(item)
            items.append(new)
            changed = changed or hit
        out = items
    else:
        out, changed = _scrub_message(parsed)
    if not changed:
        return body
    return json.dumps(out, separators=(",", ":"), ensure_ascii=False).encode()


#: The SDK logger that quotes a refused caller ``Host`` / ``Origin`` value.
TRANSPORT_SECURITY_LOGGER = "mcp.server.transport_security"


class TransportSecurityLogFilter(logging.Filter):
    """Drop the caller's value from the SDK's Host/Origin refusal lines.

    The SDK logs ``Invalid Host header: %r`` with the caller's text; this keeps
    the fixed part before the colon and discards the arguments, so the service
    log carries no caller-controlled bytes from a refusal.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        message = str(record.msg)
        record.msg = message.split(":", 1)[0]
        record.args = None
        return True


def install_transport_security_log_filter() -> None:
    """Attach the filter once to the SDK's transport-security logger."""
    sdk_logger = logging.getLogger(TRANSPORT_SECURITY_LOGGER)
    if not any(isinstance(f, TransportSecurityLogFilter) for f in sdk_logger.filters):
        sdk_logger.addFilter(TransportSecurityLogFilter())


def scrubbed_response(
    status: int, headers: Iterable[tuple[bytes, bytes]], body: bytes
) -> tuple[list[tuple[bytes, bytes]], bytes]:
    """Return the headers and body to send in place of one buffered response.

    A body-less 202/204 passes. Anything else must be ``application/json``
    holding valid JSON (then its errors are rebuilt by
    :func:`scrub_response_body`), or it is replaced by the fixed ``-32603``
    error with the status kept. ``Content-Length`` and ``Content-Type`` are
    rebuilt; every other header is kept in order.
    """
    original = list(headers)
    kept = [
        (k, v)
        for k, v in original
        if k.lower() not in (b"content-length", b"content-type")
    ]
    content_type = next(
        (
            v.split(b";", 1)[0].strip().lower()
            for k, v in original
            if k.lower() == b"content-type"
        ),
        b"",
    )
    ctype: str | None = JSON_CONTENT_TYPE
    if not body and status in (202, 204):
        out, ctype = body, None
    elif content_type != JSON_CONTENT_TYPE.encode():
        # Status only: no body or header bytes reach the log.
        logger.warning(
            "mcp_response_replaced — non-JSON content type, status %d", status
        )
        out = fixed_internal_error_body()
    else:
        out = scrub_response_body(body)
    kept.append((b"content-length", str(len(out)).encode()))
    if ctype is not None:
        kept.append((b"content-type", ctype.encode()))
    return kept, out


async def start_mcp_surface(
    state: State, stack: AsyncExitStack, settings: McpSettings
) -> ASGIApp:
    """Build the server and its stateless sub-app, and enter its run context.

    Called once per lifespan entry with the gate open: a session manager's
    ``run()`` can be entered once per instance, so nothing here is cached. The
    run context is registered on ``stack`` so the caller closes it on exit.
    """
    from mcp.server.transport_security import TransportSecuritySettings

    install_transport_security_log_filter()
    metrics: Any = getattr(state, "mcp_metrics", None)
    server = (
        build_mcp_server(state)
        if metrics is None
        else build_mcp_server(
            state,
            on_tool_error=metrics.record_tool_error,
            on_call=metrics.record_call,
        )
    )
    sub_app = server.streamable_http_app(
        streamable_http_path=MCP_STREAMABLE_PATH,
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            allowed_hosts=list(settings.allowed_hosts),
            allowed_origins=list(settings.allowed_origins),
        ),
    )
    await stack.enter_async_context(server.session_manager.run())
    return sub_app
