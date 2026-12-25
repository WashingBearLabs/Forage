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

Spec 2 US-002 (per-session proxy credentials; needs ``FORAGE_SPIKE_SESSION_PROXY``,
``FORAGE_SPIKE_REGISTRY_SOCKET`` and ``FORAGE_SPIKE_REGISTRY_KEY_FILE``):

* ``sessions --scenario=isolation|same_host`` - the fixture JSON on stdin; one
  context per session, opened together, each page making the fixture's requests
  (printing ``session name=<n> id=<id>`` so the host can attribute proxy lines);
* ``sequential --scenario=...`` - the same sessions one at a time, each closed
  (and revoked) before the next opens;
* ``conntype --type=<kind>`` - one connection type in a fresh session, to record
  whether the credential was carried;
* ``lifecycle`` - missing, wrong, revoked and lapsed credentials; revoke closing
  an open tunnel; the WebSocket-first case;
* ``leak`` - whether a page can observe its own credential.

Spec 2 US-003 (port per session; ``FORAGE_SPIKE_SESSION_PORT_HOST`` replaces
``FORAGE_SPIKE_SESSION_PROXY``, ``FORAGE_SPIKE_SESSION_PORT_BASE`` is added to a
topology-B slot): every mode above registers **without** a secret and points the
context at ``http://<port host>:<port>``, plus

* ``port-lifecycle`` - revoke closing an open tunnel and the listener itself;
  the WebSocket-first case with no challenge round;
* ``crossport`` - a page in session A addresses session B's port, then sweeps
  ``FORAGE_SPIKE_SESSION_PORT_SWEEP`` (at most 64 ports);
* ``scale --count=N`` - N live sessions (listeners), at most 10 with an open
  page, held for ``--hold-seconds`` while the harness samples the proxy.

Every session context is registered before it opens and revoked when it closes
(including the crash path); a context never uses ``browser.contexts[0]``.

