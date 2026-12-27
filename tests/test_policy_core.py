"""The pure narrow-only resolver and the boot reader for the operator policy."""

from __future__ import annotations

import logging
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

import retrieval_app
from pipeline.config_overlay import merge_config_overlay
from pipeline.policy_config import (
    TRUSTED_ALSO_BLOCKED,
    PolicyConfigurationError,
    operator_policy_from_config,
)
from pipeline.policy_core import (
    IGNORED_TOKENS,
    ROUTES,
    EffectivePolicy,
    Enforcement,
    OperatorPolicy,
    RequestPolicyInputs,
    Route,
    resolve,
)

_SENTINEL = "sentinel-policy-7d1e"


def _op(**overrides: Any) -> OperatorPolicy:
    base: dict[str, Any] = {
        "trusted_domains": (".trusted.example",),
        "verified_domains": ("verified.example",),
        "fail_closed_floor": True,
        "threshold": 0.8,
        "threshold_ceiling": 0.9,
        "seed_blocklist": ("seed.example",),
    }
    return OperatorPolicy(**{**base, **overrides})


def test_the_default_extract_inputs_take_the_operator_values() -> None:
    effective = resolve(_op(), RequestPolicyInputs(), route="retrieve")
    assert effective == EffectivePolicy(
        fail_closed=True,
        threshold=0.8,
        trusted_domains=(".trusted.example",),
        verified_domains=("verified.example",),
        blocked_domains=("seed.example",),
        ignored=(),
    )


@pytest.mark.parametrize(
    ("floor", "requested", "expected", "ignored"),
    [
        (False, None, True, ()),  # absent = the model default True
        (False, True, True, ()),
        (False, False, False, ()),  # nothing imposed: the caller may turn it off
        (True, False, True, ("fail_closed_floor",)),
        (True, True, True, ()),
        (True, None, True, ()),
    ],
)
def test_fail_closed_can_be_set_on_but_not_off_under_the_floor(
    floor: bool, requested: bool | None, expected: bool, ignored: tuple[str, ...]
) -> None:
    effective = resolve(
        _op(fail_closed_floor=floor),
        RequestPolicyInputs(fail_closed=requested),
        route="retrieve",
    )
    assert effective.fail_closed is expected
    assert effective.ignored == ignored


@pytest.mark.parametrize(
    ("requested", "expected", "ignored"),
    [
        (None, 0.8, ()),
        (0.1, 0.1, ()),  # lowered
        (0.9, 0.9, ()),  # exactly the ceiling: accepted, nothing recorded
        (0.95, 0.9, ("threshold_ceiling",)),
        (1.0, 0.9, ("threshold_ceiling",)),
    ],
)
def test_threshold_can_be_lowered_but_never_raised_above_the_ceiling(
    requested: float | None, expected: float, ignored: tuple[str, ...]
) -> None:
    effective = resolve(
        _op(), RequestPolicyInputs(threshold=requested), route="retrieve"
    )
    assert effective.threshold == expected
    assert effective.ignored == ignored


@pytest.mark.parametrize(
    ("caller", "token"),
    [
        ((), ()),
        (("other.example",), ("trusted_not_granted",)),
        (("trusted.example",), ()),  # exact host under an operator wildcard
        (("a.trusted.example",), ()),
        ((".a.trusted.example",), ()),  # narrower wildcard
        ((".trusted.example",), ()),  # identical entry
        (("trusted.example", "other.example"), ("trusted_not_granted",)),
        (("nottrusted.example",), ("trusted_not_granted",)),  # no dot boundary
    ],
)
def test_a_caller_never_adds_a_trusted_host(
    caller: tuple[str, ...], token: tuple[str, ...]
) -> None:
    effective = resolve(
        _op(), RequestPolicyInputs(trusted_domains=caller), route="retrieve"
    )
    assert effective.trusted_domains == (".trusted.example",)
    assert effective.ignored == token


@pytest.mark.parametrize(
    ("caller", "token"),
    [
        (("verified.example",), ()),
        (("a.verified.example",), ("verified_not_granted",)),  # exact grant only
        ((".verified.example",), ("verified_not_granted",)),  # wider than exact
        (("trusted.example",), ("verified_not_granted",)),  # not cross-granted
    ],
)
def test_a_caller_never_adds_a_verified_host(
    caller: tuple[str, ...], token: tuple[str, ...]
) -> None:
    effective = resolve(
        _op(), RequestPolicyInputs(verified_domains=caller), route="retrieve"
    )
    assert effective.verified_domains == ("verified.example",)
    assert effective.ignored == token


