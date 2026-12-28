"""``contract_smoke.py``'s MCP checks, against the real app (mcp-docs-posture US-002).

The probes run over ``httpx2.ASGITransport`` with the app's lifespan held open,
so they exercise the real ``/mcp`` surface without a socket.

test_mapping:
  contract_smoke.py: tests/test_contract_smoke_mcp.py
"""

from __future__ import annotations

import inspect
import json
import subprocess
import sys
import textwrap
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx2
import pytest

import contract_smoke
from contract_smoke import (
    HttpResponse,
    evaluate_relay_output,
    probe_mcp,
    probe_mcp_closed,
)
from retrieval_app import app
from scripts.export_contract import MCP_TOOLS_PATH
from tests.test_mcp_http import (
    _TOKEN,
    _serving,
    quiet_boot,
    restore_app_state,
)

# Autouse fixtures, registered by import; referenced so the import is used.
_AUTOUSE = (quiet_boot, restore_app_state)

_REPO_ROOT = Path(__file__).resolve().parent.parent
_BASE = "http://127.0.0.1:8020"


def _factory(
    transport: httpx2.AsyncBaseTransport | None = None,
) -> Callable[[dict[str, str]], httpx2.AsyncClient]:
    def build(headers: dict[str, str]) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(
            transport=transport or httpx2.ASGITransport(app=app),
            base_url=_BASE,
            headers=headers,
        )

    return build


async def _health(client_headers: dict[str, str] | None = None) -> HttpResponse:
    async with _factory()(client_headers or {}) as client:
        response = await client.get(
            "/health", headers={"Authorization": f"Bearer {_TOKEN}"}
        )
    return HttpResponse(response.status_code, response.text)


class _RewriteHost(httpx2.AsyncBaseTransport):
    """Replays requests with a loopback Host: a service with no Host check."""

    def __init__(self) -> None:
        self._inner = httpx2.ASGITransport(app=app)

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        request.headers["Host"] = "127.0.0.1:8020"
        return await self._inner.handle_async_request(request)


# -- --expect-mcp ------------------------------------------------------------


async def test_expect_mcp_passes_against_the_real_app_with_mcp_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _serving(monkeypatch, token=True):
        monkeypatch.setenv("FORAGE_API_TOKEN", _TOKEN)
        failures = await probe_mcp(
            _BASE, health=await _health(), client_factory=_factory()
        )
    assert failures == []


async def test_expect_mcp_fails_when_the_served_tools_differ_from_the_anchor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    document = json.loads(MCP_TOOLS_PATH.read_text(encoding="utf-8"))
    document["tools"][0]["description"] += " (drifted)"
    drifted = tmp_path / "mcp-tools.json"
    drifted.write_text(json.dumps(document), encoding="utf-8")
    async with _serving(monkeypatch, token=True):
        monkeypatch.setenv("FORAGE_API_TOKEN", _TOKEN)
        failures = await probe_mcp(
            _BASE,
            health=await _health(),
            client_factory=_factory(),
            tools_path=drifted,
        )
    assert len(failures) == 1
    assert "differ from the committed mcp-tools.json" in failures[0]
    name = document["tools"][0]["name"]
    assert f"definitions differ for: ['{name}']" in failures[0]
    assert "missing from" not in failures[0] and "not committed" not in failures[0]


async def _probe_against(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, document: dict[str, Any]
) -> list[str]:
    path = tmp_path / "mcp-tools.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    async with _serving(monkeypatch, token=True):
        monkeypatch.setenv("FORAGE_API_TOKEN", _TOKEN)
        return await probe_mcp(
            _BASE,
            health=await _health(),
            client_factory=_factory(),
            tools_path=path,
        )


