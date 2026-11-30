<!-- Template Version: 2.6.0 -->
---
feature: search-query-guard
status: completed
session_ready: true
depends_on: []
vision_ref: "T2.2 — Forage hardening (search cost and policy integrity)"
type: epic-child
size: M
epic: forage-web-fidelity
epic_seq: 1
epic_final: false
created: 2026-11-30
updated: 2026-11-30
completed: 2026-11-30
---

# Feature Spec: Search Query Guard — SearXNG Syntax Is Text, Not Control

## Overview

`SearxngProvider.search()` (`pipeline/search_providers/searxng.py:203`) sends the caller's
query to SearXNG as `q`, after only a length cut (`query[: self.settings.query_max_chars]`,
:207). SearXNG then parses **every** whitespace-separated token for control syntax (upstream
`searx/query.py`, `RawTextQuery._parse_query`; the loop never stops at a plain token). The
companion image's pinned revision (`3e454637`, digest at `searxng/Dockerfile:36`) has five
parsers. Behaviour was **measured on the pinned image** during validation (2026-11-30):

| Token | SearXNG meaning | Effect on Forage today |
|---|---|---|
| `<N` | timeout limit (`<1` = 1 s, `<850` = 850 ms) | engines time out → zero results + non-empty `unresponsive_engines` → `ProviderFailure(rate_limited)` (`orchestrator.py:1717-1735`) → **chain advances to paid** |
| `!!x` | external bang: redirect to another site | SearXNG answers **302** (measured: `!!g python` → google.com) → `hard_error`/`http_302` (`searxng.py:234-245`) → **chain advances to paid** |
| `!!` | "feeling lucky" | **no redirect under `format=json`** (measured: 200; the JSON response returns before the redirect is checked). Neutralised anyway, for robustness |
| `!x` | select an engine or category | can select **any engine the image loads**. With `use_default_settings: true` that is the full upstream default set (about 84 engines, `settings.yml` comment block about :95-115), not just the two the file disables (`bing`, `ahmia`) |
| `:x` | force a language | changes results; harmless, but still caller-controlled syntax |

So any caller can spend the operator's paid quota by wording a query, and can reach engines
the operator never chose. This spec:

- makes those tokens plain text (US-001);
- trims the companion config to exactly the engines Forage uses (US-003, now P1: the second,
  independent control);
- stops a SearXNG redirect from ever reaching a later provider (US-002).

## Goals

- For every query, the SearXNG `q` parameter contains no token that SearXNG's five parsers
  would treat as control syntax. Pinned by a test running vendored copies of the five
  `check()` predicates over the outbound query, for a hostile table and every truncation
  offset. (Prototyped during validation: 200 000 fuzz queries, zero escapes.)
- A SearXNG 3xx produces **zero** later-provider calls: `metrics.paid_calls` and
  `fallback_fired` unchanged on every chain shape. Pinned by tests.
- The companion image exposes exactly the four engines in `SEARXNG_ENGINES`, verified by a
  blocking `searxng_smoke.py` check that reads SearXNG's own `/config` (measured during
  validation: with `keep_only`, `/config` lists exactly the four on an `--internal` network).
- The six `8e449fc` wire/counter captures (`tests/test_search_pipeline_pins.py`) stay
  byte-identical. None of their queries contains a token starting with `!`, `<` or `:`.

## User Stories

### US-001: Neutralise SearXNG modifier tokens in the outbound query

**Priority:** P1

**Description:** As an operator, I want caller queries sent to SearXNG with their control
syntax made inert, so that no wording of a query can force engine timeouts, redirects or
engine selection.

**Independent Test:** Unit tests over a pure `neutralize_searxng_query()`, and over
`SearxngProvider.search()` with a mocked transport asserting the exact `q` sent. Delivers the
cost and policy fix for the syntax vector with no orchestrator change.

**Implementation Hints:**
- Add a pure function `neutralize_searxng_query(query: str) -> str` in
  `pipeline/search_providers/searxng.py`. That module is **not** a `_REVISION_SOURCES` member
  (`pipeline/sanitizer_revision.py:16-26`), so this story causes no rotation. Measure the
  revision before and after to confirm.