def test_an_operator_list_is_kept_when_the_caller_sends_none() -> None:
    effective = resolve(
        _op(), RequestPolicyInputs(trusted_domains=("x.example",)), route="retrieve"
    )
    assert effective.trusted_domains == (".trusted.example",)
    assert effective.verified_domains == ("verified.example",)


def test_a_caller_adds_blocked_hosts_but_never_removes_operator_ones() -> None:
    effective = resolve(
        _op(),
        RequestPolicyInputs(blocked_domains=("evil.example", "seed.example")),
        route="retrieve",
    )
    assert effective.blocked_domains == ("seed.example", "evil.example")


def test_a_caller_blocked_operator_trusted_host_is_blocked() -> None:
    effective = resolve(
        _op(),
        RequestPolicyInputs(blocked_domains=("a.trusted.example",)),
        route="retrieve",
    )
    assert "a.trusted.example" in effective.blocked_domains
    assert effective.trusted_domains == (".trusted.example",)


def test_ignored_is_deduplicated_and_in_the_documented_order() -> None:
    effective = resolve(
        _op(),
        RequestPolicyInputs(
            fail_closed=False,
            threshold=1.0,
            trusted_domains=("a.example", "b.example"),
            verified_domains=("c.example", "d.example"),
        ),
        route="retrieve",
    )
    assert effective.ignored == IGNORED_TOKENS
    assert len(set(effective.ignored)) == len(effective.ignored)


# -- per-route enforcement -----------------------------------------------------


def _modes(*signals_only: Route) -> dict[Route, Enforcement]:
    return {
        route: "signals_only" if route in signals_only else "enforce"
        for route in ROUTES
    }


def test_every_route_enforces_by_default() -> None:
    assert dict(OperatorPolicy().route_enforcement) == _modes()
    for route in ROUTES:
        assert resolve(_op(), RequestPolicyInputs(), route=route).enforcement == (
            "enforce"
        )


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize(
    ("require", "expected"), [(False, "signals_only"), (True, "enforce")]
)
def test_signals_only_needs_the_operator_and_no_required_enforcement(
    route: Route, require: bool, expected: Enforcement
) -> None:
    operator = _op(route_enforcement=_modes(route))
    inputs = RequestPolicyInputs(require_enforcement=require)
    assert resolve(operator, inputs, route=route).enforcement == expected


@pytest.mark.parametrize("route", ROUTES)
def test_another_routes_signals_only_leaves_this_route_enforcing(route: Route) -> None:
    others: list[Route] = [r for r in ROUTES if r != route]
    operator = _op(route_enforcement=_modes(*others))
    assert resolve(operator, RequestPolicyInputs(), route=route).enforcement == (
        "enforce"
    )


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("require", [False, True])
@pytest.mark.parametrize("fail_closed", [None, False, True])
@pytest.mark.parametrize("threshold", [None, 0.0, 1.0])
def test_no_request_value_produces_signals_only_on_an_enforcing_route(
    route: Route, require: bool, fail_closed: bool | None, threshold: float | None
) -> None:
    others: list[Route] = [r for r in ROUTES if r != route]
    operator = _op(route_enforcement=_modes(*others))
    inputs = RequestPolicyInputs(
        fail_closed=fail_closed,
        threshold=threshold,
        trusted_domains=("a.example",),
        verified_domains=("b.example",),
        blocked_domains=("c.example",),
        require_enforcement=require,
    )
    assert resolve(operator, inputs, route=route).enforcement == "enforce"


def test_a_missing_route_in_the_operator_mapping_enforces() -> None:
    operator = _op(route_enforcement={"search": "signals_only"})
    effective = resolve(operator, RequestPolicyInputs(), route="retrieve")
    assert effective.enforcement == "enforce"


# -- boot reader ---------------------------------------------------------------


def _build(config: dict[str, Any], **kw: Any) -> OperatorPolicy:
    args: dict[str, Any] = {
        "threshold": 0.85,
        "fail_closed_floor": False,
        "explicit_ceiling": None,
        "seed_blocklist": (),
        "max_bytes": 4096,
        **kw,
    }
    return operator_policy_from_config(config, **args)


