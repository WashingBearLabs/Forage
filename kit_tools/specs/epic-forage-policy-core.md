<!-- Template Version: 2.1.0 -->
<!-- Seeding:
  explorer_focus: none
  required_sections: []
  skip_if: always
  note: Created via plan-epic, not auto-seeded
-->
---
epic: forage-policy-core
status: completed
vision_ref: "T4.1 — Enforcing posture & policy core (PRODUCT_VISION.md, revised 2026-12-23; Phase 7)"
created: 2026-12-25
updated: 2026-12-27
---

# Epic: Policy Core — One Enforcing Policy Model, an Optional Token, and an Honest Posture

> Planned 2026-12-25 with `/kit-tools:plan-epic`, after the browser egress spike merged (PR #57) and the
> owner accepted its four recommendations (`arch/DECISIONS.md` 2026-12-24). This is T4.1, the foundation
> every other Tier 4 area reads. Validate with `/kit-tools:validate-epic` before executing.

## Goal

Make Forage's enforcing-gateway posture true and configurable in one place. Today policy is resolved in
several places, and a **caller can loosen it** in four ways: turn `promptguard_fail_closed` off, raise
the threshold to the ceiling (which ships at 1.0), exempt its own target through `trusted_domains`
(PromptGuard skipped), or through `verified_domains` (fail open when the classifier is unavailable). The
two operator bounds that exist ship at values that impose nothing. This epic introduces one resolved
policy model in which **the operator sets policy and a caller may only narrow it**, flips the shipped
defaults to enforcing, adds an operator-only per-route **signals-only** mode, adds the **optional runtime
bearer token**, pins the **read/act origin-set schema** and the per-session policy snapshot that the
egress proxy (T4.3) and interactive sessions (T4.5) will carry, and rewrites the docs to the
guarantee/detection split. Completing it unblocks T4.2 (MCP surface) and T4.3 (egress proxy).

## Decomposition

| Seq | Feature Spec | Status | Dependencies |
|-----|-------------|--------|--------------|
| 1 | [feature-policy-core.md](feature-policy-core.md) | Planned | None |
| 2 | [feature-signals-only.md](feature-signals-only.md) | Planned | feature-policy-core |
| 3 | [feature-api-token.md](feature-api-token.md) | Planned | feature-policy-core |
| 4 | [feature-session-policy-schema.md](feature-session-policy-schema.md) | Planned | feature-policy-core |
| 5 | [feature-posture-rewrite.md](feature-posture-rewrite.md) | Planned | feature-signals-only, feature-api-token, feature-session-policy-schema |

Spec 1 classifies the contract impact first (US-001, a GOVERNANCE ruling written before any code), then
builds the operator policy block and the narrow-only resolver, wires all three content routes to it, and
flips the defaults in a story of its own. Specs 2–4 each read the resolved policy and are independent of
one another; they are sequenced only so that each lands its own continuation of the one contract entry.
Spec 5 rewrites the posture once everything it describes exists.

## Completion Criteria

- [x] All five feature specs completed and archived
- [x] No request field can widen operator policy: a test per former widening path (fail-closed off,
      threshold above the operator value, caller `trusted_domains`, caller `verified_domains`) shows the
      effective policy equals the operator's
- [x] With an unmodified `config.yaml`, a classifier-unavailable `/retrieve` and `/search` request is
      quarantined or omitted whatever the request asks for
- [x] The contract impact is classified in `contract/GOVERNANCE.md` before the first code story merges,
      and the bump is the one the classification names (expected MINOR)
- [x] With `FORAGE_API_TOKEN` unset every route behaves exactly as before the epic; with it set, every
      route except `/health` answers 401 without the token
- [x] No log line, `/health` or `/metrics` field, error body or exception text contains the token
- [x] The read/act origin-set schema and the per-session snapshot exist in code with round-trip tests
- [x] README, root `SECURITY.md` and `kit_tools/arch/SECURITY.md` state the guarantee/detection split;
      no doc still says "not a trust boundary" or "no authentication" as current fact
- [x] The Poppy handoff (trusted/verified lists move to operator config) is recorded in
      `docs/bootstrap-notes.md`

## Notes

- **Completed 2026-12-27:** guarded run, 18/18 stories in 23 attempts and 48 sessions; merged as PR #64
  (`213a530`), contract 1.9.0 unreleased. signals-only US-001 timed out three times at size M and passed
  once the remaining specs were raised to L. Epic validation: one critical (stale allowlist path, fixed in
  the run), two warnings (one closed as documented behaviour; the duplicated signals-only branches in the
  hashed `orchestrator.py` stay open as AUDIT 2026-12-27-010).

- **Owner rulings (2026-12-25), recorded in each spec's Clarifications:**
  - Operator owns trust: new operator-side trusted/verified lists; caller lists may only downgrade.
    Defaults flip to enforcing (fail-closed floor on, threshold ceiling equal to the configured
    threshold) immediately. MINOR, compatibility window **waived** as in the 2026-10-06 86M ruling
    (Poppy is the only known consumer).
  - Signals-only is operator-only, per route. A caller may ask for enforcement on a signals-only route,
    never the reverse.
  - The token guards every route except `/health`, including `/metrics` and FastAPI's docs pages.
  - Propagation: the schema and snapshot ship in code here; the registration channel and credential
    binding are built by T4.3 (the shape the spike proved).
- **Poppy impact (handoff, not a blocker):** Poppy's settings page (`clients/web/src/pages/CoreRetrievalSettings.tsx`)
  sends `trusted_domains`, `verified_domains` and `promptguard_threshold` per request. After this epic
  those can only narrow, so Poppy must write its trusted/verified lists and threshold into Forage's
  operator config (`FORAGE_CONFIG_OVERLAY`). Poppy is single-user, so its user is the operator.
- **Sequencing with TLS:** the build order is TLS → T4.1. Both bump the contract MINOR and both touch
  `pipeline/contract.py` and `orchestrator.py` (hashed sources). Whichever merges second rebases and takes
  the next MINOR (1.9.0 if TLS's 1.8.0 lands first). Specs name "the next MINOR", never a number.
- **Revision rotations:** stories that move a hashed source (`pipeline/contract.py`,
  `pipeline/orchestrator.py`, `pipeline/stage3_promptguard.py`, `pipeline/stage4_structuring.py`, …)
  record the rotation in `docs/bootstrap-notes.md` and the GOTCHAS table **only** (CLAUDE.md
  "Coexistence" section), with the read-only revert controls the previous epics used.
- **Out of the epic:** the MCP surface (T4.2), the proxy and its registration channel (T4.3), the
  browser (T4.4), and act-set enforcement (T4.5).
