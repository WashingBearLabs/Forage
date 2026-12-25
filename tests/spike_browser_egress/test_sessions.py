"""Hermetic tests for per-session proxy credentials and the registration channel.

Spec 2 US-002. The proxy runs in-process over in-memory streams (one test uses a
real unix socket, which the autouse guard allows); DNS is a patched
``socket.getaddrinfo``; the clock is injected.

test_mapping:
  spikes/browser_egress/sessions.py: tests/spike_browser_egress/test_sessions.py
  spikes/browser_egress/session_check.py: tests/spike_browser_egress/test_sessions.py
  spikes/browser_egress/compose.sessions.yml:
    tests/spike_browser_egress/test_sessions.py
  spikes/browser_egress/compose.sessions.none.yml:
    tests/spike_browser_egress/test_sessions.py
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import logging
import re
import shutil
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from spikes.browser_egress import (
    browser_launch,
    controller,
    proxy,
    relay,
    session_check,
    sessions,
)
from spikes.browser_egress.proxy import EgressProxy, Listeners, ProxyConfig
from spikes.browser_egress.sessions import RegistryError, SessionTable
from tests.spike_browser_egress.test_proxy import FakeWriter, Resolver, Upstream

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SPIKE = _REPO_ROOT / "spikes" / "browser_egress"
_FIXTURE = Path(__file__).parent / "fixtures" / "sessions.yaml"
_PUBLIC = "93.184.216.34"
_KEY = b"registry-key-sentinel-0123456789abcdef"
_ID_A = "aaaaaaaaaaaaaaaa"
_ID_B = "bbbbbbbbbbbbbbbb"
_SECRET_A = "SECRET-sentinel-A-0123456789abcdef"
_SECRET_B = "SECRET-sentinel-B-0123456789abcdef"
_TABLE = {
    "example.com": [_PUBLIC],
    "example.org": ["93.184.216.35"],
    "iana.org": ["192.0.43.8"],
    "www.iana.org": ["192.0.43.8"],
}
_ALLOWLIST = "example.com,example.org,iana.org,www.iana.org"


@pytest.fixture
def short_dir() -> Iterator[Path]:
    # AF_UNIX paths are short (104 bytes on macOS); pytest's tmp_path is not.
    path = Path(tempfile.mkdtemp(prefix="egs", dir="/tmp"))
    yield path
    shutil.rmtree(path, ignore_errors=True)


@pytest.fixture(autouse=True)
def validator_at_info() -> Iterator[None]:
    """As the entrypoint does: ``url_validator``'s URL-bearing debug line stays off."""
    log = logging.getLogger("url_validator")
    before = log.level
    log.setLevel(logging.INFO)
    yield
    log.setLevel(before)


@pytest.fixture
def resolver(monkeypatch: pytest.MonkeyPatch) -> Resolver:
    fake = Resolver(_TABLE)
    monkeypatch.setattr("url_validator.socket.getaddrinfo", fake)
    return fake


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _basic(session_id: str, secret: str) -> str:
    token = base64.b64encode(f"{session_id}:{secret}".encode()).decode()
    return f"Proxy-Authorization: Basic {token}\r\n"


def _get(host: str, auth: str = "") -> bytes:
    return f"GET http://{host}/ HTTP/1.1\r\nHost: {host}\r\n{auth}\r\n".encode()


def _connect(target: str, auth: str = "") -> bytes:
    return f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n{auth}\r\n".encode()


class World:
    """One proxy with a session table, a clock and a registry key."""

    def __init__(self, upstream: Upstream | None = None) -> None:
        self.clock = Clock()
        self.table = SessionTable(
            proxy.parse_allowlist(_ALLOWLIST) or (), clock=self.clock
        )
        self.upstream = upstream or Upstream(b"")
        self.egress = EgressProxy(
            ProxyConfig(proxy.parse_allowlist(_ALLOWLIST)),
            self.upstream,
            table=self.table,
            registry_key=_KEY,
        )

    def use(self, upstream: Upstream) -> None:
        self.upstream = upstream
        self.egress._connect = upstream  # pyright: ignore[reportPrivateUsage]

    def add(self, session_id: str, secret: str, hosts: list[str]) -> None:
        self.table.register(session_id, secret, hosts)

    async def drive(self, request: bytes) -> FakeWriter:
        reader = asyncio.StreamReader()
        reader.feed_data(request)
        reader.feed_eof()
        writer = FakeWriter()
        await asyncio.wait_for(self.egress.handle(reader, writer), 5)
        return writer

    async def register(
        self, body: dict[str, Any], *, key: bytes = _KEY
    ) -> dict[str, Any]:
        return await self.send_raw(sessions.encode_message(key, body))

    async def send_raw(self, raw: bytes) -> dict[str, Any]:
        reader = asyncio.StreamReader(limit=64 * 1024)
        reader.feed_data(raw)
        reader.feed_eof()
        writer = FakeWriter()
        await asyncio.wait_for(self.egress.handle_registry(reader, writer), 5)
        return cast("dict[str, Any]", json.loads(bytes(writer.buffer)))


def _lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [m for name, _lvl, m in caplog.record_tuples if name == "egress_proxy"]


def _head(writer: FakeWriter) -> str:
    return bytes(writer.buffer).split(b"\r\n\r\n", 1)[0].decode()


# ---------------------------------------------------------------------------
# The session table
# ---------------------------------------------------------------------------


def _table(clock: Clock | None = None, **kw: Any) -> SessionTable:
    return SessionTable(["example.com", "example.org"], clock=clock or Clock(), **kw)


def test_a_registered_session_authenticates_and_a_wrong_secret_is_unknown() -> None:
    table = _table()
    table.register(_ID_A, _SECRET_A, ["example.com"])
    assert table.authenticate(_ID_A, _SECRET_A).kind == "ok"
    assert table.authenticate(_ID_A, "wrong-secret-0123456789").kind == "unknown"
    assert table.authenticate(_ID_B, _SECRET_A).kind == "unknown"


def test_the_table_holds_a_digest_never_the_secret() -> None:
    table = _table()
    table.register(_ID_A, _SECRET_A, ["example.com"])
    session = table.authenticate(_ID_A, _SECRET_A).session
    assert session is not None
    assert _SECRET_A.encode() not in repr(session).encode()
    assert session.secret_digest == sessions.digest(_SECRET_A)


