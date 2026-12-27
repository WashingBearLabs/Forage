"""Origin sets and session snapshots: one canonical form, closed refusals."""

from __future__ import annotations

import json
import random
from dataclasses import FrozenInstanceError, replace
from typing import Any

import pytest

from pipeline.policy_core import EffectivePolicy
from pipeline.session_policy import (
    MAX_ORIGINS_PER_SET,
    MAX_SESSION_DENIED,
    MAX_SNAPSHOT_BYTES,
    Origin,
    OriginSets,
    SessionNarrowing,
    SessionPolicy,
    SessionPolicyError,
    SessionPolicyReason,
    derive,
    is_within,
    parse,
    serialise,
)


def _origins(count: int) -> frozenset[Origin]:
    return frozenset(Origin.parse(f"https://h{n}.example") for n in range(count))


@pytest.mark.parametrize(
    "spellings",
    [
        [
            "https://Example.COM",
            "https://example.com:443",
            "https://example.com/",
            "HTTPS://example.com:0443",
        ],
        ["https://[::1]", "https://[0:0:0:0:0:0:0:1]", "https://[::1]:443/"],
        ["http://bücher.example", "http://xn--bcher-kva.example:80"],
    ],
)
def test_equivalent_spellings_are_one_origin(spellings: list[str]) -> None:
    parsed = [Origin.parse(text) for text in spellings]
    assert len(set(parsed)) == 1
    assert len({hash(origin) for origin in parsed}) == 1


def test_stored_form() -> None:
    assert Origin.parse("https://bücher.example") == Origin(
        "https", "xn--bcher-kva.example", 443
    )
    ipv6 = Origin.parse("http://[2001:DB8:0:0:0:0:0:1]:8080")
    assert (ipv6.host, ipv6.bare_host, ipv6.port) == (
        "[2001:db8::1]",
        "2001:db8::1",
        8080,
    )
    assert Origin.parse("http://127.0.0.1:65535").host == "127.0.0.1"


def test_scheme_and_port_distinguish_origins() -> None:
    assert Origin.parse("http://example.com") != Origin.parse("https://example.com")
    assert Origin.parse("https://example.com:444") != Origin.parse(
        "https://example.com"
    )


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("ftp://example.com", "unsupported_scheme"),
        ("ws://example.com", "unsupported_scheme"),
        ("file:///etc/passwd", "unsupported_scheme"),
        ("://example.com", "unsupported_scheme"),
        ("example.com", "malformed"),
        ("https:example.com", "malformed"),
        ("", "malformed"),
        ("https://user@example.com", "userinfo"),
        ("https://user:secret@example.com", "userinfo"),
        ("https://@example.com", "userinfo"),
        ("https://example.com/path", "path"),
        ("https://example.com//", "path"),
        ("https://example.com?q=1", "query"),
        ("https://example.com?", "query"),
        ("https://example.com/?", "query"),
        ("https://example.com#x", "fragment"),
        ("https://example.com#", "fragment"),
        ("https://example.com:", "empty_port"),
        ("https://[::1]:", "empty_port"),
        ("https://example.com:0", "port_out_of_range"),
        ("https://example.com:65536", "port_out_of_range"),
        ("https://example.com:" + "9" * 5000, "port_out_of_range"),
        ("https://example.com:+443", "invalid_port"),
        ("https://example.com:4_43", "invalid_port"),
        ("https://example.com:\u0664\u0664\u0663", "invalid_port"),
        ("https://example.com:\uff14\uff14\uff13", "invalid_port"),
        ("https://example.com.", "trailing_dot"),
        ("https://example.com..", "trailing_dot"),
        ("https://example.com\u3002", "trailing_dot"),
        ("https://example.com\uff0e", "trailing_dot"),
        ("https://example.com.\u00ad", "trailing_dot"),
        (" https://example.com", "whitespace"),
        ("https://example.com ", "whitespace"),
        ("https://exa mple.com", "whitespace"),
        ("https://exa\u00a0mple.com", "whitespace"),
        ("https://exa\tmple.com", "control_character"),
        ("https://example.com\n", "control_character"),
        ("https://example.com\x00", "control_character"),
        ("https:\\\\example.com", "backslash"),
        ("https://example.com\\", "backslash"),
        ("https://ex%61mple.com", "percent"),
        ("https://[fe80::1%25eth0]", "percent"),
        ("https://[::ffff:127.0.0.1]", "ipv4_mapped"),
        ("https://[::ffff:7f00:1]", "ipv4_mapped"),
        ("https://", "invalid_host"),
        ("https://:443", "invalid_host"),
        ("https://::1", "invalid_host"),
        ("https://[::1", "invalid_host"),
        ("https://[::1]x", "invalid_host"),
        ("https://[1.2.3.4]", "invalid_host"),
        ("https://under_score.example", "invalid_host"),
        ("https://a..example", "invalid_host"),
        ("https://2130706433", "invalid_host"),
        ("https://127.1", "invalid_host"),
        ("https://*.example.com", "invalid_host"),
        ("https://example.com\uff0fpath", "invalid_host"),
        ("https://\ud800.example", "invalid_host"),
    ],
)
def test_refusals_carry_a_closed_token(text: str, reason: SessionPolicyReason) -> None:
    with pytest.raises(SessionPolicyError) as caught:
        Origin.parse(text)
    assert caught.value.reason == reason


