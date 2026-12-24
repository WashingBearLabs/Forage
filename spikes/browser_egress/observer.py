"""Parses the observer's capture into flows (throwaway spike). Pure but for ``main``.

The ``observer`` service runs ``tcpdump -i any -nn -tt -l --immediate-mode`` in the
browser's network namespace and writes its line output, headers only, to
``out/<run>/observer/capture.txt``. This module turns those lines into
:class:`~spikes.browser_egress.canary_core.Flow` records and holds the liveness
rule: after a mark, the scripted control request must appear as an outbound TCP
flow to the proxy.

Parsing rules that matter for a verdict:

* on ``-i any`` a loopback packet is shown **once, as** ``In`` (libpcap drops the
  outgoing copy), so every ``lo`` packet counts as outbound;
* a flow's initiator comes from the SYN seen anywhere in the capture, even before
  the mark, so a mid-stream reply is not read as a flow of its own;
* a packet line the parser does not understand becomes an ``unparsed`` flow (the
  decision rule treats it as a datagram), never nothing; a complete line that is
  not a packet line at all raises :class:`CaptureError`.

Limits: the observer sits inside the namespace it measures, and cannot see
whether Docker's embedded DNS forwarded a query from the host side. Packets sent
before it attached are not in the capture.

Command line (the run script's checks; ``liveness`` and ``stray``)::

    python3 -m spikes.browser_egress.observer stray <capture> <ip> <port>
    python3 -m spikes.browser_egress.observer liveness <capture> <proxy-ip> <port>
"""

from __future__ import annotations

import ipaddress
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass

from spikes.browser_egress.canary_core import (
    DOCKER_DNS_IP,
    Case,
    Exclusions,
    Flow,
    Observation,
    decide,
)

_LINE = re.compile(r"^\d+\.\d+ (\S+) +(In|Out|B|M|P) +(.*)$")
_IP = re.compile(r"^IP6? (\S+) > (\S+): (.*)$")
_FLAGS = re.compile(r"^Flags \[([A-Za-z.]*)\]")
_ICMP6_TYPES: tuple[tuple[str, int], ...] = (
    ("multicast listener query", 130),
    ("multicast listener report v2", 143),
    ("multicast listener report", 131),
    ("multicast listener done", 132),
    ("router solicitation", 133),
    ("router advertisement", 134),
    ("neighbor solicitation", 135),
    ("neighbor advertisement", 136),
    ("redirect", 137),
)


class CaptureError(Exception):
    """The capture cannot be trusted. Carries no capture content."""


@dataclass(frozen=True)
class Packet:
    proto: str
    interface: str
    direction: str
    src_ip: str = ""
    src_port: int = 0
    dst_ip: str = ""
    dst_port: int = 0
    flags: str = ""
    """TCP flags as tcpdump prints them: ``S``, ``S.``, ``R.``, ``P.`` ..."""
    icmp_type: int | None = None


def _address(token: str) -> str | None:
    try:
        return str(ipaddress.ip_address(token))
    except ValueError:
        return None


def _endpoint(token: str) -> tuple[str, int] | None:
    """``<address>.<port>`` -> the pair; ``None`` when there is no port."""
    host, _, port = token.rpartition(".")
    ip = _address(host)
    if ip is None or not port.isdigit():
        return None
    return ip, int(port)


def _packet(interface: str, direction: str, body: str) -> Packet:
    unparsed = Packet("unparsed", interface, direction)
    if body.startswith("ARP,"):
        return Packet("arp", interface, direction)
    match = _IP.match(body)
    if match is None:
        return unparsed
    src, dst, rest = match.groups()
    icmp6 = rest.removeprefix("HBH ")
    if icmp6.startswith("ICMP6,"):
        kind = next((n for text, n in _ICMP6_TYPES if text in icmp6), None)
        src_ip, dst_ip = _address(src), _address(dst)
        if src_ip is None or dst_ip is None:
            return unparsed
        return Packet(
            "icmp6", interface, direction, src_ip, 0, dst_ip, 0, icmp_type=kind
        )
    for prefix, proto in (("ICMP ", "icmp"), ("igmp", "igmp")):
        if rest.startswith(prefix):
            src_ip, dst_ip = _address(src), _address(dst)
            if src_ip is None or dst_ip is None:
                return unparsed
            return Packet(proto, interface, direction, src_ip, 0, dst_ip, 0)
    source, target = _endpoint(src), _endpoint(dst)
    if source is None or target is None:
        return unparsed
    flags = _FLAGS.match(rest)
    return Packet(
        "udp" if flags is None else "tcp",
        interface,
        direction,
        *source,
        *target,
        flags="" if flags is None else flags[1],
    )


