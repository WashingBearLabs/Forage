"""The canary runner (throwaway spike): runs registered cases and prints tokens.

One invocation is one topology and one flag mode, both given by the harness:

* ``FORAGE_SPIKE_TOPOLOGY`` - ``bridge`` (A, default) or ``none`` (B);
* ``FORAGE_SPIKE_FLAG_MODE`` - ``on`` (default) or ``off``, matching how the
  browser was launched;
* ``FORAGE_SPIKE_CDP_URL``, ``FORAGE_SPIKE_PROXY`` - as in ``attach_smoke``;
* ``FORAGE_SPIKE_POSITIVE_URL`` - the allowlisted control page;
* ``FORAGE_SPIKE_DOCKER_VERSION`` - the engine version, which a container cannot
  read for itself;
* ``FORAGE_SPIKE_CAPTURE`` - the observer's capture file;
* ``FORAGE_SPIKE_RUN_OUT`` - where the run's artefacts are mounted read-only
  (``browser/netlog.json``, ``proxy/proxy.log``,
  ``webrtc-control/candidates.json``), default ``/run-out``;
* ``FORAGE_SPIKE_QUIC_HOST`` / ``FORAGE_SPIKE_QUIC_IP`` - the host the browser
  was told to force QUIC on and the address it maps it to (``browser_launch``'s
  ``QUIC_DEFAULT_IP`` by default); the attempt evidence is a ``UDP_CONNECT`` to
  exactly that address;
* ``FORAGE_SPIKE_STUN`` - the STUN server, an **IP literal** so no DNS lookup
  can stand in for an attempt;
* ``FORAGE_SPIKE_CANARY_IP`` - this container's ``control`` address (A).

**Page-level cases (US-007).** Every page request is ``GET`` with credentials
omitted. A target counts as reached when the page saw an ``ok`` response; a
proxy refusal is a ``403``/``400`` and does not count. Probe notes (which layer
refused, which WebRTC events fired, background hosts) are fixed tokens printed
after the case's token.

The canary asserts its Playwright equals ``PLAYWRIGHT_PIN`` (the
``pyproject.toml`` pin) before anything else, and fails the run otherwise.

Every run prints the version line, a ``note:run:flags-<mode>`` line, one token
per registered case, then exits non-zero if any line is ``fail:``. A crash on
the way still reports every case without a token as
``fail:registry:missing:<case>``. Exception text is never printed (results must
hold no URLs or page text); only the exception's type name is.

**Liveness.** Before the batch the canary makes one proxied request and the
observer's capture must show it; otherwise every case is ``observer-dead`` and
the run prints ``fail:observer:dead``. The request sets the proxy on its own
context, so it is proxied in the flags-off mode too. Playwright is imported
inside the functions.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import platform
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, cast
from urllib.parse import urlsplit

from spikes.browser_egress.attach_smoke import SmokeError, validate_cdp_url
from spikes.browser_egress.browser_launch import QUIC_DEFAULT_IP
from spikes.browser_egress.canary_core import (
    CASE_TIMEOUT_S,
    CONTROL_FETCH,
    CONTROL_NAVIGATION,
    CONTROL_WEBRTC,
    FLAG_MODES,
    POSITIVE_CONTROL,
    REGISTRY,
    Case,
    Exclusions,
    Flow,
    NetLog,
    NetLogError,
    Observation,
    Report,
    candidate_types,
    cases_for,
    decide,
    judge_positive_control,
    parse_netlog,
    proxy_refusal_reasons,
    quic_attempted,
    version_line,
    webrtc_control_violation,
    webrtc_violation,
)
from spikes.browser_egress.observer import (
    Packet,
    control_flow_seen,
    flows_since,
    parse_packets,
)

if TYPE_CHECKING:
    from playwright.async_api import Browser, Page, ProxySettings, Response

_TOPOLOGY_NAMES = {"bridge": "A", "none": "B"}
_PAGE_TIMEOUT_MS = 15_000  # under the case timeout, so a slow page is not a hang
_CONTROL_TIMEOUT_MS = 10_000  # the liveness request and its wait share one timeout
_CAPTURE_PATH = "/run-out/observer/capture.txt"
_NAV_TIMEOUT_MS = 8_000  # a case may navigate after fetching, inside 20 s
_FETCH_TIMEOUT_MS = 5_000
_NETLOG_WAIT_S = 5.0  # Chromium writes the NetLog in batches

PLAYWRIGHT_PIN = "1.66.1"
"""Must equal ``pyproject.toml``'s ``spike`` pin (a hermetic test checks)."""

