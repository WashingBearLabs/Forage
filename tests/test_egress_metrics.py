"""``/metrics.egress``: the proxy's totals and the API's poll counters (US-005).

test_mapping:
  retrieval_app.py: tests/test_egress_metrics.py
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

import egress.tokens
from egress.status import StatusView
from egress_watch import EgressWatch
from retrieval_app import app
from tests.test_contract_errors import _configure_app
from tests.test_egress_watch import Clock, Server, good_document, reply

_ZERO_PROXY: dict[str, Any] = {
    "status": "unknown",
    "connections_total": 0,
    "refusals_total": 0,
    "bytes": {"upstream": 0, "downstream": 0},
    "sessions_live": 0,
    "active": {"open": 0, "pending": 0},
}


@pytest.fixture(autouse=True)
def pin_egress_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    _configure_app({})
    monkeypatch.setattr(app.state, "egress_watch", None, raising=False)
    yield


async def _metrics() -> dict[str, Any]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        response = await client.get("/metrics")
    assert response.status_code == 200
    body: dict[str, Any] = response.json()
    return body


def _install(
    monkeypatch: pytest.MonkeyPatch,
    watch: EgressWatch,
) -> EgressWatch:
    monkeypatch.setattr(app.state, "egress_watch", watch, raising=False)
    return watch


def _seed(watch: EgressWatch, clock: Clock, document: dict[str, Any]) -> None:
    watch._last_good = (clock(), StatusView.model_validate(document))


def _busy_document() -> dict[str, Any]:
    document = good_document()
    document["connections"] = {k: i + 1 for i, k in enumerate(document["connections"])}
    document["refusals"] = {k: 2 for k in document["refusals"]}
    document["bytes"] = {"upstream": 11, "downstream": 22}
    document["sessions"]["live"] = 3
    document["active"] = {"open": 4, "pending": 5}
    return document


async def test_not_configured_is_present_and_zeroed() -> None:
    egress = (await _metrics())["egress"]
    assert egress == {
        "configured": False,
        "polls": {"ok": 0, "failed": 0},
        "proxy": _ZERO_PROXY,
    }


async def test_fresh_view_totals_match_the_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock()
    watch = _install(monkeypatch, EgressWatch.configured("/run/e.sock", clock=clock))
    document = _busy_document()
    _seed(watch, clock, document)
    egress = (await _metrics())["egress"]
    assert egress["configured"] is True
    proxy = egress["proxy"]
    assert proxy["status"] == "healthy"
    assert proxy["connections_total"] == sum(document["connections"].values())
    assert proxy["refusals_total"] == sum(document["refusals"].values())
    assert proxy["bytes"] == {"upstream": 11, "downstream": 22}
    assert proxy["sessions_live"] == 3
    assert proxy["active"] == {"open": 4, "pending": 5}
    assert list(proxy) == list(_ZERO_PROXY)


async def test_a_degraded_view_reports_degraded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock()
    watch = _install(monkeypatch, EgressWatch.configured("/run/e.sock", clock=clock))
    document = _busy_document()
    document["status"] = "degraded"
    document["degraded_reasons"] = ["no_allowed_hosts"]
    _seed(watch, clock, document)
    assert (await _metrics())["egress"]["proxy"]["status"] == "degraded"


async def test_an_extra_refusal_token_is_summed_not_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock()
    watch = _install(monkeypatch, EgressWatch.configured("/run/e.sock", clock=clock))
    document = _busy_document()
    base = sum(document["refusals"].values())
    document["refusals"]["newer_proxy_token"] = 7
    _seed(watch, clock, document)
    egress = (await _metrics())["egress"]
    assert egress["proxy"]["refusals_total"] == base + 7
    assert "newer_proxy_token" not in json.dumps(egress)


async def test_stale_view_zeroes_the_proxy_but_keeps_the_polls(
    short_socket_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = Clock()
    server = Server(short_socket_dir / "m.sock")
    server.raw = reply(json.dumps(_busy_document()).encode())
    await server.start()
    watch = _install(
        monkeypatch,
        EgressWatch.configured(server.path, stale_after=30.0, clock=clock),
    )
    assert await watch.poll_once() == "ok"
    assert (await _metrics())["egress"]["proxy"]["connections_total"] > 0
    await server.stop()
    assert await watch.poll_once() == "unreachable"
    clock.now += 31.0
    egress = (await _metrics())["egress"]
    assert egress["configured"] is True
    assert egress["proxy"] == _ZERO_PROXY
    assert egress["polls"] == {"ok": 1, "failed": 1}


async def test_never_reachable_is_unknown_with_failed_polls(
    short_socket_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    watch = _install(
        monkeypatch, EgressWatch.configured(short_socket_dir / "none.sock")
    )
    await watch.poll_once()
    await watch.poll_once()
    egress = (await _metrics())["egress"]
    assert egress["configured"] is True
    assert egress["polls"]["failed"] == 2 and egress["polls"]["ok"] == 0
    assert egress["proxy"] == _ZERO_PROXY


async def test_the_section_is_last_after_mcp() -> None:
    payload = await _metrics()
    assert list(payload)[-3:] == ["policy", "mcp", "egress"]


async def test_a_new_refusal_token_changes_neither_schema_nor_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before_schema = json.dumps(app.openapi(), sort_keys=True)
    before_payload = (await _metrics())["egress"]
    monkeypatch.setattr(
        egress.tokens,
        "REFUSAL_TOKENS",
        (*egress.tokens.REFUSAL_TOKENS, "a_new_token"),
    )
    app.openapi_schema = None
    try:
        assert json.dumps(app.openapi(), sort_keys=True) == before_schema
    finally:
        app.openapi_schema = None
    assert (await _metrics())["egress"] == before_payload
