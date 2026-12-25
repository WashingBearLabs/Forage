"""CDP client for the launcher measurement (throwaway spike; spec 2 US-005).

Runs in a container on the ``control`` network, started *before* the launched
browser so that Python and Playwright are already loaded when the host starts its
clock. Given one or more ``http://<ip>:<port>`` CDP endpoints it prints, one
flushed line each (the host stamps each line on arrival, on one clock):

* ``waiting``  - imports done, nothing launched yet;
* ``ready <i>`` - endpoint *i* answered ``/json/version`` with 200;
* ``rendered <i> status=<n>`` - a fresh context loaded the positive-control page;
* ``done``.

Nothing else is printed: no URL, page text or exception text (only the type).
Playwright is imported inside the function that needs it.
"""

from __future__ import annotations

import os
import sys
import time
import urllib.request
from collections.abc import Sequence

from spikes.browser_egress.attach_smoke import SmokeError, validate_cdp_url

READY_TIMEOUT_S = 60.0
POLL_INTERVAL_S = 0.05
GOTO_TIMEOUT_MS = 30_000


def parse_endpoints(argv: Sequence[str]) -> list[str]:
    """Every argument must be a valid CDP endpoint (an IP literal and a port)."""
    if not argv:
        raise SmokeError("at least one CDP endpoint is required")
    return [validate_cdp_url(raw) for raw in argv]


def ready_line(index: int) -> str:
    return f"ready {index}"


def rendered_line(index: int, status: int | None) -> str:
    return f"rendered {index} status={'none' if status is None else status}"


def wait_ready(endpoint: str, timeout_s: float = READY_TIMEOUT_S) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{endpoint}/json/version", timeout=1) as r:
                if r.status == 200:
                    return True
        except OSError:
            time.sleep(POLL_INTERVAL_S)
    return False


def say(line: str) -> None:
    print(line, flush=True)


def run(endpoints: Sequence[str], page_url: str) -> int:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        say("waiting")
        for index, endpoint in enumerate(endpoints):
            if not wait_ready(endpoint):
                say(f"fail:client:not-ready:{index}")
                return 1
            say(ready_line(index))
            browser = pw.chromium.connect_over_cdp(endpoint)
            try:
                context = browser.new_context()
                page = context.new_page()
                response = page.goto(
                    page_url, wait_until="load", timeout=GOTO_TIMEOUT_MS
                )
                say(rendered_line(index, response.status if response else None))
                context.close()
            finally:
                browser.close()
    say("done")
    return 0


def main() -> None:
    try:
        endpoints = parse_endpoints(sys.argv[1:])
    except SmokeError as exc:
        print(f"launcher_client: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    page_url = os.environ.get("FORAGE_SPIKE_POSITIVE_URL", "https://example.com/")
    try:
        code = run(endpoints, page_url)
    except Exception as exc:
        say(f"fail:client:error:{type(exc).__name__}")
        code = 1
    raise SystemExit(code)


if __name__ == "__main__":
    main()