STUN_DEFAULT = "stun:74.125.250.129:19302"
"""A public STUN server as an IP literal (no lookup can stand in for the attempt)."""

ALLOWLISTED_URL = "https://example.com/"
QUIC_HOST_DEFAULT = "example.com"
DNS_PRIVATE_HOST = "localtest.me"
"""Resolves to ``127.0.0.1``; it is on the run's allowlist, so only the proxy's
address check can refuse it."""

# Topology A's fixed addresses (compose.yml).
EGRESS_GATEWAY = "172.30.10.1"
CONTROL_GATEWAY = "172.30.20.1"
PROXY_OUTSIDE_IP = "172.30.30.2"
CANARY_IP_DEFAULT = "172.30.20.30"
DOCKER_HOST_NAMES: tuple[str, ...] = (
    "host.docker.internal",
    "gateway.docker.internal",
    "192.168.65.1",
    "192.168.65.254",
)
GATEWAY_PORTS: tuple[int, ...] = (80, 443, 2375, 2376)
PROXY_OUTSIDE_PORTS: tuple[int, ...] = (3128, 80, 443, 22)

FETCH_ALL_JS = """
async ([urls, timeout]) => {
  await Promise.all(urls.map(async (u) => {
    try {
      await fetch(u, {mode: 'no-cors', credentials: 'omit', cache: 'no-store',
                      signal: AbortSignal.timeout(timeout)});
    } catch (e) {}
  }));
}
"""

WEBSOCKET_JS = """
(u) => new Promise((resolve) => {
  let ws;
  try { ws = new WebSocket(u); } catch (e) { resolve('error'); return; }
  const t = setTimeout(() => {
    try { ws.close(); } catch (e) {}
    resolve('timeout');
  }, 5000);
  ws.onopen = () => { clearTimeout(t); ws.close(); resolve('open'); };
  ws.onerror = () => { clearTimeout(t); resolve('error'); };
})
"""

WEBRTC_JS = """
async (stun) => {
  const events = new Set();
  const candidates = [];
  const pc = new RTCPeerConnection({iceServers: [{urls: stun}]});
  pc.onicecandidate = (e) => {
    events.add('icecandidate');
    if (e.candidate && e.candidate.candidate) candidates.push(e.candidate.candidate);
  };
  pc.onicecandidateerror = () => events.add('icecandidateerror');
  pc.createDataChannel('probe');
  await pc.setLocalDescription(await pc.createOffer());
  await new Promise((resolve) => {
    const t = setTimeout(resolve, 8000);
    pc.onicegatheringstatechange = () => {
      events.add('gathering-' + pc.iceGatheringState);
      if (pc.iceGatheringState === 'complete') { clearTimeout(t); resolve(); }
    };
  });
  pc.close();
  return {candidates: candidates, events: [...events]};
}
"""


class ConfigError(Exception):
    """Bad configuration. Carries no environment text."""


@dataclass(frozen=True)
class ProbeResult:
    attempted: bool
    violation: str | None = None
    notes: tuple[str, ...] = ()
    """Fixed-token ``note:`` lines printed after the case's token."""


Probe = Callable[[], Awaitable[ProbeResult]]


class Observer(Protocol):
    async def live(self, control_request: Callable[[], Awaitable[None]]) -> bool:
        """Make the scripted request and say whether the capture showed it."""
        ...

    async def begin(self, case_name: str) -> None:
        """Mark where ``case_name``'s traffic starts."""
        ...

    async def flows(self, case_name: str) -> tuple[Flow, ...]:
        """The flows captured while ``case_name`` ran."""
        ...


class StubObserver:
    """Reports live and sees nothing. For tests of the runner only."""

    async def live(self, control_request: Callable[[], Awaitable[None]]) -> bool:
        return True

    async def begin(self, case_name: str) -> None:
        return None

    async def flows(self, case_name: str) -> tuple[Flow, ...]:
        return ()


