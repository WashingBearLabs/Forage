"""The types every ``egress/`` module shares.

They live here so that the modules which use them never import each other.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from ipaddress import IPv4Address, IPv6Address
from typing import Final, Literal, get_args

DegradedReason = Literal["allowlist_invalid", "ports_invalid"]
HostsLabel = Literal["any", "listed", "invalid"]
# Declared in precedence order: where two classes apply, the first listed wins.
AddressClass = Literal[
    "metadata",
    "unspecified",
    "multicast",
    "reserved",
    "loopback",
    "link_local",
    "private",
    "public",
]
RefuseReason = Literal[
    "allowlist_invalid",
    "ports_invalid",
    "bad_port",
    "bad_host",
    "denied_host",
    "not_allowlisted",
    "dns_timeout",
    "dns_failure",
    "address_metadata",
    "address_unspecified",
    "address_multicast",
    "address_reserved",
    "address_loopback",
    "address_link_local",
    "address_private",
    "internal_error",
]
REFUSE_REASONS: Final[frozenset[RefuseReason]] = frozenset(get_args(RefuseReason))


class AnyHost(Enum):
    """The allowlist ``["*"]``: every host is allowed by name."""

    ANY_HOST = "any_host"


class Invalid(Enum):
    """A missing or broken allowlist: nothing is allowed."""

    INVALID = "invalid"


ANY_HOST: Final = AnyHost.ANY_HOST
INVALID: Final = Invalid.INVALID


@dataclass(frozen=True, slots=True)
class AddressClassSwitches:
    """Which of the switchable address classes the operator has opened."""

    private: bool
    loopback: bool
    link_local: bool
    metadata: bool


@dataclass(frozen=True, slots=True)
class EgressConfig:
    """The parsed ``egress:`` block plus the effective denylist.

    ``invalid_codes`` holds one closed code per ``Invalid`` allowlist. It never
    holds a configured value.
    """

    hosts: AnyHost | tuple[str, ...] | Invalid
    ports: frozenset[int] | Invalid
    switches: AddressClassSwitches
    denied: tuple[str, ...]
    dns_timeout: float
    invalid_codes: tuple[str, ...] = ()

    def degraded_reasons(self) -> tuple[DegradedReason, ...]:
        """Say which allowlists are broken; empty when healthy."""
        reasons: list[DegradedReason] = []
        if isinstance(self.hosts, Invalid):
            reasons.append("allowlist_invalid")
        if isinstance(self.ports, Invalid):
            reasons.append("ports_invalid")
        return tuple(reasons)

    def invalid_detail(self) -> tuple[str, ...]:
        """Say why each broken allowlist is broken, without echoing it."""
        return self.invalid_codes

    def hosts_label(self) -> HostsLabel:
        """Describe the host allowlist in one closed word."""
        if isinstance(self.hosts, Invalid):
            return "invalid"
        if isinstance(self.hosts, AnyHost):
            return "any"
        return "listed"


@dataclass(frozen=True, slots=True)
class ResolvedAddress:
    """One answer from the resolver."""

    ip: IPv4Address | IPv6Address
    scope_id: int


@dataclass(frozen=True, slots=True)
class Pinned:
    """The one address to dial. It has no host, so the dial cannot resolve."""

    ip: IPv4Address | IPv6Address
    port: int
    scope_id: int


@dataclass(frozen=True, slots=True)
class Refused:
    """A closed refusal. It carries no host.

    ``exc_type`` is the exception's class name, set only with
    ``internal_error``; never its message.
    """

    reason: RefuseReason
    exc_type: str | None = None


@dataclass(frozen=True, slots=True)
class Allowed:
    """A permitted destination.

    ``host`` is the canonical hostname, or the bare canonical IP text for a
    literal host (an IPv6 literal carries no brackets). ``pin`` is the one
    address to dial.
    """

    host: str
    pin: Pinned
