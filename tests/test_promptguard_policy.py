"""Handler-resolved operator policy (`hardening-retrieve-parity` US-005)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
from pydantic import ValidationError

import url_validator
from cache import ContentCache, cache_policy_fingerprint
from models import (
    ExtractedContent,
    RetrievedContent,
    RetrieveRequest,
    SearchRequest,
    SearchResponse,
    TrustTier,
)
from pipeline import orchestrator
from pipeline.extraction_limits import extraction_settings_from_config
from pipeline.orchestrator import PipelineError
from pipeline.policy_core import (
    IGNORED_TOKENS,
    ROUTES,
    EffectivePolicy,
    Enforcement,
    OperatorPolicy,
    Route,
)
from pipeline.retrieve_limits import RetrieveSettings
from pipeline.search_providers.base import ProviderSearchResult
from pipeline.stage3_promptguard import PromptGuardSettings
from pipeline.stage5_url_audit import FetchResult
from retrieval_app import (
    ExtractionAdmissionController,
    ExtractionMetrics,
    PolicyMetrics,
    RetrieveMetrics,
    SearchMetrics,
    app,
)
from tests.fakes import FakeSearchProvider, FakeStorage, make_mock_classifier

_URL = "https://example.com/article"
_PAGE = b"<html><body><p>A calm article about gardening.</p></body></html>"


@pytest.fixture
async def client(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[httpx.AsyncClient, None]:
    settings = RetrieveSettings(
        promptguard_fail_closed_floor=True,
        promptguard_threshold_ceiling=0.5,
        promptguard_wait_seconds=0.05,
    )
    config = {"extract_route_enabled": True, "promptguard_threshold": 0.95}
    extraction_settings = extraction_settings_from_config(config)
    metrics = RetrieveMetrics()
    extraction_metrics = ExtractionMetrics()
    admission = ExtractionAdmissionController.from_retrieve_settings(settings, metrics)
    state: dict[str, object] = {
        "config": config,
        "promptguard_threshold_default": 0.95,
        "promptguard_threshold_valid": True,
        "operator_policy": OperatorPolicy(
            fail_closed_floor=True, threshold=0.5, threshold_ceiling=0.5
        ),
        "promptguard_settings": PromptGuardSettings(),
        "retrieve_settings": settings,
        "policy_domain_entries_max_bytes": 65536,
        "extraction_settings": extraction_settings,
        "retrieve_metrics": metrics,
        "extraction_metrics": extraction_metrics,
        "search_metrics": SearchMetrics(),
        "policy_metrics": PolicyMetrics(),
        "cache": None,
        "classifier": None,
        "sanitizer_revision": "policy-test-revision",
        "retrieve_admission": admission,
        "extraction_admission": ExtractionAdmissionController(
            extraction_settings, extraction_metrics
        ),
        "classification_semaphore": asyncio.Semaphore(1),
        "search_providers": [
            FakeSearchProvider(
                name="searxng",
                outcome=ProviderSearchResult(
                    provider_name="searxng",
                    unresponsive_engines=[],
                    results=[
                        {
                            "title": "Gardening",
                            "url": _URL,
                            "snippet": "A calm article.",
                        }
                    ],
                ),
            )
        ],
    }
    for name, value in state.items():
        monkeypatch.setattr(app.state, name, value, raising=False)
    with (
        patch(
            "pipeline.orchestrator.validate_url",
            return_value=("93.184.216.34", "example.com"),
        ),
        patch(
            "pipeline.orchestrator.fetch_url",
            return_value=FetchResult(
                final_url=_URL,
                content_type="text/html",
                response_body=_PAGE,
                status_code=200,
            ),
        ),
    ):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as session:
            yield session
    assert (admission.active, admission.queued, admission.queued_bytes) == (0, 0, 0)


def _classifier(score: float) -> MagicMock:
    return make_mock_classifier(score=score)


def _operate(
    *,
    floor: bool = False,
    threshold: float = 0.85,
    ceiling: float = 1.0,
    trusted: tuple[str, ...] = (),
    verified: tuple[str, ...] = (),
) -> None:
    """Set the operator policy the routes resolve against (restored by the fixture)."""
    app.state.operator_policy = OperatorPolicy(
        trusted_domains=trusted,
        verified_domains=verified,
        fail_closed_floor=floor,
        threshold=threshold,
        threshold_ceiling=ceiling,
    )


@pytest.mark.parametrize("tier", [TrustTier.STANDARD, TrustTier.UNTRUSTED])
@pytest.mark.parametrize("flag", [False, True])
@pytest.mark.parametrize("unavailable", ["absent", "wait-timeout"])
async def test_retrieve_floor_blocks_unavailable_standard_and_untrusted_content(
    client: httpx.AsyncClient, tier: TrustTier, flag: bool, unavailable: str
) -> None:
    classifier = _classifier(0.0)
    semaphore = asyncio.Semaphore(0)
    if unavailable == "wait-timeout":
        app.state.classifier = classifier
        app.state.classification_semaphore = semaphore
    # No caller knob selects UNTRUSTED today; exercise that pipeline tier at its seam.
    with patch("pipeline.orchestrator._resolve_request_trust_tier", return_value=tier):
        response = await client.post(
            "/retrieve", json={"url": _URL, "promptguard_fail_closed": flag}
        )
    assert response.status_code == 200
    body = response.json()
    assert body["promptguard_state"] == "unavailable_blocked"
    assert body["injection_detected"] is True
    assert "gardening" not in body["body"]
    assert body["effective_promptguard_fail_closed"] is True
    assert body["effective_promptguard_threshold"] == 0.5
    assert app.state.retrieve_metrics.classification_wait_timeouts == (
        1 if unavailable == "wait-timeout" else 0
    )
    classifier.classify.assert_not_called()
    classifier.classify_windows.assert_not_called()
    assert semaphore._value == 0


@pytest.mark.parametrize("flag", [False, True])
@pytest.mark.parametrize("unavailable", ["absent", "wait-timeout"])
async def test_search_floor_omits_unavailable_results(
    client: httpx.AsyncClient, flag: bool, unavailable: str
) -> None:
    classifier = _classifier(0.0)
    if unavailable == "wait-timeout":
        app.state.classifier = classifier
        app.state.classification_semaphore = asyncio.Semaphore(0)
    response = await client.post(
        "/search", json={"query": "gardening", "promptguard_fail_closed": flag}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["results"] == []
    assert body["omitted_by_reason"] == {"promptguard_unavailable": 1}
    assert body["promptguard_unavailable"] is True
    assert body["effective_promptguard_fail_closed"] is True
    assert body["effective_promptguard_threshold"] == 0.5
    assert app.state.search_metrics.classification_wait_timeouts == (
        1 if unavailable == "wait-timeout" else 0
    )
    classifier.classify.assert_not_called()
    classifier.classify_windows.assert_not_called()


@pytest.mark.parametrize("flag", [False, True])
@pytest.mark.parametrize("route", ["/retrieve", "/search"])
async def test_default_operator_settings_preserve_the_callers_policy(
    client: httpx.AsyncClient, route: str, flag: bool
) -> None:
    _operate()
    request: dict[str, object] = {"promptguard_fail_closed": flag}
    request.update({"url": _URL} if route == "/retrieve" else {"query": "gardening"})
    response = await client.post(route, json=request)
    assert response.status_code == 200
    body = response.json()
    assert body["effective_promptguard_fail_closed"] is flag
    if route == "/retrieve":
        assert body["effective_promptguard_threshold"] == 0.85
        assert body["promptguard_state"] == (
            "unavailable_blocked" if flag else "unavailable_allowed"
        )
    else:
        assert len(body["results"]) == (0 if flag else 1)
        if not flag:
            assert body["results"][0]["suspicious"] is True
            assert body["unscanned_results"] == 1


@pytest.mark.parametrize(
    ("trust_list", "state"),
    [
        ("trusted_domains", "skipped_trusted"),
        ("verified_domains", "unavailable_allowed"),
    ],
)
@pytest.mark.parametrize("unavailable", ["absent", "wait-timeout"])
async def test_trust_exemptions_are_not_overridden_by_the_floor(
    client: httpx.AsyncClient, trust_list: str, state: str, unavailable: str
) -> None:
    granted = ("example.com",)
    _operate(
        floor=True,
        threshold=0.5,
        ceiling=0.5,
        trusted=granted if trust_list == "trusted_domains" else (),
        verified=granted if trust_list == "verified_domains" else (),
    )
    classifier = _classifier(0.7)
    if unavailable == "wait-timeout":
        app.state.classifier = classifier
        app.state.classification_semaphore = asyncio.Semaphore(0)
    response = await client.post(
        "/retrieve",
        json={
            "url": _URL,
            "promptguard_fail_closed": False,
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["promptguard_state"] == state
    assert body["injection_detected"] is False
    assert "gardening" in body["body"]
    assert body["effective_promptguard_fail_closed"] is True
    assert body["effective_promptguard_threshold"] == 0.5
    classifier.classify.assert_not_called()
    classifier.classify_windows.assert_not_called()
    assert app.state.retrieve_metrics.classification_wait_timeouts == (
        1 if unavailable == "wait-timeout" and trust_list == "verified_domains" else 0
    )


async def test_extract_takes_the_operator_threshold_like_the_fetch_routes(
    client: httpx.AsyncClient,
) -> None:
    classifier = _classifier(0.7)
    app.state.classifier = classifier
    retrieve = await client.post(
        "/retrieve", json={"url": _URL, "promptguard_threshold": 1.0}
    )
    assert retrieve.status_code == 200
    assert retrieve.json()["injection_detected"] is True
    assert retrieve.json()["promptguard_state"] == "scanned"
    assert retrieve.json()["effective_promptguard_threshold"] == 0.5

    search = await client.post("/search", json={"query": "gardening"})
    assert search.status_code == 200
    assert search.json()["omitted_by_reason"] == {"injection_detected": 1}
    assert search.json()["effective_promptguard_fail_closed"] is True
    assert search.json()["effective_promptguard_threshold"] == 0.5

    extract = await client.post(
        "/extract",
        files={"file": ("article.txt", b"A calm article.", "text/plain")},
        data={"filename": "article.txt"},
    )
    assert extract.status_code == 200
    # No request inputs: the operator threshold (0.5), not the raw 0.95 config.
    assert extract.json()["injection_detected"] is True
    assert not any(key.startswith("effective_") for key in extract.json())
    assert classifier.classify_windows.call_count == 3


@pytest.mark.parametrize("floor", [False, True])
async def test_extract_stays_fail_closed_without_any_policy_fields(
    client: httpx.AsyncClient, floor: bool
) -> None:
    _operate(floor=floor)
    response = await client.post(
        "/extract",
        files={"file": ("article.txt", b"A calm article.", "text/plain")},
        data={"filename": "article.txt"},
    )
    assert response.status_code == 200
    assert response.json()["promptguard_state"] == "unavailable_blocked"
    assert not any(key.startswith("effective_") for key in response.json())


@pytest.mark.parametrize("bound", ["floor", "ceiling"])
async def test_cache_fingerprint_uses_effective_values_and_never_serves_weaker_policy(
    client: httpx.AsyncClient, bound: str
) -> None:
    storage = FakeStorage()
    app.state.cache = ContentCache(storage=storage)
    _operate()
    if bound == "ceiling":
        app.state.classifier = _classifier(0.7)
    request = {
        "url": _URL,
        "promptguard_fail_closed": False,
        "promptguard_threshold": 1.0,
    }
    with patch(
        "pipeline.orchestrator.cache_policy_fingerprint",
        wraps=cache_policy_fingerprint,
    ) as fingerprint:
        warm = await client.post("/retrieve", json=request)
        assert warm.status_code == 200
        assert warm.json()["cache_hit"] is False
        assert warm.json()["injection_detected"] is False
        assert len(storage.entries) == 1
        _operate(floor=bound == "floor", ceiling=0.5 if bound == "ceiling" else 1.0)
        guarded = await client.post("/retrieve", json=request)
    assert guarded.status_code == 200
    body = guarded.json()
    assert body["cache_hit"] is False
    assert body["injection_detected"] is True
    assert fingerprint.call_count == 2
    before, after = (call.kwargs for call in fingerprint.call_args_list)
    assert before["promptguard_fail_closed"] is False
    assert before["promptguard_threshold"] == 1.0
    assert after["promptguard_fail_closed"] == body["effective_promptguard_fail_closed"]
    assert after["promptguard_threshold"] == body["effective_promptguard_threshold"]
    assert cache_policy_fingerprint(**before) != cache_policy_fingerprint(**after)
    assert storage.set_calls == 1


@pytest.mark.parametrize("stored_fields", ["defaults", "absent", "stale"])
async def test_cache_hits_are_stamped_after_reading_even_for_pre_upgrade_entries(
    client: httpx.AsyncClient, stored_fields: str
) -> None:
    storage = FakeStorage()
    app.state.cache = ContentCache(storage=storage)
    classifier = _classifier(0.1)
    app.state.classifier = classifier
    request = {
        "url": _URL,
        "promptguard_fail_closed": False,
        "promptguard_threshold": 1.0,
    }
    miss = await client.post("/retrieve", json=request)
    assert miss.status_code == 200
    assert miss.json()["cache_hit"] is False
    (key,) = storage.entries
    cached: dict[str, Any] = json.loads(storage.entries[key][0])
    # The pipeline caches before the handler stamps; those defaults are not evidence.
    assert cached["effective_promptguard_threshold"] == 0.85
    if stored_fields == "absent":
        del cached["effective_promptguard_fail_closed"]
        del cached["effective_promptguard_threshold"]
    elif stored_fields == "stale":
        cached["effective_promptguard_fail_closed"] = False
        cached["effective_promptguard_threshold"] = 0.99
    await storage.set(key, json.dumps(cached), ttl_seconds=3600)
    with patch(
        "pipeline.orchestrator.fetch_url", side_effect=AssertionError("cache hit")
    ):
        hit = await client.post("/retrieve", json=request)
        equivalent = await client.post(
            "/retrieve",
            json=request
            | {"promptguard_fail_closed": True, "promptguard_threshold": 0.5},
        )
    for response in (hit, equivalent):
        assert response.status_code == 200
        assert response.json()["cache_hit"] is True
        assert response.json()["effective_promptguard_fail_closed"] is True
        assert response.json()["effective_promptguard_threshold"] == 0.5
        assert response.json()["body"] == miss.json()["body"]
    classifier.classify_windows.assert_called_once()
    assert storage.entries[key][0] == json.dumps(cached).encode()


@pytest.mark.parametrize(
    ("route", "pipeline", "body", "code"),
    [
        ("/retrieve", "run_retrieve_pipeline", {"url": _URL}, "invalid_url"),
        (
            "/search",
            "run_search_pipeline",
            {"query": "gardening"},
            "search_unavailable",
        ),
    ],
)
async def test_pipeline_refusals_carry_no_effective_policy_fields(
    client: httpx.AsyncClient,
    route: str,
    pipeline: str,
    body: dict[str, str],
    code: str,
) -> None:
    with patch(
        f"retrieval_app.{pipeline}",
        side_effect=PipelineError(error=code, reason="refused", request_id="request"),
    ):
        response = await client.post(route, json=body)
    assert response.status_code == 422
    assert response.json() == {
        "error": code,
        "reason": "refused",
        "request_id": "request",
    }


def test_effective_field_defaults_and_scanning_scope_are_pinned() -> None:
    for model, names in (
        (
            RetrievedContent,
            {"effective_promptguard_fail_closed", "effective_promptguard_threshold"},
        ),
        (
            SearchResponse,
            {"effective_promptguard_fail_closed", "effective_promptguard_threshold"},
        ),
        (ExtractedContent, set[str]()),
    ):
        assert {
            key for key in model.model_fields if key.startswith("effective_")
        } == names
        for name in names:
            field = model.model_fields[name]
            assert field.default == (0.85 if name.endswith("threshold") else True)
            description = field.description or ""
            assert "not whether" in description
            assert "trusted_tier" in description
            assert "VERIFIED" in description


@pytest.mark.parametrize("model", [RetrieveRequest, SearchRequest])
@pytest.mark.parametrize("threshold", [None, 0.0, 0.5, 1.0])
def test_nullable_request_threshold_accepts_bounds(
    model: type[RetrieveRequest] | type[SearchRequest], threshold: float | None
) -> None:
    body = {"url": _URL} if model is RetrieveRequest else {"query": "gardening"}
    request = model.model_validate(body | {"promptguard_threshold": threshold})
    assert request.promptguard_threshold == threshold
    assert model.model_validate(body).promptguard_threshold is None


@pytest.mark.parametrize("model", [RetrieveRequest, SearchRequest])
@pytest.mark.parametrize("threshold", [-0.1, 1.7, "abc", float("nan"), float("inf")])
def test_request_threshold_rejects_invalid_values(
    model: type[RetrieveRequest] | type[SearchRequest], threshold: object
) -> None:
    body = {"url": _URL} if model is RetrieveRequest else {"query": "gardening"}
    with pytest.raises(ValidationError):
        model.model_validate(body | {"promptguard_threshold": threshold})


@pytest.mark.parametrize("route", ["/retrieve", "/search"])
@pytest.mark.parametrize(
    "requested",
    [
        {},
        {"promptguard_threshold": None},
        {"promptguard_threshold": 0.85},
        {"promptguard_threshold": 0.0},
    ],
)
@pytest.mark.parametrize(("default", "ceiling"), [(0.5, 1.0), (0.85, 0.5)])
async def test_both_routes_classify_at_resolved_default_then_ceiling(
    client: httpx.AsyncClient,
    route: str,
    requested: dict[str, float | None],
    default: float,
    ceiling: float,
) -> None:
    # This intentionally disagrees: handlers must use the boot-validated state.
    app.state.config["promptguard_threshold"] = 1.0
    _operate(threshold=default, ceiling=ceiling)
    app.state.classifier = _classifier(0.6)
    value = requested.get("promptguard_threshold")
    expected = min(default if value is None else value, ceiling)
    body = {"url": _URL} if route == "/retrieve" else {"query": "gardening"}
    with (
        patch(
            "pipeline.orchestrator.run_promptguard", wraps=orchestrator.run_promptguard
        ) as scan,
        patch(
            "pipeline.orchestrator.cache_policy_fingerprint",
            wraps=cache_policy_fingerprint,
        ) as fingerprint,
    ):
        response = await client.post(route, json=body | requested)
    assert response.status_code == 200
    result = response.json()
    assert result["effective_promptguard_threshold"] == expected
    assert scan.call_count == 1
    assert scan.call_args.kwargs["threshold"] == expected
    if route == "/retrieve":
        assert result["injection_detected"] is (expected < 0.6)
        fingerprint.assert_called_once()
        assert fingerprint.call_args.kwargs["promptguard_threshold"] == expected
    else:
        assert len(result["results"]) == (0 if expected < 0.6 else 1)
        assert result["omitted_by_reason"] == (
            {"injection_detected": 1} if expected < 0.6 else {}
        )


async def test_null_explicit_default_and_ceiling_use_expected_cache_keys(
    client: httpx.AsyncClient,
) -> None:
    storage = FakeStorage()
    app.state.cache = ContentCache(storage=storage)
    app.state.classifier = _classifier(0.1)
    _operate(threshold=0.5)
    fingerprints: list[str] = []
    with patch(
        "pipeline.orchestrator.cache_policy_fingerprint", wraps=cache_policy_fingerprint
    ) as fingerprint:
        for ceiling in (1.0, 0.25):
            _operate(threshold=0.5, ceiling=ceiling)
            effective = min(0.5, ceiling)
            for index, requested in enumerate((None, 0.5, effective)):
                response = await client.post(
                    "/retrieve", json={"url": _URL, "promptguard_threshold": requested}
                )
                assert response.status_code == 200
                assert response.json()["cache_hit"] is (index != 0)
                assert response.json()["effective_promptguard_threshold"] == effective
                kwargs = fingerprint.call_args.kwargs
                assert kwargs["promptguard_threshold"] == effective
                fingerprints.append(cache_policy_fingerprint(**kwargs))
    assert len(storage.entries) == 2
    assert len(set(fingerprints[:3])) == len(set(fingerprints[3:])) == 1
    assert fingerprints[0] != fingerprints[3]
    assert storage.set_calls == 2


@pytest.mark.parametrize("request_threshold", [None, 0.0, 1.0])
async def test_retrieve_pipeline_uses_only_the_resolved_threshold_keyword(
    client: httpx.AsyncClient, request_threshold: float | None
) -> None:
    with patch(
        "pipeline.orchestrator.cache_policy_fingerprint",
        wraps=cache_policy_fingerprint,
    ) as fingerprint:
        content = await orchestrator.run_retrieve_pipeline(
            RetrieveRequest(url=_URL, promptguard_threshold=request_threshold),
            policy=EffectivePolicy(
                fail_closed=True,
                threshold=0.5,
                trusted_domains=(),
                verified_domains=(),
                blocked_domains=(),
            ),
            classifier=_classifier(0.6),
            cache=None,
            config=app.state.config,
            sanitizer_revision=app.state.sanitizer_revision,
            settings=app.state.retrieve_settings,
            retrieve_metrics=app.state.retrieve_metrics,
            classification_semaphore=app.state.classification_semaphore,
            extraction_settings=app.state.extraction_settings,
            admission=app.state.retrieve_admission,
        )
    assert content.injection_detected is True
    assert fingerprint.call_args.kwargs["promptguard_threshold"] == 0.5


# -- Caller trust lists never grant a tier (policy-core US-003) ----------------


async def test_an_ungranted_trusted_entry_is_classified_and_reported(
    client: httpx.AsyncClient,
) -> None:
    _operate()
    classifier = _classifier(0.9)
    app.state.classifier = classifier
    response = await client.post(
        "/retrieve", json={"url": _URL, "trusted_domains": ["example.com"]}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["promptguard_state"] == "scanned"
    assert body["trust_tier"] != "trusted"
    assert body["injection_detected"] is True
    assert body["ignored_policy_inputs"] == ["trusted_not_granted"]
    classifier.classify_windows.assert_called()


async def test_an_ungranted_verified_entry_is_quarantined_when_unavailable(
    client: httpx.AsyncClient,
) -> None:
    _operate()
    response = await client.post(
        "/retrieve", json={"url": _URL, "verified_domains": ["example.com"]}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["promptguard_state"] == "unavailable_blocked"
    assert body["injection_detected"] is True
    assert "gardening" not in body["body"]
    assert body["ignored_policy_inputs"] == ["verified_not_granted"]


@pytest.mark.parametrize("lists", [{}, {"trusted_domains": ["other.example"]}])
async def test_an_operator_granted_host_is_trusted_whatever_the_request_lists(
    client: httpx.AsyncClient, lists: dict[str, list[str]]
) -> None:
    _operate(trusted=("example.com",))
    classifier = _classifier(0.9)
    app.state.classifier = classifier
    response = await client.post("/retrieve", json={"url": _URL, **lists})
    assert response.status_code == 200
    body = response.json()
    assert body["trust_tier"] == "trusted"
    assert body["promptguard_state"] == "skipped_trusted"
    classifier.classify_windows.assert_not_called()


async def test_a_caller_can_still_block_an_operator_trusted_host(
    client: httpx.AsyncClient,
) -> None:
    _operate(trusted=("example.com",))
    with (
        patch("pipeline.orchestrator.validate_url", new=url_validator.validate_url),
        patch("url_validator.socket.getaddrinfo") as dns,
    ):
        response = await client.post(
            "/retrieve", json={"url": _URL, "blocked_domains": ["example.com"]}
        )
    dns.assert_not_called()
    assert response.status_code == 422
    assert response.json()["error"] == "blocked_domain"


async def test_ignored_widening_values_do_not_move_the_cache_fingerprint(
    client: httpx.AsyncClient,
) -> None:
    _operate(floor=True, ceiling=0.5)
    with patch(
        "pipeline.orchestrator.cache_policy_fingerprint",
        wraps=cache_policy_fingerprint,
    ) as fingerprint:
        for extra in (
            {},
            {"trusted_domains": ["example.com"]},
            {"verified_domains": ["example.com"], "promptguard_fail_closed": False},
            {"promptguard_threshold": 1.0},
        ):
            assert (
                await client.post("/retrieve", json={"url": _URL, **extra})
            ).status_code == 200
        _operate(floor=True, ceiling=0.5, trusted=("example.com",))
        assert (await client.post("/retrieve", json={"url": _URL})).status_code == 200
    keys = [cache_policy_fingerprint(**c.kwargs) for c in fingerprint.call_args_list]
    assert len(set(keys[:4])) == 1
    assert keys[4] != keys[0]


async def test_cache_hits_are_stamped_with_this_requests_ignored_inputs(
    client: httpx.AsyncClient,
) -> None:
    _operate()
    app.state.cache = ContentCache(storage=FakeStorage())
    app.state.classifier = _classifier(0.0)
    warm = await client.post("/retrieve", json={"url": _URL})
    assert warm.json()["ignored_policy_inputs"] == []
    hit = await client.post(
        "/retrieve", json={"url": _URL, "trusted_domains": ["example.com"]}
    )
    assert hit.json()["cache_hit"] is True
    assert hit.json()["ignored_policy_inputs"] == ["trusted_not_granted"]


async def test_the_orchestrator_takes_policy_from_the_parameter_not_the_request(
    client: httpx.AsyncClient,
) -> None:
    classifier = _classifier(0.6)
    # The request claims everything; the policy grants nothing and runs at 0.5.
    request = RetrieveRequest(
        url=_URL,
        trusted_domains=["example.com"],
        verified_domains=["example.com"],
        promptguard_fail_closed=False,
        promptguard_threshold=1.0,
    )
    policy = EffectivePolicy(
        fail_closed=True,
        threshold=0.5,
        trusted_domains=(),
        verified_domains=(),
        blocked_domains=(),
    )
    with patch(
        "pipeline.orchestrator.cache_policy_fingerprint",
        wraps=cache_policy_fingerprint,
    ) as fingerprint:
        content = await orchestrator.run_retrieve_pipeline(
            request,
            policy=policy,
            classifier=classifier,
            cache=None,
            config=app.state.config,
            sanitizer_revision=app.state.sanitizer_revision,
            settings=app.state.retrieve_settings,
            retrieve_metrics=app.state.retrieve_metrics,
            classification_semaphore=app.state.classification_semaphore,
            extraction_settings=app.state.extraction_settings,
            admission=app.state.retrieve_admission,
        )
    assert content.trust_tier != "trusted"
    assert content.promptguard_state == "scanned"
    assert content.injection_detected is True
    kwargs = fingerprint.call_args.kwargs
    assert kwargs["trusted_domains"] == []
    assert kwargs["verified_domains"] == []
    assert kwargs["promptguard_fail_closed"] is True
    assert kwargs["promptguard_threshold"] == 0.5


# -- US-004: /search and /extract read the same resolved policy --------------


async def test_search_floor_overrides_a_loosening_request_and_says_so(
    client: httpx.AsyncClient,
) -> None:
    _operate(floor=True)
    response = await client.post(
        "/search", json={"query": "gardening", "promptguard_fail_closed": False}
    )
    body = response.json()
    assert response.status_code == 200
    assert body["results"] == []
    assert body["omitted_by_reason"] == {"promptguard_unavailable": 1}
    assert body["effective_promptguard_fail_closed"] is True
    assert body["ignored_policy_inputs"] == ["fail_closed_floor"]


async def test_search_threshold_above_the_ceiling_is_classified_at_the_ceiling(
    client: httpx.AsyncClient,
) -> None:
    _operate(threshold=0.5, ceiling=0.5)
    app.state.classifier = _classifier(0.7)
    response = await client.post(
        "/search", json={"query": "gardening", "promptguard_threshold": 1.0}
    )
    body = response.json()
    assert response.status_code == 200
    assert body["omitted_by_reason"] == {"injection_detected": 1}
    assert body["effective_promptguard_threshold"] == 0.5
    assert body["ignored_policy_inputs"] == ["threshold_ceiling"]


async def test_search_with_nothing_loosened_ignores_nothing(
    client: httpx.AsyncClient,
) -> None:
    _operate()
    response = await client.post("/search", json={"query": "gardening"})
    assert response.json()["ignored_policy_inputs"] == []


async def test_run_search_pipeline_receives_the_effective_policy(
    client: httpx.AsyncClient,
) -> None:
    _operate(floor=True, threshold=0.5, ceiling=0.5, trusted=("example.com",))
    with patch(
        "retrieval_app.run_search_pipeline", wraps=orchestrator.run_search_pipeline
    ) as pipeline:
        response = await client.post(
            "/search",
            json={
                "query": "gardening",
                "promptguard_fail_closed": False,
                "promptguard_threshold": 1.0,
            },
        )
    assert response.status_code == 200
    kwargs = pipeline.call_args.kwargs
    assert "promptguard_threshold" not in kwargs
    policy = kwargs["policy"]
    assert isinstance(policy, EffectivePolicy)
    assert (policy.fail_closed, policy.threshold) == (True, 0.5)
    assert policy.ignored == ("fail_closed_floor", "threshold_ceiling")


async def test_extract_uses_the_operator_threshold_untrusted_and_fail_closed(
    client: httpx.AsyncClient,
) -> None:
    _operate(threshold=0.6, ceiling=1.0, trusted=("example.com",))
    classifier = _classifier(0.7)
    app.state.classifier = classifier
    with patch(
        "pipeline.orchestrator.run_promptguard", wraps=orchestrator.run_promptguard
    ) as scan:
        response = await client.post(
            "/extract",
            files={"file": ("article.txt", b"A calm article.", "text/plain")},
            data={"filename": "article.txt"},
        )
    assert response.status_code == 200
    assert response.json()["injection_detected"] is True
    assert response.json()["trust_tier"] == "untrusted"
    assert {call.kwargs["threshold"] for call in scan.call_args_list} == {0.6}
    assert {call.kwargs["fail_closed"] for call in scan.call_args_list} == {True}


async def test_an_invalid_configured_threshold_still_refuses_extract_per_request(
    client: httpx.AsyncClient,
) -> None:
    app.state.promptguard_threshold_valid = False
    classifier = _classifier(0.0)
    app.state.classifier = classifier
    response = await client.post(
        "/extract",
        files={"file": ("article.txt", b"A calm article.", "text/plain")},
        data={"filename": "article.txt"},
    )
    assert response.status_code != 200
    assert response.json()["error"] == "unsupported_format"
    classifier.classify_windows.assert_not_called()


# -- US-006: /metrics counts each ignored widening attempt -------------------

_EVERY_WIDENING_VALUE: dict[str, Any] = {
    "promptguard_fail_closed": False,
    "promptguard_threshold": 1.0,
    "trusted_domains": ["example.com"],
    "verified_domains": ["example.com"],
}


def _ignored_counts() -> dict[str, int]:
    policy_metrics: PolicyMetrics = app.state.policy_metrics
    return dict(policy_metrics.ignored)


def _counts(**moved: int) -> dict[str, int]:
    return dict.fromkeys(IGNORED_TOKENS, 0) | moved


async def test_fresh_retrieve_counts_each_ignored_token_once_per_request(
    client: httpx.AsyncClient,
) -> None:
    _operate(floor=True, threshold=0.5, ceiling=0.5)
    app.state.classifier = _classifier(0.0)
    assert _ignored_counts() == _counts()

    response = await client.post(
        "/retrieve", json={"url": _URL, **_EVERY_WIDENING_VALUE}
    )
    assert response.status_code == 200
    assert response.json()["cache_hit"] is False
    assert response.json()["ignored_policy_inputs"] == list(IGNORED_TOKENS)
    assert _ignored_counts() == dict.fromkeys(IGNORED_TOKENS, 1)

    # Several entries in one list are still one request, one increment.
    response = await client.post(
        "/retrieve",
        json={"url": _URL, "trusted_domains": ["example.com", "other.example"]},
    )
    assert response.status_code == 200
    assert _ignored_counts() == _counts(
        fail_closed_floor=1,
        threshold_ceiling=1,
        trusted_not_granted=2,
        verified_not_granted=1,
    )

    # A request that loosens nothing moves nothing.
    assert (await client.post("/retrieve", json={"url": _URL})).status_code == 200
    assert _ignored_counts()["trusted_not_granted"] == 2


async def test_retrieve_cache_hits_count_their_own_ignored_tokens(
    client: httpx.AsyncClient,
) -> None:
    _operate(floor=True, threshold=0.5, ceiling=0.5)
    app.state.cache = ContentCache(storage=FakeStorage())
    app.state.classifier = _classifier(0.0)
    warm = await client.post("/retrieve", json={"url": _URL})
    assert warm.json()["cache_hit"] is False
    assert _ignored_counts() == _counts()

    hit = await client.post("/retrieve", json={"url": _URL, **_EVERY_WIDENING_VALUE})
    assert hit.json()["cache_hit"] is True
    assert hit.json()["ignored_policy_inputs"] == list(IGNORED_TOKENS)
    assert _ignored_counts() == dict.fromkeys(IGNORED_TOKENS, 1)

    hit = await client.post(
        "/retrieve", json={"url": _URL, "verified_domains": ["example.com"]}
    )
    assert hit.json()["cache_hit"] is True
    assert _ignored_counts()["verified_not_granted"] == 2
    assert _ignored_counts()["trusted_not_granted"] == 1


async def test_a_refused_retrieve_counts_nothing(client: httpx.AsyncClient) -> None:
    _operate(floor=True, threshold=0.5, ceiling=0.5)
    with (
        patch("pipeline.orchestrator.validate_url", new=url_validator.validate_url),
        patch("url_validator.socket.getaddrinfo"),
    ):
        response = await client.post(
            "/retrieve",
            json={
                "url": _URL,
                "blocked_domains": ["example.com"],
                **_EVERY_WIDENING_VALUE,
            },
        )
    assert response.status_code == 422
    assert _ignored_counts() == _counts()


async def test_search_counts_only_the_floor_and_ceiling_tokens(
    client: httpx.AsyncClient,
) -> None:
    _operate(floor=True, threshold=0.5, ceiling=0.5)
    response = await client.post(
        "/search",
        json={
            "query": "gardening",
            "promptguard_fail_closed": False,
            "promptguard_threshold": 1.0,
        },
    )
    assert response.status_code == 200
    assert response.json()["ignored_policy_inputs"] == [
        "fail_closed_floor",
        "threshold_ceiling",
    ]
    assert _ignored_counts() == _counts(fail_closed_floor=1, threshold_ceiling=1)

    response = await client.post(
        "/search", json={"query": "gardening", "promptguard_fail_closed": False}
    )
    assert response.status_code == 200
    assert _ignored_counts() == _counts(fail_closed_floor=2, threshold_ceiling=1)


async def test_extract_never_moves_the_ignored_counters(
    client: httpx.AsyncClient,
) -> None:
    _operate(floor=True, threshold=0.5, ceiling=0.5)
    app.state.classifier = _classifier(0.0)
    response = await client.post(
        "/extract",
        files={"file": ("article.txt", b"A calm article.", "text/plain")},
        data={"filename": "article.txt"},
    )
    assert response.status_code == 200
    assert _ignored_counts() == _counts()


# -- per-route enforcement mode (signals-only US-001) --------------------------

_EXTRACT_UPLOAD = {"file": ("article.txt", b"A calm article.", "text/plain")}


def _operate_mode(route: Route, mode: Enforcement) -> None:
    """Set one route's operator enforcement; the others stay ``enforce``."""
    modes: dict[Route, Enforcement] = dict.fromkeys(ROUTES, "enforce")
    modes[route] = mode
    app.state.operator_policy = OperatorPolicy(route_enforcement=modes)


