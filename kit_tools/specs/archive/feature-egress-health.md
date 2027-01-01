---
feature: egress-health
status: completed
session_ready: true
depends_on: [egress-listener, egress-sessions]
vision_ref: "T4.3 — Egress proxy: honest health and counters, surfaced in the API's /health and /metrics (contract 1.11.0)"
type: epic-child
size: L
epic: forage-egress-proxy
epic_seq: 4
epic_final: false
created: 2026-12-28
updated: 2026-12-31
completed: 2026-12-31
---

# Feature Spec: Egress Health — Admin Socket, Healthcheck, and the API's View

## Overview

The proxy is a security component, so its degradation must be loud (invariant 5).
- It serves honest status and closed-key counters on an **admin unix socket**. That socket is a fourth
  socket (after proxy, background and registry) in its own directory and group (gid 3003, spec 5),
  never mounted by the browser side.
- `python -m egress status` reads it and is the container healthcheck.
- When the operator points the API at that socket (`FORAGE_EGRESS_STATUS_SOCKET`), the API polls it in
  the background. It reports `capabilities.egress_proxy`, two degraded reasons and a `/metrics` `egress`
  section of **aggregate totals** (owner ruling 9).
- With the variable unset, the API behaves exactly as before apart from the contract bump itself
  (`contract_version`, `sanitizer_revision`) and a zeroed `egress` section in `/metrics`.

This is a contract MINOR: **1.11.0**, with a golden and GOVERNANCE ruling (r). The story that first
changes the schema (US-004) does the whole bump, including every doc and test the bump procedure's
step 6 touches, so `uv run pytest` is green at the end of every story.

## Goals

- The proxy reports `degraded` with closed reasons whenever it is refusing everything for a config
  reason (invalid allowlist or ports, registry key unavailable) or its session reaper has stalled.
- The API's `/health` tells an operator, within 30 s plus one poll interval, that a configured proxy
  is unreachable or degraded. `/health` stays 200 and never blocks on the proxy.
- `/metrics.egress` never shows a dead proxy as healthy: 30 s after the last good poll it reports
  `status: "unknown"` with zeroed proxy totals.
- The proxy's internal token vocabulary never enters the contract: `/metrics.egress` carries totals
  only, so adding an egress token is not a contract change, and a proxy running a different image tag
  with one more token is still read correctly by the API.

## User Stories

### US-001: Serve status and counters on the admin socket

**Priority:** P1

**Description:** As an operator, I want to read the proxy's honest state with
`curl --unix-socket … http://egress/status`, from a socket the browser side never sees.

**Independent Test:** Can be fully tested by running `python -m egress serve`'s server in-process
(spec 2's test factory `tests/egress_helpers.make_server` with the `AllowAllAuthenticator` and an
injected `open_upstream`) and
issuing `GET /status` over the admin socket; delivers the status document the healthcheck and the API
read.

**Implementation Hints:**
- **Config.** Spec 4 owns the direct leaf `egress.admin_socket_path` (default
  `/run/forage/egress-admin/admin.sock`; R2 decision A — no nested block). Its parser,
  `admin_socket_path_from_config(config) -> str` (whole merged mapping, literal key read), is added to
  spec 1 US-006's `_parse_sections` with the field `ProxyConfig.admin_socket_path` (default: the
  shipped path). This story also adds the key to `KNOWN_CONFIG_KEYS`, a security classification, a
  row in `docs/configuration.md`'s `### The \`egress:\` block` table
  (`| Key | Default | Allowed range | Purpose |`), and the **shipped value in `config.yaml`**
  (`egress.admin_socket_path: /run/forage/egress-admin/admin.sock`, equal to the code default, which
  the config guards require).
  - Not absolute, empty, or containing a control character → `AdminSocketPathInvalid`
    (`admin_socket_path_invalid`, joining `EGRESS_CONFIG_TOKENS` and so `BOOT_TOKENS`).
  - `len(os.fsencode(path)) >= 104` → spec 2's `SocketPathTooLong` (`socket_path_too_long`), the
    same token every other egress socket uses (round 3); there is no admin-specific length token.
  - The message never echoes the value.
- **Final socket cross-check** (R2 decision D; spec 4 owns it because it is the last spec to add a
  socket). This story appends `check_socket_dirs` to spec 1 US-006's `_CROSS_CHECKS`, **after** spec
  3's `check_registry_dir`: the proxy, background, registry and admin paths are pairwise distinct, and
  the registry and admin sockets each live in a directory used by no other egress socket. Violation →
  `SocketDirsShared` (`socket_dirs_shared`, in `EGRESS_CONFIG_TOKENS`), naming no path. A
  registry/proxy clash is caught first by spec 3's check and reports `registry_path_invalid`.
