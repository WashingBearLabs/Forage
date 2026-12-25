<!-- Template Version: 2.6.0 -->
---
feature: retrieval-scorecard
status: completed
session_ready: true
depends_on: [fetch-outcome]
vision_ref: "T2.2 — Forage hardening (measured retrieval success)"
type: epic-child
size: M
epic: forage-web-fidelity
epic_seq: 4
epic_final: true
created: 2026-11-30
updated: 2026-12-01
completed: 2026-12-01
---

# Feature Spec: Retrieval Scorecard — Measure How Often `/retrieve` Gets the Page

## Overview

Forage measures safety thoroughly (the injection corpus, floors, cassettes), but it has no
number for **whether retrieval worked**. Nobody knows what share of bot-protected pages come
back as content, as a challenge, or as an error. Without that number, three questions can only
be argued from anecdote:

- the deferred decision on TLS fingerprint impersonation;
- the deferred sparse-page challenge heuristic;
- whether SearXNG's Brave engine returns relative URLs.

sharp-search answers the same question with `tests/bots.py`: about 60 live URLs grouped by
bot-detection vendor, each paired with a phrase from the real page, giving a pass rate. This
spec builds Forage's version as an **operator-run, non-hermetic tool** that calls a *running*
Forage over HTTP, so it measures the deployed thing. It adds a per-engine SearXNG probe, records
the deferred and declined ideas, and ends with a `[HUMAN]` baseline run.

The tool is never part of `uv run pytest` or CI gating. The hermetic suite tests only the
script's logic, and the socket guard is never relaxed.

## Goals

- One command produces a per-vendor table of `/retrieve` outcomes in six closed tokens (error,
  quarantined, flagged, refused, content, silent_miss) for at least 40 protected URLs across at
  least 6 bot-protection vendors, plus an unprotected control group.
- One command reports, per SearXNG engine and over the engines Forage actually queries, how many
  results carry a URL that Forage's parse rule would omit.
- Output carries only counts, URLs from the curated site list, closed tokens and closed URL
  shapes, never fetched page text or upstream strings. Pinned by sentinel tests on every output
  path.
- The baseline is recorded with its date, host class, image digest and Forage's own reported
  `contract_version` and health.

## User Stories

### US-001: `/retrieve` scorecard runner and classifier

**Priority:** P1

**Description:** As the owner, I want a repeatable measurement of how often `/retrieve` returns
real page content on bot-protected sites, so that fetch decisions are made from numbers.

**Independent Test:** `tests/test_retrieval_scorecard.py` drives `main()` with injected fake HTTP
functions returning canned `/health` and `/retrieve` responses, and asserts classification, the
table and the JSON output. Delivers the tool without any network (the site list arrives in
US-002; tests use an inline list).

**Implementation Hints:**
- New `scripts/retrieval_scorecard.py`, run as `uv run python -m scripts.retrieval_scorecard
  --base-url http://127.0.0.1:8020 --sites scripts/data/scorecard_sites.json`. Model the CLI on
  `scripts/bench_promptguard.py`:
  - `argparse` with validators (`_base_url`, `_positive_int`; `_options` at :350);
  - `main(..., get_fn=..., post_fn=...)` injection (:560);
  - a docstring `test_mapping:` block (:9-11).

  Its `post_fn` posts multipart `/extract`, so write a JSON poster for `/retrieve`.
  `scripts/` is not in the image, but it **is** under ruff and pyright strict. Import nothing
  from the service.
- **Preflight:** `GET /health` once and record `status`, `degraded_reasons`,
  `promptguard_loaded` and `contract_version` in the run header. **Exit 2 with a clear message**
  in any of these cases:
  - `/health` is unreachable, not JSON, or lacks `contract_version`;
  - the version does not parse as three integers `major.minor.patch`;
  - `major != 1`;
  - `(minor, patch) < (7, 0)`.

  Compare integer tuples, never strings (`1.10.0` > `1.7.0`). Without `upstream_status` and
  `challenge_signals` the outcome tokens cannot be told apart.
