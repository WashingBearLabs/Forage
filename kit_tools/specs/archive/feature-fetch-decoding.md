<!-- Template Version: 2.6.0 -->
---
feature: fetch-decoding
status: completed
session_ready: true
depends_on: []
vision_ref: "T2.2 — Forage hardening (bounded decoding for every fetched byte)"
type: epic-child
size: M
epic: forage-tls-impersonation
epic_seq: 1
epic_final: false
created: 2026-12-01
updated: 2026-12-26
completed: 2026-12-26
---

# Feature Spec: Fetch Decoding — One Bounded Decoder, Per-Caller Encodings, Brotli and zstd

## Overview

`pipeline/bounded_body.py` is Forage's decompression-bomb defence. `read_bounded_body` reads an
`httpx.Response`'s raw chunks and decodes gzip and deflate itself. It bounds three things:

- every decompress call's *output*;
- the accumulated decoded total, `max_bytes`;
- the raw input, `4 × max_bytes`.

Anything else raises `UnsupportedEncoding`. Three callers use it: `fetch_url` (which pins
`Accept-Encoding: gzip, deflate`) and the Brave and SearXNG providers (which request `identity`).

The impersonating transport (spec 2) must send Chrome's `Accept-Encoding: gzip, deflate, br,
zstd`, or its HTTP fingerprint stops matching Chrome. libcurl has no decoded-size cap, so spec 2
turns libcurl's decoding off and hands Forage the compressed bytes. This spec gets the decoder
ready:

1. **A decoding core that takes raw chunks from any source plus a per-caller set of accepted
   encodings.** `read_bounded_body` becomes a thin wrapper that keeps passing the current set
   (identity, gzip, deflate). Every current caller is therefore byte-identical, including the
   tests that use `br` as their "unsupported" example.
2. **Brotli and zstd decoders under the same bounds**, each built from behaviour measured during
   validation (see Research Findings), plus RFC 9659's 8 MiB zstd window cap.

Only a caller that passes the larger set (spec 2's impersonating transport) ever decodes Brotli
or zstd.

## Goals

- `read_bounded_stream` is the one place fetched bytes are decoded. It accepts only the encodings
  its caller names.
- With the current set, every existing caller's behaviour and every existing test are unchanged.
- With Brotli or zstd accepted, a compressed body cannot make Forage keep more than `max_bytes` of
  decoded output or `4 × max_bytes` of raw input. Simultaneously live decoded bytes stay at or
  below `max_bytes + 1 + slack`, where slack is one decompress call's library granularity
  (`BROTLI_CALL_SLACK` / `ZSTD_CALL_SLACK`, 128 KiB). A zstd frame cannot demand a window over
  8 MiB.

## User Stories

### US-001: Source-agnostic core with per-caller accepted encodings

**Priority:** P1

**Description:** As the maintainer, I want the bounded decoder to accept raw chunks from any
transport, with the caller naming the encodings it accepts, so that the curl transport can reuse
it and no current caller's behaviour moves.

**Independent Test:** The whole existing `tests/test_bounded_body.py` and `tests/test_fakes.py`
pass unchanged, and new tests drive the core with an async generator and plain header values.

**Implementation Hints:**
- Add `async def read_bounded_stream(chunks: AsyncIterator[bytes], *, content_encoding: str |
  None, content_length: str | None, max_bytes: int, accepted_encodings: frozenset[str]) -> bytes`
  in `pipeline/bounded_body.py`. Add two module constants:
  - `HTTPX_ENCODINGS = frozenset({"identity", "gzip", "deflate"})`;
  - `IMPERSONATE_ENCODINGS = HTTPX_ENCODINGS | {"br", "zstd"}`.

  An encoding outside `accepted_encodings` raises `UnsupportedEncoding` exactly as today.
- **`read_bounded_body` must be a plain `def`**, not `async def`, that returns
  `read_bounded_stream(response.aiter_raw(), content_encoding=…, content_length=…, max_bytes=…,
  accepted_encodings=HTTPX_ENCODINGS)` without awaiting it, typed `-> Coroutine[Any, Any, bytes]`.
  Validation prototyped the `async def … return await` variant, and it fails 16 cases of
  `test_simultaneously_live_decoded_buffers_include_accumulation_and_return`: the tracer in
  `tests/fakes.py` counts every coroutine frame that returns bytes. The plain-`def` variant
  passed `test_bounded_body.py`, `test_stage5_url_audit.py` and `test_brave_provider.py`.
- **The lift is a move, not a rewrite.** `tests/fakes.py` couples to internals:
  - `record_decompressors()` patches `pipeline.bounded_body._decompressobj`;
  - `record_decoded_buffers()` checks `isinstance(..., _BoundedDecoder)`;
  - the tracer reads the frame locals `body`, `output`, `decoder`, `error` and `result` by name.

  Keep `_decompressobj` and `_BoundedDecoder` as module-level names and keep those local names in
  the lifted core.
- Preserve exactly:
  - encoding normalisation (missing header is `identity`; `strip().lower()`);
  - the announced-length check (`len > 20`, or a decimal over the limit);
  - `raw_limit = 4 * max_bytes`;
  - the deflate replay retry (wrapped, then raw, at most once);
  - the incomplete-stream refusal;
  - the order in which errors are raised.
- The wrapper does no validation of its own, so the existing error order holds
  (`tests/test_search_providers.py:993`).
- The three callers (`stage5_url_audit.py:24`, `search_providers/brave.py:47`,
  `search_providers/searxng.py:35`) keep calling `read_bounded_body`. None changes in this story.
- A stacked encoding (`gzip, br`) stays `UnsupportedEncoding` under any accepted set.
- None of these files is a `_REVISION_SOURCES` member. Confirm with `derive_sanitizer_revision()`
  before and after.

**Acceptance Criteria:**
- [x] `read_bounded_stream` exists with the signature above, holds all decoding logic, and is
      called by a plain-`def` `read_bounded_body` that passes `HTTPX_ENCODINGS`
- [x] `HTTPX_ENCODINGS` and `IMPERSONATE_ENCODINGS` exist with exactly the members above
- [x] `tests/test_bounded_body.py`, `tests/test_fakes.py`, `tests/test_stage5_url_audit.py`,
      `tests/test_brave_provider.py`, `tests/test_search_providers.py` and
      `tests/test_provider_transport.py` pass with no edits to existing test bodies (new tests may
      be appended to those files)
- [x] New tests drive `read_bounded_stream` with an async generator for identity, gzip and
      deflate. They cover exact-cap acceptance, refusal one byte over, an oversized announced
      length (refused before any chunk is read), a truncated stream and trailing data
- [x] A new test pins that `br` passed to `read_bounded_stream` with `HTTPX_ENCODINGS` raises
      `UnsupportedEncoding`
- [x] `sanitizer_revision` is unchanged (measured, stated in Implementation Notes)
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` passes with zero errors