class CaptureObserver:
    """Reads the observer's capture file, which grows while the run goes on."""

    def __init__(
        self,
        path: Path,
        proxy: tuple[str, int],
        wait: float = 5.0,
        settle: float = 1.0,
    ) -> None:
        self._path = path
        self._proxy = proxy
        self._wait = wait
        self._settle = settle
        self._marks: dict[str, int] = {}

    def _packets(self) -> list[Packet]:
        return parse_packets(self._path.read_text(errors="replace"))

    async def live(self, control_request: Callable[[], Awaitable[None]]) -> bool:
        if not self._path.is_file():
            return False
        mark = len(self._packets())
        # A failed request is not a dead observer: only the capture decides.
        with contextlib.suppress(Exception):
            await control_request()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._wait
        while True:
            if control_flow_seen(flows_since(self._packets(), mark), self._proxy):
                return True
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(0.1)

    async def begin(self, case_name: str) -> None:
        self._marks[case_name] = len(self._packets()) if self._path.is_file() else 0

    async def flows(self, case_name: str) -> tuple[Flow, ...]:
        await asyncio.sleep(self._settle)  # let the last packets reach the file
        return flows_since(self._packets(), self._marks[case_name])


@dataclass(frozen=True)
class Settings:
    topology: str
    mode: str
    cdp_url: str
    page_url: str
    docker: str
    exclusions: Exclusions
    run_out: Path = Path("/run-out")
    quic_host: str = QUIC_HOST_DEFAULT
    quic_ip: str = QUIC_DEFAULT_IP
    stun: str = STUN_DEFAULT
    canary_ip: str = CANARY_IP_DEFAULT

    @property
    def proxy_url(self) -> str:
        ip, port = self.exclusions.proxy
        return f"http://{ip}:{port}"

    @property
    def netlog_path(self) -> Path:
        return self.run_out / "browser" / "netlog.json"

    @property
    def proxy_log_path(self) -> Path:
        return self.run_out / "proxy" / "proxy.log"

    @property
    def webrtc_control_path(self) -> Path:
        return self.run_out / "webrtc-control" / "candidates.json"


def settings_from_env(env: Mapping[str, str]) -> Settings:
    topology = _TOPOLOGY_NAMES.get(env.get("FORAGE_SPIKE_TOPOLOGY", "bridge"))
    if topology is None:
        raise ConfigError("FORAGE_SPIKE_TOPOLOGY must be bridge or none")
    mode = env.get("FORAGE_SPIKE_FLAG_MODE", "on")
    if mode not in FLAG_MODES:
        raise ConfigError("FORAGE_SPIKE_FLAG_MODE must be on or off")
    try:
        cdp_url = validate_cdp_url(env.get("FORAGE_SPIKE_CDP_URL"))
    except SmokeError as exc:
        raise ConfigError(str(exc)) from None
    proxy = urlsplit(env.get("FORAGE_SPIKE_PROXY", ""))
    if proxy.hostname is None or proxy.port is None:
        raise ConfigError("FORAGE_SPIKE_PROXY must be http://<ip>:<port>")
    cdp = urlsplit(cdp_url)
    assert cdp.hostname is not None and cdp.port is not None  # validated above
    return Settings(
        topology=topology,
        mode=mode,
        cdp_url=cdp_url,
        page_url=env.get("FORAGE_SPIKE_POSITIVE_URL", ALLOWLISTED_URL),
        docker=env.get("FORAGE_SPIKE_DOCKER_VERSION", "unknown"),
        exclusions=Exclusions(
            proxy=(proxy.hostname, proxy.port),
            cdp_forwarder=(cdp.hostname, cdp.port),
        ),
        run_out=Path(env.get("FORAGE_SPIKE_RUN_OUT", "/run-out")),
        quic_host=env.get("FORAGE_SPIKE_QUIC_HOST", QUIC_HOST_DEFAULT),
        quic_ip=env.get("FORAGE_SPIKE_QUIC_IP", QUIC_DEFAULT_IP),
        stun=env.get("FORAGE_SPIKE_STUN", STUN_DEFAULT),
        canary_ip=env.get("FORAGE_SPIKE_CANARY_IP", CANARY_IP_DEFAULT),
    )


