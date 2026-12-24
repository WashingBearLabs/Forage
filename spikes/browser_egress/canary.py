"""The canary runner (throwaway spike): runs registered cases and prints tokens.

One invocation is one topology and one flag mode, both given by the harness:

* ``FORAGE_SPIKE_TOPOLOGY`` - ``bridge`` (A, default) or ``none`` (B);
* ``FORAGE_SPIKE_FLAG_MODE`` - ``on`` (default) or ``off``, matching how the
  browser was launched;
* ``FORAGE_SPIKE_CDP_URL``, ``FORAGE_SPIKE_PROXY`` - as in ``attach_smoke``;
* ``FORAGE_SPIKE_POSITIVE_URL`` - the allowlisted control page;
* ``FORAGE_SPIKE_DOCKER_VERSION`` - the engine version, which a container cannot
  read for itself.

Every run prints the version line, a ``note:run:flags-<mode>`` line, one token
per registered case, then exits non-zero if any line is ``fail:``. A crash on
the way still reports every case without a token as
``fail:registry:missing:<case>``. Exception text is never printed (results must
hold no URLs or page text); only the exception's type name is.

The observer here is a stub (US-006 replaces it), so a token from this skeleton
says nothing about containment. Playwright is imported inside the functions.
"""

from __future__ import annotations

import asyncio
import os
import platform
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from importlib import metadata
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

if TYPE_CHECKING:
    from playwright.async_api import Browser

_TOPOLOGY_NAMES = {"bridge": "A", "none": "B"}
_PAGE_TIMEOUT_MS = 15_000  # under the case timeout, so a slow page is not a hang


class ConfigError(Exception):
    """Bad configuration. Carries no environment text."""


@dataclass(frozen=True)
class ProbeResult:
    attempted: bool
    violation: str | None = None


Probe = Callable[[], Awaitable[ProbeResult]]


class Observer(Protocol):
    async def live(self) -> bool:
        """Whether a scripted control flow was seen; checked before the batch."""
        ...

    async def flows(self, case_name: str) -> tuple[Flow, ...]:
        """The flows captured while ``case_name`` ran."""
        ...


class StubObserver:
    """Reports live and sees nothing. US-006 replaces it with the capture."""

    async def live(self) -> bool:
        return True

    async def flows(self, case_name: str) -> tuple[Flow, ...]:
        return ()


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
) -> None:
    """Record one token per case, in order (``cases_for`` puts controls first).

    A case with no probe records nothing, so ``finalize`` reports it missing.
    """
    try:
        live = await _bounded(observer.live(), timeout)
    except Exception:
        live = False

    async def judge(case: Case, probe: Probe, control_ok: bool) -> str:
        result = await probe()
        observation = Observation(await observer.flows(case.name), result.violation)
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
                await run_cases(
                    report,
                    expected,
                    probes_for(browser, settings),
                    observer,
                    settings.exclusions,
                )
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
    raise SystemExit(asyncio.run(run(settings, StubObserver())))


if __name__ == "__main__":
    main()
