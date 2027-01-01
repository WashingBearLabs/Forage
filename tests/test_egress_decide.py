"""The one decision function: every refusal token, every step's order."""

from __future__ import annotations

import asyncio
import logging
import random
import threading
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from typing import Any, cast

import pytest

import egress.decide as decide_module
from egress.config import egress_settings_from_config
from egress.decide import decide
from egress.resolve import Resolver
from egress.types import REFUSE_REASONS, Allowed, EgressConfig, Refused, RefuseReason

Answers = Sequence[tuple[str, int]]
Lookup = Callable[[str, int], Answers]


def make_config(
    *,
    hosts: object = ("*",),
    ports: object = (80, 443),
    seed: Sequence[str] = (),
    **block: object,
) -> EgressConfig:
    body: dict[str, object] = {
        "allowed_hosts": list(cast(tuple[str, ...], hosts))
        if isinstance(hosts, tuple)
        else hosts,
        "allowed_ports": list(cast(tuple[int, ...], ports))
        if isinstance(ports, tuple)
        else ports,
        **block,
    }
    return egress_settings_from_config({"egress": body, "seed_blocklist": list(seed)})


SHIPPED = make_config()


@pytest.fixture
def resolvers() -> Iterator[Callable[[Lookup], Resolver]]:
    built: list[Resolver] = []

    def make(lookup: Lookup) -> Resolver:
        resolver = Resolver(lookup, max_concurrency=2)
        built.append(resolver)
        return resolver

    yield make
    for resolver in built:
        resolver.close()


def fixed(*ips: str) -> Lookup:
    return lambda _h, _p: [(ip, 0) for ip in ips]


class Recorder:
    def __init__(self, lookup: Lookup) -> None:
        self.calls: list[str] = []
        self._lookup = lookup

    def __call__(self, host: str, port: int) -> Answers:
        self.calls.append(host)
        return self._lookup(host, port)


def _no_lookup(_h: str, _p: int) -> Answers:
    raise AssertionError("lookup must not be called")


def _raises(exc: Exception) -> Lookup:
    def lookup(_h: str, _p: int) -> Answers:
        raise exc

    return lookup


def _slow(_h: str, _p: int) -> Answers:
    threading.Event().wait(0.5)
    return [("8.8.8.8", 0)]


PUBLIC = fixed("8.8.8.8")


@dataclass
class Case:
    token: RefuseReason
    host: str
    port: int = 443
    config: EgressConfig = SHIPPED
    lookup: Lookup = PUBLIC
    session: frozenset[str] = frozenset()
    exc_type: str | None = None


CASES = [
    Case("allowlist_invalid", "example.com", config=make_config(hosts=[])),
    Case("ports_invalid", "example.com", config=make_config(ports="x")),
    Case("bad_port", "example.com", port=8080),
    Case("bad_host", "exa mple.com"),
    Case("denied_host", "example.com", session=frozenset({"example.com"})),
    Case("not_allowlisted", "other.com", config=make_config(hosts=["example.com"])),
    Case(
        "dns_timeout",
        "example.com",
        config=replace(SHIPPED, dns_timeout=0.1),
        lookup=_slow,
    ),
    Case("dns_failure", "example.com", lookup=_raises(OSError("nxdomain"))),
    Case("address_metadata", "metadata.google.internal"),
    Case("address_unspecified", "example.com", lookup=fixed("0.0.0.0")),
    Case("address_multicast", "example.com", lookup=fixed("224.0.0.1")),
    Case("address_reserved", "example.com", lookup=fixed("240.0.0.1")),
    Case("address_loopback", "localhost"),
    Case("address_link_local", "example.com", lookup=fixed("169.254.1.1")),
    Case(
        "address_private",
        "example.com",
        config=make_config(allow_private=False),
        lookup=fixed("10.0.0.1"),
    ),
    Case(
        "internal_error",
        "example.com",
        lookup=_raises(RuntimeError("boom")),
        exc_type="RuntimeError",
    ),
]


async def run(
    resolvers: Callable[[Lookup], Resolver],
    case: Case,
) -> Allowed | Refused:
    return await decide(
        case.host,
        case.port,
        case.config,
        resolvers(case.lookup),
        session_denied=case.session,
    )


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.token)
async def test_each_refusal_token_has_a_dedicated_case(
    case: Case, resolvers: Callable[[Lookup], Resolver]
) -> None:
    assert await run(resolvers, case) == Refused(case.token, exc_type=case.exc_type)


