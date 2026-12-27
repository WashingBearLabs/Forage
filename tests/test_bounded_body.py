"""Hermetic bounded decoding tests; no provider, network, or real waits."""

import gzip
import os
import zlib
from collections.abc import AsyncIterator
from unittest.mock import patch

import brotli
import httpx
import pytest
import zstandard

from pipeline import bounded_body
from pipeline.bounded_body import (
    BROTLI_CALL_LIMIT,
    BROTLI_CALL_SLACK,
    HTTPX_ENCODINGS,
    IMPERSONATE_ENCODINGS,
    ZSTD_BLOCK_OUTPUT,
    ZSTD_CALL_SLACK,
    ZSTD_MAGIC,
    ZSTD_MAX_IDLE_CALLS,
    BodyTooLarge,
    MalformedBody,
    UnsupportedEncoding,
    read_bounded_body,
    read_bounded_stream,
)
from tests.fakes import (
    ChunkStream,
    RecordingDecompressor,
    make_response,
    record_brotli_decompressors,
    record_decoded_buffers,
    record_decompressors,
    record_zstd_decompressobjs,
)


@pytest.mark.parametrize("encoding", ["identity", "gzip", "deflate", "raw"])
@pytest.mark.parametrize("chunking", ["whole", "split"])
@pytest.mark.parametrize("extra", [-1, 0, 1])
async def test_simultaneously_live_decoded_buffers_include_accumulation_and_return(
    encoding: str, chunking: str, extra: int
) -> None:
    cap = 1_048_576
    expected = b"x" * (cap + extra)
    raw = (
        expected
        if encoding == "identity"
        else gzip.compress(expected)
        if encoding == "gzip"
        else zlib.compress(
            expected, wbits=-zlib.MAX_WBITS if encoding == "raw" else zlib.MAX_WBITS
        )
    )
    cut = len(raw) // 3
    chunks = [raw] if chunking == "whole" else [raw[:cut], raw[cut:-1], raw[-1:]]
    response = httpx.Response(
        200,
        headers={"content-encoding": "deflate" if encoding == "raw" else encoding},
        stream=ChunkStream(chunks),
    )
    with record_decoded_buffers() as live, record_decompressors() as recording:
        if extra == 1:
            with pytest.raises(BodyTooLarge):
                await read_bounded_body(response, max_bytes=cap)
        else:
            result = await read_bounded_body(response, max_bytes=cap)
            assert isinstance(result, bytes)
            assert result == expected
    # These are simultaneous payloads across frames/owners, not a per-call max.
    assert live.accumulation_peak <= cap + 1
    assert live.return_peak <= cap + 1
    if extra <= 0:
        assert live.accumulation_peak >= len(expected)
        assert live.return_peak == len(expected)
        assert live.returns == 1
    else:
        assert live.returns == 0
    assert recording.largest_output <= cap + 1


@pytest.mark.parametrize("encoding", [None, "identity", " GZip ", "deflate", "raw"])
@pytest.mark.parametrize("length", [0, 99, 100])
async def test_decodable_bodies_through_the_exact_bound(
    encoding: str | None, length: int
) -> None:
    body = b"x" * length
    if encoding == " GZip ":
        raw = gzip.compress(body)
    elif encoding == "deflate":
        raw = zlib.compress(body)
    elif encoding == "raw":
        raw = zlib.compress(body, wbits=-zlib.MAX_WBITS)
    else:
        raw = body
    headers = (
        {"content-encoding": "deflate" if encoding == "raw" else encoding}
        if encoding is not None
        else {}
    )
    response = make_response(content=raw, headers=headers)
    with record_decompressors() as recording:
        assert await read_bounded_body(response, max_bytes=100) == body
    assert recording.largest_output <= 101
    if encoding == "raw":
        assert len(recording.instances) == 2


