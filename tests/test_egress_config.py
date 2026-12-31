"""The operator's ``egress:`` block: defaults, soft-closed allowlists, refusals."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
import yaml

from egress import config as egress_config
from egress.config import (
    EGRESS_CONFIG_TOKENS,
    EgressConfigError,
    egress_settings_from_config,
)
from egress.hostnames import canonical_host
from egress.types import AddressClassSwitches, AnyHost, Invalid
from pipeline.config_load import (
    CONFIG_OVERLAY_ENV_VAR,
    KNOWN_CONFIG_KEYS,
    apply_config_overlay,
    load_config_file,
)
from pipeline.sanitizer_revision import (
    _REVISION_SOURCES,
    _ROOT_REVISION_SOURCES,
)
from url_validator import CanonicalHost, HostRejection

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SHIPPED_SWITCHES = AddressClassSwitches(
    private=True, loopback=False, link_local=False, metadata=False
)
_SENTINEL = "sentinel-7f3a"


def _shipped() -> dict[str, Any]:
    loaded = load_config_file(_REPO_ROOT / "config.yaml")
    assert loaded is not None
    return loaded


def _config(**leaves: Any) -> dict[str, Any]:
    """A healthy ``egress:`` block with the given leaves replaced."""
    block: dict[str, Any] = {"allowed_hosts": ["*"], "allowed_ports": [443]}
    return {"egress": block | leaves}


def test_no_egress_file_is_a_sanitizer_revision_source() -> None:
    sources: Sequence[str] = [*_REVISION_SOURCES, *_ROOT_REVISION_SOURCES]
    assert not [name for name in sources if "egress" in name]


def test_the_shipped_config_parses_to_the_shipped_policy() -> None:
    settings = egress_settings_from_config(_shipped())
    assert isinstance(settings.hosts, AnyHost)
    assert settings.ports == frozenset({80, 443})
    assert settings.switches == _SHIPPED_SWITCHES
    assert settings.denied == ()
    assert settings.dns_timeout == 5.0
    assert settings.degraded_reasons() == ()
    assert settings.invalid_detail() == ()
    assert settings.hosts_label() == "any"


@pytest.mark.parametrize(
    ("value", "code"),
    [
        ([], "allowed_hosts_empty"),
        ("example.com", "allowed_hosts_not_list"),
        (None, "allowed_hosts_not_list"),
        (["*", "example.com"], "allowed_hosts_star_mixed"),
        ([3], "allowed_hosts_bad_entry:0"),
        (["http://x"], "allowed_hosts_bad_entry:0"),
        (["fe80::1%eth0"], "allowed_hosts_bad_entry:0"),
        (["[::1]"], "allowed_hosts_bad_entry:0"),
        ([".lan"], "allowed_hosts_bad_entry:0"),
        ([".10.0.0.5"], "allowed_hosts_bad_entry:0"),
        (["-bad_"], "allowed_hosts_bad_entry:0"),
        (["x:80"], "allowed_hosts_bad_entry:0"),
        (["x/path"], "allowed_hosts_bad_entry:0"),
        (["a..b"], "allowed_hosts_bad_entry:0"),
        ([".".join(["a" * 63] * 4)], "allowed_hosts_bad_entry:0"),
        (["ok.example", "http://x"], "allowed_hosts_bad_entry:1"),
        (["a" * 60 + ".example"] * 2000, "allowed_hosts_over_budget"),
    ],
)
def test_a_broken_host_allowlist_is_invalid(value: object, code: str) -> None:
    settings = egress_settings_from_config(_config(allowed_hosts=value))
    assert isinstance(settings.hosts, Invalid)
    assert settings.degraded_reasons() == ("allowlist_invalid",)
    assert settings.hosts_label() == "invalid"
    assert settings.invalid_detail() == (code,)


def test_the_host_budget_is_the_configured_one() -> None:
    config = _config(allowed_hosts=["a" * 60 + ".example"] * 100)
    assert egress_settings_from_config(config).degraded_reasons() == ()
    config["policy_domain_entries_max_bytes"] = 4096
    assert egress_settings_from_config(config).invalid_detail() == (
        "allowed_hosts_over_budget",
    )


@pytest.mark.parametrize(
    ("value", "code"),
    [
        ([0], "allowed_ports_bad_entry:0"),
        ([65536], "allowed_ports_bad_entry:0"),
        (["443"], "allowed_ports_bad_entry:0"),
        ([True], "allowed_ports_bad_entry:0"),
        ([443, 80.0], "allowed_ports_bad_entry:1"),
        ([], "allowed_ports_empty"),
        (443, "allowed_ports_not_list"),
        (["*", 443], "allowed_ports_star_mixed"),
    ],
)
def test_a_broken_port_allowlist_is_invalid(value: object, code: str) -> None:
    settings = egress_settings_from_config(_config(allowed_ports=value))
    assert isinstance(settings.ports, Invalid)
    assert settings.degraded_reasons() == ("ports_invalid",)
    assert settings.invalid_detail() == (code,)
    assert settings.hosts_label() == "any"


def test_the_port_range_is_inclusive() -> None:
    settings = egress_settings_from_config(_config(allowed_ports=[1, 65535]))
    assert settings.ports == frozenset({1, 65535})


@pytest.mark.parametrize("config", [{}, {"seed_blocklist": []}, {"egress": {}}])
def test_missing_allowlists_refuse_everything_and_say_so(
    config: dict[str, Any],
) -> None:
    settings = egress_settings_from_config(config)
    assert settings.degraded_reasons() == ("allowlist_invalid", "ports_invalid")
    assert settings.hosts_label() == "invalid"
    assert settings.invalid_detail() == (
        "allowed_hosts_missing",
        "allowed_ports_missing",
    )


def test_no_invalid_detail_code_carries_entry_text() -> None:
    settings = egress_settings_from_config(
        _config(allowed_hosts=["ok.example", f"http://{_SENTINEL}"])
    )
    assert settings.invalid_detail() == ("allowed_hosts_bad_entry:1",)
    assert _SENTINEL not in repr(settings.invalid_detail())


@pytest.mark.parametrize(
    ("entries", "expected"),
    [
        (["nas"], ("nas",)),
        (["my_db"], ("my_db",)),
        (["db_1.lan"], ("db_1.lan",)),
        (["My_DB."], ("my_db",)),
        (["printer.lan", ".home.arpa"], ("printer.lan", ".home.arpa")),
        (["10.0.0.5", "::1"], ("10.0.0.5", "::1")),
        (["Example.COM."], ("example.com",)),
    ],
)
def test_accepted_entries_keep_their_canonical_form(
    entries: list[str], expected: tuple[str, ...]
) -> None:
    settings = egress_settings_from_config(_config(allowed_hosts=entries))
    assert settings.hosts == expected
    assert settings.hosts_label() == "listed"


@pytest.mark.parametrize(
    "raw",
    [
        "a_%b",
        "[a_b]",
        "a_b..",
        "-a_b",
        "a_b-",
        "a_.-b",
        "a_b c",
        "_" * 64,
        ".".join(["a_" * 31] * 5),
        # U+212A KELVIN SIGN lower-cases to ASCII "k".
        "\u212a_b",
    ],
)
def test_the_underscore_path_accepts_only_clean_ascii_names(raw: str) -> None:
    assert isinstance(canonical_host(raw), HostRejection)


def test_the_underscore_path_returns_a_name() -> None:
    assert canonical_host("_Svc.My_DB.") == CanonicalHost(
        host="_svc.my_db", kind="name", address=None
    )


def test_the_shipped_seed_blocklist_normalises_without_a_rejection() -> None:
    seed = _shipped()["seed_blocklist"]
    settings = egress_settings_from_config({"seed_blocklist": seed})
    assert len(settings.denied) == len(set(seed))


def test_the_denylist_is_the_union_without_duplicates_or_leading_dots() -> None:
    config = _config(denied_hosts=["my_db", "fe80::1", ".Bad.Example", "nas"])
    config["seed_blocklist"] = ["evil.example", "bad.example"]
    assert egress_settings_from_config(config).denied == (
        "evil.example",
        "bad.example",
        "my_db",
        "fe80::1",
        "nas",
    )


@pytest.mark.parametrize(
    ("config", "token"),
    [
        ({"egress": _SENTINEL}, "egress_not_mapping"),
        ({"egress": None}, "egress_not_mapping"),
        (_config(**{_SENTINEL: 1}), "egress_unknown_key"),
        (_config(allow_private=_SENTINEL), "egress_switch_not_bool"),
        (_config(allow_loopback=_SENTINEL), "egress_switch_not_bool"),
        (_config(allow_link_local=1), "egress_switch_not_bool"),
        (_config(allow_metadata=None), "egress_switch_not_bool"),
        (_config(dns_timeout_seconds=_SENTINEL), "egress_timeout_out_of_range"),
        (_config(denied_hosts=_SENTINEL), "egress_denied_host_invalid"),
        (_config(denied_hosts=[3]), "egress_denied_host_invalid"),
        (_config(denied_hosts=[f"http://{_SENTINEL}"]), "egress_denied_host_invalid"),
        (_config(denied_hosts=["fe80::1%eth0"]), "egress_denied_host_invalid"),
        (_config(denied_hosts=[".lan"]), "egress_denied_host_invalid"),
        ({"seed_blocklist": _SENTINEL}, "seed_blocklist_invalid"),
        ({"seed_blocklist": None}, "seed_blocklist_invalid"),
        ({"seed_blocklist": [f"{_SENTINEL}/x"]}, "seed_blocklist_invalid"),
    ],
)
def test_loud_errors_are_closed_tokens(config: dict[str, Any], token: str) -> None:
    with pytest.raises(EgressConfigError) as raised:
        egress_settings_from_config(config)
    assert str(raised.value) == token
    assert token in EGRESS_CONFIG_TOKENS
    assert _SENTINEL not in str(raised.value)


def test_every_token_has_its_own_error_class() -> None:
    tokens = [cls.token for cls in EgressConfigError.__subclasses__()]
    # US-006 adds the file and overlay refusals as further direct subclasses.
    assert sorted(tokens) == sorted(egress_config.PROXY_CONFIG_TOKENS)
    assert set(EGRESS_CONFIG_TOKENS) <= set(tokens)
    for cls in EgressConfigError.__subclasses__():
        assert str(cls(_SENTINEL)) == cls.token


@pytest.mark.parametrize(
    "value", [0.49, 30.01, True, float("nan"), float("inf"), "5", 10**400]
)
def test_an_out_of_range_dns_timeout_refuses(value: object) -> None:
    with pytest.raises(egress_config.EgressTimeoutOutOfRange) as raised:
        egress_settings_from_config(_config(dns_timeout_seconds=value))
    assert str(raised.value) == "egress_timeout_out_of_range"


@pytest.mark.parametrize("value", [0.5, 30])
def test_the_dns_timeout_bounds_are_inclusive(value: float) -> None:
    settings = egress_settings_from_config(_config(dns_timeout_seconds=value))
    assert settings.dns_timeout == value


def test_a_partial_block_takes_the_shipped_defaults() -> None:
    settings = egress_settings_from_config(_config())
    assert settings.switches == _SHIPPED_SWITCHES
    assert settings.denied == ()
    assert settings.dns_timeout == 5.0


def test_an_overlay_sets_one_switch_and_keeps_the_rest(tmp_path: Path) -> None:
    overlay = tmp_path / "overlay.yaml"
    overlay.write_text(yaml.safe_dump({"egress": {"allow_loopback": True}}))
    merged, keys = apply_config_overlay(
        _shipped(), KNOWN_CONFIG_KEYS, {CONFIG_OVERLAY_ENV_VAR: str(overlay)}
    )
    settings = egress_settings_from_config(merged)
    assert keys == ("egress.allow_loopback",)
    assert settings.switches.loopback is True
    assert settings.switches.private is True
    assert settings.ports == frozenset({80, 443})


def test_importing_the_module_loads_neither_the_app_nor_torch() -> None:
    code = (
        "import sys\n"
        "import egress.config\n"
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