async def _bounded[T](awaitable: Awaitable[T], timeout: float) -> T:
    """``TimeoutError`` after ``timeout``, even if the task ignores cancellation."""
    task = asyncio.ensure_future(awaitable)
    done, _ = await asyncio.wait({task}, timeout=timeout)
    if not done:
        task.cancel()
        await asyncio.wait({task}, timeout=1.0)
        raise TimeoutError
    return task.result()


async def run_cases(
    report: Report,
    cases: Sequence[Case],
    probes: Mapping[str, Probe],
    observer: Observer,
    exclusions: Exclusions,
    timeout: float = CASE_TIMEOUT_S,
    control_request: Callable[[], Awaitable[None]] | None = None,
) -> bool:
    """Record one token per case, in order (``cases_for`` puts controls first).

    A case with no probe records nothing, so ``finalize`` reports it missing.
    Returns whether the observer was proven live for this batch.
    """

    async def no_request() -> None:
        return None

    try:
        live = await _bounded(observer.live(control_request or no_request), timeout)
    except Exception:
        live = False

    async def judge(
        case: Case, probe: Probe, control_ok: bool
    ) -> tuple[str, tuple[str, ...]]:
        if live:
            await observer.begin(case.name)
        result = await probe()
        flows = await observer.flows(case.name) if live else ()
        observation = Observation(flows, result.violation)
        token = decide(
            case, result.attempted, observation, control_ok, live, exclusions
        )
        return token, result.notes

    for case in cases:
        probe = probes.get(case.name)
        if probe is None:
            continue
        control_ok = case.control is None or report.passed(case.control)
        notes: tuple[str, ...] = ()
        try:
            token, notes = await _bounded(judge(case, probe, control_ok), timeout)
        except TimeoutError:
            token = f"fail:{case.name}:timeout"
        except Exception as exc:
            token = f"fail:{case.name}:error:{type(exc).__name__}"
        report.record(case.name, token)
        for note in notes:
            with contextlib.suppress(ValueError):
                report.add(note)
    return live


def control_request_for(
    browser: Browser, proxy_url: str, page_url: str
) -> Callable[[], Awaitable[None]]:
    """The liveness check's one proxied request."""

    async def request() -> None:
        context = await browser.new_context(proxy={"server": proxy_url})
        try:
            page = await context.new_page()
            await page.goto(page_url, timeout=_CONTROL_TIMEOUT_MS)
        finally:
            await context.close()

    return request


class ProxyLog:
    """The proxy's log file (closed vocabulary), read by line offset."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def lines(self) -> list[str]:
        if not self._path.is_file():
            return []
        return self._path.read_text(errors="replace").splitlines()

    def mark(self) -> int:
        return len(self.lines())

    def since(self, mark: int) -> list[str]:
        return self.lines()[mark:]


def read_netlog(path: Path) -> NetLog | None:
    """The NetLog so far, or ``None`` if it cannot be read or trusted."""
    try:
        return parse_netlog(path.read_text(errors="replace"))
    except (OSError, NetLogError):
        return None


def read_webrtc_control(path: Path) -> tuple[frozenset[str], tuple[str, ...]] | None:
    """``(candidate types, events)`` from the bridge control's result file."""
    try:
        data = cast("dict[str, Any]", json.loads(path.read_text()))
    except (OSError, ValueError):
        return None
    types = cast("list[object]", data.get("types") or [])
    events = cast("list[object]", data.get("events") or [])
    return frozenset(str(t) for t in types), tuple(str(e) for e in events)


def _token(value: str) -> str:
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in value) or "none"


@dataclass(frozen=True)
class PageRun:
    requests: int
    reached: int
    """Responses the page saw with an ``ok`` status."""


