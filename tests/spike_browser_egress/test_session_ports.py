"""Hermetic tests for a proxy port per session (spec 2 US-003).

Topology A's TCP listeners are faked at ``asyncio.start_server`` (the autouse
socket guard forbids TCP); topology B's ``sess-N.sock`` listeners are real unix
sockets in a short temporary directory. DNS is a patched ``getaddrinfo`` and
the clock is injected, as in ``test_sessions.py``.

test_mapping:
  spikes/browser_egress/proxy.py: tests/spike_browser_egress/test_session_ports.py
  spikes/browser_egress/sessions.py:
    tests/spike_browser_egress/test_session_ports.py
  spikes/browser_egress/session_check.py:
    tests/spike_browser_egress/test_session_ports.py
  spikes/browser_egress/compose.ports.yml:
    tests/spike_browser_egress/test_session_ports.py
  spikes/browser_egress/compose.ports.none.yml:
    tests/spike_browser_egress/test_session_ports.py
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import shutil
import tempfile
from collections.abc import Iterator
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
from spikes.browser_egress.proxy import EgressProxy, ProxyConfig, SessionPorts
from spikes.browser_egress.sessions import PortAllocator, RegistryError, SessionTable
from tests.spike_browser_egress.test_proxy import FakeWriter, Resolver, Upstream
from tests.spike_browser_egress.test_sessions import (
    _ALLOWLIST,
    _KEY,
    _TABLE,
    Clock,
    HeldUpstream,
    LinkedWriter,
)

_SPIKE = Path(__file__).resolve().parents[2] / "spikes" / "browser_egress"
_ID_A = "aaaaaaaaaaaaaaaa"
_ID_B = "bbbbbbbbbbbbbbbb"
_RANGE = range(40000, 40008)


@pytest.fixture
def short_dir() -> Iterator[Path]:
    path = Path(tempfile.mkdtemp(prefix="egp", dir="/tmp"))
    yield path
    shutil.rmtree(path, ignore_errors=True)


@pytest.fixture(autouse=True)
def validator_at_info() -> Iterator[None]:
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


class FakeServer:
    def __init__(self, handler: Any, port: int) -> None:
        self.handler = handler
        self.port = port
        self.closed = False

    def close(self) -> None:
        self.closed = True


class FakeTcp:
    """Stands in for ``asyncio.start_server``: records binds, fails on request."""

    def __init__(self) -> None:
        self.servers: list[FakeServer] = []
        self.refuse: set[int] = set()
        self.gate: asyncio.Event | None = None

    async def __call__(self, handler: Any, *, host: str, port: int, limit: int) -> Any:
        if self.gate is not None:
            await self.gate.wait()
        if port in self.refuse:
            raise OSError("address in use")
        server = FakeServer(handler, port)
        self.servers.append(server)
        return server


class PortWorld:
    """A proxy in port mode (A with a fake TCP bind, or B on real unix sockets)."""

    def __init__(self, ports: SessionPorts, upstream: Upstream | None = None) -> None:
        self.clock = Clock()
        self.table = SessionTable(
            proxy.parse_allowlist(_ALLOWLIST) or (), clock=self.clock
        )
        self.upstream = upstream or Upstream(b"HTTP/1.1 200 OK\r\n\r\n")
        self.egress = EgressProxy(
            ProxyConfig(proxy.parse_allowlist(_ALLOWLIST)),
            self.upstream,
            table=self.table,
            registry_key=_KEY,
            session_ports=ports,
        )

    async def send(self, body: dict[str, Any]) -> dict[str, Any]:
        reader = asyncio.StreamReader(limit=64 * 1024)
        reader.feed_data(sessions.encode_message(_KEY, body))
        reader.feed_eof()
        writer = FakeWriter()
        await asyncio.wait_for(self.egress.handle_registry(reader, writer), 5)
        return cast("dict[str, Any]", json.loads(bytes(writer.buffer)))

    async def register(self, session_id: str, hosts: list[str]) -> dict[str, Any]:
        return await self.send({"op": "register", "id": session_id, "hosts": hosts})

    async def drive_bound(self, session_id: str, request: bytes) -> FakeWriter:
        reader = asyncio.StreamReader()
        reader.feed_data(request)
        reader.feed_eof()
        writer = FakeWriter()
        await asyncio.wait_for(self.egress.handle_bound(session_id, reader, writer), 5)
        return writer


def _a_world(
    monkeypatch: pytest.MonkeyPatch, upstream: Upstream | None = None
) -> tuple[PortWorld, FakeTcp]:
    fake = FakeTcp()
    monkeypatch.setattr(proxy.asyncio, "start_server", fake)
    world = PortWorld(SessionPorts(host="172.30.10.2", ports=_RANGE), upstream)
    return world, fake


def _get(host: str) -> bytes:
    return f"GET http://{host}/ HTTP/1.1\r\nHost: {host}\r\n\r\n".encode()


def _lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [m for name, _lvl, m in caplog.record_tuples if name == "egress_proxy"]


# ---------------------------------------------------------------------------
# Port allocation (pure)
# ---------------------------------------------------------------------------


def test_topology_a_ports_are_drawn_from_the_range_and_never_reused() -> None:
    allocator = PortAllocator(_RANGE, reuse=False, rng=random.Random(7))
    drawn = [allocator.allocate() for _ in range(4)]
    assert len(set(drawn)) == 4 and set(drawn) <= set(_RANGE)
    for port in drawn:
        allocator.release(port)
    later = [allocator.allocate() for _ in range(4)]
    assert not set(later) & set(drawn)  # released ports are spent, not recycled
    with pytest.raises(RegistryError) as info:
        allocator.allocate()
    assert info.value.reason == "no_port"


def test_topology_b_slots_are_reused_only_after_release() -> None:
    allocator = PortAllocator(range(2), reuse=True, rng=random.Random(1))
    first, second = allocator.allocate(), allocator.allocate()
    assert {first, second} == {0, 1}
    with pytest.raises(RegistryError):
        allocator.allocate()
    allocator.release(first)
    assert allocator.allocate() == first


def test_the_draw_is_random_not_sequential() -> None:
    allocator = PortAllocator(range(40000, 41000), reuse=False)
    drawn = [allocator.allocate() for _ in range(20)]
    assert drawn != sorted(drawn)


@pytest.mark.parametrize(
    ("raw", "ok"),
    [
        ("40000-40999", True),
        ("40000-40000", True),
        ("80-90", False),  # privileged
        ("40999-40000", False),
        ("40000-50000", False),  # over MAX_PORT_RANGE
        ("40000", False),
        ("a-b", False),
    ],
)
def test_the_port_range_is_parsed_strictly(raw: str, ok: bool) -> None:
    if ok:
        assert sessions.parse_port_range(raw)[0] == int(raw.split("-")[0])
    else:
        with pytest.raises(ValueError):
            sessions.parse_port_range(raw)


def test_port_mode_registration_carries_no_secret() -> None:
    table = SessionTable(["example.com"], clock=Clock())
    body = {"op": "register", "id": _ID_A, "hosts": ["example.com"]}
    raw = sessions.encode_message(_KEY, body).rstrip(b"\n")
    applied = sessions.apply_message(
        table, _KEY, raw, proxy._canonical_entry, port_mode=True
    )
    assert applied.op == "register" and table.is_live(_ID_A)
    with pytest.raises(RegistryError):  # credential mode still needs one
        sessions.apply_message(
            SessionTable(["example.com"]), _KEY, raw, proxy._canonical_entry
        )
    with_secret = {**body, "id": _ID_B, "secret": "S" * 32}
    with pytest.raises(RegistryError) as info:
        sessions.apply_message(
            table,
            _KEY,
            sessions.encode_message(_KEY, with_secret).rstrip(b"\n"),
            proxy._canonical_entry,
            port_mode=True,
        )
    assert info.value.reason == "malformed"


def test_the_reply_carries_the_port_only_on_success() -> None:
    assert json.loads(sessions.reply(None, {"port": 40001})) == {
        "ok": True,
        "port": 40001,
    }
    refused = json.loads(sessions.reply(RegistryError("no_port"), {"port": 1}))
    assert refused == {"ok": False, "reason": "no_port"}
    assert "no_port" in sessions.REGISTRY_REASONS


def test_session_ports_come_from_the_environment() -> None:
    a = proxy.session_ports_from_env(
        {
            "SPIKE_SESSION_PORT_RANGE": "40000-40999",
            "SPIKE_SESSION_PORT_HOST": "172.30.10.2",
        }
    )
    assert a is not None and a.ports == range(40000, 41000) and a.host == "172.30.10.2"
    b = proxy.session_ports_from_env({"SPIKE_SESSION_SOCKET_DIR": "/run/x"})
    assert b is not None and b.slot_path(3) == "/run/x/sess-3.sock"
    assert proxy.session_ports_from_env({}) is None
    for bad in (
        {"SPIKE_SESSION_PORT_RANGE": "40000-40999"},  # no host
        {
            "SPIKE_SESSION_PORT_RANGE": "40000-40999",
            "SPIKE_SESSION_PORT_HOST": "0.0.0.0",
        },
        {"SPIKE_SESSION_PORT_RANGE": "1-2", "SPIKE_SESSION_PORT_HOST": "172.30.10.2"},
        {"SPIKE_SESSION_PORT_RANGE": "40000-40001", "SPIKE_SESSION_SOCKET_DIR": "/x"},
    ):
        with pytest.raises(proxy.ConfigError):
            proxy.session_ports_from_env(bad)


# ---------------------------------------------------------------------------
# Listener lifecycle (topology A, fake TCP bind)
# ---------------------------------------------------------------------------


async def test_register_opens_a_listener_on_a_port_from_the_range(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world, fake = _a_world(monkeypatch)
    reply = await world.register(_ID_A, ["example.com"])
    assert reply["ok"] is True and reply["port"] in _RANGE
    assert [s.port for s in fake.servers] == [reply["port"]]
    assert world.egress.session_listeners == {_ID_A: reply["port"]}


async def test_revoke_closes_the_listener_and_its_port_is_never_reused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world, fake = _a_world(monkeypatch)
    first = (await world.register(_ID_A, ["example.com"]))["port"]
    assert await world.send({"op": "revoke", "id": _ID_A}) == {"ok": True}
    assert fake.servers[0].closed
    assert world.egress.session_listeners == {}
    ports = {first}
    for n in range(len(_RANGE) - 1):
        reply = await world.register(f"{n:016x}", ["example.com"])
        ports.add(reply["port"])
        await world.send({"op": "revoke", "id": f"{n:016x}"})
    assert ports == set(_RANGE)
    assert await world.register("c" * 16, ["example.com"]) == {
        "ok": False,
        "reason": "no_port",
    }


async def test_a_port_that_will_not_bind_is_burnt_and_another_drawn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world, fake = _a_world(monkeypatch)
    fake.refuse = set(range(40000, 40007))
    reply = await world.register(_ID_A, ["example.com"])
    assert reply == {"ok": True, "port": 40007}  # seven burnt, the eighth binds


async def test_when_no_port_binds_the_registration_is_refused_and_undone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world, fake = _a_world(monkeypatch)
    fake.refuse = set(_RANGE)
    assert await world.register(_ID_A, ["example.com"]) == {
        "ok": False,
        "reason": "no_port",
    }
    assert not world.table.is_live(_ID_A)
    assert world.egress.session_listeners == {}


async def test_a_lapsed_lease_closes_the_listener(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world, fake = _a_world(monkeypatch)
    await world.register(_ID_A, ["example.com"])
    world.clock.now += sessions.LEASE_SECONDS + 1
    assert world.egress.expire_sessions() == [_ID_A]
    assert fake.servers[0].closed and world.egress.session_listeners == {}


async def test_a_revoke_while_the_listener_opens_leaves_no_listener(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world, fake = _a_world(monkeypatch)
    fake.gate = asyncio.Event()
    pending = asyncio.create_task(world.register(_ID_A, ["example.com"]))
    for _ in range(100):
        if world.table.is_live(_ID_A):
            break
        await asyncio.sleep(0.005)
    assert await world.send({"op": "revoke", "id": _ID_A}) == {"ok": True}
    fake.gate.set()
    reply = await pending
    assert reply == {"ok": False, "reason": "unknown_session"}
    assert all(s.closed for s in fake.servers)
    assert world.egress.session_listeners == {}


# ---------------------------------------------------------------------------
# Requests on a session's own listener
# ---------------------------------------------------------------------------


async def test_a_request_on_a_session_port_needs_no_credential_and_is_attributed(
    monkeypatch: pytest.MonkeyPatch,
    resolver: Resolver,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    world, _ = _a_world(monkeypatch)
    await world.register(_ID_A, ["example.com"])
    writer = await world.drive_bound(_ID_A, _get("example.com"))
    assert bytes(writer.buffer).startswith(b"HTTP/1.1 200")
    lines = _lines(caplog)
    assert any(
        line.startswith(f"allow session={_ID_A} host=example.com") for line in lines
    )
    assert "challenge" not in lines


async def test_a_session_port_is_confined_to_its_own_allowlist(
    monkeypatch: pytest.MonkeyPatch,
    resolver: Resolver,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    world, _ = _a_world(monkeypatch)
    await world.register(_ID_A, ["example.com"])
    writer = await world.drive_bound(_ID_A, _get("example.org"))
    assert b" 403 " in bytes(writer.buffer)
    assert f"refuse reason=not_allowlisted session={_ID_A}" in _lines(caplog)


@pytest.mark.parametrize(
    ("target", "reason"),
    [("172.30.10.2:40001", "bad_port"), ("127.0.0.1:443", "not_allowlisted")],
)
async def test_a_page_addressing_another_sessions_port_is_refused_by_its_own(
    monkeypatch: pytest.MonkeyPatch,
    resolver: Resolver,
    caplog: pytest.LogCaptureFixture,
    target: str,
    reason: str,
) -> None:
    caplog.set_level(logging.DEBUG)
    world, _ = _a_world(monkeypatch)
    await world.register(_ID_A, ["example.com"])
    await world.register(_ID_B, ["example.com"])
    request = f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode()
    writer = await world.drive_bound(_ID_A, request)
    assert b" 403 " in bytes(writer.buffer)
    lines = _lines(caplog)
    assert f"refuse reason={reason} session={_ID_A}" in lines
    assert not any(
        f"session={_ID_B}" in line for line in lines if not line.startswith("registry")
    )


async def test_a_closed_sessions_listener_refuses_as_session_closed(
    monkeypatch: pytest.MonkeyPatch,
    resolver: Resolver,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    world, _ = _a_world(monkeypatch)
    await world.register(_ID_A, ["example.com"])
    await world.send({"op": "revoke", "id": _ID_A})
    writer = await world.drive_bound(_ID_A, _get("example.com"))
    assert b" 403 " in bytes(writer.buffer)
    assert f"refuse reason=session_closed session={_ID_A}" in _lines(caplog)
    assert world.upstream.dials == []


async def _open_bound_tunnel(
    world: PortWorld, session_id: str
) -> tuple[asyncio.Task[None], LinkedWriter]:
    reader = asyncio.StreamReader()
    reader.feed_data(b"CONNECT example.com:80 HTTP/1.1\r\nHost: example.com\r\n\r\n")
    writer = LinkedWriter(reader)
    task = asyncio.create_task(world.egress.handle_bound(session_id, reader, writer))
    for _ in range(200):
        if world.egress._tunnels:
            break
        await asyncio.sleep(0.005)
    return task, writer


@pytest.mark.parametrize("how", ["revoke", "lapse"])
async def test_revoke_and_lapse_close_the_sessions_open_tunnels(
    monkeypatch: pytest.MonkeyPatch,
    resolver: Resolver,
    caplog: pytest.LogCaptureFixture,
    how: str,
) -> None:
    caplog.set_level(logging.DEBUG)
    world, fake = _a_world(monkeypatch, HeldUpstream())
    await world.register(_ID_A, ["example.com"])
    task, writer = await _open_bound_tunnel(world, _ID_A)
    assert not task.done()
    if how == "revoke":
        assert await world.send({"op": "revoke", "id": _ID_A}) == {"ok": True}
    else:
        world.clock.now += sessions.LEASE_SECONDS + 1
        world.egress.expire_sessions()
    await asyncio.wait_for(task, 5)
    assert writer.closed and fake.servers[0].closed
    assert f"refuse reason=session_closed session={_ID_A}" in _lines(caplog)


# ---------------------------------------------------------------------------
# Topology B: real sess-N.sock listeners
# ---------------------------------------------------------------------------


async def test_topology_b_binds_a_slot_socket_and_revoke_removes_it(
    short_dir: Path, resolver: Resolver, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    world = PortWorld(SessionPorts(socket_dir=str(short_dir), slots=4))
    reply = await world.register(_ID_A, ["example.com"])
    assert reply["ok"] is True and reply["slot"] in range(4)
    path = short_dir / f"sess-{reply['slot']}.sock"
    assert path.exists() and (path.stat().st_mode & 0o777) == 0o660
    reader, writer = await asyncio.open_unix_connection(str(path))
    writer.write(_get("example.com"))
    await writer.drain()
    head = await asyncio.wait_for(reader.readline(), 5)
    writer.close()
    assert head.startswith(b"HTTP/1.1 200")
    await asyncio.sleep(0.05)
    assert any(line.startswith(f"allow session={_ID_A}") for line in _lines(caplog))
    await world.send({"op": "revoke", "id": _ID_A})
    assert not path.exists()
    with pytest.raises(OSError):
        await asyncio.open_unix_connection(str(path))
    again = await world.register(_ID_B, ["example.com"])
    assert again["slot"] in range(4)  # the fixed pool recycles closed slots
    await world.send({"op": "revoke", "id": _ID_B})


def test_the_relay_pool_is_64_loopback_ports_onto_sess_sockets() -> None:
    pool = relay.session_pool()
    assert len(pool) == sessions.PORT_POOL_SIZE == 64
    assert pool[0] == (("127.0.0.1", 3200), "/run/forage/proxy-sock/sess-0.sock")
    assert pool[-1] == (("127.0.0.1", 3263), "/run/forage/proxy-sock/sess-63.sock")
    assert relay.SESSION_POOL_BASE == sessions.PORT_POOL_BASE


def test_the_launcher_starts_the_relay_pool_only_when_asked() -> None:
    plain = browser_launch.helper_command("none", cdp_pipe=True, background=True)
    pooled = browser_launch.helper_command(
        "none", cdp_pipe=True, background=True, session_pool=True
    )
    assert plain is not None and "--session-pool" not in plain
    assert pooled is not None and pooled[-1] == "--session-pool"
    opts = browser_launch.parse_args(
        ["--cdp-pipe", "--session-pool"], {"FORAGE_SPIKE_PROXY": "http://x:1"}
    )
    assert opts.session_pool


# ---------------------------------------------------------------------------
# The controller in port mode
# ---------------------------------------------------------------------------


class _PortRegistry:
    def __init__(self, value: int | None = 7, outcome: str = "ok") -> None:
        self.value = value
        self.outcome = outcome
        self.calls: list[tuple[str, str]] = []

    def register_port(
        self, session_id: str, hosts: list[str]
    ) -> tuple[str, int | None]:
        self.calls.append(("register", session_id))
        return self.outcome, self.value

    def revoke(self, session_id: str) -> str:
        self.calls.append(("revoke", session_id))
        return "ok"


class _Ctx:
    def close(self) -> None:
        pass


class _Browser:
    def __init__(self) -> None:
        self.kwargs: dict[str, Any] = {}

    def new_context(self, **kwargs: Any) -> _Ctx:
        self.kwargs = kwargs
        return _Ctx()


def _port_controller(
    registry: _PortRegistry, host: str, base: int
) -> tuple[Any, _Browser]:
    browser = _Browser()
    ctl = controller.Controller(
        cast(Any, browser),
        "https://example.com/",
        cast(Any, registry),
        None,
        host,
        base,
    )
    return ctl, browser


@pytest.mark.parametrize(
    ("host", "base", "value", "server"),
    [
        ("172.30.10.2", 0, 40123, "http://172.30.10.2:40123"),
        ("127.0.0.1", 3200, 7, "http://127.0.0.1:3207"),
    ],
)
def test_a_port_session_context_uses_its_port_and_no_credential(
    host: str, base: int, value: int, server: str
) -> None:
    registry = _PortRegistry(value)
    ctl, browser = _port_controller(registry, host, base)
    handle = ctl.open_session(["example.com"])
    assert browser.kwargs["proxy"] == {"server": server}
    assert handle.port == base + value and handle.secret == ""
    assert ctl.close_context(handle.context) == "ok"
    assert registry.calls == [
        ("register", handle.session_id),
        ("revoke", handle.session_id),
    ]


def test_a_refused_port_registration_opens_no_context() -> None:
    registry = _PortRegistry(None, "no_port")
    ctl, browser = _port_controller(registry, "172.30.10.2", 0)
    with pytest.raises(controller.ControllerError):
        ctl.open_session(["example.com"])
    assert browser.kwargs == {} and ctl.bound.open == 0


def test_the_sweep_is_bounded_to_64_ports_and_scale_to_64_sessions() -> None:
    assert controller.parse_sweep("40000-40999", 0) == list(range(40000, 40064))
    assert controller.parse_sweep(None, 3200) == list(range(3200, 3264))
    with pytest.raises(controller.ControllerError):
        controller.parse_sweep("x-y", 0)
    assert controller.parse_args(["scale", "--count=64"]).count == 64
    with pytest.raises(controller.ControllerError):
        controller.parse_args(["scale", "--count=65"])
    for mode in ("port-lifecycle", "crossport"):
        assert controller.parse_args([mode]).mode == mode


# ---------------------------------------------------------------------------
# Host-side checks and compose pins
# ---------------------------------------------------------------------------


def test_session_check_expects_zero_challenges_in_port_mode() -> None:
    fixture = sessions.parse_fixture(
        yaml.safe_load(
            (Path(__file__).parent / "fixtures" / "sessions.yaml").read_text()
        )
    )
    scenario = fixture.scenarios["isolation"]
    ids = {"alpha": _ID_A, "beta": _ID_B}
    lines = [
        f"allow session={_ID_A} host=example.com ip=1 port=80",
        f"allow session={_ID_B} host=example.org ip=1 port=80",
        f"refuse reason=not_allowlisted session={_ID_A}",
        f"refuse reason=not_allowlisted session={_ID_B}",
    ]
    tokens = session_check.check(scenario, ids, lines, expect_challenge=0)
    assert [t for t in tokens if t.startswith("fail:")] == []
    assert "fail:challenge-total:1" in session_check.check(
        scenario, ids, [*lines, "challenge"], expect_challenge=0
    )


def test_crossport_report_fails_when_beta_is_reached() -> None:
    ctl = [f"session name=alpha id={_ID_A}", f"session name=beta id={_ID_B}"]
    clean = session_check.crossport_report(
        ctl,
        [f"refuse reason=bad_port session={_ID_A}"] * 3 + ["refuse reason=background"],
    )
    assert clean[-1] == "ok:crossport-beta-unreached"
    assert "alpha_refusals={'bad_port': 3}" in clean[0]
    assert "sessionless_refusals={'background': 1}" in clean[0]
    registry_only = session_check.crossport_report(
        ctl,
        [
            f"2026 registry ok op=register session={_ID_B}",
            f"2026 registry ok op=revoke session={_ID_B}",
        ],
    )
    assert registry_only[-1] == "ok:crossport-beta-unreached"
    reached = session_check.crossport_report(
        ctl, [f"refuse reason=bad_request session={_ID_B}"]
    )
    assert reached[-1] == "fail:crossport-beta-reached:1"


def _yaml(name: str) -> dict[str, Any]:
    return cast("dict[str, Any]", yaml.safe_load((_SPIKE / name).read_text()))


@pytest.mark.parametrize("file", ["compose.ports.yml", "compose.ports.none.yml"])
def test_the_port_overrides_mount_the_key_only_into_controller_and_proxy(
    file: str,
) -> None:
    services = _yaml(file)["services"]
    with_key = {
        name
        for name, svc in services.items()
        if any("registry.key" in str(v) for v in svc.get("volumes", []))
    }
    assert with_key == {"controller", "proxy"}
    assert "FORAGE_SPIKE_SECRET_SINK" not in services["controller"]["environment"]


def test_the_port_overrides_pin_the_range_and_the_pool() -> None:
    a = _yaml("compose.ports.yml")["services"]
    assert a["proxy"]["environment"]["SPIKE_SESSION_PORT_RANGE"] == "40000-40999"
    assert a["proxy"]["environment"]["SPIKE_SESSION_PORT_HOST"] == "172.30.10.2"
    b = _yaml("compose.ports.none.yml")["services"]
    assert b["proxy"]["environment"]["SPIKE_SESSION_SOCKET_DIR"] == (
        "/run/forage/proxy-sock"
    )
    assert b["controller"]["environment"]["FORAGE_SPIKE_SESSION_PORT_BASE"] == "3200"
    script = (_SPIKE / "run_session_ports.sh").read_text()
    assert "--session-pool" in script and "--expect-challenge=0" in script


_VOCAB = re.compile(
    r"^(allow session=[0-9a-f]{16} host=\S+ ip=\S+ port=\d+"
    r"|refuse reason=\w+( session=[0-9a-f]{16})?"
    r"|registry (ok op=(register|renew|revoke)|refuse reason=\w+)"
    r"( session=[0-9a-f]{16})?)$"
)


async def test_port_mode_lines_are_closed_vocabulary_and_never_name_a_port(
    monkeypatch: pytest.MonkeyPatch,
    resolver: Resolver,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    world, _ = _a_world(monkeypatch)
    port = (await world.register(_ID_A, ["example.com"]))["port"]
    await world.drive_bound(_ID_A, _get("example.com"))
    await world.drive_bound(_ID_A, _get("example.org"))
    await world.send({"op": "revoke", "id": _ID_A})
    await world.drive_bound(_ID_A, _get("example.com"))
    lines = _lines(caplog)
    assert lines and all(_VOCAB.match(line) for line in lines), lines
    assert not any(str(port) in line for line in lines)
