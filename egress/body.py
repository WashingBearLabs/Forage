"""Request-body forwarders for plain HTTP: the body is framed exactly.

A forwarder is the client-to-upstream half of a framed ``pump()``. It reads the
client's body, re-frames it, and passes every upstream byte through the pump's
``send`` (which counts the byte cap and the idle clock). It never writes the
upstream half-close, and after the body ends it reads one more client byte: any
byte at all is a second request, ends the connection as ``bad_request`` and is
never forwarded.

Chunked bodies are parsed, not copied. Each chunk is re-emitted with a clean
size line (extensions dropped), and trailers are read and **discarded**, so no
trailer field can carry a header past the head's dropped-header list.

Nothing here logs, and no exception text leaves the module.
"""

from __future__ import annotations

import asyncio
import re
from typing import Final, Literal

from egress.bounds import Bounds
from egress.pump import BodyDone, BodyForwarder, Send
from egress.request import Chunked, Framing, Length

MAX_SIZE_LINE: Final = 1024
_CHUNK: Final = 65536
_SIZE_RE: Final = re.compile(rb"[0-9A-Fa-f]{1,16}")
_CRLF: Final = b"\r\n"
_ZERO_CHUNK: Final = b"0\r\n\r\n"


class BadFraming(Exception):  # noqa: N818 - a signal for a closed token
    """The client's chunked framing is malformed."""


async def _line(reader: asyncio.StreamReader, limit: int) -> bytes:
    """One CRLF-terminated line of at most ``limit`` bytes, terminator removed.

    A truncated stream raises ``ConnectionResetError`` (the client is gone);
    anything else wrong with the line raises ``BadFraming``.
    """
    try:
        line = await reader.readuntil(b"\n")
    except (asyncio.LimitOverrunError, ValueError):
        raise BadFraming from None
    except asyncio.IncompleteReadError:
        raise ConnectionResetError from None
    if not line.endswith(_CRLF) or len(line) - 2 > limit:
        raise BadFraming
    content = line[:-2]
    if b"\r" in content or b"\n" in content:
        raise BadFraming
    return content


async def read_chunk_size(reader: asyncio.StreamReader) -> int:
    """Read one chunk-size line and return the size; extensions are dropped."""
    line = await _line(reader, MAX_SIZE_LINE)
    size = line.partition(b";")[0]
    if not _SIZE_RE.fullmatch(size):
        raise BadFraming
    return int(size, 16)


async def _discard_trailers(reader: asyncio.StreamReader, bounds: Bounds) -> None:
    """Read the trailer block through its blank line and drop it."""
    total = 0
    lines = 0
    while True:
        line = await _line(reader, bounds.max_header_bytes)
        total += len(line) + 2
        if total > bounds.max_header_bytes:
            raise BadFraming
        if not line:
            return
        lines += 1
        if lines > bounds.max_header_lines:
            raise BadFraming


async def _forward_exactly(
    reader: asyncio.StreamReader, send: Send, count: int, prefix: bytes = b""
) -> None:
    """Forward ``count`` bytes; ``prefix`` rides with the first piece."""
    remaining = count
    while remaining > 0:
        data = await reader.read(min(remaining, _CHUNK))
        if not data:
            raise ConnectionResetError
        remaining -= len(data)
        await send(prefix + data)
        prefix = b""


async def _no_further_bytes(
    reader: asyncio.StreamReader,
) -> Literal["bad_request"] | None:
    """One request per connection: a byte after the body is never forwarded."""
    data = await reader.read(1)
    return "bad_request" if data else None


def body_forwarder(
    framing: Framing, bounds: Bounds, first_size: int | None = None
) -> BodyForwarder:
    """Build the forwarder for ``framing``.

    ``first_size`` is a first chunk-size the caller already read and validated
    (so a malformed one could be refused before anything reached upstream).
    """

    async def forward(
        reader: asyncio.StreamReader, send: Send, body_done: BodyDone
    ) -> Literal["bad_request"] | None:
        try:
            if isinstance(framing, Length):
                await _forward_exactly(reader, send, framing.n)
            elif isinstance(framing, Chunked):
                await _forward_chunked(reader, send, bounds, first_size)
        except BadFraming:
            return "bad_request"
        body_done()
        return await _no_further_bytes(reader)

    return forward


async def _forward_chunked(
    reader: asyncio.StreamReader, send: Send, bounds: Bounds, first_size: int | None
) -> None:
    size = first_size
    while True:
        if size is None:
            size = await read_chunk_size(reader)
        if size == 0:
            await _discard_trailers(reader, bounds)
            await send(_ZERO_CHUNK)
            return
        await _forward_exactly(reader, send, size, prefix=f"{size:x}\r\n".encode())
        try:
            terminator = await reader.readexactly(2)
        except asyncio.IncompleteReadError:
            raise ConnectionResetError from None
        if terminator != _CRLF:
            raise BadFraming
        await send(_CRLF)
        size = None