def test_the_ceiling_defaults_to_the_threshold_and_an_explicit_one_is_kept() -> None:
    assert _build({}).threshold_ceiling == 0.85
    assert _build({}, explicit_ceiling=1.0).threshold_ceiling == 1.0
    assert _build({}, explicit_ceiling=0.85).threshold_ceiling == 0.85


def test_the_operator_lists_are_normalised() -> None:
    policy = _build(
        {"policy": {"trusted_domains": [" .Docs.Example ", "docs.example"]}}
    )
    assert policy.trusted_domains == (".docs.example", "docs.example")


@pytest.mark.parametrize(
    ("config", "kw", "key", "reason"),
    [
        ({"policy": f"{_SENTINEL}"}, {}, "policy", "not_mapping"),
        (
            {"policy": {"trusted_domains": _SENTINEL}},
            {},
            "policy.trusted_domains",
            "not_list",
        ),
        (
            {"policy": {"verified_domains": {"a": 1}}},
            {},
            "policy.verified_domains",
            "not_list",
        ),
        (
            {"policy": {"trusted_domains": [3]}},
            {},
            "policy.trusted_domains",
            "invalid_entry",
        ),
        (
            {"policy": {"trusted_domains": [f"http://{_SENTINEL}.example/"]}},
            {},
            "policy.trusted_domains",
            "invalid_entry",
        ),
        (
            {"policy": {"verified_domains": [f"{_SENTINEL}"]}},
            {},
            "policy.verified_domains",
            "invalid_entry",
        ),
        (
            {"policy": {"trusted_domains": ["a.example"] * 1000}},
            {"max_bytes": 4096},
            "policy.trusted_domains",
            "too_large",
        ),
        ({"policy": {"nope": []}}, {}, "policy.nope", "unknown_key"),
        (
            {"policy": {f"BAD {_SENTINEL}": []}},
            {},
            "policy.<unprintable key>",
            "unknown_key",
        ),
        (
            {},
            {"explicit_ceiling": 0.5},
            "promptguard_threshold_ceiling",
            "below_threshold",
        ),
    ],
)
def test_boot_refuses_with_a_closed_token_naming_the_key_never_the_value(
    caplog: pytest.LogCaptureFixture,
    config: dict[str, Any],
    kw: dict[str, Any],
    key: str,
    reason: str,
) -> None:
    with caplog.at_level(logging.DEBUG), pytest.raises(PolicyConfigurationError) as e:
        _build(config, **kw)
    assert str(e.value) == f"{key}: {reason}"
    assert _SENTINEL not in caplog.text
    assert _SENTINEL not in str(e.value)
    assert f"key={key} reason={reason}" in caplog.text


