"""The ``search`` and ``retrieve`` MCP tools on the low-level ``Server`` (US-003)."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from collections.abc import AsyncIterator, Iterator
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from mcp import Client, Method, types
from mcp.shared.exceptions import MCPError
from starlette.datastructures import State

import retrieval_app
from mcp_surface import (
    TOOL_DESCRIPTIONS,
    TOOL_ROUTES,
    build_mcp_server,
    tool_definitions,
)
from model_fetcher import ModelMetrics
from models import (
    RetrievedContent,
    RetrieveRequest,
    SearchRequest,
    SearchResponse,
    Stage2Verdict,
    Stage3Verdict,
    TrustTier,
)
from pipeline import contract
from pipeline.extraction_limits import extraction_settings_from_config
from pipeline.orchestrator import PipelineError
from pipeline.policy_core import OperatorPolicy
from pipeline.retrieve_limits import RetrieveSettings
from pipeline.search_targets import SearchTargets
from pipeline.stage3_promptguard import PromptGuardSettings
from promptguard.classifier import PromptGuardClassifier
from retrieval_app import (
    ExtractionAdmissionController,
    ExtractionMetrics,
    RetrieveMetrics,
    SearchMetrics,
)
from tests.fakes import FakeContentCache, FakeSearchProvider
from tests.test_app import _borrowed_search_providers

_SENTINEL = "SENTINEL-7f3c9a1e-DO-NOT-ECHO"
_MODES = ["legacy", "auto"]


@pytest.fixture
def state() -> State:
    """The slice of ``app.state`` the two ``perform_*`` functions read."""
    st = State()
    st.classifier = PromptGuardClassifier()
    st.cache = FakeContentCache()
    config: dict[str, Any] = {}
    st.config = config
    st.retrieve_settings = RetrieveSettings()
    st.search_targets = SearchTargets()
    st.promptguard_threshold_default = 0.85
    st.operator_policy = OperatorPolicy()
    st.promptguard_settings = PromptGuardSettings()
    st.policy_domain_entries_max_bytes = 65536
    st.search_metrics = SearchMetrics()
    st.retrieve_metrics = RetrieveMetrics()
    st.policy_metrics = retrieval_app.PolicyMetrics()
    st.model_metrics = ModelMetrics()
    extraction = extraction_settings_from_config(config)
    st.extraction_settings = extraction
    st.extraction_metrics = ExtractionMetrics()
    st.classification_semaphore = asyncio.Semaphore(1)
    st.retrieve_admission = ExtractionAdmissionController.from_retrieve_settings(
        RetrieveSettings(), st.retrieve_metrics
    )
    return st


@pytest.fixture
async def http(state: State) -> AsyncIterator[httpx.AsyncClient]:
    for key, value in state._state.items():
        setattr(retrieval_app.app.state, key, value)
    transport = httpx.ASGITransport(app=retrieval_app.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def _content(**extra: Any) -> RetrievedContent:
    fields: dict[str, Any] = {
        "request_id": "req-fixed",
        "source_url": "https://example.com/a",
        "final_url": "https://example.com/a",
        "cache_hit": False,
        "title": "Example",
        "body": "Hello",
        "word_count": 1,
        "content_type": "html",
        "trust_score": 0.7,
        "trust_tier": TrustTier.STANDARD,
        "stage2_verdict": Stage2Verdict.CLEAN,
        "stage3_verdict": Stage3Verdict.SAFE,
        "promptguard_state": "scanned",
        "domain": "example.com",
    }
    return RetrievedContent(
        **{**fields, **extra},
    )


def _text(result: types.CallToolResult) -> str:
    return "".join(
        block.text for block in result.content if isinstance(block, types.TextContent)
    )


def _everything(result: types.CallToolResult) -> str:
    return json.dumps(result.model_dump(mode="json", by_alias=True))


# -- listing -----------------------------------------------------------------


def test_the_tool_table_is_search_and_retrieve() -> None:
    assert list(TOOL_ROUTES) == ["search", "retrieve"]
    assert TOOL_ROUTES["search"] == ("/search", SearchRequest, SearchResponse)
    assert TOOL_ROUTES["retrieve"] == ("/retrieve", RetrieveRequest, RetrievedContent)
    assert set(TOOL_DESCRIPTIONS) == set(TOOL_ROUTES)


def test_tool_definitions_are_the_models_schemas_byte_for_byte() -> None:
    tools = tool_definitions()
    assert [tool.name for tool in tools] == ["search", "retrieve"]
    for tool in tools:
        _route, request, response = TOOL_ROUTES[tool.name]
        assert tool.input_schema == request.model_json_schema(mode="validation")
        assert tool.output_schema == response.model_json_schema(mode="serialization")
        assert tool.description == TOOL_DESCRIPTIONS[tool.name]


@pytest.mark.parametrize("mode", _MODES)
async def test_list_tools_equals_tool_definitions_and_never_touches_state(
    mode: str,
) -> None:
    class Untouchable(State):
        def __getattr__(self, key: str) -> Any:
            raise AssertionError(f"listing touched state.{key}")

    server = build_mcp_server(Untouchable())
    async with Client(server, mode=mode) as client:
        listed = await client.list_tools()
    assert listed.tools == tool_definitions()
    assert [tool.name for tool in listed.tools] == ["search", "retrieve"]


def test_importing_mcp_surface_does_not_import_the_sdk() -> None:
    import subprocess

    code = (
        "import sys, mcp_surface; "
        "sys.exit(any(m == 'mcp' or m.startswith('mcp.') for m in sys.modules))"
    )
    assert (
        subprocess.run([sys.executable, "-I", "-c", code], check=False).returncode == 0
    )


# -- success -----------------------------------------------------------------


@pytest.mark.parametrize("mode", _MODES)
async def test_retrieve_returns_the_http_body_as_structured_content_and_text(
    mode: str, state: State, http: httpx.AsyncClient
) -> None:
    content = _content()
    args: dict[str, Any] = {
        "url": "https://example.com/a",
        "promptguard_threshold": 0.4,
        "trusted_domains": ["example.com"],
    }
    server = build_mcp_server(state)
    with patch(
        "retrieval_app.run_retrieve_pipeline", new=AsyncMock(return_value=content)
    ):
        async with Client(server, mode=mode) as client:
            result = await client.call_tool("retrieve", args)
        direct = await retrieval_app.perform_retrieve(
            state, RetrieveRequest.model_validate(args)
        )
        resp = await http.post("/retrieve", json=args)

    assert result.is_error is False
    assert result.structured_content == direct.model_dump(mode="json")
    assert result.structured_content == resp.json()
    assert result.structured_content["ignored_policy_inputs"] == ["trusted_not_granted"]
    assert result.structured_content["effective_promptguard_threshold"] == 0.4
    assert "enforcement" in result.structured_content
    assert len(result.content) == 1
    assert json.loads(_text(result)) == result.structured_content


@pytest.mark.parametrize("mode", _MODES)
async def test_search_returns_the_http_body_as_structured_content_and_text(
    mode: str, state: State, http: httpx.AsyncClient
) -> None:
    fixed = SearchResponse(
        results=[], request_id="s-fixed", query="q", provider_used="searxng"
    )
    args: dict[str, Any] = {"query": "q", "promptguard_threshold": 0.4}
    server = build_mcp_server(state)
    with patch("retrieval_app.run_search_pipeline", new=AsyncMock(return_value=fixed)):
        async with Client(server, mode=mode) as client:
            result = await client.call_tool("search", args)
        direct = await retrieval_app.perform_search(
            state, SearchRequest.model_validate(args)
        )
        resp = await http.post("/search", json=args)

    assert result.is_error is False
    assert result.structured_content == direct.model_dump(mode="json")
    assert result.structured_content == resp.json()
    assert result.structured_content["effective_promptguard_threshold"] == 0.4
    assert json.loads(_text(result)) == result.structured_content


async def test_a_quarantined_retrieve_is_a_successful_call(state: State) -> None:
    content = _content(injection_detected=True, body="", word_count=0)
    server = build_mcp_server(state)
    with patch(
        "retrieval_app.run_retrieve_pipeline", new=AsyncMock(return_value=content)
    ):
        async with Client(server) as client:
            result = await client.call_tool("retrieve", {"url": "https://example.com"})
    assert result.is_error is False
    assert result.structured_content["injection_detected"] is True
    assert result.structured_content["body"] == ""


async def test_a_signals_only_flagged_search_is_a_successful_call(
    state: State,
) -> None:
    state.operator_policy = OperatorPolicy(route_enforcement={"search": "signals_only"})
    fixed = SearchResponse(
        results=[],
        request_id="s-fixed",
        query="q",
        provider_used="searxng",
        flagged_results=2,
    )
    server = build_mcp_server(state)
    with patch("retrieval_app.run_search_pipeline", new=AsyncMock(return_value=fixed)):
        async with Client(server) as client:
            result = await client.call_tool("search", {"query": "q"})
    assert result.is_error is False
    assert result.structured_content["flagged_results"] == 2
    assert result.structured_content["enforcement"] == "signals_only"


# -- errors ------------------------------------------------------------------


async def test_busy_keeps_its_code_and_matches_the_http_422_body(
    state: State, http: httpx.AsyncClient
) -> None:
    error = PipelineError("busy", "admission_queue_full", "req-busy")
    errors: list[str] = []
    server = build_mcp_server(state, on_tool_error=errors.append)
    with patch("retrieval_app.run_retrieve_pipeline", new=AsyncMock(side_effect=error)):
        async with Client(server) as client:
            result = await client.call_tool("retrieve", {"url": "https://example.com"})
        resp = await http.post("/retrieve", json={"url": "https://example.com"})

    assert resp.status_code == 422
    assert result.is_error is True
    assert result.structured_content == resp.json()
    assert result.structured_content["error"] == "busy"
    assert _text(result) == "busy: admission_queue_full"
    assert errors == ["busy"]


async def test_a_policy_refusal_matches_the_http_422_body(
    state: State, http: httpx.AsyncClient
) -> None:
    brave = FakeSearchProvider(name="brave", paid=True)
    args: dict[str, Any] = {"query": "q", "allow_paid_fallback": False}
    state.search_providers = [brave]
    state.search_key_capabilities = ()
    server = build_mcp_server(state)
    with (
        _borrowed_search_providers([brave]),
        patch("retrieval_app.run_search_pipeline", new=AsyncMock()),
    ):
        async with Client(server) as client:
            result = await client.call_tool("search", args)
        resp = await http.post("/search", json=args)

    assert resp.status_code == 422
    assert result.is_error is True
    body = resp.json()
    assert set(result.structured_content) == set(body)
    for key in ("error", "reason"):
        assert result.structured_content[key] == body[key]
    assert result.structured_content["error"] == "search_unavailable"
    assert result.structured_content["reason"] == contract.POLICY_EXCLUDED_ALL_PROVIDERS


async def test_an_unexpected_exception_is_the_fixed_text_and_logs_only_the_type(
    state: State, caplog: pytest.LogCaptureFixture
) -> None:
    class BoomError(RuntimeError):
        pass

    errors: list[str] = []
    server = build_mcp_server(state, on_tool_error=errors.append)
    with (
        caplog.at_level(logging.DEBUG),
        patch(
            "retrieval_app.run_retrieve_pipeline",
            new=AsyncMock(side_effect=BoomError(_SENTINEL)),
        ),
    ):
        async with Client(server) as client:
            result = await client.call_tool("retrieve", {"url": "https://example.com"})

    assert result.is_error is True
    assert _text(result) == "internal error"
    assert result.structured_content is None
    assert _SENTINEL not in _everything(result)
    assert _SENTINEL not in caplog.text
    lines = [r.getMessage() for r in caplog.records if r.name == "mcp_surface"]
    assert lines == ["mcp_tool_internal_error — BoomError"]
    assert errors == ["internal"]


# -- the sentinel ------------------------------------------------------------


async def test_a_rejected_argument_value_is_not_echoed(
    state: State, caplog: pytest.LogCaptureFixture
) -> None:
    errors: list[str] = []
    server = build_mcp_server(state, on_tool_error=errors.append)
    with caplog.at_level(logging.DEBUG):
        async with Client(server) as client:
            result = await client.call_tool(
                "retrieve", {"url": "https://example.com", "extract_mode": _SENTINEL}
            )
    assert result.is_error is True
    assert _text(result) == "invalid arguments"
    detail = result.structured_content["detail"]
    assert detail
    assert _SENTINEL not in _everything(result)
    assert _SENTINEL not in caplog.text
    assert errors == ["invalid_arguments"]


async def test_an_unknown_argument_key_is_not_echoed(
    state: State, caplog: pytest.LogCaptureFixture
) -> None:
    """Models ignore extras on HTTP, so the call succeeds; the key goes nowhere."""
    fixed = SearchResponse(
        results=[], request_id="s-fixed", query="q", provider_used="searxng"
    )
    server = build_mcp_server(state)
    with (
        caplog.at_level(logging.DEBUG),
        patch("retrieval_app.run_search_pipeline", new=AsyncMock(return_value=fixed)),
    ):
        async with Client(server) as client:
            ignored = await client.call_tool(
                "search", {"query": "q", _SENTINEL: _SENTINEL}
            )
            rejected = await client.call_tool(
                "search", {"query": 5, _SENTINEL: _SENTINEL}
            )
    assert ignored.is_error is False
    assert rejected.is_error is True
    assert _text(rejected) == "invalid arguments"
    for result in (ignored, rejected):
        assert _SENTINEL not in _everything(result)
    assert _SENTINEL not in caplog.text


async def test_an_unknown_tool_name_is_not_echoed_and_is_counted(
    state: State, caplog: pytest.LogCaptureFixture
) -> None:
    errors: list[str] = []
    server = build_mcp_server(state, on_tool_error=errors.append)
    with caplog.at_level(logging.DEBUG):
        async with Client(server) as client:
            result = await client.call_tool(_SENTINEL, {})
    assert result.is_error is True
    assert _text(result) == "unknown tool"
    assert _SENTINEL not in _everything(result)
    assert _SENTINEL not in caplog.text
    assert errors == ["unknown_tool"]


async def test_an_unknown_method_is_a_protocol_error_and_reaches_no_forage_log(
    state: State, caplog: pytest.LogCaptureFixture
) -> None:
    """The SDK echoes the method in ``error.data``; the US-004 dispatcher scrubs it."""
    unknown = Method(_SENTINEL, types.RequestParams, types.Result)
    server = build_mcp_server(state)
    with caplog.at_level(logging.DEBUG):
        async with Client(server) as client:
            with pytest.raises(MCPError):
                await client.request(unknown, types.RequestParams())
    forage_lines = [
        r.getMessage()
        for r in caplog.records
        if r.name in {"mcp_surface", "retrieval_app"}
    ]
    assert all(_SENTINEL not in line for line in forage_lines)


# -- posture -----------------------------------------------------------------


def test_the_tool_descriptions_are_covered_by_the_posture_wording_scan() -> None:
    from tests.test_posture_wording import STALE_SENTENCES, served_text, stale_hits

    served = served_text()
    for name, text in TOOL_DESCRIPTIONS.items():
        assert served[f"served/mcp-tool/{name}"] == text
    assert stale_hits(served) == []
    # Negative control: the guard is referenced, never copied, so this file
    # carries no stale sentence of its own.
    stale = STALE_SENTENCES[0]
    assert stale_hits({"served/mcp-tool/search": stale + TOOL_DESCRIPTIONS["search"]})


@pytest.fixture(autouse=True)
def restore_app_state() -> Iterator[None]:
    saved = dict(retrieval_app.app.state._state)
    yield
    retrieval_app.app.state._state.clear()
    retrieval_app.app.state._state.update(saved)
