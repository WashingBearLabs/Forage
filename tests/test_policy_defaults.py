"""The shipped defaults enforce (`policy-core` US-005).

Every test here boots the *unmodified* ``config.yaml`` through the real
lifespan (or uses the lifespan-free module-level fallback) and sends the four
former widening requests. The permissive path is reachable only through an
explicit overlay, which the last test pins.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from copy import deepcopy
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest
import yaml

import retrieval_app
from pipeline.policy_core import OperatorPolicy
from pipeline.retrieve_limits import (
    PROMPTGUARD_FAIL_CLOSED_FLOOR,
    PROMPTGUARD_THRESHOLD_CEILING,
)
from pipeline.search_providers.base import ProviderSearchResult
from pipeline.stage5_url_audit import FetchResult
from retrieval_app import app
from tests.fakes import FakeSearchProvider

_URL = "https://example.com/article"
_PAGE = b"<html><body><p>A calm article about gardening.</p></body></html>"
_REPO_ROOT = Path(__file__).resolve().parent.parent

_WIDENINGS: list[tuple[dict[str, Any], str]] = [
    ({"promptguard_fail_closed": False}, "fail_closed_floor"),
    ({"promptguard_threshold": 1.0}, "threshold_ceiling"),
    ({"trusted_domains": ["example.com"]}, "trusted_not_granted"),
    ({"verified_domains": ["example.com"]}, "verified_not_granted"),
]


def _shipped(name: str) -> dict[str, Any]:
    return yaml.safe_load((_REPO_ROOT / name).read_text(encoding="utf-8"))


def _fetched() -> Any:
    return patch(
        "pipeline.orchestrator.fetch_url",
        return_value=FetchResult(
            final_url=_URL,
            content_type="text/html",
            response_body=_PAGE,
            status_code=200,
        ),
    )


def _resolved() -> Any:
    return patch(
        "pipeline.orchestrator.validate_url",
        return_value=("93.184.216.34", "example.com"),
    )


@pytest.fixture
async def booted(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[httpx.AsyncClient, None]:
    """The real lifespan on the unmodified ``config.yaml``, with no weights."""
    import tests.test_app as t

    await t._boot_quietly(monkeypatch)
    monkeypatch.setattr(
        retrieval_app, "_load_config", lambda: deepcopy(t._baked_config())
    )
    monkeypatch.delenv(retrieval_app.CONFIG_OVERLAY_ENV_VAR, raising=False)
    async with t._running_app() as live:
        monkeypatch.setattr(
            app.state,
            "search_providers",
            [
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
        )
        with _resolved(), _fetched():
            yield live


def test_both_shipped_files_enforce_and_carry_no_ceiling() -> None:
    for name in ("config.yaml", "bench/config.yaml"):
        shipped = _shipped(name)
        assert shipped["promptguard_fail_closed_floor"] is True
        assert "promptguard_threshold_ceiling" not in shipped
        assert shipped["policy"] == {
            "trusted_domains": [],
            "verified_domains": [],
            "routes": {
                route: {"enforcement": "enforce"}
                for route in ("retrieve", "search", "extract")
            },
        }
    assert PROMPTGUARD_FAIL_CLOSED_FLOOR is True
    assert (
        _shipped("config.yaml")["promptguard_threshold"]
        == PROMPTGUARD_THRESHOLD_CEILING
    )


async def test_the_unmodified_config_boots_an_enforcing_operator_policy(
    booted: httpx.AsyncClient,
) -> None:
    operator = app.state.operator_policy
    assert operator.fail_closed_floor is True
    assert operator.threshold == operator.threshold_ceiling == 0.85
    assert operator.trusted_domains == operator.verified_domains == ()


@pytest.mark.parametrize(("widening", "token"), _WIDENINGS)
async def test_each_former_widening_request_is_ignored_and_counted_on_retrieve(
    booted: httpx.AsyncClient, widening: dict[str, Any], token: str
) -> None:
    response = await booted.post("/retrieve", json={"url": _URL, **widening})
    assert response.status_code == 200
    body = response.json()
    assert token in body["ignored_policy_inputs"]
    assert body["effective_promptguard_fail_closed"] is True
    assert body["effective_promptguard_threshold"] == 0.85
    assert body["trust_tier"] == "standard"


async def test_a_classifier_unavailable_retrieve_is_quarantined(
    booted: httpx.AsyncClient,
) -> None:
    response = await booted.post(
        "/retrieve", json={"url": _URL, "promptguard_fail_closed": False}
    )
    body = response.json()
    assert response.status_code == 200
    assert body["promptguard_state"] == "unavailable_blocked"
    assert body["injection_detected"] is True
    assert "gardening" not in body["body"]


@pytest.mark.parametrize(("widening", "token"), _WIDENINGS[:2])
async def test_a_classifier_unavailable_search_omits_every_result(
    booted: httpx.AsyncClient, widening: dict[str, Any], token: str
) -> None:
    response = await booted.post("/search", json={"query": "gardening", **widening})
    body = response.json()
    assert response.status_code == 200
    assert body["results"] == []
    assert body["omitted_by_reason"] == {"promptguard_unavailable": 1}
    assert body["promptguard_unavailable"] is True
    assert token in body["ignored_policy_inputs"]


def test_the_lifespan_free_fallback_enforces_too() -> None:
    operator = retrieval_app.app.state.operator_policy
    assert isinstance(operator, OperatorPolicy)
    assert operator.fail_closed_floor is True
    assert operator.threshold == operator.threshold_ceiling == 0.85
    settings = retrieval_app.app.state.retrieve_settings
    assert settings.promptguard_fail_closed_floor is True
    assert settings.promptguard_threshold_ceiling == 0.85


async def test_an_overlay_restores_the_permissive_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import tests.test_app as t

    await t._boot_quietly(monkeypatch)
    monkeypatch.setattr(
        retrieval_app, "_load_config", lambda: deepcopy(t._baked_config())
    )
    overlay = t._write_overlay(
        tmp_path,
        "promptguard_fail_closed_floor: false\npromptguard_threshold_ceiling: 1.0\n",
    )
    monkeypatch.setenv(retrieval_app.CONFIG_OVERLAY_ENV_VAR, str(overlay))
    async with t._running_app() as live:
        operator = app.state.operator_policy
        assert operator.fail_closed_floor is False
        assert operator.threshold_ceiling == 1.0
        with _resolved(), _fetched():
            response = await live.post(
                "/retrieve",
                json={
                    "url": _URL,
                    "promptguard_fail_closed": False,
                    "promptguard_threshold": 1.0,
                },
            )
    body = response.json()
    assert body["ignored_policy_inputs"] == []
    assert body["effective_promptguard_fail_closed"] is False
    assert body["effective_promptguard_threshold"] == 1.0
    assert body["promptguard_state"] != "unavailable_blocked"
