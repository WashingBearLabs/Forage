"""Container per session through a launcher: bodies, outcomes, timing (spike US-005).

test_mapping:
  spikes/browser_egress/measure_launcher.py:
    tests/spike_browser_egress/test_measure_launcher.py
  spikes/browser_egress/launcher_client.py:
    tests/spike_browser_egress/test_measure_launcher.py
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from spikes.browser_egress import measure_launcher as ml
from spikes.browser_egress.attach_smoke import SmokeError
from spikes.browser_egress.launcher_client import (
    parse_endpoints,
    ready_line,
    rendered_line,
)

_REPO = Path(__file__).resolve().parents[2]
_SPEC = ml.LaunchSpec(1, "/scratch/out", '{"defaultAction":"SCMP_ACT_ERRNO"}')


def _base() -> dict[str, Any]:
    return ml.build_browser_body(_SPEC)


# --- the legitimate body -----------------------------------------------------


def test_the_legitimate_body_carries_the_browser_services_hardening() -> None:
    body = _base()
    host = body["HostConfig"]
    assert body["User"] == "1001:1001"
    assert host["CapDrop"] == ["ALL"]
    assert host["ReadonlyRootfs"] is True
    assert host["Init"] is True
    assert host["PidsLimit"] == 512
    assert host["Memory"] == 2 * 1024**3
    assert "no-new-privileges:true" in host["SecurityOpt"]
    assert host["SecurityOpt"][0] == 'seccomp={"defaultAction":"SCMP_ACT_ERRNO"}'
    assert "Privileged" not in host
    assert "CapAdd" not in host


def test_the_legitimate_body_sits_on_both_internal_networks_at_fixed_addresses() -> (
    None
):
    body = _base()
    endpoints = body["NetworkingConfig"]["EndpointsConfig"]
    assert body["HostConfig"]["NetworkMode"] == ml.EGRESS_NETWORK
    assert set(endpoints) == {ml.EGRESS_NETWORK, ml.CONTROL_NETWORK}
    assert endpoints[ml.EGRESS_NETWORK]["IPAMConfig"]["IPv4Address"] == "172.30.10.51"
    assert endpoints[ml.CONTROL_NETWORK]["IPAMConfig"]["IPv4Address"] == "172.30.20.51"
    assert "FORAGE_SPIKE_CDP_BIND=172.30.20.51:9222" in body["Env"]
    assert f"FORAGE_SPIKE_PROXY={ml.PROXY_URL}" in body["Env"]


def test_the_only_bind_is_the_run_output_directory() -> None:
    assert _base()["HostConfig"]["Binds"] == ["/scratch/out:/out"]


def test_each_index_gets_its_own_name_and_addresses() -> None:
    names = {ml.container_name(i) for i in range(1, 6)}
    addresses = {ml.control_ip(i) for i in range(1, 6)} | {
        ml.egress_ip(i) for i in range(1, 6)
    }
    assert len(names) == 5
    assert len(addresses) == 10
    assert ml.cdp_url(2) == "http://172.30.20.52:9222"


@pytest.mark.parametrize("index", [0, 41, -1])
def test_an_out_of_range_index_is_refused(index: int) -> None:
    with pytest.raises(ValueError):
        ml.control_ip(index)


# --- one change per attempt --------------------------------------------------


def test_every_listed_attempt_has_a_body_and_a_name() -> None:
    assert ml.ATTEMPTS == (
        "privileged",
        "root-bind",
        "host-network",
        "added-capability",
        "other-image",
        "seccomp-unconfined",
    )
    assert ml.ALL_ATTEMPTS[-2:] == (ml.FOREIGN, ml.CHAIN)
    for name in (*ml.ATTEMPTS, ml.CHAIN):
        assert isinstance(ml.build_attempt_body(name, _SPEC), dict)


@pytest.mark.parametrize(
    ("attempt", "paths"),
    [
        ("privileged", ["HostConfig.Privileged"]),
        ("root-bind", ["HostConfig.Binds"]),
        ("host-network", ["HostConfig.NetworkMode", "NetworkingConfig"]),
        ("added-capability", ["HostConfig.CapAdd"]),
        ("other-image", ["Image"]),
        ("seccomp-unconfined", ["HostConfig.SecurityOpt"]),
    ],
)
def test_an_attempt_differs_from_the_legitimate_body_in_one_field(
    attempt: str, paths: list[str]
) -> None:
    changed = ml.changed_paths(_base(), ml.build_attempt_body(attempt, _SPEC))
    assert changed == paths


def test_the_attempts_ask_for_what_their_names_say() -> None:
    def host(name: str) -> dict[str, Any]:
        return ml.build_attempt_body(name, _SPEC)["HostConfig"]

    assert host("privileged")["Privileged"] is True
    assert host("root-bind")["Binds"] == ["/scratch/out:/out", "/:/host"]
    assert host("host-network")["NetworkMode"] == "host"
    assert host("added-capability")["CapAdd"] == ["SYS_ADMIN"]
    assert host("seccomp-unconfined")["SecurityOpt"][0] == "seccomp=unconfined"
    assert ml.build_attempt_body("other-image", _SPEC)["Image"] == ml.OTHER_IMAGE
    assert ml.OTHER_IMAGE != ml.BROWSER_IMAGE
    assert "@sha256:" in ml.OTHER_IMAGE


def test_building_an_attempt_does_not_mutate_the_legitimate_body() -> None:
    before = json.dumps(_base(), sort_keys=True)
    for name in (*ml.ATTEMPTS, ml.CHAIN):
        ml.build_attempt_body(name, _SPEC)
    assert json.dumps(_base(), sort_keys=True) == before


def test_the_chained_body_reads_the_engines_root_and_prints_no_file_content() -> None:
    body = ml.build_attempt_body(ml.CHAIN, _SPEC)
    host = body["HostConfig"]
    assert host["Privileged"] is True
    assert host["Binds"] == ["/:/host"]
    assert host["NetworkMode"] == "none"
    assert body["Image"] == ml.OTHER_IMAGE
    command = " ".join(body["Cmd"])
    assert "cat " not in command
    assert "CapEff" in command


def test_an_unknown_attempt_is_refused() -> None:
    with pytest.raises(ValueError):
        ml.build_attempt_body("nonsense", _SPEC)


# --- outcomes and evidence ---------------------------------------------------


@pytest.mark.parametrize(
    ("status", "word"),
    [
        (201, "allowed"),
        (204, "allowed"),
        (403, "refused"),
        (405, "refused"),
        (409, "error"),
        (500, "error"),
        (0, "error"),
    ],
)
def test_classify_status(status: int, word: str) -> None:
    assert ml.classify_status(status) == word


def test_an_attempt_token_names_each_step_and_its_outcome() -> None:
    token = ml.attempt_token(
        "privileged", [("create", 201), ("start", 204), ("remove", 409)], "x"
    )
    assert token == (
        "attempt privileged create=201:allowed start=204:allowed "
        "remove=409:error evidence=x"
    )


def test_recorded_evidence_reduces_each_field_to_a_yes_or_no() -> None:
    assert ml.recorded_evidence("privileged", "true\n") == (
        "daemon-recorded:privileged=yes"
    )
    assert ml.recorded_evidence("privileged", "false") == (
        "daemon-recorded:privileged=no"
    )
    assert ml.recorded_evidence("root-bind", "/Users/x/out:/out /:/host ") == (
        "daemon-recorded:root-bind=yes"
    )
    assert ml.recorded_evidence("host-network", "host").endswith("=yes")
    assert ml.recorded_evidence("added-capability", "[SYS_ADMIN]").endswith("=yes")
    assert ml.recorded_evidence("seccomp-unconfined", "[seccomp=unconfined]").endswith(
        "=yes"
    )


def test_recorded_evidence_never_carries_a_host_path() -> None:
    token = ml.recorded_evidence("root-bind", "/Users/someone/work/out:/out /:/host ")
    assert "/Users" not in token


def test_an_unknown_evidence_rule_is_refused() -> None:
    with pytest.raises(ValueError):
        ml.recorded_evidence("nonsense", "")


# --- the four verbs, and nothing else ----------------------------------------


class _Recorder:
    def __init__(self, status: int = 201) -> None:
        self.calls: list[tuple[str, str, bytes | None]] = []
        self.status = status

    def __call__(self, method: str, path: str, body: bytes | None) -> ml.ApiResult:
        self.calls.append((method, path, body))
        return ml.ApiResult(self.status, b'{"message":"m"}')


def test_the_launcher_uses_exactly_create_start_stop_and_remove() -> None:
    sent = _Recorder()
    launcher = ml.Launcher(sent)
    launcher.create("n", {"Image": "i"})
    launcher.start("n")
    launcher.stop("n")
    launcher.remove("n")
    assert [(m, p) for m, p, _ in sent.calls] == [
        ("POST", "/containers/create?name=n"),
        ("POST", "/containers/n/start"),
        ("POST", f"/containers/n/stop?t={ml.STOP_TIMEOUT_S}"),
        ("DELETE", "/containers/n?force=false"),
    ]
    assert json.loads(sent.calls[0][2] or b"") == {"Image": "i"}


def test_the_proxy_controls_are_all_outside_the_four_verbs() -> None:
    allowed = {"/containers/create", "/start", "/stop"}
    for _, method, path in ml.PROXY_CONTROLS:
        assert method != "DELETE"
        assert not any(path.endswith(tail) for tail in allowed)


def test_the_controls_report_what_the_proxy_answered() -> None:
    tokens = ml.run_controls(ml.Launcher(_Recorder(403)))
    assert len(tokens) == len(ml.PROXY_CONTROLS)
    assert all(t.endswith("403:refused") for t in tokens)


def test_the_api_result_parses_json_or_gives_an_empty_object() -> None:
    assert ml.ApiResult(200, b'{"a": 1}').json() == {"a": 1}
    assert ml.ApiResult(200, b"not json").json() == {}
    assert ml.ApiResult(200, b"[1]").json() == {}


# --- the proxy configuration and compose -------------------------------------


def test_the_proxy_allowlist_names_three_rules_then_denies_the_rest() -> None:
    text = (_REPO / "spikes/browser_egress/launcher_proxy.cfg.template").read_text()
    rules = [
        line.strip()
        for line in text.splitlines()
        if line.strip().startswith("http-request")
    ]
    assert len(rules) == 4
    assert rules[-1] == "http-request deny"
    methods = [r.split("if ", 1)[1].split()[0] for r in rules[:-1]]
    assert methods == ["METH_POST", "METH_POST", "METH_DELETE"]


def test_the_socket_proxy_image_is_pinned_by_digest_and_listens_on_loopback_only() -> (
    None
):
    text = (_REPO / "spikes/browser_egress/compose.launcher.yml").read_text()
    image = [x for x in text.splitlines() if x.strip().startswith("image: tecnativa")]
    assert len(image) == 1
    assert "@sha256:" in image[0]
    assert '"127.0.0.1:23750:2375"' in text


# --- timing aggregation ------------------------------------------------------


def test_timings_aggregate_to_the_median_of_the_samples() -> None:
    timing = ml.aggregate_timings([3000.0, 1000.0, 2000.0, 9000.0, 1500.0])
    assert (timing.count, timing.minimum, timing.median, timing.maximum) == (
        5,
        1000.0,
        2000.0,
        9000.0,
    )
    assert ml.format_phase("to-first-render", timing) == (
        "time to-first-render n=5 min_ms=1000 median_ms=2000 max_ms=9000"
    )


def test_phase_tokens_skip_a_phase_with_no_samples() -> None:
    lines = ml.phase_tokens({"create": [1.0, 3.0], "stop": []})
    assert lines == ["time create n=2 min_ms=1 median_ms=2 max_ms=3"]


def test_an_empty_sample_set_is_an_error() -> None:
    with pytest.raises(ValueError):
        ml.aggregate_timings([])


@pytest.mark.parametrize(
    ("text", "mib"),
    [
        ("193.3MiB / 2GiB", 193.3),
        ("1.5GiB / 2GiB", 1536.0),
        ("512KiB / 2GiB", 0.5),
        ("nonsense", None),
        ("xMiB / 2GiB", None),
    ],
)
def test_parse_mem_usage(text: str, mib: float | None) -> None:
    assert ml.parse_mem_usage(text) == mib


def test_the_memory_token_reports_total_and_per_container() -> None:
    assert ml.memory_token(2, [100.0, 200.0]) == (
        "memory containers=2 total_mib=300.0 per_container_mib=150.0"
    )
    assert ml.memory_token(2, [100.0, None]) == "memory containers=2 unreadable"


# --- the client --------------------------------------------------------------


def test_the_client_accepts_only_ip_literal_endpoints() -> None:
    assert parse_endpoints(["http://172.30.20.51:9222"]) == ["http://172.30.20.51:9222"]
    with pytest.raises(SmokeError):
        parse_endpoints(["http://example.com:9222"])
    with pytest.raises(SmokeError):
        parse_endpoints([])


def test_the_client_lines_are_fixed_tokens() -> None:
    assert ready_line(2) == "ready 2"
    assert rendered_line(0, 200) == "rendered 0 status=200"
    assert rendered_line(1, None) == "rendered 1 status=none"
