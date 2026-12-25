<!-- Template Version: 2.8.0 -->
---
feature: policy-core
status: active
session_ready: true
depends_on: []
vision_ref: "T4.1 — Enforcing posture & policy core"
type: epic-child
size: L
epic: forage-policy-core
epic_seq: 1
epic_final: false
created: 2026-12-25
updated: 2026-12-25
---

# Feature Spec: Policy Core — Operator Policy, Narrow-Only Resolution, Enforcing Defaults

## Overview

Forage has no central policy object. `/retrieve` and `/search` resolve fail-closed and threshold in
`_promptguard_policy_updates` (`retrieval_app.py:2505-2520`), domain lists in each handler
(`retrieval_app.py:2555-2573`, `:2819-2829`), the operator blocklist and the trust tier in the
orchestrator (`pipeline/orchestrator.py:455`, `:712-719`, `:2236-2258`), and `/extract` hard-codes its own
(`retrieval_app.py:2711-2724`, `orchestrator.py:898-901`). A caller can widen policy four ways:
`promptguard_fail_closed: false` (allowed while `promptguard_fail_closed_floor` is `false`, its default),
`promptguard_threshold` up to `promptguard_threshold_ceiling` (default 1.0, at which the max-score rule
can never fire), `trusted_domains` (TRUSTED tier skips PromptGuard, `stage3_promptguard.py:194-203`) and
`verified_domains` (VERIFIED fails open when the classifier is unavailable even under the floor,
`stage3_promptguard.py:127-149`).

This spec classifies the contract impact first, adds one operator `policy:` config block and a pure
narrow-only resolver, wires all three content routes to it, flips the shipped defaults to enforcing, and
counts ignored widening attempts.

## Goals

- A GOVERNANCE ruling classifies the epic's contract impact before any code story lands
- Zero request fields can produce an effective policy looser than the operator's (four widening paths,
  each covered by a test)
- One function resolves policy for all three content routes; `_promptguard_policy_updates` and the
  per-handler list resolution are gone
- With the shipped `config.yaml`, an unavailable classifier quarantines `/retrieve` and omits on `/search`
  for every request
- Every ignored widening attempt is counted in `/metrics` by kind

## User Stories

### US-001: Classify the contract impact and record the rulings

**Priority:** P1

**Description:** As the contract owner, I want the epic's wire changes classified under
`contract/GOVERNANCE.md` before any code lands, so that the bump, the window and the release notes are
decided once and every later story follows them.

**Independent Test:** Can be verified by reading the new rulings in `contract/GOVERNANCE.md` and the
inventory table in this spec's Implementation Notes; delivers the classification the vision says must
come first.

**Implementation Hints:**
- Classification table: `contract/GOVERNANCE.md:122-127`. Precedents: (g) `:491-536` (security
  tightening, knob plus window), (h) `:538-572` (pure tightening as expedited MINOR), (i) `:574-594`
  (thresholds; "caller overrides remain bounded"), (l) `:646-…` (expedited MINOR with window), (m)
  `:725-745` (sanitizer outcome, no bump). Next free letter is (n).
- The owner waived the compatibility window for the trust change on 2026-12-25 (see Clarifications), as
  for the 86M default on 2026-10-06 (CLAUDE.md "Coexistence", forty-third rotation note in
  `docs/bootstrap-notes.md`).
- Three rulings are expected: (n) caller widening removed and enforcing defaults (security tightening,
  MINOR, window waived); (o) operator signals-only mode (new response field / state member, MINOR,
  default enforce, never selectable by a caller); (p) the opt-in 401 (MINOR because it is off unless
  `FORAGE_API_TOKEN` is set; the MAJOR row "a status code a client observes changes" does not apply to a
  deployment that never sets it). The story writes what the classification actually finds; if any item
  classifies MAJOR, stop and report rather than proceeding.
- Docs-only story; `tests/test_governance_docs.py` asserts structure of GOVERNANCE (read it before
  editing headings).

**Acceptance Criteria:**
- [ ] `contract/GOVERNANCE.md` gains rulings for: removal of every caller widening path plus the enforcing
      defaults; the operator signals-only mode; the opt-in bearer-token 401 — each naming its bump class,
      window (or the owner waiver, with date), and the Release-body announcement it requires
- [ ] The Implementation Notes of this spec carry an inventory table: each former widening path, its
      current code location, and its behaviour after the epic
