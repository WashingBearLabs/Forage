"""``serve`` mounts the session machinery: registry, authenticator, reaper."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import os
import select
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from egress.bounds import Bounds, SessionsConfig
from egress.config import CONFIG_OVERLAY_ENV_VAR, ProxyConfig, load_proxy_config
from egress.metrics import EgressMetrics
from egress.registry_protocol import REGISTRY_COUNTER_KEYS
from egress.server import EgressServer
from egress.sessions import SessionsStatus
from egress.wiring import SessionsWiring
from tests.egress_helpers import default_egress_config, stub_resolver
from tests.test_egress_registry import START_WALL, _snapshot, line
from tests.test_egress_server import messages, running, until
from tests.test_egress_session_auth import basic, with_auth
from tests.test_egress_tunnel import FakeUpstream, established, open_client

_ROOT = Path(__file__).resolve().parent.parent
KEY = b"s" * 40


@pytest.fixture(autouse=True)
def info_level(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)


def make_cfg(
    root: Path,
    *,
    key: bytes | None = KEY,
    per_session: int = 64,
    max_connections: int = 256,
) -> ProxyConfig:
    (root / "reg").mkdir(exist_ok=True)
    (root / "adm").mkdir(exist_ok=True)
    key_file = root / "registry.key"
    if key is not None:
        key_file.write_bytes(key)
        key_file.chmod(0o600)
    base = load_proxy_config()
    return dataclasses.replace(
        base,
        listener=dataclasses.replace(
            base.listener,
            socket_path=str(root / "proxy.sock"),
            background_socket_path=str(root / "background.sock"),
        ),
        bounds=Bounds(max_connections=max_connections),
        admin_socket_path=str(root / "adm" / "a.sock"),
        sessions=SessionsConfig(
            max_connections_per_session=per_session,
            registry_socket_path=str(root / "reg" / "r.sock"),
            registry_key_file=str(key_file),
        ),
    )


def build(cfg: ProxyConfig) -> tuple[EgressServer, SessionsWiring]:
    wiring = SessionsWiring(cfg, clock_wall=lambda: START_WALL)
    server = EgressServer(
        default_egress_config(),
        cfg.listener,
        cfg.bounds,
        authenticator=wiring.authenticator,
        open_upstream=FakeUpstream(),
        resolver=stub_resolver(),
        metrics=EgressMetrics(),
    )
    wiring.mount(server)
    return server, wiring


async def call(cfg: ProxyConfig, raw: bytes) -> dict[str, Any]:
    reader, writer = await asyncio.open_unix_connection(
        cfg.sessions.registry_socket_path
    )
    try:
        writer.write(raw)
        await writer.drain()
        reply = await asyncio.wait_for(reader.readline(), 5)
        return cast(dict[str, Any], json.loads(reply))
    finally:
        writer.close()


def register_line() -> bytes:
    return line("register", int(START_WALL), lease=60, snapshot=_snapshot(), key=KEY)


async def test_register_connect_revoke_and_407(short_socket_dir: Path) -> None:
    cfg = make_cfg(short_socket_dir)
    server, wiring = build(cfg)
    async with running(server):
        reply = await call(cfg, register_line())
        sid, secret = reply["id"], reply["secret"]
        assert wiring.sessions_status().live == 1
        reader, writer = await open_client(server)
        writer.write(with_auth(basic(sid, secret)))
        assert (await established(reader)).startswith(b"HTTP/1.1 200")
        await until(lambda: wiring.authenticator.connections.count(sid) == 1)
        bare, bare_writer = await open_client(server)
        bare_writer.write(
            b"CONNECT a.example:443 HTTP/1.1\r\nHost: a.example:443\r\n\r\n"
        )
        assert (await established(bare)).startswith(b"HTTP/1.1 407")
        bare_writer.close()
        revoked = await call(cfg, line("revoke", int(START_WALL), id=sid, key=KEY))
        assert revoked["ok"] is True
        assert wiring.authenticator.connections.count(sid) == 0
        assert await asyncio.wait_for(reader.read(), 5) == b""
        writer.close()


async def test_no_key_file_degrades_but_serves(short_socket_dir: Path) -> None:
    cfg = make_cfg(short_socket_dir, key=None)
    server, wiring = build(cfg)
    async with running(server):
        assert wiring.sessions_status().key_available is False
        reply = await call(cfg, register_line())
        assert reply.get("reason") == "registry_unavailable"
        reader, writer = await open_client(server)
        writer.write(with_auth(basic("0" * 32, "x" * 43)))
        assert not (await established(reader)).startswith(b"HTTP/1.1 200")
        writer.close()


async def test_status_tracks_the_table_the_key_and_the_reaper(
    short_socket_dir: Path,
) -> None:
    cfg = make_cfg(short_socket_dir)
    server, wiring = build(cfg)
    async with running(server):
        status = wiring.sessions_status()
        assert status == SessionsStatus(0, 64, True, status.reaper_age_s, False)
        await call(cfg, register_line())
        assert wiring.sessions_status().live == 1
        await asyncio.sleep(1.3)
        assert wiring.sessions_status().reaper_age_s < 2.0
        assert set(wiring.registry_counters()) == set(REGISTRY_COUNTER_KEYS)
    # The reaper is cancelled by shutdown: its age now grows.
    first = wiring.sessions_status().reaper_age_s
    await asyncio.sleep(0.2)
    assert wiring.sessions_status().reaper_age_s > first


@pytest.mark.parametrize(
    ("per_session", "max_connections", "expected"),
    [(64, 8, "clamped"), (64, 256, "ok")],
)
async def test_started_line_reports_the_session_cap(
    short_socket_dir: Path,
    caplog: pytest.LogCaptureFixture,
    per_session: int,
    max_connections: int,
    expected: str,
) -> None:
    cfg = make_cfg(
        short_socket_dir, per_session=per_session, max_connections=max_connections
    )
    server, _ = build(cfg)
    async with running(server):
        started = [m for m in messages(caplog) if m.startswith("egress_started")]
        assert len(started) == 1
        assert started[0].endswith(f"session_cap={expected}")


async def test_registry_is_an_add_listener_socket_unlinked_at_shutdown(
    short_socket_dir: Path,
) -> None:
    cfg = make_cfg(short_socket_dir)
    server, _ = build(cfg)
    path = Path(cfg.sessions.registry_socket_path)
    async with running(server):
        assert path.exists()
        assert server.tracked_handles() == []
        _, writer = await asyncio.open_unix_connection(path)
        await until(lambda: len(server.tracked_handles()) == 1)
        writer.close()
    assert not path.exists()


async def test_shutdown_with_open_tunnel_and_idle_registry_connection(
    short_socket_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """What SIGTERM runs, with a live tunnel and an idle registry client.

    ``run_until_signal``'s handler only sets an event and then awaits
    ``shutdown()``; the subprocess test below proves the signal is delivered
    and the process exits 0. This one holds a real established tunnel and an
    idle registry connection open across that same ``shutdown()`` and checks
    what the subprocess cannot see: the reaper is cancelled, both connection
    tasks end, the tunnel's client sees EOF, and nothing is logged as an
    internal error.
    """
    cfg = make_cfg(short_socket_dir)
    server, wiring = build(cfg)
    await server.start()
    try:
        reply = await call(cfg, register_line())
        sid, secret = reply["id"], reply["secret"]
        reader, writer = await open_client(server)
        writer.write(with_auth(basic(sid, secret)))
        assert (await established(reader)).startswith(b"HTTP/1.1 200")
        await until(lambda: wiring.authenticator.connections.count(sid) == 1)
        _, idle = await asyncio.open_unix_connection(cfg.sessions.registry_socket_path)
        await until(lambda: len(server.tracked_handles()) == 2)
        handles = server.tracked_handles()
        tasks = [h.task for h in handles]
        assert all(t is not None and not t.done() for t in tasks)
        reapers = list(server._background_tasks)
        assert reapers and not any(t.done() for t in reapers)
    except BaseException:
        await server.shutdown()
        raise

    started = time.monotonic()
    await server.shutdown()
    assert time.monotonic() - started < 5

    assert all(t.cancelled() for t in reapers)
    assert all(t is not None and t.done() for t in tasks)
    (tunnel,) = [h for h in handles if h.kind == "connect"]
    (registry_handler,) = [h for h in handles if h.kind is None]
    assert tunnel.aborted
    assert registry_handler.task is not None and registry_handler.task.cancelled()
    assert await asyncio.wait_for(reader.read(), 5) == b""
    assert wiring.authenticator.connections.count(sid) == 0
    logged = messages(caplog)
    assert not any("internal_error" in m for m in logged)
    assert "egress_stopped" in logged
    assert not os.path.exists(cfg.sessions.registry_socket_path)
    writer.close()
    idle.close()


def _wait_readable(stream: Any, timeout: float) -> str:
    ready, _, _ = select.select([stream], [], [], timeout)
    assert ready, "no output in time"
    return stream.readline()


def test_sigterm_with_open_tunnel_and_idle_registry_connection(
    short_socket_dir: Path, tmp_path: Path
) -> None:
    cfg = make_cfg(short_socket_dir)
    overlay = tmp_path / "overlay.yaml"
    overlay.write_text(
        yaml.safe_dump(
            {
                "egress": {
                    "socket_path": cfg.listener.socket_path,
                    "background_socket_path": cfg.listener.background_socket_path,
                    "registry_socket_path": cfg.sessions.registry_socket_path,
                    "registry_key_file": cfg.sessions.registry_key_file,
                    "admin_socket_path": cfg.admin_socket_path,
                }
            }
        )
    )
    proc = subprocess.Popen(
        [sys.executable, "-m", "egress", "serve"],
        cwd=_ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={"PATH": "/usr/bin:/bin", CONFIG_OVERLAY_ENV_VAR: str(overlay)},
    )
    idle = socket.socket(socket.AF_UNIX)
    try:
        assert proc.stderr is not None
        assert _wait_readable(proc.stderr, 30).startswith("egress_started")
        idle.connect(cfg.sessions.registry_socket_path)
        time.sleep(0.3)
        started = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=5) == 0
        assert time.monotonic() - started < 5
        err = proc.stderr.read()
        assert "internal_error" not in err
        assert "egress_stopped forced" not in err
        assert not os.path.exists(cfg.sessions.registry_socket_path)
    finally:
        idle.close()
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()
