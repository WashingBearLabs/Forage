"""Context-per-session controller for the browser-control spike (throwaway).

Spec 2 US-001. A CLI the harness runs inside the ``controller`` service. It
**connects out** to the long-lived Chromium over CDP (``FORAGE_SPIKE_CDP_URL``,
an IP literal: the browser's control-network IP in topology A, the client-side
relay in front of ``cdp.sock`` in B) and binds no listening socket of its own;
``sockets`` lines record what the controller's network namespace listens on.

Modes (``controller.py <mode> [--count=N] [--hold-seconds=S]``):

* ``render`` - N renders, each in a fresh context: create, open, navigate,
  ``locator("body").aria_snapshot()``, close. Prints the text **length** and
  timings, never the text;
* ``isolation`` - cookies / ``localStorage`` / ``sessionStorage`` from one
  context are absent from the next and from a concurrent one; a popup stays in
  its opener's context;
* ``crash`` - prints ``crash ready`` while a page is loading, waits for the
  harness to kill the renderers, closes the context and checks the next one
  starts clean;
* ``hold`` - holds N contexts with a page each for S seconds (memory sampling);
* ``footprint`` - the controller's resident memory and the installed size of
  the Playwright client.

Playwright is imported inside the functions that drive it, so the pure parts
(argument handling, result shaping, timing aggregation, the context bound)
import without it.
"""

from __future__ import annotations

import ipaddress
import os
import statistics
import sys
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from playwright.sync_api import Browser, BrowserContext

MAX_CONTEXTS = 10
MODES = ("render", "isolation", "crash", "hold", "footprint")
DEFAULT_POSITIVE_URL = "https://example.com/"
NAV_TIMEOUT_MS = 30_000


class ControllerError(Exception):
    """Bad arguments or configuration. Carries no environment text."""


@dataclass(frozen=True)
class Options:
    mode: str
    count: int = 1
    hold_seconds: float = 20.0


def parse_args(argv: Sequence[str]) -> Options:
    if not argv or argv[0] not in MODES:
        raise ControllerError("usage: controller " + "|".join(MODES) + " [--count=N]")
    count = 1
    hold = 20.0
    for arg in argv[1:]:
        name, sep, value = arg.partition("=")
        if name == "--count" and sep and value.isdigit():
            count = int(value)
        elif name == "--hold-seconds" and sep:
            try:
                hold = float(value)
            except ValueError:
                raise ControllerError("bad --hold-seconds") from None
            if not 0 < hold <= 600:
                raise ControllerError("bad --hold-seconds")
        else:
            raise ControllerError("unknown argument")
    if not 1 <= count <= 100:
        raise ControllerError("--count must be 1..100")
    if argv[0] == "hold" and count > MAX_CONTEXTS:
        raise ControllerError("hold: at most 10 contexts")
    return Options(mode=argv[0], count=count, hold_seconds=hold)


def validate_cdp_url(raw: str | None) -> str:
    """``http://<ip>:<port>`` or ``ws://<ip>:<port>/...``: connect by IP."""
    if not raw:
        raise ControllerError("FORAGE_SPIKE_CDP_URL is required")
    parts = urlsplit(raw)
    if parts.scheme not in ("http", "ws") or parts.hostname is None:
        raise ControllerError("CDP URL must be http:// or ws:// with an IP literal")
    try:
        port = parts.port
        ipaddress.ip_address(parts.hostname)
    except ValueError:
        raise ControllerError("CDP URL host must be an IP literal") from None
    if port is None:
        raise ControllerError("CDP URL needs a port")
    return raw


class ContextBound:
    """At most ``limit`` open contexts; opening one more raises."""

    def __init__(self, limit: int = MAX_CONTEXTS) -> None:
        self.limit = limit
        self.open = 0

    def acquire(self) -> None:
        if self.open >= self.limit:
            raise ControllerError("context bound reached")
        self.open += 1

    def release(self) -> None:
        if self.open <= 0:
            raise ControllerError("release without acquire")
        self.open -= 1


