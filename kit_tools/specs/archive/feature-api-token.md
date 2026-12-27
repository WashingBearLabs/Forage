<!-- Template Version: 2.8.0 -->
---
feature: api-token
status: completed
session_ready: true
depends_on: [policy-core]
vision_ref: "T4.1 — one optional runtime bearer token (owner ruling 2026-12-23)"
type: epic-child
size: L
epic: forage-policy-core
epic_seq: 3
epic_final: false
created: 2026-12-25
updated: 2026-12-27
completed: 2026-12-27
---

# Feature Spec: Optional API Bearer Token

## Overview

Forage ships no authentication and must run on a private network. The owner ruled (2026-12-23,
`arch/DECISIONS.md` 2026-12-23) that Forage gains **one optional runtime bearer token**: when set, it
guards the HTTP API (and later the MCP HTTP transport, T4.2); when unset, behaviour is today's. `/health`
is exempt because the compose healthcheck calls it with no headers. The token is never logged
(invariant 6) and never enters the image (invariant 2). The private network stays the primary control.

## Goals

- With `FORAGE_API_TOKEN` unset, every route behaves as today; the only wire changes are the new
  `/health.auth_required` field (false) and the declared-but-unreachable 401
- With it set, 100% of requests to every route except `/health` without the correct token get 401
- The token appears in zero log lines, response bodies, `/health`/`/metrics` fields or exception texts
- T4.2 can reuse the same verifier for MCP HTTP

## User Stories

### US-001: Resolve the token once at boot and advertise whether auth is on

**Priority:** P1

**Description:** As an operator, I want to set `FORAGE_API_TOKEN` in the container environment and have
Forage validate it once at boot.

**Independent Test:** Can be fully tested by booting with the variable unset, valid, blank, too short and
with invalid characters.

**Implementation Hints:**
- Follow `_resolve_cache_hmac_key` in `retrieval_app.py` (called once in the lifespan): strip only
  space/tab/newline; blank counts as absent; require printable ASCII and at least 32 bytes; otherwise log
  a closed token naming the variable (`api_token_invalid`, `api_token_too_short`) and raise a new
  `ApiTokenConfigurationError` (modelled on `CacheConfigurationError`) that stops boot.
- Store on `app.state`: the SHA-256 digest of the token (computed once; the raw token is not kept) and
  `auth_required: bool`. Add module-level defaults (`auth_required = False`, no digest) beside the other
  lifespan-free fallbacks so lifespan-free tests run with auth off. The middleware (US-002) and `/health`
  read the same state, so they cannot disagree.
- Add `FORAGE_API_TOKEN` to `_CLEARED_ENV_VARS` in `tests/conftest.py`.
- Worker subprocesses: `worker_environment()` already passes an allowlist, so the token is excluded by
  construction; add a test that proves it.
- `/health` gains `auth_required: bool` (MINOR, ruling (p)). Regenerate the export, anchor and held golden
  in this story; continuation line on the held entry. `pipeline/contract.py` is hashed: record the
  rotation in this story.

**Acceptance Criteria:**
- [x] Unset or blank `FORAGE_API_TOKEN` boots with `auth_required: false`
- [x] A valid value (printable ASCII, ≥ 32 bytes after stripping) boots with `auth_required: true`
- [x] A too-short or non-printable value refuses boot with a closed log token naming the variable, never
      the value
- [x] The variable is read exactly once, in the lifespan; only its digest is kept
- [x] No captured log record during boot contains the token (test); worker child environments do not
      contain it (test)
- [x] Export, anchor and held golden regenerated; `tests/test_contract_export.py` passes
- [x] The revision rotation is recorded with read-only revert controls
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-002: Require the token on every route except `/health`

**Priority:** P1

**Description:** As an operator with a token set, I want every route except `/health` to answer 401
without it.

**Independent Test:** Can be fully tested by calling every route with no header, a wrong token, a
malformed header and the right token.

**Implementation Hints:**
- New module `pipeline/auth.py` (the Dockerfile copies `pipeline/` whole; root files are listed one by
  one). It holds `verify_bearer(headers: Sequence[tuple[bytes, bytes]], expected_digest: bytes) -> bool`,
  taking the full header list so the duplicate-header and scheme rules live in one place for T4.2. It
  hashes the presented token with SHA-256 and compares digests with `hmac.compare_digest` (equal-length
  inputs, so no length leak). `pipeline/auth.py` is not a hashed source.
