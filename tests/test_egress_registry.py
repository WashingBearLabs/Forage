"""``egress.registry``: the authenticated registration socket."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import secrets
import stat
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import pytest

from egress import registry as registry_module
from egress.auth import ConnectionHandle
from egress.config import EgressConfigError
from egress.logs import LOG_FORMATS
from egress.registry import (
    MAX_DISCARDING,
    MAX_REGISTRY_CONNECTIONS,
    RegistryServer,
)
from egress.registry_protocol import (
    MAX_LINE_BYTES,
    REGISTRY_COUNTER_KEYS,
    canonical,
    generate_key,
    sign,
)
from egress.sessions import SessionTable
from egress.sockets import SocketPathOccupiedError, bind_unix_socket
from pipeline.session_policy import (
    SCHEMA_VERSION,
    Origin,
    OriginSets,
    SessionPolicy,
    serialise,
)
from tests.test_egress_sessions import _load

KEY = b"k" * 40
STARTED = 1000.0
START_WALL = 2000.0
MAX_SESSIONS = 4
MAX_LEASE = 900
SECRET_SENTINEL = "SENTINEL-key-file-contents-0123456789"


def _snapshot(denied: tuple[str, ...] = ("evil.example",)) -> dict[str, object]:
    policy = SessionPolicy(
        schema_version=SCHEMA_VERSION,
        origin_sets=OriginSets(
            read=frozenset({Origin.parse("https://example.com")}), act=frozenset()
        ),
        denied_hosts=frozenset(denied),
        fail_closed=False,
        threshold=0.5,
    )
    return cast(dict[str, object], json.loads(serialise(policy)))


@dataclass
class Clock:
    wall: float = START_WALL
    mono: float = 100.0

    def now_wall(self) -> float:
        return self.wall

    def now_mono(self) -> float:
        return self.mono


def line(
    op: str,
    ts: object,
    *,
    key: bytes = KEY,
    nonce: str | None = None,
    **extra: object,
) -> bytes:
    """A signed line, newline included."""
    fields: dict[str, object] = {
        "op": op,
        "nonce": nonce or secrets.token_hex(16),
        "ts": ts,
        **extra,
    }
    return canonical({**fields, "mac": sign(key, fields)}) + b"\n"


def register_line(ts: object, lease: object = 60, **kw: Any) -> bytes:
    snap = kw.pop("snapshot", None) or _snapshot()
    return line("register", ts, lease=lease, snapshot=snap, **kw)


@dataclass
class Harness:
    server: RegistryServer
    table: SessionTable
    clock: Clock
    path: Path
    closed: list[str] = field(default_factory=lambda: cast(list[str], []))
    active: int = 0
    peak: int = 0

    async def call(self, raw: bytes) -> dict[str, Any]:
        """Run one line through the server's logic, without a socket."""
        return cast(dict[str, Any], await self.server._process(raw.rstrip(b"\n")))

    async def talk(self, raw: bytes, *, timeout: float = 5.0) -> dict[str, Any]:
        reader, writer = await asyncio.open_unix_connection(
            self.path, limit=MAX_LINE_BYTES * 4
        )
        try:
            writer.write(raw)
            await writer.drain()
            reply = await asyncio.wait_for(reader.readline(), timeout)
        finally:
            writer.close()
        return cast(dict[str, Any], json.loads(reply))

    def reason(self, reply: dict[str, Any]) -> str:
        assert reply["ok"] is False
        return cast(str, reply["reason"])


