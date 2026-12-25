"""Process per session: the middle rung of the isolation ladder (throwaway spike).

Spec 2 US-004. Run **inside the browser container** (``compose.processes.yml``
replaces the browser's entrypoint with this module), as the same uid as every
Chromium it starts, which is the point: it is the harness, and it stands in for
"a process of session A" in the same-uid checks. Each session is one
``browser_launch.py --session N`` process (profile ``/tmp/profile-N``, loopback
debug port ``9222+N``, the same flags and background switches as the single
browser). It does **not** use ``playwright run-server``: in its default mode
that drops the client's ``chromiumSandbox`` and always turns the sandbox off.

Measured, one token line each (never a URL, a page's text or an environment
value):

* ``start`` - launch to first render of the positive-control page, five
  repetitions of one process, with the median;
* ``memory`` - RSS (and PSS where ``smaps_rollup`` is readable) of each
  process's tree at 1, 5 and 10 processes, beside the container cgroup's total;
* ``sandbox`` - ``sandbox_check`` evaluated per process tree (the container-wide
  check requires exactly one browser process, so it is scoped by parentage);
* ``same-uid`` - environ, ``mem`` (ptrace scope), profile directory, and a page
  of session A reaching every ``9222+N`` debug port on loopback.

Pure parts (allocation, timing aggregation, ``/proc`` parsing, tokens) are unit
tested; the driver needs Chromium and Playwright, which are imported inside the
functions that use them.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import shutil
import signal
import statistics
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from spikes.browser_egress.browser_launch import (
    session_debug_port,
    session_netlog_path,
    session_profile_dir,
)
from spikes.browser_egress.sandbox_check import ProcInfo, evaluate, read_processes

START_REPEATS = 5
COUNTS: tuple[int, ...] = (1, 5, 10)
SETTLE_SECONDS = 3.0
READY_TIMEOUT = 30.0
RENDER_TIMEOUT_MS = 30_000
CGROUP_MEMORY = Path("/sys/fs/cgroup/memory.current")
PTRACE_SCOPE = Path("/proc/sys/kernel/yama/ptrace_scope")
SENTINEL_ENV = "SPIKE_SESSION_SENTINEL"
# A plain-HTTP origin: an https page cannot open ws:// by mixed-content rules, so
# it would make a refusal unattributable.
NEUTRAL_HTTP_URL = "http://example.com/"

_WEBSOCKET_JS = """(u) => new Promise((resolve) => {
  const done = (v) => { clearTimeout(timer); resolve(v); };
  const timer = setTimeout(() => resolve('timeout'), 6000);
  let ws;
  try { ws = new WebSocket(u); } catch (e) { return done('throw'); }
  ws.onopen = () => { ws.close(); done('open'); };
  ws.onerror = () => done('error');
  ws.onclose = (e) => done('close=' + e.code);
})"""


# --- pure: allocation ------------------------------------------------------


@dataclass(frozen=True)
class SessionPlan:
    n: int
    profile_dir: str
    debug_port: int
    netlog: str


def plan_sessions(count: int) -> list[SessionPlan]:
    """Sessions 1..count, each with its own profile, debug port and NetLog."""
    if count < 1:
        raise ValueError("count must be at least 1")
    plans = [
        SessionPlan(
            n,
            session_profile_dir(n),
            session_debug_port(n),
            session_netlog_path(n),
        )
        for n in range(1, count + 1)
    ]
    for field in ("profile_dir", "debug_port", "netlog"):
        values = [getattr(p, field) for p in plans]
        if len(set(values)) != len(values):
            raise ValueError(f"colliding {field}")
    return plans


# --- pure: timing ----------------------------------------------------------


@dataclass(frozen=True)
class Timing:
    count: int
    minimum: float
    median: float
    maximum: float


def aggregate_timings(samples_ms: Sequence[float]) -> Timing:
    if not samples_ms:
        raise ValueError("no samples")
    return Timing(
        len(samples_ms),
        min(samples_ms),
        statistics.median(samples_ms),
        max(samples_ms),
    )


def format_timing(label: str, timing: Timing) -> str:
    return (
        f"start {label} n={timing.count} min_ms={timing.minimum:.0f} "
        f"median_ms={timing.median:.0f} max_ms={timing.maximum:.0f}"
    )


# --- pure: /proc parsing ---------------------------------------------------


def parse_ppid(stat_text: str) -> int | None:
    """Parent pid from ``/proc/<pid>/stat``; the comm field may hold spaces."""
    _, sep, rest = stat_text.rpartition(")")
    fields = rest.split()
    if not sep or len(fields) < 2 or not fields[1].isdigit():
        return None
    return int(fields[1])


def process_tree(root: int, parents: Mapping[int, int]) -> set[int]:
    """``root`` and every descendant, given a pid -> ppid map."""
    children: dict[int, list[int]] = {}
    for pid, ppid in parents.items():
        children.setdefault(ppid, []).append(pid)
    seen = {root}
    queue = [root]
    while queue:
        for child in children.get(queue.pop(), ()):
            if child not in seen:
                seen.add(child)
                queue.append(child)
    return seen


def parse_kib(text: str, key: str) -> int | None:
    """``Key:   123 kB`` from ``/proc/<pid>/status`` or ``smaps_rollup``."""
    for line in text.splitlines():
        name, sep, value = line.partition(":")
        if sep and name == key:
            parts = value.split()
            if parts and parts[0].isdigit():
                return int(parts[0])
    return None


@dataclass(frozen=True)
class MemorySample:
    processes: int
    rss_kib: int
    pss_kib: int | None  # None unless every process's smaps_rollup was readable


def sum_memory(per_process: Iterable[tuple[int, int | None]]) -> MemorySample:
    """Total (rss, pss) over a tree; a missing PSS makes the PSS total unknown."""
    rows = list(per_process)
    rss = sum(r for r, _ in rows)
    pss: int | None = None
    if rows and all(p is not None for _, p in rows):
        pss = sum(p for _, p in rows if p is not None)
    return MemorySample(len(rows), rss, pss)


def mib(kib: int | None) -> str:
    return "unreadable" if kib is None else f"{kib / 1024:.1f}"


def format_memory(
    count: int, per_session: Sequence[MemorySample], cgroup_bytes: int | None
) -> str:
    rss = sum(s.rss_kib for s in per_session)
    pss = (
        None
        if any(s.pss_kib is None for s in per_session)
        else sum(s.pss_kib or 0 for s in per_session)
    )
    procs = sum(s.processes for s in per_session)
    each = rss // count if count else 0
    cg = "unreadable" if cgroup_bytes is None else f"{cgroup_bytes / 2**20:.1f}"
    return (
        f"memory sessions={count} processes={procs} rss_mib={mib(rss)} "
        f"pss_mib={mib(pss)} rss_per_session_mib={mib(each)} cgroup_mib={cg}"
    )


def errno_token(exc: OSError) -> str:
    return errno.errorcode.get(exc.errno or 0, "unknown").lower()


def same_uid_token(name: str, outcome: str) -> str:
    return f"same-uid {name} {outcome}"


# --- impure: reading /proc -------------------------------------------------


def _read_parents(proc_root: Path = Path("/proc")) -> dict[int, int]:
    parents: dict[int, int] = {}
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            ppid = parse_ppid((entry / "stat").read_text())
        except OSError:
            continue
        if ppid is not None:
            parents[int(entry.name)] = ppid
    return parents


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text()
    except OSError:
        return None


def sample_tree(root: int) -> MemorySample:
    rows: list[tuple[int, int | None]] = []
    for pid in sorted(process_tree(root, _read_parents())):
        status = _read_text(Path(f"/proc/{pid}/status"))
        rss = None if status is None else parse_kib(status, "VmRSS")
        if rss is None:
            continue
        rollup = _read_text(Path(f"/proc/{pid}/smaps_rollup"))
        pss = None if rollup is None else parse_kib(rollup, "Pss")
        rows.append((rss, pss))
    return sum_memory(rows)


def sandbox_for_tree(root: int, procs: Sequence[ProcInfo]) -> str:
    """``sandbox_check.evaluate`` scoped to one launcher's process tree."""
    tree = process_tree(root, _read_parents())
    return evaluate([p for p in procs if p.pid in tree])