### US-002: Add the Brotli and zstd dependencies

**Priority:** P1

**Description:** As the maintainer, I want the two decoding libraries pinned, typed and
lock-checked, so that the decoder stories build on a verified base.

**Independent Test:** The lock resolves both packages for every platform the lock already
covers, both import, pyright is clean, and the dependency-lock test passes.

**Implementation Hints:**
- **Owner approved adding these dependencies in this run (2026-12-25).**
- Follow the `idna` precedent in `pyproject.toml`: direct dependencies, each with an inline
  reason.
  - `brotli>=1.2.1`: released 2026-10-22, and the first version validation measured
    (`Decompressor.process(output_buffer_limit=…)`, `can_accept_more_data()`, `is_finished()`).
  - `zstandard>=0.25.0`: 2025-09-14, the version measured, with `max_window_size` and a
    `decompressobj` reporting `eof` and `unused_data`.
- Run `uv lock`; `tests/test_dependency_lock.py` gates the edit. Confirm the lock lists wheels
  for linux x86_64 and aarch64 with manylinux tags at or below the base image's glibc
  (Debian bookworm, 2.36), plus the macOS arm64 dev platform. Record the image size delta.
- Python 3.12 has no standard-library zstd (`compression.zstd` arrived in 3.14).
- Brotli ships no type information: add `typings/brotli/__init__.pyi`, declaring only the
  symbols used, and a row in `typings/README.md`'s table. zstandard ships its own types.
  Type-ignore comments are disabled repo-wide.