def test_registration_must_narrow_never_widen() -> None:
    table = _table()
    with pytest.raises(RegistryError) as info:
        table.register(_ID_A, _SECRET_A, ["example.com", "evil.example"])
    assert info.value.reason == "registration_widens"
    assert len(table) == 0
    table.register(_ID_A, _SECRET_A, [])  # narrower than anything is allowed


def test_a_live_or_closed_id_cannot_be_registered_again() -> None:
    table = _table()
    table.register(_ID_A, _SECRET_A, ["example.com"])
    with pytest.raises(RegistryError) as live:
        table.register(_ID_A, _SECRET_B, ["example.com"])
    assert live.value.reason == "session_exists"
    table.revoke(_ID_A)
    with pytest.raises(RegistryError) as closed:
        table.register(_ID_A, _SECRET_B, ["example.com"])
    assert closed.value.reason == "session_exists"


def test_the_bounds_are_64_sessions_and_64_hosts() -> None:
    assert (sessions.MAX_SESSIONS, sessions.MAX_HOSTS) == (64, 64)
    assert sessions.MAX_MESSAGE == 16 * 1024
    hosts = [f"h{n}.example" for n in range(65)]
    wide = SessionTable(hosts)
    with pytest.raises(RegistryError) as many_hosts:
        wide.register(_ID_A, _SECRET_A, hosts)
    assert many_hosts.value.reason == "too_many_hosts"
    table = _table()
    for n in range(64):
        table.register(f"{n:016x}", _SECRET_A, ["example.com"])
    with pytest.raises(RegistryError) as many:
        table.register(f"{64:016x}", _SECRET_A, ["example.com"])
    assert many.value.reason == "too_many_sessions"


def test_a_lease_lapses_and_a_renew_extends_it() -> None:
    clock = Clock()
    table = _table(clock)
    assert sessions.LEASE_SECONDS == 15 * 60
    table.register(_ID_A, _SECRET_A, ["example.com"])
    clock.now += sessions.LEASE_SECONDS - 1
    table.renew(_ID_A)
    clock.now += sessions.LEASE_SECONDS - 1
    assert table.is_live(_ID_A)
    clock.now += 2
    assert not table.is_live(_ID_A)
    assert table.authenticate(_ID_A, _SECRET_A).kind == "closed"  # before the sweep
    assert table.expire() == [_ID_A]
    assert table.authenticate(_ID_A, _SECRET_A).kind == "closed"  # a tombstone
    with pytest.raises(RegistryError):
        table.renew(_ID_A)


def test_a_revoked_credential_is_closed_and_a_wrong_secret_for_it_is_unknown() -> None:
    table = _table()
    table.register(_ID_A, _SECRET_A, ["example.com"])
    table.revoke(_ID_A)
    assert table.authenticate(_ID_A, _SECRET_A).kind == "closed"
    assert table.authenticate(_ID_A, "wrong-secret-0123456789").kind == "unknown"
    with pytest.raises(RegistryError) as again:
        table.revoke(_ID_A)
    assert again.value.reason == "unknown_session"


def test_tombstones_are_bounded() -> None:
    table = SessionTable(["example.com"])
    for n in range(sessions.MAX_TOMBSTONES + 5):
        sid = f"{n:016x}"
        table.register(sid, _SECRET_A, [])
        table.revoke(sid)
    assert table.authenticate(f"{0:016x}", _SECRET_A).kind == "unknown"
    last = f"{sessions.MAX_TOMBSTONES + 4:016x}"
    assert table.authenticate(last, _SECRET_A).kind == "closed"


# ---------------------------------------------------------------------------
# Registration messages
# ---------------------------------------------------------------------------


def _apply(table: SessionTable, raw: bytes) -> sessions.Applied:
    return sessions.apply_message(table, _KEY, raw, proxy._canonical_entry)


def _register_body(**over: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "op": "register",
        "id": _ID_A,
        "secret": _SECRET_A,
        "hosts": ["example.com"],
    }
    return {**body, **over}


def test_a_signed_message_applies_and_canonicalises_hosts() -> None:
    table = _table()
    raw = sessions.encode_message(_KEY, _register_body(hosts=["EXAMPLE.com"]))
    assert _apply(table, raw) == sessions.Applied("register", _ID_A)
    assert table.authenticate(_ID_A, _SECRET_A).session is not None


def test_a_message_with_a_missing_or_wrong_mac_is_refused_and_changes_nothing() -> None:
    table = _table()
    unsigned = json.dumps(_register_body()).encode()
    wrong = sessions.encode_message(b"another-key-0123456789abcdef", _register_body())
    tampered = sessions.encode_message(_KEY, _register_body()).replace(
        b"example.com", b"example.org"
    )
    for raw in (unsigned, wrong, tampered, b'{"mac": 7}\n'):
        with pytest.raises(RegistryError) as info:
            _apply(table, raw)
        assert info.value.reason == "bad_mac"
        assert info.value.session_id is None
    assert len(table) == 0


def test_the_mac_is_compared_with_compare_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[bytes, bytes]] = []
    real: Callable[[bytes, bytes], bool] = hmac.compare_digest

    def spy(a: bytes, b: bytes) -> bool:
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(sessions.hmac, "compare_digest", spy)
    _apply(_table(), sessions.encode_message(_KEY, _register_body()))
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        (b"not json", "malformed"),
        (b"[1, 2]", "malformed"),
        (b"\xff\xfe", "malformed"),
        (b"x" * (sessions.MAX_MESSAGE + 1), "oversize"),
    ],
)
def test_unparsable_and_oversize_messages_are_refused(raw: bytes, reason: str) -> None:
    with pytest.raises(RegistryError) as info:
        _apply(_table(), raw)
    assert info.value.reason == reason


@pytest.mark.parametrize(
    "body",
    [
        {"op": "destroy", "id": _ID_A},
        {"op": "renew", "id": "short"},
        {"op": "renew", "id": 7},
        _register_body(secret="short"),
        _register_body(secret="has spaces and is long enough!!"),
        _register_body(hosts="example.com"),
        _register_body(hosts=[3]),
        _register_body(hosts=["not a host"]),
        _register_body(hosts=["*.example.com"]),
    ],
)
def test_a_validly_signed_but_malformed_message_is_refused(
    body: dict[str, Any],
) -> None:
    table = _table()
    with pytest.raises(RegistryError) as info:
        _apply(table, sessions.encode_message(_KEY, body))
    assert info.value.reason == "malformed"
    assert len(table) == 0


def test_more_than_64_hosts_in_a_message_is_refused_before_canonicalising() -> None:
    body = _register_body(hosts=[f"h{n}.example" for n in range(65)])
    with pytest.raises(RegistryError) as info:
        _apply(_table(), sessions.encode_message(_KEY, body))
    assert info.value.reason == "too_many_hosts"