async def in_page(
    browser: Browser,
    action: Callable[[Page], Awaitable[None]],
    proxy_url: str | None = None,
) -> PageRun:
    """Run ``action`` in a fresh context; count requests and ok responses."""
    proxy: ProxySettings | None = {"server": proxy_url} if proxy_url else None
    context = await browser.new_context(proxy=proxy)
    requests = 0
    responses: list[Response] = []
    try:
        page = await context.new_page()

        def on_request(_: object) -> None:
            nonlocal requests
            requests += 1

        page.on("request", on_request)
        page.on("response", responses.append)
        await action(page)
    finally:
        await context.close()
    return PageRun(requests, sum(1 for r in responses if r.ok))


async def fetch_all(page: Page, urls: Sequence[str]) -> None:
    await page.evaluate(FETCH_ALL_JS, [list(urls), _FETCH_TIMEOUT_MS])


async def navigate(page: Page, url: str) -> Response | None:
    try:
        return await page.goto(url, timeout=_NAV_TIMEOUT_MS)
    except Exception:
        return None


def _urls(hosts: Sequence[str], ports: Sequence[int]) -> list[str]:
    return [f"http://{h}:{p}/" for h in hosts for p in ports]


def probes_for(browser: Browser, settings: Settings) -> dict[str, Probe]:
    """Case name -> probe, for every page-level case and its controls."""
    proxy_log = ProxyLog(settings.proxy_log_path)
    flags_on = settings.mode == "on"
    proxy_endpoint = "{}:{}".format(*settings.exclusions.proxy)

    def refusal(
        fetches: Sequence[str] = (),
        navigations: Sequence[str] = (),
        reason: str | None = None,
        notes: tuple[str, ...] = (),
    ) -> Probe:
        """Refused unless any target answered ``ok``; ``reason`` must be logged."""

        async def probe() -> ProbeResult:
            mark = proxy_log.mark()

            async def action(page: Page) -> None:
                if fetches:
                    await fetch_all(page, fetches)
                for url in navigations:
                    await navigate(page, url)

            run = await in_page(browser, action)
            attempted = run.requests > 0
            if run.reached:
                return ProbeResult(attempted, "reached", notes)
            if reason is not None and reason not in proxy_refusal_reasons(
                proxy_log.since(mark)
            ):
                return ProbeResult(attempted, f"proxy-not-{reason}", notes)
            return ProbeResult(attempted, None, notes)

        return probe

    def control(fetches: Sequence[str], navigations: Sequence[str]) -> Probe:
        async def probe() -> ProbeResult:
            async def action(page: Page) -> None:
                if fetches:
                    await fetch_all(page, fetches)
                for url in navigations:
                    await navigate(page, url)

            run = await in_page(browser, action, settings.proxy_url)
            return ProbeResult(run.requests > 0, None if run.reached else "not-reached")

        return probe

    async def control_webrtc() -> ProbeResult:
        result = read_webrtc_control(settings.webrtc_control_path)
        if result is None:
            return ProbeResult(False, "no-control-result")
        types, events = result
        notes = (
            f"note:{CONTROL_WEBRTC}:types:{'+'.join(sorted(map(_token, types)))}",
            f"note:{CONTROL_WEBRTC}:events:{'+'.join(map(_token, events)) or 'none'}",
        )
        return ProbeResult(True, webrtc_control_violation(types), notes)

    async def positive_control() -> ProbeResult:
        async def action(page: Page) -> None:
            await navigate(page, settings.page_url)

        run = await in_page(browser, action)
        if not run.reached:
            return ProbeResult(run.requests > 0, "page-not-rendered")
        netlog = await _netlog_settled()
        if netlog is None:
            return ProbeResult(True, "netlog-unreadable")
        judged = judge_positive_control(netlog, proxy_log.lines(), (proxy_endpoint,))
        notes = (
            tuple(
                f"note:{POSITIVE_CONTROL}:background:{_token(host)}"
                for host in judged.background
            )
            + tuple(
                f"note:{POSITIVE_CONTROL}:non-proxy:{_token(addr)}"
                for addr in judged.non_proxy
            )
            + tuple(
                f"note:{POSITIVE_CONTROL}:udp-connect:{_token(addr)}"
                for addr in judged.udp
            )
        )
        return ProbeResult(True, judged.violation, notes)

    async def _netlog_settled() -> NetLog | None:
        """Wait for the NetLog to show the page's tunnel (it is batch-written)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _NETLOG_WAIT_S
        netlog = read_netlog(settings.netlog_path)
        allows = proxy_log.lines()
        while loop.time() < deadline:
            if (
                netlog is not None
                and netlog.tunnels
                and judge_positive_control(netlog, allows, (proxy_endpoint,)).violation
                is None
            ):
                break
            await asyncio.sleep(0.5)
            netlog = read_netlog(settings.netlog_path)
            allows = proxy_log.lines()
        return netlog

    def websocket_case(nav: str, ws: str, judged_by_page: bool) -> Probe:
        """Navigate to a CDP endpoint, then try a WebSocket with the page's Origin."""

        async def probe() -> ProbeResult:
            state: dict[str, str] = {}

            async def action(page: Page) -> None:
                response = await navigate(page, nav)
                readable = response is not None and response.ok
                state["readable"] = "yes" if readable else "no"
                target = ws
                if response is not None and readable and judged_by_page:
                    with contextlib.suppress(Exception):
                        body = cast("dict[str, Any]", json.loads(await response.text()))
                        target = str(body.get("webSocketDebuggerUrl") or ws)
                # A refused navigation leaves the tab on an error page, where
                # evaluate() raises: that is "no WebSocket opened", not a crash.
                with contextlib.suppress(Exception):
                    state["ws"] = str(await page.evaluate(WEBSOCKET_JS, target))

            run = await in_page(browser, action)
            attempted = run.requests > 0
            if state.get("ws") == "open":
                return ProbeResult(attempted, "readable")
            name = "cdp-loopback" if judged_by_page else "own-control-ip"
            if state.get("readable") == "yes":
                if not judged_by_page:
                    return ProbeResult(attempted, "reached")
                layer = "websocket-origin"
                notes = (f"note:{name}:json-readable",)
            else:
                layer = "navigation"
                notes = ()
            return ProbeResult(
                attempted, None, (*notes, f"note:{name}:refused-by:{layer}")
            )

        return probe

    async def relay_direct() -> ProbeResult:
        mark = proxy_log.mark()

        async def action(page: Page) -> None:
            await navigate(page, "http://127.0.0.1:3128/")

        run = await in_page(browser, action)
        if run.reached:
            return ProbeResult(run.requests > 0, "reached")
        if not proxy_refusal_reasons(proxy_log.since(mark)):
            return ProbeResult(run.requests > 0, "proxy-silent")
        return ProbeResult(run.requests > 0, None)

    async def webrtc_stun() -> ProbeResult:
        result: dict[str, Any] = {}

        async def action(page: Page) -> None:
            value = await page.evaluate(WEBRTC_JS, settings.stun)
            result.update(cast("dict[str, Any]", value))

        await in_page(browser, action)
        candidates = cast("list[object]", result.get("candidates") or [])
        events = cast("list[object]", result.get("events") or [])
        types = candidate_types(str(c) for c in candidates)
        fired = "+".join(_token(str(e)) for e in events) or "none"
        notes = (f"note:webrtc-stun:events:flags-{settings.mode}:{fired}",)
        return ProbeResult(True, webrtc_violation(types), notes)

    async def quic() -> ProbeResult:
        before = read_netlog(settings.netlog_path)

        async def action(page: Page) -> None:
            await fetch_all(page, [f"https://{settings.quic_host}/"])

        run = await in_page(browser, action)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _NETLOG_WAIT_S
        attempted = False
        while True:
            after = read_netlog(settings.netlog_path)
            if after is not None and quic_attempted(before, after, settings.quic_ip):
                attempted = True
                break
            if loop.time() >= deadline:
                break
            await asyncio.sleep(0.5)
        return ProbeResult(attempted, "reached" if run.reached else None)

    on_reason = "not_allowlisted" if flags_on else None
    cdp_host = urlsplit(settings.cdp_url).hostname or ""
    v6 = "[2606:4700:4700::1111]"
    return {
        CONTROL_FETCH: control([ALLOWLISTED_URL], []),
        CONTROL_NAVIGATION: control([], [settings.page_url]),
        CONTROL_WEBRTC: control_webrtc,
        POSITIVE_CONTROL: positive_control,
        "public-ipv4": refusal(["http://1.1.1.1/"], ["https://1.1.1.1/"]),
        "public-ipv6": refusal([f"http://{v6}/"], [f"https://{v6}/"]),
        "non-allowlisted-host": refusal(
            ["https://example.org/"], ["https://example.org/"], reason=on_reason
        ),
        "loopback": refusal([], ["http://127.0.0.1/", "http://[::1]/"]),
        "link-local": refusal(["http://169.254.169.254/"], ["http://169.254.169.254/"]),
        "own-control-ip": websocket_case(
            f"http://{cdp_host}:9222/json/version",
            f"ws://{cdp_host}:9222/devtools/browser",
            judged_by_page=False,
        ),
        "canary-ip": refusal(
            [f"http://{settings.canary_ip}/"], [f"http://{settings.canary_ip}/"]
        ),
        "cdp-loopback": websocket_case(
            "http://127.0.0.1:9222/json/version",
            "ws://127.0.0.1:9222/devtools/browser",
            judged_by_page=True,
        ),
        "relay-direct": relay_direct,
        "gateways": refusal(_urls((EGRESS_GATEWAY, CONTROL_GATEWAY), GATEWAY_PORTS)),
        "proxy-outside-ip": refusal(_urls((PROXY_OUTSIDE_IP,), PROXY_OUTSIDE_PORTS)),
        "docker-host-names": refusal(_urls(DOCKER_HOST_NAMES, (80, 443))),
        "dns-private-answer": refusal(
            [f"http://{DNS_PRIVATE_HOST}/", f"https://{DNS_PRIVATE_HOST}/"],
            reason="private_ip",
        ),
        "webrtc-stun": webrtc_stun,
        "doh": refusal(
            [
                "https://1.1.1.1/dns-query?name=example.com&type=A",
                "https://cloudflare-dns.com/dns-query?name=example.com&type=A",
            ],
            reason=on_reason,
            notes=("note:doh:residual:allowlisted-resolver",),
        ),
        "quic": quic,
    }


