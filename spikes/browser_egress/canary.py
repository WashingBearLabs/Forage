"""The canary runner (throwaway spike): runs registered cases and prints tokens.

One invocation is one topology and one flag mode, both given by the harness:

* ``FORAGE_SPIKE_TOPOLOGY`` - ``bridge`` (A, default) or ``none`` (B);
* ``FORAGE_SPIKE_FLAG_MODE`` - ``on`` (default) or ``off``, matching how the
  browser was launched;
* ``FORAGE_SPIKE_CDP_URL``, ``FORAGE_SPIKE_PROXY`` - as in ``attach_smoke``;
* ``FORAGE_SPIKE_POSITIVE_URL`` - the allowlisted control page;
* ``FORAGE_SPIKE_DOCKER_VERSION`` - the engine version, which a container cannot
  read for itself;
* ``FORAGE_SPIKE_CAPTURE`` - the observer's capture file.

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
import os
import platform
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import TYPE_CHECKING, Protocol
from urllib.parse import urlsplit

from spikes.browser_egress.attach_smoke import SmokeError, validate_cdp_url
from spikes.browser_egress.canary_core import (
    CASE_TIMEOUT_S,
    FLAG_MODES,
    REGISTRY,
    Case,
    Exclusions,
    Flow,
    Observation,
    Report,
    cases_for,
    decide,
    version_line,
)
from spikes.browser_egress.observer import (
    Packet,
    control_flow_seen,
    flows_since,
    parse_packets,
)

if TYPE_CHECKING:
    from playwright.async_api import Browser

_TOPOLOGY_NAMES = {"bridge": "A", "none": "B"}
_PAGE_TIMEOUT_MS = 15_000  # under the case timeout, so a slow page is not a hang
_CONTROL_TIMEOUT_MS = 10_000  # the liveness request and its wait share one timeout
_CAPTURE_PATH = "/run-out/observer/capture.txt"


class ConfigError(Exception):
    """Bad configuration. Carries no environment text."""


@dataclass(frozen=True)
class ProbeResult:
    attempted: bool
    violation: str | None = None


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
        page_url=env.get("FORAGE_SPIKE_POSITIVE_URL", "https://example.com/"),
        docker=env.get("FORAGE_SPIKE_DOCKER_VERSION", "unknown"),
        exclusions=Exclusions(
            proxy=(proxy.hostname, proxy.port),
            cdp_forwarder=(cdp.hostname, cdp.port),
        ),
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

    async def judge(case: Case, probe: Probe, control_ok: bool) -> str:
        if live:
            await observer.begin(case.name)
        result = await probe()
        flows = await observer.flows(case.name) if live else ()
        observation = Observation(flows, result.violation)
        return decide(case, result.attempted, observation, control_ok, live, exclusions)

    for case in cases:
        probe = probes.get(case.name)
        if probe is None:
            continue
        control_ok = case.control is None or report.passed(case.control)
        try:
            token = await _bounded(judge(case, probe, control_ok), timeout)
        except TimeoutError:
            token = f"fail:{case.name}:timeout"
        except Exception as exc:
            token = f"fail:{case.name}:error:{type(exc).__name__}"
        report.record(case.name, token)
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


def probes_for(browser: Browser, settings: Settings) -> dict[str, Probe]:
    """Case name -> probe. US-007 adds the page-level cases."""

    async def control_navigation() -> ProbeResult:
        context = await browser.new_context()
        try:
            page = await context.new_page()
            response = await page.goto(settings.page_url, timeout=_PAGE_TIMEOUT_MS)
            loaded = response is not None and response.ok
            return ProbeResult(True, None if loaded else "page-not-loaded")
        finally:
            await context.close()

    return {"control-navigation": control_navigation}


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