Playwright is imported inside the functions that drive it, so the pure parts
(argument handling, result shaping, timing aggregation, the context bound)
import without it.
"""

from __future__ import annotations

import base64
import contextlib
import ipaddress
import json
import os
import secrets
import socket
import statistics
import sys
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit

from spikes.browser_egress import sessions

if TYPE_CHECKING:
    from playwright.sync_api import Browser, BrowserContext, Page, ProxySettings

MAX_CONTEXTS = 10
MODES = (
    "render",
    "isolation",
    "crash",
    "hold",
    "footprint",
    "sessions",
    "sequential",
    "conntype",
    "lifecycle",
    "leak",
    "port-lifecycle",
    "crossport",
    "scale",
)
MAX_SWEEP = 64
CONN_TYPES = (
    "navigation",
    "subresource",
    "fetch",
    "websocket_first",
    "websocket_later",
    "redirect",
    "serviceworker",
)
CASE_TIMEOUT_MS = 10_000
"""Every session case has a hard 10 s timeout: a context with no credential hangs."""
REGISTRY_SOCKET = "/run/forage/registry-sock/registry.sock"
REGISTRY_KEY_FILE = "/run/forage/registry.key"
DEFAULT_POSITIVE_URL = "https://example.com/"
NAV_TIMEOUT_MS = 30_000


class ControllerError(Exception):
    """Bad arguments or configuration. Carries no environment text."""


@dataclass(frozen=True)
class Options:
    mode: str
    count: int = 1
    hold_seconds: float = 20.0
    scenario: str = "isolation"
    kind: str = "navigation"


def parse_args(argv: Sequence[str]) -> Options:
    if not argv or argv[0] not in MODES:
        raise ControllerError("usage: controller " + "|".join(MODES) + " [--count=N]")
    count = 1
    hold = 20.0
    scenario = "isolation"
    kind = "navigation"
    for arg in argv[1:]:
        name, sep, value = arg.partition("=")
        if name == "--scenario" and value in sessions.SCENARIOS:
            scenario = value
        elif name == "--type" and value in CONN_TYPES:
            kind = value
        elif name == "--count" and sep and value.isdigit():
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
    if argv[0] == "scale" and count > sessions.MAX_SESSIONS:
        raise ControllerError("scale: at most 64 sessions")
    return Options(
        mode=argv[0], count=count, hold_seconds=hold, scenario=scenario, kind=kind
    )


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


def new_credentials() -> tuple[str, str]:
    """A fresh ``(id, secret)``: 8 random bytes of id, 32 of secret."""
    return secrets.token_hex(8), secrets.token_urlsafe(32)


class RegistryClient:
    """Signed one-shot messages to the proxy's registration socket.

    The key is read once, from the file the harness mounted read-only. Replies
    carry a closed token only; nothing of a message or the key is ever printed.
    """

    def __init__(
        self, socket_path: str, key_path: str, *, timeout: float = 5.0
    ) -> None:
        self._socket_path = socket_path
        self._key = Path(key_path).read_bytes().strip()
        self._timeout = timeout

    def request(self, body: dict[str, Any]) -> dict[str, Any]:
        message = sessions.encode_message(self._key, body)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(self._timeout)
            sock.connect(self._socket_path)
            sock.sendall(message)
            chunks: list[bytes] = []
            while not (chunks and chunks[-1].endswith(b"\n")):
                data = sock.recv(4096)
                if not data:
                    break
                chunks.append(data)
        parsed: object = json.loads(b"".join(chunks).decode("utf-8") or "{}")
        return {str(k): v for k, v in cast("dict[Any, Any]", parsed).items()}

    def register(self, session_id: str, secret: str, hosts: Sequence[str]) -> str:
        """``"ok"`` or the closed refusal token."""
        reply = self.request(
            {"op": "register", "id": session_id, "secret": secret, "hosts": list(hosts)}
        )
        return (
            "ok" if reply.get("ok") is True else str(reply.get("reason", "malformed"))
        )

    def register_port(
        self, session_id: str, hosts: Sequence[str]
    ) -> tuple[str, int | None]:
        """Port mode: ``("ok", port-or-slot)`` or ``(token, None)``. No secret sent."""
        reply = self.request({"op": "register", "id": session_id, "hosts": list(hosts)})
        if reply.get("ok") is not True:
            return str(reply.get("reason", "malformed")), None
        value = reply.get("port", reply.get("slot"))
        if not isinstance(value, int) or isinstance(value, bool):
            return "malformed", None
        return "ok", value

    def renew(self, session_id: str) -> str:
        reply = self.request({"op": "renew", "id": session_id})
        return (
            "ok" if reply.get("ok") is True else str(reply.get("reason", "malformed"))
        )

    def revoke(self, session_id: str) -> str:
        reply = self.request({"op": "revoke", "id": session_id})
        return (
            "ok" if reply.get("ok") is True else str(reply.get("reason", "malformed"))
        )


def registry_from_env(env: Mapping[str, str]) -> RegistryClient | None:
    """A client when the harness mounted the registration channel, else ``None``."""
    if not env.get("FORAGE_SPIKE_REGISTRY_SOCKET"):
        return None
    return RegistryClient(
        env["FORAGE_SPIKE_REGISTRY_SOCKET"],
        env.get("FORAGE_SPIKE_REGISTRY_KEY_FILE", REGISTRY_KEY_FILE),
    )


def record_secret(sink: str | None, session_id: str, secret: str) -> None:
    """Append the credential's sweepable forms to the harness's sentinel sink.

    The sink is a file only the harness reads, to grep every kept artefact for
    these values and then delete it; it is never printed. Unset: nothing written.
    """
    if not sink:
        return
    token = base64.b64encode(f"{session_id}:{secret}".encode()).decode()
    fd = os.open(sink, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as handle:
        handle.write(f"{secret}\n{token}\n")


def port_proxy(host: str, port: int) -> ProxySettings:
    """Port mode's ``new_context(proxy=...)``: the session's own port, no credential."""
    return {"server": f"http://{host}:{port}"}


def parse_sweep(raw: str | None, fallback: int) -> list[int]:
    """The ports a page sweeps: ``low-high`` capped at ``MAX_SWEEP``."""
    if not raw:
        return list(range(fallback, fallback + MAX_SWEEP))
    low_text, _, high_text = raw.partition("-")
    if not low_text.isdigit() or not high_text.isdigit():
        raise ControllerError("bad sweep range")
    low, high = int(low_text), int(high_text)
    if not 1 <= low <= high <= 65535:
        raise ControllerError("bad sweep range")
    return list(range(low, min(high, low + MAX_SWEEP - 1) + 1))


def context_proxy(proxy_url: str, session_id: str, secret: str) -> ProxySettings:
    """The ``new_context(proxy=...)`` argument that carries one session's credential."""
    return {"server": proxy_url, "username": session_id, "password": secret}


