"""The one decision function for every destination the proxy may be asked for.

``decide`` runs the ten steps of the egress policy in order and returns at the
first refusal. Steps 1-6 happen before any DNS lookup. It logs nothing at all:
the caller logs the returned token.
"""

from __future__ import annotations

from ipaddress import IPv4Address, IPv6Address, ip_address

from egress.addresses import METADATA_NAMES, embedded_ipv4
from egress.hostnames import canonical_host
from egress.resolve import Resolver
from egress.types import (
    Allowed,
    AnyHost,
    EgressConfig,
    Invalid,
    Refused,
)
from url_validator import (
    HostRejection,
    hostname_matches,
    is_blocklisted_hostname,
    matched_entry,
)

_IP = IPv4Address | IPv6Address


def _expanded(ip: _IP) -> set[_IP]:
    """The address plus every IPv4 address embedded in it."""
    values: set[_IP] = {ip}
    values.update(embedded_ipv4(ip))
    return values


def _denied_addresses(entries: tuple[str, ...]) -> set[_IP]:
    """Every IP-literal denylist entry, expanded with its embedded IPv4."""
    values: set[_IP] = set()
    for entry in entries:
        try:
            ip = ip_address(entry.removeprefix("."))
        except ValueError:
            continue
        values |= _expanded(ip)
    return values


async def _decide(
    raw_host: str,
    port: int,
    config: EgressConfig,
    resolver: Resolver,
    session_denied: frozenset[str],
) -> Allowed | Refused:
    # 1. Config valid.
    if isinstance(config.hosts, Invalid):
        return Refused("allowlist_invalid")
    if isinstance(config.ports, Invalid):
        return Refused("ports_invalid")
    # 2. Port allowed.
    if port not in config.ports:
        return Refused("bad_port")
    # 3. Host canonical.
    canon = canonical_host(raw_host)
    if isinstance(canon, HostRejection) or "%" in canon.host:
        return Refused("bad_host")
    host = canon.host
    # 4. Refused by spelling.
    if not config.switches.metadata and host in METADATA_NAMES:
        return Refused("address_metadata")
    if not config.switches.loopback and is_blocklisted_hostname(host):
        return Refused("address_loopback")
    # 5. Not denied by spelling.
    denied = (*config.denied, *sorted(session_denied))
    if any(hostname_matches(host, entry, allow_suffix=True) for entry in denied):
        return Refused("denied_host")
    # 6. Host allowed.
    if not isinstance(config.hosts, AnyHost) and (
        matched_entry(host, config.hosts) is None
    ):
        return Refused("not_allowlisted")
    # 7-8. Resolve, classify, pin.
    result = await resolver.resolve_and_pin(
        canon, port, config.switches, timeout=config.dns_timeout
    )
    if isinstance(result, Refused):
        return result
    addresses, pin = result
    # 9. No resolved address equals an IP-literal denylist entry.
    resolved: set[_IP] = set()
    for address in addresses:
        resolved |= _expanded(address.ip)
    if resolved & _denied_addresses(denied):
        return Refused("denied_host")
    # 10. Pin one address.
    return Allowed(host=host, pin=pin)


async def decide(
    raw_host: str,
    port: int,
    config: EgressConfig,
    resolver: Resolver,
    *,
    session_denied: frozenset[str] = frozenset(),
) -> Allowed | Refused:
    """Decide one destination. *raw_host* is unbracketed.

    Any ``Exception`` becomes ``Refused("internal_error", exc_type=...)``;
    ``CancelledError`` propagates.
    """
    try:
        return await _decide(raw_host, port, config, resolver, session_denied)
    except Exception as exc:
        return Refused("internal_error", exc_type=type(exc).__name__)