- **Socket and wiring into `serve`** (through spec 2 US-005's extension points, by name):
  `server.add_listener(cfg.admin_socket_path, admin.handle_connection, mode=0o660, limit=4096)`.
  Spec 2 binds it with `bind_unix_socket` (umask guard, live-socket probe, lstat checks, `sun_path`
  length, missing-file-tolerant unlink) before `egress_started`, tracks its connection handles so the
  SIGTERM path aborts them within the same 5 s budget, and unlinks it on exit; do not copy any of
  that. `server.add_started_fields(lambda: {"admin": "on"})` marks it on the startup line (there is no
  separate `admin_started` line). The directory is the 2770 `/run/forage/egress-admin` spec 5 US-001
  creates (group `forage-egress-admin`, gid 3003).
- **Log line and its tokens.** `admin_refuse reason=<token>` is appended to spec 2's
  `egress.logs.LOG_FORMATS` in place. Its tokens are a closed tuple **local to `egress/admin.py`**,
  `ADMIN_REFUSE_REASONS = ("not_found", "head_too_large", "head_timeout", "admin_busy")`; they are
  not proxy refusal tokens, never key `refusals`, and are not added to `egress.tokens`.
- **Request reader.** Its **own** minimal exact-match reader in `egress/admin.py` (R2 decision D), not
  spec 2's proxy parser, which rejects origin-form. Read the head with
  `asyncio.StreamReader(limit=4096)`; accept exactly `GET /status HTTP/1.0` or `HTTP/1.1` plus any
  headers. No new dependency.
  - `GET /status` → `200`, `Content-Type: application/json`, `Content-Length`, `Connection: close`.
  - Any other method or path → `404`, no body (`admin_refuse reason=not_found`).
  - Head over 4 KiB (`LimitOverrunError`/`ValueError` from the reader) → `431`, no body, closed
    (`head_too_large`).
  - No complete head within 2 s → connection closed with no response (`head_timeout`).
  - A 17th concurrent admin connection → closed immediately with no response (`admin_busy`). This cap
    is separate from spec 2's proxy and pre-auth caps (`add_listener` connections hold neither).
- **Models** in `egress/status.py`, import-light (Pydantic plus the key tuples only; no `asyncio`
  server, config loading, registry or `retrieval_app` import):
  - `StatusDocument` — the proxy-side, **strict** model (`extra="forbid"`, `schema_version:
    Literal[1]`). The admin handler serialises through it. Its validator checks every counter map's key
    set against the tuples exactly, so the proxy can never emit a document that drifts from its own
    vocabulary.
  - `StatusView` — the API-side, **tolerant** model (R2 decision G), used by the poller (US-003) and the
    `status` command (US-002). It requires every top-level key and sub-object below with the right
    types, types every counter map as `dict[str, int]` without checking its key set, and ignores unknown
    extra keys at every level (`extra="ignore"`). `schema_version` must still be `1`. An API and a proxy
    on different image tags, one with an extra token, therefore still read each other.
- **Document** (`schema_version: 1`):
  ```json
  {"schema_version": 1, "status": "healthy",
   "degraded_reasons": [],
   "config": {"hosts": "any", "ports": "listed",
              "private": true, "loopback": false, "link_local": false, "metadata": false},
   "sessions": {"live": 0, "max_sessions": 64, "key_available": true, "reaper_age_s": 0.4,
                "clock_regressed": false},
   "active": {"open": 0, "pending": 0},
   "connections": {"<kind>": 0},
   "outcomes": {"<outcome>": 0},
   "refusals": {"<token>": 0},
   "registry": {"<counter>": 0},
   "bytes": {"upstream": 0, "downstream": 0},
   "uptime_seconds": 0}
  ```
  - Key sources (R2 decisions C, F, G — exact names):
    - `connections` keyed by spec 2's `egress.metrics.CONNECTION_KINDS`;
    - `outcomes` by spec 2's `egress.tokens.OUTCOME_KEYS`;
    - `refusals` by `egress.tokens.REFUSAL_TOKENS` (spec 1's `REFUSE_REASONS` ∪ spec 2's listener
      tokens ∪ spec 3's `session_closed`, `session_busy`);
    - `registry` by spec 3's `egress.registry_protocol.REGISTRY_COUNTER_KEYS` (import-light; never
      from `egress.registry`);
    - `sessions` from spec 3's `egress.sessions.SessionsStatus` (`live`, `max_sessions`,
      `key_available`, `reaper_age_s`, `clock_regressed`);
    - `active.open` / `active.pending` and `bytes` from spec 2's `EgressMetrics`.
    Registry wire reasons (`REGISTRY_REASONS`, `CLIENT_REASONS`) are not refusal tokens and never key
    `refusals`.
  - `config.hosts` = spec 1's `EgressConfig.hosts_label()`; `config.ports` = `"invalid"` when
    `"ports_invalid" in config.degraded_reasons()`, else `"listed"` (derived here; no new spec 1 method).
    The four switches are spec 1's `allow_*` values.
  - `degraded_reasons` ⊆ `egress.status.PROXY_DEGRADED_REASONS`, a fixed exported tuple (round 3;
    spec 6's guide imports it rather than copying the list): `("allowlist_invalid", "ports_invalid",
    "reaper_stalled", "registry_clock_regressed", "registry_unavailable")`. The list is sorted and
    deduplicated: spec 1's `degraded_reasons()`, plus `registry_unavailable` when
    `SessionsStatus.key_available` is false, plus `reaper_stalled` when `reaper_age_s` exceeds 10 s
    (ten of spec 3's 1 s reaper ticks; a reaper whose ticks keep failing stops advancing
    `last_tick_mono`, spec 3 US-005), plus `registry_clock_regressed` when
    `SessionsStatus.clock_regressed` is true (spec 3 US-003: fresh registrations are refused `stale`
    until the wall clock catches up). `status` is `degraded` exactly when
    the list is non-empty. These are proxy-internal reasons, never API `DegradedReason` values.
  - Never include host names, session ids, secrets or socket paths.
  - This document is an **internal interface** (ruling (r)), not part of the contract.

**Acceptance Criteria:**
- [x] `GET /status` on the admin socket returns a body that parses as both `StatusDocument` and
      `StatusView`, with every key present and zeroed counters at start
- [x] The key sets of `connections`, `outcomes`, `refusals` and `registry` equal `CONNECTION_KINDS`,
      `OUTCOME_KEYS`, `REFUSAL_TOKENS` and `REGISTRY_COUNTER_KEYS` (parity test importing the tuples,
      not a literal list)
- [x] `StatusView` accepts a document with an extra counter key, an extra top-level key and an extra
      key inside `sessions`; it rejects a missing top-level key, a non-int counter value and
      `schema_version: 2`
- [x] `StatusDocument.model_validate` rejects a `refusals` map with one key added or one removed
- [x] `python -m egress serve` (through `tests/egress_helpers.make_server` plus this story's
      `add_listener` wiring) starts the admin listener; SIGTERM with one admin
      connection held mid-head still exits within spec 2's 5 s budget and unlinks `admin.sock`
- [x] `GET /status` sent to the proxy socket or the background socket gets spec 2's normal refusal there
      and never the document
- [x] Shipped config → `healthy`, `[]`; invalid `allowed_hosts` → `degraded` with `allowlist_invalid`;
      invalid ports → `ports_invalid`; no registry key → `registry_unavailable`; a `SessionsStatus`
      stub with `reaper_age_s = 11` → `reaper_stalled`; a stub with `clock_regressed = True` →
      `registry_clock_regressed`; all five at once → all five, sorted, equal to
      `list(PROXY_DEGRADED_REASONS)`
- [x] After one allowed and one refused request through the proxy socket, the matching
      `connections`/`refusals` counters and `bytes` moved
- [x] No host name, session id, secret or path appears in the document (sentinel values used in config
      and traffic, then searched for in the body)
- [x] `POST /status` and `GET /other` → `404` with an empty body; a head over 4 KiB → `431` with an
      empty body, connection closed
- [x] A head not completed within 2 s (injectable timeout, tested at a short value) → connection closed
      with no bytes written
- [x] With 16 admin connections held open, a 17th is closed immediately and a CONNECT through the proxy
      socket still succeeds
- [x] After start, `stat(admin.sock).st_mode & 0o777 == 0o660`
- [x] `admin_socket_path` relative, empty or containing `\n` → `AdminSocketPathInvalid`; 104 encoded
      bytes → `SocketPathTooLong` (`socket_path_too_long`); equal to the registry path, or in the
      proxy's, background's or registry's directory → `SocketDirsShared` (`socket_dirs_shared`), raised
      from `load_proxy_config()`; each refuses boot with exit 2, and neither message nor any log record
      contains the path
- [x] `admin_refuse` is in `LOG_FORMATS` with every reason drawn from `egress.admin.ADMIN_REFUSE_REASONS`
      (none of which is in `REFUSAL_TOKENS`); `egress_started` carries `admin=on`; spec 2's all-loggers
      closed-vocabulary test passes with admin traffic included
- [x] `egress.admin_socket_path` is in `KNOWN_CONFIG_KEYS`, classified, documented, and shipped in
      `config.yaml` at the code default; the config-key guards in `tests/test_contract_metrics.py` pass
- [x] A subprocess importing `egress.status` has none of `retrieval_app`, `torch`, `egress.server` (or
      spec 2's listener module), `egress.registry` in `sys.modules`
- [x] Socket paths in tests use the `short_socket_dir` fixture (`tests/conftest.py`, spec 2 US-004)
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` reports 0 errors

