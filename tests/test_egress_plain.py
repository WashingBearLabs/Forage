"""Plain HTTP forwarding over the in-process server and a socketpair upstream."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from pathlib import Path
from typing import Any

import pytest

import egress.server as server_module
from egress.bounds import Bounds
from egress.plain import host_authority
from tests.egress_helpers import default_egress_config, make_server
from tests.test_egress_server import SENTINEL, messages, running, until
from tests.test_egress_tunnel import FakeUpstream, open_client

RESPONSE = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"


@pytest.fixture(autouse=True)
def info_level(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)


def request(
    target: str = "http://a.example/x?y=1",
    *,
    headers: tuple[str, ...] = (),
    body: bytes = b"",
    method: str = "GET",
) -> bytes:
    lines = [f"{method} {target} HTTP/1.1", "Host: ignored.example", *headers]
    return ("\r\n".join(lines) + "\r\n\r\n").encode() + body


async def upstream_head(fake: FakeUpstream, index: int = 0) -> list[str]:
    while len(fake.peers) <= index:
        await asyncio.sleep(0.01)
    raw = await asyncio.wait_for(fake.peers[index][0].readuntil(b"\r\n\r\n"), 5)
    return raw.decode("latin-1").split("\r\n")[:-2]


async def finish_upstream(fake: FakeUpstream, response: bytes = RESPONSE) -> None:
    _, up_writer = fake.peers[0]
    up_writer.write(response)
    await up_writer.drain()
    up_writer.close()


def test_host_authority_brackets_ipv6_and_hides_port_80() -> None:
    assert host_authority("example.com", 80) == "example.com"
    assert host_authority("10.0.0.5", 8080) == "10.0.0.5:8080"
    assert host_authority("2001:db8::5", 8080) == "[2001:db8::5]:8080"
    assert host_authority("fd00::1", 80) == "[fd00::1]"


async def test_the_head_is_rewritten_and_hop_by_hop_headers_are_dropped(
    short_socket_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fake = FakeUpstream()
    server = make_server(short_socket_dir, open_upstream=fake)
    async with running(server):
        reader, writer = await open_client(server)
        writer.write(
            request(
                headers=(
                    "Proxy-Authorization: Bearer secret-token",
                    "Proxy-Connection: keep-alive",
                    "Connection: X-Named, keep-alive",
                    "X-Named: gone",
                    "Keep-Alive: timeout=5",
                    "TE: trailers",
                    "Trailer: X-T",
                    "Upgrade: websocket",
                    "Accept: text/html",
                )
            )
        )
        head = await upstream_head(fake)
        await finish_upstream(fake)
        assert await asyncio.wait_for(reader.read(-1), 5) == RESPONSE
        writer.close()
        await until(lambda: not server.tracked_handles())
    assert head == [
        "GET /x?y=1 HTTP/1.1",
        "Host: a.example",
        "Accept: text/html",
        "Connection: close",
    ]
    assert (
        "allow session=s-test host=a.example ip=93.184.216.34 port=80 kind=plain"
        in (messages(caplog))
    )
    assert "secret-token" not in caplog.text


@pytest.mark.parametrize(
    ("target", "host_header"),
    [
        ("http://[fd00::1]/", "Host: [fd00::1]"),
        ("http://[fd00::1]:8080/", "Host: [fd00::1]:8080"),
        ("http://10.0.0.5:8080/", "Host: 10.0.0.5:8080"),
        ("http://10.0.0.5/", "Host: 10.0.0.5"),
        ("http://a.example:8080/", "Host: a.example:8080"),
    ],
)
async def test_host_header_brackets_only_ipv6_literals(
    short_socket_dir: Path, target: str, host_header: str
) -> None:
    fake = FakeUpstream()
    cfg = dataclasses.replace(default_egress_config(), ports=frozenset({80, 8080}))
    server = make_server(short_socket_dir, egress=cfg, open_upstream=fake)
    async with running(server):
        reader, writer = await open_client(server)
        writer.write(request(target))
        head = await upstream_head(fake)
        await finish_upstream(fake)
        await asyncio.wait_for(reader.read(-1), 5)
        writer.close()
    assert head[1] == host_header
    assert head[0] == "GET / HTTP/1.1"


async def test_a_port_outside_the_list_is_bad_port_and_never_dials(
    short_socket_dir: Path,
) -> None:
    fake = FakeUpstream()
    server = make_server(short_socket_dir, open_upstream=fake)
    async with running(server):
        reader, writer = await open_client(server)
        writer.write(request("http://a.example:8080/"))
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
        writer.close()
    assert b"X-Egress-Refused: bad_port\r\n" in head
    assert fake.pins == []


async def test_a_pipelined_second_request_is_never_forwarded_or_decided(
    short_socket_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = FakeUpstream()
    decided: list[str] = []
    real = server_module.decide

    async def counting(host: str, *args: Any, **kwargs: Any) -> Any:
        decided.append(host)
        return await real(host, *args, **kwargs)

    monkeypatch.setattr(server_module, "decide", counting)
    server = make_server(short_socket_dir, open_upstream=fake)
    async with running(server):
        _, writer = await open_client(server)
        writer.write(
            request("http://a.example/", method="POST", headers=("Content-Length: 5",))
            + b"hello"
            + b"GET http://other.example/ HTTP/1.1\r\n\r\n"
        )
        await until(lambda: server.metrics.refusals["bad_request"] == 1)
        up_reader, _ = fake.peers[0]
        got = await asyncio.wait_for(up_reader.read(-1), 5)
        writer.close()
        await until(lambda: not server.tracked_handles())
    assert got.endswith(b"Content-Length: 5\r\nConnection: close\r\n\r\nhello")
    assert b"other.example" not in got
    assert decided == ["a.example"]
    assert "close reason=bad_request session=s-test kind=plain" in messages(caplog)


async def test_a_chunked_body_is_reframed_and_its_trailers_removed(
    short_socket_dir: Path,
) -> None:
    fake = FakeUpstream()
    server = make_server(short_socket_dir, open_upstream=fake)
    body = (
        b"5;ext=1\r\nhello\r\n"
        b"6\r\n world\r\n"
        b"0\r\nContent-Length: 99\r\nHost: evil.example\r\n\r\n"
    )
    async with running(server):
        reader, writer = await open_client(server)
        writer.write(
            request(
                method="POST",
                headers=("Transfer-Encoding: chunked",),
                body=body,
            )
        )
        head = await upstream_head(fake)
        up_reader, _ = fake.peers[0]
        wire = await asyncio.wait_for(
            up_reader.readexactly(len(b"5\r\nhello\r\n6\r\n world\r\n0\r\n\r\n")), 5
        )
        await finish_upstream(fake)
        assert await asyncio.wait_for(reader.read(-1), 5) == RESPONSE
        writer.close()
    assert "Transfer-Encoding: chunked" in head
    assert not [h for h in head if h.lower().startswith("content-length")]
    assert wire == b"5\r\nhello\r\n6\r\n world\r\n0\r\n\r\n"


async def test_a_malformed_first_chunk_size_is_a_400_and_nothing_is_forwarded(
    short_socket_dir: Path,
) -> None:
    fake = FakeUpstream()
    server = make_server(short_socket_dir, open_upstream=fake)
    async with running(server):
        reader, writer = await open_client(server)
        writer.write(
            request(
                method="POST",
                headers=("Transfer-Encoding: chunked",),
                body=b"zz\r\nhello\r\n0\r\n\r\n",
            )
        )
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
        up_reader, _ = fake.peers[0]
        assert await asyncio.wait_for(up_reader.read(-1), 5) == b""
        writer.close()
    assert head.startswith(b"HTTP/1.1 400 ")
    assert b"X-Egress-Refused: bad_request\r\n" in head
    assert server.metrics.refusals["bad_request"] == 1


async def test_a_malformed_later_chunk_closes_with_bad_request(
    short_socket_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fake = FakeUpstream()
    server = make_server(short_socket_dir, open_upstream=fake)
    async with running(server):
        _, writer = await open_client(server)
        writer.write(
            request(
                method="POST",
                headers=("Transfer-Encoding: chunked",),
                body=b"5\r\nhelloXX0\r\n\r\n",
            )
        )
        await until(lambda: server.metrics.refusals["bad_request"] == 1)
        writer.close()
        await until(lambda: not server.tracked_handles())
    assert "close reason=bad_request session=s-test kind=plain" in messages(caplog)


async def test_upstream_sees_no_eof_before_it_answers_a_full_body(
    short_socket_dir: Path,
) -> None:
    fake = FakeUpstream()
    server = make_server(short_socket_dir, open_upstream=fake)
    async with running(server):
        reader, writer = await open_client(server)
        writer.write(
            request(method="POST", headers=("Content-Length: 5",), body=b"hello")
        )
        await upstream_head(fake)
        up_reader, _ = fake.peers[0]
        assert await asyncio.wait_for(up_reader.readexactly(5), 5) == b"hello"
        with pytest.raises(TimeoutError):  # a half-close would read as EOF here
            await asyncio.wait_for(up_reader.read(1), 0.3)
        await finish_upstream(fake)
        assert await asyncio.wait_for(reader.read(-1), 5) == RESPONSE
        writer.close()


async def test_expect_continue_waits_for_the_100_from_upstream(
    short_socket_dir: Path,
) -> None:
    fake = FakeUpstream()
    server = make_server(short_socket_dir, open_upstream=fake)
    async with running(server):
        reader, writer = await open_client(server)
        writer.write(
            request(
                method="POST",
                headers=("Content-Length: 5", "Expect: 100-continue"),
            )
        )
        head = await upstream_head(fake)
        assert "Expect: 100-continue" in head
        _, up_writer = fake.peers[0]
        up_writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
        assert await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5) == (
            b"HTTP/1.1 100 Continue\r\n\r\n"
        )
        writer.write(b"hello")
        up_reader, _ = fake.peers[0]
        assert await asyncio.wait_for(up_reader.readexactly(5), 5) == b"hello"
        await finish_upstream(fake)
        assert await asyncio.wait_for(reader.read(-1), 5) == RESPONSE
        writer.close()


async def test_an_early_413_is_delivered_without_the_body(
    short_socket_dir: Path,
) -> None:
    fake = FakeUpstream()
    server = make_server(short_socket_dir, open_upstream=fake)
    refusal = b"HTTP/1.1 413 Payload Too Large\r\nContent-Length: 0\r\n\r\n"
    async with running(server):
        reader, writer = await open_client(server)
        writer.write(
            request(
                method="POST",
                headers=("Content-Length: 1000", "Expect: 100-continue"),
            )
        )
        await upstream_head(fake)
        await finish_upstream(fake, refusal)
        assert await asyncio.wait_for(reader.read(-1), 5) == refusal
        writer.close()


async def test_a_declared_length_over_the_cap_is_a_400(short_socket_dir: Path) -> None:
    fake = FakeUpstream()
    server = make_server(
        short_socket_dir, open_upstream=fake, bounds=Bounds(max_tunnel_bytes=100)
    )
    async with running(server):
        reader, writer = await open_client(server)
        writer.write(request(method="POST", headers=("Content-Length: 101",)))
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
        writer.close()
    assert head.startswith(b"HTTP/1.1 400 ")
    assert fake.pins == []


async def test_an_over_cap_response_is_cut_and_counted(
    short_socket_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fake = FakeUpstream()
    server = make_server(
        short_socket_dir, open_upstream=fake, bounds=Bounds(max_tunnel_bytes=1000)
    )
    async with running(server):
        reader, writer = await open_client(server)
        writer.write(request())
        await upstream_head(fake)
        _, up_writer = fake.peers[0]
        up_writer.write(b"x" * 5000)
        got = await asyncio.wait_for(reader.read(-1), 5)
        writer.close()
        await until(lambda: not server.tracked_handles())
    assert len(got) < 5000
    assert server.metrics.refusals["byte_cap"] == 1
    assert "close reason=byte_cap session=s-test kind=plain" in messages(caplog)


async def test_a_stalled_body_ends_with_idle_timeout(
    short_socket_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fake = FakeUpstream()
    server = make_server(
        short_socket_dir, open_upstream=fake, bounds=Bounds(idle_timeout=0.3)
    )
    async with running(server):
        reader, writer = await open_client(server)
        writer.write(
            request(method="POST", headers=("Content-Length: 1000",), body=b"x" * 10)
        )
        await until(lambda: server.metrics.refusals["idle_timeout"] == 1)
        await asyncio.wait_for(reader.read(-1), 5)
        writer.close()
        await until(lambda: not server.tracked_handles())
    assert "close reason=idle_timeout session=s-test kind=plain" in messages(caplog)


async def test_no_log_line_carries_the_path_or_the_query(
    short_socket_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fake = FakeUpstream()
    server = make_server(short_socket_dir, open_upstream=fake)
    target = f"http://a.example/{SENTINEL}?q={SENTINEL}"
    async with running(server):
        reader, writer = await open_client(server)
        writer.write(request(target))
        await upstream_head(fake)
        await finish_upstream(fake)
        await asyncio.wait_for(reader.read(-1), 5)
        writer.close()
        reader, writer = await open_client(server)
        writer.write(
            request(
                target,
                method="POST",
                headers=("Transfer-Encoding: chunked",),
                body=b"zz\r\n",
            )
        )
        await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
        writer.close()
        await until(lambda: not server.tracked_handles())
    assert SENTINEL not in caplog.text
