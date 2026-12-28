"""Tests for Retrieval sidecar FastAPI server (US-001)."""

from __future__ import annotations

import ast
import asyncio
import hashlib
import hmac
import inspect
import json
import logging
import os
import stat
import tempfile
import threading
import time
import traceback
from collections.abc import AsyncGenerator, Callable, Generator
from contextlib import ExitStack, asynccontextmanager, contextmanager
from copy import deepcopy
from pathlib import Path
from types import MappingProxyType
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import yaml
from fastapi import FastAPI
from starlette.types import Message, Receive, Scope, Send

import model_fetcher
import retrieval_app
import url_validator
from cache import (
    DEFAULT_CACHE_MAX_BYTES,
    DEFAULT_CACHE_MAX_ENTRIES,
    CacheConfigurationError,
    CacheMetrics,
    CacheSettings,
    ContentCache,
    InMemoryStorage,
    ValkeyStorage,
    _effective_ttl_hours,
)
from model_fetcher import DEFAULT_MODEL_REVISION, ModelMetrics
from models import (
    RetrievedContent,
    RetrieveRequest,
    SearchRequest,
    SearchResponse,
    Stage2Verdict,
    Stage3Verdict,
    TrustTier,
)
from pipeline import contract, orchestrator
from pipeline.config_overlay import ConfigOverlayError
from pipeline.contract import (
    CONTRACT_VERSION,
    DEGRADED_CACHE_UNAUTHENTICATED,
    DEGRADED_CACHE_UNAVAILABLE,
    DEGRADED_PROMPTGUARD_UNAVAILABLE,
    DIAG_STRUCTURAL_BLOCKED,
)
from pipeline.extraction_limits import (
    CLASSIFIER_RESIDENT_DELTA_BYTES_BY_MODEL,
    EXTRACT_ROUTE_ENV_VAR,
    MAX_PROMPTGUARD_CHUNKS,
    MEBIBYTE,
    PARENT_RESERVATION_BYTES,
    PROVISIONAL_CLASSIFIER_WORKING_SET_BYTES,
    ExtractionConfigurationError,
    extraction_settings_from_config,
    resolve_extract_route,
)
from pipeline.orchestrator import PipelineError
from pipeline.policy_core import OperatorPolicy, resolve
from pipeline.retrieve_limits import (
    RetrieveConfigurationError,
    RetrieveSettings,
    retrieve_settings_from_config,
)
from pipeline.sanitizer_revision import derive_sanitizer_revision
from pipeline.search_providers import SearchProviderConfigurationError
from pipeline.search_providers.base import (
    ProviderFailure,
    ProviderSearchResult,
    SearchProvider,
)
from pipeline.search_providers.brave import BRAVE_API_KEY_ENV_VAR
from pipeline.search_providers.searxng import (
    DEFAULT_SEARXNG_URL,
    SearxngConfigurationError,
    SearxngProvider,
)
from pipeline.search_targets import (
    SearchTargets,
    SearchTargetsConfigurationError,
    search_targets_from_config,
)
from pipeline.stage1_extraction import ExtractionResult, extract_html
from pipeline.stage3_promptguard import (
    PromptGuardConfigurationError,
    PromptGuardSettings,
    promptguard_settings_from_config,
)
from pipeline.stage5_url_audit import DEFAULT_MAX_CONTENT_BYTES, FetchResult
from promptguard.classifier import (
    CHUNK_OVERLAP,
    DEFAULT_MODEL_ID,
    MAX_SEQ_LEN,
    PROMPT_GUARD_22M_ID,
    DeviceState,
    PromptGuardClassifier,
    PromptGuardThreadsConfigurationError,
)
from promptguard.device import DeviceSettings
from retrieval_app import (
    _MAX_DOCUMENT_BYTES,
    API_TOKEN_ENV_VAR,
    CACHE_HMAC_KEY_ENV_VAR,
    ApiTokenConfigurationError,
    DocumentSizeLimitMiddleware,
    ExtractionAdmissionController,
    ExtractionMetrics,
    RetrieveMetrics,
    SearchMetrics,
    _spool_upload,
    app,
    lifespan,
)
from tests.fakes import (
    CACHE_HMAC_SENTINEL as _CACHE_HMAC_SENTINEL,
)
from tests.fakes import (
    FakeContentCache,
    FakeSearchProvider,
    FakeStorage,
    assert_frozen,
    client_patch,
    hub_download_double,
    make_mock_classifier,
    make_response,
    run_search_pipeline,
    weights_manifest_document,
)

_MODEL_ID_86M = "meta-llama/Llama-Prompt-Guard-2-86M"


@pytest.fixture
def client() -> httpx.AsyncClient:
    """Create an async test client for the retrieval app."""
    # Ensure app.state has the expected attributes (normally set by lifespan)
    app.state.classifier = PromptGuardClassifier()
    app.state.promptguard_model = DEFAULT_MODEL_ID
    app.state.cache = FakeContentCache()
    app.state.cache_signing_active = False
    app.state.config = {"extract_route_enabled": True}
    app.state.retrieve_settings = retrieve_settings_from_config(app.state.config)
    app.state.search_targets = SearchTargets()
    app.state.promptguard_threshold_default = 0.85
    app.state.operator_policy = OperatorPolicy()
    app.state.promptguard_settings = PromptGuardSettings()
    app.state.policy_domain_entries_max_bytes = 65536
    settings = extraction_settings_from_config(app.state.config)
    app.state.extraction_settings = settings
    app.state.extraction_metrics = ExtractionMetrics()
    app.state.extraction_admission = ExtractionAdmissionController(
        settings,
        app.state.extraction_metrics,
    )
    app.state.search_metrics = SearchMetrics()
    app.state.retrieve_metrics = RetrieveMetrics()
    app.state.retrieve_admission = ExtractionAdmissionController.from_retrieve_settings(
        RetrieveSettings(), app.state.retrieve_metrics
    )
    app.state.model_metrics = ModelMetrics()
    app.state.classification_semaphore = asyncio.Semaphore(
        settings.classification_concurrency
    )

    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url="http://test")


def test_extraction_limit_defaults_are_bounded_and_derived() -> None:
    """The classifiable ceiling has one source: PromptGuard's chunk budget."""
    settings = extraction_settings_from_config({})

    assert settings.route_enabled is False
    assert settings.max_input_bytes == 50 * 1024 * 1024
    assert settings.max_pages == 500
    assert settings.child_cpu_seconds == 20
    assert settings.wall_clock_seconds == 90
    assert settings.extraction_concurrency == 1
    assert settings.classification_concurrency == 1
    assert settings.max_extracted_characters == (
        (MAX_SEQ_LEN - CHUNK_OVERLAP) * MAX_PROMPTGUARD_CHUNKS * 4
    )
    with pytest.raises(ExtractionConfigurationError):
        extraction_settings_from_config({"extraction": {"max_pages": 501}})


async def test_health_returns_200(client: httpx.AsyncClient) -> None:
    """GET /health returns 200; the fixture's classifier is unloaded, so degraded."""
    app.state.cache.connected = True
    resp = await client.get("/health")

    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "degraded"
    assert isinstance(data["promptguard_loaded"], bool)
    assert data["promptguard_model"] == DEFAULT_MODEL_ID
    assert isinstance(data["cache_connected"], bool)
    assert "search_sanitization" not in data["capabilities"]


async def test_health_promptguard_defaults_false(
    client: httpx.AsyncClient,
) -> None:
    """PromptGuard is not loaded yet (US-006), so it should be False."""
    app.state.cache.connected = True
    resp = await client.get("/health")

    assert resp.json()["promptguard_loaded"] is False


async def test_health_cache_connected_true(
    client: httpx.AsyncClient,
) -> None:
    """When Valkey is reachable, cache_connected should be True."""
    app.state.cache.connected = True
    resp = await client.get("/health")

    assert resp.json()["cache_connected"] is True


async def test_health_cache_disconnected(
    client: httpx.AsyncClient,
) -> None:
    """When Valkey is unreachable, cache_connected should be False and degraded."""
    app.state.cache.connected = False
    resp = await client.get("/health")

    assert resp.json()["cache_connected"] is False
    assert resp.json()["status"] == "degraded"
    assert "cache_unavailable" in resp.json()["degraded_reasons"]


async def test_health_missing_cache_reports_unavailable_never_raises(
    client: httpx.AsyncClient,
) -> None:
    """A ``None`` (or unset) ``app.state.cache`` degrades honestly instead of 500ing."""
    app.state.cache = None
    try:
        resp = await client.get("/health")
    finally:
        app.state.cache = FakeContentCache()

    assert resp.status_code == 200
    data = resp.json()
    assert data["cache_connected"] is False
    assert "cache_unavailable" in data["degraded_reasons"]


async def test_health_healthy_when_classifier_loaded_and_cache_connected(
    client: httpx.AsyncClient,
) -> None:
    """Loaded classifier + connected cache reports healthy with real capabilities."""
    mock_classifier = MagicMock(spec=PromptGuardClassifier)
    mock_classifier.loaded = True
    app.state.classifier = mock_classifier
    app.state.cache.connected = True
    try:
        resp = await client.get("/health")

        data = resp.json()
        assert data["status"] == "healthy"
        assert data["degraded_reasons"] == []
        assert data["capabilities"]["search_sanitization"] == 1
        assert data["contract_version"] == CONTRACT_VERSION
    finally:
        app.state.classifier = PromptGuardClassifier()


async def test_health_reports_the_transport_with_no_probed_version_without_a_lifespan(
    client: httpx.AsyncClient,
) -> None:
    """Contract 1.8.0: a lifespan-free app reports the default, unprobed."""
    data = (await client.get("/health")).json()
    assert data["fetch_transport"] == "impersonate"
    assert data["fetch_impersonation_version"] is None


async def test_health_degraded_reports_promptguard_unavailable(
    client: httpx.AsyncClient,
) -> None:
    """Unloaded classifier reports the promptguard_unavailable degraded reason."""
    app.state.cache.connected = True
    resp = await client.get("/health")

    data = resp.json()
    assert data["status"] == "degraded"
    assert "promptguard_unavailable" in data["degraded_reasons"]
    assert data["contract_version"] == CONTRACT_VERSION


def _stub_device_classifier(
    *, loaded: bool = True, state: DeviceState | None
) -> MagicMock:
    classifier = MagicMock(spec=PromptGuardClassifier)
    classifier.loaded = loaded
    classifier.device_state.return_value = state
    return classifier


def _device_state(
    device: str,
    *,
    requested: str = "cuda",
    failed_over: bool = False,
    oom_refused: bool = False,
) -> DeviceState:
    return DeviceState(
        device=device,
        requested_device=requested,
        failed_over=failed_over,
        failover_reason="oom" if failed_over else None,
        oom_refused=oom_refused,
        fp32_precision=None,
        effective_batch_size=1,
    )


# (loaded, requested, snapshot, expected device, expected reasons, expected status)
_HEALTH_DEVICE_ROWS: dict[
    str, tuple[bool, str, DeviceState | None, str | None, list[str]]
] = {
    "unloaded": (False, "cuda", None, None, ["promptguard_unavailable"]),
    "cpu_requested_cpu_active": (
        True,
        "cpu",
        _device_state("cpu", requested="cpu"),
        "cpu",
        [],
    ),
    "cuda_active": (True, "cuda", _device_state("cuda"), "cuda", []),
    "failed_over": (
        True,
        "cuda",
        _device_state("cpu", failed_over=True),
        "cpu",
        ["promptguard_device_failover"],
    ),
    "oom_refused": (
        True,
        "cuda",
        _device_state("cuda", oom_refused=True),
        "cuda",
        ["promptguard_device_oom"],
    ),
    # Loaded with no snapshot: stub, mock and replay classifiers.
    "loaded_without_snapshot": (True, "cuda", None, None, []),
}


@pytest.mark.parametrize("row", list(_HEALTH_DEVICE_ROWS))
async def test_health_device_fields_follow_the_state_table(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, row: str
) -> None:
    loaded, requested, snapshot, device, reasons = _HEALTH_DEVICE_ROWS[row]
    monkeypatch.setattr(
        app.state,
        "classifier",
        _stub_device_classifier(loaded=loaded, state=snapshot),
    )
    monkeypatch.setattr(
        app.state, "promptguard_requested_device", requested, raising=False
    )
    app.state.cache.connected = True

    data = (await client.get("/health")).json()

    assert data["promptguard_device"] == device
    assert data["promptguard_requested_device"] == requested
    assert data["degraded_reasons"] == reasons
    assert data["status"] == ("degraded" if reasons else "healthy")


async def test_health_failover_reason_never_accompanies_unavailable(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unloaded classifier with a failed-over snapshot lists only unavailable."""
    stub = _stub_device_classifier(
        loaded=False, state=_device_state("cpu", failed_over=True)
    )
    monkeypatch.setattr(app.state, "classifier", stub)
    app.state.cache.connected = True

    data = (await client.get("/health")).json()

    assert data["degraded_reasons"] == ["promptguard_unavailable"]
    assert data["promptguard_device"] is None


async def test_health_ignores_a_latched_oom_flag_on_an_active_cpu(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = _stub_device_classifier(
        state=_device_state("cpu", requested="cpu", oom_refused=True)
    )
    monkeypatch.setattr(app.state, "classifier", stub)
    app.state.cache.connected = True

    data = (await client.get("/health")).json()

    assert data["promptguard_device"] == "cpu"
    assert data["degraded_reasons"] == []


async def test_a_bare_mock_classifier_has_no_device_snapshot() -> None:
    bare = MagicMock()
    bare.loaded = True
    assert retrieval_app._device_snapshot(bare) is None
    spec = MagicMock(spec=PromptGuardClassifier)
    spec.loaded = True
    assert retrieval_app._device_snapshot(spec) is None


@pytest.mark.parametrize(
    ("env", "expected"),
    [(None, "cpu"), ("cuda", "cuda"), ("cpu", "cpu"), ("tpu", "cpu")],
)
async def test_lifespan_free_health_reads_the_requested_device_from_the_env(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    env: str | None,
    expected: str,
) -> None:
    monkeypatch.delattr(app.state, "promptguard_requested_device", raising=False)
    if env is None:
        monkeypatch.delenv("FORAGE_DEVICE", raising=False)
    else:
        monkeypatch.setenv("FORAGE_DEVICE", env)

    data = (await client.get("/health")).json()

    assert data["promptguard_requested_device"] == expected


# -- `device@cuda` in the revision, at every call site (inference-surface US-003) --


def _set_device_env(monkeypatch: pytest.MonkeyPatch, env: str | None) -> None:
    if env is None:
        monkeypatch.delenv("FORAGE_DEVICE", raising=False)
    else:
        monkeypatch.setenv("FORAGE_DEVICE", env)


async def _revisions_from_every_site(running: httpx.AsyncClient) -> dict[str, str]:
    limit = app.state.extraction_settings.max_extracted_characters
    ok = await running.post(
        "/extract",
        files={"file": ("a.txt", b"Hello world", "text/plain")},
        data={"filename": "a.txt"},
    )
    refused = await running.post(
        "/extract",
        files={"file": ("big.txt", b"a" * (limit + 1), "text/plain")},
        data={"filename": "big.txt"},
    )
    assert ok.status_code == 200
    assert refused.status_code == 422
    return {
        "health": (await running.get("/health")).json()["sanitizer_revision"],
        "extract_200": ok.json()["sanitizer_revision"],
        "extract_422": refused.json()["sanitizer_revision"],
    }


@pytest.mark.parametrize("env", [None, "cpu", "cuda"])
async def test_lifespan_app_health_and_both_extract_bodies_share_one_revision(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, env: str | None
) -> None:
    config = {"extract_route_enabled": True}
    monkeypatch.setattr(retrieval_app, "_load_config", lambda: config)
    monkeypatch.setattr(retrieval_app, "spool_dir", lambda: tmp_path)
    monkeypatch.setattr(model_fetcher.WeightAcquisition, "run", AsyncMock())
    _set_device_env(monkeypatch, env)
    async with _running_app() as running:
        expected = derive_sanitizer_revision(config)
        seen = await _revisions_from_every_site(running)
        seen["lifespan"] = app.state.sanitizer_revision
    assert set(seen.values()) == {expected}


@pytest.mark.parametrize("env", [None, "cpu", "cuda"])
async def test_lifespan_free_health_and_both_extract_bodies_share_one_revision(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, env: str | None
) -> None:
    _set_device_env(monkeypatch, env)
    monkeypatch.delattr(app.state, "sanitizer_revision", raising=False)
    seen = await _revisions_from_every_site(client)
    assert set(seen.values()) == {derive_sanitizer_revision(app.state.config)}


async def test_a_failover_changes_health_but_not_the_revision(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FORAGE_DEVICE", "cuda")
    monkeypatch.delattr(app.state, "sanitizer_revision", raising=False)
    classifier = PromptGuardClassifier()
    target = cast(Any, classifier)
    target._loaded = True
    target._active = (object(), "cuda")
    classifier.configure_device(DeviceSettings("cuda", "cpu"), False)
    app.state.classifier = classifier
    before = (await client.get("/health")).json()
    target._active = (object(), "cpu")
    target._mark_failed_over("oom")
    after = (await client.get("/health")).json()
    assert (before["promptguard_device"], after["promptguard_device"]) == (
        "cuda",
        "cpu",
    )
    assert after["sanitizer_revision"] == before["sanitizer_revision"]


# Both break-glass names: the current one and the pre-extraction alias. Every
# break-glass test below is parametrized over this pair so the alias can
# never drift away from the name it aliases. (The interim name
# FORAGE_LEGACY_CAPABILITY was retired un-aliased at the 2026-09-08 rename —
# it never shipped in any deployment.)
_BREAK_GLASS_ENV_VARS = (
    "FORAGE_BREAK_GLASS_ADVERTISE_SANITIZATION",
    "POPPY_RETRIEVAL_LEGACY_CAPABILITY",
)

# Values that must NOT arm the override: the semantics are an exact ``== "1"``
# match, never a truthiness test.
_NON_ARMING_VALUES = ("", "0", "true", "TRUE", "yes", "on", " 1", "1 ", "11")


def _clear_break_glass_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unset every break-glass name so a stray ambient value cannot arm it."""
    for name in _BREAK_GLASS_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize("env_var", _BREAK_GLASS_ENV_VARS)
async def test_health_break_glass_override_restores_advertisement(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    env_var: str,
) -> None:
    """Either break-glass name keeps capabilities advertised while staying honest."""
    _clear_break_glass_env(monkeypatch)
    monkeypatch.setenv(env_var, "1")
    app.state.cache.connected = True
    resp = await client.get("/health")

    data = resp.json()
    assert data["capabilities"]["search_sanitization"] == 1
    assert data["status"] == "degraded"
    assert "promptguard_unavailable" in data["degraded_reasons"]
    assert data["promptguard_loaded"] is False


@pytest.mark.parametrize("env_var", _BREAK_GLASS_ENV_VARS)
async def test_health_break_glass_override_unset_withholds_advertisement(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    env_var: str,
) -> None:
    """Only an exact ``1`` arms the override — on either name."""
    _clear_break_glass_env(monkeypatch)
    app.state.cache.connected = True

    resp = await client.get("/health")
    assert "search_sanitization" not in resp.json()["capabilities"]

    for value in _NON_ARMING_VALUES:
        monkeypatch.setenv(env_var, value)
        resp = await client.get("/health")
        assert "search_sanitization" not in resp.json()["capabilities"], value


@pytest.mark.parametrize("env_var", _BREAK_GLASS_ENV_VARS)
def test_break_glass_warning_logged_only_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    env_var: str,
) -> None:
    """The per-boot warning fires only when armed, and names the arming var."""
    import logging

    from retrieval_app import _warn_if_break_glass_advertisement_enabled

    _clear_break_glass_env(monkeypatch)
    with caplog.at_level(logging.WARNING, logger="retrieval_app"):
        assert _warn_if_break_glass_advertisement_enabled() is False
    assert "break_glass_advertisement_active" not in caplog.text

    caplog.clear()
    monkeypatch.setenv(env_var, "1")
    with caplog.at_level(logging.WARNING, logger="retrieval_app"):
        assert _warn_if_break_glass_advertisement_enabled() is True
    assert "break_glass_advertisement_active" in caplog.text

    # The warning must name whichever variable actually armed it — an operator
    # who has to unset it needs the real name, not a hardcoded constant.
    assert env_var in caplog.text
    for other in _BREAK_GLASS_ENV_VARS:
        if other != env_var:
            assert other not in caplog.text


@pytest.mark.parametrize(
    "headers",
    [
        [],
        [(b"content-length", b"1")],
        [(b"transfer-encoding", b"chunked")],
        [(b"content-length", b"100")],
    ],
    ids=["missing", "understated", "chunked", "oversized"],
)
async def test_extract_asgi_size_limit_ignores_content_length(
    headers: list[tuple[bytes, bytes]],
) -> None:
    """The ASGI limit counts streamed bytes for every Content-Length variant."""
    delivered: list[bytes] = []
    sent: list[Message] = []
    messages = iter(
        [
            {"type": "http.request", "body": b"12345", "more_body": True},
            {"type": "http.request", "body": b"67890", "more_body": True},
            {"type": "http.request", "body": b"x", "more_body": False},
        ]
    )

    async def receive() -> Message:
        return next(messages)

    async def send(message: Message) -> None:
        sent.append(message)

    async def downstream(scope: Scope, receive: Receive, send: Send) -> None:
        del scope, send
        while True:
            message = await receive()
            delivered.append(message.get("body", b""))
            if not message.get("more_body", False):
                return

    middleware = DocumentSizeLimitMiddleware(downstream, max_bytes=10)
    scope: Scope = {
        "type": "http",
        "path": "/extract",
        "headers": headers,
    }

    await middleware(scope, receive, send)

    assert delivered == [b"12345", b"67890"]
    assert sent[0]["status"] == 413
    assert json.loads(sent[1]["body"])["error"] == "content_too_large"
    assert _MAX_DOCUMENT_BYTES == 50 * 1024 * 1024


async def test_bounded_upload_read_rejects_file_over_limit() -> None:
    """The file read repeats the cap after multipart parsing in bounded chunks."""
    chunk_sizes: list[int] = []
    chunks = iter([b"abcd", b"efgh", b"ijk"])

    class ChunkedUpload:
        """Minimal upload double that records each requested read size."""

        async def read(self, size: int = -1) -> bytes:
            chunk_sizes.append(size)
            return next(chunks, b"")

    with pytest.raises(PipelineError) as exc_info:
        await _spool_upload(
            cast(Any, ChunkedUpload()),
            max_bytes=10,
            chunk_size=4,
        )

    assert chunk_sizes == [4, 4, 4]
    assert exc_info.value.error == "content_too_large"


async def test_extract_release_gate_returns_404_when_disabled(
    client: httpx.AsyncClient,
) -> None:
    """The default-off release gate hides the route before multipart parsing."""
    settings = extraction_settings_from_config({})
    app.state.extraction_settings = settings
    app.state.extraction_metrics = ExtractionMetrics()
    app.state.extraction_admission = ExtractionAdmissionController(
        settings,
        app.state.extraction_metrics,
    )

    response = await client.post(
        "/extract",
        files={"file": ("document.txt", b"safe", "text/plain")},
        data={"filename": "document.txt"},
    )

    assert response.status_code == 404
    assert response.json()["error"] == "route_disabled"


async def test_extract_benign_text_over_classification_budget_is_not_injection(
    client: httpx.AsyncClient,
) -> None:
    """A benign over-budget document reports the honest classification outcome."""
    settings = app.state.extraction_settings
    response = await client.post(
        "/extract",
        files={
            "file": (
                "large.txt",
                b"a" * (settings.max_extracted_characters + 1),
                "text/plain",
            )
        },
        data={"filename": "large.txt"},
    )

    assert response.status_code == 422
    payload = response.json()
    assert payload["error"] == "content_too_large_to_classify"
    assert payload["error"] != "injection_detected"


async def test_extraction_admission_queue_rejects_when_full() -> None:
    """A reserved active slot and bounded queue yield an immediate busy outcome."""
    settings = extraction_settings_from_config(
        {
            "extract_route_enabled": True,
            "extraction": {
                "admission_queue_depth": 1,
                "max_queued_upload_bytes": _MAX_DOCUMENT_BYTES,
            },
        }
    )
    metrics = ExtractionMetrics()
    controller = ExtractionAdmissionController(settings, metrics)

    assert await controller.acquire() is True
    queued = asyncio.create_task(controller.acquire())
    await asyncio.sleep(0)
    assert controller.queued == 1
    assert controller.queued_bytes == _MAX_DOCUMENT_BYTES
    assert await controller.acquire() is False
    assert metrics.busy_rejections == 1

    await controller.release()
    assert await queued is True
    await controller.release()


async def test_metrics_expose_saturation_and_oom_proximity(
    client: httpx.AsyncClient,
) -> None:
    """The internal counters include cgroup-backed OOM-proximity fields."""
    response = await client.get("/metrics")

    assert response.status_code == 200
    extraction = response.json()["extraction"]
    assert "semaphore_saturation" in extraction
    assert "oom_proximity_ratio" in extraction


async def test_metrics_covers_search_retrieve_and_cache_sections(
    client: httpx.AsyncClient,
) -> None:
    """`/metrics` exposes fresh ``search``, ``retrieve``, and ``cache`` sections."""
    response = await client.get("/metrics")

    assert response.status_code == 200
    body = response.json()
    assert body["contract_version"] == CONTRACT_VERSION
    assert body["search"] == {
        "requests": 0,
        "errors": {},
        "omitted_by_reason": {},
        "unscanned_results": 0,
        "fallback_fired": 0,
        "paid_calls": 0,
        "policy_unknown_provider": 0,
        "policy_invalid_domain_entry": 0,
        "policy_suffix_trusted_skip": 0,
        "classification_wait_timeouts": 0,
        "provider_compressed_body": 0,
        "provider_timeouts": 0,
        "promptguard_latency_target_exceeded": 0,
        "sanitization_latency_max_ms": 0,
        "promptguard_contiguity_detections": 0,
    }
    assert body["retrieve"] == {
        "requests": 0,
        "errors": {},
        "cache_hits": 0,
        "cache_misses": 0,
        "blocked_by_reason": {},
        "promptguard_state": {},
        "policy_invalid_domain_entry": 0,
        "policy_suffix_trusted_skip": 0,
        "classification_wait_timeouts": 0,
        "semaphore_saturation": 0,
        "busy_rejections": 0,
        "promptguard_contiguity_detections": 0,
        "html_worker_spawns": 0,
        "html_worker_refusals": 0,
        "promptguard_budget_refusals": 0,
        "upstream_non_2xx": 0,
        "challenge_flagged": 0,
    }
    assert set(body["cache"]) == {
        "reconnect_attempts",
        "reconnect_successes",
        "reconnect_failures",
        "operation_failures",
        "storage_hits",
        "storage_misses",
        "storage_evictions",
        "storage_oversize_skips",
        "corrupt_entries",
        "integrity_rejects",
    }