def test_a_trust_entry_the_seed_blocklist_matches_warns_and_still_boots(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        policy = _build(
            {
                "policy": {
                    "trusted_domains": ["a.bad.example", "fine.example"],
                    "verified_domains": [".bad.example"],
                }
            },
            seed_blocklist=("bad.example",),
        )
    assert policy.trusted_domains == ("a.bad.example", "fine.example")
    messages = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert messages == [
        f"{TRUSTED_ALSO_BLOCKED} — key=policy.trusted_domains entries=1",
        f"{TRUSTED_ALSO_BLOCKED} — key=policy.verified_domains entries=1",
    ]
    assert "bad.example" not in caplog.text.replace("seed", "")


# -- config registration and overlay -------------------------------------------


def test_policy_and_its_leaves_are_known_keys() -> None:
    known = retrieval_app.KNOWN_CONFIG_KEYS
    assert {"policy", "policy.trusted_domains", "policy.verified_domains"} <= known
    assert (
        retrieval_app._warn_unknown_config_keys({"policy": {"trusted_domains": []}})
        == []
    )
    assert retrieval_app._warn_unknown_config_keys({"policy": {"x": []}}) == [
        "policy.x"
    ]


def test_the_overlay_merges_the_policy_block_leaf_by_leaf() -> None:
    base: dict[str, Any] = {"policy": {"trusted_domains": ["a.example"]}}
    merged, keys = merge_config_overlay(
        base,
        {"policy": {"verified_domains": ["b.example"]}},
        retrieval_app.KNOWN_CONFIG_KEYS,
    )
    assert merged["policy"] == {
        "trusted_domains": ["a.example"],
        "verified_domains": ["b.example"],
    }
    assert keys == ("policy.verified_domains",)
    assert base == {"policy": {"trusted_domains": ["a.example"]}}


def test_route_enforcement_defaults_to_enforce_at_boot() -> None:
    assert dict(_build({}).route_enforcement) == _modes()
    assert dict(_build({"policy": {"routes": {}}}).route_enforcement) == _modes()


def test_route_enforcement_is_read_per_route_at_boot() -> None:
    config = {"policy": {"routes": {"search": {"enforcement": "signals_only"}}}}
    assert dict(_build(config).route_enforcement) == _modes("search")


@pytest.mark.parametrize(
    ("routes", "key", "reason"),
    [
        (
            {"retrieve": {"enforcement": _SENTINEL}},
            "policy.routes.retrieve.enforcement",
            "unknown_value",
        ),
        (
            {"extract": {"enforcement": True}},
            "policy.routes.extract.enforcement",
            "unknown_value",
        ),
        ({"bogus": {}}, "policy.routes.bogus", "unknown_key"),
        ({"search": {"mode": "enforce"}}, "policy.routes.search.mode", "unknown_key"),
        ({"search": "signals_only"}, "policy.routes.search", "not_mapping"),
        ([_SENTINEL], "policy.routes", "not_mapping"),
    ],
)
def test_a_bad_route_enforcement_refuses_boot_with_a_closed_token(
    caplog: pytest.LogCaptureFixture, routes: object, key: str, reason: str
) -> None:
    with caplog.at_level(logging.DEBUG), pytest.raises(PolicyConfigurationError) as e:
        _build({"policy": {"routes": routes}})
    assert str(e.value) == f"{key}: {reason}"
    assert _SENTINEL not in caplog.text
    assert _SENTINEL not in str(e.value)


def test_the_route_keys_are_known_and_the_overlay_replaces_routes_whole() -> None:
    known = retrieval_app.KNOWN_CONFIG_KEYS
    for route in ROUTES:
        assert {
            "policy.routes",
            f"policy.routes.{route}",
            f"policy.routes.{route}.enforcement",
        } <= known
    assert retrieval_app._warn_unknown_config_keys({"policy": {"routes": {}}}) == []
    routes = {"search": {"enforcement": "signals_only"}}
    merged, keys = merge_config_overlay(
        {"policy": {"trusted_domains": []}},
        {"policy": {"routes": routes}},
        known,
    )
    assert merged["policy"] == {"trusted_domains": [], "routes": routes}
    assert keys == ("policy.routes",)


# -- lifespan -------------------------------------------------------------------


def _lifespan_imports() -> Any:
    import tests.test_app as t

    return t


async def test_the_lifespan_publishes_the_operator_policy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    t = _lifespan_imports()
    await t._boot_quietly(monkeypatch)
    baked = t._baked_config()
    monkeypatch.setattr(retrieval_app, "_load_config", lambda: deepcopy(baked))
    path = t._write_overlay(
        tmp_path,
        "policy:\n  trusted_domains: [.docs.example]\npromptguard_threshold: 0.7\n"
        "promptguard_threshold_ceiling: 0.9\n",
    )
    monkeypatch.setenv(retrieval_app.CONFIG_OVERLAY_ENV_VAR, str(path))
    async with t._running_app():
        operator = retrieval_app.app.state.operator_policy
        assert operator.trusted_domains == (".docs.example",)
        assert operator.threshold == 0.7
        assert operator.threshold_ceiling == 0.9


async def test_the_lifespan_refuses_a_ceiling_below_the_threshold(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    t = _lifespan_imports()
    await t._boot_quietly(monkeypatch)
    baked = t._baked_config()
    monkeypatch.setattr(retrieval_app, "_load_config", lambda: deepcopy(baked))
    path = t._write_overlay(tmp_path, "promptguard_threshold_ceiling: 0.5\n")
    monkeypatch.setenv(retrieval_app.CONFIG_OVERLAY_ENV_VAR, str(path))
    with pytest.raises(PolicyConfigurationError):
        async with t._running_app():
            pytest.fail("must refuse boot")
