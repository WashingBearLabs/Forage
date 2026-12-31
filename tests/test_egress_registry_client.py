"""``egress.registry_client``: the typed registration client."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from egress import registry_client, registry_protocol
from egress.registry import MAX_REGISTRY_CONNECTIONS
from egress.registry_client import EgressRegistryClient, EgressRegistryError
from egress.registry_protocol import MAX_LINE_BYTES
from pipeline.session_policy import (
    SCHEMA_VERSION,
    Origin,
    OriginSets,
    SessionPolicy,
)
from tests.test_egress_registry import START_WALL
from tests.test_egress_serve_sessions import KEY, build, make_cfg
from tests.test_egress_server import running, until
from tests.test_egress_session_auth import with_auth
from tests.test_egress_tunnel import established, open_client

POLICY = SessionPolicy(
    schema_version=SCHEMA_VERSION,
    origin_sets=OriginSets(
        read=frozenset({Origin.parse("https://example.com")}), act=frozenset()
    ),
    denied_hosts=frozenset({"evil.example"}),
    fail_closed=False,
    threshold=0.5,
)


def client(
    path: str, *, key: bytes = KEY, timeout: float = 5.0
) -> EgressRegistryClient:
    return EgressRegistryClient(path, key, clock=lambda: START_WALL, timeout=timeout)


async def refusal(awaitable: Awaitable[object]) -> str:
    with pytest.raises(EgressRegistryError) as caught:
        await awaitable
    return caught.value.reason


async def test_register_connect_renew_revoke_against_serve(
    short_socket_dir: Path,
) -> None:
    cfg = make_cfg(short_socket_dir)
    server, wiring = build(cfg)
    c = client(cfg.sessions.registry_socket_path)
    async with running(server):
        cred = await c.register(POLICY, 60)
        assert cred.expires_at == int(START_WALL) + 60
        reader, writer = await open_client(server)
        writer.write(with_auth(cred.proxy_authorization()))
        assert (await established(reader)).startswith(b"HTTP/1.1 200")
        await until(lambda: wiring.authenticator.connections.count(cred.id) == 1)
        assert await c.renew(cred.id, 300) == int(START_WALL) + 300
        await c.revoke(cred.id)
        assert await asyncio.wait_for(reader.read(), 5) == b""
        writer.close()
        again, again_writer = await open_client(server)
        again_writer.write(with_auth(cred.proxy_authorization()))
        assert b"X-Egress-Refused: session_closed" in await established(again)
        again_writer.close()
        assert await refusal(c.renew(cred.id, 60)) == "session_closed"
        assert await refusal(c.revoke("f" * 32)) == "unknown_session"


async def test_server_refusals_surface_with_their_token(
    short_socket_dir: Path,
) -> None:
    cfg = make_cfg(short_socket_dir)
    server, _ = build(cfg)
    path = cfg.sessions.registry_socket_path
    async with running(server):
        assert await refusal(client(path, key=b"z" * 40).register(POLICY, 60)) == (
            "bad_mac"
        )
        assert await refusal(client(path).register(POLICY, 10**9)) == "bad_lease"
        assert await refusal(client(path).renew("e" * 32, 60)) == "unknown_session"
        stale = EgressRegistryClient(path, KEY, clock=lambda: START_WALL + 3600)
        assert await refusal(stale.register(POLICY, 60)) == "stale"
        malformed = await client(path).send_line(b"not json\n")
        assert malformed == {"ok": False, "reason": "malformed"}


async def test_replaying_the_same_bytes_is_replay(short_socket_dir: Path) -> None:
    cfg = make_cfg(short_socket_dir)
    server, _ = build(cfg)
    c = client(cfg.sessions.registry_socket_path)
    async with running(server):
        raw = c.build_line("register", lease=60, snapshot=_snapshot())
        first = await c.send_line(raw)
        assert first["ok"] is True
        assert await c.send_line(raw) == {"ok": False, "reason": "replay"}


def _snapshot() -> dict[str, Any]:
    import json

    from pipeline import session_policy

    return json.loads(session_policy.serialise(POLICY))


def test_build_line_is_fresh_signed_and_newline_terminated() -> None:
    c = client("/nonexistent")
    one = c.build_line("revoke", id="a" * 32)
    two = c.build_line("revoke", id="a" * 32)
    assert one.endswith(b"\n") and one != two
    message = registry_protocol.decode_line(one[:-1])
    mac = message.pop("mac")
    assert registry_protocol.verify(KEY, message, mac)


async def test_oversize_raises_without_connecting(short_socket_dir: Path) -> None:
    path = str(short_socket_dir / "never.sock")
    c = client(path)
    huge = {"x": "a" * (MAX_LINE_BYTES + 1)}
    with pytest.raises(EgressRegistryError) as caught:
        c.build_line("register", lease=60, snapshot=huge)
    assert caught.value.reason == "oversize"
    # An absent socket would otherwise be registry_unreachable.
    assert path and not Path(path).exists()


async def test_an_absent_socket_is_unreachable(short_socket_dir: Path) -> None:
    c = client(str(short_socket_dir / "absent.sock"))
    assert await refusal(c.revoke("a" * 32)) == "registry_unreachable"


async def _stub(
    path: Path, handler: Callable[[asyncio.StreamReader, asyncio.StreamWriter], Any]
) -> asyncio.AbstractServer:
    return await asyncio.start_unix_server(handler, path=str(path))


async def _stub_reply(path: Path, payload: bytes | None) -> asyncio.AbstractServer:
    async def handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        await reader.readline()
        if payload is None:
            await asyncio.sleep(2)
        else:
            writer.write(payload)
            await writer.drain()
        writer.close()

    return await _stub(path, handle)


async def test_no_reply_is_a_timeout(short_socket_dir: Path) -> None:
    sock = short_socket_dir / "s.sock"
    stub = await _stub_reply(sock, None)
    try:
        c = client(str(sock), timeout=0.2)
        assert await refusal(c.revoke("a" * 32)) == "registry_timeout"
    finally:
        stub.close()


@pytest.mark.parametrize(
    "payload",
    [
        b"garbage\n",
        b"[1]\n",
        b'{"ok": false, "reason": "made_up"}\n',
        b'{"ok": false}\n',
        b'{"ok": true, "id": "x"}\n',
        b'{"ok": "yes"}\n',
        b'{"ok": true}',
    ],
)
async def test_a_bad_reply_is_registry_bad_reply(
    short_socket_dir: Path, payload: bytes
) -> None:
    sock = short_socket_dir / "s.sock"
    stub = await _stub_reply(sock, payload)
    try:
        c = client(str(sock))
        assert await refusal(c.register(POLICY, 60)) == "registry_bad_reply"
    finally:
        stub.close()


async def test_a_close_with_no_reply_is_unreachable(short_socket_dir: Path) -> None:
    sock = short_socket_dir / "s.sock"
    stub = await _stub_reply(sock, b"")
    try:
        assert await refusal(client(str(sock)).revoke("a" * 32)) == (
            "registry_unreachable"
        )
    finally:
        stub.close()


async def test_a_300kb_register_against_a_full_server_reads_busy(
    short_socket_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = make_cfg(short_socket_dir)
    server, _ = build(cfg)
    path = cfg.sessions.registry_socket_path
    async with running(server):
        held = [
            await asyncio.open_unix_connection(path)
            for _ in range(MAX_REGISTRY_CONNECTIONS)
        ]
        await asyncio.sleep(0.1)
        c = client(path)
        # The local cap would stop a real 300 KB message, so lift it for this
        # call to put the oversize bytes on the wire.
        monkeypatch.setattr(registry_client, "MAX_LINE_BYTES", 10**6)
        huge = {"x": "a" * 300_000}
        assert await refusal(c._call("register", lease=60, snapshot=huge)) == (
            "registry_busy"
        )
        for _, w in held:
            w.close()


def test_client_and_server_share_one_canonical() -> None:
    from egress import registry

    assert registry.canonical is registry_protocol.canonical
    assert registry_client.canonical is registry_protocol.canonical


def test_reexports() -> None:
    assert registry_client.SessionCredential is registry_protocol.SessionCredential
    assert registry_client.key_from_file is registry_protocol.key_from_file
    assert registry_client.generate_key is registry_protocol.generate_key


def test_import_stays_light() -> None:
    root = Path(__file__).resolve().parent.parent
    code = (
        "import sys, egress.registry_client\n"
        "bad = [m for m in ('retrieval_app', 'torch', 'egress.registry',"
        " 'egress.sessions', 'egress.tunnel') if m in sys.modules]\n"
        "print(bad)\n"
        "sys.exit(1 if bad else 0)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
        cwd=root,
        env={**os.environ, "PYTHONPATH": str(root)},
    )
    assert result.returncode == 0, result.stdout + result.stderr