@pytest.mark.parametrize("shape", ["plain", "gzip-bomb", "final-chunk", "raw-filler"])
async def test_overflow_stops_reading_with_bounded_outputs(shape: str) -> None:
    cap = 1000
    headers: dict[str, str] = {}
    if shape == "plain":
        chunks = [b"x" * cap, b"x"]
    elif shape == "gzip-bomb":
        raw = b"x" * (cap * 64)
        compressed = gzip.compress(raw)
        assert len(raw) >= 64 * len(compressed)
        chunks = [compressed]
        headers["content-encoding"] = "gzip"
    elif shape == "final-chunk":
        compressor = zlib.compressobj(wbits=zlib.MAX_WBITS | 16)
        first = compressor.compress(b"x" * cap) + compressor.flush(zlib.Z_SYNC_FLUSH)
        final = compressor.compress(b"x") + compressor.flush()
        chunks = [first, final]
        headers["content-encoding"] = "gzip"
    else:
        chunks = [b"\x00\x00\x00\xff\xff" * 200] * 4
        headers["content-encoding"] = "deflate"
    stream = ChunkStream([*chunks, b"must-not-be-read"])
    response = httpx.Response(200, headers=headers, stream=stream)
    with record_decompressors() as recording, pytest.raises(BodyTooLarge):
        await read_bounded_body(response, max_bytes=cap)
    assert stream.chunks_yielded == chunks
    assert recording.largest_output <= cap + 1
    assert sum(map(len, stream.chunks_yielded)) <= 4 * cap
    if shape == "raw-filler":
        assert recording.largest_output == 0
        assert len(recording.instances) == 2


async def test_wrapped_deflate_filler_stops_at_the_raw_budget() -> None:
    cap = 1000
    # An incomplete stored block also consumes bytes without producing output.
    raw = b"\x78\x9c" + b"\x00\x00\x00\xff\xff" * 799 + b"\x00\x00\x00"
    assert len(raw) == 4 * cap
    stream = ChunkStream([raw[:2], raw[2:], b"unread"])
    response = httpx.Response(
        200, headers={"content-encoding": "deflate"}, stream=stream
    )
    with record_decompressors() as recording, pytest.raises(BodyTooLarge):
        await read_bounded_body(response, max_bytes=cap)
    assert stream.chunks_yielded == [raw[:2], raw[2:]]
    assert recording.largest_output == 0
    assert sum(map(len, stream.chunks_yielded)) == 4 * cap


@pytest.mark.parametrize("encoding", ["br", "zstd", "unknown-secret", "gzip, br", ""])
async def test_encoding_dispatch_precedes_length_and_read(encoding: str) -> None:
    stream = ChunkStream([b"unread"])
    response = httpx.Response(
        200,
        headers={"content-encoding": encoding, "content-length": "9" * 21},
        stream=stream,
    )
    with pytest.raises(UnsupportedEncoding) as caught:
        await read_bounded_body(response, max_bytes=100)
    assert str(caught.value) == "unsupported_encoding"
    assert not stream.chunks_yielded


@pytest.mark.parametrize(
    "encoding,length",
    [("identity", "101"), ("gzip", "401"), ("identity", "0" * 21), ("gzip", "0" * 21)],
)
async def test_announced_raw_overflow_is_refused_before_read(
    encoding: str, length: str
) -> None:
    stream = ChunkStream([b"unread"])
    response = httpx.Response(
        200,
        headers={"content-encoding": encoding, "content-length": length},
        stream=stream,
    )
    with pytest.raises(BodyTooLarge):
        await read_bounded_body(response, max_bytes=100)
    assert not stream.chunks_yielded


@pytest.mark.parametrize("announced", [False, True])
async def test_compressed_raw_length_above_decoded_cap_is_not_a_rejection(
    announced: bool,
) -> None:
    cap = 100
    # A legal gzip header's optional comment consumes raw bytes, not output.
    compressed = gzip.compress(b"{}")
    raw = (
        compressed[:3]
        + b"\x10"
        + compressed[4:10]
        + b"x" * 180
        + b"\0"
        + compressed[10:]
    )
    assert cap < len(raw) <= 4 * cap
    headers = {"content-encoding": "gzip"}
    if announced:
        headers["content-length"] = str(len(raw))
    assert (
        await read_bounded_body(
            make_response(content=raw, headers=headers), max_bytes=cap
        )
        == b"{}"
    )