def request_js(kind: str) -> str:
    """The in-page snippet for one fixture request kind (takes the URL)."""
    if kind == "fetch":
        return "(u) => fetch(u, {mode: 'no-cors'}).then(() => 'ok', () => 'error')"
    if kind == "subresource":
        return (
            "(u) => new Promise((r) => { const i = new Image();"
            " i.onload = () => r('ok'); i.onerror = () => r('error'); i.src = u; })"
        )
    raise ControllerError("not an in-page request kind")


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

_WEBSOCKET_JS = """(u) => new Promise((resolve) => {
  const done = (v) => { clearTimeout(timer); resolve(v); };
  const timer = setTimeout(() => resolve('timeout'), 8000);
  let ws;
  try { ws = new WebSocket(u); } catch (e) { return done('throw'); }
  ws.onopen = () => { ws.close(); done('open'); };
  ws.onerror = () => done('error');
  ws.onclose = (e) => done('close=' + e.code);
})"""
_SERVICE_WORKER_JS = """() => {
  if (!('serviceWorker' in navigator)) return Promise.resolve('unavailable');
  return navigator.serviceWorker.register('/sw.js')
    .then(() => 'registered', () => 'rejected');
}"""
_SWEEP_JS = """(urls) => Promise.all(urls.map((u) => {
  const c = new AbortController();
  const t = setTimeout(() => c.abort(), 5000);
  return fetch(u, {mode: 'no-cors', signal: c.signal})
    .then(() => 'ok', (e) => (e && e.name === 'AbortError') ? 'timeout' : 'error')
    .finally(() => clearTimeout(t));
}))"""
_ERROR_TEXT_JS = """(u) => fetch(u).then(() => 'ok', (e) => String(e && e.message))"""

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


@dataclass
class SessionHandle:
    session_id: str
    secret: str
    context: BrowserContext
    port: int | None = None


