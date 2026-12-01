"""Operator scorecard: how often does ``/retrieve`` return real page content?

Run with ``uv run python -m scripts.retrieval_scorecard --base-url
http://127.0.0.1:8020 --sites scripts/data/scorecard_sites.json``. The script
imports nothing from the service; it speaks only HTTP to a running Forage and
needs contract 1.7.0 or later, because only then do ``upstream_status`` and
``challenge_signals`` let the outcome tokens be told apart.

Every URL gets one ``POST /retrieve`` with ``cache_ttl_hours: 0`` (no cache read
or write) and ``extract_mode: "full"`` (no summary trimming), and exactly one of
six outcomes, first match wins: ``error``, ``quarantined``, ``flagged``,
``refused``, ``content`` or ``silent_miss``. Nothing the server said is ever
printed or written: no body, title, detail, reason or exception text, only
closed tokens, counts and integers.

Timeout arithmetic: the per-request ``--timeout`` defaults to 240 s. Forage's
absolute fetch deadline is ``DEFAULT_TIMEOUT`` = 30 s
(``pipeline/stage5_url_audit.py``, applied with ``asyncio.wait_for`` in
``pipeline/orchestrator.py``, not read from ``config.yaml``) and a request may
then wait up to ``promptguard_wait_seconds`` = 90 s for a classification slot
(``config.yaml``), so 30 + 90 = 120 s of service-side bound; 240 s leaves
margin for admission queueing and extraction. ``--workers`` defaults to 1
because shipped config has ``fetch_concurrency: 1`` and
``admission_queue_depth: 4``; extra workers only queue and invite ``busy``.

test_mapping:
  scripts/retrieval_scorecard.py: tests/test_retrieval_scorecard.py
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, cast
from urllib.parse import urlsplit

import httpx

SCRIPT_VERSION: Final = "1"
DEFAULT_BASE_URL: Final = "http://127.0.0.1:8020"
HEALTH_TIMEOUT_SECONDS: Final = 15.0
MIN_CONTRACT: Final = (1, 7, 0)

# Local copy of pipeline.contract.ChallengeSignal; a test pins equality.
CHALLENGE_SIGNALS: Final = ("challenge_header", "challenge_marker")
OTHER_SIGNAL: Final = "other"

OUTCOMES: Final = (
    "content",
    "quarantined",
    "flagged",
    "refused",
    "silent_miss",
    "error",
)
_ERROR_CODE = re.compile(r"[a-z_]{1,40}")
_VERSION = re.compile(r"([0-9]+)\.([0-9]+)\.([0-9]+)")
_TOKEN = re.compile(r"[a-z_]{1,40}")
STATUS_HEALTHY: Final = "healthy"


class ScorecardError(Exception):
    """A configuration or preflight failure; the message is fixed text."""


@dataclass(frozen=True)
class HttpResult:
    """One HTTP response that arrived: its status and raw text."""

    status: int
    text: str


Get = Callable[[str, float], HttpResult]
Post = Callable[[str, dict[str, object], float], HttpResult]


def http_get(url: str, timeout: float) -> HttpResult:
    response = httpx.get(url, timeout=timeout)
    return HttpResult(response.status_code, response.text)


def post_retrieve(url: str, payload: dict[str, object], timeout: float) -> HttpResult:
    response = httpx.post(url, json=payload, timeout=timeout)
    return HttpResult(response.status_code, response.text)


@dataclass(frozen=True)
class Site:
    vendor: str
    url: str
    phrase: str
    control: bool


@dataclass(frozen=True)
class Record:
    vendor: str
    url: str
    outcome: str
    error_token: str | None
    upstream_status: int | None
    challenge_signals: list[str]
    phrase_found: bool
    body_chars: int
    control: bool = False

    def as_json(self) -> dict[str, object]:
        return {
            "vendor": self.vendor,
            "url": self.url,
            "outcome": self.outcome,
            "error_token": self.error_token,
            "upstream_status": self.upstream_status,
            "challenge_signals": self.challenge_signals,
            "phrase_found": self.phrase_found,
            "body_chars": self.body_chars,
        }


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


def _parse_json(text: str) -> object:
    try:
        return cast(object, json.loads(text))
    except ValueError:
        return None


def error_token(status: int, text: str) -> str:
    """``http_<status>``, plus ``:<code>`` only for a closed-shape ``error``."""
    parsed = _parse_json(text)
    if isinstance(parsed, dict):
        code = cast(dict[str, object], parsed).get("error")
        if isinstance(code, str) and _ERROR_CODE.fullmatch(code):
            return f"http_{status}:{code}"
    return f"http_{status}"


def _filter_signals(raw: object) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in cast(list[object], raw):
        token = item if isinstance(item, str) and item in CHALLENGE_SIGNALS else None
        token = token or OTHER_SIGNAL
        if token not in out:
            out.append(token)
    return out


def _error_record(site: Site, token: str) -> Record:
    return Record(
        vendor=site.vendor,
        url=site.url,
        outcome="error",
        error_token=token,
        upstream_status=None,
        challenge_signals=[],
        phrase_found=False,
        body_chars=0,
        control=site.control,
    )


def classify(site: Site, result: HttpResult) -> Record:
    """Classify one ``/retrieve`` response; first match wins."""
    if result.status != 200:
        return _error_record(site, error_token(result.status, result.text))
    parsed = _parse_json(result.text)
    if not isinstance(parsed, dict):
        return _error_record(site, error_token(result.status, result.text))
    data = cast(dict[str, object], parsed)
    body_value = data.get("body")
    body = body_value if isinstance(body_value, str) else ""
    raw_signals = data.get("challenge_signals")
    signals = _filter_signals(raw_signals)
    status_value = data.get("upstream_status")
    upstream = (
        status_value
        if isinstance(status_value, int) and not isinstance(status_value, bool)
        else None
    )
    phrase_found = site.phrase.casefold() in body.casefold()
    if data.get("injection_detected") is True:
        outcome = "quarantined"
    elif signals:
        outcome = "flagged"
    elif upstream is None or not 200 <= upstream <= 299:
        outcome = "refused"
    elif phrase_found:
        outcome = "content"
    else:
        outcome = "silent_miss"
    return Record(
        vendor=site.vendor,
        url=site.url,
        outcome=outcome,
        error_token=None,
        upstream_status=upstream,
        challenge_signals=signals,
        phrase_found=phrase_found,
        body_chars=len(body),
        control=site.control,
    )


# ---------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Health:
    status: str
    degraded_reasons: list[str]
    promptguard_loaded: bool
    contract_version: str

    def as_json(self) -> dict[str, object]:
        return {
            "status": self.status,
            "degraded_reasons": self.degraded_reasons,
            "promptguard_loaded": self.promptguard_loaded,
            "contract_version": self.contract_version,
        }


def _closed(value: object) -> str:
    return value if isinstance(value, str) and _TOKEN.fullmatch(value) else "unknown"


def preflight(base_url: str, get_fn: Get, *, allow_degraded: bool) -> Health:
    try:
        result = get_fn(f"{base_url}/health", HEALTH_TIMEOUT_SECONDS)
    except Exception:
        raise ScorecardError("/health is unreachable") from None
    parsed = _parse_json(result.text)
    if not isinstance(parsed, dict):
        raise ScorecardError("/health did not return a JSON object")
    data = cast(dict[str, object], parsed)
    version = data.get("contract_version")
    if not isinstance(version, str):
        raise ScorecardError("/health lacks contract_version")
    match = _VERSION.fullmatch(version)
    if match is None:
        raise ScorecardError("contract_version is not major.minor.patch integers")
    triple = (int(match[1]), int(match[2]), int(match[3]))
    if triple[0] != 1:
        raise ScorecardError("contract major version is not 1")
    if triple < MIN_CONTRACT:
        raise ScorecardError(
            "contract version is below 1.7.0: /retrieve lacks upstream_status "
            "and challenge_signals"
        )
    reasons_raw = data.get("degraded_reasons")
    reasons = (
        [_closed(r) for r in cast(list[object], reasons_raw)]
        if isinstance(reasons_raw, list)
        else []
    )
    health = Health(
        status=_closed(data.get("status")),
        degraded_reasons=reasons,
        promptguard_loaded=data.get("promptguard_loaded") is True,
        contract_version=version,
    )
    if not health.promptguard_loaded and not allow_degraded:
        raise ScorecardError(
            "promptguard is not loaded: quarantine rates would reflect the "
            "missing model, not the sites (pass --allow-degraded to proceed)"
        )
    return health


# ---------------------------------------------------------------------------
# Running
# ---------------------------------------------------------------------------


class _Pacer:
    """Spaces request starts to the same host by at least ``interval``."""

    def __init__(
        self,
        interval: float,
        clock: Callable[[], float],
        sleep: Callable[[float], None],
    ) -> None:
        self._interval = interval
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._next: dict[str, float] = {}

    def wait(self, host: str) -> None:
        with self._lock:
            now = self._clock()
            slot = max(now, self._next.get(host, now))
            self._next[host] = slot + self._interval
        if slot > now:
            self._sleep(slot - now)


def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _fetch_one(
    site: Site, base_url: str, timeout: float, post_fn: Post, pacer: _Pacer
) -> Record:
    pacer.wait(_host(site.url))
    payload: dict[str, object] = {
        "url": site.url,
        "cache_ttl_hours": 0,
        "extract_mode": "full",
    }
    try:
        result = post_fn(f"{base_url}/retrieve", payload, timeout)
    except (httpx.TimeoutException, TimeoutError):
        return _error_record(site, "timeout")
    except Exception:
        return _error_record(site, "transport_error")
    return classify(site, result)


def run_sites(
    sites: Sequence[Site],
    *,
    base_url: str,
    timeout: float,
    workers: int,
    interval: float,
    post_fn: Post,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> list[Record]:
    pacer = _Pacer(interval, clock, sleep)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [
            pool.submit(_fetch_one, site, base_url, timeout, post_fn, pacer)
            for site in sites
        ]
        return [future.result() for future in futures]


# ---------------------------------------------------------------------------
# Sites
# ---------------------------------------------------------------------------


VENDORS: Final = (
    "Cloudflare",
    "Akamai",
    "DataDome",
    "PerimeterX",
    "Kasada",
    "AWS WAF",
    "Imperva",
)
MIN_PROTECTED_URLS: Final = 40
MIN_VENDORS: Final = 6
MAX_PHRASE_CHARS: Final = 40
_TOP_KEYS: Final = frozenset({"_source", "vendors", "control"})
_ENTRY_KEYS: Final = frozenset({"url", "phrase"})

Sites = list[Site]


def _site_entries(
    raw: object, vendor: str, control: bool, seen: set[str]
) -> list[Site]:
    if not isinstance(raw, list):
        raise ScorecardError("site list entries must be a list")
    sites: list[Site] = []
    for entry in cast(list[object], raw):
        if not isinstance(entry, dict):
            raise ScorecardError("each site must be an object")
        item = cast(dict[str, object], entry)
        if set(item) - _ENTRY_KEYS:
            raise ScorecardError("a site has an unknown key")
        url, phrase = item.get("url"), item.get("phrase")
        if not isinstance(url, str) or not isinstance(phrase, str):
            raise ScorecardError("each site needs a url and a phrase string")
        try:
            parts = urlsplit(url)
        except ValueError:
            raise ScorecardError("each site url must be http or https") from None
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ScorecardError("each site url must be http or https")
        if not phrase.strip() or len(phrase) > MAX_PHRASE_CHARS:
            raise ScorecardError(
                f"each phrase must be 1 to {MAX_PHRASE_CHARS} characters"
            )
        if url in seen:
            raise ScorecardError("the site list repeats a url")
        seen.add(url)
        sites.append(Site(vendor, url, phrase, control))
    return sites


def load_sites(
    path: Path,
    *,
    min_urls: int = MIN_PROTECTED_URLS,
    min_vendors: int = MIN_VENDORS,
) -> Sites:
    try:
        document = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        raise ScorecardError("the site list cannot be read as JSON") from None
    if not isinstance(document, dict):
        raise ScorecardError("the site list must be a JSON object")
    doc = cast(dict[str, object], document)
    if set(doc) - _TOP_KEYS:
        raise ScorecardError("the site list has an unknown key")
    if "_source" in doc and not isinstance(doc["_source"], str):
        raise ScorecardError("_source must be a string")
    vendors = doc.get("vendors")
    if not isinstance(vendors, dict):
        raise ScorecardError("the site list needs a vendors object")
    seen: set[str] = set()
    sites: list[Site] = []
    for vendor, entries in cast(dict[str, object], vendors).items():
        if vendor not in VENDORS:
            raise ScorecardError("the site list names a vendor outside the closed list")
        sites.extend(_site_entries(entries, vendor, False, seen))
    sites.extend(_site_entries(doc.get("control", []), "control", True, seen))
    protected = [s for s in sites if not s.control]
    if len(protected) < min_urls or len({s.vendor for s in protected}) < min_vendors:
        raise ScorecardError(
            f"the site list needs at least {min_urls} protected urls "
            f"across at least {min_vendors} vendors"
        )
    return sites


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------


def _cell(count: int, total: int) -> str:
    pct = 100.0 * count / total if total else 0.0
    return f"{count} ({pct:.0f}%)"


def _row(label: str, records: Sequence[Record]) -> list[str]:
    counts = Counter(r.outcome for r in records)
    total = len(records)
    return [label, str(total), *(_cell(counts[o], total) for o in OUTCOMES)]


def render_table(records: Sequence[Record]) -> str:
    vendors = [r for r in records if not r.control]
    control = [r for r in records if r.control]
    rows: list[list[str]] = [["vendor", "N", *OUTCOMES]]
    for vendor in dict.fromkeys(r.vendor for r in vendors):
        rows.append(_row(vendor, [r for r in vendors if r.vendor == vendor]))
    rows.append(_row("TOTAL", vendors))
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]

    def fmt(row: list[str]) -> str:
        return "  ".join(cell.ljust(w) for cell, w in zip(row, widths, strict=True))

    lines = [fmt(rows[0])] + [fmt(r) for r in rows[1:]]
    if control:
        lines += ["", "control group (not in TOTAL):", fmt(_row("control", control))]
    errors = Counter(r.error_token for r in records if r.error_token is not None)
    if errors:
        lines += [
            "",
            "error tokens: " + ", ".join(f"{k}={v}" for k, v in errors.items()),
        ]
    silent = sum(1 for r in records if r.outcome == "silent_miss")
    lines += [
        "",
        f"SILENT MISSES: {silent}",
        "silent_miss = 2xx, no challenge signals, not quarantined, phrase absent: "
        "an undetected challenge, extraction loss or a stale phrase.",
    ]
    return "\n".join(lines)


def build_report(
    *,
    base_url: str,
    health: Health,
    image_digest: str,
    records: Sequence[Record],
    now: datetime,
) -> dict[str, object]:
    return {
        "header": {
            "date": now.isoformat(),
            "base_url": base_url,
            "health": health.as_json(),
            "image_digest": image_digest,
            "script_version": SCRIPT_VERSION,
        },
        "records": [r.as_json() for r in records],
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a positive integer") from None
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def _workers(value: str) -> int:
    number = _positive_int(value)
    if number > 4:
        raise argparse.ArgumentTypeError("must be between 1 and 4")
    return number


def _seconds(value: str, *, allow_zero: bool) -> float:
    try:
        number = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a finite number") from None
    if number != number or number in (float("inf"), float("-inf")):
        raise argparse.ArgumentTypeError("must be a finite number")
    if number < 0 or (number == 0 and not allow_zero):
        raise argparse.ArgumentTypeError("out of range")
    return number


def _positive_seconds(value: str) -> float:
    return _seconds(value, allow_zero=False)


def _interval(value: str) -> float:
    return _seconds(value, allow_zero=True)


def _base_url(value: str) -> str:
    try:
        parsed = urlsplit(value)
        httpx.URL(value)
        valid = (
            re.match(r"^https?://", value) is not None
            and bool(parsed.hostname)
            and parsed.port != 0
            and parsed.username is None
            and parsed.password is None
            and not parsed.query
            and not parsed.fragment
            and parsed.path in ("", "/")
            and not any(c.isspace() or ord(c) < 32 for c in value)
        )
    except (ValueError, httpx.InvalidURL):
        valid = False
    if not valid:
        raise argparse.ArgumentTypeError(
            "must be an http(s) origin without credentials, path, query or fragment"
        )
    return value.rstrip("/")


def _options(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", type=_base_url, default=DEFAULT_BASE_URL)
    parser.add_argument("--sites", type=Path, required=True)
    parser.add_argument("--json", type=Path, dest="json_path")
    parser.add_argument("--timeout", type=_positive_seconds, default=240.0)
    parser.add_argument("--workers", type=_workers, default=1)
    parser.add_argument("--interval", type=_interval, default=2.0)
    parser.add_argument("--image-digest", default="")
    parser.add_argument("--allow-degraded", action="store_true")
    return parser.parse_args(argv)


def main(
    argv: Sequence[str] | None = None,
    *,
    get_fn: Get = http_get,
    post_fn: Post = post_retrieve,
    load_fn: Callable[[Path], Sites] = load_sites,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> int:
    options = _options(argv)
    base_url = cast(str, options.base_url)
    try:
        sites = load_fn(cast(Path, options.sites))
        health = preflight(
            base_url, get_fn, allow_degraded=cast(bool, options.allow_degraded)
        )
    except ScorecardError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(
        f"base_url={base_url} contract_version={health.contract_version} "
        f"status={health.status} promptguard_loaded={health.promptguard_loaded} "
        f"degraded_reasons={','.join(health.degraded_reasons) or '-'}"
    )
    if health.status != STATUS_HEALTHY:
        print(f"WARNING: /health status is {health.status}")
    records = run_sites(
        sites,
        base_url=base_url,
        timeout=cast(float, options.timeout),
        workers=cast(int, options.workers),
        interval=cast(float, options.interval),
        post_fn=post_fn,
        clock=clock,
        sleep=sleep,
    )
    print(render_table(records))
    json_path = cast(Path | None, options.json_path)
    if json_path is not None:
        report = build_report(
            base_url=base_url,
            health=health,
            image_digest=cast(str, options.image_digest),
            records=records,
            now=now(),
        )
        try:
            json_path.write_text(
                json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8"
            )
        except OSError:
            print("json_write_failed", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