- **Mirror SearXNG's tokeniser exactly.** Split with `re.split(r"(\s+)", query)`, the same call
  as upstream `_parse_query`, and keep the whitespace parts. Rejoin with `"".join(...)`, so
  whitespace (Unicode whitespace included) is preserved byte for byte.
- **The rule:** wrap in double quotes any non-whitespace token whose **first character** is
  `!`, `<` or `:` (giving `"<1"`, `"!!"`, `"!ahmia"`, `":en"`). All five upstream `check()`
  predicates test `raw_value[0]` or `startswith('!!')`, so a token starting with `"` matches
  none of them. Don't strip tokens: dropping `!important`, `<html>` or `:)` would silently
  change the caller's search. Quoting keeps the text and removes only the control meaning.
- **Order: neutralise, then truncate.** Replace :207 with
  `outbound_query = neutralize_searxng_query(query)[: self.settings.query_max_chars]`. A cut
  can only shorten the last token. A prefix of a quoted token still starts with `"`, and a
  prefix of a plain token keeps its plain first character. Each neutralised token costs 2
  characters of the 400 budget; that is accepted.
- **Vendored predicates for the test.** Copy the five `check()` bodies into the test as plain
  functions:
  - `<` → `raw[0] == "<"`;
  - `:` → `raw[0] == ":"`;
  - `!!x` → `raw.startswith("!!") and len(raw) > 2`;
  - `!x` → `raw[0] == "!" and (len(raw) < 2 or raw[1] != "!")`;
  - `!!` → `raw == "!!"`.

  Name the source (`searx/query.py` at `3e454637`) and the image digest in a comment, so a
  future upstream parser is a known review point at the next image bump.
- Apply this to SearXNG only. The paid Brave provider has its own query syntax and its own
  `search_brave_query_max_chars` bound (`retrieval_app.py:468`). Leave it unchanged.
- Existing tests to keep green: `tests/test_search_providers.py`
  (`test_status_mapping_precedes_any_body_read`, :794) and the pins in
  `tests/test_search_pipeline_pins.py`.

**Acceptance Criteria:**
- [x] `neutralize_searxng_query` wraps every non-whitespace token starting with `!`, `<` or `:`
      in double quotes, and leaves every other character unchanged, whitespace included
- [x] No token of the outbound `q` satisfies any vendored SearXNG predicate, for a table that
      includes `<1 q`, `q <850`, `!!`, `!! q`, `!!w q`, `!ahmia q`, `q !bing`, `:en q`,
      `C# !important`, `<html> tag`, `a\t!b\nc`, `a !b`, `a　<1`, `"!x"`, `!x"y` and a
      query made only of modifiers
- [x] The outbound `q` is truncated *after* neutralisation, and no truncation offset of any
      table entry yields a token that satisfies a vendored predicate
- [x] A property test over random queries drawn from an alphabet including `!`, `<`, `:`, `"`,
      ASCII and Unicode whitespace finds no escaping token (fixed seed, at least 10 000 cases)
- [x] A query with no `!`/`<`/`:`-initial token is sent byte-identical to today's (pinned)
- [x] The paid Brave provider's outbound query is unchanged (pinned)
- [x] `derive_sanitizer_revision()` is unchanged by this story (measured, recorded in
      Implementation Notes)
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-002: A SearXNG redirect stops the chain

**Priority:** P1

**Description:** As an operator, I want a 3xx from SearXNG treated as a terminal anomaly, not
as an ordinary failure, so that no remaining or future redirect path can reach a paid
provider.

**Independent Test:** Orchestrator tests with a fake SearXNG provider returning
`ProviderFailure(hard_error, "http_302")` ahead of a fake paid provider. The paid provider is
never called, and the outcome and counters are pinned. Delivers defence in depth,
independent of US-001.

**Implementation Hints:**
- Today every `ProviderFailure` advances (`_query_provider_chain`,
  `orchestrator.py:1665-1764`; the `continue` at about 1737-1752).