class Controller:
    def __init__(
        self,
        browser: Browser,
        page_url: str,
        registry: RegistryClient | None = None,
        session_proxy: str | None = None,
        port_host: str | None = None,
        port_base: int = 0,
    ) -> None:
        self.browser = browser
        self.page_url = page_url
        self.bound = ContextBound()
        self.registry = registry
        self.session_proxy = session_proxy
        self.port_host = port_host
        self.port_base = port_base
        self._ids: dict[BrowserContext, str] = {}

    @property
    def sessions_enabled(self) -> bool:
        return self.registry is not None and (
            self.session_proxy is not None or self.port_host is not None
        )

    def _register_port(self, session_id: str, hosts: Sequence[str]) -> int:
        """Port mode: register and return the context's loopback/egress port."""
        if self.registry is None:
            raise ControllerError("sessions need the registration channel")
        outcome, value = self.registry.register_port(session_id, hosts)
        if outcome != "ok" or value is None:
            raise ControllerError(f"register refused: {outcome}")
        return self.port_base + value

    def new_context(self, hosts: Sequence[str] | None = None) -> BrowserContext:
        """A fresh context; with ``hosts`` and a registry, one registered session."""
        if hosts is None or not self.sessions_enabled:
            self.bound.acquire()
            try:
                return self.browser.new_context()
            except Exception:
                self.bound.release()
                raise
        return self.open_session(hosts).context

    def open_session(
        self, hosts: Sequence[str], *, register: bool = True
    ) -> SessionHandle:
        """Register a fresh credential, then open the context that carries it.

        ``register=False`` opens a context whose credential the proxy has never
        seen (the ``no_session`` case). Never ``browser.contexts[0]``.
        """
        if self.registry is None:
            raise ControllerError("sessions need the registration channel")
        if self.port_host is not None:
            return self._open_port_session(hosts)
        if self.session_proxy is None:
            raise ControllerError("sessions need the registration channel")
        session_id, secret = new_credentials()
        record_secret(os.environ.get("FORAGE_SPIKE_SECRET_SINK"), session_id, secret)
        self.bound.acquire()
        try:
            if register:
                outcome = self.registry.register(session_id, secret, hosts)
                if outcome != "ok":
                    raise ControllerError(f"register refused: {outcome}")
            context = self.browser.new_context(
                proxy=context_proxy(self.session_proxy, session_id, secret),
                service_workers="block",
            )
        except Exception:
            self.bound.release()
            if register:
                self._revoke_quietly(session_id)
            raise
        self._ids[context] = session_id
        return SessionHandle(session_id, secret, context)

    def _open_port_session(self, hosts: Sequence[str]) -> SessionHandle:
        """Port mode: register (no secret), then open a context on that port."""
        if self.port_host is None:
            raise ControllerError("port mode needs a port host")
        session_id = secrets.token_hex(8)
        self.bound.acquire()
        registered = False
        try:
            port = self._register_port(session_id, hosts)
            registered = True
            context = self.browser.new_context(
                proxy=port_proxy(self.port_host, port), service_workers="block"
            )
        except Exception:
            self.bound.release()
            if registered:
                self._revoke_quietly(session_id)
            raise
        self._ids[context] = session_id
        return SessionHandle(session_id, "", context, port)

    def _revoke_quietly(self, session_id: str) -> str:
        if self.registry is None:
            return "none"
        try:
            return self.registry.revoke(session_id)
        except (OSError, ValueError):
            return "unreachable"

    def close_context(self, context: BrowserContext) -> str:
        """Close a context and revoke its session; the revoke outcome token."""
        session_id = self._ids.pop(context, None)
        outcome = "none"
        try:
            context.close()
        except Exception:
            # A crashed context may refuse to close cleanly; its session still goes.
            if session_id is None:
                raise
        finally:
            self.bound.release()
            if session_id is not None:
                outcome = self._revoke_quietly(session_id)
        return outcome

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

    def page_hosts(self) -> list[str]:
        host = urlsplit(self.page_url).hostname
        return [host] if host else []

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

        context = self.new_context(self.page_hosts())
        session_id = self._ids.get(context)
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
        # The crashed context's session is gone: renewing it is `unknown_session`.
        revoked = (
            "n/a"
            if session_id is None or self.registry is None
            else yes_no(self.registry.renew(session_id) == "unknown_session")
        )
        following = self.new_context(self.page_hosts())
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
            f"next_cookie={yes_no(cookie)} next_local_storage={yes_no(local)} "
            f"session_revoked={revoked}"
        )
        ok = (
            bool(crashed)
            and closed
            and status == 200
            and not (cookie or local)
            and revoked != "no"
        )
        return [line, "ok:crash" if ok else "fail:crash"]

    # -- spec 2 US-002: per-session credentials ------------------------------

    def run_request(self, page: Page, request: sessions.FixtureRequest) -> str:
        """One fixture request in ``page``; ``ok`` or ``error`` as the page saw it."""
        from playwright.sync_api import Error

        url = f"http://{request.host}/"
        try:
            if request.kind == "navigation":
                page.goto(url, wait_until="load", timeout=CASE_TIMEOUT_MS)
                return "ok"
            return str(page.evaluate(request_js(request.kind), url))
        except Error:
            return "error"

    def run_session(
        self, name: str, session: sessions.FixtureSession, handle: SessionHandle
    ) -> None:
        page = handle.context.new_page()
        page.set_default_timeout(CASE_TIMEOUT_MS)
        for request in session.requests:
            outcome = self.run_request(page, request)
            print(
                f"request session={name} host={request.host} kind={request.kind} "
                f"outcome={outcome}",
                flush=True,
            )

    def scenario(
        self, fixture: sessions.Fixture, name: str, *, sequential: bool
    ) -> list[str]:
        scenario = fixture.scenarios[name]
        handles: list[tuple[sessions.FixtureSession, SessionHandle]] = []
        revoked: list[str] = []
        try:
            for session in scenario.sessions:
                handle = self.open_session(session.hosts)
                handles.append((session, handle))
                print(f"session name={session.name} id={handle.session_id}", flush=True)
                if sequential:
                    self.run_session(session.name, session, handle)
                    revoked.append(self.close_context(handle.context))
                    handles.pop()
            for session, handle in handles:
                self.run_session(session.name, session, handle)
        finally:
            for _, handle in handles:
                revoked.append(self.close_context(handle.context))
        ok = all(outcome == "ok" for outcome in revoked)
        return [
            f"scenario {name} sequential={yes_no(sequential)} revoked={len(revoked)}",
            "ok:scenario-ran" if ok else "fail:scenario-revoke",
        ]

    def conn_type(self, kind: str) -> list[str]:
        """One connection type in a fresh session (the host reads the proxy log)."""
        from playwright.sync_api import Error

        hosts = ["example.com", "example.org", "iana.org", "www.iana.org"]
        handle = self.open_session(hosts)
        print(f"session name=conntype id={handle.session_id}", flush=True)
        page = handle.context.new_page()
        page.set_default_timeout(CASE_TIMEOUT_MS)
        target = "example.org"
        outcome = "error"
        try:
            if kind == "navigation":
                page.goto(
                    f"http://{target}/", wait_until="load", timeout=CASE_TIMEOUT_MS
                )
                outcome = "ok"
            elif kind == "redirect":
                response = page.goto(
                    "http://iana.org/", wait_until="load", timeout=CASE_TIMEOUT_MS
                )
                outcome = f"ok final_host={urlsplit(page.url).hostname}"
                outcome += f" status={response.status if response else None}"
            elif kind == "websocket_first":
                outcome = str(page.evaluate(_WEBSOCKET_JS, f"ws://{target}/"))
            else:
                page.goto(
                    "http://example.com/", wait_until="load", timeout=CASE_TIMEOUT_MS
                )
                if kind == "websocket_later":
                    outcome = str(page.evaluate(_WEBSOCKET_JS, f"ws://{target}/"))
                elif kind == "serviceworker":
                    outcome = str(page.evaluate(_SERVICE_WORKER_JS))
                    outcome += f" workers={len(handle.context.service_workers)}"
                else:
                    outcome = str(page.evaluate(request_js(kind), f"http://{target}/"))
        except Error:
            outcome = "error"
        revoke = self.close_context(handle.context)
        return [f"conntype type={kind} outcome={outcome} revoke={revoke}"]

    def lifecycle(self) -> list[str]:
        """Missing, wrong and revoked credentials; revoke closing an open tunnel."""
        from playwright.sync_api import Error

        if self.registry is None or self.session_proxy is None:
            raise ControllerError("sessions need the registration channel")
        out: list[str] = []

        def attempt(context: BrowserContext, url: str) -> str:
            page = context.new_page()
            try:
                page.goto(url, wait_until="load", timeout=CASE_TIMEOUT_MS)
                return "ok"
            except Error as exc:
                return "timeout" if "Timeout" in type(exc).__name__ else "error"

        # no credential at all: Chromium waits on the 407; Playwright times out
        bare = self.browser.new_context(proxy={"server": self.session_proxy})
        out.append(f"lifecycle no_credential={attempt(bare, 'http://example.com/')}")
        bare.close()
        # a credential the proxy never saw: refused at once, no_session
        stranger = self.open_session(["example.com"], register=False)
        print(f"session name=stranger id={stranger.session_id}", flush=True)
        out.append(
            f"lifecycle unknown_credential={attempt(stranger.context, 'http://example.com/')}"
        )
        self.close_context(stranger.context)
        # a live session; an HTTPS tunnel it leaves open; then a revoke
        live = self.open_session(["example.com"])
        print(f"session name=live id={live.session_id}", flush=True)
        page = live.context.new_page()
        page.set_default_timeout(CASE_TIMEOUT_MS)
        page.goto("https://example.com/", wait_until="load", timeout=CASE_TIMEOUT_MS)
        before = str(page.evaluate(request_js("fetch"), "https://example.com/"))
        revoke = self.registry.revoke(live.session_id)
        after = str(page.evaluate(request_js("fetch"), "https://example.com/"))
        reuse = attempt(live.context, "http://example.com/")
        out.append(
            f"lifecycle fetch_before_revoke={before} revoke={revoke} "
            f"fetch_after_revoke={after} navigation_after_revoke={reuse}"
        )
        again = self.close_context(live.context)
        out.append(f"lifecycle revoke_after_close={again}")
        # the WebSocket-first case: the first connection of a fresh context
        first = self.open_session(["example.com"])
        print(f"session name=wsfirst id={first.session_id}", flush=True)
        blank = first.context.new_page()
        blank.set_default_timeout(CASE_TIMEOUT_MS)
        result = str(blank.evaluate(_WEBSOCKET_JS, "ws://example.com/"))
        out.append(f"lifecycle websocket_first={result}")
        self.close_context(first.context)
        return out

    def leak(self) -> list[str]:
        """Can a page observe its own credential? (Residual to record, not fix.)"""
        from playwright.sync_api import Error

        handle = self.open_session(["example.com"])
        page = handle.context.new_page()
        page.set_default_timeout(CASE_TIMEOUT_MS)
        page.goto("http://example.com/", wait_until="load", timeout=CASE_TIMEOUT_MS)
        entries = json.dumps(
            page.evaluate("() => performance.getEntries().map(e => e.toJSON())")
        )
        errors = ""
        try:
            errors = str(page.evaluate(_ERROR_TEXT_JS, "http://blocked.invalid/"))
        except Error as exc:
            errors = str(exc)
        surfaces = {
            "performance_entries": entries,
            "error_text": errors,
            "location": str(page.evaluate("() => location.href + document.cookie")),
        }
        flags = {
            name: handle.session_id in text or handle.secret in text
            for name, text in surfaces.items()
        }
        self.close_context(handle.context)
        return [
            "leak "
            + " ".join(
                f"{name}_contains_credential={yes_no(v)}" for name, v in flags.items()
            )
        ]

    # -- spec 2 US-003: port per session ------------------------------------

    def port_lifecycle(self) -> list[str]:
        """Revoke closes the open tunnel and the listener; WebSocket first works."""
        from playwright.sync_api import Error

        if self.registry is None or self.port_host is None:
            raise ControllerError("port mode needs the registration channel")
        out: list[str] = []
        live = self.open_session(["example.com"])
        print(f"session name=live id={live.session_id}", flush=True)
        page = live.context.new_page()
        page.set_default_timeout(CASE_TIMEOUT_MS)
        page.goto("https://example.com/", wait_until="load", timeout=CASE_TIMEOUT_MS)
        before = str(page.evaluate(request_js("fetch"), "https://example.com/"))
        revoke = self.registry.revoke(live.session_id)
        after = str(page.evaluate(request_js("fetch"), "https://example.com/"))
        try:
            page.goto("http://example.com/", wait_until="load", timeout=CASE_TIMEOUT_MS)
            reuse = "ok"
        except Error:
            reuse = "error"
        port = live.port or 0
        out.append(
            f"lifecycle fetch_before_revoke={before} revoke={revoke} "
            f"fetch_after_revoke={after} navigation_after_revoke={reuse} "
            f"port_listening_after_revoke={yes_no(_port_open(self.port_host, port))}"
        )
        out.append(f"lifecycle revoke_after_close={self.close_context(live.context)}")
        first = self.open_session(["example.com"])
        print(f"session name=wsfirst id={first.session_id}", flush=True)
        blank = first.context.new_page()
        blank.set_default_timeout(CASE_TIMEOUT_MS)
        result = str(blank.evaluate(_WEBSOCKET_JS, "ws://example.com/"))
        out.append(f"lifecycle websocket_first={result}")
        self.close_context(first.context)
        return out

    def crossport(self, sweep: Sequence[int]) -> list[str]:
        """A page in session A addresses B's port, then sweeps the range."""
        if self.port_host is None:
            raise ControllerError("port mode needs a port host")
        a = self.open_session(["example.com"])
        b = self.open_session(["example.com"])
        print(f"session name=alpha id={a.session_id}", flush=True)
        print(f"session name=beta id={b.session_id}", flush=True)
        page = a.context.new_page()
        page.set_default_timeout(CASE_TIMEOUT_MS * 2)
        page.goto("http://example.com/", wait_until="load", timeout=CASE_TIMEOUT_MS)
        out: list[str] = []
        for label, host in (("ip", self.port_host), ("localhost", "localhost")):
            target = f"http://{host}:{b.port}/"
            direct = str(page.evaluate(request_js("fetch"), target))
            nav = "error"
            with contextlib.suppress(Exception):
                probe = a.context.new_page()
                response = probe.goto(target, timeout=CASE_TIMEOUT_MS)
                nav = f"status={response.status if response else None}"
                probe.close()
            out.append(f"crossport target={label} fetch={direct} navigation={nav}")
        outcomes = [
            str(v)
            for v in page.evaluate(
                _SWEEP_JS, [f"http://{self.port_host}:{p}/" for p in sweep]
            )
        ]
        counts = {k: outcomes.count(k) for k in sorted(set(outcomes))}
        out.append(
            f"crossport sweep ports={len(sweep)} first={sweep[0]} last={sweep[-1]} "
            f"includes_beta={yes_no(b.port in sweep)} outcomes={counts}"
        )
        self.close_context(a.context)
        self.close_context(b.context)
        return out

    def scale(self, count: int, seconds: float) -> list[str]:
        """``count`` live sessions (listeners); at most 10 hold an open page."""
        if self.registry is None or self.port_host is None:
            raise ControllerError("port mode needs the registration channel")
        handles: list[SessionHandle] = []
        bare: list[str] = []
        t0 = time.perf_counter()
        try:
            for n in range(count):
                if n < MAX_CONTEXTS:
                    handle = self.open_session(["example.com"])
                    handle.context.new_page().goto(
                        "http://example.com/", wait_until="load", timeout=NAV_TIMEOUT_MS
                    )
                    handles.append(handle)
                else:
                    session_id = secrets.token_hex(8)
                    self._register_port(session_id, ["example.com"])
                    bare.append(session_id)
            elapsed = time.perf_counter() - t0
            print(
                f"scale ready sessions={count} contexts={len(handles)} "
                f"setup_s={elapsed:.2f}",
                flush=True,
            )
            time.sleep(seconds)
        finally:
            revoked = [self.close_context(h.context) for h in handles]
            revoked += [self._revoke_quietly(sid) for sid in bare]
        ok = sum(1 for r in revoked if r == "ok")
        return [f"scale done sessions={count} revoked_ok={ok}"]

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


