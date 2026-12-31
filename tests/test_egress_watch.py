"""The API's background egress status poller (``egress_watch``)."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi import FastAPI

import egress_watch
import model_fetcher
from egress.metrics import BYTE_DIRECTIONS, CONNECTION_KINDS
from egress.registry_protocol import REGISTRY_COUNTER_KEYS
from egress.status import StatusDocument
from egress.tokens import OUTCOME_KEYS, REFUSAL_TOKENS
from egress_watch import (
    EgressStatusConfigurationError,
    EgressWatch,
    validate_socket_setting,
)
from retrieval_app import _resolved_egress_watch, app, lifespan

Handler = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]


def good_document() -> dict[str, Any]:
    def zero(keys: tuple[str, ...]) -> dict[str, int]:
        return {k: 0 for k in keys}

    return {
        "schema_version": 1,
        "status": "healthy",
        "degraded_reasons": [],
        "config": {
            "hosts": "any",
            "ports": "listed",
            "private": True,
            "loopback": False,
            "link_local": False,
            "metadata": False,
        },
        "sessions": {
            "live": 0,
            "max_sessions": 8,
            "key_available": True,
            "reaper_age_s": 0.5,
            "clock_regressed": False,
        },
        "active": {"open": 0, "pending": 0},
        "connections": zero(CONNECTION_KINDS),
        "outcomes": zero(OUTCOME_KEYS),
        "refusals": zero(REFUSAL_TOKENS),
        "registry": zero(REGISTRY_COUNTER_KEYS),
        "bytes": zero(BYTE_DIRECTIONS),
        "uptime_seconds": 5,
    }


def reply(body: bytes, *, length: int | None = None, head: bytes = b"") -> bytes:
    n = len(body) if length is None else length
    return b"HTTP/1.1 200 OK\r\n" + head + b"Content-Length: %d\r\n\r\n" % n + body


class Server:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.raw: bytes | None = None
        self.handler: Handler | None = None
        self._server: asyncio.Server | None = None

    async def _serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        await reader.readuntil(b"\r\n\r\n")
        try:
            if self.handler is not None:
                await self.handler(reader, writer)
            elif self.raw is not None:
                writer.write(self.raw)
                await writer.drain()
        finally:
            writer.close()

    async def start(self) -> None:
        self._server = await asyncio.start_unix_server(self._serve, str(self.path))

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._server.wait_closed(), 0.5)


@pytest.fixture
async def server(short_socket_dir: Path) -> AsyncIterator[Server]:
    srv = Server(short_socket_dir / "a.sock")
    srv.raw = reply(json.dumps(good_document()).encode())
    await srv.start()
    try:
        yield srv
    finally:
        await srv.stop()


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def test_validate_none_and_blank_mean_not_configured() -> None:
    assert validate_socket_setting(None) is None
    assert validate_socket_setting("") is None
    assert validate_socket_setting("  \n") is None
    assert validate_socket_setting("/run/x.sock") == Path("/run/x.sock")


@pytest.mark.parametrize(
    "raw", ["relative/x.sock", "x.sock", "/a\x00b", "/a\nb", "/a\x7f"]
)
def test_validate_rejects_with_fixed_token(raw: str) -> None:
    with pytest.raises(EgressStatusConfigurationError) as exc:
        validate_socket_setting(raw)
    assert str(exc.value) == "egress_status_socket_invalid"


def test_unconfigured_snapshot_and_resolver_fallback() -> None:
    snap = EgressWatch.unconfigured().snapshot()
    assert (snap.configured, snap.fresh, snap.view) == (False, False, None)
    assert (snap.polls_ok, snap.polls_failed, snap.last_cause) == (0, 0, None)
    assert _resolved_egress_watch(None).snapshot().configured is False
    assert _resolved_egress_watch(app.state).snapshot().configured is False


async def test_lifespan_unset_has_no_poller(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(model_fetcher, "RETRY_INITIAL_BACKOFF_S", 3600.0)
    probe_app = FastAPI()
    with patch("model_fetcher.acquire_and_load", side_effect=RuntimeError("no")):
        async with lifespan(probe_app):
            assert getattr(probe_app.state, "egress_watch_task", None) is None
            assert (
                _resolved_egress_watch(probe_app.state).snapshot().configured is False
            )


async def test_lifespan_invalid_setting_raises_without_the_value(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("FORAGE_EGRESS_STATUS_SOCKET", "relative/secretish.sock")
    caplog.set_level(logging.DEBUG)
    with pytest.raises(EgressStatusConfigurationError) as exc:
        async with lifespan(FastAPI()):
            pytest.fail("served with an invalid egress socket setting")
    assert str(exc.value) == "egress_status_socket_invalid"
    assert "secretish" not in caplog.text


async def test_lifespan_configured_polls_and_cancels(
    monkeypatch: pytest.MonkeyPatch, server: Server
) -> None:
    monkeypatch.setenv("FORAGE_EGRESS_STATUS_SOCKET", str(server.path))
    monkeypatch.setattr(model_fetcher, "RETRY_INITIAL_BACKOFF_S", 3600.0)
    probe_app = FastAPI()
    with patch("model_fetcher.acquire_and_load", side_effect=RuntimeError("no")):
        async with lifespan(probe_app):
            task = probe_app.state.egress_watch_task
            assert isinstance(task, asyncio.Task)
            for _ in range(100):
                if probe_app.state.egress_watch.snapshot().polls_ok:
                    break
                await asyncio.sleep(0.02)
            assert probe_app.state.egress_watch.snapshot().fresh is True
    assert task.done() and task.cancelled()


async def test_first_poll_is_immediate(server: Server) -> None:
    watch = EgressWatch.configured(server.path, interval=3600.0)
    task = asyncio.create_task(watch.run())
    try:
        for _ in range(100):
            if watch.snapshot().polls_ok:
                break
            await asyncio.sleep(0.02)
        snap = watch.snapshot()
        assert snap.fresh and snap.view is not None and snap.last_cause == "ok"
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def test_no_socket_is_unreachable_then_recovers(short_socket_dir: Path) -> None:
    path = short_socket_dir / "late.sock"
    watch = EgressWatch.configured(path)
    assert await watch.poll_once() == "unreachable"
    snap = watch.snapshot()
    assert (snap.polls_failed, snap.fresh, snap.view) == (1, False, None)
    srv = Server(path)
    srv.raw = reply(json.dumps(good_document()).encode())
    await srv.start()
    try:
        assert await watch.poll_once() == "ok"
        assert watch.snapshot().fresh is True
    finally:
        await srv.stop()


async def test_server_that_never_answers_times_out(server: Server) -> None:
    async def hang(_r: asyncio.StreamReader, _w: asyncio.StreamWriter) -> None:
        await asyncio.sleep(30)

    server.handler = hang
    watch = EgressWatch.configured(server.path)
    with patch.object(egress_watch, "_EXCHANGE_TIMEOUT_SECONDS", 0.3):
        assert await watch.poll_once() == "timeout"
    assert watch.snapshot().polls_failed == 1


async def test_slow_drip_cannot_escape_the_bound(server: Server) -> None:
    async def drip(_r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        for byte in reply(json.dumps(good_document()).encode()):
            w.write(bytes([byte]))
            await w.drain()
            await asyncio.sleep(0.2)

    server.handler = drip
    watch = EgressWatch.configured(server.path)
    with patch.object(egress_watch, "_EXCHANGE_TIMEOUT_SECONDS", 0.5):
        assert await watch.poll_once() == "timeout"


@pytest.mark.parametrize(
    ("raw", "cause"),
    [
        (reply(b"{}", length=64 * 1024 + 1), "oversize"),
        (b"HTTP/1.1 200 OK\r\nX: " + b"a" * 5000 + b"\r\n\r\n", "oversize"),
        (b"HTTP/1.1 200 OK\r\n\r\n{}", "malformed"),
        (b"HTTP/1.1 404 Not Found\r\nContent-Length: 2\r\n\r\n{}", "malformed"),
        (b"garbage\r\n\r\n", "malformed"),
        (reply(b"{}", length=50), "malformed"),
        (reply(b"{not json"), "malformed"),
        (reply(b"[1, 2]"), "schema"),
        (reply(b"{}"), "schema"),
    ],
)
async def test_response_bounds_and_causes(
    server: Server, raw: bytes, cause: str
) -> None:
    server.raw = raw
    watch = EgressWatch.configured(server.path)
    assert await watch.poll_once() == cause
    assert watch.snapshot().polls_failed == 1


async def test_schema_failure_keeps_last_good_view(server: Server) -> None:
    watch = EgressWatch.configured(server.path)
    assert await watch.poll_once() == "ok"
    bad = good_document()
    bad["schema_version"] = 2
    server.raw = reply(json.dumps(bad).encode())
    assert await watch.poll_once() == "schema"
    missing = good_document()
    del missing["active"]
    server.raw = reply(json.dumps(missing).encode())
    assert await watch.poll_once() == "schema"
    snap = watch.snapshot()
    assert snap.fresh and snap.view is not None and snap.last_cause == "schema"
    assert (snap.polls_ok, snap.polls_failed) == (1, 2)


async def test_image_skew_is_not_an_error(server: Server) -> None:
    doc = copy.deepcopy(good_document())
    doc["refusals"]["brand_new_token"] = 3
    doc["extra_top_level"] = {"x": 1}
    server.raw = reply(json.dumps(doc).encode())
    watch = EgressWatch.configured(server.path)
    assert await watch.poll_once() == "ok"
    StatusDocument.model_validate(good_document())


async def test_view_goes_stale_after_the_window(server: Server) -> None:
    clock = Clock()
    watch = EgressWatch.configured(server.path, stale_after=30.0, clock=clock)
    await watch.poll_once()
    clock.now += 29.0
    assert watch.snapshot().fresh is True
    clock.now += 2.0
    snap = watch.snapshot()
    assert snap.fresh is False and snap.view is None


async def test_burst_of_failures_logs_once_and_recovery_logs_once(
    server: Server, short_socket_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="egress_watch")
    missing = short_socket_dir / "nope.sock"
    watch = EgressWatch.configured(missing)
    for _ in range(20):
        await watch.poll_once()
    lines = [r.getMessage() for r in caplog.records if r.name == "egress_watch"]
    assert lines == [
        "egress_watch fresh=false cause=unreachable type=FileNotFoundError"
    ]
    good = EgressWatch.configured(server.path)
    caplog.clear()
    await good.poll_once()
    await good.poll_once()
    lines = [r.getMessage() for r in caplog.records if r.name == "egress_watch"]
    assert lines == ["egress_watch fresh=true cause=ok type=-"]
    assert str(missing) not in caplog.text
