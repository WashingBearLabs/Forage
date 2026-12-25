<!-- Template Version: 2.8.0 -->
---
feature: api-token
status: active
session_ready: true
depends_on: [policy-core]
vision_ref: "T4.1 — one optional runtime bearer token (owner ruling 2026-12-23)"
type: epic-child
size: M
epic: forage-policy-core
epic_seq: 3
epic_final: false
created: 2026-12-25
updated: 2026-12-25
---

# Feature Spec: Optional API Bearer Token

## Overview

Forage ships no authentication and must run on a private network (`README.md`, `SECURITY.md`). The
owner ruled (2026-12-23, `arch/DECISIONS.md` 2026-12-23) that Forage gains **one optional runtime bearer
token**: when set, it guards the HTTP API (and later the MCP HTTP transport, T4.2); when unset, behaviour
is exactly today's. `/health` is exempt because the compose healthcheck calls it with no headers
(`compose/full.yml:127-132`, `compose/minimal.yml:142-147`). The token is never logged (invariant 6) and
never enters the image (invariant 2).

## Goals

- With `FORAGE_API_TOKEN` unset, every route's behaviour and the OpenAPI wire are unchanged apart from the
  declared-but-unreachable 401
- With it set, 100% of requests to every route except `/health` without the correct token get 401
- The token appears in zero log lines, response bodies, `/health`/`/metrics` fields or exception texts
- T4.2 can reuse the same verifier for MCP HTTP without duplicating it

## User Stories

### US-001: Resolve the token once at boot and advertise whether auth is on

**Priority:** P1

**Description:** As an operator, I want to set `FORAGE_API_TOKEN` in the container environment and have
Forage validate it once at boot, so that a weak or malformed token is caught before serving.

**Independent Test:** Can be fully tested by booting the app with the variable unset, set validly, set
blank, too short and with invalid characters; delivers boot-time validation and a `/health` flag.

**Implementation Hints:**
- Follow `_resolve_cache_hmac_key` (`retrieval_app.py:275-310`), called once in the lifespan
  (`:2011`): strip only space/tab/newline; blank counts as absent; require printable ASCII and at least
  32 bytes; otherwise log a closed token naming the variable (`api_token_invalid`, `api_token_too_short`)
  and raise a configuration error that stops boot.
- Store only what requests need on `app.state` (the token bytes for comparison and a published boolean
  `auth_required`); requests never read `os.environ`.
- `/health` handler: `retrieval_app.py:2284`. Add `auth_required: bool` — new field, MINOR (ruling (p)).
- Never put the token in `Dockerfile`, compose files or config.yaml (invariant 2;
  `tests/test_dockerfile.py` guards ARGs).

**Acceptance Criteria:**
- [ ] Unset or blank `FORAGE_API_TOKEN` boots with `auth_required: false`
- [ ] A valid value (printable ASCII, ≥ 32 bytes after stripping) boots with `auth_required: true`
- [ ] A too-short or non-printable value refuses boot with a closed log token that names the variable and
      never the value
- [ ] The variable is read exactly once, in the lifespan
- [ ] A test asserts the token value appears in no captured log record during boot
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-002: Require the token on every route except `/health`

**Priority:** P1

**Description:** As an operator with a token set, I want every route except `/health` to answer 401
without it, so that a caller on the same network cannot use Forage without the token.

**Independent Test:** Can be fully tested by calling every route with no header, a wrong token, a
malformed header and the right token; delivers the guard.

**Implementation Hints:**
- Pure ASGI middleware like `DocumentSizeLimitMiddleware` (`retrieval_app.py:1643-1688`), registered with
  `app.add_middleware` (`:2179-2180`; the middleware added last runs first — the token check must run
  before the `/extract` size and admission middlewares so an unauthenticated upload is never read or
  admitted).
- Routes: `/retrieve`, `/search`, `/extract`, `/metrics`, and FastAPI's `/openapi.json`, `/docs`,
  `/docs/oauth2-redirect`, `/redoc` (app created at `:2131-2136`). Exempt exactly `/health`; match the
  path exactly, not by prefix.
- Compare with `hmac.compare_digest` on bytes. Accept only `Authorization: Bearer <token>` (scheme
  case-insensitive, one space). 401 body uses the contract error shape with a new code `unauthorized`
  and a fixed reason; header `WWW-Authenticate: Bearer`.
- Expose the check as a reusable function (e.g. `verify_bearer(header_value, expected) -> bool` in a
  small module) so T4.2's MCP HTTP transport calls the same code.
- Declare the 401 on each route's `responses=` so `contract/openapi.yaml` documents it; regenerate the
  export and anchor. `_ROUTE_LOC_ALLOWLIST` (`:1320-1327`) already allows a `header` location.
