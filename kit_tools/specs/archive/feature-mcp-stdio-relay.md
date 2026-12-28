---
feature: mcp-stdio-relay
status: completed
session_ready: true
depends_on: [mcp-http-surface]
vision_ref: "T4.2 — MCP surface: stdio transport (stdout carries protocol messages only)"
type: epic-child
size: L
epic: forage-mcp-surface
epic_seq: 4
epic_final: false
created: 2026-12-27
updated: 2026-12-28
completed: 2026-12-28
---

# Feature Spec: stdio Relay to `/mcp`

## Overview

Some MCP clients launch servers only as stdio subprocesses. For them, Forage ships a relay: a small
process the client launches. The relay speaks MCP over stdin/stdout to the client and over Streamable
HTTP to a running Forage's `/mcp`. It loads no model and holds no policy. Every call is answered by the
running service, so policy, sanitization, the token and metrics stay in one place (owner topology
ruling).

**How to run it:** `python -m mcp_relay --url http://127.0.0.1:8020/mcp`, either:
- **inside the running Forage container** (the recommended path, works on every platform):
  `docker exec -i <container> python -m mcp_relay --url http://127.0.0.1:8020/mcp`. The exec'd process inherits the container's environment, so the service's own `FORAGE_API_TOKEN` is used and no secret crosses the command line.
  The image entrypoint is `exec "$@"`. Loopback is in the default `allowed_hosts`.
- **from a source checkout** with the `mcp` extra installed.

**Guarantees:**
- The token comes from the `FORAGE_API_TOKEN` environment variable, never from argv.
- stdout carries protocol messages only; everything else goes to stderr.

## Goals

- A stdio-only client can list and call `search` and `retrieve` through the relay, with results
  identical to calling `/mcp` directly.
- stdout carries zero non-protocol bytes across startup, success, upstream failure and shutdown,
  including at interpreter exit.
- The token appears on no command line, in no log line and in no error text, for well-formed and
  malformed token values alike.
- The relay survives an upstream drop and serves later calls once the upstream is back.

## User Stories

### US-001: Relay `tools/list` and `tools/call` from stdio to `/mcp`

**Priority:** P1

**Description:** As a stdio-only MCP client, I want to launch one command and get Forage's tools.

**Independent Test:** Can be fully tested hermetically by running the relay core against an in-process
Forage app with its pipeline patched. The connection is an injected `httpx2.AsyncClient` with
`httpx2.ASGITransport(app)`, and the stdio side is an in-memory stream pair. Stdout purity is tested by
a subprocess harness (US-001 hints). No sockets are opened.

**Implementation Hints:**
- **Module.**
  - Create the new root module `mcp_relay.py` (flat layout, invariant 3). Add it to the Dockerfile's
    enumerated `COPY` lines, which `tests/test_dockerfile.py` guards.
  - Never name a module `mcp.py`.
  - Add it wherever root modules are enumerated: the hatch wheel `include` list in `pyproject.toml`
    and the `tests/test_dockerfile.py` parametrize list of copied modules. (There are no ruff/pyright
    include lists.)
- **Server side:**
  - Use the SDK 2.x low-level `Server` with `on_list_tools` / `on_call_tool` (same API as spec 2), run
    over `mcp.server.stdio.stdio_server()`.
  - Advertise only the `tools` capability.
