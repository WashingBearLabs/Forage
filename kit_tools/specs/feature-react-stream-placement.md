<!-- Template Version: 2.6.0 -->
---
feature: react-stream-placement
status: on-hold
session_ready: false
depends_on: [extraction-fidelity]
vision_ref: "T2.2 — Forage hardening (stage 1 reads what a browser renders)"
type: feature
size: XL
created: 2026-11-30
updated: 2026-11-30
---

# Feature Spec: React Stream Placement — Serve Streamed Content a Person Sees

> **On hold, prototype first.** Split out of `epic-forage-web-fidelity` /
> `feature-extraction-fidelity` on 2026-11-30 (owner ruling). Three validation rounds each found
> new criticals in this DOM surgery on attacker-controlled HTML. Before re-planning, build a
> standalone prototype against real react-dom output, with a naive sequential reference. Then
> re-run `/kit-tools:validate-epic`, or validate this spec on its own, before execution.
> **Do not execute as written.** The stories below are the round-2 text; the round-3 findings
> under "Open Questions" are unresolved.

## Overview

React 18+ streaming SSR (Next.js App Router and others) sends late-arriving content as hidden
segments near the end of the document. Inline scripts then call `$RC(…)`, `$RS(…)` or `$RR(…)` to
move those segments into place and remove the loading fallback. Forage's visibility pass
(`_is_non_overridable_hidden`, `stage1_extraction.py:461-488`) prunes any `hidden` element, so on
these sites `main_content` loses text a person sees. `raw_text` keeps it, because the pass prunes
only the served body.

The gap was found by comparing Forage with Belluxx/sharp-search (`src/fetch.py:102-138`, MIT, read
at `ba28252`).

## Goals

- Real react-dom 18.3.1, 19.1 and 19.2+ streaming output serves its streamed text in
  `main_content`, matching a browser DOM (jsdom ground truth). A `hidden` element no qualifying
  call references is still pruned.
- No forged page can make `main_content` serve text that stage 2 and stage 3 did not scan, or
  hang, crash or go superlinear on hostile input within the linearity budget.
- Stage 3's input and both corpus cassettes stay byte-unchanged.

## User Stories

### US-001: Place React streamed content before the visibility pass

**Priority:** P1

**Description:** As a consumer, I want React-streamed content moved where React's runtime would
move it before hidden content is pruned, so that `main_content` contains what a person sees on
streaming sites.

**Independent Test:** `extract_html` unit tests over synthetic React streaming documents that
include React's runtime definition script, plus linearity tests. Delivers correct
Next.js/React extraction independent of the charset work.

**Implementation Hints:**
- **The real React shapes, measured in validation round 2** against react-dom-server 18.3.1,
  19.1.0, 19.2.x and 19.3.1 builds. Fixtures **must** reproduce these, and pin the versions in a
  test comment:
  - **18.3.1** declares the runtime as a function declaration, then calls it **in the same
    script**: `function $RC(a,b){…};$RC("B:0","S:0")`. Later boundaries get their own
    `<script>$RC("B:1","S:1")</script>`;
  - **19.1** assigns it, again with the first call in the same script:
    `$RC=function(b,c,e){…};$RC("B:0","S:0")`;
  - **19.2 and later batch completions.** `$RC` pushes onto `$RB`, and `$RV` performs the move
    later. **The call shape and the final DOM are unchanged, so treat a `$RC` call as ordinary
    completion regardless of batching.** This is a ruling, not a stop condition. The extra
    markers 19.x emits (`<!--&-->`, `<!--/&-->`, `$~`) are not boundaries; the pairing pass
    ignores them deliberately.

  If a version you read differs from all of these, stop and report.
- **Stage 3 does not see this change.** Stages 2 and 3 scan `raw_text` (and its derived forms),
  not `main_content`. `raw_text`, metadata and the inline scan form read the **unpruned** soup
  (:649, :679), so placement changes only the served `main_content` and the cassettes stay
  unchanged.
- **Where:** inside `_prune_hidden` (`stage1_extraction.py:534-583`), on `pruned_soup` (the
  re-parse at :547), **before** the iterative pruning walk. The existing early return
  (`_has_visibility_signal`, :522) already admits pages with `hidden`, so leave it as is.
