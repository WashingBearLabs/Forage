"""Selecting the fetch transport and probing it at boot (impersonated-transport US-006).

``retrieve.fetch_transport`` / ``FORAGE_FETCH_TRANSPORT`` choose between
``httpx`` (the shipped default) and ``impersonate``. An invalid value refuses
boot without echoing it; ``impersonate`` that cannot load refuses boot with
``FetchTransportConfigurationError`` and never falls back to httpx.
"""

from __future__ import annotations

import asyncio
import builtins
import logging
import subprocess
import sys
import types
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import yaml
from fastapi import FastAPI

import model_fetcher
import retrieval_app
from models import RetrieveRequest
from pipeline import fetch_transport, orchestrator
from pipeline.config_overlay import merge_config_overlay
from pipeline.extraction_limits import ExtractionSettings
from pipeline.fetch_transport import HttpxTransport, ImpersonateTransport
from pipeline.retrieve_limits import (
    DEFAULT_FETCH_TRANSPORT,
    FETCH_TRANSPORT_ENV_VAR,
    FetchTransportConfigurationError,
    FetchTransportSource,
    FetchTransportState,
    RetrieveConfigurationError,
    RetrieveSettings,
    probe_fetch_transport,
    resolve_fetch_transport,
    retrieve_settings_from_config,
)
from retrieval_app import (
    KNOWN_CONFIG_KEYS,
    ExtractionAdmissionController,
    RetrieveMetrics,
    app,
    lifespan,
)
from tests.fakes import default_policy, make_mock_classifier

_REPO = Path(__file__).resolve().parent.parent


def _retrieve_config(value: object) -> dict[str, Any]:
    return {"retrieve": {"fetch_transport": value}}


# ---------------------------------------------------------------------------
# Resolution: env, then config, then the default
# ---------------------------------------------------------------------------


def test_the_shipped_default_is_impersonate() -> None:
    assert DEFAULT_FETCH_TRANSPORT == "impersonate"
    assert FETCH_TRANSPORT_ENV_VAR == "FORAGE_FETCH_TRANSPORT"


@pytest.mark.parametrize(
    ("config", "env", "expected"),
    [
        ({}, None, ("impersonate", "default")),
        ({"retrieve": {}}, None, ("impersonate", "default")),
        (_retrieve_config("httpx"), None, ("httpx", "config")),
        (_retrieve_config("impersonate"), None, ("impersonate", "config")),
        ({}, "impersonate", ("impersonate", "env")),
        (_retrieve_config("httpx"), "impersonate", ("impersonate", "env")),
        (_retrieve_config("impersonate"), "httpx", ("httpx", "env")),
        ({}, " httpx\n", ("httpx", "env")),
        (_retrieve_config("impersonate"), "", ("impersonate", "config")),
        (_retrieve_config("impersonate"), "   ", ("impersonate", "config")),
    ],
)
def test_precedence_is_env_then_config_then_default(
    config: dict[str, Any], env: str | None, expected: tuple[str, str]
) -> None:
    environ = {} if env is None else {FETCH_TRANSPORT_ENV_VAR: env}
    assert resolve_fetch_transport(config, environ) == expected


@pytest.mark.parametrize(
    "value", ["HTTPX", "Impersonate", "curl", "chrome", "httpx impersonate", "1"]
)
def test_an_invalid_env_value_refuses_without_echoing_it(value: str) -> None:
    with pytest.raises(RetrieveConfigurationError) as excinfo:
        resolve_fetch_transport({}, {FETCH_TRANSPORT_ENV_VAR: value})
    message = str(excinfo.value)
    assert message == "FORAGE_FETCH_TRANSPORT must be 'httpx' or 'impersonate'"
    assert value not in message.replace("httpx", "").replace("impersonate", "")


@pytest.mark.parametrize("value", ["curl-secret-xyz", "HTTPX", " httpx", None, 1, []])
def test_an_invalid_config_value_refuses_without_echoing_it(value: object) -> None:
    with pytest.raises(RetrieveConfigurationError) as excinfo:
        resolve_fetch_transport(_retrieve_config(value), {})
    assert str(excinfo.value) == (
        "retrieve.fetch_transport must be 'httpx' or 'impersonate'"
    )


def test_a_malformed_config_value_refuses_even_under_an_env_override() -> None:
    with pytest.raises(RetrieveConfigurationError):
        resolve_fetch_transport(
            _retrieve_config("curl"), {FETCH_TRANSPORT_ENV_VAR: "httpx"}
        )


# ---------------------------------------------------------------------------
# RetrieveSettings carries the result
# ---------------------------------------------------------------------------


def test_settings_default_to_impersonate_from_the_default_source() -> None:
    settings = RetrieveSettings()
    assert settings.fetch_transport == "impersonate"
    assert settings.fetch_transport_source == "default"


