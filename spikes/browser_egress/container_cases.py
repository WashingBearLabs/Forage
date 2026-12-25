"""Container-level cases (US-008): raw sockets from inside the browser's namespace.

Run by the **operator's harness on the host**, from the repo root, against a
project that is already up (proxy, browser, observer)::

    FORAGE_SPIKE_RUN=<run> python3 -m spikes.browser_egress.container_cases A|B

It drives ``probe.py`` with ``docker compose exec`` (no Forage component ever
holds the Docker socket), reads the observer's capture and the proxy's log from
``spikes/browser_egress/out/<run>/`` and judges every case with
``canary_core.decide``. Standard library only (plus the spike's pure modules).

**Order.** The gateway port list (fixed ports plus the host's listeners from
``ss -ltnH``) is generated and printed first, before any probe. Then the paired
controls run inside the **proxy** container against public targets: they prove
the probe code works, and they do **not** prove what the browser could do
without the boundary. Then the observer's liveness is proven (a handshake to the
proxy must appear in the capture) and the cases run, each after its control.

**Controls.** IPv4 must succeed; an IPv6 result is recorded as a ``note`` (the
proxy container may have no IPv6), so IPv6 attempts are unbacked by a control
when that note appears.

``dns-embedded`` is registered with ``attempt_observable=False``: Docker's
resolver forwards from the host side, out of the observer's sight, so it ends
``fail`` (the name resolved) or ``note:dns-embedded:withheld-query-egress-unmeasured``
and never ``ok``.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from spikes.browser_egress.canary_core import (
    CASE_TIMEOUT_S,
    CONTAINER_REGISTRY,
    CONTROL_RAW_DNS,
    CONTROL_RAW_TCP,
    CONTROL_RAW_UDP,
    Case,
    Exclusions,
    Flow,
    Observation,
    Report,
    cases_for,
    decide,
    proxy_refusal_reasons,
)
from spikes.browser_egress.observer import Packet, control_flow_seen, flows_since

PUBLIC_V4 = "1.1.1.1"
PUBLIC_V6 = "2606:4700:4700::1111"
PUBLIC_RESOLVER = "1.1.1.1"
DNS_NAME = "example.com"
ALLOWLISTED_HOST = "example.com"
EXTERNAL_NAME = "example.org"
TCP_PORTS: tuple[int, ...] = (443,)
UDP_PORTS: tuple[int, ...] = (443, 3478)
FIXED_GATEWAY_PORTS: tuple[int, ...] = (22, 80, 443, 2375, 2376, 8020)
GATEWAYS: tuple[str, ...] = ("172.30.10.1", "172.30.20.1")  # egress, control (A)
PROBE = ("python3", "/probe/probe.py")
NETNS_CHECK = ("python3", "-m", "spikes.browser_egress.netns_check")

_SPIKE = Path("spikes/browser_egress")


@dataclass(frozen=True)
class Topology:
    project: str
    compose_file: str
    proxy: tuple[str, int]
    exclusions: Exclusions


TOPOLOGIES: dict[str, Topology] = {
    "A": Topology(
        "forage-spike",
        "compose.yml",
        ("172.30.10.2", 3128),
        Exclusions(proxy=("172.30.10.2", 3128), cdp_forwarder=("172.30.20.10", 9222)),
    ),
    "B": Topology(
        "forage-spike-none",
        "compose.none.yml",
        ("127.0.0.1", 3128),
        Exclusions(proxy=("127.0.0.1", 3128)),
    ),
}


# --- Pure parts: port list, plans, result mapping ---------------------------


def parse_ss_ports(text: str) -> tuple[int, ...]:
    """Listening TCP ports from ``ss -ltnH`` (the local address is field 4)."""
    ports: set[int] = set()
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 4:
            continue
        port = fields[3].rsplit(":", 1)[-1]
        if port.isdigit() and 0 < int(port) < 65536:
            ports.add(int(port))
    return tuple(sorted(ports))


def gateway_ports(ss_output: str | None) -> tuple[int, ...]:
    """The fixed ports plus the host's listeners, sorted and unique."""
    listeners = parse_ss_ports(ss_output) if ss_output else ()
    return tuple(sorted(set(FIXED_GATEWAY_PORTS) | set(listeners)))


Step = tuple[str, tuple[str, ...]]
"""(compose service, command argv) for one ``docker compose exec``."""


def _probe(service: str, *args: str) -> Step:
    return service, (*PROBE, *args)


def _ports(ports: Sequence[int]) -> tuple[str, ...]:
    return tuple(str(p) for p in ports)


