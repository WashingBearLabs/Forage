"""The server shell: auth seam, background listener, catch-all, extensions, shutdown."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import os
import re
import select
import signal
import socket
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from ipaddress import ip_address
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

import egress.auth as auth_module
import egress.server as server_module
from egress.auth import (
    ConnectionHandle,
    NoSessionAuthenticator,
    Refusal,
    SessionContext,
)
from egress.bounds import ListenerConfig
from egress.config import CONFIG_OVERLAY_ENV_VAR, load_proxy_config
from egress.metrics import EgressMetrics
from egress.server import EgressServer, default_open_upstream, scoped_sockaddr
from egress.tokens import TOKEN_DELIVERY, RefusalToken
from egress.types import INVALID, Pinned
from tests.egress_helpers import (
    AllowAllAuthenticator,
    default_egress_config,
    make_server,
    refuse_all_open_upstream,
    stub_resolver,
)

_ROOT = Path(__file__).resolve().parent.parent
SENTINEL = "SENTINEL-77c1-do-not-echo"
CONNECT = b"CONNECT a.example:443 HTTP/1.1\r\nHost: a.example:443\r\n\r\n"
PLAIN = b"GET http://a.example/x HTTP/1.1\r\nHost: a.example\r\n\r\n"


class running:  # noqa: N801
    """``async with running(server):`` starts it and always shuts it down."""

    def __init__(self, server: EgressServer) -> None:
        self._server = server

    async def __aenter__(self) -> EgressServer:
        await self._server.start()
        return self._server

    async def __aexit__(self, *exc: object) -> None:
        await self._server.shutdown()


async def exchange(path: str, data: bytes) -> bytes:
    """Send ``data`` and read the response head; the body is always empty."""
    reader, writer = await asyncio.open_unix_connection(path)
    try:
        writer.write(data)
        await writer.drain()
        return await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
    finally:
        writer.close()


async def until(predicate: Callable[[], bool], timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition not reached"
        await asyncio.sleep(0.01)


def egress_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == "egress"]


def messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in egress_records(caplog)]


def errors(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.fixture(autouse=True)
def info_level(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)


# -- the auth seam ---------------------------------------------------------


@pytest.mark.parametrize("request_bytes", [CONNECT, PLAIN])
async def test_default_authenticator_refuses_every_request(
    short_socket_dir: Path,
    request_bytes: bytes,
    caplog: pytest.LogCaptureFixture,
) -> None:
    server = make_server(short_socket_dir, authenticator=NoSessionAuthenticator())
    async with running(server):
        head = await exchange(server.listener_config.socket_path, request_bytes)
    assert head.startswith(b"HTTP/1.1 403 Forbidden\r\n")
    assert b"X-Egress-Refused: no_session\r\n" in head
    assert b"Proxy-Authenticate" not in head
    assert server.metrics.refusals["no_session"] == 1
    assert "refuse reason=no_session" in messages(caplog)


class _ChallengeAuthenticator:
    def authenticate(
        self, headers: Sequence[tuple[str, str]]
    ) -> SessionContext | Refusal:
        del headers
        return Refusal("no_session", 407, challenge=True)


async def test_challenge_is_a_407_with_one_challenge_line(
    short_socket_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    server = make_server(short_socket_dir, authenticator=_ChallengeAuthenticator())
    async with running(server):
        head = await exchange(server.listener_config.socket_path, CONNECT)
    assert head.startswith(b"HTTP/1.1 407 Proxy Authentication Required\r\n")
    assert b"Proxy-Authenticate: " in head
    lines = [m for m in messages(caplog) if m.startswith(("challenge", "refuse"))]
    assert lines == ["challenge reason=no_session"]


def test_refusal_validates_its_status() -> None:
    assert Refusal("no_session", 403).challenge is False
    with pytest.raises(ValueError):
        Refusal("no_session", 500)
    with pytest.raises(ValueError):
        Refusal("busy", 403)


# -- the background listener -----------------------------------------------


async def test_background_refuses_even_with_invalid_allowlists_and_a_body(
    short_socket_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    broken = dataclasses.replace(default_egress_config(), hosts=INVALID, ports=INVALID)
    server = make_server(short_socket_dir, egress=broken)
    body = f"POST http://{SENTINEL}.example/ HTTP/1.1\r\n".encode() + b"x" * 40_000
    async with running(server):
        head = await exchange(server.listener_config.background_socket_path, body)
    assert head.startswith(b"HTTP/1.1 403 Forbidden\r\n")
    assert b"X-Egress-Refused: background\r\n" in head
    assert server.metrics.refusals["background"] == 1
    assert server.metrics.connections["background"] == 1
    assert "refuse reason=background" in messages(caplog)
    assert SENTINEL not in caplog.text


# -- the catch-all ---------------------------------------------------------


class _RaisingAuthenticator:
    def __init__(self) -> None:
        self.allow = AllowAllAuthenticator()
        self.raising = True

    def authenticate(
        self, headers: Sequence[tuple[str, str]]
    ) -> SessionContext | Refusal:
        if self.raising:
            self.raising = False
            raise ValueError(SENTINEL)
        return self.allow.authenticate(headers)


async def test_a_handler_exception_is_a_500_and_the_server_keeps_serving(
    short_socket_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    server = make_server(short_socket_dir, authenticator=_RaisingAuthenticator())
    async with running(server):
        first = await exchange(server.listener_config.socket_path, CONNECT)
        second = await exchange(server.listener_config.socket_path, CONNECT)
    assert first.startswith(b"HTTP/1.1 500 Internal Server Error\r\n")
    assert b"X-Egress-Refused: internal_error\r\n" in first
    assert second.startswith(b"HTTP/1.1 502 ")  # served: allowed, nothing dialled yet
    assert messages(caplog).count("internal_error type=ValueError") == 1
    assert server.metrics.refusals["internal_error"] == 1
    assert SENTINEL not in caplog.text


async def test_an_exception_after_the_status_line_is_a_close_line(
    short_socket_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    server = make_server(short_socket_dir)

    async def started(
        self: Any, reader: Any, writer: Any, handle: Any, conn: Any, *a: Any
    ) -> None:
        conn.response_sent = True
        writer.write(b"HTTP/1.1 200 OK\r\n\r\n")
        raise ValueError(SENTINEL)

    monkeypatch.setattr(EgressServer, "_serve_allowed", started)
    async with running(server):
        reader, writer = await asyncio.open_unix_connection(
            server.listener_config.socket_path
        )
        writer.write(CONNECT)
        data = await asyncio.wait_for(reader.read(-1), 5)
        writer.close()
    assert data == b"HTTP/1.1 200 OK\r\n\r\n"
    assert "internal_error type=ValueError" in messages(caplog)
    assert any(m.startswith("close reason=internal_error") for m in messages(caplog))
    assert server.metrics.refusals["internal_error"] == 1
    assert SENTINEL not in caplog.text


async def test_a_spawned_task_error_aborts_only_its_connection(
    short_socket_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    server = make_server(short_socket_dir)
    done = asyncio.Event()

    async def handler(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        handle: ConnectionHandle,
    ) -> None:
        async def boom() -> None:
            raise RuntimeError(SENTINEL)

        server.spawn(handle, boom())
        try:
            await asyncio.Event().wait()
        finally:
            done.set()

    path = short_socket_dir / "ext.sock"
    server.add_listener(path, handler)
    async with running(server):
        _, writer = await asyncio.open_unix_connection(str(path))
        await asyncio.wait_for(done.wait(), 3)
        writer.close()
        await until(lambda: not server.tracked_handles())
    assert "internal_error type=RuntimeError" in messages(caplog)
    assert "close reason=internal_error session=- kind=-" in messages(caplog)
    assert server.metrics.refusals["internal_error"] == 1
    assert SENTINEL not in caplog.text


# -- abort -----------------------------------------------------------------


async def _park_in_head(server: EgressServer) -> tuple[ConnectionHandle, Any]:
    _, writer = await asyncio.open_unix_connection(server.listener_config.socket_path)
    writer.write(b"CONNECT a.exa")
    await until(lambda: bool(server.tracked_handles()))
    return server.tracked_handles()[0], writer


async def _park_in_decide(
    server: EgressServer, monkeypatch: pytest.MonkeyPatch
) -> tuple[ConnectionHandle, Any]:
    entered = asyncio.Event()

    async def stuck(*args: object, **kwargs: object) -> None:
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(server_module, "decide", stuck)
    _, writer = await asyncio.open_unix_connection(server.listener_config.socket_path)
    writer.write(CONNECT)
    await asyncio.wait_for(entered.wait(), 3)
    return server.tracked_handles()[0], writer


async def _park_in_tunnel(
    server: EgressServer, monkeypatch: pytest.MonkeyPatch
) -> tuple[ConnectionHandle, Any]:
    entered = asyncio.Event()

    async def tunnel(self: Any, reader: Any, writer: Any, handle: Any, *a: Any) -> None:
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(EgressServer, "_serve_allowed", tunnel)
    _, writer = await asyncio.open_unix_connection(server.listener_config.socket_path)
    writer.write(CONNECT)
    await asyncio.wait_for(entered.wait(), 3)
    return server.tracked_handles()[0], writer


@pytest.mark.parametrize("where", ["head", "decide", "tunnel"])
async def test_abort_ends_the_handler_quietly_and_releases_once(
    short_socket_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    where: str,
) -> None:
    allow = AllowAllAuthenticator()
    server = make_server(short_socket_dir, authenticator=allow)
    async with running(server):
        if where == "head":
            handle, _ = await _park_in_head(server)
        elif where == "decide":
            handle, _ = await _park_in_decide(server, monkeypatch)
        else:
            handle, _ = await _park_in_tunnel(server, monkeypatch)
        task = handle.task
        assert task is not None
        handle.abort()
        await asyncio.wait_for(asyncio.wait([task]), 3)
        assert task.exception() is None
    assert not errors(caplog)
    assert not [m for m in messages(caplog) if m.startswith("close")]
    expected = [] if where == "head" else [handle]
    assert allow.context.released == expected


async def test_abort_with_a_reason_logs_and_counts_once(
    short_socket_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # ``session_closed`` is the sessions spec's token; stand it in here.
    monkeypatch.setattr(
        auth_module,
        "TOKEN_DELIVERY",
        {**TOKEN_DELIVERY, "session_closed": frozenset({"post_response"})},
    )
    server = make_server(short_socket_dir)
    server.metrics.refusals["session_closed"] = 0
    async with running(server):
        handle, _ = await _park_in_tunnel(server, monkeypatch)
        task = handle.task
        assert task is not None
        handle.abort(cast("RefusalToken", "session_closed"))
        handle.abort("idle_timeout")
        await asyncio.wait_for(asyncio.wait([task]), 3)
    close_lines = [m for m in messages(caplog) if m.startswith("close")]
    assert close_lines == ["close reason=session_closed session=s-test kind=connect"]
    assert handle.abort_reason == "session_closed"
    assert server.metrics.refusals["session_closed"] == 1
    assert server.metrics.refusals["idle_timeout"] == 0


async def test_abort_without_a_reason_logs_nothing_and_busy_is_rejected(
    short_socket_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    server = make_server(short_socket_dir)
    async with running(server):
        handle, _ = await _park_in_tunnel(server, monkeypatch)
        with pytest.raises(ValueError):
            handle.abort("busy")
        assert not handle.aborted
        handle.abort()
        assert handle.abort_reason is None
        task = handle.task
        assert isinstance(task, asyncio.Task)
        with pytest.raises(AttributeError):
            object.__setattr__(handle, "task", None)
        with pytest.raises(RuntimeError):
            handle.bind_task(task)
        await asyncio.wait_for(asyncio.wait([task]), 3)
    assert not [m for m in messages(caplog) if m.startswith("close")]
    assert sum(server.metrics.refusals.values()) == 0


# -- extension points ------------------------------------------------------


async def test_extension_points(
    short_socket_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    server = make_server(short_socket_dir)
    seen: list[ConnectionHandle] = []
    order: list[str] = []
    saw_aborted: list[bool] = []
    cancelled: list[bool] = []
    ext = short_socket_dir / "ext.sock"

    async def handler(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        handle: ConnectionHandle,
    ) -> None:
        seen.append(handle)
        writer.write(b"hi")
        await writer.drain()
        await reader.read(-1)

    async def background() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    def first() -> None:
        order.append("first")
        saw_aborted.append(seen[0].aborted)

    async def second() -> None:
        order.append("second")

    def failing() -> None:
        raise RuntimeError(SENTINEL)

    def third() -> None:
        order.append("third")

    server.add_listener(ext, handler)
    server.on_shutdown(first)
    server.on_shutdown(failing)
    server.on_shutdown(second)
    server.on_shutdown(third)
    server.add_background_task(background)
    server.add_started_fields(lambda: {"session_cap": "8"})
    server.add_started_fields(lambda: {"admin": "on"})
    await server.start()
    reader, writer = await asyncio.open_unix_connection(str(ext))
    assert await reader.readexactly(2) == b"hi"
    assert stat.S_IMODE(os.stat(ext).st_mode) == 0o660
    assert seen[0] in server.tracked_handles()
    assert server.metrics.active == {"open": 0, "pending": 0}
    started = [m for m in messages(caplog) if m.startswith("egress_started")]
    assert len(started) == 1
    assert started[0].endswith(" session_cap=8 admin=on")
    for call in (
        lambda: server.add_listener(ext, handler),
        lambda: server.on_shutdown(first),
        lambda: server.add_background_task(background),
        lambda: server.add_started_fields(dict),
    ):
        with pytest.raises(RuntimeError):
            call()
    await server.shutdown()
    writer.close()
    assert order == ["first", "second", "third"]
    assert saw_aborted == [False]
    assert seen[0].aborted
    assert cancelled == [True]
    assert not ext.exists()
    assert not Path(server.listener_config.socket_path).exists()
    assert "internal_error type=RuntimeError" in messages(caplog)
    assert SENTINEL not in caplog.text
    assert "egress_stopped" in messages(caplog)


async def test_a_started_field_outside_the_closed_shape_is_rejected(
    short_socket_dir: Path,
) -> None:
    server = make_server(short_socket_dir)
    server.add_started_fields(lambda: {"k": "Has Space"})
    with pytest.raises(ValueError):
        await server.start()
    assert not Path(server.listener_config.socket_path).exists()


# -- the startup line ------------------------------------------------------


@pytest.mark.parametrize(
    ("overlay_text", "expected"), [(None, "unset"), ("# nothing here\n", "0")]
)
async def test_started_line_overlay_field(
    short_socket_dir: Path,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    overlay_text: str | None,
    expected: str,
) -> None:
    environ: dict[str, str] = {}
    if overlay_text is not None:
        overlay = tmp_path / "overlay.yaml"
        overlay.write_text(overlay_text)
        environ[CONFIG_OVERLAY_ENV_VAR] = str(overlay)
    cfg = load_proxy_config(environ=environ)
    server = EgressServer(
        cfg.egress,
        ListenerConfig(
            str(short_socket_dir / "p.sock"), str(short_socket_dir / "b.sock")
        ),
        cfg.bounds,
        authenticator=AllowAllAuthenticator(),
        open_upstream=refuse_all_open_upstream,
        resolver=stub_resolver(),
        metrics=EgressMetrics(),
        overlay_keys=cfg.overlay_keys,
    )
    async with running(server):
        pass
    started = [m for m in messages(caplog) if m.startswith("egress_started")]
    assert len(started) == 1
    assert re.fullmatch(
        r"egress_started — hosts=(any|listed|invalid) ports=\d+ private=(on|off) "
        r"loopback=(on|off) link_local=(on|off) metadata=(on|off) overlay=" + expected,
        started[0],
    )


async def test_make_server_needs_only_a_directory(short_socket_dir: Path) -> None:
    server = make_server(short_socket_dir)
    async with running(server):
        head = await exchange(server.listener_config.socket_path, CONNECT)
        assert head.startswith(b"HTTP/1.1 502 ")


async def test_a_silent_close_is_client_gone_and_logs_nothing(
    short_socket_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    server = make_server(short_socket_dir)
    async with running(server):
        caplog.clear()
        _, writer = await asyncio.open_unix_connection(
            server.listener_config.socket_path
        )
        writer.close()
        await until(lambda: server.metrics.outcomes["client_gone"] == 1)
        await until(lambda: not server.tracked_handles())
        assert messages(caplog) == []
    assert server.metrics.refusals["internal_error"] == 0


# -- shutdown --------------------------------------------------------------


def test_the_backstop_unlinks_logs_and_exits_nonzero(
    short_socket_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    server = make_server(short_socket_dir)
    marker = short_socket_dir / "proxy.sock"
    marker.write_text("")
    server._bound_paths.append(marker)
    exits: list[int] = []
    monkeypatch.setattr(server_module.os, "_exit", exits.append)
    monkeypatch.setattr(server_module.logging, "shutdown", lambda: None)
    server._force_exit()
    assert exits == [1]
    assert not marker.exists()
    assert "egress_stopped forced" in messages(caplog)


def _spawn_stub(socket_dir: Path) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-m", "tests.egress_serve_stub", str(socket_dir)],
        cwd=_ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={"PATH": "/usr/bin:/bin"},
    )


def _wait_readable(stream: Any, timeout: float) -> str:
    ready, _, _ = select.select([stream], [], [], timeout)
    assert ready, "no output in time"
    return stream.readline()


def test_sigterm_with_a_parked_head_and_a_stuck_resolver_exits_within_five_seconds(
    short_socket_dir: Path,
) -> None:
    proc = _spawn_stub(short_socket_dir)
    clients: list[socket.socket] = []
    try:
        assert proc.stdout is not None
        assert _wait_readable(proc.stdout, 30).strip() == "ready"
        proxy = str(short_socket_dir / "proxy.sock")
        for payload in (b"CONNECT a.exa", CONNECT.replace(b"a.example", b"b.example")):
            client = socket.socket(socket.AF_UNIX)
            client.connect(proxy)
            client.sendall(payload)
            clients.append(client)
        time.sleep(0.5)
        started = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=5) == 0
        assert time.monotonic() - started < 5
        assert not (short_socket_dir / "proxy.sock").exists()
        assert not (short_socket_dir / "background.sock").exists()
        assert proc.stderr is not None
        stderr = proc.stderr.read().splitlines()
        assert "egress_stopped" in stderr
        assert "egress_stopped forced" not in stderr
    finally:
        for client in clients:
            client.close()
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()


def test_python_dash_m_serve_listens_on_both_sockets_and_stops_on_sigterm(
    short_socket_dir: Path, tmp_path: Path
) -> None:
    overlay = tmp_path / "overlay.yaml"
    proxy = short_socket_dir / "proxy.sock"
    background = short_socket_dir / "background.sock"
    (short_socket_dir / "reg").mkdir()
    (short_socket_dir / "adm").mkdir()
    overlay.write_text(
        yaml.safe_dump(
            {
                "egress": {
                    "socket_path": str(proxy),
                    "background_socket_path": str(background),
                    "registry_socket_path": str(short_socket_dir / "reg" / "r.sock"),
                    "registry_key_file": str(short_socket_dir / "absent.key"),
                    "admin_socket_path": str(short_socket_dir / "adm" / "a.sock"),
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
    try:
        assert proc.stderr is not None
        line = _wait_readable(proc.stderr, 30).rstrip("\n")
        assert re.fullmatch(
            r"egress_started — hosts=\w+ ports=\d+ private=(on|off) loopback=(on|off)"
            r" link_local=(on|off) metadata=(on|off) overlay=\d+ session_cap=ok"
            r" admin=on",
            line,
        )
        for path in (proxy, background):
            assert stat.S_IMODE(os.stat(path).st_mode) == 0o660
        client = socket.socket(socket.AF_UNIX)
        client.connect(str(proxy))
        client.sendall(CONNECT)
        assert b"407" in client.recv(4096)
        client.close()
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=5) == 0
        assert proc.stderr.read() == "challenge reason=no_session\negress_stopped\n"
        assert not proxy.exists()
        assert not background.exists()
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()


# -- the default dialer ----------------------------------------------------


async def test_default_open_upstream_dials_the_numeric_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Any, ...]] = []

    async def fake(*args: Any, **kwargs: Any) -> tuple[str, str]:
        calls.append((args, kwargs))
        return cast("Any", ("r", "w"))

    monkeypatch.setattr(asyncio, "open_connection", fake)
    pin = Pinned(ip_address("10.1.2.3"), 8080, 0)
    await default_open_upstream(pin, timeout=1)
    assert calls == [(("10.1.2.3", 8080), {})]


async def test_default_open_upstream_keeps_a_link_local_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}
    sentinel = socket.socket(socket.AF_UNIX)

    async def fake_connect(sockaddr: tuple[Any, ...]) -> socket.socket:
        seen["sockaddr"] = sockaddr
        return sentinel

    async def fake_open(**kwargs: Any) -> tuple[str, str]:
        seen["sock"] = kwargs["sock"]
        return cast("Any", ("r", "w"))

    lookups: list[tuple[Any, ...]] = []

    def fake_getaddrinfo(*args: Any, **kwargs: Any) -> list[Any]:
        lookups.append((args, kwargs["flags"]))
        return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("fe80::1", 443, 0, 1))]

    monkeypatch.setattr(server_module.socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(server_module, "_connect_scoped", fake_connect)
    monkeypatch.setattr(asyncio, "open_connection", fake_open)
    try:
        pin = Pinned(ip_address("fe80::1"), 443, 1)
        await default_open_upstream(pin, timeout=1)
    finally:
        sentinel.close()
    assert seen["sockaddr"][:2] == ("fe80::1", 443)
    assert seen["sockaddr"][3] == 1
    assert seen["sock"] is sentinel
    assert lookups == [(("fe80::1%1", 443), socket.AI_NUMERICHOST)]
    assert scoped_sockaddr(pin)[3] == 1


async def test_default_open_upstream_times_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def hang(*args: Any, **kwargs: Any) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(asyncio, "open_connection", hang)
    with pytest.raises(TimeoutError):
        await default_open_upstream(Pinned(ip_address("10.0.0.1"), 80, 0), timeout=0.05)