- An import test is enough here: the image installs from the same lock (`uv sync --locked`), and
  spec 4's in-image smoke exercises both decoders on the built image. Prefer wheel-only
  resolution for both; record if either would fall back to an sdist.
- Installing both packages turns on httpx's built-in `br`/`zstd` decoding process-wide, and its
  default `Accept-Encoding` grows to match. Forage's three clients pin their header, so Forage's
  paths are unaffected. Rewrite the whole comment above `stage5_url_audit._ACCEPT_ENCODING` in this
  story: the pin is now deliberate per caller, independent of what is installed. The existing test
  at `tests/test_stage5_url_audit.py:813` stays green; rename it
  `test_accept_encoding_is_pinned_to_advertised_set`.
- **Test seams for US-003 and US-004:** add module-level factories `_brotli_decompressor()` and
  `_zstd_decompressobj()` in `bounded_body.py` (the analogue of `_decompressobj`). Add recording
  proxies for them in `tests/fakes.py`, recording each call's output length, and widen
  `record_decoded_buffers()` from `_BoundedDecoder` to a shared base `_BufferedDecoder` that owns
  the `body` `BytesIO`, which `_BoundedDecoder` and both new decoders subclass. The base also
  declares `finish()` (completeness: zlib `eof` with no unconsumed tail, Brotli `is_finished()`,
  zstd `eof` with nothing after), so the lifted core never reads `decoder.decoder.eof` directly.
  Keep the traced local names (`body`, `output`, `result`).

**Acceptance Criteria:**
- [x] `brotli>=1.2.1` and `zstandard>=0.25.0` are direct dependencies with inline reasons
- [x] `uv.lock` resolves both for linux x86_64 and aarch64 (manylinux, glibc ≤ 2.36) and macOS
      arm64, and `tests/test_dependency_lock.py` passes
- [x] `typings/brotli/__init__.pyi` declares only the symbols used, with a `typings/README.md`
      row; `uv run pyright` is clean
- [x] A test imports both modules
- [x] The `_ACCEPT_ENCODING` comment is rewritten and the existing test renamed; `uv run pytest`
      stays green
- [x] `_brotli_decompressor`, `_zstd_decompressobj` and `_BufferedDecoder` exist; `tests/fakes.py`
      has recording proxies for both factories and `record_decoded_buffers` recognises the base
      class
- [x] Implementation Notes record the image size delta
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass

### US-003: Brotli decoding under the three bounds

**Priority:** P1

**Description:** As the operator, I want Brotli responses decoded under the same bounds as gzip,
so that a browser-shaped `Accept-Encoding` cannot reintroduce a decompression bomb.

**Independent Test:** Synthetic Brotli bombs and edge streams, built in-test, are refused or
accepted at exactly the stated bounds, with the largest single call's output asserted.

**Implementation Hints:**
- **`output_buffer_limit` is a soft limit** (measured on brotli 1.2.1):
  - a limit of 1, 100 or 4096 still returned 32,752 bytes per call;
  - 65,536 returned 98,272;
  - 1 MiB returned about 2 MiB;
  - `0` means unlimited.

  So the design must be:
  - pass `limit = max(1, min(remaining + 1, 64 KiB))`, never 0;
  - **after every call, check the accumulated total**: that check is authoritative, and anything
    past `max_bytes` raises `BodyTooLarge` before the output is kept;
  - treat one call's possible overshoot as a library-granularity constant, `BROTLI_CALL_SLACK`
    (128 KiB), and test the largest single output against `limit + BROTLI_CALL_SLACK`.
- **Drain after every chunk, not only at the end.** On brotli 1.2.1, once a call hits the output
  limit, `can_accept_more_data()` is false, and passing *new input* then raises `brotli.error`
  (two reviewers in round 2 measured real pages failing: a 6 MB page compressed about 20× failed
  after 4–50 chunks). The library's documented rule: after a call, keep calling
  `process(b"", output_buffer_limit=…)` until it returns no output and `can_accept_more_data()` is
  true, with the total check after each call. Only then feed the next chunk. After the last chunk,
  drain the same way. Draining per chunk also keeps compressed input from piling up in native
  memory.