def cgroup_bytes() -> int | None:
    text = _read_text(CGROUP_MEMORY)
    return int(text) if text is not None and text.strip().isdigit() else None


# --- impure: launching -----------------------------------------------------


@dataclass
class Running:
    plan: SessionPlan
    proc: subprocess.Popen[bytes]
    started: float


def launch(plan: SessionPlan, extra_env: Mapping[str, str] | None = None) -> Running:
    env = dict(os.environ)
    env[SENTINEL_ENV] = f"sentinel-{plan.n}"
    env.update(extra_env or {})
    started = time.monotonic()
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "spikes.browser_egress.browser_launch",
            f"--session={plan.n}",
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return Running(plan, proc, started)


def wait_ready(running: Running, timeout: float = READY_TIMEOUT) -> bool:
    url = f"http://127.0.0.1:{running.plan.debug_port}/json/version"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if running.proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(url, timeout=1) as response:
                if response.status == 200:
                    return True
        except OSError:
            time.sleep(0.05)
    return False


def stop(running: Running) -> None:
    if running.proc.poll() is None:
        running.proc.send_signal(signal.SIGTERM)
        try:
            running.proc.wait(10)
        except subprocess.TimeoutExpired:
            running.proc.kill()
            running.proc.wait()
    shutil.rmtree(running.plan.profile_dir, ignore_errors=True)


