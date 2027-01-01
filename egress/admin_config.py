"""Parse the admin socket's ``egress.admin_socket_path`` key.

Called by ``egress.config._parse_sections`` with the whole merged mapping.
Every failure is an :class:`EgressConfigError` subclass whose ``str()`` is a
closed token; the value is never echoed.
"""

from __future__ import annotations

import os
from typing import Any, cast

from egress.bounds import DEFAULT_ADMIN_SOCKET_PATH
from egress.config import AdminSocketPathInvalid, EgressNotMapping, SocketPathTooLong
from egress.listener_config import SUN_PATH_LIMIT

__all__ = ["AdminSocketPathInvalid", "admin_socket_path_from_config"]


def _has_control_character(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def admin_socket_path_from_config(config: dict[str, Any]) -> str:
    """Read the admin socket's path from the merged configuration mapping."""
    raw_block = config.get("egress", {})
    if not isinstance(raw_block, dict):
        raise EgressNotMapping
    block = cast(dict[str, Any], raw_block)
    value = block.get("admin_socket_path", DEFAULT_ADMIN_SOCKET_PATH)
    if (
        not isinstance(value, str)
        or not value
        or _has_control_character(value)
        or not os.path.isabs(value)
    ):
        raise AdminSocketPathInvalid
    if len(os.fsencode(value)) >= SUN_PATH_LIMIT:
        raise SocketPathTooLong
    return value