@pytest.mark.parametrize("length", ["not-a-number", "-1", "10.5"])
async def test_non_digit_content_length_leaves_the_running_bound(length: str) -> None:
    response = make_response(content=b"xxxx", headers={"content-length": length})
    with pytest.raises(BodyTooLarge):
        await read_bounded_body(response, max_bytes=3)


@pytest.mark.parametrize(
    "encoding,chunks",
    [
        ("gzip", [gzip.compress(b"{}")[:-1]]),
        ("deflate", [b"corrupt"]),
        ("gzip", [gzip.compress(b"{}") + gzip.compress(b"{}")]),
        ("gzip", [gzip.compress(b"{}") + b"trailing"]),
        ("gzip", [gzip.compress(b"{}"), b"trailing"]),
        ("gzip", []),
    ],
)
async def test_exactly_one_complete_member_is_required(
    encoding: str, chunks: list[bytes]
) -> None:
    response = httpx.Response(
        200, headers={"content-encoding": encoding}, stream=ChunkStream(chunks)
    )
    with pytest.raises(MalformedBody):
        await read_bounded_body(response, max_bytes=100)


async def test_corruption_after_deflate_header_fails_both_formats() -> None:
    raw = zlib.compress(b"{}")
    response = httpx.Response(
        200,
        headers={"content-encoding": "deflate"},
        stream=ChunkStream([raw[:2], b"corrupt"]),
    )
    with record_decompressors() as recording, pytest.raises(MalformedBody):
        await read_bounded_body(response, max_bytes=100)
    assert len(recording.instances) == 2


@pytest.mark.parametrize("split", [*range(1, 14), None])
async def test_raw_deflate_with_a_valid_zlib_header(split: int | None) -> None:
    raw = bytes.fromhex("780100feff20010200fdff7b7d")
    chunks = (
        [raw[:split], raw[split:]]
        if split is not None
        else [raw[index : index + 1] for index in range(len(raw))]
    )
    stream = ChunkStream(chunks)
    response = httpx.Response(
        200, headers={"content-encoding": "deflate"}, stream=stream
    )
    with record_decompressors() as recording:
        assert await read_bounded_body(response, max_bytes=4) == b" {}"
    assert len(recording.instances) == 2
    assert recording.largest_output <= 5
    assert sum(map(len, stream.chunks_yielded)) == len(raw) <= 16


@pytest.mark.parametrize("chunk_size", [1, 2, 7, 256, 4096])
@pytest.mark.parametrize("overflow", [False, True])
async def test_raw_deflate_retry_discards_speculative_wrapped_output(
    chunk_size: int, overflow: bool
) -> None:
    # The wrapped interpretation emits bytes before rejecting this stored block.
    length = 2561
    raw = (
        b"\x78"
        + length.to_bytes(2, "little")
        + (65535 - length).to_bytes(2, "little")
        + b" " * length
        + bytes.fromhex("010200fdff7b7d")
    )
    expected = b" " * length + b"{}"
    cap = len(expected) - int(overflow)
    chunks = [
        raw[index : index + chunk_size] for index in range(0, len(raw), chunk_size)
    ]
    stream = ChunkStream([*chunks, b"unread"] if overflow else chunks)
    response = httpx.Response(
        200, headers={"content-encoding": "deflate"}, stream=stream
    )
    with record_decompressors() as recording, record_decoded_buffers() as live:
        if overflow:
            with pytest.raises(BodyTooLarge):
                await read_bounded_body(response, max_bytes=cap)
        else:
            assert await read_bounded_body(response, max_bytes=cap) == expected
    assert len(recording.instances) == 2
    assert recording.largest_output <= cap + 1
    assert live.accumulation_peak <= cap + 1
    assert live.return_peak == (0 if overflow else len(expected))
    assert stream.chunks_yielded == chunks
    assert sum(map(len, stream.chunks_yielded)) <= 4 * cap


