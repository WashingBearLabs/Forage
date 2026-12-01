"""Per-engine SearXNG URL probe: how many results would Forage's parse rule drop?

Run with ``uv run python -m scripts.searxng_url_probe --searxng-url URL``. The
script talks to the SearXNG companion, never to Forage, and imports nothing from
the service. For each of 20 fixed neutral queries it sends exactly what Forage
sends, ``GET /search?q=...&format=json&pageno=1&engines=<engines>``, where the
engine list is a local copy of ``SEARXNG_ENGINES`` that a test pins equal to
``pipeline.search_providers.searxng.SEARXNG_ENGINES`` (without ``engines=``,
SearXNG answers from its defaults, which is not what Forage queries).

Only the **parse rule** is reproduced (``_url_rule_parse`` in
``pipeline/orchestrator.py``), not the whole ``_SEARCH_URL_RULES`` set: a URL is
unusable when ``urlsplit`` raises, reading ``.port`` raises, it carries
userinfo, or its scheme is not http/https or it has no hostname. The probe
counts the **whole** first results page, while Forage may serve fewer
(``num_results``). SearXNG merges duplicate results, so a result is counted once
for every engine named in its ``engines`` list (falling back to ``engine``).

Output is closed: engine names print only if they are in the allowlist
(otherwise ``other``), and each unusable URL is reduced to a shape token. No
title, snippet or URL is ever printed.

Reaching the companion: the shipped compose fragments publish no SearXNG port
(``compose/minimal.yml``, deliberately). Either run the probe in a throwaway
container attached to the compose network and pass ``http://searxng:8080``, or
add a temporary local override publishing ``127.0.0.1:<port>`` for the searxng
service, run the probe, then remove the override. The probe needs network
reach, not ``SEARXNG_SECRET`` (that is the container's own setting). Shipped
``settings.yml`` has ``server.limiter: false``, so ``limiter.toml``'s API
limits are inert, assuming the operator has not set ``SEARXNG_LIMITER``. Still,
queries are spaced by ``--interval`` (default 3 s) to be gentle with engines.

test_mapping:
  scripts/searxng_url_probe.py: tests/test_searxng_url_probe.py
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from typing import Final, TextIO, cast
from urllib.parse import urlsplit

import httpx

# Local copy of pipeline.search_providers.searxng.SEARXNG_ENGINES; a test pins equality.
SEARXNG_ENGINES: Final = "duckduckgo,brave,startpage,mojeek"
ENGINE_ALLOWLIST: Final = tuple(SEARXNG_ENGINES.split(","))
OTHER_ENGINE: Final = "other"
MIN_SAMPLE: Final = 30
DEFAULT_INTERVAL: Final = 3.0
REQUEST_TIMEOUT_SECONDS: Final = 30.0

QUERIES: Final = (
    "weather forecast tomorrow",
    "how to bake sourdough bread",
    "history of the printing press",
    "python list comprehension",
    "best hiking trails in colorado",
    "how does photosynthesis work",
    "capital of australia",
    "tips for learning guitar",
    "recycling plastic bottles",
    "solar system planets",
    "mediterranean diet recipes",
    "how to change a bike tire",
    "origins of jazz music",
    "average rainfall in seattle",
    "introduction to linear algebra",
    "famous bridges of the world",
    "how do vaccines work",
    "beginner woodworking projects",
    "history of the roman empire",
    "how to grow tomatoes",
)

_SEGMENT_RE: Final = re.compile(r"^[A-Za-z0-9_-]{1,16}$")
UNPARSEABLE: Final = "unparseable"
MISSING: Final = "missing"

Get = Callable[[str, Mapping[str, str | int], float], tuple[int, str]]


def http_get(
    url: str, params: Mapping[str, str | int], timeout: float
) -> tuple[int, str]:
    response = httpx.get(
        url, params=dict(params), timeout=timeout, follow_redirects=False
    )
    return response.status_code, response.text


def url_shape(url: object) -> str | None:
    """Return None for a usable URL, else a closed shape token (never raw text)."""
    if not isinstance(url, str) or not url.strip():
        return MISSING
    try:
        parsed = urlsplit(url)
    except ValueError:
        return UNPARSEABLE
    port_invalid = False
    try:
        _ = parsed.port
    except ValueError:
        port_invalid = True
    try:
        scheme = parsed.scheme.lower()
        hostname = parsed.hostname
        userinfo = parsed.username is not None or parsed.password is not None
        path = parsed.path
    except ValueError:
        return UNPARSEABLE
    usable = (
        not port_invalid
        and scheme in {"http", "https"}
        and bool(hostname)
        and not userinfo
    )
    if usable:
        return None
    if scheme in {"http", "https"}:
        scheme_token = scheme
    elif scheme == "":
        scheme_token = "none"
    else:
        return "other"
    segments = [part for part in path.split("/") if part][:2]
    shown = [part if _SEGMENT_RE.match(part) else "*" for part in segments]
    return "/".join([scheme_token, "host" if hostname else "nohost", *shown])


def result_engines(result: Mapping[str, object]) -> list[str]:
    """Allowlisted engine names for one result, each at most once."""
    raw: object = result.get("engines")
    names: list[object]
    if isinstance(raw, list) and raw:
        names = list(cast("list[object]", raw))
    else:
        names = [result.get("engine")]
    mapped: list[str] = []
    for name in names:
        token = (
            name if isinstance(name, str) and name in ENGINE_ALLOWLIST else OTHER_ENGINE
        )
        if token not in mapped:
            mapped.append(token)
    return mapped


class Tally:
    def __init__(self) -> None:
        self.total: Counter[str] = Counter()
        self.unusable: Counter[str] = Counter()
        self.shapes: dict[str, Counter[str]] = {}
        self.queries = 0
        self.failed_queries = 0
        self.empty_queries = 0

    def add_results(self, results: Sequence[object]) -> None:
        for entry in results:
            if not isinstance(entry, dict):
                continue
            result = cast("dict[str, object]", entry)
            shape = url_shape(result.get("url"))
            for engine in result_engines(result):
                self.total[engine] += 1
                if shape is not None:
                    self.unusable[engine] += 1
                    self.shapes.setdefault(engine, Counter())[shape] += 1


def probe_query(get: Get, base_url: str, query: str, tally: Tally) -> None:
    tally.queries += 1
    params: dict[str, str | int] = {
        "q": query,
        "format": "json",
        "pageno": 1,
        "engines": SEARXNG_ENGINES,
    }
    try:
        status, body = get(
            base_url.rstrip("/") + "/search", params, REQUEST_TIMEOUT_SECONDS
        )
        if status != 200:
            raise ValueError("status")
        payload: object = json.loads(body)
    except (httpx.HTTPError, ValueError):
        tally.failed_queries += 1
        return
    results: object = (
        cast("dict[str, object]", payload).get("results")
        if isinstance(payload, dict)
        else None
    )
    if not isinstance(results, list) or not results:
        tally.empty_queries += 1
        return
    tally.add_results(cast("list[object]", results))


def render(tally: Tally) -> str:
    lines = [
        "SearXNG URL probe: parse rule only (_url_rule_parse), not the whole "
        "_SEARCH_URL_RULES set.",
        "Counts the WHOLE first results page; Forage may serve fewer (num_results).",
        f"queries={tally.queries} failed={tally.failed_queries} "
        f"empty={tally.empty_queries}",
    ]
    for engine in (*ENGINE_ALLOWLIST, OTHER_ENGINE):
        total = tally.total[engine]
        if total == 0 and engine == OTHER_ENGINE:
            continue
        unusable = tally.unusable[engine]
        pct = f"{100 * unusable / total:.1f}%" if total else "n/a"
        note = " insufficient sample" if total < MIN_SAMPLE else ""
        lines.append(f"{engine}: total={total} unusable={unusable} ({pct}){note}")
        for shape, count in sorted(tally.shapes.get(engine, Counter[str]()).items()):
            lines.append(f"  {shape}: {count}")
    return "\n".join(lines) + "\n"


def _interval(value: str) -> float:
    """Parse ``--interval``: a finite number of seconds, zero or more."""
    try:
        seconds = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("interval must be a number") from None
    if not math.isfinite(seconds) or seconds < 0:
        raise argparse.ArgumentTypeError("interval must be a finite number >= 0")
    return seconds


def main(
    argv: Sequence[str] | None = None,
    *,
    get: Get = http_get,
    sleep: Callable[[float], None] = time.sleep,
    out: TextIO | None = None,
) -> int:
    parser = argparse.ArgumentParser(description="Per-engine SearXNG URL probe")
    parser.add_argument("--searxng-url", required=True)
    parser.add_argument("--interval", type=_interval, default=DEFAULT_INTERVAL)
    args = parser.parse_args(argv)
    tally = Tally()
    for index, query in enumerate(QUERIES):
        if index:
            sleep(args.interval)
        probe_query(get, args.searxng_url, query, tally)
    (out or sys.stdout).write(render(tally))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