@pytest.mark.parametrize(
    "text",
    [
        "https://user:sentinel-7d1e@example.com",
        "https://example.com/sentinel-7d1e",
        "https://example.com:sentinel-7d1e",
        "https://[sentinel-7d1e]",
        "https://sentinel_7d1e",
        "sentinel-7d1e://example.com",
        "https://[fe80::1%25sentinel-7d1e]",
    ],
)
def test_refusal_never_contains_the_input(text: str) -> None:
    with pytest.raises(SessionPolicyError) as caught:
        Origin.parse(text)
    error = caught.value
    assert str(error) == error.reason
    assert "7d1e" not in repr(error)
    # A chained parser error would print the input in any traceback.
    assert error.__cause__ is None
    assert error.__context__ is None


@pytest.mark.parametrize(
    ("scheme", "host", "port", "reason"),
    [
        ("ftp", "example.com", 21, "unsupported_scheme"),
        ("https", "Example.com", 443, "non_canonical_host"),
        ("https", "[0:0:0:0:0:0:0:1]", 443, "non_canonical_host"),
        ("https", "::1", 443, "invalid_host"),
        ("https", "[fe80::1%eth0]", 443, "percent"),
        ("https", "example.com/x", 443, "invalid_host"),
        ("https", "example.com", 0, "port_out_of_range"),
        ("https", "example.com", True, "invalid_port"),
    ],
)
def test_constructor_refuses_non_canonical_values(
    scheme: Any, host: str, port: int, reason: SessionPolicyReason
) -> None:
    with pytest.raises(SessionPolicyError) as caught:
        Origin(scheme, host, port)
    assert caught.value.reason == reason


def test_origin_sets_accept_act_within_read_and_the_maximum_size() -> None:
    full = _origins(MAX_ORIGINS_PER_SET)
    sets = OriginSets(read=full, act=full)
    assert len(sets.read) == len(sets.act) == 64
    assert OriginSets(read=full, act=frozenset()).act == frozenset()


def test_duplicate_spellings_collapse() -> None:
    sets = OriginSets(
        read=frozenset(
            {Origin.parse("https://a.example"), Origin.parse("https://A.example:443")}
        ),
        act=frozenset(),
    )
    assert len(sets.read) == 1


