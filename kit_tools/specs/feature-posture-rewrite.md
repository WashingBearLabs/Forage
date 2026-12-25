<!-- Template Version: 2.8.0 -->
---
feature: posture-rewrite
status: active
session_ready: true
depends_on: [signals-only, api-token, session-policy-schema]
vision_ref: "T4.1 — rewrite the README / SECURITY posture to the guarantee/detection split"
type: epic-child
size: M
epic: forage-policy-core
epic_seq: 5
epic_final: true
created: 2026-12-25
updated: 2026-12-25
---

# Feature Spec: Posture Rewrite — The Guarantee/Detection Split, Everywhere It Is Stated

## Overview

The docs say Forage is "not a trust boundary" and ships "no authentication" in roughly forty places across
the README, root `SECURITY.md`, `docs/`, `kit_tools/`, the served OpenAPI descriptions, compose comments
and tests that assert the wording. After specs 1–4 that is no longer true. This spec rewrites the posture
to the vision's split (`PRODUCT_VISION.md` "Honest posture" box): network controls are guarantees, model
actions are enforced but not a network guarantee, content controls are detection enforced by default,
screenshots are unsanitised, and an allowed destination receives what is sent. It also records the
superseded decisions and fixes the stale "authenticated" comments the inventory found.

## Goals

- Zero remaining statements of "not a trust boundary" or "no authentication" as current fact in the
  files listed below (grep-backed)
- README, root `SECURITY.md` and `kit_tools/arch/SECURITY.md` each state all five posture points
- No doc claims content controls catch everything; each that describes them cites the measured miss rate
- The superseded decisions are recorded in `arch/DECISIONS.md`

## User Stories

### US-001: README, root SECURITY.md and operator docs

**Priority:** P1

**Description:** As a self-hosting operator, I want the README and security policy to say what Forage
guarantees, what it detects, and how to turn on the token and signals-only, so that I can judge it
honestly.

**Independent Test:** Can be verified by reading the three files and running the grep check; delivers the
public posture.

**Implementation Hints:**
- Sites from the inventory: `README.md` 7-9, 14-22, 26, 105; `SECURITY.md` 4, 52-60, 85-89, 100;
  `config.yaml` 45-47; `docs/configuration.md` 14-20, 58-59, 65-87 (80-83 "Forage will not grow it"),
  374; `docs/corpus.md` 403-405.
- Source text: `kit_tools/PRODUCT_VISION.md` "Honest posture" box (keep its citations: the corpus result
  0/372 and 15/372, Anthropic 2025-11-24, Brave 2025-10-21).
- Today's product has no browser; describe the browser points as the direction ("when the browser tier
  ships") rather than as shipped features.
- Doc story: no test criteria beyond the doc tests that already read these files.

**Acceptance Criteria:**
- [ ] README states the five posture points, the optional token and the signals-only mode, and keeps the
      private-network deployment advice
- [ ] Root `SECURITY.md` states the guarantee/detection split and how to report a bypass of a network
      control (a release-blocking class)
- [ ] `docs/configuration.md` and `config.yaml` comments no longer say Forage will not grow auth
- [ ] `git grep -n -i "not a trust boundary\|no authentication"` over README.md, SECURITY.md, config.yaml
      and docs/ returns only historical records (bootstrap notes, dated decisions)
- [ ] `uv run pytest tests/test_corpus_docs.py tests/test_governance_docs.py` passes

### US-002: Served descriptions, compose comments and the tests that assert the wording

**Priority:** P1

**Description:** As a consumer reading the OpenAPI document, I want the served descriptions to match the
new posture, so that the contract does not contradict the README.

**Independent Test:** Can be verified by regenerating the export and running the contract and compose
tests.

**Implementation Hints:**
- Served text: `retrieval_app.py` 1086, 1909, `_APP_DESCRIPTION` 2106-2124, 2680-2685; served in
  `contract/openapi.yaml` (577, 1703-1714, 1725-1727). Regenerate with
  `uv run python -m scripts.export_contract` — a document-only change (PATCH within the held MINOR
  window; note it on the held entry).
- Compose comments: `compose/minimal.yml` 45, 96; `compose/full.yml` 29, 68. `contract_smoke.py` 105.
- Tests asserting the wording: `tests/test_compose_fragments.py` 35, 249-303;
  `tests/test_contract_metrics.py` 797, 804-831; `tests/test_corpus_docs.py` 67;
  `tests/test_governance_docs.py` 489; fixture `tests/fixtures/contract/unregenerated_openapi.yaml`
  1702-1726 (generated: it is the drift check's own failure case, `contract/openapi.yaml` minus one
  property — regenerate it the way `tests/test_contract_export.py:13` describes, never hand-edit).
