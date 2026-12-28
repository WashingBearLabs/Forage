"""``/health`` advertises MCP and ``/metrics.mcp`` counts it, closed-set (US-005)."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

import mcp_surface
import retrieval_app
from pipeline.orchestrator import PipelineError
from retrieval_app import McpMetrics, app
from tests.test_mcp_http import (
    _INIT,
    _SENTINEL,
    _TOKEN,
    _post,
    _retrieved,
    _sdk_client,
    _serving,
    quiet_boot,
    restore_app_state,
)

# The two autouse fixtures live in test_mcp_http; importing them registers them.
_AUTOUSE_FIXTURES = (quiet_boot, restore_app_state)
_AUTH = {"authorization": f"Bearer {_TOKEN}"}
_RETRIEVE_ARGS: dict[str, Any] = {"url": "https://example.com/a"}


async def _mcp(client: httpx.AsyncClient, headers: dict[str, str] | None = None) -> Any:
    response = await client.get("/metrics", headers=headers or {})
    assert response.status_code == 200
    return response.json()["mcp"]


def _flat(section: dict[str, dict[str, int]]) -> dict[str, int]:
    return {f"{k}.{kind}": n for k, v in section.items() for kind, n in v.items()}


def _nonzero(section: dict[str, dict[str, int]]) -> dict[str, int]:
    return {k: n for k, n in _flat(section).items() if n}


def test_the_key_sets_are_the_documented_ones() -> None:
    metrics = McpMetrics()
    assert tuple(metrics.calls) == ("search", "retrieve")
    assert tuple(metrics.refusals) == (
        "auth",
        "too_large",
        "bad_request",
        "host",
        "origin",
        "method_not_allowed",
        "not_acceptable",
        "not_found",
    )
    assert tuple(metrics.tool_errors) == (
        "invalid_arguments",
        "unknown_tool",
        "internal",
        *metrics_pipeline_codes(),
    )


def metrics_pipeline_codes() -> list[str]:
    from pipeline import contract

    return sorted(contract.RETRIEVE_ERROR_CODES | contract.SEARCH_ERROR_CODES)


def test_recorders_never_add_a_key() -> None:
    metrics = McpMetrics()
    before = {k: set(getattr(metrics, k)) for k in ("calls", "tool_errors", "refusals")}
    metrics.record_call(_SENTINEL)
    metrics.record_refusal(_SENTINEL)
    metrics.record_tool_error(_SENTINEL)
    assert {k: set(getattr(metrics, k)) for k in before} == before
    assert metrics.tool_errors["internal"] == 1
    assert sum(metrics.calls.values()) == 0
    assert sum(metrics.refusals.values()) == 0


async def test_a_closed_gate_serves_zeroed_metrics_and_no_capability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _serving(monkeypatch, enabled=False) as client:
        assert "mcp" not in (await client.get("/health")).json()["capabilities"]
        assert (await _post(client)).status_code == 404
        section = await _mcp(client)
        assert set(section) == {"calls", "tool_errors", "refusals"}
        assert set(section["calls"]) == set(mcp_surface.METRIC_CALL_KEYS)
        assert set(section["tool_errors"]) == set(mcp_surface.METRIC_TOOL_ERROR_KEYS)
        assert set(section["refusals"]) == set(mcp_surface.METRIC_REFUSAL_KEYS)
        assert _nonzero(section) == {}


async def test_a_closed_gate_with_a_token_counts_nothing_even_the_401(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _serving(monkeypatch, enabled=False, token=True) as client:
        assert (await _post(client)).status_code == 401
        assert (await _post(client, "/mcp/x")).status_code == 401
        assert (await _post(client, headers=_AUTH)).status_code == 404
        assert _nonzero(await _mcp(client, _AUTH)) == {}


async def test_an_open_gate_advertises_mcp(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _serving(monkeypatch) as client:
        assert (await client.get("/health")).json()["capabilities"]["mcp"] == 1


async def test_calls_and_each_tool_error_kind_are_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _serving(monkeypatch) as client:
        async with _sdk_client("auto") as sdk:
            with patch(
                "retrieval_app.run_retrieve_pipeline",
                new=AsyncMock(return_value=_retrieved()),
            ):
                assert not (await sdk.call_tool("retrieve", _RETRIEVE_ARGS)).is_error
            assert (await sdk.call_tool("retrieve", {})).is_error  # invalid
            assert (await sdk.call_tool(_SENTINEL, {})).is_error  # unknown
            for code in ("private_ip", "search_unavailable", "not-a-real-code"):
                failure = AsyncMock(side_effect=PipelineError(code, "r", "req"))
                with patch("retrieval_app.run_retrieve_pipeline", new=failure):
                    assert (await sdk.call_tool("retrieve", _RETRIEVE_ARGS)).is_error
            boom = AsyncMock(side_effect=RuntimeError(_SENTINEL))
            with patch("retrieval_app.run_retrieve_pipeline", new=boom):
                assert (await sdk.call_tool("retrieve", _RETRIEVE_ARGS)).is_error
            with patch(
                "retrieval_app.run_search_pipeline",
                new=AsyncMock(side_effect=PipelineError("searxng_error", "r", "req")),
            ):
                assert (await sdk.call_tool("search", {"query": "q"})).is_error
        section = await _mcp(client)
        assert _nonzero(section) == {
            "calls.search": 1,
            "calls.retrieve": 6,
            "tool_errors.invalid_arguments": 1,
            "tool_errors.unknown_tool": 1,
            "tool_errors.private_ip": 1,
            "tool_errors.search_unavailable": 1,
            "tool_errors.internal": 2,  # the unknown code and the raised error
            "tool_errors.searxng_error": 1,
        }
        assert set(section["tool_errors"]) == set(mcp_surface.METRIC_TOOL_ERROR_KEYS)
        assert _SENTINEL not in str(section)


async def test_each_refusal_kind_is_counted_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _serving(monkeypatch, token=True) as client:
        # 401 (the token is checked first).
        assert (await _post(client)).status_code == 401
        assert (
            await _post(client, headers={**_AUTH, "host": "evil.example"})
        ).status_code == 421
        assert (
            await _post(client, headers={**_AUTH, "origin": "http://evil.example"})
        ).status_code == 403
        assert (await client.get("/mcp", headers=_AUTH)).status_code == 405
        base = {
            "content-type": "application/json",
            "accept": "application/json, text/event-stream",
            **_AUTH,
        }
        big = await client.post(
            "/mcp", headers=base, content=b"x" * (4 * 1024 * 1024 + 1)
        )
        assert big.status_code == 413
        bad = await client.post("/mcp", headers=base, content=b"{not json")
        assert bad.status_code == 400
        unacceptable = await client.post(
            "/mcp", headers={**base, "accept": "text/plain"}, json=_INIT
        )
        assert unacceptable.status_code == 406
        assert (await _post(client, "/mcp/x", headers=_AUTH)).status_code == 404
        assert _nonzero(await _mcp(client, _AUTH)) == {
            "refusals.auth": 1,
            "refusals.host": 1,
            "refusals.origin": 1,
            "refusals.method_not_allowed": 1,
            "refusals.too_large": 1,
            "refusals.bad_request": 1,
            "refusals.not_acceptable": 1,
            "refusals.not_found": 1,
        }
        # A served request counts nothing.
        assert (await _post(client, headers=_AUTH)).status_code == 200
        assert sum(_flat(await _mcp(client, _AUTH)).values()) == 8


async def test_a_modern_unknown_method_404_is_counted_as_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _serving(monkeypatch) as client:
        response = await _post(
            client,
            json={
                "jsonrpc": "2.0",
                "id": 11,
                "method": "no/such",
                "params": {
                    "_meta": {
                        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                        "io.modelcontextprotocol/clientCapabilities": {},
                    }
                },
            },
            headers={"mcp-protocol-version": "2026-07-28", "mcp-method": "no/such"},
        )
        counted = (await _mcp(client))["refusals"]
        assert counted["not_found"] == (1 if response.status_code == 404 else 0)
        assert sum(counted.values()) == counted["not_found"]


async def test_non_mcp_paths_are_never_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _serving(monkeypatch, token=True) as client:
        assert (await client.post("/no-such-route")).status_code == 401
        assert (await client.post("/no-such-route", headers=_AUTH)).status_code == 404
        assert (await client.get("/mcpx", headers=_AUTH)).status_code == 404
        assert _nonzero(await _mcp(client, _AUTH)) == {}


def test_the_module_level_state_carries_the_counters() -> None:
    assert isinstance(retrieval_app.app.state.mcp_metrics, McpMetrics)
    assert app.state.mcp_metrics.record_call is not None
