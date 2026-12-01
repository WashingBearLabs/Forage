<!-- Template Version: 2.6.0 -->
---
feature: fetch-outcome
status: completed
session_ready: true
depends_on: [extraction-fidelity]
vision_ref: "T2.2 — Forage hardening (degradation is loud: honest fetch outcomes)"
type: epic-child
size: L
epic: forage-web-fidelity
epic_seq: 3
epic_final: false
created: 2026-11-30
updated: 2026-12-01
completed: 2026-12-01
---

# Feature Spec: Fetch Outcome — Report What the Upstream Actually Said

## Overview

`/retrieve` hides how the fetch went, in three ways:

- **The status is dropped.** `fetch_url` records `FetchResult.status_code`
  (`stage5_url_audit.py:70,234`), but no non-test code reads it. The orchestrator copies out
  only `final_url`, `redirect_chain` and `domain_changed_on_redirect`, then runs
  `del fetch_result` **inside the admission slot** (`orchestrator.py:660-667`). A 403 bot check,
  a 404 page or a 503 maintenance page is extracted and served as if it were the requested
  page. If it scans clean and the trust tier allows, it is also **cached** for
  `cache_ttl_hours`: the Step 8 conditions (`orchestrator.py:790-805`) never look at the
  status.
- **Bot checks are invisible.** Cloudflare, AWS WAF, Akamai and Anubis challenges come back as
  short scripted pages, often with status 200 or 403. The consumer gets "Just a moment…" and
  cannot tell it from a short real page.
- **The redirect bound is off by one.** In the loop `for hop in range(max_redirects + 1)`, the
  check `if hop == max_redirects - 1: raise TooManyRedirectsError` (`stage5_url_audit.py:198`)
  fires on the `max_redirects`-th redirect, so the default of 5 follows only 4. With
  `max_redirects=0` the raise never fires, and the loop falls out with an empty body and
  status 0. The only test uses 10 redirects against a bound of 3, so it never checks the
  boundary.

Invariant 5 says degradation is loud. This spec does four things: it puts the upstream status
and **precise** challenge evidence on every fetched `/retrieve` response, never caches a non-2xx
or flagged response, documents that the evidence can be forged, and fixes the redirect bound.
The body is still served, because Forage gives evidence and the consumer decides (clarification
2026-11-30).

Wire change: `RetrievedContent` gains `upstream_status` and `challenge_signals`. New response
fields are MINOR, so contract 1.6.0 → **1.7.0** (see the version decision under Technical
Considerations).

**Not in v1:** sharp-search's sparse-page heuristic. It flags pages that have scripts, under
1 000 characters and under 10 links. Validation ran the real `extract_html` and it fired on an
ordinary 712-character blog post that had an analytics tag. It is deferred until the
scorecard can measure it (epic Notes).

## Goals

- `max_redirects = N` follows exactly N redirects and refuses redirect N+1 without validating or
  connecting to its target, for N in {0, 1, 5}.
- 100% of fetched `/retrieve` responses carry the final upstream HTTP status, on the in-process,
  worker, PDF and quarantine paths. Zero responses with a non-2xx status or a non-empty
  `challenge_signals` are written to the cache.
- Every challenge fixture (a Cloudflare header, a Cloudflare challenge page, an AWS WAF header,
  Anubis, Akamai) yields its exact expected signal tuple. Each of at least 20 benign fixtures
  yields `()`, including pages that load Cloudflare's ordinary JS-detection script, analytics,
  JSON-LD, and pages that mention the marker strings in prose beyond 64 KiB.
- Contract 1.7.0 is frozen with a new golden, and the seven older goldens (1.0.0-1.6.0) are
  untouched.

## User Stories

### US-001: The redirect bound follows exactly `max_redirects` redirects

**Priority:** P1

**Description:** As an operator, I want the redirect limit to mean what it says, so that a site
with exactly five redirects is fetched, and a limit of 0 refuses the first redirect instead of
returning an empty page.

**Independent Test:** `fetch_url` tests with N mocked redirects against bounds 0, 1 and 5,
asserting success at N == bound and `TooManyRedirectsError` at N == bound + 1. A spy confirms
the over-limit target is never validated. Delivers the fix alone.

