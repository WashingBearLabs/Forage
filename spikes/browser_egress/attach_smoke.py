"""Minimal CDP attach smoke (throwaway spike; US-004 and US-005 build on it).

``connect_over_cdp`` to the browser's CDP forwarder **by IP**
(``FORAGE_SPIKE_CDP_URL``, e.g. ``http://172.30.20.10:9222``), open a fresh
context, load the positive-control page (``FORAGE_SPIKE_POSITIVE_URL``) and
print one line: ``attach status=<n> title_len=<n>``. Playwright is imported
inside the function so the module imports without it.
"""

from __future__ import annotations

import ipaddress
import os
import sys
from urllib.parse import urlsplit


class SmokeError(Exception):
    """Bad configuration. Carries no environment text."""


def validate_cdp_url(raw: str | None) -> str:
    """The CDP endpoint must be ``http://<ip>:<port>``: clients connect by IP."""
    if not raw:
        raise SmokeError("FORAGE_SPIKE_CDP_URL is required")
    parts = urlsplit(raw)
    if parts.scheme != "http" or parts.hostname is None or parts.port is None:
        raise SmokeError("CDP URL must be http://<ip>:<port>")
    try:
        ipaddress.ip_address(parts.hostname)
    except ValueError:
        raise SmokeError("CDP URL host must be an IP literal") from None
    return raw


def format_result(status: int | None, title: str) -> str:
    shown = "none" if status is None else str(status)
    return f"attach status={shown} title_len={len(title)}"


def run(cdp_url: str, page_url: str) -> str:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(cdp_url)
        try:
            context = browser.new_context()
            page = context.new_page()
            response = page.goto(page_url, wait_until="load", timeout=30_000)
            line = format_result(
                response.status if response is not None else None, page.title()
            )
            context.close()
        finally:
            browser.close()
    return line


def main() -> None:
    try:
        cdp_url = validate_cdp_url(os.environ.get("FORAGE_SPIKE_CDP_URL"))
    except SmokeError as exc:
        print(f"attach_smoke: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    page_url = os.environ.get("FORAGE_SPIKE_POSITIVE_URL", "https://example.com/")
    print(run(cdp_url, page_url))


if __name__ == "__main__":
    main()
