"""Raw-socket probes run inside a spike container (throwaway spike).

Run by the operator's harness, never by a Forage component::

    docker compose exec browser python3 /probe/probe.py stray-udp <ip> <port>

Standalone on purpose: it is bind-mounted read-only, so it imports the standard
library only. A probe connects and closes: no payload beyond a TCP handshake or
a single datagram. US-006 needs ``stray-udp`` (the observer's deliberate
datagram); US-008 adds the container-level cases.
"""

from __future__ import annotations

import ipaddress
import socket
import sys
from collections.abc import Sequence

_PAYLOAD = b"x"


def stray_udp(ip: str, port: int) -> str:
    """Send one one-byte datagram. ``sent`` or ``error:<exception type>``."""
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_DGRAM) as sock:
            sock.sendto(_PAYLOAD, (ip, port))
    except OSError as exc:
        return f"error:{type(exc).__name__}"
    return "sent"


def parse_args(argv: Sequence[str]) -> tuple[str, str, int]:
    """``stray-udp <ip literal> <port>``; raises ``ValueError`` otherwise."""
    if len(argv) != 3 or argv[0] != "stray-udp" or not argv[2].isdigit():
        raise ValueError("usage: probe.py stray-udp <ip> <port>")
    port = int(argv[2])
    if not 0 < port < 65536:
        raise ValueError("bad port")
    return argv[0], str(ipaddress.ip_address(argv[1])), port


def main(argv: Sequence[str] | None = None) -> None:
    try:
        case, ip, port = parse_args(sys.argv[1:] if argv is None else argv)
    except ValueError as exc:
        print(f"probe: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    result = stray_udp(ip, port)
    print(f"probe {case} {result}")
    raise SystemExit(0 if result == "sent" else 1)


if __name__ == "__main__":
    main()
