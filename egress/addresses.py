"""Which class an address belongs to, decided by explicit network tables.

Pure: no DNS and no sockets. The ``ipaddress`` module's own classification
properties are never consulted, because they disagree with these classes
(``::1`` counts as reserved there, ``fec0::/10`` as global). Every range is
listed here so that a reviewer can see it.

NAT64: only the well-known ``64:ff9b::/96`` prefix is read for an embedded
IPv4 address (RFC 6052's ``/96`` layout, the low 32 bits). The local-use
``64:ff9b:1::/48`` (RFC 8215) may use any RFC 6052 layout, so which bits hold
the IPv4 address cannot be known from the address alone; it is classed as
reserved and never connected to, rather than read by a guessed layout. A
network-specific NAT64 prefix cannot be recognised at all and stays a residual.
"""

from __future__ import annotations

from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_network
from typing import Final, assert_never, get_args

from egress.types import AddressClass, AddressClassSwitches

_PRECEDENCE: Final[tuple[AddressClass, ...]] = get_args(AddressClass)

# Compared by equality with the canonical host.
METADATA_NAMES: Final = frozenset(
    {
        "metadata.google.internal",
        "metadata.goog",
        "metadata",
        "metadata.tencentyun.com",
    }
)

_METADATA_ADDRESSES: Final = (
    IPv4Address("169.254.169.254"),  # AWS, GCE, Azure and others
    IPv4Address("169.254.170.2"),  # AWS ECS
    IPv4Address("169.254.170.23"),  # AWS EKS Pod Identity
    IPv6Address("fd00:ec2::254"),  # AWS
    IPv6Address("fd20:ce::254"),  # GCE
    IPv4Address("100.100.100.200"),  # Alibaba
    IPv4Address("192.0.0.192"),  # Oracle (legacy)
    IPv4Address("168.63.129.16"),  # Azure WireServer, in a public range
)

# Searched in order, so a higher-ranked class comes first. What no network
# matches is public.
_TABLES: Final[
    tuple[tuple[AddressClass, tuple[IPv4Network | IPv6Network, ...]], ...]
] = (
    ("unspecified", (ip_network("0.0.0.0/8"),)),
    ("multicast", (ip_network("224.0.0.0/4"), ip_network("ff00::/8"))),
    (
        "reserved",
        (
            ip_network("240.0.0.0/4"),  # includes 255.255.255.255
            ip_network("192.0.0.0/24"),
            ip_network("192.0.2.0/24"),
            ip_network("198.51.100.0/24"),
            ip_network("203.0.113.0/24"),
            ip_network("192.88.99.0/24"),
            # Includes the deprecated IPv4-compatible ::/96. The embedded-only
            # prefixes inside it never reach this table.
            ip_network("::/8"),
            ip_network("100::/64"),
            ip_network("2001:db8::/32"),
            ip_network("3fff::/20"),
            ip_network("2001:2::/48"),
            ip_network("2001:10::/28"),
            ip_network("2001:20::/28"),
            # Local-use NAT64 (RFC 8215): the embedded IPv4 address's position
            # depends on the translator's layout, so fail closed.
            ip_network("64:ff9b:1::/48"),
        ),
    ),
    ("loopback", (ip_network("127.0.0.0/8"),)),
    ("link_local", (ip_network("169.254.0.0/16"), ip_network("fe80::/10"))),
    (
        "private",
        (
            ip_network("10.0.0.0/8"),
            ip_network("172.16.0.0/12"),
            ip_network("192.168.0.0/16"),
            ip_network("100.64.0.0/10"),
            ip_network("198.18.0.0/15"),
            ip_network("fc00::/7"),
            ip_network("fec0::/10"),  # deprecated site-local
        ),
    ),
)

# Prefixes that only carry an IPv4 address and have no class of their own.
_MAPPED: Final = IPv6Network("::ffff:0:0/96")
_TRANSLATED: Final = IPv6Network("::ffff:0:0:0/96")
_NAT64: Final = IPv6Network("64:ff9b::/96")
_SIX_TO_FOUR: Final = IPv6Network("2002::/16")
_TEREDO: Final = IPv6Network("2001::/32")
_EMBEDDED_ONLY: Final = (
    _MAPPED,
    _TRANSLATED,
    _NAT64,
    _SIX_TO_FOUR,
    _TEREDO,
)

# Carries an IPv4 address and also has a class of its own (reserved).
_COMPATIBLE: Final = IPv6Network("::/96")


def embedded_ipv4(ip: IPv4Address | IPv6Address) -> tuple[IPv4Address, ...]:
    """Return every IPv4 address that *ip* carries; empty for plain IPv4."""
    # ``::`` and ``::1`` lie inside ``::/96`` but are addresses of their own.
    if isinstance(ip, IPv4Address) or int(ip) <= 1:
        return ()
    low_bits = IPv4Address(int(ip) & 0xFFFFFFFF)
    if any(ip in net for net in (_MAPPED, _TRANSLATED, _NAT64, _COMPATIBLE)):
        return (low_bits,)
    if ip.sixtofour is not None:
        return (ip.sixtofour,)
    if ip.teredo is not None:
        # The de-obfuscated client, the address the host can be made to reach.
        return (ip.teredo[1],)
    return ()


def _own_class(ip: IPv4Address | IPv6Address) -> AddressClass:
    """Classify *ip* by the tables alone, ignoring anything it carries."""
    # By number, so that an IPv6 zone id cannot make an equality miss.
    if any(
        ip.version == known.version and int(ip) == int(known)
        for known in _METADATA_ADDRESSES
    ):
        return "metadata"
    for cls, networks in _TABLES:
        if any(ip in net for net in networks):
            return cls
    return "public"


def classify(ip: IPv4Address | IPv6Address) -> AddressClass:
    """Return the highest-ranked class of *ip* and of any IPv4 it carries."""
    if isinstance(ip, IPv6Address):
        if int(ip) == 0:
            return "unspecified"
        if int(ip) == 1:
            return "loopback"
    classes: list[AddressClass] = [_own_class(inner) for inner in embedded_ipv4(ip)]
    if not any(ip in net for net in _EMBEDDED_ONLY):
        classes.append(_own_class(ip))
    return min(classes, key=_PRECEDENCE.index)


def permitted(cls: AddressClass, switches: AddressClassSwitches) -> bool:
    """Say whether an address of class *cls* may be connected to."""
    match cls:
        case "public":
            return True
        case "private":
            return switches.private
        case "loopback":
            return switches.loopback
        case "link_local":
            return switches.link_local
        case "metadata":
            return switches.metadata
        case "unspecified" | "multicast" | "reserved":
            return False
        case _:
            assert_never(cls)
