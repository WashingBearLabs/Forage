"""The admin socket: ``GET /status``, its two models, its config and its limits."""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import json
import logging
import os
import select
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, cast

import pytest
import yaml
from pydantic import ValidationError

from egress.admin import ADMIN_REFUSE_REASONS, AdminEndpoint
from egress.bounds import DEFAULT_ADMIN_SOCKET_PATH
from egress.config import (
    CONFIG_OVERLAY_ENV_VAR,
    EGRESS_CONFIG_TOKENS,
    ProxyConfig,
    load_proxy_config,
)
from egress.logs import LOG_FORMATS
from egress.metrics import CONNECTION_KINDS
from egress.registry_protocol import REGISTRY_COUNTER_KEYS
from egress.server import EgressServer
from egress.sessions import SessionsStatus
from egress.status import PROXY_DEGRADED_REASONS, StatusDocument, StatusView
from egress.tokens import BOOT_TOKENS, OUTCOME_KEYS, REFUSAL_TOKENS
from egress.types import INVALID, EgressConfig
from tests.egress_helpers import (
    AllowAllAuthenticator,
    default_egress_config,
    make_server,
)
from tests.test_egress_server import exchange, messages, running, until
from tests.test_egress_tunnel import FakeUpstream, established, open_client

_ROOT = Path(__file__).resolve().parent.parent
SENTINEL = "SENTINEL-9f3a-do-not-echo"
GET = b"GET /status HTTP/1.1\r\nHost: egress\r\n\r\n"
CONNECT = b"CONNECT a.example:443 HTTP/1.1\r\nHost: a.example:443\r\n\r\n"

HEALTHY = SessionsStatus(
    live=0, max_sessions=64, key_available=True, reaper_age_s=0.4, clock_regressed=False
)


@pytest.fixture(autouse=True)
def info_level(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)


def endpoint(
    server: EgressServer,
    root: Path,
    *,
    config: EgressConfig | None = None,
    sessions: SessionsStatus = HEALTHY,
    **kwargs: Any,
) -> str:
    """Mount an admin endpoint on ``server``; return its socket path."""
    path = str(root / "admin.sock")
    AdminEndpoint(
        config=config or default_egress_config(),
        metrics=server.metrics,
        sessions_status=lambda: sessions,
        registry_counters=lambda: dict.fromkeys(REGISTRY_COUNTER_KEYS, 0),
        **kwargs,
    ).mount(server, path)
    return path


def build(
    root: Path,
    *,
    config: EgressConfig | None = None,
    sessions: SessionsStatus = HEALTHY,
    upstream: FakeUpstream | None = None,
    **kwargs: Any,
) -> tuple[EgressServer, str]:
    server = make_server(
        root,
        egress=config,
        open_upstream=upstream,
        authenticator=AllowAllAuthenticator(),
    )
    return server, endpoint(server, root, config=config, sessions=sessions, **kwargs)


async def fetch(path: str, raw: bytes = GET) -> tuple[bytes, bytes]:
    """Send ``raw``, read to EOF, and split the head from the body."""
    reader, writer = await asyncio.open_unix_connection(path)
    try:
        writer.write(raw)
        await writer.drain()
        data = await asyncio.wait_for(reader.read(), 5)
    finally:
        writer.close()
    head, _, body = data.partition(b"\r\n\r\n")
    return head, body


async def status(path: str) -> dict[str, Any]:
    head, body = await fetch(path)
    assert head.startswith(b"HTTP/1.1 200 ")
    return cast(dict[str, Any], json.loads(body))


# -- the document ----------------------------------------------------------


async def test_status_parses_as_both_models_with_zeroed_counters(
    short_socket_dir: Path,
) -> None:
    server, path = build(short_socket_dir)
    async with running(server):
        head, body = await fetch(path)
    lines = head.decode().split("\r\n")
    assert lines[0] == "HTTP/1.1 200 OK"
    assert "Content-Type: application/json" in lines
    assert f"Content-Length: {len(body)}" in lines
    assert "Connection: close" in lines
    doc = StatusDocument.model_validate_json(body)
    StatusView.model_validate_json(body)
    assert doc.status == "healthy"
    assert doc.degraded_reasons == []
    assert doc.config.hosts == "any" and doc.config.ports == "listed"
    assert all(v == 0 for v in doc.refusals.values())
    assert all(v == 0 for v in doc.connections.values())
    assert doc.sessions.max_sessions == 64


