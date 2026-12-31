"""Session credentials on the main socket: authenticate, admit, release."""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import logging
from collections.abc import Iterable
from pathlib import Path
from typing import Any, cast

import pytest

from egress.auth import ConnectionHandle, Refusal
from egress.bounds import Bounds
from egress.resolve import Resolver
from egress.session_auth import SessionAuthenticator, SessionConnections
from egress.sessions import SessionTable
from egress.tokens import REFUSAL_TOKENS, TOKEN_DELIVERY, TOKEN_STATUSES
from pipeline.session_policy import SCHEMA_VERSION, Origin, OriginSets, SessionPolicy
from tests.egress_helpers import (
    PUBLIC_ADDRESS,
    default_egress_config,
    make_server,
)
from tests.test_egress_plain import RESPONSE, request, upstream_head
from tests.test_egress_server import exchange, messages, running, until
from tests.test_egress_tunnel import FakeUpstream, established, open_client

SENTINEL = "SENTINEL-4b21-do-not-echo"


@pytest.fixture(autouse=True)
def info_level(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)


def _policy(denied: tuple[str, ...] = ()) -> SessionPolicy:
    return SessionPolicy(
        schema_version=SCHEMA_VERSION,
        origin_sets=OriginSets(
            read=frozenset({Origin.parse("https://example.com")}), act=frozenset()
        ),
        denied_hosts=frozenset(denied),
        fail_closed=False,
        threshold=0.5,
    )


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def basic(session_id: str, secret: str) -> str:
    return "Basic " + base64.b64encode(f"{session_id}:{secret}".encode()).decode()


class World:
    """A table, an authenticator and a registered session, on a fake clock."""

    def __init__(self, cap: int = 2) -> None:
        self.clock = Clock()
        self.table = SessionTable(8, 3600)
        self.auth = SessionAuthenticator(
            self.table, self.clock, max_connections_per_session=cap
        )

    def register(self, denied: tuple[str, ...] = ()) -> tuple[str, str]:
        cred = self.table.register(_policy(denied), 600, 0.0, 1000.0)
        return cred.id, cred.secret

    def header(self, session_id: str, secret: str) -> list[tuple[str, str]]:
        return [("Proxy-Authorization", basic(session_id, secret))]


def with_auth(value: str) -> bytes:
    return (
        "CONNECT a.example:443 HTTP/1.1\r\nHost: a.example:443\r\n"
        f"Proxy-Authorization: {value}\r\n\r\n"
    ).encode("latin-1")


def plain_with_auth(value: str, target: str = "http://a.example/x") -> bytes:
    return request(target, headers=(f"Proxy-Authorization: {value}",))


def b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


# -- the header-case table, through the real listener ----------------------------


def _rows(sid: str, secret: str) -> list[tuple[str, str, str | None]]:
    """(label, header value or None for absent, expected token)."""
    good = f"{sid}:{secret}"
    canonical = b64(good)
    return [
        ("empty", "", "no_session"),
        ("scheme", f"Bearer {canonical}", "no_session"),
        ("no-scheme-space", "Basic", "no_session"),
        ("basic-lowercase-ok-but-bad-b64", "basic !!!!", "no_session"),
        ("non-canonical", f"Basic {canonical[:-1]}", "no_session"),
        ("bad-padding", f"Basic {canonical.rstrip('=')}x=", "no_session"),
        ("non-ascii", f"Basic {b64('é' + good)}", "no_session"),
        ("no-colon", f"Basic {b64(sid + secret)}", "no_session"),
        ("two-colons", f"Basic {b64(good + ':x')}", "no_session"),
        ("short-id", f"Basic {b64('abc:' + secret)}", "no_session"),
        ("uppercase-id", f"Basic {b64(sid.upper() + ':' + secret)}", "no_session"),
        ("bad-secret-alphabet", f"Basic {b64(sid + ':a b!')}", "no_session"),
        ("too-long", f"Basic {b64(sid + ':' + 'a' * 300)}", "no_session"),
        ("unknown-id", f"Basic {b64('0' * 32 + ':' + secret)}", "no_session"),
        ("wrong-secret", f"Basic {b64(sid + ':nope')}", "no_session"),
    ]


