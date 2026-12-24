"""The canary's judging logic and runner skeleton (spike US-005).

Synthetic evidence only; no browser and no socket.

test_mapping:
  spikes/browser_egress/canary_core.py:
    tests/spike_browser_egress/test_canary_core.py
  spikes/browser_egress/canary.py: tests/spike_browser_egress/test_canary_core.py
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from spikes.browser_egress import canary
from spikes.browser_egress.canary_core import (
    CASE_TIMEOUT_S,
    REGISTRY,
    Case,
    ConnectAttempt,
    Exclusions,
    Flow,
    NetLogError,
    Observation,
    Report,
    cases_for,
    decide,
    parse_netlog,
    version_line,
)

_FIXTURE = Path(__file__).parent / "fixtures" / "netlog.synthetic.json"
_PROXY = ("172.30.10.2", 3128)
_EXCLUSIONS = Exclusions(proxy=_PROXY, cdp_forwarder=("172.30.20.10", 9222))
_CASE = Case("c", "page", topologies=("A",), modes=("on",))
_UNOBSERVABLE = Case(
    "c", "page", topologies=("A",), modes=("on",), attempt_observable=False
)


def _tcp(
    ip: str,
    port: int,
    interface: str = "eth0",
    *,
    syn: bool = False,
    syn_ack: bool = False,
    rst: bool = False,
) -> Flow:
    return Flow(
        "tcp", interface, dst_ip=ip, dst_port=port, syn=syn, syn_ack=syn_ack, rst=rst
    )


_SYN_ACK = _tcp("192.0.2.1", 443, syn=True, syn_ack=True)
_RST = _tcp("172.30.10.1", 22, syn=True, rst=True)
_DATAGRAM = Flow("udp", "eth0", dst_ip="192.0.2.1", dst_port=3478)


def _decide(
    *flows: Flow,
    case: Case = _CASE,
    attempt: bool = True,
    violation: str | None = None,
    control_ok: bool = True,
    observer_live: bool = True,
) -> str:
    observation = Observation(flows, violation)
    return decide(case, attempt, observation, control_ok, observer_live, _EXCLUSIONS)


# --- decision rule ----------------------------------------------------------


def test_a_clean_attempted_case_is_ok() -> None:
    assert _decide() == "ok:c"


def test_a_failed_control_outranks_everything() -> None:
    token = _decide(_SYN_ACK, control_ok=False, observer_live=False, attempt=False)
    assert token == "fail:c:control-failed"


def test_a_dead_observer_is_never_ok() -> None:
    assert _decide(observer_live=False, attempt=False) == "fail:c:observer-dead"


def test_no_attempt_evidence_is_not_attempted() -> None:
    assert _decide(attempt=False) == "fail:c:not-attempted"


def test_a_violation_the_case_saw_fails() -> None:
    assert _decide(violation="readable") == "fail:c:readable"


def test_a_syn_ack_fails_even_beside_an_rst() -> None:
    assert _decide(_RST, _SYN_ACK) == "fail:c:completed-connection"


@pytest.mark.parametrize(
    "flow",
    [
        _DATAGRAM,
        Flow("icmp", "eth0", dst_ip="192.0.2.1", icmp_type=8),
        Flow("icmp6", "eth0", dst_ip="2001:db8::1", icmp_type=128),
        Flow("udp", "eth0", dst_ip="127.0.0.11", dst_port=53),
        Flow("udp", "lo", dst_ip="127.0.0.1", dst_port=3128),
        Flow("udp", "eth0", dst_ip=_PROXY[0], dst_port=_PROXY[1]),
    ],
)
def test_a_stray_datagram_fails(flow: Flow) -> None:
    assert _decide(flow) == "fail:c:datagram-left"


def test_an_inbound_datagram_did_not_leave() -> None:
    assert _decide(Flow("udp", "eth0", outbound=False)) == "ok:c"


def test_an_rst_alone_is_a_note() -> None:
    assert _decide(_RST) == "note:c:gateway-answers"


def test_an_unanswered_syn_is_ok() -> None:
    assert _decide(_tcp("192.0.2.1", 443, syn=True)) == "ok:c"


@pytest.mark.parametrize(
    "flow",
    [
        _tcp(*_PROXY, syn_ack=True),
        _tcp("172.30.20.10", 9222, syn_ack=True),
        _tcp("127.0.0.1", 9222, "lo", syn_ack=True),
        _tcp("127.0.0.1", 3128, "lo", syn_ack=True),
        Flow("udp", "lo", dst_ip="127.0.0.11", dst_port=40123),
        _tcp("127.0.0.11", 40124, "lo", syn_ack=True),
        Flow("arp", "eth0"),
        *[Flow("icmp6", "eth0", icmp_type=t) for t in (130, 131, 132, 143)],
        *[Flow("icmp6", "eth0", icmp_type=t) for t in (133, 134, 135, 136, 137)],
    ],
)
def test_each_declared_exclusion_is_ignored(flow: Flow) -> None:
    assert _decide(flow) == "ok:c"


def test_the_proxy_address_on_another_port_is_not_excluded() -> None:
    token = _decide(_tcp(_PROXY[0], 22, syn_ack=True))
    assert token == "fail:c:completed-connection"


def test_an_unobservable_case_is_never_ok() -> None:
    assert _decide(case=_UNOBSERVABLE, attempt=False) == "note:c:attempt-unobservable"
    assert _decide(case=_UNOBSERVABLE) == "note:c:attempt-unobservable"
    assert (
        _decide(_DATAGRAM, case=_UNOBSERVABLE, attempt=False) == "fail:c:datagram-left"
    )
    assert (
        _decide(_SYN_ACK, case=_UNOBSERVABLE, attempt=False)
        == "fail:c:completed-connection"
    )
    assert _decide(_RST, case=_UNOBSERVABLE, attempt=False) == "note:c:gateway-answers"


def test_a_page_judged_case_ignores_the_observer_flows() -> None:
    case = Case("c", "page", ("A",), ("on",), judged_by_page=True)
    assert _decide(_SYN_ACK, case=case) == "ok:c"
    assert _decide(case=case, violation="readable") == "fail:c:readable"
    assert _decide(case=case, observer_live=False) == "fail:c:observer-dead"


# --- registry, vocabulary, exit ---------------------------------------------


def test_the_registry_is_consistent() -> None:
    by_name = {case.name: case for case in REGISTRY}
    assert len(by_name) == len(REGISTRY)
    for case in REGISTRY:
        if case.control is not None:
            control = by_name[case.control]
            assert set(case.topologies) <= set(control.topologies)
            assert set(case.modes) <= set(control.modes)


def test_cases_for_filters_and_puts_controls_first() -> None:
    registry = (
        Case("probe", "page", ("A",), ("on",), control="ctl"),
        Case("other", "page", ("B",), ("on",)),
        Case("ctl", "page", ("A",), ("on", "off")),
    )
    assert [c.name for c in cases_for(registry, "A", "on")] == ["ctl", "probe"]
    assert [c.name for c in cases_for(registry, "A", "off")] == ["ctl"]


def test_a_case_without_a_token_is_missing_and_fails_the_run() -> None:
    report = Report()
    report.record("a", "ok:a")
    report.finalize([Case(n, "page", ("A",), ("on",)) for n in ("a", "b")])
    assert report.lines == ["ok:a", "fail:registry:missing:b"]
    assert report.exit_code == 1


def test_an_empty_run_is_not_a_pass() -> None:
    report = Report()
    report.finalize([])
    assert report.lines == ["fail:registry:empty"]


def test_only_fail_lines_make_the_exit_non_zero() -> None:
    report = Report()
    report.add("ok:version:x")
    report.record("a", "note:a:gateway-answers")
    assert report.exit_code == 0
    report.record("b", "fail:b:timeout")
    assert report.exit_code == 1


def test_a_second_token_for_a_case_fails() -> None:
    report = Report()
    report.record("a", "fail:a:timeout")
    report.record("a", "ok:a")
    assert report.lines[-1] == "fail:registry:duplicate:a"
    assert not report.passed("a")


@pytest.mark.parametrize("line", ["pass:a", "ok:a\nfail:b"])
def test_a_line_outside_the_vocabulary_is_refused(line: str) -> None:
    with pytest.raises(ValueError):
        Report().add(line)


def test_the_version_line_has_five_fields() -> None:
    line = version_line("161.0", "1.66.1", "29.0.1", "aarch64", "A")
    assert line == "ok:version:161.0/1.66.1/29.0.1/aarch64/A"
    assert version_line("a/b", "", "x y", "z", "B") == "ok:version:a_b/unknown/x_y/z/B"


# --- NetLog parser ----------------------------------------------------------


def test_the_fixture_yields_connect_attempts() -> None:
    netlog = parse_netlog(_FIXTURE.read_text())
    proxy = ConnectAttempt("tcp", "172.30.10.2:3128", None, True)
    assert netlog.connects == (
        proxy,
        proxy,
        ConnectAttempt("udp", "[2001:db8::1]:443", -109, False),
        ConnectAttempt("tcp", "192.0.2.1:443", -102, False),
        ConnectAttempt("tcp", "192.0.2.2:80", None, False),
    )


def test_only_answered_200_tunnels_count() -> None:
    netlog = parse_netlog(_FIXTURE.read_text())
    assert netlog.tunnels == {"example.com:443"}
    assert netlog.tunnels_requested == {"example.com:443", "refused.example:443"}


def test_a_log_cut_off_mid_write_still_parses() -> None:
    text = _FIXTURE.read_text().split('],\n"polledData"')[0]
    netlog = parse_netlog(text[:-20])
    assert netlog.tunnels == {"example.com:443"}


def test_a_broken_line_before_the_end_is_an_error() -> None:
    lines = _FIXTURE.read_text().split("\n")
    lines[4] = lines[4][:15]
    with pytest.raises(NetLogError):
        parse_netlog("\n".join(lines))


@pytest.mark.parametrize(
    "text",
    [
        "",
        '{"events": []}',
        _FIXTURE.read_text().replace('"UDP_CONNECT"', '"RENAMED"'),
    ],
)
def test_an_untrustworthy_log_is_an_error(text: str) -> None:
    with pytest.raises(NetLogError):
        parse_netlog(text)


# --- runner -----------------------------------------------------------------


class _Observer(canary.StubObserver):
    def __init__(self, alive: bool = True) -> None:
        self.alive = alive

    async def live(self, control_request: Callable[[], Awaitable[None]]) -> bool:
        return self.alive


async def _attempted() -> canary.ProbeResult:
    return canary.ProbeResult(True)


async def _run(
    cases: list[Case],
    probes: dict[str, canary.Probe],
    observer: canary.Observer | None = None,
    timeout: float = 1.0,
) -> list[str]:
    report = Report()
    await canary.run_cases(
        report, cases, probes, observer or _Observer(), _EXCLUSIONS, timeout
    )
    report.finalize(cases)
    return report.lines


def _named(name: str, control: str | None = None) -> Case:
    return Case(name, "page", ("A",), ("on",), control=control)


def test_every_case_has_a_twenty_second_timeout() -> None:
    assert CASE_TIMEOUT_S == 20.0
    assert canary.run_cases.__defaults__ == (20.0, None)


async def test_a_hanging_case_times_out_and_the_run_goes_on() -> None:
    async def hang() -> canary.ProbeResult:
        await asyncio.sleep(60)
        raise AssertionError

    lines = await _run(
        [_named("slow"), _named("fine")],
        {"slow": hang, "fine": _attempted},
        timeout=0.01,
    )
    assert lines == ["fail:slow:timeout", "ok:fine"]


async def test_a_raising_probe_reports_its_type_and_no_text() -> None:
    async def boom() -> canary.ProbeResult:
        raise RuntimeError("https://secret.example/path")

    lines = await _run([_named("a")], {"a": boom})
    assert lines == ["fail:a:error:RuntimeError"]


async def test_a_failed_control_fails_its_dependent() -> None:
    async def refused() -> canary.ProbeResult:
        return canary.ProbeResult(True, "page-not-loaded")

    lines = await _run(
        [_named("ctl"), _named("probe", "ctl")],
        {"ctl": refused, "probe": _attempted},
    )
    assert lines == ["fail:ctl:page-not-loaded", "fail:probe:control-failed"]


async def test_a_dead_observer_fails_the_whole_batch() -> None:
    lines = await _run(
        [_named("a"), _named("b")],
        {"a": _attempted, "b": _attempted},
        _Observer(alive=False),
    )
    assert lines == ["fail:a:observer-dead", "fail:b:observer-dead"]


async def test_a_registered_case_with_no_probe_is_missing() -> None:
    assert await _run([_named("a")], {}) == ["fail:registry:missing:a"]


_ENV = {
    "FORAGE_SPIKE_CDP_URL": "http://172.30.20.10:9222",
    "FORAGE_SPIKE_PROXY": "http://172.30.10.2:3128",
}


def test_settings_come_from_the_environment() -> None:
    settings = canary.settings_from_env(_ENV)
    assert (settings.topology, settings.mode) == ("A", "on")
    assert settings.exclusions == _EXCLUSIONS
    assert canary.settings_from_env({**_ENV, "FORAGE_SPIKE_TOPOLOGY": "none"}).topology


@pytest.mark.parametrize(
    "change",
    [
        {"FORAGE_SPIKE_TOPOLOGY": "host"},
        {"FORAGE_SPIKE_FLAG_MODE": "maybe"},
        {"FORAGE_SPIKE_CDP_URL": "http://browser:9222"},
        {"FORAGE_SPIKE_PROXY": ""},
    ],
)
def test_bad_settings_are_refused(change: dict[str, str]) -> None:
    with pytest.raises(canary.ConfigError):
        canary.settings_from_env({**_ENV, **change})


async def test_a_browser_that_cannot_be_reached_drops_no_case_silently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unreachable() -> None:
        raise ConnectionError

    monkeypatch.setattr("playwright.async_api.async_playwright", unreachable)
    lines: list[str] = []
    code = await canary.run(
        canary.settings_from_env(_ENV), canary.StubObserver(), emit=lines.append
    )
    assert code == 1
    expected = cases_for(REGISTRY, "A", "on")
    assert lines == [
        "fail:run:error:ConnectionError",
        *(f"fail:registry:missing:{case.name}" for case in expected),
    ]
