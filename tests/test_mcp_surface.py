"""Boot-time resolution of the MCP gate and transport allowlists (US-002)."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
import yaml
from fastapi import FastAPI

import mcp_surface
import retrieval_app
from mcp_surface import (
    MCP_ENV_VAR,
    McpConfigurationError,
    resolve_mcp_enabled,
    resolve_mcp_settings,
)
from model_fetcher import WeightAcquisition
from pipeline.config_overlay import ConfigOverlayError

_ROOT = Path(__file__).resolve().parent.parent
_SECRET = "SENTINEL-OFFENDING-VALUE"


# -- the gate ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("config", "env", "expected"),
    [
        ({}, {}, (False, "default")),
        ({"mcp": {}}, {}, (False, "default")),
        ({"mcp": {"enabled": True}}, {}, (True, "config")),
        ({"mcp": {"enabled": False}}, {}, (False, "config")),
        ({"mcp": {"enabled": False}}, {MCP_ENV_VAR: "1"}, (True, "env")),
        ({"mcp": {"enabled": True}}, {MCP_ENV_VAR: "0"}, (False, "env")),
        ({"mcp": {"enabled": True}}, {MCP_ENV_VAR: "  "}, (True, "config")),
        ({}, {MCP_ENV_VAR: " 1 "}, (True, "env")),
    ],
)
def test_gate_precedence_is_env_then_config_then_closed(
    config: dict[str, Any], env: dict[str, str], expected: tuple[bool, str]
) -> None:
    assert resolve_mcp_enabled(config, env) == expected


@pytest.mark.parametrize("value", ["yes", "true", "2", "on", _SECRET])
def test_a_bad_env_value_refuses_without_echoing_it(value: str) -> None:
    with pytest.raises(McpConfigurationError) as info:
        resolve_mcp_enabled({}, {MCP_ENV_VAR: value})
    assert value not in str(info.value)
    assert MCP_ENV_VAR in str(info.value)


@pytest.mark.parametrize("env", [{}, {MCP_ENV_VAR: "1"}, {MCP_ENV_VAR: "0"}])
@pytest.mark.parametrize("bad", ["yes", 1, [True], _SECRET])
def test_a_non_boolean_config_key_refuses_even_under_an_env_override(
    env: dict[str, str], bad: object
) -> None:
    with pytest.raises(McpConfigurationError) as info:
        resolve_mcp_enabled({"mcp": {"enabled": bad}}, env)
    assert _SECRET not in str(info.value)


@pytest.mark.parametrize("block", ["on", ["enabled"], 3, None])
def test_a_non_mapping_block_refuses(block: object) -> None:
    with pytest.raises(McpConfigurationError):
        resolve_mcp_settings({"mcp": block}, {})


# -- the allowlists ---------------------------------------------------------

_GOOD_HOSTS = [
    "localhost",
    "localhost:*",
    "127.0.0.1:8020",
    "forage.internal",
    "forage-1.example.com:65535",
    "[::1]",
    "[::1]:*",
    "[::1]:8020",
    "[2001:db8::1]:1",
]
_BAD_HOSTS = [
    "*",
    "*.example",
    "http://localhost",
    "localhost/path",
    "localhost:",
    "localhost:0",
    "localhost:65536",
    "localhost:abc",
    "localhost:80:80",
    "[::1",
    "[not-an-ip]",
    "[::1]:",
    "[::1]x",
    "a..b",
    "-a.example",
    "host name",
    "",
    " ",
    "a" * 301,
    "a" * 64 + ".example",
]
_GOOD_ORIGINS = [
    "http://localhost",
    "https://app.example.com",
    "http://localhost:3000",
    "https://app.example.com:*",
    "http://[::1]:8020",
]
_BAD_ORIGINS = [
    "http://*",
    "moz-extension://*",
    "ftp://example.com",
    "https://*.example.com",
    "https://example.com/",
    "https://example.com/path",
    "example.com",
    "https://",
    "https://example.com:0",
    "localhost",
    "*",
]


def _settings(**block: object) -> Any:
    return resolve_mcp_settings({"mcp": block}, {})


@pytest.mark.parametrize("entry", _GOOD_HOSTS)
def test_valid_host_entries_are_accepted(entry: str) -> None:
    assert _settings(allowed_hosts=[entry]).allowed_hosts == (entry,)


@pytest.mark.parametrize("entry", _GOOD_ORIGINS)
def test_valid_origin_entries_are_accepted(entry: str) -> None:
    assert _settings(allowed_origins=[entry]).allowed_origins == (entry,)


@pytest.mark.parametrize("entry", _BAD_HOSTS)
@pytest.mark.parametrize("enabled", [True, False])
def test_invalid_host_entries_refuse(entry: str, enabled: bool) -> None:
    with pytest.raises(McpConfigurationError) as info:
        _settings(enabled=enabled, allowed_hosts=["localhost", entry])
    assert entry.strip() == "" or entry not in str(info.value)


@pytest.mark.parametrize("entry", _BAD_ORIGINS)
def test_invalid_origin_entries_refuse(entry: str) -> None:
    with pytest.raises(McpConfigurationError) as info:
        _settings(allowed_origins=[entry])
    assert entry not in str(info.value)


@pytest.mark.parametrize("key", ["allowed_hosts", "allowed_origins"])
@pytest.mark.parametrize("bad", ["localhost", {"a": 1}, 7, None, [None], [3], [[]]])
def test_non_list_or_non_string_entries_refuse(key: str, bad: object) -> None:
    with pytest.raises(McpConfigurationError):
        _settings(**{key: bad})


def test_the_list_cap_is_64_entries() -> None:
    ok = [f"h{i}.example" for i in range(64)]
    assert len(_settings(allowed_hosts=ok).allowed_hosts) == 64
    with pytest.raises(McpConfigurationError):
        _settings(allowed_hosts=[*ok, "one-more.example"])
    with pytest.raises(McpConfigurationError):
        _settings(allowed_origins=[f"http://h{i}.example" for i in range(65)])


def test_the_entry_length_cap_is_300_characters() -> None:
    label = "a" * 63
    long_host = ".".join([label] * 3)
    assert len(long_host) < 300
    assert _settings(allowed_hosts=[long_host]).allowed_hosts == (long_host,)
    with pytest.raises(McpConfigurationError):
        _settings(allowed_origins=["http://" + "a" * 300])


def test_empty_hosts_refuse_only_while_the_gate_is_open() -> None:
    assert _settings(enabled=False, allowed_hosts=[]).allowed_hosts == ()
    with pytest.raises(McpConfigurationError):
        _settings(enabled=True, allowed_hosts=[])
    with pytest.raises(McpConfigurationError):
        resolve_mcp_settings({"mcp": {"allowed_hosts": []}}, {MCP_ENV_VAR: "1"})


def test_the_code_default_is_loopback_with_bare_forms() -> None:
    settings = resolve_mcp_settings({}, {})
    assert settings.allowed_hosts == mcp_surface.DEFAULT_ALLOWED_HOSTS
    assert {"127.0.0.1", "localhost", "[::1]"} <= set(settings.allowed_hosts)
    assert settings.allowed_origins == ()


def test_the_shipped_block_matches_the_code_default_and_validates() -> None:
    shipped: dict[str, Any] = yaml.safe_load((_ROOT / "config.yaml").read_text())
    settings = resolve_mcp_settings(shipped, {})
    assert settings.enabled is False
    assert settings.source == "config"
    assert settings.allowed_hosts == mcp_surface.DEFAULT_ALLOWED_HOSTS
    assert settings.allowed_origins == ()


def test_the_sdk_probe_names_the_extra_and_hides_the_traceback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "mcp", None)
    with pytest.raises(McpConfigurationError) as info:
        mcp_surface.require_sdk()
    assert "'mcp' extra" in str(info.value)
    assert info.value.__suppress_context__ is True


# -- boot -------------------------------------------------------------------


async def _boot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    config: dict[str, Any],
    *,
    token: str | None = None,
) -> FastAPI:
    monkeypatch.setattr(retrieval_app, "_load_config", lambda: config)
    monkeypatch.setattr(retrieval_app, "spool_dir", lambda: tmp_path)
    monkeypatch.setattr(WeightAcquisition, "run", AsyncMock(return_value=False))
    if token is None:
        monkeypatch.delenv("FORAGE_API_TOKEN", raising=False)
    else:
        monkeypatch.setenv("FORAGE_API_TOKEN", token)
    booted = FastAPI()
    async with retrieval_app.lifespan(booted):
        pass
    return booted


def _records(caplog: pytest.LogCaptureFixture, prefix: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage().startswith(prefix)]


@pytest.mark.parametrize(
    ("env", "config", "enabled", "source"),
    [
        (None, {}, False, "default"),
        ("1", {}, True, "env"),
        ("0", {"mcp": {"enabled": True}}, False, "env"),
        (None, {"mcp": {"enabled": True}}, True, "config"),
    ],
)
async def test_boot_logs_one_resolution_line(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    env: str | None,
    config: dict[str, Any],
    enabled: bool,
    source: str,
) -> None:
    if env is not None:
        monkeypatch.setenv(MCP_ENV_VAR, env)
    with caplog.at_level(logging.INFO, logger="retrieval_app"):
        booted = await _boot(monkeypatch, tmp_path, config, token="t" * 40)
    records = _records(caplog, "mcp_resolved")
    assert len(records) == 1
    assert records[0].levelno == logging.INFO
    assert records[0].getMessage() == (
        f"mcp_resolved — enabled={int(enabled)} source={source}"
    )
    assert booted.state.mcp_settings.enabled is enabled
    assert not _records(caplog, "mcp_enabled_without_token")


async def test_a_bad_env_value_refuses_boot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(MCP_ENV_VAR, "yes")
    with pytest.raises(McpConfigurationError) as info:
        await _boot(monkeypatch, tmp_path, {})
    assert "yes" not in str(info.value).replace("'1' or '0'", "")


async def test_a_malformed_block_refuses_boot_even_with_the_gate_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = {"mcp": {"allowed_hosts": ["*"]}}
    with pytest.raises(McpConfigurationError):
        await _boot(monkeypatch, tmp_path, config)


async def test_a_malformed_overlay_block_refuses_boot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    overlay = tmp_path / "overlay.yaml"
    overlay.write_text("mcp:\n  allowed_origins:\n    - 'http://*'\n")
    monkeypatch.setenv(retrieval_app.CONFIG_OVERLAY_ENV_VAR, str(overlay))
    base = yaml.safe_load((_ROOT / "config.yaml").read_text())
    merged = retrieval_app._apply_config_overlay(base)
    assert merged["mcp"]["allowed_origins"] == ["http://*"]
    with pytest.raises(McpConfigurationError):
        await _boot(monkeypatch, tmp_path, merged)


async def test_an_overlay_may_set_the_mcp_keys(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    overlay = tmp_path / "overlay.yaml"
    overlay.write_text("mcp:\n  allowed_hosts: ['forage.internal:*']\n")
    monkeypatch.setenv(retrieval_app.CONFIG_OVERLAY_ENV_VAR, str(overlay))
    base = yaml.safe_load((_ROOT / "config.yaml").read_text())
    merged = retrieval_app._apply_config_overlay(base)
    booted = await _boot(monkeypatch, tmp_path, merged)
    assert booted.state.mcp_settings.allowed_hosts == ("forage.internal:*",)


@pytest.mark.parametrize("leaf", ["alowed_hosts", "allowed_origin", "enable"])
def test_an_overlay_with_an_unknown_mcp_leaf_is_refused_without_its_value(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, leaf: str
) -> None:
    overlay = tmp_path / "overlay.yaml"
    overlay.write_text(f"mcp:\n  {leaf}: ['{_SECRET}.example:*']\n")
    monkeypatch.setenv(retrieval_app.CONFIG_OVERLAY_ENV_VAR, str(overlay))
    base = yaml.safe_load((_ROOT / "config.yaml").read_text())
    with pytest.raises(ConfigOverlayError) as info:
        retrieval_app._apply_config_overlay(base)
    assert info.value.token == "overlay_unknown_key"
    assert _SECRET not in str(info.value)
    assert str(tmp_path) not in str(info.value)


async def test_the_shipped_keys_are_all_known(
    caplog: pytest.LogCaptureFixture,
) -> None:
    shipped: dict[str, Any] = yaml.safe_load((_ROOT / "config.yaml").read_text())
    with caplog.at_level(logging.WARNING, logger="retrieval_app"):
        unknown = retrieval_app._warn_unknown_config_keys(shipped)
    assert not [key for key in unknown if key.startswith("mcp")]


async def test_gate_open_without_the_sdk_refuses_boot_with_a_fixed_message(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(MCP_ENV_VAR, "1")
    monkeypatch.setitem(sys.modules, "mcp", None)
    with pytest.raises(McpConfigurationError) as info:
        await _boot(monkeypatch, tmp_path, {}, token="t" * 40)
    assert str(info.value) == mcp_surface.SDK_MISSING_MESSAGE
    assert "'mcp' extra" in str(info.value)


async def test_gate_open_without_a_token_warns_exactly_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv(MCP_ENV_VAR, "1")
    with caplog.at_level(logging.INFO, logger="retrieval_app"):
        await _boot(monkeypatch, tmp_path, {})
    records = _records(caplog, "mcp_enabled_without_token")
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert records[0].getMessage().startswith("mcp_enabled_without_token — ")


async def test_gate_open_with_a_token_does_not_warn_and_never_logs_it(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    token = "tok-" + "z" * 40
    monkeypatch.setenv(MCP_ENV_VAR, "1")
    with caplog.at_level(logging.DEBUG, logger="retrieval_app"):
        await _boot(monkeypatch, tmp_path, {}, token=token)
    assert not _records(caplog, "mcp_enabled_without_token")
    assert token not in caplog.text


async def test_gate_closed_without_a_token_does_not_warn(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.INFO, logger="retrieval_app"):
        await _boot(monkeypatch, tmp_path, {})
    assert not _records(caplog, "mcp_enabled_without_token")


_PROBE = """
import asyncio, sys
from unittest.mock import AsyncMock, patch
import retrieval_app
from fastapi import FastAPI
from model_fetcher import WeightAcquisition