- **Add one rule, at the point where a `ProviderFailure` is recorded.** The failure is terminal
  when **all** of these hold:
  1. it comes from the provider whose `name` equals `SEARXNG_PROVIDER_NAME`. Identity is the
     name token, **never `isinstance`** (ruling 28, `_legacy_searxng_codes` docstring at about
     :1473);
  2. `failure_class == "hard_error"`;
  3. `re.fullmatch(r"http_3\d\d", detail)`.

  Evaluate the predicate on the **post-guard** `failure.detail` (after the token guards), not the
  raw provider detail. **Place the rule after the existing legacy raise**
  (`if legacy_codes and index == len(chain) - 1: raise …`): placed before it, a legacy 3xx would
  become `search_unavailable` and change the code on the wire (measured in validation round 2).
  SearXNG is always index 0 in any constructible chain today (free first). Record the failure in
  `provider_errors` and log it as today, then `break` before the next iteration.
  Breaking before the next iteration means `fallback_fired` (incremented at the top of each
  iteration with index > 0) and `paid_calls` stay unchanged.
- **Scope decision: the rule stops all traversal, later free providers included.** A
  redirecting SearXNG means a misconfigured or abused companion. Silently trying the next
  provider is the behaviour being removed, and no second free provider exists today.
- **What the caller sees:** the existing exhausted-chain outcome. On a multi-provider chain,
  `_search_unavailable_error` (:1764), whose reason lists `provider_errors` entries as
  `<name>: <failure_class>`, so `searxng: hard_error`. On the legacy single-SearXNG chain,
  `_searxng_pipeline_error` (it already maps `http_*` to `searxng_error`, about :1492-1500).
  No new error code, no contract change. The `http_3xx` detail is visible only in the existing
  WARNING line `search_provider_failed … detail=http_302` (the token emitted by `orchestrator._log_provider_failure`). **Never read or log the
  `Location` header.**
- `orchestrator.py` is hashed, so **this story rotates `sanitizer_revision`**. Measure it: revert
  the file alone, read-only, and reproduce the pre-story value under default, `config.yaml`
  and `bench/config.yaml`. Record the sixty-sixth rotation in `docs/bootstrap-notes.md` (with
  "Not replayed to Poppy"), in the CLAUDE.md Coexistence narrative and in the GOTCHAS
  "`sanitizer_revision` has deliberately diverged from Poppy's" table. Say it is not a
  text-sanitization change.
- **Accepted residuals: record them in `kit_tools/arch/SECURITY.md`.** Engine-level bang syntax
  inside an engine's own query language, SearXNG suspending an engine after its own errors, and
  queries an engine rejects can each still produce the unresponsive-engines shape, and so paid
  fallback. None of them is SearXNG control syntax (see Out of Scope).
- **Upgrade note:** an operator whose `SEARXNG_URL` redirects (http → https, a trailing-slash
  301) used to get silent paid fallback on every query, and now gets a loud
  search-unavailable error (invariant 5). Put that sentence in the rotation record, in the
  bootstrap-notes release notes for the next version, and in
  `kit_tools/docs/TROUBLESHOOTING.md`, following its existing `###` entry structure. The
  entry's symptom is "search fails with `searxng: hard_error`; the log shows
  `search_provider_failed provider=searxng failure_class=hard_error detail=http_30x`". Its
  remedy is to check `SEARXNG_URL` for a redirecting base.
- **Provider-level pin:** the mapping of 301/302/303/307/308 to `("hard_error", "http_<code>")`
  before any body read **already holds** (`follow_redirects=False`, `searxng.py:214`).
  Characterise it with a test in `tests/test_search_providers.py`, which has no 3xx test today.
  Mark it as a pin, not new behaviour.
- Model the tests on `test_failure_advances_to_next_provider_with_its_own_budget` (:3424) and
  `test_raising_provider_is_recorded_as_hard_error_and_chain_advances` (:3516) in
  `tests/test_orchestrator.py`. Include a fake **non-SearXNG free provider** returning
  `http_302`, which must still advance, proving the rule keys on the name.
- `pipeline/search_providers/policy.py` (the paid-prefix rule) is unchanged. The new rule
  applies after policy has shaped the chain.

**Acceptance Criteria:**
- [x] (Pin) SearXNG answering 301/302/303/307/308 yields
      `ProviderFailure("hard_error", "http_<code>")` before any body read