def test_counter_key_sets_equal_the_vocabulary() -> None:
    server_doc = _sample()
    doc = StatusDocument.model_validate(server_doc)
    assert set(doc.connections) == set(CONNECTION_KINDS)
    assert set(doc.outcomes) == set(OUTCOME_KEYS)
    assert set(doc.refusals) == set(REFUSAL_TOKENS)
    assert set(doc.registry) == set(REGISTRY_COUNTER_KEYS)


def _sample() -> dict[str, Any]:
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
            "max_sessions": 64,
            "key_available": True,
            "reaper_age_s": 0.4,
            "clock_regressed": False,
        },
        "active": {"open": 0, "pending": 0},
        "connections": dict.fromkeys(CONNECTION_KINDS, 0),
        "outcomes": dict.fromkeys(OUTCOME_KEYS, 0),
        "refusals": dict.fromkeys(REFUSAL_TOKENS, 0),
        "registry": dict.fromkeys(REGISTRY_COUNTER_KEYS, 0),
        "bytes": {"upstream": 0, "downstream": 0},
        "uptime_seconds": 0,
    }


def test_the_view_tolerates_extras_and_nothing_else() -> None:
    doc = _sample()
    doc["refusals"]["a_new_token"] = 3
    doc["a_new_top_level_key"] = {"x": 1}
    doc["sessions"]["a_new_field"] = "x"
    doc["config"]["a_new_field"] = 1
    view = StatusView.model_validate(doc)
    assert view.refusals["a_new_token"] == 3
    missing = _sample()
    del missing["registry"]
    with pytest.raises(ValidationError):
        StatusView.model_validate(missing)
    bad = _sample()
    bad["connections"]["connect"] = "1"
    with pytest.raises(ValidationError):
        StatusView.model_validate(bad)
    bad = _sample()
    bad["connections"]["connect"] = True
    with pytest.raises(ValidationError):
        StatusView.model_validate(bad)
    v2 = _sample()
    v2["schema_version"] = 2
    with pytest.raises(ValidationError):
        StatusView.model_validate(v2)


@pytest.mark.parametrize("section", ["connections", "outcomes", "refusals", "registry"])
def test_the_document_rejects_a_drifted_key_set(section: str) -> None:
    added = copy.deepcopy(_sample())
    added[section]["one_more"] = 0
    with pytest.raises(ValidationError):
        StatusDocument.model_validate(added)
    removed = copy.deepcopy(_sample())
    del removed[section][next(iter(removed[section]))]
    with pytest.raises(ValidationError):
        StatusDocument.model_validate(removed)


def test_the_document_is_strict_about_extras_and_consistency() -> None:
    extra = _sample()
    extra["surprise"] = 1
    with pytest.raises(ValidationError):
        StatusDocument.model_validate(extra)
    inconsistent = _sample()
    inconsistent["degraded_reasons"] = ["ports_invalid"]
    with pytest.raises(ValidationError):
        StatusDocument.model_validate(inconsistent)


def _broken(**kwargs: Any) -> EgressConfig:
    return dataclasses.replace(default_egress_config(), **kwargs)


