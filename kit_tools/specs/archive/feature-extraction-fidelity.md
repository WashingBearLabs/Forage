<!-- Template Version: 2.6.0 -->
---
feature: extraction-fidelity
status: completed
session_ready: true
depends_on: []
vision_ref: "T2.2 — Forage hardening (stage 1 reads what a browser renders)"
type: epic-child
size: L
epic: forage-web-fidelity
epic_seq: 2
epic_final: false
created: 2026-11-30
updated: 2026-12-01
completed: 2026-12-01
---

# Feature Spec: Extraction Fidelity — Decode Fetched HTML as a Browser Does

## Overview

Stage 1 reads a page differently from the browser a human would use, in two ways.

**1. Charset.** Both HTML decode sites hard-code UTF-8:
- `pipeline/orchestrator.py:650` (in-process path), which runs **on the event loop**, outside
  the `to_thread`;
- `pipeline/html_subprocess.py:214`, the worker child used for bodies over
  `retrieve.html_worker_threshold_bytes`. The threshold is measured on bytes, before any
  decode (`orchestrator.py:615-619`).

`FetchResult.content_type` carries the Content-Type header (`stage5_url_audit.py:62-70,235`),
but nothing reads its charset. So a Windows-1252 page loses its accented characters, Shift-JIS
and GBK pages become replacement characters, and a UTF-16 page decodes to almost nothing.
Stages 2 and 3 scan `raw_text`, which is derived from that decoded string. This is a
**scanning blind spot** as well as a quality bug.

**React streamed content** (the visibility pass pruning `$RC`-placed segments) was planned here
but **split out on 2026-11-30**, after three validation rounds each found new criticals in the
DOM surgery. It now lives in `feature-react-stream-placement.md`, a prototype-first follow-up
spec outside this epic.

This spec decodes from a closed, WHATWG-derived label table at a single shared site.

## Goals

- A page labelled (by header, BOM or `<meta>`) as Windows-1252, ISO-8859-1, Shift_JIS, GBK,
  GB18030, EUC-KR, Big5 or UTF-16 produces the correct non-ASCII text in `main_content` and
  `raw_text`, including characters the strict Python codecs reject (`①` in Windows-31J, `€` in
  GB18030). The in-process and worker paths produce byte-identical `ExtractionResult`s for each
  fixture.
- No label outside the closed table selects a decoder. `utf-7`, `unicode_escape`, `punycode`,
  `idna`, `hz`, `iso-2022-*`, `rot13` and the rest fall through, and decoding never raises.
- Every corpus record produces byte-identical `ExtractionResult` fields; both cassettes and
  `tests/corpus/baseline.json` are unchanged.
- Decoding stays linear on hostile inputs: a 1 MiB body with 10⁵ `<meta>` tags and a 1 MiB
  Content-Type value each resolve within the linearity-sweep budget (GC disabled).

## User Stories

### US-001: Decode fetched HTML from a closed label table, at one shared site

**Priority:** P1

**Description:** As a consumer, I want fetched HTML decoded in the encoding the page declares,
chosen only from encodings a browser supports, so that the text Forage scans and serves is the
text a browser renders.

**Independent Test:** Unit tests over a pure `decode_html_bytes(body, header_label)` and
`resolve_charset_label(content_type)` with byte fixtures, plus one in-process and one worker-path
`/retrieve` test per fixture asserting identical results. Delivers correct non-UTF-8 retrieval
without the streaming change.

**Implementation Hints:**
- **Preflight (first step, before writing code):** measure the corpus premise. Every record in
  `tests/corpus/attacks/` and `tests/corpus/benign/` must be valid UTF-8, and the drivers send
  `charset=utf-8` (`scripts/corpus/drivers.py:302-303`). So the header step decides every
  corpus record, and the `<meta>`, strict-UTF-8 and default steps get **no** corpus coverage;
  the unit fixtures provide it. Record the measurement in Implementation Notes. If any record
  is not UTF-8, stop and report.
