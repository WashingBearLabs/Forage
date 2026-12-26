"""Raw and decoded byte bounds for one HTTP response, without library decoding."""

import zlib
from collections.abc import AsyncIterator, Coroutine
from io import BytesIO
from typing import Any

import brotli
import httpx
import zstandard

_decompressobj = zlib.decompressobj

# RFC 9659: a zstd decoder for ``Content-Encoding: zstd`` must accept windows up
# to 8 MiB, and a compliant encoder never exceeds it.
ZSTD_MAX_WINDOW = 8 * 1024 * 1024


# Brotli's ``output_buffer_limit`` is soft: brotli 1.2.1 returned 32,752 bytes for
# limits of 1, 100 and 4096, 98,272 for 64 KiB, and about 2 MiB for 1 MiB. The
# accumulated-total check after every call is the authoritative bound; this is the
# library-granularity allowance a single call may exceed its limit by.
BROTLI_CALL_SLACK = 128 * 1024
BROTLI_CALL_LIMIT = 64 * 1024

# zstd: one block yields at most 128 KiB and needs at least ~4 input bytes, so a
# bounded input slice bounds a call's output. The tested per-call bound is
# ``remaining // 2 + ZSTD_CALL_SLACK``; the accumulated check is authoritative.
ZSTD_CALL_SLACK = 128 * 1024
ZSTD_BLOCK_OUTPUT = 128 * 1024
ZSTD_MIN_BLOCK_INPUT = 4

# Compressed bytes allowed per decoded byte of the cap: a compressed body may
# carry up to this many times ``max_bytes`` on the wire before it is refused.
# Shared with the impersonate transport's libcurl MAXFILESIZE so the two raw
# caps cannot drift apart.
RAW_BODY_CAP_FACTOR = 4
ZSTD_MAX_IDLE_CALLS = 65536
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"

# Seams for the Brotli and zstd decoders, as ``_decompressobj`` is for zlib.
_brotli_decompressor = brotli.Decompressor


def new_zstd_decompressobj() -> "zstandard.ZstdDecompressionObj":
    """A fresh zstd decoder capped at RFC 9659's 8 MiB window.

    Fresh each time: a ``ZstdDecompressor`` owns one decompression context, so
    two concurrent fetches must not share one.
    """
    return zstandard.ZstdDecompressor(max_window_size=ZSTD_MAX_WINDOW).decompressobj()


_zstd_decompressobj = new_zstd_decompressobj


# The content encodings a caller may name as acceptable. A caller gets only what
# it passes, whatever decoding libraries happen to be installed.
HTTPX_ENCODINGS = frozenset({"identity", "gzip", "deflate"})
IMPERSONATE_ENCODINGS = HTTPX_ENCODINGS | {"br", "zstd"}


class BodyTooLargeError(Exception):
    """The response exceeded its raw or decoded byte budget."""

    def __init__(self) -> None:
        super().__init__("body_too_large")


class UnsupportedEncodingError(Exception):
    """This build cannot decode the response's content encoding."""

    def __init__(self) -> None:
        super().__init__("unsupported_encoding")


class MalformedBodyError(Exception):
    """The response is not exactly one complete compressed stream."""

    def __init__(self) -> None:
        super().__init__("malformed_body")


# Public seam names; class names retain the repository's required Error suffix.
BodyTooLarge = BodyTooLargeError
UnsupportedEncoding = UnsupportedEncodingError
MalformedBody = MalformedBodyError


class _BufferedDecoder:
    """Owns the decoded payload; subclasses decode into ``body`` under the cap."""

    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max_bytes
        self.body = BytesIO()

    def feed(self, data: bytes | bytearray) -> None:
        raise NotImplementedError

    @property
    def complete(self) -> bool:
        """Whether the input so far is exactly one finished compressed stream."""
        raise NotImplementedError

    def finish(self) -> None:
        if not self.complete:
            raise MalformedBody()


