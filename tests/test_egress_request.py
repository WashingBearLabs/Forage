"""The request-head parser: bounds, grammar, framing and status mapping."""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest

from egress.bounds import Bounds
from egress.request import (
    Chunked,
    Length,
    NoBody,
    NoRequest,
    ProxyRequest,
    RequestRefusal,
    read_request,
    reader_limit,
)

BOUNDS = Bounds()
BAD = RequestRefusal("bad_request", 400)
GETH = b"GET http://e.com/ HTTP/1.1\r\n"
POST = b"POST http://e.com/ HTTP/1.1\r\n"


def feed(data: bytes, bounds: Bounds = BOUNDS, *, eof: bool = True):
    reader = asyncio.StreamReader(limit=reader_limit(bounds))
    reader.feed_data(data)
    if eof:
        reader.feed_eof()
    return reader


async def parse(data: bytes, bounds: Bounds = BOUNDS):
    return await read_request(feed(data, bounds), bounds)


def get(*headers: bytes, target: bytes = b"http://example.com/x") -> bytes:
    return (
        b"GET "
        + target
        + b" HTTP/1.1\r\n"
        + b"".join(h + b"\r\n" for h in headers)
        + b"\r\n"
    )


async def test_valid_absolute_and_connect() -> None:
    req = await parse(get(b"Host: example.com", b"X-A: \tv \t"))
    assert isinstance(req, ProxyRequest)
    assert (req.method, req.host, req.port, req.form, req.path) == (
        "GET",
        "example.com",
        80,
        "absolute",
        "/x",
    )
    assert ("X-A", "v") in req.headers
    assert req.framing == NoBody()
    con = await parse(b"CONNECT [::1]:443 HTTP/1.0\r\n\r\n")
    assert isinstance(con, ProxyRequest)
    assert (con.host, con.port, con.form, con.version) == (
        "::1",
        443,
        "authority",
        "HTTP/1.0",
    )


async def test_raw_host_is_not_canonicalised() -> None:
    req = await parse(get(target=b"http://127.1:8080"))
    assert isinstance(req, ProxyRequest)
    assert (req.host, req.port, req.path) == ("127.1", 8080, "/")


@pytest.mark.parametrize(("line_len", "ok"), [(8192, True), (8193, False)])
async def test_request_line_cap(line_len: int, ok: bool) -> None:
    prefix = b"GET http://example.com/"
    suffix = b" HTTP/1.1"
    pad = line_len - len(prefix) - len(suffix)
    data = prefix + b"a" * pad + suffix + b"\r\n\r\n"
    result = await parse(data)
    if ok:
        assert isinstance(result, ProxyRequest)
    else:
        assert result == RequestRefusal("request_too_large", 414)


async def test_request_line_ceiling_and_limit_overrun() -> None:
    big = replace(BOUNDS, max_request_line=65536, max_header_bytes=262144)
    prefix, suffix = b"GET http://example.com/", b" HTTP/1.1"

    def line(n: int) -> bytes:
        return prefix + b"a" * (n - len(prefix) - len(suffix)) + suffix + b"\r\n\r\n"

    assert isinstance(await parse(line(65536), big), ProxyRequest)
    assert await parse(line(65540), big) == RequestRefusal("request_too_large", 414)
    # the stock 64 KiB reader limit must not leak LimitOverrunError either
    reader = asyncio.StreamReader()
    reader.feed_data(line(70000))
    reader.feed_eof()
    assert await read_request(reader, big) == RequestRefusal("request_too_large", 414)


async def test_header_block_cap() -> None:
    def block(total: int) -> bytes:
        # N header lines of "X: <pad>\r\n" plus the final CRLF sum to ``total``
        lines: list[bytes] = []
        remaining = total - 2
        while remaining > 0:
            size = min(remaining, 1000)
            if remaining - size and remaining - size < 8:
                size = remaining - 8
            lines.append(b"X: " + b"a" * (size - 5) + b"\r\n")
            remaining -= size
        return b"GET http://e.com/ HTTP/1.1\r\n" + b"".join(lines) + b"\r\n"

    bounds = replace(BOUNDS, max_header_lines=1000)
    assert isinstance(await parse(block(32768), bounds), ProxyRequest)
    assert await parse(block(32769), bounds) == RequestRefusal("request_too_large", 431)