@pytest.mark.parametrize(
    ("read", "act", "reason"),
    [
        (0, 0, "empty_read_set"),
        (1, 2, "act_not_in_read"),
        (65, 0, "too_many_origins"),
        (65, 65, "too_many_origins"),
        (1, 65, "too_many_origins"),
    ],
)
def test_origin_sets_refusals(read: int, act: int, reason: str) -> None:
    with pytest.raises(SessionPolicyError) as caught:
        OriginSets(read=_origins(read), act=_origins(act))
    assert caught.value.reason == reason


def test_both_types_are_immutable_and_hashable() -> None:
    origin = Origin.parse("https://a.example")
    # Typed `Any` to hand the constructor the mutable set its annotation forbids.
    mutable: Any = {origin}
    sets = OriginSets(read=mutable, act=mutable)
    mutable.add(Origin.parse("https://b.example"))
    assert sets.read == frozenset({origin})
    assert hash(sets) == hash(OriginSets(frozenset({origin}), frozenset({origin})))
    for target, name in ((origin, "port"), (sets, "act")):
        with pytest.raises(FrozenInstanceError):
            setattr(target, name, None)


_ORIGIN_POOL = [
    "https://a.example",
    "http://a.example",
    "https://b.example:8443",
    "https://bücher.example",
    "https://93.184.216.34",
    "http://[2606:4700::1111]:8080",
]
_DENY_POOL = [
    "evil.test",
    "Tracker.TEST",
    ".ads.test",
    "bücher.test",
    "10.0.0.1",
    "2001:DB8::1",
    "intranet",
]


def _effective(
    *, threshold: float = 0.85, fail_closed: bool = True, blocked: tuple[str, ...] = ()
) -> EffectivePolicy:
    return EffectivePolicy(
        fail_closed=fail_closed,
        threshold=threshold,
        trusted_domains=(),
        verified_domains=(),
        blocked_domains=blocked,
    )


def _sets(*texts: str) -> OriginSets:
    origins = frozenset(Origin.parse(text) for text in texts or ("https://a.example",))
    return OriginSets(read=origins, act=frozenset())


Case = tuple[EffectivePolicy, OriginSets, SessionNarrowing]


def _cases(count: int = 300) -> list[Case]:
    rng = random.Random(20261227)
    cases: list[Case] = []
    for _ in range(count):
        # `_effective` takes canonical entries, as `resolve` hands them over.
        blocked = rng.sample(
            ["evil.test", "ads.test", "xn--bcher-kva.test", "10.0.0.1", "intranet"],
            rng.randint(0, 4),
        )
        effective = _effective(
            threshold=rng.choice([0.0, 0.5, 0.85, 1.0, rng.random()]),
            fail_closed=rng.random() < 0.5,
            blocked=tuple(blocked),
        )
        read = rng.sample(_ORIGIN_POOL, rng.randint(1, len(_ORIGIN_POOL)))
        origins = [Origin.parse(text) for text in read]
        sets = OriginSets(
            read=frozenset(origins),
            act=frozenset(origins[: rng.randint(0, len(origins))]),
        )
        narrowing = SessionNarrowing(
            denied_hosts=tuple(rng.sample(_DENY_POOL, rng.choice([0, 0, 1, 3, 7]))),
            threshold=rng.choice(
                [
                    None,
                    0.0,
                    effective.threshold,
                    effective.threshold / 2,
                    min(1.0, effective.threshold + 0.1),
                    1.0,
                    7.0,
                ]
            ),
            fail_closed=rng.choice([None, True]),
        )
        cases.append((effective, sets, narrowing))
    return cases


def test_derive_is_never_looser_than_its_policy() -> None:
    cases = _cases()
    assert len(cases) >= 200
    for effective, sets, narrowing in cases:
        snapshot = derive(effective, sets, narrowing)
        assert snapshot.threshold <= effective.threshold
        assert snapshot.fail_closed or not effective.fail_closed
        assert snapshot.denied_hosts >= set(effective.blocked_domains)
        assert is_within(snapshot, effective)
        widened = narrowing.threshold is not None and (
            narrowing.threshold > effective.threshold
        )
        assert snapshot.ignored == (("threshold_not_lowered",) if widened else ())


