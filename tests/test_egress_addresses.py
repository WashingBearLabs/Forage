"""Address classes: the explicit tables, embedded IPv4 and the class switches."""

from __future__ import annotations

from dataclasses import astuple
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_address
from itertools import product
from pathlib import Path
from typing import get_args

import pytest

import url_validator
from egress.addresses import METADATA_NAMES, classify, embedded_ipv4, permitted
from egress.config import egress_settings_from_config
from egress.types import AddressClass, AddressClassSwitches

_REPO_ROOT = Path(__file__).resolve().parent.parent

_EXPECTED: dict[AddressClass, tuple[str, ...]] = {
    "public": (
        "8.8.8.8",
        "2606:4700::1111",
        "::ffff:8.8.8.8",
        "2002:0808:0808::1",
        "64:ff9b::808:808",
    ),
    "private": (
        "10.0.0.1",
        "172.16.0.1",
        "192.168.1.1",
        "100.64.0.1",
        "198.18.0.1",
        "fd12:3456::1",
        "fec0::1",
        "::ffff:10.0.0.1",
    ),
    "loopback": (
        "127.0.0.1",
        "127.1.2.3",
        "::1",
        "::ffff:127.0.0.1",
        "::ffff:0:7f00:1",
        "2002:7f00:0001::1",
        "64:ff9b::7f00:1",
        # Teredo, client 127.0.0.1.
        "2001:0:4136:e378:8000:63bf:80ff:fffe",
    ),
    "link_local": ("169.254.1.1", "fe80::1"),
    "metadata": (
        "169.254.169.254",
        "169.254.170.2",
        "169.254.170.23",
        "192.0.0.192",
        "168.63.129.16",
        "fd00:ec2::254",
        "fd20:ce::254",
        "100.100.100.200",
        "::ffff:169.254.169.254",
        "2002:a9fe:a9fe::1",
        "64:ff9b::a9fe:a9fe",
        # Carried metadata outranks the outer reserved class.
        "::169.254.169.254",
        # A zone id does not hide an exact address.
        "fd00:ec2::254%1",
    ),
    "unspecified": ("0.0.0.0", "0.1.2.3", "::", "::ffff:0.0.0.0"),
    "multicast": ("224.0.0.1", "ff02::1"),
    "reserved": (
        "240.0.0.1",
        "255.255.255.255",
        "192.0.0.1",
        "192.0.2.1",
        "198.51.100.1",
        "203.0.113.1",
        "192.88.99.1",
        "2001:db8::1",
        "100::1",
        "3fff::1",
        "2001:2::1",
        "2001:10::1",
        "2001:20::1",
        "::127.0.0.1",
        "::8.8.8.8",
        # In ::/8 but under none of the embedded-only prefixes.
        "64:ff9b:2::1",
        # Local-use NAT64 fails closed whatever the low bits say: its layout
        # is the translator's choice, so the low 32 bits prove nothing.
        "64:ff9b:1::a9fe:a9fe",
        "64:ff9b:1::8.8.8.8",
        "64:ff9b:1:a9fe:a9:fe00::",
    ),
}


@pytest.mark.parametrize(
    ("address", "expected"),
    [(address, cls) for cls, addresses in _EXPECTED.items() for address in addresses],
)
def test_classify(address: str, expected: AddressClass) -> None:
    assert classify(ip_address(address)) == expected


def test_the_table_covers_every_class() -> None:
    assert set(_EXPECTED) == set(get_args(AddressClass))


def test_metadata_names() -> None:
    assert {
        "metadata.google.internal",
        "metadata.goog",
        "metadata",
        "metadata.tencentyun.com",
    } == METADATA_NAMES


@pytest.mark.parametrize(
    "name", [".is_private", ".is_reserved", ".is_global", ".is_loopback"]
)
def test_the_ipaddress_properties_are_never_used(name: str) -> None:
    source = (_REPO_ROOT / "egress" / "addresses.py").read_text(encoding="utf-8")
    assert name not in source


@pytest.mark.parametrize(
    "address",
    [
        "::ffff:192.168.1.1",
        "::ffff:0:c0a8:101",
        "64:ff9b::c0a8:101",
        "2002:c0a8:0101::1",
        "::192.168.1.1",
    ],
)
def test_embedded_ipv4(address: str) -> None:
    assert embedded_ipv4(ip_address(address)) == (IPv4Address("192.168.1.1"),)


@pytest.mark.parametrize(
    "address",
    ["192.168.1.1", "2606:4700::1111", "::", "::1", "64:ff9b:1::c0a8:101"],
)
def test_nothing_embedded(address: str) -> None:
    assert embedded_ipv4(ip_address(address)) == ()


@pytest.mark.parametrize("values", list(product([False, True], repeat=4)))
def test_never_permitted_classes(values: tuple[bool, bool, bool, bool]) -> None:
    switches = AddressClassSwitches(*values)
    assert astuple(switches) == values
    assert permitted("public", switches)
    assert permitted("private", switches) is switches.private
    assert permitted("loopback", switches) is switches.loopback
    assert permitted("link_local", switches) is switches.link_local
    assert permitted("metadata", switches) is switches.metadata
    for cls in ("unspecified", "multicast", "reserved"):
        assert not permitted(cls, switches)


def test_shipped_switches() -> None:
    switches = egress_settings_from_config({}).switches
    assert {cls for cls in get_args(AddressClass) if permitted(cls, switches)} == {
        "public",
        "private",
    }


_API_NETWORKS: list[IPv4Network | IPv6Network] = [
    *url_validator._PRIVATE_NETWORKS_V4,
    *url_validator._PRIVATE_NETWORKS_V6,
]


@pytest.mark.parametrize("network", _API_NETWORKS, ids=str)
def test_no_range_the_api_refuses_is_public(network: IPv4Network | IPv6Network) -> None:
    # For ::ffff:0:0/96 the ends carry 0.0.0.0 and 255.255.255.255.
    ends: tuple[IPv4Address | IPv6Address, ...] = (network[0], network[-1])
    for address in ends:
        assert classify(address) != "public"