- **Two pure functions, both in `pipeline/stage1_extraction.py`.** It is already hashed and
  imported by both paths, so no new `_REVISION_SOURCES` member is needed:
  - `resolve_charset_label(content_type: str) -> str | None`: parses the `charset=` parameter
    of at most the first 1024 characters of the header, then normalises the label (strip
    whitespace and quotes, lowercase). It returns the **canonical Python codec name** from the
    closed table below, or `None`. Its output is at most 16 ASCII characters by construction.
  - `decode_html_bytes(body: bytes, header_label: str | None) -> str` applies the precedence
    below.
- **Closed label table** (`_HTML_CHARSET_LABELS: Mapping[str, str]`), a subset of the WHATWG
  Encoding Standard's labels mapped to the Python codec that matches the WHATWG decoder. Codecs
  that were measured to differ are noted:

  | WHATWG encoding | Labels (subset) | Python codec |
  |---|---|---|
  | UTF-8 | `utf-8`, `utf8`, `unicode-1-1-utf-8` | `utf-8` |
  | windows-1252 | `windows-1252`, `cp1252`, `x-cp1252`, `iso-8859-1`, `iso8859-1`, `iso_8859-1`, `latin1`, `latin-1`, `l1`, `us-ascii`, `ascii` | `cp1252` (WHATWG folds latin-1 and ASCII into 1252) |
  | windows-1250/1251/1253-1258 | `windows-125N`, `cp125N`, `x-cp125N` | `cp125N` |
  | ISO-8859-2/5/7/15 | `iso-8859-N`, `iso8859-N`; also `latin2`/`l2` (→ -2) and `latin9`/`l9` (→ -15) | `iso8859_N` |
  | KOI8-R / KOI8-U | `koi8-r`, `koi8-u` | `koi8_r` / `koi8_u` |
  | Shift_JIS | `shift_jis`, `shift-jis`, `sjis`, `x-sjis`, `ms_kanji`, `windows-31j`, `csshiftjis` | **`cp932`** (`b'\x87\x40'` → `①`; Python `shift_jis` gives U+FFFD) |
  | EUC-JP | `euc-jp`, `x-euc-jp` | `euc_jp` |
  | GBK / gb18030 | `gbk`, `gb2312`, `gb18030`, `x-gbk`, `chinese`, `csgb2312` | **`gb18030`** (`€` is `a2 e3`; Python `gbk` gives U+FFFD) |
  | Big5 | `big5`, `big5-hkscs`, `cn-big5`, `x-x-big5` | `big5hkscs` |
  | EUC-KR | `euc-kr`, `ks_c_5601-1987`, `windows-949`, `korean` | **`cp949`** |
  | UTF-16LE / BE | `utf-16le`, `utf-16`, `utf-16be` | `utf-16-le` / `utf-16-be` (`utf-16` → LE) |

  **Fidelity note:** Python's codecs match the WHATWG decoders except on bytes WHATWG leaves
  undefined. cp1252 0x81/0x8D/0x8F/0x90/0x9D and the same gaps in cp1250 and cp1253-1258
  become U+FFFD, where WHATWG emits C1 controls, and cp932 maps 0xA0 and 0xFD-0xFF to
  private-use characters. U+FFFD is the safer result. Record the divergence and don't claim
  exact equivalence.

  **Every label not in the table returns `None` and falls through.** That includes `utf-7`,
  `utf7`, `u7`, `unicode_escape`, `raw_unicode_escape`, `punycode`, `idna`, `undefined`,
  `hz`, `iso-2022-*` and `utf-8-sig`. ISO-2022-JP is deliberately excluded even though WHATWG
  supports it: it is a stateful 7-bit escape encoding (the same risk class as UTF-7), and
  pages that use it are rare. Record that decision.
