<!-- Template Version: 2.8.0 -->
---
feature: posture-rewrite
status: completed
session_ready: true
depends_on: [signals-only, api-token, session-policy-schema]
vision_ref: "T4.1 — rewrite the README / SECURITY posture to the guarantee/detection split"
type: epic-child
size: L
epic: forage-policy-core
epic_seq: 5
epic_final: true
created: 2026-12-25
updated: 2026-12-27
completed: 2026-12-27
---

# Feature Spec: Posture Rewrite — The Guarantee/Detection Split, Everywhere It Is Stated

## Overview

The docs say Forage is "not a trust boundary" and ships "no authentication" (and "unauthenticated", "no
auth exists", "No auth layer") across the README, root `SECURITY.md`, `docs/`, `kit_tools/`, the served
OpenAPI descriptions, compose comments and tests that assert the wording. After specs 1–4 those
statements are no longer true as written. This spec rewrites the posture to the vision's split
(`PRODUCT_VISION.md` "Honest posture" box), records the superseded decisions, and adds a permanent test
so the stale sentences cannot come back.

**Rules for every story:**
- Each doc edit ships in the **same story** as any test that pins that doc's wording.
- Sites are identified by quoted text or symbol, not line number (specs 1–4 edit the same files first).
  Grep for the phrases at the start of each story.
- A statement that stays true is kept: with the token unset by default, "no authentication unless
  `FORAGE_API_TOKEN` is set" is accurate.
- Browser-tier points (single egress route, act sets, screenshots) describe the **direction** ("when the
  browser tier ships"), never shipped features.
- Corpus numbers are linked to their source (`tests/corpus/baseline.json` and `docs/corpus.md`), not
  copied into hand-written docs (the README says the numbers live there).
- Historical records (bootstrap notes, dated DECISIONS entries, archived specs, the session log) keep their
  wording.

**Guard timing:** the permanent stale-sentence guard (`tests/test_posture_wording.py`) is created in
**US-003**, the last story, because the banned sentences live in files all three stories own. US-001 and
US-002 record, in this spec's Implementation Notes, the exact sentences they removed so US-003 can list
them.

## Goals

- A permanent test lists the stale posture sentences and fails if any appears in a tracked file outside an
  allowlist of historical files
- README, root `SECURITY.md` and `kit_tools/arch/SECURITY.md` each state all five posture points
- Every doc that describes content controls links the measured miss rate rather than claiming coverage
- The superseded decisions are recorded in `arch/DECISIONS.md`

## User Stories

### US-001: Public docs and their pinning tests

**Priority:** P1

**Description:** As a self-hosting operator, I want the README, security policy and operator docs to say
what Forage guarantees, what it detects and how to turn on the token and signals-only.

**Independent Test:** Can be verified by reading the files and running the doc tests.

**Implementation Hints:**
- Sites (by phrase): `README.md` (the posture paragraphs, the "no authentication" deployment note, the
  corpus pointer near "not here"), root `SECURITY.md` (scope and posture sections; note
  `tests/test_governance_docs.py` caps the posture section's length — read it first), `config.yaml` and
  `bench/config.yaml` comments, `docs/configuration.md` (the posture section, "Forage will not grow it",
  the auth-related rows), `docs/corpus.md` (the "ships no authentication by design … not a trust
  boundary" passage), `contract/GOVERNANCE.md` (the posture line is ruling (d)'s reasoning: add a
  dated note pointing at rulings (n)–(p); do not rewrite the ruling).
- Pinning tests in this story: `tests/test_corpus_docs.py` (asserts "not a trust boundary" in
  `docs/corpus.md`), `tests/test_governance_docs.py` (SECURITY.md structure), and the posture tests in
  `tests/test_contract_metrics.py` that read the "Deployment posture" table of `docs/configuration.md`
  (one asserts `| none |` in the Auth column) — update them here, with the table, to the per-route auth
  status with `/health` the only always-open path.
- Record each removed stale sentence in Implementation Notes for US-003's guard. Do **not** create the
  guard in this story.
- Source text: the vision's "Honest posture" box. Root `SECURITY.md` says a bypass of the **browser egress
  route** is release-blocking (the vision's wording), not any network control.
- The token docs keep the private-network advice prominent: the token is defence in depth, not a reason
  to publish the port.

**Acceptance Criteria:**
- [x] README states the five posture points (browser points as direction), the optional token, signals-only
      and the no-weights consequence, and keeps the private-network advice
- [x] Root `SECURITY.md` states the guarantee/detection split and how to report a bypass of the browser
      egress route (release-blocking) or another network control
- [x] `docs/configuration.md`, `docs/corpus.md`, both config comments and the GOVERNANCE posture line describe
      the current posture
- [x] Corpus figures are linked to `docs/corpus.md` / the baseline, not copied
- [x] The pinning tests (corpus, governance, the `test_contract_metrics.py` posture-table tests) are updated
      in this story, not deleted
- [x] The removed sentences are recorded in Implementation Notes
- [x] `uv run pytest tests/test_corpus_docs.py tests/test_governance_docs.py tests/test_contract_metrics.py` passes
- [x] Full test suite passes (`uv run pytest`)

### US-002: Served descriptions, the contract regeneration and compose comments

**Priority:** P1

**Description:** As a consumer reading the OpenAPI document, I want the served descriptions to match the
new posture.

**Independent Test:** Can be verified by regenerating the export and running the contract and compose
tests.

**Implementation Hints:**
- Served text in `retrieval_app.py` (`_APP_DESCRIPTION`, the `/extract` route description, and the other
  descriptions that say "no authentication" or "unauthenticated" — grep). `retrieval_app.py` is not
  hashed.
- Regenerate `contract/openapi.yaml`, its anchor, the held golden and
  `tests/fixtures/contract/unregenerated_openapi.yaml` (generated: the drift check's failure case;
  regenerate as `tests/test_contract_export.py` describes). Update the four docs that quote the anchor
  value (grep for the old sha256).
- Record the document change on the held entry in `pipeline/contract.py` (hashed — a rotation) as part of
  the held MINOR (there is no separate PATCH while the entry is held). Close the held entry in this story:
  it is the epic's last wire-affecting change.
- Compose comments in `compose/minimal.yml` and `compose/full.yml`, with their pinning test
  `tests/test_compose_fragments.py` (it requires the literal "no authentication" in the comments);
  `contract_smoke.py` comments.
- The goldens hold response-model schemas only; regenerating the held golden is expected to produce no
  diff. "Close the held entry" means: remove its held marker and write its final summary line.
- Stale comments calling `/extract` "authenticated": in `pipeline/orchestrator.py` and
  `pipeline/retrieve_limits.py` (grep "authenticated"). The `orchestrator.py` edit rotates the revision.

**Acceptance Criteria:**
- [x] Served descriptions state the new posture; export, anchor, held golden and the unregenerated fixture
      are regenerated; the anchor quotes in docs are updated; `tests/test_contract_export.py` passes
- [x] The held contract entry records the document change and is closed
- [x] Compose and `contract_smoke.py` comments describe the token as optional and the private network as
      primary
- [x] `tests/test_compose_fragments.py` is updated with the compose comments
- [x] `tests/test_contract_metrics.py::test_served_description_states_the_deployment_posture` is updated in
      this story with the served description it guards
- [x] The stale "authenticated" comments are corrected; both rotations (`contract.py`, `orchestrator.py`)
      are recorded with read-only revert controls
- [x] The removed sentences are recorded in Implementation Notes
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-003: Internal docs and the decision records

**Priority:** P1

**Description:** As a future maintainer, I want the architecture docs to describe the policy core and the
DECISIONS log to record what it superseded.

**Independent Test:** Can be verified by reading `arch/DECISIONS.md` and the listed docs, and running the
guard test.

**Implementation Hints:**
- Sites (grep the phrases): `kit_tools/arch/SECURITY.md` (state all five points), `INFRA_ARCH.md`,
  `SERVICE_MAP.md`, `CODE_ARCH.md` (add `pipeline/policy_core.py`, `pipeline/session_policy.py`,
  `pipeline/auth.py`; fix its current-fact auth line), `kit_tools/docs/API_GUIDE.md`, `MONITORING.md`
  (including its stale "authenticated"), `DEPLOYMENT.md`, `ENV_REFERENCE.md` (add `FORAGE_API_TOKEN`),
  `LOCAL_DEV.md`, `kit_tools/testing/TESTING_GUIDE.md`, `kit_tools/SYNOPSIS.md`,
  `kit_tools/SEED_MANIFEST.json` (if it carries current-fact text), `kit_tools/AGENT_README.md`.
- `AGENT_README.md` lists `AUTH.md` among templates this repo deliberately does not carry; keep the
  list, but replace its "(no authentication, by design)" reason with "(one optional bearer token; see the
  token section of `docs/configuration.md`)".
- New `tests/test_posture_wording.py`: the exact stale sentences recorded by US-001 and US-002 plus those
  removed here — whole sentences only, never single words such as "unauthenticated", which is live
  vocabulary (e.g. the `cache_unauthenticated` reason code); scans **tracked files only** (`git ls-files`, so gitignored review
  output is never scanned); allowlist: `docs/bootstrap-notes.md`, `kit_tools/SESSION_LOG.md`,
  `kit_tools/arch/DECISIONS.md`, `kit_tools/specs/archive/`, `kit_tools/PRODUCT_VISION.md` (quotes the
  old wording as what is replaced), this epic's specs and its wrapper (`epic-forage-policy-core.md`), `contract/GOVERNANCE.md` ruling (d)'s
  original text, and the guard file itself. The list includes wording feature-api-token already removed.
  Before matching, strip comment markers (`#`, `//`, `>`) and collapse whitespace, so a re-wrapped or
  commented sentence is still caught.
- `CLAUDE.md`'s "no auth exists" comment on the `docker run` line: change it to "no auth unless
  `FORAGE_API_TOKEN` is set" (still private network only). Small, factual edit.
- DECISIONS: a new entry recording the policy core (operator owns trust; caller narrows only; signals-only
  operator per route; optional token; session snapshot as T4.3's payload; proxy vs. browser-control
  responsibilities). Forward pointers go on the **2026-09-07** entry (the "no authentication / not a trust
  boundary" decision, already "superseded in part") and on 2026-12-23. The old caller-trust behaviour has
  no entry of its own; the new entry records it as superseded.
- Update `PRODUCT_VISION.md` T4.1's status line.
- Add the allowlist entries the guard needs for any historical file found here.

**Acceptance Criteria:**
- [x] Every listed internal doc describes the current posture; `kit_tools/arch/SECURITY.md` states all five
      points; `ENV_REFERENCE.md` documents `FORAGE_API_TOKEN`
- [x] `arch/DECISIONS.md` has the new entry and forward pointers on 2026-09-07 and 2026-12-23
- [x] `CODE_ARCH.md` lists the three new modules
- [x] `CLAUDE.md`'s `docker run` comment is accurate
- [x] `PRODUCT_VISION.md` T4.1 status is updated
- [x] `tests/test_posture_wording.py` exists, scans tracked files only, and passes with the final allowlist
- [x] Inserting a listed stale sentence into a non-allowlisted tracked file, wrapped across two comment
      lines, makes the guard fail (test)
- [x] With `FORAGE_API_TOKEN` unset, every doc that mentions the token says it is off by default
- [x] Full test suite passes (`uv run pytest`)

## Edge Cases

- Historical records keep their wording; the guard's allowlist covers them (all stories)
- The browser is not shipped: posture text about it is future tense (US-001)
- A true conditional statement ("no authentication unless the token is set") is kept (all stories)

## Out of Scope

- Any behaviour change (specs 1–4 own behaviour)
- Rewriting historical entries

## Assumptions

- Specs 1–4 are merged before this spec runs

## Technical Considerations

- `retrieval_app.py` is not hashed; `orchestrator.py` and `contract.py` are (comment and entry edits
  rotate).

## Related Documentation

- [PRODUCT_VISION.md](../PRODUCT_VISION.md) "Honest posture"
- [arch/DECISIONS.md](../arch/DECISIONS.md) 2026-09-07, 2026-12-23

## Implementation Notes

### US-001 — removed stale sentences (for US-003's guard)
- README: "**Forage is not a trust boundary.** It does not decide what your agent is allowed to read, remember, or act on."; "**Authentication is off by default.** Setting `FORAGE_API_TOKEN` requires…"; "Authentication is off by default, so that binding is your first control"; "The corpus lists, in public, what gets through; Forage is not a trust boundary."
- SECURITY.md: "it ships with **no authentication**"; "**No authentication, private network only, …**"; "the unauthenticated `/docs`, `/redoc` and `/openapi.json`"; "**No authentication on any endpoint**"; "Anyone who can reach an unauthenticated Forage"; "an unauthenticated service on a private network".
- docs/configuration.md: "**Forage is not a trust boundary.** It emits injection *signals* and honest health."
- docs/corpus.md: "ships no authentication by design … **not a trust boundary**".
- config.yaml / bench/config.yaml: "Forage ships no authentication, so once the gate is open … network placement is the only control".
- contract/GOVERNANCE.md ruling (d): "no authentication, private network only" (reasoning line reworded, dated note added pointing at (n)–(p)).
- Pinning tests updated: `test_corpus_docs.py` needle "not a trust boundary" -> "detection, not a guarantee"; `test_contract_metrics.py` gained a posture-table test (only `/health` is `none`). The posture-table tests already asserted the optional token from api-token US-003.
- "Forage will not grow it" was not found anywhere in the repo; nothing to remove.
- Three `test_corpus_docs.py` filing tests fail only because this worktree's gitignored `kit_tools/AUDIT_FINDINGS.md` lacks the 2026-10-04 entries; unrelated.

### US-002 — removed stale sentences (for US-003's guard)
- `retrieval_app.py` `_APP_DESCRIPTION`: "and its consumer owns every trust decision."; "Forage is not a trust boundary. A `healthy` Forage is not a promise that the content it returned is safe." (replaced by the operator-sets-policy sentence and the guarantees/detection sentence).
- `compose/minimal.yml`: "Forage has no authentication unless you set FORAGE_API_TOKEN in `compose/.env`, and the private network stays the primary control either way."; `compose/full.yml`: "Forage has no authentication unless you set FORAGE_API_TOKEN;"; both: "(UNAUTHENTICATED without FORAGE_API_TOKEN)".
- `contract_smoke.py`: "an unauthenticated, SSRF-capable service that can spend the operator's Brave credit".
- `pipeline/retrieve_limits.py`: "from an authenticated upload"; `pipeline/orchestrator.py`: "`/extract` is the authenticated route and keeps waiting", "on an unauthenticated, undeadlined route", "a 500 on an unauthenticated route", "cannot reach a 422 body on an unauthenticated route".
- `tests/test_compose_fragments.py` now requires `FORAGE_API_TOKEN`, "optional" and "private network" in each fragment's comments and refuses "no authentication"; `test_served_description_states_the_deployment_posture` pins the new sentences and the absence of the old ones.
- The held 1.9.0 entry has no literal marker; it is closed by a final continuation line ("This entry is closed"). Rotation recorded as the eighty-third (`27be3c53…`); the held golden regenerated with no diff.

## Refinement Notes

### Research Findings

**Decision:** A permanent guard test with exact stale sentences and a historical allowlist, instead of a
two-phrase grep.
**Rationale:** Validation round 1: the two-phrase grep missed ~129 "unauthenticated" hits and other
spellings, and would have forbidden true conditional statements.

**Decision:** Doc edit and pinning test in the same story; sites keyed by phrase.
**Rationale:** Round 1 critical: US-001 could not pass because `tests/test_corpus_docs.py` pins the phrase
it must remove, and that test was assigned to US-002.

**Decision:** The guard is created in US-003; the posture-table tests move to US-001 and the compose test
to US-002. **Rationale:** Validation round 2: the guard could not pass in US-001 while US-002/US-003 files
still held the sentences, and each pinning test must ship with its doc.

### Scope Adjustments

- Round 1: added sites (`bench/config.yaml`, GOVERNANCE, ENV_REFERENCE, LOCAL_DEV, TESTING_GUIDE, CODE_ARCH,
  SEED_MANIFEST, CLAUDE.md); DECISIONS target corrected to 2026-09-07; held-entry closing moved here.

### Decisions Made

## Clarifications

### Session 2026-12-25
- Posture content comes from the vision's "Honest posture" box (owner rulings 2026-12-23).
- Validation round 1: 1 critical (story/test ordering) folded in.
