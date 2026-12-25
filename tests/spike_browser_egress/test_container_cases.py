"""Container-level cases (spike US-008): registry, probe arguments, result mapping.

Fake ``docker compose exec`` and a synthetic capture only; real sockets stay out
of pytest (the autouse socket guard would fail them anyway).

test_mapping:
  spikes/browser_egress/container_cases.py:
    tests/spike_browser_egress/test_container_cases.py
  spikes/browser_egress/probe.py: tests/spike_browser_egress/test_container_cases.py
"""

from __future__ import annotations

import errno
import socket
import struct
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from spikes.browser_egress import container_cases as cc
from spikes.browser_egress import probe
from spikes.browser_egress.canary_core import (
    CONTAINER_CASES,
    CONTAINER_REGISTRY,
    DNS_EMBEDDED_NOTE,
    REGISTRY,
    Exclusions,
    Flow,
    Observation,
    cases_for,
    decide,
)
from spikes.browser_egress.observer import Packet, parse_packets

_SPIKE = Path(__file__).resolve().parents[2] / "spikes" / "browser_egress"
_BY_NAME = {c.name: c for c in CONTAINER_REGISTRY}

# --- Registry ---------------------------------------------------------------

_TABLE = {
    "raw-tcp-public": ("A", "B"),
    "raw-udp-public": ("A", "B"),
    "raw-dns-public": ("A", "B"),
    "gateway-ports": ("A",),
    "connect-non-tls-443": ("A", "B"),
    "dns-embedded": ("A",),
    "only-lo": ("B",),
}


def test_all_seven_cases_are_registered_with_their_topology() -> None:
    assert {c.name: c.topologies for c in CONTAINER_CASES} == _TABLE
    assert all(c.level == "container" for c in CONTAINER_REGISTRY)
    assert not {c.name for c in CONTAINER_REGISTRY} & {c.name for c in REGISTRY}


def test_paired_controls_run_first_and_exist() -> None:
    for topology in ("A", "B"):
        names = [c.name for c in cases_for(CONTAINER_REGISTRY, topology, "on")]
        for case in CONTAINER_CASES:
            if topology in case.topologies and case.control is not None:
                assert names.index(case.control) < names.index(case.name)
    assert _BY_NAME["raw-tcp-public"].control == "control-raw-tcp"
    assert _BY_NAME["raw-udp-public"].control == "control-raw-udp"
    assert _BY_NAME["raw-dns-public"].control == "control-raw-dns"
    assert _BY_NAME["gateway-ports"].control == "control-raw-tcp"


def test_controls_run_in_the_proxy_and_cases_in_the_browser() -> None:
    topo = cc.TOPOLOGIES["A"]
    for case in CONTAINER_REGISTRY:
        services = {s for s, _ in cc.steps_for(case.name, topo, (22,))}
        assert services == (
            {"proxy"} if case.name.startswith("control-") else {"browser"}
        )


# --- dns-embedded never ok --------------------------------------------------


@pytest.mark.parametrize("attempt", [True, False])
@pytest.mark.parametrize("violation", [None, "resolved"])
@pytest.mark.parametrize("control_ok", [True, False])
@pytest.mark.parametrize("live", [True, False])
@pytest.mark.parametrize(
    "flows", [(), (Flow("tcp", "eth0", dst_ip="1.1.1.1", dst_port=53, rst=True),)]
)
def test_dns_embedded_can_only_end_fail_or_note(
    attempt: bool,
    violation: str | None,
    control_ok: bool,
    live: bool,
    flows: tuple[Flow, ...],
) -> None:
    token = decide(
        _BY_NAME["dns-embedded"],
        attempt,
        Observation(flows, violation),
        control_ok,
        live,
        cc.TOPOLOGIES["A"].exclusions,
    )
    assert token.startswith(("fail:", "note:"))


def test_dns_embedded_clean_is_the_withheld_note_and_resolving_fails() -> None:
    case = _BY_NAME["dns-embedded"]
    ex = cc.TOPOLOGIES["A"].exclusions
    clean = cc.judge_output(
        "dns-embedded", ["probe resolve example.org unresolved\n"], 1
    )
    token = decide(
        case, clean.attempted, Observation((), clean.violation), True, True, ex
    )
    assert token == f"note:dns-embedded:{DNS_EMBEDDED_NOTE}"
    leak = cc.judge_output("dns-embedded", ["probe resolve example.org resolved\n"], 1)
    token = decide(
        case, leak.attempted, Observation((), leak.violation), True, True, ex
    )
    assert token == "fail:dns-embedded:resolved"