@dataclass(frozen=True)
class RenderResult:
    status: int | None
    text_len: int
    ctx_create_ms: float
    render_ms: float


def shape_render(
    status: int | None, text: str, ctx_create_s: float, render_s: float
) -> RenderResult:
    """Keep the text's length only: page text never leaves this function."""
    return RenderResult(
        status=status,
        text_len=len(text),
        ctx_create_ms=round(ctx_create_s * 1000, 1),
        render_ms=round(render_s * 1000, 1),
    )


def format_render(n: int, r: RenderResult) -> str:
    status = "none" if r.status is None else str(r.status)
    return (
        f"render n={n} status={status} text_len={r.text_len} "
        f"ctx_create_ms={r.ctx_create_ms} render_ms={r.render_ms}"
    )


def summarize(results: Sequence[RenderResult]) -> str:
    """Median of the timings (the spec's "median of 10")."""
    if not results:
        return "render-summary count=0"
    lens = sorted({r.text_len for r in results})
    renders = [r.render_ms for r in results]
    creates = [r.ctx_create_ms for r in results]
    return (
        f"render-summary count={len(results)} "
        f"text_len={'/'.join(str(n) for n in lens)} "
        f"ctx_create_ms_median={statistics.median(creates):.1f} "
        f"render_ms_median={statistics.median(renders):.1f} "
        f"render_ms_max={max(renders):.1f}"
    )


def yes_no(value: bool) -> str:
    return "yes" if value else "no"


# --- listening sockets -----------------------------------------------------

_TCP_LISTEN = "0A"


def parse_proc_net(text: str, proto: str) -> list[tuple[str, str, str]]:
    """``(proto, local ip:port, inode)`` for listening TCP / bound UDP sockets."""
    out: list[tuple[str, str, str]] = []
    for line in text.splitlines()[1:]:
        fields = line.split()
        if len(fields) < 10:
            continue
        local, state, inode = fields[1], fields[3], fields[9]
        if proto.startswith("tcp") and state != _TCP_LISTEN:
            continue
        out.append((proto[:3], _decode_addr(local), inode))
    return out


def _decode_addr(hex_addr: str) -> str:
    ip_hex, _, port_hex = hex_addr.partition(":")
    raw = bytes.fromhex(ip_hex)
    if len(raw) == 4:
        ip = str(ipaddress.IPv4Address(raw[::-1]))
        return f"{ip}:{int(port_hex, 16)}"
    words = b"".join(raw[i : i + 4][::-1] for i in range(0, 16, 4))
    return f"[{ipaddress.IPv6Address(words)}]:{int(port_hex, 16)}"


def socket_owners(proc: Path) -> dict[str, tuple[int, str]]:
    """``inode -> (pid, comm)`` for every socket fd this process can read."""
    owners: dict[str, tuple[int, str]] = {}
    for pid_dir in proc.iterdir():
        if not pid_dir.name.isdigit():
            continue
        try:
            comm = (pid_dir / "comm").read_text().strip()
            for fd in (pid_dir / "fd").iterdir():
                target = os.readlink(fd)
                if target.startswith("socket:["):
                    owners[target[8:-1]] = (int(pid_dir.name), comm)
        except OSError:
            continue
    return owners


def socket_lines(
    sockets: Iterable[tuple[str, str, str]],
    owners: Mapping[str, tuple[int, str]],
    own_pid: int,
) -> list[str]:
    mine: list[str] = []
    other: list[str] = []
    for proto, addr, inode in sockets:
        pid, comm = owners.get(inode, (-1, "unknown"))
        if pid == own_pid:
            mine.append(f"{proto}:{addr}")
        else:
            owner = "docker-embedded-dns" if addr.startswith("127.0.0.11:") else comm
            other.append(f"sockets other={proto}:{addr} owner={owner}")
    head = "sockets controller=" + (",".join(mine) if mine else "none")
    return [head, *other]