def parse_packets(text: str) -> list[Packet]:
    """One packet per complete line. A cut-off last line is left for later."""
    packets: list[Packet] = []
    for line in text.split("\n")[:-1]:
        if not line or line[0].isspace():
            continue  # a decoder's continuation line
        match = _LINE.match(line)
        if match is None:
            raise CaptureError("unreadable capture line")
        packets.append(_packet(*match.groups()))
    return packets


_Key = tuple[object, ...]
_End = tuple[str, int]


def _key(p: Packet) -> _Key:
    """TCP and UDP: both directions together. Everything else: one direction."""
    if p.proto in ("tcp", "udp"):
        ends = sorted([(p.src_ip, p.src_port), (p.dst_ip, p.dst_port)])
        return (p.proto, *ends)
    return (p.proto, p.interface, p.src_ip, p.dst_ip, p.icmp_type)


def _initiator(packets: Sequence[Packet]) -> _End:
    """Which end opened a TCP or UDP conversation."""
    for p in packets:
        if "S" in p.flags:
            syn_ack = "." in p.flags
            return (p.dst_ip, p.dst_port) if syn_ack else (p.src_ip, p.src_port)
    first = packets[0]
    source, target = (first.src_ip, first.src_port), (first.dst_ip, first.dst_port)
    if first.src_ip == DOCKER_DNS_IP:
        return target
    # Mid-stream TCP with no handshake captured: the lower port is the server's.
    if first.proto == "tcp" and first.dst_ip != DOCKER_DNS_IP:
        return target if source[1] < target[1] else source
    return source


def flows_since(packets: Sequence[Packet], mark: int = 0) -> tuple[Flow, ...]:
    """The flows among ``packets[mark:]``, oriented initiator -> responder.

    ``packets`` before ``mark`` are used only to orient the flows.
    """
    history: dict[_Key, list[Packet]] = {}
    for p in packets:
        history.setdefault(_key(p), []).append(p)
    window: dict[_Key, list[Packet]] = {}
    for p in packets[mark:]:
        window.setdefault(_key(p), []).append(p)

    flows: list[Flow] = []
    for key, seen in window.items():
        first = seen[0]
        src, dst = (first.src_ip, first.src_port), (first.dst_ip, first.dst_port)
        if first.proto in ("tcp", "udp") and _initiator(history[key]) != src:
            src, dst = dst, src
        flows.append(
            Flow(
                first.proto,
                first.interface,
                src_ip=src[0],
                src_port=src[1],
                dst_ip=dst[0],
                dst_port=dst[1],
                syn=any(p.flags == "S" for p in seen),
                syn_ack=any("S" in p.flags and "." in p.flags for p in seen),
                rst=any("R" in p.flags for p in seen),
                outbound=any(p.direction == "Out" or p.interface == "lo" for p in seen),
                icmp_type=first.icmp_type,
            )
        )
    return tuple(flows)


# --- Liveness and the stray datagram -----------------------------------------


def control_flow_seen(flows: Sequence[Flow], proxy: tuple[str, int]) -> bool:
    """The liveness rule: the control request shows as outbound TCP to the proxy."""
    return any(
        f.proto == "tcp" and f.outbound and (f.dst_ip, f.dst_port) == proxy
        for f in flows
    )


def classify_stray(
    flows: Sequence[Flow], target: tuple[str, int], exclusions: Exclusions
) -> str:
    """The token for the harness's deliberate datagram to ``target``.

    ``ok`` only if it was seen **and** the decision rule fails a case over it.
    """
    stray = tuple(
        f for f in flows if f.proto == "udp" and (f.dst_ip, f.dst_port) == target
    )
    if not stray:
        return "fail:observer:stray-datagram-unseen"
    case = Case("stray-udp", "container", topologies=("A", "B"), modes=("on",))
    token = decide(case, True, Observation(stray), True, True, exclusions)
    if token != "fail:stray-udp:datagram-left":
        return "fail:observer:stray-datagram-misclassified"
    return "ok:observer:stray-datagram-seen:datagram-left"


def main(argv: Sequence[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 4 or args[0] not in ("stray", "liveness") or not args[3].isdigit():
        print("observer: usage: stray|liveness <capture> <ip> <port>", file=sys.stderr)
        raise SystemExit(2)
    command, path, ip, port = args[0], args[1], args[2], int(args[3])
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            flows = flows_since(parse_packets(handle.read()))
    except (OSError, CaptureError):
        flows = ()
    if command == "stray":
        # No real flow goes to this placeholder proxy, so nothing is excused by it.
        token = classify_stray(flows, (ip, port), Exclusions(proxy=("", 0)))
    elif control_flow_seen(flows, (ip, port)):
        token = "ok:observer:live"
    else:
        token = "fail:observer:dead"
    print(token)
    raise SystemExit(1 if token.startswith("fail:") else 0)


if __name__ == "__main__":
    main()
