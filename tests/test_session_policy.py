"""Origins and read/act origin sets: one canonical form, closed refusals."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from typing import Any

import pytest

from pipeline.session_policy import (
    MAX_ORIGINS_PER_SET,
    Origin,
    OriginSets,
    SessionPolicyError,
    SessionPolicyReason,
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