- **Precedence in `decode_html_bytes`:**
  1. **BOM.** `EF BB BF` → utf-8; `FF FE` → utf-16-le; `FE FF` → utf-16-be. Strip the BOM.
  2. **`header_label`** if it is not `None`.
  3. **`<meta>` prescan** over the **first 1024 bytes** only. First skip comments the way the
     WHATWG prescan does: on `<!--`, search for `-->` **starting at the `<!--` position + 2**, so
     `<!-->` and `<!--->` are complete empty comments; an unclosed `<!--` runs to byte 1024. A
     browser's prescan skips comments, and a decoy `<meta>` inside one must not choose the
     decoder. A `<!--` inside a quoted attribute value is treated as a comment opener; that
     differs from the full prescan, affects only which label is chosen, and is recorded as a
     limitation. Then run one bounded regex for `<meta charset=…>` and
     `<meta http-equiv="content-type" content="…charset=…">`, and resolve the label through
     the same table. A `<meta>` UTF-16 label maps to utf-8 (WHATWG rule).
  4. **Strict UTF-8.** If `codecs.getincrementaldecoder("utf-8")().decode(body, final=False)`
     succeeds, the page is utf-8. `final=False` tolerates a multi-byte character split by
     `max_content_bytes`.
  5. **Otherwise `cp1252`**, the WHATWG default for unlabelled pages. Never latin-1, which leaves
     0x80-0x9F as C1 controls.

  Decode with `errors="replace"` inside a `try` that catches `UnicodeError` and `LookupError`.
  On either, fall through to the next step. Step 5 with `errors="replace"` cannot raise, so
  the function never raises.
- **One decode site, off the event loop, identical on both paths. Keep the `str` API and add a
  bytes entry point.** Leave `extract_html_and_scan(html: str, …)` and `build_html_frame` with
  their `str` signatures, because many callers and tests use them (`tests/test_inline_scan_form.py`,
  `tests/test_orchestrator.py` about :1874, `tests/test_html_threshold_calibration.py`,
  `tests/test_html_subprocess.py`, `build_html_frame` callers in
  `tests/test_html_worker_routing.py`, and `pipeline/worker_entry.py`). Add
  `extract_html_and_scan_bytes(body: bytes, header_label: str | None, …)`, which calls
  `decode_html_bytes` and then the existing `str` function. Use it on both production paths:
  - **in-process:** `orchestrator.py:650-657` passes `fetch_result.response_body` and
    `resolve_charset_label(fetch_result.content_type)` into the existing `to_thread` call. The
    decode then runs in the thread, not on the loop;
  - **worker:** thread `header_label` through `extract_html_bytes_in_subprocess`
    (`html_subprocess.py:334`), `encode_html_input` (:172-175 and :352) and its decoder. The
    frame carries the ≤ 16-byte canonical label, or an empty field. **No refusal**: a long or
    hostile Content-Type resolves to `None` in the parent exactly as it does in-process, so
    both paths behave identically. The child **re-validates** the label against the closed set
    of table *values* (defence in depth) and treats anything else as `None`. Replace the child's
    decode at :214;
  - update the test doubles in `tests/test_html_worker_routing.py` and
    `tests/test_html_subprocess.py` deliberately. The frame is internal, not wire.
- `charset-normalizer` is in `uv.lock` (transitively). **Do not use it.** Statistical detection
  can change between versions, so a lock bump would silently move sanitization.
- `extract_html` keeps taking a `str` (`BeautifulSoup(html, "lxml")`, :640); lxml never
  re-sniffs.
- **Known change for one shape:** an **unlabelled** mostly-UTF-8 page with one invalid byte now
  decodes as cp1252 (mojibake throughout), where today it decodes as UTF-8 with one U+FFFD.
  This follows WHATWG for unlabelled pages, and most real pages are labelled. Record it in
  Implementation Notes and add a fixture that pins it. Validation round 3 confirmed an attacker
  can force this with one appended byte. Scanning and serving use the same string, so there is no
  scan/serve differential, but the classifier loses coverage of non-Latin text. Record it in
  `kit_tools/arch/SECURITY.md` as an accepted residual with an attack fixture.
