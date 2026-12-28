"""``/mcp`` served per lifespan, behind Host/Origin and the token (US-004)."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import httpx2
import pytest
from mcp import Client, Method, types
from mcp.client.streamable_http import streamable_http_client

import model_fetcher
import retrieval_app
from mcp_surface import (
    ERROR_TEXTS,
    fixed_internal_error_body,
    scrub_response_body,
    scrubbed_response,
)
from models import (
    RetrievedContent,
    Stage2Verdict,
    Stage3Verdict,
    TrustTier,
)
from retrieval_app import app, lifespan
from tests.test_app import (
    _acquisition_that_never_loads,
    _LifespanCache,
    _park_the_retry,
)

_TOKEN = "mcp-test-token-" + "a" * 32
_HOST = "127.0.0.1:8020"
_URL = f"http://{_HOST}/mcp"
_SENTINEL = "SENTINEL-4d1b7c-DO-NOT-ECHO"
_INIT: dict[str, Any] = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "tools/list",
    "params": {},
}


@pytest.fixture(autouse=True)
def restore_app_state() -> Generator[None]:
    """A lifespan rewrites ``app.state``; put it back for the next test file."""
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
    monkeypatch.delenv("FORAGE_MCP_ENABLED", raising=False)


@asynccontextmanager
async def _serving(
    monkeypatch: pytest.MonkeyPatch,
    *,
    enabled: bool = True,
    token: bool = False,
    config: dict[str, Any] | None = None,
    root_path: str = "",
) -> AsyncGenerator[httpx.AsyncClient]:
    monkeypatch.setattr(retrieval_app, "_load_config", lambda: config or {})
    if enabled:
        monkeypatch.setenv("FORAGE_MCP_ENABLED", "1")
    else:
        monkeypatch.delenv("FORAGE_MCP_ENABLED", raising=False)
    if token:
        monkeypatch.setenv("FORAGE_API_TOKEN", _TOKEN)
    with patch("retrieval_app.ContentCache") as factory:
        factory.return_value = _LifespanCache(connected=True)
        async with lifespan(app):
            transport = httpx.ASGITransport(app=app, root_path=root_path)
            async with httpx.AsyncClient(
                transport=transport, base_url=f"http://{_HOST}"
            ) as client:
                yield client


def _post(client: httpx.AsyncClient, path: str = "/mcp", **kw: Any) -> Any:
    headers = {
        "content-type": "application/json",
        "accept": "application/json, text/event-stream",
        **kw.pop("headers", {}),
    }
    return client.post(path, headers=headers, json=kw.pop("json", _INIT), **kw)


# -- the gate and the 404 ----------------------------------------------------


async def test_a_closed_gate_answers_the_unknown_route_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _serving(monkeypatch, enabled=False) as client:
        unknown = await client.post("/no-such-route")
        for path in ("/mcp", "/mcp/"):
            response = await _post(client, path)
            assert response.status_code == 404
            assert response.json() == unknown.json()
            assert response.headers["content-type"] == unknown.headers["content-type"]


async def test_outside_a_lifespan_every_mcp_path_is_the_404() -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=f"http://{_HOST}") as c:
        unknown = await c.get("/no-such-route")
        for path in ("/mcp", "/mcp/", "/mcp//", "/mcp/x"):
            response = await _post(c, path)
            assert response.status_code == 404
            assert response.json() == unknown.json()


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("method", ["POST", "GET"])
@pytest.mark.parametrize("path", ["/mcp", "/mcp/", "/mcp//", "/mcp/x"])
async def test_nothing_under_mcp_is_ever_redirected(
    monkeypatch: pytest.MonkeyPatch, enabled: bool, method: str, path: str
) -> None:
    async with _serving(monkeypatch, enabled=enabled) as client:
        response = await client.request(
            method,
            path,
            headers={"host": "evil.example", "content-type": "application/json"},
            content=json.dumps(_INIT),
        )
        assert not 300 <= response.status_code < 400
        assert "location" not in response.headers


async def test_other_paths_under_the_prefix_are_the_unknown_route_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _serving(monkeypatch) as client:
        unknown = await client.post("/no-such-route")
        for path in ("/mcp//", "/mcp/x", "/mcp/tools"):
            response = await _post(client, path)
            assert response.status_code == 404
            assert response.json() == unknown.json()
        # `/mcpx` is not under the prefix; the router answers it.
        assert (await _post(client, "/mcpx")).status_code == 404


async def test_the_gate_follows_the_lifespan(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _serving(monkeypatch) as client:
        assert (await _post(client)).status_code == 200
        assert app.state.mcp_app is not None
    assert app.state.mcp_app is None
    # A second entry builds a fresh manager rather than re-entering run().
    async with _serving(monkeypatch) as client:
        assert (await _post(client)).status_code == 200


async def test_root_path_is_stripped_before_claiming(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _serving(monkeypatch, root_path="/pfx") as client:
        response = await _post(client, "/pfx/mcp")
        assert response.status_code == 200
        assert [t["name"] for t in response.json()["result"]["tools"]] == [
            "search",
            "retrieve",
        ]
        assert (await _post(client, "/pfx/mcp//")).status_code == 404
    async with _serving(monkeypatch, enabled=False, root_path="/pfx") as client:
        assert (await _post(client, "/pfx/mcp")).status_code == 404


# -- served ------------------------------------------------------------------


async def test_get_and_delete_are_405_in_stateless_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _serving(monkeypatch) as client:
        assert (await client.get("/mcp")).status_code == 405
        assert (await client.delete("/mcp")).status_code == 405


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_the_sdk_client_lists_both_tools_in_both_modes(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    async with _serving(monkeypatch):
        http_client = httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url=f"http://{_HOST}"
        )
        async with http_client:
            transport = streamable_http_client(_URL, http_client=http_client)
            async with Client(transport, mode=mode) as client:
                tools = await client.list_tools()
                assert [t.name for t in tools.tools] == ["search", "retrieve"]
                if mode == "auto":
                    assert client.protocol_version == "2026-07-28"


async def test_a_probe_of_a_newer_version_gets_the_supported_list_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe: dict[str, Any] = {
        **_INIT,
        "params": {
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": "2999-01-01",
                "io.modelcontextprotocol/clientCapabilities": {},
            }
        },
    }
    async with _serving(monkeypatch) as client:
        response = await _post(
            client,
            json=probe,
            headers={
                "mcp-protocol-version": "2999-01-01",
                "mcp-method": "tools/list",
            },
        )
        error = response.json()["error"]
        assert error["code"] == -32022
        assert error["message"] == ERROR_TEXTS[-32022]
        assert "2026-07-28" in error["data"]["supported"]
        # A bare date is the only echo, and the SDK client needs the field.
        assert error["data"]["requested"] == "2999-01-01"


async def test_an_unknown_method_is_not_echoed(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _serving(monkeypatch) as client:
        response = await _post(
            client,
            json={"jsonrpc": "2.0", "id": 7, "method": _SENTINEL, "params": {}},
        )
        assert _SENTINEL not in response.text
        error = response.json()["error"]
        assert set(error) == {"code", "message"}
        assert error["message"] == ERROR_TEXTS[error["code"]]
        assert response.json()["id"] == 7
        assert int(response.headers["content-length"]) == len(response.content)


async def test_the_sdk_client_unknown_method_carries_no_sentinel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp.shared.exceptions import MCPError

    async with _serving(monkeypatch):
        http_client = httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url=f"http://{_HOST}"
        )
        async with http_client:
            transport = streamable_http_client(_URL, http_client=http_client)
            async with Client(transport, mode="legacy") as client:
                with pytest.raises(MCPError) as info:
                    await client.request(
                        Method(_SENTINEL, types.RequestParams, types.Result),
                        types.RequestParams(),
                    )
                assert _SENTINEL not in str(info.value)


# -- Host, Origin, size ------------------------------------------------------


async def test_a_bad_host_is_421_and_a_bad_origin_403(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _serving(monkeypatch) as client:
        assert (
            await _post(client, headers={"host": "evil.example"})
        ).status_code == 421
        assert (
            await _post(client, headers={"origin": "http://evil.example"})
        ).status_code == 403
        assert (await _post(client)).status_code == 200


async def test_a_refused_host_or_origin_value_never_reaches_the_log(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    async with _serving(monkeypatch) as client:
        await _post(client, headers={"host": "evil-host-sentinel.example"})
        await _post(client, headers={"origin": "http://evil-origin-sentinel.example"})
    assert "evil-host-sentinel" not in caplog.text
    assert "evil-origin-sentinel" not in caplog.text
    messages = [r.getMessage() for r in caplog.records]
    assert "Invalid Host header" in messages
    assert "Invalid Origin header" in messages


async def test_the_operator_allowlists_are_applied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = {
        "mcp": {
            "allowed_hosts": ["forage.internal:*"],
            "allowed_origins": ["https://app.example"],
        }
    }
    async with _serving(monkeypatch, config=config) as client:
        assert (await _post(client)).status_code == 421
        ok = await _post(
            client,
            headers={"host": "forage.internal:8020", "origin": "https://app.example"},
        )
        assert ok.status_code == 200
        bad = await _post(
            client,
            headers={"host": "forage.internal:8020", "origin": "https://other.example"},
        )
        assert bad.status_code == 403


async def test_a_body_over_4_mib_is_413(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _serving(monkeypatch) as client:
        response = await client.post(
            "/mcp",
            headers={
                "content-type": "application/json",
                "accept": "application/json, text/event-stream",
            },
            content=b"x" * (4 * 1024 * 1024 + 1),
        )
        assert response.status_code == 413


# -- the token ---------------------------------------------------------------


async def test_the_token_guards_mcp_and_health_stays_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _serving(monkeypatch, token=True) as client:
        refused = await _post(client)
        assert refused.status_code == 401
        assert refused.headers["www-authenticate"] == "Bearer"
        reference = await client.get("/metrics")
        assert refused.json() == reference.json()
        served = await _post(client, headers={"authorization": f"Bearer {_TOKEN}"})
        assert served.status_code == 200
        assert (await client.get("/health")).status_code == 200


async def test_with_a_token_and_a_closed_gate_auth_answers_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _serving(monkeypatch, enabled=False, token=True) as client:
        assert (await _post(client)).status_code == 401
        authed = await _post(client, headers={"authorization": f"Bearer {_TOKEN}"})
        assert authed.status_code == 404


async def test_extract_middlewares_pass_mcp_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _serving(monkeypatch) as client:
        before = app.state.extraction_metrics.__dict__.copy()
        assert (await _post(client)).status_code == 200
        assert app.state.extraction_metrics.__dict__ == before


# -- the scrub (pure) --------------------------------------------------------


def _err(code: int, **extra: Any) -> bytes:
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "error": {"code": code, "message": _SENTINEL, **extra},
        }
    ).encode()


def test_scrub_replaces_text_and_drops_data() -> None:
    out = json.loads(scrub_response_body(_err(-32601, data={"method": _SENTINEL})))
    assert out == {
        "jsonrpc": "2.0",
        "id": 3,
        "error": {"code": -32601, "message": ERROR_TEXTS[-32601]},
    }


def test_scrub_gives_unknown_codes_the_generic_text() -> None:
    out = json.loads(scrub_response_body(_err(-31999)))
    assert out["error"]["code"] == -31999
    assert _SENTINEL not in json.dumps(out)


def test_scrub_keeps_the_supported_versions_and_never_a_free_form_echo() -> None:
    body = _err(-32022, data={"supported": ["a", 1, "b"], "requested": _SENTINEL})
    out = json.loads(scrub_response_body(body))
    assert out["error"]["data"] == {"supported": ["a", "b"], "requested": ""}
    for hostile in ("2026-07-28x", "2026-07-28\n", " 2026-07-28", 20260728):
        body = _err(-32022, data={"supported": ["a"], "requested": hostile})
        out = json.loads(scrub_response_body(body))
        assert out["error"]["data"]["requested"] == ""
    body = _err(-32022, data={"supported": ["a"], "requested": "2999-01-01", "x": 1})
    out = json.loads(scrub_response_body(body))
    assert out["error"]["data"] == {"supported": ["a"], "requested": "2999-01-01"}


def test_scrub_leaves_results_byte_identical_and_nested_errors_alone() -> None:
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"structuredContent": {"error": {"code": 1, "message": "m"}}},
        }
    ).encode()
    assert scrub_response_body(body) == body


def test_scrub_handles_batches() -> None:
    batch = json.dumps(
        [json.loads(_err(-32601)), {"jsonrpc": "2.0", "id": 2, "result": {}}]
    ).encode()
    out = json.loads(scrub_response_body(batch))
    assert out[0]["error"]["message"] == ERROR_TEXTS[-32601]
    assert out[1] == {"jsonrpc": "2.0", "id": 2, "result": {}}


def test_scrub_fails_closed_on_non_json(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    assert scrub_response_body(b"not json " + _SENTINEL.encode()) == (
        fixed_internal_error_body()
    )
    assert [r.getMessage() for r in caplog.records] == [
        "mcp_response_replaced — invalid JSON body"
    ]


def test_scrubbed_response_keeps_a_bodyless_202_untouched() -> None:
    headers, body = scrubbed_response(202, [(b"x-keep", b"1")], b"")
    assert body == b""
    assert headers == [(b"x-keep", b"1"), (b"content-length", b"0")]


def test_scrubbed_response_replaces_a_non_json_body_and_logs_the_status_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    headers, body = scrubbed_response(
        200,
        [(b"Content-Type", b"text/plain"), (b"content-length", b"99")],
        _SENTINEL.encode(),
    )
    assert body == fixed_internal_error_body()
    assert headers == [
        (b"content-length", str(len(body)).encode()),
        (b"content-type", b"application/json"),
    ]
    assert _SENTINEL not in caplog.text
    assert [r.getMessage() for r in caplog.records] == [
        "mcp_response_replaced — non-JSON content type, status 200"
    ]


def test_scrubbed_response_rebuilds_a_json_error_and_fixes_the_length() -> None:
    raw = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "error": {"code": -32600, "message": _SENTINEL}}
    ).encode()
    headers, body = scrubbed_response(
        400, [(b"content-type", b"application/json; charset=utf-8")], raw
    )
    assert _SENTINEL.encode() not in body
    assert (b"content-length", str(len(body)).encode()) in headers


async def _run_scrubbed(
    headers: list[tuple[bytes, bytes]], chunks: list[bytes], status: int = 200
) -> list[dict[str, Any]]:
    sent: list[dict[str, Any]] = []

    async def send(message: Any) -> None:
        sent.append(message)

    wrapper = retrieval_app._scrubbing_send(send)
    await wrapper({"type": "http.response.start", "status": status, "headers": headers})
    for index, chunk in enumerate(chunks):
        await wrapper(
            {
                "type": "http.response.body",
                "body": chunk,
                "more_body": index < len(chunks) - 1,
            }
        )
    return sent


async def test_an_event_stream_response_is_replaced_with_the_fixed_error() -> None:
    sent = await _run_scrubbed(
        [(b"content-type", b"text/event-stream")], [b"data: " + _SENTINEL.encode()]
    )
    assert sent[1]["body"] == fixed_internal_error_body()
    headers = dict(sent[0]["headers"])
    assert headers[b"content-type"] == b"application/json"
    assert headers[b"content-length"] == str(len(sent[1]["body"])).encode()


async def test_a_chunked_json_response_is_buffered_and_scrubbed() -> None:
    body = _err(-32601)
    sent = await _run_scrubbed(
        [(b"content-type", b"application/json"), (b"content-length", b"999")],
        [body[:10], body[10:]],
    )
    assert len(sent) == 2
    assert _SENTINEL.encode() not in sent[1]["body"]
    assert (
        dict(sent[0]["headers"])[b"content-length"]
        == str(len(sent[1]["body"])).encode()
    )


async def test_an_empty_202_passes_through() -> None:
    sent = await _run_scrubbed([], [b""], status=202)
    assert sent[1]["body"] == b""


# -- served end to end (attempt 2) -------------------------------------------


def _retrieved() -> RetrievedContent:
    return RetrievedContent(
        request_id="req-fixed",
        source_url="https://example.com/a",
        final_url="https://example.com/a",
        cache_hit=False,
        title="Example",
        body="Hello",
        word_count=1,
        content_type="html",
        trust_score=0.7,
        trust_tier=TrustTier.STANDARD,
        stage2_verdict=Stage2Verdict.CLEAN,
        stage3_verdict=Stage3Verdict.SAFE,
        promptguard_state="scanned",
        domain="example.com",
    )


@asynccontextmanager
async def _sdk_client(mode: str) -> AsyncGenerator[Client]:
    http_client = httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url=f"http://{_HOST}"
    )
    async with http_client:
        transport = streamable_http_client(_URL, http_client=http_client)
        async with Client(transport, mode=mode) as client:
            yield client


_RETRIEVE_ARGS: dict[str, Any] = {"url": "https://example.com/a"}


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_the_sdk_client_calls_retrieve_over_http_in_both_modes(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    pipeline = AsyncMock(return_value=_retrieved())
    with patch("retrieval_app.run_retrieve_pipeline", new=pipeline):
        async with _serving(monkeypatch), _sdk_client(mode) as client:
            result = await client.call_tool("retrieve", _RETRIEVE_ARGS)
            expected = "2026-07-28" if mode == "auto" else "2025-11-25"
            assert client.protocol_version == expected
    assert pipeline.await_count == 1
    assert result.is_error is False
    assert result.structured_content is not None
    assert result.structured_content["body"] == "Hello"
    assert result.structured_content["request_id"] == "req-fixed"
    assert "enforcement" in result.structured_content


async def test_tools_call_is_served_on_each_lifespan_entry_and_404s_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    call: dict[str, Any] = {
        "jsonrpc": "2.0",
        "id": 9,
        "method": "tools/call",
        "params": {"name": "retrieve", "arguments": _RETRIEVE_ARGS},
    }
    pipeline = AsyncMock(return_value=_retrieved())
    with patch("retrieval_app.run_retrieve_pipeline", new=pipeline):
        for _entry in range(2):
            async with _serving(monkeypatch) as client:
                response = await _post(client, json=call)
                assert response.status_code == 200
                result = response.json()["result"]
                assert result["isError"] is False
                assert result["structuredContent"]["body"] == "Hello"
    assert pipeline.await_count == 2
    assert app.state.mcp_app is None
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=f"http://{_HOST}") as c:
        unknown = await c.post("/no-such-route")
        after = await _post(c, json=call)
        assert after.status_code == 404
        assert after.json() == unknown.json()


async def test_a_bare_loopback_host_without_a_port_is_allowed_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _serving(monkeypatch) as client:
        for host in ("127.0.0.1", "localhost"):
            response = await _post(client, headers={"host": host})
            assert response.status_code == 200, host


async def test_a_modern_era_unknown_method_is_not_echoed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _serving(monkeypatch) as client:
        response = await _post(
            client,
            json={
                "jsonrpc": "2.0",
                "id": 11,
                "method": _SENTINEL,
                "params": {
                    "_meta": {
                        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                        "io.modelcontextprotocol/clientCapabilities": {},
                    }
                },
            },
            headers={"mcp-protocol-version": "2026-07-28", "mcp-method": _SENTINEL},
        )
        assert _SENTINEL not in response.text
        error = response.json()["error"]
        assert set(error) == {"code", "message"}
        assert error["message"] == ERROR_TEXTS.get(error["code"], "Request failed")


async def test_the_sdk_client_in_auto_mode_gets_no_sentinel_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp.shared.exceptions import MCPError

    async with _serving(monkeypatch), _sdk_client("auto") as client:
        assert client.protocol_version == "2026-07-28"
        with pytest.raises(MCPError) as info:
            await client.request(
                Method(_SENTINEL, types.RequestParams, types.Result),
                types.RequestParams(),
            )
        assert _SENTINEL not in str(info.value)
        assert _SENTINEL not in json.dumps(info.value.error.model_dump(mode="json"))


async def test_an_auto_client_probing_a_newer_version_still_negotiates_modern(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import mcp.client._probe as probe

    monkeypatch.setattr(probe, "LATEST_MODERN_VERSION", "2999-01-01")
    async with _serving(monkeypatch), _sdk_client("auto") as client:
        assert client.protocol_version == "2026-07-28"
        tools = await client.list_tools()
        assert [t.name for t in tools.tools] == ["search", "retrieve"]
