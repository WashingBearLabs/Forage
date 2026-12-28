---
feature: mcp-service-layer
status: completed
session_ready: true
depends_on: []
vision_ref: "T4.2 — MCP surface: one policy path for HTTP and MCP"
type: epic-child
size: L
epic: forage-mcp-surface
epic_seq: 1
epic_final: false
created: 2026-12-27
updated: 2026-12-28
completed: 2026-12-28
---

# Feature Spec: Shared Search/Retrieve Service Functions

## Overview

`POST /retrieve` and `POST /search` in `retrieval_app.py` do real work inline before and after the
pipeline call:
- domain-list budget refusal and normalization;
- `resolve(operator_policy, RequestPolicyInputs(...), route=...)`;
- provider-chain request policy (search);
- metrics recording;
- the `model_copy(update={effective_promptguard_*, ignored_policy_inputs, enforcement})` that stamps
  the effective policy on the response.

The MCP tools (spec 2) must get exactly this behaviour. Copying it would create a second policy path that
drifts. This spec lifts each handler body into one function that both surfaces call. It is a pure
refactor: no wire change, no contract change, no `sanitizer_revision` rotation (`retrieval_app.py` is
not a hashed source).

## Goals

- `/retrieve` and `/search` responses, status codes, error bodies and metrics are byte-identical before
  and after. The existing suite passes with exactly one known retarget:
  `tests/test_app.py:1050` source-inspects `retrieval_app.retrieve` and asserts a single `resolve`
  call; it moves to `perform_retrieve` (US-001)
- One function per operation owns normalization, policy resolution, metrics and effective-policy
  stamping; the route handlers are one call each
- The functions take the app `State` and a validated request model, not a FastAPI `Request`, so a
  non-HTTP caller can use them

## User Stories

### US-001: Lift `/retrieve` into `perform_retrieve`

**Priority:** P1

**Description:** As the MCP surface, I want to call one function with a `RetrieveRequest` and get the
same `RetrievedContent` (or the same `PipelineError`) that `POST /retrieve` returns.

**Independent Test:** Can be fully tested by calling `perform_retrieve(app.state, body)` directly in a
lifespan-run test app with the existing fakes, and by the unchanged `/retrieve` route tests.

**Implementation Hints:**
- Handler today: `retrieval_app.py` `async def retrieve(request, body)` (~line 2956). Move its whole
  body into `async def perform_retrieve(state: State, body: RetrieveRequest) -> RetrievedContent` in
  `retrieval_app.py`, replacing every `request.app.state.X` with `state.X`. The route becomes
  `return await perform_retrieve(request.app.state, body)`.
- Keep the `try/except PipelineError` metrics recording (`retrieve_metrics.record_error`,
  `promptguard_budget_refusals`) inside the function, so a non-HTTP caller is counted the same way.
- `PipelineError` still propagates. The HTTP mapping stays in `pipeline_error_handler`
  (`@app.exception_handler(PipelineError)`, ~line 2640); spec 2 maps it for MCP.
- `State` is `starlette.datastructures.State`; existing helpers such as `_resolved_sanitizer_revision`
  already take state.
- **Known test retarget:** `tests/test_app.py:1050` reads the source of `retrieval_app.retrieve` and
  asserts `resolve` is called exactly once. After the lift the route has no `resolve` call. Point that
  test at `perform_retrieve` (same assertion), and add the twin for `perform_search` in US-002. These
  source checks are what enforce "nowhere else" below.
- **Order inside the function:** keep the handler's exact order: the counters and budget checks that
  sit *before* the `try` stay before it, so "counted once" semantics are unchanged.
- **Keep the function in `retrieval_app.py` and keep calling `run_retrieve_pipeline` through the
  module global:** many tests patch `retrieval_app.run_retrieve_pipeline`. Keep the route function
  named `retrieve` (FastAPI derives the OpenAPI `operationId` from it).
- **Parity tests:** a real pipeline run differs per call (`request_id`, timestamps, `cache_hit`). Patch
  `retrieval_app.run_retrieve_pipeline` to return one fixed `RetrievedContent` (as existing tests do),
  then compare the route's JSON body with `perform_retrieve(...).model_dump(mode="json")` in full.