**Implementation Hints:**
- `pipeline/stage5_url_audit.py:147-205`. **Order inside the redirect branch:** check
  `len(redirect_chain) == max_redirects` **before** `redirect_chain.append(...)`. Today the
  append runs first, and checking after it reintroduces the off-by-one. A 3xx **without**
  `Location` is final at any hop, including at the limit, and its URL is not appended. Keep the
  SSRF property that matters most:
  `validate_url` (private IP, blocklist, DNS pin) runs at the top of **every** hop that is
  fetched. When a redirect is seen and `len(redirect_chain)` already equals `max_redirects`,
  raise `TooManyRedirectsError` **before** assigning `current_url` or looping. The over-limit
  `Location` is then never passed to `validate_url`, never resolved and never connected to.
- Restructure so the loop cannot fall out without a final response. `final_status_code` is
  never returned as 0, which also removes the status-0 shape the cache guard in US-004 would
  otherwise have to handle.
- `max_redirects` has no config key. The only caller (`orchestrator.py:520-524`) uses the
  default `DEFAULT_MAX_REDIRECTS = 5` (:30). Keep it that way.
- `stage5_url_audit.py` is **not** hashed, so no rotation. It is still a served-outcome change
  (a 5-redirect chain now succeeds). Note it as a behavioural fix, no bump.
- httpx treats every 3xx as `is_redirect`, including one with no `Location`; that branch is
  live. A 3xx without `Location` is final, and its status is reported (US-003).
- Model the tests on `test_too_many_redirects` (`tests/test_stage5_url_audit.py:287`) and its
  `_make_redirect`/`_stream_side_effect` helpers. Add a parametrised
  `test_redirect_bound_is_exact`.

**Acceptance Criteria:**
- [x] With `max_redirects=5`, a 5-redirect chain returns the final page and a 6-redirect chain
      raises `TooManyRedirectsError`
- [x] With `max_redirects=1`, 1 redirect succeeds and 2 raise
- [x] With `max_redirects=0`, a direct page succeeds and any redirect raises (never a status-0
      empty result)
- [x] `validate_url` is called once per fetched hop and never with the over-limit `Location`
      (spy assertion); no DNS lookup or connection is made for it
- [x] `redirect_chain` lists exactly N entries for an N-redirect success
- [x] A redirect response without `Location` is final, and `FetchResult.status_code` carries its
      3xx code (pinned)
- [x] No code path can return a `FetchResult` with `status_code == 0` (asserted for each loop
      exit)
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-002: A precise, closed-vocabulary challenge detector

**Priority:** P1

**Description:** As a consumer, I want Forage to name precise evidence that a fetched page is a
bot challenge, so that I can treat a challenge as a failed fetch rather than as content.

**Independent Test:** Unit tests over the header classification in `fetch_url` and over a pure
`detect_challenge(...)`, using synthetic challenge and benign fixtures. Delivers the detection
rules and their false-positive check with no wiring.

**Implementation Hints:**
- **`ChallengeSignal`** is a closed `Literal` in `pipeline/contract.py` (US-003 puts it on the
  wire), with two members, returned in this fixed order and deduplicated:
  - `challenge_header`: the **final** response's headers say it is a challenge;
  - `challenge_marker`: the body carries a challenge-only marker.
- **Header capture, in `fetch_url`** (`stage5_url_audit.py`, final hop only). Add two booleans
  to `FetchResult`, both defaulting to `False`, and **never store the raw header values**:
  - `cf_challenge`: some `cf-mitigated` header value equals `"challenge"` after `.strip().lower()`.
    It is an exact comparison, not a prefix or substring test. Cloudflare sets this header only
    on challenge responses;
  - `waf_challenge`: some `x-amzn-waf-action` value, stripped and lowercased, is in
    `{"challenge", "captcha"}`.

  httpx header lookup is case-insensitive. Use `headers.get_list(...)` for repeated headers.
  Never log the values.
- **Pure detector** `detect_challenge(*, cf_challenge: bool, waf_challenge: bool, body: bytes) ->
  tuple[ChallengeSignal, ...]`, in `pipeline/stage5_url_audit.py` (unhashed, fetch layer). It
  feeds only a response field and the cache skip, never sanitization.
  - `challenge_header` if either flag is set.
  - `challenge_marker` if `body[:65536]` contains (`bytes.find`; a marker straddling byte 65 536
    does **not** count) one of
    `b"window._cf_chl_opt"` (Cloudflare challenge page), `b'id="anubis_version"'` (Anubis) or
    `b'id="sec-if-cpt-container"'` (Akamai). Never use `/cdn-cgi/challenge-platform/`, which
    Cloudflare injects into ordinary pages too.
- **No status-only signal.** `upstream_status` (US-003) already reports 202, 403, 429 and 503. A
  status alone shows refusal, not a challenge.