- [x] On a SearXNG → paid Brave chain, a SearXNG 3xx gives the existing search-unavailable
      outcome, with zero paid calls, `fallback_fired` unchanged and the failure listed in
      `provider_errors`
- [x] A non-SearXNG provider returning `http_302` still advances the chain (name-keyed rule)
- [x] On the legacy single-SearXNG chain, a 3xx still produces today's `searxng_error`
      outcome (pinned unchanged)
- [x] Non-3xx SearXNG failures (timeout, 429, 5xx, the unresponsive-engines shape) still advance
      exactly as before, and the six `8e449fc` captures are byte-identical
- [x] The rule sits after the legacy raise and tests the post-guard `failure.detail`
- [x] `kit_tools/arch/SECURITY.md` records the three accepted residuals from Out of Scope
- [x] No code path reads or logs the response's `Location` header (asserted on the log capture
      of the 3xx test)
- [x] The rotation is measured and recorded in `docs/bootstrap-notes.md`, the CLAUDE.md
      narrative and the GOTCHAS rotation table, with the upgrade note
- [x] TROUBLESHOOTING has the redirecting-`SEARXNG_URL` entry in its existing format
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-003: The companion SearXNG loads only the engines Forage queries

**Priority:** P1

**Description:** As an operator, I want the companion to load only Forage's four engines, so
that no request (a bang, or a direct call to the container) can reach any other engine.

**Independent Test:** Hermetic tests over `searxng/config/settings.yml`, plus a blocking
`searxng_smoke.py` check of the running container's `/config`. Delivers a config-level
guarantee independent of US-001.

**Implementation Hints:**
- **Config.** In `searxng/config/settings.yml`, replace `use_default_settings: true` with:
  ```yaml
  use_default_settings:
    engines:
      keep_only: [duckduckgo, brave, startpage, mojeek]
  ```
  Then delete the `bing` and `ahmia` entries. `keep_only` is **confirmed** in the pinned
  `searx/settings_loader.py` (`3e454637`), measured during validation: the container starts,
  `/config` lists exactly the four, and `!bing` stops selecting an engine. The named `engines:`
  entries (timeouts) still merge over the kept defaults. No `remove:` fallback is needed.
- **Rewrite the comment block** above `engines:` (about :95-115). It describes the old
  inherit-everything model and names the alias `_SEARXNG_ENGINES` in
  `pipeline/orchestrator.py`. Describe the keep-only model, and name the real constant
  `SEARXNG_ENGINES` in `pipeline/search_providers/searxng.py:66` (the orchestrator name is an
  alias at :990).
- **Existing tests that assert the old design, which this story retires or rewrites.** Each one
  should be replaced by an assertion of the new design, never just deleted:
  - `tests/test_searxng_docker.py::test_overlays_upstream_defaults` (about :149-153) asserts
    `use_default_settings is True`. It becomes "`use_default_settings.engines.keep_only` equals
    the set parsed from `SEARXNG_ENGINES`";
  - `TestDisabledEngines` (about :374-417): `test_bing_is_listed_and_disabled` and
    `test_every_disabled_engine_is_disabled_for_a_reason` become "no engine entry carries
    `disabled: true`, and no entry names an engine outside `keep_only`";
  - the `test_named_engines_override_upstream_defaults` docstring and assertion (merge, never
    shrink): rewrite them for keep-only;
  - `tests/test_searxng_smoke.py` (about :267) uses a `bing` fixture. Replace it with an
    out-of-set engine name fixture;
  - `tests/test_searxng_smoke.py::test_the_envelope_phase_supplies_a_backend_it_does_not_enable`
    (about :535-549) scripts the exact FakeDocker call sequence for `phase_envelope_and_budget`.
    Add the new `/config` probe's scripted response in its correct position, or the phase gets
    status 0 and fails;
  - keep `TestEngineParity::test_enabled_engines_match_the_orchestrator` (:335) green, but update
    its docstring and its "bing, ahmia" assertion message.
- **Stale comments and docstrings to update:**
  - the `SEARXNG_ENGINES` comment at `pipeline/search_providers/searxng.py:60-65`;
  - the `searxng_smoke.py` module docstring's list of phases.
