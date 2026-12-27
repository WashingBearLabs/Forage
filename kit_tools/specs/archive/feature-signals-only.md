<!-- Template Version: 2.8.0 -->
---
feature: signals-only
status: completed
session_ready: true
depends_on: [policy-core]
vision_ref: "T4.1 — Enforcing posture & policy core (scope of signals-only)"
type: epic-child
size: L
epic: forage-policy-core
epic_seq: 2
epic_final: false
created: 2026-12-25
updated: 2026-12-27
completed: 2026-12-27
---

# Feature Spec: Signals-Only — An Operator Per-Route Mode That Serves Flagged Content With Its Verdict

## Overview

The vision makes content controls "detection, enforced by default", with an operator setting to drop a
route to signals-only. Today a block always withholds: `/retrieve` and `/extract` return the quarantine
shape (`finalize_quarantine` in `pipeline/stage4_structuring.py`: `title=None`, fixed notice body,
`injection_detected=True`), and `/search` omits the result and counts it. This spec adds an
**operator-only, per-route** mode that serves the content with its verdict and an unmistakable marker.
Network controls (SSRF, domain policy, the blocklist 422) and every other refusal are never affected.

**How blocks work today (verified in validation round 1):** a stage-2 BLOCKED verdict **skips stage 3**
on `/retrieve` and `/extract` (`orchestrator.py`, `skip_reason="structural_block"`), and on `/search` the
loop `continue`s before stage 3 (fold-expansion and confusable refusals likewise). Only
`finalize_quarantine` sets `injection_detected=True` for a stage-2 block. This spec keeps the skip.

## Goals

- Each content route (`retrieve`, `search`, `extract`) has an operator enforcement mode, default `enforce`
- In signals-only, 100% of results that would be withheld for content reasons are served with
  `quarantine_waived=true` (or, on `/search`, `blocked_reason` set); 0% are served unmarked
- A caller can require enforcement on a signals-only route; no request value can select signals-only
- A waived body is never written to the cache

## User Stories

### US-001: Operator enforcement mode per route and the caller's require-enforcement field

**Priority:** P1

**Description:** As an operator, I want to set each route to `enforce` or `signals_only`, and as a caller
I want to require enforcement for my request, so that the mode is the operator's choice and only ever
narrowed by the caller.

**Independent Test:** Can be fully tested through the resolver with route modes and request values; no
serving change yet.

**Implementation Hints:**
- Extend `pipeline/policy_core.py` (feature-policy-core US-002): `OperatorPolicy` gains
  `route_enforcement: Mapping[Route, Enforcement]` read from `policy.routes.{retrieve,search,extract}.enforcement`
  (`enforce` | `signals_only`, default `enforce`; unknown value refuses boot). `resolve` gains a `route`
  argument; `RequestPolicyInputs` gains `require_enforcement`; `EffectivePolicy` gains `enforcement`.
  Register the dotted keys in `KNOWN_CONFIG_KEYS`.
- Request field `require_enforcement: bool = False` on the `/retrieve` and `/search` request models and an
  optional form field on `/extract`. A boolean that can only tighten makes "loosen" unrepresentable.