def test_cases_cover_exactly_the_closed_set() -> None:
    assert {c.token for c in CASES} == REFUSE_REASONS
    assert len(CASES) == len({c.token for c in CASES})


async def test_invalid_config_refuses_everything_without_lookup(
    resolvers: Callable[[Lookup], Resolver],
) -> None:
    rec = Recorder(fixed("8.8.8.8"))
    r = resolvers(rec)
    for config, token in cast(
        Sequence[tuple[EgressConfig, RefuseReason]],
        (
            (make_config(hosts=[]), "allowlist_invalid"),
            (make_config(ports=[]), "ports_invalid"),
        ),
    ):
        for host in ("example.com", "8.8.8.8", "localhost", "bad host"):
            assert await decide(host, 443, config, r) == Refused(token)
    assert rec.calls == []


async def test_steps_two_to_six_never_look_up(
    resolvers: Callable[[Lookup], Resolver],
) -> None:
    rec = Recorder(fixed("8.8.8.8"))
    r = resolvers(rec)
    listed = make_config(hosts=["example.com"], seed=["localhost"])
    assert await decide("example.com", 8080, listed, r) == Refused("bad_port")
    assert await decide("[::1]", 443, listed, r) == Refused("bad_host")
    assert await decide("metadata.goog", 443, listed, r) == Refused("address_metadata")
    assert await decide("localhost", 443, listed, r) == Refused("address_loopback")
    assert await decide(
        "example.com", 443, listed, r, session_denied=frozenset({"example.com"})
    ) == Refused("denied_host")
    assert await decide("other.com", 443, listed, r) == Refused("not_allowlisted")
    assert rec.calls == []


async def test_spelling_refusals(resolvers: Callable[[Lookup], Resolver]) -> None:
    r = resolvers(_no_lookup)
    for host, token in cast(
        Sequence[tuple[str, RefuseReason]],
        (
            ("metadata.google.internal", "address_metadata"),
            ("localhost", "address_loopback"),
            ("a.localhost", "address_loopback"),
            ("printer.local", "address_loopback"),
            ("fe80::1%eth0", "bad_host"),
            ("[::1]", "bad_host"),
        ),
    ):
        assert await decide(host, 443, SHIPPED, r) == Refused(token), host
    seeded = make_config(seed=["localhost"])
    assert await decide("localhost", 443, seeded, r) == Refused("address_loopback")


async def test_allowlist_matching(resolvers: Callable[[Lookup], Resolver]) -> None:
    r = resolvers(fixed("8.8.8.8"))
    exact = make_config(hosts=["example.com"])
    assert isinstance(await decide("example.com", 443, exact, r), Allowed)
    for host in ("a.example.com", "notexample.com", "example.com.evil.com"):
        assert await decide(host, 443, exact, r) == Refused("not_allowlisted")
    suffix = make_config(hosts=[".example.com"])
    for host in ("example.com", "a.example.com"):
        assert isinstance(await decide(host, 443, suffix, r), Allowed)
    lit = make_config(hosts=["10.0.0.5"])
    assert isinstance(await decide("10.0.0.5", 443, lit, r), Allowed)
    assert await decide("10.0.0.6", 443, lit, r) == Refused("not_allowlisted")
    for name in ("nas", "my_db"):
        out = await decide(name, 443, make_config(hosts=[name]), r)
        assert isinstance(out, Allowed) and out.host == name
    v6 = make_config(hosts=["2606:4700::1111"])
    out = await decide("2606:4700:0:0::1111", 443, v6, r)
    assert isinstance(out, Allowed)


async def test_denylist_matching(resolvers: Callable[[Lookup], Resolver]) -> None:
    lan = resolvers(fixed("192.168.1.1"))
    session = frozenset({"example.com"})
    for host in ("a.example.com", "example.com"):
        assert await decide(
            host, 443, SHIPPED, resolvers(fixed("8.8.8.8")), session_denied=session
        ) == Refused("denied_host")
    v4 = make_config(denied_hosts=["192.168.1.1"])
    assert await decide("::ffff:192.168.1.1", 443, v4, lan) == Refused("denied_host")
    assert await decide("nas.lan", 443, v4, lan) == Refused("denied_host")
    mapped = make_config(denied_hosts=["::ffff:192.168.1.1"])
    assert await decide("nas.lan", 443, mapped, lan) == Refused("denied_host")
    nat64 = make_config(denied_hosts=["64:ff9b::c0a8:101"])
    assert await decide("192.168.1.1", 443, nat64, lan) == Refused("denied_host")