@pytest.mark.parametrize(
    ("config", "sessions", "expected"),
    [
        (None, HEALTHY, []),
        (_broken(hosts=INVALID), HEALTHY, ["allowlist_invalid"]),
        (_broken(ports=INVALID), HEALTHY, ["ports_invalid"]),
        (
            None,
            dataclasses.replace(HEALTHY, key_available=False),
            ["registry_unavailable"],
        ),
        (None, dataclasses.replace(HEALTHY, reaper_age_s=11), ["reaper_stalled"]),
        (None, dataclasses.replace(HEALTHY, reaper_age_s=10), []),
        (
            None,
            dataclasses.replace(HEALTHY, clock_regressed=True),
            ["registry_clock_regressed"],
        ),
        (
            _broken(hosts=INVALID, ports=INVALID),
            SessionsStatus(0, 64, False, 11.0, True),
            list(PROXY_DEGRADED_REASONS),
        ),
    ],
)
async def test_degraded_reasons(
    short_socket_dir: Path,
    config: EgressConfig | None,
    sessions: SessionsStatus,
    expected: list[str],
) -> None:
    server, path = build(short_socket_dir, config=config, sessions=sessions)
    async with running(server):
        doc = await status(path)
    assert doc["degraded_reasons"] == expected
    assert doc["status"] == ("degraded" if expected else "healthy")
    if config is not None and config.ports is INVALID:
        assert doc["config"]["ports"] == "invalid"


def test_the_five_reasons_are_the_exported_tuple() -> None:
    assert list(PROXY_DEGRADED_REASONS) == sorted(PROXY_DEGRADED_REASONS)
    assert len(PROXY_DEGRADED_REASONS) == 5


async def test_traffic_moves_the_counters(short_socket_dir: Path) -> None:
    upstream = FakeUpstream()
    server, path = build(short_socket_dir, upstream=upstream)
    async with running(server):
        reader, writer = await open_client(server)
        writer.write(CONNECT)
        assert (await established(reader)).startswith(b"HTTP/1.1 200")
        writer.write(b"\x16\x03\x01\x00\x05hello")
        await writer.drain()
        peer_reader, peer_writer = upstream.peers[0]
        await asyncio.wait_for(peer_reader.readexactly(10), 5)
        peer_writer.write(b"x" * 7)
        await peer_writer.drain()
        await asyncio.wait_for(reader.readexactly(7), 5)
        bare, bare_writer = await open_client(server)
        bare_writer.write(
            b"CONNECT a.example:25 HTTP/1.1\r\nHost: a.example:25\r\n\r\n"
        )
        await established(bare)
        bare_writer.close()
        await until(lambda: server.metrics.bytes["downstream"] == 7)
        doc = await status(path)
        writer.close()
    assert doc["connections"]["connect"] == 2
    assert doc["refusals"]["bad_port"] == 1
    assert sum(doc["refusals"].values()) == 1
    assert doc["bytes"]["upstream"] == 10
    assert doc["bytes"]["downstream"] == 7
    assert doc["active"]["open"] == 1


async def test_no_host_session_secret_or_path_in_the_document(
    short_socket_dir: Path,
) -> None:
    config = _broken(denied=(f"{SENTINEL.lower()}.example",))
    server, path = build(short_socket_dir, config=config)
    async with running(server):
        reader, writer = await open_client(server)
        host = f"{SENTINEL.lower()}.example:443"
        writer.write(f"CONNECT {host} HTTP/1.1\r\nHost: {host}\r\n\r\n".encode())
        await asyncio.wait_for(reader.read(), 5)
        writer.close()
        head, body = await fetch(path)
    text = (head + body).decode().lower()
    assert SENTINEL.lower() not in text
    assert "s-test" not in text
    assert str(short_socket_dir).lower() not in text
    assert ".sock" not in text


# -- the reader ------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        b"POST /status HTTP/1.1\r\nHost: x\r\n\r\n",
        b"GET /other HTTP/1.1\r\nHost: x\r\n\r\n",
        b"GET /status?x=1 HTTP/1.1\r\nHost: x\r\n\r\n",
        b"GET /status HTTP/2.0\r\n\r\n",
        b"GET http://egress/status HTTP/1.1\r\n\r\n",
    ],
)
async def test_anything_else_is_a_bodyless_404(
    short_socket_dir: Path, raw: bytes, caplog: pytest.LogCaptureFixture
) -> None:
    server, path = build(short_socket_dir)
    async with running(server):
        head, body = await fetch(path, raw)
    assert head.startswith(b"HTTP/1.1 404 ")
    assert body == b""
    assert "admin_refuse reason=not_found" in messages(caplog)