- Response field `enforcement: Literal["enforce", "signals_only"]` on `RetrievedContent`,
  `SearchResponse` **and `ExtractedContent`** (`/extract`'s own model in `models.py`).
- The mode is **not** a cache-key input: only clean bodies are ever cached (US-002 guarantees it), so a
  clean body is the same in both modes; adding it would only split the cache.
- Regenerate the export, anchor and held golden; continuation line on the held entry (opened by
  feature-policy-core US-003).

**Acceptance Criteria:**
- [x] `policy.routes.<route>.enforcement` is read at boot, defaults to `enforce`, and an unknown value
      refuses boot with a closed token
- [x] `resolve(..., route=...)` returns `signals_only` only when the operator set it for that route and the
      request did not set `require_enforcement: true`
- [x] No request value produces `signals_only` on a route the operator left at `enforce` (test)
- [x] `RetrievedContent`, `SearchResponse` and `ExtractedContent` carry the effective `enforcement`, on
      fresh responses and `/retrieve` cache hits
- [x] Export, anchor and held golden regenerated
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-002: Serve flagged content on `/retrieve` and `/extract` in signals-only

**Priority:** P1

**Description:** As an operator who chose signals-only for `/retrieve` or `/extract`, I want a result that
would be quarantined served in full with its verdict, so that downstream code decides what to do.

**Independent Test:** Can be fully tested by sending a page that trips stage 2, one that trips stage 3, and
one with the classifier unavailable, on a signals-only route.

**Implementation Hints:**
- The three quarantine triggers: stage-2 BLOCKED, stage-3 INJECTION_DETECTED, `unavailable_blocked`. In
  signals-only build the normal response instead of calling `finalize_quarantine`, and **explicitly** set
  `injection_detected=True`, the same diagnostic label in `injection_spans` that quarantine would use,
  and `quarantine_waived=True` (new optional bool, default false, on `RetrievedContent` and
  `ExtractedContent`). Keep `structural_flags`, verdicts and `promptguard_state`.
- Stage 3 stays skipped after a stage-2 block. `skip_reason` is internal and `stage3_verdict` has only
  SAFE/INJECTION_DETECTED, so the wire signal is `promptguard_state="structural_blocked"`; update the
  `stage3_verdict` field description to say SAFE with that state means "not scanned".
- Where the mode plugs in: quarantine is applied inside `structure_sanitization_result`
  (`pipeline/stage4_structuring.py`), which calls `finalize_quarantine`. Pass the effective enforcement
  into it; on signals-only it builds the normal response and marks it. `SanitizationResult` gains
  `quarantine_waived: bool`. Extract the diagnostic-label choice from `finalize_quarantine` into a shared
  helper used by both paths. The orchestrator's quarantine log (keyed on `injection_detected`) checks
  `quarantine_waived` first.
- Never cache a waived body: add an explicit `not content.quarantine_waived` condition to the cache-write
  guard in `orchestrator.py` (step 8, beside `not content.injection_detected`) and pin it with a test for
  each trigger, the stage-2 case especially.
- The "Content quarantined … returning content-free response" log line must not fire on the waived path;
  log a distinct closed token instead.
- `/extract` keeps UNTRUSTED + fail-closed; signals-only serves its flagged text with the marker.
- Other content refusals stay refusals in every mode: the PromptGuard budget 422, the HTML-worker and PDF
  422s, fetch errors, the blocklist 422 and SSRF refusals.
- A trusted-tier `/retrieve` skips stage 3 but stage 2 can still block it; in signals-only that block is
  served waived like any other.
- `stage4_structuring.py` and `orchestrator.py` are hashed: record rotations.

**Acceptance Criteria:**
- [x] On a signals-only route each of the three triggers serves the extracted body with
      `injection_detected=true`, `quarantine_waived=true` and the diagnostic label quarantine would have used
- [x] A stage-2-blocked page served waived carries `promptguard_state="structural_blocked"` (the wire field
      that says stage 3 did not run); no new `stage3_verdict` value is added
- [x] A waived body is never written to the cache, for each trigger (test with a stub storage)
- [x] On an `enforce` route, or with `require_enforcement: true`, all three still quarantine, and the
      response is unchanged apart from the new fields at their enforce values (`enforcement: "enforce"`,
      `quarantine_waived: false`)
- [x] The budget 422, worker/PDF 422s, fetch errors, blocklist 422 and SSRF refusals are unchanged in
      signals-only
- [x] Revision rotations recorded with read-only revert controls; export, anchor and held golden regenerated
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-003: Keep flagged results on `/search` in signals-only

**Priority:** P1

**Description:** As an operator who chose signals-only for `/search`, I want results that would be omitted
for content reasons kept, marked and counted.

**Independent Test:** Can be fully tested with stubbed provider results that trip stage 2, stage 3 and the
unavailable classifier.

**Implementation Hints:**
- Content omission reasons: `structural_blocked` (including fold-expansion and confusable refusals),
  `injection_detected`, `promptguard_unavailable`. `blocked_url` is a network/policy omission and stays an
  omission in every mode.
- Kept results get a new per-result `blocked_reason` (the omission token it would have had) and
  `suspicious=True`. Stage 3 stays skipped after a stage-2 block, as on `/retrieve`.
- Edit sites: the three `continue` omission branches in the `/search` loop in `orchestrator.py` (stage-2
  block, fold/confusable refusal, stage-3 injection/unavailable) — grep for `omitted_by_reason`.
- Kept stage-2-blocked results were not scanned: count them in `unscanned_results`, and keep
  `promptguard_unavailable` meaning what it means today (the classifier state), so `suspicious`'s
  "treat as unscanned" guidance stays correct.
- `omitted_by_reason` counts only real omissions; a new `flagged_results` total counts kept ones.
- Update the `suspicious` field description: it no longer means only "below threshold but above 0.5".
- The kept result carries the normalised wire form the route already produces.

**Acceptance Criteria:**
- [x] On a signals-only `/search`, each content-reason result is kept with `blocked_reason` set to the token
      it would have been omitted under and `suspicious=true`
- [x] `blocked_url` results are still omitted in signals-only
- [x] `flagged_results` equals the number of kept-and-marked results; `omitted_by_reason` no longer counts them
- [x] Kept stage-2-blocked results are counted in `unscanned_results`
- [x] On an `enforce` `/search` the response is unchanged apart from the new fields at their enforce values
- [x] Export, anchor and held golden regenerated; any rotation recorded
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-004: Contract continuation, metrics, health and operator docs

**Priority:** P2

**Description:** As an operator, I want the mode documented, counted and visible in `/health`.

**Independent Test:** Can be verified by reading the held contract entry, `docs/configuration.md`,
`/health` and `/metrics` after a signals-only request.

**Implementation Hints:**
- Held entry continuation naming `enforcement`, `require_enforcement`, `quarantine_waived`,
  `blocked_reason`, `flagged_results`; update the `injection_detected` field description: on a
  signals-only route it no longer implies a withheld body — read `quarantine_waived`.
- Counters: a nested `served_flagged` group under the policy metrics group with one field per route
  (`retrieve`, `search`, `extract`), matching how existing metrics groups nest; pinned in
  `tests/test_contract_metrics.py`. Increment where the waived response or kept result is built.
- `/health` lists signals-only routes in a new `signals_only_routes` field (empty by default) — an
  operator choice, loud but not a degraded reason.
- Poppy handoff note in `docs/bootstrap-notes.md`: Poppy should send `require_enforcement: true` until it
  handles `quarantine_waived`.

**Acceptance Criteria:**
- [x] The held entry names every field and token this spec adds and the `injection_detected` caveat
- [x] `/metrics` counts served-flagged results per route
- [x] `/health` lists signals-only routes (empty list by default)
- [x] `docs/configuration.md` documents the mode, its default, what is served, the consumer warning, and
      that network controls and other refusals are unaffected
- [x] The Poppy handoff note exists
- [x] Export, anchor and held golden regenerated
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

## Edge Cases

- Trusted-tier `/retrieve` blocked by stage 2 in signals-only: served waived (US-002)
- Signals-only with the classifier absent at boot: every non-trusted result is served waived
  (`unavailable_blocked`); `/health` already reports the degraded classifier (US-002)
- A `/retrieve` cache hit on a signals-only route: only clean bodies are cached, so a hit is clean;
  `enforcement` is stamped on it (US-001, US-002)
- Operator switches a route's mode between restarts: cached bodies are clean in both modes (US-001)

## Out of Scope

- A caller-selectable signals-only mode (ruled out by the owner)
- A global switch (per route only)
- Running stage 3 on stage-2-blocked pages
- Changing what stage 2 or stage 3 detect

## Assumptions

- Signals-only is for operators who accept the risk; the default stays `enforce` on every route
- `/health` listing signals-only routes is enough loudness

## Technical Considerations

- Hashed sources: `pipeline/stage4_structuring.py`, `pipeline/orchestrator.py`, `pipeline/contract.py`.

## Related Documentation

- [feature-policy-core.md](feature-policy-core.md)
- [contract/GOVERNANCE.md](../../contract/GOVERNANCE.md) rulings (m) and (o)

## Implementation Notes

## Refinement Notes

### Research Findings

**Decision:** `require_enforcement: bool` rather than an enum request field — makes "loosen"
unrepresentable.

**Decision:** Keep the stage-3 skip after a stage-2 block; set the markers explicitly; add an explicit
never-cache condition on `quarantine_waived`.
**Rationale:** Validation round 1 (five reviewers) found stage 3 is skipped on a stage-2 block and only
`finalize_quarantine` sets `injection_detected`; relying on the existing cache guard would have cached a
hostile body. Running stage 3 on blocked pages would add classifier load for no served benefit.
**Source:** `pipeline/orchestrator.py` (`skip_reason="structural_block"`, the `/search` loop's `continue`,
the step-8 cache guard).

### Scope Adjustments

- Round 1: `ExtractedContent` added; byte-identical criteria reworded; mode removed from the cache key;
  trusted-tier edge case corrected; other refusals named.

### Decisions Made

## Clarifications

### Session 2026-12-25
- Q: What should signals-only mean, and who can set it? → A: Operator, per route. A blocked result is
  served in full with `injection_detected=true`, its verdicts and a marker; a caller can ask for enforce
  on a signals-only route, never the reverse. Network controls unaffected.
- Validation round 1: 4 criticals (stage-3 skip, cache replay, `ExtractedContent`) folded in.
