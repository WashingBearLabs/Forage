"""The ``no-route`` rule, ported from ``spikes/browser_egress/netns_check.py``.

Standard library only. Not "only ``lo``": a ``network_mode: none`` container
lists ``tunl0``, ``gre0``, ``sit0`` and others, all down. The namespace has no
route when every non-``lo`` interface is ``down`` and carries no address, the
IPv4 route table has no rows past its header, and the IPv6 table has no row for
a device other than ``lo``.

Each check returns ``None`` when it holds, else a short observed token.
"""

from __future__ import annotations

import fcntl
import socket
import struct
from collections.abc import Callable
from pathlib import Path

SIOCGIFADDR = 0x8915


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


def _v6_names(if_inet6: Path) -> set[str]:
    try:
        text = if_inet6.read_text()
    except FileNotFoundError:
        return set()  # IPv6 disabled in this namespace
    return {f[5] for f in (line.split() for line in text.splitlines()) if len(f) == 6}


def check_no_route(
    sys_net: Path = Path("/sys/class/net"),
    route: Path = Path("/proc/net/route"),
    ipv6_route: Path = Path("/proc/net/ipv6_route"),
    *,
    if_inet6: Path = Path("/proc/net/if_inet6"),
    ipv4: Callable[[str], str | None] = ipv4_address,
) -> str | None:
    """``None`` when the namespace has no route out, else what was observed."""
    try:
        v6 = _v6_names(if_inet6)
        for entry in sorted(sys_net.iterdir()):
            if not entry.is_dir() or entry.name == "lo":
                continue  # bonding_masters is a control file, not an interface
            try:
                state = (entry / "operstate").read_text().strip()
            except OSError:
                state = "unreadable"
            if state != "down":
                return f"up:{entry.name}"
            if entry.name in v6 or ipv4(entry.name) is not None:
                return f"address:{entry.name}"
        rows = route.read_text().splitlines()[1:]
        if any(row.strip() for row in rows):
            return "route4"
        for row in ipv6_route.read_text().splitlines():
            fields = row.split()
            if fields and fields[-1] != "lo":
                return "route6"
    except OSError:
        return "unreadable"
    return None
