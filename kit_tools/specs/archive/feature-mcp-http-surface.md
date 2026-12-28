---
feature: mcp-http-surface
status: completed
session_ready: true
depends_on: [mcp-service-layer]
vision_ref: "T4.2 — MCP surface: Streamable HTTP with mandatory Origin/Host validation and the bearer token"
type: epic-child
size: L
epic: forage-mcp-surface
epic_seq: 2
epic_final: false
created: 2026-12-27
updated: 2026-12-28
completed: 2026-12-28
---

# Feature Spec: MCP over Streamable HTTP at `/mcp`

## Overview

Forage serves two MCP tools, `search` and `retrieve`, over Streamable HTTP at `/mcp` inside the main
process. The tools call `perform_search` / `perform_retrieve` (spec 1), so every operator policy,
sanitizer, admission and metrics rule applies unchanged.

The surface uses:
- the official `mcp` SDK (2.x, approved as the optional `mcp` extra), through its **low-level
  `Server`** with explicit tool schemas generated from Forage's Pydantic models;
- stateless Streamable HTTP with JSON responses. Stateless mode serves protocol `2026-07-28`, and the
  SDK also accepts the legacy initialize-based protocols (`2025-11-25`, `2025-06-18`). Both are tested.

The surface is off by default:
- It exists only when `FORAGE_MCP_ENABLED=1` (environment over `config.yaml`; an invalid value refuses
  boot), mirroring the `/extract` release gate.
- Host and Origin validation is always on, through the SDK's `TransportSecuritySettings` with an
  operator allowlist that defaults to loopback.
- The existing `BearerAuthMiddleware` guards `/mcp` like every other non-`/health` path. Enabling MCP
  without a token is allowed, with a boot WARNING (owner ruling).

This spec opens contract **1.10.0** (MINOR): `/health` `capabilities.mcp` and a `/metrics` `mcp`
section, with GOVERNANCE ruling (q).

## Goals

- **Gate closed:** `/mcp` answers the same 404 as an unknown route, `capabilities` has no `mcp` key,
  and no `mcp` module is imported.
- **Gate open:** an MCP client lists exactly `search` and `retrieve`. For the same input as the HTTP
  route, each call returns the same response fields, policy fields and `PipelineError` codes.
- **No redirects:** no request under `/mcp` is ever answered with a redirect.
- **Host/Origin refusals:** a request with a non-allowlisted `Host` or `Origin` is refused. Every
  refusal under `/mcp` is counted, under the first check that refused it. The checks run in this order:
  token (401), body size (413), content type / protocol (400), Host (421), Origin (403); any other
  refusal status the SDK returns (405, 406, 404) has its own fixed counter.
- **Token:** with `FORAGE_API_TOKEN` set, 100% of `/mcp` requests without the correct token get the
  existing 401.
- **No caller bytes in output:** no tool result, protocol error or log line produced by Forage code
  contains caller-supplied bytes. That covers argument values, argument key names, tool names and
  JSON-RPC method names (the SDK echoes unknown method names in `error.data`; the dispatcher scrubs
  them, US-004).

## User Stories

### US-001: Add the `mcp` optional extra to the lock, CI and the image

**Priority:** P1

**Description:** As an operator, I want the published image to carry the MCP SDK so I can turn MCP on
with an environment variable. As a maintainer, I want every CI lane that runs pyright or pytest to have
it, so that a run that is green locally is also green in CI.

**Independent Test:** Can be fully tested by `uv lock --check`, the Dockerfile and CI-workflow tests, and
an image build where `python -c "import mcp"` succeeds.

**Implementation Hints:**
- **`pyproject.toml`:**
  - In `[project.optional-dependencies]`, add `mcp = ["mcp>=2.4.1,<3"]` beside `cpu`/`cuda`/`dev`.
  - The extra must not join the `[tool.uv] conflicts` group: it combines with either torch extra.
  - Run `uv lock`. The dependency is owner-approved.
  - New packages: attrs, cryptography, jsonschema, jsonschema-specifications, opentelemetry-api, pyjwt,
    referencing, rpds-py, sse-starlette, and **`mcp-types`** (an exact pin, `==2.4.1`). There is also a
    `pywin32` lock entry behind a win32 marker. Update the allowlists deliberately.
- **CI (`.github/workflows/ci.yml`):**
  - Five sync lines (~152, ~271, ~308, ~684, ~1749) run `uv sync --extra dev --extra cpu --locked`.
    Read each lane and add `--extra mcp` to every lane that runs pyright, pytest, `contract_smoke.py`
    or `scripts.export_contract` (at least typecheck ~271, test ~308 and smoke ~684). A lane that runs
    none of them may keep its line; say which in Implementation Notes.
  - `tests/test_ci_workflow.py` asserts the exact `--extra cpu --locked` substring in about four places
    (e.g. `test_the_smoke_syncs_with_locked` ~line 3667). Update every one that the change touches,
    and add one assertion that each lane named above carries `--extra mcp`.
  - Keep `--locked`, the pinned actions and `persist-credentials: false`.
- **Dockerfile:**
  - The ~line 150 `uv sync --locked --no-dev --no-install-project --extra "${extra}"` gains
    `--extra mcp`. `tests/test_dockerfile.py::test_the_extra_is_selected_inside_the_run_from_the_architecture`
    (~line 489) asserts that line's shape; extend it.
  - **No build ARG** (invariant 2).
  - The new root module `mcp_surface.py` needs a line in the enumerated `COPY` list (~180-183).
    `tests/test_dockerfile.py` guards that list (~line 625).
- **Dependency audit:** `.github/workflows/dependency-audit.yml` exports
  `--extra dev --extra $PROFILE --all-groups`; add `--extra mcp`.