- **Smoke check home.** `searxng_smoke.py` is at the repo root. Its pattern is pure
  `evaluate_*(probe) -> list[str]` functions, with failure branches covered in
  `tests/test_searxng_smoke.py`.
  - Add `evaluate_config_engines(probe: Probe, expected: frozenset[str]) -> list[str]`, matching
    the other `evaluate_*` signatures. It returns errors in any of these cases:
    - the probe is not a 200;
    - the body is not JSON;
    - the set of `engines[].name` with `enabled` true differs from `expected`;
    - any other engine is listed at all (`/config` lists disabled engines too).
  - **`expected` comes from the `keep_only` list in `settings.yml`.** The smoke script already
    reads `settings.yml` and imports nothing from `pipeline/`, so keep it that way. That is not
    circular: the check proves the **running image** honours the file. Parity between the file
    and `SEARXNG_ENGINES` is the hermetic `test_searxng_docker.py` test.
  - Wire it into `phase_envelope_and_budget`, one of `BLOCKING_PHASES`, which already probes
    the container on its `--internal` network.
  - Add tests for the pass case, an extra engine, a missing engine, and an extra engine listed
    but disabled.
- **Docs.** Rewrite `docs/searxng.md:194-206` ("~84 engines inherited", the bing/ahmia "listed
  and disabled" table) for the keep-only model.
- No Forage-image change, no contract change, no rotation (`settings.yml` and
  `searxng_smoke.py` are not hashed). The companion image is rebuilt by `searxng-build`.
- Keep the SearXNG `brave` engine. Whether it returns relative `/go/v1/` URLs is measured by
  `feature-retrieval-scorecard`, and removing it is decided there. That engine is distinct
  from Forage's paid Brave LLM-Context provider.

**Acceptance Criteria:**
- [x] `settings.yml` uses `use_default_settings.engines.keep_only` with exactly duckduckgo,
      brave, startpage and mojeek, and has no `disabled: true` entries
- [x] Every test listed in the hints is retired or rewritten to assert the keep-only design (the envelope-phase FakeDocker script included), and a hermetic test fails
      if the `keep_only` set and `SEARXNG_ENGINES` differ or a disabled entry reappears
- [x] `evaluate_config_engines(probe, expected)` exists, with pass and failure tests (non-200,
      non-JSON, extra engine, missing engine, extra engine listed but disabled), and runs in the
      blocking `phase_envelope_and_budget` with `expected` taken from `keep_only`
- [x] The `settings.yml` comment block, `docs/searxng.md:194-206`, the `searxng.py:60-65` comment
      and the smoke module docstring describe keep-only and name the real constant
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

## Edge Cases

- A query made only of modifiers (`!! <1`) is sent as quoted text, and SearXNG searches the
  literal strings (US-001)
- `C# !important` becomes `C# "!important"`, an exact-match token, so the meaning is kept
  (US-001)
- An empty query never reaches the provider (`SearchRequest.query` has `min_length=1`); a
  whitespace-only query passes through unchanged, as today (US-001)
- Truncation lands inside a quoted token, which still starts with `"` (US-001)
- An operator's `SEARXNG_URL` redirects: search now fails loudly instead of paying (US-002)
- A `ProviderFailure` raised as an exception maps to `hard_error`/`unexpected`, not `http_3xx`,
  so it still advances (US-002)
- The paid provider itself returns 3xx: unchanged, the rule is SearXNG-only (US-002)
- An image bump adds a default engine: unaffected, because `keep_only` excludes it and the smoke
  check fails if `/config` disagrees (US-003)

## Out of Scope

- Escaping Brave LLM-Context query operators
- A `/search` request-level refusal of modifier tokens (rejected in clarification: it would
  refuse legitimate text)
- Changing the unresponsive-engines failure rule itself (`search-fallback` US-002 stands; only
  the caller's ability to trigger it with `<N` is removed)
- **Accepted residuals, recorded in `kit_tools/arch/SECURITY.md` by US-002:** engine-level bang
  syntax inside an engine's own query language (for example DuckDuckGo's), SearXNG suspending
  an engine after its own errors, and queries an engine rejects. Each can still produce the
  unresponsive-engines shape and so paid fallback. None of them is control syntax SearXNG
  parses.
- Removing the SearXNG `brave` engine (decided by the scorecard)

## Assumptions

- The companion image stays pinned by digest. An upgrade that adds a parser with a new leading
  character is caught at the image-bump review (the vendored predicates name their source)
- No consumer relies on passing SearXNG syntax through `/search`; Poppy's agents send natural
  language

## Technical Considerations

- `orchestrator.py` is a `_REVISION_SOURCES` member; `searxng.py`, `settings.yml` and
  `searxng_smoke.py` are not. Only US-002 rotates
- The SearXNG request also pins `engines=SEARXNG_ENGINES` (`searxng.py:218-226`), but a query
  bang sets SearXNG's `specific` engine list. Don't rely on the `engines` parameter to contain
  bangs; US-001 and US-003 are the controls
- Contract: no response shape, no new code. GOVERNANCE classification: behavioural fix, no bump.
  Record it in Implementation Notes
- The stories run in order US-001 → US-002 → US-003; all are P1

## Related Documentation

- Architecture: [CODE_ARCH.md](../arch/CODE_ARCH.md), [SERVICE_MAP.md](../arch/SERVICE_MAP.md)
- Known Issues: [GOTCHAS.md](../docs/GOTCHAS.md) — "`sanitizer_revision` has deliberately diverged from Poppy's"
- SearXNG companion: `docs/searxng.md`, `searxng/Dockerfile`, `searxng_smoke.py`

## Implementation Notes

## Refinement Notes

### Research Findings

**Decision:** Neutralise by quoting tokens whose first character is `!`, `<` or `:`
**Rationale:** All five upstream parsers key on the first character or `!!`. Quoting keeps the
caller's text. Validation fuzzed 200 000 queries at every truncation offset with zero escapes
**Alternatives considered:** strip tokens (silently changes searches); a 422 refusal (refuses
legitimate text, contract MINOR); a cost-path-only fix (leaves engine selection reachable)
**Source:** `searx/query.py` at `3e454637` (fetched 2026-11-30);
`pipeline/search_providers/searxng.py:203-226`

**Decision:** The 3xx rule is name-keyed and lives in the orchestrator
**Rationale:** Chain traversal and every advance or stop rule are in `_query_provider_chain`;
ruling 28 makes provider identity a name token
**Source:** `pipeline/orchestrator.py:1473,1665-1764`

**Decision:** `keep_only` rather than disabling engines
**Rationale:** A bang re-enables any loaded engine, and the default set is about 84. `keep_only`
was measured on the pinned image
**Source:** `searxng/config/settings.yml:95-142`; `searx/settings_loader.py` at `3e454637`

### Scope Adjustments

- Validation round 1 (2026-11-30): bare `!!` does not redirect under `format=json` (measured),
  so `!!x` is the redirect vector. US-003 was raised to P1, since bang reach is about 84
  engines. US-003 now names the four tests it retires and the smoke phase it extends. US-002
  is name-keyed, pins `fallback_fired`, and gains an upgrade note and a `Location` rule.
- Validation round 2: corrected the log token to `search_provider_failed`. US-002 now places the
  rule after the legacy raise and owns the SECURITY.md residuals. US-003 adds the envelope-phase
  FakeDocker test and the stale comments, and `evaluate_config_engines` takes its expected set
  from `keep_only`

### Decisions Made

## Clarifications

### Session 2026-11-30
- Q: How should Forage handle SearXNG modifier tokens? → A: Neutralise (quote) them, load only
  the used engines, and stop the chain on a SearXNG redirect. No request refusal, no contract
  change.

### US-001 (implemented)
- `neutralize_searxng_query` added to `pipeline/search_providers/searxng.py`; applied before the
  `query_max_chars` cut. Brave untouched (pinned by `TestBraveOutboundQueryUnchanged`).
- `derive_sanitizer_revision(config.yaml)` measured before and after: `e61c960e3adfb09fd7c4cf816f2bc257856cc8e0c0dfd3db156a0aea8fb86fb2`, unchanged (no rotation).
- Vendored predicates in `tests/test_search_providers.py` are typed functions (pyright strict rejects untyped lambdas).