async def main():
    with patch.object(WeightAcquisition, "run", AsyncMock(return_value=False)):
        async with retrieval_app.lifespan(FastAPI()):
            pass
    print("IMPORTED" if "mcp" in sys.modules else "ABSENT")

asyncio.run(main())
"""


def test_a_closed_gate_never_imports_the_sdk() -> None:
    """In a subprocess: other tests in this worker import ``mcp`` already."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("FORAGE_", "VALKEY_"))
    }
    result = subprocess.run(
        [sys.executable, "-I", "-c", _PROBE],
        cwd=_ROOT,
        env={**env, "PYTHONPATH": str(_ROOT)},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout.strip().splitlines()[-1] == "ABSENT"


_SDK_MISSING_PROBE = """
import asyncio, importlib.abc, sys
from unittest.mock import AsyncMock, patch


class _BlockMcp(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name == "mcp" or name.startswith("mcp."):
            raise ImportError("blocked by the probe: /SENTINEL/site-packages/mcp")
        return None


sys.meta_path.insert(0, _BlockMcp())
for loaded in [m for m in sys.modules if m == "mcp" or m.startswith("mcp.")]:
    del sys.modules[loaded]

import mcp_surface
import retrieval_app
from fastapi import FastAPI
from model_fetcher import WeightAcquisition


async def main():
    with patch.object(WeightAcquisition, "run", AsyncMock(return_value=False)):
        try:
            async with retrieval_app.lifespan(FastAPI()):
                pass
        except mcp_surface.McpConfigurationError as exc:
            assert exc.__suppress_context__ is True
            print("REFUSED:" + str(exc))
            return
    print("BOOTED")


asyncio.run(main())
"""


def test_gate_open_with_the_sdk_unimportable_refuses_boot_in_a_subprocess() -> None:
    """In a subprocess, with ``mcp`` blocked at import, the gate open and a token."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("FORAGE_", "VALKEY_"))
    }
    env.update(
        {
            "PYTHONPATH": str(_ROOT),
            MCP_ENV_VAR: "1",
            "FORAGE_API_TOKEN": "t" * 40,
        }
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", _SDK_MISSING_PROBE],
        cwd=_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    last = result.stdout.strip().splitlines()[-1]
    assert last == "REFUSED:" + mcp_surface.SDK_MISSING_MESSAGE
    assert "Traceback" not in result.stderr
    assert "SENTINEL" not in result.stdout + result.stderr
    assert "site-packages" not in result.stdout + result.stderr