- **Dev bootstrap:** `uv sync --extra dev --extra cpu --group spike` gains `--extra mcp` in
  `kit_tools/worktree.yaml` `env_bootstrap`, in `CLAUDE.md` Development, and in
  `kit_tools/docs/LOCAL_DEV.md`.
- **Enumerating checks:** `scripts/image_content_check.py`, `scripts/check_lock_cuda_scope.py` and
  `tests/test_dependency_lock.py`. Update the ones that enumerate packages deliberately. Never loosen a
  check into a wildcard.
- **Size budget:** CI has an image-size budget (`gzip -n`; the numbers are in
  `kit_tools/docs/CI_CD.md`). Record the new compressed size, and raise the budget only if needed,
  saying why.

**Acceptance Criteria:**
- [x] `pyproject.toml` declares the `mcp` extra; `uv.lock` resolves it, and `uv lock --check` passes
- [x] Every `ci.yml` lane that runs pyright, pytest, `contract_smoke.py` or the export syncs with
      `--extra mcp`; `tests/test_ci_workflow.py` asserts it; actionlint passes
- [x] The Dockerfile installs `--extra mcp` with the architecture's torch extra and copies
      `mcp_surface.py`, still with no `ARG`; `tests/test_dockerfile.py` asserts both
- [x] `dependency-audit.yml` audits the `mcp` extra
- [x] The dev bootstrap command includes `--extra mcp` in `kit_tools/worktree.yaml`, `CLAUDE.md` and
      `LOCAL_DEV.md`
- [x] Any enumerating lock/image check lists the new packages explicitly (no wildcard)
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-002: Resolve the MCP gate and transport allowlists once at boot

**Priority:** P1

**Description:** As an operator, I want one switch (`FORAGE_MCP_ENABLED`) and a small `mcp:` config
block (allowed hosts and origins), validated at boot, so that a typo never silently opens or closes the
surface.

**Independent Test:** Can be fully tested by booting with the variable unset, `1`, `0` and `yes`, with
valid and malformed `mcp:` blocks (including via `FORAGE_CONFIG_OVERLAY`), and with the SDK made
unimportable in a subprocess.

**Implementation Hints:**
- **Gate resolution.** Mirror `resolve_extract_route()` in `pipeline/extraction_limits.py` (~line 116):
  - precedence is env (`"1"`/`"0"`) > `config.yaml` `mcp.enabled` (bool) > `False`;
  - the config key is validated even when the env overrides it;
  - refusals never echo the value;
  - it returns `(enabled, source)`.
- **New module.** Put the resolver in the new root module `mcp_surface.py`.
  - Never name a module `mcp.py`: it would shadow the SDK.
  - `mcp_surface.py` must import nothing from `mcp` at module level.
- **Config keys.** Register `mcp`, `mcp.enabled`, `mcp.allowed_hosts` and `mcp.allowed_origins` in
  `KNOWN_CONFIG_KEYS` (`retrieval_app.py:531`).
  - That set feeds both `_warn_unknown_config_keys` and
    `merge_config_overlay(base, overlay, KNOWN_CONFIG_KEYS)` (~line 633). Unregistered keys log
    `config_unknown_key` at every boot and are refused in an overlay.
  - `tests/test_contract_metrics.py` (~line 1060) asserts the key tables in `docs/configuration.md`
    equal `KNOWN_CONFIG_KEYS` exactly, and that the shipped `config.yaml` is covered. So document the
    `mcp` block's keys in `docs/configuration.md`'s key table **in this story**. Spec 5 writes the full
    operator page around them.
- **`config.yaml` defaults.** The new block is
  `mcp: {enabled: false, allowed_hosts: [...], allowed_origins: []}`.
  - `allowed_hosts` defaults to `127.0.0.1`, `127.0.0.1:*`, `localhost`, `localhost:*`, `[::1]` and
    `[::1]:*`. The bare forms matter: the SDK matches entries only exactly or as `host:*`, so a client
    or reverse proxy that sends no port is refused without them (measured).
  - `allowed_origins` defaults to empty. A request with no `Origin` header (every non-browser client)
    passes.
- **Entry validation.** Refuse with a closed reason and no echoed value. Entries are non-empty strings,
  at most 64 per list and 300 characters each.
  - A host entry is `host`, `host:port` or `host:*`. Here `host` is a DNS name, an IPv4 literal or a
    bracketed IPv6 literal, and `port` is 1-65535.
  - Refuse `*`, `*.example`, and anything with a scheme or path. The SDK treats those as inert, which
    would silently close the surface.
  - An origin entry is `scheme://host`, `scheme://host:port` or `scheme://host:*`, with scheme `http`
    or `https`. Refuse scheme wildcards (`http://*`, `moz-extension://*`) and paths.
  - An empty `allowed_hosts` with the gate open refuses boot: it would refuse every request.
- **SDK missing.** If the gate is open but `import mcp` fails, refuse boot with a fixed message naming
  the `mcp` extra, exiting like other configuration errors. Never print a traceback with paths.
- **No token.** If the gate is open and `app.state.auth_required` is false, log exactly one WARNING
  `mcp_enabled_without_token — …` with fixed text. Never log the token (invariant 6).
- **Resolution log.** Log one INFO `mcp_resolved — enabled=%d source=%s`, like
  `extract_route_resolved`.
- **Test hygiene.**
  - Add `FORAGE_MCP_ENABLED` to `_CLEARED_ENV_VARS` in `tests/conftest.py` (~line 68).
  - Test import isolation **in a subprocess**: a `python -c` that boots, runs the lifespan, and prints
    whether `mcp` is in `sys.modules`. Other tests in the same worker import `mcp`, so an in-process
    `sys.modules` check depends on test order.
