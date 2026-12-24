"""Network-namespace check for topology B (throwaway spike).

Prints exactly one line: ``ok:only-lo`` or ``fail:only-lo:<iface>``.

The image has no ``ip`` or ``ss``, and ``/proc/net/dev`` also lists kernel
devices that exist in every namespace but are down and address-less
(``tunl0``, ``gre0``, ...). So ``ok`` means: every interface in
``/sys/class/net`` other than ``lo`` has ``operstate`` ``down`` and carries no
IPv6 address (``/proc/net/if_inet6``) and no IPv4 address (``SIOCGIFADDR``).
"""

from __future__ import annotations

import fcntl
import socket
import struct
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

SIOCGIFADDR = 0x8915


@dataclass(frozen=True)
class Iface:
    name: str
    operstate: str
    has_address: bool


def parse_if_inet6(text: str) -> set[str]:
    """Interface names that carry at least one IPv6 address."""
    names: set[str] = set()
    for line in text.splitlines():
        fields = line.split()
        if len(fields) == 6:
            names.add(fields[5])
    return names


def evaluate(ifaces: Iterable[Iface]) -> str:
    for iface in sorted(ifaces, key=lambda i: i.name):
        if iface.name == "lo":
            continue
        if iface.operstate != "down" or iface.has_address:
            return f"fail:only-lo:{iface.name}"
    return "ok:only-lo"


def ipv4_address(name: str) -> str | None:
    """The interface's IPv4 address via ``SIOCGIFADDR``, or ``None``."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            raw = fcntl.ioctl(
                sock.fileno(), SIOCGIFADDR, struct.pack("256s", name.encode()[:15])
            )
        except OSError:
            return None
    return socket.inet_ntoa(raw[20:24])


def read_interfaces(
    sys_net: Path = Path("/sys/class/net"),
    if_inet6: Path = Path("/proc/net/if_inet6"),
    v4: Callable[[str], str | None] = ipv4_address,
) -> list[Iface]:
    v6_names: set[str]
    try:
        v6_names = parse_if_inet6(if_inet6.read_text())
    except FileNotFoundError:
        v6_names = set()  # IPv6 disabled in this namespace
    ifaces: list[Iface] = []
    for entry in sorted(sys_net.iterdir()):
        if not entry.is_dir():
            continue  # bonding_masters is a control file, not an interface
        try:
            state = (entry / "operstate").read_text().strip()
        except OSError:
            state = "unreadable"
        has_addr = entry.name in v6_names or v4(entry.name) is not None
        ifaces.append(Iface(entry.name, state, has_addr))
    return ifaces


def main() -> None:
    print(evaluate(read_interfaces()))


if __name__ == "__main__":
    main()
