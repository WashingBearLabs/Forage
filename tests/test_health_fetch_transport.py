"""``/health`` names the fetch transport and library version (contract 1.8.0).

``fetch_transport`` is always present and an open vocabulary;
``fetch_impersonation_version`` is the boot probe's curl_cffi version under
``impersonate`` and null otherwise, including in a lifespan-free app.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from starlette.datastructures import State

from pipeline import contract
from pipeline.fetch_transport import HTTPX, IMPERSONATE
from pipeline.retrieve_limits import FETCH_TRANSPORT_ENV_VAR, FetchTransportState
from retrieval_app import (
    HealthResponse,
    _resolved_fetch_transport,
    app,
)
from tests.test_fetch_transport_selection import (
    _booted,
    _inject_session,
    _installed_version,
)

_REPO = Path(__file__).resolve().parent.parent


@pytest.fixture
def restore_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Lifespan tests overwrite the shared app.state; put it back afterwards."""
    for name in ("fetch_transport_state", "retrieve_settings"):
        monkeypatch.setattr(app.state, name, getattr(app.state, name))


async def _health(booted: Any) -> dict[str, Any]:
    transport = httpx.ASGITransport(app=booted)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        resp = await client.get("/health")
    assert resp.status_code == 200
    body: dict[str, Any] = resp.json()
    return body


# -- The model ---------------------------------------------------------------


def test_both_fields_are_required_on_the_model() -> None:
    for name in ("fetch_transport", "fetch_impersonation_version"):
        assert HealthResponse.model_fields[name].is_required()


def test_descriptions_state_the_open_vocabulary_and_the_disclosure() -> None:
    transport = HealthResponse.model_fields["fetch_transport"].description or ""
    version = (
        HealthResponse.model_fields["fetch_impersonation_version"].description or ""
    )
    assert "open vocabulary" in transport
    assert transport.endswith("Added in contract 1.8.0.")
    assert "deliberate disclosure" in version
    assert "promptguard_model" in version and "sanitizer_revision" in version
    assert "update tracking" in version
    assert "lifespan-free" in version and "'httpx'" in version
    assert version.endswith("Added in contract 1.8.0.")


# -- The helper --------------------------------------------------------------


def test_the_helper_reads_the_published_state() -> None:
    state = State()
    state.fetch_transport_state = FetchTransportState(IMPERSONATE, "env", "0.17.1")
    assert _resolved_fetch_transport(state) == (IMPERSONATE, "0.17.1")


def test_the_helper_falls_back_to_the_settings_with_a_null_version() -> None:
    state = State()
    state.retrieve_settings = SimpleNamespace(fetch_transport=IMPERSONATE)
    assert _resolved_fetch_transport(state) == (IMPERSONATE, None)


@pytest.mark.parametrize(
    "state_attrs",
    [
        {},
        {"fetch_transport_state": "garbage"},
        {"fetch_transport_state": None, "retrieve_settings": object()},
        {"retrieve_settings": SimpleNamespace(fetch_transport="")},
        {"retrieve_settings": SimpleNamespace(fetch_transport=3)},
    ],
)
def test_the_helper_is_total_over_a_missing_or_malformed_state(
    state_attrs: dict[str, object],
) -> None:
    state = State()
    for key, value in state_attrs.items():
        setattr(state, key, value)
    assert _resolved_fetch_transport(state) == (HTTPX, None)


# -- The endpoint ------------------------------------------------------------


async def test_a_real_boot_under_impersonate_reports_the_probed_version(
    monkeypatch: pytest.MonkeyPatch, restore_state: None
) -> None:
    _inject_session(monkeypatch)
    monkeypatch.setenv(FETCH_TRANSPORT_ENV_VAR, IMPERSONATE)
    async with _booted(monkeypatch, {}) as booted:
        data = await _health(booted)
    assert data["fetch_transport"] == IMPERSONATE
    assert data["fetch_impersonation_version"] == _installed_version()
    # The weights-free degraded app still reports both fields.
    assert data["status"] == "degraded"


async def test_the_env_overrides_the_config_value(
    monkeypatch: pytest.MonkeyPatch, restore_state: None
) -> None:
    _inject_session(monkeypatch)
    monkeypatch.setenv(FETCH_TRANSPORT_ENV_VAR, IMPERSONATE)
    config = {"retrieve": {"fetch_transport": HTTPX}}
    async with _booted(monkeypatch, config) as booted:
        data = await _health(booted)
    assert data["fetch_transport"] == IMPERSONATE
    assert data["fetch_impersonation_version"] is not None


async def test_a_real_boot_under_httpx_reports_a_null_version(
    monkeypatch: pytest.MonkeyPatch, restore_state: None
) -> None:
    monkeypatch.delenv(FETCH_TRANSPORT_ENV_VAR, raising=False)
    async with _booted(monkeypatch, {}) as booted:
        data = await _health(booted)
    assert data["fetch_transport"] == HTTPX
    assert data["fetch_impersonation_version"] is None


async def test_the_version_is_the_version_only(
    monkeypatch: pytest.MonkeyPatch, restore_state: None
) -> None:
    _inject_session(monkeypatch)
    monkeypatch.setenv(FETCH_TRANSPORT_ENV_VAR, IMPERSONATE)
    async with _booted(monkeypatch, {}) as booted:
        data = await _health(booted)
    assert re.fullmatch(
        r"[0-9][0-9A-Za-z.+-]{0,31}", data["fetch_impersonation_version"]
    )


# -- The contract ------------------------------------------------------------


def test_the_contract_is_1_8_0_with_an_entry_naming_both_fields() -> None:
    from tests.test_ci_workflow import _slice_entry

    assert contract.CONTRACT_VERSION == "1.8.0"
    entry = _slice_entry((_REPO / "pipeline" / "contract.py").read_text(), "1.8.0")
    assert "``fetch_transport``" in entry
    assert "``fetch_impersonation_version``" in entry


def test_the_new_golden_adds_only_the_two_health_fields() -> None:
    golden = _REPO / "tests" / "golden"
    old = json.loads((golden / "contract_1_7_0.json").read_text())
    new = json.loads((golden / "contract_1_8_0.json").read_text())
    assert set(new) == set(old)
    for name in old:
        if name != "HealthResponse":
            assert new[name] == old[name], name
    added = set(new["HealthResponse"]["properties"]) - set(
        old["HealthResponse"]["properties"]
    )
    assert added == {"fetch_transport", "fetch_impersonation_version"}
