"""CDP-over-pipe bridge for the browser container (throwaway spike).

Spec 1's US-009 run recorded ``fail:cdp-loopback:readable``: a page fetched the
loopback DevTools port and drove the browser. With ``--remote-debugging-pipe``
Chromium reads CDP commands on fd 3 and writes replies on fd 4 (NUL-delimited
JSON) and opens **no** DevTools port. This module holds that pipe and serves
one WebSocket client on the control side only: the control-interface IP in
topology A (``FORAGE_SPIKE_CDP_BIND``), ``cdp.sock`` in topology B. Nothing in
the browser's namespace listens on loopback.

It speaks just enough HTTP for ``connect_over_cdp``: ``GET /json/version``
returns a ``webSocketDebuggerUrl`` built from the request's ``Host`` header,
and ``GET /devtools/browser`` with an ``Upgrade: websocket`` header is the
WebSocket. One client at a time: the pipe is one CDP channel, and a second
client would see the first one's message ids, so it gets a 503.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import os
import struct
import threading

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
WS_PATH = "/devtools/browser"
MAX_HEADER_BYTES = 16384
MAX_MESSAGE_BYTES = 256 * 1024 * 1024


class FrameError(Exception):
    """A malformed or oversized WebSocket frame."""


def accept_key(client_key: str) -> str:
    """RFC 6455 ``Sec-WebSocket-Accept`` for one ``Sec-WebSocket-Key``."""
    digest = hashlib.sha1((client_key.strip() + WS_GUID).encode()).digest()
    return base64.b64encode(digest).decode()


def parse_request(head: bytes) -> tuple[str, str, dict[str, str]]:
    """``(method, path, lower-cased headers)`` from an HTTP request head."""
    lines = head.decode("latin-1").split("\r\n")
    parts = lines[0].split(" ")
    if len(parts) != 3:
        raise FrameError("bad request line")
    headers: dict[str, str] = {}
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if sep:
            headers[name.strip().lower()] = value.strip()
    return parts[0], parts[1], headers


def version_body(host: str) -> bytes:
    """The ``/json/version`` body: only the field ``connect_over_cdp`` reads."""
    return json.dumps(
        {"Browser": "pipe-bridge", "webSocketDebuggerUrl": f"ws://{host}{WS_PATH}"}
    ).encode()


def encode_frame(payload: bytes, opcode: int = 1) -> bytes:
    """One unmasked, final server frame."""
    head = bytes([0x80 | opcode])
    n = len(payload)
    if n < 126:
        head += bytes([n])
    elif n < 65536:
        head += bytes([126]) + struct.pack("!H", n)
    else:
        head += bytes([127]) + struct.pack("!Q", n)
    return head + payload


async def read_frame(reader: asyncio.StreamReader) -> tuple[bool, int, bytes]:
    """``(fin, opcode, unmasked payload)`` of one client frame."""
    b0, b1 = await reader.readexactly(2)
    n = b1 & 0x7F
    if n == 126:
        (n,) = struct.unpack("!H", await reader.readexactly(2))
    elif n == 127:
        (n,) = struct.unpack("!Q", await reader.readexactly(8))
    if n > MAX_MESSAGE_BYTES:
        raise FrameError("frame too large")
    mask = await reader.readexactly(4) if b1 & 0x80 else b""
    data = await reader.readexactly(n)
    if mask:
        data = bytes(c ^ mask[i % 4] for i, c in enumerate(data))
    return bool(b0 & 0x80), b0 & 0x0F, data


def write_all(fd: int, data: bytes) -> None:
    """``os.write`` until every byte is in the pipe (pipes write partially)."""
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


def split_messages(buffer: bytes) -> tuple[list[bytes], bytes]:
    """Complete NUL-terminated pipe messages, and the unterminated remainder."""
    *done, rest = buffer.split(b"\0")
    return done, rest


class PipeBridge:
    """Bridges Chromium's CDP pipe (write fd, read fd) to one WebSocket client."""

    def __init__(self, to_browser: int, from_browser: int) -> None:
        self._to_browser = to_browser
        self._from_browser = from_browser
        self._client: asyncio.StreamWriter | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self.browser_gone = asyncio.Event()

    def _deliver(self, message: bytes) -> None:
        if self._client is not None:
            self._client.write(encode_frame(message))

    def _reader_thread(self) -> None:
        loop = self._loop
        assert loop is not None
        rest = b""
        while chunk := os.read(self._from_browser, 65536):
            done, rest = split_messages(rest + chunk)
            for message in done:
                loop.call_soon_threadsafe(self._deliver, message)
        loop.call_soon_threadsafe(self.browser_gone.set)

    async def handle(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        try:
            head = await r.readuntil(b"\r\n\r\n")
            if len(head) > MAX_HEADER_BYTES:
                return
            method, path, headers = parse_request(head[:-4])
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, FrameError):
            w.close()
            return
        host = headers.get("host", "")
        if method == "GET" and path.rstrip("/") == "/json/version":
            body = version_body(host)
            w.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                + body
            )
            await w.drain()
            w.close()
            return
        if (
            path != WS_PATH
            or headers.get("upgrade", "").lower() != "websocket"
            or "sec-websocket-key" not in headers
        ):
            w.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
            w.close()
            return
        if self._client is not None:
            w.write(b"HTTP/1.1 503 Busy\r\nContent-Length: 0\r\n\r\n")
            w.close()
            return
        w.write(
            b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
            b"Connection: Upgrade\r\nSec-WebSocket-Accept: "
            + accept_key(headers["sec-websocket-key"]).encode()
            + b"\r\n\r\n"
        )
        self._client = w
        try:
            await self._pump(r, w)
        finally:
            self._client = None
            with contextlib.suppress(Exception):
                w.close()

    async def _pump(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        parts: list[bytes] = []
        with contextlib.suppress(
            asyncio.IncompleteReadError, ConnectionError, FrameError
        ):
            while True:
                fin, opcode, data = await read_frame(r)
                if opcode == 8:
                    w.write(encode_frame(b"", 8))
                    return
                if opcode == 9:
                    w.write(encode_frame(data, 10))
                    continue
                if opcode in (0, 1, 2):
                    parts.append(data)
                    if fin:
                        write_all(self._to_browser, b"".join(parts) + b"\0")
                        parts = []

    def start_reader(self) -> None:
        self._loop = asyncio.get_running_loop()
        threading.Thread(target=self._reader_thread, daemon=True).start()
