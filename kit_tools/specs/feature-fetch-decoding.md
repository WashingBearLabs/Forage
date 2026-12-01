<!-- Template Version: 2.6.0 -->
---
feature: fetch-decoding
status: active
session_ready: true
depends_on: []
vision_ref: "T2.2 — Forage hardening (bounded decoding for every fetched byte)"
type: epic-child
size: M
epic: forage-tls-impersonation
epic_seq: 1
epic_final: false
created: 2026-12-01
updated: 2026-12-01
---

# Feature Spec: Fetch Decoding — One Bounded Decoder for gzip, deflate, Brotli and zstd

## Overview

`pipeline/bounded_body.py` is Forage's decompression-bomb defence. `read_bounded_body` reads an
`httpx.Response`'s raw chunks and decodes gzip and deflate itself, bounding every decompress
call's *output*, the accumulated decoded total (`max_bytes`) and the raw input (`4 × max_bytes`).
Anything else raises `UnsupportedEncoding`. That is why `stage5_url_audit.py` pins
`Accept-Encoding: gzip, deflate`.

The impersonating transport (spec 2) must send Chrome's `Accept-Encoding: gzip, deflate, br,
zstd`, or its HTTP fingerprint stops matching Chrome. libcurl has no decoded-size cap, so spec 2
turns libcurl's decoding off and hands Forage the compressed bytes. This spec gets the decoder
ready for that:

1. a decoding core that takes raw chunks from any source, not only an `httpx.Response`, with the
   existing function a thin, behaviour-identical wrapper;
2. Brotli and zstd, under the same three bounds, plus a zstd window cap.

Nothing changes on the wire in this spec: the `httpx` fetcher keeps advertising `gzip, deflate`,
and both search providers keep requesting `identity`.

## Goals

- Every body any Forage transport fetches is decoded by Forage's own bounded decoder.
- A compressed body in gzip, deflate, Brotli or zstd cannot make Forage hold more than
  `max_bytes` of decoded output, `4 × max_bytes` of raw input, or a zstd window over 8 MiB.
- Existing behaviour is byte-identical for every current caller.

## User Stories

### US-001: Source-agnostic bounded decoding core

**Priority:** P1

**Description:** As the maintainer, I want the bounded decoder to accept raw chunks from any
transport, so that the `curl_cffi` transport can reuse it without being an `httpx.Response`.

**Independent Test:** The whole existing `tests/test_bounded_body.py` passes unchanged against the
wrapper, and new tests drive the core directly with an async iterator of chunks and plain header
values.

**Implementation Hints:**
- `read_bounded_body(response: httpx.Response, *, max_bytes)` at `pipeline/bounded_body.py:79`
  reads `content-encoding` and `content-length` from `response.headers` and iterates
  `response.aiter_raw()`. Lift its body into a new
  `async def read_bounded_stream(chunks: AsyncIterator[bytes], *, content_encoding: str | None,
  content_length: str | None, max_bytes: int) -> bytes` and make `read_bounded_body` pass
  `response.aiter_raw()` and the two header values through. Keep the public names
  (`BodyTooLarge`, `UnsupportedEncoding`, `MalformedBody`) and the `…Error` class names.
- Preserve exactly: the encoding allow-check (missing header means `identity`; `strip().lower()`),
  the announced-length check (`len > 20` or decimal over the limit), `raw_limit = 4 * max_bytes`,
  the deflate replay retry (wrapped then raw, at most once), the incomplete-stream refusal, and
  the order in which errors are raised.
- Callers: `pipeline/stage5_url_audit.py:24`, `pipeline/search_providers/brave.py:47`,
  `pipeline/search_providers/searxng.py:35`. None changes in this story.
- A stacked encoding (`gzip, br`) stays `UnsupportedEncoding`.
- None of these files is a `_REVISION_SOURCES` member, so `sanitizer_revision` does not move;
  confirm with `derive_sanitizer_revision()` before and after.

**Acceptance Criteria:**
- [ ] `read_bounded_stream` exists with the signature above and is the only place decoding logic
      lives; `read_bounded_body` delegates to it
- [ ] `tests/test_bounded_body.py` passes with no edits to its existing test bodies
- [ ] New tests drive `read_bounded_stream` with a plain async generator for identity, gzip and
      deflate, covering exact-cap acceptance, one-byte-over refusal, oversized announced length,
      truncated stream and trailing data
- [ ] Error precedence is unchanged: a test pins that an announced oversized length refuses before
      any chunk is read
- [ ] `sanitizer_revision` is unchanged (measured, stated in Implementation Notes)
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .` and `uv run ruff format --check .` pass
- [ ] `uv run pyright` passes with zero errors

### US-002: Brotli and zstd under the same bounds

**Priority:** P1

**Description:** As the operator, I want Brotli and zstd responses decoded under the same bounds
as gzip, so that a browser-shaped `Accept-Encoding` cannot reintroduce decompression bombs.

**Independent Test:** Synthetic bombs and edge streams in each new encoding, built inside the
tests, are refused or accepted at exactly the bounds the gzip tests use, with peak decoder memory
bounded.

**Implementation Hints:**
- Add direct dependencies in `pyproject.toml` with the reason inline, as the `idna` entry does:
  `brotli>=1.2.1` (released 2026-10-22; the floor is the security baseline) and
  `zstandard>=0.25.0`. Run `uv lock`; confirm the lock carries manylinux wheels for both x86_64
  and aarch64. Python 3.12 has no standard-library zstd (`compression.zstd` is 3.14).
