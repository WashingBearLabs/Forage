<!-- Template Version: 2.8.0 -->
---
feature: policy-core
status: completed
session_ready: true
depends_on: []
vision_ref: "T4.1 — Enforcing posture & policy core"
type: epic-child
size: L
epic: forage-policy-core
epic_seq: 1
epic_final: false
created: 2026-12-25
updated: 2026-12-27
completed: 2026-12-27
---

# Feature Spec: Policy Core — Operator Policy, Narrow-Only Resolution, Enforcing Defaults

## Overview

Forage has no central policy object. `/retrieve` and `/search` resolve fail-closed and threshold in
`_promptguard_policy_updates` (`retrieval_app.py`, the function of that name), domain lists in each
handler, the operator blocklist and the trust tier in the orchestrator, and `/extract` hard-codes its
own (UNTRUSTED, fail-closed forced, raw configured threshold). A caller can widen policy four ways:
`promptguard_fail_closed: false` (allowed while `promptguard_fail_closed_floor` is `false`, its shipped
value), `promptguard_threshold` up to `promptguard_threshold_ceiling` (shipped 1.0, at which the
max-score rule can never fire — a score must be strictly above the threshold), `trusted_domains` (the
TRUSTED tier skips PromptGuard) and `verified_domains` (VERIFIED fails open when the classifier is
unavailable, even under the floor).

This spec classifies the contract impact first, adds an operator `policy:` block holding the trust
lists, builds one pure narrow-only resolver that every content route calls, passes the resolved policy
explicitly into the pipelines, flips the shipped defaults to enforcing, and counts ignored widening
attempts.

**Contract handling for the whole epic (pattern from earlier epics):** US-003 is the first story that
changes the wire. It bumps `CONTRACT_VERSION` to the next MINOR, opens a **held** version entry in
`pipeline/contract.py`, freezes the new held golden under `tests/golden/` and regenerates
`contract/openapi.yaml` and its anchor (`uv run python -m scripts.export_contract`). Every later story
in the epic that moves the wire or a described field regenerates the export, the anchor and the held
golden and adds a continuation line to the held entry. US-005 finalises the entry for this spec; the
final docs spec closes it. Never edit an older golden.

## Goals

- A GOVERNANCE ruling classifies the epic's contract impact before any code story lands
- Zero request fields can produce an effective policy looser than the operator's (four widening paths,
  each covered by a test)
- One function resolves policy for all three content routes; `_promptguard_policy_updates` and the
  per-handler list resolution are gone, and the pipelines receive the resolved policy as a parameter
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
inventory table in this spec's Implementation Notes.

**Implementation Hints:**
- Classification table: the "MAJOR / MINOR / PATCH / no bump" table near the top of
  `contract/GOVERNANCE.md`. Precedents: ruling (g) (security tightening: knob plus window), (h) (pure
  tightening as expedited MINOR), (i) (thresholds; "caller overrides remain bounded"), (l) (expedited
  MINOR with window), (m) (sanitizer outcome, no bump). The next free letter is (n).
- The owner waived the compatibility window for the trust change on 2026-12-25 (Clarifications), as for
  the 86M default on 2026-10-06.
- Three rulings are expected: (n) caller widening removed and enforcing defaults (security tightening,
  MINOR, window waived; Poppy handoff named); (o) operator signals-only mode (new optional fields, MINOR,
  default enforce, never caller-selectable; it must state that `injection_detected=true` no longer
  implies a withheld body on a signals-only route, and that consumers must read `quarantine_waived`);
  (p) the opt-in token: the `/health.auth_required` field and the 401 (MINOR because the 401 is
  unreachable unless `FORAGE_API_TOKEN` is set; it must say that guarded routes, `/metrics` included,
  declare a 401 that an unset deployment never returns, and note that
  `tests/test_contract_errors.py::test_declared_error_statuses_match_the_emission_map` and its docstring
  forbid an unreachable declared status and must be updated by feature-api-token).