- **No sparse heuristic in v1** (Overview). Do not add `script_count` or `link_count` to
  `ExtractionResult`.
- Fixtures are synthetic HTML written in the tests. **Never commit captured vendor pages**
  (repo secret-handling rule); reproduce only the marker strings.
- **Exact expected tuples (assert each one):**

  | Fixture | Expected signals |
  |---|---|
  | `cf-mitigated: challenge` + a body with `window._cf_chl_opt` | `("challenge_header", "challenge_marker")` |
  | `cf-mitigated: challenge` + an empty body | `("challenge_header",)` |
  | `x-amzn-waf-action: captcha` | `("challenge_header",)` |
  | Anubis body | `("challenge_marker",)` |
  | Akamai body | `("challenge_marker",)` |
  | `cf-mitigated: challenged` / `xchallenge` | `()` (exact match) |

- **Benign set:** at least 20 synthetic pages, including:
  - a 712-character blog post with an analytics script, JSON-LD and 5 links (validation's
    false-positive case for the dropped heuristic);
  - a search results page;
  - a Next.js app shell;
  - a 200-character static page;
  - an ordinary page loading Cloudflare's JS-detection `challenge-platform` script;
  - a page quoting `_cf_chl_opt` in prose beyond 64 KiB;
  - a 403 page with no markers.

**Acceptance Criteria:**
- [x] `FetchResult.cf_challenge` and `waf_challenge` are set by exact, case-insensitive value
      matches on the final hop only (repeated headers included), and raw header values are
      neither stored nor logged
- [x] `detect_challenge` returns only members of `ChallengeSignal`, in fixed order and
      deduplicated, and never raises on an empty, binary or 20 MiB body (a direct unit call; the
      fetch cap is lower)
- [x] Each fixture in the expected-tuple table yields exactly its tuple
- [x] All ≥ 20 benign fixtures yield `()`
- [x] Marker search reads only `body[:65536]`: a marker ending at byte 65 536 counts, and one
      starting at 65 530 and straddling the boundary does not
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-003: `upstream_status` and `challenge_signals` on the wire (contract 1.7.0)

**Priority:** P1

**Description:** As a consumer, I want every fetched `/retrieve` response to state the upstream
status and any challenge evidence, including quarantined responses, so that a failed fetch
can't pass for content.

**Independent Test:** `/retrieve` tests with mocked fetches returning 200, 403, 404 and 503 and a
challenge fixture, on the in-process, worker, PDF and quarantine paths, asserting both fields.
Delivers the honest-outcome surface; cache behaviour is US-004.

**Implementation Hints:**
- **Version: 1.7.0, decided.** `contract/GOVERNANCE.md:75` says "No compatibility window is
  open". The repo also bumped 1.4.0 and then 1.5.0 separately while neither was published.
  "Unpublished" is not "held".
- **GOVERNANCE edits belong in this story, not US-005**, or the suite goes red.
  `tests/test_governance_docs.py` (about :283-293) compares the "current contract version is
  **X.Y.Z**" sentence (GOVERNANCE.md:29) with `CONTRACT_VERSION`, and (about :617) checks that the
  "Two semvers" section (about :46-79) names it. Update both here, and check whether
  `docs/releases.md:15` pins the current version too.
- **Model:** add to `RetrievedContent` (`models.py:59`):
  - `upstream_status: int | None = Field(default=None, ...)`, which is `None` only for a
    response built without a fetch (never on `/retrieve` after this story);
  - `challenge_signals: list[ChallengeSignal] = Field(default_factory=list, ...)`.

  The `/extract` upload model does not gain them, because uploads have no upstream.
- **Capture before `del fetch_result`.** In the orchestrator, right after the fetch and **before**
  `del fetch_result` (`orchestrator.py:660-667`, still inside the admission slot), compute
  `upstream_status = fetch_result.status_code` and
  `challenge_signals = detect_challenge(cf_challenge=…, waf_challenge=…, body=fetch_result.response_body)`
  into locals. The body is gone after that line. PDFs get `challenge_signals=()`, because the
  markers are HTML strings.
- **Plumbing: required keyword arguments, the way `redirect_chain` is passed.** There is exactly
  **one** `RetrievedContent` constructor: `build_retrieved_content` (`stage4_structuring.py:260`,
  called from `orchestrator.py:756-764`). Quarantined responses reach it too, because
  `finalize_quarantine` (about :210) returns a `SanitizationResult` that then flows into the same
  builder. About :307 is the `/extract` builder (`ExtractedContent`), which must **not** gain
  the fields. Add `upstream_status` and `challenge_signals` as **required** keyword-only
  parameters, so pyright flags every caller. **Do not** put them on `SanitizationResult`: it is
  shared with `/extract`. A quarantined challenge page must carry both fields.
