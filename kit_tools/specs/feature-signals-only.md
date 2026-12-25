<!-- Template Version: 2.8.0 -->
---
feature: signals-only
status: active
session_ready: true
depends_on: [policy-core]
vision_ref: "T4.1 — Enforcing posture & policy core (scope of signals-only)"
type: epic-child
size: M
epic: forage-policy-core
epic_seq: 2
epic_final: false
created: 2026-12-25
updated: 2026-12-25
---

# Feature Spec: Signals-Only — An Operator Per-Route Mode That Serves Flagged Content With Its Verdict

## Overview

The vision makes content controls "detection, enforced by default", with an operator setting to drop a
route to signals-only. Today a block always withholds: `/retrieve` and `/extract` return the quarantine
shape (`finalize_quarantine`, `pipeline/stage4_structuring.py:182-214`: `title=None`, fixed notice body,
`injection_detected=True`), and `/search` omits the result and counts it (`orchestrator.py:2032-2165`).
Some deployments (a research pipeline, an operator studying attacks) want the content and the verdict
together. This spec adds that as an **operator-only, per-route** mode. Network controls (SSRF, domain
policy, the blocklist 422) are never affected.

## Goals

- Each content route (`retrieve`, `search`, `extract`) has an operator enforcement mode, default `enforce`
- In signals-only, 100% of results that would be withheld are served with a machine-readable marker and
  their verdicts; 0% are served unmarked
- A caller can require enforcement on a signals-only route; no request value can select signals-only
- Signals-only bodies are never written to the cache

## User Stories

### US-001: Operator enforcement mode per route, and the caller's require-enforcement field

**Priority:** P1

**Description:** As an operator, I want to set each route to `enforce` or `signals_only`, and as a caller I
want to require enforcement for my request, so that the mode is the operator's choice and only ever
narrowed by the caller.

**Independent Test:** Can be fully tested through the resolver with route modes and request values;
delivers the resolved mode with no serving change yet.

**Implementation Hints:**
- Extend `OperatorPolicy`/`EffectivePolicy` in `pipeline/policy_core.py` (feature-policy-core US-002) with
  `policy.routes.{retrieve,search,extract}.enforcement: enforce | signals_only` (default `enforce`; an
  invalid value refuses boot).
- Request field: `require_enforcement: bool = False` on the `/retrieve` and `/search` request models
  (`models.py:273`, `:361`); `/extract` takes form fields (`retrieval_app.py:2671-2679`) — add it as an
  optional form field. A boolean that can only tighten avoids a request value that would mean
  "loosen".
- Response field: `enforcement: Literal["enforce", "signals_only"]` on `RetrievedContent` and
  `SearchResponse`, the effective mode — new optional field, MINOR under ruling (o) from
  feature-policy-core US-001.
- The mode is part of the cache policy fingerprint (`cache.py:127`).

**Acceptance Criteria:**
- [ ] `policy.routes.<route>.enforcement` is read at boot, defaults to `enforce`, and an unknown value
      refuses boot with a closed token
- [ ] `resolve` returns `signals_only` only when the operator set it and the request did not set
      `require_enforcement: true`
- [ ] No request value produces `signals_only` on a route the operator left at `enforce` (test)
- [ ] Every content response carries the effective `enforcement` value, fresh and cached
- [ ] The effective mode is an input to `cache_policy_fingerprint`
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-002: Serve flagged content on `/retrieve` and `/extract` in signals-only

**Priority:** P1

**Description:** As an operator who chose signals-only for `/retrieve` or `/extract`, I want a result that
would be quarantined served in full with its verdict, so that downstream code decides what to do with it.

**Independent Test:** Can be fully tested by sending a page that trips stage 2, one that trips stage 3,
and one with the classifier unavailable, on a signals-only route; delivers the served-flagged shape.

**Implementation Hints:**
- The three quarantine triggers are stage-2 BLOCKED, stage-3 INJECTION_DETECTED and
  `unavailable_blocked` (`stage4_structuring.py:182-214`). In signals-only, build the normal response
  instead of calling `finalize_quarantine`, keep `injection_detected=True`, `injection_spans` with the
  same diagnostic label, `structural_flags`, verdicts and `promptguard_state`, and set a new
  `quarantine_waived: true` (optional bool, default false) so a consumer can never mistake it for a clean
  result.
- Stage 3 still runs; signals-only changes what is served, never whether classification happens.
- `/extract` keeps UNTRUSTED + fail-closed; signals-only serves its flagged text with the marker.
- Never cache a `quarantine_waived` body. The cache write already requires `not content.injection_detected`
  (`orchestrator.py:~813-820`), and a waived body keeps `injection_detected=True`, so the existing rule
  covers it — keep it that way and pin it with a test.
- `stage4_structuring.py` and `orchestrator.py` are hashed: record rotations. Ruling (m) treats which text
  a quarantined response carries as a sanitizer outcome; signals-only is a *declared mode*, covered by
  ruling (o).

**Acceptance Criteria:**
- [ ] On a signals-only route, each of the three triggers serves the extracted body with
      `injection_detected=true`, `quarantine_waived=true` and the same diagnostic label quarantine would
      have used
- [ ] On an `enforce` route, or with `require_enforcement: true`, all three still quarantine exactly as
      before (byte-identical to the pre-spec quarantine response)