---

### US-002: `python -m egress status` as the container healthcheck

**Priority:** P2

**Description:** As an operator, I want a one-line command that tells Docker whether the proxy is
alive, and prints the honest state for a human.

**Independent Test:** Can be fully tested by running the subcommand against an in-process server and
against no server; delivers the healthcheck spec 5 wires into compose.

**Implementation Hints:**
- Add `status` to `egress/__main__.py`: socket from `--socket` if given, else from
  `load_proxy_config()`'s `admin_socket_path`. If the config fails to load, fall back to the shipped
  default path (the healthcheck must not depend on an overlay being valid). `GET /status` with a 2 s
  timeout around the whole exchange, validate with `StatusView`, print the body to stdout.
- **Exit codes.** 0 when the proxy answered with a valid document, **degraded included**. Docker's
  healthcheck is liveness; honest degradation is in the body and in the API's `/health`, the same split
  as the API's own `/health` (always 200). Exit 1 when unreachable, timed out, or the answer is not a
  valid `StatusView`; print one fixed stderr line (`egress status: unavailable`), never the exception
  text.
- Never imports `retrieval_app` or `torch`; Pydantic (via `egress.status`) is acceptable. It must start
  fast: the healthcheck runs every interval.

**Acceptance Criteria:**
- [x] Healthy proxy → exit 0 and the document on stdout; degraded proxy → exit 0 and `"degraded"` in
      the document
- [x] No socket, a refused connection, a timeout, a non-JSON answer and a JSON answer that fails
      `StatusView` → exit 1 with exactly one fixed stderr line and no traceback
- [x] With an invalid `FORAGE_CONFIG_OVERLAY` and no `--socket`, the command still tries the shipped
      default path (in-process test with the default constant monkeypatched to a `short_socket_dir`
      path)
- [x] Run in a subprocess, the subcommand leaves neither `retrieval_app` nor `torch` in `sys.modules`
      (checked by a `-c` wrapper that runs `main()` then prints `sys.modules` keys)
- [x] Against a live in-process server the subprocess completes in under 3 s (a generous ceiling for
      loaded CI runners, not a performance target)
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` reports 0 errors

---

### US-003: The API's background status poller

**Priority:** P1

**Description:** As an operator running the egress profile, I want the API to keep a fresh, bounded
view of the proxy's status without any request ever waiting on the proxy.

**Independent Test:** Can be fully tested by starting the poller against an in-process admin server
(healthy, degraded, absent, hanging, slow-drip, oversized, wrong schema, extra keys) and reading its
stored state; delivers the data `/health` and `/metrics` report in US-004 and US-005. No response shape
changes in this story.

**Implementation Hints:**
- **Module.** A new flat root module `egress_watch.py` (API side; the name avoids confusion with
  `egress/status.py`). It is not a hashed source: it stays out of `_REVISION_SOURCES` and
  `_ROOT_REVISION_SOURCES`.
  - Add a `COPY egress_watch.py ./` line beside `COPY mcp_surface.py` (`Dockerfile:182`) and add
    `"egress_watch.py"` to `test_runtime_file_is_copied`'s list (`tests/test_dockerfile.py:626`).
    `egress/status.py` reaches the image through spec 1's `COPY egress/ ./egress/`.
  - Add `"egress_watch.py"` to `[tool.hatch.build.targets.wheel] include` (`pyproject.toml:128`). The
    `"egress"` entry there belongs to spec 1 (it creates the package); if it is missing when this story
    runs, add it too.
- **Public interface** of `egress_watch.py`:
  - `class EgressWatch` with `@classmethod unconfigured()`, `@classmethod configured(socket_path, *,
    interval=10.0, stale_after=30.0, clock=time.monotonic)`, `async run()` (the poll loop),
    `snapshot() -> WatchSnapshot`.
  - `WatchSnapshot` (frozen dataclass): `configured: bool`, `fresh: bool`, `view: StatusView | None`
    (the last good view, set only while fresh), `polls_ok: int`, `polls_failed: int`,
    `last_cause: PollCause | None`.
  - `PollCause = Literal["ok", "unreachable", "timeout", "oversize", "malformed", "schema"]`.
  - `def validate_socket_setting(raw: str | None) -> Path | None` — a pure function: `None`/blank →
    `None`; not absolute, or any control character → raise `EgressStatusConfigurationError`. Tested
    directly, because `os.environ` itself refuses a NUL byte (measured), so an env-level NUL test
    cannot be built.
  - `clock` drives freshness only; asyncio timeouts use real time at small test values (R2 decision E).
- **Gate.**
  - `FORAGE_EGRESS_STATUS_SOCKET` is read once in the lifespan and passed to `validate_socket_setting`.
  - Unset or blank → not configured: no poller task.
  - Invalid → lifespan raises `EgressStatusConfigurationError` (a `ValueError` in `egress_watch.py`,
    modelled on `McpConfigurationError`, `mcp_surface.py:63`) whose message is exactly
    `egress_status_socket_invalid`. The value never appears in the message or any log record.
  - Add the name to the hermetic cleared-variable lists in `tests/conftest.py` (:75–87) and
    `tests/test_hermeticity.py` (:135–147). Spec 6 adds its row to the env table in
    `docs/configuration.md` (beside `FORAGE_MCP_ENABLED`).
- **Lifespan-free default.** The suite's `client` fixture uses `httpx.ASGITransport`, which never runs
  the lifespan. Declare `app.state.egress_watch = EgressWatch.unconfigured()` at module level beside
  `app.state.mcp_metrics = McpMetrics()` (`retrieval_app.py:2817`), set it for real in the lifespan
  (beside :2549), and read it through a `_resolved_egress_watch(state)` helper modelled on
  `_mcp_gate_open` (`retrieval_app.py:2106`), whose fallback is "not configured".
- **Poller.**
  - The first poll fires immediately at lifespan start; then every `interval`.
  - Client: hand-rolled `asyncio.open_unix_connection`; no new dependency. The whole exchange (connect,
    write, read) sits inside one `asyncio.timeout(1.0)`, so a slow-drip reply cannot escape it.
  - Response bounds: status line must be `HTTP/1.1 200`; head ≤ 4 KiB; `Content-Length` required and
    ≤ 64 KiB; the read stops at the cap.
  - Causes, exactly one per attempt:
    - `unreachable`: connect failed (no socket, refused, permission denied);
    - `timeout`: the 1 s bound fired;
    - `oversize`: head over 4 KiB or `Content-Length` over 64 KiB;
    - `malformed`: bad status line or headers, **missing** `Content-Length`, short body, or invalid JSON;
    - `schema`: valid JSON that fails `StatusView` (including `schema_version != 1`);
    - `ok`.
  - State: `last_good: (monotonic_time, StatusView) | None`, `polls_ok`, `polls_failed` (each non-`ok`
    attempt increments it once) and `last_cause`. A failed poll never overwrites `last_good`.
  - `fresh` means `last_good` exists and is younger than `stale_after`.
  - Logging on logger `egress_watch`, one fixed-format line per change of `fresh` (or of cause while not
    fresh): `egress_watch fresh=<true|false> cause=<PollCause> type=<ExcTypeName|->`. Never the path or
    exception text.
  - The task is cancelled at lifespan exit and awaited.

**Acceptance Criteria:**
- [x] Variable unset: no poller task exists in the lifespan state, and `_resolved_egress_watch` reports
      "not configured" both with and without a lifespan
- [x] Every existing `/health` and `/metrics` test passes unchanged (no response shape change in this
      story)
- [x] `validate_socket_setting` raises `EgressStatusConfigurationError("egress_status_socket_invalid")`
      for `relative/x.sock`, a value containing `\x00`, and one containing `\n`; returns `None` for
      `None`, `""` and `"   "`
- [x] `FORAGE_EGRESS_STATUS_SOCKET=relative/x.sock` makes lifespan startup raise that error; `caplog`
      shows the value in no record
- [x] Against a healthy in-process admin server, the first poll completes before the first interval
      elapses and the snapshot is `fresh` with the view stored
- [x] No socket → cause `unreachable`, `polls_failed` increments, not `fresh`; the proxy appearing makes
      it `fresh` within one interval
- [x] A server that accepts and never answers, and one that drips one byte every 200 ms → cause
      `timeout` within 1 s plus scheduling slack, measured in the test
- [x] A reply with `Content-Length` over 64 KiB → `oversize`; one with no `Content-Length` →
      `malformed`; the poller reads no more than the cap in either case
- [x] A body with `schema_version: 2` or a missing top-level key → cause `schema`; the previous
      `last_good` is kept and becomes stale after the window
- [x] A body with an extra refusal token and an extra top-level key → cause `ok` (image skew is not an
      outage)
- [x] A burst of 20 consecutive failures with the same cause produces one log line; a recovery produces
      one more; neither contains the socket path, and both match the fixed format
- [x] Lifespan exit cancels and awaits the task (no pending-task warning)
- [x] `egress_watch.py` is copied by the Dockerfile, listed in `tests/test_dockerfile.py`, in the wheel
      include list, and in neither revision-source list
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` reports 0 errors