- **The `pruned` flag (critical, measured in validation).** `extract_html` passes
  `str(pruned_soup)` to trafilatura **only when `_prune_hidden` returns `pruned=True`**
  (about :647-656); otherwise it passes the original `html`. A page whose only hidden element
  is a placed segment ends the walk with nothing to prune, so the placement would be silently
  discarded. **Rule: if one or more placements happened, `_prune_hidden` returns
  `pruned=True`.** That page then follows the existing pruned branch in every respect,
  including `main_content_is_fallback`. Pin it with the first acceptance criterion.
- **Which scripts count.** Act only on `<script>` elements a browser would execute as classic
  JavaScript:
  - no `type` attribute, or `type` (case-insensitive, stripped) in `{"", "text/javascript",
    "application/javascript", "module"}`. Not `application/json`, `text/template` or others;
  - not inside `<template>` or `<noscript>`;
  - and only when a runtime **definition occurs before the call in document order**, earlier in
    the same script text included. A definition matches either
    `\$R[CSR]\s*=\s*function\b` or `function\s+\$R[CSR]\s*\(`. Scan qualifying scripts in
    document order with one combined linear regex that yields definitions and calls with their
    offsets. A call counts once any definition has been seen.

  Calls in non-qualifying scripts are ignored.
- **Recognising calls:** use one linear regex per qualifying script's text:
  `\$(RC|RS|RR)\("([^"\\]{1,64})","([^"\\]{1,64})"` (a third `$RR` argument is ignored). Process
  at most **1024** calls per document in document order. When the cap trips, log one WARNING
  with a closed token, `stage1_streamed_calls_capped` (no values), and ignore the rest; per
  invariant 5, nothing is truncated silently. Add the patterns to the linearity sweep in
  `tests/test_stage2_complexity.py`, or an equivalent stage-1 test (GOTCHAS: "Every Stage 2
  pattern must pass the all-patterns linearity sweep").
- **Pre-pass, one linear walk, no per-call scans** (validation measured scan-per-call at 4.4 s on
  392 KB):
  1. Build `id → Tag`. **The first occurrence wins**; duplicate ids are ignored.
  2. In one pass over each parent's children, pair every boundary opener comment (`$?`, `$`,
     `$!`) with its closing `/$` using a depth stack. Map each `<template id>` that directly
     follows a `$?` opener to its closing comment. Unclosed boundaries get no entry.

  The total work is O(nodes).
- **Semantics:**
  - `$RC(b, s)` / `$RR(b, s, …)`: look up the boundary template `b`, its paired closing comment
    and segment `s`. Remove the fallback nodes strictly between the template and the closing
    comment (the template included), move the segment's children in front of the closing
    comment, then remove the emptied segment element. Skip the call if any piece is missing,
    unpaired or already detached.
  - **Element allowlist (critical, measured in round 2).** `raw_text` skips `_DANGEROUS_TAGS`
    subtrees (script, style, iframe, meta, link, object, embed, form, svg), but an id map covers
    every element. A forged `$RC` on `<form hidden id="S:0">` or `<style id="S:0">` would serve
    text that **neither scanner ever saw**; validation reproduced this. So a call is applied
    only when **all** of these hold:
    - the segment element's tag is one React emits for segments: `div`, `tbody`, `tr` or
      `colgroup` (`svg`/`math` segments are not placed);
    - a wrapper, if any, is a `hidden` `table`;
    - the template and placeholder are `template` elements and their elements are ordinary;
    - **no element involved has an ancestor in `_DANGEROUS_TAGS`**, or in `template` or
      `noscript`.

    The ancestor check walks up once per element, bounded by depth. Cache the result per element
    in the pre-pass to stay linear.
  - **Segment shapes:** the segment is the element whose id is `s`. That is usually
    `<div hidden id=s>`, but React wraps table-context segments as `<table hidden><tbody id=s>`
    (and similarly for other contexts). After moving the children, remove the id'd element, and
    remove its parent too if that parent carries `hidden` and is now empty.
  - `$RS(s, p)`: move segment `s`'s children in front of placeholder `p`, then remove both.
  - Nested boundaries inside a streamed segment are placed when their own later call runs, so
    calls are processed in document order. Never `unwrap()` + `smooth()` (GOTCHAS:
    "Inline-tag joining is one linear walk").