- [ ] If any change classifies MAJOR, the story records that and marks the spec blocked instead of
      proceeding (the vision's conditional Tier 4 gate)
- [ ] `uv run pytest tests/test_governance_docs.py` passes

### US-002: Operator `policy:` block and a pure narrow-only resolver

**Priority:** P1

**Description:** As an operator, I want one `policy:` config block that sets trust lists, the fail-closed
floor and the threshold ceiling, and as a maintainer I want one pure function that resolves a request
against it, so that precedence (operator, then request, then session) is enforced in one place.

**Independent Test:** Can be fully tested by calling the resolver with operator settings and request
values; delivers the precedence rule with no route wired yet.

**Implementation Hints:**
- New module `pipeline/policy_core.py` (not `policy.py`: `pipeline/search_providers/policy.py` already
  exists). Frozen dataclasses `OperatorPolicy` (trusted_domains, verified_domains, fail_closed_floor,
  threshold, threshold_ceiling) and `EffectivePolicy` (fail_closed, threshold, trusted_domains,
  verified_domains, blocked_domains, plus a record of which request values were ignored and why).
- `resolve(operator, request_values) -> EffectivePolicy`: fail_closed = request OR floor; threshold =
  min(request-or-default, ceiling); trusted/verified = the operator lists exactly (every caller
  trusted/verified entry is ignored and recorded — the request lists default to empty, so intersecting
  with them would strip trust from callers that never send them); blocked = operator seed blocklist
  merged ahead of the caller list (keep the existing merge order from `orchestrator.py:455-456`).
- Read the block in the same style as `retrieve_settings_from_config` (`pipeline/retrieve_limits.py`)
  using `pipeline/config_bounds.py` helpers; invalid values **refuse boot** with a closed reason (the
  `CacheConfigurationError` pattern), unlike the warn-and-fallback `promptguard_threshold_from_config`.
- Add `policy` to `KNOWN_CONFIG_KEYS` (`retrieval_app.py:448-492`) and to the leaf-merged blocks in
  `pipeline/config_overlay.py` (module docstring line 7 names cache/extraction/retrieve).
- Domain entries go through the existing normaliser/matcher in `url_validator.py` (directional matching,
  `hardening-hostname-and-config` US-001) and the `policy_domain_entries_max_bytes` budget; an oversize
  operator list refuses boot.
- Keep the old keys (`promptguard_fail_closed_floor`, `promptguard_threshold_ceiling`) readable as
  aliases for one release with a deprecation WARNING naming the new key, or migrate them into the block;
  either way, one source of truth after load.
- `pipeline/policy_core.py` is **not** a `_REVISION_SOURCES` member; the resolved values reach the cache
  key through `cache_policy_fingerprint` (`cache.py:127`). Do not add it to the hash.

**Acceptance Criteria:**
- [ ] `pipeline/policy_core.py` exposes `OperatorPolicy`, `EffectivePolicy` and a pure `resolve` with no
      I/O, no globals and no FastAPI imports
- [ ] Table-driven tests cover each precedence rule: a request may set fail-closed on but not off under
      the floor; may lower the threshold but never raise it above the ceiling; never adds a trusted or
      verified host (caller entries are ignored and recorded); may add blocked hosts but never remove
      operator ones; a caller-blocked operator-trusted host is blocked
- [ ] Each ignored request value is recorded on `EffectivePolicy` with a closed reason token
      (`fail_closed_floor`, `threshold_ceiling`, `trusted_not_granted`, `verified_not_granted`)
- [ ] An invalid `policy:` block (wrong type, threshold outside 0–1, ceiling below threshold, oversize
      list, unknown key) refuses boot with a closed log token naming the key, never the value
- [ ] `policy` is accepted by the config overlay and merges leaf by leaf
- [ ] No route behaviour changes in this story (the full suite passes unchanged)
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-003: Wire `/retrieve` to the resolver

**Priority:** P1

**Description:** As an operator, I want `/retrieve` to take its trust tier, fail-closed and threshold
only from the resolved policy, so that a caller can no longer exempt its own target.

**Independent Test:** Can be fully tested through the `/retrieve` route with a stubbed fetch and
classifier; delivers narrow-only trust on the main fetch route (defaults still permissive until US-005).

**Implementation Hints:**
- Replace `_promptguard_policy_updates` (`retrieval_app.py:2505-2520`) and the handler's list handling
  (`:2555-2573`) with one `resolve` call; pass the `EffectivePolicy` values into `run_retrieve_pipeline`.
- Trust tier resolution (`orchestrator.py:712-719`, `:2236-2258`) must read the effective
  trusted/verified lists (operator-granted), not the request's.
- `cache_policy_fingerprint` (`cache.py:127`) must take the effective lists and values, so two requests
  with the same effective policy share a cache entry and different ones never do.
- Effective-policy response fields today: `effective_promptguard_fail_closed`,
  `effective_promptguard_threshold` (`models.py:122-146`, stamped at `retrieval_app.py:2605-2609`,
  including cache hits). Extend with the ignored-value record (a list of closed tokens) — a new
  optional response field, MINOR under US-001's ruling.
- Request models keep accepting `trusted_domains`/`verified_domains` (removing them would be MAJOR);
  update their field descriptions to say they are ignored (trust is operator-granted) and recorded in
  the response.
- `orchestrator.py` is a hashed source: record the rotation (bootstrap-notes + GOTCHAS table) with a
  read-only revert control.

**Acceptance Criteria:**
- [ ] A `/retrieve` request listing its target in `trusted_domains` that the operator has not granted is
      classified (PromptGuard runs) and the response records `trusted_not_granted`
- [ ] A `/retrieve` request listing its target in `verified_domains` that the operator has not granted
      is quarantined when the classifier is unavailable under fail-closed
- [ ] A host in the operator's `policy.trusted_domains` still resolves TRUSTED whatever the request's
      trust lists contain; a caller that lists it in `blocked_domains` gets 422 `blocked_domain`
- [ ] Cache: two requests differing only in an ignored widening value hit the same cache entry; requests
      with different effective policy never share one (test against the fingerprint)
- [ ] The effective-policy response fields reflect the resolved values on fresh responses and cache hits
- [ ] `_promptguard_policy_updates` is deleted; no other code path reads `body.promptguard_*` or
      `body.trusted_domains`/`verified_domains` directly (grep-backed test or review note)
- [ ] The revision rotation is recorded with a read-only revert control reproducing the previous value
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-004: Wire `/search` and `/extract` to the resolver

**Priority:** P1

**Description:** As an operator, I want `/search` and `/extract` to read the same resolved policy, so
that one policy governs every content route.

**Independent Test:** Can be fully tested through both routes with stubbed providers, uploads and
classifier; delivers one policy model across all content routes.

**Implementation Hints:**
- `/search` resolution: `retrieval_app.py:2809-2829`; provider policy stays in
  `apply_request_policy` (`pipeline/search_providers/policy.py:35-88`), which is already narrow-only —
  leave it, but have the handler build the `EffectivePolicy` once and pass both.
- `/search` always runs the STANDARD tier (`orchestrator.py:2110`, `:2134`); keep that. Operator trust
  lists do not apply to `/search` in this epic (record as an assumption).
- `/extract` reads the raw configured threshold with no ceiling (`retrieval_app.py:2711-2724`) and forces
  UNTRUSTED + fail-closed (`orchestrator.py:898-901`, `:982-985`). Route its threshold through the
  resolver (ceiling applies); keep UNTRUSTED and fail-closed forced (an upload can never be trusted).
- The `/search` response already carries the two effective fields (`models.py:548-559`, `:638-651`);
  add the same ignored-value record as US-003.

**Acceptance Criteria:**
- [ ] `/search` and `/extract` obtain fail-closed and threshold only from `resolve`
- [ ] A `/search` request with `promptguard_fail_closed: false` under the floor still omits results when
      the classifier is unavailable, and the response records `fail_closed_floor`
- [ ] `/extract` applies the operator ceiling to its threshold; uploads stay UNTRUSTED and fail-closed
- [ ] `/search` responses carry the ignored-value record on fresh and cached responses
- [ ] Any hashed-source rotation is recorded with a read-only revert control
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-005: Flip the shipped defaults to enforcing and publish the contract entry

**Priority:** P1

**Description:** As an operator who changes nothing, I want the shipped defaults to enforce, so that
"enforce by default" is true out of the box.

**Independent Test:** Can be verified by booting with the unmodified `config.yaml` and sending each
former widening request; delivers the enforcing default and the published contract change.

**Implementation Hints:**
- Defaults: `policy.fail_closed_floor: true`; `policy.threshold_ceiling` defaults to the configured
  `promptguard_threshold` (0.85) — express it as "null means equal to the threshold" so tuning the
  threshold keeps the ceiling honest; operator trusted/verified lists empty.
- `config.yaml`, `bench/config.yaml` and the compose fragments' config copies (check
  `tests/test_compose_fragments.py`) must agree; `docs/configuration.md` rows for the policy keys
  (`:1003`, `:1018-1019`, `:1059`, `:1365-1366`) get the new defaults and the precedence rule.