- **Verify each library's bounded API in the pinned version before writing the decoder, and
  record what you found in Implementation Notes.**
  - Brotli: look for a per-call output limit on `brotli.Decompressor.process` (an
    `output_buffer_limit`-style argument, with a way to tell more input is needed or output is
    pending). Without a per-call bound the story must stop and report; never decode Brotli in one
    unbounded call.
  - zstd: `zstandard.ZstdDecompressor(max_window_size=8 * 1024 * 1024)`. `decompressobj().decompress`
    returns all available output, so bound per call another way: for example, a `stream_reader`
    over the buffered raw input read in slices of at most the remaining budget plus one byte. The
    raw input is already capped at `4 × max_bytes`.
- **The 8 MiB zstd window is RFC 9659's ceiling for the `zstd` content coding.** A frame asking
  for more is `MalformedBody` (or `UnsupportedEncoding`; pick one, document it, test it).
- Accept exactly one complete stream or frame, mirroring gzip: trailing bytes or a second frame
  are `MalformedBody`; a truncated stream is `MalformedBody`.
- Keep `stage5_url_audit._ACCEPT_ENCODING = "gzip, deflate"` and the providers' `identity`. This
  story adds capability, not advertisement. Update the comment above `_ACCEPT_ENCODING`: it says
  "exactly the encodings `read_bounded_body` decodes", which stops being true.
- Strict pyright: if either package ships no inline types, add minimal stubs under `typings/`
  declaring only the symbols called (read `typings/README.md` first). Type-ignore comments are
  disabled repo-wide.
- Hermetic: build every fixture in-test (`brotli.compress`, `zstandard.ZstdCompressor`); commit no
  binary bombs.
- Use `tracemalloc` (or the existing pattern in `tests/test_bounded_body.py`, if there is one) to
  assert peak allocation during a bomb stays within a stated multiple of `max_bytes`.

**Acceptance Criteria:**
- [ ] `brotli>=1.2.1` and `zstandard>=0.25.0` are direct dependencies with inline reasons, and
      `uv.lock` resolves wheels for linux x86_64 and aarch64
- [ ] `read_bounded_stream` accepts `content_encoding` values `br` and `zstd`, with every
      decompress call's output bounded by the remaining budget
- [ ] For each of `br` and `zstd`, tests cover: an exact-cap body accepted; one byte over refused
      (`BodyTooLarge`); a high-ratio bomb within the raw cap refused with peak traced allocation
      under the stated bound; a truncated stream and trailing data refused (`MalformedBody`)
- [ ] A zstd frame declaring a window above 8 MiB is refused with the documented error, and a
      frame at exactly 8 MiB is accepted
- [ ] An unknown or stacked encoding still raises `UnsupportedEncoding`
- [ ] The `httpx` fetcher still sends `Accept-Encoding: gzip, deflate`, and its comment is
      corrected; a test pins the header value
- [ ] Implementation Notes record the bounded-API findings for both libraries in their pinned
      versions
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .` and `uv run ruff format --check .` pass
- [ ] `uv run pyright` passes with zero errors

## Edge Cases

- Missing `Content-Encoding` means identity (US-001, unchanged).
- Mixed-case or padded encoding names (` BR `) normalise as gzip's do (US-002).
- `Content-Length` on a compressed body is the compressed length: it is checked against the raw
  limit, not `max_bytes` (US-001, unchanged).
- An empty compressed body (zero raw bytes) is `MalformedBody`, as for gzip (US-002).
- A Brotli stream that finishes exactly at the cap with more input pending is refused (US-002).

## Out of Scope

- Advertising `br`/`zstd` from the `httpx` transport or the search providers.
- Any change to what the impersonating transport sends (spec 2).
- Stacked encodings.

## Assumptions

- A decoded cap of `max_bytes` and a raw cap of `4 × max_bytes` stay the right bounds for the new
  encodings (a Brotli or zstd bomb is refused by the decoded cap; the raw cap bounds buffered
  input).
- Real servers using zstd stay within RFC 9659's 8 MiB window.

## Technical Considerations

- `bounded_body.py` is also used by the provider fetches, so US-001's wrapper must stay
  behaviour-identical for them.
- No contract change and no `sanitizer_revision` rotation.

## Related Documentation

- `pipeline/bounded_body.py`, `tests/test_bounded_body.py`
- `kit_tools/docs/GOTCHAS.md` (decompression entries)
- Epic wrapper: `epic-forage-tls-impersonation.md`

## Implementation Notes

_Filled in during execution._

## Refinement Notes

### Research Findings

**Decision:** Decode in Forage, not in libcurl.
**Rationale:** libcurl and curl_cffi expose no decoded-size cap; `CURLOPT_MAXFILESIZE` counts
transferred bytes and `stream_buffer_chunks` counts chunks (landscape research 2026-12-01,
curl_cffi docs and issue #438). Decoding in Forage also keeps libcurl's bundled Brotli off the
path.
**Alternatives considered:** Let libcurl decode and count decoded chunks — rejected: no per-call
output bound inside libcurl, so a single write can already be large.

**Decision:** 8 MiB zstd window.
**Rationale:** RFC 9659 limits the `zstd` HTTP content coding's window to 8 MB, so a larger frame
is non-conforming.

### Scope Adjustments

- The decoder generalisation was split from the new encodings so the refactor can be proven
  behaviour-identical on its own.

### Decisions Made

- No change to any `Accept-Encoding` this spec.

## Clarifications

### Session 2026-12-01

- Q: Keep Forage's decoder for the impersonating transport, or let libcurl decode? → A: Keep
  Forage's; turn libcurl decoding off; add Brotli and zstd here (owner accepted 2026-12-01).