---

### US-004: Report the proxy in `/health` and bump the contract to 1.11.0

**Priority:** P1

**Description:** As an operator and a consumer of the contract, I want `/health` to say whether a
configured proxy is reachable and healthy, and that change versioned, exported and pinned by a golden
in the same story, with every doc and test the bump procedure names brought current so the suite is
green.

**Independent Test:** Can be fully tested by reading `/health` with the watch state set to
unconfigured, fresh-healthy, fresh-degraded and stale, plus the contract export, golden and governance
tests; delivers the API-side capability, the two degraded reasons and contract 1.11.0.

**Implementation Hints:**
- **`/health`** (`retrieval_app.py` `health()`, :2990; capabilities built at :3028–3045):
  - Add `CAPABILITY_EGRESS_PROXY = "egress_proxy"` beside the others (:658–664).
  - Add `"egress_proxy_unavailable"` and `"egress_proxy_degraded"` to `DegradedReason`
    (`pipeline/contract.py:359`), **appended at the end of the Literal** in that order (the enum order
    is pinned by `tests/test_contract_errors.py:~1266`, below), with `DEGRADED_EGRESS_PROXY_UNAVAILABLE` and
    `DEGRADED_EGRESS_PROXY_DEGRADED` constants beside :384–388, imported in `retrieval_app.py` (:68).
  - Rules, read only from `_resolved_egress_watch(request.app.state).snapshot()`; `/health` never
    awaits a socket:
    - not configured → no capability, no egress reason;
    - configured and `fresh` → `capabilities["egress_proxy"] = 1`;
    - configured, `fresh`, and the stored view says `degraded` → also `egress_proxy_degraded`;
    - configured and not `fresh` (including before the first poll completes) →
      `egress_proxy_unavailable` only: no capability, and never `egress_proxy_degraded` from a stale
      view.
  - Update the `HealthResponse.degraded_reasons` and capabilities field descriptions
    (`retrieval_app.py:790–795`) so the regenerated OpenAPI names the new key and reasons. The
    capabilities description at `retrieval_app.py:~711-717` says "Five keys are defined as of contract
    1.10.0": make it "Six keys … as of contract 1.11.0" and add one sentence for `egress_proxy`
    (contract 1.11.0: present when a configured proxy answered its last status poll within the
    freshness window).
  - The proxy's own `degraded_reasons` are not copied into the API's list; they appear in the status
    command (US-002). One API reason says "look at the proxy".
