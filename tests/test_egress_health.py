"""``/health`` reports the egress proxy from the watch's snapshot (contract 1.11.0).

test_mapping:
  retrieval_app.py: tests/test_egress_health.py
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from egress.status import StatusView
from egress_watch import EgressWatch
from pipeline import contract
from retrieval_app import CAPABILITY_EGRESS_PROXY, app
from tests.test_contract_errors import _configure_app
from tests.test_egress_watch import Clock, good_document

_EGRESS_REASONS = {
    contract.DEGRADED_EGRESS_PROXY_UNAVAILABLE,
    contract.DEGRADED_EGRESS_PROXY_DEGRADED,
}


@pytest.fixture(autouse=True)
def pin_egress_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    _configure_app({})
    monkeypatch.setattr(app.state, "egress_watch", None, raising=False)
    yield


async def _health() -> dict[str, Any]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        response = await client.get("/health")
    assert response.status_code == 200
    body: dict[str, Any] = response.json()
    return body


def _install(
    monkeypatch: pytest.MonkeyPatch, *, status: str | None, clock: Clock | None = None
) -> tuple[EgressWatch, Clock]:
    clock = clock or Clock()
    watch = EgressWatch.configured("/run/egress.sock", clock=clock, stale_after=30.0)
    if status is not None:
        document = good_document()
        document["status"] = status
        if status == "degraded":
            document["degraded_reasons"] = ["no_allowed_hosts"]
        watch._last_good = (clock(), StatusView.model_validate(document))
    monkeypatch.setattr(app.state, "egress_watch", watch, raising=False)
    return watch, clock


async def test_not_configured_shows_nothing_egress() -> None:
    body = await _health()
    assert CAPABILITY_EGRESS_PROXY not in body["capabilities"]
    assert not _EGRESS_REASONS & set(body["degraded_reasons"])


async def test_fresh_healthy_advertises_the_capability_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch, status="healthy")
    body = await _health()
    assert body["capabilities"][CAPABILITY_EGRESS_PROXY] == 1
    assert not _EGRESS_REASONS & set(body["degraded_reasons"])


async def test_fresh_degraded_keeps_the_capability_and_adds_the_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch, status="degraded")
    body = await _health()
    assert body["capabilities"][CAPABILITY_EGRESS_PROXY] == 1
    assert contract.DEGRADED_EGRESS_PROXY_DEGRADED in body["degraded_reasons"]
    assert contract.DEGRADED_EGRESS_PROXY_UNAVAILABLE not in body["degraded_reasons"]
    assert body["status"] == "degraded"


async def test_stale_after_a_degraded_view_is_unavailable_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, clock = _install(monkeypatch, status="degraded")
    clock.now += 31.0
    body = await _health()
    assert CAPABILITY_EGRESS_PROXY not in body["capabilities"]
    reasons = set(body["degraded_reasons"]) & _EGRESS_REASONS
    assert reasons == {contract.DEGRADED_EGRESS_PROXY_UNAVAILABLE}


async def test_no_poll_yet_is_unavailable_from_the_first_health(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch, status=None)
    body = await _health()
    assert CAPABILITY_EGRESS_PROXY not in body["capabilities"]
    reasons = set(body["degraded_reasons"]) & _EGRESS_REASONS
    assert reasons == {contract.DEGRADED_EGRESS_PROXY_UNAVAILABLE}
    assert body["status"] == "degraded"


async def test_health_reads_only_the_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Blocking(EgressWatch):
        async def run(self) -> None:
            await asyncio.Event().wait()

        async def poll_once(self) -> Any:
            raise AssertionError("/health must never poll")

    clock = Clock()
    watch = Blocking(
        Path("/run/egress.sock"),
        interval=10.0,
        stale_after=30.0,
        clock=clock,
    )
    monkeypatch.setattr(app.state, "egress_watch", watch, raising=False)
    body = await asyncio.wait_for(_health(), timeout=5.0)
    assert contract.DEGRADED_EGRESS_PROXY_UNAVAILABLE in body["degraded_reasons"]
