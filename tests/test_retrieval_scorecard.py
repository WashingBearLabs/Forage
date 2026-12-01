"""Hermetic checks for the /retrieve scorecard; injected HTTP, no network.

test_mapping:
  scripts/retrieval_scorecard.py: tests/test_retrieval_scorecard.py
"""

from __future__ import annotations

import contextlib
import json
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, get_args

import httpx
import pytest

from models import RetrievedContent, Stage2Verdict, Stage3Verdict, TrustTier
from pipeline.contract import ChallengeSignal
from scripts import retrieval_scorecard as sc

SENTINEL = "SENTINEL-7f3a9c"
SITE = sc.Site("Cloudflare", "https://a.example/x", "Real Phrase", False)


def _content(**over: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "request_id": "r1",
        "source_url": "https://a.example/x",
        "final_url": "https://a.example/x",
        "title": f"title {SENTINEL}",
        "body": f"hello real phrase {SENTINEL}",
        "word_count": 4,
        "content_type": "text",
        "trust_score": 0.7,
        "trust_tier": TrustTier.STANDARD,
        "stage2_verdict": Stage2Verdict.CLEAN,
        "stage3_verdict": Stage3Verdict.SAFE,
        "promptguard_state": "scanned",
        "domain": "a.example",
        "upstream_status": 200,
        "challenge_signals": [],
    }
    fields.update(over)
    return RetrievedContent(**fields).model_dump(mode="json")


def _ok(**over: Any) -> sc.HttpResult:
    return sc.HttpResult(200, json.dumps(_content(**over)))


def _health(**over: Any) -> sc.HttpResult:
    data: dict[str, Any] = {
        "status": "healthy",
        "degraded_reasons": [],
        "promptguard_loaded": True,
        "contract_version": "1.7.0",
    }
    data.update(over)
    return sc.HttpResult(200, json.dumps(data))


def _sites(tmp_path: Path, n: int = 1, control: bool = False) -> Path:
    doc: dict[str, Any] = {
        "vendors": {
            "Cloudflare": [
                {"url": f"https://a.example/{i}", "phrase": "Real Phrase"}
                for i in range(n)
            ]
        },
        "control": (
            [{"url": "https://c.example/", "phrase": "Real Phrase"}] if control else []
        ),
    }
    path = tmp_path / "sites.json"
    path.write_text(json.dumps(doc))
    return path


def _small(path: Path) -> sc.Sites:
    return sc.load_sites(path, min_urls=0, min_vendors=0)


def _run(
    tmp_path: Path,
    *args: str,
    get: sc.Get | None = None,
    post: sc.Post | None = None,
    n: int = 1,
    control: bool = False,
) -> int:
    return sc.main(
        ["--sites", str(_sites(tmp_path, n, control)), "--interval", "0", *args],
        get_fn=get or (lambda _u, _t: _health()),
        post_fn=post or (lambda _u, _p, _t: _ok()),
        load_fn=_small,
        clock=lambda: 0.0,
        sleep=lambda _s: None,
        now=lambda: datetime(2026, 1, 1, tzinfo=UTC),
    )


# -- classifier -------------------------------------------------------------


def test_local_signal_set_matches_contract() -> None:
    assert set(sc.CHALLENGE_SIGNALS) == set(get_args(ChallengeSignal))


def test_content() -> None:
    assert sc.classify(SITE, _ok()).outcome == "content"


def test_phrase_is_case_insensitive() -> None:
    r = sc.classify(SITE, _ok(body="REAL PHRASE here"))
    assert r.outcome == "content" and r.phrase_found


def test_silent_miss() -> None:
    r = sc.classify(SITE, _ok(body="nothing relevant"))
    assert r.outcome == "silent_miss" and not r.phrase_found


def test_refused_non_2xx_and_none() -> None:
    assert sc.classify(SITE, _ok(upstream_status=403)).outcome == "refused"
    assert sc.classify(SITE, _ok(upstream_status=None)).outcome == "refused"
    assert sc.classify(SITE, _ok(upstream_status=299)).outcome == "content"
    assert sc.classify(SITE, _ok(upstream_status=300)).outcome == "refused"


def test_flagged_beats_phrase() -> None:
    r = sc.classify(SITE, _ok(challenge_signals=["challenge_marker"]))
    assert r.outcome == "flagged" and r.phrase_found
    assert r.challenge_signals == ["challenge_marker"]


def test_quarantined_beats_signals() -> None:
    r = sc.classify(
        SITE, _ok(injection_detected=True, challenge_signals=["challenge_header"])
    )
    assert r.outcome == "quarantined"


def test_flagged_beats_refused() -> None:
    r = sc.classify(
        SITE, _ok(upstream_status=403, challenge_signals=["challenge_header"])
    )
    assert r.outcome == "flagged"


