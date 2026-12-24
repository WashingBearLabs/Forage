"""Launcher flag lists, sandbox check, CDP forwarder and attach smoke (spike US-003).

test_mapping:
  spikes/browser_egress/browser_launch.py:
    tests/spike_browser_egress/test_browser_launch.py
  spikes/browser_egress/sandbox_check.py:
    tests/spike_browser_egress/test_browser_launch.py
  spikes/browser_egress/cdp_forwarder.py:
    tests/spike_browser_egress/test_browser_launch.py
  spikes/browser_egress/attach_smoke.py:
    tests/spike_browser_egress/test_browser_launch.py
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

from spikes.browser_egress import attach_smoke, browser_launch, cdp_forwarder
from spikes.browser_egress.browser_launch import (
    NEGATIVE_CONTROL_MODE,
    NEGATIVE_CONTROL_SWITCH,
    PLAYWRIGHT_DEFAULT_SWITCHES,
    LaunchError,
    LaunchOptions,
    build_flags,
    parse_args,
)
from spikes.browser_egress.sandbox_check import ProcInfo, evaluate, parse_cmdline

_REPO_ROOT = Path(__file__).resolve().parents[2]
_PROXY = "http://172.30.10.2:3128"
_ENV = {"FORAGE_SPIKE_PROXY": _PROXY}
_BASE = [
    "--headless=new",
    "--user-data-dir=/tmp/profile",
    "--remote-debugging-port=9222",
]
_FLAGS_ON = [
    f"--proxy-server={_PROXY}",
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--disable-quic",
]
_NETLOG = "--log-net-log=/out/netlog.json"
_DEFAULTS = list(PLAYWRIGHT_DEFAULT_SWITCHES)


def _flags(*argv: str) -> list[str]:
    return build_flags(parse_args(list(argv), _ENV))


# ---------------------------------------------------------------------------
# Mode flag lists
# ---------------------------------------------------------------------------


def test_the_default_mode_flag_list_is_exact() -> None:
    assert _flags() == [*_BASE, *_FLAGS_ON, _NETLOG, *_DEFAULTS]


def test_flags_off_omits_proxy_webrtc_and_quic() -> None:
    assert _flags("--flags-off") == [*_BASE, _NETLOG, *_DEFAULTS]


def test_force_quic_adds_the_quic_origin_and_a_resolver_mapping() -> None:
    assert _flags("--flags-off", "--force-quic=quic.example") == [
        *_BASE,
        "--origin-to-force-quic-on=quic.example:443",
        "--host-resolver-rules=MAP quic.example 9.9.9.9",
        _NETLOG,
        *_DEFAULTS,
    ]
    assert (
        _flags(
            "--flags-off", "--force-quic=quic.example", "--force-quic-ip=203.0.113.7"
        )[4]
        == "--host-resolver-rules=MAP quic.example 203.0.113.7"
    )


def test_force_quic_requires_flags_off_and_a_bare_host() -> None:
    with pytest.raises(LaunchError):
        parse_args(["--force-quic=quic.example"], _ENV)
    for bad in ("", "a:443", "a b", "a,b"):
        with pytest.raises(LaunchError):
            parse_args(["--flags-off", f"--force-quic={bad}"], _ENV)


def test_the_negative_control_adds_only_the_sandbox_off_switch() -> None:
    assert _flags(NEGATIVE_CONTROL_MODE) == [*_flags(), NEGATIVE_CONTROL_SWITCH]


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--flags-off"],
        ["--flags-off", "--force-quic=quic.example"],
        [NEGATIVE_CONTROL_MODE],
    ],
)
def test_every_mode_carries_the_playwright_defaults_and_nothing_forbidden(
    argv: list[str],
) -> None:
    flags = _flags(*argv)
    start = flags.index(_DEFAULTS[0])
    assert flags[start : start + len(_DEFAULTS)] == _DEFAULTS
    assert not any(f.startswith("--remote-allow-origins") for f in flags)
    assert not any(f.startswith("--remote-debugging-address") for f in flags)
    assert not any(
        "IncludeSensitive" in f or "net-log-capture-mode" in f for f in flags
    )
    assert (NEGATIVE_CONTROL_SWITCH in flags) == (NEGATIVE_CONTROL_MODE in argv)


def test_unknown_arguments_and_a_missing_proxy_are_refused() -> None:
    with pytest.raises(LaunchError):
        parse_args(["--whatever"], _ENV)
    with pytest.raises(LaunchError):
        parse_args([], {})
    assert parse_args(["--flags-off"], {}) == LaunchOptions(proxy=None, flags_off=True)


def _playwright_switches_from_installed_package() -> list[str]:
    spec = importlib.util.find_spec("playwright")
    if spec is None or spec.origin is None:
        pytest.skip("playwright (spike group) is not installed")
    bundle = Path(spec.origin).parent / "driver/package/lib/coreBundle.js"
    text = bundle.read_text()

    def literals(start: str) -> list[str]:
        body = text[text.index(start) :]
        body = body[: body.index("].filter(Boolean)")]
        found: list[str] = []
        for line in body.splitlines()[1:]:
            code = line.split("//", 1)[0] if not line.strip().startswith("//") else ""
            code = re.sub(r'\.join\("[^"]*"\)', "", code)
            found += [s for s in re.findall(r'"([^"]*)"', code) if s]
        return found

    disabled = literals("disabledFeatures = [")
    enabled = literals("enabledFeatures = () => [")
    switches: list[str] = []
    for item in literals("chromiumSwitches = (options) => ["):
        if item == "--disable-features=":
            item += ",".join(disabled)
        elif item == "--enable-features=":
            item += ",".join(enabled)
        switches.append(item)
    return switches


def test_the_default_list_equals_the_pinned_playwright_chromium_switches() -> None:
    assert list(PLAYWRIGHT_DEFAULT_SWITCHES) == (
        _playwright_switches_from_installed_package()
    )


# ---------------------------------------------------------------------------
# The sandbox-off switch is spelled once in spikes/
# ---------------------------------------------------------------------------

_SWITCH_RE = re.compile(r"--no-sandbox(?![-\w])")


def test_the_sandbox_off_switch_appears_only_in_the_negative_control_constant() -> None:
    hits: list[tuple[str, str]] = []
    for path in sorted((_REPO_ROOT / "spikes").rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts or path.suffix == ".pyc":
            continue
        for line in path.read_text(errors="replace").splitlines():
            if _SWITCH_RE.search(line):
                hits.append((path.relative_to(_REPO_ROOT).as_posix(), line.strip()))
    assert hits == [
        (
            "spikes/browser_egress/browser_launch.py",
            'NEGATIVE_CONTROL_SWITCH = "--no-sandbox"',
        )
    ]


# ---------------------------------------------------------------------------
# sandbox_check
# ---------------------------------------------------------------------------

_CHROME = "/ms-playwright/chromium-1260/chrome-linux-arm64/chrome"
_HOST_NS = {"net": "net:[1]", "pid": "pid:[2]", "user": "user:[3]"}
_SANDBOX_NS = {"net": "net:[11]", "pid": "pid:[12]", "user": "user:[13]"}


def _browser(*extra: str) -> ProcInfo:
    return ProcInfo(7, (_CHROME, "--headless=new", *extra), dict(_HOST_NS), "2")


def _renderer(ns: dict[str, str] | None = None, seccomp: str = "2") -> ProcInfo:
    return ProcInfo(105, (_CHROME, "--type=renderer"), dict(ns or _SANDBOX_NS), seccomp)


def _others() -> list[ProcInfo]:
    return [
        ProcInfo(1, ("/sbin/docker-init", "--"), dict(_HOST_NS), "2"),
        ProcInfo(42, (_CHROME, "--type=gpu-process"), dict(_HOST_NS), "2"),
    ]


def test_a_sandboxed_launch_is_ok() -> None:
    assert evaluate([*_others(), _browser(), _renderer()]) == "ok:sandbox-on"


def test_the_switch_anywhere_fails() -> None:
    procs = [_browser(NEGATIVE_CONTROL_SWITCH), _renderer()]
    assert evaluate(procs) == "fail:sandbox-off:switch-present"


def test_no_renderer_fails() -> None:
    assert evaluate([*_others(), _browser()]) == "fail:sandbox-off:no-renderer"


def test_no_chromium_or_two_browsers_fail() -> None:
    assert evaluate(_others()[:1]) == "fail:sandbox-off:no-chromium"
    procs = [_browser(), _browser(), _renderer()]
    assert evaluate(procs) == "fail:sandbox-off:browser-process-count"


@pytest.mark.parametrize("ns", ["net", "pid", "user"])
def test_each_shared_namespace_fails(ns: str) -> None:
    shared = {**_SANDBOX_NS, ns: _HOST_NS[ns]}
    procs = [_browser(), _renderer(), _renderer(shared)]
    assert evaluate(procs) == f"fail:sandbox-off:shared-{ns}-namespace"


def test_the_negative_control_shape_fails_even_without_the_switch() -> None:
    procs = [_browser(), _renderer(dict(_HOST_NS))]
    assert evaluate(procs).startswith("fail:sandbox-off:")


def test_a_renderer_without_seccomp_mode_two_fails() -> None:
    procs = [_browser(), _renderer(seccomp="0")]
    assert evaluate(procs) == "fail:sandbox-off:seccomp"


def test_cmdline_parsing_handles_nul_and_rewritten_forms() -> None:
    assert parse_cmdline(b"/x/chrome\0--headless=new\0") == (
        "/x/chrome",
        "--headless=new",
    )
    assert parse_cmdline(b"/x/chrome --type=renderer --lang=en") == (
        "/x/chrome",
        "--type=renderer",
        "--lang=en",
    )
    assert parse_cmdline(b"") == ()


# ---------------------------------------------------------------------------
# CDP forwarder and attach smoke
# ---------------------------------------------------------------------------


def test_the_forwarder_binds_only_a_specific_non_loopback_ip() -> None:
    assert cdp_forwarder.validate_bind("172.30.20.10:9222") == ("172.30.20.10", 9222)
    for bad in (
        None,
        "",
        "0.0.0.0:9222",
        "[::]:9222",
        "127.0.0.1:9222",
        "[::1]:9222",
        "browser:9222",
        "172.30.20.10",
        "172.30.20.10:0",
        "172.30.20.10:99999",
    ):
        with pytest.raises(cdp_forwarder.BindError):
            cdp_forwarder.validate_bind(bad)


def test_the_forwarder_upstream_is_chromium_loopback_port() -> None:
    assert cdp_forwarder.UPSTREAM == ("127.0.0.1", browser_launch.CDP_PORT)


def test_the_smoke_connects_by_ip_literal_only() -> None:
    url = "http://172.30.20.10:9222"
    assert attach_smoke.validate_cdp_url(url) == url
    for bad in (
        None,
        "",
        "http://browser:9222",
        "ws://172.30.20.10:9222",
        "http://172.30.20.10",
    ):
        with pytest.raises(attach_smoke.SmokeError):
            attach_smoke.validate_cdp_url(bad)


def test_the_smoke_prints_status_and_title_length_only() -> None:
    assert attach_smoke.format_result(200, "Example Domain") == (
        "attach status=200 title_len=14"
    )
    assert attach_smoke.format_result(None, "") == "attach status=none title_len=0"