@pytest.mark.parametrize("kind", ["connect", "plain"])
async def test_every_header_row_is_refused_with_its_token(
    short_socket_dir: Path, kind: str
) -> None:
    world = World()
    sid, secret = world.register()
    server = make_server(short_socket_dir, authenticator=world.auth)
    async with running(server):
        path = server.listener_config.socket_path
        for label, value, token in _rows(sid, secret):
            data = with_auth(value) if kind == "connect" else plain_with_auth(value)
            head = (await exchange(path, data)).decode("latin-1")
            assert head.startswith("HTTP/1.1 403 "), label
            assert f"X-Egress-Refused: {token}" in head, label
            assert "Proxy-Authenticate" not in head, label
        absent = CONNECT_NO_AUTH if kind == "connect" else PLAIN_NO_AUTH
        head = (await exchange(path, absent)).decode("latin-1")
    assert head.startswith("HTTP/1.1 407 ")
    assert "X-Egress-Refused: no_session" in head
    assert 'Proxy-Authenticate: Basic realm="forage-egress"' in head
    assert world.auth.connections.total() == 0


CONNECT_NO_AUTH = b"CONNECT a.example:443 HTTP/1.1\r\nHost: a.example:443\r\n\r\n"
PLAIN_NO_AUTH = request("http://a.example/x")


async def test_a_closed_session_is_refused_session_closed(
    short_socket_dir: Path,
) -> None:
    world = World()
    sid, secret = world.register()
    world.table.revoke(sid, 0.0)
    server = make_server(short_socket_dir, authenticator=world.auth)
    async with running(server):
        head = await exchange(
            server.listener_config.socket_path, with_auth(basic(sid, secret))
        )
    assert head.startswith(b"HTTP/1.1 403 ")
    assert b"X-Egress-Refused: session_closed" in head
    assert b"Proxy-Authenticate" not in head


def test_scheme_match_is_case_insensitive() -> None:
    world = World()
    sid, secret = world.register()
    value = basic(sid, secret).replace("Basic", "bAsIc")
    outcome = world.auth.authenticate([("proxy-authorization", value)])
    assert not isinstance(outcome, Refusal)
    assert outcome.session_id == sid


def test_an_oversize_value_is_refused_without_decoding() -> None:
    world = World()
    outcome = world.auth.authenticate([("Proxy-Authorization", "Basic " + "A" * 5000)])
    assert outcome == Refusal("no_session", 403)


# -- allowed paths ---------------------------------------------------------------