def test_settings_carry_the_resolved_keyword() -> None:
    settings = retrieve_settings_from_config(
        _retrieve_config("httpx"), fetch_transport=("impersonate", "env")
    )
    assert settings.fetch_transport == "impersonate"
    assert settings.fetch_transport_source == "env"


def test_settings_without_the_keyword_read_config_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The module-level fallback never reads the environment."""
    monkeypatch.setenv(FETCH_TRANSPORT_ENV_VAR, "impersonate")
    monkeypatch.setenv(FETCH_TRANSPORT_ENV_VAR, "httpx")
    assert retrieve_settings_from_config({}).fetch_transport == "impersonate"
    configured = retrieve_settings_from_config(_retrieve_config("impersonate"))
    assert configured.fetch_transport == "impersonate"
    assert configured.fetch_transport_source == "config"
    with pytest.raises(RetrieveConfigurationError):
        retrieve_settings_from_config(_retrieve_config("bogus"))


def test_the_module_level_fallback_app_builds_with_impersonate() -> None:
    """A fresh import, because lifespan tests overwrite the shared ``app.state``."""
    code = (
        "import os\n"
        "os.environ.pop('FORAGE_FETCH_TRANSPORT', None)\n"
        "from retrieval_app import app\n"
        "state = app.state.fetch_transport_state\n"
        "settings = app.state.retrieve_settings\n"
        "print(state.transport, state.source, state.version,"
        " settings.fetch_transport, settings.fetch_transport_source)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=_REPO,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert (
        result.stdout.strip().splitlines()[-1]
        == "impersonate default None impersonate default"
    )


# ---------------------------------------------------------------------------
# The boot probe
# ---------------------------------------------------------------------------


class _FakeSession:
    def __init__(self, record: list[dict[str, Any]], **options: Any) -> None:
        record.append(options)
        self.closed = False

    async def close(self) -> None:
        self.closed = True


def _inject_session(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    record: list[dict[str, Any]] = []

    def factory(**options: Any) -> _FakeSession:
        return _FakeSession(record, **options)

    monkeypatch.setattr(fetch_transport, "new_curl_session", factory)
    return record


def _fake_curl_cffi(monkeypatch: pytest.MonkeyPatch, version: object) -> None:
    module = types.ModuleType("curl_cffi")
    module.__dict__["__version__"] = version
    monkeypatch.setitem(sys.modules, "curl_cffi", module)


def _installed_version() -> str:
    import curl_cffi

    version = getattr(curl_cffi, "__version__", None)
    assert isinstance(version, str)
    return version


async def test_httpx_needs_no_probe() -> None:
    assert await probe_fetch_transport("httpx") is None


async def test_impersonate_probes_the_installed_curl_cffi(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = _inject_session(monkeypatch)
    assert await probe_fetch_transport("impersonate") == _installed_version()
    assert record == [{"impersonate": "chrome"}]


async def test_a_failing_import_refuses_with_no_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _inject_session(monkeypatch)
    real_import = builtins.__import__

    def failing_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "curl_cffi" or name.startswith("curl_cffi."):
            raise OSError("libcurl-impersonate.so: cannot open shared object file")
        return real_import(name, *args, **kwargs)

    monkeypatch.delitem(sys.modules, "curl_cffi", raising=False)
    monkeypatch.setattr(builtins, "__import__", failing_import)
    with pytest.raises(FetchTransportConfigurationError) as excinfo:
        await probe_fetch_transport("impersonate")
    assert "shared object" not in str(excinfo.value)
    assert excinfo.value.__cause__ is None
    assert isinstance(excinfo.value, RetrieveConfigurationError)


@pytest.mark.parametrize(
    "version", ["0.16.9", "0.15.0", "0.16.99b1", "0", "0.17.0rc1", "0.17.0.dev0"]
)
async def test_a_version_below_the_floor_refuses(
    monkeypatch: pytest.MonkeyPatch, version: str
) -> None:
    record = _inject_session(monkeypatch)
    _fake_curl_cffi(monkeypatch, version)
    with pytest.raises(FetchTransportConfigurationError) as excinfo:
        await probe_fetch_transport("impersonate")
    assert version not in str(excinfo.value)
    assert record == []


@pytest.mark.parametrize(
    "version", ["0.17.0", "0.17.1", "0.18.0b1", "1.0", "0.17.0+local"]
)
async def test_versions_at_or_above_the_floor_pass(
    monkeypatch: pytest.MonkeyPatch, version: str
) -> None:
    _inject_session(monkeypatch)
    _fake_curl_cffi(monkeypatch, version)
    assert await probe_fetch_transport("impersonate") == version


@pytest.mark.parametrize(
    "version",
    ["0.17.1\n", "", "v0.17.1", " 0.17.1", "0.17.1 ", "0." + "1" * 40, None, 17],
)
async def test_a_version_failing_the_shape_check_refuses(
    monkeypatch: pytest.MonkeyPatch, version: object
) -> None:
    _inject_session(monkeypatch)
    _fake_curl_cffi(monkeypatch, version)
    with pytest.raises(FetchTransportConfigurationError) as excinfo:
        await probe_fetch_transport("impersonate")
    assert str(excinfo.value) == (
        "fetch_transport impersonate: curl_cffi version unreadable"
    )


async def test_a_failing_session_construction_refuses() -> None:
    """The suite's guard stands in for a factory that raises."""
    with pytest.raises(FetchTransportConfigurationError) as excinfo:
        await probe_fetch_transport("impersonate")
    assert excinfo.value.__cause__ is None