@pytest.mark.parametrize("chunk_size", [1, 2, 4096])
async def test_raw_deflate_retries_when_wrapped_eof_is_missing(
    chunk_size: int,
) -> None:
    length = 2561
    expected = b" " * (length - 2) + b"{}"
    raw = (
        b"\x78"
        + length.to_bytes(2, "little")
        + (65535 - length).to_bytes(2, "little")
        + expected
        + b"\x03\x00"
    )
    probe = zlib.decompressobj()
    probe.decompress(raw, length + 10)
    assert not probe.eof
    stream = ChunkStream(
        [raw[index : index + chunk_size] for index in range(0, len(raw), chunk_size)]
    )
    response = httpx.Response(
        200, headers={"content-encoding": "deflate"}, stream=stream
    )
    with record_decompressors() as recording, record_decoded_buffers() as live:
        assert await read_bounded_body(response, max_bytes=length + 10) == expected
    assert len(recording.instances) == 2
    assert recording.largest_output <= length + 11
    assert live.accumulation_peak <= length + 11
    assert live.return_peak == len(expected)
    assert response.num_bytes_downloaded == len(raw) <= 4 * (length + 10)


@pytest.mark.parametrize("chunk_size", [1, 2, 4096])
@pytest.mark.parametrize("shape", ["truncated", "trailing", "second-member"])
async def test_raw_deflate_retry_still_requires_exactly_one_member(
    chunk_size: int, shape: str
) -> None:
    raw = bytes.fromhex("780100feff20010200fdff7b7d")
    raw = (
        raw[:-1]
        if shape == "truncated"
        else raw + b"trailing"
        if shape == "trailing"
        else raw + zlib.compress(b"{}", wbits=-zlib.MAX_WBITS)
    )
    response = httpx.Response(
        200,
        headers={"content-encoding": "deflate"},
        stream=ChunkStream(
            [
                raw[index : index + chunk_size]
                for index in range(0, len(raw), chunk_size)
            ]
        ),
    )
    with record_decompressors() as recording, pytest.raises(MalformedBody):
        await read_bounded_body(response, max_bytes=100)
    assert len(recording.instances) == 2
    assert recording.largest_output <= 101


@pytest.mark.parametrize("wbits", [zlib.MAX_WBITS, -zlib.MAX_WBITS])
async def test_deflate_header_split_across_single_byte_chunks(wbits: int) -> None:
    raw = zlib.compress(b"{}", wbits=wbits)
    response = httpx.Response(
        200,
        headers={"content-encoding": "deflate"},
        stream=ChunkStream([raw[index : index + 1] for index in range(len(raw))]),
    )
    with record_decompressors() as recording:
        assert await read_bounded_body(response, max_bytes=100) == b"{}"
    assert len(recording.instances) == (2 if wbits < 0 else 1)
    assert recording.largest_output <= 101


async def test_no_progress_tail_cannot_spin() -> None:
    class StalledDecompressor(RecordingDecompressor):
        def decompress(self, data: bytes, max_length: int = 0) -> bytes:
            self.tail = data
            return b""

        @property
        def unconsumed_tail(self) -> bytes:
            return self.tail

    response = make_response(content=b"x", headers={"content-encoding": "gzip"})
    with (
        patch("pipeline.bounded_body._decompressobj", new=StalledDecompressor),
        pytest.raises(MalformedBody),
    ):
        await read_bounded_body(response, max_bytes=100)


@pytest.mark.parametrize(
    "error,token",
    [
        (BodyTooLarge, "body_too_large"),
        (UnsupportedEncoding, "unsupported_encoding"),
        (MalformedBody, "malformed_body"),
    ],
)
def test_exception_messages_are_fixed(error: type[Exception], token: str) -> None:
    assert str(error()) == token
    assert "attacker-header-value" not in str(error())