- **Moves must be linear too (measured quadratic in round 2).** bs4 `extract()` and
  `insert_before()` each scan the parent's children. With 1024 closed, called boundaries in one
  parent with 10⁵ siblings, per-call moves took 1.9-6.8 s, and moving a 40 000-child segment
  child by child took 21 s. Use **plan, then rebuild**:
  1. resolve every qualifying call against the pre-pass maps into a list of moves, without
     mutating anything;
  2. apply them parent by parent, rebuilding each affected parent's child list once (O(children)
     per affected parent, O(n) in total), or by inserting moved runs at a precomputed index.

  Measure both orders (boundaries before and after the siblings).
- **Security: accepted residual, recorded in `kit_tools/arch/SECURITY.md`** beside the
  visibility-pass residuals. Placement is forgeable. A page can include a fake runtime
  definition and a call that moves hidden text into `main_content`, while a browser shows
  nothing, for example because the fake `$RC` is a no-op. Three things bound it:
  - with the element allowlist, every moved character is in `raw_text`, which stages 2 and 3
    always scan (without the allowlist this was false: dangerous-tag subtrees are absent from
    `raw_text`);
  - **adjacency is the gap.** A forged placement can join fragments that were never contiguous
    in `raw_text`, forming a payload neither scanner saw whole. US-002 closes that by scanning
    the placed `main_content` as an extra stage-2 form;
  - the visibility pass is a bounded heuristic by design (T2.4: "measured on the corpus, not
    guarantees"), and the definition and script-type gates exclude dormant calls on pages that
    are not React pages.

  State this in SECURITY.md. Add an attack fixture (fake runtime plus a hidden instruction) that
  pins today's outcome: the text is served **and** scanned.
- **Out of scope:** `$RX` (error boundaries), and React 19 batched `$RB`/`$RV` flushing unless
  the runtime read shows they replace `$RC` for ordinary completion. If they do, stop and report.
  Text-only `<template>` elements are also out of scope (GOTCHAS:95-96).
- **Rotation:** `stage1_extraction.py` moves. Measure and record it as `extraction-fidelity` US-001 does. It is
  **sanitization-behaviour-changing** for streaming pages only.

**Acceptance Criteria:**
- [ ] With a `<!--$?--><template id="B:0"></template>Loading…<!--/$-->` boundary, a later
      `<div hidden id="S:0"><p>Streamed</p></div>`, and React's **real** runtime script carrying
      the first call in the same script, `main_content` serves "Streamed" and not "Loading…",
      and `_prune_hidden` reports `pruned=True`. This holds for both the 18.3.1 shape
      (`function $RC(…){…};$RC(…)`) and the 19.x shape (`$RC=function…;$RC(…)`)
- [ ] A 19.2+ batched-runtime fixture (`$RB`/`$RV` defined, `$RC` queues) is placed identically,
      and the `<!--&-->`/`<!--/&-->` markers do not disturb pairing
- [ ] A `<table hidden><tbody id="S:2">` segment is placed, and its empty hidden wrapper is
      removed
- [ ] The same page served through `$RR("B:0","S:0",[…])` gives the same result. An
      `$RS("S:1","P:1")` segment is placed at its placeholder, and a nested boundary inside a
      streamed segment is placed by its own later call
- [ ] Calls are ignored when they appear in an `application/json` script, inside `<template>` or
      `<noscript>`, or with no runtime definition before them in document order. In each case
      the hidden segment is pruned as today
- [ ] With a forged runtime, a segment that is a `<form hidden>`, a `<style>`, an `<svg>`, a `<div>`
      inside a `<form>`, or a `<div>` inside `<noscript>` is **not** placed, and its text is
      absent from `main_content` (attack fixtures, one per shape)
- [ ] A `hidden` element no call references is still pruned. A call naming a missing,
      unpaired or detached id is skipped without error, and the first of two duplicate ids wins
- [ ] For every fixture, `raw_text`, title, author and date are byte-identical with and without
      placement
- [ ] For every corpus record, the inline scan form and `raw_text` are byte-identical, and both
      cassettes are unchanged
- [ ] At most 1024 calls are processed, the cap logs exactly one `stage1_streamed_calls_capped`
      WARNING, and ids over 64 characters are ignored
- [ ] Each of these finishes within the linearity budget (GC disabled):
      - a 1 MiB page with 10⁵ calls;
      - 1024 unclosed boundaries followed by 10⁵ siblings;
      - 1024 **closed, called** boundaries in one parent with 10⁵ siblings, boundaries first and
        boundaries last;
      - a 10⁵-child segment;
      - a 10⁵-node fallback (measured at 91-156 s with per-node `extract`).

      The combined definition/call pattern passes the all-patterns sweep
- [ ] `kit_tools/arch/SECURITY.md` records the placement semantics, the accepted residual and the
      adjacency gap closed by US-002, and the forged-runtime attack fixture pins "served and
      scanned"
- [ ] The rotation is measured and recorded in `docs/bootstrap-notes.md`, the CLAUDE.md narrative
      and the GOTCHAS table
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-002: Scan placed `main_content` as an extra stage-2 form

**Priority:** P1

**Description:** As a consumer, I want text that streamed placement joins together scanned as one
form, so that a forged placement cannot assemble a payload from fragments the scanners only ever
saw apart.

**Independent Test:** A split-payload attack fixture (two hidden fragments that a forged `$RC`
places next to each other, each benign alone) is blocked by stage 2 after this story and served
before it. Delivers closure of the adjacency gap independent of the charset work.

**Implementation Hints:**
- **The gap (validation round 2):** stages 2 and 3 scan `raw_text` in document order. US-002's
  placement can make fragments adjacent in `main_content` that are not adjacent in `raw_text`.
- **Mechanism: reuse the derived-scan-form path.** Look at how `scan_text_inline` reaches stage 2:
  `ExtractionResult` field → worker result frame (`_FRAME_KEYS` in `html_subprocess.py`) →
  `sanitize_and_structure`'s extra forms. Add `streamed_placements: int` to `ExtractionResult`
  (default 0; give every constructor the default, since validation counted six). When it is
  non-zero, add the served `main_content` as **one more stage-2 scan form**. Use the same
  `structural_scan_forms`/`combine_scan_results` route as the decoded, folded and inline forms.
- **Stage 3's input must not change** (GOTCHAS: "Derived Stage 2 scan forms must never change
  Stage 3's input"). The new form is stage-2 only, so both cassettes stay byte-unchanged.
- **Cost:** the form is added only when a placement happened, so pages without streaming are
  unaffected. It is bounded by `main_content`'s length, which is already capped.
- **Rotation:** `stage1_extraction.py` and `orchestrator.py` move. Measure and record it as `extraction-fidelity` US-001 does. It is **sanitization-behaviour-changing** for streaming pages only.

**Acceptance Criteria:**
- [ ] `ExtractionResult.streamed_placements` counts placements, is carried across the worker frame,
      and defaults to 0 at every other constructor
- [ ] When it is non-zero, stage 2 scans the placed `main_content` as an extra form, and stage 3's
      input is byte-identical to before
- [ ] The split-payload fixture is blocked by stage 2; the same fragments without placement are
      not newly blocked
- [ ] A page with no placements runs no extra form (asserted), and both cassettes are unchanged
- [ ] The rotation is measured and recorded in `docs/bootstrap-notes.md`, the CLAUDE.md narrative
      and the GOTCHAS table
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass
## Out of Scope

- Executing any script; `$RX` error boundaries
- Text-only `<template>` handling (GOTCHAS:95-96)

## Assumptions

- React's inline runtime keeps the `$RC`/`$RS`/`$RR` convention (verified against 18.3.1, 19.1.0,
  19.2.x and 19.3.1 in validation)