async def test_shipped_config_allows(
    resolvers: Callable[[Lookup], Resolver],
) -> None:
    out = await decide("Example.COM.", 443, SHIPPED, resolvers(fixed("8.8.8.8")))
    assert isinstance(out, Allowed)
    assert out.host == "example.com"
    assert str(out.pin.ip) == "8.8.8.8" and out.pin.port == 443
    out = await decide("nas.lan", 443, SHIPPED, resolvers(fixed("192.168.1.10")))
    assert isinstance(out, Allowed)
    assert out.host == "nas.lan" and str(out.pin.ip) == "192.168.1.10"
    loop = make_config(allow_loopback=True)
    out = await decide("::1", 443, loop, resolvers(_no_lookup))
    assert isinstance(out, Allowed) and out.host == "::1"


async def test_session_denylist_is_narrow_only(
    resolvers: Callable[[Lookup], Resolver],
) -> None:
    rng = random.Random(0)
    configs = [
        SHIPPED,
        make_config(hosts=[".example.com", "10.0.0.5"]),
        make_config(denied_hosts=["bad.com"], allow_loopback=True),
        make_config(allow_private=False),
    ]
    hosts = [
        "example.com",
        "a.example.com",
        "other.org",
        "10.0.0.5",
        "8.8.8.8",
        "localhost",
        "::1",
        "bad.com",
        "bad host",
    ]
    ports = [80, 443, 8080]
    answers = [["8.8.8.8"], ["10.0.0.5"], ["127.0.0.1"], ["8.8.8.8", "10.0.0.5"]]
    denylists = [
        "example.com",
        "10.0.0.5",
        "8.8.8.8",
        "::ffff:8.8.8.8",
        "other.org",
        "nothing.net",
    ]
    for _ in range(200):
        config = rng.choice(configs)
        host = rng.choice(hosts)
        port = rng.choice(ports)
        resolver = resolvers(fixed(*rng.choice(answers)))
        extra = frozenset(rng.sample(denylists, rng.randint(0, 3)))
        base = await decide(host, port, config, resolver)
        narrowed = await decide(host, port, config, resolver, session_denied=extra)
        if isinstance(base, Refused):
            assert isinstance(narrowed, Refused)
        else:
            assert narrowed == base or narrowed == Refused("denied_host")


async def test_internal_error_from_inside_decide(
    resolvers: Callable[[Lookup], Resolver],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def explode(_raw: str) -> Any:
        raise KeyError("secret-sentinel")

    monkeypatch.setattr(decide_module, "canonical_host", explode)
    with caplog.at_level(logging.DEBUG):
        out = await decide("example.com", 443, SHIPPED, resolvers(fixed("8.8.8.8")))
    assert out == Refused("internal_error", exc_type="KeyError")
    assert caplog.records == []


async def test_cancellation_propagates(
    resolvers: Callable[[Lookup], Resolver],
) -> None:
    release = threading.Event()

    def hung(_h: str, _p: int) -> Answers:
        release.wait(5)
        return [("8.8.8.8", 0)]

    task = asyncio.ensure_future(decide("example.com", 443, SHIPPED, resolvers(hung)))
    try:
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()


async def test_refusals_log_nothing(
    resolvers: Callable[[Lookup], Resolver], caplog: pytest.LogCaptureFixture
) -> None:
    sentinel = "sentinel-xyz.example.com"
    r = resolvers(fixed("8.8.8.8"))
    with caplog.at_level(logging.DEBUG):
        await decide(sentinel, 8080, SHIPPED, r)
        await decide(sentinel, 443, make_config(hosts=["a.com"]), r)
        await decide(sentinel, 443, SHIPPED, r, session_denied=frozenset({sentinel}))
        await decide(sentinel, 443, make_config(hosts=[]), r)
        await decide(sentinel + "%x", 443, SHIPPED, r)
        await decide(sentinel, 443, SHIPPED, resolvers(fixed("127.0.0.1")))
    assert sentinel not in caplog.text
    assert caplog.records == []