def _port_open(host: str, port: int) -> bool:
    """Does anything accept on ``host:port`` from the controller's side?

    Topology B's loopback pool lives in the browser's namespace, not here, so
    the controller only measures topology A this way (B reads ``no``).
    """
    try:
        with socket.create_connection((host, port), timeout=1.0):
            return True
    except OSError:
        return False


def versions_line(browser: Browser) -> str:
    from importlib.metadata import version

    arch = os.uname().machine
    py = ".".join(str(v) for v in sys.version_info[:3])
    return (
        f"versions playwright={version('playwright')} "
        f"browser={browser.version} arch={arch} python={py}"
    )


def run(
    opts: Options,
    cdp_url: str,
    page_url: str,
    env: Mapping[str, str] | None = None,
    stdin_text: str = "",
) -> list[str]:
    if opts.mode == "footprint":
        return footprint_lines()
    env = os.environ if env is None else env
    from playwright.sync_api import sync_playwright

    out: list[str] = []
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(cdp_url)
        try:
            print(versions_line(browser), flush=True)
            for line in listening_sockets():
                print(line, flush=True)
            base = env.get("FORAGE_SPIKE_SESSION_PORT_BASE", "0")
            ctl = Controller(
                browser,
                page_url,
                registry_from_env(env),
                env.get("FORAGE_SPIKE_SESSION_PROXY") or None,
                env.get("FORAGE_SPIKE_SESSION_PORT_HOST") or None,
                int(base) if base.isdigit() else 0,
            )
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
            elif opts.mode in ("sessions", "sequential"):
                fixture = sessions.parse_fixture(json.loads(stdin_text))
                out += ctl.scenario(
                    fixture, opts.scenario, sequential=opts.mode == "sequential"
                )
            elif opts.mode == "conntype":
                out += ctl.conn_type(opts.kind)
            elif opts.mode == "lifecycle":
                out += ctl.lifecycle()
            elif opts.mode == "leak":
                out += ctl.leak()
            elif opts.mode == "port-lifecycle":
                out += ctl.port_lifecycle()
            elif opts.mode == "crossport":
                sweep = parse_sweep(
                    env.get("FORAGE_SPIKE_SESSION_PORT_SWEEP"), ctl.port_base or 40000
                )
                out += ctl.crossport(sweep)
            elif opts.mode == "scale":
                out += ctl.scale(opts.count, opts.hold_seconds)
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
    stdin_text = sys.stdin.read() if opts.mode in ("sessions", "sequential") else ""
    for line in run(opts, cdp_url, page_url, os.environ, stdin_text):
        print(line, flush=True)


if __name__ == "__main__":
    main()