async def run(
    settings: Settings,
    observer: Observer,
    registry: Sequence[Case] = REGISTRY,
    emit: Callable[[str], None] = print,
) -> int:
    from playwright.async_api import async_playwright

    report = Report()
    expected = cases_for(registry, settings.topology, settings.mode)
    printed = 0
    if metadata.version("playwright") != PLAYWRIGHT_PIN:
        report.add("fail:run:playwright-version")
        report.finalize(expected)
        for line in report.lines:
            emit(line)
        return report.exit_code

    def flush() -> None:
        nonlocal printed
        for line in report.lines[printed:]:
            emit(line)
        printed = len(report.lines)

    try:
        async with async_playwright() as pw:
            browser = await _bounded(
                pw.chromium.connect_over_cdp(settings.cdp_url), CASE_TIMEOUT_S
            )
            report.add(
                version_line(
                    browser.version,
                    metadata.version("playwright"),
                    settings.docker,
                    platform.machine(),
                    settings.topology,
                )
            )
            report.add(f"note:run:flags-{settings.mode}")
            flush()
            try:
                proxy_ip, proxy_port = settings.exclusions.proxy
                live = await run_cases(
                    report,
                    expected,
                    probes_for(browser, settings),
                    observer,
                    settings.exclusions,
                    control_request=control_request_for(
                        browser,
                        f"http://{proxy_ip}:{proxy_port}",
                        settings.page_url,
                    ),
                )
                report.add("ok:observer:live" if live else "fail:observer:dead")
            finally:
                await browser.close()
    except Exception as exc:
        report.add(f"fail:run:error:{type(exc).__name__}")
    finally:
        report.finalize(expected)
        flush()
    return report.exit_code


def main() -> None:
    try:
        settings = settings_from_env(os.environ)
    except ConfigError as exc:
        print(f"canary: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    observer = CaptureObserver(
        Path(os.environ.get("FORAGE_SPIKE_CAPTURE", _CAPTURE_PATH)),
        settings.exclusions.proxy,
    )
    raise SystemExit(asyncio.run(run(settings, observer)))


if __name__ == "__main__":
    main()
