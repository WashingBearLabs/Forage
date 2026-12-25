"""The observer: capture parsing, the liveness rule, probe and compose pins (US-006).

Synthetic capture lines only; no tcpdump, no Docker and no socket.

test_mapping:
  spikes/browser_egress/observer.py: tests/spike_browser_egress/test_observer.py
  spikes/browser_egress/probe.py: tests/spike_browser_egress/test_observer.py
  spikes/browser_egress/observer.Dockerfile:
    tests/spike_browser_egress/test_observer.py
  spikes/browser_egress/run_observer_checks.sh:
    tests/spike_browser_egress/test_observer.py
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from spikes.browser_egress import canary, observer, probe
from spikes.browser_egress.canary_core import (
    Case,
    Exclusions,
    Flow,
    Observation,
    decide,
)

_SPIKE = Path(__file__).resolve().parents[2] / "spikes" / "browser_egress"
_CAPTURE = (Path(__file__).parent / "fixtures" / "capture.synthetic.txt").read_text()
_PROXY = ("172.30.10.2", 3128)
_EXCLUSIONS = Exclusions(proxy=_PROXY, cdp_forwarder=("172.30.20.10", 9222))
_CASE = Case("c", "page", topologies=("A",), modes=("on",))


def _flows(text: str = _CAPTURE, mark: int = 0) -> tuple[Flow, ...]:
    return observer.flows_since(observer.parse_packets(text), mark)


def _to(flows: tuple[Flow, ...], ip: str, port: int, proto: str = "tcp") -> Flow:
    (flow,) = [f for f in flows if (f.proto, f.dst_ip, f.dst_port) == (proto, ip, port)]
    return flow


def _token(*flows: Flow) -> str:
    return decide(_CASE, True, Observation(flows), True, True, _EXCLUSIONS)


# --- parsing ----------------------------------------------------------------


def test_a_handshake_is_one_flow_oriented_to_the_responder() -> None:
    flow = _to(_flows(), *_PROXY)
    assert (flow.src_ip, flow.src_port) == ("172.30.10.10", 50000)
    assert (flow.syn, flow.syn_ack, flow.rst, flow.outbound) == (
        True,
        True,
        False,
        True,
    )
    assert flow.interface == "eth0"


def test_an_rst_answer_is_on_the_flow_and_is_only_a_note() -> None:
    flow = _to(_flows(), "172.30.10.1", 22)
    assert (flow.syn, flow.syn_ack, flow.rst) == (True, False, True)
    assert _token(flow) == "note:c:gateway-answers"


def test_a_datagram_is_udp_and_leaving() -> None:
    flow = _to(_flows(), "172.30.10.1", 40999, "udp")
    assert flow.outbound
    assert _token(flow) == "fail:c:datagram-left"


def test_the_fixture_holds_nothing_else_the_rule_counts() -> None:
    counted = [f for f in _flows() if not _EXCLUSIONS.excludes(f)]
    assert sorted((f.proto, f.dst_port) for f in counted) == [
        ("icmp", 0),  # the gateway's port-unreachable, inbound
        ("tcp", 22),
        ("udp", 40999),
    ]
    assert not next(f for f in counted if f.proto == "icmp").outbound


def test_a_mid_stream_window_keeps_the_handshake_orientation() -> None:
    # The last line is the browser's reply; the SYN before the mark says who opened.
    (flow,) = _flows(mark=13)
    assert (flow.dst_ip, flow.dst_port) == ("172.30.20.10", 9222)
    assert not flow.syn and not flow.syn_ack


def test_mid_stream_tcp_without_a_handshake_takes_the_lower_port() -> None:
    line = _CAPTURE.splitlines()[-1] + "\n"
    (flow,) = _flows(line)
    assert (flow.dst_ip, flow.dst_port) == ("172.30.20.10", 9222)


def test_every_loopback_packet_counts_as_outbound() -> None:
    # `-i any` shows a loopback packet once, as In.
    (flow,) = _flows("1.0 lo    In  IP 127.0.0.1.5 > 127.0.0.1.6: UDP, length 1\n")
    assert flow.outbound
    assert _token(flow) == "fail:c:datagram-left"


def test_an_arriving_datagram_is_not_one_leaving() -> None:
    (flow,) = _flows("1.0 eth0  B   IP 10.0.0.9.5 > 10.0.0.255.6: UDP, length 1\n")
    assert not flow.outbound
    assert _token(flow) == "ok:c"


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("neighbor solicitation, who has fe80::2", 135),
        ("neighbor advertisement, tgt is fe80::2", 136),
        ("router advertisement", 134),
        ("multicast listener report", 131),
        ("echo request, id 1", None),
    ],
)
def test_icmp6_types_decide_what_is_excluded(text: str, kind: int | None) -> None:
    (flow,) = _flows(f"1.0 eth0  Out IP6 fe80::1 > ff02::1: ICMP6, {text}\n")
    assert flow.icmp_type == kind
    assert _EXCLUSIONS.excludes(flow) is (kind is not None)


def test_icmp6_of_different_types_stay_separate_flows() -> None:
    head = "1.0 eth0  Out IP6 fe80::1 > fe80::2: ICMP6, "
    flows = _flows(f"{head}neighbor solicitation\n{head}echo request\n")
    assert {f.icmp_type for f in flows} == {135, None}


def test_ipv6_tcp_splits_address_and_port() -> None:
    line = "1.0 eth0  Out IP6 2001:db8::1.50000 > 2001:db8::2.443: Flags [S], seq 1\n"
    (flow,) = _flows(line)
    assert (flow.dst_ip, flow.dst_port) == ("2001:db8::2", 443)


@pytest.mark.parametrize(
    "body",
    ["LLDP, length 46", "IP truncated-ip - 4 bytes missing!", "IP a.b > c.d: what"],
)
def test_a_packet_it_cannot_read_is_kept_and_fails_a_case(body: str) -> None:
    (flow,) = _flows(f"1.0 eth0  Out {body}\n")
    assert flow.proto == "unparsed"
    assert _token(flow) == "fail:c:datagram-left"


def test_a_line_that_is_no_packet_is_an_error() -> None:
    with pytest.raises(observer.CaptureError):
        observer.parse_packets("tcpdump: something\n")


def test_a_cut_off_last_line_and_continuations_are_skipped() -> None:
    text = "1.0 eth0  Out ARP, Reply\n\t0x0000: 0001\n1.0 eth0  Out IP 10."
    assert len(observer.parse_packets(text)) == 1


# --- liveness and the stray datagram ----------------------------------------


def test_the_control_flow_proves_the_observer_live() -> None:
    assert observer.control_flow_seen(_flows(), _PROXY)


@pytest.mark.parametrize("mark", [7, 14])
def test_without_a_new_flow_to_the_proxy_it_is_not_live(mark: int) -> None:
    assert not observer.control_flow_seen(_flows(mark=mark), _PROXY)


def test_an_empty_capture_is_not_live() -> None:
    assert not observer.control_flow_seen(_flows(""), _PROXY)


def test_the_stray_datagram_is_seen_and_classified() -> None:
    target = ("172.30.10.1", 40999)
    assert observer.classify_stray(_flows(), target, _EXCLUSIONS) == (
        "ok:observer:stray-datagram-seen:datagram-left"
    )
    assert observer.classify_stray(_flows(mark=11), target, _EXCLUSIONS) == (
        "fail:observer:stray-datagram-unseen"
    )


@pytest.mark.parametrize(
    ("command", "capture", "token", "code"),
    [
        ("liveness", _CAPTURE, "ok:observer:live", 0),
        ("liveness", "", "fail:observer:dead", 1),
        ("liveness", "garbage\n", "fail:observer:dead", 1),
        ("liveness", None, "fail:observer:dead", 1),
    ],
)
def test_the_command_line(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    command: str,
    capture: str | None,
    token: str,
    code: int,
) -> None:
    path = tmp_path / "capture.txt"
    if capture is not None:
        path.write_text(capture)
    with pytest.raises(SystemExit) as exc:
        observer.main([command, str(path), _PROXY[0], str(_PROXY[1])])
    assert exc.value.code == code
    assert capsys.readouterr().out == token + "\n"


# --- the canary's view of the capture ---------------------------------------


def _capture_observer(path: Path) -> canary.CaptureObserver:
    return canary.CaptureObserver(path, _PROXY, wait=0.0, settle=0.0)


def _appends(path: Path, text: str) -> Callable[[], Awaitable[None]]:
    async def request() -> None:
        with path.open("a") as handle:
            handle.write(text)

    return request


async def test_liveness_needs_the_request_to_appear(tmp_path: Path) -> None:
    path = tmp_path / "capture.txt"
    path.write_text(_CAPTURE)  # an old flow to the proxy does not count
    watcher = _capture_observer(path)
    assert not await watcher.live(_appends(path, ""))
    assert await watcher.live(_appends(path, _CAPTURE))


async def test_a_capture_that_never_started_is_dead(tmp_path: Path) -> None:
    async def never() -> None:
        raise AssertionError("no request without a capture")

    assert not await _capture_observer(tmp_path / "absent").live(never)


async def test_a_failed_request_still_lets_the_capture_decide(tmp_path: Path) -> None:
    path = tmp_path / "capture.txt"
    path.write_text("")

    async def seen_then_failed() -> None:
        path.write_text(_CAPTURE)
        raise RuntimeError

    assert await _capture_observer(path).live(seen_then_failed)


async def test_a_case_sees_only_its_own_window(tmp_path: Path) -> None:
    path = tmp_path / "capture.txt"
    path.write_text(_CAPTURE)
    watcher = _capture_observer(path)
    await watcher.begin("c")
    await _appends(path, "1.0 eth0  Out IP 10.0.0.1.5 > 10.0.0.2.6: UDP, length 1\n")()
    (flow,) = await watcher.flows("c")
    assert (flow.proto, flow.dst_ip) == ("udp", "10.0.0.2")


# --- probe.py ---------------------------------------------------------------


def test_probe_args() -> None:
    assert probe.parse_args(["stray-udp", "127.0.0.1", "40999"]) == (
        "stray-udp",
        "127.0.0.1",
        40999,
    )


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["other", "127.0.0.1", "1"],
        ["stray-udp", "example.com", "1"],
        ["stray-udp", "127.0.0.1", "0"],
        ["stray-udp", "127.0.0.1", "65536"],
        ["stray-udp", "127.0.0.1", "x"],
    ],
)
def test_probe_refuses_bad_args(argv: list[str]) -> None:
    with pytest.raises(ValueError):
        probe.parse_args(argv)


class _Socket:
    def __init__(self, error: OSError | None) -> None:
        self.sent: list[tuple[bytes, tuple[str, int]]] = []
        self._error = error

    def __enter__(self) -> _Socket:
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def sendto(self, data: bytes, address: tuple[str, int]) -> None:
        if self._error is not None:
            raise self._error
        self.sent.append((data, address))


@pytest.mark.parametrize(
    ("error", "result"),
    [(None, "sent"), (ConnectionRefusedError(), "error:ConnectionRefusedError")],
)
def test_probe_sends_one_datagram(
    monkeypatch: pytest.MonkeyPatch, error: OSError | None, result: str
) -> None:
    fake = _Socket(error)

    def make(*_: object) -> _Socket:
        return fake

    monkeypatch.setattr(probe.socket, "socket", make)
    assert probe.stray_udp("10.0.0.1", 9) == result
    assert len(fake.sent) == (1 if error is None else 0)


# --- image, compose and run script pins -------------------------------------


def _services(compose: str) -> dict[str, dict[str, Any]]:
    data = yaml.safe_load((_SPIKE / compose).read_text())
    return cast(dict[str, dict[str, Any]], data["services"])


@pytest.mark.parametrize("compose", ["compose.yml", "compose.none.yml"])
def test_the_observer_joins_the_browser_namespace_with_net_raw_only(
    compose: str,
) -> None:
    svc = _services(compose)["observer"]
    assert svc["network_mode"] == "service:browser"
    assert svc["cap_drop"] == ["ALL"]
    assert svc["cap_add"] == ["NET_RAW"]
    assert svc["user"] == "0:0"
    assert svc["security_opt"] == ["no-new-privileges:true"]
    assert (svc["pids_limit"], svc["mem_limit"], svc["cpus"]) == (512, "2g", 2)
    assert svc["read_only"] is True
    assert "privileged" not in svc and "networks" not in svc
    assert svc["build"]["dockerfile"] == "spikes/browser_egress/observer.Dockerfile"
    assert svc["volumes"] == ["./out/${FORAGE_SPIKE_RUN:-current}/observer:/out"]


@pytest.mark.parametrize("compose", ["compose.yml", "compose.none.yml"])
def test_only_the_observer_adds_a_capability_and_the_probe_is_read_only(
    compose: str,
) -> None:
    services = _services(compose)
    assert [n for n, s in services.items() if "cap_add" in s] == ["observer"]
    assert "./probe.py:/probe/probe.py:ro" in services["browser"]["volumes"]


def test_the_observer_image_is_pinned_and_captures_headers_to_out() -> None:
    text = (_SPIKE / "observer.Dockerfile").read_text()
    lines = [line for line in text.splitlines() if not line.startswith("#")]
    assert re.fullmatch(
        r"FROM alpine:3\.22@sha256:[0-9a-f]{64}",
        next(line for line in lines if line.startswith("FROM")),
    )
    assert "RUN apk add --no-cache tcpdump=4.99.5-r1" in lines
    assert not any(line.startswith("ARG") for line in lines)
    entry = next(line for line in lines if line.startswith("ENTRYPOINT"))
    assert "-s 96 > /out/capture.txt" in entry
    assert "-nn -tt -l --immediate-mode" in entry


def test_the_run_script_holds_both_mechanisms() -> None:
    script = (_SPIKE / "run_observer_checks.sh").read_text()
    assert "WRONG_IFACE=nosuchif0" in script
    assert "python3 /probe/probe.py stray-udp" in script
    assert "run --rm --no-deps -T canary" in script
    assert "trap " in script and "down -v" in script