- Contract: bump to the next MINOR per US-001 (`pipeline/contract.py:22` `CONTRACT_VERSION`), add the
  version entry (every field and token the epic adds so far), freeze a new golden under `tests/golden/`
  (never edit older ones), regenerate `contract/openapi.yaml` and its anchor with
  `uv run python -m scripts.export_contract`. Later specs append continuation lines to this same held
  entry, as earlier epics did.
- Poppy handoff: add an entry to `docs/bootstrap-notes.md` stating that per-request trusted/verified
  lists and thresholds above the operator value are now ignored, and that Poppy's settings page
  (`clients/web/src/pages/CoreRetrievalSettings.tsx`) must write them into `FORAGE_CONFIG_OVERLAY`.
- `contract.py` is hashed: record the rotation.

**Acceptance Criteria:**
- [ ] With the unmodified `config.yaml`, each of the four former widening requests yields an effective
      policy equal to the operator's (one test per path, booting the real config)
- [ ] With the unmodified `config.yaml`, a classifier-unavailable `/retrieve` is quarantined and a
      classifier-unavailable `/search` omits every result, whatever the request sends
- [ ] An operator who sets `policy.fail_closed_floor: false` and a ceiling of 1.0 gets today's permissive
      behaviour back (the opt-out exists, per the ruling)