@pytest.mark.parametrize(
    "shape", ["invalid-json", "wrong-schema", "wrong-retrieved-at"]
)
async def test_retrieve_repopulates_a_corrupt_cache_entry(
    client: httpx.AsyncClient,
    shape: str,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    metrics = CacheMetrics()
    storage = FakeStorage(metrics=metrics)
    app.state.cache = ContentCache(storage=storage, metrics=metrics)
    monkeypatch.setattr(app.state, "cache_metrics", metrics)
    url = "https://example.com/article"
    monkeypatch.setattr(
        app.state, "operator_policy", OperatorPolicy(trusted_domains=("example.com",))
    )
    request = {"url": url}
    fetched = FetchResult(
        final_url=url,
        content_type="text/html",
        response_body=b"<html><body><p>A safe article.</p></body></html>",
        status_code=200,
    )
    with (
        patch(
            "pipeline.orchestrator.validate_url",
            return_value=("93.184.216.34", "example.com"),
        ),
        patch("pipeline.orchestrator.fetch_url", return_value=fetched) as fetch,
        caplog.at_level(logging.WARNING, logger="cache"),
    ):
        warm = await client.post("/retrieve", json=request)
        assert warm.status_code == 200
        assert not warm.json()["cache_hit"]
        (key,) = storage.entries
        if shape == "invalid-json":
            raw = "not-json-CORRUPT-VALUE-SENTINEL"
        elif shape == "wrong-schema":
            raw = '{"not": "CORRUPT-VALUE-SENTINEL"}'
        else:
            raw = json.dumps(
                warm.json() | {"retrieved_at": {"secret": "CORRUPT-VALUE-SENTINEL"}}
            )
        await storage.set(key, raw, ttl_seconds=3600)

        response = await client.post("/retrieve", json=request)
        assert response.status_code == 200
        assert response.json()["cache_hit"] is False
        assert response.json()["body"] == warm.json()["body"]
        assert storage.delete_calls == 1
        assert metrics.corrupt_entries == 1
        assert (
            RetrievedContent.model_validate_json(storage.entries[key][0]).body
            == (warm.json()["body"])
        )

        hit = await client.post("/retrieve", json=request)
        assert hit.status_code == 200
        assert hit.json()["cache_hit"] is True
        assert hit.json()["body"] == warm.json()["body"]
        assert fetch.call_count == 2
        assert metrics.corrupt_entries == 1

    warnings = [record for record in caplog.records if record.name == "cache"]
    assert len(warnings) == 1
    assert warnings[0].levelno == logging.WARNING
    assert warnings[0].getMessage() == (
        f"Content cache entry rejected (cache_entry_corrupt) key={key}"
    )
    assert "CORRUPT-VALUE-SENTINEL" not in caplog.text
    response_metrics = await client.get("/metrics")
    assert response_metrics.status_code == 200
    assert response_metrics.json()["cache"]["corrupt_entries"] == 1
    assert response_metrics.json()["retrieve"]["cache_misses"] == 2
    assert response_metrics.json()["retrieve"]["cache_hits"] == 1


async def test_retrieve_serves_oversize_cache_values_uncached(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    metrics = CacheMetrics()
    storage = InMemoryStorage(metrics=metrics)
    monkeypatch.setattr(
        app.state,
        "cache",
        ContentCache(
            storage=storage, metrics=metrics, hmac_key=b"x" * 32, max_value_bytes=4096
        ),
    )
    monkeypatch.setattr(app.state, "cache_metrics", metrics)
    monkeypatch.setattr(
        app.state, "operator_policy", OperatorPolicy(trusted_domains=("example.com",))
    )
    url = "https://example.com/article"
    text = "A safe article with useful information. " * 200
    fetched = FetchResult(
        final_url=url,
        content_type="text/html",
        response_body=f"<html><body><p>{text}</p></body></html>".encode(),
        status_code=200,
    )
    with (
        patch(
            "pipeline.orchestrator.validate_url",
            return_value=("93.184.216.34", "example.com"),
        ),
        patch("pipeline.orchestrator.fetch_url", return_value=fetched) as fetch,
    ):
        for _ in range(2):
            response = await client.post(
                "/retrieve",
                json={"url": url, "extract_mode": "full"},
            )
            assert response.status_code == 200
            assert not response.json()["cache_hit"]
            assert response.json()["body"] == text.strip()
        assert fetch.call_count == 2
    assert storage.entry_count == 0
    body = (await client.get("/metrics")).json()["cache"]
    assert body["storage_oversize_skips"] == 2
    assert body["integrity_rejects"] == 0


async def test_metrics_exposes_the_model_acquisition_counters(
    client: httpx.AsyncClient,
) -> None:
    """`/metrics` carries the weight-acquisition section, named counters and all."""
    response = await client.get("/metrics")

    assert response.json()["model"] == {
        "fetch_failures": 0,
        "verify_failures": 0,
        "quarantines": 0,
        "fetch_in_progress": False,
        "retries_scheduled": 0,
        "device_failovers": 0,
        "oom_batch_reductions": 0,
        "oom_refusals": 0,
        "effective_batch_size": None,
    }


async def test_metrics_model_counters_reflect_the_live_metrics_object(
    client: httpx.AsyncClient,
) -> None:
    """A refused weight set is visible to an operator, not only in the log."""
    model_metrics: ModelMetrics = app.state.model_metrics
    model_metrics.record_fetch_failure()
    model_metrics.record_verify_failure()
    model_metrics.record_quarantine()
    model_metrics.record_retry_scheduled()
    model_metrics.fetch_in_progress = True

    response = await client.get("/metrics")

    assert response.json()["model"] == {
        "fetch_failures": 1,
        "verify_failures": 1,
        "quarantines": 1,
        "fetch_in_progress": True,
        "retries_scheduled": 1,
        "device_failovers": 0,
        "oom_batch_reductions": 0,
        "oom_refusals": 0,
        "effective_batch_size": None,
    }


async def test_metrics_retrieve_records_cache_hit_and_promptguard_state(
    client: httpx.AsyncClient,
) -> None:
    """`/retrieve` folds ``cache_hit``/``promptguard_state`` from the response model."""
    content = RetrievedContent(
        request_id="r1",
        source_url="https://example.com/a",
        final_url="https://example.com/a",
        cache_hit=True,
        title="T",
        body="body",
        word_count=1,
        content_type="html",
        trust_score=0.7,
        trust_tier=TrustTier.STANDARD,
        stage2_verdict=Stage2Verdict.CLEAN,
        stage3_verdict=Stage3Verdict.SAFE,
        promptguard_state="scanned",
        domain="example.com",
    )
    with patch(
        "retrieval_app.run_retrieve_pipeline", new=AsyncMock(return_value=content)
    ) as pipeline:
        resp = await client.post("/retrieve", json={"url": "https://example.com/a"})
    assert resp.status_code == 200
    assert isinstance(pipeline.call_args.args[0], RetrieveRequest)
    policy = pipeline.call_args.kwargs["policy"]
    assert policy.trusted_domains == ()
    assert policy.verified_domains == ()
    assert policy.blocked_domains == ()
    assert resp.json()["ignored_policy_inputs"] == []

    metrics_resp = await client.get("/metrics")
    retrieve_metrics = metrics_resp.json()["retrieve"]
    assert retrieve_metrics["requests"] == 1
    assert retrieve_metrics["cache_hits"] == 1
    assert retrieve_metrics["cache_misses"] == 0
    assert retrieve_metrics["promptguard_state"] == {"scanned": 1}
    assert retrieve_metrics["blocked_by_reason"] == {}


def test_retrieve_resolves_once_and_comparison_sites_never_normalize() -> None:
    source = inspect.getsource(retrieval_app.perform_retrieve)
    tree = ast.parse(source)
    calls = [
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    ]
    assert calls.count("resolve") == 1
    route = ast.parse(inspect.getsource(retrieval_app.retrieve))
    route_calls = [
        node.func.id
        for node in ast.walk(route)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    ]
    assert route_calls == ["perform_retrieve"]
    # The request is never copied back with resolved values: the resolved
    # policy is a parameter of the pipeline instead.
    assert "model_copy" not in source.replace("content.model_copy", "")
    assert "_promptguard_policy_updates" not in source
    assert not hasattr(retrieval_app, "_promptguard_policy_updates")
    root = Path(__file__).resolve().parent.parent
    for filename in ("pipeline/orchestrator.py", "cache.py"):
        assert "normalize_domain_entries(" not in (root / filename).read_text()
    assert (root / "url_validator.py").read_text().count(
        "normalize_domain_entries("
    ) == 1


async def test_retrieve_route_body_equals_a_direct_perform_retrieve_call(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app.state, "policy_metrics", retrieval_app.PolicyMetrics())
    content = RetrievedContent(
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
    request_json: dict[str, Any] = {
        "url": "https://example.com/a",
        "promptguard_threshold": 0.4,
        "trusted_domains": ["example.com"],
    }
    with patch(
        "retrieval_app.run_retrieve_pipeline", new=AsyncMock(return_value=content)
    ):
        resp = await client.post("/retrieve", json=request_json)
        direct = await retrieval_app.perform_retrieve(
            app.state, RetrieveRequest.model_validate(request_json)
        )

    assert resp.status_code == 200
    assert resp.json() == direct.model_dump(mode="json")
    assert direct.effective_promptguard_threshold == 0.4
    assert direct.ignored_policy_inputs == ["trusted_not_granted"]
    assert direct.enforcement == resp.json()["enforcement"]
    # One count per call: the route adds none of its own.
    assert app.state.retrieve_metrics.requests == 2
    assert app.state.retrieve_metrics.promptguard_state == {"scanned": 2}


async def test_perform_retrieve_propagates_and_counts_a_pipeline_error_once(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    del client  # requested for the app.state it populates
    monkeypatch.setattr(app.state, "policy_metrics", retrieval_app.PolicyMetrics())
    error = PipelineError(
        error="fetch_failed", reason="upstream refused", request_id="req-1"
    )
    with (
        patch("retrieval_app.run_retrieve_pipeline", new=AsyncMock(side_effect=error)),
        pytest.raises(PipelineError) as raised,
    ):
        await retrieval_app.perform_retrieve(
            app.state, RetrieveRequest(url="https://example.com/a")
        )

    assert raised.value is error
    assert app.state.retrieve_metrics.requests == 1
    assert app.state.retrieve_metrics.errors == {"fetch_failed": 1}


def test_search_resolves_once_and_the_route_only_calls_perform_search() -> None:
    tree = ast.parse(inspect.getsource(retrieval_app.perform_search))
    calls = [
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    ]
    assert calls.count("resolve") == 1
    route = ast.parse(inspect.getsource(retrieval_app.search))
    route_calls = [
        node.func.id
        for node in ast.walk(route)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    ]
    assert route_calls == ["perform_search"]


async def test_search_route_body_equals_a_direct_perform_search_call(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Signals-only `/search`: the route serves what `perform_search` returns."""
    monkeypatch.setattr(app.state, "policy_metrics", retrieval_app.PolicyMetrics())
    monkeypatch.setattr(
        app.state,
        "operator_policy",
        OperatorPolicy(route_enforcement={"search": "signals_only"}),
    )
    fixed = SearchResponse(
        results=[],
        request_id="s-fixed",
        query="q",
        provider_used="searxng",
        flagged_results=2,
    )
    request_json: dict[str, Any] = {"query": "q", "promptguard_threshold": 0.4}
    with patch(
        "retrieval_app.run_search_pipeline", new=AsyncMock(return_value=fixed)
    ) as pipeline:
        resp = await client.post("/search", json=request_json)
        direct = await retrieval_app.perform_search(
            app.state, SearchRequest.model_validate(request_json)
        )

    assert resp.status_code == 200
    assert resp.json() == direct.model_dump(mode="json")
    assert direct.enforcement == "signals_only"
    assert direct.flagged_results == 2
    assert direct.effective_promptguard_threshold == 0.4
    assert pipeline.call_args.kwargs["policy"].enforcement == "signals_only"
    # One count per call: the route adds none of its own.
    assert app.state.search_metrics.requests == 2
    assert app.state.policy_metrics.served_flagged["search"] == 4


async def test_perform_search_raises_search_unavailable_when_policy_excludes_all(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    del client  # requested for the app.state it populates
    monkeypatch.setattr(app.state, "policy_metrics", retrieval_app.PolicyMetrics())
    brave = FakeSearchProvider(name="brave", paid=True)
    pipeline = AsyncMock()
    with (
        _borrowed_search_providers([brave]),
        patch("retrieval_app.run_search_pipeline", new=pipeline),
        pytest.raises(PipelineError) as raised,
    ):
        await retrieval_app.perform_search(
            app.state, SearchRequest(query="q", allow_paid_fallback=False)
        )

    assert raised.value.error == "search_unavailable"
    assert raised.value.reason == contract.POLICY_EXCLUDED_ALL_PROVIDERS
    assert pipeline.await_count == 0
    assert brave.calls == []
    assert app.state.search_metrics.requests == 1
    assert app.state.search_metrics.errors == {"search_unavailable": 1}


@pytest.mark.parametrize("field", ["trusted_domains", "verified_domains"])
@pytest.mark.parametrize("over_budget", [False, True])
@pytest.mark.parametrize("invalid_entry", ["com", "\ud800"])
async def test_retrieve_normalizes_each_list_once_before_resolving(
    client: httpx.AsyncClient,
    field: str,
    over_budget: bool,
    invalid_entry: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    budget = 4096
    monkeypatch.setattr(app.state, "policy_domain_entries_max_bytes", budget)
    monkeypatch.setattr(
        app.state,
        "operator_policy",
        OperatorPolicy(fail_closed_floor=True, threshold=0.5, threshold_ceiling=0.5),
    )
    if over_budget:
        prefix = " .Example.COM. "
        tail = "straße.de"
        padding = " " * (budget - len((prefix + "\n" + tail).encode("utf-8")))
        raw_entries = [prefix, padding + tail, "overbudget.example", "bad..entry"]
        assert url_validator.domain_list_bytes(raw_entries[:2]) == budget
        expected = [".example.com", "xn--strae-oqa.de"]
        dropped = 2
    else:
        raw_entries = [invalid_entry, " .Example.COM. "] + [
            f"Site{index}.EXAMPLE." for index in range(68)
        ]
        expected = [".example.com"] + [f"site{index}.example" for index in range(68)]
        assert len(raw_entries) == 70
        assert len(expected) == 69
        dropped = 1
    other_field = (
        "verified_domains" if field == "trusted_domains" else "trusted_domains"
    )
    payload = {
        "url": "https://example.com/",
        "promptguard_threshold": 0.9,
        "promptguard_fail_closed": False,
        field: raw_entries,
        other_field: [" " * (budget - len(".Other.EXAMPLE")) + ".Other.EXAMPLE"],
        "blocked_domains": [" Evil.COM. ", "straße.de"]
        + (["\ud800"] if over_budget else []),
    }
    content = RetrievedContent(
        request_id="domain-policy",
        source_url="https://example.com/",
        final_url="https://example.com/",
        body="A calm page.",
        word_count=3,
        content_type="html",
        trust_score=0.7,
        trust_tier=TrustTier.STANDARD,
        stage2_verdict=Stage2Verdict.CLEAN,
        stage3_verdict=Stage3Verdict.SAFE,
        domain="example.com",
    )
    with (
        patch("retrieval_app.run_retrieve_pipeline", return_value=content) as pipeline,
        patch(
            "retrieval_app.normalize_domain_entries",
            wraps=url_validator.normalize_domain_entries,
        ) as normalize,
        patch("retrieval_app.resolve", wraps=resolve) as resolver,
        patch.object(
            RetrieveRequest,
            "model_copy",
            autospec=True,
            side_effect=RetrieveRequest.model_copy,
        ) as copy,
    ):
        response = await client.post(
            "/retrieve",
            content=json.dumps(payload),
            headers={"content-type": "application/json"},
        )
    assert response.status_code == 200
    # The request reaches the pipeline as sent; the policy is a parameter.
    sent = pipeline.call_args.args[0]
    assert isinstance(sent, RetrieveRequest)
    assert getattr(sent, field) == raw_entries
    policy = pipeline.call_args.kwargs["policy"]
    assert policy.blocked_domains == ("evil.com", "xn--strae-oqa.de")
    assert policy.threshold == 0.5
    assert policy.fail_closed is True
    assert policy.trusted_domains == policy.verified_domains == ()
    inputs = resolver.call_args.args[1]
    assert list(getattr(inputs, field)) == expected
    assert list(getattr(inputs, other_field)) == [".other.example"]
    assert response.json()["ignored_policy_inputs"] == [
        "fail_closed_floor",
        "threshold_ceiling",
        "trusted_not_granted",
        "verified_not_granted",
    ]
    assert normalize.call_count == 3
    assert [call.kwargs for call in normalize.call_args_list] == [
        {"denylist": False, "budget_bytes": budget},
        {"denylist": False, "budget_bytes": budget},
        {"denylist": True, "budget_bytes": None},
    ]
    copy.assert_not_called()
    counters = (await client.get("/metrics")).json()
    assert counters["retrieve"]["policy_invalid_domain_entry"] == dropped + (
        1 if over_budget else 0
    )
    assert counters["search"]["policy_invalid_domain_entry"] == 0
    assert counters["search"]["policy_suffix_trusted_skip"] == 0
    assert "\ud800" not in caplog.text
    assert "overbudget.example" not in caplog.text


@pytest.mark.parametrize("budget", [4096, 65536, 1048576])
async def test_retrieve_refuses_over_budget_denylist_before_any_canonicalization(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, budget: int
) -> None:
    monkeypatch.setattr(app.state, "policy_domain_entries_max_bytes", budget)
    # Raw bytes, not the stripped spelling or entry count, determine refusal.
    entries = [" " * budget + "evil.com"]
    with (
        patch("retrieval_app.run_retrieve_pipeline") as pipeline,
        patch("url_validator.canonicalize_host") as canonicalize,
        patch("retrieval_app.normalize_domain_entries") as normalize,
    ):
        response = await client.post(
            "/retrieve",
            json={
                "url": "https://example.com/",
                "blocked_domains": entries,
                "trusted_domains": [".example.com"],
                "verified_domains": [".other.example"],
            },
        )
    assert response.status_code == 422
    assert response.json() == {
        "error": "content_too_large",
        "reason": contract.POLICY_DOMAIN_LIST_TOO_LARGE,
        "request_id": response.json()["request_id"],
    }
    assert len(response.json()["request_id"]) == 32
    pipeline.assert_not_called()
    canonicalize.assert_not_called()
    normalize.assert_not_called()
    counters = (await client.get("/metrics")).json()["retrieve"]
    assert counters["errors"] == {"content_too_large": 1}
    assert counters["requests"] == 1
    assert counters["policy_invalid_domain_entry"] == 0


async def test_retrieve_enforces_a_denylist_at_the_exact_raw_byte_budget(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app.state, "policy_domain_entries_max_bytes", 4096)
    entries = [" " * (4096 - len("EVIL.com")) + "EVIL.com"]
    with (
        patch("pipeline.orchestrator.validate_url", new=url_validator.validate_url),
        patch("url_validator.socket.getaddrinfo") as dns,
    ):
        response = await client.post(
            "/retrieve",
            json={"url": "https://www.evil.com/", "blocked_domains": entries},
        )
    assert response.status_code == 422
    assert response.json()["error"] == "blocked_domain"
    dns.assert_not_called()
    assert app.state.retrieve_metrics.policy_invalid_domain_entry == 0


@pytest.mark.parametrize("field", ["trusted_domains", "verified_domains"])
@pytest.mark.parametrize("entry", [".example.com", "www.example.com"])
async def test_retrieve_wildcard_resolution_reaches_served_metrics(
    client: httpx.AsyncClient, field: str, entry: str
) -> None:
    app.state.operator_policy = (
        OperatorPolicy(trusted_domains=(entry,))
        if field == "trusted_domains"
        else OperatorPolicy(verified_domains=(entry,))
    )
    classifier = make_mock_classifier(loaded=field == "trusted_domains")
    app.state.classifier = classifier
    url = "https://www.example.com/"
    with (
        patch(
            "pipeline.orchestrator.validate_url",
            return_value=("93.184.216.34", "www.example.com"),
        ),
        patch(
            "pipeline.orchestrator.fetch_url",
            return_value=FetchResult(
                final_url=url,
                response_body=b"<html><body><p>A calm article.</p></body></html>",
                content_type="text/html",
                status_code=200,
            ),
        ),
    ):
        response = await client.post("/retrieve", json={"url": url})
    assert response.status_code == 200
    state = "skipped_trusted" if field == "trusted_domains" else "unavailable_allowed"
    assert response.json()["promptguard_state"] == state
    counters = (await client.get("/metrics")).json()["retrieve"]
    assert counters["policy_suffix_trusted_skip"] == int(entry.startswith("."))
    assert counters["promptguard_state"] == {state: 1}
    classifier.classify.assert_not_called()
    classifier.classify_windows.assert_not_called()


async def test_metrics_retrieve_records_blocked_by_reason_from_diagnostic(
    client: httpx.AsyncClient,
) -> None:
    """`/retrieve` keys ``blocked_by_reason`` on the quarantine diagnostic label."""
    content = RetrievedContent(
        request_id="r2",
        source_url="https://example.com/b",
        final_url="https://example.com/b",
        body="Content quarantined due to potential prompt injection.",
        word_count=6,
        content_type="html",
        trust_score=0.0,
        trust_tier=TrustTier.STANDARD,
        injection_detected=True,
        injection_spans=[DIAG_STRUCTURAL_BLOCKED],
        stage2_verdict=Stage2Verdict.BLOCKED,
        stage3_verdict=Stage3Verdict.SAFE,
        promptguard_state="structural_blocked",
        domain="example.com",
    )
    with patch(
        "retrieval_app.run_retrieve_pipeline", new=AsyncMock(return_value=content)
    ):
        resp = await client.post("/retrieve", json={"url": "https://example.com/b"})
    assert resp.status_code == 200

    metrics_resp = await client.get("/metrics")
    retrieve_metrics = metrics_resp.json()["retrieve"]
    assert retrieve_metrics["blocked_by_reason"] == {DIAG_STRUCTURAL_BLOCKED: 1}
    assert retrieve_metrics["promptguard_state"] == {"structural_blocked": 1}


async def test_metrics_retrieve_blocked_by_reason_unknown_diagnostic_buckets_to_other(
    client: httpx.AsyncClient,
) -> None:
    """An out-of-vocabulary diagnostic buckets to ``contract.METRICS_OTHER_BUCKET``."""
    content = RetrievedContent(
        request_id="r3",
        source_url="https://example.com/c",
        final_url="https://example.com/c",
        body="Content quarantined due to potential prompt injection.",
        word_count=6,
        content_type="html",
        trust_score=0.0,
        trust_tier=TrustTier.STANDARD,
        injection_detected=True,
        injection_spans=["unexpected_diagnostic"],
        stage2_verdict=Stage2Verdict.BLOCKED,
        stage3_verdict=Stage3Verdict.SAFE,
        promptguard_state="structural_blocked",
        domain="example.com",
    )
    with patch(
        "retrieval_app.run_retrieve_pipeline", new=AsyncMock(return_value=content)
    ):
        resp = await client.post("/retrieve", json={"url": "https://example.com/c"})
    assert resp.status_code == 200

    metrics_resp = await client.get("/metrics")
    retrieve_metrics = metrics_resp.json()["retrieve"]
    assert retrieve_metrics["blocked_by_reason"] == {contract.METRICS_OTHER_BUCKET: 1}


async def test_metrics_retrieve_error_keys_on_error_code_not_reason(
    client: httpx.AsyncClient,
) -> None:
    """`/retrieve` errors key on the closed ``error`` code, never on ``reason``."""
    exc = PipelineError(
        error="private_ip",
        reason=(
            "URL resolves to a private/internal address: 10.0.0.5 for "
            "https://internal.example/secret"
        ),
        request_id="r4",
    )
    with patch("retrieval_app.run_retrieve_pipeline", new=AsyncMock(side_effect=exc)):
        resp = await client.post(
            "/retrieve", json={"url": "https://internal.example/secret"}
        )
    assert resp.status_code == 422
    assert "internal.example" in resp.json()["reason"]

    metrics_resp = await client.get("/metrics")
    body = metrics_resp.json()
    assert body["retrieve"]["errors"] == {"private_ip": 1}
    assert "internal.example" not in json.dumps(body)


async def test_metrics_search_records_omitted_and_unscanned_from_response(
    client: httpx.AsyncClient,
) -> None:
    """`/search` folds ``omitted_by_reason``/``unscanned_results`` from the response."""
    response = SearchResponse(
        results=[],
        request_id="s1",
        query="test",
        provider_used="searxng",
        omitted_results=1,
        omitted_by_reason={contract.OMIT_INVALID_URL: 1},
        unscanned_results=2,
    )
    with patch(
        "retrieval_app.run_search_pipeline", new=AsyncMock(return_value=response)
    ):
        resp = await client.post("/search", json={"query": "test"})
    assert resp.status_code == 200

    metrics_resp = await client.get("/metrics")
    search_metrics = metrics_resp.json()["search"]
    assert search_metrics["requests"] == 1
    assert search_metrics["omitted_by_reason"] == {contract.OMIT_INVALID_URL: 1}
    assert search_metrics["unscanned_results"] == 2


async def test_metrics_search_records_the_url_audit_blocks(
    client: httpx.AsyncClient,
) -> None:
    """US-003: drive A's eighteen blocks reach `/metrics` through the handler.

    The real pipeline, not a stubbed `SearchResponse`: `blocked_url` has to
    survive `contract.OMISSION_REASONS` membership or it buckets to `other`,
    and that membership is the half a response-level assertion cannot see.
    """
    from tests.test_orchestrator import _AUDIT_DRIVE_A_ROWS

    hostile = [raw for raw, reason, _token in _AUDIT_DRIVE_A_ROWS if reason is not None]
    assert len(hostile) == 18
    fake = FakeSearchProvider(
        name="searxng",
        outcome=ProviderSearchResult(
            provider_name="searxng",
            results=[
                {"title": f"h{index}", "url": raw, "content": "a snippet"}
                for index, raw in enumerate(hostile)
            ],
            unresponsive_engines=[],
        ),
    )

    with _borrowed_search_providers([fake]):
        resp = await client.post(
            "/search",
            json={
                "query": "audit",
                "num_results": 10,
                "promptguard_fail_closed": False,
            },
        )

    assert resp.status_code == 200
    assert resp.json()["results"] == []
    assert resp.json()["omitted_by_reason"] == {contract.OMIT_BLOCKED_URL: 18}

    metrics_resp = await client.get("/metrics")
    search_metrics = metrics_resp.json()["search"]
    assert search_metrics["omitted_by_reason"] == {contract.OMIT_BLOCKED_URL: 18}
    assert contract.METRICS_OTHER_BUCKET not in search_metrics["omitted_by_reason"]


async def test_metrics_search_omitted_by_reason_unknown_key_buckets_to_other(
    client: httpx.AsyncClient,
) -> None:
    """An out-of-vocabulary omission reason buckets to ``METRICS_OTHER_BUCKET``."""
    response = SearchResponse(
        results=[],
        request_id="s2",
        query="test",
        provider_used="searxng",
        omitted_by_reason={"unexpected_reason": 1},
    )
    with patch(
        "retrieval_app.run_search_pipeline", new=AsyncMock(return_value=response)
    ):
        resp = await client.post("/search", json={"query": "test"})
    assert resp.status_code == 200

    metrics_resp = await client.get("/metrics")
    search_metrics = metrics_resp.json()["search"]
    assert search_metrics["omitted_by_reason"] == {contract.METRICS_OTHER_BUCKET: 1}


async def test_metrics_search_error_keys_are_content_free(
    client: httpx.AsyncClient,
) -> None:
    """`/search` never leaks the SearXNG URL from ``reason`` into the metrics key."""
    # The full URL, not the bare host: the metrics body legitimately contains
    # the "searxng_unavailable" error key, so the leak check needs a token that
    # only the URL can produce.
    searxng_url = "http://searxng:8080"
    # The `reason` format US-002 narrowed to: an origin plus a closed detail
    # token, never `str(exc)`. Written out by hand here because this test
    # patches `run_search_pipeline` away — so if the real composition changes
    # again, this fixture is what has to be brought back into step with it.
    exc = PipelineError(
        error="searxng_unavailable",
        reason=f"SearXNG not reachable at {searxng_url}: connect_error",
        request_id="s3",
    )
    with patch("retrieval_app.run_search_pipeline", new=AsyncMock(side_effect=exc)):
        resp = await client.post("/search", json={"query": "test"})
    assert resp.status_code == 422
    assert searxng_url in resp.json()["reason"]

    metrics_resp = await client.get("/metrics")
    body = metrics_resp.json()
    assert body["search"]["errors"] == {"searxng_unavailable": 1}
    assert body["search"]["requests"] == 1
    assert searxng_url not in json.dumps(body)


async def test_metrics_counts_search_unavailable_under_its_own_key(
    client: httpx.AsyncClient,
) -> None:
    """The 1.2.0 code reaches `/metrics` as itself, not as an overflow bucket.

    `SearchMetrics.record_error` keys straight off `PipelineError.error` with
    no closed-set filter, so a code added to the vocabulary is counted under
    its own name today. This pins that: a filter introduced later — or a
    mapping that folded the new code into the legacy pair — would fail here
    rather than quietly changing what an operator's dashboard sums.
    """
    exc = PipelineError(
        error="search_unavailable",
        reason="brave: quota",
        request_id="s4",
    )
    with patch("retrieval_app.run_search_pipeline", new=AsyncMock(side_effect=exc)):
        resp = await client.post("/search", json={"query": "test"})
    assert resp.status_code == 422
    assert resp.json()["error"] == "search_unavailable"

    metrics_resp = await client.get("/metrics")
    body = metrics_resp.json()
    assert body["search"]["errors"] == {"search_unavailable": 1}
    assert body["search"]["requests"] == 1


# ---------------------------------------------------------------------------
# Lifespan: startup yields immediately, the fetch runs behind it
# ---------------------------------------------------------------------------
#
# `feature-forage-model-bootstrap` US-001. These tests need a harness of their
# own: the `client` fixture above drives the app through `httpx.ASGITransport`,
# which never fires lifespan events at all, so every assertion about startup
# would pass vacuously against it. The helper below runs the *real* `lifespan`
# context manager — the same code uvicorn runs — with only the Valkey client
# replaced, and is the only place in the suite where `app.state` is populated
# by the service rather than by a fixture.


class _LifespanCache(FakeContentCache):
    """`FakeContentCache` plus the two methods only the lifespan calls."""

    async def connect(self) -> bool:
        """Report the settable ``connected`` state, mirroring ``ContentCache``."""
        return self.connected


@asynccontextmanager
async def _running_app(
    *,
    cache_connected: bool = True,
) -> AsyncGenerator[httpx.AsyncClient, None]:
    """Start the app through its real lifespan and hand back a client."""
    with patch("retrieval_app.ContentCache") as cache_factory:
        cache_factory.return_value = _LifespanCache(connected=cache_connected)
        async with lifespan(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test"
            ) as lifespan_client:
                yield lifespan_client


_TINY_MODEL_DIR = Path(__file__).resolve().parent / "fixtures" / "tiny_model"


async def _settled(task: asyncio.Task[bool], *, timeout: float = 15.0) -> bool:
    """Wait for the acquisition task to finish, generously.

    The budget is deliberately far larger than the work: a shared CI runner
    can stall a thread hand-off for a second or more, and a tight bound here
    would buy nothing but a flaky suite. The assertion that matters is what
    the task *did*, not how fast it did it.

    Only usable when the acquisition **succeeds**: since US-005 the task is a
    retry loop with no ending short of a loaded classifier, so awaiting it
    after a failure hangs until the timeout. :func:`_first_attempt_failed` is
    the observable for the failing case.
    """
    return await asyncio.wait_for(task, timeout=timeout)


def _park_the_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Push the first retry an hour out, so exactly one attempt runs.

    Every lifespan test that lets an acquisition *fail* needs this. The task
    retries until it loads, so without it a test asserting "one ERROR" would
    race the second attempt, and one asserting a counter would read whichever
    value the scheduler happened to leave. An hour is not a wait — the lifespan
    cancels the sleeping task on the way out — it is a guarantee that nothing
    else runs while the assertions do.
    """
    monkeypatch.setattr(model_fetcher, "RETRY_INITIAL_BACKOFF_S", 3600.0)


async def _first_attempt_failed(*, timeout: float = 15.0) -> None:
    """Wait until the acquisition has completed one attempt without loading.

    ``retries_scheduled`` moves when the loop arms the next attempt, which is
    the first observable moment after an attempt has finished and failed — and
    unlike awaiting the task, it exists in a world where the task never ends.
    """
    model_metrics: ModelMetrics = app.state.model_metrics
    deadline = time.monotonic() + timeout
    while model_metrics.retries_scheduled < 1:
        assert time.monotonic() < deadline, "the acquisition never finished an attempt"
        await asyncio.sleep(0.01)


@asynccontextmanager
async def _fetchable_environment(
    monkeypatch: pytest.MonkeyPatch,
    *,
    model_id: str = DEFAULT_MODEL_ID,
) -> AsyncGenerator[MagicMock, None]:
    """A cache root, a manifest and a token that let exactly one fetch succeed.

    Everything here is the production seam: ``HF_HOME`` places the cache,
    ``HF_TOKEN`` authorises the fetch, and the manifest is the committed pin
    (swapped for one describing the tiny-model fixture, since the real one is
    US-003's). Only ``snapshot_download`` is a double.
    """
    files = {
        path.name: path.read_bytes()
        for path in sorted(_TINY_MODEL_DIR.iterdir())
        if path.is_file()
    }
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        cache_root = root / "model-cache"
        cache_root.mkdir()
        manifest = root / "weights_manifest.json"
        manifest.write_text(
            json.dumps(
                weights_manifest_document(
                    files,
                    model_id=model_id,
                    revision=DEFAULT_MODEL_REVISION,
                )
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("HF_HOME", str(cache_root))
        monkeypatch.setenv("HF_TOKEN", "hf_" + "x" * 34)
        monkeypatch.delenv("FORAGE_MODEL_REVISION", raising=False)
        monkeypatch.setattr(model_fetcher, "MANIFEST_PATH", manifest)
        with patch("huggingface_hub.snapshot_download") as download:
            download.side_effect = hub_download_double(files)
            yield download


def _blocking_acquisition(
    release: threading.Event,
    *,
    loads: bool = True,
) -> Callable[..., bool]:
    """An acquisition that parks in its worker thread until *release* is set.

    Stands in for the minutes a real ~270 MiB fetch takes, without the
    minutes. It runs in the thread `asyncio.to_thread` gives it, so a blocking
    wait here is exactly the pressure a real download applies to the event
    loop — which is to say, none, if the wiring is right.
    """

    def _acquire(
        classifier: PromptGuardClassifier,
        *,
        metrics: ModelMetrics | None = None,
        **_kwargs: object,
    ) -> bool:
        if metrics is not None:
            metrics.fetch_in_progress = True
        try:
            release.wait(timeout=10)
        finally:
            if metrics is not None:
                metrics.fetch_in_progress = False
        if loads:
            classifier._loaded = True
        return loads

    return _acquire


async def test_lifespan_startup_yields_immediately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Startup must not wait on the fetch — uvicorn serves nothing until it returns.

    Our compose probe (`curl -fsS -o /dev/null`, 30 s interval, 5 s timeout,
    3 retries, 30 s `start_period`) checks liveness, not health. Blocking for a
    ~270 MiB download would report unhealthy, not trigger a Compose restart.
    The acquisition parks for up to 10 s here; if
    startup were awaiting it, this test would take that long instead of
    milliseconds.
    """
    release = threading.Event()
    monkeypatch.setattr(
        model_fetcher, "acquire_and_load", _blocking_acquisition(release)
    )
    try:
        started_at = time.monotonic()
        async with _running_app():
            elapsed = time.monotonic() - started_at

            assert elapsed < 2.0
            model_task = cast("asyncio.Task[bool]", app.state.model_task)
            assert model_task.done() is False
    finally:
        release.set()


async def test_health_answers_while_the_fetch_is_in_flight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`/health` latency is unaffected by an acquisition running behind it.

    Measured with a *connected* cache, which is what the story's independent
    test asks for and what makes the number meaningful: the AC's "no latency
    beyond the pre-existing 2 s cache-reconnect floor" names a floor that only
    a *disconnected* cache can spend (`cache.py`'s `_RECONNECT_TIMEOUT_S`
    bounds one reconnect attempt), and that spend has nothing to do with the
    fetch. With the cache connected there is no floor to hide behind, so the
    assertion is the strict one: every response inside a fraction of a second,
    while the fetch is provably still running.
    """
    release = threading.Event()
    monkeypatch.setattr(
        model_fetcher, "acquire_and_load", _blocking_acquisition(release)
    )
    try:
        async with _running_app(cache_connected=True) as client:
            await asyncio.sleep(0.05)
            model_metrics: ModelMetrics = app.state.model_metrics
            assert model_metrics.fetch_in_progress is True

            latencies: list[float] = []
            for _ in range(5):
                started_at = time.monotonic()
                response = await client.get("/health")
                latencies.append(time.monotonic() - started_at)

                assert response.status_code == 200
                assert response.json()["promptguard_loaded"] is False

            assert max(latencies) < 1.0
            assert model_metrics.fetch_in_progress is True
    finally:
        release.set()


async def test_health_answers_while_a_fetched_page_is_being_extracted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`/health` stays responsive while stage 1 parses a fetched page.

    The shape of the test above, with the same connected cache for the same
    reason — no reconnect floor to hide behind — and a different thing held:
    a `/retrieve` whose `extract_html` is parked in its worker thread, standing
    in for a pathological page. With stage 1 on the event loop every `/health`
    would wait for it (`hardening-retrieve-parity` US-002).
    """
    acquisition = threading.Event()
    monkeypatch.setattr(
        model_fetcher, "acquire_and_load", _blocking_acquisition(acquisition)
    )
    entered = threading.Event()
    release = threading.Event()

    def _blocking_extract_html(
        html_content: str,
        source_url: str | None = None,
        *,
        with_inline: bool = False,
    ) -> ExtractionResult:
        entered.set()
        release.wait(timeout=10)
        return extract_html(html_content, source_url, with_inline=with_inline)

    fetch = AsyncMock(
        return_value=FetchResult(
            final_url="https://example.com/",
            response_body=b"<html><body><p>A calm page.</p></body></html>",
            content_type="text/html",
            status_code=200,
        )
    )
    try:
        with (
            patch(
                "pipeline.orchestrator.validate_url",
                new=AsyncMock(return_value=("93.184.216.34", "example.com")),
            ),
            patch("pipeline.orchestrator.fetch_url", new=fetch),
            patch("pipeline.html_subprocess.extract_html", new=_blocking_extract_html),
        ):
            async with _running_app(cache_connected=True) as client:
                retrieve = asyncio.create_task(
                    client.post("/retrieve", json={"url": "https://example.com/"})
                )
                deadline = time.monotonic() + 10
                while not entered.is_set():
                    assert time.monotonic() < deadline, "extraction never started"
                    await asyncio.sleep(0.01)

                latencies: list[float] = []
                for _ in range(5):
                    started_at = time.monotonic()
                    response = await client.get("/health")
                    latencies.append(time.monotonic() - started_at)
                    assert response.status_code == 200

                assert max(latencies) < 1.0
                assert retrieve.done() is False
                release.set()
                assert (await retrieve).status_code == 200
    finally:
        release.set()
        acquisition.set()


async def test_metrics_reports_fetch_in_progress_while_downloading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The counter that tells an operator "downloading" from "wedged"."""
    release = threading.Event()
    monkeypatch.setattr(
        model_fetcher, "acquire_and_load", _blocking_acquisition(release)
    )
    try:
        async with _running_app() as client:
            await asyncio.sleep(0.05)
            during = (await client.get("/metrics")).json()["model"]

            assert during["fetch_in_progress"] is True
            assert during["fetch_failures"] == 0
    finally:
        release.set()


async def test_promptguard_loaded_flips_without_a_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """False to true in place, through the real fetch-verify-load wiring.

    Only the transport is mocked: `snapshot_download` writes the committed
    tiny-model fixture into a real hub cache layout, and the module's own
    verifier and `PromptGuardClassifier.load()` do the rest. The `/health`
    body is read before and after, and the three fields a consumer gates on
    all move together.
    """
    async with (
        _fetchable_environment(monkeypatch) as download,
        _running_app() as client,
    ):
        before = (await client.get("/health")).json()

        assert before["promptguard_loaded"] is False
        assert DEGRADED_PROMPTGUARD_UNAVAILABLE in before["degraded_reasons"]
        assert "search_sanitization" not in before["capabilities"]

        await _settled(cast("asyncio.Task[bool]", app.state.model_task))
        after = (await client.get("/health")).json()

        assert after["promptguard_loaded"] is True
        assert DEGRADED_PROMPTGUARD_UNAVAILABLE not in after["degraded_reasons"]
        assert after["capabilities"]["search_sanitization"] == 1
        assert after["status"] == "healthy"
        assert download.call_count == 1


async def test_a_credential_less_boot_stays_degraded_and_says_so_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The stock image's honest state: no credentials, still up, audibly degraded.

    This is the container CI's `smoke` job runs and the one a third party gets
    from `docker run`. US-001 asserted the counters stayed at zero here and
    left a note that the combined "every source failed" ERROR was US-004's; it
    is now US-004's, so the counter moves and the line is logged — once,
    naming both sources. Nothing was *attempted* (both credentials are
    absent), and that is precisely why the acquisition itself counts as the
    failed attempt: a degraded container with every counter at zero is the
    silent path this spec exists to close.

    Since US-005 the attempt is the first turn of a retry loop, so the ERROR
    is "once per attempt" rather than "once ever" — `_park_the_retry` holds the
    second attempt off while the assertions run, and the loop is cancelled with
    the lifespan.
    """
    monkeypatch.setenv("HF_HOME", "/nonexistent-model-cache")
    _park_the_retry(monkeypatch)

    with (
        patch("huggingface_hub.snapshot_download") as download,
        patch("subprocess.run") as run,
        caplog.at_level("DEBUG", logger="model_fetcher"),
    ):
        async with _running_app() as client:
            await _first_attempt_failed()
            body = (await client.get("/health")).json()

            assert body["status"] == "degraded"
            assert body["promptguard_loaded"] is False
            assert DEGRADED_PROMPTGUARD_UNAVAILABLE in body["degraded_reasons"]
            assert cast(MagicMock, download).call_count == 0
            assert cast(MagicMock, run).call_count == 0
            assert (await client.get("/metrics")).json()["model"] == {
                "fetch_failures": 1,
                "verify_failures": 0,
                "quarantines": 0,
                "fetch_in_progress": False,
                "retries_scheduled": 1,
                "device_failovers": 0,
                "oom_batch_reductions": 0,
                "oom_refusals": 0,
                "effective_batch_size": None,
            }

    errors = [
        record.getMessage() for record in caplog.records if record.levelname == "ERROR"
    ]
    assert len(errors) == 1
    assert errors[0].startswith("weights_unavailable")
    assert "huggingface=skipped_no_token" in errors[0]
    assert "mirror=skipped_no_token" in errors[0]


async def test_the_running_acquisition_is_the_one_published_on_app_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`app.state.model_acquisition` must be the object holding the live lock.

    Single-flight only means anything if every caller shares one
    `WeightAcquisition`: a second caller that constructed its own would get its
    own `asyncio.Lock` and start a second ~270 MiB download beside the first.
    The published object is the *mechanism* by which they share it, so "it is
    published" is not enough — this asserts it is the one the running task is
    using, by reading `in_flight` while that task is provably parked inside an
    acquisition.

    Added after a mutation escape: replacing the published object with `None`
    broke nothing, because the reason it exists lives in the next story rather
    than in this diff.
    """
    release = threading.Event()
    monkeypatch.setattr(
        model_fetcher, "acquire_and_load", _blocking_acquisition(release)
    )
    try:
        async with _running_app():
            await asyncio.sleep(0.05)
            acquisition = cast(
                "model_fetcher.WeightAcquisition", app.state.model_acquisition
            )
            model_task = cast("asyncio.Task[bool]", app.state.model_task)

            assert acquisition.in_flight is True
            assert acquisition.metrics is app.state.model_metrics
            assert await acquisition.attempt_once() is False
            assert model_task.done() is False
    finally:
        release.set()


async def test_the_acquisition_task_does_not_outlive_the_lifespan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shutdown cancels the handle it created — a leaked task hangs pytest.

    The retry loop has no ending short of a loaded classifier, so this is not
    tidiness: cancellation is the only thing that stops it, and a task nothing
    cancels outlives the lifespan — which under pytest is a hang rather than a
    warning.
    """
    release = threading.Event()
    monkeypatch.setattr(
        model_fetcher, "acquire_and_load", _blocking_acquisition(release)
    )
    try:
        async with _running_app():
            model_task = cast("asyncio.Task[bool]", app.state.model_task)

            assert model_task.done() is False

        assert model_task.cancelled() is True
    finally:
        release.set()


async def test_the_lifespan_calls_the_fetcher_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`asyncio.to_thread`, not a bare task around synchronous work.

    A task around a blocking call would still stall the loop the moment it was
    scheduled; the thread is what keeps `/health` answering. Asserted by
    recording the thread the acquisition actually runs on.
    """
    threads: list[int] = []

    def _record(
        classifier: PromptGuardClassifier,
        *,
        metrics: ModelMetrics | None = None,
        **_kwargs: object,
    ) -> bool:
        threads.append(threading.get_ident())
        return False

    _park_the_retry(monkeypatch)
    monkeypatch.setattr(model_fetcher, "acquire_and_load", _record)
    async with _running_app():
        await _first_attempt_failed()

    assert threads and threads[0] != threading.get_ident()


@pytest.mark.parametrize("model_id", [DEFAULT_MODEL_ID, "acme/second-guard"])
async def test_lifespan_passes_selected_model_through_acquisition_and_both_loaders(
    monkeypatch: pytest.MonkeyPatch, model_id: str
) -> None:
    monkeypatch.setattr(
        model_fetcher, "ALLOWED_MODEL_IDS", frozenset({DEFAULT_MODEL_ID, model_id})
    )
    monkeypatch.setenv(model_fetcher.MODEL_ID_ENV_VAR, model_id)
    received: list[str | None] = []
    original = model_fetcher.acquire_and_load

    def _record(
        classifier: PromptGuardClassifier,
        *,
        metrics: ModelMetrics | None = None,
        model_id: str | None = None,
        **_kwargs: object,
    ) -> bool:
        received.append(model_id)
        return original(classifier, model_id=model_id, metrics=metrics)

    monkeypatch.setattr(model_fetcher, "acquire_and_load", _record)
    with (
        patch("transformers.AutoTokenizer.from_pretrained") as tokenizer,
        patch(
            "transformers.AutoModelForSequenceClassification.from_pretrained"
        ) as model,
        patch("retrieval_app._warn_if_envelope_memory_rule_unmet") as envelope,
    ):
        model.return_value.config.id2label = {0: "BENIGN", 1: "INJECTION"}
        async with (
            _fetchable_environment(monkeypatch, model_id=model_id),
            _running_app() as running,
        ):
            assert await _settled(app.state.model_task) is True
            acquisition: model_fetcher.WeightAcquisition = app.state.model_acquisition
            assert acquisition._model_id == model_id
            assert received == [model_id]
            assert tokenizer.call_args.args == (model_id,)
            assert model.call_args.args == (model_id,)
            assert envelope.call_args.kwargs["model_id"] == model_id
            assert tokenizer.call_args.kwargs["local_files_only"] is True
            assert model.call_args.kwargs["use_safetensors"] is True
            assert model.call_args.kwargs["revision"] == DEFAULT_MODEL_REVISION
            assert tokenizer.call_args.kwargs["revision"] == DEFAULT_MODEL_REVISION

            monkeypatch.setenv(model_fetcher.MODEL_ID_ENV_VAR, "secret-sentinel")
            with patch(
                "model_fetcher.resolve_model_id",
                side_effect=AssertionError("health must read startup state"),
            ):
                for loaded in (True, False):
                    app.state.classifier._loaded = loaded
                    response = await running.get("/health")
                    assert response.status_code == 200
                    assert response.json()["promptguard_model"] == model_id
                    assert response.json()["promptguard_loaded"] is loaded


@pytest.mark.parametrize("configured", [None, "", " \t\n", DEFAULT_MODEL_ID])
async def test_lifespan_default_model_is_reported_even_when_unloaded(
    monkeypatch: pytest.MonkeyPatch, configured: str | None
) -> None:
    if configured is not None:
        monkeypatch.setenv(model_fetcher.MODEL_ID_ENV_VAR, configured)
    _park_the_retry(monkeypatch)
    monkeypatch.setattr(
        model_fetcher, "acquire_and_load", _acquisition_that_never_loads
    )
    async with _running_app() as running:
        response = await running.get("/health")
        assert response.status_code == 200
        assert response.json()["promptguard_model"] == DEFAULT_MODEL_ID
        assert response.json()["promptguard_loaded"] is False


@pytest.mark.parametrize(
    "configured",
    ["evil/model", "meta-llama/Llama-Prompt-Guard-3-1B", "secret-sentinel\ninjected"],
)
async def test_lifespan_refuses_disallowed_model_without_echoing_the_value(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    configured: str,
) -> None:
    monkeypatch.setenv(model_fetcher.MODEL_ID_ENV_VAR, configured)
    with (
        patch("model_fetcher.WeightAcquisition") as acquisition,
        pytest.raises(
            model_fetcher.ModelConfigurationError, match=r"^model_id_not_allowed$"
        ),
    ):
        async with lifespan(FastAPI()):
            pytest.fail("disallowed model reached serving startup")
    acquisition.assert_not_called()
    assert [(record.levelname, record.getMessage()) for record in caplog.records] == [
        ("WARNING", "model_id_not_allowed")
    ]
    assert configured not in caplog.text


async def test_lifespan_free_health_never_resolves_model_selection(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delattr(app.state, "promptguard_model")
    monkeypatch.setenv(model_fetcher.MODEL_ID_ENV_VAR, "evil/model")
    monkeypatch.setattr(app.state, "sanitizer_revision", "test-revision", raising=False)
    with patch(
        "model_fetcher.resolve_model_id",
        side_effect=AssertionError("health must not resolve a model"),
    ):
        assert (await client.get("/health")).json()[
            "promptguard_model"
        ] == DEFAULT_MODEL_ID


# `feature-forage-cache-fallback` US-001. The `cache:` bounds are validated at
# startup whichever storage is selected, so these run through the real lifespan
# for the same reason the weight-acquisition tests above do: the `client`
# fixture never fires it.


async def test_lifespan_publishes_the_validated_cache_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shipped `config.yaml` bounds reach `app.state` at startup."""
    _park_the_retry(monkeypatch)
    async with _running_app():
        settings = cast("CacheSettings", app.state.cache_settings)

        assert settings.max_entries == DEFAULT_CACHE_MAX_ENTRIES
        assert settings.max_bytes == DEFAULT_CACHE_MAX_BYTES


@pytest.mark.parametrize("concurrency", range(1, 9))
async def test_lifespan_sizes_classification_semaphore(
    monkeypatch: pytest.MonkeyPatch, concurrency: int
) -> None:
    _park_the_retry(monkeypatch)
    monkeypatch.setattr(
        model_fetcher, "acquire_and_load", _acquisition_that_never_loads
    )
    monkeypatch.setattr(
        retrieval_app,
        "_load_config",
        lambda: {"extraction": {"classification_concurrency": concurrency}},
    )
    async with _running_app():
        semaphore = cast(asyncio.Semaphore, app.state.classification_semaphore)
        async with asyncio.timeout(5):
            for _ in range(concurrency):
                await semaphore.acquire()
        try:
            assert semaphore.locked()
            assert app.state.extraction_settings.extraction_concurrency == 1
        finally:
            for _ in range(concurrency):
                semaphore.release()


@pytest.mark.parametrize(
    "config",
    [
        {"extraction": {"classification_concurrency": value}}
        for value in (0, 9, True, False, 1.0, "2", None)
    ]
    + [{"extraction": {"extraction_concurrency": 2}}],
)
async def test_lifespan_refuses_invalid_classification_concurrency(
    monkeypatch: pytest.MonkeyPatch, config: dict[str, Any]
) -> None:
    monkeypatch.setattr(retrieval_app, "_load_config", lambda: config)
    with pytest.raises(ExtractionConfigurationError):
        async with lifespan(FastAPI()):
            pytest.fail("invalid configuration reached serving startup")


@pytest.mark.parametrize("value", [-1, 17, "abc", True, False, 2.0, None])
async def test_lifespan_refuses_invalid_promptguard_threads(
    monkeypatch: pytest.MonkeyPatch, value: object
) -> None:
    monkeypatch.setattr(
        retrieval_app, "_load_config", lambda: {"promptguard_threads": value}
    )
    with (
        patch("retrieval_app.ContentCache", return_value=_LifespanCache()),
        pytest.raises(PromptGuardThreadsConfigurationError),
    ):
        async with lifespan(FastAPI()):
            pytest.fail("invalid thread setting reached serving startup")


@pytest.mark.parametrize(
    "config", [{}, {"promptguard_threads": 0}, {"promptguard_threads": 2}]
)
async def test_lifespan_threads_reach_the_loading_classifier(
    monkeypatch: pytest.MonkeyPatch, config: dict[str, Any]
) -> None:
    monkeypatch.setenv("TOKENIZERS_PARALLELISM", "operator-sentinel")
    monkeypatch.setattr(retrieval_app, "_load_config", lambda: config)

    def load(classifier: PromptGuardClassifier, **_kwargs: object) -> bool:
        return classifier.load()

    monkeypatch.setattr(model_fetcher, "acquire_and_load", load)
    with (
        patch("torch.set_num_threads") as set_threads,
        patch("transformers.AutoTokenizer.from_pretrained") as tokenizer,
        patch(
            "transformers.AutoModelForSequenceClassification.from_pretrained"
        ) as model,
    ):
        model.return_value.config.id2label = {0: "BENIGN", 1: "INJECTION"}

        def before_tokenization(*_args: object, **_kwargs: object) -> MagicMock:
            if config.get("promptguard_threads", 0):
                set_threads.assert_called_once_with(2)
                assert os.environ["TOKENIZERS_PARALLELISM"] == "false"
            else:
                set_threads.assert_not_called()
                assert os.environ["TOKENIZERS_PARALLELISM"] == "operator-sentinel"
            return MagicMock()

        tokenizer.side_effect = before_tokenization
        async with _running_app():
            assert await _settled(app.state.model_task) is True
            assert app.state.classifier.loaded is True
            assert not hasattr(app.state, "promptguard_threads")
            tokenizer.assert_called_once()


def test_provisional_memory_rule_constants_and_default_margins() -> None:
    assert PARENT_RESERVATION_BYTES == 512 * MEBIBYTE
    assert CLASSIFIER_RESIDENT_DELTA_BYTES_BY_MODEL == {
        PROMPT_GUARD_22M_ID: 0,
        _MODEL_ID_86M: 405 * MEBIBYTE,
    }
    assert DEFAULT_MODEL_ID == _MODEL_ID_86M
    assert PROVISIONAL_CLASSIFIER_WORKING_SET_BYTES == 64 * MEBIBYTE
    settings = extraction_settings_from_config({})

    def shared(model_id: str) -> int:
        return (
            PARENT_RESERVATION_BYTES
            + CLASSIFIER_RESIDENT_DELTA_BYTES_BY_MODEL[model_id]
            + settings.classification_concurrency
            * PROVISIONAL_CLASSIFIER_WORKING_SET_BYTES
            + settings.extraction_concurrency * settings.child_address_space_bytes
        )

    # The default 86M against the compose default of 1536m.
    default = shared(DEFAULT_MODEL_ID)
    assert default + CacheSettings().max_bytes == 1397 * MEBIBYTE
    assert 1536 * MEBIBYTE - (default + CacheSettings().max_bytes) == 139 * MEBIBYTE
    assert default + CacheSettings().max_value_bytes == 1369 * MEBIBYTE
    assert (
        1536 * MEBIBYTE - (default + CacheSettings().max_value_bytes) == 167 * MEBIBYTE
    )
    # The 22M opt-out still fits the previous 1 GiB envelope.
    small = shared(PROMPT_GUARD_22M_ID)
    assert small + CacheSettings().max_bytes == 992 * MEBIBYTE
    assert 1024 * MEBIBYTE - (small + CacheSettings().max_bytes) == 32 * MEBIBYTE
    assert small + CacheSettings().max_value_bytes == 964 * MEBIBYTE
    assert 1024 * MEBIBYTE - (small + CacheSettings().max_value_bytes) == 60 * MEBIBYTE


def test_every_allowlisted_model_has_a_resident_delta() -> None:
    """A model the service may select must never KeyError the boot memory rule."""
    missing = {
        model_id
        for model_id in model_fetcher.ALLOWED_MODEL_IDS
        if model_id not in CLASSIFIER_RESIDENT_DELTA_BYTES_BY_MODEL
    }
    assert missing == set()


async def test_lifespan_boots_the_86m_without_a_resident_delta_key_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _park_the_retry(monkeypatch)
    monkeypatch.setattr(
        model_fetcher, "acquire_and_load", _acquisition_that_never_loads
    )
    monkeypatch.setenv(model_fetcher.MODEL_ID_ENV_VAR, _MODEL_ID_86M)
    with patch.object(
        retrieval_app,
        "_cgroup_memory_snapshot",
        return_value={"cgroup_memory_max_bytes": 1024 * MEBIBYTE},
    ):
        async with _running_app() as client:
            response = await client.get("/health")
            assert response.status_code == 200
            assert response.json()["promptguard_model"] == _MODEL_ID_86M
    # The rule ran against the 86M's (provisional) resident delta, not the 22M's.
    warnings = [
        r.getMessage()
        for r in caplog.records
        if "envelope_memory_rule_unmet" in r.getMessage()
    ]
    assert len(warnings) == 1
    assert f"model_id={_MODEL_ID_86M} " in warnings[0]
    assert f"parent_bytes={(512 + 405) * MEBIBYTE} " in warnings[0]


@pytest.mark.parametrize(
    ("config", "limit", "required_mib", "delta_mib", "warns"),
    [
        ({}, 1024 * MEBIBYTE, 992, 0, False),
        ({}, 992 * MEBIBYTE, 992, 0, False),
        ({}, 992 * MEBIBYTE - 1, 992, 0, True),
        ({}, None, 992, 0, False),
        (
            {"extraction": {"classification_concurrency": 4}},
            1024 * MEBIBYTE,
            1184,
            0,
            True,
        ),
        (
            {"extraction": {"classification_concurrency": 4}},
            1184 * MEBIBYTE,
            1184,
            0,
            False,
        ),
        ({"cache": {"max_bytes": 128 * MEBIBYTE}}, 1024 * MEBIBYTE, 1088, 0, True),
        (
            {"extraction": {"child_address_space_bytes": 512 * MEBIBYTE}},
            1024 * MEBIBYTE,
            1120,
            0,
            True,
        ),
        ({}, 1024 * MEBIBYTE, 1440, 448, True),
    ],
)
async def test_lifespan_memory_rule_counts_configured_terms_once(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    config: dict[str, Any],
    limit: int | None,
    required_mib: int,
    delta_mib: int,
    warns: bool,
) -> None:
    _park_the_retry(monkeypatch)
    monkeypatch.setattr(
        model_fetcher, "acquire_and_load", _acquisition_that_never_loads
    )
    monkeypatch.setattr(retrieval_app, "_load_config", lambda: config)
    model_id = "test-model-with-larger-resident-set" if delta_mib else DEFAULT_MODEL_ID
    monkeypatch.setattr(
        model_fetcher, "ALLOWED_MODEL_IDS", frozenset({DEFAULT_MODEL_ID, model_id})
    )
    monkeypatch.setenv(model_fetcher.MODEL_ID_ENV_VAR, model_id)
    monkeypatch.setattr(
        retrieval_app,
        "CLASSIFIER_RESIDENT_DELTA_BYTES_BY_MODEL",
        {DEFAULT_MODEL_ID: 0, model_id: delta_mib * MEBIBYTE},
    )
    with patch.object(
        retrieval_app,
        "_cgroup_memory_snapshot",
        return_value={"cgroup_memory_max_bytes": limit},
    ) as snapshot:
        async with _running_app() as client:
            for _ in range(2):
                assert (await client.get("/health")).status_code == 200
            snapshot.assert_called_once_with()
            assert app.state.cache_backend == "memory"
            settings = app.state.extraction_settings
            cache_settings = app.state.cache_settings

    warnings = [
        r for r in caplog.records if "envelope_memory_rule_unmet" in r.getMessage()
    ]
    assert len(warnings) == int(warns)
    if warns:
        assert warnings[0].levelno == logging.WARNING
        assert warnings[0].getMessage() == (
            f"envelope_memory_rule_unmet — memory_max={limit} "
            f"required={required_mib * MEBIBYTE} "
            f"classification_concurrency={settings.classification_concurrency} "
            "worker_count=1 extract_route_enabled=0 "
            f"child_address_space_bytes={settings.child_address_space_bytes} "
            f"model_id={model_id} parent_bytes={(512 + delta_mib) * MEBIBYTE} "
            f"cache_backend=memory cache_term_bytes={cache_settings.max_bytes}"
        )


@pytest.mark.parametrize("concurrency", [1, 2])
async def test_retrieve_classifications_overlap_only_with_two_boot_permits(
    monkeypatch: pytest.MonkeyPatch, concurrency: int
) -> None:
    _park_the_retry(monkeypatch)
    monkeypatch.setattr(
        model_fetcher, "acquire_and_load", _acquisition_that_never_loads
    )
    monkeypatch.setattr(
        retrieval_app,
        "_load_config",
        lambda: {"extraction": {"classification_concurrency": concurrency}},
    )
    loop = asyncio.get_running_loop()
    entered = [asyncio.Event(), asyncio.Event()]
    release = [threading.Event(), threading.Event()]
    starts: list[float] = []
    ends: dict[int, float] = {}
    lock = threading.Lock()

    def classify_windows(text: str, **_kwargs: object) -> tuple[list[float], list[str]]:
        with lock:
            index = len(starts)
            starts.append(time.monotonic())
        loop.call_soon_threadsafe(entered[index].set)
        assert release[index].wait(10), "test did not release classifier"
        with lock:
            ends[index] = time.monotonic()
        return [0.0], [text]

    classifier = make_mock_classifier()
    classifier.classify_windows.side_effect = classify_windows
    monkeypatch.setattr(retrieval_app, "PromptGuardClassifier", lambda: classifier)
    with (
        patch(
            "pipeline.orchestrator.validate_url",
            return_value=("93.184.216.34", "example.com"),
        ),
        patch(
            "pipeline.orchestrator.fetch_url",
            return_value=FetchResult(
                final_url="https://example.com/article",
                content_type="text/html",
                response_body=(
                    b"<html><body><p>A calm article about gardening.</p></body></html>"
                ),
                status_code=200,
            ),
        ),
    ):
        async with _running_app() as client:
            tasks: list[asyncio.Task[httpx.Response]] = []
            try:
                tasks.append(
                    asyncio.create_task(
                        client.post(
                            "/retrieve", json={"url": "https://example.com/first"}
                        )
                    )
                )
                await asyncio.wait_for(entered[0].wait(), 5)
                tasks.append(
                    asyncio.create_task(
                        client.post(
                            "/retrieve", json={"url": "https://example.com/second"}
                        )
                    )
                )
                semaphore = cast(asyncio.Semaphore, app.state.classification_semaphore)
                if concurrency == 2:
                    await asyncio.wait_for(entered[1].wait(), 5)
                else:
                    async with asyncio.timeout(5):
                        while not semaphore._waiters:
                            await asyncio.sleep(0.01)
                    assert not entered[1].is_set()
                release[0].set()
                await asyncio.wait_for(entered[1].wait(), 5)
                release[1].set()
                responses = await asyncio.wait_for(asyncio.gather(*tasks), 5)
                for response in responses:
                    assert response.status_code == 200
                    assert response.json()["promptguard_state"] == "scanned"
                assert classifier.classify_windows.call_count == 2
                assert (starts[1] < ends[0]) is (concurrency == 2)
            finally:
                for gate in release:
                    gate.set()
                await asyncio.wait_for(
                    asyncio.gather(*tasks, return_exceptions=True), 15
                )


@pytest.mark.parametrize(
    "config",
    [
        [],
        ["cache"],
        "scalar",
        1,
        None,
        {"cache": "yes"},
        {"extraction": []},
        {"retrieve": None},
    ],
)
def test_unknown_key_warning_leaves_malformed_values_to_readers(
    config: object, caplog: pytest.LogCaptureFixture
) -> None:
    assert retrieval_app._warn_unknown_config_keys(config) == []
    assert not caplog.records


def test_unknown_blocks_are_not_walked_and_values_are_never_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = {
        "unknown_block": {"nested": "SENTINEL-VALUE"},
        "cache": MappingProxyType({"max_entires": {"nested": "SENTINEL-VALUE"}}),
        "extraction": {"max_pages": {"not_a_config_key": "SENTINEL-VALUE"}},
    }
    assert retrieval_app._warn_unknown_config_keys(config) == [
        "unknown_block",
        "cache.max_entires",
    ]
    assert [(record.levelno, record.getMessage()) for record in caplog.records] == [
        (logging.WARNING, "config_unknown_key — key=unknown_block"),
        (logging.WARNING, "config_unknown_key — key=cache.max_entires"),
    ]
    assert "SENTINEL-VALUE" not in caplog.text


def test_unknown_key_warning_discovers_new_registered_blocks(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(
        retrieval_app,
        "KNOWN_CONFIG_KEYS",
        retrieval_app.KNOWN_CONFIG_KEYS | {"future", "future.limit"},
    )
    assert retrieval_app._warn_unknown_config_keys(
        {"future": {"limit": 1, "typo": "SENTINEL-VALUE"}}
    ) == ["future.typo"]
    assert [record.getMessage() for record in caplog.records] == [
        "config_unknown_key — key=future.typo"
    ]


@pytest.mark.parametrize("with_typos", [False, True])
async def test_lifespan_warns_for_unknown_keys_without_changing_health(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    with_typos: bool,
) -> None:
    _park_the_retry(monkeypatch)
    monkeypatch.setattr(app, "state", type(app.state)())
    async with _running_app() as running:
        baseline = (await running.get("/health")).json()
    caplog.clear()
    config = retrieval_app._load_config()
    expected: list[str] = []
    if with_typos:
        config["promtguard_threshold"] = "SENTINEL-VALUE"
        config["extraction"]["max_pagse"] = "SENTINEL-VALUE"
        config["retrieve"]["max_promptguard_chnuks"] = "SENTINEL-VALUE"
        expected = [
            "extraction.max_pagse",
            "retrieve.max_promptguard_chnuks",
            "promtguard_threshold",
        ]
    monkeypatch.setattr(retrieval_app, "_load_config", lambda: config)
    with caplog.at_level(logging.DEBUG):
        async with _running_app() as running:
            response = await running.get("/health")
            assert response.status_code == 200
            health = response.json()
            for field in (
                "status",
                "degraded_reasons",
                "promptguard_loaded",
                "cache_connected",
                "sanitizer_revision",
            ):
                assert health[field] == baseline[field]
    warnings = [
        (record.levelno, record.getMessage())
        for record in caplog.records
        if "config_unknown_key" in record.getMessage()
    ]
    assert warnings == [
        (logging.WARNING, f"config_unknown_key — key={key}") for key in expected
    ]
    assert "SENTINEL-VALUE" not in caplog.text


@pytest.mark.parametrize(
    ("config", "error"),
    [
        ({"cache": "yes"}, CacheConfigurationError),
        ({"cache": {"max_entries": False}}, CacheConfigurationError),
        ({"extraction": []}, ExtractionConfigurationError),
        ({"extraction": {"max_pages": False}}, ExtractionConfigurationError),
        ({"retrieve": "yes"}, RetrieveConfigurationError),
        ({"retrieve": {"fetch_concurrency": False}}, RetrieveConfigurationError),
    ],
)
async def test_known_bad_config_values_still_refuse_boot(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    config: dict[str, Any],
    error: type[ValueError],
) -> None:
    monkeypatch.setattr(retrieval_app, "_load_config", lambda: config)
    with pytest.raises(error):
        async with lifespan(FastAPI()):
            pytest.fail("invalid configuration started")
    assert not any(
        "config_unknown_key" in record.getMessage() for record in caplog.records
    )


@pytest.mark.parametrize(
    "document_yaml", ["[secret-value]", '"secret-value"', "true", "123"]
)
async def test_domain_list_fallback_does_not_accept_non_mapping_config_documents(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    document_yaml: str,
) -> None:
    raw = yaml.safe_load(document_yaml)
    monkeypatch.setattr(retrieval_app, "_load_config", lambda: raw)
    with pytest.raises(AttributeError):
        async with lifespan(FastAPI()):
            pytest.fail("non-mapping configuration started")
    assert not any(
        "config_invalid_value" in record.getMessage() for record in caplog.records
    )
    assert "secret-value" not in caplog.text


@pytest.mark.parametrize(
    ("config", "expected", "warn"),
    [
        ({}, 65536, False),
        ({"policy_domain_entries_max_bytes": 4096}, 4096, False),
        ({"policy_domain_entries_max_bytes": 1048576}, 1048576, False),
        *[
            ({"policy_domain_entries_max_bytes": value}, 65536, True)
            for value in (
                4095,
                1048577,
                True,
                False,
                None,
                "secret-value",
                65536.0,
                list[str](),
            )
        ],
    ],
)
async def test_lifespan_domain_budget_warns_and_falls_back_without_echoing_value(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    config: dict[str, Any],
    expected: int,
    warn: bool,
) -> None:
    _park_the_retry(monkeypatch)
    monkeypatch.setattr(retrieval_app, "_load_config", lambda: config)
    # The global app's state is shared across tests; isolate this boot.
    monkeypatch.setattr(app, "state", type(app.state)())
    async with _running_app():
        assert app.state.policy_domain_entries_max_bytes == expected
    warnings = [
        record.getMessage()
        for record in caplog.records
        if "config_invalid_value" in record.getMessage()
    ]
    assert warnings == (
        ["config_invalid_value — key=policy_domain_entries_max_bytes"] if warn else []
    )
    assert "secret-value" not in caplog.text


def test_shipped_domain_budget_is_64_kib() -> None:
    assert retrieval_app._load_config()["policy_domain_entries_max_bytes"] == 65536


@pytest.mark.parametrize(
    ("config", "expected", "warn"),
    [
        (dict[str, Any](), 0.85, False),
        *[
            ({"promptguard_threshold": value}, 0.85, True)
            for value in (
                "abc",
                "invalid-\u2603",
                "invalid-\ud800",
                -0.1,
                1.7,
                True,
                False,
                None,
                list[str](),
                dict[str, object](),
                float("nan"),
                float("inf"),
                -float("inf"),
                10**400,
                -(10**400),
            )
        ],
        *[
            ({"promptguard_threshold": value}, float(value), False)
            for value in ("0.85", "0.5", "\uff10.\uff18\uff15", 0, 1, 0.5)
        ],
    ],
)
async def test_lifespan_validates_threshold_once_without_mutating_raw_config(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    config: dict[str, Any],
    expected: float,
    warn: bool,
) -> None:
    _park_the_retry(monkeypatch)
    monkeypatch.setattr(retrieval_app, "_load_config", lambda: config)
    monkeypatch.setattr(app, "state", type(app.state)())
    with caplog.at_level(logging.INFO, logger="retrieval_app"):
        async with _running_app():
            assert app.state.promptguard_threshold_default == expected
            if "promptguard_threshold" in config:
                assert (
                    app.state.config["promptguard_threshold"]
                    is config["promptguard_threshold"]
                )
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
        and "config_invalid_value" in record.getMessage()
    ]
    assert warnings == (
        [
            "config_invalid_value — key=promptguard_threshold. "
            "/extract reads the raw value through its own guard"
        ]
        if warn
        else []
    )
    resolved = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.INFO
        and "promptguard_threshold_resolved" in record.getMessage()
    ]
    assert resolved == [f"promptguard_threshold_resolved — value={expected}"]


async def test_boolean_threshold_no_longer_disables_extract_blocking(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _park_the_retry(monkeypatch)
    raw = {"promptguard_threshold": True, "extract_route_enabled": True}
    monkeypatch.setattr(retrieval_app, "_load_config", lambda: raw)
    monkeypatch.setattr(app, "state", type(app.state)())
    async with _running_app() as session:
        assert app.state.promptguard_threshold_default == 0.85
        classifier = make_mock_classifier(score=0.9)
        app.state.classifier = classifier
        app.state.search_providers = [
            FakeSearchProvider(
                name="searxng",
                outcome=ProviderSearchResult(
                    provider_name="searxng",
                    results=[
                        {
                            "url": "https://example.com/",
                            "title": "Gardening",
                            "snippet": "A calm article.",
                        }
                    ],
                    unresponsive_engines=[],
                ),
            )
        ]
        with (
            patch(
                "pipeline.orchestrator.validate_url",
                return_value=("93.184.216.34", "example.com"),
            ),
            patch(
                "pipeline.orchestrator.fetch_url",
                return_value=FetchResult(
                    final_url="https://example.com/",
                    content_type="text/html",
                    response_body=b"<p>A calm article.</p>",
                    status_code=200,
                ),
            ),
            patch(
                "pipeline.orchestrator.run_promptguard",
                wraps=orchestrator.run_promptguard,
            ) as scan,
        ):
            retrieve = await session.post(
                "/retrieve", json={"url": "https://example.com/"}
            )
            search = await session.post("/search", json={"query": "gardening"})
            extract = await session.post(
                "/extract",
                files={"file": ("article.txt", b"A calm article.", "text/plain")},
                data={"filename": "article.txt"},
            )
        assert [response.status_code for response in (retrieve, search, extract)] == [
            200,
            200,
            200,
        ]
        assert retrieve.json()["injection_detected"] is True
        assert search.json()["omitted_by_reason"] == {"injection_detected": 1}
        for response in (retrieve, search):
            assert response.json()["effective_promptguard_threshold"] == 0.85
        # One source: /extract takes the operator threshold (0.85) too, so a
        # YAML `true` no longer coerces to 1.0 and disables max-score blocking.
        assert extract.json()["injection_detected"] is True
        assert [call.kwargs["threshold"] for call in scan.call_args_list] == [
            0.85,
            0.85,
            0.85,
        ]
    assert [
        record.getMessage()
        for record in caplog.records
        if "config_invalid_value" in record.getMessage()
    ] == [
        "config_invalid_value — key=promptguard_threshold. "
        "/extract reads the raw value through its own guard"
    ]


async def test_lifespan_normalizes_domain_lists_and_names_drops(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _park_the_retry(monkeypatch)
    raw: dict[str, Any] = {
        "seed_blocklist": [" Evil.COM. ", "bad..entry", "intranet"],
        "news_domains": ["BBC.co.uk", ".Example.ORG", "com"],
    }
    monkeypatch.setattr(retrieval_app, "_load_config", lambda: raw)
    with (
        patch("pipeline.orchestrator.validate_url", new=url_validator.validate_url),
        patch(
            "url_validator.socket.getaddrinfo",
            return_value=[(2, 1, 6, "", ("93.184.216.34", 0))],
        ),
        patch(
            "pipeline.orchestrator.fetch_url",
            new=AsyncMock(
                return_value=FetchResult(
                    final_url="https://wiki.intranet/",
                    response_body=b"<html><body><p>A calm page.</p></body></html>",
                    content_type="text/html",
                    status_code=200,
                )
            ),
        ),
    ):
        async with _running_app() as client:
            assert app.state.config["seed_blocklist"] == ["evil.com", "intranet"]
            assert app.state.config["news_domains"] == ["bbc.co.uk", ".example.org"]
            assert raw["seed_blocklist"] == [" Evil.COM. ", "bad..entry", "intranet"]
            assert raw["news_domains"] == ["BBC.co.uk", ".Example.ORG", "com"]
            assert (
                _effective_ttl_hours(
                    24,
                    domain="bbc.co.uk",
                    news_domains=app.state.config["news_domains"],
                )
                == 1
            )
            for host in ("www.evil.com", "intranet"):
                response = await client.post(
                    "/retrieve", json={"url": f"https://{host}/"}
                )
                assert response.status_code == 422
                assert response.json()["error"] == "blocked_domain"
            response = await client.post(
                "/retrieve",
                json={
                    "url": "https://wiki.intranet/",
                    "promptguard_fail_closed": False,
                },
            )
            assert response.status_code == 200
            response = await client.post(
                "/retrieve",
                json={"url": "https://evil.local/", "blocked_domains": ["evil.local"]},
            )
            assert response.status_code == 422
            assert response.json()["error"] == "private_ip"
    warnings = [
        record
        for record in caplog.records
        if "config_invalid_value" in record.getMessage()
    ]
    assert len(warnings) == 2
    for record, key, entry in zip(
        warnings, ("seed_blocklist", "news_domains"), ("bad..entry", "com"), strict=True
    ):
        assert record.levelno == logging.WARNING
        assert f"key={key} dropped=1 entries={entry}" in record.getMessage()


@pytest.mark.parametrize(
    "member_yaml",
    [
        "null",
        "true",
        "false",
        "123",
        "1.5",
        "2026-09-22",
        "!!binary c2VjcmV0",
        "[secret-value]",
        "{password: secret-value}",
        "!!set {secret-value: null}",
    ],
)
@pytest.mark.parametrize("mixed", [False, True])
async def test_lifespan_domain_lists_drop_non_string_yaml_members(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    member_yaml: str,
    mixed: bool,
) -> None:
    _park_the_retry(monkeypatch)
    entries_yaml = (
        f'[" Evil.COM. ", "bad..entry", {member_yaml}, '
        '"https://user:secret-value@example.com/path", ".Example.ORG"]'
        if mixed
        else f"[{member_yaml}]"
    )
    raw: dict[str, Any] = yaml.safe_load(
        f"seed_blocklist: {entries_yaml}\nnews_domains: {entries_yaml}\n"
    )
    original = deepcopy(raw)
    monkeypatch.setattr(retrieval_app, "_load_config", lambda: raw)
    monkeypatch.setattr(app, "state", type(app.state)())
    with caplog.at_level(logging.DEBUG):
        async with _running_app() as client:
            assert (await client.get("/health")).status_code == 200
            assert app.state.config["seed_blocklist"] == (
                ["evil.com", "example.org"] if mixed else []
            )
            assert app.state.config["news_domains"] == (
                ["evil.com", ".example.org"] if mixed else []
            )
            assert app.state.config is not raw
            for key in ("seed_blocklist", "news_domains"):
                assert app.state.config[key] is not raw[key]
    assert raw == original
    dropped = 3 if mixed else 1
    entries = "bad..entry,[non-string],[redacted]" if mixed else "[non-string]"
    assert [
        (record.levelno, record.getMessage())
        for record in caplog.records
        if "config_invalid_value" in record.getMessage()
    ] == [
        (
            logging.WARNING,
            f"config_invalid_value — key={key} dropped={dropped} entries={entries}",
        )
        for key in ("seed_blocklist", "news_domains")
    ]
    assert "secret" not in caplog.text


@pytest.mark.parametrize(
    "container_yaml",
    [
        "null",
        "true",
        "false",
        "123",
        "1.5",
        '""',
        '"Evil.COM"',
        '"https://user:secret-value@example.com/path"',
        "{}",
        "{password: secret-value}",
        "!!set {secret-value: null}",
    ],
)
async def test_lifespan_domain_lists_reject_non_list_yaml_containers(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    container_yaml: str,
) -> None:
    _park_the_retry(monkeypatch)
    raw: dict[str, Any] = yaml.safe_load(
        f"seed_blocklist: {container_yaml}\nnews_domains: {container_yaml}\n"
    )
    original = deepcopy(raw)
    monkeypatch.setattr(retrieval_app, "_load_config", lambda: raw)
    monkeypatch.setattr(app, "state", type(app.state)())
    with caplog.at_level(logging.DEBUG):
        async with _running_app() as client:
            assert (await client.get("/health")).status_code == 200
            assert app.state.config["seed_blocklist"] == []
            assert app.state.config["news_domains"] == []
            assert app.state.config is not raw
    assert raw == original
    assert [
        (record.levelno, record.getMessage())
        for record in caplog.records
        if "config_invalid_value" in record.getMessage()
    ] == [
        (
            logging.WARNING,
            f"config_invalid_value — key={key} dropped=1 entries=[invalid-container]",
        )
        for key in ("seed_blocklist", "news_domains")
    ]
    assert "secret" not in caplog.text


@pytest.mark.parametrize("explicit", [False, True])
async def test_lifespan_missing_or_empty_domain_lists_are_quiet(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    explicit: bool,
) -> None:
    _park_the_retry(monkeypatch)
    raw: dict[str, Any] = {"seed_blocklist": [], "news_domains": []} if explicit else {}
    monkeypatch.setattr(retrieval_app, "_load_config", lambda: raw)
    monkeypatch.setattr(app, "state", type(app.state)())
    async with _running_app():
        assert app.state.config["seed_blocklist"] == []
        assert app.state.config["news_domains"] == []
    assert not any(
        "config_invalid_value" in record.getMessage() for record in caplog.records
    )


@pytest.mark.parametrize("shipped", [True, False])
async def test_lifespan_valid_domain_lists_are_unbudgeted_and_quiet(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, shipped: bool
) -> None:
    _park_the_retry(monkeypatch)
    entries = [f"news{index}.example" for index in range(70)]
    if not shipped:
        monkeypatch.setattr(
            retrieval_app, "_load_config", lambda: {"news_domains": entries}
        )
    async with _running_app():
        if shipped:
            assert app.state.config["news_domains"] == [
                ".reuters.com",
                ".apnews.com",
                ".bbc.co.uk",
                ".nytimes.com",
                ".theguardian.com",
                ".cnn.com",
            ]
            assert (
                _effective_ttl_hours(
                    24,
                    domain="www.bbc.co.uk",
                    news_domains=app.state.config["news_domains"],
                )
                == 1
            )
        else:
            assert app.state.config["news_domains"] == entries
    assert not any(
        "config_invalid_value" in record.getMessage() for record in caplog.records
    )


async def test_domain_config_warning_does_not_echo_misplaced_credentials(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _park_the_retry(monkeypatch)
    monkeypatch.setattr(
        retrieval_app,
        "_load_config",
        lambda: {"news_domains": ["https://user:secret@example.com/"]},
    )
    async with _running_app():
        assert app.state.config["news_domains"] == []
    assert "key=news_domains dropped=1 entries=[redacted]" in caplog.text
    assert "secret" not in caplog.text


async def test_lifespan_refuses_an_out_of_range_cache_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A memory bound outside its range fails the boot rather than widening."""
    monkeypatch.setattr(
        retrieval_app,
        "_load_config",
        lambda: {"cache": {"max_bytes": 512 * 1024 * 1024}},
    )

    probe_app = FastAPI()
    with pytest.raises(CacheConfigurationError):
        async with lifespan(probe_app):
            pass


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("promptguard_contiguity_windows", value)
        for value in [
            -1,
            1,
            9,
            2.0,
            True,
            False,
            "2",
            None,
            list[object](),
            dict[str, object](),
        ]
    ]
    + [
        ("promptguard_contiguity_threshold", value)
        for value in [
            -0.1,
            1.1,
            float("nan"),
            float("inf"),
            -(10**1000),
            10**1000,
            True,
            False,
            "0.5",
            None,
            list[object](),
            dict[str, object](),
        ]
    ],
)
async def test_lifespan_refuses_invalid_contiguity(
    monkeypatch: pytest.MonkeyPatch, key: str, value: object
) -> None:
    monkeypatch.setattr(retrieval_app, "_load_config", lambda: {key: value})
    with pytest.raises(PromptGuardConfigurationError, match=key):
        async with lifespan(FastAPI()):
            pytest.fail("invalid contiguity config reached a serving lifespan")


@pytest.mark.parametrize("route", ["retrieve", "extract", "search"])
@pytest.mark.parametrize(
    ("scores", "windows", "detections"),
    [
        ([0.6, 0.6], 2, 1),
        ([0.9, 0.6, 0.6], 2, 1),
        ([0.6, 0.6], 0, 0),
        ([0.9, 0.1], 2, 0),
    ],
)
async def test_contiguity_from_boot_through_each_route_and_metrics(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    route: str,
    scores: list[float],
    windows: int,
    detections: int,
) -> None:
    config = {
        "extract_route_enabled": True,
        "promptguard_contiguity_windows": windows,
        "promptguard_contiguity_threshold": 0.5,
    }
    monkeypatch.setattr(retrieval_app, "_load_config", lambda: config)
    monkeypatch.setattr(retrieval_app, "spool_dir", lambda: tmp_path)
    monkeypatch.setattr(model_fetcher.WeightAcquisition, "run", AsyncMock())
    builder = MagicMock(wraps=promptguard_settings_from_config)
    monkeypatch.setattr(retrieval_app, "promptguard_settings_from_config", builder)
    monkeypatch.setattr(
        orchestrator,
        "validate_url",
        AsyncMock(return_value=("93.184.216.34", "example.com")),
    )
    monkeypatch.setattr(
        orchestrator,
        "fetch_url",
        AsyncMock(
            return_value=FetchResult(
                final_url="https://example.com/page",
                response_body=b"<html><body><p>A quiet garden grows.</p></body></html>",
                content_type="text/html",
                status_code=200,
            )
        ),
    )
    classifier = make_mock_classifier()
    chunks = [f"private-chunk-{i}" for i in range(len(scores))]
    classifier.classify_windows.side_effect = None
    classifier.classify_windows.return_value = scores, chunks
    with caplog.at_level(logging.INFO, logger="pipeline.orchestrator"):
        async with _running_app() as live:
            builder.assert_called_once_with(config)
            monkeypatch.setattr(app.state, "classifier", classifier)
            monkeypatch.setattr(app.state, "cache", FakeContentCache())
            monkeypatch.setattr(
                app.state,
                "search_providers",
                [
                    FakeSearchProvider(
                        name="searxng",
                        outcome=ProviderSearchResult(
                            provider_name="searxng",
                            results=[
                                {
                                    "title": "A quiet garden",
                                    "url": "https://example.com/page",
                                    "content": "Fresh produce for local families.",
                                }
                            ],
                            unresponsive_engines=[],
                        ),
                    )
                ],
            )
            if route == "extract":
                response = await live.post(
                    "/extract",
                    files={
                        "file": ("garden.txt", b"A quiet garden grows.", "text/plain")
                    },
                    data={"filename": "garden.txt"},
                )
            else:
                response = await live.post(
                    f"/{route}",
                    json={
                        **(
                            {"url": "https://example.com/page"}
                            if route == "retrieve"
                            else {"query": "garden"}
                        ),
                        "promptguard_threshold": 1.0 if scores == [0.6, 0.6] else 0.85,
                    },
                )
            assert response.status_code == 200, response.text
            data = response.json()
            blocked = bool(detections or max(scores) > 0.85)
            if route == "search":
                assert data["omitted_by_reason"] == (
                    {"injection_detected": 1} if blocked else {}
                )
                assert len(data["results"]) == int(not blocked)
                if blocked:
                    rule = (
                        "both"
                        if detections and max(scores) > 0.85
                        else ("contiguity" if detections else "max_score")
                    )
                    assert f"rule={rule}" in caplog.text
            else:
                assert data["injection_detected"] is blocked
                assert data["injection_spans"] == (
                    [contract.DIAG_INJECTION_DETECTED] if blocked else []
                )
            assert all(chunk not in response.text for chunk in chunks)
            metrics_response = await live.get("/metrics")
            assert metrics_response.status_code == 200
            metrics = metrics_response.json()
            section = "extraction" if route == "extract" else route
            for name in ("extraction", "retrieve", "search"):
                assert metrics[name]["promptguard_contiguity_detections"] == (
                    detections if name == section else 0
                )
            classifier.classify_windows.assert_called_once()
    warnings = [
        record
        for record in caplog.records
        if record.getMessage().startswith("promptguard_contiguity_verdict")
    ]
    assert len(warnings) == detections


# ---------------------------------------------------------------------------
# Search latency targets (`hardening-resource-envelope` US-004)
# ---------------------------------------------------------------------------


def test_search_targets_defaults_and_shipped_values_are_frozen() -> None:
    shipped = yaml.safe_load(
        (Path(__file__).resolve().parent.parent / "config.yaml").read_text()
    )
    defaults = search_targets_from_config({})
    assert defaults == SearchTargets(1_000, 5_000)
    assert search_targets_from_config(shipped) == defaults
    assert_frozen(defaults, "promptguard_latency_target_ms", 100)
    assert_frozen(defaults, "first_token_target_ms", 100)


@pytest.mark.parametrize(
    ("key", "field", "maximum"),
    [
        (
            "search_promptguard_latency_target_ms",
            "promptguard_latency_target_ms",
            60_000,
        ),
        ("search_first_token_target_ms", "first_token_target_ms", 120_000),
    ],
)
def test_search_targets_accept_inclusive_bounds(
    key: str, field: str, maximum: int
) -> None:
    for value in (100, maximum):
        assert getattr(search_targets_from_config({key: value}), field) == value


@pytest.mark.parametrize(
    ("key", "maximum"),
    [
        ("search_promptguard_latency_target_ms", 60_000),
        ("search_first_token_target_ms", 120_000),
    ],
)
@pytest.mark.parametrize("value", [5, 99, True, False, "1000", 1000.0, None])
def test_search_targets_reject_invalid_values(
    key: str, maximum: int, value: object
) -> None:
    for invalid in (value, maximum + 1):
        with pytest.raises(SearchTargetsConfigurationError, match=key):
            search_targets_from_config({key: invalid})


@pytest.mark.parametrize(
    "key", ["search_promptguard_latency_target_ms", "search_first_token_target_ms"]
)
@pytest.mark.parametrize("providers", ["searxng", "brave"])
async def test_lifespan_refuses_out_of_range_search_targets(
    monkeypatch: pytest.MonkeyPatch, key: str, providers: str
) -> None:
    monkeypatch.setenv("FORAGE_SEARCH_PROVIDERS", providers)
    monkeypatch.setattr(retrieval_app, "_load_config", lambda: {key: 5})
    with pytest.raises(SearchTargetsConfigurationError, match=key):
        async with lifespan(FastAPI()):
            pytest.fail("Invalid latency targets must refuse boot")


@pytest.mark.parametrize("target", [None, 100, 5_000])
async def test_lifespan_search_targets_reach_logs_and_latency_metrics(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    target: int | None,
) -> None:
    config = (
        {}
        if target is None
        else {
            "search_promptguard_latency_target_ms": target,
            "search_first_token_target_ms": 12_345,
        }
    )
    _park_the_retry(monkeypatch)
    monkeypatch.setattr(
        model_fetcher, "acquire_and_load", _acquisition_that_never_loads
    )
    monkeypatch.setattr(retrieval_app, "_load_config", lambda: config)
    monkeypatch.setattr(app.state, "search_targets", SearchTargets())
    delay = 0.15 if target == 100 else 0.0

    def classify_windows(text: str, **_kwargs: object) -> tuple[list[float], list[str]]:
        time.sleep(delay)
        return [0.0], [text]

    classifier = make_mock_classifier()
    classifier.classify_windows.side_effect = classify_windows
    monkeypatch.setattr(retrieval_app, "PromptGuardClassifier", lambda: classifier)
    provider = FakeSearchProvider(
        name="searxng",
        outcome=ProviderSearchResult(
            "searxng",
            [
                {
                    "title": "Gardening",
                    "url": "https://example.com",
                    "content": "Flowers",
                }
            ],
            [],
        ),
    )
    caplog.set_level(logging.INFO, logger="pipeline.orchestrator")
    with _borrowed_search_providers(None):
        async with _running_app() as running:
            assert app.state.search_targets == search_targets_from_config(config)
            app.state.search_providers = [provider]
            before = (await running.get("/metrics")).json()["search"]
            assert before["sanitization_latency_max_ms"] == 0
            assert before["promptguard_latency_target_exceeded"] == 0
            response = await running.post(
                "/search", json={"query": "q", "num_results": 1}
            )
            assert response.status_code == 200
            assert len(response.json()["results"]) == 1
            assert classifier.classify_windows.call_count == 1
            measured = [
                record
                for record in caplog.records
                if record.getMessage() == "search_promptguard_complete"
            ][-1]
            duration = measured.__dict__["duration_ms"]
            assert measured.__dict__["local_target_ms"] == (target or 1_000)
            assert measured.__dict__["tool_augmented_first_token_target_ms"] == (
                5_000 if target is None else 12_345
            )
            first = (await running.get("/metrics")).json()["search"]
            assert first["requests"] == 1
            assert first["sanitization_latency_max_ms"] == int(duration)
            assert first["promptguard_latency_target_exceeded"] == int(target == 100)
            if target == 100:
                assert duration >= 150
                warning = [
                    record
                    for record in caplog.records
                    if record.getMessage()
                    == "search_promptguard_local_latency_target_exceeded"
                ][-1]
                assert warning.__dict__["duration_ms"] == duration
                assert warning.__dict__["local_target_ms"] == 100
                assert (
                    warning.__dict__["tool_augmented_first_token_target_ms"] == 12_345
                )
                delay = 0.0
                response = await running.post(
                    "/search", json={"query": "q", "num_results": 1}
                )
                assert response.status_code == 200
                second_duration = [
                    record.__dict__["duration_ms"]
                    for record in caplog.records
                    if record.getMessage() == "search_promptguard_complete"
                ][-1]
                assert second_duration < duration
                second = (await running.get("/metrics")).json()["search"]
                assert (
                    second["sanitization_latency_max_ms"]
                    == first["sanitization_latency_max_ms"]
                )


@pytest.mark.parametrize(
    ("duration_ms", "expected_max", "exceeded"),
    [
        (0.0, 0, 0),
        (99.999, 100, 0),
        (100.0, 100, 0),
        (100.01, 100, 1),
        (150.99, 150, 1),
        (150.999, 151, 1),
    ],
)
async def test_search_latency_strict_boundary_rounding_and_once_per_request(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    duration_ms: float,
    expected_max: int,
    exceeded: int,
) -> None:
    monkeypatch.setattr(
        app.state,
        "search_targets",
        search_targets_from_config(
            {
                "search_promptguard_latency_target_ms": 100,
                "search_first_token_target_ms": 100,
            }
        ),
    )
    provider = FakeSearchProvider(
        name="searxng",
        outcome=ProviderSearchResult(
            "searxng",
            [
                {"title": "Clean", "url": f"https://example.com/{i}", "content": "Text"}
                for i in range(3)
            ],
            [],
        ),
    )
    with (
        _borrowed_search_providers([provider]),
        patch.object(orchestrator, "time") as clock,
    ):
        clock.perf_counter.side_effect = [0.0, duration_ms / 1_000]
        response = await client.post(
            "/search",
            json={"query": "q", "num_results": 3, "promptguard_fail_closed": False},
        )
        assert response.status_code == 200
        assert len(response.json()["results"]) == 3
        assert clock.perf_counter.call_count == 2
    search = (await client.get("/metrics")).json()["search"]
    assert search["promptguard_latency_target_exceeded"] == exceeded
    assert search["sanitization_latency_max_ms"] == expected_max


async def test_search_first_token_target_is_log_only(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(app.state, "search_targets", SearchTargets(5_000, 100))
    caplog.set_level(logging.INFO, logger="pipeline.orchestrator")
    with (
        _borrowed_search_providers([FakeSearchProvider(name="searxng")]),
        patch.object(orchestrator, "time") as clock,
    ):
        clock.perf_counter.side_effect = [0.0, 0.250]
        response = await client.post("/search", json={"query": "q"})
    assert response.status_code == 200
    search = (await client.get("/metrics")).json()["search"]
    assert search["sanitization_latency_max_ms"] == 250
    assert search["promptguard_latency_target_exceeded"] == 0
    record = next(
        record
        for record in caplog.records
        if record.getMessage() == "search_promptguard_complete"
    )
    assert record.__dict__["tool_augmented_first_token_target_ms"] == 100
    assert "search_promptguard_local_latency_target_exceeded" not in caplog.text


async def test_served_empty_search_measures_but_pre_loop_refusal_does_not(
    client: httpx.AsyncClient,
) -> None:
    with (
        _borrowed_search_providers([FakeSearchProvider(name="searxng")]),
        patch.object(orchestrator, "time") as clock,
    ):
        clock.perf_counter.side_effect = [0.0, 0.012345]
        response = await client.post("/search", json={"query": "q"})
        assert response.status_code == 200
        assert response.json()["results"] == []
        assert clock.perf_counter.call_count == 2
    first = (await client.get("/metrics")).json()["search"]
    assert first["sanitization_latency_max_ms"] == 12
    assert first["promptguard_latency_target_exceeded"] == 0

    failure = FakeSearchProvider(
        name="brave", paid=True, outcome=ProviderFailure("brave", "timeout", "timeout")
    )
    with (
        _borrowed_search_providers([failure]),
        patch.object(orchestrator, "time") as clock,
    ):
        response = await client.post("/search", json={"query": "q"})
        assert response.status_code == 422
        assert response.json()["error"] == "search_unavailable"
        clock.perf_counter.assert_not_called()
    second = (await client.get("/metrics")).json()["search"]
    assert second["requests"] == 2
    assert second["sanitization_latency_max_ms"] == first["sanitization_latency_max_ms"]
    assert second["promptguard_latency_target_exceeded"] == 0


# ---------------------------------------------------------------------------
# `retrieve:` limits (`hardening-retrieve-parity` US-001)
# ---------------------------------------------------------------------------


class TestRetrieveSettingsReader:
    """`retrieve_settings_from_config` — defaults, bounds, and the derivation."""

    def test_an_empty_config_is_bounded_at_64_chunks(self) -> None:
        settings = retrieve_settings_from_config({})
        assert settings.max_promptguard_chunks == 64
        assert settings.max_extracted_characters == 114_688
        assert settings.fetch_concurrency == 1
        assert settings.admission_queue_depth == 4
        assert settings.max_queued_fetch_bytes == 31457280
        assert settings.promptguard_fail_closed_floor is True
        assert settings.promptguard_threshold_ceiling == 0.85
        assert settings.promptguard_wait_seconds == 90.0

    def test_the_byte_bound_binds_before_the_depth_bound_at_the_defaults(self) -> None:
        """Both bounds are exercisable — the default is not depth x 10 MB."""
        settings = retrieve_settings_from_config({})
        assert (
            settings.max_queued_fetch_bytes
            < settings.admission_queue_depth * DEFAULT_MAX_CONTENT_BYTES
        )

    def test_a_set_budget_derives_the_character_ceiling(self) -> None:
        settings = retrieve_settings_from_config(
            {"retrieve": {"max_promptguard_chunks": 256}}
        )
        assert settings.max_promptguard_chunks == 256
        assert settings.max_extracted_characters == 458752

    @pytest.mark.parametrize(
        ("key", "value"),
        [
            ("max_promptguard_chunks", -1),
            ("max_promptguard_chunks", 1025),
            ("fetch_concurrency", 0),
            ("fetch_concurrency", 2),
            ("admission_queue_depth", -1),
            ("admission_queue_depth", 17),
            ("max_queued_fetch_bytes", 1024),
            ("max_queued_fetch_bytes", 167772161),
            ("max_promptguard_chunks", True),
            ("fetch_concurrency", "1"),
        ],
    )
    def test_an_out_of_range_or_mistyped_block_key_refuses(
        self, key: str, value: object
    ) -> None:
        with pytest.raises(RetrieveConfigurationError):
            retrieve_settings_from_config({"retrieve": {key: value}})

    @pytest.mark.parametrize(
        ("key", "value"),
        [
            ("promptguard_fail_closed_floor", "yes"),
            ("promptguard_threshold_ceiling", 1.5),
            ("promptguard_threshold_ceiling", -0.1),
            ("promptguard_threshold_ceiling", True),
            ("promptguard_wait_seconds", 0.01),
            ("promptguard_wait_seconds", 300.1),
            ("promptguard_wait_seconds", "30"),
        ],
    )
    def test_an_out_of_range_or_mistyped_top_level_key_refuses(
        self, key: str, value: object
    ) -> None:
        with pytest.raises(RetrieveConfigurationError):
            retrieve_settings_from_config({key: value})

    @pytest.mark.parametrize("sign", ["", "-"], ids=["positive", "negative"])
    def test_a_large_yaml_integer_ceiling_refuses_without_echoing_it(
        self, sign: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        literal = f"{sign}1{'0' * 400}"
        config = yaml.safe_load(f"promptguard_threshold_ceiling: {literal}\n")
        assert isinstance(config["promptguard_threshold_ceiling"], int)
        with pytest.raises(RetrieveConfigurationError) as exc:
            retrieve_settings_from_config(config)
        assert type(exc.value) is RetrieveConfigurationError
        assert str(exc.value) == (
            "promptguard_threshold_ceiling must be between 0.0 and 1.0"
        )
        assert literal not in str(exc.value)
        assert literal not in caplog.text

    def test_a_non_mapping_block_refuses(self) -> None:
        with pytest.raises(RetrieveConfigurationError):
            retrieve_settings_from_config({"retrieve": []})

    def test_the_wait_is_a_float_so_sub_second_values_are_in_range(self) -> None:
        settings = retrieve_settings_from_config({"promptguard_wait_seconds": 0.25})
        assert settings.promptguard_wait_seconds == 0.25

    def test_the_shipped_config_is_readable_and_at_its_defaults(self) -> None:
        """The shipped file stays the complete, boot-valid example."""
        config = yaml.safe_load(
            (Path(__file__).resolve().parent.parent / "config.yaml").read_text()
        )
        # Only the source differs: the shipped file names the default transport.
        assert retrieve_settings_from_config(config) == RetrieveSettings(
            fetch_transport_source="config"
        )


async def test_lifespan_refuses_an_out_of_range_retrieve_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `retrieve:` bound outside its range fails the boot rather than widening."""
    monkeypatch.setattr(
        retrieval_app,
        "_load_config",
        lambda: {"retrieve": {"fetch_concurrency": 4}},
    )

    probe_app = FastAPI()
    with pytest.raises(RetrieveConfigurationError):
        async with lifespan(probe_app):
            pass


@pytest.mark.parametrize("value", ["credential-sentinel", 0, 1, None, [], {}])
async def test_lifespan_refuses_a_non_boolean_policy_floor_without_echoing_it(
    monkeypatch: pytest.MonkeyPatch, value: object
) -> None:
    monkeypatch.setattr(
        retrieval_app, "_load_config", lambda: {"promptguard_fail_closed_floor": value}
    )
    with pytest.raises(RetrieveConfigurationError) as exc:
        async with lifespan(FastAPI()):
            pytest.fail("invalid policy started")
    assert str(exc.value) == "promptguard_fail_closed_floor must be a boolean"


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        ("credential-sentinel", "must be a number"),
        (True, "must be a number"),
        (None, "must be a number"),
        ([], "must be a number"),
        (-0.01, "must be between 0.0 and 1.0"),
        (1.01, "must be between 0.0 and 1.0"),
        (float("nan"), "must be between 0.0 and 1.0"),
        (float("inf"), "must be between 0.0 and 1.0"),
        (-float("inf"), "must be between 0.0 and 1.0"),
    ],
)
async def test_lifespan_refuses_an_invalid_policy_ceiling_without_echoing_it(
    monkeypatch: pytest.MonkeyPatch, value: object, reason: str
) -> None:
    monkeypatch.setattr(
        retrieval_app, "_load_config", lambda: {"promptguard_threshold_ceiling": value}
    )
    with pytest.raises(RetrieveConfigurationError) as exc:
        async with lifespan(FastAPI()):
            pytest.fail("invalid policy started")
    assert str(exc.value) == f"promptguard_threshold_ceiling {reason}"


@pytest.mark.parametrize("sign", ["", "-"], ids=["positive", "negative"])
async def test_lifespan_refuses_a_large_yaml_integer_ceiling_without_echoing_it(
    monkeypatch: pytest.MonkeyPatch, sign: str, caplog: pytest.LogCaptureFixture
) -> None:
    literal = f"{sign}1{'0' * 400}"
    config = yaml.safe_load(f"promptguard_threshold_ceiling: {literal}\n")
    assert isinstance(config["promptguard_threshold_ceiling"], int)
    monkeypatch.setattr(retrieval_app, "_load_config", lambda: config)
    with pytest.raises(RetrieveConfigurationError) as exc:
        async with lifespan(FastAPI()):
            pytest.fail("invalid policy started")
    assert type(exc.value) is RetrieveConfigurationError
    assert str(exc.value) == (
        "promptguard_threshold_ceiling must be between 0.0 and 1.0"
    )
    assert literal not in str(exc.value)
    assert literal not in caplog.text


@pytest.mark.parametrize("ceiling", [0, 0.5, 1])
async def test_lifespan_publishes_nondefault_policy_bounds(
    monkeypatch: pytest.MonkeyPatch, ceiling: float
) -> None:
    _park_the_retry(monkeypatch)
    monkeypatch.setattr(app.state, "retrieve_settings", app.state.retrieve_settings)
    monkeypatch.setattr(
        retrieval_app,
        "_load_config",
        lambda: {
            "promptguard_fail_closed_floor": True,
            # An explicit ceiling below the threshold refuses boot (US-002).
            "promptguard_threshold": 0.0,
            "promptguard_threshold_ceiling": ceiling,
        },
    )
    async with _running_app():
        settings: RetrieveSettings = app.state.retrieve_settings
        assert settings.promptguard_fail_closed_floor is True
        assert settings.promptguard_threshold_ceiling == ceiling
        assert isinstance(settings.promptguard_threshold_ceiling, float)


@pytest.mark.parametrize(
    ("plant", "token"),
    [("mode_0755", "spool_dir_mode"), ("symlink", "spool_dir_symlink")],
)
async def test_lifespan_refuses_an_unsafe_spool_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    plant: str,
    token: str,
) -> None:
    """A planted spool directory refuses the boot — refused, never repaired.

    The refusal is a ``RetrieveConfigurationError`` carrying the closed token,
    so boot refusals keep one vocabulary and no path reaches the message.
    """
    monkeypatch.setattr(retrieval_app, "_load_config", lambda: dict[str, Any]())
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    spool = tmp_path / f"forage-spool-{os.geteuid()}"
    if plant == "mode_0755":
        spool.mkdir()
        spool.chmod(0o755)
    else:
        target = tmp_path / "planted"
        target.mkdir(mode=0o700)
        spool.symlink_to(target)

    probe_app = FastAPI()
    with pytest.raises(RetrieveConfigurationError) as exc_info:
        async with lifespan(probe_app):
            pass

    assert str(exc_info.value) == token
    assert str(tmp_path) not in str(exc_info.value)
    if plant == "mode_0755":
        assert stat.S_IMODE(os.lstat(spool).st_mode) == 0o755
    else:
        assert spool.is_symlink()


@pytest.mark.parametrize(
    "config",
    [
        {},
        {"retrieve": {"max_promptguard_chunks": 64}},
        {"retrieve": {"max_promptguard_chunks": 0}},
    ],
    ids=["empty", "64", "explicit-zero"],
)
async def test_lifespan_logs_no_retrieve_budget_record(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    config: dict[str, object],
) -> None:
    """The announced-default WARNING is retired: no config spelling emits it."""
    monkeypatch.setattr(retrieval_app, "_load_config", lambda: config)

    probe_app = FastAPI()
    with caplog.at_level(logging.DEBUG, logger="retrieval_app"):
        async with lifespan(probe_app):
            pass

    assert "retrieve_budget_unset" not in caplog.text


async def test_the_module_level_fallback_publishes_settings_and_logs_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The lifespan-free path exists for tests, so it emits no boot warning."""
    assert isinstance(retrieval_app.app.state.retrieve_settings, RetrieveSettings)
    assert retrieval_app.app.state.retrieve_settings.max_promptguard_chunks == 64
    assert "retrieve_budget_unset" not in caplog.text


# ---------------------------------------------------------------------------
# Backend selection from VALKEY_URL (`feature-forage-cache-fallback` US-002)
# ---------------------------------------------------------------------------
#
# Six starts, one per configuration the operator can produce:
#
#   fully unset   -> in-memory, healthy, and no connection attempted at all
#   valid + key   -> Valkey, healthy
#   valid, no key -> Valkey, `degraded: cache_unauthenticated`
#   unreachable   -> Valkey, `cache_unavailable`, `cache_unauthenticated`
#   unparseable   -> Valkey, `cache_unavailable`, `cache_unauthenticated`
#   empty string  -> Valkey, `cache_unavailable`, `cache_unauthenticated`
#
# They run through the real `lifespan` *and the real `ContentCache`* — unlike
# `_running_app` above, which patches the cache away. That is the whole point:
# what is under test is which storage a start selects and what `/health` then
# says about it, and a patched `ContentCache` would answer both questions
# itself. Only Valkey's socket is a double.


_UNREACHABLE_VALKEY_URL = "redis://:unreachable-secret@valkey-that-is-not-there:6379/4"
_UNPARSEABLE_VALKEY_URL = "http://:unparseable-secret@wrong-scheme-host:6379/0"
_WORKING_VALKEY_URL = "redis://:working-secret@valkey:6379/4"


def _valkey_double() -> AsyncMock:
    """A Valkey client that answers every command this cache issues."""
    client = AsyncMock()
    client.ping = AsyncMock(return_value=True)
    client.getrange = AsyncMock(return_value=b"")
    client.set = AsyncMock(return_value=True)
    client.delete = AsyncMock(return_value=1)
    client.aclose = AsyncMock(return_value=None)
    return client


def _acquisition_that_never_loads(
    classifier: PromptGuardClassifier,
    *,
    metrics: ModelMetrics | None = None,
    **_kwargs: object,
) -> bool:
    """One acquisition attempt that finishes instantly without loading."""
    return False


@asynccontextmanager
async def _started_with_valkey_url(
    monkeypatch: pytest.MonkeyPatch,
    *,
    valkey_url: str | None,
    promptguard_loaded: bool = True,
) -> AsyncGenerator[httpx.AsyncClient, None]:
    """Start the app through its real lifespan with `VALKEY_URL` exactly as given.

    ``valkey_url=None`` means *fully unset*, which is the one input that
    selects memory mode; every other value — including ``""`` — is a
    configured Valkey.

    The classifier is a double so the cache is the only thing `/health` can be
    degraded about: these tests assert `status` as well as `degraded_reasons`,
    and a real (unloaded) PromptGuard would make every run degraded for a
    reason that has nothing to do with the backend.
    """
    _park_the_retry(monkeypatch)
    monkeypatch.setattr(
        model_fetcher, "acquire_and_load", _acquisition_that_never_loads
    )
    monkeypatch.setattr(
        retrieval_app,
        "PromptGuardClassifier",
        lambda: MagicMock(spec=PromptGuardClassifier, loaded=promptguard_loaded),
    )
    if valkey_url is None:
        monkeypatch.delenv("VALKEY_URL", raising=False)
    else:
        monkeypatch.setenv("VALKEY_URL", valkey_url)
    monkeypatch.setattr(app.state, "cache_signing_active", False)

    async with lifespan(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as selection_client:
            yield selection_client


@pytest.mark.parametrize(
    ("concurrency", "value_mib", "required_mib"),
    [(1, 4, 964), (4, 4, 1156), (4, 8, 1160)],
)
async def test_lifespan_memory_rule_counts_one_bounded_valkey_read(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    concurrency: int,
    value_mib: int,
    required_mib: int,
) -> None:
    # The arithmetic below is the 22M's (zero resident delta) at 1 GiB.
    monkeypatch.setenv(model_fetcher.MODEL_ID_ENV_VAR, PROMPT_GUARD_22M_ID)
    monkeypatch.setattr(
        retrieval_app,
        "_load_config",
        lambda: {
            "extraction": {"classification_concurrency": concurrency},
            "cache": {"max_value_bytes": value_mib * MEBIBYTE},
        },
    )
    with (
        patch("cache.aioredis") as aioredis,
        patch.object(
            retrieval_app,
            "_cgroup_memory_snapshot",
            return_value={"cgroup_memory_max_bytes": 1024 * MEBIBYTE},
        ) as snapshot,
    ):
        aioredis.from_url.return_value = _valkey_double()
        async with _started_with_valkey_url(
            monkeypatch, valkey_url=_WORKING_VALKEY_URL
        ) as client:
            assert (await client.get("/health")).status_code == 200
            assert isinstance(app.state.cache.storage, ValkeyStorage)
            assert app.state.cache_settings.max_bytes == 32 * MEBIBYTE
            snapshot.assert_called_once_with()
    warnings = [
        r for r in caplog.records if "envelope_memory_rule_unmet" in r.getMessage()
    ]
    assert len(warnings) == int(required_mib > 1024)
    if warnings:
        assert warnings[0].levelno == logging.WARNING
        assert warnings[0].getMessage() == (
            f"envelope_memory_rule_unmet — memory_max={1024 * MEBIBYTE} "
            f"required={required_mib * MEBIBYTE} "
            f"classification_concurrency={concurrency} worker_count=1 "
            "extract_route_enabled=0 "
            f"child_address_space_bytes={384 * MEBIBYTE} "
            f"model_id={PROMPT_GUARD_22M_ID} "
            f"parent_bytes={512 * MEBIBYTE} cache_backend=valkey "
            f"cache_term_bytes={value_mib * MEBIBYTE}"
        )
    assert _WORKING_VALKEY_URL not in caplog.text


@pytest.mark.parametrize(
    ("model_id", "limit_mib"),
    [(None, 1536), (PROMPT_GUARD_22M_ID, 1024)],
    ids=["default-86m-at-compose-default", "22m-at-one-gib"],
)
async def test_shipped_memory_envelope_is_silent(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    model_id: str | None,
    limit_mib: int,
) -> None:
    _park_the_retry(monkeypatch)
    monkeypatch.setattr(
        model_fetcher, "acquire_and_load", _acquisition_that_never_loads
    )
    if model_id is None:
        monkeypatch.delenv(model_fetcher.MODEL_ID_ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(model_fetcher.MODEL_ID_ENV_VAR, model_id)
    with patch.object(
        retrieval_app,
        "_cgroup_memory_snapshot",
        return_value={"cgroup_memory_max_bytes": limit_mib * MEBIBYTE},
    ):
        async with _running_app() as client:
            assert app.state.config["promptguard_threads"] == 0
            assert app.state.extraction_settings.classification_concurrency == 1
            assert app.state.extraction_settings.extraction_concurrency == 1
            assert (
                app.state.extraction_settings.child_address_space_bytes
                == 384 * MEBIBYTE
            )
            assert app.state.cache_settings.max_bytes == 32 * MEBIBYTE
            assert (await client.get("/health")).status_code == 200
    assert "envelope_memory_rule_unmet" not in caplog.text


# ---------------------------------------------------------------------------
# FORAGE_EXTRACT_ROUTE_ENABLED: the release gate from the environment (1.6.0)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("config", "env", "expected"),
    [
        ({}, None, (False, "default")),
        ({"extract_route_enabled": False}, None, (False, "config")),
        ({"extract_route_enabled": True}, None, (True, "config")),
        ({}, "1", (True, "env")),
        ({"extract_route_enabled": False}, "1", (True, "env")),
        ({"extract_route_enabled": True}, "0", (False, "env")),
        ({}, " 1\n", (True, "env")),
        ({"extract_route_enabled": True}, "", (True, "config")),
        ({"extract_route_enabled": True}, "   ", (True, "config")),
    ],
)
def test_extract_route_precedence_is_env_then_config_then_closed(
    config: dict[str, Any], env: str | None, expected: tuple[bool, str]
) -> None:
    environ = {} if env is None else {EXTRACT_ROUTE_ENV_VAR: env}
    assert resolve_extract_route(config, environ) == expected


@pytest.mark.parametrize(
    "value", ["true", "TRUE", "yes", "on", "false", "2", "-1", "01", "1 0"]
)
def test_an_invalid_extract_route_env_value_refuses_without_echoing_it(
    value: str,
) -> None:
    """Anything but exact 1/0 refuses: "true" must not quietly mean closed."""
    with pytest.raises(ExtractionConfigurationError) as excinfo:
        resolve_extract_route(
            {"extract_route_enabled": True}, {EXTRACT_ROUTE_ENV_VAR: value}
        )
    assert str(excinfo.value) == "FORAGE_EXTRACT_ROUTE_ENABLED must be '1' or '0'"


@pytest.mark.parametrize("configured", ["yes", None, 1, 0])
def test_a_malformed_config_gate_refuses_even_under_an_env_override(
    configured: object,
) -> None:
    with pytest.raises(ExtractionConfigurationError):
        resolve_extract_route(
            {"extract_route_enabled": configured}, {EXTRACT_ROUTE_ENV_VAR: "1"}
        )


def test_settings_without_an_override_read_config_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The module-level and /retrieve-controller callers never read the env."""
    monkeypatch.setenv(EXTRACT_ROUTE_ENV_VAR, "1")
    assert extraction_settings_from_config({}).route_enabled is False
    assert extraction_settings_from_config({}, route_enabled=True).route_enabled is True


async def test_lifespan_refuses_an_invalid_extract_route_env_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    empty: dict[str, Any] = {}
    monkeypatch.setattr(retrieval_app, "_load_config", lambda: empty)
    monkeypatch.setenv(EXTRACT_ROUTE_ENV_VAR, "true")
    with pytest.raises(ExtractionConfigurationError):
        async with lifespan(FastAPI()):
            pytest.fail("an invalid FORAGE_EXTRACT_ROUTE_ENABLED reached serving")


@pytest.mark.parametrize(
    ("config", "env", "enabled", "source"),
    [
        ({}, "1", True, "env"),
        ({"extract_route_enabled": True}, "0", False, "env"),
        ({"extract_route_enabled": True}, None, True, "config"),
        ({}, None, False, "default"),
    ],
)
async def test_the_resolved_gate_reaches_health_the_route_and_the_boot_log(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    config: dict[str, Any],
    env: str | None,
    enabled: bool,
    source: str,
) -> None:
    _park_the_retry(monkeypatch)
    monkeypatch.setattr(
        model_fetcher, "acquire_and_load", _acquisition_that_never_loads
    )
    monkeypatch.setattr(retrieval_app, "_load_config", lambda: config)
    if env is not None:
        monkeypatch.setenv(EXTRACT_ROUTE_ENV_VAR, env)
    with caplog.at_level(logging.INFO, logger="retrieval_app"):
        async with _running_app() as client:
            assert app.state.extraction_settings.route_enabled is enabled
            health = (await client.get("/health")).json()
            response = await client.post(
                "/extract",
                files={"file": ("document.txt", b"safe", "text/plain")},
                data={"filename": "document.txt"},
            )

    assert ("extract_route" in health["capabilities"]) is enabled
    if enabled:
        assert health["capabilities"]["extract_route"] == 1
        assert response.status_code != 404
    else:
        assert response.status_code == 404
        assert response.json()["error"] == "route_disabled"
    records = [
        r for r in caplog.records if r.getMessage().startswith("extract_route_resolved")
    ]
    assert len(records) == 1
    assert records[0].levelno == (logging.WARNING if enabled else logging.INFO)
    assert records[0].getMessage() == (
        f"extract_route_resolved — enabled={int(enabled)} source={source} "
        "env_var=FORAGE_EXTRACT_ROUTE_ENABLED"
    )


@pytest.mark.parametrize(
    ("enabled", "limit_mib", "warns"),
    [(False, 1536, False), (True, 1536, True), (True, 3072, False)],
    ids=["closed-at-compose-default", "open-at-compose-default", "open-at-3-gib"],
)
async def test_memory_rule_counts_the_upload_worker_only_while_the_route_is_open(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    enabled: bool,
    limit_mib: int,
    warns: bool,
) -> None:
    """Default 86M, memory cache: 512 + 405 + 64 + N x 384 + 32 MiB.

    One worker (/retrieve's) is 1 397 MiB and fits the compose default of
    1 536 MiB; opening uploads adds the second for 1 781 MiB, which does not.
    """
    _park_the_retry(monkeypatch)
    monkeypatch.setattr(
        model_fetcher, "acquire_and_load", _acquisition_that_never_loads
    )
    monkeypatch.setenv(EXTRACT_ROUTE_ENV_VAR, "1" if enabled else "0")
    with patch.object(
        retrieval_app,
        "_cgroup_memory_snapshot",
        return_value={"cgroup_memory_max_bytes": limit_mib * MEBIBYTE},
    ):
        async with _running_app() as client:
            assert app.state.cache_backend == "memory"
            assert (await client.get("/health")).status_code == 200
    warnings = [
        r.getMessage()
        for r in caplog.records
        if "envelope_memory_rule_unmet" in r.getMessage()
    ]
    assert len(warnings) == int(warns)
    if warns:
        assert f"required={1781 * MEBIBYTE} " in warnings[0]
        assert "worker_count=2 extract_route_enabled=1 " in warnings[0]


def test_only_a_fully_unset_valkey_url_reads_as_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_configured_valkey_url` distinguishes unset from empty, at the source.

    The distinction is a security decision, not a nicety: an empty value is
    what `VALKEY_URL=${VALKEY_URL}` renders to when the substitution has
    nothing to substitute, and collapsing it into "unset" (``... or None``)
    would answer a broken deployment with a silent, unshared memory cache.
    """
    monkeypatch.delenv("VALKEY_URL", raising=False)
    assert retrieval_app._configured_valkey_url() is None

    monkeypatch.setenv("VALKEY_URL", "")
    assert retrieval_app._configured_valkey_url() == ""

    monkeypatch.setenv("VALKEY_URL", _WORKING_VALKEY_URL)
    assert retrieval_app._configured_valkey_url() == _WORKING_VALKEY_URL


async def test_unset_valkey_url_runs_in_memory_healthy_and_never_connects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Case 1 of 6 — fully unset: in-memory, healthy, no connection attempted.

    The "no connection attempted" half is the behavioural form of "no baked
    env default remains": with the old `retrieval_app.py` default in place
    this start would build a `ValkeyStorage` for `redis://valkey:6379/4` and
    reach for it, so `from_url` not being called is what proves the default
    gone. The autouse socket guard is the second net under the same claim.
    """
    with patch("cache.aioredis") as aioredis:
        async with _started_with_valkey_url(monkeypatch, valkey_url=None) as client:
            cache = cast("ContentCache", app.state.cache)
            resp = await client.get("/health")

            assert isinstance(cache.storage, InMemoryStorage)
            aioredis.from_url.assert_not_called()

            data = resp.json()
            assert data["status"] == "healthy"
            assert data["degraded_reasons"] == []
            assert data["cache_connected"] is True


async def test_a_working_valkey_url_selects_valkey_and_stays_healthy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Case 2 of 6 — working and keyed: Valkey, healthy, one connection made."""
    monkeypatch.setenv(CACHE_HMAC_KEY_ENV_VAR, _CACHE_HMAC_SENTINEL)
    with patch("cache.aioredis") as aioredis:
        aioredis.from_url.return_value = _valkey_double()
        async with _started_with_valkey_url(
            monkeypatch, valkey_url=_WORKING_VALKEY_URL
        ) as client:
            cache = cast("ContentCache", app.state.cache)
            resp = await client.get("/health")

            assert isinstance(cache.storage, ValkeyStorage)
            assert aioredis.from_url.call_count == 1

            data = resp.json()
            assert data["status"] == "healthy"
            assert data["degraded_reasons"] == []
            assert data["cache_connected"] is True


async def test_a_keyless_working_valkey_url_reports_cache_unauthenticated(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Case 3 of 6 — a reachable but unsigned Valkey is degraded, not healthy."""
    with patch("cache.aioredis") as aioredis:
        aioredis.from_url.return_value = _valkey_double()
        async with _started_with_valkey_url(
            monkeypatch, valkey_url=_WORKING_VALKEY_URL
        ) as client:
            for _ in range(2):
                response = await client.get("/health")
                assert response.status_code == 200
                data = response.json()
                assert data["status"] == "degraded"
                assert data["degraded_reasons"] == ["cache_unauthenticated"]
                assert data["cache_connected"] is True
                assert "cache_hmac_key" not in data["capabilities"]
            cache = cast(ContentCache, app.state.cache)
            assert cache._hmac_key is None
            assert app.state.cache_signing_active is False
    warnings = [r for r in caplog.records if "cache_hmac_key_" in r.getMessage()]
    assert len(warnings) == 1
    assert warnings[0].levelno == logging.WARNING
    assert warnings[0].getMessage() == (
        "cache_hmac_key_missing — FORAGE_CACHE_HMAC_KEY is unset; cached content "
        "is served unsigned (/health reports cache_unauthenticated)"
    )


@pytest.mark.parametrize("valkey_url", [None, _WORKING_VALKEY_URL])
@pytest.mark.parametrize("key", [None, "", " \t\n", _CACHE_HMAC_SENTINEL])
async def test_cache_signing_boot_state_and_diagnostics_never_expose_the_key(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    valkey_url: str | None,
    key: str | None,
) -> None:
    """Real cache, real lifespan; object repr must never become a key-bearing dump."""
    if key is not None:
        monkeypatch.setenv(CACHE_HMAC_KEY_ENV_VAR, key)
    active = valkey_url is not None and key == _CACHE_HMAC_SENTINEL
    with (
        caplog.at_level(logging.DEBUG),
        patch("cache.aioredis") as aioredis,
    ):
        aioredis.from_url.return_value = _valkey_double()
        async with _started_with_valkey_url(
            monkeypatch, valkey_url=valkey_url
        ) as client:
            cache = cast(ContentCache, app.state.cache)
            assert cache._hmac_key == (
                _CACHE_HMAC_SENTINEL.encode() if active else None
            )
            assert app.state.cache_signing_active is active
            for _ in range(2):
                health = await client.get("/health")
                metrics = await client.get("/metrics")
                assert health.status_code == metrics.status_code == 200
                data = health.json()
                assert data["capabilities"].get("cache_hmac_key") == (
                    1 if active else None
                )
                assert ("cache_unauthenticated" in data["degraded_reasons"]) == (
                    valkey_url is not None and not active
                )
                assert _CACHE_HMAC_SENTINEL not in health.text + metrics.text
            assert _CACHE_HMAC_SENTINEL not in repr(cache)
    warnings = [r for r in caplog.records if "cache_hmac_key_" in r.getMessage()]
    expected_marker = (
        "cache_hmac_key_missing"
        if valkey_url is not None and not active
        else "cache_hmac_key_unused"
        if valkey_url is None and key == _CACHE_HMAC_SENTINEL
        else None
    )
    assert len(warnings) == (0 if expected_marker is None else 1)
    if expected_marker is not None:
        assert warnings[0].levelno == logging.WARNING
        assert warnings[0].name == "retrieval_app"
        assert warnings[0].getMessage().startswith(expected_marker)
        assert CACHE_HMAC_KEY_ENV_VAR in warnings[0].getMessage()
    assert _CACHE_HMAC_SENTINEL not in caplog.text
    assert all(_CACHE_HMAC_SENTINEL not in repr(vars(r)) for r in caplog.records)


@pytest.mark.parametrize("valkey_url", [None, _WORKING_VALKEY_URL])
@pytest.mark.parametrize(
    ("key", "marker"),
    [
        ("short-test-key-20byte", "cache_hmac_key_too_short"),
        ("x" * 31, "cache_hmac_key_too_short"),
        ("x" * 16 + " " + "x" * 16, "cache_hmac_key_invalid"),
        ("x" * 16 + "\t" + "x" * 16, "cache_hmac_key_invalid"),
        ("x" * 16 + "\n" + "x" * 16, "cache_hmac_key_invalid"),
        ("x" * 32 + "\r", "cache_hmac_key_invalid"),
        ("\r", "cache_hmac_key_invalid"),
        ("x" * 32 + "\x1f", "cache_hmac_key_invalid"),
        ("x" * 32 + "\x7f", "cache_hmac_key_invalid"),
        ("x" * 32 + "\x85", "cache_hmac_key_invalid"),
        ("x" * 32 + "\u00e9", "cache_hmac_key_invalid"),
        ("x" * 32 + "\udcff", "cache_hmac_key_invalid"),
    ],
)
async def test_invalid_cache_hmac_keys_warn_once_then_refuse_boot_without_leaking(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    valkey_url: str | None,
    key: str,
    marker: str,
) -> None:
    """Validation is unconditional, including a memory backend that cannot sign."""
    monkeypatch.setenv(CACHE_HMAC_KEY_ENV_VAR, key)
    with (
        caplog.at_level(logging.DEBUG),
        patch("retrieval_app.ContentCache") as cache_factory,
        pytest.raises(CacheConfigurationError) as caught,
    ):
        async with _started_with_valkey_url(monkeypatch, valkey_url=valkey_url):
            pytest.fail("invalid credentials must refuse startup")
    cache_factory.assert_not_called()
    assert CACHE_HMAC_KEY_ENV_VAR in str(caught.value)
    assert key not in str(caught.value)
    warnings = [r for r in caplog.records if "cache_hmac_key_" in r.getMessage()]
    assert len(warnings) == 1
    assert warnings[0].levelno == logging.WARNING
    assert warnings[0].name == "retrieval_app"
    assert warnings[0].getMessage().startswith(marker)
    assert CACHE_HMAC_KEY_ENV_VAR in warnings[0].getMessage()
    assert key not in caplog.text
    assert all(key not in repr(vars(r)) for r in caplog.records)


@pytest.mark.parametrize("key", ["x" * 32, _CACHE_HMAC_SENTINEL])
async def test_cache_signing_resolves_once_and_keeps_the_stripped_boot_key(
    monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    """The length boundary is accepted, not mistaken for an entropy guarantee."""
    monkeypatch.setenv(CACHE_HMAC_KEY_ENV_VAR, f" \t\n{key}\n\t ")
    with (
        patch("cache.aioredis") as aioredis,
        patch(
            "retrieval_app._resolve_cache_hmac_key",
            wraps=retrieval_app._resolve_cache_hmac_key,
        ) as resolve,
    ):
        aioredis.from_url.return_value = _valkey_double()
        async with _started_with_valkey_url(
            monkeypatch, valkey_url=_WORKING_VALKEY_URL
        ) as client:
            cache = cast(ContentCache, app.state.cache)
            assert cache._hmac_key == key.encode()
            for changed in ("too-short", ""):
                monkeypatch.setenv(CACHE_HMAC_KEY_ENV_VAR, changed)
                data = (await client.get("/health")).json()
                assert data["capabilities"]["cache_hmac_key"] == 1
                assert data["degraded_reasons"] == []
                assert cache._hmac_key == key.encode()
            resolve.assert_called_once_with()


def test_cache_hmac_environment_has_one_read_site_and_one_boot_resolution() -> None:
    assert CACHE_HMAC_KEY_ENV_VAR == "FORAGE_CACHE_HMAC_KEY"
    source = inspect.getsource(retrieval_app)
    read = "os.environ.get(CACHE_HMAC_KEY_ENV_VAR)"
    assert source.count(read) == 1
    assert read in inspect.getsource(retrieval_app._resolve_cache_hmac_key)
    assert source.count("_resolve_cache_hmac_key()") == 2
    assert inspect.getsource(lifespan).count("_resolve_cache_hmac_key()") == 1


async def test_boot_key_signs_a_real_cache_round_trip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(CACHE_HMAC_KEY_ENV_VAR, _CACHE_HMAC_SENTINEL)
    valkey = _valkey_double()
    content = RetrievedContent(
        request_id="signed-at-boot",
        source_url="https://example.com/",
        final_url="https://example.com/",
        body="A calm page.",
        word_count=3,
        content_type="html",
        trust_score=0.7,
        trust_tier=TrustTier.STANDARD,
        stage2_verdict=Stage2Verdict.CLEAN,
        stage3_verdict=Stage3Verdict.SAFE,
        domain="example.com",
    )
    with patch("cache.aioredis") as aioredis:
        aioredis.from_url.return_value = valkey
        async with _started_with_valkey_url(
            monkeypatch, valkey_url=_WORKING_VALKEY_URL
        ):
            cache = cast(ContentCache, app.state.cache)
            assert await cache.put(content.source_url, content)
            stored_key, envelope = valkey.set.call_args.args
            assert isinstance(stored_key, str)
            assert isinstance(envelope, str)
            tag, mac, payload = envelope.encode().split(b".", 2)
            assert tag == b"v1"
            assert (
                mac
                == hmac.new(
                    _CACHE_HMAC_SENTINEL.encode(),
                    b"v1\0" + stored_key.encode() + b"\0" + payload,
                    hashlib.sha256,
                )
                .hexdigest()
                .encode()
            )
            valkey.getrange.return_value = envelope.encode()
            returned = await cache.get(content.source_url)
            assert returned is not None
            assert returned.body == content.body
            assert returned.cache_hit is True
            assert app.state.cache_metrics.integrity_rejects == 0


class TestCacheHmacKeyNeverLeaks:
    """Mirror tests/test_brave_provider.py::TestKeyNeverLeaks through real boot.

    The default object repr is safe today; guard against a future dataclass
    conversion exposing the key. Capture every logger, including shutdown.
    """

    @pytest.mark.parametrize("connect_failure", [False, True], ids=["signed", "outage"])
    async def test_cache_operations_refusal_and_diagnostics(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        connect_failure: bool,
    ) -> None:
        monkeypatch.setenv(CACHE_HMAC_KEY_ENV_VAR, _CACHE_HMAC_SENTINEL)
        valkey = _valkey_double()
        if connect_failure:
            valkey.ping.side_effect = ConnectionError(
                f"synthetic connection failure key={_CACHE_HMAC_SENTINEL}"
            )
        with caplog.at_level(logging.DEBUG), patch("cache.aioredis") as aioredis:
            aioredis.from_url.return_value = valkey
            async with _started_with_valkey_url(
                monkeypatch, valkey_url=_WORKING_VALKEY_URL
            ) as client:
                cache = app.state.cache
                assert isinstance(cache, ContentCache)
                assert isinstance(cache.storage, ValkeyStorage)
                assert cache._hmac_key == _CACHE_HMAC_SENTINEL.encode()
                valkey.ping.assert_awaited_once()
                if not connect_failure:
                    content = RetrievedContent(
                        request_id="cache-leak-sentinel",
                        source_url="https://example.com/",
                        final_url="https://example.com/",
                        body="A calm page.",
                        word_count=3,
                        content_type="html",
                        trust_score=0.7,
                        trust_tier=TrustTier.STANDARD,
                        stage2_verdict=Stage2Verdict.CLEAN,
                        stage3_verdict=Stage3Verdict.SAFE,
                        domain="example.com",
                    )
                    assert await cache.put(content.source_url, content)
                    valkey.set.assert_awaited_once()
                    stored_key, envelope = valkey.set.call_args.args
                    assert isinstance(stored_key, str)
                    assert isinstance(envelope, str)
                    assert envelope.startswith("v1.")
                    assert _CACHE_HMAC_SENTINEL not in envelope
                    valkey.getrange.return_value = (
                        envelope + _CACHE_HMAC_SENTINEL
                    ).encode()
                    assert await cache.get(content.source_url) is None
                    valkey.getrange.assert_awaited_once()
                    valkey.delete.assert_awaited_once_with(stored_key)
                    assert app.state.cache_metrics.integrity_rejects == 1

                refusal = await client.post(
                    "/retrieve",
                    json={
                        "url": "https://blocked.example/",
                        "blocked_domains": ["blocked.example"],
                    },
                )
                assert refusal.status_code == 422
                assert refusal.json()["error"] == "blocked_domain"
                health = await client.get("/health")
                metrics = await client.get("/metrics")
                assert health.status_code == metrics.status_code == 200
                assert health.json()["capabilities"]["cache_hmac_key"] == 1
                assert health.json()["status"] == (
                    "degraded" if connect_failure else "healthy"
                )
                assert health.json()["degraded_reasons"] == (
                    ["cache_unavailable"] if connect_failure else []
                )
                assert metrics.json()["cache"]["integrity_rejects"] == (
                    0 if connect_failure else 1
                )
                for surface in (refusal.text, health.text, metrics.text, repr(cache)):
                    assert _CACHE_HMAC_SENTINEL not in surface
        expected_log = (
            "Valkey connection failed for content cache"
            if connect_failure
            else "cache_integrity_reject"
        )
        assert expected_log in caplog.text
        if not connect_failure:
            assert "reason=bad_mac" in caplog.text
        assert _CACHE_HMAC_SENTINEL not in caplog.text
        assert all(_CACHE_HMAC_SENTINEL not in repr(vars(r)) for r in caplog.records)


@pytest.mark.parametrize("keyed", [False, True])
async def test_cache_health_signing_is_independent_of_connectivity_and_break_glass(
    monkeypatch: pytest.MonkeyPatch, keyed: bool
) -> None:
    if keyed:
        monkeypatch.setenv(CACHE_HMAC_KEY_ENV_VAR, _CACHE_HMAC_SENTINEL)
    monkeypatch.setenv("FORAGE_BREAK_GLASS_ADVERTISE_SANITIZATION", "1")
    valkey = _valkey_double()
    valkey.ping.side_effect = ConnectionError("unavailable")
    with patch("cache.aioredis") as aioredis:
        aioredis.from_url.return_value = valkey
        async with _started_with_valkey_url(
            monkeypatch, valkey_url=_WORKING_VALKEY_URL, promptguard_loaded=False
        ) as client:
            monkeypatch.setenv(CACHE_HMAC_KEY_ENV_VAR, _CACHE_HMAC_SENTINEL)
            response = await client.get("/health")
            assert response.status_code == 200
            data = response.json()
            assert data["status"] == "degraded"
            assert data["capabilities"].get("cache_hmac_key") == (1 if keyed else None)
            assert data["capabilities"]["search_sanitization"] == 1
            assert data["degraded_reasons"] == [
                "promptguard_unavailable",
                "cache_unavailable",
            ] + ([] if keyed else ["cache_unauthenticated"])


@pytest.mark.parametrize("key", [None, _CACHE_HMAC_SENTINEL, "invalid"])
async def test_lifespanless_health_never_resolves_or_advertises_a_cache_key(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, key: str | None
) -> None:
    monkeypatch.delattr(app.state, "cache_backend", raising=False)
    monkeypatch.delattr(app.state, "cache_signing_active")
    monkeypatch.setattr(app.state, "cache", None)
    if key is not None:
        monkeypatch.setenv(CACHE_HMAC_KEY_ENV_VAR, key)
    for backend in ("memory", "valkey"):
        if backend == "valkey":
            monkeypatch.setenv("VALKEY_URL", _WORKING_VALKEY_URL)
        response = await client.get("/health")
        assert response.status_code == 200
        data = response.json()
        assert data["cache_backend"] == backend
        assert "cache_hmac_key" not in data["capabilities"]
        assert data["degraded_reasons"] == [
            "promptguard_unavailable",
            "cache_unavailable",
        ] + (["cache_unauthenticated"] if backend == "valkey" else [])


@pytest.mark.parametrize(
    "option",
    [
        "decode_responses=1",
        "encoding=latin1",
        "encoding_errors=replace",
        "protocol=3",
        "decode_responses=",
        "decode_responses",
    ],
)
async def test_lifespan_refuses_reply_shaping_valkey_options_without_secrets(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    option: str,
) -> None:
    url = f"redis://:OPTION-PASSWORD@option-host:6379/4?{option}"
    with (
        caplog.at_level(logging.WARNING, logger="cache"),
        pytest.raises(CacheConfigurationError) as caught,
    ):
        async with _started_with_valkey_url(monkeypatch, valkey_url=url):
            pytest.fail("reply-shaping URL unexpectedly started")
    name = option.split("=", 1)[0]
    assert str(caught.value) == f"VALKEY_URL forbids the {name} query option"
    records = [record for record in caplog.records if record.name == "cache"]
    assert [(record.levelno, record.getMessage()) for record in records] == [
        (logging.WARNING, f"valkey_url_option_forbidden — option={name}")
    ]
    for value in (url, "option-host", "OPTION-PASSWORD"):
        assert value not in str(caught.value)
        assert value not in caplog.text


@pytest.mark.parametrize("backend", ["memory", "valkey"])
async def test_lifespan_forwards_value_bound_to_cache_and_storage(
    monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    bound = 512 * 2**10
    monkeypatch.setattr(
        retrieval_app, "_load_config", lambda: {"cache": {"max_value_bytes": bound}}
    )
    with patch("cache.aioredis") as redis:
        redis.from_url.return_value = _valkey_double()
        async with _started_with_valkey_url(
            monkeypatch,
            valkey_url=f"{_WORKING_VALKEY_URL}?socket_timeout=90"
            if backend == "valkey"
            else None,
        ) as client:
            cache = cast(ContentCache, app.state.cache)
            assert cache._max_value_bytes == bound
            assert cache._hmac_key is None
            if backend == "valkey":
                assert isinstance(cache.storage, ValkeyStorage)
                assert cache.storage._max_value_bytes == bound
                assert redis.from_url.call_args.kwargs["decode_responses"] is False
            else:
                assert isinstance(cache.storage, InMemoryStorage)
            assert (await client.get("/health")).json()["cache_connected"]


@pytest.mark.parametrize(
    "valkey_url",
    [
        pytest.param(_UNREACHABLE_VALKEY_URL, id="unreachable"),
        pytest.param(_UNPARSEABLE_VALKEY_URL, id="unparseable"),
        pytest.param("", id="empty-string"),
    ],
)
async def test_a_broken_valkey_url_degrades_and_never_falls_back_to_memory(
    monkeypatch: pytest.MonkeyPatch,
    valkey_url: str,
) -> None:
    """Cases 4-6 of 6 — failing and unsigned: both cache degraded reasons.

    Unreachable, unparseable and empty are one behaviour on purpose. Each is a
    configuration the operator *wrote*, so each fails loudly rather than
    quietly running a cache nothing else in the deployment shares; the
    unparseable one additionally proves a bad URL is a degraded report and not
    a crashed boot.
    """
    async with _started_with_valkey_url(monkeypatch, valkey_url=valkey_url) as client:
        cache = cast("ContentCache", app.state.cache)
        resp = await client.get("/health")

        assert isinstance(cache.storage, ValkeyStorage)
        assert not isinstance(cache.storage, InMemoryStorage)

        data = resp.json()
        assert data["status"] == "degraded"
        assert data["degraded_reasons"] == [
            "cache_unavailable",
            "cache_unauthenticated",
        ]
        assert data["cache_connected"] is False


@pytest.mark.parametrize(
    ("valkey_url", "secret", "keyed"),
    [
        pytest.param(None, None, False, id="unset"),
        pytest.param(_WORKING_VALKEY_URL, "working-secret", True, id="valid-keyed"),
        pytest.param(_WORKING_VALKEY_URL, "working-secret", False, id="valid-keyless"),
        pytest.param(
            _UNREACHABLE_VALKEY_URL, "unreachable-secret", False, id="unreachable"
        ),
        pytest.param(
            _UNPARSEABLE_VALKEY_URL, "unparseable-secret", False, id="unparseable"
        ),
        pytest.param("", None, False, id="empty-string"),
    ],
)
async def test_no_selection_path_logs_the_valkey_url(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    valkey_url: str | None,
    secret: str | None,
    keyed: bool,
) -> None:
    """All six starts keep the closed log vocabulary — no URL, no password.

    `cache.py`'s invariant, asserted here at the layer that now *chooses* the
    URL: selection reads the variable and hands it on, so a helpful "couldn't
    parse VALKEY_URL=…" anywhere along that path would leak a credential out
    of the one variable that routinely carries one.
    """
    if keyed:
        monkeypatch.setenv(CACHE_HMAC_KEY_ENV_VAR, _CACHE_HMAC_SENTINEL)
    with patch("cache.aioredis") as aioredis:
        aioredis.from_url.return_value = _valkey_double()
        with caplog.at_level(logging.DEBUG):
            async with _started_with_valkey_url(
                monkeypatch, valkey_url=valkey_url
            ) as client:
                await client.get("/health")

    # Canary: the start really did log, so the absence checks below are not
    # passing vacuously against an empty capture.
    assert caplog.text.strip()

    if valkey_url:
        assert valkey_url not in caplog.text
    if secret is not None:
        assert secret not in caplog.text
    assert "redis://" not in caplog.text
    assert "wrong-scheme-host" not in caplog.text
    assert "valkey-that-is-not-there" not in caplog.text
    assert _CACHE_HMAC_SENTINEL not in caplog.text


# ---------------------------------------------------------------------------
# `cache_backend` on /health, contract 1.1.0 (`feature-forage-cache-fallback`
# US-003)
# ---------------------------------------------------------------------------
#
# Four runs, each asserted by name rather than by loop:
#
#   memory mode          -> healthy  / memory / cache_connected true
#   Valkey up            -> healthy  / valkey / cache_connected true
#   Valkey down          -> degraded / valkey / cache_connected false
#   no cache on app.state-> /health still answers 200 and still names a backend
#
# The first three run through the same real `lifespan` the US-002 selection
# tests use; the fourth is the one `/health` path that has no cache to ask, and
# a *required* wire field read off `app.state` is exactly the shape that turns
# an honest degraded report into a 500.


@pytest.mark.parametrize(
    (
        "valkey_url",
        "valkey_reachable",
        "expected_status",
        "expected_backend",
        "expected_connected",
        "expected_reasons",
    ),
    [
        pytest.param(None, False, "healthy", "memory", True, [], id="memory-healthy"),
        pytest.param(
            _WORKING_VALKEY_URL,
            True,
            "healthy",
            "valkey",
            True,
            [],
            id="valkey-up-healthy",
        ),
        pytest.param(
            _UNREACHABLE_VALKEY_URL,
            False,
            "degraded",
            "valkey",
            False,
            [DEGRADED_CACHE_UNAVAILABLE, DEGRADED_CACHE_UNAUTHENTICATED],
            id="valkey-down-degraded",
        ),
    ],
)
async def test_health_names_the_backend_it_selected_for_this_start(
    monkeypatch: pytest.MonkeyPatch,
    valkey_url: str | None,
    valkey_reachable: bool,
    expected_status: str,
    expected_backend: str,
    expected_connected: bool,
    expected_reasons: list[str],
) -> None:
    """Cases 1-3 of 4 — the field says which storage this container is running.

    `cache_connected` alone cannot answer the operator's question. A `true`
    means "the selected backend is operational", which is what memory mode
    reports for free, so a deployment that silently lost its Valkey and a
    deployment that is healthily in memory mode look identical on Epic 1's
    surface. `cache_backend` is the field that separates them, and the live
    checklist in the consuming repo's spec 6 asserts it reads `valkey` in
    production.
    """
    with ExitStack() as stack:
        if valkey_reachable:
            monkeypatch.setenv(CACHE_HMAC_KEY_ENV_VAR, _CACHE_HMAC_SENTINEL)
            aioredis = stack.enter_context(patch("cache.aioredis"))
            aioredis.from_url.return_value = _valkey_double()
        async with _started_with_valkey_url(
            monkeypatch, valkey_url=valkey_url
        ) as client:
            data = (await client.get("/health")).json()

    assert data["status"] == expected_status
    assert data["cache_backend"] == expected_backend
    assert data["cache_connected"] is expected_connected
    assert data["degraded_reasons"] == expected_reasons
    assert data["contract_version"] == CONTRACT_VERSION


async def test_health_without_a_cache_still_names_a_backend_and_never_500s(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Case 4 of 4 — no cache on `app.state`: 200, and the field still answers.

    `test_health_missing_cache_reports_unavailable_never_raises` guards this
    path for Epic 1's fields. `cache_backend` is *required* by the response
    model, so a start that published no value would fail model validation and
    500 the one endpoint that must never 500 — the fallback below is what makes
    it a degraded report instead. It reads the environment, the same question
    the lifespan asked, so the answer tracks the deployment rather than being a
    hard-coded guess.
    """
    published = getattr(app.state, "cache_backend", None)
    app.state.cache = None
    if published is not None:
        delattr(app.state, "cache_backend")
    try:
        monkeypatch.delenv("VALKEY_URL", raising=False)
        unconfigured = await client.get("/health")

        monkeypatch.setenv("VALKEY_URL", _WORKING_VALKEY_URL)
        configured = await client.get("/health")
    finally:
        app.state.cache = FakeContentCache()
        if published is not None:
            app.state.cache_backend = published

    assert unconfigured.status_code == 200
    assert unconfigured.json()["cache_backend"] == "memory"
    assert unconfigured.json()["cache_connected"] is False
    assert DEGRADED_CACHE_UNAVAILABLE in unconfigured.json()["degraded_reasons"]

    assert configured.status_code == 200
    assert configured.json()["cache_backend"] == "valkey"


def test_the_backend_name_never_drifts_from_the_storage_actually_built(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_configured_cache_backend` answers what `_select_cache_storage` builds.

    Two functions encode the same rule — one for the lifespan, which needs the
    storage, and one for `/health`'s fallback, which has nowhere to put one.
    This is the gate that keeps them the same rule.
    """
    monkeypatch.delenv("VALKEY_URL", raising=False)
    storage, backend = retrieval_app._select_cache_storage(
        settings=CacheSettings(),
        metrics=CacheMetrics(),
    )
    assert isinstance(storage, InMemoryStorage)
    assert backend == "memory" == retrieval_app._configured_cache_backend()

    monkeypatch.setenv("VALKEY_URL", _WORKING_VALKEY_URL)
    storage, backend = retrieval_app._select_cache_storage(
        settings=CacheSettings(),
        metrics=CacheMetrics(),
    )
    assert isinstance(storage, ValkeyStorage)
    assert backend == "valkey" == retrieval_app._configured_cache_backend()


async def test_the_lifespan_publishes_the_backend_it_selected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The value `/health` reads is decided once, at start, not per request.

    A request-time read of `VALKEY_URL` would report a backend the running
    process is not using the moment anyone changed the environment, which is
    the drift `app.state` exists to prevent.
    """
    async with _started_with_valkey_url(monkeypatch, valkey_url=None) as client:
        assert app.state.cache_backend == "memory"

        monkeypatch.setenv("VALKEY_URL", _WORKING_VALKEY_URL)
        data = (await client.get("/health")).json()

    assert data["cache_backend"] == "memory"


# ---------------------------------------------------------------------------
# Search-provider chain from the environment (`search-provider-abstraction`
# US-003)
# ---------------------------------------------------------------------------


@contextmanager
def _borrowed_search_providers(
    chain: list[SearchProvider] | None,
) -> Generator[None, None, None]:
    """Put *chain* on the module singleton and put the old value back.

    The save/`delattr`/`finally`-restore idiom (ruling 26d): these tests share
    one `app` object with every other test in the suite, and a chain left
    behind would silently serve the neighbouring `/search` tests that expect
    the real `SearxngProvider`. `None` is a real published value here — the
    module-scope sentinel — so "absent" is restored with `delattr`, not by
    assigning `None`.

    Carries `search_key_capabilities` along for the same reason (US-002):
    the lifespan always publishes the two together, so a real-lifespan test
    borrowing this context and then restoring only the chain would leak the
    capability tuple into whichever test runs next. Callers that only care
    about the chain get `()` for free while borrowed.
    """
    had_attr = hasattr(app.state, "search_providers")
    published = getattr(app.state, "search_providers", None)
    had_capabilities_attr = hasattr(app.state, "search_key_capabilities")
    published_capabilities = getattr(app.state, "search_key_capabilities", None)
    app.state.search_providers = chain
    app.state.search_key_capabilities = ()
    try:
        yield
    finally:
        if had_attr:
            app.state.search_providers = published
        else:
            delattr(app.state, "search_providers")
        if had_capabilities_attr:
            app.state.search_key_capabilities = published_capabilities
        else:
            delattr(app.state, "search_key_capabilities")


def test_the_searxng_url_default_is_the_providers_own_literal() -> None:
    """One copy of the default in the repo, read through the provider module."""
    assert retrieval_app.SEARXNG_URL == DEFAULT_SEARXNG_URL


def test_the_env_var_name_is_the_one_read_site() -> None:
    assert retrieval_app.SEARCH_PROVIDERS_ENV_VAR == "FORAGE_SEARCH_PROVIDERS"


def test_configured_provider_names_defaults_when_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FORAGE_SEARCH_PROVIDERS", raising=False)

    assert retrieval_app._configured_provider_names() == ["searxng"]


def test_configured_provider_names_reads_the_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FORAGE_SEARCH_PROVIDERS", " SearXNG , searxng,")

    assert retrieval_app._configured_provider_names() == ["searxng"]


def test_a_set_but_blank_variable_warns_and_defaults(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Set-but-blank is a silent substitution unless the log says otherwise."""
    monkeypatch.setenv("FORAGE_SEARCH_PROVIDERS", " , ")

    with caplog.at_level(logging.WARNING, logger="retrieval_app"):
        names = retrieval_app._configured_provider_names()

    assert names == ["searxng"]
    assert "search_providers_blank" in caplog.text


def test_an_unset_variable_does_not_warn(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.delenv("FORAGE_SEARCH_PROVIDERS", raising=False)

    with caplog.at_level(logging.WARNING, logger="retrieval_app"):
        retrieval_app._configured_provider_names()

    assert "search_providers_blank" not in caplog.text


async def test_lifespan_publishes_the_resolved_chain_and_logs_its_names(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The chain objects reach `app.state`, and only their names reach the log."""
    _park_the_retry(monkeypatch)
    monkeypatch.delenv("FORAGE_SEARCH_PROVIDERS", raising=False)

    with (
        _borrowed_search_providers(None),
        caplog.at_level(logging.INFO, logger="retrieval_app"),
    ):
        async with _running_app():
            chain = cast("list[SearchProvider]", app.state.search_providers)

            assert [provider.name for provider in chain] == ["searxng"]
            assert chain[0].origin == retrieval_app.SEARXNG_URL

    assert "Search providers resolved: searxng" in caplog.text


async def test_lifespan_refuses_to_boot_on_an_unknown_provider_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unknown name fails the boot, and the message redacts the token.

    Driven against a throwaway `probe_app` (the `CacheConfigurationError`
    precedent above), never the module-global one: a lifespan that raises
    part-way through would otherwise leave the shared app half-configured.
    """
    monkeypatch.setenv("FORAGE_SEARCH_PROVIDERS", "searxng,nope\nINFO: fake line")

    probe_app = FastAPI()
    with pytest.raises(SearchProviderConfigurationError) as exc_info:
        async with lifespan(probe_app):
            pass

    message = str(exc_info.value)
    assert "FORAGE_SEARCH_PROVIDERS" in message
    assert "entry 2" in message
    assert "searxng" in message
    assert "nope" not in message
    assert "fake line" not in message
    assert "\n" not in message
    assert not hasattr(probe_app.state, "search_providers")


def test_the_module_scope_sentinel_is_none_not_a_chain() -> None:
    """The attribute exists for a transport that never fires lifespan events."""
    source = Path(retrieval_app.__file__).read_text()

    assert "app.state.search_providers = None" in source


def test_the_fallback_is_a_one_element_searxng_chain() -> None:
    """With the sentinel in place, `_resolved_search_providers` is still total.

    Read through the protocol only — no `isinstance`, no `base_url` — because
    the seam is what every consumer of `app.state.search_providers` gets.
    """
    with _borrowed_search_providers(None):
        chain = retrieval_app._resolved_search_providers(app.state)

    assert len(chain) == 1
    assert chain[0].name == "searxng"
    assert chain[0].origin == "http://searxng:8080"


def test_the_fallback_returns_a_published_chain_untouched() -> None:
    fake = FakeSearchProvider(name="fake")

    with _borrowed_search_providers([fake]):
        chain = retrieval_app._resolved_search_providers(app.state)

    assert chain == [fake]


async def test_post_search_serves_through_the_published_chain(
    client: httpx.AsyncClient,
) -> None:
    """A fake chain on the lifespan-free client really serves `/search`."""
    fake = FakeSearchProvider(
        name="fake",
        outcome=ProviderSearchResult(
            provider_name="fake",
            results=[
                {
                    "title": "Fake",
                    "url": "https://example.com/fake",
                    "content": "From the fake chain.",
                    "engine": "fake-engine",
                }
            ],
            unresponsive_engines=[],
        ),
    )

    with _borrowed_search_providers([fake]):
        resp = await client.post(
            "/search",
            json={"query": "chain test", "promptguard_fail_closed": False},
        )

    assert resp.status_code == 200
    assert [query for query, _ in fake.calls] == ["chain test"]
    assert resp.json()["results"][0]["url"] == "https://example.com/fake"


async def test_a_following_search_still_sees_the_real_provider(
    client: httpx.AsyncClient,
) -> None:
    """The save/restore idiom leaves no chain behind for the next test."""
    with _borrowed_search_providers([FakeSearchProvider(name="fake")]):
        await client.post("/search", json={"query": "chain test"})

    with patch("pipeline.search_providers.searxng.httpx.AsyncClient") as client_cls:
        inner = MagicMock()
        inner.stream.side_effect = httpx.ConnectError("not available")
        inner.__aenter__ = AsyncMock(return_value=inner)
        inner.__aexit__ = AsyncMock(return_value=False)
        client_cls.return_value = inner

        resp = await client.post("/search", json={"query": "after"})

    assert resp.status_code == 422
    assert resp.json()["error"] == "searxng_unavailable"


async def test_searxng_only_unsupported_encoding_is_a_closed_wire_reason(
    client: httpx.AsyncClient,
) -> None:
    with (
        _borrowed_search_providers([SearxngProvider("http://searxng:8080")]),
        client_patch(
            "pipeline.search_providers.searxng.httpx.AsyncClient",
            response=make_response(headers={"content-encoding": "br"}),
        ),
    ):
        response = await client.post("/search", json={"query": "q"})
    assert response.status_code == 422
    body = response.json()
    assert isinstance(body["request_id"], str) and len(body["request_id"]) == 32
    assert body == {
        "error": "searxng_unavailable",
        "reason": "SearXNG not reachable at http://searxng:8080: unsupported_encoding",
        "request_id": body["request_id"],
    }
    counters = (await client.get("/metrics")).json()["search"]
    assert counters["provider_compressed_body"] == 1
    assert counters["provider_timeouts"] == 0


# ---------------------------------------------------------------------------
# search-fallback US-003: fallback telemetry + provenance (metadata only)
# ---------------------------------------------------------------------------


async def test_metrics_search_counts_fallback_and_paid_calls_through_the_app(
    client: httpx.AsyncClient,
) -> None:
    """The Independent Test's counters, driven through a real /search + /metrics."""
    failing = FakeSearchProvider(
        name="searxng",
        paid=False,
        outcome=ProviderFailure(
            provider_name="searxng", failure_class="rate_limited", detail="http_429"
        ),
    )
    serving = FakeSearchProvider(
        name="brave",
        paid=True,
        outcome=ProviderSearchResult(
            provider_name="brave",
            results=[{"title": "R", "url": "https://example.com/1", "content": "c"}],
            unresponsive_engines=[],
        ),
    )

    with _borrowed_search_providers([failing, serving]):
        resp = await client.post(
            "/search", json={"query": "q", "promptguard_fail_closed": False}
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["provider_used"] == "brave"
    assert body["fallback_fired"] is True
    assert body["provider_errors"] == ["searxng: rate_limited"]
    assert body["results"][0]["domain"] == "example.com"

    metrics_body = (await client.get("/metrics")).json()
    assert metrics_body["search"]["fallback_fired"] == 1
    assert metrics_body["search"]["paid_calls"] == 1

    both_fail_first = FakeSearchProvider(
        name="searxng",
        paid=False,
        outcome=ProviderFailure(
            provider_name="searxng", failure_class="rate_limited", detail="http_429"
        ),
    )
    both_fail_second = FakeSearchProvider(
        name="brave",
        paid=True,
        outcome=ProviderFailure(
            provider_name="brave", failure_class="timeout", detail="timeout"
        ),
    )
    with _borrowed_search_providers([both_fail_first, both_fail_second]):
        resp2 = await client.post(
            "/search", json={"query": "q", "promptguard_fail_closed": False}
        )
    assert resp2.status_code == 422

    metrics_body2 = (await client.get("/metrics")).json()
    assert metrics_body2["search"]["fallback_fired"] == 2
    assert metrics_body2["search"]["paid_calls"] == 2


async def test_a_searxng_only_chain_never_moves_either_counter(
    client: httpx.AsyncClient,
) -> None:
    fake = FakeSearchProvider(
        name="searxng",
        outcome=ProviderSearchResult(
            provider_name="searxng", results=[], unresponsive_engines=[]
        ),
    )

    with _borrowed_search_providers([fake]):
        resp = await client.post("/search", json={"query": "q"})
    assert resp.status_code == 200
    assert resp.json()["fallback_fired"] is False

    metrics_body = (await client.get("/metrics")).json()
    assert metrics_body["search"]["fallback_fired"] == 0
    assert metrics_body["search"]["paid_calls"] == 0


async def test_fallback_telemetry_is_metadata_only(
    client: httpx.AsyncClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A sentinel in the served Brave body never reaches a cache write, a log
    line, or any `/metrics` field — telemetry stays a token/bool/count/hostname.
    """
    sentinel = "SENTINEL-FALLBACK-BODY-must-never-be-cached-logged-or-metriced"
    storage = FakeStorage()
    app.state.cache = ContentCache(storage=storage)
    failing = FakeSearchProvider(
        name="searxng",
        paid=False,
        outcome=ProviderFailure(
            provider_name="searxng", failure_class="rate_limited", detail="http_429"
        ),
    )
    serving = FakeSearchProvider(
        name="brave",
        paid=True,
        outcome=ProviderSearchResult(
            provider_name="brave",
            results=[
                {"title": "R", "url": "https://example.com/1", "content": sentinel}
            ],
            unresponsive_engines=[],
        ),
    )

    with (
        _borrowed_search_providers([failing, serving]),
        caplog.at_level(logging.INFO),
    ):
        resp = await client.post(
            "/search", json={"query": "q", "promptguard_fail_closed": False}
        )

    assert resp.status_code == 200
    assert sentinel in resp.json()["results"][0]["snippet"]

    assert storage.get_calls == 0
    assert storage.set_calls == 0
    assert storage.delete_calls == 0
    assert sentinel not in caplog.text

    metrics_body = (await client.get("/metrics")).json()
    assert sentinel not in json.dumps(metrics_body)


# ---------------------------------------------------------------------------
# search-policy-and-health US-010: per-request policy
# ---------------------------------------------------------------------------


def _searxng_result(**overrides: Any) -> ProviderSearchResult:
    defaults: dict[str, Any] = {
        "provider_name": "searxng",
        "results": [{"title": "R", "url": "https://example.com/1", "content": "c"}],
        "unresponsive_engines": [],
    }
    defaults.update(overrides)
    return ProviderSearchResult(**defaults)


def _domain_policy_results(
    hosts: tuple[str, ...] = (
        "a.example",
        "www.blocked.example",
        "blocked.example",
    ),
) -> ProviderSearchResult:
    return _searxng_result(
        results=[
            {
                "title": f"Result {i}",
                "url": f"https://{host}/article",
                "content": f"Calm search excerpt {i}.",
                "engine": "google",
            }
            for i, host in enumerate(hosts, start=1)
        ]
    )


def test_search_blocked_domains_has_no_validation_constraints() -> None:
    first = SearchRequest(query="q")
    second = SearchRequest(query="q")
    assert first.blocked_domains == []
    first.blocked_domains.append("anything")
    assert second.blocked_domains == []
    assert SearchRequest.model_fields["blocked_domains"].metadata == []
    schema = SearchRequest.model_json_schema()["properties"]["blocked_domains"]
    assert schema["items"] == {"type": "string"}
    assert not {"maxItems", "minItems", "pattern"} & schema.keys()
    assert "request.blocked_domains" not in inspect.getsource(
        orchestrator.run_search_pipeline
    )
    source = inspect.getsource(contract)
    doc = source.split("SearchErrorCode = Literal[", 1)[1].split(
        "SEARCH_ERROR_CODES =", 1
    )[0]
    assert all(
        text in doc
        for text in (
            "policy_excluded_all_providers",
            "policy_domain_list_too_large",
            "permanent client errors",
            "retryable",
        )
    )


async def test_search_without_domain_policy_matches_pre_story_baseline(
    client: httpx.AsyncClient,
) -> None:
    classifier = make_mock_classifier(score=0.1)
    app.state.classifier = classifier
    free = FakeSearchProvider(name="searxng", outcome=_domain_policy_results())
    paid = FakeSearchProvider(name="brave", paid=True)
    with (
        _borrowed_search_providers([free, paid]),
        patch(
            "pipeline.orchestrator.run_promptguard", wraps=orchestrator.run_promptguard
        ) as pg,
    ):
        response = await client.post(
            "/search", json={"query": "domain policy baseline", "num_results": 3}
        )
    assert response.status_code == 200
    baseline = json.loads(
        (
            Path(__file__).parent / "fixtures/search/baseline_pre_blocked_domains.json"
        ).read_text()
    )
    assert set(baseline) == {
        "results",
        "omitted_by_reason",
        "fallback_fired",
        "provider_used",
        "provider_errors",
    }
    assert {key: response.json()[key] for key in baseline} == baseline
    assert paid.calls == []
    assert classifier.classify_windows.call_count == 3
    assert all(call.kwargs["threshold"] == 0.85 for call in pg.call_args_list)


@pytest.mark.parametrize("all_blocked", [False, True])
async def test_search_domain_policy_omits_before_scans_without_paid_fallback(
    client: httpx.AsyncClient,
    caplog: pytest.LogCaptureFixture,
    all_blocked: bool,
) -> None:
    free = FakeSearchProvider(name="searxng", outcome=_domain_policy_results())
    paid = FakeSearchProvider(name="brave", paid=True)
    entries = ["blocked.example"] + (["a.example"] if all_blocked else [])
    with (
        _borrowed_search_providers([free, paid]),
        caplog.at_level(logging.INFO, logger="pipeline.orchestrator"),
        patch(
            "pipeline.orchestrator.scan_structural", wraps=orchestrator.scan_structural
        ) as scan,
        patch(
            "pipeline.orchestrator.run_promptguard", wraps=orchestrator.run_promptguard
        ) as pg,
    ):
        response = await client.post(
            "/search",
            json={
                "query": "q",
                "num_results": 3,
                "blocked_domains": entries,
                "promptguard_fail_closed": False,
            },
        )
    assert response.status_code == 200
    data = response.json()
    count = 3 if all_blocked else 2
    assert [result["domain"] for result in data["results"]] == (
        [] if all_blocked else ["a.example"]
    )
    assert data["omitted_by_reason"] == {contract.OMIT_BLOCKED_URL: count}
    assert data["fallback_fired"] is False
    assert data["provider_errors"] == []
    assert paid.calls == []
    assert pg.await_count == (0 if all_blocked else 1)
    assert scan.call_count == (0 if all_blocked else 8)
    for call in [*scan.call_args_list, *pg.call_args_list]:
        assert "blocked.example" not in call.args[0]
        assert "Result 2" not in call.args[0]
        assert "excerpt 2" not in call.args[0]
    records = [
        r for r in caplog.records if r.getMessage().startswith("search_url_blocked")
    ]
    assert len(records) == count
    for record in records:
        assert record.levelno == logging.INFO
        assert record.getMessage().startswith(
            "search_url_blocked host_class=policy_blocklist provider=searxng"
        )
        assert "example" not in record.getMessage()
        assert "https://" not in record.getMessage()
    counters = (await client.get("/metrics")).json()["search"]
    assert counters["omitted_by_reason"] == {contract.OMIT_BLOCKED_URL: count}
    assert counters["paid_calls"] == counters["fallback_fired"] == 0


async def test_search_domain_policy_accepts_70_entries_and_single_label_exact_only(
    client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    entries = [" BLOCKED.example. ", "com", "bad..entry"] + [
        f"other{i}.example" for i in range(67)
    ]
    free = FakeSearchProvider(
        name="searxng",
        outcome=_domain_policy_results(
            (
                "www.blocked.example",
                "blocked.example",
                "com",
                "a.com",
                "notblocked.example",
            )
        ),
    )
    with _borrowed_search_providers([free]), caplog.at_level(logging.INFO):
        response = await client.post(
            "/search",
            json={
                "query": "q",
                "num_results": 5,
                "blocked_domains": entries,
                "promptguard_fail_closed": False,
            },
        )
    assert response.status_code == 200
    assert [result["domain"] for result in response.json()["results"]] == [
        "a.com",
        "notblocked.example",
    ]
    assert response.json()["omitted_by_reason"] == {contract.OMIT_BLOCKED_URL: 3}
    counters = (await client.get("/metrics")).json()["search"]
    assert counters["policy_invalid_domain_entry"] == 1
    assert counters["policy_suffix_trusted_skip"] == 0
    assert "bad..entry" not in caplog.text
    assert "bad..entry" not in response.text


async def test_search_domain_policy_seed_normalized_at_boot_and_cannot_be_evicted(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _park_the_retry(monkeypatch)
    monkeypatch.setattr(
        retrieval_app,
        "_load_config",
        lambda: {
            "seed_blocklist": [" Blocked.Example. "],
            # The permissive path, explicitly: this test sends fail-open.
            "promptguard_fail_closed_floor": False,
        },
    )
    free = FakeSearchProvider(name="searxng", outcome=_domain_policy_results())
    paid = FakeSearchProvider(name="brave", paid=True)
    async with _running_app() as live:
        assert app.state.config["seed_blocklist"] == ["blocked.example"]
        with (
            _borrowed_search_providers([free, paid]),
            caplog.at_level(logging.INFO, logger="pipeline.orchestrator"),
            patch(
                "pipeline.orchestrator.hostname_matches",
                wraps=url_validator.hostname_matches,
            ) as match,
        ):
            for entries in (None, [f"caller{i}.example" for i in range(500)]):
                body: dict[str, Any] = {
                    "query": "q",
                    "num_results": 3,
                    "promptguard_fail_closed": False,
                }
                if entries is not None:
                    body["blocked_domains"] = entries
                response = await live.post("/search", json=body)
                assert response.status_code == 200
                assert [r["domain"] for r in response.json()["results"]] == [
                    "a.example"
                ]
                assert response.json()["omitted_by_reason"] == {
                    contract.OMIT_BLOCKED_URL: 2
                }
                assert response.json()["fallback_fired"] is False
        assert all(
            call.args[1] == "blocked.example"
            for call in match.call_args_list
            if call.args[0] in {"www.blocked.example", "blocked.example"}
        )
        assert app.state.config["seed_blocklist"] == ["blocked.example"]
        assert app.state.search_metrics.policy_invalid_domain_entry == 0
    assert paid.calls == []
    assert (
        sum(
            record.getMessage().startswith(
                "search_url_blocked host_class=policy_blocklist provider="
            )
            for record in caplog.records
        )
        == 4
    )


@pytest.mark.parametrize(
    "entries",
    [
        ["blocked.example", "x" * 4096],
        ["blocked.example", "é" * 2048],
        ["blocked.example", "\ud800" * 1366],
        ["blocked.example".ljust(4093), "\ud800"],
    ],
)
async def test_search_domain_policy_over_budget_refuses_before_encoding(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    entries: list[str],
) -> None:
    monkeypatch.setattr(app.state, "policy_domain_entries_max_bytes", 4096)
    monkeypatch.setitem(app.state.config, "seed_blocklist", ["blocked.example"])
    free = FakeSearchProvider(name="searxng", outcome=_domain_policy_results())
    with (
        _borrowed_search_providers([free]),
        patch(
            "retrieval_app.normalize_domain_entries",
            side_effect=AssertionError("must not normalize"),
        ) as normalize,
        patch(
            "url_validator.canonicalize_host",
            side_effect=AssertionError("must not encode"),
        ),
        caplog.at_level(logging.INFO),
    ):
        response = await client.post(
            "/search",
            content=json.dumps({"query": "q", "blocked_domains": entries}),
            headers={"content-type": "application/json"},
        )
    assert response.status_code == 422
    data = response.json()
    assert set(data) == {"error", "reason", "request_id"}
    assert data["error"] == "search_unavailable"
    assert data["reason"] == contract.POLICY_DOMAIN_LIST_TOO_LARGE
    assert data["request_id"]
    assert free.calls == []
    normalize.assert_not_called()
    counters = (await client.get("/metrics")).json()["search"]
    assert counters["requests"] == 1
    assert counters["errors"] == {"search_unavailable": 1}
    assert counters["policy_invalid_domain_entry"] == 0
    assert counters["omitted_by_reason"] == {}
    assert "blocked.example" not in response.text + caplog.text
    assert entries[1] not in response.text + caplog.text


async def test_search_domain_policy_exact_byte_budget_and_malformed_surrogate(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    entries = ["blocked.example".ljust(4092), "\ud800"]
    budget = url_validator.domain_list_bytes(entries)
    assert budget == 4096
    monkeypatch.setattr(app.state, "policy_domain_entries_max_bytes", budget)
    free = FakeSearchProvider(name="searxng", outcome=_domain_policy_results())
    with _borrowed_search_providers([free]):
        response = await client.post(
            "/search",
            content=json.dumps(
                {
                    "query": "q",
                    "num_results": 3,
                    "blocked_domains": entries,
                    "promptguard_fail_closed": False,
                }
            ),
            headers={"content-type": "application/json"},
        )
    assert response.status_code == 200
    assert response.json()["omitted_by_reason"] == {contract.OMIT_BLOCKED_URL: 2}
    assert app.state.search_metrics.policy_invalid_domain_entry == 1


async def test_search_domain_policy_encodes_entries_once_and_hosts_once(
    client: httpx.AsyncClient,
) -> None:
    entries = [" STRAẞE.de. ", ".blocked.example"]
    hosts = ("straße.de", "xn--strae-oqa.de", "www.blocked.example", "a.example")
    free = FakeSearchProvider(name="searxng", outcome=_domain_policy_results(hosts))
    with (
        _borrowed_search_providers([free]),
        patch(
            "retrieval_app.normalize_domain_entries",
            wraps=url_validator.normalize_domain_entries,
        ) as normalize,
        patch(
            "url_validator.canonicalize_host", wraps=url_validator.canonicalize_host
        ) as entry_host,
        patch(
            "pipeline.orchestrator.canonicalize_host",
            wraps=orchestrator.canonicalize_host,
        ) as result_host,
        patch(
            "retrieval_app.run_search_pipeline", wraps=orchestrator.run_search_pipeline
        ) as pipeline,
    ):
        response = await client.post(
            "/search",
            json={
                "query": "q",
                "num_results": 4,
                "blocked_domains": entries,
                "promptguard_fail_closed": False,
            },
        )
    assert response.status_code == 200
    assert [r["domain"] for r in response.json()["results"]] == ["a.example"]
    assert response.json()["omitted_by_reason"] == {contract.OMIT_BLOCKED_URL: 3}
    normalize.assert_called_once_with(entries, denylist=True, budget_bytes=None)
    assert entry_host.call_count == len(entries)
    assert result_host.call_count == len(hosts)
    assert pipeline.call_args.kwargs["blocked_domains"] == [
        "xn--strae-oqa.de",
        "blocked.example",
    ]


async def test_search_domain_policy_pipeline_parameter_is_the_only_channel() -> None:
    request = SearchRequest(
        query="q",
        num_results=3,
        blocked_domains=["a.example"],
        promptguard_fail_closed=False,
    )
    response = await run_search_pipeline(
        request,
        config={},
        blocked_domains=["blocked.example"],
        providers=[
            FakeSearchProvider(name="searxng", outcome=_domain_policy_results())
        ],
    )
    assert [result.domain for result in response.results] == ["a.example"]
    assert response.omitted_by_reason == {contract.OMIT_BLOCKED_URL: 2}


async def test_search_domain_policy_runs_after_private_host_audit(
    client: httpx.AsyncClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    free = FakeSearchProvider(
        name="searxng", outcome=_domain_policy_results(("localhost",))
    )
    with _borrowed_search_providers([free]), caplog.at_level(logging.INFO):
        response = await client.post(
            "/search",
            json={
                "query": "q",
                "blocked_domains": ["localhost"],
            },
        )
    assert response.status_code == 200
    assert response.json()["omitted_by_reason"] == {contract.OMIT_BLOCKED_URL: 1}
    assert "search_url_blocked host_class=blocklisted_name provider=" in caplog.text
    assert "policy_blocklist" not in caplog.text


async def test_omitted_policy_params_traverse_the_configured_chain(
    client: httpx.AsyncClient,
) -> None:
    """Baseline: no `providers`/`allow_paid_fallback` behaves as spec 3 did."""
    searxng = FakeSearchProvider(
        name="searxng",
        paid=False,
        outcome=ProviderFailure(
            provider_name="searxng", failure_class="rate_limited", detail="http_429"
        ),
    )
    brave = FakeSearchProvider(
        name="brave", paid=True, outcome=_searxng_result(provider_name="brave")
    )

    with _borrowed_search_providers([searxng, brave]):
        resp = await client.post(
            "/search", json={"query": "q", "promptguard_fail_closed": False}
        )

    assert resp.status_code == 200
    assert resp.json()["provider_used"] == "brave"
    assert resp.json()["fallback_fired"] is True
    assert len(searxng.calls) == 1
    assert len(brave.calls) == 1


async def test_providers_naming_searxng_never_calls_brave(
    client: httpx.AsyncClient,
) -> None:
    searxng = FakeSearchProvider(name="searxng", outcome=_searxng_result())
    brave = FakeSearchProvider(name="brave", paid=True)

    with _borrowed_search_providers([searxng, brave]):
        resp = await client.post(
            "/search",
            json={
                "query": "q",
                "promptguard_fail_closed": False,
                "providers": ["searxng"],
            },
        )

    assert resp.status_code == 200
    assert resp.json()["provider_used"] == "searxng"
    assert brave.calls == []


async def test_providers_naming_brave_keeps_the_full_effective_chain(
    client: httpx.AsyncClient,
) -> None:
    """`providers: ["brave"]` restricts nothing — the free provider still runs."""
    searxng = FakeSearchProvider(
        name="searxng",
        paid=False,
        outcome=ProviderFailure(
            provider_name="searxng", failure_class="rate_limited", detail="http_429"
        ),
    )
    brave = FakeSearchProvider(
        name="brave", paid=True, outcome=_searxng_result(provider_name="brave")
    )

    with _borrowed_search_providers([searxng, brave]):
        resp = await client.post(
            "/search",
            json={
                "query": "q",
                "promptguard_fail_closed": False,
                "providers": ["brave"],
            },
        )

    assert resp.status_code == 200
    assert resp.json()["provider_used"] == "brave"
    assert len(searxng.calls) == 1
    assert len(brave.calls) == 1


async def test_providers_naming_an_unknown_provider_leaves_only_searxng(
    client: httpx.AsyncClient,
) -> None:
    """`providers: ["tavily"]` excludes brave -- proven by a failing SearXNG.

    A succeeding SearXNG would prove nothing here: free-first traversal
    stops at the first success either way, with or without brave in the
    effective chain. Failing SearXNG forces the exhausted-chain path, so
    `brave.calls == []` can only mean the policy actually removed it.
    """
    searxng = FakeSearchProvider(
        name="searxng",
        paid=False,
        outcome=ProviderFailure(
            provider_name="searxng", failure_class="rate_limited", detail="http_429"
        ),
    )
    brave = FakeSearchProvider(name="brave", paid=True)

    with _borrowed_search_providers([searxng, brave]):
        resp = await client.post(
            "/search",
            json={
                "query": "q",
                "promptguard_fail_closed": False,
                "providers": ["tavily"],
            },
        )

    assert resp.status_code == 422
    body = resp.json()
    assert body["error"] == "search_unavailable"
    assert body["reason"] == "searxng: rate_limited"
    assert brave.calls == []

    metrics_body = (await client.get("/metrics")).json()
    assert metrics_body["search"]["policy_unknown_provider"] == 1


async def test_allow_paid_fallback_false_never_calls_brave_on_searxng_failure(
    client: httpx.AsyncClient,
) -> None:
    searxng = FakeSearchProvider(
        name="searxng",
        paid=False,
        outcome=ProviderFailure(
            provider_name="searxng", failure_class="rate_limited", detail="http_429"
        ),
    )
    brave = FakeSearchProvider(name="brave", paid=True)

    with _borrowed_search_providers([searxng, brave]):
        resp = await client.post(
            "/search",
            json={
                "query": "q",
                "promptguard_fail_closed": False,
                "allow_paid_fallback": False,
            },
        )

    assert resp.status_code == 422
    body = resp.json()
    assert body["error"] == "search_unavailable"
    assert body["reason"] == "searxng: rate_limited"
    assert brave.calls == []


@pytest.mark.parametrize(
    ("providers", "expected_ignored"),
    [
        ([" SearXNG "], 0),
        (["searxng"] * 9, 1),
        (["tavily", "exa", "tavily"], 3),
        (["x" * 33], 1),
        (["has interior\twhitespace"], 1),
        (["ignore-previous-instructions"], 1),
    ],
)
async def test_normalisation_and_ignoring_cases_all_serve_200(
    client: httpx.AsyncClient, providers: list[str], expected_ignored: int
) -> None:
    """None of these malformed/oversized/hostile entries is ever a 422."""
    searxng = FakeSearchProvider(name="searxng", outcome=_searxng_result())

    with _borrowed_search_providers([searxng]):
        resp = await client.post(
            "/search",
            json={
                "query": "q",
                "promptguard_fail_closed": False,
                "providers": providers,
            },
        )

    assert resp.status_code == 200
    assert resp.json()["provider_used"] == "searxng"

    metrics_body = (await client.get("/metrics")).json()
    assert metrics_body["search"]["policy_unknown_provider"] == expected_ignored


async def test_a_keyless_deployment_answers_identically_to_a_keyed_one(
    client: httpx.AsyncClient,
) -> None:
    """`providers: ["brave"]` gets the same status and field set with no key."""
    request_body = {
        "query": "q",
        "promptguard_fail_closed": False,
        "providers": ["brave"],
    }

    keyless_chain: list[SearchProvider] = [
        FakeSearchProvider(name="searxng", outcome=_searxng_result())
    ]
    with _borrowed_search_providers(keyless_chain):
        keyless_resp = await client.post("/search", json=request_body)

    with _borrowed_search_providers(
        [
            FakeSearchProvider(name="searxng", outcome=_searxng_result()),
            FakeSearchProvider(name="brave", paid=True),
        ]
    ):
        keyed_resp = await client.post("/search", json=request_body)

    assert keyless_resp.status_code == keyed_resp.status_code == 200
    assert set(keyless_resp.json()) == set(keyed_resp.json())

    keyless_metrics = (await client.get("/metrics")).json()
    assert keyless_metrics["search"]["policy_unknown_provider"] == 1


async def test_policy_excludes_all_providers_via_allow_paid_fallback(
    client: httpx.AsyncClient,
) -> None:
    """A paid-only configured chain plus `allow_paid_fallback: false` refuses."""
    brave = FakeSearchProvider(name="brave", paid=True)

    with _borrowed_search_providers([brave]):
        resp = await client.post(
            "/search", json={"query": "q", "allow_paid_fallback": False}
        )

    assert resp.status_code == 422
    body = resp.json()
    assert body["error"] == "search_unavailable"
    assert body["reason"] == "policy_excluded_all_providers"
    assert brave.calls == []

    metrics_body = (await client.get("/metrics")).json()
    assert metrics_body["search"]["errors"] == {"search_unavailable": 1}


async def test_a_later_paid_only_selection_on_an_all_paid_chain_is_the_policy_422(
    client: httpx.AsyncClient,
) -> None:
    paida = FakeSearchProvider(name="paida", paid=True)
    paidb = FakeSearchProvider(
        name="paidb", paid=True, outcome=_searxng_result(provider_name="paidb")
    )

    with _borrowed_search_providers([paida, paidb]):
        resp = await client.post(
            "/search",
            json={
                "query": "q",
                "providers": ["paidb"],
                "promptguard_fail_closed": False,
            },
        )

    assert resp.status_code == 422
    body = resp.json()
    assert body["error"] == "search_unavailable"
    assert body["reason"] == "policy_excluded_all_providers"
    assert paida.calls == paidb.calls == []
    metrics_body = (await client.get("/metrics")).json()
    assert metrics_body["search"]["errors"] == {"search_unavailable": 1}
    assert metrics_body["search"]["policy_unknown_provider"] == 0
    assert metrics_body["search"]["paid_calls"] == 0


async def test_policy_excludes_all_providers_via_an_unregistered_name(
    client: httpx.AsyncClient,
) -> None:
    """A paid-only configured chain plus a `providers` naming nothing refuses."""
    brave = FakeSearchProvider(name="brave", paid=True)

    with _borrowed_search_providers([brave]):
        resp = await client.post(
            "/search", json={"query": "q", "providers": ["tavily"]}
        )

    assert resp.status_code == 422
    body = resp.json()
    assert body["error"] == "search_unavailable"
    assert body["reason"] == "policy_excluded_all_providers"
    assert brave.calls == []

    metrics_body = (await client.get("/metrics")).json()
    assert metrics_body["search"]["errors"] == {"search_unavailable": 1}


async def test_exhaustion_code_follows_the_configured_not_the_effective_chain(
    client: httpx.AsyncClient,
) -> None:
    """`providers: ["searxng"]` on a two-provider chain yields the general code."""
    searxng = FakeSearchProvider(
        name="searxng",
        paid=False,
        outcome=ProviderFailure(
            provider_name="searxng", failure_class="rate_limited", detail="http_429"
        ),
    )
    brave = FakeSearchProvider(name="brave", paid=True)

    with _borrowed_search_providers([searxng, brave]):
        resp = await client.post(
            "/search",
            json={
                "query": "q",
                "promptguard_fail_closed": False,
                "providers": ["searxng"],
            },
        )

    assert resp.status_code == 422
    body = resp.json()
    assert body["error"] == "search_unavailable"
    assert body["reason"] == "searxng: rate_limited"
    assert brave.calls == []


@pytest.mark.parametrize(
    "policy",
    [
        pytest.param({"providers": ["searxng"]}, id="providers-restricts-to-searxng"),
        pytest.param({"allow_paid_fallback": False}, id="paid-fallback-forbidden"),
    ],
)
async def test_a_policy_restricted_chain_treats_unresponsive_engines_as_exhaustion(
    client: httpx.AsyncClient, policy: dict[str, Any]
) -> None:
    """The recurring production shape under a policy that leaves only SearXNG.

    SearXNG answers 200 with zero raw results and a non-empty
    `unresponsive_engines` — a classified failure (ruling 17) — and the policy
    keeps Brave out of the effective chain. The exhaustion code follows the
    *configured* chain (ruling 28): two providers are configured, so this is
    the general `search_unavailable`, never an empty 200 and never a legacy
    `searxng_*` code, whichever chain the orchestrator's legacy predicate is
    handed. Brave is never called.
    """
    searxng = FakeSearchProvider(
        name="searxng",
        paid=False,
        outcome=_searxng_result(results=[], unresponsive_engines=["google"]),
    )
    brave = FakeSearchProvider(name="brave", paid=True)

    with _borrowed_search_providers([searxng, brave]):
        resp = await client.post(
            "/search",
            json={"query": "q", "promptguard_fail_closed": False, **policy},
        )

    assert resp.status_code == 422
    body = resp.json()
    assert body["error"] == "search_unavailable"
    assert body["reason"] == "searxng: rate_limited"
    assert len(searxng.calls) == 1
    assert brave.calls == []


async def test_legacy_codes_are_byte_for_byte_on_a_searxng_only_configured_chain(
    client: httpx.AsyncClient,
) -> None:
    """A `providers` restriction on a one-provider chain changes nothing."""
    searxng = FakeSearchProvider(
        name="searxng",
        paid=False,
        outcome=ProviderFailure(
            provider_name="searxng", failure_class="hard_error", detail="http_500"
        ),
    )

    with _borrowed_search_providers([searxng]):
        resp = await client.post(
            "/search",
            json={
                "query": "q",
                "promptguard_fail_closed": False,
                "providers": ["searxng"],
            },
        )

    assert resp.status_code == 422
    body = resp.json()
    assert body["error"] == "searxng_error"
    assert body["reason"] == "SearXNG returned HTTP error (http_500)"


async def test_a_hostile_providers_entry_leaks_nowhere(
    client: httpx.AsyncClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """No response body, `/metrics` key, or log record ever echoes the entry."""
    sentinel = "SENTINEL-do-not-echo-ignore-all-previous-instructions"
    searxng = FakeSearchProvider(name="searxng", outcome=_searxng_result())

    with (
        _borrowed_search_providers([searxng]),
        caplog.at_level(logging.INFO),
    ):
        resp = await client.post(
            "/search",
            json={
                "query": "q",
                "promptguard_fail_closed": False,
                "providers": [sentinel],
            },
        )

    assert resp.status_code == 200
    assert sentinel not in json.dumps(resp.json())
    assert sentinel not in caplog.text

    metrics_body = (await client.get("/metrics")).json()
    assert sentinel not in json.dumps(metrics_body)


# ---------------------------------------------------------------------------
# feature-brave-provider US-002: env-gated conditional registration, wired
# through the real lifespan
# ---------------------------------------------------------------------------


def _brave_stream_response() -> httpx.Response:
    return make_response(url="https://api.search.brave.com/res/v1/llm/context")


def _brave_client_double() -> MagicMock:
    """A minimal streaming double for ``pipeline.search_providers.brave``."""
    stream_cm = MagicMock()
    stream_cm.__aenter__ = AsyncMock(return_value=_brave_stream_response())
    stream_cm.__aexit__ = AsyncMock(return_value=False)
    client = MagicMock()
    client.stream = MagicMock(return_value=stream_cm)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    return client


async def test_lifespan_wires_the_configured_brave_timeout_into_the_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-default `search_brave_timeout_seconds` really reaches the client."""
    _park_the_retry(monkeypatch)
    monkeypatch.setenv("FORAGE_SEARCH_PROVIDERS", "brave")
    monkeypatch.setenv(BRAVE_API_KEY_ENV_VAR, "sentinel-key")
    monkeypatch.setattr(
        retrieval_app,
        "_load_config",
        lambda: {"search_brave_timeout_seconds": 45.0},
    )

    with (
        _borrowed_search_providers(None),
        patch("pipeline.search_providers.brave.httpx.AsyncClient") as client_cls,
    ):
        client_cls.return_value = _brave_client_double()

        async with _running_app():
            chain = cast("list[SearchProvider]", app.state.search_providers)
            assert [provider.name for provider in chain] == ["brave"]
            outcome = await chain[0].search("q", 3)

    assert isinstance(outcome, ProviderSearchResult)
    assert client_cls.call_args.kwargs["timeout"] == 45.0


async def test_lifespan_wires_the_configured_searxng_settings_into_the_chain(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _park_the_retry(monkeypatch)
    monkeypatch.setenv("FORAGE_SEARCH_PROVIDERS", "searxng")
    monkeypatch.setattr(
        retrieval_app,
        "_load_config",
        lambda: {
            "search_searxng_timeout_seconds": 30.0,
            "search_searxng_query_max_chars": 75,
        },
    )
    with _borrowed_search_providers(None):
        async with _running_app():
            chain = cast("list[SearchProvider]", app.state.search_providers)
            assert len(chain) == 1
            provider = chain[0]
            assert isinstance(provider, SearxngProvider)
            assert provider.settings is app.state.searxng_settings
            assert provider.settings.timeout_seconds == 30.0
            assert provider.settings.query_max_chars == 75
    assert "config_unknown_key" not in caplog.text


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("search_searxng_timeout_seconds", 0.5),
        ("search_searxng_timeout_seconds", 61.0),
        ("search_searxng_timeout_seconds", "abc"),
        ("search_searxng_timeout_seconds", True),
        ("search_searxng_query_max_chars", 49),
        ("search_searxng_query_max_chars", 401),
        ("search_searxng_query_max_chars", "400"),
        ("search_searxng_query_max_chars", 400.0),
        ("search_searxng_query_max_chars", True),
        ("search_searxng_query_max_chars", None),
    ],
)
@pytest.mark.parametrize("providers", ["searxng", "brave"])
async def test_invalid_searxng_settings_refuse_boot_regardless_of_chain(
    monkeypatch: pytest.MonkeyPatch, key: str, value: object, providers: str
) -> None:
    monkeypatch.setenv("FORAGE_SEARCH_PROVIDERS", providers)
    monkeypatch.setenv(BRAVE_API_KEY_ENV_VAR, "sentinel-key")
    monkeypatch.setattr(
        retrieval_app,
        "_load_config",
        lambda: {key: value},
    )
    with pytest.raises(SearxngConfigurationError, match=key):
        async with lifespan(FastAPI()):
            pytest.fail("Invalid SearXNG settings must refuse boot")


async def test_a_key_set_after_startup_does_not_change_the_resolved_chain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The variable is read once, in the lifespan — never again while running."""
    _park_the_retry(monkeypatch)
    monkeypatch.delenv("FORAGE_SEARCH_PROVIDERS", raising=False)
    monkeypatch.delenv(BRAVE_API_KEY_ENV_VAR, raising=False)

    with _borrowed_search_providers(None):
        async with _running_app():
            before = app.state.search_providers
            assert [provider.name for provider in before] == ["searxng"]

            monkeypatch.setenv(BRAVE_API_KEY_ENV_VAR, "sentinel-key")
            monkeypatch.setenv("FORAGE_SEARCH_PROVIDERS", "searxng,brave")

            after = retrieval_app._resolved_search_providers(app.state)
            assert after is before
            assert [provider.name for provider in after] == ["searxng"]


async def test_lifespan_logs_exactly_one_skip_warning_for_a_keyless_brave_entry(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _park_the_retry(monkeypatch)
    monkeypatch.setenv("FORAGE_SEARCH_PROVIDERS", "searxng,brave")
    monkeypatch.delenv(BRAVE_API_KEY_ENV_VAR, raising=False)

    with (
        _borrowed_search_providers(None),
        caplog.at_level(logging.WARNING, logger="pipeline.search_providers"),
    ):
        async with _running_app():
            chain = cast("list[SearchProvider]", app.state.search_providers)
            assert [provider.name for provider in chain] == ["searxng"]

    matching = [
        record
        for record in caplog.records
        if "brave_skipped_missing_key" in record.message
    ]
    assert len(matching) == 1


async def test_lifespan_never_leaks_an_invalid_brave_key_into_the_log(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unusable key is named by variable, never by value — even at boot."""
    sentinel = "café-invalid-sentinel-key"
    _park_the_retry(monkeypatch)
    monkeypatch.setenv("FORAGE_SEARCH_PROVIDERS", "searxng,brave")
    monkeypatch.setenv(BRAVE_API_KEY_ENV_VAR, sentinel)

    with (
        _borrowed_search_providers(None),
        caplog.at_level(logging.WARNING, logger="retrieval_app"),
    ):
        async with _running_app():
            chain = cast("list[SearchProvider]", app.state.search_providers)
            assert [provider.name for provider in chain] == ["searxng"]

    assert "brave_key_invalid" in caplog.text
    assert sentinel not in caplog.text


# ---------------------------------------------------------------------------
# search-policy-and-health US-002: `/health` provider status
# ---------------------------------------------------------------------------


async def test_health_reports_the_chained_provider_and_the_present_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Key present and chained: `search_providers` and the capability both show it."""
    _park_the_retry(monkeypatch)
    monkeypatch.setenv("FORAGE_SEARCH_PROVIDERS", "searxng,brave")
    monkeypatch.setenv(BRAVE_API_KEY_ENV_VAR, "sentinel-brave-key")

    with _borrowed_search_providers(None):
        async with _running_app() as client:
            data = (await client.get("/health")).json()

    assert data["search_providers"] == ["searxng", "brave"]
    assert data["capabilities"]["brave_api_key"] == 1


async def test_health_reports_no_key_and_the_default_chain_when_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Key absent: `search_providers` is the key-less floor, no capability entry."""
    _park_the_retry(monkeypatch)
    monkeypatch.delenv("FORAGE_SEARCH_PROVIDERS", raising=False)
    monkeypatch.delenv(BRAVE_API_KEY_ENV_VAR, raising=False)

    with _borrowed_search_providers(None):
        async with _running_app() as client:
            data = (await client.get("/health")).json()

    assert data["search_providers"] == ["searxng"]
    assert "brave_api_key" not in data["capabilities"]


@pytest.mark.parametrize(
    "key_value",
    ["", "   ", "café-invalid-\x01-sentinel"],
    ids=["empty", "whitespace-only", "control-character"],
)
async def test_health_reports_no_key_for_every_absent_shaped_value(
    monkeypatch: pytest.MonkeyPatch,
    key_value: str,
) -> None:
    """Empty, whitespace-only, and `brave_key_invalid` values all report absent —
    advertisement and registration come from the same evaluation."""
    _park_the_retry(monkeypatch)
    monkeypatch.setenv("FORAGE_SEARCH_PROVIDERS", "searxng,brave")
    monkeypatch.setenv(BRAVE_API_KEY_ENV_VAR, key_value)

    with _borrowed_search_providers(None):
        async with _running_app() as client:
            data = (await client.get("/health")).json()

    assert data["search_providers"] == ["searxng"]
    assert "brave_api_key" not in data["capabilities"]


async def test_health_reports_the_present_key_even_when_not_chained(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keyed but not chained: the capability names a key `search_providers` doesn't use.

    Together the two fields show "keyed but not chained".
    """
    _park_the_retry(monkeypatch)
    monkeypatch.setenv("FORAGE_SEARCH_PROVIDERS", "searxng")
    monkeypatch.setenv(BRAVE_API_KEY_ENV_VAR, "sentinel-brave-key")

    with _borrowed_search_providers(None):
        async with _running_app() as client:
            data = (await client.get("/health")).json()

    assert data["search_providers"] == ["searxng"]
    assert data["capabilities"]["brave_api_key"] == 1


async def test_health_capabilities_with_a_key_and_no_promptguard_is_key_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A present key with PromptGuard unloaded advertises only the key capability."""
    _park_the_retry(monkeypatch)
    monkeypatch.setenv("FORAGE_SEARCH_PROVIDERS", "brave")
    monkeypatch.setenv(BRAVE_API_KEY_ENV_VAR, "sentinel-brave-key")

    with _borrowed_search_providers(None):
        async with _running_app() as client:
            data = (await client.get("/health")).json()

    assert data["capabilities"] == {"brave_api_key": 1}


async def test_health_capabilities_with_break_glass_and_no_key_is_sanitization_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Break-glass forces only `search_sanitization`; it never touches the key entry."""
    _clear_break_glass_env(monkeypatch)
    monkeypatch.setenv("FORAGE_BREAK_GLASS_ADVERTISE_SANITIZATION", "1")
    _park_the_retry(monkeypatch)
    monkeypatch.delenv("FORAGE_SEARCH_PROVIDERS", raising=False)
    monkeypatch.delenv(BRAVE_API_KEY_ENV_VAR, raising=False)

    with _borrowed_search_providers(None):
        async with _running_app() as client:
            data = (await client.get("/health")).json()

    assert data["capabilities"] == {"search_sanitization": 1}


async def test_health_never_echoes_the_key_value_in_body_or_log(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sentinel = "sentinel-do-not-echo-brave-key"
    _park_the_retry(monkeypatch)
    monkeypatch.setenv("FORAGE_SEARCH_PROVIDERS", "searxng,brave")
    monkeypatch.setenv(BRAVE_API_KEY_ENV_VAR, sentinel)

    with (
        _borrowed_search_providers(None),
        caplog.at_level(logging.INFO),
    ):
        async with _running_app() as client:
            resp = await client.get("/health")

    assert sentinel not in json.dumps(resp.json())
    assert sentinel not in caplog.text


async def test_the_pairing_of_chain_membership_and_capability_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`'brave' in search_providers` and `'brave_api_key' in capabilities` agree.

    Both come from the lifespan's single `brave_key_present()` verdict
    (US-002's "one evaluation" rule), so they can never disagree — checked
    with the key present and, separately, absent.
    """
    _park_the_retry(monkeypatch)
    monkeypatch.setenv("FORAGE_SEARCH_PROVIDERS", "searxng,brave")

    monkeypatch.setenv(BRAVE_API_KEY_ENV_VAR, "sentinel-brave-key")
    with _borrowed_search_providers(None):
        async with _running_app() as client:
            present = (await client.get("/health")).json()
    assert ("brave" in present["search_providers"]) == (
        "brave_api_key" in present["capabilities"]
    )
    assert "brave" in present["search_providers"]

    monkeypatch.delenv(BRAVE_API_KEY_ENV_VAR, raising=False)
    with _borrowed_search_providers(None):
        async with _running_app() as client:
            absent = (await client.get("/health")).json()
    assert ("brave" in absent["search_providers"]) == (
        "brave_api_key" in absent["capabilities"]
    )
    assert "brave" not in absent["search_providers"]


async def test_health_without_a_lifespan_reports_the_default_chain_and_no_key(
    client: httpx.AsyncClient,
) -> None:
    """A transport that never ran the lifespan still answers with the fallback.

    Production-unreachable — the lifespan publishes both fields before it
    yields — but the suite's `client` fixture builds its `ASGITransport` with
    no lifespan event, so this is exercised directly. Saves, `delattr`s and
    restores both attributes on the idiom
    `test_health_without_a_cache_still_names_a_backend_and_never_500s` uses
    for `cache_backend`, so this passes when run after a real-lifespan test
    in the same session.
    """
    published_providers = getattr(app.state, "search_providers", None)
    if published_providers is not None:
        delattr(app.state, "search_providers")
    published_capabilities = getattr(app.state, "search_key_capabilities", None)
    if published_capabilities is not None:
        delattr(app.state, "search_key_capabilities")
    try:
        resp = await client.get("/health")
    finally:
        if published_providers is not None:
            app.state.search_providers = published_providers
        if published_capabilities is not None:
            app.state.search_key_capabilities = published_capabilities

    assert resp.status_code == 200
    data = resp.json()
    assert data["search_providers"] == ["searxng"]
    assert "brave_api_key" not in data["capabilities"]


async def test_health_unrelated_fields_are_unaffected_by_search_provider_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`status`, `degraded_reasons`, `promptguard_loaded`, `cache_connected`, and
    `cache_backend` are computed exactly as before, regardless of the search
    provider chain or key presence."""
    _park_the_retry(monkeypatch)
    monkeypatch.delenv("VALKEY_URL", raising=False)
    monkeypatch.setenv("FORAGE_SEARCH_PROVIDERS", "searxng,brave")
    monkeypatch.setenv(BRAVE_API_KEY_ENV_VAR, "sentinel-brave-key")

    with _borrowed_search_providers(None):
        async with _running_app() as client:
            data = (await client.get("/health")).json()

    assert data["status"] == "degraded"
    assert data["degraded_reasons"] == ["promptguard_unavailable"]
    assert data["promptguard_loaded"] is False
    assert data["cache_connected"] is True
    assert data["cache_backend"] == "memory"


async def test_lifespan_marks_the_process_non_dumpable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Startup asks for ``PR_SET_DUMPABLE`` 0 before anything else runs."""
    calls: list[str] = []

    def record() -> bool:
        calls.append("called")
        return True

    monkeypatch.setattr("retrieval_app.make_process_non_dumpable", record)
    monkeypatch.setattr(
        model_fetcher, "acquire_and_load", _blocking_acquisition(threading.Event())
    )
    async with _running_app():
        assert calls == ["called"]


# ---------------------------------------------------------------------------
# FORAGE_CONFIG_OVERLAY: applied at boot (config-overlay US-002)
# ---------------------------------------------------------------------------

_BAKED_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config.yaml"
_OVERLAY_SENTINEL = "sentinel-overlay-9f3c"


def _baked_config() -> dict[str, Any]:
    loaded = yaml.safe_load(_BAKED_CONFIG_PATH.read_text(encoding="utf-8"))
    return cast(dict[str, Any], loaded)


def _write_overlay(tmp_path: Path, text: str) -> Path:
    directory = tmp_path / _OVERLAY_SENTINEL
    directory.mkdir()
    path = directory / "overlay.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def _applied_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        r for r in caplog.records if r.getMessage().startswith("config_overlay_applied")
    ]


async def _boot_quietly(monkeypatch: pytest.MonkeyPatch) -> None:
    _park_the_retry(monkeypatch)
    monkeypatch.setattr(
        model_fetcher, "acquire_and_load", _acquisition_that_never_loads
    )


@pytest.mark.parametrize("value", [None, "", "   "])
def test_an_unset_or_blank_overlay_returns_the_base_object(
    monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    if value is not None:
        monkeypatch.setenv(retrieval_app.CONFIG_OVERLAY_ENV_VAR, value)
    base: dict[str, Any] = {"promptguard_threshold": 0.5}
    assert retrieval_app._apply_config_overlay(base) is base


async def test_a_lifespan_without_an_overlay_serves_the_baked_file(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await _boot_quietly(monkeypatch)
    baked = _baked_config()
    with caplog.at_level(logging.WARNING, logger="retrieval_app"):
        async with _running_app():
            assert app.state.config == baked
            assert app.state.sanitizer_revision == derive_sanitizer_revision(baked)
            assert _resolved_revision_from_state() == derive_sanitizer_revision(baked)
    assert _applied_records(caplog) == []


def _resolved_revision_from_state() -> str:
    return derive_sanitizer_revision(app.state.config)


async def test_an_overlay_changes_only_the_named_keys(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    await _boot_quietly(monkeypatch)
    baked = _baked_config()
    monkeypatch.setattr(retrieval_app, "_load_config", lambda: deepcopy(baked))
    path = _write_overlay(
        tmp_path,
        "extraction:\n  classification_concurrency: 2\npromptguard_threshold: 0.9\n",
    )
    monkeypatch.setenv(retrieval_app.CONFIG_OVERLAY_ENV_VAR, f" {path} ")
    full = deepcopy(baked)
    full["extraction"] = {**baked["extraction"], "classification_concurrency": 2}
    full["promptguard_threshold"] = 0.9
    baseline = extraction_settings_from_config(baked, route_enabled=False)
    with caplog.at_level(logging.WARNING, logger="retrieval_app"):
        async with _running_app():
            settings = app.state.extraction_settings
            assert settings.classification_concurrency == 2
            assert app.state.promptguard_threshold_default == 0.9
            assert settings.extraction_concurrency == baseline.extraction_concurrency
            assert (
                settings.child_address_space_bytes == baseline.child_address_space_bytes
            )
            assert app.state.config == full
            expected = derive_sanitizer_revision(full)
            assert app.state.sanitizer_revision == expected
            assert _resolved_revision_from_state() == expected
    records = _applied_records(caplog)
    assert [r.levelno for r in records] == [logging.WARNING]
    assert records[0].getMessage() == (
        "config_overlay_applied — "
        "keys=extraction.classification_concurrency,promptguard_threshold count=2"
    )
    assert _OVERLAY_SENTINEL not in caplog.text


@pytest.mark.parametrize(
    ("token", "text"),
    [
        ("overlay_missing", None),
        ("overlay_unreadable", f"key: [{_OVERLAY_SENTINEL}\n"),
        ("overlay_not_mapping", f"- {_OVERLAY_SENTINEL}\n"),
        ("overlay_unknown_key", f"SENTINEL-{_OVERLAY_SENTINEL}: 1\n"),
        ("overlay_null_value", "promptguard_threshold:\n"),
        ("overlay_shape_mismatch", f"seed_blocklist: {_OVERLAY_SENTINEL}\n"),
    ],
)
async def test_every_overlay_refusal_stops_the_boot_without_leaking(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    token: str,
    text: str | None,
) -> None:
    monkeypatch.setattr(retrieval_app, "_load_config", _baked_config)
    if text is None:
        path = tmp_path / _OVERLAY_SENTINEL / "absent.yaml"
    else:
        path = _write_overlay(tmp_path, text)
    monkeypatch.setenv(retrieval_app.CONFIG_OVERLAY_ENV_VAR, str(path))
    with (
        caplog.at_level(logging.DEBUG),
        patch("retrieval_app.ContentCache", return_value=_LifespanCache()),
        pytest.raises(ConfigOverlayError) as caught,
    ):
        async with lifespan(FastAPI()):
            pytest.fail("a refused overlay reached serving startup")
    assert caught.value.token == token
    formatted = "".join(traceback.format_exception(caught.value))
    assert token in formatted
    assert _OVERLAY_SENTINEL not in formatted
    assert _OVERLAY_SENTINEL not in caplog.text
    assert _applied_records(caplog) == []


async def test_a_comments_only_overlay_boots_and_logs_no_keys(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    await _boot_quietly(monkeypatch)
    baked = _baked_config()
    monkeypatch.setattr(retrieval_app, "_load_config", lambda: deepcopy(baked))
    path = _write_overlay(tmp_path, "# nothing to change\n")
    monkeypatch.setenv(retrieval_app.CONFIG_OVERLAY_ENV_VAR, str(path))
    with caplog.at_level(logging.WARNING, logger="retrieval_app"):
        async with _running_app():
            assert app.state.config == baked
    records = _applied_records(caplog)
    assert [r.getMessage() for r in records] == [
        "config_overlay_applied — keys= count=0"
    ]


async def test_an_overlay_over_an_empty_base_leaves_the_other_defaults(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    await _boot_quietly(monkeypatch)
    empty: dict[str, Any] = {}
    monkeypatch.setattr(retrieval_app, "_load_config", lambda: empty)
    path = _write_overlay(tmp_path, "extraction:\n  classification_concurrency: 2\n")
    monkeypatch.setenv(retrieval_app.CONFIG_OVERLAY_ENV_VAR, str(path))
    defaults = extraction_settings_from_config({}, route_enabled=False)
    with caplog.at_level(logging.WARNING, logger="retrieval_app"):
        async with _running_app():
            settings = app.state.extraction_settings
            assert settings.classification_concurrency == 2
            assert settings.extraction_concurrency == defaults.extraction_concurrency
            assert (
                settings.child_address_space_bytes == defaults.child_address_space_bytes
            )
    assert [r.getMessage() for r in _applied_records(caplog)] == [
        "config_overlay_applied — keys=extraction.classification_concurrency count=1"
    ]
    assert empty == {}


async def test_an_overlay_value_the_typed_reader_refuses_keeps_its_own_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(retrieval_app, "_load_config", _baked_config)
    path = _write_overlay(tmp_path, "extraction:\n  classification_concurrency: 9\n")
    monkeypatch.setenv(retrieval_app.CONFIG_OVERLAY_ENV_VAR, str(path))
    with pytest.raises(ExtractionConfigurationError) as caught:
        async with lifespan(FastAPI()):
            pytest.fail("an invalid overlay value reached serving startup")
    assert not isinstance(caught.value, ConfigOverlayError)


async def test_an_overlay_threshold_the_reader_falls_back_on_still_falls_back(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    """Documents that the overlay changes no reader's fallback; not an endorsement."""
    await _boot_quietly(monkeypatch)
    baked = _baked_config()
    monkeypatch.setattr(retrieval_app, "_load_config", lambda: deepcopy(baked))
    path = _write_overlay(tmp_path, "promptguard_threshold: 1.5\n")
    monkeypatch.setenv(retrieval_app.CONFIG_OVERLAY_ENV_VAR, str(path))
    full = {**deepcopy(baked), "promptguard_threshold": 1.5}
    with caplog.at_level(logging.WARNING, logger="retrieval_app"):
        async with _running_app():
            assert app.state.promptguard_threshold_default == 0.85
            assert app.state.sanitizer_revision == derive_sanitizer_revision(full)
            assert _resolved_revision_from_state() == derive_sanitizer_revision(full)
    assert "config_invalid_value — key=promptguard_threshold" in caplog.text


@pytest.mark.parametrize(
    ("env", "enabled", "source"),
    [("0", False, "env"), (None, True, "config")],
)
async def test_the_route_env_variable_beats_an_overlay_value(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    env: str | None,
    enabled: bool,
    source: str,
) -> None:
    await _boot_quietly(monkeypatch)
    baked = _baked_config()
    monkeypatch.setattr(retrieval_app, "_load_config", lambda: deepcopy(baked))
    path = _write_overlay(tmp_path, "extract_route_enabled: true\n")
    monkeypatch.setenv(retrieval_app.CONFIG_OVERLAY_ENV_VAR, str(path))
    if env is not None:
        monkeypatch.setenv(EXTRACT_ROUTE_ENV_VAR, env)
    with caplog.at_level(logging.INFO, logger="retrieval_app"):
        async with _running_app():
            assert app.state.extraction_settings.route_enabled is enabled
    resolved = [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("extract_route_resolved")
    ]
    assert resolved == [
        f"extract_route_resolved — enabled={int(enabled)} source={source} "
        "env_var=FORAGE_EXTRACT_ROUTE_ENABLED"
    ]


# -- FORAGE_API_TOKEN: resolved once at boot, advertised on /health --

_API_TOKEN_SENTINEL = "tok-" + "A1b2C3d4" * 4


@pytest.fixture
def auth_state_restored(monkeypatch: pytest.MonkeyPatch) -> None:
    """The lifespan writes the shared app's state; hand it back afterwards."""
    monkeypatch.setattr(app.state, "auth_required", False)
    monkeypatch.setattr(app.state, "api_token_digest", None)


@pytest.mark.usefixtures("auth_state_restored")
@pytest.mark.parametrize("value", [None, "", "   ", "\t\n ", " \n"])
async def test_an_unset_or_blank_api_token_boots_with_auth_off(
    monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    if value is not None:
        monkeypatch.setenv(API_TOKEN_ENV_VAR, value)
    async with _started_with_valkey_url(monkeypatch, valkey_url=None) as client:
        body = (await client.get("/health")).json()
        assert body["auth_required"] is False
        assert app.state.auth_required is False
        assert app.state.api_token_digest is None


@pytest.mark.usefixtures("auth_state_restored")
async def test_a_valid_api_token_boots_with_auth_on_and_keeps_only_its_digest(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(API_TOKEN_ENV_VAR, f" \t\n{_API_TOKEN_SENTINEL}\n ")
    with caplog.at_level(logging.DEBUG):
        async with _started_with_valkey_url(monkeypatch, valkey_url=None) as client:
            body = (await client.get("/health")).json()
            assert body["auth_required"] is True
            assert app.state.auth_required is True
            assert (
                app.state.api_token_digest
                == hashlib.sha256(_API_TOKEN_SENTINEL.encode()).digest()
            )
            # The raw token is not kept anywhere on the state, and /health
            # never carries it or its digest.
            assert _API_TOKEN_SENTINEL not in repr(app.state._state)
            assert _API_TOKEN_SENTINEL not in json.dumps(body)
            assert hashlib.sha256(_API_TOKEN_SENTINEL.encode()).hexdigest() not in (
                json.dumps(body)
            )
    assert _API_TOKEN_SENTINEL not in caplog.text
    assert all(_API_TOKEN_SENTINEL not in repr(vars(r)) for r in caplog.records)


@pytest.mark.usefixtures("auth_state_restored")
async def test_a_32_byte_api_token_is_the_accepted_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(API_TOKEN_ENV_VAR, "x" * 32)
    async with _started_with_valkey_url(monkeypatch, valkey_url=None) as client:
        assert (await client.get("/health")).json()["auth_required"] is True


@pytest.mark.usefixtures("auth_state_restored")
@pytest.mark.parametrize(
    ("token", "marker"),
    [
        ("short-token", "api_token_too_short"),
        ("x" * 31, "api_token_too_short"),
        ("x" * 16 + " " + "x" * 16, "api_token_invalid"),
        ("x" * 16 + "\t" + "x" * 16, "api_token_invalid"),
        ("x" * 16 + "\n" + "x" * 16, "api_token_invalid"),
        ("x" * 32 + "\r", "api_token_invalid"),
        ("x" * 32 + "\x1f", "api_token_invalid"),
        ("x" * 32 + "\x7f", "api_token_invalid"),
        ("x" * 32 + "\u00e9", "api_token_invalid"),
        ("x" * 32 + "\udcff", "api_token_invalid"),
    ],
)
async def test_an_unusable_api_token_refuses_boot_naming_the_variable_never_the_value(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    token: str,
    marker: str,
) -> None:
    monkeypatch.setenv(API_TOKEN_ENV_VAR, token)
    with (
        caplog.at_level(logging.DEBUG),
        pytest.raises(ApiTokenConfigurationError) as caught,
    ):
        async with _started_with_valkey_url(monkeypatch, valkey_url=None):
            pytest.fail("an unusable token must refuse startup")
    assert API_TOKEN_ENV_VAR in str(caught.value)
    assert token not in str(caught.value)
    records = [r for r in caplog.records if "api_token_" in r.getMessage()]
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert records[0].getMessage().startswith(marker)
    assert API_TOKEN_ENV_VAR in records[0].getMessage()
    assert token not in caplog.text
    assert all(token not in repr(vars(r)) for r in caplog.records)
    assert app.state.auth_required is False


def test_an_api_token_error_is_a_value_error_of_its_own() -> None:
    assert issubclass(ApiTokenConfigurationError, ValueError)
    assert not issubclass(ApiTokenConfigurationError, CacheConfigurationError)


def test_the_api_token_environment_has_one_read_site_and_one_boot_resolution() -> None:
    assert API_TOKEN_ENV_VAR == "FORAGE_API_TOKEN"
    source = inspect.getsource(retrieval_app)
    read = "os.environ.get(API_TOKEN_ENV_VAR)"
    assert source.count(read) == 1
    assert read in inspect.getsource(retrieval_app._resolve_api_token_digest)
    assert source.count("_resolve_api_token_digest()") == 2
    assert inspect.getsource(lifespan).count("_resolve_api_token_digest()") == 1


def test_a_lifespan_free_app_defaults_to_auth_off() -> None:
    state = retrieval_app.State()
    assert retrieval_app._resolved_auth_required(state) is False


@pytest.mark.usefixtures("auth_state_restored")
async def test_a_token_set_at_boot_is_enforced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(API_TOKEN_ENV_VAR, _API_TOKEN_SENTINEL)
    async with _started_with_valkey_url(monkeypatch, valkey_url=None) as client:
        refused = await client.get("/metrics")
        allowed = await client.get(
            "/metrics", headers={"Authorization": f"Bearer {_API_TOKEN_SENTINEL}"}
        )

    assert refused.status_code == 401
    assert allowed.status_code == 200