- **Compose.** `compose/full.yml` and `compose/minimal.yml` gain the bare name `FORAGE_MCP_ENABLED` in
  their environment pass-through lists, beside `FORAGE_EXTRACT_ROUTE_ENABLED`, with a comment.
  `tests/test_compose_fragments.py` asserts those lists.

**Acceptance Criteria:**
- [x] Gate resolution:
  - [ ] unset → disabled (`source=default`)
  - [ ] `config.yaml` `mcp.enabled: true` → enabled (`source=config`)
  - [ ] env `1`/`0` override config (`source=env`)
- [x] Boot is refused, with a closed reason that does not contain the offending value (test with a
      sentinel), for each of:
  - [ ] any other env value
  - [ ] a non-bool `mcp.enabled`
  - [ ] each malformed `allowed_hosts`/`allowed_origins` form listed in the hints: bare `*`, wildcard
        subdomain, scheme wildcard, path, too many, too long
  - [ ] an empty `allowed_hosts` with the gate open
- [x] Config handling (tests):
  - [ ] the shipped `config.yaml` boots with no `config_unknown_key` warning
  - [ ] `docs/configuration.md` documents the four `mcp` keys and `tests/test_contract_metrics.py`
        passes
  - [ ] the `mcp:` block merges through `FORAGE_CONFIG_OVERLAY`, with lists replacing
  - [ ] an unknown `mcp.*` leaf in an overlay is refused
- [x] Gate open with `mcp` not importable refuses boot with a fixed message naming the extra
      (subprocess test)
- [x] Gate closed → `mcp` is absent from `sys.modules` after boot and lifespan (subprocess test)
- [x] Gate open without a token logs exactly one `mcp_enabled_without_token` WARNING; with a token,
      none
- [x] Compose fragments pass `FORAGE_MCP_ENABLED` through as a bare name;
      `tests/test_compose_fragments.py` asserts it
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-003: Define the `search` and `retrieve` tools on the SDK's low-level `Server`

**Priority:** P1

**Description:** As an MCP client, I want `search` and `retrieve` tools whose arguments are the HTTP
request bodies and whose results are the HTTP response bodies, so the two surfaces never disagree.

**Independent Test:** Can be fully tested in-process with the SDK `Client` over its in-memory transport
(no network). Call each tool against a test app state whose pipeline is patched to return a fixed
result, and compare with `perform_*` output.

**Implementation Hints:**
- **Use the low-level `Server`, not `MCPServer`.** Measured on 2.4.1: `MCPServer.tool()`/`add_tool`
  derive the input schema from the function signature. They wrap a model parameter under its name
  (`body`), strip titles, and validate arguments with their own wrapper model before Forage code runs,
  returning SDK-formatted text instead of the redacted `detail`. The low-level `Server` with
  `on_list_tools` / `on_call_tool` serves explicit schemas byte-for-byte and does **no** server-side
  input validation. Forage's handler owns validation, which is what we want; the validation reviewers
  prototyped this.
- **One mapping.** Define the tool table once in `mcp_surface.py`:
  `TOOL_ROUTES = {"search": ("/search", SearchRequest, SearchResponse), "retrieve": ("/retrieve",
  RetrieveRequest, RetrievedContent)}`. It drives registration here and the mirror test in spec 3.
- **Factory.** `build_mcp_server(state: State)` imports `mcp` lazily inside the function, so a
  gate-closed boot never imports it. Listing tools must not touch `state`: spec 3 lists them with a
  stub.
- **Schemas.**
  - `inputSchema = Model.model_json_schema(mode="validation")`.
  - `outputSchema = Model.model_json_schema(mode="serialization")`. Success payloads come from
    `model_dump(mode="json")`, which is serialization mode, the same mode FastAPI documents responses
    in.
- **Call handling, in order:**
  1. **Unknown tool name** → `isError: true` with the fixed text `unknown tool`. Never echo the name.
     Count it as `tool_errors.unknown_tool`.
  2. **Validation:** `Model.model_validate(arguments)`. On `pydantic.ValidationError` → `isError: true`,
     `structuredContent = {"detail": redact_validation_errors(exc.errors(), route)}` (spec 1 US-003),
     and a fixed text block (`invalid arguments`).
  3. **Call** `perform_*`.
  4. **Success** → `structuredContent = result.model_dump(mode="json")`, plus one `TextContent` whose
     text is the same JSON (`model_dump_json()`). The MCP spec says a tool returning structured
     content SHOULD also return it as text, and many hosts show the model only the text.
  5. **`PipelineError`** → `isError: true` with `structuredContent = {"error": code, "reason": …,
     "request_id": …}`: the same fields and values as the HTTP `Pipeline422ErrorResponse` body.
     - The text block names only `error` and `reason`.
     - `busy` keeps its code.
     - Never put `str(exc)` or an exception chain in the result.
  6. **Any other exception** → `isError: true` with the fixed text `internal error`, logged with the
     exception **type** only (invariant 6).
- **Quarantine is a success.** A quarantined or flagged result is a **successful** call
  (`isError: false`). It is a sanitizer outcome, as on HTTP (200 with `quarantine_reason` /
  `quarantine_waived`).
- **Error results and `outputSchema`.** Error results do not match `outputSchema`, which is expected:
  the SDK client does not validate `isError` results against it (measured). Record this in Decisions
  Made.
- **Protocol errors.** Unknown JSON-RPC methods and malformed envelopes are SDK protocol errors, not
  tool results. The SDK **does** echo an unknown method name in `error.data` (measured, both protocol
  eras; `mcp/server/runner.py`). The fix lives in the US-004 dispatcher's response scrub; this story's
  sentinel test covers it.