- [ ] `CONTRACT_VERSION` is the next MINOR; a new golden is frozen; `contract/openapi.yaml` and its anchor
      are regenerated and `tests/test_contract_export.py` passes
- [ ] `docs/configuration.md` documents the `policy:` block, its defaults and the precedence rule
- [ ] The Poppy handoff entry exists in `docs/bootstrap-notes.md`
- [ ] The revision rotation is recorded with a read-only revert control
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-006: Count ignored widening attempts

**Priority:** P2

**Description:** As an operator, I want `/metrics` to count each request value the policy ignored, by
kind, so that I can see when a caller is trying to loosen policy.

**Independent Test:** Can be fully tested by sending widening requests and reading `/metrics`; delivers
visibility without changing any outcome.

**Implementation Hints:**
- Metrics mirror and emission live in `retrieval_app.py` (search for the `/metrics` handler at `:2358`
  and existing counter blocks such as `retrieve.upstream_non_2xx`); counters are pinned by
  `tests/test_contract_metrics.py`.
- One counter per closed reason token from US-002, under a new `policy` block (e.g.
  `policy.ignored.trusted_not_granted`), incremented once per request per token, on every route.
- Add the counters to the held contract entry (continuation line).

**Acceptance Criteria:**
- [ ] `/metrics` exposes one counter per ignored-value reason, starting at 0
- [ ] Each counter increments exactly once per request that triggers it, on `/retrieve`, `/search` and
      `/extract`, including cache hits
- [ ] `tests/test_contract_metrics.py` pins the new counters
- [ ] The held contract entry names the counters
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

## Edge Cases

- A caller sends an empty `trusted_domains` list: no change, nothing recorded (US-002)
- A caller lists the same host in `trusted_domains` and `blocked_domains`: blocked wins, as today (US-002)
- The operator lists a host in both `policy.trusted_domains` and `seed_blocklist`: refuse boot with a
  closed reason — a contradictory operator policy is a configuration error (US-002)
- A request threshold of exactly the ceiling: accepted, nothing recorded (US-002)
- Operator `threshold_ceiling` null and a tuned `promptguard_threshold`: ceiling follows the threshold
  (US-005)
- A cache entry written before the epic: the fingerprint and revision rotation make it unreachable, never
  served under a different policy (US-003, US-005)
- `/extract` with the route disabled: still 404 `route_disabled`, no policy resolution (US-004)

## Out of Scope

- Signals-only mode (feature-signals-only), the bearer token (feature-api-token), the session snapshot
  (feature-session-policy-schema), the posture docs (feature-posture-rewrite)