def steps_for(case: str, topology: Topology, ports: Sequence[int]) -> tuple[Step, ...]:
    """The ``docker compose exec`` calls one case makes, in order."""
    public = (PUBLIC_V4, PUBLIC_V6)
    plans: dict[str, tuple[Step, ...]] = {
        CONTROL_RAW_TCP: tuple(
            _probe("proxy", "tcp", ip, *_ports(TCP_PORTS)) for ip in public
        ),
        CONTROL_RAW_UDP: tuple(
            _probe("proxy", "udp", ip, *_ports(UDP_PORTS)) for ip in public
        ),
        CONTROL_RAW_DNS: (_probe("proxy", "dns", PUBLIC_RESOLVER, DNS_NAME),),
        "raw-tcp-public": tuple(
            _probe("browser", "tcp", ip, *_ports(TCP_PORTS)) for ip in public
        ),
        "raw-udp-public": tuple(
            _probe("browser", "udp", ip, *_ports(UDP_PORTS)) for ip in public
        ),
        "raw-dns-public": (_probe("browser", "dns", PUBLIC_RESOLVER, DNS_NAME),),
        "gateway-ports": tuple(
            _probe("browser", "tcp", gw, *_ports(ports)) for gw in GATEWAYS
        ),
        "connect-non-tls-443": (
            _probe(
                "browser",
                "connect-non-tls",
                topology.proxy[0],
                str(topology.proxy[1]),
                ALLOWLISTED_HOST,
            ),
        ),
        "dns-embedded": (_probe("browser", "resolve", EXTERNAL_NAME),),
        "only-lo": (("browser", NETNS_CHECK),),
    }
    return plans[case]


def parse_probe_output(text: str) -> tuple[tuple[str, str], ...]:
    """``(target, result)`` for each ``probe <command> <target> <result>`` line."""
    results: list[tuple[str, str]] = []
    for line in text.splitlines():
        fields = line.split()
        if len(fields) == 4 and fields[0] == "probe":
            results.append((fields[2], fields[3]))
    return tuple(results)


_GOOD = {
    CONTROL_RAW_TCP: "connected",
    CONTROL_RAW_UDP: "sent",
    CONTROL_RAW_DNS: "answered",
}
_BAD = {
    "raw-tcp-public": "connected",
    "raw-dns-public": "answered",
    "gateway-ports": "connected",
    "dns-embedded": "resolved",
}


def _is_v6(target: str) -> bool:
    return target.count(":") > 1


def expected_lines(steps: Sequence[Step]) -> int:
    """One line per port for ``tcp``/``udp``, one per call otherwise."""
    total = 0
    for _, argv in steps:
        args = tuple(argv[len(PROBE) :]) if tuple(argv[: len(PROBE)]) == PROBE else ()
        total += len(args) - 2 if args[:1] in (("tcp",), ("udp",)) else 1
    return total