- **Tool definitions as data.** Keep the descriptions in a module-level `TOOL_DESCRIPTIONS` dict and
  build the tool list in a pure, synchronous function `tool_definitions() -> list[Tool]` (from
  `TOOL_ROUTES` + `TOOL_DESCRIPTIONS`, importing `mcp` inside). `on_list_tools` returns exactly that
  list. Spec 3's export calls `tool_definitions()` directly (no session, no event loop) and its drift
  test monkeypatches `TOOL_DESCRIPTIONS`. Add a test that the SDK `Client`'s `list_tools()` result
  equals `tool_definitions()`.
- **Tool descriptions.** Keep them short and consistent with the posture wording: network controls are
  guarantees, content verdicts are detection. Add the two descriptions to the text
  `tests/test_posture_wording.py` scans (served text). Do not add them to its allowlist, which is for
  historical records only.
- **Tool names** are exactly `search` and `retrieve`. MCP clients namespace tools by server.

**Acceptance Criteria:**
- [x] `tools/list` returns exactly `search` and `retrieve` (test), and:
  - [ ] each `inputSchema` equals its request model's `model_json_schema(mode="validation")`
  - [ ] each `outputSchema` equals its response model's `model_json_schema(mode="serialization")`
- [x] With the pipeline patched to return a fixed result (test):
  - [ ] each tool's `structuredContent` equals `perform_*(...).model_dump(mode="json")` in full,
        including `ignored_policy_inputs`, `enforcement` and `effective_promptguard_threshold`
  - [ ] the text block parses to the same JSON
- [x] A quarantined `retrieve` result and a signals-only flagged `search` result return `isError: false`
- [x] A `PipelineError` returns `isError: true` with the same `error`/`reason` as the HTTP 422 body for
      the same input (tests for `busy` and one policy refusal)
- [x] A unique sentinel appears nowhere in the result (structured content, text blocks or Forage log
      lines) when it is placed in (tests):
  - [ ] a rejected argument value
  - [ ] an unknown argument key
  - [ ] an unknown tool name
  - [ ] an unknown JSON-RPC method
- [x] An unexpected exception returns the fixed `internal error` text; the log line carries only the
      exception type
- [x] The tool descriptions are covered by the posture-wording test
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-004: Serve `/mcp` exactly, per lifespan, behind Host/Origin and the token

**Priority:** P1

**Description:** As an operator, I want `/mcp` served only when enabled, never redirected, refusing
DNS-rebinding and cross-origin requests, and requiring the token when one is set.

**Independent Test:** Can be fully tested with the SDK `Client` against a lifespan-run app, in both
`auto` (2026-07-28) and `legacy` modes. The client runs over
`streamable_http_client(url, http_client=httpx2.AsyncClient(transport=httpx2.ASGITransport(app)))`,
which was measured working. Raw `httpx` posts are used only for the header-refusal cases.

**Implementation Hints:**
- **Do not `app.mount("/mcp", sub)`.** Measured: with `streamable_http_path="/"`, Starlette answers
  `POST /mcp` with a **307 to `/mcp/`**. It builds the `Location` from the request's `Host` header
  before the SDK's Host check runs. So `Host: evil.example` gets a redirect to evil.example instead of
  a 421, and nothing counts it.
- **Claim the whole `/mcp` prefix before routing, in a pure ASGI middleware.** Round 2 measured that
  registering `Route`s at `/mcp` and `/mcp/` is not enough: `POST /mcp//` still gets Starlette's
  `redirect_slashes` 307 built from the caller's Host, because no route matches it. So:
  - Add an `McpDispatchMiddleware` (a class with `async __call__(scope, receive, send)`; a plain
    function passed as a `Route` endpoint is treated as a request handler and fails with a
    `TypeError`, measured). Register it so it runs **inside** `BearerAuthMiddleware` (auth still
    first) and **before** the router.
  - It claims every HTTP request whose path is `/mcp` or starts with `/mcp/`. Such a request never
    reaches the router, so `redirect_slashes` cannot fire.
  - **Path source:** decide "is this `/mcp`" with `_route_path(scope)` (`retrieval_app.py` ~1916, which
    strips `root_path`), the same predicate `BearerAuthMiddleware` uses, through one shared helper that
    the auth refusal counter also calls. Round 3 measured that raw `scope["path"]` never claims
    `/pfx/mcp` behind a prefixing proxy: it fails closed with a 404, but the dispatcher and the
    counter would disagree. Test it with a non-empty `root_path`.
  - `/mcp` and `/mcp/` are forwarded to the SDK sub-app held on `app.state`, with `scope["path"]`
    rewritten to the sub-app's `streamable_http_path`. Any other path under the prefix (`/mcp//`,
    `/mcp/x`) gets the unknown-route 404.
  - When no sub-app is installed (gate closed, or outside the lifespan), every claimed path gets
    exactly the 404 an unknown route returns. Compare the body with a real unknown route's, not just
    the status.
  - Test that **no** request under `/mcp` gets a 3xx: `/mcp`, `/mcp/`, `/mcp//`, `/mcp/x`, POST and GET,
    `Host: evil.example`.
