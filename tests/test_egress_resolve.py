"""The bounded resolver: thread bound, deadline, classification and pinning."""

from __future__ import annotations

import asyncio
import logging
import socket
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import fields
from ipaddress import ip_address

import pytest

from egress.resolve import Resolver, default_lookup
from egress.types import (
    REFUSE_REASONS,
    AddressClassSwitches,
    Pinned,
    Refused,
    ResolvedAddress,
)
from url_validator import CanonicalHost

Answers = Sequence[tuple[str, int]]
Make = Callable[..., Resolver]

SHIPPED = AddressClassSwitches(
    private=True, loopback=False, link_local=False, metadata=False
)


def name(host: str = "example.com") -> CanonicalHost:
    return CanonicalHost(host=host, kind="name", address=None)


def literal(text: str) -> CanonicalHost:
    ip = ip_address(text)
    return CanonicalHost(
        host=text, kind="ipv4" if ip.version == 4 else "ipv6", address=ip
    )


@pytest.fixture
def resolver() -> Iterator[Make]:
    built: list[Resolver] = []

    def make(lookup: Callable[[str, int], Answers], **kw: int) -> Resolver:
        r = Resolver(lookup, **kw)
        built.append(r)
        return r

    yield make
    for r in built:
        r.close()


def fixed(*ips: str) -> Callable[[str, int], Answers]:
    return lambda _h, _p: [(ip, 0) for ip in ips]


async def pin(
    r: Resolver, switches: AddressClassSwitches = SHIPPED, **kw: float
) -> tuple[list[ResolvedAddress], Pinned] | Refused:
    return await r.resolve_and_pin(name(), 443, switches, timeout=kw.get("timeout", 2))


async def test_literal_never_reaches_lookup(resolver: Make) -> None:
    calls: list[str] = []

    def lookup(h: str, p: int) -> Answers:
        calls.append(h)
        return []

    r = resolver(lookup)
    for text in ("8.8.8.8", "2606:4700::1111"):
        out = await r.resolve_and_pin(literal(text), 443, SHIPPED, timeout=1)
        assert not isinstance(out, Refused)
        assert out[1].scope_id == 0
    assert calls == []


async def test_timeout_yields_dns_timeout(resolver: Make) -> None:
    release = threading.Event()

    def lookup(_h: str, _p: int) -> Answers:
        release.wait(3)
        return []

    r = resolver(lookup)
    start = time.monotonic()
    out = await pin(r, timeout=0.2)
    assert out == Refused("dns_timeout")
    assert time.monotonic() - start < 0.7
    release.set()


async def test_thread_bound(resolver: Make) -> None:
    lock = threading.Lock()
    state = {"now": 0, "peak": 0}

    def lookup(_h: str, _p: int) -> Answers:
        with lock:
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
        time.sleep(1.0)
        with lock:
            state["now"] -= 1
        return [("8.8.8.8", 0)]

    r = resolver(lookup, max_concurrency=4)
    start = time.monotonic()
    outs = await asyncio.gather(*(pin(r, timeout=0.2) for _ in range(20)))
    assert time.monotonic() - start < 0.7
    assert all(o == Refused("dns_timeout") for o in outs)
    assert state["peak"] <= 4
    assert await asyncio.wait_for(asyncio.to_thread(lambda: 1), 0.5) == 1
    await asyncio.sleep(1.2)  # drain
    r2 = resolver(fixed("8.8.8.8"))
    assert not isinstance(await pin(r2), Refused)


async def test_queue_wait_counts(resolver: Make) -> None:
    release = threading.Event()
    seen: list[str] = []

    def lookup(h: str, _p: int) -> Answers:
        seen.append(h)
        release.wait(3)
        return [("8.8.8.8", 0)]

    r = resolver(lookup, max_concurrency=1)
    hung = asyncio.create_task(
        r.resolve_and_pin(name("a.test"), 443, SHIPPED, timeout=2)
    )
    await asyncio.sleep(0.1)
    start = time.monotonic()
    out = await r.resolve_and_pin(name("b.test"), 443, SHIPPED, timeout=0.3)
    assert out == Refused("dns_timeout")
    assert time.monotonic() - start < 0.8
    release.set()
    await hung
    await asyncio.sleep(0.1)
    assert seen == ["a.test"]


