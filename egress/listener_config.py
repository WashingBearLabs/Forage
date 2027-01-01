"""Parse the listener's flat ``egress.*`` keys: socket paths and bounds.

Called by ``egress.config._parse_sections`` with the whole merged mapping.
Every failure is an :class:`EgressConfigError` subclass whose ``str()`` is a
closed token; no value, and no path, is ever echoed.
"""

from __future__ import annotations

import os
from typing import Any, cast

from egress.bounds import (
    DEFAULT_BACKGROUND_SOCKET_PATH,
    DEFAULT_SOCKET_PATH,
    Bounds,
    ListenerConfig,
)
from egress.config import (
    BoundsOutOfRange,
    EgressNotMapping,
    SocketPathNotAbsolute,
    SocketPathsEqual,
    SocketPathTooLong,
)
from pipeline.config_bounds import bounded_int

__all__ = [
    "SUN_PATH_LIMIT",
    "BoundsOutOfRange",
    "ListenerConfig",
    "SocketPathNotAbsolute",
    "SocketPathTooLong",
    "SocketPathsEqual",
    "parse_listener_config",
]

#: macOS's ``sun_path`` is 104 bytes, the smaller of the platforms we run on.
SUN_PATH_LIMIT = 104

_KIB = 1024
_MIB = 1024 * 1024


def _socket_path(block: dict[str, Any], key: str, default: str) -> str:
    value = block.get(key, default)
    if not isinstance(value, str) or not os.path.isabs(value):
        raise SocketPathNotAbsolute
    if len(os.fsencode(value)) >= SUN_PATH_LIMIT:
        raise SocketPathTooLong
    return value


def parse_listener_config(config: dict[str, Any]) -> tuple[ListenerConfig, Bounds]:
    """Read the socket paths and bounds from the merged configuration mapping."""
    raw_block = config.get("egress", {})
    if not isinstance(raw_block, dict):
        raise EgressNotMapping
    block = cast(dict[str, Any], raw_block)

    proxy_path = _socket_path(block, "socket_path", DEFAULT_SOCKET_PATH)
    background_path = _socket_path(
        block, "background_socket_path", DEFAULT_BACKGROUND_SOCKET_PATH
    )
    if proxy_path == background_path:
        raise SocketPathsEqual

    d = Bounds()
    err = BoundsOutOfRange
    bounds = Bounds(
        max_request_line=bounded_int(
            block,
            "max_request_line",
            d.max_request_line,
            minimum=1024,
            maximum=64 * _KIB,
            error=err,
        ),
        max_header_bytes=bounded_int(
            block,
            "max_header_bytes",
            d.max_header_bytes,
            minimum=4 * _KIB,
            maximum=256 * _KIB,
            error=err,
        ),
        max_header_lines=bounded_int(
            block,
            "max_header_lines",
            d.max_header_lines,
            minimum=16,
            maximum=1000,
            error=err,
        ),
        header_timeout=bounded_int(
            block,
            "header_timeout",
            int(d.header_timeout),
            minimum=1,
            maximum=60,
            error=err,
        ),
        first_byte_timeout=bounded_int(
            block,
            "first_byte_timeout",
            int(d.first_byte_timeout),
            minimum=1,
            maximum=60,
            error=err,
        ),
        connect_timeout=bounded_int(
            block,
            "connect_timeout",
            int(d.connect_timeout),
            minimum=1,
            maximum=60,
            error=err,
        ),
        idle_timeout=bounded_int(
            block,
            "idle_timeout",
            int(d.idle_timeout),
            minimum=5,
            maximum=3600,
            error=err,
        ),
        max_lifetime=bounded_int(
            block,
            "max_lifetime",
            int(d.max_lifetime),
            minimum=10,
            maximum=86400,
            error=err,
        ),
        max_tunnel_bytes=bounded_int(
            block,
            "max_tunnel_bytes",
            d.max_tunnel_bytes,
            minimum=_MIB,
            maximum=4 * 1024 * _MIB,
            error=err,
        ),
        max_connections=bounded_int(
            block,
            "max_connections",
            d.max_connections,
            minimum=1,
            maximum=4096,
            error=err,
        ),
        max_pending=bounded_int(
            block,
            "max_pending",
            d.max_pending,
            minimum=1,
            maximum=1024,
            error=err,
        ),
    )
    return ListenerConfig(proxy_path, background_path), bounds