- **Rotation:** `stage1_extraction.py` and `orchestrator.py` both move (`html_subprocess.py` is
  not hashed). Measure each hashed file reverted alone, plus an all-reverted control, under
  default, `config.yaml` and `bench/config.yaml`. Record it in `docs/bootstrap-notes.md` (with
  "Not replayed to Poppy"), the CLAUDE.md Coexistence narrative and the GOTCHAS rotation table.
  It is **sanitization-behaviour-changing** for non-UTF-8 pages.

**Acceptance Criteria:**
- [x] Preflight recorded: every corpus record is valid UTF-8 and the drivers send
      `charset=utf-8`
- [x] `resolve_charset_label` returns a table codec for every listed label, regardless of case,
      quotes or whitespace, and `None` for `utf-7`, `utf7`, `u7`, `unicode_escape`,
      `raw_unicode_escape`, `punycode`, `idna`, `undefined`, `hz`, `iso-2022-jp`, `utf-8-sig`,
      `rot13`, `base64` and an empty or absent parameter
- [x] `decode_html_bytes` implements the five-step precedence, with one test per step: BOM beats
      header, header beats `<meta>`, a `<meta>` inside a comment (closed and unclosed) is
      ignored, a `<meta>` after `<!-->` or `<!--->` is honoured, and a `<meta>` at byte 1025 is
      ignored
- [x] The existing `str` entry points keep their signatures and their callers are unchanged; the
      bytes entry point is used on both production paths, and the worker child rejects a label
      outside the table's values
- [x] `decode_html_bytes` never raises across a table test of every refused label passed
      directly, and across random bytes (fixed seed, at least 1 000 cases)
- [x] These fixtures each yield the expected non-ASCII text in `main_content` and `raw_text`:
      Windows-1252 with 0x80-0x9F characters (`€`, `"`), an ISO-8859-1 label, Shift_JIS
      containing `①`, GB18030 containing `€`, EUC-KR, Big5, UTF-16-LE (BOM), UTF-16-BE (BOM),
      and a UTF-16 header label without a BOM
- [x] An unlabelled invalid-UTF-8 body decodes as cp1252 (pinned, with the one-stray-byte attack
      fixture), the residual is recorded in SECURITY.md, and a valid UTF-8 body truncated
      mid-character decodes as utf-8
- [x] For every fixture, the in-process path and the worker path (body above the threshold)
      produce byte-identical `ExtractionResult` fields, and a 4 KiB Content-Type header behaves
      the same on both paths (no 422)
- [x] Decoding runs inside the worker thread or child, never on the event loop (asserted by
      checking that `orchestrator.py` no longer calls `.decode(`)
- [x] A 1 MiB body with 10⁵ `<meta>` tags and a 1 MiB Content-Type value each resolve within the
      linearity budget (GC disabled)
- [x] Every corpus record's `ExtractionResult` is byte-identical, both cassettes are unchanged
      and `scripts.corpus.report --check` passes
- [x] The rotation is measured and recorded in `docs/bootstrap-notes.md`, the CLAUDE.md narrative
      and the GOTCHAS table
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

## Edge Cases

- An empty body decodes to `""`, and today's empty-extraction behaviour is kept (US-001)
- A header with two `charset=` parameters: the first one wins (US-001)
- A label with surrounding quotes or odd case resolves; one with internal junk does not (US-001)
- A UTF-16 page above the worker threshold: the byte threshold is unchanged, and the decoded text
  may be half the byte length (US-001)
- The PDF path and `/extract` uploads are untouched (`stage1_upload.py` keeps its strict UTF-8
  decoder) (US-001)

## Out of Scope

- `/search` text (SearXNG JSON is UTF-8 by spec)
- Statistical encoding detection, ISO-2022-JP and the other excluded labels
- React streamed-content placement (split out to `feature-react-stream-placement.md`)

## Assumptions

