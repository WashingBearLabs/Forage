"""The listener's socket paths and resource bounds, as plain values.

Both dataclasses are **unvalidated**: floors and ceilings live in
``egress/listener_config.py`` and are enforced only when a config mapping is
parsed. A test may therefore build ``Bounds(idle_timeout=0.2)`` directly, with a
sub-floor value, for a fast timing test. The defaults here are the shipped
values in ``config.yaml``.
"""

from __future__ import annotations

from dataclasses import dataclass

DEFAULT_SOCKET_PATH = "/run/forage/egress/proxy.sock"
DEFAULT_BACKGROUND_SOCKET_PATH = "/run/forage/egress/background.sock"
DEFAULT_REGISTRY_SOCKET_PATH = "/run/forage/egress-registry/registry.sock"
DEFAULT_REGISTRY_KEY_FILE = "/run/forage/egress-key/registry.key"
DEFAULT_ADMIN_SOCKET_PATH = "/run/forage/egress-admin/admin.sock"


@dataclass(frozen=True, slots=True)
class ListenerConfig:
    """Where the proxy listens."""

    socket_path: str = DEFAULT_SOCKET_PATH
    background_socket_path: str = DEFAULT_BACKGROUND_SOCKET_PATH


@dataclass(frozen=True, slots=True)
class Bounds:
    """Every limit the listener enforces. Timeouts are seconds."""

    max_request_line: int = 8192
    max_header_bytes: int = 32768
    max_header_lines: int = 100
    header_timeout: float = 10
    first_byte_timeout: float = 10
    connect_timeout: float = 10
    idle_timeout: float = 60
    max_lifetime: float = 600
    max_tunnel_bytes: int = 64 * 1024 * 1024
    max_connections: int = 256
    max_pending: int = 64


@dataclass(frozen=True, slots=True)
class SessionsConfig:
    """The session table's limits and the registry's paths, as configured.

    Unvalidated, like :class:`Bounds`: ranges are enforced when a mapping is
    parsed. ``max_connections_per_session`` is the configured value; the
    effective one is ``egress.sessions.effective_session_cap``.
    """

    max_sessions: int = 64
    max_lease_seconds: int = 900
    max_connections_per_session: int = 64
    registry_socket_path: str = DEFAULT_REGISTRY_SOCKET_PATH
    registry_key_file: str = DEFAULT_REGISTRY_KEY_FILE