async def test_header_line_count() -> None:
    def many(n: int) -> bytes:
        return get(*[b"X: 1"] * n)

    assert isinstance(await parse(many(100)), ProxyRequest)
    assert await parse(many(101)) == RequestRefusal("request_too_large", 431)


async def test_trickle_hits_header_timeout() -> None:
    bounds = replace(BOUNDS, header_timeout=1)
    reader = feed(b"", bounds, eof=False)

    async def trickle() -> None:
        for byte in b"GET http://e.com/ HTTP/1.1\r\n":
            reader.feed_data(bytes([byte]))
            await asyncio.sleep(0.2)

    task = asyncio.create_task(trickle())
    result = await read_request(reader, bounds)
    task.cancel()
    assert result == RequestRefusal("header_timeout", 408)


@pytest.mark.parametrize(
    "data",
    [
        b"GET http://e.com/ HTTP/1.1\r\nHost: a\r\nHost: b\r\n\r\n",
        b"GET /x HTTP/1.1\r\n\r\n",
        b"CONNECT example.com HTTP/1.1\r\n\r\n",
        b"CONNECT example.com: HTTP/1.1\r\n\r\n",
        b"CONNECT example.com:0 HTTP/1.1\r\n\r\n",
        b"CONNECT example.com:65536 HTTP/1.1\r\n\r\n",
        b"CONNECT example.com:000443 HTTP/1.1\r\n\r\n",
        b"CONNECT example.com:4_43 HTTP/1.1\r\n\r\n",
        b"CONNECT user:pw@example.com:443 HTTP/1.1\r\n\r\n",
        b"GET http://user@example.com/ HTTP/1.1\r\n\r\n",
        b"CONNECT [fe80::1%25eth0]:443 HTTP/1.1\r\n\r\n",
        b"CONNECT [fe80::1%eth0]:443 HTTP/1.1\r\n\r\n",
        b"CONNECT exa%6dple.com:443 HTTP/1.1\r\n\r\n",
        b"CONNECT [::1 :443 HTTP/1.1\r\n\r\n",
        b"CONNECT ::1:443 HTTP/1.1\r\n\r\n",
        b"get\x00 http://e.com/ HTTP/1.1\r\n\r\n",
        b"GET http://e.com/ HTTP/2.0\r\n\r\n",
        b"GET  http://e.com/ HTTP/1.1\r\n\r\n",
        b"GET http://e.com/\x00 HTTP/1.1\r\n\r\n",
        GETH + b"Proxy-Authorization: a\r\nProxy-Authorization: b\r\n\r\n",
        b"GET http://e.com/ HTTP/1.1\r\nA: b\r\n folded\r\n\r\n",
        b"GET http://e.com/ HTTP/1.1\r\nA : b\r\n\r\n",
        b"GET http://e.com/ HTTP/1.1\r\nA/B: b\r\n\r\n",
        b"GET http://e.com/ HTTP/1.1\r\nA\x01B: b\r\n\r\n",
        b"GET http://e.com/ HTTP/1.1\r\nNoColon\r\n\r\n",
        b"GET http://e.com/ HTTP/1.1\r\nA: b\x00c\r\n\r\n",
        b"GET http://e.com/ HTTP/1.1\r\nConnection: Content-Length\r\n\r\n",
        b"GET http://e.com/ HTTP/1.1\r\nConnection: close, host\r\n\r\n",
        b"GET http://e.com/ HTTP/1.1\r\nConnection: transfer-encoding\r\n\r\n",
        # line endings
        b"GET http://e.com/ HTTP/1.1\n\n",
        b"GET http://e.com/ HTTP/1.1\r\nA: b\n\r\n",
        b"GET http://e.com/ HTTP/1.1\r\nA: b\rc\r\n\r\n",
        b"GET http://e.com/ HTTP/1.1\rX\r\n\r\n",
        # values
        b"GET http://e.com/ HTTP/1.1\r\nA: \x01\r\n\r\n",
        b"GET http://e.com/ HTTP/1.1\r\nA: \x1b\r\n\r\n",
        b"GET http://e.com/ HTTP/1.1\r\nA: \x7f\r\n\r\n",
        # numbers
        b"POST http://e.com/ HTTP/1.1\r\nContent-Length: 1_0\r\n\r\n",
        POST + b"Content-Length: \xd9\xa1\xd9\xa0\r\n\r\n",
        b"POST http://e.com/ HTTP/1.1\r\nContent-Length: +5\r\n\r\n",
        b"POST http://e.com/ HTTP/1.1\r\nContent-Length: " + b"1" * 20 + b"\r\n\r\n",
        b"POST http://e.com/ HTTP/1.1\r\nContent-Length: \r\n\r\n",
        # framing
        POST + b"Content-Length: 1\r\nTransfer-Encoding: chunked\r\n\r\n",
        POST + b"Content-Length: 1\r\nContent-Length: 1\r\n\r\n",
        b"POST http://e.com/ HTTP/1.1\r\nContent-Length: 1,1\r\n\r\n",
        b"POST http://e.com/ HTTP/1.1\r\nContent-Length: abc\r\n\r\n",
        b"POST http://e.com/ HTTP/1.1\r\nTransfer-Encoding: gzip, chunked\r\n\r\n",
        b"POST http://e.com/ HTTP/1.1\r\nTransfer-Encoding: gzip\r\n\r\n",
        POST + b"Transfer-Encoding: chunked\r\nTransfer-Encoding: chunked\r\n\r\n",
        b"CONNECT e.com:443 HTTP/1.1\r\nContent-Length: 0\r\n\r\n",
        b"CONNECT e.com:443 HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n",
        # EOF mid-head
        b"GET http://e.com/ HTT",
        b"GET http://e.com/ HTTP/1.1\r\nA: b",
        b"GET http://e.com/ HTTP/1.1\r\nA: b\r\n",
    ],
)
async def test_bad_request(data: bytes) -> None:
    assert await parse(data) == BAD


