"""The stdio MCP relay's core, against an in-process Forage (US-001).

The relay's two halves are exercised without a socket: the upstream is the real
app behind ``httpx2.ASGITransport`` with its pipeline patched, and the stdio
side is replaced by an in-memory ``Client`` over the relay's ``Server``. The
fd-level stdout guarantees need a real process and live in
``tests/test_mcp_relay_stdout.py``.
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
from mcp import Client, ClientSession, types
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError

import model_fetcher
import retrieval_app
from mcp_relay import (
    MSG_URL_FRAGMENT,
    MSG_URL_QUERY,
    MSG_URL_SCHEME,
    MSG_URL_USERINFO,
    TEXT_UNSUPPORTED_RESULT,
    build_http_client,
    build_relay_server,
    check_url,
    open_upstream,
)
from models import RetrievedContent, Stage2Verdict, Stage3Verdict, TrustTier
from retrieval_app import app, lifespan
from tests.test_app import (
    _acquisition_that_never_loads,
    _LifespanCache,
    _park_the_retry,
)

_URL = "http://127.0.0.1:8020/mcp"
_REPO_ROOT = Path(__file__).resolve().parents[1]
_SENTINEL = "SENTINEL-2e9b41-DO-NOT-ECHO"
_ARGS: dict[str, Any] = {"url": "https://example.com/a"}


@pytest.fixture(autouse=True)
def restore_app_state() -> Generator[None]:
    saved = dict(app.state._state)
    yield
    app.state._state.clear()
    app.state._state.update(saved)


@pytest.fixture(autouse=True)
def quiet_boot(monkeypatch: pytest.MonkeyPatch) -> None:
    _park_the_retry(monkeypatch)
    monkeypatch.setattr(
        model_fetcher, "acquire_and_load", _acquisition_that_never_loads
    )
    monkeypatch.delenv("FORAGE_API_TOKEN", raising=False)
    monkeypatch.setenv("FORAGE_MCP_ENABLED", "1")
    monkeypatch.setattr(retrieval_app, "_load_config", _empty_config)


def _empty_config() -> dict[str, Any]:
    return {}


def _retrieved(**extra: Any) -> RetrievedContent:
    fields: dict[str, Any] = {
        "request_id": "req-fixed",
        "source_url": "https://example.com/a",
        "final_url": "https://example.com/a",
        "cache_hit": False,
        "title": "Example — ünïcode",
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
    return RetrievedContent(**{**fields, **extra})


class _FlakyTransport(httpx2.AsyncBaseTransport):
    """Delegates to the ASGI transport, failing while ``down`` is set."""

    def __init__(self, inner: httpx2.AsyncBaseTransport) -> None:
        self.inner = inner
        self.down = False

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        if self.down:
            raise httpx2.ConnectError("simulated upstream drop", request=request)
        return await self.inner.handle_async_request(request)


@asynccontextmanager
async def _upstream() -> AsyncGenerator[_FlakyTransport]:
    with patch("retrieval_app.ContentCache") as factory:
        factory.return_value = _LifespanCache(connected=True)
        async with lifespan(app):
            yield _FlakyTransport(httpx2.ASGITransport(app=app))


@asynccontextmanager
async def _relay(transport: httpx2.AsyncBaseTransport) -> AsyncGenerator[Client]:
    """An in-memory MCP client talking to the relay's server over a live upstream."""
    async with (
        open_upstream(_URL, transport) as session,
        Client(build_relay_server(session), mode="legacy") as client,
    ):
        yield client


@asynccontextmanager
async def _both() -> AsyncGenerator[tuple[Client, Client]]:
    """The relay's client and a direct ``/mcp`` client, over one upstream."""
    async with (
        _upstream() as transport,
        _relay(transport) as relayed,
        _direct(transport) as direct,
    ):
        yield relayed, direct


@asynccontextmanager
async def _direct(transport: httpx2.AsyncBaseTransport) -> AsyncGenerator[Client]:
    async with httpx2.AsyncClient(transport=transport) as http_client:
        stream = streamable_http_client(_URL, http_client=http_client)
        async with Client(stream, mode="legacy") as client:
            yield client


def _wire(model: types.CallToolResult | types.ListToolsResult) -> dict[str, Any]:
    return model.model_dump(mode="json", by_alias=True)