def test_every_generated_case_round_trips_deterministically() -> None:
    for effective, sets, narrowing in _cases():
        snapshot = derive(effective, sets, narrowing)
        data = serialise(snapshot)
        assert parse(data) == snapshot
        assert serialise(parse(data)) == data


def test_narrowing_applies_in_the_tightening_direction() -> None:
    snapshot = derive(
        _effective(fail_closed=False, blocked=("evil.test",)),
        _sets(),
        SessionNarrowing(denied_hosts=(".Ads.TEST",), threshold=0.4, fail_closed=True),
    )
    assert snapshot.threshold == 0.4
    assert snapshot.fail_closed is True
    assert snapshot.denied_hosts == {"evil.test", "ads.test"}
    assert snapshot.ignored == ()


def test_a_threshold_above_the_effective_one_is_recorded_not_applied() -> None:
    snapshot = derive(_effective(), _sets(), SessionNarrowing(threshold=0.9))
    assert snapshot.threshold == 0.85
    assert snapshot.ignored == ("threshold_not_lowered",)


def test_is_within_rejects_each_loosening() -> None:
    effective = _effective(blocked=("evil.test", "ads.test"))
    snapshot = derive(effective, _sets(), SessionNarrowing())
    assert is_within(snapshot, effective)
    assert not is_within(replace(snapshot, threshold=0.86), effective)
    assert not is_within(replace(snapshot, fail_closed=False), effective)
    missing = replace(snapshot, denied_hosts=frozenset({"evil.test"}))
    assert not is_within(missing, effective)
    # A policy tightened after the snapshot was made.
    assert not is_within(snapshot, _effective(threshold=0.5))
    # An entry that cannot be normalised is not silently treated as covered.
    assert not is_within(snapshot, _effective(blocked=("under_score.test",)))


@pytest.mark.parametrize(
    "narrowing",
    [
        {"fail_closed": False},
        {"threshold": True},
        {"threshold": -0.1},
        {"threshold": float("nan")},
    ],
)
def test_narrowing_refuses_what_it_cannot_express(narrowing: dict[str, Any]) -> None:
    with pytest.raises(SessionPolicyError):
        SessionNarrowing(**narrowing)


def test_extra_denied_hosts_are_capped() -> None:
    hosts = tuple(f"d{n}.test" for n in range(MAX_SESSION_DENIED + 1))
    at_cap = SessionNarrowing(denied_hosts=hosts[:-1])
    assert len(derive(_effective(), _sets(), at_cap).denied_hosts) == 256
    with pytest.raises(SessionPolicyError) as caught:
        SessionNarrowing(denied_hosts=hosts)
    assert caught.value.reason == "too_many_denied_hosts"


@pytest.mark.parametrize("entry", ["under_score.test", ".test", "[::1]", "::1%é"])
def test_derive_refuses_a_denied_host_it_would_have_to_drop(entry: str) -> None:
    with pytest.raises(SessionPolicyError) as caught:
        derive(_effective(), _sets(), SessionNarrowing(denied_hosts=(entry,)))
    assert caught.value.reason == "invalid_denied_host"


_REFUSED_ORIGINS = [
    ("https://evil.test", "denied_origin"),
    ("https://sub.evil.test", "denied_origin"),
    ("https://[2606:4700::1111]", "denied_origin"),
    ("http://localhost", "private_origin"),
    ("http://api.localhost", "private_origin"),
    ("http://printer.local", "private_origin"),
    ("http://127.0.0.1", "private_origin"),
    ("http://10.1.2.3", "private_origin"),
    ("http://169.254.169.254", "private_origin"),
    ("http://[::1]", "private_origin"),
    ("http://[fd00::1]", "private_origin"),
    ("http://[64:ff9b::7f00:1]", "private_origin"),
]
_DENIED = ("evil.test", "2606:4700:0:0:0:0:0:1111")