- **Contract:** in `pipeline/contract.py`:
  - add `ChallengeSignal` (from US-002, if not already there);
  - bump `CONTRACT_VERSION` to `1.7.0`;
  - open a held 1.7.0 entry naming both fields and the no-cache rule (US-004 completes it).

  Run `uv run python -m scripts.export_contract` (`tests/test_contract_export.py` stays red
  until you do). Add `tests/golden/contract_1_7_0.json`. Edit none of the seven existing
  goldens (GOVERNANCE ruling (c)).
- **Test fixtures that build `FetchResult` without `status_code`** default it to 0. Validation
  found `tests/test_promptguard_policy.py:103` and `tests/test_stage1_pdf.py:706`; grep for the
  rest. Give each one an explicit `status_code=200`, so US-004's cache guard does not silently
  change what they test.
- **Rotation:** `orchestrator.py`, `stage4_structuring.py` and `contract.py` move
  (`stage5_url_audit.py` and `models.py` are not hashed). Measure each one reverted alone,
  plus an all-reverted control, under the three configs. Record it in `docs/bootstrap-notes.md`
  (with "Not replayed to Poppy"), the CLAUDE.md narrative and the GOTCHAS table. It is **not** a
  text-sanitization change: served text is unchanged, and only fields move.
- **Corpus:** stage 3's input is unchanged, so both cassettes stay byte-unchanged. If any corpus
  wire snapshot includes full responses, it gains the two fields; regenerate it deliberately
  and say so.

**Acceptance Criteria:**
- [x] GOVERNANCE.md:29 and the "Two semvers" section name 1.7.0 in this story, and
      `test_governance_docs.py` passes
- [x] `/retrieve` of mocked 200, 403, 404 and 503 HTML pages returns 200, with the body served as
      today and `upstream_status` equal to the upstream code
- [x] The same holds on the worker path (body above `html_worker_threshold_bytes`) and for a PDF,
      with `challenge_signals == []`
- [x] A Cloudflare challenge fixture (403, `cf-mitigated: challenge`, `_cf_chl_opt` body) returns
      `challenge_signals == ["challenge_header", "challenge_marker"]`
- [x] A challenge fixture that is also quarantined (stage-2 block) carries both fields with the
      same values
- [x] Status and signals are computed before `del fetch_result`, and no reference to the body
      survives it (asserted by test or code inspection noted in Implementation Notes)
- [x] Every test that builds a `FetchResult` passes an explicit `status_code`
- [x] `CONTRACT_VERSION == "1.7.0"`. `contract/openapi.yaml` and its `.sha256` are regenerated by
      the export script, `contract_1_7_0.json` exists, and the seven older goldens are
      byte-unchanged
- [x] Both corpus cassettes are byte-unchanged
- [x] The rotation is measured and recorded
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-004: Never cache a non-2xx or flagged response; count both

**Priority:** P1

**Description:** As a consumer, I want error and challenge pages kept out of the cache, and
operators to see how often they happen, so that a failed fetch is never replayed for
`cache_ttl_hours`.

**Independent Test:** Orchestrator tests asserting no cache write for 403, 404, 503 and flagged
200 responses, and a write for a clean 200, plus `/metrics` assertions. Delivers cache honesty
and observability on top of US-003.

**Implementation Hints:**
- **Cache guard:** add to the Step 8 conjunction (`orchestrator.py:790-805`):
  `content.upstream_status is not None and 200 <= content.upstream_status < 300` and
  `not content.challenge_signals`. Handle `None` explicitly, both for pyright strict and for
  correctness. A cache **hit** (`orchestrator.py:500`) returns stored content: entries written
  from now on are 2xx and unflagged by construction, and older entries are unreachable because
  US-003 rotated the revision.