def test_accepted_encoding_sets() -> None:
    assert {"identity", "gzip", "deflate"} == HTTPX_ENCODINGS
    assert {"identity", "gzip", "deflate", "br", "zstd"} == IMPERSONATE_ENCODINGS


def _encode(body: bytes, encoding: str | None) -> bytes:
    if encoding == "gzip":
        return gzip.compress(body)
    if encoding == "deflate":
        return zlib.compress(body)
    return body


async def _read_stream(
    raw: bytes,
    *,
    encoding: str | None,
    content_length: str | None = None,
    max_bytes: int = 100,
    accepted: frozenset[str] = HTTPX_ENCODINGS,
    pulled: list[bytes] | None = None,
    chunk_size: int = 7,
) -> bytes:
    """Drive the core from a bare async generator: no httpx response involved."""

    async def chunks() -> AsyncIterator[bytes]:
        for start in range(0, len(raw), chunk_size):
            chunk = raw[start : start + chunk_size]
            if pulled is not None:
                pulled.append(chunk)
            yield chunk

    return await read_bounded_stream(
        chunks(),
        content_encoding=encoding,
        content_length=content_length,
        max_bytes=max_bytes,
        accepted_encodings=accepted,
    )


@pytest.mark.parametrize("encoding", [None, "identity", "gzip", "deflate"])
async def test_stream_accepts_the_exact_cap_and_refuses_one_byte_over(
    encoding: str | None,
) -> None:
    body = b"x" * 100
    assert await _read_stream(_encode(body, encoding), encoding=encoding) == body
    with pytest.raises(BodyTooLarge):
        await _read_stream(_encode(body + b"x", encoding), encoding=encoding)


@pytest.mark.parametrize(
    "encoding,length", [(None, "101"), ("gzip", "401"), ("deflate", "401")]
)
async def test_stream_refuses_an_announced_overflow_before_any_chunk(
    encoding: str | None, length: str
) -> None:
    pulled: list[bytes] = []
    with pytest.raises(BodyTooLarge):
        await _read_stream(
            _encode(b"{}", encoding),
            encoding=encoding,
            content_length=length,
            pulled=pulled,
        )
    assert not pulled


@pytest.mark.parametrize("encoding", ["gzip", "deflate"])
@pytest.mark.parametrize("shape", ["truncated", "trailing"])
async def test_stream_requires_exactly_one_complete_member(
    encoding: str, shape: str
) -> None:
    raw = _encode(b"{}", encoding)
    raw = raw[:-1] if shape == "truncated" else raw + b"trailing"
    with pytest.raises(MalformedBody):
        await _read_stream(raw, encoding=encoding)


@pytest.mark.parametrize(
    "encoding,accepted",
    [
        ("br", HTTPX_ENCODINGS),
        ("zstd", HTTPX_ENCODINGS),
        ("gzip", frozenset({"identity"})),
        ("gzip, br", HTTPX_ENCODINGS),
        ("gzip, br", IMPERSONATE_ENCODINGS),
        ("", HTTPX_ENCODINGS),
    ],
)
async def test_stream_refuses_an_encoding_the_caller_did_not_name(
    encoding: str, accepted: frozenset[str]
) -> None:
    pulled: list[bytes] = []
    with pytest.raises(UnsupportedEncoding):
        await _read_stream(b"{}", encoding=encoding, accepted=accepted, pulled=pulled)
    assert not pulled


def test_decoding_libraries_import_and_factories_build() -> None:
    import brotli
    import zstandard

    assert isinstance(bounded_body._brotli_decompressor(), brotli.Decompressor)
    assert isinstance(
        bounded_body._zstd_decompressobj(),
        type(zstandard.ZstdDecompressor().decompressobj()),
    )


_BR = IMPERSONATE_ENCODINGS


async def _read_br(raw: bytes, *, max_bytes: int = 100, chunk_size: int = 7) -> bytes:
    return await _read_stream(
        raw,
        encoding="br",
        accepted=_BR,
        max_bytes=max_bytes,
        chunk_size=chunk_size,
    )