# -- forwarding ---------------------------------------------------------------


async def test_the_relay_lists_exactly_the_upstreams_tools() -> None:
    async with _both() as (relayed, direct):
        via_relay = await relayed.list_tools()
        via_http = await direct.list_tools()
    assert [t.name for t in via_relay.tools] == ["search", "retrieve"]
    assert _wire(via_relay) == _wire(via_http)


async def test_a_call_through_the_relay_equals_a_direct_call() -> None:
    pipeline = AsyncMock(return_value=_retrieved())
    with patch("retrieval_app.run_retrieve_pipeline", new=pipeline):
        async with _both() as (relayed, direct):
            via_relay = await relayed.call_tool("retrieve", _ARGS)
            via_http = await direct.call_tool("retrieve", _ARGS)
    assert via_relay.is_error is False
    assert via_relay.structured_content is not None
    assert via_relay.structured_content["body"] == "Hello"
    assert via_relay.structured_content["title"] == "Example — ünïcode"
    assert _wire(via_relay) == _wire(via_http)


async def test_an_upstream_tool_error_passes_through_unchanged() -> None:
    # Invalid arguments and an unknown tool are both tool-level errors.
    calls: list[tuple[str, dict[str, Any]]] = [("retrieve", {}), ("no_such_tool", {})]
    async with _both() as (relayed, direct):
        for name, arguments in calls:
            via_relay = await relayed.call_tool(name, arguments)
            via_http = await direct.call_tool(name, arguments)
            assert via_relay.is_error is True
            assert _wire(via_relay) == _wire(via_http)


async def test_the_relay_advertises_only_the_tools_capability() -> None:
    async with _upstream() as transport, _relay(transport) as relayed:
        capabilities = relayed.server_capabilities
    assert capabilities is not None
    assert capabilities.tools is not None
    for other in ("resources", "prompts", "logging", "completions"):
        assert getattr(capabilities, other, None) is None


# -- drops --------------------------------------------------------------------


async def test_a_dropped_upstream_fails_one_call_and_the_next_succeeds() -> None:
    pipeline = AsyncMock(return_value=_retrieved())
    with patch("retrieval_app.run_retrieve_pipeline", new=pipeline):
        async with _upstream() as transport:
            async with _relay(transport) as relayed:
                assert (await relayed.call_tool("retrieve", _ARGS)).is_error is False
                transport.down = True
                with pytest.raises(MCPError) as info:
                    await relayed.call_tool("retrieve", _ARGS)
                assert info.value.message.startswith("Forage not reachable at ")
                transport.down = False
                again = await relayed.call_tool("retrieve", _ARGS)
                assert again.is_error is False
                transport.down = True
                with pytest.raises(MCPError):
                    await relayed.list_tools()
                transport.down = False
                assert len((await relayed.list_tools()).tools) == 2


async def test_startup_fails_eagerly_when_the_upstream_is_down() -> None:
    async with _upstream() as transport:
        transport.down = True
        with pytest.raises(Exception):  # noqa: B017 - any failure aborts startup
            async with open_upstream(_URL, transport):
                pytest.fail("the probe must fail before the session is yielded")


# -- the handlers, against a stand-in session ---------------------------------


class _StubSession:
    def __init__(self) -> None:
        self.list_params: list[types.PaginatedRequestParams | None] = []
        self.call_result: object = types.CallToolResult(content=[])

    async def list_tools(
        self, *, params: types.PaginatedRequestParams | None = None
    ) -> types.ListToolsResult:
        self.list_params.append(params)
        cursor = params.cursor if params is not None else None
        tool = types.Tool(name=f"tool-{cursor}", input_schema={"type": "object"})
        return types.ListToolsResult(
            tools=[tool], next_cursor=None if cursor == "p2" else "p2"
        )

    async def call_tool(self, *_args: object, **_kwargs: object) -> object:
        return self.call_result


async def test_the_cursor_goes_upstream_and_the_next_cursor_comes_back() -> None:
    stub = _StubSession()
    server = build_relay_server(cast(ClientSession, stub))
    async with Client(server, mode="legacy") as client:
        first = await client.list_tools()
        assert [t.name for t in first.tools] == ["tool-None"]
        assert first.next_cursor == "p2"
        second = await client.list_tools(cursor="p2")
        assert [t.name for t in second.tools] == ["tool-p2"]
        assert second.next_cursor is None
    assert [p.cursor if p else None for p in stub.list_params] == [None, "p2"]