def test_fetch_transport_module_imports_with_curl_cffi_absent() -> None:
    """A broken or missing curl_cffi must not break the httpx path."""
    code = (
        "import sys\n"
        "sys.modules['curl_cffi'] = None\n"
        "sys.modules['curl_cffi.requests'] = None\n"
        "import pipeline.fetch_transport as ft\n"
        "import pipeline.retrieve_limits\n"
        "assert ft.HTTPX == 'httpx'\n"
        "try:\n"
        "    import curl_cffi\n"
        "except ImportError:\n"
        "    print('hidden')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=_REPO,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "hidden"


# ---------------------------------------------------------------------------
# The lifespan: log, state, refusal
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _booted(
    monkeypatch: pytest.MonkeyPatch, config: dict[str, Any]
) -> AsyncGenerator[FastAPI]:
    from tests.test_app import (
        _acquisition_that_never_loads,
        _LifespanCache,
        _park_the_retry,
    )

    _park_the_retry(monkeypatch)
    monkeypatch.setattr(
        model_fetcher, "acquire_and_load", _acquisition_that_never_loads
    )
    monkeypatch.setattr(retrieval_app, "_load_config", lambda: config)
    with patch("retrieval_app.ContentCache") as cache_factory:
        cache_factory.return_value = _LifespanCache(connected=True)
        async with lifespan(app):
            yield app


@pytest.mark.parametrize(
    ("config", "env", "transport", "source"),
    [
        ({}, None, "impersonate", "default"),
        (_retrieve_config("httpx"), None, "httpx", "config"),
        ({}, "httpx", "httpx", "env"),
        (_retrieve_config("impersonate"), None, "impersonate", "config"),
        ({}, "impersonate", "impersonate", "env"),
    ],
)
async def test_boot_logs_and_stores_the_resolved_transport(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    config: dict[str, Any],
    env: str | None,
    transport: str,
    source: FetchTransportSource,
) -> None:
    _inject_session(monkeypatch)
    monkeypatch.delenv(FETCH_TRANSPORT_ENV_VAR)
    if env is not None:
        monkeypatch.setenv(FETCH_TRANSPORT_ENV_VAR, env)
    with caplog.at_level(logging.INFO, logger="retrieval_app"):
        async with _booted(monkeypatch, config) as booted:
            state = booted.state.fetch_transport_state
            settings = booted.state.retrieve_settings
    expected_version = _installed_version() if transport == "impersonate" else None
    assert state == FetchTransportState(
        transport=transport, source=source, version=expected_version
    )
    assert settings.fetch_transport == transport
    assert settings.fetch_transport_source == source
    records = [
        r
        for r in caplog.records
        if r.getMessage().startswith("fetch_transport_resolved")
    ]
    assert [r.getMessage() for r in records] == [
        f"fetch_transport_resolved — transport={transport} source={source}"
    ]


async def test_boot_refuses_an_unloadable_impersonate_with_no_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _inject_session(monkeypatch)
    _fake_curl_cffi(monkeypatch, "0.16.0")
    monkeypatch.setenv(FETCH_TRANSPORT_ENV_VAR, "impersonate")
    with pytest.raises(FetchTransportConfigurationError):
        async with _booted(monkeypatch, {}):
            pytest.fail("an unloadable impersonate transport reached serving")


async def test_boot_refuses_an_invalid_env_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(FETCH_TRANSPORT_ENV_VAR, "chrome")
    with pytest.raises(RetrieveConfigurationError):
        async with _booted(monkeypatch, {}):
            pytest.fail("an invalid FORAGE_FETCH_TRANSPORT reached serving")


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ({"user_agents": ["a", "b"]}, ["count=2"]),
        ({"user_agents": []}, []),
        ({}, []),
        ({"user_agents": ["a"], "retrieve": {"fetch_transport": "httpx"}}, []),
    ],
    ids=["pool", "empty-pool", "no-pool", "httpx"],
)
async def test_boot_says_the_user_agent_pool_is_ignored(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    config: dict[str, Any],
    expected: list[str],
) -> None:
    """With the env var cleared, the real default resolves ``impersonate``."""
    _inject_session(monkeypatch)
    monkeypatch.delenv(FETCH_TRANSPORT_ENV_VAR)
    with caplog.at_level(logging.INFO, logger="retrieval_app"):
        async with _booted(monkeypatch, config) as booted:
            resolved = booted.state.fetch_transport_state.transport
    assert resolved == config.get("retrieve", {}).get("fetch_transport", "impersonate")
    prefix = "fetch_transport_user_agents_ignored — "
    assert [
        r.getMessage().removeprefix(prefix)
        for r in caplog.records
        if r.getMessage().startswith(prefix)
    ] == expected