- **Degraded classifier:** when `promptguard_loaded` is false, refuse (exit 2) unless
  `--allow-degraded` is passed, because quarantine rates would then reflect the missing model
  rather than the sites. Any other degraded `status` prints a WARNING line in the header.
- **Requests:** each `POST /retrieve` sends `{"url": …, "cache_ttl_hours": 0, "extract_mode":
  "full"}`. `cache_ttl_hours: 0` bypasses the cache read and write (validated against
  `models.py:267`). `extract_mode: "full"` prevents summary trimming (the default `summary`
  drops paragraphs). Use a per-request timeout of `--timeout`, default **240 s**. It must exceed
  Forage's absolute fetch deadline plus `promptguard_wait_seconds` (90, `config.yaml:120`). Read
  the fetch deadline from config and state the arithmetic in the docstring.
- **Concurrency:** `--workers` defaults to **1**. Shipped config has `fetch_concurrency: 1` and
  `admission_queue_depth: 4`, so extra workers only queue and invite `busy`. Allow up to 4.
  Add `--interval` seconds between requests to the same host, default 2.
- **Classification:** one ordered list, **first match wins**, using closed tokens:
  1. `error`: a Forage HTTP status other than 200, or a transport failure or timeout. The
     **error token** comes from a closed rule:
     - `http_<status>`;
     - plus `:<code>` only when the body is a JSON object whose `error` field is a `str`
       matching `^[a-z_]{1,40}$`. A non-JSON body, a non-object body or a non-`str` `error`
       gives `http_<status>` alone;
     - `transport_error` or `timeout` for client failures.

     Never record `detail`, `reason` or exception text.
  2. `quarantined`: `injection_detected` is true. That covers Forage's own block, and the body
     is a fixed placeholder.
  3. `flagged`: `challenge_signals` is non-empty.
  4. `refused`: `upstream_status` is `None` or not in 200-299.
  5. `content`: the phrase is found case-insensitively in `body`.
  6. `silent_miss`: everything else, so 2xx, no signals, not quarantined, phrase absent. That
     means an undetected challenge, extraction loss or a stale phrase. Report it prominently,
     with that caveat in the table footer.
- **Output:**
  - a per-vendor table (counts and percentages per token, total N), a totals row, and the
    control group shown separately;
  - optional `--json PATH` with a run header (date, base URL, health snapshot, `--image-digest`
    as supplied by the operator, script version) and per-URL records
    `{vendor, url, outcome, error_token, upstream_status, challenge_signals, phrase_found,
    body_chars}`, where `body_chars` is an int.

  **Never** include `body`, `title` or any server text. `challenge_signals` values are filtered
  to the closed `ChallengeSignal` set before output, anything else becoming `other`. The script's
  local copy of that set is pinned by a test asserting equality with
  `typing.get_args(pipeline.contract.ChallengeSignal)`.
- **Sentinel tests:** put a unique sentinel in a canned success `body` and `title`, in an error
  body's `detail`/`reason`, and in a transport exception message. Assert it appears in neither
  stdout, stderr nor the JSON.
- Build canned `/retrieve` responses from `RetrievedContent(...).model_dump()` in the tests (tests
  may import the service), so a field rename fails a test.
- Add `scripts/retrieval_scorecard.py` → `tests/test_retrieval_scorecard.py` to
  `kit_tools/testing/TESTING_GUIDE.md`'s `test_mapping`, with the `scripts/bench_promptguard.py`
  entry at about :335 as the model. The collected-count literal is reconciled at epic close.

**Acceptance Criteria:**
- [x] The classifier implements the six-step first-match order; one test per token, plus overlap
      tests: signals with the phrase (gives `flagged`), quarantined with signals (gives
      `quarantined`), and `upstream_status` None (gives `refused`)
- [x] The error token follows the closed rule for a coded 422, a bare-`detail` 503, a redacted
      validation 422, a non-JSON 500, a non-`str` `error`, a transport failure and a timeout
- [x] The preflight records the health snapshot and exits 2 for: unreachable `/health`, non-JSON
      or missing version, unparseable version, major ≠ 1, below 1.7.0 (with `1.10.0` accepted),
      and `promptguard_loaded` false without `--allow-degraded`. Other degraded states warn