async def test_a_live_session_connects_and_the_allow_line_names_only_its_id(
    short_socket_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    world = World()
    sid, secret = world.register()
    fake = FakeUpstream()
    server = make_server(short_socket_dir, authenticator=world.auth, open_upstream=fake)
    async with running(server):
        reader, writer = await open_client(server)
        writer.write(with_auth(basic(sid, secret)))
        assert (await established(reader)).startswith(b"HTTP/1.1 200")
        assert world.auth.connections.count(sid) == 1
        writer.close()
        await until(lambda: world.auth.connections.total() == 0)

        reader, writer = await open_client(server)
        writer.write(plain_with_auth(basic(sid, secret)))
        await upstream_head(fake, 1)
        fake.peers[1][1].write(RESPONSE)
        await fake.peers[1][1].drain()
        fake.peers[1][1].close()
        assert await asyncio.wait_for(reader.read(-1), 5) == RESPONSE
        writer.close()
        await until(lambda: world.auth.connections.total() == 0)
    allows = [m for m in messages(caplog) if m.startswith("allow ")]
    assert len(allows) == 2
    assert all(f"session={sid} " in m for m in allows)
    assert any("kind=connect" in m for m in allows)
    assert any("kind=plain" in m for m in allows)
    assert all(secret not in r.getMessage() for r in caplog.records)
    assert all(secret not in str(r.args) for r in caplog.records)


async def test_a_session_denylist_binds_that_session_only(
    short_socket_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    world = World()
    one = world.register(("a.example",))
    two = world.register()
    fake = FakeUpstream()
    server = make_server(short_socket_dir, authenticator=world.auth, open_upstream=fake)
    async with running(server):
        path = server.listener_config.socket_path
        head = await exchange(path, with_auth(basic(*one)))
        assert b"X-Egress-Refused: denied_host" in head
        reader, writer = await open_client(server)
        writer.write(with_auth(basic(*two)))
        assert (await established(reader)).startswith(b"HTTP/1.1 200")
        writer.close()
        await until(lambda: world.auth.connections.total() == 0)
    assert any(
        m == f"refuse reason=denied_host session={one[0]}" for m in messages(caplog)
    )


# -- the per-session cap ---------------------------------------------------------


async def test_the_third_connection_is_busy_while_another_session_connects(
    short_socket_dir: Path,
) -> None:
    world = World(cap=2)
    one = world.register()
    two = world.register()
    fake = FakeUpstream()
    server = make_server(short_socket_dir, authenticator=world.auth, open_upstream=fake)
    async with running(server):
        path = server.listener_config.socket_path
        held: list[Any] = []
        for _ in range(2):
            reader, writer = await open_client(server)
            writer.write(with_auth(basic(*one)))
            assert (await established(reader)).startswith(b"HTTP/1.1 200")
            held.append((reader, writer))
        assert world.auth.connections.count(one[0]) == 2
        head = await exchange(path, with_auth(basic(*one)))
        assert head.startswith(b"HTTP/1.1 503 ")
        assert b"X-Egress-Refused: session_busy" in head
        reader, writer = await open_client(server)
        writer.write(with_auth(basic(*two)))
        assert (await established(reader)).startswith(b"HTTP/1.1 200")
        held.append((reader, writer))
        held[0][1].close()
        await until(lambda: world.auth.connections.count(one[0]) == 1)
        reader, writer = await open_client(server)
        writer.write(with_auth(basic(*one)))
        assert (await established(reader)).startswith(b"HTTP/1.1 200")
        held.append((reader, writer))
        for _, w in held:
            w.close()
        await until(lambda: world.auth.connections.total() == 0)


# -- tracking and release --------------------------------------------------------


async def test_nothing_leaks_across_a_hundred_mixed_connections(
    short_socket_dir: Path,
) -> None:
    world = World(cap=200)
    sid, secret = world.register()
    fake = FakeUpstream()
    bounds = dataclasses.replace(Bounds(), max_connections=64)
    server = make_server(
        short_socket_dir, authenticator=world.auth, open_upstream=fake, bounds=bounds
    )
    async with running(server):
        path = server.listener_config.socket_path
        for i in range(100):
            if i % 3 == 0:
                await exchange(path, with_auth(basic(sid, "wrong")))
            elif i % 3 == 1:
                await exchange(path, CONNECT_NO_AUTH)
            else:
                reader, writer = await open_client(server)
                writer.write(with_auth(basic(sid, secret)))
                await established(reader)
                writer.close()
        await until(lambda: world.auth.connections.total() == 0, timeout=10)
        await until(lambda: not server.tracked_handles(), timeout=10)


async def test_a_connection_refused_after_admit_is_still_released(
    short_socket_dir: Path,
) -> None:
    world = World()
    sid, secret = world.register()
    server = make_server(short_socket_dir, authenticator=world.auth)  # dial refused
    async with running(server):
        head = await exchange(
            server.listener_config.socket_path, with_auth(basic(sid, secret))
        )
        assert b"502" in head.split(b"\r\n")[0]
        await until(lambda: world.auth.connections.total() == 0)


def test_release_is_idempotent_and_safe_for_unknown_handles() -> None:
    world = World()
    sid, secret = world.register()
    ctx = world.auth.authenticate(world.header(sid, secret))
    assert not isinstance(ctx, Refusal)
    handle = ConnectionHandle(None)
    stranger = ConnectionHandle(None)
    ctx.release(stranger)  # never admitted
    assert ctx.admit(handle) is None
    assert world.auth.connections.count(sid) == 1
    ctx.release(handle)
    ctx.release(handle)  # second call
    assert world.auth.connections.total() == 0
    assert ctx.admit(handle) is None
    world.auth.connections.pop(sid)  # what abort_session does
    ctx.release(handle)
    assert world.auth.connections.total() == 0


def test_admit_refuses_once_the_session_closed_and_never_tracks() -> None:
    world = World()
    sid, secret = world.register()
    ctx = world.auth.authenticate(world.header(sid, secret))
    assert not isinstance(ctx, Refusal)
    world.table.revoke(sid, 0.0)
    assert ctx.admit(ConnectionHandle(None)) == Refusal("session_closed", 403)
    assert world.auth.connections.total() == 0


def test_admit_refuses_a_lapsed_lease() -> None:
    world = World()
    sid, secret = world.register()
    ctx = world.auth.authenticate(world.header(sid, secret))
    assert not isinstance(ctx, Refusal)
    world.clock.now = 601.0
    assert ctx.admit(ConnectionHandle(None)) == Refusal("session_closed", 403)


def test_admit_enforces_the_cap_and_a_slot_frees_on_release() -> None:
    world = World(cap=1)
    sid, secret = world.register()
    ctx = world.auth.authenticate(world.header(sid, secret))
    assert not isinstance(ctx, Refusal)
    first, second = ConnectionHandle(None), ConnectionHandle(None)
    assert ctx.admit(first) is None
    assert ctx.admit(second) == Refusal("session_busy", 503)
    ctx.release(first)
    assert ctx.admit(second) is None


async def test_a_revoke_during_the_dns_lookup_is_never_dialled(
    short_socket_dir: Path,
) -> None:
    world = World()
    sid, secret = world.register()
    dialled: list[object] = []

    def lookup(host: str, port: int) -> list[tuple[str, int]]:
        world.table.revoke(sid, 0.0)
        return [(PUBLIC_ADDRESS, 0)]

    async def open_upstream(pin: Any, *, timeout: float) -> Any:
        dialled.append(pin)
        raise ConnectionRefusedError

    server = make_server(
        short_socket_dir,
        authenticator=world.auth,
        open_upstream=open_upstream,
        resolver=Resolver(lookup, max_concurrency=2),
        egress=default_egress_config(),
    )
    async with running(server):
        head = await exchange(
            server.listener_config.socket_path, with_auth(basic(sid, secret))
        )
    assert head.startswith(b"HTTP/1.1 403 ")
    assert b"X-Egress-Refused: session_closed" in head
    assert dialled == []
    assert world.auth.connections.total() == 0


# -- the credential never leaks --------------------------------------------------


def test_no_attribute_or_repr_of_a_context_or_refusal_holds_the_credential() -> None:
    world = World()
    cred = world.table.register(_policy(), 600, 0.0, 1000.0)
    # Present the sentinel as the secret of an otherwise-valid id, and as a
    # whole-header value, so both a refusal and a context are built from it.
    outcomes: list[Any] = [
        world.auth.authenticate([("Proxy-Authorization", basic(cred.id, SENTINEL))]),
        world.auth.authenticate([("Proxy-Authorization", SENTINEL)]),
        world.auth.authenticate([("Proxy-Authorization", f"Basic {b64(SENTINEL)}")]),
        world.auth.authenticate([]),
    ]
    header = world.header(cred.id, cred.secret)
    ctx = world.auth.authenticate(header)
    assert not isinstance(ctx, Refusal)
    outcomes.append(ctx)
    world.table.revoke(cred.id, 0.0)
    outcomes.append(ctx.admit(ConnectionHandle(None)))
    outcomes.append(world.auth.authenticate(header))
    for outcome in outcomes:
        found: list[str] = []
        _walk_for(outcome, SENTINEL, found)
        assert found == []
        assert SENTINEL not in repr(outcome)
        assert cred.secret not in repr(outcome)
        # No reachable string carries the real secret either.
        real: list[str] = []
        _walk_for(outcome, cred.secret, real)
        assert real == []


def _walk_for(value: object, needle: str, found: list[str]) -> None:
    """Collect every reachable string containing ``needle``."""
    stack: list[object] = [value]
    seen: set[int] = set()
    while stack:
        item = stack.pop()
        if id(item) in seen:
            continue
        seen.add(id(item))
        if isinstance(item, str):
            if needle in item:
                found.append(item)
        elif isinstance(item, dict):
            mapping = cast("dict[object, object]", item)
            stack.extend(mapping)
            stack.extend(mapping.values())
        elif isinstance(item, list | tuple | set | frozenset):
            stack.extend(cast("Iterable[object]", item))
        else:
            for klass in type(item).__mro__:
                for name in getattr(klass, "__slots__", ()):
                    if hasattr(item, name):
                        stack.append(getattr(item, name))
            stack.extend(getattr(item, "__dict__", {}).values())


async def test_the_sentinel_never_reaches_a_log_line_on_any_path(
    short_socket_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    world = World()
    sid, secret = world.register()
    fake = FakeUpstream()
    server = make_server(short_socket_dir, authenticator=world.auth, open_upstream=fake)
    caplog.set_level(logging.DEBUG)
    async with running(server):
        path = server.listener_config.socket_path
        await exchange(path, with_auth(basic(sid, SENTINEL)))  # refuse
        await exchange(path, with_auth(f"Basic {b64(SENTINEL)}"))  # refuse
        await exchange(path, CONNECT_NO_AUTH)  # challenge
        reader, writer = await open_client(server)  # allow
        writer.write(with_auth(basic(sid, secret)))
        await established(reader)
        writer.close()
        await until(lambda: world.auth.connections.total() == 0)
    blob = "\n".join(
        r.getMessage() + repr(r.args) + (r.exc_text or "") for r in caplog.records
    )
    assert SENTINEL not in blob
    assert b64(SENTINEL) not in blob
    assert secret not in blob
    assert basic(sid, secret).split(" ")[1] not in blob


# -- the token tables ------------------------------------------------------------


def test_the_new_tokens_are_registered_as_specified() -> None:
    for token in ("session_closed", "session_busy"):
        assert token in REFUSAL_TOKENS
    assert TOKEN_DELIVERY["session_closed"] == {"pre_response", "post_response"}
    assert TOKEN_DELIVERY["session_busy"] == {"pre_response"}
    assert TOKEN_STATUSES["session_closed"] == {403}
    assert TOKEN_STATUSES["session_busy"] == {503}
    assert TOKEN_STATUSES["no_session"] == {403, 407}


def test_session_closed_may_be_the_reason_for_an_abort() -> None:
    handle = ConnectionHandle(None)
    handle.abort("session_closed")
    assert handle.abort_reason == "session_closed"
    with pytest.raises(ValueError):
        ConnectionHandle(None).abort("session_busy")


def test_connections_registry_basics() -> None:
    reg = SessionConnections()
    a, b = ConnectionHandle(None), ConnectionHandle(None)
    reg.add("s", a)
    reg.add("s", b)
    assert reg.count("s") == 2
    assert reg.pop("s") == {a, b}
    assert reg.pop("s") == set()
    reg.discard("s", a)
    assert reg.total() == 0