async def _post(
    client: httpx.AsyncClient, route: Route, *, require: bool | None = None
) -> httpx.Response:
    if route == "extract":
        data: dict[str, str] = {"filename": "article.txt"}
        if require is not None:
            data["require_enforcement"] = "true" if require else "false"
        return await client.post("/extract", files=_EXTRACT_UPLOAD, data=data)
    body: dict[str, object] = (
        {"url": _URL} if route == "retrieve" else {"query": "gardening"}
    )
    if require is not None:
        body["require_enforcement"] = require
    return await client.post(f"/{route}", json=body)


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("require", [None, False, True])
async def test_every_route_stamps_enforce_when_the_operator_left_it_enforcing(
    client: httpx.AsyncClient, route: Route, require: bool | None
) -> None:
    _operate_mode(route, "enforce")
    app.state.classifier = _classifier(0.0)
    response = await _post(client, route, require=require)
    assert response.status_code == 200
    assert response.json()["enforcement"] == "enforce"


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize(
    ("require", "expected"),
    [(None, "signals_only"), (False, "signals_only"), (True, "enforce")],
)
async def test_signals_only_is_served_only_when_the_request_did_not_require_enforcement(
    client: httpx.AsyncClient, route: Route, require: bool | None, expected: str
) -> None:
    _operate_mode(route, "signals_only")
    app.state.classifier = _classifier(0.0)
    response = await _post(client, route, require=require)
    assert response.status_code == 200
    assert response.json()["enforcement"] == expected


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("mode", ["enforce", "signals_only"])
async def test_served_flagged_counts_only_flagged_results_served_signals_only(
    client: httpx.AsyncClient, route: Route, mode: Enforcement
) -> None:
    _operate_mode(route, mode)
    app.state.classifier = _classifier(0.99)
    policy_metrics: PolicyMetrics = app.state.policy_metrics
    assert policy_metrics.served_flagged == dict.fromkeys(ROUTES, 0)

    response = await _post(client, route)
    assert response.status_code == 200
    expected = dict.fromkeys(ROUTES, 0)
    if mode == "signals_only":
        expected[route] = 1
    assert policy_metrics.served_flagged == expected

    # `require_enforcement` narrows the route back: nothing is served flagged.
    again = await _post(client, route, require=True)
    assert again.status_code == 200
    assert policy_metrics.served_flagged == expected

    wire = (await client.get("/metrics")).json()
    assert wire["policy"]["served_flagged"] == expected


