"""Every MCP tool mirrors an HTTP route, in its models and in the function it calls.

The rule runs tool -> route, never route -> tool: ``/extract`` is an upload and
``/health`` / ``/metrics`` are operator endpoints, so none of them is a tool.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.routing import APIRoute
from mcp import Client, types
from pydantic import BaseModel
from starlette.datastructures import State
from starlette.routing import BaseRoute

import retrieval_app
from mcp_surface import TOOL_ROUTES, build_mcp_server, tool_definitions
from models import RetrieveRequest, SearchRequest, SearchResponse
from tests.mcp_support import make_content as _content
from tests.mcp_support import make_tool_state


@pytest.fixture
def state() -> State:
    """The slice of ``app.state`` the two ``perform_*`` functions read."""
    return make_tool_state()


ToolRoutes = Mapping[str, tuple[str, type[BaseModel], type[BaseModel]]]


def check_tool_mirrors(
    tool_routes: ToolRoutes,
    api_routes: Sequence[BaseRoute],
    listed_tools: Sequence[types.Tool],
) -> list[str]:
    """Return every way the served tools fail to mirror HTTP routes (empty: fine)."""
    problems: list[str] = []
    listed = {tool.name: tool for tool in listed_tools}
    for name in sorted(listed.keys() - tool_routes.keys()):
        problems.append(f"{name}: served as a tool but missing from TOOL_ROUTES")
    for name, (path, request, response) in tool_routes.items():
        matches = [
            r
            for r in api_routes
            if isinstance(r, APIRoute)
            and r.path == path
            and "POST" in (r.methods or set())
        ]
        if not matches:
            problems.append(f"{name}: no POST route at {path}")
        else:
            route = matches[0]
            params = route.dependant.body_params
            body = params[0].field_info.annotation if params else None
            if body is not request:
                problems.append(f"{name}: route {path} takes a different request model")
            if route.response_model is not response:
                problems.append(f"{name}: route {path} has a different response model")
        tool = listed.get(name)
        if tool is None:
            problems.append(f"{name}: in TOOL_ROUTES but not served")
            continue
        if tool.input_schema != request.model_json_schema(mode="validation"):
            problems.append(f"{name}: listed inputSchema differs from its model")
        if tool.output_schema != response.model_json_schema(mode="serialization"):
            problems.append(f"{name}: listed outputSchema differs from its model")
    return problems


class _Other(BaseModel):
    x: int = 0


def _routes() -> list[BaseRoute]:
    return list(retrieval_app.app.routes)


def test_the_real_app_and_tool_routes_mirror() -> None:
    assert check_tool_mirrors(TOOL_ROUTES, _routes(), tool_definitions()) == []


def test_a_tool_without_a_route_is_a_problem() -> None:
    routes = [r for r in _routes() if getattr(r, "path", "") != "/search"]
    problems = check_tool_mirrors(TOOL_ROUTES, routes, tool_definitions())
    assert any("search: no POST route" in p for p in problems)


def test_a_route_at_the_path_that_is_not_post_is_a_problem() -> None:
    routes = [r for r in _routes() if getattr(r, "path", "") != "/search"]
    routes.append(
        APIRoute("/search", lambda: None, methods=["GET"], response_model=None)
    )
    problems = check_tool_mirrors(TOOL_ROUTES, routes, tool_definitions())
    assert any("search: no POST route" in p for p in problems)


def test_a_different_request_model_is_a_problem() -> None:
    mapping: ToolRoutes = {
        **TOOL_ROUTES,
        "search": ("/search", _Other, SearchResponse),
    }
    problems = check_tool_mirrors(mapping, _routes(), tool_definitions())
    assert any(
        "search: route /search takes a different request model" in p for p in problems
    )


def test_a_different_response_model_is_a_problem() -> None:
    mapping: ToolRoutes = {
        **TOOL_ROUTES,
        "retrieve": ("/retrieve", RetrieveRequest, _Other),
    }
    problems = check_tool_mirrors(mapping, _routes(), tool_definitions())
    assert any(
        "retrieve: route /retrieve has a different response model" in p
        for p in problems
    )


@pytest.mark.parametrize("field", ["input_schema", "output_schema"])
def test_a_listed_schema_that_differs_from_its_model_is_a_problem(field: str) -> None:
    tools = tool_definitions()
    broken = copy.deepcopy(tools[0])
    schema = cast(dict[str, Any], getattr(broken, field))
    schema["properties"]["__drift__"] = {"type": "string"}
    problems = check_tool_mirrors(TOOL_ROUTES, _routes(), [broken, *tools[1:]])
    label = "inputSchema" if field == "input_schema" else "outputSchema"
    assert any(f"listed {label} differs" in p for p in problems)


def test_a_served_tool_missing_from_tool_routes_is_a_problem() -> None:
    extra = types.Tool(name="extra", input_schema={"type": "object"})
    problems = check_tool_mirrors(TOOL_ROUTES, _routes(), [*tool_definitions(), extra])
    assert problems == ["extra: served as a tool but missing from TOOL_ROUTES"]


def test_a_mapped_tool_that_is_not_served_is_a_problem() -> None:
    problems = check_tool_mirrors(TOOL_ROUTES, _routes(), tool_definitions()[:1])
    assert any("in TOOL_ROUTES but not served" in p for p in problems)


@pytest.mark.parametrize("mode", ["legacy", "auto"])
async def test_each_tool_call_reaches_the_shared_function(
    mode: str, state: State
) -> None:
    search_sentinel = SearchResponse(
        results=[], request_id="s-sentinel", query="sentinel", provider_used="x"
    )
    retrieve_sentinel = _content().model_copy(update={"request_id": "r-sentinel"})
    server = build_mcp_server(state)
    with (
        patch(
            "retrieval_app.perform_search",
            new=AsyncMock(return_value=search_sentinel),
        ) as search,
        patch(
            "retrieval_app.perform_retrieve",
            new=AsyncMock(return_value=retrieve_sentinel),
        ) as retrieve,
    ):
        async with Client(server, mode=mode) as client:
            s = await client.call_tool("search", {"query": "q"})
            r = await client.call_tool("retrieve", {"url": "https://example.com"})
    assert s.is_error is False and r.is_error is False
    assert s.structured_content is not None
    assert s.structured_content["request_id"] == "s-sentinel"
    assert r.structured_content is not None
    assert r.structured_content["request_id"] == "r-sentinel"
    search.assert_awaited_once()
    retrieve.assert_awaited_once()
    assert isinstance(search.call_args.args[1], SearchRequest)
    assert isinstance(retrieve.call_args.args[1], RetrieveRequest)
