"""Process per session: allocation, timing and ``--session N`` (spike US-004).

test_mapping:
  spikes/browser_egress/measure_processes.py:
    tests/spike_browser_egress/test_measure_processes.py
  spikes/browser_egress/browser_launch.py:
    tests/spike_browser_egress/test_measure_processes.py
"""

from __future__ import annotations

import pytest

from spikes.browser_egress import measure_processes as mp
from spikes.browser_egress.browser_launch import (
    CDP_PORT,
    LaunchError,
    build_flags,
    parse_args,
    session_debug_port,
    session_netlog_path,
    session_profile_dir,
)
from spikes.browser_egress.sandbox_check import ProcInfo, evaluate

_ENV = {"FORAGE_SPIKE_PROXY": "http://172.30.10.2:3128"}


def _flags(*argv: str, env: dict[str, str] | None = None) -> list[str]:
    return build_flags(parse_args(list(argv), _ENV if env is None else env))


# --- --session N -----------------------------------------------------------


def test_session_mode_gives_each_process_its_own_profile_port_and_netlog() -> None:
    flags = _flags("--session=3")
    assert "--user-data-dir=/tmp/profile-3" in flags
    assert f"--remote-debugging-port={CDP_PORT + 3}" in flags
    assert "--log-net-log=/out/netlog-3.json" in flags
    assert "--user-data-dir=/tmp/profile" not in flags


def test_session_mode_keeps_the_same_flags_and_background_switches() -> None:
    plain = _flags()
    session = _flags("--session=1")
    swapped = {
        "--user-data-dir=/tmp/profile": "--user-data-dir=/tmp/profile-1",
        "--remote-debugging-port=9222": "--remote-debugging-port=9223",
        "--log-net-log=/out/netlog.json": "--log-net-log=/out/netlog-1.json",
    }
    assert session == [swapped.get(flag, flag) for flag in plain]
    assert "--disable-background-networking" in session
    assert "--proxy-server=http://172.30.10.2:3128" in session


def test_session_mode_carries_its_own_proxy_from_its_own_environment() -> None:
    other = {"FORAGE_SPIKE_PROXY": "http://172.30.10.2:40007"}
    assert "--proxy-server=http://172.30.10.2:40007" in _flags("--session=2", env=other)


def test_session_mode_never_spells_the_sandbox_off_switch() -> None:
    assert "--no-sandbox" not in _flags("--session=5")


@pytest.mark.parametrize("arg", ["--session=0", "--session=100", "--session=-1"])
def test_session_numbers_outside_the_range_are_refused(arg: str) -> None:
    with pytest.raises(LaunchError):
        parse_args([arg], _ENV)


@pytest.mark.parametrize(
    "arg", ["--session=", "--session=x", "--session=1.5", "--session=٣"]
)
def test_a_malformed_session_number_is_refused(arg: str) -> None:
    with pytest.raises(LaunchError):
        parse_args([arg], _ENV)


@pytest.mark.parametrize(
    "other", ["--cdp-pipe", "--session-pool", "--background-relay"]
)
def test_session_mode_refuses_the_pipe_pool_and_relay_modes(other: str) -> None:
    with pytest.raises(LaunchError):
        parse_args(["--session=1", other], _ENV)


def test_the_default_mode_is_unchanged() -> None:
    flags = _flags()
    assert "--user-data-dir=/tmp/profile" in flags
    assert "--remote-debugging-port=9222" in flags
    assert "--log-net-log=/out/netlog.json" in flags


def test_session_helpers_agree_with_each_other() -> None:
    assert session_profile_dir(7) == "/tmp/profile-7"
    assert session_debug_port(7) == 9229
    assert session_netlog_path(7) == "/out/netlog-7.json"
    with pytest.raises(LaunchError):
        session_debug_port(0)


# --- allocation ------------------------------------------------------------


def test_allocation_is_one_distinct_profile_port_and_netlog_per_session() -> None:
    plans = mp.plan_sessions(10)
    assert [p.n for p in plans] == list(range(1, 11))
    assert [p.debug_port for p in plans] == list(range(9223, 9233))
    assert len({p.profile_dir for p in plans}) == 10
    assert len({p.netlog for p in plans}) == 10
    assert CDP_PORT not in {p.debug_port for p in plans}


def test_allocation_matches_what_the_launcher_will_use() -> None:
    for plan in mp.plan_sessions(5):
        flags = _flags(f"--session={plan.n}")
        assert f"--user-data-dir={plan.profile_dir}" in flags
        assert f"--remote-debugging-port={plan.debug_port}" in flags
        assert f"--log-net-log={plan.netlog}" in flags


def test_allocation_refuses_nothing_to_start_and_more_than_the_range() -> None:
    with pytest.raises(ValueError):
        mp.plan_sessions(0)
    with pytest.raises(LaunchError):
        mp.plan_sessions(100)