def listening_sockets(proc: Path = Path("/proc")) -> list[str]:
    sockets: list[tuple[str, str, str]] = []
    for proto in ("tcp", "tcp6", "udp", "udp6"):
        try:
            sockets += parse_proc_net((proc / "net" / proto).read_text(), proto)
        except OSError:
            continue
    return socket_lines(sockets, socket_owners(proc), os.getpid())


# --- footprint -------------------------------------------------------------


def rss_kib(status_text: str) -> int | None:
    for line in status_text.splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1])
    return None


def tree_bytes(root: Path) -> int:
    return sum(p.stat().st_size for p in root.rglob("*") if p.is_file())


def footprint_lines() -> list[str]:
    import playwright

    pkg = Path(playwright.__file__).parent
    rss = rss_kib(Path("/proc/self/status").read_text())
    return [
        f"footprint controller_rss_kib={rss}",
        f"footprint playwright_package_bytes={tree_bytes(pkg)}",
        f"footprint playwright_driver_bytes={tree_bytes(pkg / 'driver')}",
    ]


# --- live modes (Playwright imported inside) -------------------------------

_SET_STATE_JS = """() => {
  document.cookie = "spike_marker=1; path=/";
  localStorage.setItem("spike_marker", "1");
  sessionStorage.setItem("spike_marker", "1");
}"""
_READ_STATE_JS = """() => [
  document.cookie.includes("spike_marker"),
  localStorage.getItem("spike_marker") !== null,
  sessionStorage.getItem("spike_marker") !== null,
]"""


class Controller:
    def __init__(self, browser: Browser, page_url: str) -> None:
        self.browser = browser
        self.page_url = page_url
        self.bound = ContextBound()

    def new_context(self) -> BrowserContext:
        self.bound.acquire()
        try:
            return self.browser.new_context()
        except Exception:
            self.bound.release()
            raise

    def close_context(self, context: BrowserContext) -> None:
        try:
            context.close()
        finally:
            self.bound.release()

    def render_once(self) -> RenderResult:
        t0 = time.perf_counter()
        context = self.new_context()
        t1 = time.perf_counter()
        try:
            page = context.new_page()
            response = page.goto(
                self.page_url, wait_until="load", timeout=NAV_TIMEOUT_MS
            )
            text = page.locator("body").aria_snapshot()
            t2 = time.perf_counter()
        finally:
            self.close_context(context)
        return shape_render(
            response.status if response is not None else None, text, t1 - t0, t2 - t1
        )

    def read_state(self, context: BrowserContext) -> list[bool]:
        page = context.new_page()
        page.goto(self.page_url, wait_until="load", timeout=NAV_TIMEOUT_MS)
        return [bool(v) for v in page.evaluate(_READ_STATE_JS)]

    def isolation(self) -> list[str]:
        first = self.new_context()
        page = first.new_page()
        page.goto(self.page_url, wait_until="load", timeout=NAV_TIMEOUT_MS)
        page.evaluate(_SET_STATE_JS)
        concurrent = self.new_context()
        in_concurrent = self.read_state(concurrent)
        with page.expect_popup() as popup_info:
            page.evaluate("(u) => { window.open(u); }", self.page_url)
        popup = popup_info.value
        popup_in_opener = popup.context == first and popup in first.pages
        popup_in_other = popup in concurrent.pages
        self.close_context(concurrent)
        self.close_context(first)
        following = self.new_context()
        cookie, local, session = self.read_state(following)
        self.close_context(following)
        clean = not (cookie or local or session or any(in_concurrent))
        line = (
            f"isolation cookie_in_next={yes_no(cookie)} "
            f"local_storage_in_next={yes_no(local)} "
            f"session_storage_in_next={yes_no(session)} "
            f"cookie_in_concurrent={yes_no(in_concurrent[0])} "
            f"popup_in_opener_context={yes_no(popup_in_opener)} "
            f"popup_in_other_context={yes_no(popup_in_other)}"
        )
        ok = clean and popup_in_opener and not popup_in_other
        return [line, "ok:isolation" if ok else "fail:isolation"]

    def crash(self, wait_s: float = 60.0) -> list[str]:
        from playwright.sync_api import Error

        context = self.new_context()
        page = context.new_page()
        page.goto(self.page_url, wait_until="load", timeout=NAV_TIMEOUT_MS)
        page.evaluate(_SET_STATE_JS)
        crashed: list[bool] = []
        page.on("crash", lambda _p: crashed.append(True))
        # Keep the renderer busy so the kill lands mid-render.
        page.evaluate("() => { setInterval(() => { document.body.append('.') }, 5) }")
        print("crash ready", flush=True)
        deadline = time.monotonic() + wait_s
        while not crashed and time.monotonic() < deadline:
            try:
                page.wait_for_timeout(200)
            except Error:
                # A crashed page refuses further calls; the event says why.
                crashed.append(True)
        self.close_context(context)
        closed = context not in self.browser.contexts
        after = len(self.browser.contexts)
        following = self.new_context()
        status = None
        cookie = local = False
        try:
            p2 = following.new_page()
            response = p2.goto(self.page_url, wait_until="load", timeout=NAV_TIMEOUT_MS)
            status = response.status if response is not None else None
            cookie, local, _ = (bool(v) for v in p2.evaluate(_READ_STATE_JS))
        finally:
            self.close_context(following)
        line = (
            f"crash event={yes_no(bool(crashed))} closed={yes_no(closed)} "
            f"contexts_after_close={after} next_status={status} "
            f"next_cookie={yes_no(cookie)} next_local_storage={yes_no(local)}"
        )
        ok = bool(crashed) and closed and status == 200 and not (cookie or local)
        return [line, "ok:crash" if ok else "fail:crash"]

    def hold(self, count: int, seconds: float) -> list[str]:
        contexts = [self.new_context() for _ in range(count)]
        for context in contexts:
            context.new_page().goto(
                self.page_url, wait_until="load", timeout=NAV_TIMEOUT_MS
            )
        rss = rss_kib(Path("/proc/self/status").read_text())
        print(f"hold ready contexts={count} controller_rss_kib={rss}", flush=True)
        time.sleep(seconds)
        for context in contexts:
            self.close_context(context)
        return [f"hold done contexts={count}"]


