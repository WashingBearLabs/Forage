"""Boot-time reader for the operator's policy: the one place it is worked out.

Builds :class:`~pipeline.policy_core.OperatorPolicy` from the ``policy:`` block
plus the three existing top-level keys (``promptguard_fail_closed_floor``,
``promptguard_threshold_ceiling``, ``promptguard_threshold``), which stay the
canonical operator keys. Every refusal raises :class:`PolicyConfigurationError`
with a closed token that names the key and never a value, and logs the same
token once at WARNING.

Not a ``_REVISION_SOURCES`` member: it holds no sanitization behaviour.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Any, cast

from pipeline.policy_core import (
    ROUTES,
    Enforcement,
    OperatorPolicy,
    Route,
)
from url_validator import (
    domain_list_bytes,
    hostname_matches,
    normalize_domain_entries,
)

logger = logging.getLogger(__name__)

POLICY_LEAVES: tuple[str, ...] = ("trusted_domains", "verified_domains", "routes")
ROUTE_LEAVES: tuple[str, ...] = ("enforcement",)

_SAFE_LEAF = re.compile(r"[a-z][a-z0-9_]{0,63}")
_UNPRINTABLE = "<unprintable key>"

REASON_NOT_MAPPING = "not_mapping"
REASON_UNKNOWN_KEY = "unknown_key"
REASON_NOT_LIST = "not_list"
REASON_INVALID_ENTRY = "invalid_entry"
REASON_TOO_LARGE = "too_large"
REASON_BELOW_THRESHOLD = "below_threshold"
REASON_UNKNOWN_VALUE = "unknown_value"

TRUSTED_ALSO_BLOCKED = "policy_trusted_also_blocked"


class PolicyConfigurationError(ValueError):
    """Boot refuses: an operator policy value is invalid. Names the key only."""


def _refuse(key: str, reason: str) -> PolicyConfigurationError:
    logger.warning("policy_config_invalid — key=%s reason=%s", key, reason)
    return PolicyConfigurationError(f"{key}: {reason}")


def _echo_leaf(leaf: object) -> str:
    if isinstance(leaf, str) and _SAFE_LEAF.fullmatch(leaf):
        return leaf
    return _UNPRINTABLE


def _operator_list(raw: object, key: str, budget_bytes: int) -> tuple[str, ...]:
    if not isinstance(raw, list):
        raise _refuse(key, REASON_NOT_LIST)
    entries = cast(list[object], raw)
    if not all(isinstance(entry, str) for entry in entries):
        raise _refuse(key, REASON_INVALID_ENTRY)
    strings = cast(list[str], entries)
    if domain_list_bytes(strings) > budget_bytes:
        raise _refuse(key, REASON_TOO_LARGE)
    normalized, dropped = normalize_domain_entries(
        strings, denylist=False, budget_bytes=None
    )
    if dropped:
        raise _refuse(key, REASON_INVALID_ENTRY)
    return tuple(dict.fromkeys(normalized))


def _route_enforcement(raw: object) -> dict[Route, Enforcement]:
    """Read ``policy.routes``; every route defaults to ``enforce``."""
    if not isinstance(raw, dict):
        raise _refuse("policy.routes", REASON_NOT_MAPPING)
    routes = cast(dict[object, object], raw)
    for route in routes:
        if route not in ROUTES:
            raise _refuse(f"policy.routes.{_echo_leaf(route)}", REASON_UNKNOWN_KEY)
    resolved: dict[Route, Enforcement] = {}
    for route in ROUTES:
        raw_route: object = routes.get(route, {})
        key = f"policy.routes.{route}"
        if not isinstance(raw_route, dict):
            raise _refuse(key, REASON_NOT_MAPPING)
        leaves = cast(dict[object, object], raw_route)
        for leaf in leaves:
            if leaf not in ROUTE_LEAVES:
                raise _refuse(f"{key}.{_echo_leaf(leaf)}", REASON_UNKNOWN_KEY)
        mode: object = leaves.get("enforcement", "enforce")
        if mode == "enforce":
            resolved[route] = "enforce"
        elif mode == "signals_only":
            resolved[route] = "signals_only"
        else:
            raise _refuse(f"{key}.enforcement", REASON_UNKNOWN_VALUE)
    return resolved


def _blocked_by(entry: str, seed_blocklist: Sequence[str]) -> bool:
    name = entry.removeprefix(".")
    return any(
        hostname_matches(name, blocked, allow_suffix=True) for blocked in seed_blocklist
    )


def operator_policy_from_config(
    config: Mapping[str, Any],
    *,
    threshold: float,
    fail_closed_floor: bool,
    explicit_ceiling: float | None,
    seed_blocklist: Sequence[str],
    max_bytes: int,
) -> OperatorPolicy:
    """Build the operator policy from the overlaid config, or refuse boot.

    ``threshold`` is the already-resolved ``promptguard_threshold`` default,
    ``fail_closed_floor`` comes from ``RetrieveSettings`` and ``seed_blocklist``
    is the boot-normalised list. ``explicit_ceiling`` is the validated
    ``promptguard_threshold_ceiling`` when the key is present in the config and
    ``None`` when absent, in which case the ceiling equals ``threshold``. An
    explicit value below ``threshold`` refuses boot. ``max_bytes`` is
    ``policy_domain_entries_max_bytes``.
    """
    raw_block: object = config.get("policy", {})
    if not isinstance(raw_block, dict):
        raise _refuse("policy", REASON_NOT_MAPPING)
    block = cast(dict[object, object], raw_block)
    for leaf in block:
        if leaf not in POLICY_LEAVES:
            raise _refuse(f"policy.{_echo_leaf(leaf)}", REASON_UNKNOWN_KEY)

    lists = {
        "trusted_domains": _operator_list(
            block.get("trusted_domains", []), "policy.trusted_domains", max_bytes
        ),
        "verified_domains": _operator_list(
            block.get("verified_domains", []), "policy.verified_domains", max_bytes
        ),
    }

    route_enforcement = _route_enforcement(block.get("routes", {}))

    if explicit_ceiling is None:
        effective_ceiling = threshold
    elif explicit_ceiling < threshold:
        raise _refuse("promptguard_threshold_ceiling", REASON_BELOW_THRESHOLD)
    else:
        effective_ceiling = explicit_ceiling

    for leaf in ("trusted_domains", "verified_domains"):
        for entry in lists[leaf]:
            if _blocked_by(entry, seed_blocklist):
                logger.warning(
                    "%s — key=policy.%s entries=1", TRUSTED_ALSO_BLOCKED, leaf
                )

    return OperatorPolicy(
        trusted_domains=lists["trusted_domains"],
        verified_domains=lists["verified_domains"],
        fail_closed_floor=fail_closed_floor,
        threshold=threshold,
        threshold_ceiling=effective_ceiling,
        seed_blocklist=tuple(seed_blocklist),
        route_enforcement=MappingProxyType(route_enforcement),
    )


__all__ = [
    "POLICY_LEAVES",
    "ROUTE_LEAVES",
    "TRUSTED_ALSO_BLOCKED",
    "PolicyConfigurationError",
    "operator_policy_from_config",
]