- If any change classifies MAJOR, record it, set `session_ready: false` on the dependent specs and stop
  (the vision's conditional Tier 4 gate).
- Docs-only story. `tests/test_governance_docs.py` asserts GOVERNANCE structure; read it before
  editing headings.

**Acceptance Criteria:**
- [x] `contract/GOVERNANCE.md` gains rulings (n), (o) and (p) as described, each naming its bump class,
      window (or the owner waiver with its date) and the Release-body announcement it requires
- [x] This spec's Implementation Notes carry an inventory table: each former widening path, its code
      location (by function name), and its behaviour after the epic
- [x] If any change classifies MAJOR, the story records it and marks the dependent specs not ready
- [x] `uv run pytest tests/test_governance_docs.py` passes

### US-002: The operator `policy:` block and a pure narrow-only resolver

**Priority:** P1

**Description:** As an operator, I want one place that sets trust lists, and as a maintainer I want one
pure function that resolves a request against operator settings, so that precedence (operator, then
request, then session) is enforced in one place.

**Independent Test:** Can be fully tested by calling the resolver with operator settings and request
values; no route is wired yet.

**Implementation Hints:**
- New module `pipeline/policy_core.py` (not `policy.py`: `pipeline/search_providers/policy.py`
  exists). It is **not** a `_REVISION_SOURCES` member; do not add it to the hash.
- Frozen dataclasses: `OperatorPolicy` (trusted_domains, verified_domains, fail_closed_floor,
  threshold, threshold_ceiling, seed_blocklist), `RequestPolicyInputs` (the request's fail-closed,
  threshold, trusted, verified, blocked values; for `/extract` all absent) and `EffectivePolicy`
  (fail_closed, threshold, trusted_domains, verified_domains, blocked_domains, `ignored: tuple[str, ...]`
  of closed reason tokens, deduplicated, in a fixed documented order).
- `resolve(operator, inputs) -> EffectivePolicy`, pure, no I/O, no FastAPI imports:
  - fail_closed = request value OR floor (absent request value = the model default `True`)
  - threshold = min(request value or operator threshold, ceiling)
  - trusted/verified = the operator lists exactly. A caller entry that does not match an operator entry
    (directional matching, `url_validator`'s matcher) adds the token `trusted_not_granted` /
    `verified_not_granted`; a caller entry that the operator *does* grant adds nothing (so Poppy's
    migration does not inflate the counter). Request lists default to empty, so intersecting with them
    would strip operator trust from callers that never send them — hence "operator lists exactly".
  - blocked = operator seed blocklist merged ahead of the caller list (the merge order the orchestrator
    uses today)
  - a request fail-closed of `false` under the floor adds `fail_closed_floor`; a request threshold above
    the ceiling adds `threshold_ceiling`
- Caller lists keep today's normalisation and budget behaviour exactly (normalised by
  `url_validator`'s normaliser; `policy_domain_entries_max_bytes` refuses an oversize denylist whole and
  truncates allowlists), even though trusted/verified entries are now only compared, so the wire stays
  as it is.
- Config: the **existing** top-level keys `promptguard_fail_closed_floor`, `promptguard_threshold_ceiling`
  and `promptguard_threshold` stay the canonical operator keys (no alias, no migration). The new block
  holds only what is new: `policy.trusted_domains` and `policy.verified_domains` (and, in
  feature-signals-only, `policy.routes`). `promptguard_threshold_ceiling` gains "absent means equal to
  `promptguard_threshold`" (the overlay refuses nulls, so absence is the only spelling); an explicit
  value below the threshold refuses boot.
- Where the operator values are worked out: once, at boot, in one place. Today the ceiling is read in
  `retrieve_settings_from_config` (default constant) and the threshold by
  `promptguard_threshold_from_config` (falls back to 0.85 with a WARNING on an invalid value), while
  `/extract` re-reads the raw value and refuses each request on an invalid one. Build `OperatorPolicy`
  after both are read: the ceiling field is optional in `RetrieveSettings`, and `OperatorPolicy`'s
  ceiling is the explicit value or the resolved threshold. Keep the threshold's existing invalid-value
  behaviour (fallback + WARNING) unchanged for `/retrieve` and `/search`; US-004 decides `/extract`.
- Config-key registration: `KNOWN_CONFIG_KEYS` (`retrieval_app.py`) lists blocks by dotted keys — add the
  bare `policy` plus one `policy.<leaf>` entry per leaf; add `policy` to the leaf-merged blocks in
  `pipeline/config_overlay.py` (module docstring names cache/extraction/retrieve).
- Operator list normalisation follows the existing `seed_blocklist` boot loop in `retrieval_app.py`
  (search for its normalisation and the invalid-entry WARNING), but an invalid operator *trust* entry
  **refuses boot** with a closed token naming the key (a silently dropped trust entry changes policy).
  An operator trusted/verified entry that the seed blocklist also matches logs a closed WARNING
  (`policy_trusted_also_blocked`), never refuses boot — blocked wins at runtime.
- Read settings in the style of `retrieve_settings_from_config` (`pipeline/retrieve_limits.py`) using
  `pipeline/config_bounds.py`; refuse boot on invalid values with a configuration error and a closed
  log token that names the key and never the value (the `CacheConfigurationError` pattern in
  `retrieval_app.py`).

**Acceptance Criteria:**
- [x] `pipeline/policy_core.py` exposes `OperatorPolicy`, `RequestPolicyInputs`, `EffectivePolicy` and a
      pure `resolve`, with no I/O, no globals and no FastAPI imports
- [x] Table-driven tests cover each rule: fail-closed can be set on but not off under the floor; the
      threshold can be lowered but never raised above the ceiling; a caller never adds a trusted or
      verified host; a caller may add blocked hosts but never remove operator ones; a caller-blocked
      operator-trusted host is blocked
- [x] `ignored` contains exactly the right tokens: a caller trusted entry the operator grants produces no
      token; one it does not grant produces `trusted_not_granted`; same for verified
- [x] Boot refuses (closed token naming the key, never the value): a non-list or invalid operator trust
      entry, an oversize operator list, an explicit ceiling below the threshold, an unknown `policy.*` key
- [x] An operator trust entry also matched by `seed_blocklist` boots with the `policy_trusted_also_blocked`
      WARNING
- [x] `policy` and its leaves are accepted by `FORAGE_CONFIG_OVERLAY` and merge leaf by leaf
- [x] No route behaviour changes in this story
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-003: Wire `/retrieve` to the resolver and open the held contract entry

**Priority:** P1

**Description:** As an operator, I want `/retrieve` to take its trust tier, fail-closed and threshold
only from the resolved policy, so that a caller can no longer exempt its own target.

**Independent Test:** Can be fully tested through `/retrieve` with a stubbed fetch and classifier (shipped
defaults still permissive until US-005).

**Implementation Hints:**
- Replace `_promptguard_policy_updates` and the handler's list handling with one `resolve` call. Pass the
  `EffectivePolicy` **explicitly** into `run_retrieve_pipeline` (a new keyword parameter) instead of
  copying resolved values back into the request model with `model_copy` as today; the orchestrator's
  trust-tier resolution and fail-closed/threshold reads take it from that parameter. After the story the
  orchestrator does not read `request.trusted_domains`, `request.verified_domains`,
  `request.promptguard_fail_closed` or `request.promptguard_threshold` for policy.
- `cache_policy_fingerprint` (`cache.py`) already takes the lists and values it is given; pass it the
  effective ones. No change to `cache.py` is needed.
- Response: add `ignored_policy_inputs: list[str]` (closed tokens, default empty) to `RetrievedContent`
  beside `effective_promptguard_fail_closed` / `effective_promptguard_threshold`, stamped the same way
  (fresh responses and cache hits).
- Request models keep accepting `trusted_domains`/`verified_domains` (removing them would be MAJOR);
  update their descriptions to say they are compared against operator policy and never grant trust.
  Sweep every docstring and field description that says a caller can widen policy (models.py request
  fields, `retrieval_app.py` route descriptions) — they are served in the OpenAPI document.
- Contract: this story opens the held entry for the next MINOR (see Overview), freezes the held golden and
  regenerates the export and anchor.
- `orchestrator.py` and `contract.py` are hashed sources: record the rotation in
  `docs/bootstrap-notes.md` and the GOTCHAS table only, with read-only revert controls.

**Acceptance Criteria:**
- [x] A `/retrieve` request listing an ungranted target in `trusted_domains` is classified (PromptGuard
      runs) and the response's `ignored_policy_inputs` contains `trusted_not_granted`
- [x] A `/retrieve` request listing an ungranted target in `verified_domains` is quarantined when the
      classifier is unavailable under fail-closed
- [x] A host in `policy.trusted_domains` resolves TRUSTED whatever the request's trust lists contain; a
      caller that lists it in `blocked_domains` gets 422 `blocked_domain`
- [x] Two requests differing only in an ignored widening value produce the same cache fingerprint;
      requests with different effective policy produce different fingerprints
- [x] `run_retrieve_pipeline` receives the effective policy as a parameter; a test asserts the
      orchestrator's tier and classification inputs come from it, not from the request fields
- [x] `_promptguard_policy_updates` is deleted
- [x] `CONTRACT_VERSION` is the next MINOR with a held entry; the held golden is frozen; export and anchor
      regenerated; `tests/test_contract_export.py` and the golden/schema tests pass
- [x] The revision rotation is recorded with read-only revert controls
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-004: Wire `/search` and `/extract` to the resolver

**Priority:** P1

**Description:** As an operator, I want `/search` and `/extract` to read the same resolved policy, so
that one policy governs every content route.

**Independent Test:** Can be fully tested through both routes with stubbed providers, uploads and
classifier.

**Implementation Hints:**
- `/search`: the handler builds `RequestPolicyInputs` (fail-closed, threshold, blocked; it has no trust
  lists) and passes the `EffectivePolicy` explicitly into `run_search_pipeline`. Provider policy stays in
  `apply_request_policy` (`pipeline/search_providers/policy.py`), already narrow-only.
- `/search` keeps the STANDARD tier; operator trust lists do not apply to it (assumption).
- `/search` is never cached; there is no cache criterion here.
- `/search` response: add `ignored_policy_inputs` beside its two effective fields.
- `/extract`: has no policy request fields. Its threshold comes from `resolve` with no request inputs,
  i.e. the operator threshold (today it reads the raw configured value separately — one source after
  this story). An invalid configured threshold keeps refusing `/extract` per request exactly as today
  (`UnsupportedFormatError` path): the handler checks the boot-time validity flag rather than re-reading
  config, so the change is not a silent fallback. UNTRUSTED and fail-closed stay forced (an upload can
  never be trusted). `/extract` is not cached.
- Regenerate the export, anchor and held golden; add a continuation line to the held entry.

**Acceptance Criteria:**
- [x] `/search` and `/extract` obtain fail-closed and threshold only from `resolve`; `/extract` no longer
      reads the configured threshold separately
- [x] A `/search` request with `promptguard_fail_closed: false` under the floor still omits results when
      the classifier is unavailable, and `ignored_policy_inputs` contains `fail_closed_floor`
- [x] A `/search` request with a threshold above the ceiling is classified at the ceiling and records
      `threshold_ceiling`
- [x] `/extract` uploads stay UNTRUSTED and fail-closed and use the operator threshold
- [x] An invalid configured threshold still refuses `/extract` per request as today (test)
- [x] `run_search_pipeline` receives the effective policy as a parameter (test), as `/retrieve` does
- [x] Export, anchor and held golden regenerated; held entry has the continuation line
- [x] Any hashed-source rotation is recorded with read-only revert controls
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-005: Flip the shipped defaults to enforcing

**Priority:** P1

**Description:** As an operator who changes nothing, I want the shipped defaults to enforce, so that
"enforce by default" is true out of the box.

**Independent Test:** Can be verified by booting with the unmodified `config.yaml` and sending each former
widening request.

**Implementation Hints:**
- Defaults: `promptguard_fail_closed_floor: true`; `promptguard_threshold_ceiling` absent (equal to the
  threshold, 0.85). Change **every** place the default lives: `config.yaml` and `bench/config.yaml`
  (both currently `false` / `1.0` with a comment saying they impose nothing), the constants in
  `pipeline/retrieve_limits.py` (`PROMPTGUARD_FAIL_CLOSED_FLOOR`, `PROMPTGUARD_THRESHOLD_CEILING`), and
  the lifespan-free fallback `app.state.retrieve_settings = retrieve_settings_from_config({})` in
  `retrieval_app.py` (it inherits the constants). Operator trust lists ship empty.
- Consequence to document: an image run **without model weights** now quarantines every `/retrieve` and
  omits every `/search` result whatever the request asks; the opt-out is
  `promptguard_fail_closed_floor: false` in an overlay. README quickstart and `docs/configuration.md`
  must say so.
- Test blast radius: tests that boot the real `config.yaml` (or the lifespan-free defaults) and rely on
  the permissive floor/ceiling will change behaviour. Grep the suite for `promptguard_fail_closed`,
  `promptguard_threshold` and the classifier-unavailable fixtures; give the tests that exercise the
  permissive path an explicit overlay rather than changing their assertions.
- `docs/configuration.md`: document the `policy:` block, the flipped defaults, the precedence rule, and a
  warning that a wildcard operator trust entry on a shared-hosting suffix (e.g. `.github.io`) trusts every
  tenant under it.
- Poppy handoff entry in `docs/bootstrap-notes.md`: per-request trusted/verified lists and thresholds
  above the operator value are now ignored and counted; Poppy's settings page
  (`clients/web/src/pages/CoreRetrievalSettings.tsx` in the Poppy repo) must write them into Forage's
  `FORAGE_CONFIG_OVERLAY`. Poppy is single-user, so its user is the operator; note that the overlay list
  is deployment-wide.
- Finalise this spec's part of the held contract entry (all fields and tokens so far); regenerate.

**Acceptance Criteria:**
- [x] With the unmodified `config.yaml`, each of the four former widening requests yields an effective
      policy equal to the operator's (one test per path, booting the real config)
- [x] With the unmodified `config.yaml`, a classifier-unavailable `/retrieve` is quarantined and a
      classifier-unavailable `/search` omits every result, whatever the request sends
- [x] A lifespan-free app (module-level fallback) has the same enforcing defaults (test)
- [x] An overlay setting `promptguard_fail_closed_floor: false` and `promptguard_threshold_ceiling: 1.0`
      restores today's fail-closed and threshold behaviour (caller trust lists stay ignored)
- [x] `docs/configuration.md` documents the block, the defaults, precedence, the no-weights consequence and
      the wildcard warning; the README quickstart names the no-weights consequence and the opt-out
- [x] The Poppy handoff entry exists in `docs/bootstrap-notes.md`
- [x] Export, anchor and held golden regenerated; the revision rotation is recorded
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-006: Count ignored widening attempts

**Priority:** P2

**Description:** As an operator, I want `/metrics` to count each request value the policy ignored, by kind.

**Independent Test:** Can be fully tested by sending widening requests and reading `/metrics`.

**Implementation Hints:**
- Metrics emission lives in `retrieval_app.py` (the `/metrics` handler and the existing counter blocks);
  counters are pinned by `tests/test_contract_metrics.py`.
- New block `policy.ignored` with one counter per token from US-002, incremented once per request per
  token present in `ignored_policy_inputs`. `/retrieve` can produce all four tokens (including on cache
  hits); `/search` only `fail_closed_floor` and `threshold_ceiling`; `/extract` none.
- The existing `policy_invalid_domain_entry` and `policy_suffix_trusted_skip` counters keep their
  meaning; state in their descriptions that the latter now counts only operator-granted suffix matches.
- Held contract entry: continuation line naming the counters; regenerate.

**Acceptance Criteria:**
- [x] `/metrics` exposes `policy.ignored.<token>` for the four tokens, starting at 0
- [x] Each counter increments exactly once per request that carries its token, on `/retrieve` (fresh and
      cache hit) and `/search`
- [x] `tests/test_contract_metrics.py` pins the new counters; the held entry names them
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

## Edge Cases

- A caller sends an empty `trusted_domains` list: nothing recorded (US-002)
- A caller lists the same host in `trusted_domains` and `blocked_domains`: blocked wins (US-002)
- The operator lists a host in `policy.trusted_domains` that `seed_blocklist` also matches: WARNING,
  blocked wins at runtime (US-002)
- A request threshold exactly equal to the ceiling: accepted, nothing recorded (US-002)
- `promptguard_threshold_ceiling` absent and a tuned `promptguard_threshold`: ceiling follows the threshold
  (US-002, US-005)
- A cache entry written before the epic: the revision rotation makes it unreachable (US-003)
- `/extract` with the route disabled: still 404 `route_disabled`, no policy resolution (US-004)
- An image with no weights under the new defaults: everything quarantined/omitted, documented (US-005)

## Out of Scope

- Signals-only (feature-signals-only), the token (feature-api-token), the session snapshot
  (feature-session-policy-schema), the posture docs (feature-posture-rewrite)
- Operator trust lists for `/search` (it stays STANDARD)
- Per-caller or per-token policies
- Removing `trusted_domains`/`verified_domains` from the request models (a MAJOR)
- A caller field that demotes an operator-trusted host (see Open Questions)

## Assumptions

- Poppy is the only known consumer; the owner waived the compatibility window (2026-12-25)
- `/search` keeps the STANDARD tier; operator trust lists apply to `/retrieve` only
- Only `/retrieve` is cached
- `FORAGE_CONFIG_OVERLAY` is the env route for policy; no new env vars set policy

## Technical Considerations

- Hashed sources likely to move: `pipeline/orchestrator.py`, `pipeline/contract.py`, possibly
  `pipeline/stage3_promptguard.py`. Record each rotation in `docs/bootstrap-notes.md` and the GOTCHAS
  table only.
- The TLS epic also moves `contract.py` and `orchestrator.py`; whichever merges second rebases and takes
  the next MINOR.
- Line numbers drift; hints name functions and symbols. Grep for them.

## Related Documentation

- Architecture: [CODE_ARCH.md](../arch/CODE_ARCH.md)
- Known Issues: [GOTCHAS.md](../docs/GOTCHAS.md)
- Governance: [contract/GOVERNANCE.md](../../contract/GOVERNANCE.md)
- Vision: [PRODUCT_VISION.md](../PRODUCT_VISION.md) T4.1

## Implementation Notes

### US-001: classification and widening-path inventory (2026-12-26)

**Classification: no MAJOR.** Rulings (n), (o), (p) in `contract/GOVERNANCE.md` classify the epic
MINOR (security tightening, window waived by the owner 2026-12-25; optional fields; opt-in 401). No
dependent spec is marked `session_ready: false`; the Tier 4 gate is not triggered.

| Widening path | Code location (function) | Behaviour after the epic |
|---|---|---|
| `promptguard_fail_closed=false` | `_promptguard_policy_updates` (`retrieval_app.py`): `body.promptguard_fail_closed or settings.promptguard_fail_closed_floor`; consumed by `sanitize_and_structure` (`pipeline/orchestrator.py`) | Caller value can only raise to fail-closed; the operator's resolved value is the floor and shipped default is enforcing. Ignored attempt counted in `/metrics`. |
| `promptguard_threshold` raised to ceiling (ceiling ships at 1.0) | `_promptguard_policy_updates`: `min(threshold, settings.promptguard_threshold_ceiling)` | Caller may only lower the operator threshold; shipped ceiling is no longer 1.0. Ignored attempt counted. |
| `trusted_domains` (PromptGuard skipped) | `normalize_domain_entries` in the `/retrieve` handler, then `_resolve_request_trust_tier` and `matched_entry` in `run_retrieve_pipeline` (`pipeline/orchestrator.py`) | Caller list never grants trust; trust comes from the operator list. Caller list is compared and recorded only. Ignored attempt counted. |
| `verified_domains` (fail open when classifier unavailable) | same path; the VERIFIED tier reaches `unavailable_result` / `run_promptguard` via `trust_tier` | Caller list never grants VERIFIED; unavailable classifier quarantines `/retrieve` and omits on `/search` for every request. Ignored attempt counted. |

`/extract` reads only the sidecar `promptguard_threshold` config (no request widening path).


## Refinement Notes

### Research Findings

**Decision:** New module `pipeline/policy_core.py` with a pure resolver; routes call it once and pass the
result into the pipelines explicitly.
**Rationale:** Resolution is spread over the handlers and the orchestrator; copying resolved values back
into the request model would leave `request.trusted_domains` meaning the opposite of its new description.
**Source:** policy-surface inventory, 2026-12-25 (Explore agent at `516f82b`); validation round 1.

**Decision:** Enforce-by-default is mostly already true; the change is closing caller widening.
**Rationale:** A block already quarantines `/retrieve`/`/extract` and omits on `/search`; the classifier
fails closed by default. The four widening paths are the gap.

**Decision:** Keep the existing floor/ceiling keys canonical; the `policy:` block holds only new keys.
**Rationale:** Validation round 1 found an undefined precedence between old keys and a new block, and a
risk that a stale `false`/`1.0` line silently undoes the flip. Keeping one key per setting removes both.

**Decision:** Expected classification MINOR. GOVERNANCE (g)/(h)/(i) treat security tightenings and bounded
caller overrides as MINOR; an opt-in 401 is unreachable by default. US-001 confirms in writing.

### Scope Adjustments

- Round 1: the held contract entry opens in US-003 (first wire change), not US-005; cache criteria
  removed from `/search`/`/extract` (never cached); `/extract` ceiling criterion removed (a ceiling below
  the threshold already refuses boot); trusted-also-blocked is a WARNING, not a boot refusal.

### Decisions Made

- Defaults flip in a story of their own (US-005), after wiring.
- Refinement of the owner's "caller lists can only downgrade" (planning, 2026-12-25): caller
  trusted/verified lists are **compared and recorded**, never used to downgrade, because the request
  lists default to empty and intersecting would strip operator trust from every caller that omits them.
  Downgrading stays possible through `blocked_domains`. Flagged to the owner at plan time.

## Clarifications

### Session 2026-12-25
- Q: How should caller widening be handled? → A: Operator owns trust. New operator trusted/verified lists;
  caller lists never grant; defaults flip to enforcing immediately; MINOR with the window waived (as the
  86M ruling). Poppy moves its lists to operator config.
- Q: Does Poppy send these fields today? → A (checked): yes, from `CoreRetrievalSettings.tsx`; handoff.
- Q: Landscape research? → A: skipped; the 2026-12-23 vision research covered the prior art.
- Validation round 1 (2026-12-25): 6 reviewers, 3 criticals (contract sequencing, vacuous `/extract`
  ceiling criterion) folded in; old/new key question resolved by keeping existing keys.

## Open Questions

- [ ] Should a later release add a caller field that demotes an operator-trusted host (forces PromptGuard
      on it)? Not built here. Non-blocking.