# --- timing aggregation ----------------------------------------------------


def test_the_median_of_five_is_the_middle_sample_not_the_mean() -> None:
    timing = mp.aggregate_timings([900.0, 700.0, 5000.0, 800.0, 750.0])
    assert (timing.count, timing.minimum, timing.median, timing.maximum) == (
        5,
        700.0,
        800.0,
        5000.0,
    )


def test_an_even_sample_count_averages_the_two_middle_samples() -> None:
    assert mp.aggregate_timings([1.0, 2.0, 3.0, 10.0]).median == 2.5


def test_no_samples_is_an_error() -> None:
    with pytest.raises(ValueError):
        mp.aggregate_timings([])


def test_a_timing_line_has_counts_and_milliseconds_only() -> None:
    line = mp.format_timing(
        "to-first-render", mp.aggregate_timings([1100.4, 900.0, 1000.0])
    )
    assert line == "start to-first-render n=3 min_ms=900 median_ms=1000 max_ms=1100"


# --- /proc parsing ---------------------------------------------------------


def test_the_parent_pid_survives_a_comm_with_spaces_and_parens() -> None:
    assert mp.parse_ppid("12 (chrome (renderer) x) S 7 12 12 0") == 7
    assert mp.parse_ppid("garbage") is None
    assert mp.parse_ppid("1 (x) S") is None


def test_the_process_tree_is_the_root_and_its_descendants_only() -> None:
    parents = {10: 1, 11: 10, 12: 11, 13: 10, 20: 1, 21: 20, 30: 21}
    assert mp.process_tree(10, parents) == {10, 11, 12, 13}
    assert mp.process_tree(20, parents) == {20, 21, 30}
    assert mp.process_tree(99, parents) == {99}


def test_a_parent_cycle_cannot_loop_the_walk() -> None:
    assert mp.process_tree(1, {1: 2, 2: 1}) == {1, 2}


def test_status_and_rollup_values_are_read_by_exact_key() -> None:
    status = "VmPeak:\t 9 kB\nVmRSS:\t  4096 kB\nRssAnon:\t 1 kB\n"
    assert mp.parse_kib(status, "VmRSS") == 4096
    assert mp.parse_kib(status, "Rss") is None
    assert mp.parse_kib("Pss:   12 kB\n", "Pss") == 12
    assert mp.parse_kib("Pss: lots kB\n", "Pss") is None


def test_pss_is_unknown_when_any_process_hides_it() -> None:
    assert mp.sum_memory([(100, 40), (50, 10)]) == mp.MemorySample(2, 150, 50)
    assert mp.sum_memory([(100, 40), (50, None)]) == mp.MemorySample(2, 150, None)
    assert mp.sum_memory([]) == mp.MemorySample(0, 0, None)


def test_the_memory_line_totals_sessions_and_never_reports_a_guess() -> None:
    samples = [mp.MemorySample(13, 1024 * 100, 1024 * 40)] * 5
    assert mp.format_memory(5, samples, 1024**2 * 300) == (
        "memory sessions=5 processes=65 rss_mib=500.0 pss_mib=200.0 "
        "rss_per_session_mib=100.0 cgroup_mib=300.0"
    )
    hidden = [mp.MemorySample(1, 1024, None)]
    assert "pss_mib=unreadable" in mp.format_memory(1, hidden, None)
    assert "cgroup_mib=unreadable" in mp.format_memory(1, hidden, None)


def test_an_oserror_maps_to_a_closed_token_not_its_message() -> None:
    assert mp.errno_token(PermissionError(13, "secret path text")) == "eacces"
    assert mp.errno_token(OSError()) == "unknown"
    assert "secret" not in mp.errno_token(PermissionError(13, "secret path text"))


def test_a_same_uid_line_is_name_and_outcome() -> None:
    assert mp.same_uid_token("environ", "readable") == "same-uid environ readable"


# --- sandbox check scoped to a tree ---------------------------------------


def _proc(pid: int, *argv: str, ns: str, seccomp: str | None = "2") -> ProcInfo:
    return ProcInfo(
        pid, ("/x/chrome", *argv), {"net": ns, "pid": ns, "user": ns}, seccomp
    )


def test_the_container_wide_check_fails_with_two_browsers_but_each_tree_passes() -> (
    None
):
    a = [_proc(10, ns="host"), _proc(11, "--type=renderer", ns="a", seccomp="2")]
    b = [_proc(20, ns="host"), _proc(21, "--type=renderer", ns="b", seccomp="2")]
    assert evaluate(a + b) == "fail:sandbox-off:browser-process-count"
    assert evaluate(a) == "ok:sandbox-on"
    assert evaluate(b) == "ok:sandbox-on"