async def test_expect_mcp_fails_when_the_image_serves_an_extra_tool(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    document = json.loads(MCP_TOOLS_PATH.read_text(encoding="utf-8"))
    removed = document["tools"].pop()["name"]
    failures = await _probe_against(monkeypatch, tmp_path, document)
    assert len(failures) == 1
    assert f"served but not committed: ['{removed}']" in failures[0]
    assert "missing from" not in failures[0]


async def test_expect_mcp_fails_when_the_image_is_missing_a_tool(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    document = json.loads(MCP_TOOLS_PATH.read_text(encoding="utf-8"))
    fake = dict(document["tools"][0], name="fabricated")
    document["tools"].append(fake)
    failures = await _probe_against(monkeypatch, tmp_path, document)
    assert len(failures) == 1
    assert "missing from the served listing: ['fabricated']" in failures[0]
    assert "not committed" not in failures[0]


async def test_expect_mcp_fails_without_the_health_capability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _serving(monkeypatch, token=True):
        monkeypatch.setenv("FORAGE_API_TOKEN", _TOKEN)
        failures = await probe_mcp(
            _BASE,
            health=HttpResponse(200, json.dumps({"capabilities": {}})),
            client_factory=_factory(),
        )
    assert len(failures) == 1
    assert "capabilities.mcp" in failures[0]


async def test_expect_mcp_fails_when_the_host_check_does_not_answer_421(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _serving(monkeypatch, token=True):
        monkeypatch.setenv("FORAGE_API_TOKEN", _TOKEN)
        failures = await probe_mcp(
            _BASE,
            health=await _health(),
            client_factory=_factory(_RewriteHost()),
        )
    assert len(failures) == 1
    assert "a foreign Host" in failures[0] and "expected 421" in failures[0]


async def test_expect_mcp_fails_when_a_missing_token_is_not_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _serving(monkeypatch, token=False):
        monkeypatch.setenv("FORAGE_API_TOKEN", _TOKEN)
        failures = await probe_mcp(
            _BASE, health=await _health(), client_factory=_factory()
        )
    assert any("no token" in f and "expected 401" in f for f in failures)


async def test_expect_mcp_reports_an_unreachable_surface_as_a_finding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _serving(monkeypatch, enabled=False):
        monkeypatch.setenv("FORAGE_API_TOKEN", _TOKEN)
        failures = await probe_mcp(
            _BASE, health=await _health(), client_factory=_factory()
        )
    assert failures
    assert all(_TOKEN not in f for f in failures)


# -- --expect-mcp-closed -----------------------------------------------------


async def test_the_closed_check_passes_against_the_real_app_with_the_gate_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _serving(monkeypatch, enabled=False):
        failures = await probe_mcp_closed(
            _BASE, health=await _health(), client_factory=_factory()
        )
    assert failures == []


async def test_the_closed_check_fails_when_mcp_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _serving(monkeypatch, token=False):
        failures = await probe_mcp_closed(
            _BASE, health=await _health(), client_factory=_factory()
        )
    assert any("capabilities.mcp" in f for f in failures)
    assert any("expected the unknown-route 404" in f for f in failures)


# -- the token rule and the lazy imports -------------------------------------


def test_the_smoke_has_no_token_argument() -> None:
    for function in (
        contract_smoke.run_smoke,
        contract_smoke.probe_mcp,
        contract_smoke.probe_mcp_closed,
    ):
        assert "token" not in inspect.signature(function).parameters
    source = (_REPO_ROOT / "contract_smoke.py").read_text(encoding="utf-8")
    assert '"--token' not in source
    assert "os.environ.get(API_TOKEN_ENV_VAR" in source


def test_a_missing_token_refuses_expect_mcp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FORAGE_API_TOKEN", raising=False)
    with pytest.raises(SystemExit) as exit_info:
        contract_smoke.main(["--expect-mcp"])
    assert exit_info.value.code == 2


def test_the_two_mcp_flags_contradict(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORAGE_API_TOKEN", _TOKEN)
    with pytest.raises(SystemExit) as exit_info:
        contract_smoke.main(["--expect-mcp", "--expect-mcp-closed"])
    assert exit_info.value.code == 2


def test_the_non_mcp_checks_run_without_mcp_or_httpx2_importable() -> None:
    script = textwrap.dedent(
        """
        import sys

        class Block:
            def find_spec(self, name, path=None, target=None):
                if name.split(".")[0] in {"mcp", "httpx2"}:
                    raise ImportError(f"blocked: {name}")
                return None

        sys.meta_path.insert(0, Block())
        import contract_smoke
        from contract_smoke import HttpResponse

        assert contract_smoke.evaluate_unauthenticated(HttpResponse(401, "")) == []
        assert contract_smoke.evaluate_metrics(HttpResponse(500, "x"))
        assert contract_smoke.evaluate_relay_output("") != []
        assert "mcp" not in sys.modules and "httpx2" not in sys.modules
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr


# -- --expect-relay-output ---------------------------------------------------


def _relay_stdout(names: list[str]) -> str:
    tools = [{"name": name} for name in names]
    return (
        json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"capabilities": {}}})
        + "\n"
        + json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"tools": tools}})
        + "\n"
    )


def test_relay_output_listing_exactly_the_committed_tools_passes() -> None:
    committed = json.loads(MCP_TOOLS_PATH.read_text(encoding="utf-8"))["tools"]
    names = [tool["name"] for tool in committed]
    assert sorted(names) == ["retrieve", "search"]
    assert evaluate_relay_output(_relay_stdout(names)) == []


@pytest.mark.parametrize(
    "text",
    [
        _relay_stdout(["search"]),
        _relay_stdout(["search", "retrieve", "extra"]),
        "starting up\n" + _relay_stdout(["search", "retrieve"]),
        '{"id": 1}\n' + _relay_stdout(["search", "retrieve"]),
        "",
    ],
)
def test_relay_output_that_is_not_exactly_the_protocol_fails(text: str) -> None:
    assert evaluate_relay_output(text) != []