def test_unknown_signal_becomes_other() -> None:
    body = _content()
    body["challenge_signals"] = ["challenge_header", SENTINEL, "challenge_header"]
    r = sc.classify(SITE, sc.HttpResult(200, json.dumps(body)))
    assert r.outcome == "flagged"
    assert r.challenge_signals == ["challenge_header", "other"]


@pytest.mark.parametrize(
    ("status", "text", "token"),
    [
        (422, json.dumps({"error": "busy", "reason": SENTINEL}), "http_422:busy"),
        (503, json.dumps({"detail": SENTINEL}), "http_503"),
        (
            422,
            json.dumps({"detail": [{"loc": ["body"], "msg": SENTINEL}]}),
            "http_422",
        ),
        (500, "<html>boom</html>", "http_500"),
        (500, json.dumps([1, 2]), "http_500"),
        (422, json.dumps({"error": 5}), "http_422"),
        (422, json.dumps({"error": "Bad-Code"}), "http_422"),
        (422, json.dumps({"error": "a" * 41}), "http_422"),
    ],
)
def test_error_token_rule(status: int, text: str, token: str) -> None:
    r = sc.classify(SITE, sc.HttpResult(status, text))
    assert r.outcome == "error" and r.error_token == token
    assert r.upstream_status is None and r.body_chars == 0


@pytest.mark.parametrize(
    ("exc", "token"),
    [
        (httpx.ReadTimeout(SENTINEL), "timeout"),
        (TimeoutError(SENTINEL), "timeout"),
        (httpx.ConnectError(SENTINEL), "transport_error"),
        (RuntimeError(SENTINEL), "transport_error"),
    ],
)
def test_transport_failures(exc: Exception, token: str, tmp_path: Path) -> None:
    def post(_u: str, _p: dict[str, object], _t: float) -> sc.HttpResult:
        raise exc

    out = tmp_path / "o.json"
    assert _run(tmp_path, "--json", str(out), post=post) == 0
    rec = json.loads(out.read_text())["records"][0]
    assert rec["outcome"] == "error" and rec["error_token"] == token


# -- preflight --------------------------------------------------------------


