"""``pipeline/config_load.py``: the loaders shared without importing the API app."""

from __future__ import annotations

import logging
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import retrieval_app
from pipeline import config_load

_REPO_ROOT = Path(__file__).resolve().parent.parent


def test_retrieval_app_shares_the_registry_and_the_env_var_name() -> None:
    assert retrieval_app.KNOWN_CONFIG_KEYS is config_load.KNOWN_CONFIG_KEYS
    assert retrieval_app.CONFIG_OVERLAY_ENV_VAR == "FORAGE_CONFIG_OVERLAY"


def test_load_config_returns_the_shipped_file() -> None:
    assert "seed_blocklist" in retrieval_app._load_config()


@pytest.mark.parametrize(
    ("text", "expected"),
    [("a: 1\n", {"a": 1}), ("", {})],
)
def test_load_config_file_reads_a_mapping(
    tmp_path: Path, text: str, expected: dict[str, Any]
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(text)
    assert config_load.load_config_file(path) == expected


def test_load_config_file_returns_none_for_a_missing_file(tmp_path: Path) -> None:
    assert config_load.load_config_file(tmp_path / "absent.yaml") is None


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ({}, (65536, False)),
        ({"policy_domain_entries_max_bytes": 4096}, (4096, False)),
        ({"policy_domain_entries_max_bytes": 1048576}, (1048576, False)),
        ({"policy_domain_entries_max_bytes": 4095}, (65536, True)),
        ({"policy_domain_entries_max_bytes": 1048577}, (65536, True)),
        ({"policy_domain_entries_max_bytes": True}, (65536, True)),
        ({"policy_domain_entries_max_bytes": "x"}, (65536, True)),
    ],
)
def test_the_domain_entries_budget(
    config: dict[str, Any], expected: tuple[int, bool]
) -> None:
    assert config_load.policy_domain_entries_max_bytes_from_config(config) == expected


def test_no_function_logs(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    overlay = tmp_path / "overlay.yaml"
    overlay.write_text("promptguard_threshold: 0.6\n")
    base: dict[str, Any] = {"promptguard_threshold": 0.5}
    environ = {config_load.CONFIG_OVERLAY_ENV_VAR: str(overlay)}
    caplog.set_level(logging.DEBUG)

    assert config_load.load_config_file(tmp_path / "absent.yaml") is None
    assert config_load.load_config_file(overlay) == {"promptguard_threshold": 0.6}
    merged, keys = config_load.apply_config_overlay(
        base, config_load.KNOWN_CONFIG_KEYS, environ
    )
    assert merged == {"promptguard_threshold": 0.6}
    assert keys == ("promptguard_threshold",)
    unchanged, none_set = config_load.apply_config_overlay(
        base, config_load.KNOWN_CONFIG_KEYS, {}
    )
    assert unchanged is base
    assert none_set == ()
    config_load.policy_domain_entries_max_bytes_from_config(
        {"policy_domain_entries_max_bytes": "x"}
    )

    assert caplog.records == []


def test_the_wrapper_still_warns_about_a_missing_file(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def _absent(path: Path) -> None:
        return None

    monkeypatch.setattr(retrieval_app, "load_config_file", _absent)
    assert retrieval_app._load_config() == {}
    expected = _REPO_ROOT / "config.yaml"
    assert [r.getMessage() for r in caplog.records] == [
        f"config.yaml not found at {expected}"
    ]


def test_the_wrapper_still_logs_an_applied_overlay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    overlay = tmp_path / "overlay.yaml"
    overlay.write_text("promptguard_threshold: 0.6\n")
    monkeypatch.setenv(config_load.CONFIG_OVERLAY_ENV_VAR, str(overlay))
    retrieval_app._apply_config_overlay({})
    assert [r.getMessage() for r in caplog.records] == [
        "config_overlay_applied — keys=promptguard_threshold count=1"
    ]


def test_importing_the_module_loads_neither_the_app_nor_torch() -> None:
    code = (
        "import sys\n"
        "import pipeline.config_load\n"
        "print([m for m in ('retrieval_app', 'torch') if m in sys.modules])\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert completed.stdout.strip() == "[]"