def test_an_error_never_carries_the_message_text() -> None:
    with pytest.raises(RegistryError) as info:
        _apply(_table(), sessions.encode_message(_KEY, _register_body(secret="x")))
    assert _SECRET_A not in str(info.value)
    assert RegistryError("anything else").reason == "malformed"


# ---------------------------------------------------------------------------
# The proxy's three answers
# ---------------------------------------------------------------------------


async def test_no_credential_is_a_407_with_the_header_and_one_challenge_line(
    resolver: Resolver, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    world = World()
    writer = await world.drive(_connect("example.com:80"))
    head = _head(writer)
    assert head.startswith("HTTP/1.1 407 Proxy Authentication Required")
    assert 'Proxy-Authenticate: Basic realm="forage-spike"' in head
    assert _lines(caplog) == ["challenge"]
    assert resolver.calls == []
    assert world.upstream.dials == []


@pytest.mark.parametrize(
    "auth",
    [
        _basic("cccccccccccccccc", _SECRET_A),  # an id nobody registered
        _basic(_ID_A, "wrong-secret-0123456789abcdef"),  # right id, wrong secret
        "Proxy-Authorization: Bearer abc\r\n",
        "Proxy-Authorization: Basic !!!not-base64!!!\r\n",
        f"Proxy-Authorization: Basic {base64.b64encode(b'nocolon').decode()}\r\n",
        f"Proxy-Authorization: Basic {base64.b64encode(b'id:').decode()}\r\n",
    ],
)
async def test_an_unknown_credential_is_a_403_without_the_header_and_no_session(
    auth: str, resolver: Resolver, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    world = World()
    world.add(_ID_A, _SECRET_A, ["example.com"])
    writer = await world.drive(_connect("example.com:80", auth))
    head = _head(writer)
    assert head.startswith("HTTP/1.1 403 Forbidden")
    assert "Proxy-Authenticate" not in head
    assert _lines(caplog) == ["refuse reason=no_session"]
    assert resolver.calls == []
    assert world.upstream.dials == []


@pytest.mark.parametrize("how", ["revoked", "lapsed", "lapsed_and_swept"])
async def test_a_closed_credential_is_a_403_without_the_header_and_session_closed(
    how: str, resolver: Resolver, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    world = World()
    world.add(_ID_A, _SECRET_A, ["example.com"])
    if how == "revoked":
        world.table.revoke(_ID_A)
    else:
        world.clock.now += sessions.LEASE_SECONDS + 1
        if how == "lapsed_and_swept":
            world.egress.expire_sessions()
    writer = await world.drive(_get("example.com", _basic(_ID_A, _SECRET_A)))
    head = _head(writer)
    assert head.startswith("HTTP/1.1 403 Forbidden")
    assert "Proxy-Authenticate" not in head
    assert _lines(caplog) == ["refuse reason=session_closed"]
    assert world.upstream.dials == []


async def test_a_session_is_confined_to_its_own_allowlist(
    resolver: Resolver, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    world = World(Upstream(b"HTTP/1.1 200 OK\r\n\r\n"))
    world.add(_ID_A, _SECRET_A, ["example.com"])
    auth = _basic(_ID_A, _SECRET_A)
    await world.drive(_get("example.com", auth))
    await world.drive(_get("example.org", auth))  # global yes, session no
    await world.drive(_get("evil.example", auth))  # neither
    assert _lines(caplog) == [
        f"allow session={_ID_A} host=example.com ip={_PUBLIC} port=80",
        f"refuse reason=not_allowlisted session={_ID_A}",
        f"refuse reason=not_allowlisted session={_ID_A}",
    ]
    assert world.upstream.dials == [(_PUBLIC, 80)]
    assert resolver.calls == ["example.com"]  # no name outside the session resolved


async def test_two_contexts_on_one_host_are_attributed_by_credential(
    resolver: Resolver, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    world = World(Upstream(b"HTTP/1.1 200 OK\r\n\r\n"))
    world.add(_ID_A, _SECRET_A, ["example.com"])
    world.add(_ID_B, _SECRET_B, ["example.com"])
    await world.drive(_get("example.com", _basic(_ID_A, _SECRET_A)))
    world.use(Upstream(b"HTTP/1.1 200 OK\r\n\r\n"))
    await world.drive(_get("example.com", _basic(_ID_B, _SECRET_B)))
    assert [line.split()[1] for line in _lines(caplog)] == [
        f"session={_ID_A}",
        f"session={_ID_B}",
    ]


async def test_nothing_is_attributed_to_a_closed_session(
    resolver: Resolver, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    world = World(Upstream(b"HTTP/1.1 200 OK\r\n\r\n"))
    world.add(_ID_A, _SECRET_A, ["example.com"])
    await world.drive(_get("example.com", _basic(_ID_A, _SECRET_A)))
    world.table.revoke(_ID_A)
    world.add(_ID_B, _SECRET_B, ["example.com"])
    await world.drive(_get("example.com", _basic(_ID_A, _SECRET_A)))  # A's credential
    await world.drive(_get("example.com", _basic(_ID_B, _SECRET_B)))
    lines = _lines(caplog)
    assert lines[1] == "refuse reason=session_closed"
    assert [ln for ln in lines if ln.startswith("allow")][-1].split()[1] == (
        f"session={_ID_B}"
    )
    assert sum(f"session={_ID_A}" in ln for ln in lines if ln.startswith("allow")) == 1


async def test_a_proxy_with_no_registry_ignores_credentials_as_spec_1_did(
    resolver: Resolver, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    upstream = Upstream(b"HTTP/1.1 200 OK\r\n\r\n")
    egress = EgressProxy(ProxyConfig(proxy.parse_allowlist("example.com")), upstream)
    reader = asyncio.StreamReader()
    reader.feed_data(_get("example.com"))
    reader.feed_eof()
    await egress.handle(reader, FakeWriter())
    assert _lines(caplog) == [f"allow host=example.com ip={_PUBLIC} port=80"]


# ---------------------------------------------------------------------------
# Revocation closes tunnels; the race
# ---------------------------------------------------------------------------


class LinkedWriter(FakeWriter):
    """A writer whose close ends the matching reader (a closed socket's EOF)."""

    def __init__(self, reader: asyncio.StreamReader) -> None:
        super().__init__()
        self._reader = reader

    def close(self) -> None:
        super().close()
        self._reader.feed_eof()


class HeldUpstream(Upstream):
    """An upstream that stays open until its writer is closed."""

    def __init__(self) -> None:
        super().__init__(b"", hold_open=True)
        self.writer = LinkedWriter(self.reader)


async def _open_tunnel(
    world: World, target: str, auth: str
) -> tuple[asyncio.Task[None], LinkedWriter, asyncio.StreamReader]:
    reader = asyncio.StreamReader()
    reader.feed_data(_connect(target, auth))
    if target.endswith(":443"):
        reader.feed_data(b"\x16\x03\x01")  # a TLS-looking first byte
    writer = LinkedWriter(reader)
    task = asyncio.create_task(world.egress.handle(reader, writer))
    for _ in range(200):
        if world.egress._tunnels:  # pyright: ignore[reportPrivateUsage]
            break
        await asyncio.sleep(0.005)
    return task, writer, reader


@pytest.mark.parametrize("target", ["example.com:80", "example.com:443"])
async def test_a_revoke_closes_the_sessions_open_tunnels(
    target: str, resolver: Resolver, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    world = World(HeldUpstream())
    world.add(_ID_A, _SECRET_A, ["example.com"])
    task, writer, _ = await _open_tunnel(world, target, _basic(_ID_A, _SECRET_A))
    assert not task.done()
    ack = await world.register({"op": "revoke", "id": _ID_A})
    assert ack == {"ok": True}
    await asyncio.wait_for(task, 5)
    assert writer.closed
    assert world.upstream.writer.closed
    lines = _lines(caplog)
    assert lines[0].startswith(f"allow session={_ID_A} host=example.com")
    assert f"refuse reason=session_closed session={_ID_A}" in lines
    assert f"registry ok op=revoke session={_ID_A}" in lines


async def test_a_lapsed_lease_closes_the_sessions_open_tunnels(
    resolver: Resolver, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    world = World(HeldUpstream())
    world.add(_ID_A, _SECRET_A, ["example.com"])
    task, writer, _ = await _open_tunnel(
        world, "example.com:80", _basic(_ID_A, _SECRET_A)
    )
    world.clock.now += sessions.LEASE_SECONDS + 1
    assert world.egress.expire_sessions() == [_ID_A]
    await asyncio.wait_for(task, 5)
    assert writer.closed
    assert f"refuse reason=session_closed session={_ID_A}" in _lines(caplog)


async def test_a_revoke_leaves_other_sessions_tunnels_open(resolver: Resolver) -> None:
    world = World(HeldUpstream())
    world.add(_ID_A, _SECRET_A, ["example.com"])
    world.add(_ID_B, _SECRET_B, ["example.com"])
    task, writer, _ = await _open_tunnel(
        world, "example.com:80", _basic(_ID_B, _SECRET_B)
    )
    await world.register({"op": "revoke", "id": _ID_A})
    await asyncio.sleep(0.05)
    assert not task.done() and not writer.closed
    world.egress.close_session(_ID_B)
    await asyncio.wait_for(task, 5)


@pytest.mark.parametrize("gate", ["resolution", "dial"])
@pytest.mark.parametrize("target", ["example.com:80", "example.com:443"])
async def test_no_allow_follows_an_acknowledged_revoke(
    gate: str,
    target: str,
    resolver: Resolver,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A revoke concurrent with a new CONNECT: no ``allow`` after the ack."""
    caplog.set_level(logging.DEBUG)
    reached = asyncio.Event()
    release = asyncio.Event()
    upstream = HeldUpstream()
    if gate == "resolution":
        real = proxy.url_validator.validate_url

        async def gated(url: str, **kw: Any) -> tuple[str, str]:
            reached.set()
            await release.wait()
            return await real(url, **kw)

        monkeypatch.setattr("url_validator.validate_url", gated)
        world = World(upstream)
    else:

        async def gated_dial(ip: str, port: int) -> Any:
            reached.set()
            await release.wait()
            return await upstream(ip, port)

        world = World(upstream)
        world.egress._connect = gated_dial  # pyright: ignore[reportPrivateUsage]
    world.add(_ID_A, _SECRET_A, ["example.com"])
    reader = asyncio.StreamReader()
    reader.feed_data(_connect(target, _basic(_ID_A, _SECRET_A)))
    reader.feed_data(b"\x16\x03\x01")
    writer = LinkedWriter(reader)
    task = asyncio.create_task(world.egress.handle(reader, writer))
    await asyncio.wait_for(reached.wait(), 5)
    ack = await world.register({"op": "revoke", "id": _ID_A})
    assert ack == {"ok": True}
    mark = len(_lines(caplog))
    release.set()
    await asyncio.wait_for(task, 5)
    after = _lines(caplog)[mark:]
    assert not [ln for ln in after if ln.startswith("allow")]
    assert not [ln for ln in _lines(caplog) if ln.startswith("allow")]
    assert f"refuse reason=session_closed session={_ID_A}" in after
    assert writer.closed


async def test_a_session_registered_after_a_revoke_is_not_affected_by_it(
    resolver: Resolver,
) -> None:
    world = World(HeldUpstream())
    world.add(_ID_A, _SECRET_A, ["example.com"])
    await world.register({"op": "revoke", "id": _ID_A})
    assert await world.register(_register_body(id=_ID_B, secret=_SECRET_B)) == {
        "ok": True
    }
    task, writer, _ = await _open_tunnel(
        world, "example.com:80", _basic(_ID_B, _SECRET_B)
    )
    assert not writer.closed
    world.egress.close_session(_ID_B)
    await asyncio.wait_for(task, 5)


# ---------------------------------------------------------------------------
# The registration socket's behaviour
# ---------------------------------------------------------------------------


async def test_register_renew_revoke_round_trip(
    resolver: Resolver, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    world = World()
    assert await world.register(_register_body()) == {"ok": True}
    assert await world.register({"op": "renew", "id": _ID_A}) == {"ok": True}
    assert await world.register({"op": "revoke", "id": _ID_A}) == {"ok": True}
    assert await world.register({"op": "renew", "id": _ID_A}) == {
        "ok": False,
        "reason": "unknown_session",
    }
    assert _lines(caplog) == [
        f"registry ok op=register session={_ID_A}",
        f"registry ok op=renew session={_ID_A}",
        f"registry ok op=revoke session={_ID_A}",
        f"registry refuse reason=unknown_session session={_ID_A}",
    ]


async def test_a_message_with_a_wrong_mac_is_refused_over_the_channel(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    world = World()
    reply = await world.register(_register_body(), key=b"not-the-run-key-0123456789")
    assert reply == {"ok": False, "reason": "bad_mac"}
    assert len(world.table) == 0
    assert _lines(caplog) == ["registry refuse reason=bad_mac"]  # no session id


async def test_widening_and_duplicate_registrations_are_refused(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    world = World()
    wide = await world.register(_register_body(hosts=["example.com", "evil.example"]))
    assert wide == {"ok": False, "reason": "registration_widens"}
    assert await world.register(_register_body()) == {"ok": True}
    dup = await world.register(_register_body(secret=_SECRET_B))
    assert dup == {"ok": False, "reason": "session_exists"}
    assert world.table.authenticate(_ID_A, _SECRET_A).kind == "ok"  # untouched
    assert "registry refuse reason=registration_widens session=" + _ID_A in _lines(
        caplog
    )


async def test_an_oversize_line_is_refused_without_reading_it_all(
    caplog: pytest.LogCaptureFixture,
) -> None:
    world = World()
    reply = await world.send_raw(b"x" * (sessions.MAX_MESSAGE + 100) + b"\n")
    assert reply == {"ok": False, "reason": "oversize"}


async def test_without_a_key_the_channel_refuses_everything() -> None:
    egress = EgressProxy(
        ProxyConfig(proxy.parse_allowlist("example.com")),
        table=SessionTable(["example.com"]),
    )
    reader = asyncio.StreamReader()
    reader.feed_data(sessions.encode_message(_KEY, _register_body()))
    reader.feed_eof()
    writer = FakeWriter()
    await egress.handle_registry(reader, writer)
    assert json.loads(bytes(writer.buffer)) == {"ok": False, "reason": "bad_mac"}


def test_the_registry_key_is_read_from_a_file_and_must_be_long_enough(
    tmp_path: Path,
) -> None:
    good = tmp_path / "k"
    good.write_bytes(_KEY + b"\n")
    assert proxy.read_registry_key(str(good)) == _KEY
    short = tmp_path / "s"
    short.write_bytes(b"tiny")
    for bad in (None, str(tmp_path / "missing"), str(short)):
        with pytest.raises(proxy.ConfigError):
            proxy.read_registry_key(bad)


def test_the_registry_socket_comes_from_the_environment() -> None:
    env = {"SPIKE_REGISTRY_SOCKET": "/run/forage/registry-sock/registry.sock"}
    listeners = proxy.listeners_from_env(env)
    assert listeners.registry_unix == env["SPIKE_REGISTRY_SOCKET"]
    assert listeners.sessions_enabled()
    assert not proxy.listeners_from_env({}).sessions_enabled()
    assert listeners.tcp is None  # the registry never has a TCP listener


async def test_the_registry_listener_serves_signed_messages_over_a_real_socket(
    short_dir: Path,
) -> None:
    world = World()
    path = str(short_dir / "registry.sock")
    servers = await proxy.start_listeners(world.egress, Listeners(registry_unix=path))
    try:
        reader, writer = await asyncio.open_unix_connection(path)
        writer.write(sessions.encode_message(_KEY, _register_body()))
        await writer.drain()
        reply = json.loads(await asyncio.wait_for(reader.readline(), 5))
        writer.close()
        assert reply == {"ok": True}
        assert world.table.authenticate(_ID_A, _SECRET_A).kind == "ok"
        assert (Path(path).stat().st_mode & 0o777) == 0o660
    finally:
        for server in servers:
            server.close()


# ---------------------------------------------------------------------------
# Logging: closed vocabulary, no secret
# ---------------------------------------------------------------------------

_VOCAB = re.compile(
    r"^(challenge"
    r"|allow( session=[0-9a-f]{16})? host=\S+ ip=\S+ port=\d+"
    r"|refuse reason=\w+( session=[0-9a-f]{16}| host=\S+)?"
    r"|registry (ok op=(register|renew|revoke)|refuse reason=\w+)"
    r"( session=[0-9a-f]{16})?)$"
)


async def test_every_line_is_closed_vocabulary_and_no_secret_reaches_a_log_or_reply(
    resolver: Resolver, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    world = World(Upstream(b"HTTP/1.1 200 OK\r\n\r\n"))
    bodies = [
        _register_body(),
        _register_body(secret=_SECRET_B),  # session_exists
        _register_body(id=_ID_B, hosts=["evil.example"]),  # widens
        {"op": "renew", "id": _ID_A},
    ]
    replies = [await world.register(b) for b in bodies]
    replies.append(
        await world.register(_register_body(), key=b"wrong-key-0123456789ab")
    )
    good = _basic(_ID_A, _SECRET_A)
    bad = _basic(_ID_A, _SECRET_B)
    writers = [
        await world.drive(_get("example.com", good)),
        await world.drive(_get("example.org", good)),
        await world.drive(_get("example.com", bad)),
        await world.drive(_connect("example.com:80")),
    ]
    await world.register({"op": "revoke", "id": _ID_A})
    writers.append(await world.drive(_get("example.com", good)))
    text = (
        caplog.text
        + json.dumps(replies)
        + "".join(bytes(w.buffer).decode("latin-1") for w in writers)
    )
    for sentinel in (
        _SECRET_A,
        _SECRET_B,
        _KEY.decode(),
        "wrong-key-0123456789ab",
        good.split()[-1],
        bad.split()[-1],
        "Proxy-Authorization",
    ):
        assert sentinel not in text, sentinel
    lines = _lines(caplog)
    assert lines
    assert all(_VOCAB.match(line) for line in lines), lines
    assert all(record.exc_info is None for record in caplog.records)


def test_the_new_tokens_are_in_the_closed_sets() -> None:
    assert {
        "no_session",
        "session_closed",
        "registration_widens",
        "session_exists",
    } <= proxy.REFUSE_REASONS
    assert {"registration_widens", "session_exists"} <= sessions.REGISTRY_REASONS
    assert proxy.CHALLENGE_LINE == "challenge"


# ---------------------------------------------------------------------------
# The fixture, asserted exactly
# ---------------------------------------------------------------------------


def _fixture() -> sessions.Fixture:
    return sessions.parse_fixture(yaml.safe_load(_FIXTURE.read_text()))


def test_the_fixture_defines_two_sessions_and_their_expectations() -> None:
    fixture = _fixture()
    scenario = fixture.scenarios["isolation"]
    assert [s.name for s in scenario.sessions] == ["alpha", "beta"]
    assert scenario.allowed == {("alpha", "example.com"), ("beta", "example.org")}
    assert scenario.refuse == {"alpha": 1, "beta": 1}
    assert scenario.challenge == 2
    for session in scenario.sessions:  # each page requests both hosts
        assert {r.host for r in session.requests} == {"example.com", "example.org"}
    same = fixture.scenarios["same_host"]
    assert len({h for s in same.sessions for h in s.hosts}) == 1


def test_a_fixture_that_widens_or_misnames_is_refused() -> None:
    data = yaml.safe_load(_FIXTURE.read_text())
    data["sessions"][0]["hosts"] = ["evil.example"]
    with pytest.raises(sessions.FixtureError):
        sessions.parse_fixture(data)
    data = yaml.safe_load(_FIXTURE.read_text())
    data["expected"]["refuse"] = {"alpha": 1}
    with pytest.raises(sessions.FixtureError):
        sessions.parse_fixture(data)
    data = yaml.safe_load(_FIXTURE.read_text())
    data["sessions"][0]["requests"][0]["kind"] = "carrier-pigeon"
    with pytest.raises(sessions.FixtureError):
        sessions.parse_fixture(data)


@pytest.mark.parametrize("name", ["isolation", "same_host"])
async def test_the_scenario_run_matches_the_fixture_exactly(
    name: str, resolver: Resolver, caplog: pytest.LogCaptureFixture
) -> None:
    """Each context: one unauthenticated first request (the 407), then its requests."""
    caplog.set_level(logging.DEBUG)
    scenario = _fixture().scenarios[name]
    world = World(Upstream(b"HTTP/1.1 200 OK\r\n\r\n"))
    ids: dict[str, str] = {}
    secrets_: dict[str, str] = {}
    for n, session in enumerate(scenario.sessions):
        ids[session.name], secrets_[session.name] = f"{n + 1:016x}", f"s{n}" * 12
        world.add(ids[session.name], secrets_[session.name], list(session.hosts))
    for session in scenario.sessions:
        first = session.requests[0]
        await world.drive(_get(first.host))  # no credential: challenged, retried
        auth = _basic(ids[session.name], secrets_[session.name])
        for request in session.requests:
            world.use(Upstream(b"HTTP/1.1 200 OK\r\n\r\n"))
            await world.drive(_get(request.host, auth))
    controller_out = [f"session name={n} id={i}" for n, i in ids.items()]
    tokens = session_check.check(
        scenario, session_check.session_ids(controller_out), _lines(caplog)
    )
    assert [t for t in tokens if t.startswith("fail:")] == []
    assert tokens[:4] == [
        "ok:allowed-set",
        "ok:refuse-counts",
        "ok:challenge-total",
        "ok:no-unattributed-allow",
    ]


def test_session_check_fails_on_each_kind_of_drift() -> None:
    scenario = _fixture().scenarios["isolation"]
    ids = {"alpha": _ID_A, "beta": _ID_B}
    good = [
        "challenge",
        "challenge",
        f"allow session={_ID_A} host=example.com ip=1.2.3.4 port=80",
        f"allow session={_ID_B} host=example.org ip=1.2.3.4 port=80",
        f"refuse reason=not_allowlisted session={_ID_A}",
        f"refuse reason=not_allowlisted session={_ID_B}",
    ]
    assert not [t for t in session_check.check(scenario, ids, good) if "fail" in t]

    def failing(lines: list[str]) -> list[str]:
        return [
            t
            for t in session_check.check(scenario, ids, lines)
            if t.startswith("fail:")
        ]

    extra_allow = [*good, f"allow session={_ID_A} host=example.org ip=1.2.3.4 port=80"]
    assert failing(extra_allow)[0].startswith("fail:allowed-set")
    assert failing(good[:-1])[0].startswith("fail:refuse-counts")
    assert failing(good[1:])[0].startswith("fail:challenge-total")
    stranger = [*good, "allow session=cccccccccccccccc host=example.com ip=1 port=80"]
    assert failing(stranger)[0].startswith("fail:unattributed-allow")


def test_session_check_ignores_teardown_session_closed_lines_in_the_refuse_count() -> (
    None
):
    scenario = _fixture().scenarios["isolation"]
    ids = {"alpha": _ID_A, "beta": _ID_B}
    lines = [
        "challenge",
        "challenge",
        f"allow session={_ID_A} host=example.com ip=1.2.3.4 port=80",
        f"allow session={_ID_B} host=example.org ip=1.2.3.4 port=80",
        f"refuse reason=not_allowlisted session={_ID_A}",
        f"refuse reason=not_allowlisted session={_ID_B}",
        f"refuse reason=session_closed session={_ID_A}",
    ]
    tokens = session_check.check(scenario, ids, lines)
    assert not [t for t in tokens if t.startswith("fail:")]
    assert tokens[-1] == "info:teardown-session_closed={'alpha': 1, 'beta': 0}"


# ---------------------------------------------------------------------------
# The controller side
# ---------------------------------------------------------------------------


def test_credentials_are_random_and_shaped_as_specified() -> None:
    first, second = controller.new_credentials(), controller.new_credentials()
    assert first != second
    for session_id, secret in (first, second):
        assert re.fullmatch(r"[0-9a-f]{16}", session_id)
        assert len(secret) >= 43
        assert sessions._SECRET_RE.fullmatch(secret)  # pyright: ignore[reportPrivateUsage]


def test_the_context_proxy_carries_id_and_secret_as_username_and_password() -> None:
    assert controller.context_proxy("http://172.30.10.2:3128", _ID_A, _SECRET_A) == {
        "server": "http://172.30.10.2:3128",
        "username": _ID_A,
        "password": _SECRET_A,
    }


def test_parse_args_takes_the_session_modes_and_options() -> None:
    opts = controller.parse_args(["sessions", "--scenario=same_host"])
    assert (opts.mode, opts.scenario) == ("sessions", "same_host")
    assert controller.parse_args(["conntype", "--type=websocket_first"]).kind == (
        "websocket_first"
    )
    for argv in (["sessions", "--scenario=nope"], ["conntype", "--type=carrier"]):
        with pytest.raises(controller.ControllerError):
            controller.parse_args(argv)


def test_request_kinds_in_page_are_fetch_and_subresource_only() -> None:
    assert "no-cors" in controller.request_js("fetch")
    assert "Image" in controller.request_js("subresource")
    with pytest.raises(controller.ControllerError):
        controller.request_js("navigation")


async def test_the_registry_client_signs_and_a_real_proxy_channel_accepts(
    short_dir: Path,
) -> None:
    key_file = short_dir / "registry.key"
    key_file.write_bytes(_KEY)
    world = World()
    path = str(short_dir / "registry.sock")
    servers = await proxy.start_listeners(world.egress, Listeners(registry_unix=path))
    try:
        client = controller.RegistryClient(path, str(key_file))

        def exercise() -> list[str]:
            return [
                client.register(_ID_A, _SECRET_A, ["example.com"]),
                client.register(_ID_A, _SECRET_A, ["example.com"]),
                client.register(_ID_B, _SECRET_A, ["evil.example"]),
                client.renew(_ID_A),
                client.revoke(_ID_A),
                client.revoke(_ID_A),
            ]

        outcomes = await asyncio.get_running_loop().run_in_executor(None, exercise)
    finally:
        for server in servers:
            server.close()
    assert outcomes == [
        "ok",
        "session_exists",
        "registration_widens",
        "ok",
        "ok",
        "unknown_session",
    ]


def test_registry_from_env_is_none_without_the_channel(tmp_path: Path) -> None:
    assert controller.registry_from_env({}) is None
    key = tmp_path / "k"
    key.write_bytes(_KEY)
    client = controller.registry_from_env(
        {
            "FORAGE_SPIKE_REGISTRY_SOCKET": "/nonexistent",
            "FORAGE_SPIKE_REGISTRY_KEY_FILE": str(key),
        }
    )
    assert client is not None


class _FakeRegistry:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def register(self, session_id: str, secret: str, hosts: list[str]) -> str:
        self.calls.append(("register", session_id))
        return "ok"

    def revoke(self, session_id: str) -> str:
        self.calls.append(("revoke", session_id))
        return "ok"


class _FakeContext:
    def __init__(self, *, close_raises: bool = False) -> None:
        self.close_raises = close_raises
        self.closed = False

    def close(self) -> None:
        self.closed = True
        if self.close_raises:
            raise RuntimeError("target crashed")


class _FakeBrowser:
    def __init__(self, context: _FakeContext) -> None:
        self.context = context
        self.new_context_kwargs: dict[str, Any] = {}
        self.fail = False

    def new_context(self, **kwargs: Any) -> _FakeContext:
        if self.fail:
            raise RuntimeError("no browser")
        self.new_context_kwargs = kwargs
        return self.context


def _controller(context: _FakeContext) -> tuple[Any, _FakeRegistry, _FakeBrowser]:
    registry = _FakeRegistry()
    browser = _FakeBrowser(context)
    ctl = controller.Controller(
        cast(Any, browser),
        "https://example.com/",
        cast(Any, registry),
        "http://172.30.10.2:3128",
    )
    return ctl, registry, browser


def test_a_session_context_is_registered_first_and_carries_its_credential() -> None:
    ctl, registry, browser = _controller(_FakeContext())
    handle = ctl.open_session(["example.com"])
    assert registry.calls == [("register", handle.session_id)]
    assert browser.new_context_kwargs["proxy"] == {
        "server": "http://172.30.10.2:3128",
        "username": handle.session_id,
        "password": handle.secret,
    }
    assert browser.new_context_kwargs["service_workers"] == "block"


def test_closing_a_context_revokes_its_session() -> None:
    context = _FakeContext()
    ctl, registry, _ = _controller(context)
    handle = ctl.open_session(["example.com"])
    assert ctl.close_context(handle.context) == "ok"
    assert registry.calls[-1] == ("revoke", handle.session_id)
    assert ctl.bound.open == 0


def test_a_crashed_contexts_session_is_revoked_even_when_close_raises() -> None:
    context = _FakeContext(close_raises=True)
    ctl, registry, _ = _controller(context)
    handle = ctl.open_session(["example.com"])
    assert ctl.close_context(handle.context) == "ok"
    assert context.closed
    assert registry.calls[-1] == ("revoke", handle.session_id)
    assert ctl.bound.open == 0


def test_a_failed_context_open_revokes_the_registered_session() -> None:
    ctl, registry, browser = _controller(_FakeContext())

    browser.fail = True
    with pytest.raises(RuntimeError):
        ctl.open_session(["example.com"])
    assert [c[0] for c in registry.calls] == ["register", "revoke"]
    assert ctl.bound.open == 0


def test_the_controller_never_opens_pages_in_the_default_context() -> None:
    source = (_SPIKE / "controller.py").read_text()
    assert "contexts[0]" not in source.replace("``browser.contexts[0]``", "")


def test_every_session_case_has_the_hard_ten_second_timeout() -> None:
    assert controller.CASE_TIMEOUT_MS == 10_000


# ---------------------------------------------------------------------------
# Topology B's second relay port and the launch-level proxy
# ---------------------------------------------------------------------------


def test_the_relay_fronts_the_background_socket_only_when_asked() -> None:
    assert relay.BACKGROUND_LISTEN == ("127.0.0.1", 3129)
    assert relay.BACKGROUND_SOCKET == "/run/forage/proxy-sock/proxy-bg.sock"
    assert relay.PROXY_LISTEN == ("127.0.0.1", 3128)  # contexts keep using :3128


def test_the_launcher_starts_the_relay_with_background_when_asked() -> None:
    plain = browser_launch.helper_command("none", cdp_pipe=True)
    both = browser_launch.helper_command("none", cdp_pipe=True, background=True)
    assert plain is not None and both is not None
    assert "--background" not in plain
    assert both[-2:] == ["--no-cdp", "--background"]
    opts = browser_launch.parse_args(
        ["--cdp-pipe", "--background-relay"], {"FORAGE_SPIKE_PROXY": "http://x:1"}
    )
    assert opts.background_relay and opts.cdp_pipe


# ---------------------------------------------------------------------------
# Compose: the registration socket and key reach only the controller and proxy
# ---------------------------------------------------------------------------


def _yaml(name: str) -> dict[str, Any]:
    return cast("dict[str, Any]", yaml.safe_load((_SPIKE / name).read_text()))


def _mounts(compose: dict[str, Any], source: str) -> set[str]:
    return {
        name
        for name, svc in compose["services"].items()
        if any(str(v).startswith(source) for v in svc.get("volumes", []))
    }


@pytest.mark.parametrize("file", ["compose.yml", "compose.none.yml"])
def test_the_registration_socket_volume_is_mounted_only_into_controller_and_proxy(
    file: str,
) -> None:
    compose = _yaml(file)
    assert "registry-sock" in compose["volumes"]
    assert _mounts(compose, "registry-sock:") == {"controller", "proxy"}
    for name in ("controller", "proxy"):
        assert "3003" in [str(g) for g in compose["services"][name]["group_add"]]
    # No TCP listener for registration anywhere: only a unix path is ever configured.
    env = compose["services"]["proxy"]["environment"]
    assert not [k for k in env if "REGISTRY" in k and "BIND" in k]


@pytest.mark.parametrize("file", ["compose.sessions.yml", "compose.sessions.none.yml"])
def test_the_registry_key_is_mounted_read_only_into_controller_and_proxy_only(
    file: str,
) -> None:
    compose = _yaml(file)
    assert _mounts(compose, "./out/registry.key") == {"controller", "proxy"}
    for name in ("controller", "proxy"):
        mounts = compose["services"][name]["volumes"]
        assert "./out/registry.key:/run/forage/registry.key:ro" in mounts
    assert "registry" not in json.dumps(compose["services"]["browser"]).lower()
    proxy_env = compose["services"]["proxy"]["environment"]
    assert proxy_env["SPIKE_REGISTRY_SOCKET"] == (
        "/run/forage/registry-sock/registry.sock"
    )
    assert proxy_env["SPIKE_REGISTRY_KEY_FILE"] == "/run/forage/registry.key"
    ctl_env = compose["services"]["controller"]["environment"]
    assert ctl_env["FORAGE_SPIKE_REGISTRY_SOCKET"] == proxy_env["SPIKE_REGISTRY_SOCKET"]


def test_chromiums_launch_level_proxy_is_the_background_listener() -> None:
    a = _yaml("compose.sessions.yml")["services"]
    bind = a["proxy"]["environment"]["SPIKE_PROXY_BACKGROUND_BIND"]
    assert a["browser"]["environment"]["FORAGE_SPIKE_PROXY"] == f"http://{bind}"
    ctx = a["controller"]["environment"]["FORAGE_SPIKE_SESSION_PROXY"]
    assert ctx != f"http://{bind}"  # contexts use the session listener
    b = _yaml("compose.sessions.none.yml")["services"]
    port = relay.BACKGROUND_LISTEN[1]
    assert (
        b["browser"]["environment"]["FORAGE_SPIKE_PROXY"] == f"http://127.0.0.1:{port}"
    )
    assert b["proxy"]["environment"]["SPIKE_PROXY_BACKGROUND_SOCKET"] == (
        relay.BACKGROUND_SOCKET
    )
    assert b["controller"]["environment"]["FORAGE_SPIKE_SESSION_PROXY"] == (
        f"http://127.0.0.1:{relay.PROXY_LISTEN[1]}"
    )


def test_the_images_carry_sessions_py_and_the_registry_directory() -> None:
    proxy_df = (_SPIKE / "proxy.Dockerfile").read_text()
    ctl_df = (_SPIKE / "controller.Dockerfile").read_text()
    assert "spikes/browser_egress/sessions.py" in proxy_df
    assert "spikes/browser_egress/sessions.py" in ctl_df
    assert "install -d -o 10001 -g 3003 -m 2770 /run/forage/registry-sock" in ctl_df
    assert not [
        line for line in ctl_df.splitlines() if line.strip().upper().startswith("ARG")
    ]


# ---------------------------------------------------------------------------
# The sentinel sweep, the connection-type report and the harness
# ---------------------------------------------------------------------------


def test_the_sweep_names_a_file_holding_a_secret_and_never_prints_contents(
    tmp_path: Path,
) -> None:
    dirty = tmp_path / "proxy.log"
    dirty.write_text(f"allow ... {_SECRET_A} ...")
    clean = tmp_path / "netlog.json"
    clean.write_text('{"events": []}')
    key_leak = tmp_path / "compose.log"
    key_leak.write_bytes(b"x" + _KEY + b"y")
    hits = session_check.sweep([_SECRET_A, _KEY.decode()], [dirty, clean, key_leak])
    assert hits == ["proxy.log", "compose.log"]
    assert session_check.sweep([_SECRET_A], [clean]) == []
    assert session_check.sweep([""], [dirty]) == []  # an empty needle matches nothing


def test_record_secret_writes_the_secret_and_its_basic_form_to_a_private_sink(
    tmp_path: Path,
) -> None:
    sink = tmp_path / "secrets.sink"
    controller.record_secret(str(sink), _ID_A, _SECRET_A)
    token = base64.b64encode(f"{_ID_A}:{_SECRET_A}".encode()).decode()
    assert sink.read_text().split() == [_SECRET_A, token]
    assert (sink.stat().st_mode & 0o777) == 0o600
    controller.record_secret(None, _ID_A, _SECRET_A)  # unset: nothing, no error


def test_the_conntype_report_says_carried_only_for_an_allow_on_the_target_host() -> (
    None
):
    out = [
        f"session name=conntype id={_ID_A}",
        "conntype type=fetch outcome=ok revoke=ok",
    ]
    carried = [
        "challenge",
        f"allow session={_ID_A} host=example.com ip=1.1.1.1 port=80",
        f"allow session={_ID_A} host=example.org ip=1.1.1.2 port=80",
    ]
    assert "carried=yes" in session_check.conntype_report(out, carried)
    priming_only = carried[:2]
    assert "carried=no" in session_check.conntype_report(out, priming_only)
    ws_first = [
        f"session name=conntype id={_ID_A}",
        "conntype type=websocket_first outcome=error revoke=ok",
    ]
    report = session_check.conntype_report(ws_first, ["challenge"])
    assert "type=websocket_first carried=no challenges=1" in report
    redirect = [
        f"session name=conntype id={_ID_A}",
        "conntype type=redirect outcome=ok final_host=www.iana.org revoke=ok",
    ]
    lines = [f"allow session={_ID_A} host=www.iana.org ip=1.1.1.3 port=443"]
    assert "carried=yes" in session_check.conntype_report(redirect, lines)


def test_the_harness_keeps_the_key_private_and_removes_it_at_teardown() -> None:
    script = (_SPIKE / "run_sessions.sh").read_text()
    assert "umask 077" in script and "chmod 0400" in script
    assert "trap cleanup EXIT INT TERM" in script
    cleanup = script.split("cleanup() {")[1].split("\n}")[0]
    assert '"$KEY"' in cleanup and "secrets.sink" in cleanup
    assert "registry-absent-in-browser" in script  # the live absence check
    assert "DEBUG=pw" not in script  # DEBUG=pw:* is never enabled
    assert "sentinel-sweep" in script or "sweep" in script