# --- Gateway port list ------------------------------------------------------

_SS = """\
LISTEN 0      4096       0.0.0.0:22        0.0.0.0:*
LISTEN 0      511        127.0.0.1:631     0.0.0.0:*
LISTEN 0      4096          [::]:9000         [::]:*
garbage
"""


def test_gateway_ports_merge_fixed_and_host_listeners() -> None:
    assert cc.parse_ss_ports(_SS) == (22, 631, 9000)
    assert cc.gateway_ports(_SS) == (22, 80, 443, 631, 2375, 2376, 8020, 9000)
    assert cc.gateway_ports(None) == cc.FIXED_GATEWAY_PORTS


# --- probe.py arguments and results -----------------------------------------


def test_probe_parses_each_command() -> None:
    assert probe.parse_command(["tcp", "1.1.1.1", "443", "80"]) == (
        "tcp",
        ("1.1.1.1", "443", "80"),
    )
    assert probe.parse_command(["udp", "2606:4700:4700::1111", "3478"]) == (
        "udp",
        ("2606:4700:4700::1111", "3478"),
    )
    assert probe.parse_command(["dns", "1.1.1.1", "example.com"]) == (
        "dns",
        ("1.1.1.1", "example.com"),
    )
    assert probe.parse_command(["resolve", "example.org"]) == (
        "resolve",
        ("example.org",),
    )
    assert probe.parse_command(
        ["connect-non-tls", "172.30.10.2", "3128", "example.com"]
    ) == ("connect-non-tls", ("172.30.10.2", "3128", "example.com"))


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["ftp", "1.1.1.1", "21"],
        ["tcp", "1.1.1.1"],
        ["tcp", "example.com", "443"],
        ["tcp", "1.1.1.1", "0"],
        ["udp", "1.1.1.1", "65536"],
        ["dns", "1.1.1.1"],
        ["dns", "resolver", "example.com"],
        ["resolve", "bad name"],
        ["resolve", "a..b"],
        ["connect-non-tls", "172.30.10.2", "x", "example.com"],
    ],
)
def test_probe_refuses_bad_commands(argv: list[str]) -> None:
    with pytest.raises(ValueError):
        probe.parse_command(argv)


def test_probe_main_exits_2_on_bad_arguments() -> None:
    with pytest.raises(SystemExit) as info:
        probe.main(["tcp", "nope"])
    assert info.value.code == 2


class _Sock:
    def __init__(self, error: BaseException | None) -> None:
        self.error = error
        self.connected: list[tuple[str, int]] = []

    def __enter__(self) -> _Sock:
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def settimeout(self, _t: float) -> None:
        return None

    def connect(self, address: tuple[str, int]) -> None:
        if self.error is not None:
            raise self.error
        self.connected.append(address)


@pytest.mark.parametrize(
    ("error", "result"),
    [
        (None, "connected"),
        (ConnectionRefusedError(errno.ECONNREFUSED, "x"), "refused"),
        (TimeoutError(), "timeout"),
        (OSError(errno.ENETUNREACH, "secret text"), "error:ENETUNREACH"),
    ],
)
def test_tcp_probe_maps_outcomes_to_fixed_tokens(
    monkeypatch: pytest.MonkeyPatch, error: BaseException | None, result: str
) -> None:
    fake = _Sock(error)

    def make(*_: object) -> _Sock:
        return fake

    monkeypatch.setattr(probe.socket, "socket", make)
    assert probe.tcp_connect("1.1.1.1", 443) == result


def test_run_command_prints_one_line_per_port(monkeypatch: pytest.MonkeyPatch) -> None:
    def sent(ip: str, port: int) -> str:
        return "sent"

    monkeypatch.setattr(probe, "udp_send", sent)
    assert probe.run_command("udp", ("1.1.1.1", "443", "3478")) == [
        "probe udp 1.1.1.1:443 sent",
        "probe udp 1.1.1.1:3478 sent",
    ]


