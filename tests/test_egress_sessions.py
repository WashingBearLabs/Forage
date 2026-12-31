"""The session table (injected clocks, no sockets) and its flat config keys."""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from egress import sessions as sessions_module
from egress.bounds import Bounds, ListenerConfig, SessionsConfig
from egress.config import (
    CONFIG_OVERLAY_ENV_VAR,
    EGRESS_CONFIG_TOKENS,
    EgressConfigError,
    ProxyConfig,
    check_registry_dir,
    load_proxy_config,
)
from egress.registry_protocol import SessionCredential
from egress.sessions import (
    MIN_LEASE_SECONDS,
    SessionRefusedError,
    SessionTable,
    effective_session_cap,
    sessions_settings_from_config,
)
from egress.types import EgressConfig
from pipeline.session_policy import (
    SCHEMA_VERSION,
    Origin,
    OriginSets,
    SessionPolicy,
)

_ROOT = Path(__file__).resolve().parent.parent
SENTINEL = "SENTINEL-9f3a-do-not-echo"
MAX_SESSIONS = 4
MAX_LEASE = 900


def _policy(denied: tuple[str, ...] = ("evil.example",)) -> SessionPolicy:
    return SessionPolicy(
        schema_version=SCHEMA_VERSION,
        origin_sets=OriginSets(
            read=frozenset({Origin.parse("https://example.com")}), act=frozenset()
        ),
        denied_hosts=frozenset(denied),
        fail_closed=False,
        threshold=0.5,
    )


def _table(max_sessions: int = MAX_SESSIONS) -> SessionTable:
    return SessionTable(max_sessions, MAX_LEASE)


def _refusal(call: Any) -> str:
    with pytest.raises(SessionRefusedError) as info:
        call()
    return info.value.reason


# -- identity ---------------------------------------------------------------


def test_register_issues_proxy_identity() -> None:
    cred = _table().register(_policy(), 60, 0.0, 1000.0)
    assert len(cred.id) == 32
    assert all(c in "0123456789abcdef" for c in cred.id)
    assert len(cred.secret) >= 43


def test_register_redraws_ids_that_collide(monkeypatch: pytest.MonkeyPatch) -> None:
    table = _table()
    live = table.register(_policy(), 60, 0.0, 0.0)
    dead = table.register(_policy(), 60, 0.0, 0.0)
    table.revoke(dead.id, 1.0)
    draws = iter([live.id, dead.id, "f" * 32])

    def token_hex(_nbytes: int) -> str:
        return next(draws)

    monkeypatch.setattr(sessions_module.secrets, "token_hex", token_hex)
    fresh = table.register(_policy(), 60, 2.0, 0.0)
    assert fresh.id == "f" * 32


def test_table_holds_no_secret_anywhere() -> None:
    table = _table()
    cred = table.register(_policy(), 60, 0.0, 0.0)
    secret = cred.secret
    needles: tuple[object, ...] = (secret, secret.encode())
    seen: set[int] = set()

    def walk(value: object) -> None:
        if id(value) in seen:
            return
        seen.add(id(value))
        assert value not in needles
        if isinstance(value, dict):
            for k, v in cast(dict[object, object], value).items():
                walk(k)
                walk(v)
        elif isinstance(value, list | set | frozenset | tuple):
            for item in cast(Iterable[object], value):
                walk(item)
        elif dataclasses.is_dataclass(value) and not isinstance(value, type):
            for f in dataclasses.fields(value):
                walk(getattr(value, f.name))

    walk(vars(table))
    assert secret not in repr(table)


# -- capacity, authenticate, clocks ----------------------------------------


def test_lapsed_unreaped_session_does_not_block_registration() -> None:
    table = _table()
    table.register(_policy(), 30, 0.0, 0.0)
    for _ in range(MAX_SESSIONS - 1):
        table.register(_policy(), 600, 0.0, 0.0)
    assert _refusal(lambda: table.register(_policy(), 60, 29.0, 0.0)) == (
        "too_many_sessions"
    )
    assert table.register(_policy(), 60, 30.0, 0.0)


def test_authenticate_states() -> None:
    table = _table()
    live = table.register(_policy(), 60, 0.0, 0.0)
    revoked = table.register(_policy(), 60, 0.0, 0.0)
    table.revoke(revoked.id, 1.0)
    lapsed = table.register(_policy(), 30, 0.0, 0.0)
    assert table.authenticate(live.id, live.secret, 2.0) == "live"
    assert table.authenticate(revoked.id, revoked.secret, 2.0) == "closed"
    assert table.authenticate(lapsed.id, lapsed.secret, 40.0) == "closed"
    table.expire(40.0)
    assert table.authenticate(lapsed.id, lapsed.secret, 40.0) == "closed"
    assert table.authenticate(live.id, "wrong", 2.0) == "unknown"
    assert table.authenticate(revoked.id, "wrong", 2.0) == "unknown"
    assert table.authenticate("0" * 32, live.secret, 2.0) == "unknown"


