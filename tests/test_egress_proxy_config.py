"""``load_proxy_config``: the shipped file, the overlay, and closed refusals."""

from __future__ import annotations

import dataclasses
import logging
import subprocess
import sys
from pathlib import Path
from typing import Any, cast, get_args

import pytest

from egress import config as egress_config
from egress.config import (
    PROXY_CONFIG_TOKENS,
    SHIPPED_CONFIG_PATH,
    ConfigMissing,
    ConfigUnreadable,
    EgressConfigError,
    EgressSwitchNotBool,
    OverlayUnknownKey,
    ProxyConfig,
    load_proxy_config,
)
from egress.types import AnyHost
from pipeline.config_load import CONFIG_OVERLAY_ENV_VAR
from pipeline.config_overlay import ConfigOverlayToken

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SENTINEL = "sentinel-7f3a"
_BLOCK = "egress:\n  allowed_hosts: ['*']\n  allowed_ports: [443]\n"


def _file(tmp_path: Path, text: str, name: str = "config.yaml") -> Path:
    path = tmp_path / name
    path.write_text(text)
    return path


def _subclasses(cls: type[EgressConfigError]) -> list[type[EgressConfigError]]:
    found: list[type[EgressConfigError]] = []
    for sub in cls.__subclasses__():
        found.append(sub)
        found.extend(_subclasses(sub))
    return found


def test_shipped_path_is_the_repo_config_and_defaults_load() -> None:
    assert SHIPPED_CONFIG_PATH == _REPO_ROOT / "config.yaml"
    proxy = load_proxy_config(environ={})
    assert proxy.overlay_keys is None
    assert isinstance(proxy.egress.hosts, AnyHost)
    assert proxy.egress.ports == frozenset({80, 443})


def test_missing_and_unreadable_files(tmp_path: Path) -> None:
    with pytest.raises(ConfigMissing) as missing:
        load_proxy_config(config_path=tmp_path / "nope.yaml", environ={})
    assert str(missing.value) == "config_missing"
    for text in ("[1, 2]", "a: [unclosed", "- x\n"):
        with pytest.raises(ConfigUnreadable) as bad:
            load_proxy_config(config_path=_file(tmp_path, text), environ={})
        assert str(bad.value) == "config_unreadable"
        assert str(tmp_path) not in str(bad.value)
        assert bad.value.__cause__ is None and bad.value.__context__ is None


def test_overlay_applies_and_reports_keys(tmp_path: Path) -> None:
    base = _file(tmp_path, _BLOCK)
    overlay = _file(tmp_path, "egress:\n  allow_loopback: true\n", "o.yaml")
    proxy = load_proxy_config(
        config_path=base, environ={CONFIG_OVERLAY_ENV_VAR: str(overlay)}
    )
    switches = proxy.egress.switches
    assert switches.loopback is True
    assert (switches.private, switches.link_local, switches.metadata) == (
        True,
        False,
        False,
    )
    assert proxy.overlay_keys == ("egress.allow_loopback",)


def test_comments_only_overlay_is_zero_keys_not_unset(tmp_path: Path) -> None:
    base = _file(tmp_path, _BLOCK)
    overlay = _file(tmp_path, "# nothing\n", "o.yaml")
    proxy = load_proxy_config(
        config_path=base, environ={CONFIG_OVERLAY_ENV_VAR: str(overlay)}
    )
    assert proxy.overlay_keys == ()
    assert load_proxy_config(config_path=base, environ={}).overlay_keys is None


def test_overlay_refusal_is_a_clean_subclass(tmp_path: Path) -> None:
    base = _file(tmp_path, _BLOCK)
    overlay = _file(tmp_path, f"{_SENTINEL}: 1\n", "o.yaml")
    with pytest.raises(OverlayUnknownKey) as info:
        load_proxy_config(
            config_path=base, environ={CONFIG_OVERLAY_ENV_VAR: str(overlay)}
        )
    exc = info.value
    assert str(exc) == "overlay_unknown_key"
    assert exc.__cause__ is None and exc.__context__ is None
    assert _SENTINEL not in str(exc) and str(tmp_path) not in str(exc)


def test_overlay_missing_file_token(tmp_path: Path) -> None:
    base = _file(tmp_path, _BLOCK)
    with pytest.raises(EgressConfigError) as info:
        load_proxy_config(
            config_path=base,
            environ={CONFIG_OVERLAY_ENV_VAR: str(tmp_path / "absent.yaml")},
        )
    assert str(info.value) == "overlay_missing"


def test_bad_switch_value_raises(tmp_path: Path) -> None:
    base = _file(tmp_path, _BLOCK + '  allow_private: "yes"\n')
    with pytest.raises(EgressSwitchNotBool) as info:
        load_proxy_config(config_path=base, environ={})
    assert str(info.value) == "egress_switch_not_bool"


def test_every_overlay_token_has_exactly_one_subclass() -> None:
    overlay_members = set(get_args(ConfigOverlayToken))
    assert set(egress_config._OVERLAY_ERRORS) == overlay_members
    concrete = [c.token for c in _subclasses(EgressConfigError)]
    for token in overlay_members:
        assert concrete.count(token) == 1


def test_every_subclass_token_is_in_proxy_config_tokens() -> None:
    for cls in _subclasses(EgressConfigError):
        assert cls.token in PROXY_CONFIG_TOKENS
    assert len(set(PROXY_CONFIG_TOKENS)) == len(PROXY_CONFIG_TOKENS)


def test_cross_checks_run_after_parsers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = _file(tmp_path, _BLOCK)
    seen: list[ProxyConfig] = []

    def stub(proxy: ProxyConfig) -> None:
        seen.append(proxy)
        raise ConfigUnreadable

    assert load_proxy_config(config_path=base, environ={}) is not None
    monkeypatch.setattr(egress_config, "_CROSS_CHECKS", (stub,))
    with pytest.raises(ConfigUnreadable):
        load_proxy_config(config_path=base, environ={})
    assert len(seen) == 1 and seen[0].egress.hosts is not None


def test_proxy_config_is_frozen_and_defaults() -> None:
    egress = load_proxy_config(environ={}).egress
    proxy = ProxyConfig(egress=egress)
    assert proxy.overlay_keys is None
    with pytest.raises(dataclasses.FrozenInstanceError):
        cast(Any, proxy).overlay_keys = ()


def test_nothing_is_logged(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    base = _file(tmp_path, _BLOCK)
    overlay = _file(tmp_path, "egress:\n  allow_loopback: true\n", "o.yaml")
    load_proxy_config(config_path=base, environ={})
    load_proxy_config(config_path=base, environ={CONFIG_OVERLAY_ENV_VAR: str(overlay)})
    for path in (tmp_path / "nope.yaml", _file(tmp_path, "[1]", "b.yaml")):
        with pytest.raises(EgressConfigError):
            load_proxy_config(config_path=path, environ={})
    assert caplog.records == []


def test_load_does_not_import_the_api_or_torch() -> None:
    code = (
        "import sys\n"
        "from egress.config import load_proxy_config\n"
        "load_proxy_config(environ={})\n"
        "bad = [m for m in ('retrieval_app', 'torch') if m in sys.modules]\n"
        "sys.exit(1 if bad else 0)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=_REPO_ROOT, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