async def test_admission_is_bounded_while_workers_are_wedged(resolver: Make) -> None:
    """A stalled DNS server cannot grow the queue without limit."""
    release = threading.Event()
    calls: list[str] = []

    def lookup(h: str, _p: int) -> Answers:
        calls.append(h)
        release.wait(5)
        return [("8.8.8.8", 0)]

    r = resolver(lookup, max_concurrency=1, max_pending=3)
    held = [
        asyncio.create_task(
            r.resolve_and_pin(name(f"h{i}.test"), 443, SHIPPED, timeout=5)
        )
        for i in range(3)
    ]
    await asyncio.sleep(0.1)
    assert r.pending == 3
    start = time.monotonic()
    over = await r.resolve_and_pin(name("over.test"), 443, SHIPPED, timeout=5)
    assert over == Refused("dns_timeout")
    assert time.monotonic() - start < 0.2  # refused at once, not after a wait
    assert r.pending == 3
    release.set()
    outs = await asyncio.gather(*held)
    assert not any(isinstance(o, Refused) for o in outs)
    assert "over.test" not in calls
    await asyncio.sleep(0.05)
    assert r.pending == 0
    assert not isinstance(await pin(r), Refused)


async def test_timed_out_jobs_release_their_slot(resolver: Make) -> None:
    release = threading.Event()

    def lookup(_h: str, _p: int) -> Answers:
        release.wait(5)
        return [("8.8.8.8", 0)]

    r = resolver(lookup, max_concurrency=1, max_pending=2)
    outs = await asyncio.gather(*(pin(r, timeout=0.1) for _ in range(2)))
    assert all(o == Refused("dns_timeout") for o in outs)
    release.set()
    deadline = time.monotonic() + 2
    while r.pending and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    assert r.pending == 0


def test_max_pending_below_concurrency_is_rejected() -> None:
    with pytest.raises(ValueError, match="max_pending"):
        Resolver(fixed("8.8.8.8"), max_concurrency=2, max_pending=1)


def _two_loops_case(resolver: Make) -> None:
    async def run() -> None:
        r = resolver(fixed("8.8.8.8"))
        assert not isinstance(await pin(r), Refused)

    asyncio.run(run())
    asyncio.run(run())


def test_two_successive_event_loops(resolver: Make) -> None:
    _two_loops_case(resolver)


def _wait_dead(resolvers: list[Resolver], limit: float) -> bool:
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        if not any(t.is_alive() for r in resolvers for t in r._workers):
            return True
        time.sleep(0.01)
    return False


def test_close_stops_idle_workers() -> None:
    r = Resolver(fixed("8.8.8.8"), max_concurrency=8)
    assert len(r._workers) == 8
    assert all(t.is_alive() and t in threading.enumerate() for t in r._workers)
    r.close()
    r.close()
    assert _wait_dead([r], 1)


def test_many_resolvers_leave_no_threads() -> None:
    built = [Resolver(fixed("8.8.8.8"), max_concurrency=2) for _ in range(200)]
    for r in built:
        r.close()
    assert _wait_dead(built, 3)


async def test_closed_resolver_rejects_work() -> None:
    r = Resolver(fixed("8.8.8.8"), max_concurrency=1)
    r.close()
    with pytest.raises(RuntimeError):
        await pin(r)


def _raiser(exc: BaseException) -> Callable[[str, int], Answers]:
    def lookup(_h: str, _p: int) -> Answers:
        raise exc

    return lookup


@pytest.mark.parametrize(
    "lookup",
    [
        _raiser(socket.gaierror(-2, "x")),
        _raiser(OSError("x")),
        _raiser(UnicodeError("x")),
        fixed(),
        fixed("not-an-ip"),
    ],
)
async def test_dns_failure(
    resolver: Make, lookup: Callable[[str, int], Answers]
) -> None:
    assert await pin(resolver(lookup)) == Refused("dns_failure")