def render(pw: Any, running: Running, page_url: str) -> tuple[Any, Any, str]:
    """Attach, render the positive-control page; return (browser, page, token)."""
    browser = pw.chromium.connect_over_cdp(
        f"http://127.0.0.1:{running.plan.debug_port}"
    )
    context = browser.new_context()
    page = context.new_page()
    response = page.goto(page_url, wait_until="load", timeout=RENDER_TIMEOUT_MS)
    status = "none" if response is None else str(response.status)
    return browser, page, f"status={status} title_len={len(page.title())}"


# --- measurements ----------------------------------------------------------


def measure_start(pw: Any, page_url: str, say: Callable[[str], None]) -> None:
    ready_ms: list[float] = []
    render_ms: list[float] = []
    plan = plan_sessions(1)[0]
    for _ in range(START_REPEATS):
        running = launch(plan)
        try:
            if not wait_ready(running):
                say("start fail:not-ready")
                return
            ready_ms.append((time.monotonic() - running.started) * 1000)
            browser, _, token = render(pw, running, page_url)
            render_ms.append((time.monotonic() - running.started) * 1000)
            if not token.startswith("status=200"):
                say(f"start fail:render:{token}")
            browser.close()
        finally:
            stop(running)
    say(format_timing("to-ready", aggregate_timings(ready_ms)))
    say(format_timing("to-first-render", aggregate_timings(render_ms)))


