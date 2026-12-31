"""The proxy's status document, as two models.

``StatusDocument`` is the proxy-side, strict model: the admin handler
serialises through it, and its validator holds every counter map to the key
tuples exactly, so the proxy can never emit a document that drifts from its own
vocabulary. ``StatusView`` is the API-side, tolerant model: it requires the
shape and the types, ignores unknown keys at every level, and never checks a
counter map's key set, so an API and a proxy on different image tags still read
each other.

This is an internal interface, not part of the response contract. Import-light:
Pydantic and the key tuples only.
"""

from __future__ import annotations

from typing import Final, Literal, get_args

from pydantic import BaseModel, ConfigDict, StrictBool, StrictInt, model_validator

from egress.metrics import BYTE_DIRECTIONS, CONNECTION_KINDS
from egress.registry_protocol import REGISTRY_COUNTER_KEYS
from egress.tokens import OUTCOME_KEYS, REFUSAL_TOKENS

__all__ = [
    "PROXY_DEGRADED_REASONS",
    "REAPER_STALLED_SECONDS",
    "SCHEMA_VERSION",
    "StatusDocument",
    "StatusView",
    "degraded_reasons_for",
]

SCHEMA_VERSION: Final = 1

#: Proxy-internal reasons. Never API ``DegradedReason`` values.
ProxyDegradedReason = Literal[
    "allowlist_invalid",
    "ports_invalid",
    "reaper_stalled",
    "registry_clock_regressed",
    "registry_unavailable",
]
PROXY_DEGRADED_REASONS: Final[tuple[str, ...]] = get_args(ProxyDegradedReason)

#: Ten of the reaper's one-second ticks.
REAPER_STALLED_SECONDS: Final = 10.0

_COUNTER_KEYS: Final[dict[str, tuple[str, ...]]] = {
    "connections": CONNECTION_KINDS,
    "outcomes": OUTCOME_KEYS,
    "refusals": REFUSAL_TOKENS,
    "registry": REGISTRY_COUNTER_KEYS,
    "bytes": BYTE_DIRECTIONS,
}


def degraded_reasons_for(
    config_reasons: tuple[str, ...],
    *,
    key_available: bool,
    reaper_age_s: float,
    clock_regressed: bool,
) -> list[str]:
    """Sorted, deduplicated degraded reasons from the config and the sessions."""
    reasons = set(config_reasons)
    if not key_available:
        reasons.add("registry_unavailable")
    if reaper_age_s > REAPER_STALLED_SECONDS:
        reasons.add("reaper_stalled")
    if clock_regressed:
        reasons.add("registry_clock_regressed")
    return sorted(reasons)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class _Tolerant(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True, frozen=True)


Counters = dict[str, StrictInt]


class ConfigBlock(_Strict):
    hosts: Literal["any", "listed", "invalid"]
    ports: Literal["listed", "invalid"]
    private: StrictBool
    loopback: StrictBool
    link_local: StrictBool
    metadata: StrictBool


class SessionsBlock(_Strict):
    live: StrictInt
    max_sessions: StrictInt
    key_available: StrictBool
    reaper_age_s: float
    clock_regressed: StrictBool


class ActiveBlock(_Strict):
    open: StrictInt
    pending: StrictInt


class StatusDocument(_Strict):
    """What the proxy serves on ``GET /status``."""

    schema_version: Literal[1]
    status: Literal["healthy", "degraded"]
    degraded_reasons: list[ProxyDegradedReason]
    config: ConfigBlock
    sessions: SessionsBlock
    active: ActiveBlock
    connections: Counters
    outcomes: Counters
    refusals: Counters
    registry: Counters
    bytes: Counters
    uptime_seconds: StrictInt

    @model_validator(mode="after")
    def _closed_vocabulary(self) -> StatusDocument:
        for name, keys in _COUNTER_KEYS.items():
            if set(getattr(self, name)) != set(keys):
                raise ValueError(f"{name} keys drift from the vocabulary")
        if self.degraded_reasons != sorted(set(self.degraded_reasons)):
            raise ValueError("degraded_reasons must be sorted and unique")
        if (self.status == "degraded") != bool(self.degraded_reasons):
            raise ValueError("status disagrees with degraded_reasons")
        return self


class ConfigView(_Tolerant):
    hosts: str
    ports: str
    private: StrictBool
    loopback: StrictBool
    link_local: StrictBool
    metadata: StrictBool


class SessionsView(_Tolerant):
    live: StrictInt
    max_sessions: StrictInt
    key_available: StrictBool
    reaper_age_s: float
    clock_regressed: StrictBool


class ActiveView(_Tolerant):
    open: StrictInt
    pending: StrictInt


class StatusView(_Tolerant):
    """The tolerant reader of a status document: shape and types, no key sets."""

    schema_version: Literal[1]
    status: str
    degraded_reasons: list[str]
    config: ConfigView
    sessions: SessionsView
    active: ActiveView
    connections: Counters
    outcomes: Counters
    refusals: Counters
    registry: Counters
    bytes: Counters
    uptime_seconds: StrictInt