- **Counters:** `retrieve.upstream_non_2xx` and `retrieve.challenge_flagged`.
  - **Semantics:** counted per **served** `/retrieve` response built from a fetch, never for a
    cache hit. A fetch whose non-2xx outcome later ends in a coded 422 (`extraction_failed`,
    `busy`, a PDF refusal) is not counted. Document that.
  - **Where:** increment in `RetrieveMetrics.record_content` (`retrieval_app.py:1419`), which
    already folds per-response state from the returned `RetrievedContent`. Skip when
    `content.cache_hit`. The orchestrator's `RetrieveMetricsSink` and `_NullRetrieveMetrics`
    need **no** change.
  - **Add each counter in the three remaining places:** the `RetrieveMetrics` attribute (:1387),
    the `RetrieveMetricsResponse` field (:856, `extra="forbid"`) and the handler dict (about
    :2390-2410). GOTCHAS: "Adding a `/metrics` counter without adding it to the model 500s the
    endpoint". The pins are `tests/test_contract_metrics.py::test_an_unmodeled_counter_fails_loudly`
    and the counter set pinned at about :196. Add both counters to that set.
- **Contract:** complete the held 1.7.0 entry in `pipeline/contract.py` with the two counters and
  the cache rule, then re-run the export (the metrics model is in the OpenAPI document). This
  moves `contract.py` again. Measure the rotation and record it as US-003 did, or fold it into
  US-003's record if both land in one commit, and say which.

**Acceptance Criteria:**
- [x] No cache write occurs for a 403, 404, 503 or 3xx-without-Location response, or for any
      response with non-empty `challenge_signals`; a clean 200 is cached exactly as before
- [x] A cache round trip of a clean 200 returns `upstream_status == 200` and
      `challenge_signals == []`
- [x] `/metrics` reports `retrieve.upstream_non_2xx` and `retrieve.challenge_flagged`, with the
      stated semantics: served fetched responses only, never cache hits, never coded 422s
- [x] The unmodeled-counter pin and the pinned counter set (`test_contract_metrics.py` about :196)
      pass with both counters, and `RetrieveMetricsSink` is unchanged
- [x] The 1.7.0 entry lists both fields, both counters and the cache rule. The export is
      regenerated and the rotation recorded
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-005: Contract 1.7.0 documentation and consumer handoff

**Priority:** P2

**Description:** As the consuming repo's maintainer, I want the 1.7.0 change documented where I
vendor and operate from, including what the signals do not prove, so that I adopt the new
fields correctly.

**Independent Test:** Doc review against the criteria. `tests/test_contract_export.py` and
`tests/test_governance_docs.py` stay green.

**Implementation Hints:**
- `contract/GOVERNANCE.md`: the current-version sentence and the "Two semvers" section were
  updated in US-003. Add the 1.7.0 line to the version history. The classification is
  MINOR (new response fields, plus a cache-admission tightening that refuses nothing previously
  accepted). **Add no new ruling.** `tests/test_governance_docs.py` pins "the fourteen rulings"
  by heading and count text, and CLAUDE.md repeats the count.
- `kit_tools/docs/API_GUIDE.md` (it embeds the contract anchor; re-run the export if it moves).
  Explain how to read both fields:
  - a non-2xx `upstream_status`, or a non-empty `challenge_signals`, is evidence of a failed or
    challenged fetch;
  - **the signals can be forged.** A hostile page can print the marker strings and so get itself
    flagged, and **an empty list is not assurance**: an unrecognised challenge yields `[]`;
  - recommend treating either as "do not use as content". Never treat `[]` as "verified page";
  - **treat an unknown `challenge_signals` member as evidence too.** A later member can then
    arrive under the existing MINOR row with no new ruling.
- `kit_tools/docs/MONITORING.md`: document both counters and their semantics.
  `kit_tools/docs/TROUBLESHOOTING.md`, in its existing format: "retrieve returns a short page with
  `challenge_signals`" → the site is bot-protected, and the scorecard measures how often.
- `docs/bootstrap-notes.md`: a Poppy consumer note. The fields are additive, the
  `contract_version` major is unchanged, and Poppy may start reading them, with the forgeability
  caveat.
- `kit_tools/arch/CODE_ARCH.md`: mention `detect_challenge` and the two `FetchResult` flags.
  `kit_tools/arch/patterns/ERROR_HANDLING.md` is unchanged (no new error code); say so.

**Acceptance Criteria:**
- [x] GOVERNANCE records the 1.7.0 classification, adds no ruling, and `test_governance_docs.py`
      passes
- [x] API_GUIDE documents both fields, their forgeability, that an empty list is not assurance,
      and the recommended handling
- [x] MONITORING documents both counters; TROUBLESHOOTING has the challenge entry in its existing
      format
- [x] `docs/bootstrap-notes.md` carries the Poppy consumer note for 1.7.0
- [x] CODE_ARCH reflects the detector and the `FetchResult` flags