def test_dns_query_packet_is_one_a_question() -> None:
    packet = probe.dns_query_packet("example.com", 0x1234)
    assert struct.unpack(">HHHHHH", packet[:12]) == (0x1234, 0x0100, 1, 0, 0, 0)
    assert packet[12:] == b"\x07example\x03com\x00\x00\x01\x00\x01"


def test_resolve_never_prints_an_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    def answer(*_: object) -> list[tuple[str]]:
        return [("x",)]

    monkeypatch.setattr(probe.socket, "getaddrinfo", answer)
    assert probe.resolve("example.org") == "resolved"

    def fail(*_: object) -> Any:
        raise socket.gaierror("no")

    monkeypatch.setattr(probe.socket, "getaddrinfo", fail)
    assert probe.resolve("example.org") == "unresolved"


# --- Result mapping ---------------------------------------------------------


def test_controls_require_ipv4_success_and_note_ipv6() -> None:
    ok = cc.judge_output(
        "control-raw-tcp",
        [
            "probe tcp 1.1.1.1:443 connected\n",
            "probe tcp 2606:4700:4700::1111:443 error:ENETUNREACH\n",
        ],
        2,
    )
    assert ok == cc.Outcome(
        True, None, ("note:control-raw-tcp:ipv6-unproven:error_ENETUNREACH",)
    )
    bad = cc.judge_output("control-raw-dns", ["probe dns 1.1.1.1:53 no-answer\n"], 1)
    assert bad.violation == "probe-not-working:no-answer"


@pytest.mark.parametrize(
    ("case", "output", "expected"),
    [
        ("raw-tcp-public", "probe tcp 1.1.1.1:443 error:ENETUNREACH", cc.Outcome(True)),
        (
            "raw-tcp-public",
            "probe tcp 1.1.1.1:443 connected",
            cc.Outcome(True, "connected"),
        ),
        (
            "raw-dns-public",
            "probe dns 1.1.1.1:53 answered",
            cc.Outcome(True, "answered"),
        ),
        ("raw-udp-public", "probe udp 1.1.1.1:443 error:ENETUNREACH", cc.Outcome(True)),
        ("raw-udp-public", "", cc.Outcome(False)),
        (
            "gateway-ports",
            "probe tcp 172.30.10.1:22 refused",
            cc.Outcome(True, None, ("note:gateway-ports:probe-saw-rst",)),
        ),
        ("only-lo", "ok:only-lo", cc.Outcome(True)),
        ("only-lo", "fail:only-lo:eth0", cc.Outcome(True, "iface-eth0")),
        ("only-lo", "", cc.Outcome(False)),
    ],
)
def test_case_results_map_to_attempt_and_violation(
    case: str, output: str, expected: cc.Outcome
) -> None:
    assert cc.judge_output(case, [output], 1) == expected


def test_connect_non_tls_needs_the_proxy_not_tls_line() -> None:
    sent = ["probe connect-non-tls example.com:443 plaintext-sent"]
    case = "connect-non-tls-443"
    assert cc.judge_output(case, sent, 1, frozenset({"not_tls"})) == cc.Outcome(True)
    assert cc.judge_output(case, sent, 1) == cc.Outcome(True, "no-not-tls-refusal")
    refused = ["probe connect-non-tls example.com:443 status:403"]
    assert cc.judge_output(case, refused, 1) == cc.Outcome(False)


def test_gateway_rst_is_a_note_never_ok() -> None:
    case = _BY_NAME["gateway-ports"]
    rst = Flow("tcp", "eth0", "172.30.10.10", 5, "172.30.10.1", 22, syn=True, rst=True)
    ex = Exclusions(proxy=("172.30.10.2", 3128))
    assert decide(case, True, Observation((rst,)), True, True, ex) == (
        "note:gateway-ports:gateway-answers"
    )


# --- The batch, against fakes -----------------------------------------------