- **Response scrub.** The sub-app runs with `json_response=True`, so responses are complete JSON
  bodies. The dispatcher's `send` wrapper buffers each SDK response body and, for every JSON-RPC
  `error` object in it, drops `data` and replaces `message` with a fixed text per error code (a
  closed table; unknown codes get a generic fixed text). Fix `Content-Length` after rewriting.
  Non-error results pass through byte-identical. This is what stops the SDK's unknown-method echo.
  - **Keep version negotiation working.** For the unsupported-protocol-version error (`-32022`), keep
    `data.supported` (the server's own list) and drop only `data.requested` (the caller's echoed
    value). Round 3 measured that dropping all of `data` makes `mcp.Client(mode="auto")` fall back to
    legacy initialize. Test: a client probing an unknown newer version still negotiates 2026-07-28.
  - Rewrite only the top-level JSON-RPC `error` member, never an `error` key nested inside a result's
    `structuredContent`.
  - Fail closed: a response body that is not valid JSON, or a `Content-Type` other than
    `application/json` (e.g. `text/event-stream`), is replaced with a fixed `-32603` JSON-RPC error
    rather than passed through.
  - The JSON-RPC `id` is echoed back as the protocol requires. It is the one caller-supplied value a
    response carries, bounded by the 4 MiB body cap. Record this in Decisions Made.
- **Docs guards.** `docs/configuration.md` has served-path and deployment-posture guards that
  enumerate served paths. Add `/mcp` (and `/mcp/`) where those guards require it, gated as
  "only with `FORAGE_MCP_ENABLED=1`".
- **Build per lifespan entry.** Measured:
  - `StreamableHTTPSessionManager.run()` can be entered **once per instance**; a second call raises
    `RuntimeError`.
  - `session_manager` exists only after `streamable_http_app()` has been called.
  - Without `run()`, every call returns 500.

  The suite enters the module-level app's lifespan once per TestClient. So, on each lifespan entry with
  the gate open:
  1. Call `build_mcp_server(app.state)`.
  2. Call `streamable_http_app(streamable_http_path="/", stateless_http=True, json_response=True,
     transport_security=TransportSecuritySettings(allowed_hosts=…, allowed_origins=…))`.
  3. Enter `session_manager.run()` through an `AsyncExitStack` that is closed on exit. The lifespan
     (`retrieval_app.py` ~2151-2490) has a bare `yield` with teardown after it; add a `try/finally` or
     the exit stack, so the run context closes even when startup code after it fails.
  4. Install the sub-app on `app.state`, and clear it on exit so the dispatcher 404s again.
- **Leave SDK defaults alone** wherever this spec doesn't say otherwise:
  - `validate_host` and `validate_origin` stay True;
  - `json_cancel_on_disconnect` stays False, so an in-flight pipeline call completes and `perform_*`
    records its own outcome.
- **Body size.** Keep the SDK's default `max_request_body_size` (4 MiB, 413).
  - The domain-list budget (`policy_domain_entries_max_bytes`, at most 1 MiB, ~line 2222) is enforced
    inside `perform_retrieve` as the same 422 `policy_domain_list_too_large` that HTTP returns.
  - Three lists at the maximum budget, JSON-escaped, fit under 4 MiB, so the MCP path gives the same
    code as HTTP.
  - Only a body over 4 MiB gets 413 on MCP; HTTP `/retrieve` has no body cap. Record that in ruling
    (q).
- **Refusal order.**
  - The measured SDK order inside the sub-app is body size → Content-Type → Host → Origin.
  - `BearerAuthMiddleware` (~line 1929) runs before all of these on the root app and covers the route.
    Verify with a test that `/mcp` without the token gets the existing 401 body and
    `WWW-Authenticate: Bearer`, and that `/health` stays exempt.
  - With a token set and the gate closed, `/mcp` without a token gets 401 (auth runs first), not 404.
    That is correct.
- **SDK refusals.** In `mcp/server/transport_security.py`, a bad Host gets **421** and a bad Origin
  **403**. The SDK logs the raw header with `%r`, truncated to 256 characters. That value is
  attacker-controlled but not a credential, and `%r` escapes control characters; leave it.
- **`/extract` middleware.** `DocumentSizeLimitMiddleware` and `ExtractionAdmissionMiddleware` apply to
  `/extract` only; confirm they pass `/mcp` through untouched.
- **GET.** In stateless mode the SDK answers GET and DELETE with 405 at once (measured).

**Acceptance Criteria:**
- [x] Gate closed, no token: `POST /mcp` and `POST /mcp/` return the unknown-route 404 (test)
- [x] No request under `/mcp` is answered with a 3xx: `/mcp`, `/mcp/`, `/mcp//`, `/mcp/x`, POST and
      GET, `Host: evil.example` (test)
- [x] A JSON-RPC request with an unknown method containing a sentinel gets an error whose body
      contains no sentinel, in both protocol eras (test)
- [x] `docs/configuration.md`'s served-path guards pass with `/mcp` documented
- [x] Gate open (tests):
  - [ ] the SDK `Client` lists tools and calls `retrieve` successfully in `auto` mode (2026-07-28)
  - [ ] the same succeeds in `legacy` mode
  - [ ] with the lifespan run twice in the same process, a tool call succeeds each time
  - [ ] after lifespan exit the dispatcher 404s again
- [x] Host and Origin checks (tests):
  - [ ] `Host: evil.example` → 421
  - [ ] `Origin: http://evil.example` → 403
  - [ ] no `Origin` → allowed
  - [ ] `Host: 127.0.0.1` (no port) → allowed by default
  - [ ] an operator-listed host or origin → allowed
- [x] With a token set, `/mcp` without it → 401 with the existing body; with it → served (tests)
- [x] A body over 4 MiB → 413 (test)
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-005: Advertise MCP in `/health` and count it in `/metrics`

**Priority:** P2

**Description:** As an operator, I want `/health` to say whether MCP is on, and `/metrics` to count MCP
calls, errors and refusals with a fixed set of keys.

**Independent Test:** Can be fully tested by reading `/health` and `/metrics` with the gate closed and
open, after a mix of good calls, tool errors and each kind of refusal.