- **Contract bump — GOVERNANCE.md bump procedure step 6, in full** (model: commit `b18be96`, the
  1.10.0 bump, which touched the same set). Every item below was located by grep on 2026-12-28; a
  scratch copy that bumped only `CONTRACT_VERSION` and `DegradedReason` turned the starred (★) tests
  red.
  - `pipeline/contract.py`: `CONTRACT_VERSION` `1.10.0` → `1.11.0`, plus a held `1.11.0` docstring entry
    naming **everything** this spec adds (the capability key, the two reasons, the `/metrics.egress`
    section of US-005), so US-005 does not move `contract.py` again; spec 6 closes the entry.
  - `uv run python -m scripts.export_contract` → `contract/openapi.yaml`, `openapi.yaml.sha256`,
    **and always** `contract/mcp-tools.json` + `mcp-tools.json.sha256`: the tools document carries
    `"contract_version"` (line 2), so every bump moves it. Add `tests/golden/contract_1_11_0.json`;
    older goldens untouched.
  - `tests/fixtures/contract/unregenerated_openapi.yaml`: regenerate the twin so it still differs from
    the live document in exactly its one deliberate way (`tests/test_contract_export.py:13`; b18be96
    edited it the same way).
  - `tests/test_contract_errors.py:344–352` ★ `test_degraded_reasons_derive_from_one_source`: add the two
    new constants to the literal set.
  - `tests/test_contract_errors.py:~1266-1270` ★
    `test_degraded_reasons_and_dict_vocabularies_are_documented`: it pins the rendered enum **in
    order**; append `contract.DEGRADED_EGRESS_PROXY_UNAVAILABLE` and
    `contract.DEGRADED_EGRESS_PROXY_DEGRADED` at the end of its list (round 3: a scratch run of this
    story's edits left exactly this test red, 8288 passed / 1 failed).
  - `tests/test_contract_metrics.py:1573–1592` ★ `test_the_1_10_0_entry_names_the_mcp_additions…`:
    drop its `CONTRACT_VERSION == "1.10.0"` pin (keep the entry-content and `/mcp`-absent checks), and
    add `test_the_1_11_0_entry_names_the_egress_additions` pinning `CONTRACT_VERSION == "1.11.0"` and
    the three additions in the held entry.
  - `contract/GOVERNANCE.md`:
    - :31 ★ (`test_it_states_the_current_contract_version`) → `**1.11.0**`;
    - :79–88 in the "Two semvers" section ★ (`test_the_independence_is_stated_with_its_worked_example`):
      the "process built from this tree reports …" sentence, a held `1.11.0` entry sentence beside the
      closed `1.10.0` one, `contract_1_11_0.json` in the golden list, and the worked example
      "Image `v1.0.0` serving contract `1.11.0`";
    - ruling (r) after (q) (:874), and "Eighteen rulings" → "Nineteen rulings" at :212 with
      `forage-egress-proxy` added to the source list.
  - `CLAUDE.md`: :82 and :186 ★ (`test_every_stated_contract_version_is_the_served_one`) → `1.11.0`;
    :185–186 the live revision prefix ★ (`test_the_quoted_live_revision_prefix_is_the_derived_one`) →
    the new `derive_sanitizer_revision()` prefix under `config.yaml`; :89 "eighteen rulings" →
    "nineteen" ★ (`test_ruling_count_matches_the_governance_and_invariant_text`). The rotation count in
    words (:185) is untested and stays for US-006.
  - `tests/test_governance_docs.py`: append `"### (r) "` to `_RULING_MARKERS` (:101) and update the
    "eighteen" comment (:98) and docstring (:448) to "nineteen".
  - `kit_tools/SYNOPSIS.md:113` and `kit_tools/AGENT_README.md:53`: "eighteen" → "nineteen" (untested;
    b18be96 kept them current in the same commit).
  - `README.md:98`: `**1.10.0** on main` → `**1.11.0**`, and `README.md:349` "(the current contract
    is `1.10.0`)" → `1.11.0` (untested; same precedent).
  - **Degraded-reason lists** that enumerate the five reasons, each gaining the two egress reasons in
    Literal order with one clause of meaning: `kit_tools/docs/MONITORING.md:71` (the table row and the
    "These three reasons are the complete set" paragraph below it, which is already stale — make it
    count-free), `kit_tools/docs/API_GUIDE.md:107`, and `docs/configuration.md:~1794`.
  - The anchor quoted on the four pages `tests/test_governance_docs.py` checks (:65–78:
    `kit_tools/docs/CI_CD.md`, `kit_tools/docs/DEPLOYMENT.md`, `kit_tools/arch/SERVICE_MAP.md`,
    `kit_tools/docs/API_GUIDE.md`) ★, plus `docs/bootstrap-notes.md`'s quotation.
  - Other untested `1.10.0` mentions in `kit_tools/` (e.g. `API_GUIDE.md:45,116,118`,
    `SERVICE_MAP.md:75,196`, `CI_CD.md:385`) are left to spec 6's grep-driven version sweep.
- **GOVERNANCE ruling (r)** text: "The egress proxy's API-side view is MINOR: an optional capability
  key, two degraded reasons and an always-present `/metrics` section of totals". Cite precedents (b),
  (p) and (q). State that the admin-socket document and the registration protocol are internal
  interfaces, not part of the contract (like the T4.1 session snapshot), and that because
  `/metrics.egress` carries totals only, adding an egress refusal token is **not** a contract change.
  The `**Source:**` line cites stable code paths that survive this spec's archiving —
  `pipeline/contract.py` (the two reasons) and `egress/status.py` (the internal status document) —
  and names this spec beside them. `test_the_ruling_cites_a_source_file_that_exists` only counts a
  backticked path containing `/` that exists, so a bare `egress_watch.py` would not satisfy it.
