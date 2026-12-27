"""The optional bearer token: the verifier and the middleware that applies it.

test_mapping:
  pipeline/auth.py: tests/test_auth.py
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from starlette.routing import Route
from starlette.types import Message, Scope

from pipeline.auth import verify_bearer
from pipeline.extraction_limits import (
    ExtractionSettings,
    extraction_settings_from_config,
)
from pipeline.orchestrator import AdmissionMetrics
from promptguard.classifier import PromptGuardClassifier
from retrieval_app import (
    BearerAuthMiddleware,
    ExtractionAdmissionController,
    ExtractionMetrics,
    app,
)
from tests.fakes import FakeContentCache

_TOKEN = "test-token-" + "a" * 32
_DIGEST = hashlib.sha256(_TOKEN.encode()).digest()
_WRONG = "test-wrong-" + "b" * 32
_GOOD = [("Authorization", f"Bearer {_TOKEN}")]

_GUARDED = [
    ("POST", "/retrieve"),
    ("POST", "/search"),
    ("POST", "/extract"),
    ("GET", "/metrics"),
    ("GET", "/docs"),
    ("GET", "/redoc"),
    ("GET", "/openapi.json"),
    ("GET", "/no-such-path"),
    ("GET", "/health/"),
]
_BAD_HEADERS: dict[str, list[tuple[str, str]]] = {
    "no header": [],
    "wrong token": [("Authorization", f"Bearer {_WRONG}")],
    "other scheme": [("Authorization", f"Basic {_TOKEN}")],
    "bare token": [("Authorization", _TOKEN)],
    "empty token": [("Authorization", "Bearer ")],
    "scheme only": [("Authorization", "Bearer")],
    "two spaces": [("Authorization", f"Bearer  {_TOKEN}")],
    "two headers": _GOOD + _GOOD,
    "good then wrong": [*_GOOD, ("authorization", f"Bearer {_WRONG}")],
}


@pytest.fixture(autouse=True)
def app_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Wire the shared app as a lifespan would, and restore it afterwards."""
    settings = extraction_settings_from_config({"extract_route_enabled": True})
    metrics = ExtractionMetrics()
    state: tuple[tuple[str, object], ...] = (
        ("classifier", PromptGuardClassifier()),
        ("cache", FakeContentCache()),
        ("config", {}),
        ("extraction_settings", settings),
        ("extraction_metrics", metrics),
        ("extraction_admission", ExtractionAdmissionController(settings, metrics)),
        ("sanitizer_revision", "revision-under-test"),
        ("classification_semaphore", asyncio.Semaphore(1)),
        ("auth_required", False),
        ("api_token_digest", None),
    )
    for name, value in state:
        monkeypatch.setattr(app.state, name, value, raising=False)
    yield


def _require_token(
    monkeypatch: pytest.MonkeyPatch, digest: bytes | None = _DIGEST
) -> None:
    monkeypatch.setattr(app.state, "auth_required", True)
    monkeypatch.setattr(app.state, "api_token_digest", digest)


async def _call(
    method: str, path: str, headers: list[tuple[str, str]]
) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # An empty body is a validation refusal on the POST routes, so nothing
        # reaches the network.
        return await client.request(method, path, headers=headers)


async def _asgi(scope: Scope) -> list[Message]:
    """Drive the app with a ``receive`` that fails the test if it is read."""
    sent: list[Message] = []

    async def receive() -> Message:
        raise AssertionError("the request body was read")

    async def send(message: Message) -> None:
        sent.append(message)

    await app(scope, receive, send)
    return sent


def _scope(path: str, *, kind: str = "http", root_path: str = "") -> Scope:
    return {
        "type": kind,
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": root_path,
        "headers": [(b"content-type", b"multipart/form-data; boundary=x")],
        "client": ("127.0.0.1", 1),
        "server": ("test", 80),
    }


@pytest.mark.parametrize(
    ("headers", "accepted"),
    [
        ([(b"authorization", f"Bearer {_TOKEN}".encode())], True),
        ([(b"Authorization", f"bEaReR {_TOKEN}".encode())], True),
        ([], False),
        ([(b"authorization", f"Bearer {_TOKEN}x".encode())], False),
        ([(b"authorization", b"Bearer x")], False),
        ([(b"authorization", f"Bearer {_TOKEN}".encode())] * 2, False),
    ],
)
def test_verify_bearer(headers: list[tuple[bytes, bytes]], accepted: bool) -> None:
    assert verify_bearer(headers, _DIGEST) is accepted