**Implementation Hints:**
- **`/health`:** `capabilities` gains `mcp: 1` **only when the gate is open**. This is present-only,
  exactly like `CAPABILITY_EXTRACT_ROUTE = "extract_route"` (~line 657) and its set (~line 2747). Update
  the `capabilities` field description (~line 706).
- **`/metrics`:** add `mcp: McpMetricsResponse` beside `policy` (~line 1306), backed by an `McpMetrics`
  dataclass beside `PolicyMetrics` (~line 1709) on `app.state`. **Closed key sets only.** No dictionary
  may be keyed by anything a caller sends, so cardinality cannot grow.
  - `calls`: `{search, retrieve}`, counted at dispatch for a known tool name, whether the call ends in
    success or `isError`.
  - `tool_errors`: one counter per member of a fixed set: `invalid_arguments`, `unknown_tool`,
    `internal`, and one per `PipelineError` code that `perform_*` can raise. Enumerate the codes from
    the code's constant set, not from runtime strings. An unrecognised code lands in `internal`.
  - `refusals`: `{auth, too_large, bad_request, host, origin, method_not_allowed, not_acceptable,
    not_found}`, counted only for paths under `/mcp`. `not_found` covers the SDK's 404 for an unknown
    method in the 2026-07-28 envelope and the dispatcher's 404 for other paths under the prefix.
  - Every counter is zero with the gate closed: nothing under `/mcp` is counted, including 401s.
- **Counting refusals:**
  - `auth` is counted in `BearerAuthMiddleware` when the refused path is under `/mcp` **and the gate is
    open** (read the resolved gate from `app.state`). The 401 body is unchanged.
  - The rest are counted by the dispatcher watching `http.response.start`: 413 → `too_large`,
    400 → `bad_request`, 421 → `host`, 403 → `origin`, 405 → `method_not_allowed`,
    406 → `not_acceptable`, 404 → `not_found`.
  - Each request is counted once, under the first check that refused it (order in the Goals).
- **Disconnects:** a client disconnect mid-call leaves `calls` counted at dispatch. The per-route
  metrics record whatever outcome `perform_*` reached.

**Acceptance Criteria:**
- [x] `/health` `capabilities` contains `mcp: 1` exactly when the gate is open
- [x] `/metrics.mcp` exists with exactly the keys above, all zero with the gate closed (test)
- [x] With the gate open, `/metrics.mcp` counts calls, each tool-error member, and each refusal kind
      (401, 413, 400, 421, 403, 405, 406, 404) (tests)
- [x] With the gate closed and a token set, a tokenless `/mcp` request gets 401 and every `mcp` counter
      stays zero (test)
- [x] A request with an unknown tool name, or a `PipelineError` with an unknown code, adds no new key
      (test)
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-006: Open contract 1.10.0 with GOVERNANCE ruling (q)

**Priority:** P2

**Description:** As a consumer, I want the new capability key and metrics section versioned, with the
classification written down.

**Independent Test:** Can be fully tested by `tests/test_contract_export.py`, the contract schema/golden
tests and `tests/test_governance_docs.py`.

**Implementation Hints:**
- **`pipeline/contract.py`:** set `CONTRACT_VERSION = "1.10.0"` and add a new held entry. The change is
  additive: the capability key and the metrics section. `/mcp` is served by the US-004 dispatcher
  middleware, not a registered route, so it never appears in the OpenAPI document (assert this).
- **Rotation:** `contract.py` is **hashed**. Record the rotation in `docs/bootstrap-notes.md` and the
  GOTCHAS table, with read-only whole-file reversal controls under default, `config.yaml` and
  `bench/config.yaml` (CLAUDE.md "Coexistence"). Note the CUDA value.
- **Regeneration:**
  - Run `uv run python -m scripts.export_contract`.
  - Add `tests/golden/contract_1_10_0.json`; older goldens are never edited.
  - Update the expectations in `tests/test_contract_metrics.py` and `tests/test_contract_schema.py`.
  - Update GOVERNANCE's "current contract version" sentence (`tests/test_governance_docs.py` checks
    it).
- **GOVERNANCE ruling (q)** goes after (p) (~line 836) and states that:
  - the MCP surface is MINOR. It adds a new optional capability key, a new metrics section, and a new
    gated endpoint outside the OpenAPI document. The default (gate closed) serves nothing new except
    the zeroed metrics section.
  - MCP tool schemas are governed artifacts versioned by `contract_version`; the drift gate lands in
    spec 3.
  - a tool's input/output change is classified by the same rules as its mirrored route. Removing or
    renaming a tool is MAJOR.
  - an SDK upgrade that changes served tool JSON without a model change is classified like a FastAPI
    bump that moves `openapi.yaml`.
  - the 413 difference (US-004) is recorded, and `isError` structured content is not the success
    `outputSchema`.

  If the ruling count is asserted anywhere (CLAUDE.md, `tests/test_governance_docs.py`), update it.
- **CLAUDE.md:** update the contract-version mentions, the live revision value this rotation moves, and
  the rotation count.

**Acceptance Criteria:**
- [x] `CONTRACT_VERSION` is `1.10.0` with a held entry
- [x] The export, anchor and `contract_1_10_0.json` are regenerated, and `tests/test_contract_export.py`
      passes
- [x] GOVERNANCE carries ruling (q) covering the points above, and the current-version sentence says
      1.10.0
- [x] The `sanitizer_revision` rotation is recorded in both places with reversal controls, stating no
      sanitization-behaviour change
- [x] CLAUDE.md's contract version, live revision value and rotation count are current
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

## Edge Cases

- **Concurrent tool calls** share the classification semaphore and retrieve admission through
  `perform_*`. `busy` comes back as `isError` with `busy` (US-003).