- **Client side:**
  - Connect with `mcp.client.streamable_http.streamable_http_client(url, http_client=...)` and a
    `ClientSession`.
  - Create the session with **`validate_tool_results` off**, so results pass through unchanged.
  - Forward `tools/list` and `tools/call`: structured content, `isError`, text content and `_meta`
    unchanged. Never filter tools.
  - `tools/list`: forward the client's `cursor` upstream and return the upstream's `nextCursor`
    (Forage serves one page today; don't assume it).
  - `tools/call`: forward a `CallToolResult` as-is. Any other result kind (e.g. an
    `InputRequiredResult`, which Forage's tools never produce) becomes an MCP error with a fixed text.
- **HTTP client.** The relay always passes its own `httpx2.AsyncClient`, built by an injectable factory
  (tests pass an ASGI transport):
  - `trust_env=False`. Measured: with `HTTP_PROXY` set, a loopback request otherwise went to the proxy
    with the bearer token in clear.
  - `timeout=httpx2.Timeout(30.0, read=300.0)`. An injected client otherwise gets httpx2's 5 s
    default, which is too short for `search`. These values match the SDK's own defaults.
  - `follow_redirects=False`. The SDK already refuses cross-origin redirects; keep it explicit.
- **Upstream drops.** Pass `keep_open_on_network_error=True` (measured on 2.4.1).
  - With the default (`False`), one dropped upstream connection kills the transport: the failing call
    raises `CancelledError` and every later call `ConnectionClosedError`.
  - With `True`, the failed call returns an MCP error and later calls succeed once the upstream is
    back.
  - The upstream is stateless, so no reconnect logic of our own is needed.
- **Startup is eager.** Before entering `stdio_server()`, open the upstream session and do one
  `tools/list`. If that fails, write a fixed stderr message (US-002) and exit 2. This gives US-002's
  exit code a meaning, and the client sees a clean process failure instead of a half-started server.
- **Stdout purity: the relay does its own fd-level diversion.** Measured:
  - `stdio_server()`'s own diversion covers only its context, and buffered output still reached the
    real stdout at exit.
  - Passing an explicit stdout to `stdio_server` (round 2) fixes the exit leak but **switches off** its
    fd-1 diversion, so a raw `os.write(1, …)` or a C-level write while serving reached real stdout.

  So, as the very first thing in `main()` (module top-level imports run before it under
  `python -m`; keep them to the standard library and import `mcp`/`httpx2` inside `main()` after
  step 4):
  1. `proto_fd = os.dup(1)`, then `os.dup2(2, 1)`: fd 1 now points at stderr for everything,
     Python-level, raw `os.write(1)` and C-level alike.
  2. `sys.stdout = sys.stderr`.
  3. Build the protocol stream from `proto_fd`: `io.TextIOWrapper(os.fdopen(proto_fd, "wb"),
     encoding="utf-8", newline="\n", write_through=True)`, wrapped with `anyio.wrap_file`, and pass it
     to `stdio_server(stdout=...)`. Do the same for stdin (`sys.stdin.buffer`, UTF-8).
  4. Configure logging to stderr only, with the US-002 filter installed, **before** argparse runs and
     before `mcp`/`httpx2` are imported, so no record reaches `logging.lastResort` unfiltered.
- **Stdout test (subprocess harness).** In-process tests can't exercise fd diversion: pytest capture
  replaces `sys.stdout`, and explicit streams skip the diversion. Add a harness in `tests/` that a test
  runs as a subprocess. The harness:
  - builds a minimal Forage app with the pipeline patched, and an upstream tool handler that
    deliberately writes to stdout three ways: `print()`, `sys.stdout.buffer.write`, and
    `os.write(1, …)`;
  - enters the app's lifespan itself (`async with app.router.lifespan_context(app)`), because
    `ASGITransport` does not run it, so the gate-open MCP sub-app exists;
  - runs `mcp_relay.main()` with an injected ASGI-transport client factory (no sockets);
  - is driven **interactively**: the test writes one request, reads its response line, checks it, then
    sends the next (initialize → tools/list → tools/call), and only then closes stdin. Round 2
    measured that batch-feeding stdin and closing it can pass every purity check without anything being
    forwarded, so the test also asserts the `tools/list` names and the `tools/call` structured result
    equal the expected values. Run the subprocess with `LC_ALL=C` / `PYTHONIOENCODING` unset and a
    non-ASCII string in the patched result, to prove the UTF-8 protocol stream (round 2 measured a crash
    under a non-UTF-8 locale without it).

  Assert that every stdout line parses as a JSON-RPC message, that the stray print appears on stderr,
  and that the exit code is 0.
- **URL rules.** `--url` is required.
  - It must be `http://` or `https://` with a host.
  - Refuse userinfo (`user:pass@`), a query string and a fragment, each with a fixed message: the SDK
    logs the full request URL.
  - Library logs are not trusted to be clean (US-002 logging rule).
- **`Host` must be allowlisted.** The relay sends the URL's host as `Host`, so the server's
  `mcp.allowed_hosts` must include it (spec 2). The 421 message says so (US-002).

**Acceptance Criteria:**
- [x] `python -m mcp_relay --url <u>` lists exactly the upstream's tools and forwards calls. Results
      (structured content, `isError`, text content) equal a direct `/mcp` call for the same arguments
      (test)
- [x] An upstream tool error (`isError: true`) passes through unchanged (test)
- [x] After a simulated upstream network error, the failed call returns an MCP error, and the next call
      succeeds without restarting the relay (test)
- [x] The subprocess harness test shows:
  - [x] every stdout line is a JSON-RPC message, including after stray writes via `print`,
        `sys.stdout.buffer` and `os.write(1)`, and at exit
  - [x] the stray output lands on stderr
  - [x] closing stdin exits 0
- [x] The HTTP client the relay builds has `trust_env=False`, a 30 s / 300 s-read timeout and no
      redirect following (test)
- [x] A `--url` with userinfo, a query string or a fragment is refused with a fixed message that does
      not echo it (test)
- [x] `mcp_relay.py` is in the Dockerfile `COPY` list, and `tests/test_dockerfile.py` asserts it
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-002: Carry the token safely and fail loudly on the upstream

**Priority:** P1

**Description:** As an operator with `FORAGE_API_TOKEN` set, I want the relay to authenticate without the
token ever appearing in a process listing, a log or an error, and to tell me clearly when the upstream
refuses or is down.

**Independent Test:** Can be fully tested hermetically, with:
- the token set, unset, blank, too short and malformed (interior newline, NUL, non-ASCII);
- the upstream returning 401, 421, 403, 404 (gate closed), 413, a 5xx, and connection refused.

**Implementation Hints:**
- **Token rule.** Read `FORAGE_API_TOKEN` once from the environment and apply the server's **whole**
  token rule (`_resolve_api_token_digest` in `retrieval_app.py` ~line 335):
  - strip only space, tab and newline;
  - a blank value counts as absent;
  - every character must be printable ASCII `!`..`~`;
  - at least 32 bytes.
- **Why the whole rule.** Measured: a token with an interior newline or NUL makes httpx raise
  `LocalProtocolError: Illegal header value b'Bearer <token>'`, with the full token in it. A non-ASCII
  token raises an error that quotes a character from it. The shape check must run **before** any
  request, refusing with a fixed message and exit 2.
- **Copy the rule.** Do not import `retrieval_app` (it would load the whole service). Copy the rule into
  `mcp_relay.py` and add a parity test that runs a table of inputs through both functions and asserts
  the same accept/refuse verdicts.
- **Sending it.** Send `Authorization: Bearer <token>`. There is **no** `--token` argument; a test
  asserts the argparse parser has none.
- **Upstream status.** The SDK hides it: 401, 403, 421 and 500 all surface as the same
  `MCPError(-32603)` inside nested `ExceptionGroup`s (measured).
  - Capture the status with an httpx2 **response event hook** on the relay's client. The hook stores
    **only a non-2xx integer status** (never headers, URL or body) in a single relay slot; a 2xx
    leaves it unset. Neither hook may read `request.content` (requests stream; it raises).
  - **Reset the slot before every forwarded request** with an httpx2 **request** event hook (it fires
    on every hop, measured), plus a reset at the start of each call, so a stale status
    from an earlier failure can never label a later one (round 2 measured a refused connection
    reported as "Forage error" after an earlier 5xx).
  - Classify a failure in this order: (1) a **connect** failure (httpx2 `ConnectError` /
    `ConnectTimeout` found in the exception chain or group) → "not reachable", regardless of the slot;
    (2) the slot's status, if set; (3) any other transport failure, including the SDK's
    `ConnectionClosedError` / `-32000`, which round 3 measured also wraps `ReadTimeout`,
    `RemoteProtocolError`, `ReadError`, `PoolTimeout` and a mid-stream cut → "connection to Forage
    lost or timed out"; (4) otherwise (e.g. a malformed 2xx body) → a generic fixed "upstream error".
  - **Both relay handlers (`list_tools`, `call_tool`) and the startup probe catch every exception**
    and raise or return only the fixed text above. The SDK's `MCPError` message can embed upstream
    bytes (measured: `input_value=b'<html>…'`), and the low-level `Server` sends a raised `MCPError`
    message to the client verbatim. `main()` also catches everything around the server run, so an
    `ExceptionGroup` traceback never reaches stderr.
  - The SDK may follow a same-origin redirect loop, recording many statuses; the slot keeps the last
    one, which is fine because the message is fixed text.
  - Concurrent calls share the slot. A concurrent failure may be labelled with another call's status;
    that is acceptable because every label is fixed text with no caller or upstream bytes (round 3
    could not reproduce cross-labelling in 100 concurrent trials). Record this in Decisions Made.
- **Fixed stderr messages.** Each names the cause, never the token, a header or a response body:
  - 401: token missing or wrong.
  - 421: the relay's host is not in `mcp.allowed_hosts`; name the config key.
  - 403: origin refused.
  - 404: MCP is disabled; set `FORAGE_MCP_ENABLED=1`.
  - 413: request too large.
  - 5xx: Forage error.
  - Any other non-2xx status (3xx, 400, 405, 406, 429, …): "unexpected upstream status <code>", with
    the integer code only.
  - Connect failure: Forage not reachable at the configured URL. Name the URL's scheme, host and port
    only.
  - Other transport failure: connection to Forage lost or timed out.
  - Anything else (including a malformed 2xx body): upstream error.
- **When a failure happens.** During eager startup (US-001), the relay exits 2. During a call, it
  returns an MCP error to the client carrying the same fixed text, and keeps running.
- **Token over plain http.** Plain `http://` to a non-loopback host with a token set logs one stderr
  WARNING: the token crosses the network in clear, Forage has no TLS, and the private network is the
  control.
  - Loopback means `localhost`, `127.0.0.0/8` and `::1`.
  - Do not refuse: compose service names such as `http://forage:8020/mcp` are a supported deployment.
- **Logging.** Logs go to stderr only (US-001) and must never carry upstream or caller bytes. Library
  loggers are not clean even at WARNING: round 2 measured the `mcp` logger writing ERROR records that
  quote a malformed upstream body and a redirect `Location`, and httpx2's transport logger
  (`httpcore2`) logging response headers at DEBUG. So the relay's single stderr handler carries a
  filter: records from the `mcp`, `httpx2`, `httpx`, `httpcore2` and `httpcore` logger trees are
  rewritten to a fixed line `upstream_library_log level=<LEVEL> logger=<name>`, dropping the message
  and arguments **and clearing `exc_info`, `exc_text` and `stack_info`** (the mcp client calls
  `logger.exception`; round 3 measured the traceback still printing the original text). The filter
  sits on the handler, so child loggers are covered (measured). The relay's own log lines use a closed
  vocabulary.
- **argparse.** Override the parser's `error()` so a bad argument prints a fixed usage line and exits 2
  without echoing the offending value (argparse otherwise prints e.g. an unknown `--token SECRET`).

**Acceptance Criteria:**
- [x] The token is read from the environment only; the parser has no token argument (test)
- [x] The relay's token rule matches the server's on a shared table of inputs: blank, short, interior
      newline, NUL, non-ASCII, valid (parity test)
- [x] A malformed token exits 2 with a fixed message before any request is made. A sentinel token
      appears in no stderr, log or exception output (test)
- [x] With a valid token set, upstream requests carry `Authorization: Bearer …`; with it unset or blank,
      none do (test)
- [x] Each upstream outcome produces its fixed stderr/MCP-error message: 401, 421, 403, 404, 413, 5xx,
      another status (e.g. 429) and connection refusal. Startup failures exit 2 (tests)
- [x] A connection refusal after an earlier 5xx and after an earlier 401 is still reported as "not
      reachable" (stale-status test)
- [x] A read timeout and a mid-response disconnect against a live upstream are reported as "lost or
      timed out", not "not reachable"; a malformed 200 body is reported as "upstream error" (tests)
- [x] An upstream body carrying a sentinel that makes the SDK raise `MCPError` produces a client-visible
      MCP error and stderr with no sentinel, including with an `exc_info` log record emitted (test)
- [x] An upstream that returns a malformed body or echoes a sentinel in a response header produces no
      stderr line containing the sentinel, with the root logger at DEBUG (test)
- [x] An unknown argument such as `--token <sentinel>` exits 2 without printing the sentinel (test)
- [x] With a valid sentinel token, no captured stderr, log or MCP error text contains it in any of the
      failure cases above (test)
- [x] `http://` to a non-loopback host with a token logs the WARNING once; `127.0.0.1`, `localhost`
      and `[::1]` do not (test)
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

## Edge Cases

- **Client closes stdin:** the relay exits 0 and closes the upstream session (US-001, harness test).
- **Upstream restarts mid-session:** the failed call returns an MCP error, and the next call succeeds
  (`keep_open_on_network_error=True`) (US-001, US-002).
- **Upstream lists a tool the relay doesn't know:** forwarded as-is; the relay never filters (US-001).
- **Very large tool result:** passed through without re-encoding or result validation; no relay-side
  cap beyond the SDK's (US-001).
- **`HTTP_PROXY` set in the client's environment:** ignored (`trust_env=False`) (US-001).

## Out of Scope

- Running the pipeline locally (the relay never loads a model)
- A PyPI package or `uvx` entry point (the project is not published to PyPI)
- TLS termination and OAuth

## Assumptions

- Assumes a running, reachable Forage with `FORAGE_MCP_ENABLED=1` (spec 2).
- Assumes the SDK's `streamable_http_client(http_client=..., keep_open_on_network_error=...)` and
  `stdio_server` keep their 2.4.x shape. The validation round prototyped both.

## Technical Considerations

- Invariant 6 (never log a credential-bearing value) applies to the token and to URLs. The relay
  refuses userinfo and query strings, and keeps the SDK/httpx loggers at WARNING.
- The SDK client takes an `httpx2` client. `httpx2` is a separate package from `httpx` and is already
  in the lock.

## Related Documentation

- `docs/mcp.md` and its client config examples (spec 5)

## Implementation Notes

- US-002: the status slot (`UpstreamStatus`) is shared by concurrent calls, so a concurrent failure may be
  labelled with another call's status. Accepted: every label is fixed text with no caller or upstream bytes.
- US-002: `Upstream` (URL + slot + `describe()`) is passed to both `open_upstream` and `build_relay_server`;
  `describe()` walks `__cause__`/`__context__`/group members. A real connect failure keeps `httpx2.ConnectError`
  in that chain (measured), which is what lets "not reachable" beat a stale slot.
- US-002: `os.environ` cannot hold a NUL, so the parity test swaps in a dict; a NUL token is only reachable in-process.
- US-002: with the socket guard on, "live upstream" read-timeout/mid-stream cases are scripted transports
  around the real app; the one real refusal is a subprocess against a closed port.

## Refinement Notes

### Research Findings

**Decision:** A protocol relay to `/mcp` rather than a translation to the HTTP routes.
**Rationale:** One tool definition (spec 2) and one schema (spec 3). The relay forwards messages it does
not need to understand.
**Alternatives considered:** A relay that calls `/search` and `/retrieve`. Rejected because it would
duplicate the tool layer (owner topology ruling).

**Findings (validation round 1, all measured on mcp 2.4.1):**
- The SDK hides the HTTP status, so a response hook is needed.
- The default transport dies on a network error, so `keep_open_on_network_error=True` is needed.
- The stdout diversion leaks buffered output at exit, so `sys.stdout` is redirected to stderr and the
  real stdout is passed explicitly.
- Malformed tokens leak through httpx header errors, so the full shape check runs first.
- `HTTP_PROXY` sends the token to a proxy, so `trust_env=False`.
- `docker run --network host` doesn't reach the host on Docker Desktop, so `docker exec -i` is the
  primary path.

### Scope Adjustments

- 2026-12-27 validation round 1: every finding above folded into US-001/US-002.

### Decisions Made

- The token variable name on the relay side is `FORAGE_API_TOKEN`: the same secret under the same name.
  A relay run inside the Forage container via `docker exec` inherits the service's token with no
  extra setting.

## Clarifications

### Session 2026-12-27

- Q: Topology? → A: stdio is a thin relay to `/mcp` (owner).

## Open Questions

- [ ] None blocking.
