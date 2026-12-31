"""Parse the session table's flat ``egress.*`` keys.

Called by ``egress.config._parse_sections`` with the whole merged mapping.
Every failure is an :class:`EgressConfigError` subclass whose ``str()`` is a
closed token; no value, and no path, is ever echoed. These are ceilings an
operator can check, not fail-closed allowlists, so a bad value refuses boot.
"""

from __future__ import annotations

import os
from typing import Any, cast

from egress.bounds import (
    DEFAULT_REGISTRY_KEY_FILE,
    DEFAULT_REGISTRY_SOCKET_PATH,
    SessionsConfig,
)
from egress.config import EgressNotMapping, RegistryPathInvalid, SessionsInvalid
from pipeline.config_bounds import bounded_int

__all__ = ["RegistryPathInvalid", "SessionsInvalid", "sessions_settings_from_config"]


def _absolute_path(block: dict[str, Any], key: str, default: str) -> str:
    value = block.get(key, default)
    if not isinstance(value, str) or not value or not os.path.isabs(value):
        raise RegistryPathInvalid
    return value


def sessions_settings_from_config(config: dict[str, Any]) -> SessionsConfig:
    """Read the session limits and registry paths from the merged mapping."""
    raw_block = config.get("egress", {})
    if not isinstance(raw_block, dict):
        raise EgressNotMapping
    block = cast(dict[str, Any], raw_block)

    d = SessionsConfig()
    err = SessionsInvalid
    return SessionsConfig(
        max_sessions=bounded_int(
            block, "max_sessions", d.max_sessions, minimum=1, maximum=1024, error=err
        ),
        max_lease_seconds=bounded_int(
            block,
            "max_lease_seconds",
            d.max_lease_seconds,
            minimum=60,
            maximum=3600,
            error=err,
        ),
        max_connections_per_session=bounded_int(
            block,
            "max_connections_per_session",
            d.max_connections_per_session,
            minimum=1,
            maximum=4096,
            error=err,
        ),
        registry_socket_path=_absolute_path(
            block, "registry_socket_path", DEFAULT_REGISTRY_SOCKET_PATH
        ),
        registry_key_file=_absolute_path(
            block, "registry_key_file", DEFAULT_REGISTRY_KEY_FILE
        ),
    )
