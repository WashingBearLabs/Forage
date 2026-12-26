"""Hermetic tests for ``scripts/transport_soak.py``: no sockets, no processes.

The soak itself is an operator run on a Linux host. Here the fetch and RSS seams
are replaced.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import pytest

from scripts import transport_soak as soak

_REPO_ROOT = Path(__file__).resolve().parent.parent


def test_the_defaults() -> None:
    assert soak.parse_args([]) == (20000, 1000)


def test_sample_every_may_equal_fetches() -> None:
    assert soak.parse_args(["--fetches", "5", "--sample-every", "5"]) == (5, 5)


@pytest.mark.parametrize(
    "argv",
    [
        ["--fetches", "0"],
        ["--fetches", "-1"],
        ["--fetches", "ten"],
        ["--sample-every", "0"],
        ["--sample-every", "1.5"],
        ["--fetches", "10", "--sample-every", "11"],
        ["--fetches", "999"],  # below the default --sample-every
        ["--unknown"],
    ],
)
def test_bad_arguments_exit_two(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert soak.main(argv) == 2
    assert capsys.readouterr().out == "fail:bad-arguments\n"


@pytest.mark.parametrize("platform", ["darwin", "win32"])
def test_other_platforms_exit_two_without_starting_a_server(
    platform: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    @contextmanager
    def never() -> Generator[int]:
        pytest.fail("the server must not start")
        yield 0

    monkeypatch.setattr(soak.sys, "platform", platform)
    monkeypatch.setattr(soak, "server_process", never)
    assert soak.main([]) == 2
    assert capsys.readouterr().out == "fail:unsupported-platform\n"


def test_vmrss_is_read_in_kib() -> None:
    status = "Name:\tpython\nVmPeak:\t  900 kB\nVmRSS:\t  51234 kB\nThreads:\t1\n"
    assert soak.parse_vmrss_kib(status) == 51234


def test_a_status_without_vmrss_is_an_error() -> None:
    with pytest.raises(ValueError, match="VmRSS"):
        soak.parse_vmrss_kib("Name:\tpython\nVmPeak:\t900 kB\n")


@pytest.mark.parametrize(
    ("samples", "expected"),
    [
        ([(1000, 500), (2000, 500), (3000, 500)], 0.0),
        ([(1000, 500), (2000, 510), (3000, 520)], 10.0),
        ([(1000, 520), (2000, 510), (3000, 500)], -10.0),
        ([(1000, 0), (2000, 30), (3000, 30)], 15.0),
    ],
)
def test_slope_is_least_squares_per_thousand_fetches(
    samples: list[tuple[int, int]], expected: float
) -> None:
    assert soak.slope_per_1000(samples) == pytest.approx(expected)


def test_one_sample_has_no_slope() -> None:
    assert math.isnan(soak.slope_per_1000([(1000, 500)]))


def test_the_loop_samples_every_k_and_at_the_end() -> None:
    calls = 0
    lines: list[str] = []

    async def fetch_once() -> None:
        nonlocal calls
        calls += 1

    asyncio.run(
        soak.soak(
            25,
            10,
            fetch_once=fetch_once,
            read_rss=lambda: 100 + calls * 2,
            emit=lines.append,
        )
    )
    assert calls == 25
    assert lines == [
        "rss:10:120",
        "rss:20:140",
        "rss:25:150",
        "slope_kib_per_1000:2000.000",
    ]


def test_ci_never_runs_the_soak() -> None:
    for workflow in (_REPO_ROOT / ".github" / "workflows").iterdir():
        assert "transport_soak" not in workflow.read_text()