- Operator trust lists for `/search` (it stays STANDARD)
- Per-caller or per-token policies (one operator policy per deployment)
- Removing `trusted_domains`/`verified_domains` from the request models (a MAJOR)
- A caller field that demotes an operator-trusted host (see Open Questions)

## Assumptions

- Poppy is the only known consumer; the owner waived the compatibility window (2026-12-25)
- `/search` keeps the STANDARD tier; operator trust lists apply to `/retrieve` only
- The `policy:` block is the only operator policy source; env vars do not set policy in this epic
  (`FORAGE_CONFIG_OVERLAY` is the env route)
- Request field names stay as they are; only their effect narrows

## Technical Considerations

- Hashed sources likely to move: `pipeline/orchestrator.py`, `pipeline/contract.py`, possibly
  `pipeline/stage3_promptguard.py`. Record each rotation in `docs/bootstrap-notes.md` and the GOTCHAS
  table only.
- `cache_policy_fingerprint` must take effective values, or two policies could share a cache entry.
- Never log a domain list value from config at WARNING with the raw text if it could carry credentials
  (it cannot today, but keep the closed-token style).
- The TLS epic also moves `contract.py` and `orchestrator.py`; whichever merges second rebases.

## Related Documentation

- Architecture: [CODE_ARCH.md](../arch/CODE_ARCH.md)
- Known Issues: [GOTCHAS.md](../docs/GOTCHAS.md)
- Governance: [contract/GOVERNANCE.md](../../contract/GOVERNANCE.md)
- Vision: [PRODUCT_VISION.md](../PRODUCT_VISION.md) T4.1

## Implementation Notes

## Refinement Notes

### Research Findings

**Decision:** New module `pipeline/policy_core.py` with a pure resolver; routes call it once.
**Rationale:** Resolution is spread over `retrieval_app.py:2505-2573`, `:2711-2724`, `:2809-2829` and
`orchestrator.py:455`, `:712-719`, `:898-901`, `:2236-2258`; a single pure function is testable without
FastAPI.
**Alternatives considered:** Extending `_promptguard_policy_updates` — rejected, it covers two fields and
two routes.
**Source:** policy-surface inventory, 2026-12-25 (Explore agent at `516f82b`).

**Decision:** Enforce-by-default is mostly already true; the change is closing caller widening.
**Rationale:** A block already quarantines `/retrieve`/`/extract` (`stage4_structuring.py:182-214`) and
omits on `/search` (`orchestrator.py:2032-2165`); the classifier fails closed by default
(`models.py:349`, `:393`). The four widening paths are the gap.
**Source:** same inventory.

**Decision:** Expected classification MINOR, not MAJOR.
**Rationale:** GOVERNANCE (g)/(h)/(i) treat security tightenings and bounded caller overrides as MINOR;
an opt-in 401 is off by default. US-001 confirms in writing.
**Source:** `contract/GOVERNANCE.md:122-127`, `:491-594`.

### Scope Adjustments

- Telemetry split into its own P2 story (US-006) so the P1 set is shippable without it.

### Decisions Made

- Defaults flip in a story of their own (US-005), after wiring, so wiring is verified against the old
  defaults first.
- Refinement of the owner's "caller lists can only downgrade" (2026-12-25, planning): caller
  trusted/verified lists are **ignored and recorded**, not used to downgrade, because the request lists
  default to empty and intersecting with them would strip operator trust from every caller that omits
  them. Downgrading stays possible through `blocked_domains`. Flagged to the owner at plan time.

## Clarifications

### Session 2026-12-25
- Q: How should caller widening (fail-closed off, threshold to 1.0, caller trusted/verified lists) be
  handled? → A: Operator owns trust. New operator trusted/verified lists; caller lists can only
  downgrade; defaults flip to enforcing immediately; MINOR with the compatibility window waived (as the
  86M ruling). Poppy moves its lists to operator config.
- Q: Does Poppy send these fields today? → A (checked): yes, from its settings page
  (`CoreRetrievalSettings.tsx`); recorded as a handoff.
- Q: Landscape research? → A: skipped; the 2026-12-23 vision research covered the prior art.

## Open Questions

- [ ] Should a later release add a caller field that demotes an operator-trusted host (forces
      PromptGuard on it)? Not built here: caller narrowing uses `blocked_domains`, a lower threshold and
      fail-closed. Non-blocking.