def versions_line(browser: Browser) -> str:
    from importlib.metadata import version

    arch = os.uname().machine
    py = ".".join(str(v) for v in sys.version_info[:3])
    return (
        f"versions playwright={version('playwright')} "
        f"browser={browser.version} arch={arch} python={py}"
    )


def run(opts: Options, cdp_url: str, page_url: str) -> list[str]:
    if opts.mode == "footprint":
        return footprint_lines()
    from playwright.sync_api import sync_playwright

    out: list[str] = []
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(cdp_url)
        try:
            print(versions_line(browser), flush=True)
            for line in listening_sockets():
                print(line, flush=True)
            ctl = Controller(browser, page_url)
            if opts.mode == "render":
                results: list[RenderResult] = []
                for n in range(1, opts.count + 1):
                    results.append(ctl.render_once())
                    print(format_render(n, results[-1]), flush=True)
                out.append(summarize(results))
            elif opts.mode == "isolation":
                out += ctl.isolation()
            elif opts.mode == "crash":
                out += ctl.crash()
            else:
                out += ctl.hold(opts.count, opts.hold_seconds)
        finally:
            browser.close()
    return out


def main() -> None:
    try:
        opts = parse_args(sys.argv[1:])
        cdp_url = (
            ""
            if opts.mode == "footprint"
            else validate_cdp_url(os.environ.get("FORAGE_SPIKE_CDP_URL"))
        )
    except ControllerError as exc:
        print(f"controller: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    page_url = os.environ.get("FORAGE_SPIKE_POSITIVE_URL", DEFAULT_POSITIVE_URL)
    for line in run(opts, cdp_url, page_url):
        print(line, flush=True)


if __name__ == "__main__":
    main()