- **Client disconnect mid-call:** see US-005's counting rule. The pipeline call completes
  (`json_cancel_on_disconnect` False) (US-004, US-005).
- **`FORAGE_MCP_ENABLED=1` with an invalid `FORAGE_API_TOKEN`:** the token refusal already stops boot
  first (US-002).
- **Multiple, missing or portless `Host`:** multiple or missing → 421; portless loopback is allowed by
  default; all counted (US-002, US-004, US-005).
- **IPv6 Host `[::1]:8020`:** allowed by default (US-002, US-004).
- **Text/plain cross-site POST:** refused 400 by the SDK's Content-Type check and counted as
  `bad_request` (US-005).

## Out of Scope

- The stdio relay (spec 4), the tool-schema export and drift gate (spec 3), and user docs (spec 5)
- OAuth and the SDK's own auth providers (`token_verifier` stays unset)
- MCP resources, prompts, sampling, elicitation and notifications
- `/extract` as a tool

## Assumptions

- Assumes `mcp` 2.4.x keeps the low-level `Server` (`on_list_tools`/`on_call_tool`),
  `streamable_http_app(stateless_http=..., json_response=..., transport_security=...)` and
  `TransportSecuritySettings`. All were verified on 2026-12-27 by the validation round's prototypes.
- Stateless mode negotiates `2026-07-28` with clients that send the `2026-07-28` envelope. Legacy
  initialize-based clients get `2025-11-25` or `2025-06-18`. Both are supported.
- Assumes the private network stays the primary control; the token is optional (T4.1).

## Technical Considerations

- `mcp` ships `py.typed`, and pyright strict applies. If a gap appears, add a minimal stub under
  `typings/` per `typings/README.md`, never a type-ignore (they are switched off).
- The SDK client uses `httpx2`, already in the lock from huggingface-hub v2. Tests that drive the SDK
  client use `httpx2.ASGITransport`.
- The suite stays hermetic: the `pytest-socket` guard stays on. Use ASGI transports and the SDK's
  in-memory streams.

## Related Documentation

- `contract/GOVERNANCE.md` (ruling (q)), `docs/configuration.md` (spec 5),
  `kit_tools/docs/ENV_REFERENCE.md` (spec 5)
- MCP Streamable HTTP transport:
  https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/streamable-http.md

## Implementation Notes

## Refinement Notes

### Research Findings

**Decision:** Use the SDK's `TransportSecuritySettings` for Host/Origin rather than a Forage middleware.
**Rationale:** It is the SDK's vetted DNS-rebinding defence. It matches case-insensitively, supports a
`:*` port wildcard and refuses http/https origin wildcards, and its 421/403 statuses are countable.
**Alternatives considered:** A Forage ASGI middleware, rejected as a second implementation of the same
check.

**Decision:** Stateless + JSON responses.
**Rationale:** Protocol `2026-07-28` is stateless, and JSON responses avoid SSE plumbing that two tools
don't need.

**Decision (validation round 1):** Use the low-level `Server` with explicit schemas, not
`MCPServer.tool()`.
**Rationale:** Measured: `MCPServer.tool()` wraps the input under `body`, strips titles and validates
arguments itself. Its schemas can't equal the models, and the redaction would never run.

**Decision (validation round 1, superseded in round 2):** Do not use `app.mount`; round 2 replaced the
exact-path route with the prefix-claiming dispatcher middleware below.
**Rationale:** Measured: the mount's 307 to `/mcp/` uses the caller's `Host` header before any Host
check.

**Finding:** `session_manager.run()` is single-use per instance, so the server is rebuilt per lifespan
entry.

### US-001 notes

- CI lanes with `--extra mcp`: typecheck, test, smoke. `lint` (ruff + lock scope check) and
  `searxng-smoke` (SearXNG driver) run none of pyright/pytest/`contract_smoke.py`/`export_contract`
  and keep `--extra dev --extra cpu --locked`.
- `mcp_surface.py` is a docstring-only stub so the enumerated `COPY` line builds before the surface lands.
- The lock forks `pydantic` (2.13.5 / 2.14.4) only on `python >= 3.15`; Python 3.12 is unchanged.
- `check_lock_cuda_scope.py` gained `dev+cpu+mcp` and `cuda+mcp` profiles; the CUDA allowlist is unchanged.
- Image size not measured (no build here); budget stays 5 GB.

### US-003 notes

- Error results (`isError: true`) do not match `outputSchema`, which is expected: the SDK client does
  not validate `isError` results against it (measured). Decision recorded here for Decisions Made.
- `build_mcp_server(state, *, on_tool_error=None)` reports each tool-level error kind (`unknown_tool`,
  `invalid_arguments`, `internal`, or the `PipelineError` code) to a callback; US-005 wires it to
  `McpMetrics.tool_errors` (unrecognised codes land in `internal` there).
- `mcp_surface` imports `retrieval_app` lazily inside the handler (retrieval_app imports mcp_surface).
- Request models ignore unknown keys (as on HTTP), so an unknown argument key is a successful call, not
  a rejection; the key is echoed nowhere.
- The in-process SDK still echoes an unknown JSON-RPC method in `error.data`; the test asserts only
  that no Forage log line carries it. The wire scrub is US-004's dispatcher.
- `tests/test_posture_wording.py` gained `served_text()` and a served-text scan. It reads the joined
  `TOOL_DESCRIPTIONS` values, because the tracked-file scan sees source literals with their quote marks.
  Negative controls reference `STALE_SENTENCES` and never copy a sentence, which the tracked-file guard would catch (attempt 1).

