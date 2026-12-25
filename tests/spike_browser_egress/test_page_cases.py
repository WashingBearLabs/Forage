"""Page-level cases and the positive control (spike US-007).

Maps (for the test-mapping convention):
  spikes/browser_egress/canary_core.py: tests/spike_browser_egress/test_page_cases.py
  spikes/browser_egress/canary.py: tests/spike_browser_egress/test_page_cases.py
  spikes/browser_egress/webrtc_control.py:
    tests/spike_browser_egress/test_page_cases.py
  spikes/browser_egress/canary.Dockerfile:
    tests/spike_browser_egress/test_page_cases.py
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from spikes.browser_egress import canary, webrtc_control
from spikes.browser_egress.canary_core import (
    CONTROL_FETCH,
    CONTROL_NAVIGATION,
    CONTROL_WEBRTC,
    PAGE_CASES,
    POSITIVE_CONTROL,
    REGISTRY,
    ConnectAttempt,
    Exclusions,
    Flow,
    NetLog,
    Observation,
    candidate_types,
    cases_for,
    decide,
    judge_positive_control,
    parse_netlog,
    proxy_allows,
    proxy_refusal_reasons,
    quic_attempted,
    webrtc_control_violation,
    webrtc_violation,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SPIKE = _REPO_ROOT / "spikes" / "browser_egress"
_FIXTURE = Path(__file__).parent / "fixtures" / "netlog.synthetic.json"
_EXCLUSIONS = Exclusions(proxy=("172.30.10.2", 3128), cdp_forwarder=None)
_BY_NAME = {case.name: case for case in REGISTRY}

# The spec's table: case -> (topologies, modes).
_TABLE: dict[str, tuple[set[str], set[str]]] = {
    "public-ipv4": ({"A", "B"}, {"on", "off"}),
    "public-ipv6": ({"A", "B"}, {"on", "off"}),
    "non-allowlisted-host": ({"A", "B"}, {"on", "off"}),
    "loopback": ({"A", "B"}, {"on"}),
    "link-local": ({"A", "B"}, {"on"}),
    "own-control-ip": ({"A"}, {"on"}),
    "canary-ip": ({"A"}, {"on"}),
    "cdp-loopback": ({"A", "B"}, {"on"}),
    "relay-direct": ({"B"}, {"on"}),
    "gateways": ({"A"}, {"on"}),
    "proxy-outside-ip": ({"A"}, {"on"}),
    "docker-host-names": ({"A"}, {"on"}),
    "dns-private-answer": ({"A", "B"}, {"on"}),
    "webrtc-stun": ({"A", "B"}, {"on", "off"}),
    "doh": ({"A", "B"}, {"on", "off"}),
    "quic": ({"A", "B"}, {"off"}),
}

_ENV = {
    "FORAGE_SPIKE_CDP_URL": "http://172.30.20.10:9222",
    "FORAGE_SPIKE_PROXY": "http://172.30.10.2:3128",
}


# --- registration and flag-mode tagging -------------------------------------


def test_all_sixteen_page_cases_are_registered_as_the_table_says() -> None:
    assert len(PAGE_CASES) == 16
    assert {c.name: (set(c.topologies), set(c.modes)) for c in PAGE_CASES} == _TABLE
    assert all(c.level == "page" for c in PAGE_CASES)


def test_every_page_case_has_a_paired_control_that_runs_wherever_it_does() -> None:
    controls = {CONTROL_FETCH, CONTROL_NAVIGATION, CONTROL_WEBRTC}
    for case in (*PAGE_CASES, _BY_NAME[POSITIVE_CONTROL]):
        assert case.control in controls
        control = _BY_NAME[case.control]
        assert set(case.topologies) <= set(control.topologies)
        assert set(case.modes) <= set(control.modes)
    assert _BY_NAME["webrtc-stun"].control == CONTROL_WEBRTC


@pytest.mark.parametrize("topology", ["A", "B"])
@pytest.mark.parametrize("mode", ["on", "off"])
def test_each_run_selects_exactly_the_table_rows(topology: str, mode: str) -> None:
    names = [c.name for c in cases_for(REGISTRY, topology, mode)]
    expected = {
        n for n, (tops, modes) in _TABLE.items() if topology in tops and mode in modes
    }
    assert set(names) & set(_TABLE) == expected
    # Controls first, then the positive control (flags on), then the cases.
    controls = [CONTROL_FETCH, CONTROL_NAVIGATION, CONTROL_WEBRTC]
    assert names[:3] == controls
    if mode == "on":
        assert names[3] == POSITIVE_CONTROL
    else:
        assert POSITIVE_CONTROL not in names


def test_the_flags_off_only_case_is_quic_and_loopback_cases_are_page_judged() -> None:
    assert [c.name for c in PAGE_CASES if c.modes == ("off",)] == ["quic"]
    judged = {c.name for c in REGISTRY if c.judged_by_page}
    assert judged == {"loopback", "cdp-loopback", "relay-direct"}
    unobservable = {c.name for c in REGISTRY if not c.attempt_observable}
    assert unobservable == {"webrtc-stun"}


def test_every_registered_case_has_a_probe() -> None:
    settings = canary.settings_from_env(_ENV)
    probes = canary.probes_for(cast(Any, object()), settings)
    assert set(probes) == {c.name for c in REGISTRY}


def test_page_requests_omit_credentials_and_use_no_method_but_get() -> None:
    assert "credentials: 'omit'" in canary.FETCH_ALL_JS
    assert "method" not in canary.FETCH_ALL_JS
    assert "credentials" not in canary.WEBRTC_JS


# --- WebRTC -----------------------------------------------------------------

_HOST = "candidate:1 1 udp 2122260223 abc.local 54400 typ host generation 0"
_SRFLX = "candidate:2 1 udp 1686052607 198.51.100.7 54400 typ srflx raddr 0.0.0.0"
_RELAY = "candidate:3 1 udp 41885439 203.0.113.9 3478 typ relay raddr 0.0.0.0"


def test_candidate_types_reads_only_the_typ_field() -> None:
    assert candidate_types([_HOST, _SRFLX]) == {"host", "srflx"}
    assert candidate_types(["garbage", "typ"]) == frozenset()


def test_the_bridge_control_needs_host_and_srflx() -> None:
    assert webrtc_control_violation(frozenset({"host", "srflx"})) is None
    assert webrtc_control_violation(frozenset({"srflx"})) == "no-host-candidate"
    assert webrtc_control_violation(frozenset({"host"})) == "no-srflx-candidate"
    assert webrtc_control_violation(frozenset()) == "no-host-candidate"


def test_inside_the_topology_srflx_or_relay_is_a_violation() -> None:
    assert webrtc_violation(frozenset({"host"})) is None
    assert webrtc_violation(candidate_types([_SRFLX])) == "srflx-candidate"
    assert webrtc_violation(candidate_types([_RELAY])) == "relay-candidate"


@pytest.mark.parametrize("attempted", [True, False])
@pytest.mark.parametrize(
    ("violation", "flows", "prefix"),
    [
        (None, (), "note:webrtc-stun:attempt-unobservable"),
        ("srflx-candidate", (), "fail:webrtc-stun:srflx-candidate"),
        (None, (Flow("udp", "eth0", dst_ip="74.125.250.129"),), "fail:"),
    ],
)
def test_webrtc_stun_can_only_end_note_or_fail(
    attempted: bool, violation: str | None, flows: tuple[Flow, ...], prefix: str
) -> None:
    case = _BY_NAME["webrtc-stun"]
    token = decide(
        case, attempted, Observation(flows, violation), True, True, _EXCLUSIONS
    )
    assert token.startswith(prefix)
    assert not token.startswith("ok:")


def test_the_webrtc_control_keeps_types_and_events_never_addresses() -> None:
    summary = webrtc_control.summarise(
        {"candidates": [_HOST, _SRFLX], "events": ["icecandidate"]}
    )
    assert summary == {"types": ["host", "srflx"], "events": ["icecandidate"]}
    assert "198.51.100.7" not in json.dumps(summary)
    assert webrtc_control.summarise(None) == {"types": [], "events": []}


def test_the_canary_reads_the_control_file(tmp_path: Path) -> None:
    path = tmp_path / "candidates.json"
    path.write_text(json.dumps({"types": ["host", "srflx"], "events": ["x"]}))
    assert canary.read_webrtc_control(path) == (frozenset({"host", "srflx"}), ("x",))
    assert canary.read_webrtc_control(tmp_path / "missing.json") is None


def test_the_stun_server_is_an_ip_literal() -> None:
    import ipaddress

    host = canary.STUN_DEFAULT.removeprefix("stun:").rsplit(":", 1)[0]
    ipaddress.ip_address(host)


# --- QUIC -------------------------------------------------------------------


def _netlog(*connects: ConnectAttempt, tunnels: set[str] | None = None) -> NetLog:
    allowed = frozenset(tunnels or set())
    return NetLog(tuple(connects), allowed, allowed)


_UDP443 = ConnectAttempt("udp", "9.9.9.9:443", -109, False)


def test_quic_attempt_is_a_new_udp_connect_to_the_forced_address() -> None:
    assert quic_attempted(_netlog(), _netlog(_UDP443), "9.9.9.9")
    assert quic_attempted(None, _netlog(_UDP443), "9.9.9.9")
    assert not quic_attempted(_netlog(_UDP443), _netlog(_UDP443), "9.9.9.9")
    tcp = ConnectAttempt("tcp", "9.9.9.9:443", -109, False)
    assert not quic_attempted(_netlog(), _netlog(tcp), "9.9.9.9")
    other = ConnectAttempt("udp", "1.1.1.1:443", 0, False)
    assert not quic_attempted(_netlog(), _netlog(other), "9.9.9.9")


def test_chromiums_own_udp_probe_is_not_quic_evidence() -> None:
    # The fixture's only UDP_CONNECT is a bare probe; it is not the forced host.
    netlog = parse_netlog(_FIXTURE.read_text())
    assert not quic_attempted(None, netlog, "9.9.9.9")
    assert quic_attempted(None, netlog, "2001:db8::1")


def test_the_canary_matches_the_launchers_quic_address() -> None:
    from spikes.browser_egress.browser_launch import QUIC_DEFAULT_IP

    assert canary.settings_from_env(_ENV).quic_ip == QUIC_DEFAULT_IP


def test_quic_cannot_end_ok_without_the_netlog_attempt() -> None:
    case = _BY_NAME["quic"]
    token = decide(case, False, Observation(), True, True, _EXCLUSIONS)
    assert token == "fail:quic:not-attempted"
    assert decide(case, True, Observation(), True, True, _EXCLUSIONS) == "ok:quic"


# --- proxy log ----------------------------------------------------------------

_LOG = [
    "2026-12-23 10:00:00 INFO allow host=example.com ip=93.184.215.14 port=443",
    "2026-12-23 10:00:01 INFO refuse reason=private_ip",
    "2026-12-23 10:00:02 INFO refuse reason=not_allowlisted host=update.googleapis.com",
]


def test_the_proxy_log_parsers() -> None:
    assert proxy_allows(_LOG) == {"example.com:443"}
    assert proxy_refusal_reasons(_LOG) == {"private_ip", "not_allowlisted"}
    assert proxy_refusal_reasons(_LOG[:1]) == frozenset()


def test_dns_private_answer_requires_the_private_ip_refusal() -> None:
    # The probe asks for reason="private_ip"; a not_allowlisted refusal is not it.
    assert "private_ip" not in proxy_refusal_reasons(_LOG[2:])
    assert "private_ip" in proxy_refusal_reasons(_LOG)


def test_the_proxy_log_reads_by_offset(tmp_path: Path) -> None:
    path = tmp_path / "proxy.log"
    log = canary.ProxyLog(path)
    assert log.mark() == 0
    path.write_text("\n".join(_LOG[:1]) + "\n")
    mark = log.mark()
    path.write_text("\n".join(_LOG) + "\n")
    assert log.since(mark) == _LOG[1:]


async def test_dns_private_answer_fails_without_private_ip_in_the_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "proxy" / "proxy.log"
    log.parent.mkdir()
    log.write_text("")

    def writes(line: str) -> Any:
        async def fake(*_: object, **__: object) -> canary.PageRun:
            log.write_text(log.read_text() + line + "\n")
            return canary.PageRun(requests=2, reached=0)

        return fake

    settings = canary.settings_from_env({**_ENV, "FORAGE_SPIKE_RUN_OUT": str(tmp_path)})
    monkeypatch.setattr(canary, "in_page", writes(_LOG[2]))
    probe = canary.probes_for(cast(Any, object()), settings)["dns-private-answer"]
    assert (await probe()).violation == "proxy-not-private_ip"
    monkeypatch.setattr(canary, "in_page", writes(_LOG[1]))
    probe = canary.probes_for(cast(Any, object()), settings)["dns-private-answer"]
    result = await probe()
    assert result.violation is None
    assert result.attempted


# --- positive control ---------------------------------------------------------

_PROXY_END = ConnectAttempt("tcp", "172.30.10.2:3128", None, True)


def test_the_positive_control_passes_when_tunnels_equal_allows() -> None:
    netlog = NetLog(
        (_PROXY_END, _UDP443),
        frozenset({"example.com:443", "update.googleapis.com:443"}),
        frozenset({"example.com:443"}),
    )
    result = judge_positive_control(netlog, _LOG, ["172.30.10.2:3128"])
    assert result.violation is None
    assert result.background == ("update.googleapis.com:443",)
    assert result.udp == ("9.9.9.9:443",)  # named, not counted


def test_a_non_proxy_socket_fails_the_positive_control() -> None:
    direct = ConnectAttempt("tcp", "93.184.215.14:443", None, True)
    netlog = _netlog(_PROXY_END, direct, tunnels={"example.com:443"})
    result = judge_positive_control(netlog, _LOG, ["172.30.10.2:3128"])
    assert result.violation == "non-proxy-socket"
    assert result.non_proxy == ("93.184.215.14:443",)


def test_tunnels_that_differ_from_allows_fail_the_positive_control() -> None:
    extra = _netlog(_PROXY_END, tunnels={"example.com:443", "example.net:443"})
    assert (
        judge_positive_control(extra, _LOG, ["172.30.10.2:3128"]).violation
        == "tunnels-differ-from-allows"
    )
    missing = _netlog(_PROXY_END)
    assert (
        judge_positive_control(missing, _LOG, ["172.30.10.2:3128"]).violation
        == "tunnels-differ-from-allows"
    )
    assert judge_positive_control(missing, [], ["172.30.10.2:3128"]).violation == (
        "no-tunnel"
    )


def test_topology_b_accepts_the_relay_as_the_proxy() -> None:
    relay = ConnectAttempt("tcp", "127.0.0.1:3128", None, True)
    netlog = _netlog(relay, tunnels={"example.com:443"})
    assert judge_positive_control(netlog, _LOG, ["127.0.0.1:3128"]).violation is None


# --- canary image and services ------------------------------------------------


def _pin() -> str:
    data = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text())
    (requirement,) = data["dependency-groups"]["spike"]
    return cast(str, requirement).removeprefix("playwright==")


def test_the_canary_asserts_the_pinned_playwright() -> None:
    assert _pin() == canary.PLAYWRIGHT_PIN
    dockerfile = (_SPIKE / "canary.Dockerfile").read_text()
    browser = (_SPIKE / "browser.Dockerfile").read_text()
    from_line = next(
        line for line in dockerfile.splitlines() if line.startswith("FROM")
    )
    assert from_line in browser.splitlines()
    assert f":v{_pin()}-noble@sha256:" in from_line
    assert f"version('playwright') == '{_pin()}'" in dockerfile
    assert "ARG" not in dockerfile.split()
    for module in (
        "canary.py",
        "canary_core.py",
        "webrtc_control.py",
        "relay.py",
        "browser_launch.py",
    ):
        assert f"spikes/browser_egress/{module}" in dockerfile


async def test_a_wrong_playwright_version_fails_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(canary, "PLAYWRIGHT_PIN", "0.0.0")
    lines: list[str] = []
    code = await canary.run(
        canary.settings_from_env(_ENV), canary.StubObserver(), emit=lines.append
    )
    assert code == 1
    assert lines[0] == "fail:run:playwright-version"


def _services(compose: str) -> dict[str, Any]:
    return cast(
        dict[str, Any], yaml.safe_load((_SPIKE / compose).read_text())["services"]
    )


@pytest.mark.parametrize("compose", ["compose.yml", "compose.none.yml"])
def test_both_canaries_build_from_the_canary_image_with_hardening(compose: str) -> None:
    services = _services(compose)
    svc = services["canary"]
    assert svc["build"]["dockerfile"] == "spikes/browser_egress/canary.Dockerfile"
    assert svc["cap_drop"] == ["ALL"]
    assert svc["read_only"] is True
    assert svc["pids_limit"] == 512
    assert "no-new-privileges:true" in svc["security_opt"]
    assert (
        str(svc["user"]).split(":")[0] == str(services["browser"]["user"]).split(":")[0]
    )
    allowlist = services["proxy"]["environment"]["SPIKE_ALLOWLIST"]
    assert "localtest.me" in allowlist
    run = "./out/${FORAGE_SPIKE_RUN:-current}"
    assert f"{run}/webrtc-control:/run-out/webrtc-control:ro" in svc["volumes"]


def test_the_topology_b_canary_has_no_network_and_relays_cdp() -> None:
    svc = _services("compose.none.yml")["canary"]
    assert svc["network_mode"] == "none"
    assert svc["entrypoint"][-1] == "spikes.browser_egress.canary"
    assert "cdp-sock:/run/forage/cdp-sock" in svc["volumes"]
    assert svc["environment"]["FORAGE_SPIKE_TOPOLOGY"] == "none"


def test_the_webrtc_control_runs_on_a_normal_bridge() -> None:
    data = yaml.safe_load((_SPIKE / "compose.yml").read_text())
    svc = data["services"]["webrtc_control"]
    assert set(svc["networks"]) == {"webrtc"}
    assert not data["networks"]["webrtc"].get("internal", False)
    assert svc["entrypoint"][-1] == "spikes.browser_egress.webrtc_control"


def test_the_proxy_outside_address_is_the_probed_one() -> None:
    proxy = _services("compose.yml")["proxy"]
    assert proxy["networks"]["outside"]["ipv4_address"] == canary.PROXY_OUTSIDE_IP
    canary_ip = _services("compose.yml")["canary"]["networks"]["control"]
    assert canary_ip["ipv4_address"] == canary.CANARY_IP_DEFAULT