## Edge Cases

- A redirect with no `Location` is final, and its 3xx is reported and not cached (US-001, US-003,
  US-004)
- A 304 never occurs (Forage sends no conditional headers). If it does, it is non-2xx and not
  cached (US-004)
- A 204 or empty 200 keeps today's empty-extraction behaviour, with `upstream_status` 204 or 200
  and no signals (US-002, US-003)
- A challenge page that also trips stage 2 or 3 is quarantined as today and still carries both
  fields (US-003)
- A cache hit returns the stored fields (always 2xx, unflagged) and is not counted (US-004)
- Binary or non-HTML bodies reach the detector without it raising (US-002)

## Out of Scope

- Refusing non-2xx responses (rejected in clarification: it would turn today's 200s into errors,
  which is MAJOR-shaped under GOVERNANCE)
- The sparse-page heuristic (deferred to the scorecard's measurement)
- Retrying with other User-Agents, solving challenges, TLS impersonation (epic Notes)
- A `/search` equivalent, and making `max_redirects` configurable

## Assumptions

- The header names and marker strings are current as of 2026-11 (sharp-search's live-tested
  markers, plus Cloudflare's documented `cf-mitigated`). The scorecard will show drift
- Consumers ignore unknown response fields (GOVERNANCE MINOR row)

## Technical Considerations

- Depends on `extraction-fidelity` (both edit the orchestrator's HTML path). Rebase the line
  numbers above onto that spec's merged tree
- **Version decision: 1.7.0.** GOVERNANCE says no window is open, and the 1.4.0 and 1.5.0
  precedent bumped separately while unpublished. 1.6.0 and 1.7.0 ship together in the next
  image
- The test-count literals are reconciled at epic close (epic Notes)

## Related Documentation

- Contract: `contract/GOVERNANCE.md`, `pipeline/contract.py`
- Monitoring: [MONITORING.md](../docs/MONITORING.md)
- Known Issues: [GOTCHAS.md](../docs/GOTCHAS.md) — "Adding a `/metrics` counter…"

## Implementation Notes

## Refinement Notes

### Research Findings

**Decision:** Serve the body; add `upstream_status` and `challenge_signals`; never cache either
**Rationale:** Forage is evidence, not a trust boundary. Additive fields are MINOR, and caching an
error page hides the failure for the whole TTL
**Alternatives considered:** a 422 for non-2xx (MAJOR-shaped); refusing errors while flagging
challenges (two behaviours for one concern)
**Source:** `pipeline/orchestrator.py:500,559-667,790-805`; `contract/GOVERNANCE.md:116`

**Decision:** Only precise signals (exact header matches, challenge-only markers); no sparse
heuristic in v1
**Rationale:** Validation measured the sparse rule firing on an ordinary short blog post. The
header and marker signals appear only on challenges
**Source:** sharp-search `src/fetch.py:314-339`; validation round 1 prototype
(`scratchpad/proto/fo6_sparse.py`)

**Decision:** Keyword-argument plumbing captured before `del fetch_result`; counters in
`record_content`
**Rationale:** `SanitizationResult` is shared and rebuilt on quarantine; the body is deleted
inside the admission slot; `record_content` already folds per-response state
**Source:** `pipeline/orchestrator.py:660-667`; `pipeline/stage4_structuring.py:53-68,210,281,307`;
`retrieval_app.py:1419`

### Scope Adjustments

- Validation round 1 (2026-11-30):
  - `sparse_scripted` was dropped, along with the `ExtractionResult` counts and the worker-frame
    change it needed;
  - the old US-003 was split into the wire fields with the contract (US-003) and the cache
    guard with the counters (US-004);
  - header capture is now two exact-match booleans;
  - forgeability documentation was added;
  - the redirect rewrite pins per-hop validation;
  - the golden count is corrected to seven;
  - ruling (n) was dropped.
- Validation round 2:
  - GOVERNANCE version edits moved into US-003;
  - the single `RetrievedContent` constructor is named, with required keyword arguments;
  - the redirect check precedes the append;
  - the 1.7.0 decision is recorded, not conditional;
  - the metrics pin set is named;
  - the 64 KiB boundary is exact;
  - consumers are told to treat unknown signal members as evidence.

### Decisions Made

## Clarifications

### Session 2026-11-30
- Q: What should `/retrieve` do with a non-2xx upstream response? → A: Serve the body, add
  `upstream_status` and probable-challenge signals, and never cache non-2xx or challenge pages
  (contract MINOR 1.7.0).