- New error code `unauthorized` goes into `pipeline/contract.py` (hashed: record the rotation).

**Acceptance Criteria:**
- [ ] With a token set, each guarded route returns 401 with `WWW-Authenticate: Bearer` for: no header, a
      wrong token, a non-Bearer scheme, an empty token
- [ ] With the right token, each route behaves exactly as with no token configured
- [ ] `/health` answers 200 with no header whether or not a token is set
- [ ] An unauthenticated `/extract` upload is refused before its body is read (no admission slot taken —
      assert on the admission counters)
- [ ] With no token set, no route ever returns 401 (test over every route)
- [ ] The 401 body and headers never echo the presented token
- [ ] The 401 is declared on every guarded route in `contract/openapi.yaml`; export and anchor regenerated
- [ ] The revision rotation is recorded with a read-only revert control
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-003: Compose, smoke and operator docs

**Priority:** P2

**Description:** As an operator, I want the compose examples and docs to show how to set the token and
call Forage with it, so that turning it on is one documented step.

**Independent Test:** Can be verified by reading the compose fragments and docs and running the
contract smoke with and without a token.

**Implementation Hints:**
- Compose fragments: `compose/full.yml`, `compose/minimal.yml` — add a commented
  `FORAGE_API_TOKEN: ${FORAGE_API_TOKEN:-}` environment line (runtime only); the healthcheck needs no
  change because `/health` is exempt. `tests/test_compose_fragments.py` asserts fragment contents.
- `contract_smoke.py` (CI `smoke` job) — accept an optional token from the environment and send it; the
  token must never be on argv (owner rule: secrets never on argv).
- Held contract entry: continuation line for `auth_required` and the `unauthorized` 401.
- `docs/configuration.md` environment table and a short "Authentication" section; the README posture
  itself is rewritten in feature-posture-rewrite.

**Acceptance Criteria:**
- [ ] Both compose fragments show the optional variable, sourced from the host environment, with no
      default value
- [ ] `contract_smoke.py` passes against a container with no token and against one with a token supplied
      through the environment
- [ ] `docs/configuration.md` documents the variable, its validation rules, which routes it guards and
      that `/health` is exempt
- [ ] The held contract entry names `auth_required` and the `unauthorized` 401
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

## Edge Cases

- Token with surrounding whitespace or a trailing newline (common with secret files): stripped before
  validation (US-001)
- Two `Authorization` headers: refused with 401 (US-002)
- `Authorization: bearer <token>` (lower-case scheme): accepted (US-002)
- `/health/` or `/healthz`: not exempt — only the exact `/health` path (US-002)
- Timing: comparison is constant-time on equal-length and unequal-length input (US-002)
- Request to an unknown path with a token set: 401 before 404, so the route map is not probeable
  (US-002)

## Out of Scope

- Multiple tokens, per-caller identities, scopes, rotation without restart, OAuth
- The MCP HTTP transport itself (T4.2 reuses the verifier)
- Rate limiting of failed attempts

## Assumptions

- The private network stays the primary control; the token is defence in depth
- One token per deployment; rotation is a restart
- Minimum 32 bytes, matching `FORAGE_CACHE_HMAC_KEY`

## Technical Considerations

- Invariant 6: the closed-token logging pattern from `cache.py` (`_closed_vocabulary_reason`,
  `cache.py:374-382`) applies.
- Middleware order matters for `/extract` (size limit and admission must not run before auth).
- `pipeline/contract.py` is hashed.

## Related Documentation

- [arch/DECISIONS.md](../arch/DECISIONS.md) 2026-12-23
- [docs/configuration.md](../../docs/configuration.md)

## Implementation Notes

## Refinement Notes

### Research Findings

**Decision:** Pure ASGI middleware, not FastAPI dependencies.
**Rationale:** It covers FastAPI's own docs routes and runs before the `/extract` middlewares; the repo
already uses this pattern (`retrieval_app.py:1643-1733`) and has no route dependencies.
**Alternatives considered:** `FastAPI(dependencies=[...])` — does not cover `/docs`/`/openapi.json` and
runs after the ASGI middlewares.

**Decision:** Boot-time resolution modelled on `_resolve_cache_hmac_key`.
**Rationale:** One read, shape checks, closed tokens, refusal on invalid input — the repo's established
secret pattern (`retrieval_app.py:275-310`).

### Scope Adjustments

### Decisions Made

## Clarifications

### Session 2026-12-25
- Q: When the token is set, what does it guard? → A: All routes but `/health`, including `/metrics` and
  FastAPI's `/docs`, `/redoc`, `/openapi.json`. Resolved once at boot, minimum length, invalid value
  refuses boot, closed log tokens, never logged; `/health` reports `auth_required`.