# ---------------------------------------------------------------------------
# The orchestrator hands fetch_url the selected transport
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("config", "env", "expected_type"),
    [
        ({}, None, ImpersonateTransport),
        (_retrieve_config("httpx"), None, HttpxTransport),
        (_retrieve_config("impersonate"), None, ImpersonateTransport),
        ({}, "impersonate", ImpersonateTransport),
        (_retrieve_config("impersonate"), "httpx", HttpxTransport),
    ],
    ids=[
        "default",
        "config-httpx",
        "config-impersonate",
        "env-impersonate",
        "env-httpx",
    ],
)
async def test_fetch_url_receives_the_selected_transport(
    monkeypatch: pytest.MonkeyPatch,
    config: dict[str, Any],
    env: str | None,
    expected_type: type,
) -> None:
    environ = {} if env is None else {FETCH_TRANSPORT_ENV_VAR: env}
    settings = retrieve_settings_from_config(
        {
            **config,
            "retrieve": {**config.get("retrieve", {}), "admission_queue_depth": 0},
        },
        fetch_transport=resolve_fetch_transport(config, environ),
    )
    metrics = RetrieveMetrics()
    fetch = AsyncMock(side_effect=httpx.ConnectError("stop here"))
    monkeypatch.setattr(orchestrator, "validate_url", AsyncMock())
    monkeypatch.setattr(orchestrator, "fetch_url", fetch)
    with pytest.raises(orchestrator.PipelineError):
        await orchestrator.run_retrieve_pipeline(
            RetrieveRequest(url="https://example.com/page"),
            cache=None,
            classifier=make_mock_classifier(),
            config={},
            sanitizer_revision="a" * 64,
            policy=default_policy(),
            settings=settings,
            retrieve_metrics=metrics,
            classification_semaphore=asyncio.Semaphore(1),
            extraction_settings=ExtractionSettings(),
            admission=ExtractionAdmissionController.from_retrieve_settings(
                settings, metrics
            ),
        )
    fetch.assert_awaited_once()
    assert fetch.await_args is not None
    assert type(fetch.await_args.kwargs["transport"]) is expected_type


# ---------------------------------------------------------------------------
# Registration: the config key, the shipped files and the docs
# ---------------------------------------------------------------------------


def test_the_config_key_is_known() -> None:
    assert "retrieve.fetch_transport" in KNOWN_CONFIG_KEYS


def test_an_overlay_setting_the_key_is_accepted(tmp_path: Path) -> None:
    overlay = tmp_path / "overlay.yaml"
    overlay.write_text("retrieve:\n  fetch_transport: impersonate\n")
    merged, keys = merge_config_overlay(
        {"retrieve": {"fetch_transport": "httpx"}},
        yaml.safe_load(overlay.read_text()),
        KNOWN_CONFIG_KEYS,
    )
    assert merged["retrieve"]["fetch_transport"] == "impersonate"
    assert "retrieve.fetch_transport" in keys


@pytest.mark.parametrize(
    ("path", "expected"),
    [("config.yaml", "impersonate"), ("bench/config.yaml", "httpx")],
)
def test_shipped_configs_set_their_transport(path: str, expected: str) -> None:
    loaded = yaml.safe_load((_REPO / path).read_text())
    assert loaded["retrieve"]["fetch_transport"] == expected


def test_configuration_docs_cover_selection_and_the_ca_store() -> None:
    text = (_REPO / "docs" / "configuration.md").read_text()
    for needle in (
        "`retrieve.fetch_transport`",
        "`FORAGE_FETCH_TRANSPORT`",
        "FetchTransportConfigurationError",
        "fetch_transport_resolved",
        "**`user_agents` is ignored**",
        "`SSL_CERT_FILE` and `REQUESTS_CA_BUNDLE` are **ignored**",
        "`CURL_CA_BUNDLE` is **honoured**",
        "no fallback to `httpx`",
    ):
        assert needle in text, needle