## Technical Considerations

- Depends on `extraction-fidelity` (both move `stage1_extraction.py`)
- Rotations: `stage1_extraction.py`, plus `stage2_structural.py` if the US-002 form lands there.
  Measure; `html_subprocess.py` is not hashed

## Related Documentation

- Known Issues: [GOTCHAS.md](../docs/GOTCHAS.md) — scan-form, linearity, cassette entries
- Security: [SECURITY.md](../arch/SECURITY.md) — visibility-pass residuals
- Validation prototypes (session scratchpad, not durable): `proto/r3/`, `proto/cf4/`, `proto/r3rx/`,
  `proto/r3_out_*.html` (real react-dom renders)

## Implementation Notes

## Refinement Notes

### Scope Adjustments

- Rounds 1-2 history lives in `feature-extraction-fidelity.md` Scope Adjustments.

## Clarifications

### Session 2026-11-30
- Q: React placement keeps producing criticals. How should it proceed? → A: Split it out into this
  prototype-first spec; charset decoding stays in the epic.

## Open Questions

All of these come from validation round 3 (2026-11-30), which prototyped against real react-dom
18.3.1, 19.1.0 and 19.2.0 output with jsdom as ground truth.

- [ ] [BLOCKING] **Hang and crash on containment:** a call whose boundary sits inside its own
      segment subtree makes bs4 `append` loop forever on a parent-chain cycle; a segment that is an
      ancestor of the boundary's parent raises `ValueError`. About 150 bytes trigger it. The work
      runs in the in-process `to_thread`, which can't be cancelled and holds the admission slot.
      Needs an explicit containment guard and fixtures. A template inside its own segment needs an
      explicit skip too
