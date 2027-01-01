"""Parse the operator's ``egress:`` block.

A broken allowlist is soft-closed: the proxy boots, refuses every destination
and reports why. Everything else that is malformed raises
:class:`EgressConfigError`, so the proxy refuses to boot.

Nothing here logs, and no error or code carries a configured value.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar, cast, get_args

from egress.bounds import (
    DEFAULT_ADMIN_SOCKET_PATH,
    Bounds,
    ListenerConfig,
    SessionsConfig,
)
from egress.hostnames import canonical_host
from egress.types import (
    ANY_HOST,
    INVALID,
    AddressClassSwitches,
    AnyHost,
    EgressConfig,
    Invalid,
)
from pipeline.config_bounds import bounded_bool, bounded_float
from pipeline.config_load import (
    CONFIG_OVERLAY_ENV_VAR,
    KNOWN_CONFIG_KEYS,
    apply_config_overlay,
    load_config_file,
    policy_domain_entries_max_bytes_from_config,
)
from pipeline.config_overlay import ConfigOverlayError, ConfigOverlayToken
from url_validator import HostRejection, domain_list_bytes

SHIPPED_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config.yaml"

_DEFAULT_DNS_TIMEOUT_SECONDS = 5.0
_MIN_DNS_TIMEOUT_SECONDS = 0.5
_MAX_DNS_TIMEOUT_SECONDS = 30.0
_MAX_NAME_LENGTH = 253
_MISSING = object()


class EgressConfigError(ValueError):
    """A boot refusal. ``str()`` is the closed token, whatever was passed."""

    token: ClassVar[str]

    def __str__(self) -> str:
        return self.token


class EgressNotMapping(EgressConfigError):
    token = "egress_not_mapping"


class EgressUnknownKey(EgressConfigError):
    token = "egress_unknown_key"


class EgressSwitchNotBool(EgressConfigError):
    token = "egress_switch_not_bool"


class EgressTimeoutOutOfRange(EgressConfigError):
    token = "egress_timeout_out_of_range"


class EgressDeniedHostInvalid(EgressConfigError):
    token = "egress_denied_host_invalid"


class SeedBlocklistInvalid(EgressConfigError):
    token = "seed_blocklist_invalid"


class BoundsOutOfRange(EgressConfigError):
    token = "bounds_out_of_range"


class SocketPathNotAbsolute(EgressConfigError):
    token = "socket_path_not_absolute"


class SocketPathTooLong(EgressConfigError):
    token = "socket_path_too_long"


class SocketPathsEqual(EgressConfigError):
    token = "socket_paths_equal"


class SessionsInvalid(EgressConfigError):
    token = "sessions_invalid"


class RegistryPathInvalid(EgressConfigError):
    token = "registry_path_invalid"


class AdminSocketPathInvalid(EgressConfigError):
    token = "admin_socket_path_invalid"


class SocketDirsShared(EgressConfigError):
    token = "socket_dirs_shared"


EGRESS_CONFIG_TOKENS: tuple[str, ...] = (
    EgressNotMapping.token,
    EgressUnknownKey.token,
    EgressSwitchNotBool.token,
    EgressTimeoutOutOfRange.token,
    EgressDeniedHostInvalid.token,
    SeedBlocklistInvalid.token,
    BoundsOutOfRange.token,
    SocketPathNotAbsolute.token,
    SocketPathTooLong.token,
    SocketPathsEqual.token,
    SessionsInvalid.token,
    RegistryPathInvalid.token,
    AdminSocketPathInvalid.token,
    SocketDirsShared.token,
)


def _normalise_entry(raw: str, *, denylist: bool) -> str | None:
    """Return the canonical form of one host-list entry, or ``None``.

    Unlike ``url_validator.normalize_domain_entries``, single-label names such
    as ``nas`` are kept: reaching the LAN is what the proxy is for. A
    ``.suffix`` entry needs a name of two or more labels, since
    ``hostname_matches`` would never match anything else. A denylist stores it
    without the dot.
    """
    entry = raw.strip()
    suffix = entry.startswith(".")
    result = canonical_host(entry[1:] if suffix else entry)
    if isinstance(result, HostRejection):
        return None
    if result.kind == "name":
        labels = result.host.split(".")
        if (
            not all(labels)
            or len(result.host) > _MAX_NAME_LENGTH
            or (suffix and len(labels) < 2)
        ):
            return None
    elif suffix:
        return None
    return f".{result.host}" if suffix and not denylist else result.host


def _allowed_hosts(
    value: object, budget_bytes: int
) -> tuple[AnyHost | tuple[str, ...] | Invalid, str | None]:
    """Parse the host allowlist: all of it, or ``Invalid`` and the reason."""
    if value is _MISSING:
        return INVALID, "allowed_hosts_missing"
    if not isinstance(value, list):
        return INVALID, "allowed_hosts_not_list"
    entries = cast(list[object], value)
    if not entries:
        return INVALID, "allowed_hosts_empty"
    if entries == ["*"]:
        return ANY_HOST, None
    if "*" in entries:
        return INVALID, "allowed_hosts_star_mixed"
    strings: list[str] = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, str):
            return INVALID, f"allowed_hosts_bad_entry:{index}"
        strings.append(entry)
    if domain_list_bytes(strings) > budget_bytes:
        return INVALID, "allowed_hosts_over_budget"
    hosts: list[str] = []
    for index, entry in enumerate(strings):
        host = _normalise_entry(entry, denylist=False)
        if host is None:
            return INVALID, f"allowed_hosts_bad_entry:{index}"
        hosts.append(host)
    return tuple(hosts), None


def _allowed_ports(value: object) -> tuple[frozenset[int] | Invalid, str | None]:
    """Parse the port allowlist: all of it, or ``Invalid`` and the reason."""
    if value is _MISSING:
        return INVALID, "allowed_ports_missing"
    if not isinstance(value, list):
        return INVALID, "allowed_ports_not_list"
    entries = cast(list[object], value)
    if not entries:
        return INVALID, "allowed_ports_empty"
    if "*" in entries and len(entries) > 1:
        return INVALID, "allowed_ports_star_mixed"
    ports: set[int] = set()
    for index, port in enumerate(entries):
        if (
            isinstance(port, bool)
            or not isinstance(port, int)
            or not 1 <= port <= 65535
        ):
            return INVALID, f"allowed_ports_bad_entry:{index}"
        ports.add(port)
    return frozenset(ports), None


def _denylist(value: object, *, error: type[EgressConfigError]) -> list[str]:
    """Normalise a denylist, refusing boot rather than dropping an entry."""
    if not isinstance(value, list):
        raise error
    hosts: list[str] = []
    for entry in cast(list[object], value):
        host = (
            _normalise_entry(entry, denylist=True) if isinstance(entry, str) else None
        )
        if host is None:
            raise error
        hosts.append(host)
    return hosts


def egress_settings_from_config(config: dict[str, Any]) -> EgressConfig:
    """Build the proxy's settings from the merged configuration mapping.

    A missing leaf takes its shipped default, except the two allowlists, which
    have no permissive default.
    """
    raw_block = config.get("egress", {})
    if not isinstance(raw_block, dict):
        raise EgressNotMapping
    block = cast(dict[str, Any], raw_block)
    known_leaves = {
        key.removeprefix("egress.")
        for key in KNOWN_CONFIG_KEYS
        if key.startswith("egress.")
    }
    if any(leaf not in known_leaves for leaf in block):
        raise EgressUnknownKey

    switches = AddressClassSwitches(
        private=bounded_bool(block, "allow_private", True, error=EgressSwitchNotBool),
        loopback=bounded_bool(
            block, "allow_loopback", False, error=EgressSwitchNotBool
        ),
        link_local=bounded_bool(
            block, "allow_link_local", False, error=EgressSwitchNotBool
        ),
        metadata=bounded_bool(
            block, "allow_metadata", False, error=EgressSwitchNotBool
        ),
    )
    dns_timeout = bounded_float(
        block,
        "dns_timeout_seconds",
        _DEFAULT_DNS_TIMEOUT_SECONDS,
        minimum=_MIN_DNS_TIMEOUT_SECONDS,
        maximum=_MAX_DNS_TIMEOUT_SECONDS,
        error=EgressTimeoutOutOfRange,
    )
    extra = _denylist(block.get("denied_hosts", []), error=EgressDeniedHostInvalid)
    seed = _denylist(config.get("seed_blocklist", []), error=SeedBlocklistInvalid)

    budget_bytes, _ = policy_domain_entries_max_bytes_from_config(config)
    hosts, hosts_code = _allowed_hosts(
        block.get("allowed_hosts", _MISSING), budget_bytes
    )
    ports, ports_code = _allowed_ports(block.get("allowed_ports", _MISSING))

    return EgressConfig(
        hosts=hosts,
        ports=ports,
        switches=switches,
        denied=tuple(dict.fromkeys([*seed, *extra])),
        dns_timeout=dns_timeout,
        invalid_codes=tuple(code for code in (hosts_code, ports_code) if code),
    )


class ConfigMissing(EgressConfigError):
    token = "config_missing"


class ConfigUnreadable(EgressConfigError):
    token = "config_unreadable"


class OverlayMissing(EgressConfigError):
    token = "overlay_missing"


class OverlayUnreadable(EgressConfigError):
    token = "overlay_unreadable"


class OverlayNotMapping(EgressConfigError):
    token = "overlay_not_mapping"


class OverlayUnknownKey(EgressConfigError):
    token = "overlay_unknown_key"


class OverlayNullValue(EgressConfigError):
    token = "overlay_null_value"


class OverlayShapeMismatch(EgressConfigError):
    token = "overlay_shape_mismatch"


# One subclass per ConfigOverlayToken member; a test asserts the keys equal the
# Literal's members, so a new overlay token cannot be missed.
_OVERLAY_ERRORS: dict[str, type[EgressConfigError]] = {
    cls.token: cls
    for cls in (
        OverlayMissing,
        OverlayUnreadable,
        OverlayNotMapping,
        OverlayUnknownKey,
        OverlayNullValue,
        OverlayShapeMismatch,
    )
}

OVERLAY_TOKENS: tuple[str, ...] = tuple(get_args(ConfigOverlayToken))

PROXY_CONFIG_TOKENS: tuple[str, ...] = (
    ConfigMissing.token,
    ConfigUnreadable.token,
    *OVERLAY_TOKENS,
    *EGRESS_CONFIG_TOKENS,
)


@dataclass(frozen=True, slots=True)
class ProxyConfig:
    """The proxy's whole effective configuration, parsed once at boot.

    Each sibling section adds a typed field here, defaulted to that section
    parsed from an empty mapping. No raw mapping is exposed.
    """

    egress: EgressConfig
    overlay_keys: tuple[str, ...] | None = None
    listener: ListenerConfig = field(default_factory=ListenerConfig)
    bounds: Bounds = field(default_factory=Bounds)
    sessions: SessionsConfig = field(default_factory=SessionsConfig)
    admin_socket_path: str = DEFAULT_ADMIN_SOCKET_PATH


def _parse_sections(
    merged: dict[str, Any],
    egress: EgressConfig,
    overlay_keys: tuple[str, ...] | None,
) -> ProxyConfig:
    """Run every sibling parser, in a fixed order, and assemble the result.

    Sibling parsers are imported here, lazily, so this module has no
    import-time dependency on them. Each sibling story adds its call and its
    ``ProxyConfig`` field in the same commit.
    """
    from egress.admin_config import admin_socket_path_from_config
    from egress.listener_config import parse_listener_config
    from egress.sessions_config import sessions_settings_from_config

    listener, bounds = parse_listener_config(merged)
    sessions = sessions_settings_from_config(merged)
    admin_socket_path = admin_socket_path_from_config(merged)
    return ProxyConfig(
        egress=egress,
        overlay_keys=overlay_keys,
        listener=listener,
        bounds=bounds,
        sessions=sessions,
        admin_socket_path=admin_socket_path,
    )


def check_registry_dir(proxy: ProxyConfig) -> None:
    """Refuse a registry socket that shares a directory with a client socket.

    The registry directory is a different trust boundary from the proxy's: a
    client that may reach the proxy socket must not be able to reach (or, by
    directory permissions, replace) the registry socket.
    """
    registry = os.path.normpath(proxy.sessions.registry_socket_path)
    registry_dir = os.path.dirname(registry)
    for other in (
        proxy.listener.socket_path,
        proxy.listener.background_socket_path,
    ):
        other = os.path.normpath(other)
        if registry == other or registry_dir == os.path.dirname(other):
            raise RegistryPathInvalid


def check_socket_dirs(proxy: ProxyConfig) -> None:
    """Refuse four egress sockets that are not distinct, or that share a trust dir.

    The proxy, background, registry and admin paths are pairwise distinct, and
    the registry and admin sockets each live in a directory no other egress
    socket uses. The registry/proxy clash is reported earlier, by
    :func:`check_registry_dir`, as ``registry_path_invalid``.
    """
    paths = [
        os.path.normpath(p)
        for p in (
            proxy.listener.socket_path,
            proxy.listener.background_socket_path,
            proxy.sessions.registry_socket_path,
            proxy.admin_socket_path,
        )
    ]
    if len(set(paths)) != len(paths):
        raise SocketDirsShared
    dirs = [os.path.dirname(p) for p in paths]
    for guarded in (2, 3):
        others = [d for i, d in enumerate(dirs) if i != guarded]
        if dirs[guarded] in others:
            raise SocketDirsShared


# Run in order on the assembled object; each raises an EgressConfigError
# subclass. ``check_socket_dirs`` is last: the final socket was added by the
# health spec.
_CROSS_CHECKS: tuple[Callable[[ProxyConfig], None], ...] = (
    check_registry_dir,
    check_socket_dirs,
)


def _read_untyped(path: Path) -> object:
    """``load_config_file``, typed by what a YAML top level can really be."""
    return load_config_file(path)


def load_proxy_config(
    *,
    config_path: Path = SHIPPED_CONFIG_PATH,
    environ: Mapping[str, str] = os.environ,
) -> ProxyConfig:
    """Load the proxy's effective configuration: shipped file plus overlay.

    Every failure is an :class:`EgressConfigError` subclass whose ``str()`` is
    a closed token. Nothing here logs.
    """
    loaded: object = None
    unreadable = False
    try:
        loaded = _read_untyped(config_path)
    except Exception:
        # A YAML error, a decode error, a permission error: all one token.
        unreadable = True
    # Raised outside the handler so nothing chains to the path or the parser.
    if unreadable:
        raise ConfigUnreadable
    if loaded is None:
        raise ConfigMissing
    if not isinstance(loaded, dict):
        raise ConfigUnreadable
    base = cast(dict[str, Any], loaded)

    overlay_keys: tuple[str, ...] | None = None
    merged = base
    refusal: type[EgressConfigError] | None = None
    if environ.get(CONFIG_OVERLAY_ENV_VAR, "").strip():
        try:
            merged, overlay_keys = apply_config_overlay(
                base, KNOWN_CONFIG_KEYS, environ
            )
        except ConfigOverlayError as exc:
            refusal = _OVERLAY_ERRORS[exc.token]
    # Raised outside the handler so __context__ is None, not just suppressed.
    if refusal is not None:
        raise refusal

    egress = egress_settings_from_config(merged)
    proxy = _parse_sections(merged, egress, overlay_keys)
    for check in _CROSS_CHECKS:
        check(proxy)
    return proxy
