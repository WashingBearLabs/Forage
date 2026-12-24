"""The WebRTC control (throwaway spike): ICE gathering on a normal bridge.

Validation round 3 measured that no ICE candidate at all appears on an internal
network or with no network, so the control cannot run inside either topology.
This throwaway browser runs the canary's own ``WEBRTC_JS`` against the same
IP-literal STUN server on a normal bridge network and writes only the candidate
**types** and the events that fired to ``/out/candidates.json`` (never an
address: a ``srflx`` candidate carries the host's public IP). The canary's
``control-webrtc`` case reads that file and requires ``host`` and ``srflx``.

Playwright is imported inside :func:`gather`. The browser is launched with
Chromium's sandbox on (``chromium_sandbox=True``) under the derived seccomp
profile, like the topology browser.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any, cast

from spikes.browser_egress.canary import STUN_DEFAULT, WEBRTC_JS
from spikes.browser_egress.canary_core import candidate_types

_OUT = "/out/candidates.json"


def summarise(result: object) -> dict[str, list[str]]:
    """Candidate types and fired events only; addresses are dropped here."""
    data = cast("dict[str, Any]", result) if isinstance(result, dict) else {}
    candidates = cast("list[object]", data.get("candidates") or [])
    events = cast("list[object]", data.get("events") or [])
    return {
        "types": sorted(candidate_types(str(c) for c in candidates)),
        "events": [str(e) for e in events],
    }


async def gather(stun: str) -> dict[str, list[str]]:
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True, chromium_sandbox=True)
        try:
            page = await browser.new_page()
            return summarise(await page.evaluate(WEBRTC_JS, stun))
        finally:
            await browser.close()


def main() -> None:
    summary = asyncio.run(gather(os.environ.get("FORAGE_SPIKE_STUN", STUN_DEFAULT)))
    Path(os.environ.get("FORAGE_SPIKE_WEBRTC_OUT", _OUT)).write_text(
        json.dumps(summary, sort_keys=True)
    )
    print("webrtc-control: types=" + "+".join(summary["types"]), file=sys.stderr)


if __name__ == "__main__":
    main()