class _BoundedDecoder(_BufferedDecoder):
    def __init__(self, wbits: int, max_bytes: int) -> None:
        super().__init__(max_bytes)
        self.decoder = _decompressobj(wbits)

    @property
    def complete(self) -> bool:
        return self.decoder.eof and not self.decoder.unconsumed_tail

    def feed(self, data: bytes | bytearray) -> None:
        if self.decoder.eof:
            raise MalformedBody()
        while data:
            try:
                # Budget BOTH the accumulated payload and the temporary output
                # while write copies it. Zero means unlimited to zlib, so keep
                # one overflow-detection byte even at the exact cap.
                output = self.decoder.decompress(
                    data,
                    max_length=max(1, (self.max_bytes + 1 - self.body.tell()) // 2),
                )
            except zlib.error:
                raise MalformedBody() from None
            has_output = bool(output)
            try:
                if self.body.tell() + len(output) > self.max_bytes:
                    raise BodyTooLarge()
                self.body.write(output)
            finally:
                # A retry's exception traceback must not retain this output,
                # nor may the next decompress overlap the previous output.
                del output
            if self.decoder.unused_data:
                raise MalformedBody()
            tail = self.decoder.unconsumed_tail
            if not has_output and len(tail) == len(data):
                raise MalformedBody()
            data = tail


class _BrotliDecoder(_BufferedDecoder):
    """Brotli under the decoded cap.

    Native window memory (up to 16 MiB by format) is bounded by the format and
    incurred once per fetch; fetches are single-flight (``fetch_concurrency: 1``).
    """

    def __init__(self, max_bytes: int) -> None:
        super().__init__(max_bytes)
        self.decoder = _brotli_decompressor()

    @property
    def complete(self) -> bool:
        # A truncated Brotli stream is silent; only is_finished() proves the end.
        return self.decoder.is_finished()

    def _call(self, data: bytes) -> int:
        limit = max(1, min(self.max_bytes + 1 - self.body.tell(), BROTLI_CALL_LIMIT))
        try:
            output = self.decoder.process(data, output_buffer_limit=limit)
        except brotli.error:
            raise MalformedBody() from None
        size = len(output)
        try:
            # The limit is soft, so this accumulated check is the real bound.
            if self.body.tell() + size > self.max_bytes:
                raise BodyTooLarge()
            self.body.write(output)
        finally:
            del output
        return size

    def feed(self, data: bytes | bytearray) -> None:
        if self.decoder.is_finished():
            raise MalformedBody()
        produced = self._call(bytes(data))
        # Drain before any new input: after a limited call the decoder refuses
        # input until it has been called with none and returned nothing.
        while not self.decoder.is_finished():
            if not produced:
                if self.decoder.can_accept_more_data():
                    return
                raise MalformedBody()
            produced = self._call(b"")


class _ZstdDecoder(_BufferedDecoder):
    """Exactly one zstd frame under the decoded cap, via ``decompressobj``.

    ``decompressobj().decompress`` has no output limit, so each call gets a
    bounded input slice, walked by offset (re-slicing bytes is quadratic and a
    hostile server could trigger it). Native window memory is at most 8 MiB
    per fetch (``ZSTD_MAX_WINDOW``).
    """

    def __init__(self, max_bytes: int) -> None:
        super().__init__(max_bytes)
        self.decoder = _zstd_decompressobj()
        self.head = bytearray()
        self.idle = 0

    @property
    def complete(self) -> bool:
        return self.decoder.eof and self.body.tell() > 0

    def feed(self, data: bytes | bytearray) -> None:
        if self.decoder.eof:
            raise MalformedBody()
        view = memoryview(data)
        if len(self.head) < len(ZSTD_MAGIC):
            take = len(ZSTD_MAGIC) - len(self.head)
            self.head.extend(view[:take])
            view = view[take:]
            if len(self.head) < len(ZSTD_MAGIC):
                return  # gather the magic across chunks before judging it
            if bytes(self.head) != ZSTD_MAGIC:
                raise MalformedBody()
            self._run(memoryview(bytes(self.head)))
        if view:
            self._run(view)

    def _run(self, view: memoryview) -> None:
        index = 0
        while index < len(view):
            remaining = self.max_bytes + 1 - self.body.tell()
            step = ZSTD_MIN_BLOCK_INPUT * max(1, (remaining // 2) // ZSTD_BLOCK_OUTPUT)
            piece = view[index : index + step]
            index += len(piece)
            try:
                output = self.decoder.decompress(piece)
            except zstandard.ZstdError:
                raise MalformedBody() from None
            size = len(output)
            try:
                if self.body.tell() + size > self.max_bytes:
                    raise BodyTooLarge()
                self.body.write(output)
            finally:
                del output
            if self.decoder.eof:
                if self.decoder.unused_data or index < len(view):
                    raise MalformedBody()
                return
            if size:
                self.idle = 0
            else:
                self.idle += 1
                if self.idle >= ZSTD_MAX_IDLE_CALLS:
                    raise MalformedBody()


def read_bounded_body(
    response: httpx.Response, *, max_bytes: int
) -> Coroutine[Any, Any, bytes]:
    """Read one httpx response's raw chunks through :func:`read_bounded_stream`.

    Deliberately a plain ``def`` handing back the core's coroutine: a second
    ``async`` frame would hold the decoded bytes once more on the way out.
    """
    return read_bounded_stream(
        response.aiter_raw(),
        content_encoding=response.headers.get("content-encoding"),
        content_length=response.headers.get("content-length"),
        max_bytes=max_bytes,
        accepted_encodings=HTTPX_ENCODINGS,
    )


async def read_bounded_stream(
    chunks: AsyncIterator[bytes],
    *,
    content_encoding: str | None,
    content_length: str | None,
    max_bytes: int,
    accepted_encodings: frozenset[str],
) -> bytes:
    """Bound decoded output and raw input, including deflate's replay history.

    ``chunks`` are the body as it came off the wire, still compressed. The two
    header values are passed as received, ``None`` when the header is absent.
    """
    encoding = "identity" if content_encoding is None else content_encoding
    encoding = encoding.strip().lower()
    if encoding not in accepted_encodings:
        raise UnsupportedEncoding()

    compressed = encoding != "identity"
    raw_limit = RAW_BODY_CAP_FACTOR * max_bytes
    announced_limit = raw_limit if compressed else max_bytes
    if content_length is not None and (
        len(content_length) > 20
        or (content_length.isdecimal() and int(content_length) > announced_limit)
    ):
        raise BodyTooLarge()

    decoder: _BufferedDecoder | None = None
    if encoding == "br":
        decoder = _BrotliDecoder(max_bytes)
    elif encoding == "zstd":
        decoder = _ZstdDecoder(max_bytes)
    elif compressed:
        decoder = _BoundedDecoder(
            zlib.MAX_WBITS | 16 if encoding == "gzip" else zlib.MAX_WBITS, max_bytes
        )
    # Raw deflate can share a valid zlib header and fail the wrapped interpretation
    # only after emitting output. Keep a raw-budget-bounded replay until it is
    # validated, rather than letting transport chunk boundaries choose the format.
    replay = bytearray() if encoding == "deflate" else None
    wrapped_overflow = False
    raw_total = 0
    body = BytesIO()
    async for chunk in chunks:
        raw_total += len(chunk)
        if raw_total > raw_limit:
            raise BodyTooLarge()
        if decoder is None:
            if body.tell() + len(chunk) > max_bytes:
                raise BodyTooLarge()
            body.write(chunk)
            continue
        if replay is not None:
            replay.extend(chunk)
        try:
            decoder.feed(chunk)
        except (MalformedBody, BodyTooLarge) as error:
            if replay is None:
                if wrapped_overflow:
                    raise BodyTooLarge() from None
                raise
            # Even overflow can belong to the wrong interpretation. Retry once,
            # under the same output cap, without keeping its speculative output.
            wrapped_overflow = isinstance(error, BodyTooLarge)
            decoder.body.close()
            decoder = _BoundedDecoder(-zlib.MAX_WBITS, max_bytes)
            try:
                decoder.feed(replay)
            except MalformedBody:
                if wrapped_overflow:
                    raise BodyTooLarge() from None
                raise
            replay = None

        # An incomplete stream has spent its entire raw budget. Do not wait for
        # another chunk from a zero-output trickler just to discover an overrun.
        if raw_total == raw_limit and not decoder.complete:
            if replay is not None:
                decoder.body.close()
                decoder = _BoundedDecoder(-zlib.MAX_WBITS, max_bytes)
                try:
                    decoder.feed(replay)
                except MalformedBody:
                    raise BodyTooLarge() from None
                replay = None
            if not decoder.complete:
                raise BodyTooLarge()

    if decoder is not None:
        try:
            decoder.finish()
        except MalformedBody:
            if replay is None:
                if wrapped_overflow:
                    raise BodyTooLarge() from None
                raise
            decoder.body.close()
            decoder = _BoundedDecoder(-zlib.MAX_WBITS, max_bytes)
            decoder.feed(replay)
            decoder.finish()
        # CPython's BytesIO hands out its backing bytes without a second full
        # payload allocation. Do not export a buffer view or write after this.
        return decoder.body.getvalue()
    return body.getvalue()