@pytest.mark.parametrize(
    "result",
    [
        sc.HttpResult(200, "not json"),
        sc.HttpResult(200, "[]"),
        sc.HttpResult(200, json.dumps({"status": "healthy"})),
        _health(contract_version=1.7),
        _health(contract_version="1.7"),
        _health(contract_version="1.7.x"),
        _health(contract_version="1.7.0.1"),
        _health(contract_version="2.9.0"),
        _health(contract_version="0.9.0"),
        _health(contract_version="1.6.9"),
        _health(promptguard_loaded=False),
    ],
)
def test_preflight_exit_2(
    result: sc.HttpResult, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    posts: list[object] = []

    def post(*a: object) -> sc.HttpResult:
        posts.append(a)
        return _ok()

    assert _run(tmp_path, get=lambda _u, _t: result, post=post) == 2
    assert capsys.readouterr().err.strip() and not posts


def test_unreachable_health_exits_2(tmp_path: Path) -> None:
    def get(_u: str, _t: float) -> sc.HttpResult:
        raise httpx.ConnectError(SENTINEL)

    assert _run(tmp_path, get=get) == 2


def test_version_compared_as_integers(tmp_path: Path) -> None:
    assert _run(tmp_path, get=lambda _u, _t: _health(contract_version="1.10.0")) == 0


def test_allow_degraded_and_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    health = _health(
        status="degraded", promptguard_loaded=False, degraded_reasons=["x_y"]
    )
    out = tmp_path / "o.json"
    assert (
        _run(
            tmp_path,
            "--allow-degraded",
            "--json",
            str(out),
            "--image-digest",
            "sha256:abc",
            get=lambda _u, _t: health,
        )
        == 0
    )
    assert "WARNING" in capsys.readouterr().out
    header = json.loads(out.read_text())["header"]
    assert header["health"] == {
        "status": "degraded",
        "degraded_reasons": ["x_y"],
        "promptguard_loaded": False,
        "contract_version": "1.7.0",
    }
    assert header["image_digest"] == "sha256:abc"
    assert header["base_url"] == "http://127.0.0.1:8020"
    assert header["date"].startswith("2026-01-01")
    assert header["script_version"] == sc.SCRIPT_VERSION


def test_healthy_prints_no_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(tmp_path) == 0
    assert "WARNING" not in capsys.readouterr().out


# -- requests, concurrency, interval ---------------------------------------


def test_request_shape_and_timeout(tmp_path: Path) -> None:
    seen: list[tuple[str, dict[str, object], float]] = []

    def post(u: str, p: dict[str, object], t: float) -> sc.HttpResult:
        seen.append((u, p, t))
        return _ok()

    assert _run(tmp_path, post=post) == 0
    assert seen == [
        (
            "http://127.0.0.1:8020/retrieve",
            {
                "url": "https://a.example/0",
                "cache_ttl_hours": 0,
                "extract_mode": "full",
            },
            240.0,
        )
    ]
    seen.clear()
    _run(tmp_path, "--timeout", "7", post=post)
    assert seen[0][2] == 7.0


def _peak(tmp_path: Path, *args: str) -> int:
    lock = threading.Lock()
    state = {"now": 0, "peak": 0}
    gate = threading.Barrier(2, timeout=0.3)

    def post(_u: str, _p: dict[str, object], _t: float) -> sc.HttpResult:
        with lock:
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
        with contextlib.suppress(threading.BrokenBarrierError):
            gate.wait()
        with lock:
            state["now"] -= 1
        return _ok()

    _run(tmp_path, *args, post=post, n=4)
    return state["peak"]


def test_workers_default_is_serial(tmp_path: Path) -> None:
    assert _peak(tmp_path) == 1


def test_workers_bound_concurrency(tmp_path: Path) -> None:
    assert _peak(tmp_path, "--workers", "2") == 2


def test_workers_above_four_rejected(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        _run(tmp_path, "--workers", "5")


def test_interval_spaces_same_host_only(tmp_path: Path) -> None:
    doc = {
        "vendors": {
            "Akamai": [
                {"url": "https://a.example/1", "phrase": "p"},
                {"url": "https://a.example/2", "phrase": "p"},
                {"url": "https://b.example/1", "phrase": "p"},
            ]
        }
    }
    path = tmp_path / "s.json"
    path.write_text(json.dumps(doc))
    sleeps: list[float] = []
    rc = sc.main(
        ["--sites", str(path), "--interval", "2"],
        get_fn=lambda _u, _t: _health(),
        post_fn=lambda _u, _p, _t: _ok(),
        load_fn=_small,
        clock=lambda: 10.0,
        sleep=sleeps.append,
    )
    assert rc == 0 and sleeps == [2.0]


# -- output -----------------------------------------------------------------


def test_table_and_control_separate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def post(_u: str, p: dict[str, object], _t: float) -> sc.HttpResult:
        return _ok() if "c.example" in str(p["url"]) else _ok(body="nope")

    assert _run(tmp_path, post=post, n=2, control=True) == 0
    out = capsys.readouterr().out
    lines = out.splitlines()
    cf = next(line for line in lines if line.startswith("Cloudflare"))
    assert "2 (100%)" in cf and "silent_miss" not in cf
    total = next(line for line in lines if line.startswith("TOTAL"))
    assert total.split()[1] == "2"
    ctl = out.split("control group")[1]
    assert "1 (100%)" in ctl
    assert "SILENT MISSES: 2" in out and "undetected challenge" in out


def test_json_records_have_only_listed_keys(tmp_path: Path) -> None:
    out = tmp_path / "o.json"
    assert _run(tmp_path, "--json", str(out)) == 0
    rec = json.loads(out.read_text())["records"][0]
    assert set(rec) == {
        "vendor",
        "url",
        "outcome",
        "error_token",
        "upstream_status",
        "challenge_signals",
        "phrase_found",
        "body_chars",
    }
    assert isinstance(rec["body_chars"], int)
    assert rec["body_chars"] == len(_content()["body"])


def test_sentinel_never_leaks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    results = [
        _ok(),
        sc.HttpResult(422, json.dumps({"error": "busy", "reason": SENTINEL})),
        sc.HttpResult(503, json.dumps({"detail": SENTINEL})),
    ]
    calls = iter(range(10))

    def post(_u: str, _p: dict[str, object], _t: float) -> sc.HttpResult:
        i = next(calls)
        if i == 3:
            raise RuntimeError(SENTINEL)
        return results[i]

    out = tmp_path / "o.json"
    assert _run(tmp_path, "--json", str(out), post=post, n=4) == 0
    captured = capsys.readouterr()
    assert SENTINEL not in captured.out
    assert SENTINEL not in captured.err
    assert SENTINEL not in out.read_text()
    assert "content" in captured.out
    assert len(json.loads(out.read_text())["records"]) == 4


def test_json_write_failure_returns_1(tmp_path: Path) -> None:
    assert _run(tmp_path, "--json", str(tmp_path / "missing" / "o.json")) == 1


def test_bad_site_list_exits_2(tmp_path: Path) -> None:
    path = tmp_path / "s.json"
    path.write_text("{}")
    rc = sc.main(["--sites", str(path)], get_fn=lambda _u, _t: _health())
    assert rc == 2


@pytest.mark.parametrize("value", ["ftp://x", "http://x/path", "http://u:p@x", "x"])
def test_base_url_validator(value: str) -> None:
    with pytest.raises(SystemExit):
        sc.main(["--sites", "s.json", "--base-url", value])


# ---------------------------------------------------------------------------
# Site list loader
# ---------------------------------------------------------------------------

_VENDOR_NAMES = ["Cloudflare", "Akamai", "DataDome", "PerimeterX", "Kasada", "AWS WAF"]


def _valid_doc() -> dict[str, Any]:
    vendors: dict[str, Any] = {
        name: [{"url": f"https://{i}-{j}.example/", "phrase": "News"} for j in range(7)]
        for i, name in enumerate(_VENDOR_NAMES)
    }
    return {"_source": "test", "vendors": vendors, "control": []}


def _load(tmp_path: Path, doc: object) -> sc.Sites:
    path = tmp_path / "doc.json"
    path.write_text(json.dumps(doc))
    return sc.load_sites(path)


def _refused(tmp_path: Path, doc: object) -> None:
    with pytest.raises(sc.ScorecardError):
        _load(tmp_path, doc)


def test_loader_accepts_valid_document_with_source(tmp_path: Path) -> None:
    assert len(_load(tmp_path, _valid_doc())) == 42


def test_loader_accepts_document_without_source(tmp_path: Path) -> None:
    doc = _valid_doc()
    del doc["_source"]
    assert len(_load(tmp_path, doc)) == 42


def test_loader_refuses_unknown_top_level_key(tmp_path: Path) -> None:
    doc = _valid_doc()
    doc["extra"] = 1
    _refused(tmp_path, doc)


def test_loader_refuses_unknown_entry_key(tmp_path: Path) -> None:
    doc = _valid_doc()
    doc["vendors"]["Akamai"][0]["note"] = "x"
    _refused(tmp_path, doc)


def test_loader_refuses_vendor_outside_closed_list(tmp_path: Path) -> None:
    doc = _valid_doc()
    doc["vendors"]["Fastly"] = doc["vendors"].pop("Akamai")
    _refused(tmp_path, doc)


def test_loader_refuses_empty_phrase(tmp_path: Path) -> None:
    doc = _valid_doc()
    doc["vendors"]["Akamai"][0]["phrase"] = ""
    _refused(tmp_path, doc)


def test_loader_refuses_overlong_phrase(tmp_path: Path) -> None:
    doc = _valid_doc()
    doc["vendors"]["Akamai"][0]["phrase"] = "x" * 41
    _refused(tmp_path, doc)


def test_loader_accepts_forty_character_phrase(tmp_path: Path) -> None:
    doc = _valid_doc()
    doc["vendors"]["Akamai"][0]["phrase"] = "x" * 40
    assert len(_load(tmp_path, doc)) == 42


@pytest.mark.parametrize(
    "url", ["ftp://a.example/", "javascript:alert(1)", "a.example", "http://[bad"]
)
def test_loader_refuses_non_http_url(tmp_path: Path, url: str) -> None:
    doc = _valid_doc()
    doc["vendors"]["Akamai"][0]["url"] = url
    _refused(tmp_path, doc)


def test_loader_refuses_duplicate_url_within_vendor(tmp_path: Path) -> None:
    doc = _valid_doc()
    doc["vendors"]["Akamai"][1]["url"] = doc["vendors"]["Akamai"][0]["url"]
    _refused(tmp_path, doc)


def test_loader_refuses_duplicate_url_across_vendors_and_control(
    tmp_path: Path,
) -> None:
    doc = _valid_doc()
    doc["control"] = [{"url": doc["vendors"]["Akamai"][0]["url"], "phrase": "News"}]
    _refused(tmp_path, doc)


def test_loader_refuses_fewer_than_forty_urls(tmp_path: Path) -> None:
    doc = _valid_doc()
    doc["vendors"]["Akamai"] = doc["vendors"]["Akamai"][:1]
    _refused(tmp_path, doc)


def test_loader_refuses_fewer_than_six_vendors(tmp_path: Path) -> None:
    doc = _valid_doc()
    doc["vendors"] = {
        "Cloudflare": [
            {"url": f"https://x{j}.example/", "phrase": "News"} for j in range(45)
        ]
    }
    _refused(tmp_path, doc)


def test_control_group_does_not_count_toward_minimum(tmp_path: Path) -> None:
    doc = _valid_doc()
    doc["vendors"]["Akamai"] = doc["vendors"]["Akamai"][:1]
    doc["control"] = [
        {"url": f"https://c{j}.example/", "phrase": "News"} for j in range(20)
    ]
    _refused(tmp_path, doc)


def test_committed_site_list_meets_minimums() -> None:
    sites = sc.load_sites(Path("scripts/data/scorecard_sites.json"))
    protected = [s for s in sites if not s.control]
    assert len(protected) >= 40
    assert len({s.vendor for s in protected}) >= 6
    assert any(s.control for s in sites)