def _document(**changes: Any) -> dict[str, Any]:
    snapshot = derive(
        _effective(blocked=_DENIED), _sets("https://a.example"), SessionNarrowing()
    )
    return {**json.loads(serialise(snapshot)), **changes}


def _origin_document(text: str) -> dict[str, Any]:
    origin = Origin.parse(text)
    return {"scheme": origin.scheme, "host": origin.host, "port": origin.port}


@pytest.mark.parametrize(("text", "reason"), _REFUSED_ORIGINS)
def test_derive_and_parse_refuse_denied_and_private_origins(
    text: str, reason: str
) -> None:
    with pytest.raises(SessionPolicyError) as derived:
        derive(_effective(blocked=_DENIED), _sets(text), SessionNarrowing())
    sets = {"read": [_origin_document(text)], "act": []}
    with pytest.raises(SessionPolicyError) as parsed:
        parse(json.dumps(_document(origin_sets=sets)).encode())
    assert derived.value.reason == parsed.value.reason == reason


def _encoded(**changes: Any) -> bytes:
    return json.dumps(_document(**changes)).encode()


def _without(key: str) -> bytes:
    document = _document()
    del document[key]
    return json.dumps(document).encode()


def _with_origin(**changes: Any) -> bytes:
    origin = {**_origin_document("https://a.example"), **changes}
    return _encoded(origin_sets={"read": [origin], "act": []})


def _raw(old: str, new: str) -> bytes:
    text = json.dumps(_document())
    assert old in text
    return text.replace(old, new, 1).encode()


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        (_raw('"fail_closed"', '"ignored": [], "fail_closed"'), "duplicate_key"),
        (_raw('"port": 443', '"port": 1, "port": 443'), "duplicate_key"),
        (_raw("0.85", "NaN"), "non_finite_number"),
        (_raw("0.85", "-Infinity"), "non_finite_number"),
        (_raw("0.85", "1e999"), "invalid_threshold"),
        (_raw("0.85", "9" * 400), "invalid_threshold"),
        (_raw("0.85", "9" * 5000), "invalid_json"),
        (_encoded(threshold=1.01), "invalid_threshold"),
        (_encoded(threshold=-0.01), "invalid_threshold"),
        (_encoded(threshold="0.5"), "invalid_threshold"),
        (_encoded(threshold=None), "invalid_threshold"),
        (_encoded(threshold=True), "invalid_threshold"),
        (_encoded(schema_version=True), "invalid_schema_version"),
        (_encoded(schema_version=1.0), "invalid_schema_version"),
        (_encoded(schema_version=2), "unknown_schema_version"),
        (_encoded(schema_version=2, new_field=1), "unknown_schema_version"),
        (_without("schema_version"), "missing_schema_version"),
        (_without("denied_hosts"), "missing_key"),
        (_encoded(extra=1), "unknown_key"),
        (_encoded(fail_closed=1), "invalid_fail_closed"),
        (_with_origin(port=True), "invalid_port"),
        (_with_origin(port="443"), "invalid_port"),
        (_with_origin(port=0), "port_out_of_range"),
        (_with_origin(scheme="ftp"), "unsupported_scheme"),
        (_with_origin(host="A.example"), "non_canonical_host"),
        (_with_origin(host="a.example/x"), "invalid_host"),
        (_with_origin(host=5), "invalid_shape"),
        (_with_origin(path="/"), "unknown_key"),
        (_encoded(origin_sets={"read": [], "act": []}), "empty_read_set"),
        (
            _encoded(
                origin_sets={
                    "read": [_origin_document("https://a.example")],
                    "act": [_origin_document("https://b.example")],
                }
            ),
            "act_not_in_read",
        ),
        (
            _encoded(
                origin_sets={
                    "read": [_origin_document("https://a.example")] * 2,
                    "act": [],
                }
            ),
            "invalid_shape",
        ),
        (_encoded(origin_sets={"read": "x", "act": []}), "invalid_shape"),
        (_encoded(origin_sets=[]), "invalid_shape"),
        (_encoded(denied_hosts=["Evil.test"]), "invalid_denied_host"),
        (_encoded(denied_hosts=[".evil.test"]), "invalid_denied_host"),
        (_encoded(denied_hosts=[1]), "invalid_shape"),
        (_encoded(ignored=["sentinel"]), "invalid_ignored"),
        (b"[]", "invalid_shape"),
        (b"", "invalid_json"),
        (b"{", "invalid_json"),
        (b"[" * 100_000, "invalid_json"),
        (b"\xff\xfe", "invalid_encoding"),
        (json.dumps(_document()).encode("utf-16"), "invalid_encoding"),
        (b" " * (MAX_SNAPSHOT_BYTES + 1), "snapshot_oversize"),
        # Over the cap and not UTF-8: the size is checked on the raw bytes.
        (b"\xff" * (MAX_SNAPSHOT_BYTES + 1), "snapshot_oversize"),
    ],
)
def test_parse_refusals_carry_a_closed_token(
    data: bytes, reason: SessionPolicyReason
) -> None:
    with pytest.raises(SessionPolicyError) as caught:
        parse(data)
    assert caught.value.reason == reason
    assert str(caught.value) == reason
    assert caught.value.__context__ is None