async def test_brotli_accepts_the_exact_cap_and_refuses_one_byte_over() -> None:
    body = b"x" * 100
    assert await _read_br(brotli.compress(body)) == body
    with pytest.raises(BodyTooLarge):
        await _read_br(brotli.compress(body + b"x"))


async def test_brotli_bomb_is_refused_with_bounded_calls() -> None:
    cap = 1_048_576
    raw = brotli.compress(b"\0" * (64 * 1024 * 1024))
    assert len(raw) <= 4 * cap
    assert 1000 * len(raw) <= 64 * 1024 * 1024
    with record_brotli_decompressors() as recording, pytest.raises(BodyTooLarge):
        await _read_br(raw, max_bytes=cap, chunk_size=16 * 1024)
    assert recording.largest_output <= BROTLI_CALL_LIMIT + BROTLI_CALL_SLACK


@pytest.mark.parametrize("shape", ["truncated", "trailing", "empty"])
async def test_brotli_requires_exactly_one_complete_stream(shape: str) -> None:
    raw = brotli.compress(b"{}" * 20)
    raw = {"truncated": raw[:-1], "trailing": raw + b"trailing", "empty": b""}[shape]
    with pytest.raises(MalformedBody):
        await _read_br(raw)


async def test_brotli_garbage_is_malformed() -> None:
    # Fixed bytes, not os.urandom: a random prefix occasionally parses as the
    # start of a valid brotli stream, which made this fail ~6% of runs.
    with pytest.raises(MalformedBody):
        await _read_br(b"\xff" * 128)


async def test_brotli_reaching_the_cap_with_input_pending_is_too_large() -> None:
    raw = brotli.compress(b"a" * 5000)
    with pytest.raises(BodyTooLarge):
        await _read_br(raw, max_bytes=100, chunk_size=1)


async def test_brotli_one_byte_chunks_decode_completely() -> None:
    body = bytes(range(256)) * 4
    assert await _read_br(brotli.compress(body), max_bytes=2000, chunk_size=7) == body