- Stale comments calling `/extract` "authenticated": `pipeline/orchestrator.py:978`,
  `pipeline/retrieve_limits.py:5`. A comment-only edit in `orchestrator.py` still rotates the revision —
  record it.

**Acceptance Criteria:**
- [ ] Served descriptions state the new posture; `contract/openapi.yaml` and its anchor are regenerated
      and `tests/test_contract_export.py` passes
- [ ] Compose comments and `contract_smoke.py` match the new posture
- [ ] Tests that asserted the old wording assert the new wording (not deleted)
- [ ] The two stale "authenticated" comments are corrected; any rotation is recorded
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-003: Internal docs and the decision records

**Priority:** P1

**Description:** As a future maintainer, I want the architecture docs to describe the policy core and the
DECISIONS log to record what it superseded, so that the "why" survives.

**Independent Test:** Can be verified by reading `arch/DECISIONS.md` and the listed docs.

**Implementation Hints:**
- `kit_tools/arch/SECURITY.md` 19, 24, 40, 61, 516, 669, 702, 715, 730; `kit_tools/arch/INFRA_ARCH.md`
  240-242; `kit_tools/arch/SERVICE_MAP.md` 21, 76, 411; `kit_tools/docs/API_GUIDE.md` 32-34, 61, 409;
  `kit_tools/docs/MONITORING.md` 54, 123, 220 (stale "authenticated"), 380;
  `kit_tools/docs/DEPLOYMENT.md` 33; `kit_tools/AGENT_README.md` 139-140, 253 (cites
  `arch/patterns/AUTH.md`, which does not exist — point it at the token section instead);
  `kit_tools/SYNOPSIS.md` 14-22; `kit_tools/arch/CODE_ARCH.md` (add `pipeline/policy_core.py`,
  `pipeline/session_policy.py`, the token module).
- DECISIONS: a 2026-12-25-or-later entry recording the policy core (operator owns trust; caller narrows
  only; signals-only operator per route; optional token; session snapshot as T4.3's payload), marking the
  2026-11-30 "no auth"/"not a trust boundary" items and the old caller-trust behaviour as superseded, with
  forward pointers on the older entries (as the 2026-12-23 entry did).
- Update `PRODUCT_VISION.md` T4.1 status and Feature Spec(s) line.

**Acceptance Criteria:**
- [ ] Every listed internal doc describes the current posture; `git grep` for the two phrases over
      `kit_tools/` returns only dated historical records
- [ ] `arch/DECISIONS.md` has the new entry and forward pointers on each superseded entry
- [ ] `CODE_ARCH.md` lists the new modules
- [ ] `AGENT_README.md` no longer cites a missing file
- [ ] `PRODUCT_VISION.md` T4.1 points at this epic

## Edge Cases

- Historical records (bootstrap notes, dated DECISIONS entries, archived specs) keep their original
  wording; only current-fact statements change (all stories)
- The browser is not shipped: posture text about it is future tense (US-001)

## Out of Scope

- Any behaviour change (specs 1–4 own behaviour)
- Rewriting historical entries

## Assumptions

- Specs 1–4 are merged before this spec runs, so the docs describe shipped behaviour

## Technical Considerations

- `retrieval_app.py` is not hashed; `orchestrator.py` is (comment edits rotate).
- The openapi regeneration is a document change: PATCH-class, recorded on the held entry.

## Related Documentation

- [PRODUCT_VISION.md](../PRODUCT_VISION.md) "Honest posture"
- [arch/DECISIONS.md](../arch/DECISIONS.md) 2026-11-30, 2026-12-23

## Implementation Notes

## Refinement Notes

### Research Findings

**Decision:** Use the inventory's site list as the rewrite checklist.
**Rationale:** The 2026-12-25 inventory found the posture stated across README, root SECURITY, docs/,
kit_tools/, served descriptions, compose and tests; missing one leaves a contradiction.
**Source:** policy-surface inventory, 2026-12-25.

### Scope Adjustments

### Decisions Made

## Clarifications

### Session 2026-12-25
- Q: (none new) → posture content comes from the vision's "Honest posture" box (owner rulings 2026-12-23).