async def test_http_1_0_is_served(short_socket_dir: Path) -> None:
    server, path = build(short_socket_dir)
    async with running(server):
        head, body = await fetch(path, b"GET /status HTTP/1.0\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 200 ")
    StatusDocument.model_validate_json(body)


async def test_an_oversize_head_is_431_and_closed(
    short_socket_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    server, path = build(short_socket_dir)
    async with running(server):
        raw = b"GET /status HTTP/1.1\r\nX: " + b"a" * 5000 + b"\r\n\r\n"
        head, body = await fetch(path, raw)
    assert head.startswith(b"HTTP/1.1 431 ")
    assert body == b""
    assert "admin_refuse reason=head_too_large" in messages(caplog)


async def test_a_head_that_never_completes_is_closed_with_no_bytes(
    short_socket_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    server, path = build(short_socket_dir, head_timeout=0.2)
    async with running(server):
        reader, writer = await asyncio.open_unix_connection(path)
        writer.write(b"GET /status HTTP/1.1\r\n")
        await writer.drain()
        assert await asyncio.wait_for(reader.read(), 5) == b""
        writer.close()
    assert "admin_refuse reason=head_timeout" in messages(caplog)


async def test_a_17th_connection_is_closed_and_the_proxy_still_serves(
    short_socket_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    upstream = FakeUpstream()
    server, path = build(short_socket_dir, upstream=upstream)
    async with running(server):
        held = [await asyncio.open_unix_connection(path) for _ in range(16)]
        await until(lambda: len(server.tracked_handles()) == 16)
        reader, writer = await asyncio.open_unix_connection(path)
        assert await asyncio.wait_for(reader.read(), 5) == b""
        writer.close()
        client, client_writer = await open_client(server)
        client_writer.write(CONNECT)
        assert (await established(client)).startswith(b"HTTP/1.1 200")
        client_writer.close()
        for _, w in held:
            w.close()
    assert "admin_refuse reason=admin_busy" in messages(caplog)


async def test_the_socket_mode_is_0660(short_socket_dir: Path) -> None:
    server, path = build(short_socket_dir)
    async with running(server):
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o660
    assert not os.path.exists(path)


@pytest.mark.parametrize("which", ["socket_path", "background_socket_path"])
async def test_the_other_sockets_never_serve_the_document(
    short_socket_dir: Path, which: str
) -> None:
    server, _ = build(short_socket_dir)
    async with running(server):
        path = getattr(server.listener_config, which)
        head = await exchange(path, GET)
    assert not head.startswith(b"HTTP/1.1 200")
    assert b"schema_version" not in head


async def test_started_line_and_log_vocabulary(
    short_socket_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    server, path = build(short_socket_dir)
    async with running(server):
        await fetch(path, b"GET /nope HTTP/1.1\r\n\r\n")
        await status(path)
    lines = messages(caplog)
    assert any(m.startswith("egress_started") and " admin=on" in m for m in lines)
    assert all(m.startswith(LOG_FORMATS) for m in lines)


def test_admin_reasons_are_logged_and_not_proxy_tokens() -> None:
    assert "admin_refuse reason=" in LOG_FORMATS
    assert ADMIN_REFUSE_REASONS == (
        "not_found",
        "head_too_large",
        "head_timeout",
        "admin_busy",
    )
    assert not set(ADMIN_REFUSE_REASONS) & set(REFUSAL_TOKENS)


# -- config ----------------------------------------------------------------


def _load(tmp_path: Path, **leaves: Any) -> ProxyConfig:
    base = yaml.safe_load((_ROOT / "config.yaml").read_text())
    base["egress"].update(leaves)
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(base))
    return load_proxy_config(config_path=path, environ={})


def _refusal(tmp_path: Path, **leaves: Any) -> str:
    with pytest.raises(Exception) as info:
        _load(tmp_path, **leaves)
    assert SENTINEL not in str(info.value)
    assert SENTINEL not in repr(info.value)
    return str(info.value)


def test_shipped_config_carries_the_default(tmp_path: Path) -> None:
    assert _load(tmp_path).admin_socket_path == DEFAULT_ADMIN_SOCKET_PATH
    for name in ("config.yaml", "bench/config.yaml"):
        shipped = yaml.safe_load((_ROOT / name).read_text())
        assert shipped["egress"]["admin_socket_path"] == DEFAULT_ADMIN_SOCKET_PATH


@pytest.mark.parametrize(
    "bad", ["", "relative/admin.sock", f"{SENTINEL}\n", "/run/x\n/a.sock", 5, None]
)
def test_a_bad_admin_path_is_refused(tmp_path: Path, bad: object) -> None:
    assert _refusal(tmp_path, admin_socket_path=bad) == "admin_socket_path_invalid"


def test_a_104_byte_admin_path_is_too_long(tmp_path: Path) -> None:
    path = "/a/" + "x" * 101
    assert len(os.fsencode(path)) == 104
    assert _refusal(tmp_path, admin_socket_path=path) == "socket_path_too_long"
    ok = "/a/" + "x" * 100
    assert _load(tmp_path, admin_socket_path=ok).admin_socket_path == ok


@pytest.mark.parametrize(
    "leaves",
    [
        {"admin_socket_path": "/run/forage/egress-registry/registry.sock"},
        {"admin_socket_path": "/run/forage/egress-registry/other.sock"},
        {"admin_socket_path": "/run/forage/egress/admin.sock"},
        {"socket_path": "/x/a.sock", "admin_socket_path": "/x/b.sock"},
        {"background_socket_path": "/y/a.sock", "admin_socket_path": "/y/../y/b"},
        {"admin_socket_path": "/run/forage/egress/proxy.sock"},
    ],
)
def test_admin_socket_needs_its_own_directory(
    tmp_path: Path, leaves: dict[str, str]
) -> None:
    assert _refusal(tmp_path, **leaves) == "socket_dirs_shared"


def test_a_registry_proxy_clash_is_still_reported_as_the_registry(
    tmp_path: Path,
) -> None:
    assert (
        _refusal(tmp_path, registry_socket_path="/run/forage/egress/r.sock")
        == "registry_path_invalid"
    )


def test_the_tokens_join_the_boot_vocabulary() -> None:
    for token in ("admin_socket_path_invalid", "socket_dirs_shared"):
        assert token in EGRESS_CONFIG_TOKENS
        assert token in BOOT_TOKENS


def test_the_key_is_documented() -> None:
    docs = (_ROOT / "docs" / "configuration.md").read_text()
    assert "| `admin_socket_path` |" in docs


# -- import weight ---------------------------------------------------------


def test_status_imports_nothing_heavy() -> None:
    code = (
        "import sys, egress.status;"
        "bad = [m for m in ('retrieval_app', 'torch', 'egress.server',"
        " 'egress.registry', 'egress.admin') if m in sys.modules];"
        "print(','.join(bad))"
    )
    out = subprocess.run(
        [sys.executable, "-I", "-c", code],
        cwd=_ROOT,
        env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(_ROOT)},
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.strip() == ""


# -- serve -----------------------------------------------------------------


def _wait_readable(stream: Any, timeout: float) -> str:
    ready, _, _ = select.select([stream], [], [], timeout)
    assert ready, "no output in time"
    return stream.readline()


def test_serve_starts_the_admin_socket_and_sigterm_unlinks_it(
    short_socket_dir: Path, tmp_path: Path
) -> None:
    from tests.test_egress_serve_sessions import make_cfg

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
    import socket

    held = socket.socket(socket.AF_UNIX)
    try:
        assert proc.stderr is not None
        started = _wait_readable(proc.stderr, 30)
        assert started.startswith("egress_started")
        assert " admin=on" in started
        assert stat.S_IMODE(os.stat(cfg.admin_socket_path).st_mode) == 0o660
        held.connect(cfg.admin_socket_path)
        held.sendall(b"GET /status HTTP/1.1\r\n")  # mid-head, never finished
        time.sleep(0.3)
        t0 = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=5) == 0
        assert time.monotonic() - t0 < 5
        err = proc.stderr.read()
        assert "internal_error" not in err
        assert "egress_stopped forced" not in err
        assert not os.path.exists(cfg.admin_socket_path)
    finally:
        held.close()
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()


# -- the status subcommand (egress-health US-002) ---------------------------


async def _status_proc(*args: str) -> tuple[int, str, str]:
    code = (
        "import sys; from egress.__main__ import main;"
        "rc = main(sys.argv[1:]);"
        "print('MODS=' + ','.join(m for m in ('retrieval_app', 'torch')"
        " if m in sys.modules), file=sys.stderr); sys.exit(rc)"
    )
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-c",
        code,
        "status",
        *args,
        cwd=_ROOT,
        env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(_ROOT)},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await asyncio.wait_for(proc.communicate(), 10)
    return proc.returncode or 0, out.decode(), err.decode()


async def test_status_healthy_subprocess_fast_and_light(
    short_socket_dir: Path,
) -> None:
    server, path = build(short_socket_dir)
    async with running(server):
        start = time.monotonic()
        rc, out, err = await _status_proc("--socket", path)
        elapsed = time.monotonic() - start
    assert rc == 0 and elapsed < 3
    assert StatusView.model_validate_json(out).status == "healthy"
    assert err.strip() == "MODS="


async def test_status_degraded_is_still_exit_0(short_socket_dir: Path) -> None:
    server, path = build(
        short_socket_dir,
        sessions=SessionsStatus(
            live=0,
            max_sessions=64,
            key_available=False,
            reaper_age_s=0.1,
            clock_regressed=False,
        ),
    )
    async with running(server):
        rc, out, _ = await _status_proc("--socket", path)
    assert rc == 0 and '"degraded"' in out


async def _serve_raw(path: str, reply: bytes | None, hang: bool = False) -> Any:
    async def handler(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        await reader.readuntil(b"\r\n\r\n")
        if hang:
            await asyncio.sleep(10)
        elif reply is not None:
            writer.write(reply)
            await writer.drain()
        writer.close()

    return await asyncio.start_unix_server(handler, path)


def _http(body: bytes) -> bytes:
    return b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body


@pytest.mark.parametrize(
    "reply",
    [
        _http(b"not json"),
        _http(b'{"schema_version": 1}'),
        _http(b"[]"),
        b"HTTP/1.1 404 Not Found\r\n\r\n",
        b"",
    ],
)
async def test_status_bad_answers_exit_1(short_socket_dir: Path, reply: bytes) -> None:
    path = str(short_socket_dir / "s.sock")
    srv = await _serve_raw(path, reply)
    try:
        rc, out, err = await _status_proc("--socket", path)
    finally:
        srv.close()
    assert rc == 1 and out == ""
    assert err.strip().splitlines() == [
        "egress status: unavailable",
        "MODS=",
    ]


async def test_status_no_socket_and_refused_exit_1(short_socket_dir: Path) -> None:
    missing = str(short_socket_dir / "none.sock")
    rc, _, err = await _status_proc("--socket", missing)
    assert rc == 1 and "egress status: unavailable" in err
    stale = short_socket_dir / "stale.sock"
    srv = await asyncio.start_unix_server(lambda r, w: None, str(stale))
    srv.close()
    rc, _, err = await _status_proc("--socket", str(stale))
    assert rc == 1 and "Traceback" not in err


async def test_status_timeout_exit_1(short_socket_dir: Path) -> None:
    path = str(short_socket_dir / "h.sock")
    srv = await _serve_raw(path, None, hang=True)
    try:
        start = time.monotonic()
        rc, _, err = await _status_proc("--socket", path)
        elapsed = time.monotonic() - start
    finally:
        srv.close()
    assert rc == 1 and elapsed < 5
    assert "egress status: unavailable" in err


async def test_invalid_overlay_still_tries_the_shipped_default(
    short_socket_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import egress.__main__ as cli

    server, path = build(short_socket_dir)
    monkeypatch.setenv(CONFIG_OVERLAY_ENV_VAR, str(short_socket_dir / "missing.yaml"))
    monkeypatch.setattr(cli, "DEFAULT_ADMIN_SOCKET_PATH", path)
    async with running(server):
        rc = await asyncio.to_thread(cli.main, ["status"])
    assert rc == 0