def test_the_expiry_instant_is_closed_before_expire_runs() -> None:
    table = _table()
    cred = table.register(_policy(), 30, 10.0, 0.0)
    assert table.authenticate(cred.id, cred.secret, 39.999) == "live"
    assert table.is_live(cred.id, 39.999)
    assert table.authenticate(cred.id, cred.secret, 40.0) == "closed"
    assert not table.is_live(cred.id, 40.0)
    assert _refusal(lambda: table.renew(cred.id, 60, 40.0, 0.0)) == "session_closed"
    assert table.live_count(40.0) == 0


def test_renew() -> None:
    table = _table()
    cred = table.register(_policy(), 60, 0.0, 100.0)
    assert table.renew(cred.id, 120, 50.0, 200.0) == 320
    assert table.is_live(cred.id, 169.0)
    assert not table.is_live(cred.id, 170.0)  # now + lease, not old expiry + lease
    for bad in (MIN_LEASE_SECONDS - 1, MAX_LEASE + 1):
        assert _refusal(lambda lease=bad: table.renew(cred.id, lease, 51.0, 0.0)) == (
            "bad_lease"
        )
    assert _refusal(lambda: table.renew("a" * 32, 60, 0.0, 0.0)) == "unknown_session"
    table.revoke(cred.id, 60.0)
    assert _refusal(lambda: table.renew(cred.id, 60, 61.0, 0.0)) == "session_closed"


def test_revoke() -> None:
    table = _table()
    cred = table.register(_policy(), 60, 0.0, 0.0)
    table.revoke(cred.id, 1.0)
    assert table.authenticate(cred.id, cred.secret, 1.0) == "closed"
    table.revoke(cred.id, 2.0)  # a closed id is a no-op success
    assert _refusal(lambda: table.revoke("b" * 32, 2.0)) == "unknown_session"


def test_lease_and_capacity_boundaries() -> None:
    table = _table()
    assert table.register(_policy(), MIN_LEASE_SECONDS, 0.0, 0.0)
    assert table.register(_policy(), MAX_LEASE, 0.0, 0.0)
    for bad in (MIN_LEASE_SECONDS - 1, MAX_LEASE + 1):
        assert _refusal(
            lambda lease=bad: table.register(_policy(), lease, 0.0, 0.0)
        ) == ("bad_lease")
    table.register(_policy(), 60, 0.0, 0.0)
    table.register(_policy(), 60, 0.0, 0.0)
    assert _refusal(lambda: table.register(_policy(), 60, 0.0, 0.0)) == (
        "too_many_sessions"
    )


def test_tombstones_are_bounded_oldest_first() -> None:
    table = SessionTable(1, MAX_LEASE)
    creds: list[SessionCredential] = []
    for tick in range(5):
        cred = table.register(_policy(), 60, float(tick), 0.0)
        table.revoke(cred.id, float(tick))
        creds.append(cred)
    assert table.authenticate(creds[0].id, creds[0].secret, 9.0) == "unknown"
    for cred in creds[1:]:
        assert table.authenticate(cred.id, cred.secret, 9.0) == "closed"


def test_expire_and_live_count_agree() -> None:
    table = _table()
    short = table.register(_policy(), 30, 0.0, 0.0)
    long = table.register(_policy(), 600, 0.0, 0.0)
    assert table.live_count(29.0) == 2
    assert table.expire(29.0) == []
    assert table.live_count(30.0) == 1
    assert table.expire(30.0) == [short.id]
    assert table.expire(30.0) == []
    assert table.live_count(30.0) == 1
    assert table.is_live(long.id, 30.0)
    assert table.max_sessions == MAX_SESSIONS


def test_wire_expires_uses_the_wall_clock() -> None:
    table = _table()
    cred = table.register(_policy(), 90, 5.5, 1_700_000_000.75)
    assert cred.expires_at == int(1_700_000_000.75 + 90)


def test_denied_hosts_are_kept_for_decide() -> None:
    table = _table()
    cred = table.register(_policy(("a.example", "b.example")), 60, 0.0, 0.0)
    session = table.live_session(cred.id, 1.0)
    assert session is not None
    assert session.denied_hosts == frozenset({"a.example", "b.example"})
    assert table.live_session(cred.id, 60.0) is None


def test_a_fresh_table_does_not_know_another_tables_credential() -> None:
    cred = _table().register(_policy(), 60, 0.0, 0.0)
    assert _table().authenticate(cred.id, cred.secret, 1.0) == "unknown"


# -- config -----------------------------------------------------------------


def _parse(**leaves: Any) -> SessionsConfig:
    return sessions_settings_from_config({"egress": leaves})


def _config_refusal(**leaves: Any) -> str:
    with pytest.raises(EgressConfigError) as info:
        _parse(**leaves)
    assert info.value.__cause__ is None
    return str(info.value)