- **`contract_smoke.py`:** with no egress configured (CI's `smoke`), assert `egress_proxy` is absent
  and neither egress reason is present. Import `CAPABILITY_EGRESS_PROXY` from `retrieval_app` beside
  `CAPABILITY_MCP` (:166); follow the MCP assertions (:1002, :1069) and add pass/fail tests in the style
  of `tests/test_contract_smoke_mcp.py`.

**Acceptance Criteria:**
- [x] Not configured: no `egress_proxy` capability and no egress reason, and the `/health` body's key
      set equals the `HealthResponse` properties in `tests/golden/contract_1_10_0.json` (the shape is
      unchanged; only `contract_version` and `sanitizer_revision` values differ)
- [x] Configured and fresh-healthy: `capabilities.egress_proxy == 1`, no egress reason
- [x] Configured and fresh-degraded: capability present, `egress_proxy_degraded` in
      `degraded_reasons`, `status: degraded`
- [x] Configured and stale after a degraded view: `egress_proxy_unavailable` only (no capability, no
      `egress_proxy_degraded`)
- [x] Configured and no poll yet: `egress_proxy_unavailable` from the first `/health`
- [x] `health()` reads only `snapshot()`: a test installs a watch whose `run()` would block forever and
      whose `snapshot()` is plain data, and `/health` returns normally
- [x] `CONTRACT_VERSION == "1.11.0"`, `tests/golden/contract_1_11_0.json` exists,
      `tests/test_contract_schema.py` and `tests/test_contract_export.py` pass, and
      `uv run python -m scripts.export_contract --check` is clean
- [x] Every starred (★) test above passes; `tests/test_governance_docs.py` passes in full with ruling
      (r), "Nineteen" and the four quoted anchors current; `git grep -n "1\.10\.0" -- CLAUDE.md README.md
      contract/GOVERNANCE.md` shows only historical mentions (the closed 1.10.0 entry, the golden list,
      ruling (q))
- [x] `contract_smoke.py` asserts the unconfigured `/health` shape; its new tests cover pass and fail
- [x] `test_degraded_reasons_and_dict_vocabularies_are_documented` passes with the two reasons at the
      end of the enum; `contract/mcp-tools.json` reads `"contract_version": "1.11.0"` and its anchor
      verifies; the capabilities description says six keys as of 1.11.0
- [x] `README.md:349`, `MONITORING.md:71`, `API_GUIDE.md:107` and `docs/configuration.md:~1794` list
      the two egress reasons; ruling (r)'s `**Source:**` cites `pipeline/contract.py` and
      `egress/status.py`
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`) — green at the end of this story, not after US-006
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` reports 0 errors

---

### US-005: The `/metrics` `egress` section

**Priority:** P1

**Description:** As an operator watching dashboards, I want `/metrics` to carry the proxy's totals
and the API's poll counters, and never show a dead proxy as healthy.

**Independent Test:** Can be fully tested by reading `/metrics` with the watch state unconfigured,
fresh, stale and failing; delivers the always-present `egress` section in contract 1.11.0.

**Implementation Hints:**
- `EgressMetricsResponse` in `retrieval_app.py` beside `McpMetricsResponse` (:1362), hand-written,
  `extra="forbid"`, every field fixed. Shape:
  ```json
  "egress": {
    "configured": false,
    "polls": {"ok": 0, "failed": 0},
    "proxy": {"status": "unknown",
              "connections_total": 0, "refusals_total": 0,
              "bytes": {"upstream": 0, "downstream": 0},
              "sessions_live": 0,
              "active": {"open": 0, "pending": 0}}
  }
  ```
  - `proxy.status` ∈ `{"healthy", "degraded", "unknown"}`.
  - `proxy.*` comes from the snapshot's view **only while fresh**: `connections_total` = sum of the
    view's `connections` map, `refusals_total` = sum of its `refusals` map (so extra keys from a newer
    proxy are summed, not rejected), `sessions_live` = `sessions.live`, `active` and `bytes` copied.
    When not configured, never polled, or stale, `status` is `"unknown"` and every proxy number is 0.
    `polls` is the API-side count and is never reset by staleness.
  - Never mirror per-token keys, the proxy's `config` block, or anything derived from a host.
- Add `egress: EgressMetricsResponse` to `MetricsResponse` (:1400) **last**, after `mcp`, and to the
  handler's dict (`metrics()`, :3082; the `mcp` block is :3208–3212) after the `mcp` block. Key order is
  contract.
- Update `tests/test_contract_metrics.py`: the section map (:134), `_POST_ONE_TWO_ZERO_SECTIONS` (:140)
  and the trailing-order assertion (:401, `[-3:] == ["policy", "mcp", "egress"]`). Use
  `tests/test_mcp_metrics.py` as the pattern for a new `tests/test_egress_metrics.py`.
- Contract: 1.11.0 is unreleased and its entry already names this section (US-004), so
  `pipeline/contract.py` does not move. Regenerate the export (the `/metrics` schema moves
  `openapi.yaml` and its anchor), regenerate the `unregenerated_openapi.yaml` twin, and re-quote the
  four anchors. The goldens pin only the models `tests/test_contract_schema.py` names, not
  `MetricsResponse`, so `contract_1_11_0.json` should not change here; if the implementer finds it
  does, regenerate it in place (1.11.0 is unreleased).
- `contract_smoke.py`: with no egress configured, assert `/metrics.egress.configured` is `false` and
  `proxy.status` is `"unknown"`.

**Acceptance Criteria:**
- [x] Not configured: `/metrics.egress` is present with `configured: false`, `polls` zero,
      `proxy.status: "unknown"`, every proxy number 0 — with and without a lifespan
- [x] Configured and fresh: after proxy traffic, `connections_total`, `refusals_total` and `bytes` equal
      the sums in the stored view, and `status` matches it
- [x] A fresh view carrying an extra refusal token: its count is included in `refusals_total` and
      `/metrics` validates
- [x] Configured, one good poll, then the admin server stopped: once the staleness window passes,
      `proxy.status` is `"unknown"` and the proxy numbers are 0, while `polls.failed` keeps rising
- [x] Configured and never reachable: `configured: true`, `polls.failed > 0`, `proxy.status: "unknown"`
- [x] `list(payload)[-3:] == ["policy", "mcp", "egress"]` and `tests/test_contract_metrics.py` passes
- [x] Adding a token to `REFUSAL_TOKENS` in a test (monkeypatched) changes neither the OpenAPI document
      nor `/metrics` validity
- [x] `pipeline/contract.py` is unchanged by this story; `export_contract --check`, the export twin test
      and the 1.11.0 golden test pass