async def test_content_length_over_tunnel_cap_is_bad() -> None:
    bounds = replace(BOUNDS, max_tunnel_bytes=10)
    ok = await parse(
        b"POST http://e.com/ HTTP/1.1\r\nContent-Length: 10\r\n\r\n", bounds
    )
    assert isinstance(ok, ProxyRequest) and ok.framing == Length(10)
    assert (
        await parse(
            b"POST http://e.com/ HTTP/1.1\r\nContent-Length: 11\r\n\r\n", bounds
        )
        == BAD
    )


async def test_https_absolute_form_is_use_connect() -> None:
    assert await parse(b"GET https://e.com/ HTTP/1.1\r\n\r\n") == RequestRefusal(
        "use_connect", 400
    )


async def test_framing_classification() -> None:
    chunked = await parse(
        b"POST http://e.com/ HTTP/1.1\r\nTransfer-Encoding: Chunked\r\n\r\n"
    )
    assert isinstance(chunked, ProxyRequest) and chunked.framing == Chunked()
    sized = await parse(b"POST http://e.com/ HTTP/1.1\r\nContent-Length: 42\r\n\r\n")
    assert isinstance(sized, ProxyRequest) and sized.framing == Length(42)


async def test_htab_and_high_bytes_in_values_are_accepted() -> None:
    req = await parse(get(b"A: x\ty", b"B: \xe9\xff"))
    assert isinstance(req, ProxyRequest)
    assert ("A", "x\ty") in req.headers
    assert ("B", "\xe9\xff") in req.headers


async def test_eof_before_any_byte_is_no_request() -> None:
    assert await parse(b"") == NoRequest()
