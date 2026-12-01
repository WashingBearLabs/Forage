"""Hermetic checks for the SearXNG URL probe; injected HTTP, no network.

test_mapping:
  scripts/searxng_url_probe.py: tests/test_searxng_url_probe.py
"""

from __future__ import annotations

import io
import json
from collections.abc import Mapping
from typing import Any

import httpx
import pytest

from pipeline.orchestrator import _url_rule_parse, _UrlState
from pipeline.search_providers.searxng import SEARXNG_ENGINES
from scripts import searxng_url_probe as probe

SENTINEL = "SENTINEL.must-not-print-0001"

FIXTURES = [
    "https://example.com/a",
    "http://example.com:8080/a",
    "http://[::1",
    "http://example.com:99999/",
    "http://example.com:abc/",
    "https://user:pw@example.com/a",
    "https://user@example.com/a",
    "javascript:alert(1)",
    "ftp://example.com/a",
    "example.com/a",
    "/go/v1/x",
    "http:///go/v1/x",
    "https://",
]


def test_engine_list_pinned() -> None:
    assert probe.SEARXNG_ENGINES == SEARXNG_ENGINES


def test_twenty_queries() -> None:
    assert len(probe.QUERIES) == 20
    assert len(set(probe.QUERIES)) == 20


@pytest.mark.parametrize("url", FIXTURES)
def test_rule_agrees_with_forage(url: str) -> None:
    forage_usable = isinstance(
        _url_rule_parse(_UrlState(raw=url, value=url)), _UrlState
    )
    assert (probe.url_shape(url) is None) == forage_usable


@pytest.mark.parametrize(
    ("url", "shape"),
    [
        ("/go/v1/x", "none/nohost/go/v1"),
        ("http:///go/v1/x", "http/nohost/go/v1"),
        ("javascript:alert(1)", "other"),
        ("example.com/a", "none/nohost/*/a"),
        ("http://[::1", "unparseable"),
        ("https://u:p@example.com/a.b/c", "https/host/*/c"),
        ("http://example.com:99999/q", "http/host/q"),
        (None, "missing"),
        ("", "missing"),
    ],
)
def test_shapes(url: object, shape: str) -> None:
    assert probe.url_shape(url) == shape


def _page(results: list[dict[str, Any]]) -> tuple[int, str]:
    return 200, json.dumps({"results": results})


def _const(rows: list[dict[str, Any]]) -> probe.Get:
    def get(
        url: str, params: Mapping[str, str | int], timeout: float
    ) -> tuple[int, str]:
        return _page(rows)

    return get


def _run(get: probe.Get) -> str:
    buf = io.StringIO()
    code = probe.main(
        ["--searxng-url", "http://sx:8080", "--interval", "0"],
        get=get,
        sleep=lambda _s: None,
        out=buf,
    )
    assert code == 0
    return buf.getvalue()


def test_request_shape() -> None:
    seen: list[tuple[str, Mapping[str, str | int]]] = []

    def get(
        url: str, params: Mapping[str, str | int], timeout: float
    ) -> tuple[int, str]:
        seen.append((url, params))
        return _page([])

    _run(get)
    assert len(seen) == 20
    for url, params in seen:
        assert url == "http://sx:8080/search"
        assert params["format"] == "json"
        assert params["pageno"] == 1
        assert params["engines"] == SEARXNG_ENGINES


def test_merged_attribution_and_counts() -> None:
    results = [
        {"url": "https://a.example/x", "engines": ["brave", "duckduckgo"]},
        {"url": "/go/v1/x", "engines": ["brave", "duckduckgo"]},
        {"url": "https://b.example/", "engine": "mojeek"},
        {"url": "javascript:x", "engines": ["unknown-engine"]},
        "not a dict",
    ]
    tally = probe.Tally()
    tally.add_results(results)
    assert tally.total["brave"] == 2
    assert tally.total["duckduckgo"] == 2
    assert tally.unusable["brave"] == 1
    assert tally.total["mojeek"] == 1
    assert tally.unusable["mojeek"] == 0
    assert tally.total["other"] == 1
    assert tally.unusable["other"] == 1
    assert tally.shapes["brave"] == {"none/nohost/go/v1": 1}


def test_insufficient_sample_and_header() -> None:
    out = _run(_const([{"url": "/x", "engine": "brave"}]))
    assert "parse rule only" in out
    assert "WHOLE first results page" in out
    assert "brave: total=20 unusable=20 (100.0%) insufficient sample" in out
    assert "  none/nohost/x: 20" in out


def test_sufficient_sample_not_flagged() -> None:
    rows = [{"url": "https://e.example/", "engine": "brave"}] * 2
    out = _run(_const(rows))
    assert "brave: total=40 unusable=0 (0.0%)\n" in out


def test_failures_counted() -> None:
    def get(
        url: str, params: Mapping[str, str | int], timeout: float
    ) -> tuple[int, str]:
        if params["q"] == probe.QUERIES[0]:
            raise httpx.ConnectError("x")
        if params["q"] == probe.QUERIES[1]:
            return 500, ""
        if params["q"] == probe.QUERIES[2]:
            return 200, "not json"
        return _page([])

    out = _run(get)
    assert "failed=3" in out
    assert "empty=17" in out


def test_sentinel_never_printed() -> None:
    results = [
        {
            "url": f"/{SENTINEL}/x",
            "title": SENTINEL,
            "content": SENTINEL,
            "engines": [SENTINEL, "brave"],
            "engine": SENTINEL,
        },
        {"url": f"http://{SENTINEL}/{SENTINEL}", "title": SENTINEL, "engine": SENTINEL},
        {"url": f"https://u:p@{SENTINEL}/{SENTINEL}/{SENTINEL}", "engine": "brave"},
    ]
    out = _run(_const(results))
    assert SENTINEL not in out
    assert "must-not-print" not in out
    assert "SENTINEL" not in out
    assert "other: total=" in out


def _no_request(
    _url: str, _params: Mapping[str, str | int], _timeout: float
) -> tuple[int, str]:
    raise AssertionError("no request may be sent")


@pytest.mark.parametrize("value", ["-1", "nan", "inf", "soon"])
def test_interval_refuses_negative_or_non_finite(value: str) -> None:
    with pytest.raises(SystemExit) as exc:
        probe.main(
            ["--searxng-url", "http://sx:8080", "--interval", value],
            get=_no_request,
            sleep=lambda _s: None,
            out=io.StringIO(),
        )
    assert exc.value.code == 2