- Keep the route's docstring on the route: FastAPI serves it as the OpenAPI description, so moving it
  would move `contract/openapi.yaml`. `tests/test_contract_export.py` must stay green **without**
  regenerating the export. If it goes red, the refactor changed the served document; revert that part.

**Acceptance Criteria:**
- [x] `perform_retrieve(state, body)` exists and `POST /retrieve` is a single call to it
- [x] Policy resolution, domain normalization, the oversized-denylist refusal, metrics and the
      effective-policy stamping happen inside `perform_retrieve`, nowhere else
- [x] With `run_retrieve_pipeline` patched to return one fixed object, the route's JSON body equals
      `perform_retrieve(...).model_dump(mode="json")` in full, including `ignored_policy_inputs`,
      `enforcement` and `effective_promptguard_threshold` (test with a narrowing caller input)
- [x] `tests/test_app.py`'s single-`resolve` source check targets `perform_retrieve` and passes
- [x] A direct-call test shows a `PipelineError` from the pipeline propagates and is counted in
      `retrieve_metrics` exactly once
- [x] `contract/openapi.yaml` is unchanged (`tests/test_contract_export.py` passes with no regeneration)
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-002: Lift `/search` into `perform_search`

**Priority:** P1

**Description:** As the MCP surface, I want to call one function with a `SearchRequest` and get the same
`SearchResponse` (or `PipelineError`) that `POST /search` returns.

**Independent Test:** Can be fully tested by calling `perform_search(app.state, body)` directly with the
existing fake providers, and by the unchanged `/search` route tests.

**Implementation Hints:**
- Handler today: `async def search(request, body)` (~line 3226). Same move as US-001:
  `async def perform_search(state: State, body: SearchRequest) -> SearchResponse`.
- `apply_request_policy(configured_chain, body)`, `_resolved_search_providers(state)` and the
  `POLICY_EXCLUDED_ALL_PROVIDERS` refusal move with it, as does
  `policy_metrics.record_served_flagged("search", response.flagged_results)`.
- `/search` has no trust lists: keep the comment and the `RequestPolicyInputs` without them.
- `search_metrics.requests += 1` and `apply_request_policy` run before the `try` today; keep that order.
- Parity test: patch the provider fakes / `run_search_pipeline` to return a fixed response, then compare
  full JSON, as in US-001. Keep the route named `search`.
- Same openapi rule as US-001: the docstring stays on the route.

**Acceptance Criteria:**
- [x] `perform_search(state, body)` exists and `POST /search` is a single call to it
- [x] Provider-chain policy, domain normalization, policy resolution, metrics and effective-policy
      stamping happen inside `perform_search`, nowhere else
- [x] With the pipeline patched to a fixed result, the route's JSON body equals
      `perform_search(...).model_dump(mode="json")` in full, including `flagged_results` under a
      signals-only operator policy (test)
- [x] A source check like US-001's asserts `perform_search` calls `resolve` exactly once and the route
      calls none
- [x] A direct-call test shows `search_unavailable` (all providers excluded by request policy) is raised
      and counted once
- [x] `contract/openapi.yaml` is unchanged
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-003: Lift validation-error redaction into a reusable function

**Priority:** P1

**Description:** As the MCP surface, I want the same redacted validation detail the HTTP 422 returns
(GOVERNANCE ruling (l)), so an invalid MCP tool argument never echoes caller input.

**Independent Test:** Can be fully tested by feeding a `pydantic.ValidationError` from
`RetrieveRequest.model_validate(bad)` to the function and checking the result has no caller bytes.

**Implementation Hints:**
- `request_validation_error_handler` (~line 2585) builds `{"detail": [...]}` from `exc.errors()` with
  `_ROUTE_LOC_ALLOWLIST`, `_FRAMEWORK_LOC_SEGMENTS` and `_MAX_VALIDATION_ERRORS`, and logs
  `validation_422_truncated` / `validation_422_loc_dropped`, and fails closed to `{"detail": []}` on
  any internal exception. Extract
  `redact_validation_errors(errors: Sequence[object], route: str) -> list[dict[str, object]]` and call
  it from the handler. **The function owns all of it:** the allowlist filtering, the 100-entry cap, the
  two log lines (exact strings unchanged; `tests/test_contract_errors.py` pins them) and the never-raise
  fallback (`except Exception: return []`, logging only the exception type). A non-HTTP caller then
  inherits the fail-closed behaviour, and no caller bytes can be chained into a raised exception.