async def test_a_clean_signals_only_response_counts_nothing(
    client: httpx.AsyncClient,
) -> None:
    for route in ROUTES:
        _operate_mode(route, "signals_only")
        app.state.classifier = _classifier(0.0)
        assert (await _post(client, route)).status_code == 200
    policy_metrics: PolicyMetrics = app.state.policy_metrics
    assert policy_metrics.served_flagged == dict.fromkeys(ROUTES, 0)


@pytest.mark.parametrize("other", ["search", "extract"])
async def test_one_routes_signals_only_does_not_reach_another_route(
    client: httpx.AsyncClient, other: Route
) -> None:
    _operate_mode(other, "signals_only")
    app.state.classifier = _classifier(0.0)
    response = await _post(client, "retrieve")
    assert response.json()["enforcement"] == "enforce"


async def test_retrieve_cache_hits_are_stamped_with_this_requests_enforcement(
    client: httpx.AsyncClient,
) -> None:
    _operate_mode("retrieve", "signals_only")
    app.state.cache = ContentCache(storage=FakeStorage())
    app.state.classifier = _classifier(0.0)
    warm = await _post(client, "retrieve")
    assert warm.json()["cache_hit"] is False
    assert warm.json()["enforcement"] == "signals_only"
    hit = await _post(client, "retrieve", require=True)
    assert hit.json()["cache_hit"] is True
    assert hit.json()["enforcement"] == "enforce"
    again = await _post(client, "retrieve")
    assert again.json()["cache_hit"] is True
    assert again.json()["enforcement"] == "signals_only"


@pytest.mark.parametrize("route", ["retrieve", "search"])
async def test_require_enforcement_rejects_a_non_boolean(
    client: httpx.AsyncClient, route: Route
) -> None:
    body: dict[str, object] = (
        {"url": _URL} if route == "retrieve" else {"query": "gardening"}
    )
    body["require_enforcement"] = "signals_only"
    response = await client.post(f"/{route}", json=body)
    assert response.status_code == 422
