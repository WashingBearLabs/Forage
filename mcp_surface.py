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
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, cast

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