def test_derive_and_parse_refuse_an_oversize_snapshot() -> None:
    blocked = tuple(f"{'a' * 60}.h{n}.test" for n in range(16_000))
    with pytest.raises(SessionPolicyError) as derived:
        derive(_effective(blocked=blocked), _sets(), SessionNarrowing())
    assert derived.value.reason == "snapshot_oversize"


def test_the_byte_cap_is_exact() -> None:
    base = derive(_effective(), _sets(), SessionNarrowing())
    # Each entry adds its length, two quotes and (after the first) a comma.
    spare = MAX_SNAPSHOT_BYTES - len(serialise(base)) + 1
    # 52-byte hosts, 55 with punctuation; one is held back to be padded.
    hosts = [f"{'a' * 40}.h{n:05}.test" for n in range(spare // 55 - 1)]
    spare -= sum(len(host) + 3 for host in hosts)
    # Split into labels, which may not exceed 63 bytes each.
    labels = ("b" * 20 + ".") * 2
    pad = labels + "b" * (spare - 3 - len(".test") - len(labels))
    full = replace(base, denied_hosts=frozenset([*hosts, f"{pad}.test"]))
    data = serialise(full)
    assert len(data) == MAX_SNAPSHOT_BYTES
    assert parse(data) == full
    with pytest.raises(SessionPolicyError) as caught:
        replace(base, denied_hosts=frozenset([*hosts, f"{pad}b.test"]))
    assert caught.value.reason == "snapshot_oversize"


def test_equal_snapshots_give_identical_bytes() -> None:
    first = derive(
        _effective(threshold=0.0, blocked=("b.test", "a.test")),
        _sets("https://a.example", "https://b.example"),
        SessionNarrowing(),
    )
    second = derive(
        _effective(threshold=-0.0, blocked=("a.test", "b.test", "a.test")),
        _sets("https://B.example:443", "https://a.example/"),
        SessionNarrowing(),
    )
    assert first == second
    assert serialise(first) == serialise(second)


def test_the_serialised_form_is_exactly_the_documented_one() -> None:
    sets = _sets("https://a.example")
    snapshot = SessionPolicy(
        schema_version=1,
        origin_sets=OriginSets(read=sets.read, act=sets.read),
        denied_hosts=frozenset({"z.test", "a.test"}),
        fail_closed=True,
        threshold=0.5,
    )
    origin = b'{"host":"a.example","port":443,"scheme":"https"}'
    assert serialise(snapshot) == (
        b'{"denied_hosts":["a.test","z.test"],"fail_closed":true,"ignored":[],'
        b'"origin_sets":{"act":[' + origin + b'],"read":[' + origin + b"]},"
        b'"schema_version":1,"threshold":0.5}'
    )