@pytest.mark.parametrize(("method", "path"), _GUARDED)
@pytest.mark.parametrize("case", _BAD_HEADERS)
async def test_a_guarded_route_refuses_without_the_token(
    monkeypatch: pytest.MonkeyPatch, method: str, path: str, case: str
) -> None:
    _require_token(monkeypatch)

    response = await _call(method, path, _BAD_HEADERS[case])

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert response.json() == {
        "error": "unauthorized",
        "reason": "A valid bearer token is required.",
    }
    wire = response.text + repr(response.headers)
    assert _TOKEN not in wire
    assert _WRONG not in wire


@pytest.mark.parametrize("scheme", ["Bearer", "bearer"])
@pytest.mark.parametrize(("method", "path"), _GUARDED)
async def test_the_right_token_behaves_as_no_token_configured(
    monkeypatch: pytest.MonkeyPatch, method: str, path: str, scheme: str
) -> None:
    without = await _call(method, path, [])
    _require_token(monkeypatch)

    with_token = await _call(method, path, [("Authorization", f"{scheme} {_TOKEN}")])

    assert with_token.status_code == without.status_code != 401
    assert with_token.content == without.content


@pytest.mark.parametrize("required", [False, True])
async def test_health_needs_no_header(
    monkeypatch: pytest.MonkeyPatch, required: bool
) -> None:
    if required:
        _require_token(monkeypatch)

    assert (await _call("GET", "/health", [])).status_code == 200


async def test_with_no_token_no_route_returns_401() -> None:
    routes = [route for route in app.routes if isinstance(route, Route)]
    assert {route.path for route in routes} >= {"/health", "/extract", "/docs"}
    for route in routes:
        for method in route.methods or ():
            for headers in ([], _BAD_HEADERS["wrong token"]):
                response = await _call(method, route.path, headers)
                assert response.status_code != 401, (method, route.path)


@pytest.mark.parametrize(("method", "path"), _GUARDED)
async def test_a_missing_digest_refuses_every_guarded_request(
    monkeypatch: pytest.MonkeyPatch, method: str, path: str
) -> None:
    _require_token(monkeypatch, digest=None)

    assert (await _call(method, path, _GOOD)).status_code == 401
    assert (await _call("GET", "/health", [])).status_code == 200


async def test_an_unauthenticated_upload_is_neither_read_nor_admitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _require_token(monkeypatch)
    settings: ExtractionSettings = app.state.extraction_settings
    metrics: AdmissionMetrics = app.state.extraction_metrics
    controller: ExtractionAdmissionController = app.state.extraction_admission
    assert settings.route_enabled
    before = repr(vars(metrics))
    acquired: list[None] = []

    async def acquire() -> bool:
        acquired.append(None)
        return False

    monkeypatch.setattr(controller, "acquire", acquire)

    sent = await _asgi(_scope("/extract"))

    assert sent[0]["status"] == 401
    assert acquired == []
    assert repr(vars(metrics)) == before
    assert (controller.active, controller.queued, controller.queued_bytes) == (0, 0, 0)


@pytest.mark.parametrize("path", ["/health", "/ws"])
async def test_a_websocket_is_closed_with_1008(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    _require_token(monkeypatch)

    sent = await _asgi(_scope(path, kind="websocket"))

    assert sent == [{"type": "websocket.close", "code": 1008}]


@pytest.mark.parametrize(
    ("path", "refused"),
    [("/proxy/health", False), ("/proxy/metrics", True), ("/proxy/health/", True)],
)
async def test_the_health_exemption_ignores_the_root_path(
    monkeypatch: pytest.MonkeyPatch, path: str, refused: bool
) -> None:
    _require_token(monkeypatch)
    reached: list[str] = []

    async def inner(scope: Scope, receive: Any, send: Any) -> None:
        reached.append(scope["path"])

    async def send(message: Message) -> None:
        return None

    async def receive() -> Message:
        return {"type": "http.disconnect"}

    scope = _scope(path, root_path="/proxy")
    scope["app"] = app

    await BearerAuthMiddleware(inner)(scope, receive, send)

    assert reached == ([] if refused else [path])