async def test_a_non_tool_result_becomes_a_fixed_mcp_error() -> None:
    stub = _StubSession()
    stub.call_result = types.InputRequiredResult(
        input_requests={}, request_state=_SENTINEL
    )
    server = build_relay_server(cast(ClientSession, stub))
    async with Client(server, mode="legacy") as client:
        with pytest.raises(MCPError) as info:
            await client.call_tool("anything", {})
    assert info.value.message == TEXT_UNSUPPORTED_RESULT
    assert _SENTINEL not in str(info.value)


# -- the HTTP client ----------------------------------------------------------


def test_the_http_client_ignores_the_environment_and_redirects() -> None:
    client = build_http_client()
    assert client.trust_env is False
    assert client.follow_redirects is False
    assert client.timeout == httpx2.Timeout(30.0, read=300.0)
    assert client.timeout.read == 300.0
    assert client.timeout.connect == 30.0


async def test_a_proxy_in_the_environment_is_not_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:9")
    async with build_http_client() as client:
        mounts = client._mounts
        assert mounts == {}


# -- the URL ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "message"),
    [
        ("http://user:pw@127.0.0.1:8020/mcp", MSG_URL_USERINFO),
        ("http://user@127.0.0.1:8020/mcp", MSG_URL_USERINFO),
        ("http://127.0.0.1:8020/mcp?token=x", MSG_URL_QUERY),
        ("http://127.0.0.1:8020/mcp?", MSG_URL_QUERY),
        ("http://127.0.0.1:8020/mcp#frag", MSG_URL_FRAGMENT),
        ("http://127.0.0.1:8020/mcp#", MSG_URL_FRAGMENT),
        ("ftp://127.0.0.1/mcp", MSG_URL_SCHEME),
        ("127.0.0.1:8020/mcp", MSG_URL_SCHEME),
        ("http:///mcp", MSG_URL_SCHEME),
        ("http://127.0.0.1:notaport/mcp", MSG_URL_SCHEME),
        ("", MSG_URL_SCHEME),
    ],
)
def test_a_bad_url_is_refused_with_a_fixed_message(url: str, message: str) -> None:
    assert check_url(url) == message
    assert url == "" or url not in message


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8020/mcp",
        "https://forage.internal/mcp",
        "http://[::1]:8020/mcp",
    ],
)
def test_a_good_url_is_accepted(url: str) -> None:
    assert check_url(url) is None


def _run_relay(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "mcp_relay", *args],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        stdin=subprocess.DEVNULL,
        check=False,
    )


@pytest.mark.parametrize(
    "url",
    [
        f"http://user:{_SENTINEL}@127.0.0.1:8020/mcp",
        f"http://127.0.0.1:8020/mcp?{_SENTINEL}=1",
        f"http://127.0.0.1:8020/mcp#{_SENTINEL}",
    ],
)
def test_the_process_refuses_a_bad_url_without_echoing_it(url: str) -> None:
    done = _run_relay("--url", url)
    assert done.returncode == 2
    assert done.stdout == ""
    assert done.stderr.startswith("mcp_relay: ")
    assert _SENTINEL not in done.stderr


def test_a_bad_argument_exits_2_without_echoing_it() -> None:
    for args in (["--token", _SENTINEL], [], ["--url"], [_SENTINEL]):
        done = _run_relay(*args)
        assert done.returncode == 2
        assert done.stdout == ""
        assert _SENTINEL not in done.stderr
        assert "usage:" in done.stderr


def test_a_run_failure_names_the_error_type_and_never_its_message() -> None:
    from mcp_relay import _error_type

    assert _error_type(ValueError("SENTINEL")) == "ValueError"
    group = ExceptionGroup("outer", [ExceptionGroup("inner", [OSError("SENTINEL")])])
    assert _error_type(group) == "OSError"
    pair = ExceptionGroup("two", [OSError("a"), ValueError("b")])
    assert _error_type(pair) == "ExceptionGroup"