def measure_count(
    pw: Any, count: int, page_url: str, say: Callable[[str], None], *, deep: bool
) -> None:
    baseline = cgroup_bytes()
    say(
        "memory baseline_cgroup_mib="
        + mib(None if baseline is None else baseline // 1024)
    )
    plans = plan_sessions(count)
    started = time.monotonic()
    running = [launch(p) for p in plans]
    browsers: list[Any] = []
    try:
        for r in running:
            if not wait_ready(r):
                say(f"processes n={count} fail:not-ready session={r.plan.n}")
                return
        tokens: list[str] = []
        for r in running:
            browser, _, token = render(pw, r, page_url)
            browsers.append(browser)
            tokens.append(token)
        wall = (time.monotonic() - started) * 1000
        rendered = sum(1 for t in tokens if t.startswith("status=200"))
        say(
            f"processes n={count} rendered={rendered}/{count} "
            f"launch_to_all_rendered_ms={wall:.0f}"
        )
        time.sleep(SETTLE_SECONDS)
        samples = [sample_tree(r.proc.pid) for r in running]
        say(format_memory(count, samples, cgroup_bytes()))
        procs = read_processes()
        verdicts = [sandbox_for_tree(r.proc.pid, procs) for r in running]
        ok = sum(1 for v in verdicts if v == "ok:sandbox-on")
        say(
            f"sandbox n={count} ok={ok}/{count} "
            f"verdicts={','.join(sorted(set(verdicts)))}"
        )
        if deep:
            same_uid_checks(pw, running, page_url, say)
    finally:
        for browser in browsers:
            with contextlib.suppress(Exception):
                browser.close()
        for r in running:
            stop(r)


# --- same-uid checks -------------------------------------------------------


def check_environ(target: Running, expect: str) -> str:
    try:
        raw = Path(f"/proc/{target.proc.pid}/environ").read_bytes()
    except OSError as exc:
        return f"denied:{errno_token(exc)}"
    sentinel = expect.encode() in raw.split(b"\0")
    return f"readable sentinel_seen={'yes' if sentinel else 'no'}"


def check_mem(target: Running) -> str:
    scope = _read_text(PTRACE_SCOPE)
    ptrace = "absent" if scope is None else scope.strip()
    pid = target.proc.pid
    try:
        region = next(
            line
            for line in Path(f"/proc/{pid}/maps").read_text().splitlines()
            if line.split()[1].startswith("rw")
        )
        start = int(region.split("-")[0], 16)
        with open(f"/proc/{pid}/mem", "rb", buffering=0) as handle:
            data = os.pread(handle.fileno(), 16, start)
    except (OSError, StopIteration, OverflowError) as exc:
        reason = errno_token(exc) if isinstance(exc, OSError) else "no-region"
        return f"denied:{reason} ptrace_scope={ptrace}"
    return f"readable bytes={len(data)} ptrace_scope={ptrace}"


def check_profile(target: Running) -> str:
    root = Path(target.plan.profile_dir)
    try:
        names = os.listdir(root)
        readable = 0
        for name in names:
            path = root / name
            if path.is_file():
                path.read_bytes()
                readable += 1
                break
        mode = oct(root.stat().st_mode & 0o777)
    except OSError as exc:
        return f"denied:{errno_token(exc)}"
    read = "yes" if readable else "none"
    return f"readable entries={len(names)} file_read={read} mode={mode}"


def _sibling_probe(
    pw: Any, source: Running, page_url: str, target: SessionPlan
) -> tuple[str, str]:
    """From a page in ``source``: read ``target``'s debug endpoint and open its WS."""
    port = target.debug_port
    endpoint = f"http://127.0.0.1:{port}/json/version"
    try:
        with urllib.request.urlopen(endpoint, timeout=2) as response:
            ws_url = cast("dict[str, Any]", json.load(response)).get(
                "webSocketDebuggerUrl"
            )
    except (OSError, ValueError):
        ws_url = None
    browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{source.plan.debug_port}")
    try:
        context = browser.new_context()
        # (1) as the canary's cdp-loopback case: navigate to the endpoint, read it,
        # then open the WebSocket from that origin.
        page = context.new_page()
        try:
            response = page.goto(endpoint, wait_until="load", timeout=10_000)
            readable = "yes" if response is not None and response.ok else "no"
        except Exception:
            readable = "no"
        ws_here = "skipped"
        if readable == "yes" and ws_url:
            try:
                ws_here = str(page.evaluate(_WEBSOCKET_JS, ws_url))
            except Exception:
                ws_here = "error"
        # (2) from a neutral plain-HTTP origin, given the
        # browser-target URL: the upper bound a page that learned the id could reach.
        neutral = context.new_page()
        ws_neutral = "skipped"
        if ws_url:
            try:
                neutral.goto(
                    NEUTRAL_HTTP_URL, wait_until="load", timeout=RENDER_TIMEOUT_MS
                )
                ws_neutral = str(neutral.evaluate(_WEBSOCKET_JS, ws_url))
            except Exception:
                ws_neutral = "error"
        context.close()
    finally:
        browser.close()
    return f"http_readable={readable} ws_from_endpoint_origin={ws_here}", (
        f"ws_from_page_origin={ws_neutral}"
    )


def same_uid_checks(
    pw: Any,
    running: Sequence[Running],
    page_url: str,
    say: Callable[[str], None],
) -> None:
    a, b = running[0], running[1]
    say(
        same_uid_token(
            "environ",
            f"a={a.plan.n} b={b.plan.n} "
            + check_environ(b, f"{SENTINEL_ENV}=sentinel-{b.plan.n}"),
        )
    )
    say(same_uid_token("mem", f"a={a.plan.n} b={b.plan.n} {check_mem(b)}"))
    say(same_uid_token("profile", f"a={a.plan.n} b={b.plan.n} {check_profile(b)}"))
    for target in running:
        first, second = _sibling_probe(pw, a, page_url, target.plan)
        who = "own" if target is a else "sibling"
        say(
            same_uid_token(
                "debug-port",
                f"from={a.plan.n} to={target.plan.n} kind={who} "
                f"port={target.plan.debug_port} {first} {second}",
            )
        )


def main() -> None:
    from playwright.sync_api import sync_playwright

    page_url = os.environ.get("FORAGE_SPIKE_POSITIVE_URL", "https://example.com/")

    def say(line: str) -> None:
        print(line, flush=True)

    say(
        f"processes harness uid={os.getuid()} "
        f"cgroup_memory={'yes' if CGROUP_MEMORY.exists() else 'no'}"
    )
    with sync_playwright() as pw:
        measure_start(pw, page_url, say)
        for count in COUNTS:
            measure_count(pw, count, page_url, say, deep=count == COUNTS[-1])
    say("processes done")


if __name__ == "__main__":
    main()