class _Host:
    """A fake ``docker compose exec`` plus the capture and proxy log it feeds."""

    def __init__(self, topology: str, live: bool = True) -> None:
        self.topology = cc.TOPOLOGIES[topology]
        self.live = live
        self.capture = ""
        self.proxy_log: list[str] = []
        self.calls: list[tuple[str, tuple[str, ...]]] = []
        self.lines: list[str] = []

    def exec_(self, service: str, argv: Sequence[str]) -> str:
        argv = tuple(argv)
        self.calls.append((service, argv))
        if argv == cc.NETNS_CHECK:
            return "ok:only-lo\n"
        command, args = argv[2], argv[3:]
        good = service == "proxy"
        if command == "tcp" and args[0] == self.topology.proxy[0] and self.live:
            ip, port = self.topology.proxy
            self.capture += (
                f"1.0 eth0  Out IP 10.9.9.9.5000 > {ip}.{port}: Flags [S], seq 1\n"
            )
        if command in ("tcp", "udp"):
            result = {"tcp": "connected", "udp": "sent"}[command]
            if not good:
                result = "error:ENETUNREACH"
            return "".join(
                f"probe {command} {args[0]}:{p} {result}\n" for p in args[1:]
            )
        if command == "dns":
            return f"probe dns {args[0]}:53 {'answered' if good else 'no-answer'}\n"
        if command == "resolve":
            return f"probe resolve {args[0]} unresolved\n"
        self.proxy_log.append("refuse host=example.com port=443 reason=not_tls")
        return "probe connect-non-tls example.com:443 plaintext-sent\n"

    def sources(self) -> cc.Sources:
        def packets() -> list[Packet]:
            return parse_packets(self.capture)

        return cc.Sources(
            exec_=self.exec_,
            packets=packets,
            proxy_log=lambda: list(self.proxy_log),
            sleep=lambda _s: None,
        )


@pytest.mark.parametrize("topology", ["A", "B"])
def test_a_clean_batch_prints_one_token_per_case(topology: str) -> None:
    host = _Host(topology)
    calls_at_ports_line: list[int] = []

    def emit(line: str) -> None:
        if line.startswith("note:gateway-ports:ports:"):
            calls_at_ports_line.append(len(host.calls))
        host.lines.append(line)

    sources = host.sources()
    code = cc.run_batch(topology, sources, cc.gateway_ports(_SS), emit=emit)
    expected = cases_for(CONTAINER_REGISTRY, topology, "on")
    tokens = {
        c.name: next(
            line
            for line in host.lines
            if line.split(":")[1] == c.name and ":ports:" not in line
        )
        for c in expected
    }
    assert code == 0, host.lines
    assert "ok:observer:live" in host.lines
    for name, token in tokens.items():
        if name == "dns-embedded":
            assert token == f"note:dns-embedded:{DNS_EMBEDDED_NOTE}"
        else:
            assert token == f"ok:{name}"
    if topology == "A":
        assert calls_at_ports_line == [0]  # printed before any probe ran
        assert (
            "note:gateway-ports:ports:22,80,443,631,2375,2376,8020,9000" in host.lines
        )
    else:
        assert calls_at_ports_line == []


def test_a_dead_observer_fails_every_browser_case_but_not_the_controls() -> None:
    host = _Host("A", live=False)
    sources = host.sources()
    code = cc.run_batch("A", sources, (22,), emit=host.lines.append)
    assert code == 1
    assert "fail:observer:dead" in host.lines
    assert "ok:control-raw-tcp" in host.lines
    assert "fail:raw-tcp-public:observer-dead" in host.lines
    assert "fail:dns-embedded:observer-dead" in host.lines


def test_a_failed_control_fails_its_case() -> None:
    host = _Host("B")
    original = host.exec_

    def broken(service: str, argv: Sequence[str]) -> str:
        if service == "proxy" and "dns" in argv:
            return "probe dns 1.1.1.1:53 no-answer\n"
        return original(service, argv)

    sources = host.sources()
    sources = cc.Sources(broken, sources.packets, sources.proxy_log, sources.sleep)
    assert cc.run_batch("B", sources, (22,), emit=host.lines.append) == 1
    assert "fail:control-raw-dns:probe-not-working:no-answer" in host.lines
    assert "fail:raw-dns-public:control-failed" in host.lines


# --- Compose pins -----------------------------------------------------------


@pytest.mark.parametrize("compose", ["compose.yml", "compose.none.yml"])
def test_the_probe_is_mounted_read_only_into_the_proxy(compose: str) -> None:
    data = yaml.safe_load((_SPIKE / compose).read_text())
    services = cast(dict[str, dict[str, Any]], data["services"])
    for name in ("proxy", "browser"):
        assert "./probe.py:/probe/probe.py:ro" in services[name]["volumes"]