- `route` is taken only from a closed set (the route keys `_ROUTE_LOC_ALLOWLIST` already uses); an
  unknown `route` returns `[]` and logs a fixed line, never interpolating the value.
- A `pydantic.ValidationError.errors()` entry has the same keys as FastAPI's (`loc`, `msg`, `type`,
  `input`, `ctx`). Only `loc`/`msg`/`type` survive, and `loc` segments are filtered through the
  allowlist. Model validation (no `body` prefix) produces locs without the `body` segment; the
  allowlist must handle both.
- Request validators are already required to keep `msg` content-free (handler docstring); do not
  change that rule.

**Acceptance Criteria:**
- [x] `redact_validation_errors` exists and the HTTP 422 handler uses it; the HTTP 422 bodies are
      unchanged (existing tests pass)
- [x] For a `ValidationError` from `RetrieveRequest.model_validate` / `SearchRequest.model_validate`
      with a unique sentinel string in a rejected field, the redacted output contains no occurrence of
      the sentinel (test, both models)
- [x] Unknown-field locs are dropped; integer list indices are kept; at most 100 entries. The request
      models ignore extra fields, so test unknown-field drops with a synthetic `errors` list carrying a
      sentinel **as the key name** in `loc`, and assert the sentinel is absent from output and logs
- [x] A malformed `errors` entry (e.g. a non-dict, or a `loc` that raises on iteration) makes the
      function return `[]` without raising; the HTTP handler still answers 422 `{"detail": []}` (test)
- [x] The `validation_422_truncated` / `validation_422_loc_dropped` log strings are unchanged
      (`tests/test_contract_errors.py` passes)
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

## Edge Cases

- **Lifespan-free test apps** (`httpx.ASGITransport` without lifespan): the handlers read most state
  as bare attributes, with two fallback helpers (`_resolved_search_providers`,
  `_resolved_sanitizer_revision`). Keep each access exactly as the handler had it. (US-001, US-002)
- **Metrics double-counting:** the route must not also count. Only the function records. (US-001,
  US-002)
- **`busy` on `/retrieve`** stays a 422 through the existing handler. The function does not decide
  statuses. (US-001)

## Out of Scope

- Any change to `/extract`, `/health` or `/metrics`
- Any MCP code (spec 2)
- Moving the functions into `pipeline/`: a new pipeline module is unhashed but would invite confusion
  with the hashed sources; they stay in `retrieval_app.py`

## Assumptions

- Assumes `retrieval_app.py` stays unhashed (`pipeline/sanitizer_revision.py` `_REVISION_SOURCES` lists
  only `pipeline/*` files and `url_validator.py`), so this spec rotates nothing
- Assumes FastAPI keeps building the OpenAPI description from the route function's docstring

## Technical Considerations

- Flat layout (CLAUDE.md invariant 3): no new package
- The functions are `async` and must not hold the request object (MCP calls have none)

## Related Documentation

- `kit_tools/arch/CODE_ARCH.md`: add the two functions to the `retrieval_app.py` description
- `contract/GOVERNANCE.md` ruling (l): validation-422 redaction

## Implementation Notes

## Refinement Notes

### Research Findings

**Decision:** Extract per-operation functions rather than have MCP call the HTTP routes in-process
(`httpx.ASGITransport`).
**Rationale:** An in-process HTTP hop would run the token middleware twice and need a synthetic
request, and its errors would arrive as HTTP bodies to re-parse. Direct functions give one policy path
with typed results.
**Alternatives considered:** In-process ASGI calls, rejected for the reasons above. Duplicating the
handler body in the MCP module, rejected as policy drift risk.

### Scope Adjustments

- 2026-12-27 validation round 1: the "suite passes unmodified" goal was false (`tests/test_app.py:1050`
  source check); now a named retarget. US-003 now owns the fail-closed fallback, log lines and closed
  route set. Parity tests use a patched pipeline and full-JSON comparison.

### Decisions Made

## Clarifications

### Session 2026-12-27

- Q: Topology? → A: `/mcp` in-process calling shared functions, plus a stdio relay (owner). This spec
  creates the shared functions.

## Open Questions

- [ ] None blocking.