- **Completeness:** a truncated stream is silent in Brotli. At the end, `is_finished()` must be
  true or the body is `MalformedBody`. Trailing data raises `brotli.error`, which maps to
  `MalformedBody`. Any `brotli.error` maps to `MalformedBody`.
- When the raw limit is reached before the stream finishes, the body is refused, as gzip's is.
- Give the Brotli decoder a `body` `BytesIO` attribute and register it with
  `record_decoded_buffers` (extend its `isinstance` check), so the existing accumulation-bound
  tests apply. **Do not use `tracemalloc` as the memory proof**: it cannot see the C decoder's
  ring buffer (Brotli's window is up to 16 MiB by format). Document that native window memory is
  bounded by the format and incurred once per fetch, and fetches are single-flight
  (`fetch_concurrency: 1`).
- Build every fixture in-test with `brotli.compress`; commit no binaries.

**Acceptance Criteria:**
- [x] `read_bounded_stream` decodes `br` when `"br"` is in `accepted_encodings`, using the
      limit, authoritative total check, drain loop and `is_finished()` rule above
- [x] Tests: an exact-cap body is accepted; one byte over raises `BodyTooLarge`; a bomb (decoded
      ≥ 1000 × raw, raw ≤ `4 × max_bytes`) raises `BodyTooLarge`, with the largest single call's
      output at most `limit + BROTLI_CALL_SLACK` (recorded via the fakes pattern)
- [x] Tests: a truncated stream, trailing data and an empty (zero-byte) body each raise
      `MalformedBody`; a stream reaching the cap with input still pending raises `BodyTooLarge`
- [x] Tests: a stream fed in 7-byte chunks decodes completely, and a body of at least 6 MiB
      decoded, compressed at least 20× (the test asserts the ratio as a precondition, since a
      low-ratio fixture does not reproduce the failure), decodes completely when fed in 4 KiB,
      16 KiB and 64 KiB chunks (the per-chunk drain)
- [x] The live-buffer test bound for Brotli is `max_bytes + 1 + BROTLI_CALL_SLACK`
- [x] ` BR ` (padded, mixed case) decodes
- [x] Implementation Notes record the measured per-call overshoot and the native-window statement
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` passes with zero errors

### US-004: zstd decoding with an 8 MiB window cap

**Priority:** P1

**Description:** As the operator, I want zstd responses decoded under the same bounds, with
RFC 9659's window cap, so that zstd cannot be used for a bomb or a memory demand.

**Independent Test:** Synthetic zstd bombs, truncated, multi-frame and over-window frames, built
in-test, each get the specified verdict, with the largest single call's output asserted.

**Implementation Hints:**
- **Use `zstandard.ZstdDecompressor(max_window_size=8 * 1024 * 1024).decompressobj()`**, not
  `stream_reader`. On zstandard 0.25.0, validation measured that `stream_reader`:
  - with `read_across_frames=False`, still decoded a second concatenated frame;
  - on a frame cut short, returned `b''` with no error;
  - raised only on junk after a frame.

  `decompressobj` reports `eof` and `unused_data` correctly.
- **`decompressobj().decompress` has no output limit**: in one measurement, 2 KB of bomb produced
  65 MB in a single call. Bound each call by **bounding its input slice**:
  - a zstd block yields at most 128 KiB of output and needs at least about 4 input bytes (an RLE
    block);
  - so feed `slice = 4 * max(1, (remaining // 2) // 131072)` bytes per call, which halves the
    budget as the zlib path does. python-zstandard joins its output chunks inside the call, so
    `remaining` instead of `remaining // 2` measured a peak of about 2× the cap. One call's output is
    then at most about `remaining // 2 + 128 KiB`;
  - **consume the pending buffer by offset** (a `memoryview` and an index), never by re-slicing
    `bytes`. On a 10 MiB incompressible body that is about 195,000 calls: 0.075 s by offset, 5.76 s
    with quadratic re-slicing, which a hostile server could trigger on demand;
  - check the accumulated total after every call (authoritative), and keep `ZSTD_CALL_SLACK =
    128 KiB` as the tested per-call bound.

  Input arrives in chunks. `decompressobj` consumes all input it is given, so the only state
  carried across chunks is the first 4 bytes, for the magic check. **Gather those 4 bytes across
  chunks before checking**: a short first chunk must neither be refused nor let a split skippable
  frame through. Within a chunk, walk it by
  offset in slices. Raw total stays under `4 × max_bytes`.
- **Bound the CPU of zero-output input.** Near the cap (under 256 KiB of budget) the slice floor is
  4 bytes. A hostile frame can fill the cap and then send zero-output padding up to the raw cap:
  round 3 measured 10.5 million calls and 5.5 s of event-loop CPU. Refuse with `MalformedBody`
  after `ZSTD_MAX_IDLE_CALLS = 65536` consecutive calls that return no output. A legitimate final
  128 KiB compressed block at 4-byte slices needs at most about 32,768 such calls.
- **The body must start with the zstd frame magic** (`28 B5 2F FD`). A leading skippable frame,
  or a body of skippable frames only, is `MalformedBody`; `decompressobj` would otherwise accept
  one silently. A frame that decodes to zero bytes is also `MalformedBody` (an empty body).
- **Exactly one frame.** After `eof` becomes true, any remaining or further raw bytes (`unused_data`
  or later chunks) are `MalformedBody`; this refuses a second frame and trailing data. At the end,
  `eof` must be true or the body is `MalformedBody` (truncation). RFC 8878 allows several frames;
  refusing them is a deliberate limitation, recorded in Decisions.
- **Every `zstandard.ZstdError` maps to `MalformedBody`.** That includes the window case: the
  library signals it only by message text ("Frame requires too much memory…"). A frame declaring
  exactly 8 MiB decodes.
- **Window fixture recipe:** small content compressed with `window_log=24` produces a
  single-segment frame identical to `window_log=23`, which never declares a large window. Use
  content larger than the window (over 16 MiB of compressible bytes for `window_log=24`), and
  assert the declared window with `zstandard.get_frame_parameters(frame).window_size` before
  asserting the decoder's verdict. The exact-8 MiB acceptance test needs a cap of at least 9 MiB.
  A single-segment frame whose content exceeds 8 MiB is refused too (its window equals its size):
  RFC-allowed, recorded in Decisions as a limitation. Build the bomb fixture with a window of at most 2 MiB, so it
  hits the decoded cap rather than the window cap.
- Raw limit reached before `eof`: refused, as for gzip.
- Memory proof: the same `body`-attribute and `record_decoded_buffers` pattern as US-003, not
  `tracemalloc`. State that native window memory is at most 8 MiB per fetch.

**Acceptance Criteria:**
- [x] `read_bounded_stream` decodes `zstd` when `"zstd"` is in `accepted_encodings`, using
      `decompressobj` with the 8 MiB `max_window_size`, slice-bounded input and an authoritative
      total check
- [x] Tests: an exact-cap body is accepted; one byte over raises `BodyTooLarge`; a bomb (decoded
      ≥ 1000 × raw) raises `BodyTooLarge`, with the largest single call's output at most
      `remaining + ZSTD_CALL_SLACK`
- [x] Tests: a truncated frame, a second concatenated frame, trailing junk and an empty body each
      raise `MalformedBody`
- [x] Tests: a frame whose header declares a window over 8 MiB (asserted via
      `get_frame_parameters`) raises `MalformedBody`; a frame declaring exactly 8 MiB decodes
- [x] ` ZSTD ` (padded, mixed case) decodes
- [x] A leading skippable frame and a skippable-only body raise `MalformedBody`
- [x] Consumption is offset-based: a 10 MiB incompressible zstd body decodes in under 1 s (test)
- [x] A frame filling the cap and then zero-output padding up to the raw cap is refused with
      `MalformedBody` in under 0.5 s (`ZSTD_MAX_IDLE_CALLS`)
- [x] The largest single call's output is `<= remaining // 2 + ZSTD_CALL_SLACK` (the tight bound,
      so a regression to full-remaining slices fails; `<=` because the refusing call meets it with
      equality)
- [x] A valid frame fed in 1-byte chunks decodes; a complete frame followed by a separate extra
      chunk raises `MalformedBody`
- [x] The live-buffer test bound for zstd is `max_bytes + 1 + ZSTD_CALL_SLACK`
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` passes with zero errors

### Story-level housekeeping (done in US-004)

- `kit_tools/docs/GOTCHAS.md`: reconcile the existing decompression entry (about line 271) and add
  one for Brotli/zstd: soft Brotli limit with per-chunk drain, slice-bounded and offset-consumed
  zstd, exactly one frame starting with the magic, error mapping, per-caller accepted set, and the
  process-wide httpx `br`/`zstd` note.
- `kit_tools/arch/CODE_ARCH.md` (about line 531) says the module accepts only identity, gzip and
  deflate: update it to describe per-caller accepted encodings.

## Edge Cases

- Missing `Content-Encoding` is identity (US-001, unchanged).
- `br` or `zstd` from a server, sent to an httpx-path caller, raises `UnsupportedEncoding`,
  unchanged (US-001).
- `Content-Length` on a compressed body is checked against the raw limit (US-001, unchanged).
- A zero-byte compressed body is `MalformedBody` (US-003, US-004).
- A multi-frame zstd body is refused (US-004, a recorded limitation).

## Out of Scope

- Advertising `br`/`zstd` from the httpx transport or the providers.
- Stacked encodings.
- Multi-frame zstd.

## Assumptions

- `max_bytes` decoded and `4 × max_bytes` raw stay the right bounds for the new encodings.
- Real servers using zstd keep within RFC 9659's 8 MiB window and send one frame.

## Technical Considerations

- No contract change and no `sanitizer_revision` rotation.
- Native decoder memory (Brotli ≤ 16 MiB, zstd ≤ 8 MiB) sits outside Python's view and is bounded
  by format and cap, once per single-flight fetch.

## Related Documentation

- `pipeline/bounded_body.py`, `tests/test_bounded_body.py`, `tests/fakes.py`
- `kit_tools/docs/GOTCHAS.md`
- Epic wrapper: `epic-forage-tls-impersonation.md`

## Implementation Notes

### US-001

- `sanitizer_revision` is unchanged: measured `d9e4be3f…` before and after, under default,
  `config.yaml` and `bench/config.yaml`. No hashed source moved.
- `read_bounded_stream` has decoders for gzip and deflate only. Until US-003 and US-004 add theirs,
  `br` or `zstd` under `IMPERSONATE_ENCODINGS` falls into the zlib path; no caller passes that set.

### US-002

- Locked `brotli 1.2.1` and `zstandard 0.26.0` (`>=0.25.0` floor). Both have cp312 wheels for
  linux x86_64 and aarch64 (`manylinux2014`/`manylinux_2_17`, glibc 2.17 ≤ bookworm's 2.36) and for
  macOS arm64 (brotli `universal2`, zstandard `macosx_11_0_arm64`). Neither falls back to an sdist.
- Image size delta (wheel sizes from the lock; installed size not measured on a built image):
  brotli x86_64 1.42 MB / aarch64 1.40 MB; zstandard x86_64 5.57 MB / aarch64 5.07 MB. About
  7 MB per architecture.
- `zstandard.ZstdDecompressionObj` exists only in the `.pyi`, not at runtime; the factory's
  annotation is a string. `new_zstd_decompressobj()` builds a fresh `ZstdDecompressor` per call
  (one decompression context each) with `max_window_size=8 MiB`; `_zstd_decompressobj` aliases it,
  because pyright flags an unused private function. `_brotli_decompressor` aliases `brotli.Decompressor`.
- `_BufferedDecoder` owns `body` and declares `feed`, `complete` and `finish`; the lifted core now
  reads `decoder.complete` instead of `decoder.decoder.eof`. `sanitizer_revision` is unchanged
  (`bounded_body.py` is not a hashed source).

### US-003

- `_BrotliDecoder` (subclass of `_BufferedDecoder`, owns `body`) is dispatched for `br`; each call
  passes `limit = max(1, min(remaining + 1, 64 KiB))`, the accumulated total is checked after every
  call, and the decoder is drained with `process(b"")` after each chunk before the next is fed.
  Completeness is `is_finished()`; any `brotli.error` is `MalformedBody`.
- Measured per-call overshoot on brotli 1.2.1: limit 1 returns 32,752 bytes; limit 64 KiB returns
  98,272 (34,736 over); limit 1 MiB returns 2,064,288. With the 64 KiB limit used here the largest
  call is 98,272, well inside `BROTLI_CALL_SLACK` (128 KiB) over the limit.
- Native window memory (up to 16 MiB by format) is bounded by the format and incurred once per
  fetch; fetches are single-flight (`fetch_concurrency: 1`). Not proven by `tracemalloc`, which
  cannot see it; the `body` buffer is covered by `record_decoded_buffers`.
- `sanitizer_revision` unchanged (`bounded_body.py` is not a hashed source).

### US-004

- `_ZstdDecoder` uses `decompressobj` with input slices of `4 * max(1, (remaining // 2) // 128 KiB)`
  bytes, walked by `memoryview` offset; magic gathered across chunks; `ZSTD_MAX_IDLE_CALLS = 65536`.
- Native window memory is at most 8 MiB per fetch (`ZSTD_MAX_WINDOW`); the `body` buffer is
  covered by `record_decoded_buffers` (bound `max_bytes + 1 + ZSTD_CALL_SLACK`).
- The zero-output fixture is a frame header (no content size, 1 MiB window), non-last RLE blocks
  totalling the cap, then repeated empty non-last raw blocks (3-byte header, type 0, size 0), which
  the library accepts without error. A control patches `ZSTD_MAX_IDLE_CALLS` huge and shows the same
  input then reaches the raw cap (`BodyTooLarge`), proving the guard is what refuses it.
- Deliberate limitations: multi-frame bodies, and a single-segment frame whose content exceeds
  8 MiB (its window equals its size), are refused.
- `sanitizer_revision` unchanged (`bounded_body.py` is not a hashed source).

## Refinement Notes

### Research Findings

**Decision:** Decode in Forage, not in libcurl.
**Rationale:** libcurl and curl_cffi expose no decoded-size cap (landscape research 2026-12-01).
Decoding in Forage also keeps libcurl's bundled Brotli off the path.

**Decision:** Each caller declares the encodings it accepts.
**Rationale:** Validation round 1 (2026-12-01) found that a global `br`/`zstd` acceptance changes
`/search` and `/retrieve` outcomes (SearXNG's 422 reason ending `unsupported_encoding`) and breaks
about ten tests that use `br` as the unsupported example. A per-caller set keeps every current
caller byte-identical.

**Decision:** Brotli: a soft limit, an authoritative total check, a drain loop and `is_finished()`.
zstd: `decompressobj` with input-slice bounding and `eof`/`unused_data` checks.
**Rationale:** Measured on brotli 1.2.1 and zstandard 0.25.0 by three reviewers (numbers in the
hints). `stream_reader` cannot detect truncation or a second frame. `tracemalloc` cannot see
native window memory.

**Decision:** 8 MiB zstd window (RFC 9659); one frame only.

**Decision (round 3):** keep `zstandard` with half-budget slicing plus `ZSTD_MAX_IDLE_CALLS`.
**Alternatives considered:** `backports.zstd` (the Python 3.14 `compression.zstd` API for 3.12)
offers `decompress(data, max_length)`, which would let zstd reuse the zlib loop. Round 3 measured
645 calls and 0.088 s on the padding attack, and an exact 1,000-byte call. Deferred: it is a
dependency no round validated, and its lock and frame behaviour would need re-measuring. Worth
revisiting if zstd decoding shows up in profiles.

### Scope Adjustments

- Round 1 split the old US-002 into dependencies (US-002), Brotli (US-003) and zstd (US-004).

### Decisions Made

- Every library error maps to `MalformedBody`.
- No change to any `Accept-Encoding`.

## Clarifications

### Session 2026-12-01

- Q: Keep Forage's decoder for the impersonating transport, or let libcurl decode? → A: Keep
  Forage's; turn libcurl decoding off; add Brotli and zstd here (owner accepted 2026-12-01).
- Validation round 1 (2026-12-01): per-caller accepted encodings; measured decoder mechanisms;
  story split.
- Validation round 2 (2026-12-01): Brotli drains after every chunk; zstd slices from half the
  budget and consumes by offset; magic and skippable-frame rule; live-buffer bound stated; test
  seams named; CODE_ARCH and GOTCHAS reconciled.