- [ ] A `quarantine_waived` body is never written to the cache (test with a stub storage)
- [ ] Network refusals (blocklist 422, SSRF refusals, fetch errors) are unchanged in signals-only
- [ ] Revision rotations are recorded with read-only revert controls
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-003: Keep flagged results on `/search` in signals-only

**Priority:** P1

**Description:** As an operator who chose signals-only for `/search`, I want results that would be
omitted for content reasons kept, marked and counted, so that the caller sees them with their verdict.

**Independent Test:** Can be fully tested with stubbed provider results that trip stage 2, stage 3 and the
unavailable classifier; delivers kept-and-marked search results.

**Implementation Hints:**
- Content omission reasons: `structural_blocked`, `injection_detected`, `promptguard_unavailable`
  (`orchestrator.py:2032-2040`, `:2077-2090`, `:2142-2158`). `blocked_url` is a network/policy omission
  and stays an omission in every mode.
- Kept results get a new per-result `blocked_reason` (the omission token it would have had) and
  `suspicious=True`; `omitted_by_reason` counts only real omissions, and a new
  `flagged_results` total counts kept ones.
- Fold-expansion and confusable refusals are structural blocks (`orchestrator.py:2077-2090`); in
  signals-only they are kept and marked like any stage-2 block.

**Acceptance Criteria:**
- [ ] On a signals-only `/search`, each content-reason result is kept with `blocked_reason` set to the
      token it would have been omitted under, and `suspicious=true`
- [ ] `blocked_url` results are still omitted in signals-only
- [ ] `flagged_results` equals the number of kept-and-marked results; `omitted_by_reason` no longer counts
      them
- [ ] On an `enforce` `/search` the response is byte-identical to before for the same inputs
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-004: Contract continuation, metrics and operator docs

**Priority:** P2

**Description:** As an operator, I want the mode documented and counted, so that I know when content is
being served flagged.

**Independent Test:** Can be verified by reading the held contract entry, `docs/configuration.md` and
`/metrics` after a signals-only request.

**Implementation Hints:**
- Continuation line on the held contract entry (from feature-policy-core US-005) naming `enforcement`,
  `require_enforcement`, `quarantine_waived`, `blocked_reason`, `flagged_results`; regenerate
  `contract/openapi.yaml` and anchor.
- Counter `policy.served_flagged.<route>` pinned in `tests/test_contract_metrics.py`.
- `/health` advertises any route in signals-only (a new field, e.g. `signals_only_routes`), so the mode is
  loud (invariant 5: degradation is loud) — an operator choice, so not a degraded reason.

**Acceptance Criteria:**
- [ ] The held contract entry names every field and token this spec adds; openapi and anchor regenerated
- [ ] `/metrics` counts served-flagged results per route
- [ ] `/health` lists the routes in signals-only (empty list by default)
- [ ] `docs/configuration.md` documents the mode, its default, what is served, and that network controls
      are unaffected
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

## Edge Cases

- Trusted-tier `/retrieve` (PromptGuard skipped): nothing to waive; `quarantine_waived` false (US-002)
- Signals-only with the classifier absent at boot: every result is served flagged
  (`unavailable_blocked` → waived); `/health` already reports the degraded classifier (US-002)
- A cache hit on a signals-only route: only clean bodies are ever cached, so a hit is clean;
  `enforcement` is stamped on the hit (US-001, US-002)
- Operator switches a route's mode between restarts: the fingerprint includes the mode, so old entries
  are not reused across modes (US-001)

## Out of Scope

- A caller-selectable signals-only mode (ruled out by the owner)
- A global switch (per route only)
- Changing what stage 2 or stage 3 detect

## Assumptions

- Signals-only is for operators who accept the risk; the default stays `enforce` on every route
- `/health` listing signals-only routes is enough loudness; it is not a degraded state

## Technical Considerations

- Hashed sources: `pipeline/stage4_structuring.py`, `pipeline/orchestrator.py`, `pipeline/contract.py`.
- The quarantine response stays byte-identical on `enforce` routes; pin with a golden comparison.

## Related Documentation

- [feature-policy-core.md](feature-policy-core.md)
- [contract/GOVERNANCE.md](../../contract/GOVERNANCE.md) ruling (m) and the new (o)

## Implementation Notes

## Refinement Notes

### Research Findings

**Decision:** `require_enforcement: bool` rather than an enum request field.
**Rationale:** A boolean that can only tighten makes "loosen" unrepresentable in a request.
**Alternatives considered:** `enforcement: "enforce" | "signals_only"` on the request with a 422 for the
loosening value — rejected, it puts a refusal path on the wire for no gain.

**Decision:** Keep flagged `/search` results with `blocked_reason`; never cache waived `/retrieve` bodies.
**Rationale:** Matches the existing never-cache rule for quarantined bodies (`orchestrator.py:816`) and
the existing omission vocabulary (`orchestrator.py:2032-2165`).

### Scope Adjustments

### Decisions Made

## Clarifications

### Session 2026-12-25
- Q: What should signals-only mean, and who can set it? → A: Operator, per route. A blocked result is
  served in full with `injection_detected=true`, its verdicts and a marker; a caller can ask for enforce
  on a signals-only route, never the reverse. Network controls unaffected.

## Open Questions

- [ ] Should signals-only `/search` keep a flagged result's snippet as-is, or still apply the
      fold/confusable-refused text handling? Non-blocking: US-003 serves the normalised wire form the
      route already produces.