- US-004: the dispatcher (`McpDispatchMiddleware`) and its response scrub (`_scrubbing_send`) live in
  `retrieval_app.py` beside `BearerAuthMiddleware`, sharing `_is_mcp_path` (built on `_route_path`) so
  the auth-refusal counter (US-005) can call the same predicate. The pure scrub table and the per-
  lifespan builder (`start_mcp_surface`) live in `mcp_surface.py`. The no-sub-app 404 is the literal
  `{"detail": "Not Found"}` FastAPI body (compared with a real unknown route in the tests).
- US-004 scrub: the non-JSON / non-`application/json` fail-closed body keeps the SDK's HTTP status
  (421, 403, 413, 405 stay what they are) and replaces only the body with the fixed `-32603` error; a
  body-less 202/204 passes. The JSON-RPC `id` is echoed back as the protocol requires: it is the one
  caller-supplied value a response carries, bounded by the 4 MiB body cap (accepted, per round 3).
- US-004 tests restore `app.state` after each lifespan entry (`restore_app_state`), because a lifespan
  rewrites it and later files read the lifespan-free defaults.
- US-004 `-32022` scrub (attempt 2, measured): the SDK client parses the error data with
  `UnsupportedProtocolVersionErrorData`, whose `requested` field is **required**. Dropping it, as the hint
  said, makes `_parse_supported` fail and `Client(mode="auto")` falls back to legacy initialize
  (`2025-11-25`). So the scrub keeps `supported` (the server's list) and keeps `requested` only as a bare
  `YYYY-MM-DD` date (`[0-9]{4}-[0-9]{2}-[0-9]{2}`, full match). Any other value becomes the fixed `""`.
  A ten-character date leaves no room for caller bytes. The test patches the client's
  `LATEST_MODERN_VERSION` to a future date and checks that it still negotiates `2026-07-28`.

- US-005: `McpMetrics` (`retrieval_app.py`) holds three closed dicts built from `mcp_surface.METRIC_*_KEYS`;
  `tool_errors` keys are the three kinds plus the sorted union of `contract.RETRIEVE_ERROR_CODES` and
  `SEARCH_ERROR_CODES`, and any other kind lands in `internal`. `build_mcp_server` gained an `on_call`
  callback beside `on_tool_error`; `start_mcp_surface` wires both to `state.mcp_metrics`. `auth` is counted
  in `BearerAuthMiddleware`; the rest by `_counting_send` on the dispatcher, keyed on status via
  `REFUSAL_STATUS_KEYS`. Both read the gate from `app.state.mcp_settings.enabled`, so nothing is counted
  while it is closed. `contract/openapi.yaml` was regenerated (the `/metrics` model grew); the version
  stays 1.9.0 until US-006. `tests/test_contract_metrics.py` now expects `mcp` after `policy`.
- US-005 (attempt 2): `bench/config.yaml` gained the same `mcp` block as `config.yaml` (US-002 added it
  only to the shipped config, so `test_benchmark_config_is_full_valid_reference_copy` failed on the key
  set). `mcp` is not a hashed config input, so `sanitizer_revision` is unchanged.
- US-005 (attempt 2) deviation: the `/health` `capabilities` field description is **not** updated here.
  `tests/golden/contract_1_9_0.json` pins `HealthResponse.model_json_schema()`, descriptions included, and
  is keyed to `CONTRACT_VERSION`, so any description change fails the golden until the 1.10.0 bump writes
  `contract_1_10_0.json`. US-006 owns that bump and should make the description edit (a fifth key, `'mcp'`
  (contract 1.10.0), present when the gate resolved open, untouched by the break-glass override). The
  `mcp` key itself is served now. `/metrics` is pinned by `test_contract_metrics`, not the golden.

### Scope Adjustments

- 2026-12-27 validation round 1:
  - The old US-005 is split into observability (US-005) and contract paperwork (US-006). US-005 and
    US-006 are P2; US-001 to US-004 are the MVP.
  - Added: CI sync lines, `KNOWN_CONFIG_KEYS`, bare loopback hosts, entry validation, closed metrics
    keys, refusal order and counting, text content, and subprocess import tests.

### Decisions Made

- (round 2) The dispatcher is a pure ASGI middleware claiming the `/mcp` prefix, because route
  registration still let `/mcp//` reach `redirect_slashes`. It also scrubs JSON-RPC error bodies,
  because the SDK echoes unknown method names.
- (round 3) The scrub keeps `-32022`'s `data.supported` so version negotiation works, and fails closed
  on non-JSON bodies. The echoed JSON-RPC `id` is the accepted exception to "no caller bytes in
  responses". Known and accepted: the 4 MiB body cap is read before the Host check refuses; the SDK
  logs a refused Host/Origin at WARNING (the relay of that log line is an operator-only stderr
  concern); refusal counters are by HTTP status, so a legacy-protocol refusal and a 2026 one may land
  in different buckets.

- `isError` results carry structured content that is not the success `outputSchema`. The SDK client
  accepts this (measured). The alternative, a union output schema, would break the tool-mirrors-route
  rule.
- Token-less 401s on `/mcp` are counted as `refusals.auth` by a path check in `BearerAuthMiddleware`, so
  the epic's "each refusal is counted" holds.

## Clarifications

### Session 2026-12-27

- Q: Image and enablement? → A: The image ships the extra; `/mcp` exists only with
  `FORAGE_MCP_ENABLED=1` (owner).
- Q: Enabled without a token? → A: Allow, with a boot WARNING (owner).
- Q: Tool names? → A: `search` and `retrieve` (planner default; clients namespace by server).

## Open Questions

- [ ] Non-blocking: should `allowed_hosts` also be settable by environment variable for compose
      service names (`forage:*`)? Default answer: no. The `mcp:` block via `FORAGE_CONFIG_OVERLAY`
      covers it; spec 5 documents the compose example.