- [x] The local `ChallengeSignal` copy equals the contract's set (test)
- [x] Every request sends `cache_ttl_hours: 0` and `extract_mode: "full"` with the configured
      timeout. `--workers` (default 1) bounds concurrency, pinned with a fake recording peak
      in-flight calls, and `--interval` spaces requests to the same host
- [x] The table shows per-vendor and total counts and percentages, with the control group
      separate. `--json` writes the run header and per-URL records with only the listed keys
- [x] The sentinel string from success bodies, titles, error details and exception messages
      appears in no output
- [x] TESTING_GUIDE `test_mapping` is updated
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-002: Curated site list and its validating loader

**Priority:** P2

**Description:** As the owner, I want a curated, validated list of protected URLs with phrases,
so that the scorecard measures a stable, attributable set.

**Independent Test:** Loader tests over valid and invalid inline documents, plus one test that
loads the committed file and checks the minimums. Delivers the data set.

**Implementation Hints:**
- `scripts/data/scorecard_sites.json`, shaped as `{"_source": str, "vendors": {vendor:
  [{"url": str, "phrase": str}]}, "control": [{"url", "phrase"}]}`. The vendors are
  Cloudflare, Akamai, DataDome, PerimeterX, Kasada, AWS WAF and Imperva. **The `_source` key is
  allowed explicitly.** It credits sharp-search `tests/bots.py` (MIT) if seeded from it, and
  says how vendors were attributed.
- A loader in the script (`load_sites(path) -> Sites`) refuses each of these:
  - unknown keys;
  - a vendor outside the closed list;
  - an empty phrase, or one over 40 characters;
  - a non-`https?` URL;
  - a duplicate URL anywhere in the file;
  - fewer than 40 protected URLs (the control group excluded) across fewer than 6 vendors.
- **Phrases are short generic page words, never copied passages.** The list is checked against
  live pages at the `[HUMAN]` baseline (US-005): any URL that comes back `silent_miss` is
  hand-checked, and its phrase is fixed or the URL dropped before the baseline is recorded.
- Vendor attribution is best-effort (sites change vendors). The baseline reports per-vendor
  numbers as indicative, with the totals as the headline.

**Acceptance Criteria:**
- [x] The committed file has ≥ 40 protected URLs across ≥ 6 vendors, plus a control group, and
      loads cleanly
- [x] The loader refuses each invalid case above, one test per case, and accepts `_source`
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-003: Per-engine SearXNG URL probe

**Priority:** P2

**Description:** As the owner, I want to know, per SearXNG engine Forage queries, how many
results Forage's parse rule would drop, so that I can decide whether the SearXNG `brave` engine
earns its place.

**Independent Test:** Hermetic tests feed canned SearXNG JSON through the counting and shaping
functions and assert the per-engine counts and printed shapes. Delivers the measurement logic
without a network.

**Implementation Hints:**
- `scripts/searxng_url_probe.py` (separate from the scorecard; it talks to the companion, not to
  Forage). Run it as `uv run python -m scripts.searxng_url_probe --searxng-url URL`.
- **Request shape, matching Forage exactly:** `GET /search?q=…&format=json&pageno=1&engines=<SEARXNG_ENGINES>`.
  The script keeps its own copy of the engine list, and a test asserts it equals
  `pipeline.search_providers.searxng.SEARXNG_ENGINES`. Without `engines=`, SearXNG answers
  from its defaults, which is not what Forage queries.
- **Attribution:** SearXNG merges duplicate results. Count each result once for **every** name in
  its `engines` list (falling back to `engine`), so a merged Brave result is not undercounted.
  Report per engine `total`, `unusable` and percentage, and mark any engine with `total < 30`
  as `insufficient sample`.
- **Unusable rule:** reproduce **all of `_url_rule_parse`'s semantics**
  (`pipeline/orchestrator.py`, about :1292-1314), not just a two-line test. The URL is unusable
  when:
  - `urlsplit` raises `ValueError` (for example `http://[::1`): shape `unparseable`;
  - reading `.port` raises (an out-of-range or invalid port);
  - it carries userinfo (`username` or `password`);
  - the scheme is not `http`/`https`, or there is no hostname.

  Every step runs inside its own `try`, so one malformed upstream URL never crashes the probe.
  It is still only the **parse rule**, not the whole `_SEARCH_URL_RULES` set; say so in the
  output header. The agreement test imports `_url_rule_parse` and `_UrlState`, builds
  `_UrlState(raw=u, value=u)` for each fixture, and asserts both rules agree, with fixtures for
  each rejection above.