- [x] `contract_smoke.py` asserts the unconfigured `/metrics.egress` shape; its tests cover pass and fail
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` reports 0 errors

---

### US-006: Record the sanitizer-revision rotation

**Priority:** P2

**Description:** As a maintainer, I want the revision rotation caused by US-004's `pipeline/contract.py`
edit recorded the way every earlier rotation was, so Poppy↔Forage comparisons stay honest.

**Independent Test:** Can be fully tested by reproducing the before and after revision values with a
whole-file reversal control; delivers the rotation record.

**Implementation Hints:**
- US-004 already updated everything a test checks (CLAUDE.md's live prefix and contract versions).
  This story keeps only the records no test pins:
  - a heading in `docs/bootstrap-notes.md`: before and after values, the hashed source that moved
    (`pipeline/contract.py` only — `egress_watch.py` and `egress/` are not hashed), a read-only
    whole-file reversal with an all-reverted control reproducing `35fcaf83…` under default,
    `config.yaml` and `bench/config.yaml`, and the cuda value;
  - the row in `kit_tools/docs/GOTCHAS.md`'s summary table;
  - CLAUDE.md's rotation count in words (:185, "eighty-seven" → "eighty-eight").
- State plainly: sanitization behaviour unchanged (contract docstring and `DegradedReason` only); not
  replayed to Poppy.
- Spec 6 records its own, later rotation under a separate heading when it closes the 1.11.0 entry.
- Doc-only story: no code changes.

**Acceptance Criteria:**
- [x] `docs/bootstrap-notes.md` has a heading for this rotation with before/after values, the moved
      source, the reversal control under the three configs, and the cuda value
- [x] The GOTCHAS summary table has the row, and CLAUDE.md's rotation count reads "eighty-eight"
- [x] The record says sanitization behaviour did not change and that it was not replayed to Poppy
- [x] Full test suite passes (`uv run pytest`)

## Edge Cases

| Case | Handling | Story |
|---|---|---|
| Proxy refusing everything for config reasons | `degraded` with closed reasons | US-001 |
| Session reaper stops ticking | `reaper_stalled` after 10 s | US-001 |
| Reaper ticks keep raising | `last_tick_mono` frozen (spec 3) → `reaper_stalled` | US-001 |
| Wall clock jumped forward then back | `registry_clock_regressed` while fresh registrations are `stale` | US-001 |
| Admin socket path too long | Spec 2's `socket_path_too_long`, boot refused | US-001 |
| Admin socket placed beside another egress socket | Boot refused `socket_dirs_shared` | US-001 |
| A token added in `egress/` | Proxy document follows the tuples; API view tolerates it; contract unaffected | US-001, US-003, US-005 |
| API and proxy on different image versions | Extra keys ignored (`ok`); missing keys or `schema_version` change → `schema` | US-001, US-003 |
| SIGTERM with an admin client mid-head | Aborted with spec 2's tracked handles, within 5 s | US-001 |
| Healthcheck against a degraded proxy | Exit 0 (alive); truth in the body | US-002 |
| Healthcheck with a broken overlay | Falls back to the shipped default socket path | US-002 |
| Proxy accepts but never answers, or drips bytes | One 1 s bound on the whole exchange → `timeout` | US-003 |
| Oversized or garbage reply | `oversize`/`malformed`, read capped, never raises into `/health` | US-003 |
| API starts before the proxy | First poll immediate; `egress_proxy_unavailable` until it succeeds | US-003, US-004 |
| Poller error storm | Logged once per state change, counted every time | US-003 |
| ASGITransport tests (no lifespan) | Module-level `unconfigured` default via `_resolved_egress_watch` | US-003 |
| NUL in the env value | Unreachable via `os.environ`; covered by the pure validator | US-003 |
| Last good view said degraded, then proxy died | Only `egress_proxy_unavailable` after 30 s | US-004 |
| Contract bump leaves governance tests red | US-004 does step 6 in full; suite green at story end | US-004 |
| Proxy dies after a good poll | `/metrics.egress.proxy` → `unknown` and zeroed after 30 s | US-005 |
| Unconfigured deployment | `/metrics.egress` zeroed, `configured: false`; `/health` changes only in version and revision | US-004, US-005 |
| API container cannot reach the admin socket in real compose | Spec 5's `api-health` conformance step | spec 5 |

## Out of Scope

- A `/health` field listing the proxy's config, sessions or hosts.
- Per-token refusal counts in the contract (they stay in the internal admin document).
- The API reaching the registry socket.
- Alerting rules.

## Assumptions

- A 10 s poll and a 30 s staleness window are adequate for an optional component.
- `FORAGE_EGRESS_STATUS_SOCKET` is set by compose (spec 5) on the API service only when the egress
  profile is on, with the admin volume mounted and gid 3003 added via `group_add`.
- The names in R2 decisions C, D, F and G exist as stated: spec 2's `CONNECTION_KINDS`,
  `OUTCOME_KEYS`, `REFUSAL_TOKENS`, `BOOT_TOKENS`, `LOG_FORMATS`, `bind_unix_socket`,
  `short_socket_dir`, `EgressServer.add_listener` / `add_started_fields` and
  `tests/egress_helpers.make_server`; spec 3's `registry_protocol.REGISTRY_COUNTER_KEYS` and
  `SessionsStatus` (with `clock_regressed`); spec 1 US-006's `load_proxy_config()` /
  `ProxyConfig.admin_socket_path` / `_CROSS_CHECKS`, and `hosts_label()` and `degraded_reasons()`.

## Technical Considerations

- The API imports `egress.status`, which must stay import-light (asserted in US-001). The reverse is
  never true: `egress/` never imports `retrieval_app`.
- `pipeline/contract.py` is hashed; it moves once here (US-004) and once more when spec 6 closes the
  entry. US-005 deliberately does not move it.
- Real-container proof (the API container's `/health` reading the proxy over the shared volume and gid)
  belongs to spec 5's `api-health` conformance step.

## Related Documentation

- `retrieval_app.py` (`/health` :2990, `CAPABILITY_*` :658–664, `McpMetricsResponse` :1362,
  `MetricsResponse` :1400, `metrics()` :3082, `_mcp_gate_open` :2106, module-level state :2810–2835)
- `pipeline/contract.py` (`DegradedReason` :359, `DEGRADED_*` :384–388)
- `mcp_surface.py:63` (`McpConfigurationError`, the boot-refusal pattern)
- `tests/test_contract_metrics.py` (:134, :140, :401, :1573), `tests/test_contract_errors.py:344`,
  `tests/test_governance_docs.py` (:65–78, :98–101, :286, :448–471, :618, :837–860),
  `tests/test_contract_export.py:13`, `tests/test_dockerfile.py:626`, `tests/conftest.py:75`,
  `tests/test_hermeticity.py:135`, `pyproject.toml:128`
- `contract/GOVERNANCE.md` (:31, :48 "Two semvers", :79–88, :212, rulings (b), (p), (q) at :874);
  `tests/golden/contract_1_10_0.json`; commit `b18be96` (the 1.10.0 bump, the model for US-004)
- `kit_tools/arch/DECISIONS.md` 2026-09-01 "Honest health"

## Implementation Notes

## Refinement Notes

### Research Findings

**Decision:** A background poller, not a probe inside `/health`.
**Rationale:** `/health` must stay fast and always 200 (invariant 5). A probe would tie its latency to
an optional component.

**Decision:** One API degraded reason per failure kind, not a copy of the proxy's reasons.
**Rationale:** Keeps the API's `DegradedReason` set small and stable; the proxy's detail lives in the
status command.

**Decision:** `/metrics.egress` carries totals, not one key per refusal token.
**Rationale:** The repo's metrics sections are hand-written fixed-field models with `extra="forbid"`
(`McpMetricsResponse`). Mirroring the token tuples would make every new egress token a contract change
and could 500 `/metrics` if the tuple grew without the model.
**Alternatives considered:** Per-token mirror plus a parity test and a ruling that each token is a
MINOR — rejected as churn on the contract for internal vocabulary.

**Decision:** Two status models: strict on the proxy side, tolerant on the API side.
**Rationale:** The strict parity check catches drift in the proxy's own vocabulary; the tolerant view
keeps image skew between the API and the proxy from reading as an outage, which would contradict the
"a new token is not a contract change" goal.

**Decision:** US-004 performs the whole bump procedure step 6.
**Rationale:** Measured in a scratch copy: bumping only `CONTRACT_VERSION` and `DegradedReason` turned
six existing tests red (GOVERNANCE current version, the Two-semvers worked example, CLAUDE.md versions,
CLAUDE.md revision prefix, the `DegradedReason` source test, the 1.10.0 entry test). The 1.10.0 bump
(`b18be96`) touched the same set in one commit.

**Decision:** The admin socket has its own exact-match reader.
**Rationale:** Spec 2's proxy parser accepts only absolute-form and authority-form targets and refuses
origin-form `GET /status`, which `curl --unix-socket` sends; its caps and statuses also differ.

### Scope Adjustments

- Round 1: the original US-003 split into US-003 (poller) and US-004 (`/health` + bump); the original
  US-004 split into US-005 (`/metrics`) and US-006 (rotation record).
- Round 2: US-004 absorbs every tested bump edit (CLAUDE.md versions and live prefix, GOVERNANCE text,
  ruling count, the two existing tests); US-006 shrinks to the untested records. US-001 gains the
  `serve` wiring, the final socket cross-check and the `StatusView` model.

### Decisions Made

## Clarifications

### Session 2026-12-28

- **Q:** How should the proxy report its health? **A:** On its own admin socket, and also in the API's
  `/health` and `/metrics` now (contract MINOR 1.11.0).

### Session 2026-12-28 (validate-epic round 1)

- **Contract ordering:** the bump moves to the story that adds `DegradedReason` values (US-004), so no
  story leaves the export and golden tests red.
- **`/metrics` shape:** totals only; per-token detail stays in the internal admin document. Ruling (r)
  says adding an egress token is not a contract change.
- **Staleness:** 30 s after the last good poll, `/health` shows only `egress_proxy_unavailable` (never
  `degraded` from a stale document) and `/metrics.egress.proxy` shows `unknown` with zeroes.
- **Poller mechanics:** immediate first poll; injectable interval and window; one 1 s timeout around the
  whole exchange; 64 KiB response cap; closed causes `unreachable|timeout|oversize|malformed|schema`.
- **Boot refusal:** `EgressStatusConfigurationError("egress_status_socket_invalid")`, value never
  echoed; the variable joins the hermetic cleared lists.
- **Lifespan-free default:** module-level `app.state.egress_watch` read through a resolver helper.
- **Naming:** API-side module is `egress_watch.py` (not `egress_status.py`).
- **Admin socket isolation:** own directory and group (gid 3003, spec 5).
- **GOVERNANCE count:** "Eighteen" → "Nineteen" and `_RULING_MARKERS` owned here (US-004).
- **Not taken:** removing the posture booleans from the admin document (security reviewer). The socket
  is reachable only by gid 3003 in its own volume, and an operator needs the posture there; the browser
  never mounts it (spec 5 asserts the mounts).

### Session 2026-12-28 (validate-epic round 2)

- **Suite green after US-004:** US-004 now does GOVERNANCE step 6 in full, with every touched test and
  doc named at file:line (verified by grep and by the reviewer's scratch bump): `contract_errors`
  DegradedReason set, the 1.10.0 entry test's version pin, GOVERNANCE :31 / Two semvers / :212,
  CLAUDE.md :82/:89/:185–186, `_RULING_MARKERS`, the export twin fixture, SYNOPSIS/AGENT_README/README.
  US-006 keeps only the untested bootstrap-notes heading, GOTCHAS row and rotation count in words.
- **Document keys:** `connections` (`CONNECTION_KINDS`), `outcomes` (`OUTCOME_KEYS`),
  `active: {open, pending}`, `refusals` (`REFUSAL_TOKENS`), `registry` (`REGISTRY_COUNTER_KEYS`),
  `sessions` (`SessionsStatus`). Registry wire reasons never key `refusals`.
- **Image skew:** proxy-side `StatusDocument` stays exact; API-side `StatusView` requires the structure
  and ignores extra keys, so a newer proxy is `ok`, not `schema`.
- **Admin listener wired into `serve`** with tracked handles, `LOG_FORMATS` lines and boot tokens
  `admin_socket_path_invalid` and `socket_dirs_shared` (the final four-socket cross-check lives here).
- **Admin reader:** own exact-match `GET /status` reader; the socket binds with spec 2's
  `bind_unix_socket`. Fixture `short_socket_dir`.
- **`reaper_stalled`:** proxy-internal degraded reason from `SessionsStatus.reaper_age_s` > 10 s.
- **Missing `Content-Length`** on the admin reply → `malformed` (not oversize).
- **NUL env value:** tested through `validate_socket_setting`, a pure function (`os.environ` rejects
  NUL).
- **US-005 golden:** the goldens do not pin `MetricsResponse`, so `contract_1_11_0.json` should not
  change in US-005; the export and its twin do.
- **Ruling reference:** the totals rule is owner ruling 9 (health), not 8.
- **Wheel:** `egress_watch.py` joins `pyproject.toml`'s wheel include list.

### Session 2026-12-28 (validate-epic round 3)

- **Config seam:** `admin_socket_path_from_config(config)` runs in spec 1 US-006's
  `load_proxy_config()` (`ProxyConfig.admin_socket_path`); `check_socket_dirs` is appended to
  `_CROSS_CHECKS` after spec 3's `check_registry_dir`. Errors are `AdminSocketPathInvalid`,
  `SocketDirsShared`, and spec 2's `SocketPathTooLong` for an over-long path. The shipped
  `config.yaml` carries `egress.admin_socket_path`.
- **Wiring:** the admin socket mounts through spec 2's `add_listener`; `egress_started` carries
  `admin=on` (no `admin_started` line). `admin_refuse` reasons are the local
  `egress.admin.ADMIN_REFUSE_REASONS`.
- **Degraded reasons:** exported as `egress.status.PROXY_DEGRADED_REASONS` (spec 6 imports it); adds
  `registry_clock_regressed` from spec 3's `SessionsStatus.clock_regressed`. `REGISTRY_COUNTER_KEYS`
  now comes from `egress.registry_protocol`.
- **US-004 touch list:** `test_degraded_reasons_and_dict_vocabularies_are_documented` (append at the
  end of the Literal), the capabilities description ("Six keys … 1.11.0"), `README.md:349`,
  `mcp-tools.json` + anchor always regenerate, the three degraded-reason doc lists, and ruling (r)
  cites `pipeline/contract.py` and `egress/status.py`.

## Open Questions
