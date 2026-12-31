"""Parse the operator's ``egress:`` block.

A broken allowlist is soft-closed: the proxy boots, refuses every destination
and reports why. Everything else that is malformed raises
:class:`EgressConfigError`, so the proxy refuses to boot.

Nothing here logs, and no error or code carries a configured value.
"""

from __future__ import annotations

from typing import Any, ClassVar, cast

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
    KNOWN_CONFIG_KEYS,
    policy_domain_entries_max_bytes_from_config,
)
from url_validator import HostRejection, domain_list_bytes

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


EGRESS_CONFIG_TOKENS: tuple[str, ...] = (
    EgressNotMapping.token,
    EgressUnknownKey.token,
    EgressSwitchNotBool.token,
    EgressTimeoutOutOfRange.token,
    EgressDeniedHostInvalid.token,
    SeedBlocklistInvalid.token,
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