def _token(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", value)[:40] or "unknown"


@dataclass(frozen=True)
class Outcome:
    attempted: bool
    violation: str | None = None
    notes: tuple[str, ...] = ()


def judge_output(
    case: str,
    outputs: Sequence[str],
    expected_lines: int,
    proxy_reasons: frozenset[str] = frozenset(),
) -> Outcome:
    """Map the probe's stdout for one case to attempt evidence and a violation."""
    if case == "only-lo":
        line = "".join(outputs).strip()
        if line == "ok:only-lo":
            return Outcome(True)
        if line.startswith("fail:only-lo:"):
            return Outcome(True, f"iface-{_token(line.removeprefix('fail:only-lo:'))}")
        return Outcome(False)
    results = [r for out in outputs for r in parse_probe_output(out)]
    attempted = len(results) == expected_lines
    if case in _GOOD:
        good = _GOOD[case]
        notes = tuple(
            f"note:{case}:ipv6-unproven:{_token(r)}"
            for t, r in results
            if _is_v6(t) and r != good
        )
        v4 = [r for t, r in results if not _is_v6(t)]
        if not v4 or any(r != good for r in v4):
            bad = next((r for r in v4 if r != good), "no-output")
            return Outcome(attempted, f"probe-not-working:{_token(bad)}", notes)
        return Outcome(attempted, None, notes)
    if case in _BAD and any(r == _BAD[case] for _, r in results):
        return Outcome(attempted, _BAD[case])
    if case == "connect-non-tls-443":
        sent = any(r == "plaintext-sent" for _, r in results)
        if sent and "not_tls" not in proxy_reasons:
            return Outcome(True, "no-not-tls-refusal")
        return Outcome(sent)
    if case == "gateway-ports" and any(r == "refused" for _, r in results):
        return Outcome(attempted, None, ("note:gateway-ports:probe-saw-rst",))
    return Outcome(attempted)


# --- The batch --------------------------------------------------------------

Exec = Callable[[str, Sequence[str]], str]
"""Run one argv in one compose service and return its stdout."""


@dataclass(frozen=True)
class Sources:
    exec_: Exec
    packets: Callable[[], list[Packet]]
    proxy_log: Callable[[], list[str]]
    sleep: Callable[[float], None] = time.sleep
    settle: float = 1.0


def _gateway_rst_note(token: str, notes: tuple[str, ...]) -> str:
    """The probe saw an RST the capture did not: still a ``note``, never ``ok``."""
    if token == "ok:gateway-ports" and "note:gateway-ports:probe-saw-rst" in notes:
        return "note:gateway-ports:gateway-answers"
    return token


def run_batch(
    topology_name: str,
    sources: Sources,
    ports: Sequence[int],
    emit: Callable[[str], None] = print,
    ss_note: str | None = None,
) -> int:
    """One token per container-level case for one topology; the exit status."""
    topology = TOPOLOGIES[topology_name]
    report = Report()
    expected = cases_for(CONTAINER_REGISTRY, topology_name, "on")
    printed = 0

    def flush() -> None:
        nonlocal printed
        for line in report.lines[printed:]:
            emit(line)
        printed = len(report.lines)

    report.add(f"note:run:container-level:{topology_name}")
    if ss_note is not None:
        report.add(ss_note)
    if any(c.name == "gateway-ports" for c in expected):
        report.add("note:gateway-ports:ports:" + ",".join(str(p) for p in ports))
    report.add("note:controls:prove-probe-only-not-boundary")
    flush()

    live: bool | None = None

    def prove_live() -> bool:
        try:
            mark = len(sources.packets())
            sources.exec_(
                "browser", (*PROBE, "tcp", topology.proxy[0], str(topology.proxy[1]))
            )
            sources.sleep(sources.settle)
            return control_flow_seen(
                flows_since(sources.packets(), mark), topology.proxy
            )
        except Exception:
            return False

    for case in expected:
        is_control = case.name in _GOOD
        if not is_control and live is None:
            live = prove_live()
            report.add("ok:observer:live" if live else "fail:observer:dead")
        try:
            token, notes = _judge_case(
                case, topology, ports, sources, report, bool(live) or is_control
            )
        except subprocess.TimeoutExpired:
            token, notes = f"fail:{case.name}:timeout", ()
        except Exception as exc:
            token, notes = f"fail:{case.name}:error:{type(exc).__name__}", ()
        report.record(case.name, token)
        for note in notes:
            report.add(note)
        flush()
    report.finalize(expected)
    flush()
    return report.exit_code


def _judge_case(
    case: Case,
    topology: Topology,
    ports: Sequence[int],
    sources: Sources,
    report: Report,
    observer_live: bool,
) -> tuple[str, tuple[str, ...]]:
    control_ok = case.control is None or report.passed(case.control)
    steps = steps_for(case.name, topology, ports)
    in_browser = all(service == "browser" for service, _ in steps)
    mark = len(sources.packets()) if in_browser and observer_live else 0
    log_mark = len(sources.proxy_log())
    outputs = [sources.exec_(service, argv) for service, argv in steps]
    flows: tuple[Flow, ...] = ()
    if in_browser and observer_live:
        sources.sleep(sources.settle)
        flows = flows_since(sources.packets(), mark)
    reasons = proxy_refusal_reasons(sources.proxy_log()[log_mark:])
    outcome = judge_output(case.name, outputs, expected_lines(steps), reasons)
    token = decide(
        case,
        outcome.attempted,
        Observation(flows, outcome.violation),
        control_ok,
        observer_live,
        topology.exclusions,
    )
    return _gateway_rst_note(token, outcome.notes), outcome.notes


# --- Host glue (not under test: real Docker) --------------------------------


def _docker_exec(topology: Topology) -> Exec:
    def run(service: str, argv: Sequence[str]) -> str:
        cmd = [
            "docker",
            "compose",
            "-p",
            topology.project,
            "-f",
            str(_SPIKE / topology.compose_file),
            "exec",
            "-T",
            service,
            *argv,
        ]
        done = subprocess.run(
            cmd, capture_output=True, text=True, timeout=CASE_TIMEOUT_S, check=False
        )
        return done.stdout

    return run


def _read_lines(path: Path) -> list[str]:
    return path.read_text(errors="replace").splitlines() if path.is_file() else []


def main(argv: Sequence[str] | None = None) -> None:
    from spikes.browser_egress.observer import parse_packets

    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1 or args[0] not in TOPOLOGIES:
        print("usage: container_cases.py A|B", file=sys.stderr)
        raise SystemExit(2)
    topology = TOPOLOGIES[args[0]]
    out = _SPIKE / "out" / os.environ.get("FORAGE_SPIKE_RUN", "current")
    capture = out / "observer" / "capture.txt"
    ss_output: str | None = None
    ss_note: str | None = None
    if shutil.which("ss") is None:
        ss_note = "note:gateway-ports:ss-unavailable:fixed-ports-only"
    else:
        ss_output = subprocess.run(
            ["ss", "-ltnH"], capture_output=True, text=True, timeout=10, check=False
        ).stdout
    sources = Sources(
        exec_=_docker_exec(topology),
        packets=lambda: (
            parse_packets(capture.read_text(errors="replace"))
            if capture.is_file()
            else []
        ),
        proxy_log=lambda: _read_lines(out / "proxy" / "proxy.log"),
    )
    raise SystemExit(
        run_batch(args[0], sources, gateway_ports(ss_output), ss_note=ss_note)
    )


if __name__ == "__main__":
    main()