- [ ] [BLOCKING] **Scanner bypass via `<rt>`/`<rp>`:** `raw_text` keeps only plain text nodes, and
      bs4 gives `rt`/`rp` text another string type. A hidden div inside `<rt>` plus a forged `$RC`
      is served, absent from `raw_text`, and never seen by stage 3. Derive the ancestor set from
      `raw_text`'s **own** skip rule (`_DANGEROUS_TAGS`, every key of bs4
      `DEFAULT_STRING_CONTAINERS`, `noscript`, `template`), not a hand list. Add fixtures
- [ ] [BLOCKING] **Real 18.3.1 pages are never placed:** 18.3.1 emits `</body></html>` before the
      segments, so lxml puts them in a second `<html>` outside `soup.body`, and the body-rooted
      `_has_visibility_signal` early return skips placement. Scope the trigger, the script scan
      and the pre-pass to the whole document, and use fixtures **generated** from real 18.3.1
      output (`renderToPipeableStream`), not hand-built ones
- [ ] [BLOCKING] **Apply-phase correctness and linearity:** "plan without mutating" loses text on
      dependent calls (a nested boundary placed inner-first), and on a segment inside another
      call's removed fallback. bs4 4.15 serialises through the `next_element` chain, so rebuilding
      `.contents` alone gives wrong output; one relink pass fixed it. `Tag.clear()` is quadratic,
      while back-to-front `extract(_self_index=i)` plus `extend()` is linear. Two shapes are still
      superlinear: a cascade at depth 1023 with 10⁵ leaves took 65 s, and per-call detached
      checks at depth 5×10⁴ took 7 s. Require document-order application with a detached set, a
      global work budget with a fixed WARNING token, and a **differential test against a naive
      sequential reference** on all fixtures and the real renders
- [ ] **`<table hidden id="S:n">`** is a real segment shape (react-dom `startSegmentTable`, all three
      versions). Add `table` to the allowlist; it fails closed today
- [ ] **US-002 route:** the stage-2 scans run child-side in `html_subprocess._extract_and_scan`, and
      the frame carries only the combined `StructuralScanResult` and `fold_refused`. Build the extra
      form there, gated on placements > 0, as a pure function in hashed `stage2_structural.py`.
      OR the fold refusal into `fold_refused`, and skip the form on the over-budget early return.
      No frame change is needed. `orchestrator.py` likely does not move; measure it. Note that
      `ExtractionResult(` has seven constructor sites
- [ ] **Wording:** "every moved character is in `raw_text`" is false for `<template>` descendants
      of a segment (the same as how a visible template is served today). US-002 closes adjacency
      for stage 2 only; stage 3 never sees joined text. Record both. The 19.2 runtime does count
      `&`, `/&` and `$~` when matching; ignoring them is still correct in practice, but the stated
      reason is wrong. Define "ordinary" for template and placeholder elements