- **Closed output, never raw upstream strings:**
  - an engine name prints only if it is in `SEARXNG_ENGINES`; otherwise `other`;
  - each unusable URL is reduced to a **shape**: a scheme token from {`http`, `https`, `none`,
    `other`}, then `host` or `nohost`, then up to two path segments. A segment is shown only if
    it matches `^[A-Za-z0-9_-]{1,16}$` (**no dots**, so a hostname-looking segment never
    prints); otherwise it shows as `*`. Scheme `other` prints no segments, and an unparseable
    URL prints `unparseable`. Examples (verify each in a test):
    - `/go/v1/x` → `none/nohost/go/v1`;
    - `http:///go/v1/x` → `http/nohost/go/v1`;
    - `javascript:alert(1)` → `other`;
    - `example.com/a` → `none/nohost/*/a`;
    - `http://[::1` → `unparseable`;
  - counts are printed per shape. Titles, snippets and URLs are never printed.
- **Reaching the companion:** the shipped compose fragments publish no SearXNG port
  (`compose/minimal.yml:166`, deliberately). Document two options in the script's docstring: run
  the probe in a throwaway container on the compose network, or use a temporary local override
  publishing `127.0.0.1:<port>`, then remove it. The probe needs network reach, not
  `SEARXNG_SECRET` (that is the container's own setting). Shipped `settings.yml` has
  `server.limiter: false`, so `limiter.toml`'s API limits are inert, assuming the operator has
  not set `SEARXNG_LIMITER`; note that in the docstring. The probe counts the **whole** first
  results page, while Forage may serve fewer (`num_results`); say so in the output header. Still
  space the queries
  with `--interval`, default 3 s, to be gentle with engines.
- Use 20 fixed neutral queries, listed in the script.

**Acceptance Criteria:**
- [x] Requests send `format=json`, `pageno=1` and `engines=` equal to `SEARXNG_ENGINES` (an
      equality test against the constant)
- [x] For canned SearXNG JSON, per-engine totals and unusable counts are exact, including merged
      results credited to every listed engine, relative `/go/v1/…`, `http:///go/v1/…`,
      scheme-less and `javascript:` URLs, and an `insufficient sample` marker below 30
- [x] The script's rule and `_url_rule_parse` (via `_UrlState(raw=u, value=u)`) agree on every
      fixture, including unparseable, invalid-port and userinfo URLs, and no fixture crashes the
      probe
- [x] `scripts/searxng_url_probe.py` → `tests/test_searxng_url_probe.py` is added to
      TESTING_GUIDE `test_mapping`
- [x] Output contains only allowlisted engine names and closed shapes, and each listed shape
      example is reproduced by a test. The sentinel `SENTINEL.must-not-print-0001` (contains a
      dot and is over 16 characters, so it fails the segment rule) placed in a title, a snippet,
      an engine name and a URL path segment appears in no output
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-004: Record deferred and declined ideas in DECISIONS

**Priority:** P2

**Description:** As a future maintainer, I want the ideas this epic considered and did not build
written down with their reasons, so that they aren't rediscovered and re-argued.

**Independent Test:** Doc review: one DECISIONS entry with every item below and its reason.

**Implementation Hints:**
- In `kit_tools/arch/DECISIONS.md` → `## Decision Log`, follow the existing entry format
  (context, decision, consequences, source). Add one entry, "Web fidelity: what was deferred and
  declined (2026-11-30)", sourced to this epic, its wrapper's Notes and sharp-search `ba28252`.
  Copy the clarification answers into the entry itself, because this spec is archived:
  - **TLS fingerprint impersonation (`curl_cffi`): deferred.** It is the biggest lever on
    bot-protected sites (sharp-search reports 66% on its 64-site set). It would also mean a
    fetcher rewrite (DNS pin via curl `CONNECT_TO`, bounded body reads, Forage's own
    decompression), a native wheel in the supply chain, and a policy step toward evading
    detection. Decide from the US-005 baseline; if pursued, it gets its own epic.
  - **The sparse-page challenge heuristic: deferred.** It fired on an ordinary short blog post in
    validation. Decide from the baseline's `silent_miss` and `body_chars` data.
  - **JavaScript challenge solver: declined.** Executing untrusted page scripts, even sandboxed,
    is the attack surface Forage exists to avoid.
  - **Link-preview User-Agent fallback: declined.** It gets content by pretending to be
    Slack/iMessage. That is a policy question, and it is brittle.
  - **SearXNG answers/infoboxes: declined for now.** New attacker-controlled text on a new
    response field, for modest value.
  - **Per-start SearXNG secret: declined.** It contradicts the companion Dockerfile's recorded
    "no entrypoint wrapper, no forked code" and "a missing secret is a hard start failure"
    decisions.
  - **Offset paging of long pages: declined.** It would mean extracting and scanning past
    `max_extracted_characters`, against the PromptGuard budget, and the consumer can already
    slice the served text.
  - **An MCP adapter inside Forage: declined.** An adapter is a consumer and belongs outside this
    repo.

**Acceptance Criteria:**
- [x] DECISIONS.md has one dated entry listing all eight items, each with its decision
      (deferred/declined) and reason, and with the clarification answers quoted in the entry
- [x] The entry cites sharp-search at `ba28252`

### US-005: [HUMAN] Run the baseline and decide the Brave engine

**Priority:** P3

**Description:** As the owner, I want a recorded baseline from a real host, so that later changes
(including any TLS impersonation epic) are measured against it.

**Independent Test:** The baseline file exists with its date, host class, image digest, health
snapshot and counts, and the Brave decision is recorded.

**Implementation Hints:**
- Run on thelab against an image built from the merged epic, or the next published image. Run
  the scorecard (`--json` to a scratch path, `--image-digest` set) and the probe. **Hand-check
  every `silent_miss` URL** and fix or drop stale phrases (US-002), then run again. Clean up per
  the thelab rule: delete scratch dirs, images and volumes, and never touch production.
- Record in a new `docs/scorecard.md`, counts only:
  - date and host class (residential or datacentre IP, since sites judge the IP);
  - image digest, plus the health snapshot and `contract_version` from the run header;
  - the per-vendor table, the control group and the per-engine table, with sample sizes.

  Commit no per-URL JSON.
- **Brave SearXNG engine decision:** the owner sets the threshold at baseline time and records it.
  If Brave's unusable share exceeds it, remove `brave` in a follow-up change. That touches
  `SEARXNG_ENGINES` at `pipeline/search_providers/searxng.py:66` (the orchestrator imports it as
  `_SEARXNG_ENGINES`), the `settings.yml` `keep_only` list, `tests/test_searxng_docker.py`, and
  `docs/searxng.md`. Measure whether `sanitizer_revision` moves (only `orchestrator.py` is
  hashed, and its bytes don't change) and record the result. The SearXNG engine is not Forage's
  paid Brave provider.
- Feed the `silent_miss`, `flagged` and `body_chars` data into the deferred TLS and
  sparse-heuristic decisions.

**Acceptance Criteria:**
- [x] `docs/scorecard.md` records date, host class, image digest, health snapshot, contract
      version, and the per-vendor, control and per-engine tables with sample sizes, with no page
      text and no per-URL dump
- [x] Every `silent_miss` URL was hand-checked before recording
- [ ] The Brave SearXNG engine decision is recorded with the threshold used and the measured share
      — **not met** (corrected 2026-12-23): no Brave sample existed, so no share was measured and
      no threshold set. The deferral is recorded instead; see the close-out below
- [x] Thelab scratch artefacts are cleaned up

## Edge Cases

- A site rate-limits the run: its outcomes are `refused` or `flagged`, with no retry. The table
  is a snapshot (US-001)
- Forage at capacity returns 422 `busy`, classified `error` with token `http_422:busy`. Lower
  `--workers` (US-001)
- A challenge page contains the phrase (for example a brand name): signals are checked before the
  phrase, so it is `flagged` (US-001)
- A degraded Forage: the run proceeds with a header WARNING, and quarantine rates are read with
  that caveat (US-001)
- SearXNG returns zero results for a query: counted, not an error (US-003)

## Out of Scope

- Running in CI (live network, IPs that sites judge, and flaky by nature)
- Any change to Forage's runtime
- Automatic removal of the Brave engine

## Assumptions

- The operator runs the scripts from a checkout with `uv`, against a Forage and a companion they
  control
- Outcome rates vary by network and time; the baseline is a dated observation, not a gate

## Technical Considerations

- Depends on `fetch-outcome` for `upstream_status` and `challenge_signals`; the preflight refuses
  older targets
- Both scripts stay free of service imports; their tests may import service code to pin
  agreement
- The test-count literals are reconciled at epic close (epic Notes)

## Related Documentation

- Existing operator tooling: `scripts/bench_promptguard.py`, `tests/test_bench_promptguard.py`
- Testing: [TESTING_GUIDE.md](../testing/TESTING_GUIDE.md)
- Decisions: [DECISIONS.md](../arch/DECISIONS.md)

## Implementation Notes


**US-005 close-out (2026-12-01; attributions corrected 2026-12-23):**
- **Brave criterion: not met, deferred.** Deferring with no measured share and no threshold was
  the implementing agent's recommendation; the owner did not rule on it (an earlier version said
  "owner-accepted").
  No run on the residential host produced a Brave sample (0 results in 20 queries, upstream
  rate-limited, in both passes and the rerun). The decision and its revisit condition are in
  `docs/scorecard.md`, "Brave SearXNG engine decision".
- **Thelab cleanup confirmed:** after each run, the scratch directory `~/forage-validation`, the
  candidate images (`forage-scorecard:*`, `forage-scorecard-searxng:*`) and the compose network
  were removed. Production containers were untouched (the same 24 before and after). With the
  owner's approval, the agent then pruned the BuildKit cache to a 12 GB reserve.

## Refinement Notes

### Research Findings

**Decision:** Call a running Forage over HTTP rather than importing the fetcher
**Rationale:** It measures the deployed path (admission, worker, extraction, signals);
`bench_promptguard.py` sets the pattern
**Alternatives considered:** importing `fetch_url` directly (skips extraction and the signals,
and pulls the service into `scripts/`)
**Source:** `scripts/bench_promptguard.py:164-172,350,560`; sharp-search `tests/bots.py`

**Decision:** The Brave relative-URL question is measured, not assumed
**Rationale:** Upstream `searx/engines/brave.py` reads `url` from Brave's embedded data; whether
it is relative depends on live responses
**Source:** https://github.com/searxng/searxng/blob/master/searx/engines/brave.py (2026-11-30)

### Scope Adjustments

- Validation round 1 (2026-11-30):
  - added a `quarantined` token and a first-match order;
  - closed the error-token rule;
  - added the `/health` preflight and the contract gate;
  - `extract_mode: "full"`, workers default 1, per-host spacing and a timeout;
  - split the site list into US-002, with a validating loader;
  - the probe sends `engines=`, credits merged results, prints only closed shapes and documents
    reachability;
- Validation round 2:
  - the preflight compares integer tuples and handles missing or unreachable `/health`;
  - a missing classifier is refused unless `--allow-degraded`;
  - the timeout covers fetch plus classifier wait;
  - the error token handles non-JSON and non-`str` cases;
  - the shape examples are corrected, with no-dot segments and a working sentinel;
  - the probe reproduces all of `_url_rule_parse`, crash-safe;
  - the probe test mapping is named;
  - the sparse heuristic joins the deferred list;
  - the Brave removal touch-list is corrected.

### Decisions Made

## Clarifications

### Session 2026-11-30
- Q: Where does TLS fingerprint impersonation go? → A: Decide after the baseline; it is not in
  this epic.
- Q: Which small ideas belong in this epic? → A: None. Record answers/infoboxes, the per-start
  secret and offset paging as declined, with reasons.