- The corpus premise (all UTF-8, `charset=utf-8` sent) is measured by US-001's preflight, not
  assumed

## Technical Considerations

- One story; it moves `stage1_extraction.py` and `orchestrator.py`
- `pipeline/html_subprocess.py` (shared `_extract_and_scan`, the frame) is not hashed, but its
  tests pin the frame layout. Update them deliberately
- No response shape change, no contract bump (GOVERNANCE ruling (m): sanitizer outcome)
- The test-count literals in TESTING_GUIDE and CLAUDE.md are reconciled once at epic close, not
  per story (epic Notes). Each story adds its `test_mapping` entries

## Related Documentation

- Known Issues: [GOTCHAS.md](../docs/GOTCHAS.md) — scan-form, linearity, cassette and rotation entries
- Security: [SECURITY.md](../arch/SECURITY.md) — accepted residuals
- Corpus: `docs/corpus.md`, `tests/corpus/README.md`
- WHATWG Encoding Standard (labels and decoders)

## Implementation Notes

### US-001 (implementer)
- Preflight: all 28 corpus files valid UTF-8; drivers send `charset=utf-8`. Header step decides every corpus record.
- Rotation `752ec92b…` → `d0e548b7…`; stage1 alone reverted `01a0f3f7…`, orchestrator alone `6acd24e8…`; all-reverted control `752ec92b…` under all three configs. Details in `docs/bootstrap-notes.md`.
- Frame layout is now `[has_url:1][url_length:4][label_length:1][label][url][body]`.
- Fidelity divergences, the ISO-2022-JP exclusion, the comment-opener limitation and the one-stray-byte residual are recorded in `docs/bootstrap-notes.md`; the residual is also in SECURITY.md.

## Refinement Notes

### Research Findings

**Decision:** A closed WHATWG-derived label table, with decoding inside the shared
`_extract_and_scan`
**Rationale:** Python's codec registry resolves labels browsers never use. Validation measured
`unicode_escape` turning `\x49gnore` into "Ignore", while `idna` and `undefined` raise. One
shared decode site keeps the in-process and worker paths identical and takes the decode off the
event loop
**Alternatives considered:** a denylist (unsafe, measured); `charset-normalizer` (can change
between versions); refusing long headers in the frame (lets a hostile header force a 422 and
breaks parity)
**Source:** `pipeline/orchestrator.py:615-657`, `pipeline/html_subprocess.py:132-214,334-352`;
validation round 1 prototypes

### Scope Adjustments

- Validation round 1 (2026-11-30): blocklist → closed allowlist with WHATWG-matching codecs;
  frame refusal → parent-resolved label, with decoding in the shared function; corpus preflight
  added. Placement now sets `pruned`, pairs boundaries in one pass, gates on script type and
  runtime definition, covers `$RR`, logs when the cap trips, and records the forgeable residual.
  The security note is corrected (stages 2 and 3 scan `raw_text`)
- Validation round 2:
  - the runtime gate is positional and matches the real 18.3.1 and 19.x shapes (critical, three
    reviewers);
  - an element allowlist and a dangerous-ancestor check close a scanner bypass through
    `<form>`/`<style>` segments (critical);
  - batching is ruled ordinary completion;
  - segment wrappers are handled, and moves use plan-then-rebuild (measured quadratic);
  - US-003 was added for the adjacency gap;
  - the `str` API is kept, with a bytes entry point;
  - the WHATWG comment rule and the C1 fidelity note are recorded;
  - aliases were added, and the child re-validates the label.
- Validation round 3: US-001 is clean apart from the one-stray-byte residual, now recorded with a
  fixture. **US-002 and US-003 (React streamed placement) were split out** to
  `feature-react-stream-placement.md` on the owner's ruling (2026-11-30), after a third round
  of new criticals in the DOM surgery. The placement history above is kept for the record.

### Decisions Made

## Clarifications

### Session 2026-11-30
- (No open clarifications. Scope follows the confirmed gap list.)
