"""Chromium sandbox check, run inside the browser container (throwaway spike).

Prints exactly one line: ``ok:sandbox-on`` or ``fail:sandbox-off:<reason>``.
``ok`` requires all of:

* no live Chromium process carries the sandbox-off switch in its cmdline;
* exactly one browser process (a Chromium process with no ``--type=``);
* at least one renderer (``--type=renderer``);
* every renderer's ``net``, ``pid`` and ``user`` namespace links differ from
  the browser process's;
* every renderer shows ``Seccomp: 2`` in ``/proc/<pid>/status``.

The sandbox negative control (``browser_launch.py --no-sandbox-negative-control``)
must produce ``fail:sandbox-off``.
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from spikes.browser_egress.browser_launch import NEGATIVE_CONTROL_SWITCH

NAMESPACES: tuple[str, ...] = ("net", "pid", "user")


@dataclass(frozen=True)
class ProcInfo:
    pid: int
    argv: tuple[str, ...]
    namespaces: dict[str, str]
    seccomp: str | None


def is_chromium(argv: tuple[str, ...]) -> bool:
    return bool(argv) and os.path.basename(argv[0]) == "chrome"


def _proc_type(argv: tuple[str, ...]) -> str | None:
    for arg in argv[1:]:
        if arg.startswith("--type="):
            return arg.partition("=")[2]
    return None


def evaluate(procs: Iterable[ProcInfo]) -> str:
    chromium = [p for p in procs if is_chromium(p.argv)]
    if not chromium:
        return "fail:sandbox-off:no-chromium"
    if any(NEGATIVE_CONTROL_SWITCH in p.argv[1:] for p in chromium):
        return "fail:sandbox-off:switch-present"
    browsers = [p for p in chromium if _proc_type(p.argv) is None]
    if len(browsers) != 1:
        return "fail:sandbox-off:browser-process-count"
    browser = browsers[0]
    renderers = [p for p in chromium if _proc_type(p.argv) == "renderer"]
    if not renderers:
        return "fail:sandbox-off:no-renderer"
    for renderer in renderers:
        for ns in NAMESPACES:
            mine = renderer.namespaces.get(ns)
            if mine is None or browser.namespaces.get(ns) in (None, mine):
                return f"fail:sandbox-off:shared-{ns}-namespace"
        if renderer.seccomp != "2":
            return "fail:sandbox-off:seccomp"
    return "ok:sandbox-on"


def parse_cmdline(raw: bytes) -> tuple[str, ...]:
    """NUL-separated argv; Chromium's children rewrite theirs into one spaced string."""
    argv = tuple(a.decode(errors="replace") for a in raw.split(b"\0") if a)
    if len(argv) == 1:
        argv = tuple(argv[0].split())
    return argv


def _read_proc(pid_dir: Path) -> ProcInfo | None:
    try:
        raw = (pid_dir / "cmdline").read_bytes()
        argv = parse_cmdline(raw)
        namespaces = {ns: os.readlink(pid_dir / "ns" / ns) for ns in NAMESPACES}
        seccomp = None
        for line in (pid_dir / "status").read_text().splitlines():
            if line.startswith("Seccomp:"):
                seccomp = line.partition(":")[2].strip()
    except OSError:
        return None  # the process exited, or is not ours to read
    return ProcInfo(int(pid_dir.name), argv, namespaces, seccomp)


def read_processes(proc_root: Path = Path("/proc")) -> list[ProcInfo]:
    procs: list[ProcInfo] = []
    for pid_dir in proc_root.iterdir():
        if pid_dir.name.isdigit() and (info := _read_proc(pid_dir)) is not None:
            procs.append(info)
    return procs


def main() -> None:
    print(evaluate(read_processes()))


if __name__ == "__main__":
    main()