async def test_other_exceptions_propagate(resolver: Make) -> None:
    with pytest.raises(ValueError):
        await pin(resolver(_raiser(ValueError("x"))))


LOOPBACK_ON = AddressClassSwitches(
    private=True, loopback=True, link_local=False, metadata=False
)
LINK_ON = AddressClassSwitches(
    private=True, loopback=False, link_local=True, metadata=False
)
BOTH_OFF = AddressClassSwitches(
    private=True, loopback=False, link_local=False, metadata=False
)


async def test_mixed_answers(resolver: Make) -> None:
    mixed = resolver(fixed("8.8.8.8", "127.0.0.1"))
    assert await pin(mixed) == Refused("address_loopback")
    assert not isinstance(await pin(mixed, LOOPBACK_ON), Refused)
    meta = resolver(fixed("8.8.8.8", "169.254.169.254"))
    assert await pin(meta, LINK_ON) == Refused("address_metadata")
    nat = resolver(fixed("64:ff9b::a9fe:a9fe"))
    assert await pin(nat) == Refused("address_metadata")
    assert await pin(resolver(fixed("127.0.0.1", "224.0.0.1"))) == Refused(
        "address_multicast"
    )
    assert await pin(resolver(fixed("169.254.1.1", "127.0.0.1")), BOTH_OFF) == Refused(
        "address_loopback"
    )
    assert await pin(resolver(fixed("0.0.0.0"))) == Refused("address_unspecified")
    assert await pin(resolver(fixed("240.0.0.1"))) == Refused("address_reserved")
    assert await pin(resolver(fixed("169.254.1.1"))) == Refused("address_link_local")
    assert await pin(
        resolver(fixed("10.0.0.1")),
        AddressClassSwitches(
            private=False, loopback=False, link_local=False, metadata=False
        ),
    ) == Refused("address_private")
    assert {
        "address_metadata",
        "address_unspecified",
        "address_multicast",
        "address_reserved",
        "address_loopback",
        "address_link_local",
        "address_private",
    } <= REFUSE_REASONS


def fixed_scoped(_h: str, _p: int) -> Answers:
    return [("fe80::1", 3)]


async def test_pinning(resolver: Make) -> None:
    out = await pin(resolver(fixed("2606:4700::1111", "8.8.8.8")))
    assert not isinstance(out, Refused)
    assert out[1].ip == ip_address("8.8.8.8")
    assert len(out[0]) == 2

    out = await pin(resolver(fixed("2606:4700::1111")))
    assert not isinstance(out, Refused)
    assert out[1].ip == ip_address("2606:4700::1111")
    assert out[1].port == 443

    out = await pin(resolver(fixed("8.8.8.8", "1.1.1.1", "8.8.8.8")))
    assert not isinstance(out, Refused)
    assert out[1].ip == ip_address("8.8.8.8")
    assert [a.ip for a in out[0]] == [ip_address("8.8.8.8"), ip_address("1.1.1.1")]

    assert {f.name for f in fields(Pinned)} == {"ip", "port", "scope_id"}

    out = await pin(resolver(fixed_scoped), LINK_ON)
    assert not isinstance(out, Refused)
    assert out[1].scope_id == 3


async def test_no_logging_of_host_or_exception(
    resolver: Make, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    host, secret = "sentinel-host.test", "sentinel-exc-text"
    r = resolver(_raiser(OSError(secret)))
    out = await r.resolve_and_pin(name(host), 443, SHIPPED, timeout=1)
    assert out == Refused("dns_failure")
    for rec in caplog.records:
        text = rec.getMessage()
        assert host not in text
        assert secret not in text


def test_default_lookup_shapes(monkeypatch: pytest.MonkeyPatch) -> None:
    infos: list[tuple[int, int, int, str, tuple[object, ...]]] = [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443)),
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("fe80::1%eth0", 443, 0, 3)),
    ]

    def fake(
        *_args: object, **_kwargs: object
    ) -> list[tuple[int, int, int, str, tuple[object, ...]]]:
        return infos

    monkeypatch.setattr(socket, "getaddrinfo", fake)
    assert default_lookup("x", 443) == [("8.8.8.8", 0), ("fe80::1", 3)]