- Pure ASGI middleware like `DocumentSizeLimitMiddleware` in `retrieval_app.py`, added **last** with
  `app.add_middleware` so it runs **first** (before the `/extract` size and admission middlewares, so an
  unauthenticated upload is never read or admitted). Behaviour:
  - `lifespan` scopes pass through
  - `http` scopes: exempt exactly `scope["path"] == "/health"` (compare against the path with
    `root_path` stripped — copy the few lines rather than import Starlette's private `_utils`); everything
    else, unknown paths included, needs the token (401 before 404)
  - `websocket` scopes when auth is required: close with code 1008 before accepting
  - if `app.state.auth_required` is true and the digest is missing, refuse (never fail open)
- Accept only one `Authorization: Bearer <token>` header (scheme case-insensitive, one space). Two
  headers, other schemes, empty tokens: 401.
- 401 contract: a new `Auth401ErrorCode = Literal["unauthorized"]` in `pipeline/contract.py`, joined
  into the global `ErrorCode` union only — **not** into `ExtractErrorCode`, which must equal Poppy's
  pinned extract code list (`tests/test_contract_errors.py`). The vocabulary test also requires every code
  to belong to a route set: add a fourth, cross-route set (`CrossRouteErrorCode`) holding `unauthorized`,
  and update the test's count and set rule. A new `Unauthorized401Response` model with
  only `{error, reason}` (fixed reason), following the 413 precedent; a mirror model and parity test in
  `tests/test_contract_errors.py`. Header `WWW-Authenticate: Bearer`.
- Declare the 401 in `responses=` on `/retrieve`, `/search`, `/extract` and `/metrics`. FastAPI's own
  `/docs`, `/redoc`, `/openapi.json` are guarded by the middleware but are not in the OpenAPI document.
- Tests that will need updating (name them in the story's notes): the error-code count/vocabulary test,
  the `/metrics` emission-map test (pinned to `["200"]`), the mirror-model test, the enum-rendering test,
  and `tests/test_contract_errors.py::test_declared_error_statuses_match_the_emission_map` with its
  docstring that forbids an unreachable declared status (ruling (p) covers it).
- Served statements that become false when a token is set: `_APP_DESCRIPTION` ("no API key, no bearer
  token"), the `MetricsResponse` docstring ("Unauthenticated, like every Forage endpoint") and the docs
  endpoints' "none" in the posture table, with the `tests/test_contract_metrics.py` tests that pin them.
  Change them to "optional bearer token (off by default)"; the full posture rewrite is
  feature-posture-rewrite.
- `pipeline/contract.py` is hashed: record the rotation. Regenerate the export, anchor and held golden.

**Acceptance Criteria:**
- [x] With a token set, each guarded route (`/retrieve`, `/search`, `/extract`, `/metrics`, `/docs`,
      `/redoc`, `/openapi.json`, and an unknown path) returns 401 with `WWW-Authenticate: Bearer` for: no
      header, a wrong token, a non-Bearer scheme, an empty token, two `Authorization` headers
- [x] `Authorization: bearer <token>` (lower-case scheme) is accepted
- [x] With the right token, each route behaves as with no token configured
- [x] `/health` answers 200 with no header whether or not a token is set; `/health/` is not exempt
- [x] An unauthenticated `/extract` upload is refused before its body is read (admission counters unchanged)
- [x] A websocket connection attempt is closed with 1008 when auth is required
- [x] Auth required with a missing digest refuses every guarded request (test)
- [x] With no token set, no route returns 401 (test over every route)
- [x] The 401 body and headers never echo the presented token
- [x] One test boots through the real lifespan with a token set and gets a 401
- [x] `unauthorized` is in `ErrorCode` and the new cross-route set but not in `ExtractErrorCode`; the 401 is
      declared on the four routes; export, anchor and held golden regenerated
- [x] `_APP_DESCRIPTION`, the `MetricsResponse` docstring and the posture table no longer say the API has no
      token; the tests pinning them are updated
- [x] The revision rotation is recorded with read-only revert controls
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-003: Compose, smoke and operator docs

**Priority:** P2

**Description:** As an operator, I want the compose examples, the smoke test and the docs to show how to
set the token, and CI to prove it is enforced.

**Independent Test:** Can be verified by reading the compose fragments and docs and running the contract
smoke with and without a token.

**Implementation Hints:**
- Compose fragments `compose/full.yml`, `compose/minimal.yml`: add `- FORAGE_API_TOKEN` as a bare
  pass-through entry, the same pattern as `- FORAGE_BRAVE_API_KEY` / `- FORAGE_CACHE_HMAC_KEY`, with a
  comment that it belongs in `compose/.env`. `tests/test_compose_fragments.py` asserts fragment contents
  (pass-through entries resolve to `None`).
- `contract_smoke.py`: read an optional token from the environment (never argv) and send it on every call
  (it calls `/metrics`, which will 401 otherwise). Add `--expect-auth`: assert `/health.auth_required` is
  true and an unauthenticated `/metrics` call gets 401.
- CI `smoke` job: a second run that generates a throwaway token inside the job
  (`head -c 32 /dev/urandom | base64`, exported to the container's environment, never echoed, never on
  argv) and runs the smoke with `--expect-auth`. `tests/test_ci_workflow.py` pins the workflow.
- `docs/configuration.md`: the variable, validation rules, guarded routes, `/health` exempt, that the
  private network stays the primary control, and that anything polling `/metrics` must send the token.
- This story changes no wire shape and adds nothing to the held entry (US-001 and US-002 each add their
  own line), so it rotates no revision.

**Acceptance Criteria:**
- [x] Both compose fragments carry the bare pass-through entry with no value
- [x] `contract_smoke.py` passes with no token, and with a token from the environment under `--expect-auth`
- [x] CI runs the token-on smoke with a generated token that never appears on argv or in logs
- [x] `docs/configuration.md` documents the variable as described
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

## Edge Cases

- Token with surrounding whitespace or a trailing newline: stripped before validation (US-001)
- Two `Authorization` headers: 401 (US-002)
- Lower-case `bearer` scheme: accepted (US-002)
- `/health/` or `/healthz`: not exempt (US-002)
- Unknown path with a token set: 401 before 404 (US-002)
- Different-length presented token: digests compared, constant time (US-002)
- Behind a proxy with a `root_path`: `/health` exemption still matches (US-002)

## Out of Scope

- Multiple tokens, per-caller identities, scopes, rotation without restart, OAuth
- The MCP HTTP transport itself (T4.2 reuses `verify_bearer`)
- Rate limiting of failed attempts
- A refusal counter on `/metrics` (a new response shape; deferred)

## Assumptions

- The private network stays the primary control; the token is defence in depth
- One token per deployment; rotation is a restart
- Minimum 32 bytes, matching `FORAGE_CACHE_HMAC_KEY`

## Technical Considerations

- Invariant 6: the closed-token logging pattern from `cache.py` applies.
- Middleware order matters for `/extract`.
- `pipeline/contract.py` is hashed.

## Related Documentation

- [arch/DECISIONS.md](../arch/DECISIONS.md) 2026-12-23
- [docs/configuration.md](../../docs/configuration.md)

## Implementation Notes

### US-002

- `BearerAuthMiddleware` (`retrieval_app.py`) is added last, so it is outermost; the verifier is
  `pipeline/auth.py::verify_bearer`, which T4.2 can reuse as is.
- Existing tests updated: the error-code count/vocabulary test (now twenty),
  `test_declared_error_statuses_match_the_emission_map` and its docstring (ruling (p)), the declaration
  to mirror-model test, the enum-rendering test, and in `tests/test_contract_metrics.py` the served
  description test and the posture-table test (plus a new `MetricsResponse` docstring test).
- The `/extract` route docstring is served too and said "unauthenticated"; it was corrected with the
  others.
- The held golden regenerates byte-identical: the 401 model is not one of its schemas.
- Left for feature-posture-rewrite: `SECURITY.md`, `contract/GOVERNANCE.md`'s posture prose. Left for
  US-003: the compose comments, which still say "no authentication", and the variable's row in
  `docs/configuration.md`.

## Refinement Notes

### Research Findings

**Decision:** Pure ASGI middleware, not FastAPI dependencies — it covers FastAPI's docs routes and runs
before the `/extract` middlewares; the repo already uses this pattern and has no route dependencies.

**Decision:** Boot-time resolution modelled on `_resolve_cache_hmac_key`; keep only a SHA-256 digest;
compare digests so unequal lengths leak nothing (CPython documents `compare_digest`'s length leak).

**Decision:** Separate `Auth401ErrorCode` and `Unauthorized401Response`.
**Rationale:** Validation round 1: adding `unauthorized` to `ExtractErrorCode` would break the Poppy pin.

### Scope Adjustments

- Round 1: contract details pinned; US-001 regenerates the export; smoke gains `--expect-auth` and a CI
  run; compose uses the bare pass-through pattern; websocket and missing-state behaviour defined.

### Decisions Made

## Clarifications

### Session 2026-12-25
- Q: When the token is set, what does it guard? → A: All routes but `/health`, including `/metrics` and
  FastAPI's `/docs`, `/redoc`, `/openapi.json`. Resolved once at boot, minimum length, invalid value
  refuses boot, closed log tokens, never logged; `/health` reports `auth_required`.
- Validation round 1: no criticals; contract-surface and test warnings folded in.