@pytest.mark.parametrize("chunk_size", [4096, 16384, 65536])
async def test_brotli_large_high_ratio_page_decodes_across_chunks(
    chunk_size: int,
) -> None:
    unit = os.urandom(512) + b"<p>forage</p>" * 200
    body = (unit * (6 * 1024 * 1024 // len(unit) + 1))[: 6 * 1024 * 1024 + 123]
    raw = brotli.compress(body)
    assert len(body) >= 6 * 1024 * 1024
    assert len(body) >= 20 * len(raw)
    assert await _read_br(raw, max_bytes=len(body), chunk_size=chunk_size) == body


async def test_brotli_encoding_header_is_padded_and_case_insensitive() -> None:
    body = b"hello"
    result = await _read_stream(
        brotli.compress(body), encoding=" BR ", accepted=_BR, max_bytes=100
    )
    assert result == body


@pytest.mark.parametrize("extra", [0, 1])
async def test_brotli_live_buffers_stay_within_the_slack_bound(extra: int) -> None:
    cap = 1_048_576
    body = b"x" * (cap + extra)
    raw = brotli.compress(body)
    with record_decoded_buffers() as live:
        if extra:
            with pytest.raises(BodyTooLarge):
                await _read_br(raw, max_bytes=cap, chunk_size=4096)
        else:
            assert await _read_br(raw, max_bytes=cap, chunk_size=4096) == body
    assert live.accumulation_peak <= cap + 1 + BROTLI_CALL_SLACK
    assert live.return_peak <= cap + 1 + BROTLI_CALL_SLACK


_ZSTD = IMPERSONATE_ENCODINGS
_MIB = 1024 * 1024


def _zstd(data: bytes, level: int = 3, window_log: int | None = None) -> bytes:
    if window_log is None:
        return zstandard.ZstdCompressor(level=level).compress(data)
    params = zstandard.ZstdCompressionParameters(
        compression_level=level, window_log=window_log
    )
    return zstandard.ZstdCompressor(compression_params=params).compress(data)


async def _read_zstd(
    raw: bytes,
    *,
    max_bytes: int = 100,
    chunk_size: int = 7,
    encoding: str = "zstd",
) -> bytes:
    return await _read_stream(
        raw,
        encoding=encoding,
        accepted=_ZSTD,
        max_bytes=max_bytes,
        chunk_size=chunk_size,
    )


def _zstd_block_header(*, last: bool, block_type: int, size: int) -> bytes:
    return (int(last) | block_type << 1 | size << 3).to_bytes(3, "little")


def _zstd_padded_frame(cap: int, padding: int) -> bytes:
    """Fill the cap with RLE blocks, then add error-free zero-output padding.

    Header: no content size, not single-segment, 1 MiB window. Each non-last RLE
    block is 4 raw bytes for 128 KiB of output; an empty non-last raw block is
    3 bytes of header and no output at all.
    """
    block = ZSTD_BLOCK_OUTPUT
    assert cap % block == 0
    frame = ZSTD_MAGIC + b"\x00\x50"
    frame += (_zstd_block_header(last=False, block_type=1, size=block) + b"\0") * (
        cap // block
    )
    empty = _zstd_block_header(last=False, block_type=0, size=0)
    return frame + empty * (padding // len(empty))


async def test_zstd_accepts_the_exact_cap_and_refuses_one_byte_over() -> None:
    body = b"x" * 100
    assert await _read_zstd(_zstd(body)) == body
    with pytest.raises(BodyTooLarge):
        await _read_zstd(_zstd(body + b"x"))


async def test_zstd_bomb_is_refused_with_bounded_calls() -> None:
    cap = _MIB
    raw = _zstd(b"\0" * (64 * _MIB), window_log=21)
    assert zstandard.get_frame_parameters(raw).window_size <= 2 * _MIB
    assert 1000 * len(raw) <= 64 * _MIB
    with record_zstd_decompressobjs() as recording, pytest.raises(BodyTooLarge):
        await _read_zstd(raw, max_bytes=cap, chunk_size=16 * 1024)
    assert recording.largest_output <= (cap + 1) // 2 + ZSTD_CALL_SLACK


@pytest.mark.parametrize(
    "shape", ["truncated", "second_frame", "trailing_junk", "empty", "empty_frame"]
)
@pytest.mark.parametrize("chunk_size", [1, 7, 4096])
async def test_zstd_requires_exactly_one_complete_nonempty_frame(
    shape: str, chunk_size: int
) -> None:
    frame = _zstd(b"{}" * 20)
    raw = {
        "truncated": frame[:-1],
        "second_frame": frame + frame,
        "trailing_junk": frame + b"trailing",
        "empty": b"",
        "empty_frame": _zstd(b""),
    }[shape]
    with pytest.raises(MalformedBody):
        await _read_zstd(raw, chunk_size=chunk_size)


async def test_zstd_garbage_is_malformed() -> None:
    with pytest.raises(MalformedBody):
        await _read_zstd(b"\xff" * 128)
    with pytest.raises(MalformedBody):
        await _read_zstd(ZSTD_MAGIC + b"\xff" * 64)


async def test_zstd_window_over_8_mib_is_malformed_and_exactly_8_mib_decodes() -> None:
    body = b"\0" * (17 * _MIB)
    big = _zstd(body, window_log=24)
    assert zstandard.get_frame_parameters(big).window_size == 16 * _MIB
    with pytest.raises(MalformedBody):
        await _read_zstd(big, max_bytes=20 * _MIB, chunk_size=64 * 1024)

    exact_body = b"\0" * (9 * _MIB)
    exact = _zstd(exact_body, window_log=23)
    assert zstandard.get_frame_parameters(exact).window_size == 8 * _MIB
    result = await _read_zstd(exact, max_bytes=9 * _MIB, chunk_size=64 * 1024)
    assert result == exact_body


async def test_zstd_encoding_header_is_padded_and_case_insensitive() -> None:
    assert await _read_zstd(_zstd(b"hello"), encoding=" ZSTD ") == b"hello"


@pytest.mark.parametrize("chunk_size", [1, 3, 5, 4096])
@pytest.mark.parametrize("shape", ["leading", "only"])
async def test_zstd_skippable_frames_are_malformed(shape: str, chunk_size: int) -> None:
    skippable = b"\x50\x2a\x4d\x18" + (4).to_bytes(4, "little") + b"abcd"
    raw = skippable + _zstd(b"hello") if shape == "leading" else skippable
    with pytest.raises(MalformedBody):
        await _read_zstd(raw, chunk_size=chunk_size)


async def test_zstd_consumption_is_by_offset_not_by_reslicing() -> None:
    """Structural, not wall-clock: every slice handed to the decoder is a
    zero-copy view, and the slices partition the input exactly once (re-slicing
    would copy, and re-feeding would push the total past the input length)."""
    body = os.urandom(10 * _MIB)
    raw = _zstd(body, level=1)
    with record_zstd_decompressobjs() as recording:
        result = await _read_zstd(raw, max_bytes=10 * _MIB, chunk_size=64 * 1024)
    assert result == body
    (decoder,) = recording.instances
    assert decoder.input_views == decoder.calls
    assert sum(decoder.input_sizes) == len(raw)


async def test_zstd_zero_output_padding_is_refused_by_the_idle_guard() -> None:
    cap = 256 * 1024
    raw = _zstd_padded_frame(cap, 4 * cap)
    # The fixture is a well-formed prefix: it fills the cap, then only empty blocks.
    with record_zstd_decompressobjs() as recording, pytest.raises(MalformedBody):
        await _read_zstd(raw, max_bytes=cap, chunk_size=64 * 1024)
    # Structural, not wall-clock: the guard trips after its idle budget, long
    # before the padding is consumed.
    (decoder,) = recording.instances
    idle_tail = 0
    for size in reversed(decoder.output_sizes):
        if size:
            break
        idle_tail += 1
    assert idle_tail == ZSTD_MAX_IDLE_CALLS
    assert sum(decoder.input_sizes) < len(raw)


async def test_zstd_zero_output_fixture_is_only_refused_because_of_the_guard() -> None:
    cap = 256 * 1024
    raw = _zstd_padded_frame(cap, 4 * cap)
    # Control: without the guard the same input is not malformed to the library;
    # it runs to the raw cap and is refused as too large instead.
    with (
        patch.object(bounded_body, "ZSTD_MAX_IDLE_CALLS", 10**9),
        pytest.raises(BodyTooLarge),
    ):
        await _read_zstd(raw[: 4 * cap], max_bytes=cap, chunk_size=64 * 1024)


async def test_zstd_one_byte_chunks_decode_and_a_separate_extra_chunk_is_refused() -> (
    None
):
    body = bytes(range(256)) * 4
    frame = _zstd(body)
    assert await _read_zstd(frame, max_bytes=2000, chunk_size=1) == body
    with pytest.raises(MalformedBody):
        await _read_zstd(frame + b"x", max_bytes=2000, chunk_size=len(frame))


async def test_zstd_reaching_the_cap_with_input_pending_is_too_large() -> None:
    raw = _zstd(b"a" * 5000)
    with pytest.raises(BodyTooLarge):
        await _read_zstd(raw, max_bytes=100, chunk_size=1)


@pytest.mark.parametrize("extra", [0, 1])
async def test_zstd_live_buffers_stay_within_the_slack_bound(extra: int) -> None:
    cap = _MIB
    body = b"x" * (cap + extra)
    raw = _zstd(body)
    with record_decoded_buffers() as live:
        if extra:
            with pytest.raises(BodyTooLarge):
                await _read_zstd(raw, max_bytes=cap, chunk_size=4096)
        else:
            assert await _read_zstd(raw, max_bytes=cap, chunk_size=4096) == body
    assert live.accumulation_peak <= cap + 1 + ZSTD_CALL_SLACK
    assert live.return_peak <= cap + 1 + ZSTD_CALL_SLACK