async def _start(
    short_socket_dir: Path,
    *,
    key: bytes | None = KEY,
    on_close: Callable[[str], Any] | None = None,
    read_deadline: float = 5.0,
    key_path: Path | None = None,
    wall: float = START_WALL,
    started: float = STARTED,
) -> tuple[Harness, asyncio.AbstractServer]:
    clock = Clock(wall=wall)
    table = SessionTable(MAX_SESSIONS, MAX_LEASE)
    holder: dict[str, Harness] = {}

    async def default_on_close(session_id: str) -> int:
        holder["h"].closed.append(session_id)
        return 0

    server = RegistryServer(
        table,
        key,
        on_close=on_close or default_on_close,
        clock_wall=clock.now_wall,
        clock_mono=clock.now_mono,
        started_at_wall=started,
        key_path=key_path or short_socket_dir / "missing.key",
        read_deadline=read_deadline,
    )
    path = short_socket_dir / "r.sock"
    harness = Harness(server, table, clock, path)
    holder["h"] = harness

    async def accept(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        harness.active += 1
        harness.peak = max(harness.peak, harness.active)
        try:
            await server.handle_connection(
                reader, writer, ConnectionHandle(writer.transport)
            )
        finally:
            harness.active -= 1

    listener = await asyncio.start_unix_server(
        accept, sock=bind_unix_socket(path), limit=MAX_LINE_BYTES + 2
    )
    return harness, listener


@pytest.fixture
async def h(short_socket_dir: Path) -> AsyncIterator[Harness]:
    harness, listener = await _start(short_socket_dir)
    yield harness
    listener.close()
    await harness.server.close()


# -- register ------------------------------------------------------------


async def test_register_returns_a_credential_and_the_session_is_live(
    h: Harness,
) -> None:
    reply = await h.talk(register_line(2000))
    assert reply["ok"] is True
    assert len(reply["id"]) == 32
    assert len(reply["secret"]) >= 43
    assert reply["expires"] == int(START_WALL + 60)
    assert h.table.is_live(reply["id"], h.clock.mono)
    assert h.table.authenticate(reply["id"], reply["secret"], h.clock.mono) == "live"


_SIGNED_BAD: dict[str, Callable[[], bytes]] = {
    "unknown_op": lambda: line("explode", 2000),
    "missing_field": lambda: line("register", 2000, snapshot=_snapshot()),
    "extra_field": lambda: register_line(2000, extra=1),
    "ts_bool": lambda: register_line(True),
    "ts_float": lambda: register_line(2000.0),
    "ts_zero": lambda: register_line(0),
    "lease_str": lambda: register_line(2000, lease="60"),
    "short_nonce": lambda: register_line(2000, nonce="a" * 31),
    "upper_nonce": lambda: register_line(2000, nonce="A" * 32),
    "snapshot_not_object": lambda: line("register", 2000, lease=60, snapshot=[]),
    "renew_bad_id": lambda: line("renew", 2000, id="A" * 32, lease=60),
    "revoke_short_id": lambda: line("revoke", 2000, id="a" * 31),
}


@pytest.mark.parametrize("name", sorted(_SIGNED_BAD))
async def test_a_signed_but_invalid_message_is_malformed_and_touches_nothing(
    h: Harness, name: str
) -> None:
    reply = await h.talk(_SIGNED_BAD[name]())
    assert h.reason(reply) == "malformed"
    assert h.table.live_count(h.clock.mono) == 0
    assert h.server.nonce_count == 0


@pytest.mark.parametrize(
    ("raw", "token"),
    [
        (register_line(2000, key=b"z" * 40), "bad_mac"),
        (b"not json\n", "malformed"),
        (b"[1,2]\n", "malformed"),
        (b'{"op":"register","mac":"' + b"0" * 64 + b'"}\n', "bad_mac"),
        (b'{"op":"register","op":"renew"}\n', "malformed"),
    ],
)
async def test_unauthenticated_lines_are_refused_before_any_state(
    h: Harness, raw: bytes, token: str
) -> None:
    assert h.reason(await h.talk(raw)) == token
    assert h.table.live_count(h.clock.mono) == 0
    assert h.server.nonce_count == 0


async def test_4096_bad_mac_messages_leave_the_nonce_store_empty(h: Harness) -> None:
    for _ in range(4096):
        reply = await h.call(register_line(2000, key=b"z" * 40))
        assert reply["reason"] == "bad_mac"
    assert h.server.nonce_count == 0
    assert (await h.call(register_line(2000)))["ok"] is True


async def test_a_bad_snapshot_is_refused_and_consumes_its_nonce(h: Harness) -> None:
    raw = register_line(2000, snapshot={"schema_version": 99})
    assert h.reason(await h.call(raw)) == "bad_snapshot"
    assert h.server.nonce_count == 1
    assert h.table.live_count(h.clock.mono) == 0
    assert h.reason(await h.call(raw)) == "replay"


async def test_register_refusals_from_the_table(h: Harness) -> None:
    assert h.reason(await h.call(register_line(2000, lease=29))) == "bad_lease"
    for _ in range(MAX_SESSIONS):
        assert (await h.call(register_line(2000)))["ok"] is True
    assert h.reason(await h.call(register_line(2000))) == "too_many_sessions"
    # The nonce of a refused message is spent all the same.
    assert h.server.nonce_count == MAX_SESSIONS + 2


async def test_a_denylist_snapshot_is_never_checked_for_widening(h: Harness) -> None:
    reply = await h.call(register_line(2000, snapshot=_snapshot(denied=())))
    assert reply["ok"] is True


# -- time and nonces -----------------------------------------------------


async def test_a_replayed_message_is_refused(h: Harness) -> None:
    raw = register_line(2000)
    assert (await h.call(raw))["ok"] is True
    assert h.reason(await h.call(raw)) == "replay"


async def test_the_time_check_runs_before_the_nonce_lookup(h: Harness) -> None:
    raw = register_line(2030)
    assert (await h.call(raw))["ok"] is True
    h.clock.wall = 2060
    assert h.reason(await h.call(raw)) == "replay"
    h.clock.wall = 2061
    assert h.reason(await h.call(raw)) == "stale"


@pytest.mark.parametrize(("ts", "ok"), [(1970, True), (2030, True)])
async def test_the_window_edges_are_accepted(h: Harness, ts: int, ok: bool) -> None:
    assert (await h.call(register_line(ts)))["ok"] is ok


@pytest.mark.parametrize("ts", [1969, 2031])
async def test_beyond_the_window_is_stale(h: Harness, ts: int) -> None:
    assert h.reason(await h.call(register_line(ts))) == "stale"
    assert h.server.nonce_count == 0


async def test_the_start_floor_uses_the_whole_second(short_socket_dir: Path) -> None:
    harness, listener = await _start(short_socket_dir, wall=1001.0, started=1000.7)
    try:
        assert (await harness.call(register_line(1000)))["ok"] is True
        assert harness.reason(await harness.call(register_line(999))) == "stale"
    finally:
        listener.close()
        await harness.server.close()


async def test_a_backward_clock_step_never_freshens_a_captured_message(
    h: Harness,
) -> None:
    captured = register_line(2000)
    assert (await h.call(captured))["ok"] is True
    for wall in (2000, 1990, 2040):
        h.clock.wall = wall
        reply = await h.call(captured)
        assert reply["ok"] is False
        assert reply["reason"] in {"replay", "stale"}


async def test_a_fresh_message_within_30_of_the_mark_is_accepted(
    h: Harness,
) -> None:
    assert (await h.call(register_line(2000)))["ok"] is True
    h.clock.wall = 1990
    assert (await h.call(register_line(1990)))["ok"] is True


async def test_a_full_nonce_store_is_busy_and_evicts_nothing(h: Harness) -> None:
    session = await h.call(register_line(2000))
    sid = session["id"]
    for _ in range(4095):
        reply = await h.call(line("renew", 2000, id=sid, lease=60))
        assert reply["ok"] is True
    assert h.server.nonce_count == 4096
    assert h.reason(await h.call(register_line(2000))) == "registry_busy"
    assert h.server.nonce_count == 4096
    # Every stored nonce has ts 2000, expiring after 2035.
    h.clock.wall = 2036
    assert (await h.call(register_line(2036)))["ok"] is True


async def test_clock_regression_is_reported_and_never_reset(h: Harness) -> None:
    assert h.server.clock_regressed is False
    h.clock.wall = START_WALL + 120
    assert (await h.call(register_line(2120)))["ok"] is True
    h.clock.wall = START_WALL
    assert h.server.clock_regressed is True
    assert h.reason(await h.call(register_line(2000))) == "stale"
    assert h.server.clock_regressed is True
    h.clock.wall = START_WALL + 91
    assert h.server.clock_regressed is False
    assert (await h.call(register_line(2091)))["ok"] is True


# -- framing --------------------------------------------------------------


async def test_the_largest_valid_snapshot_registers(short_socket_dir: Path) -> None:
    label = "a" * 63
    host = ".".join([label, label, label, "a" * 61])

    def origins(prefix: str) -> list[dict[str, object]]:
        return [
            {"scheme": "https", "host": f"{prefix}{i:02d}" + host[3:], "port": 443}
            for i in range(64)
        ]

    snapshot: dict[str, object] = {
        "schema_version": 1,
        "origin_sets": {"read": origins("r"), "act": origins("r")},
        "denied_hosts": [f"{i:03d}" + host[3:] for i in range(256)],
        "fail_closed": False,
        "threshold": 0.5,
        "ignored": [],
    }
    harness, listener = await _start(short_socket_dir)
    try:
        raw = register_line(2000, lease=60, snapshot=snapshot)
        assert 64 * 1024 < len(raw) <= MAX_LINE_BYTES
        assert (await harness.talk(raw))["ok"] is True
    finally:
        listener.close()
        await harness.server.close()


def _padded(size: int) -> bytes:
    """A line with exactly *size* content bytes (a JSON object), plus newline."""
    prefix, suffix = b'{"x":"', b'"}'
    return prefix + b"a" * (size - len(prefix) - len(suffix)) + suffix + b"\n"


async def test_a_line_of_exactly_the_limit_is_decoded_not_refused_on_size(
    h: Harness,
) -> None:
    raw = _padded(MAX_LINE_BYTES)
    assert len(raw) == MAX_LINE_BYTES + 1
    assert h.reason(await h.talk(raw)) == "malformed"


@pytest.mark.parametrize("size", [MAX_LINE_BYTES + 1, 2 * 1024 * 1024])
async def test_an_oversize_line_gets_the_reply_after_the_write_finishes(
    h: Harness, size: int
) -> None:
    reader, writer = await asyncio.open_unix_connection(h.path)
    writer.write(_padded(size))
    await writer.drain()
    reply = json.loads(await asyncio.wait_for(reader.readline(), 5))
    writer.close()
    assert reply == {"ok": False, "reason": "oversize"}
    assert h.server.counters["oversize"] == 1


async def test_hostile_lines_are_malformed_and_leave_no_traceback(
    h: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    nested = b"[" * 100_000 + b"\n"
    accented = json.dumps({"op": "register", "mac": "é" * 64}).encode() + b"\n"
    nulled = json.dumps({"op": "register", "mac": None}).encode() + b"\n"
    for raw in (nested, accented, nulled):
        assert h.reason(await h.talk(raw)) == "malformed"
    assert (await h.talk(register_line(2000)))["ok"] is True
    assert all(r.exc_info is None for r in caplog.records)
    assert "Traceback" not in caplog.text


async def test_a_17th_connection_writing_300kb_reads_busy(h: Harness) -> None:
    held = [
        await asyncio.open_unix_connection(h.path)
        for _ in range(MAX_REGISTRY_CONNECTIONS)
    ]
    await asyncio.sleep(0.05)
    reader, writer = await asyncio.open_unix_connection(h.path)
    writer.write(b"x" * 300_000)
    await writer.drain()
    reply = json.loads(await asyncio.wait_for(reader.readline(), 5))
    writer.close()
    assert reply == {"ok": False, "reason": "registry_busy"}
    for _, w in held:
        w.close()


async def test_the_33rd_connection_closes_at_once_and_transports_stay_bounded(
    h: Harness,
) -> None:
    held: list[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = []
    for _ in range(MAX_REGISTRY_CONNECTIONS + MAX_DISCARDING):
        held.append(await asyncio.open_unix_connection(h.path))
        await asyncio.sleep(0.005)
    await asyncio.sleep(0.1)
    busy_before = h.server.counters["registry_busy"]
    started = time.monotonic()
    reader, writer = await asyncio.open_unix_connection(h.path)
    data = await asyncio.wait_for(reader.read(), 1.0)
    assert time.monotonic() - started < 0.1
    assert b"registry_busy" in data
    writer.close()
    assert h.server.counters["registry_busy"] > busy_before
    for _ in range(100):
        r, w = await asyncio.open_unix_connection(h.path)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(r.read(), 1.0)
        w.close()
        # The refused connection is gone again; only the held ones remain.
        assert h.active <= MAX_REGISTRY_CONNECTIONS + MAX_DISCARDING
    # One more may exist for the instant its refusal is being written.
    assert h.peak <= MAX_REGISTRY_CONNECTIONS + MAX_DISCARDING + 1
    for _, w in held:
        w.close()


async def test_a_silent_client_gets_malformed_at_the_deadline(
    short_socket_dir: Path,
) -> None:
    harness, listener = await _start(short_socket_dir, read_deadline=0.2)
    try:
        reader, writer = await asyncio.open_unix_connection(harness.path)
        started = time.monotonic()
        reply = json.loads(await asyncio.wait_for(reader.readline(), 3))
        assert reply == {"ok": False, "reason": "malformed"}
        assert await asyncio.wait_for(reader.read(), 3) == b""
        assert 0.15 < time.monotonic() - started < 1.5
        writer.close()
    finally:
        listener.close()
        await harness.server.close()


async def test_close_returns_quickly_and_leaves_no_handler_task(
    h: Harness,
) -> None:
    _idle = await asyncio.open_unix_connection(h.path)
    _half = await asyncio.open_unix_connection(h.path)
    _half[1].write(b'{"op":"regi')
    await _half[1].drain()
    await asyncio.sleep(0.1)
    tasks = set(h.server._tasks)
    assert len(tasks) == 2
    started = time.monotonic()
    await h.server.close()
    assert time.monotonic() - started < 1.0
    assert all(t.done() for t in tasks)
    assert not h.server._tasks
    _idle[1].close()
    _half[1].close()


def test_counter_keys_import_without_the_server() -> None:
    code = (
        "import sys\n"
        "from egress.registry_protocol import REGISTRY_COUNTER_KEYS\n"
        "assert REGISTRY_COUNTER_KEYS\n"
        "assert 'egress.registry' not in sys.modules\n"
        "assert 'egress.server' not in sys.modules\n"
    )
    done = subprocess.run(
        [sys.executable, "-I", "-c", code],
        cwd=Path(__file__).resolve().parent.parent,
        capture_output=True,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parent.parent)},
        check=False,
    )
    assert done.returncode == 0, done.stderr


# -- renew and revoke: the Protocol semantics table ---------------------


async def _register(h: Harness, lease: int = 60) -> str:
    return cast(str, (await h.call(register_line(2000, lease=lease)))["id"])


async def test_renew_live_sets_expiry_to_now_plus_lease(h: Harness) -> None:
    sid = await _register(h)
    h.clock.mono += 20
    h.clock.wall += 20
    reply = await h.call(line("renew", 2020, id=sid, lease=120))
    assert reply == {"ok": True, "expires": int(h.clock.wall + 120)}
    assert h.table.is_live(sid, h.clock.mono + 119)
    assert not h.table.is_live(sid, h.clock.mono + 121)


async def test_renew_bad_lease(h: Harness) -> None:
    sid = await _register(h)
    reply = await h.call(line("renew", 2000, id=sid, lease=MAX_LEASE + 1))
    assert h.reason(reply) == "bad_lease"


async def test_renew_closed_is_session_closed(h: Harness) -> None:
    sid = await _register(h)
    await h.call(line("revoke", 2000, id=sid))
    assert h.reason(await h.call(line("renew", 2000, id=sid, lease=60))) == (
        "session_closed"
    )


async def test_renew_lapsed_but_unreaped_is_session_closed(h: Harness) -> None:
    sid = await _register(h, lease=30)
    h.clock.mono += 31
    assert h.reason(await h.call(line("renew", 2000, id=sid, lease=60))) == (
        "session_closed"
    )


async def test_renew_unknown(h: Harness) -> None:
    reply = await h.call(line("renew", 2000, id="c" * 32, lease=60))
    assert h.reason(reply) == "unknown_session"


async def test_revoke_live_aborts_then_acknowledges(h: Harness) -> None:
    sid = await _register(h)
    assert await h.call(line("revoke", 2000, id=sid)) == {"ok": True}
    assert h.closed == [sid]
    assert not h.table.is_live(sid, h.clock.mono)


async def test_revoke_closed_is_idempotent_and_still_aborts(h: Harness) -> None:
    sid = await _register(h)
    await h.call(line("revoke", 2000, id=sid))
    assert await h.call(line("revoke", 2000, id=sid)) == {"ok": True}
    assert h.closed == [sid, sid]


async def test_revoke_unknown(h: Harness) -> None:
    assert h.reason(await h.call(line("revoke", 2000, id="d" * 32))) == (
        "unknown_session"
    )
    assert h.closed == []


async def test_revoke_awaits_on_close_before_the_reply_for_live_and_lapsed(
    short_socket_dir: Path,
) -> None:
    events: list[str] = []

    async def on_close(session_id: str) -> int:
        await asyncio.sleep(0.05)
        events.append("closed")
        return 1

    harness, listener = await _start(short_socket_dir, on_close=on_close)
    try:
        live = (await harness.call(register_line(2000)))["id"]
        lapsed = (await harness.call(register_line(2000, lease=30)))["id"]
        harness.clock.mono += 31  # `lapsed` ran out unreaped; `live` still holds
        for sid in (live, lapsed):
            events.clear()
            reply = await harness.talk(line("revoke", 2000, id=sid))
            events.append("replied")
            assert reply == {"ok": True}
            assert events == ["closed", "replied"]
    finally:
        listener.close()
        await harness.server.close()


async def test_revoke_with_a_stuck_on_close_replies_after_about_a_second(
    short_socket_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async def stuck(session_id: str) -> int:
        await asyncio.Event().wait()
        return 0

    caplog.set_level(logging.INFO)
    harness, listener = await _start(short_socket_dir, on_close=stuck)
    try:
        sid = (await harness.call(register_line(2000)))["id"]
        started = time.monotonic()
        reply = await harness.talk(line("revoke", 2000, id=sid))
        elapsed = time.monotonic() - started
        assert reply == {"ok": True}
        assert 0.9 < elapsed < 2.0
        assert not harness.table.is_live(sid, harness.clock.mono)
        assert "internal_error type=TimeoutError" in caplog.text
    finally:
        listener.close()
        await harness.server.close()


# -- the key -------------------------------------------------------------


async def test_without_a_key_every_op_is_unavailable(
    short_socket_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    key_path = short_socket_dir / "registry.key"
    key_path.write_bytes(SECRET_SENTINEL.encode())
    key_path.chmod(0o666)  # unsafe: the file is refused, never read into a log
    harness, listener = await _start(short_socket_dir, key=None, key_path=key_path)
    try:
        assert harness.server.key_available is False
        for raw in (
            register_line(2000),
            line("renew", 2000, id="a" * 32, lease=60),
            line("revoke", 2000, id="a" * 32),
        ):
            assert harness.reason(await harness.talk(raw)) == "registry_unavailable"
        assert harness.server.key_available is False
        assert SECRET_SENTINEL not in caplog.text
        assert "key" not in caplog.text.lower()
    finally:
        listener.close()
        await harness.server.close()


async def test_a_late_key_loads_after_a_second_and_not_before(
    short_socket_dir: Path,
) -> None:
    key_path = short_socket_dir / "registry.key"
    harness, listener = await _start(short_socket_dir, key=None, key_path=key_path)
    try:
        key_path.write_bytes(KEY + b"\n")
        key_path.chmod(0o440)
        # Within the second of construction: the file is not re-read.
        assert harness.reason(await harness.call(register_line(2000))) == (
            "registry_unavailable"
        )
        harness.clock.mono += 0.5
        assert harness.reason(await harness.call(register_line(2000))) == (
            "registry_unavailable"
        )
        harness.clock.mono += 1.1
        assert (await harness.call(register_line(2000)))["ok"] is True
        assert harness.server.key_available is True
    finally:
        listener.close()
        await harness.server.close()


async def test_a_loaded_key_is_kept(short_socket_dir: Path) -> None:
    key_path = short_socket_dir / "registry.key"
    key_path.write_bytes(generate_key())
    key_path.chmod(0o440)
    harness, listener = await _start(short_socket_dir, key=None, key_path=key_path)
    try:
        harness.clock.mono += 2
        loaded = harness.server._current_key()
        assert loaded is not None
        key_path.unlink()
        harness.clock.mono += 5
        assert harness.server._current_key() == loaded
    finally:
        listener.close()
        await harness.server.close()


# -- the socket -----------------------------------------------------------


async def test_the_socket_is_0660_and_a_live_one_is_not_replaced(
    short_socket_dir: Path,
) -> None:
    harness, listener = await _start(short_socket_dir)
    try:
        assert stat.S_IMODE(os.lstat(harness.path).st_mode) == 0o660
        with pytest.raises(SocketPathOccupiedError):
            bind_unix_socket(harness.path)
        assert (await harness.talk(register_line(2000)))["ok"] is True
    finally:
        listener.close()
        await harness.server.close()


def test_a_regular_file_at_the_path_refuses_start(short_socket_dir: Path) -> None:
    path = short_socket_dir / "r.sock"
    path.write_text("x")
    with pytest.raises(SocketPathOccupiedError):
        bind_unix_socket(path)


@pytest.mark.parametrize(
    "leaves",
    [
        {"registry_socket_path": "/run/forage/egress/proxy.sock"},
        {"registry_socket_path": "/run/forage/egress/registry.sock"},
    ],
)
def test_the_registry_must_not_share_the_proxy_directory(
    tmp_path: Path, leaves: dict[str, str]
) -> None:
    with pytest.raises(EgressConfigError) as info:
        _load(tmp_path, **leaves)
    assert str(info.value) == "registry_path_invalid"


# -- logs and counters ----------------------------------------------------


async def test_logs_are_closed_and_carry_no_secret(
    h: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    nonce = "f" * 32
    raw = register_line(
        2000, nonce=nonce, snapshot=_snapshot(("sentinelhost.example",))
    )
    reply = await h.talk(raw)
    sid = reply["id"]
    mac = json.loads(raw)["mac"]
    await h.talk(raw)  # replay
    await h.talk(register_line(2000, key=b"z" * 40))
    await h.talk(line("renew", 2000, id=sid, lease=60))
    await h.talk(line("revoke", 2000, id=sid))
    await h.talk(b"garbage\n")
    for needle in (reply["secret"], mac, nonce, "sentinelhost", KEY.decode()):
        assert needle not in caplog.text
    egress_lines = [r.getMessage() for r in caplog.records if r.name == "egress"]
    assert egress_lines
    assert all(msg.startswith(LOG_FORMATS) for msg in egress_lines)
    assert f"registry ok op=register session={sid}" in egress_lines
    assert "registry refuse reason=replay" in egress_lines


async def test_counters_increment_once_per_reply(h: Harness) -> None:
    assert set(h.server.counters) == set(REGISTRY_COUNTER_KEYS)
    sid = await _register(h)
    raw = register_line(2000)
    await h.call(raw)
    await h.call(raw)
    await h.call(b"garbage")
    await h.call(register_line(1, key=b"z" * 40))
    await h.call(line("renew", 2000, id="e" * 32, lease=60))
    counters = h.server.counters
    assert counters["ok"] == 2
    assert counters["replay"] == 1
    assert counters["malformed"] == 1
    assert counters["bad_mac"] == 1
    assert counters["unknown_session"] == 1
    assert sum(counters.values()) == 6
    assert sid


def test_the_module_exports_its_caps() -> None:
    assert registry_module.MAX_REGISTRY_CONNECTIONS == 16
    assert registry_module.MAX_DISCARDING == 16