def test_shipped_config_yields_the_defaults() -> None:
    shipped = yaml.safe_load((_ROOT / "config.yaml").read_text())["egress"]
    expected = SessionsConfig()
    for field in dataclasses.fields(SessionsConfig):
        assert shipped[field.name] == getattr(expected, field.name)
    assert _parse() == expected
    assert load_proxy_config(environ={}).sessions == expected
    assert ProxyConfig(egress=EgressConfig.__new__(EgressConfig)).sessions == expected


@pytest.mark.parametrize(
    ("name", "bad"),
    [
        ("max_sessions", 0),
        ("max_sessions", 1025),
        ("max_lease_seconds", 59),
        ("max_lease_seconds", 3601),
        ("max_connections_per_session", 0),
        ("max_connections_per_session", 4097),
        ("max_sessions", True),
        ("max_lease_seconds", True),
        ("max_connections_per_session", True),
        ("max_sessions", SENTINEL),
        ("max_lease_seconds", SENTINEL),
        ("max_connections_per_session", SENTINEL),
        ("max_sessions", 1.5),
    ],
)
def test_out_of_range_integers_refuse_boot(name: str, bad: object) -> None:
    assert _config_refusal(**{name: bad}) == "sessions_invalid"


@pytest.mark.parametrize(
    ("name", "good"),
    [
        ("max_sessions", 1),
        ("max_sessions", 1024),
        ("max_lease_seconds", 60),
        ("max_lease_seconds", 3600),
        ("max_connections_per_session", 1),
        ("max_connections_per_session", 4096),
    ],
)
def test_range_edges_are_accepted(name: str, good: int) -> None:
    assert getattr(_parse(**{name: good}), name) == good


@pytest.mark.parametrize("name", ["registry_socket_path", "registry_key_file"])
@pytest.mark.parametrize("bad", ["", "relative/path.sock", SENTINEL, 5, None, ["/a"]])
def test_registry_paths_must_be_absolute_strings(name: str, bad: object) -> None:
    assert _config_refusal(**{name: bad}) == "registry_path_invalid"


def test_tokens_join_the_config_vocabulary() -> None:
    assert "sessions_invalid" in EGRESS_CONFIG_TOKENS
    assert "registry_path_invalid" in EGRESS_CONFIG_TOKENS


def test_connection_cap_is_clamped_not_refused() -> None:
    cfg = ProxyConfig(
        egress=EgressConfig.__new__(EgressConfig),
        bounds=Bounds(max_connections=8),
        sessions=SessionsConfig(max_connections_per_session=64),
    )
    assert effective_session_cap(cfg) == 8
    assert cfg.sessions.max_connections_per_session == 64
    roomy = dataclasses.replace(cfg, bounds=Bounds(max_connections=256))
    assert effective_session_cap(roomy) == 64


def _load(tmp_path: Path, **leaves: Any) -> ProxyConfig:
    base = yaml.safe_load((_ROOT / "config.yaml").read_text())
    base["egress"].update(leaves)
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(base))
    return load_proxy_config(config_path=path, environ={})


def test_loaded_config_clamps_via_max_connections(tmp_path: Path) -> None:
    proxy = _load(tmp_path, max_connections=8, max_connections_per_session=64)
    assert proxy.sessions.max_connections_per_session == 64
    assert effective_session_cap(proxy) == 8


@pytest.mark.parametrize(
    "leaves",
    [
        {"registry_socket_path": "/run/forage/egress/proxy.sock"},
        {"registry_socket_path": "/run/forage/egress/background.sock"},
        {"registry_socket_path": "/run/forage/egress/registry.sock"},
        {"socket_path": "/x/a.sock", "registry_socket_path": "/x/b.sock"},
        {"background_socket_path": "/y/a.sock", "registry_socket_path": "/y/../y/b"},
    ],
)
def test_registry_socket_needs_its_own_directory(
    tmp_path: Path, leaves: dict[str, str]
) -> None:
    with pytest.raises(EgressConfigError) as info:
        _load(tmp_path, **leaves)
    assert str(info.value) == "registry_path_invalid"


def test_check_registry_dir_accepts_the_shipped_layout() -> None:
    check_registry_dir(
        ProxyConfig(
            egress=EgressConfig.__new__(EgressConfig),
            listener=ListenerConfig(),
            sessions=SessionsConfig(),
        )
    )


def test_an_overlay_of_one_key_leaves_the_rest_shipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    overlay = tmp_path / "overlay.yaml"
    overlay.write_text("egress:\n  max_sessions: 7\n")
    monkeypatch.setenv(CONFIG_OVERLAY_ENV_VAR, str(overlay))
    proxy = load_proxy_config()
    assert proxy.sessions == dataclasses.replace(SessionsConfig(), max_sessions=7)


def test_unknown_egress_leaf_is_still_refused(tmp_path: Path) -> None:
    with pytest.raises(EgressConfigError) as info:
        _load(tmp_path, max_session=3)
    assert str(info.value) == "egress_unknown_key"
