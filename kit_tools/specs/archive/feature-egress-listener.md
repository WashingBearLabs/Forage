---
feature: egress-listener
status: completed
session_ready: true
depends_on: [egress-policy]
vision_ref: "T4.3 — Egress proxy: the forward proxy listener (CONNECT and plain HTTP), bounds, closed log vocabulary"
type: epic-child
size: L
epic: forage-egress-proxy
epic_seq: 2
epic_final: false
created: 2026-12-28
updated: 2026-12-31
completed: 2026-12-31
---

# Feature Spec: Egress Listener — the Forward Proxy Process

## Overview

The proxy process: `python -m egress serve`.
- It listens on a **unix socket**. Topology B: the browser side has no network interface and reaches
  the proxy through a relay, which T4.4 ships.
- It parses HTTP/1.1 proxy requests within fixed bounds.
- For `CONNECT host:port` it decides, dials the pinned address, then tunnels bytes; for absolute-form
  `http://` requests it forwards exactly one strictly framed request.
- It refuses everything else with a closed token.
- A second, **background** listener refuses everything, as the spike found necessary for
  credential-carrying clients.

Every destination check is spec 1's `decide()`, which returns `Allowed(host, pin)` or `Refused`.
Session authentication is a seam defined here (`egress/auth.py`) and spec 3 fills it. Until then
`serve` wires a refuse-all authenticator (`no_session`), so the proxy is never open without sessions.

This spec owns the modules the sibling specs extend or reuse (names fixed by the epic's round-2
interface contract):

| Module / name | Story | Used by |
|---|---|---|
| `egress/tokens.py`: `REFUSAL_TOKENS`, `OUTCOME_KEYS`, `BOOT_TOKENS`, `TOKEN_DELIVERY`, `TOKEN_STATUSES` | US-001 | spec 3 (adds `session_closed`, `session_busy`), spec 4, spec 6 |
| `egress/logs.py`: `LOG_FORMATS`, `configure_logging()`, hooks | US-001 | spec 3 and spec 4 add formats in place; spec 6 documents it |
| `egress/metrics.py`: `EgressMetrics`, `CONNECTION_KINDS` | US-001 | spec 4's status document |
| `egress/sockets.py`: `bind_unix_socket(path, mode=0o660)`, `unlink_socket(path)` | US-004 | spec 3 (registry socket), spec 4 (admin socket) |
| `tests/conftest.py`: `short_socket_dir` fixture | US-004 | specs 3, 4, 5 |
| `egress/auth.py`: `Refusal`, `ConnectionHandle`, `SessionContext`, `Authenticator` | US-005 | spec 3 |

## Goals

- Every connection is either attributed and decided by `decide()`, or refused with a closed token. No
  path dials upstream without an `Allowed` result, and the dial receives only `Allowed.pin`.
- The spike's bounds are the shipped defaults, operator-tunable within fixed floors and ceilings (table
  in US-002).
- No output from the proxy process — any logger (including `asyncio` and the root logger) and the
  interpreter's own stderr writers (`sys.excepthook`, `threading.excepthook`, `sys.unraisablehook`) —
  contains a URL path, a query, a header value, a credential or exception text.
- A download completes byte-for-byte to a slow reader; only refusals, limits, revoke and shutdown
  abort a connection.
- The spike's shortcuts are fixed:
  - one idle clock per tunnel with per-direction byte caps (the spike shared one byte counter);
  - a semaphore, not a counter, for the connection cap, and a separate pre-authentication limit;
  - no raw CONNECT without a TLS record check except on port 80;
  - strict plain-HTTP body framing and no upstream half-close (no request smuggling, no dropped
    responses);
  - no dead port-per-session code.

## Token delivery

Where each token is observable. This table is normative; `egress/tokens.py` carries it as data. A
token may have **more than one** delivery (for example `internal_error` before and after a status line;
spec 3's `session_closed` on a new connection and on an abort).

| Delivery | Tokens | Client sees | Log + counter |
|---|---|---|---|
| **Pre-response** (refusal status line) | `bad_request` (400), `use_connect` (400), `request_too_large` (414 request line / 431 head), `header_timeout` (408), `busy` (503), `background` (403), `no_session` (403, or 407 with challenge), every spec 1 decision token (403, except `dns_timeout` 504 and `internal_error` 500), `connect_timeout` (504), `connect_failed` (502), `internal_error` (500); spec 3 adds `session_closed` (403) and `session_busy` (503) | status + one `X-Egress-Refused` header, empty body | `refuse reason=<token> [session=<id>]` (or `challenge`), counter |
| **Post-response** (tunnel or response already started) | `not_tls`, `byte_cap`, `idle_timeout`, `lifetime_exceeded`, `slow_reader`, `bad_request` (chunked error or a trailing client byte after the body), `internal_error`; spec 3 adds `session_closed` (abort on revoke) | the connection closes; no header is possible | `close reason=<token> session=<id> kind=<connect\|plain>`, counter |
| **Outcome** (not a refusal) | `client_gone`, `upstream_gone` | — | `close reason=<token> session=<id> kind=…` (none for an EOF before any byte), `outcomes.<key>` |
| **Boot** (process refuses to start or to serve) | `socket_path_occupied`, `socket_path_not_absolute`, `socket_path_too_long`, `socket_paths_equal`, `bounds_out_of_range`, plus spec 1's `PROXY_CONFIG_TOKENS` (every `EgressConfigError` token, the overlay tokens, `config_missing`, `config_unreadable`) | exit code 2 | `egress_refused_boot reason=<token>` |

Status rules for sessions (spec 3 fills them, the listener sends them): header absent → 407
`no_session` with `Proxy-Authenticate`; header present but bad or unknown → 403 `no_session`;
revoked or expired session on a new connection → 403 `session_closed`; per-session cap → 503
`session_busy`; a denied host → 403 `denied_host`. There is no `session_denied` token.

## User Stories

### US-001: The closed token set, refusal responses, counters and process logging

**Priority:** P1

**Description:** As an operator, I want one closed registry of every token, counter key and log
format, one refusal-response builder, and a process-wide logging setup that rewrites anything foreign,
so no later story can leak browsing content or exception text.

**Independent Test:** Can be fully tested without sockets: build refusal responses for every token,
drive records through the configured logging (including a record from the `asyncio` logger carrying a
sentinel exception), call the loop exception handler and the three interpreter hooks with
sentinel-laden inputs, and record into `EgressMetrics`; delivers the vocabulary every later story uses.

**Implementation Hints:**
- **`egress/tokens.py`** is the **single registry** later specs extend in place:
  - `RefusalToken = Literal[...]` and `REFUSAL_TOKENS: tuple[str, ...]` = spec 1's `REFUSE_REASONS`
    (imported from `egress/types.py`, never copied) ∪ the listener tokens in the table above. Spec 3
    appends `session_closed` and `session_busy` here. Registry wire tokens (`REGISTRY_REASONS`,
    `CLIENT_REASONS`) stay in spec 3's `egress/registry_protocol.py`; they are not proxy refusal
    tokens.
  - `OUTCOME_KEYS = ("client_gone", "upstream_gone")`.
  - `BOOT_TOKENS: tuple[str, ...]` = the boot row above ∪ spec 1's `PROXY_CONFIG_TOKENS` (spec 1
    US-006, imported, never copied). Spec 4 appends its admin boot token. A test asserts
    `set(PROXY_CONFIG_TOKENS) <= set(BOOT_TOKENS)`.
  - `Delivery = Literal["pre_response", "post_response", "outcome", "boot"]`;
    `TOKEN_DELIVERY: Mapping[str, frozenset[Delivery]]`.
  - `TOKEN_STATUSES: Mapping[str, frozenset[int]]` for every token whose delivery includes
    `pre_response` — the per-token statuses in the table (`request_too_large` → {414, 431},
    `no_session` → {403, 407}, spec 1 decision tokens → {403} except `dns_timeout` {504} and
    `internal_error` {500}).
- **`egress/responses.py`** `refusal_response(token, status, *, challenge=False) -> bytes`: status
  line, `X-Egress-Refused: <token>`, `Content-Length: 0`, `Connection: close`, and only when
  `challenge` is true `Proxy-Authenticate: Basic realm="forage-egress"`. No body, no echo. Raises
  `ValueError` for a token not in `REFUSAL_TOKENS` or a status not in `TOKEN_STATUSES[token]`. Port
  `proxy.py:475` and `_STATUS` (:127).
- **`egress/metrics.py`** `EgressMetrics`, closed keys only, in the style of
  `retrieval_app.McpMetrics` (:1830). Created here so US-005–US-009 can count from their first commit.
  Keys **derive from `egress/tokens.py`**, so spec 3's added tokens are covered automatically:
  - `CONNECTION_KINDS = ("connect", "plain", "background")` → `connections: {kind: int}`;
  - `refusals: {every token in REFUSAL_TOKENS: int}` (post-response closes count here too);
  - `outcomes: {OUTCOME_KEYS: int}`;
  - `bytes: {upstream, downstream}`;
  - `active: {open, pending}` (gauges: authenticated connections; pre-auth plus background).
  A recorder for an unknown key is a no-op and is itself counted as `refusals.internal_error`.
  `snapshot()` returns plain dicts. Spec 4 mirrors totals only; it does not build a per-token
  contract model.
- **`egress/logs.py`**, in the style of `mcp_relay.LibraryLogFilter` / `configure_logging`
  (`mcp_relay.py:102-146`):
  - `LOGGER = "egress"`; one root `StreamHandler(sys.stderr)` with a filter that rewrites any record
    whose logger is not in the `egress` tree to `foreign_log level=<LEVEL> logger=<name>` and clears
    `args`, `exc_info`, `exc_text`, `stack_info`. The same filter also clears `exc_info`, `exc_text`
    and `stack_info` on `egress.*` records (round 3): a stray `logger.exception(...)` in `egress/`
    would otherwise print a traceback carrying exception text. `logging.captureWarnings(True)`. Root
    level INFO.
  - **Logging's own error path** (round 3): the handler is a `StreamHandler` subclass whose
    `handleError(record)` writes the fixed line `internal_error type=logging` and never the record,
    and `configure_logging()` sets `logging.raiseExceptions = False`. The stock `handleError` prints
    the record's message and arguments to stderr when formatting fails.
  - **`configure_logging()` is idempotent**: a second call leaves exactly one root handler and one
    filter, and re-installs nothing twice. A test fixture `restore_logging` (in `tests/conftest.py`,
    added here) snapshots root handlers, level, `logging.raiseExceptions`, the three interpreter hooks
    and `warnings.showwarning`, and restores them after each test that calls `configure_logging()`.
  - `LOG_FORMATS: tuple[str, ...]` — every permitted format prefix: `egress_started —`,
    `egress_stopped`, `egress_refused_boot reason=`, `allow session=`, `refuse reason=`, `close reason=`,
    `challenge`, `internal_error type=` and `foreign_log level=`. (The former spec 1
    `egress_decide_internal_error —` prefix is removed: `decide` logs nothing, and a
    `Refused("internal_error", exc_type=…)` is logged by the listener as `internal_error
    type=<exc_type>` and counted under `refusals.internal_error`, US-007.) Spec 3 and spec 4 append
    their prefixes in place; the US-009 scan and spec 6's docs read this tuple.
  - `install_loop_exception_handler(loop, on_error)`: logs only `internal_error type=<ExcType>` (type
    from `context.get("exception")`, else `none`), calls `on_error()`, and never forwards
    `context["message"]` or the exception text. Copy `mcp_relay._error_type`'s unwrapping logic (do
    not import `mcp_relay`).
  - `install_process_hooks(on_error)`: replaces `sys.excepthook`, `threading.excepthook` and
    `sys.unraisablehook` with functions that log only `internal_error type=<ExcType>` and call
    `on_error()`. `configure_logging()` calls it.
- The `url_validator` logger needs no special level: the filter rewrites its records (outside the
  `egress` tree).

**Acceptance Criteria:**
- [x] `refusal_response` for every pre-response token and each of its allowed statuses yields an empty
      body, `Connection: close` and exactly one `X-Egress-Refused` header whose value is that token;
      `Proxy-Authenticate` appears only with `challenge=True`; an unknown token or a status outside
      `TOKEN_STATUSES[token]` raises `ValueError`
- [x] `REFUSAL_TOKENS ⊇ REFUSE_REASONS`; every token in `REFUSAL_TOKENS ∪ OUTCOME_KEYS ∪ BOOT_TOKENS`
      has a non-empty `TOKEN_DELIVERY` set; every token whose set contains `pre_response` has a
      non-empty `TOKEN_STATUSES` set; `internal_error` has both `pre_response` and `post_response`
- [x] After `configure_logging()`, a record from the `asyncio` logger with `exc_info` set to
      `ValueError("<sentinel>")` renders as `foreign_log level=ERROR logger=asyncio` with no sentinel
      and no traceback (the root logger's handler output is captured, not just `egress.*`); an
      `egress.test` record logged with `exc_info=ValueError("<sentinel>")` renders its message line
      with no traceback and no sentinel
- [x] A record whose formatting raises (`logger.info("allow session=%s", "a", "extra-<sentinel>")`)
      produces `internal_error type=logging` on the captured stream and no sentinel; after
      `configure_logging()`, `logging.raiseExceptions is False`
- [x] Calling `configure_logging()` twice leaves one root handler; `restore_logging` returns the
      handlers, level, hooks and `raiseExceptions` to their prior values
- [x] `LOG_FORMATS` contains no `egress_decide_internal_error` prefix, and
      `set(PROXY_CONFIG_TOKENS) <= set(BOOT_TOKENS)`
- [x] The loop exception handler, given a context whose `message` and `exception` carry a sentinel,
      logs exactly `internal_error type=ValueError` and calls `on_error` once
- [x] Each of `sys.excepthook`, `threading.excepthook` (an exception in a thread) and
      `sys.unraisablehook` (an exception in `__del__`), triggered with a sentinel message in a
      subprocess, writes exactly one `internal_error type=<Exc>` line to stderr and no sentinel
- [x] `EgressMetrics` key sets equal `CONNECTION_KINDS`, `REFUSAL_TOKENS`, `OUTCOME_KEYS`,
      `{upstream, downstream}` and `{open, pending}`; recording an unknown key changes only
      `refusals.internal_error`
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` reports 0 errors

---

### US-002: Listener config keys and the `egress` CLI shell

**Priority:** P1

**Description:** As an operator, I want the socket paths and every bound read as flat `egress.*` keys
and checked at boot, and a `python -m egress` CLI that never echoes my arguments, so a bad setting
refuses to start with a closed token.

**Independent Test:** Can be fully tested by parsing config mappings and invoking the CLI in a
subprocess with bad arguments; delivers validated `ListenerConfig` and `Bounds` objects and the CLI
entry point.

**Implementation Hints:**
- **Config keys** are **direct leaves of `egress:`** (no nested block: `merge_config_overlay` replaces a
  nested block whole, and `_SAFE_KEY` in `pipeline/config_overlay.py:41` allows only `block.leaf`):
  - `egress.socket_path: /run/forage/egress/proxy.sock`;
  - `egress.background_socket_path: /run/forage/egress/background.sock`;
  - one `egress.<bound>` key per row of the bounds table below (for example `egress.header_timeout`,
    `egress.max_connections`), each optional, defaulting per the table.
  Each key joins `KNOWN_CONFIG_KEYS`, gets its security classification, a row in docs/configuration.md's
  `### The \`egress:\` block` table (`| Key | Default | Allowed range | Purpose |`) and a shipped value
  in `config.yaml`, all in this story, so `tests/test_contract_metrics.py`'s guards stay green. The new
  tokens (`bounds_out_of_range`, `socket_path_*`) are added to spec 1's closed `EGRESS_CONFIG_TOKENS`
  in place. An unknown `egress.*` leaf is spec 1's `egress_unknown_key`.
- **Parser plug-in.** `egress/listener_config.py` `parse_listener_config(config) ->
  tuple[ListenerConfig, Bounds]` takes the whole merged mapping (parameter named `config`, literal key
  reads) and raises only `EgressConfigError` subclasses (`BoundsOutOfRange`, `SocketPathNotAbsolute`,
  `SocketPathTooLong`, `SocketPathsEqual`; each token added to `EGRESS_CONFIG_TOKENS` in place). This
  story adds its call to spec 1 US-006's `_parse_sections` and the `listener` and `bounds` fields to
  `ProxyConfig` (defaults: the shipped values). `serve` calls `load_proxy_config()` once and reads
  `cfg.egress`, `cfg.listener`, `cfg.bounds`; it never computes a config path or reads the merged
  mapping itself. Any `EgressConfigError` from the loader is a boot refusal (`egress_refused_boot
  reason=<str(exc)>`, exit 2).
- **`Bounds`** (frozen dataclass) in `egress/bounds.py`. The dataclass itself is **unvalidated**;
  floors and ceilings are enforced only by `parse_listener_config`. Tests therefore construct
  `Bounds(idle_timeout=0.2, …)` directly with sub-floor values for fast timing tests — no test flag in
  `egress/`.

  | Bound (`egress.<name>`) | Default | Floor | Ceiling | Used by |
  |---|---|---|---|---|
  | `max_request_line` (bytes) | 8192 | 1024 | 65536 | US-003 |
  | `max_header_bytes` (bytes) | 32768 | 4096 | 262144 | US-003, US-008 trailers |
  | `max_header_lines` | 100 | 16 | 1000 | US-003 |
  | `header_timeout` (s) | 10 | 1 | 60 | US-003 |
  | `first_byte_timeout` (s) | 10 | 1 | 60 | US-007 TLS record wait |
  | `connect_timeout` (s) | 10 | 1 | 60 | US-007, US-008 |
  | `idle_timeout` (s) | 60 | 5 | 3600 | US-006 |
  | `max_lifetime` (s) | 600 | 10 | 86400 | US-006 |
  | `max_tunnel_bytes` (per direction) | 64 MiB | 1 MiB | 4 GiB | US-006 |
  | `max_connections` (authenticated) | 256 | 1 | 4096 | US-009 |
  | `max_pending` (pre-auth + background) | 64 | 1 | 1024 | US-009 |

  Out of range or non-int (`bool` is not an int) → `bounds_out_of_range`. The value is never echoed.
- **Socket path checks** (boot tokens): not absolute → `socket_path_not_absolute`;
  `len(os.fsencode(path)) >= 104` → `socket_path_too_long` (macOS `sun_path` limit, so the image and
  dev machines agree); the two paths equal → `socket_paths_equal`. Spec 4 adds the final cross-check
  over the proxy, background, registry and admin paths once all four exist.
- **`egress/__main__.py`**: argparse CLI with subcommand `serve` (spec 4 adds `status`; spec 5 adds
  `keygen`). Argument errors print a fixed usage line and never echo the argument (same rule as
  `mcp_relay._RelayArgumentParser`). A boot refusal logs `egress_refused_boot reason=<token>` and exits
  2.
- **Never imports** `retrieval_app`, `torch`, `transformers` or `mcp`. Extend spec 1's subprocess
  import test to cover `python -m egress serve --help`.

**Acceptance Criteria:**
- [x] Each bound is accepted at its floor and ceiling and refused one unit below the floor and one unit
      above the ceiling with `bounds_out_of_range`; omitted bounds take the table defaults; `True` for an
      int bound is refused
- [x] A `FORAGE_CONFIG_OVERLAY` that sets only `egress.idle_timeout` leaves every other bound at its
      shipped value (flat-key merge)
- [x] A relative socket path, a path of 104 encoded bytes and two equal paths each refuse boot with
      their token, exit code 2 and one `egress_refused_boot` line that does not contain the path
- [x] `python -m egress serve --bogus <sentinel>` prints the fixed usage line, exits non-zero and never
      prints the sentinel
- [x] A subprocess test shows that `python -m egress serve --help` imports none of `retrieval_app`,
      `torch`, `transformers` or `mcp`
- [x] `tests/test_contract_metrics.py` passes with every new key in `KNOWN_CONFIG_KEYS`, documented,
      classified and shipped
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` reports 0 errors

---

### US-003: Parse proxy requests within bounds

**Priority:** P1

**Description:** As the proxy, I want to read a request line and headers only up to fixed limits and
refuse anything malformed or oversized with a closed status and token.

**Independent Test:** Can be fully tested by feeding byte sequences to the parser over an in-memory
`asyncio.StreamReader`; delivers a `ProxyRequest` (method, raw host, port, form, headers, framing) or a
refusal.

**Implementation Hints:**
- **Module** `egress/request.py`. Port and tighten `_read_request_line` (`proxy.py:592`),
  `_read_headers` (:610), `split_authority` (:371) and `parse_absolute_form` (:401). The whole head is
  read under one `asyncio.timeout(bounds.header_timeout)`.
- **Reader limit.** The server creates every client `StreamReader` with an explicit
  `limit = max(bounds.max_request_line, bounds.max_header_bytes) + 2`; the parser additionally checks
  each line's length itself. `asyncio.LimitOverrunError` or `ValueError` from `readuntil` maps to 414
  (request line) / 431 (header) `request_too_large` — measured: the default 65536 limit raises
  `LimitOverrunError` at 65540 bytes, which would otherwise escape as `internal_error`.
- **Grammar.**
  - Exactly `METHOD SP target SP HTTP/1.0|1.1 CRLF`; method is an RFC 9110 token.
  - `CONNECT` takes an authority-form target only (`host:port`, IPv6 in brackets, port required,
    1–65535).
  - Any other method takes an absolute-form `http://` URL only. An `https://` absolute form gets
    400 `use_connect`; origin-form gets 400 `bad_request`.
  - **Line endings** (round 3): every line of the head ends in CRLF. A bare LF (an `\n` not preceded
    by `\r`) anywhere in the request line or a header line → 400 `bad_request`; so does a bare CR.
  - Header names must match the RFC 9110 `token` grammar; header lines: no obs-fold, no whitespace
    before the colon. Header **values** contain only HTAB, SP, `0x21`–`0x7E` and `0x80`–`0xFF`
    (RFC 9110 `field-content`): any other control byte (`0x00`–`0x08`, `0x0A`–`0x1F`, `0x7F`) → 400
    `bad_request`.
  - **Numbers are ASCII-regex parsed, never by bare `int()`** (round 3: `int()` accepts `"1_0"`,
    surrounding whitespace and non-ASCII digits such as `"١٠"`). The port is
    `re.fullmatch(rb"[0-9]{1,5}")`; `Content-Length` is `re.fullmatch(rb"[0-9]{1,19}")` before
    conversion; a chunk-size (US-008) is `re.fullmatch(rb"[0-9A-Fa-f]{1,16}")` after stripping
    extensions. A value that does not match → 400 `bad_request` (post-response for a chunk-size after
    body bytes moved, US-008).
  - Duplicate `Proxy-Authorization` or `Host` → 400 `bad_request`.
  - Userinfo in any target → 400 `bad_request`, and the value is never logged.
  - A bracketed IPv6 host with a zone id (`%`) or any percent-encoding in the authority → 400
    `bad_request`.
  - A `Connection` header that names `Content-Length`, `Transfer-Encoding` or `Host` → 400
    `bad_request` (dropping a header named in `Connection` must never remove framing).
- **Host handling.** The parser returns the **raw** host string with any IPv6 `[...]` brackets
  stripped (spec 1 expects `raw_host` unbracketed); it does not otherwise canonicalise. `decide()` is
  the only canonicaliser; every later use (the `Host` header, the `allow` log, `denied_hosts`
  matching) uses `Allowed.host`, and the dial uses `Allowed.pin`. Alternate IPv4 spellings (`127.1`,
  `0x7f.1`, `2130706433`) therefore get exactly spec 1's treatment.
- **Framing** (plain HTTP only, consumed by US-008). Classify into `NoBody | Length(n) | Chunked`:
  - `Content-Length` and `Transfer-Encoding` together → 400 `bad_request`;
  - more than one `Content-Length` line, or one with a comma list, or a non-digit value, or a value
    over `max_tunnel_bytes` → 400 `bad_request`;
  - `Transfer-Encoding` other than exactly `chunked` (case-insensitive, single value) → 400
    `bad_request`;
  - `CONNECT` with a `Content-Length` or `Transfer-Encoding` → 400 `bad_request`.
- **Status mapping:** request line over the cap → 414 `request_too_large`; head over the byte or line
  cap → 431 `request_too_large`; head not read in `header_timeout` → 408 `header_timeout`; malformed →
  400 `bad_request`. An EOF before any byte is `NoRequest` (US-005 counts it as `client_gone`, no log
  line); an EOF mid-head is `bad_request`.

**Acceptance Criteria:**
- [x] Request line 8192 / 8193 bytes, header block 32768 / 32769 bytes and header lines 100 / 101 are
      accepted at the limit and refused one over with 414 / 431 / 431 and `request_too_large`
- [x] With `max_request_line` and `max_header_bytes` at their 65536 / 262144 ceilings, a request line
      of 65536 bytes is accepted and one of 65540 bytes is refused 414 (no `LimitOverrunError` escapes)
- [x] A client that trickles one header byte per second is cut off at `header_timeout` with 408
      `header_timeout` (test uses `header_timeout=1`)
- [x] `https://` absolute form → 400 `use_connect`; origin form, a CONNECT without a port, userinfo, a
      duplicate `Proxy-Authorization`, NUL, obs-fold, a header name with `/` or a control byte, a zone
      id, a percent-encoded authority and `Connection: Content-Length` → 400 `bad_request`
- [x] A request line or header line ending in a bare LF, and a header value containing `\x01`,
      `\x1b` or `\x7f`, → 400 `bad_request`; a value containing HTAB or a `0x80`+ byte is accepted
- [x] `Content-Length: 1_0`, `Content-Length: ١٠`, `Content-Length: +5`, a 20-digit value, and a CONNECT
      port of `000443` (six digits) or `4_43` → 400 `bad_request`
- [x] CL+TE, duplicate CL, `Content-Length: 1,1`, a non-numeric CL, `Transfer-Encoding: gzip, chunked`
      and a CONNECT with a body header → 400 `bad_request`; a valid CL and a valid `chunked` are
      classified `Length(n)` / `Chunked`
- [x] The parser output carries the raw host unchanged except for bracket removal (`127.1` stays
      `127.1`; `[::1]:443` yields `::1`)
- [x] An immediate EOF yields `NoRequest`; an EOF after a partial request line yields `bad_request`
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` reports 0 errors

---

### US-004: Bind unix sockets safely

**Priority:** P1

**Description:** As an operator, I want one hardened helper that binds every proxy-side unix socket
with a mode that is never wider than intended, refuses to steal a live socket, and reports problems as
boot tokens, so the proxy, registry and admin sockets all get the same guarantees.

**Independent Test:** Can be fully tested by calling `bind_unix_socket` in a short temp directory with
a live listener, a stale socket file, a regular file, a directory and a symlink at the path, and under
a monkeypatched permissive umask; delivers the helper and the `short_socket_dir` fixture specs 3–5 use.

**Implementation Hints:**
- **`egress/sockets.py`** `bind_unix_socket(path: Path, mode: int = 0o660) -> socket.socket` (returns
  a bound, listening, non-blocking socket for `loop.create_unix_server(sock=…)`). Port and harden the
  spike's `_start_unix` (`spikes/browser_egress/proxy.py:1081`):
  - `len(os.fsencode(path)) >= 104` → boot error `socket_path_too_long`.
  - Existing path: `os.lstat`. A symlink, regular file or directory → `socket_path_occupied`,
    untouched. A socket → try `connect`; if it succeeds a live server owns it → `socket_path_occupied`;
    only `ConnectionRefusedError` (or `FileNotFoundError` from a race) makes it stale and unlinkable.
  - Bind under `os.umask(0o777 & ~mode)` (restored in a `finally`), so the socket is never wider than
    `mode` at any instant; `os.chmod(path, mode)` afterwards is belt and braces.
  - `unlink_socket(path)` uses `contextlib.suppress(FileNotFoundError)` (Python 3.13 unlinks on close
    itself).
  - The directory is provisioned by spec 5 (`/run/forage/egress`, gid 3001, mode 2770; the registry and
    admin directories likewise), so the setgid bit gives the socket its group.
- **Fixture** `short_socket_dir` in `tests/conftest.py`, ported from the spike's `short_dir`
  (`tests/spike_browser_egress/test_proxy.py:717`: `tempfile.mkdtemp(prefix="egp", dir="/tmp")`,
  removed afterwards). pytest's `tmp_path` exceeds macOS's 104-byte `sun_path` (measured 111+ bytes).
- `tests/conftest.py` already allows unix sockets (`disable_socket(allow_unix_socket=True)`, :101).
- No TCP listener in this epic. A wildcard TCP bind was the spike's footgun, and topology B needs none.

**Acceptance Criteria:**
- [x] The socket at the returned path has mode 0660 (and 0600 when `mode=0o600` is passed)
- [x] Umask guard: with `os.umask` monkeypatched to record calls and the process umask set to 0, the
      recorded umask during `bind` is `0o117` for mode 0660 and the original umask is restored after;
      a variant that wraps `socket.bind` to `stat` the path at bind time sees no permission bit outside
      0660. Deleting the umask guard makes this test fail (the final `chmod` alone does not pass it)
- [x] A stale socket file (nothing listening) is replaced; a live listener on the path, a regular
      file, a directory and a symlink each raise `socket_path_occupied` and are left untouched
- [x] A 104-byte path raises `socket_path_too_long`; `unlink_socket` on a missing path is a no-op
- [x] `short_socket_dir` yields a directory whose `p.sock` path is under 104 bytes and is removed after
      the test
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` reports 0 errors

---

### US-005: The server shell — auth seam, background listener, catch-all and shutdown within 5 s

**Priority:** P1

**Description:** As an operator, I want `python -m egress serve` to listen on its two unix sockets,
refuse every request until sessions exist, survive any handler exception, and shut down cleanly within
5 s even with a stuck resolver and idle clients.

**Independent Test:** Can be fully tested by starting the server in-process on sockets in
`short_socket_dir`, connecting with `asyncio.open_unix_connection`, and by a subprocess SIGTERM test
that runs a test-only entry script; delivers a running proxy shell that answers every request 403
`no_session`.

**Implementation Hints:**
- **Module** `egress/server.py` `EgressServer(config, listener_config, bounds, *, authenticator,
  open_upstream, resolver, metrics)` (`config` is `ProxyConfig.egress`; `serve` passes the three
  fields of spec 1 US-006's `ProxyConfig`). `open_upstream` signature:
  `async def open_upstream(pin: Pinned, *, timeout: float) -> tuple[asyncio.StreamReader,
  asyncio.StreamWriter]`. The default connects to the numeric address with `asyncio.open_connection`
  under `asyncio.timeout`; for an IPv6 pin with a `scope_id` it passes the 4-tuple sockaddr (resolve
  `f"{pin.ip}%{pin.scope_id}"` with `AI_NUMERICHOST`), so link-local pins keep their interface.
- **Auth seam** `egress/auth.py` (defined here, filled by spec 3):
  - `Refusal(token: RefusalToken, status: int, challenge: bool = False)` (frozen); `status` must be in
    `TOKEN_STATUSES[token]`.
  - `ConnectionHandle` — created by the server per accepted connection.
    `abort(reason: RefusalToken | None = None) -> None` calls `transport.abort()` on the client
    transport and on the upstream transport if one exists, and cancels the handler task (cancelling a
    dial in progress). It is synchronous and idempotent: the **first** call's reason is kept
    (`handle.abort_reason`), later calls only re-abort. A non-`None` reason must have `post_response`
    in `TOKEN_DELIVERY` (else `ValueError`). `handle.task` is the handler's `asyncio.Task`, read-only
    (a property; set once by the server at accept), so spec 3 can await the handlers it aborted.
    Spec 3's revoke and reaper use it; `writer.close()` is not enough for a stalled peer.
  - **Who logs an abort (round 3).** The **listener** writes the single
    `close reason=<abort_reason> session=<id> kind=<connect|plain>` line and increments
    `refusals.<abort_reason>` once, in the handler's cancellation path, for any connection aborted
    with a reason — whatever phase it was in (head read, `decide()`, dial, tunnel). An abort with
    `reason=None` (shutdown) logs and counts nothing. Spec 3 logs and counts nothing per connection;
    it may log one line per session.
  - `SessionContext` (Protocol): `session_id: str`, `denied_hosts: frozenset[str]`,
    `admit(handle) -> Refusal | None` (synchronous: liveness, per-session cap and registration in one
    step, before the dial), `release(handle) -> None`. The listener calls `release` exactly once, in
    the handler's `finally`, whether or not `admit` ran or succeeded; implementations make it
    idempotent and a no-op for a handle never admitted (spec 3 US-004).
  - `Authenticator` (Protocol): `authenticate(headers) -> SessionContext | Refusal`. It runs after the
    head is parsed and before `decide()`, for CONNECT and plain HTTP.
  - `NoSessionAuthenticator` returns `Refusal("no_session", 403)`. `serve` wires it by default.
  - A refusal with `challenge=True` is sent with `Proxy-Authenticate` and logged `challenge`;
    otherwise `refuse reason=<token>`.
  - Test helper (in `tests/`, not `egress/`): `AllowAllAuthenticator` whose context records
    admit/release.
- **Extension points** (round 3; specs 3 and 4 use these by name, never by reaching into the server):
  - `add_listener(path: Path, handler: Callable[[StreamReader, StreamWriter, ConnectionHandle],
    Awaitable[None]], *, mode: int = 0o660, limit: int | None = None) -> None` (`limit` is the
    `StreamReader` limit; `None` uses US-003's proxy limit): bound with `bind_unix_socket` when the
    server starts (all sockets bind before `egress_started` is logged), closed and unlinked at shutdown.
    Each accepted connection gets a tracked `ConnectionHandle` (aborted at shutdown) and the
    US-005 catch-all, but holds **neither** of the proxy's semaphores: the extension owns its own cap
    (spec 3's registry, spec 4's admin socket).
  - Tracked handles: the server keeps every accepted connection's handle (proxy, background and
    extension listeners) from accept to close; `server.tracked_handles()` returns a snapshot for
    tests.
  - `on_shutdown(callback: Callable[[], Awaitable[None] | None]) -> None`: callbacks run in
    registration order after the listening servers close and before tracked handles are aborted,
    inside the same 3 s shutdown budget; an exception in one is logged `internal_error type=` and the
    next still runs.
  - `add_background_task(factory: Callable[[], Coroutine[Any, Any, None]]) -> None`: started when the
    server starts; cancelled and awaited at shutdown, before the resolver closes. An exception ending
    one is logged `internal_error type=` (the task is not restarted; spec 3's reaper catches per tick).
  - `add_started_fields(provider: Callable[[], Mapping[str, str]]) -> None`: extra `key=value` pairs
    appended, in registration order, to the one `egress_started` line. Keys match `[a-z_]{1,32}` and
    values `[a-z0-9_.-]{1,32}`; anything else raises `ValueError` when the line is built, so a
    provider cannot smuggle text into the log (spec 3's `session_cap=`, spec 4's admin fields).
  - All five must be called before `start()`; a later call raises `RuntimeError`.
- **Test factory** `tests/egress_helpers.py` (test-only, added here): `make_server(socket_dir: Path,
  *, egress: EgressConfig | None = None, bounds: Bounds | None = None, authenticator=None,
  open_upstream=None, resolver=None) -> EgressServer`, with both socket paths inside `socket_dir`
  (from `short_socket_dir`), `AllowAllAuthenticator`, a refuse-all `open_upstream` and a stub resolver
  as defaults, and a fresh `EgressMetrics`. Specs 3, 4 and 5 build in-process proxies only through it.
- **Connection flow in this story:** accept → parse (US-003) → authenticate → refuse. US-007/US-008
  replace the last step for allowed requests. Every client reader uses US-003's explicit `limit`.
- **Background listener.** Every connection gets 403 `background` written immediately without reading
  the request, logged `refuse reason=background` (no `host=`: unattributed browsing data). It refuses
  even when the allowlists are invalid. Port `proxy.py:532` `handle_background`.
- **Closing after an early refusal** (`background`, `busy`, any pre-response refusal before the request
  is fully read): write the response, `drain()`, then read and discard input until EOF, 1 s or
  `max_request_line` bytes, then close. On Linux, closing an AF_UNIX socket with unread data resets the
  peer, which would lose the response.
- **Catch-all.** Every connection handler and every task it spawns is wrapped so an unexpected
  `Exception` becomes `internal_error type=<ExcType>` (500 if no status line was sent, otherwise
  `close reason=internal_error`), closes the connection, increments `refusals.internal_error`, and
  leaves the server serving. **`asyncio.CancelledError` is not an error**: a cancellation caused by
  `ConnectionHandle.abort()` or shutdown ends the handler as a normal close (no `internal_error`, no
  ERROR record; an abort carrying a reason writes its one `close reason=` line, below), and the
  `finally` still runs `ctx.release(handle)`.
- **Lifecycle.**
  - `serve` = `load_proxy_config()` (spec 1) → `configure_logging()` → build one spec 1 `Resolver` →
    bind both sockets with `bind_unix_socket` → `install_loop_exception_handler` → start the servers.
  - One fixed startup line: `egress_started — hosts=<hosts_label()> ports=<n|invalid>
    private=<on|off> loopback=<on|off> link_local=<on|off> metadata=<on|off> overlay=<unset|n>`,
    then any `add_started_fields` pairs. `overlay` comes from `ProxyConfig.overlay_keys` (`unset` for
    `None`, else the count; `0` for a comments-only overlay; spec 1 US-006 — the proxy has no separate
    overlay line). Counts and switch states only; never host names or key names.
  - The server keeps a set of every accepted connection's `ConnectionHandle` from accept to close,
    independent of session tracking.
  - SIGTERM/SIGINT (via `loop.add_signal_handler`): close every listening server (proxy,
    background, extension); run the `on_shutdown` callbacks; `abort()` every tracked handle (covers
    handlers parked in head read, the TLS record read, `decide()` and the pump); cancel and await the
    background tasks; await the handler tasks and `wait_closed()` — all under one
    `asyncio.timeout(3)`; call `resolver.close()`
    (spec 1: posts stop sentinels; daemon workers are never joined); `unlink_socket` both paths; log
    `egress_stopped`; exit 0.
  - Backstop: at the signal, start a daemon `threading.Timer(4.5)` that — if the loop has not returned
    — unlinks both sockets, logs `egress_stopped forced`, flushes logging and calls `os._exit(1)`. A
    thread timer fires even when the loop is wedged; the non-zero code makes a forced exit visible.
  - Never run lookups on the loop's default executor: `asyncio.run` joins it at exit (40 s observed in
    round 1).
- **SIGTERM test harness.** `tests/egress_serve_stub.py` (test-only, never shipped) builds
  `EgressServer` with `AllowAllAuthenticator` and a resolver whose lookup blocks forever, binds in a
  directory passed on argv, prints `ready`, and runs the same signal and shutdown code as `serve`
  (`EgressServer.run_until_signal()`). No test flag or env hook is added to the real CLI.

**Acceptance Criteria:**
- [x] `python -m egress serve` with the shipped config (socket paths overridden by an overlay into
      `short_socket_dir`) listens on both unix sockets with mode 0660 and logs exactly one
      `egress_started` line containing no host name
- [x] With the default authenticator, a CONNECT and a plain `GET http://…` each get 403 `no_session`;
      an injected authenticator returning `Refusal("no_session", 407, challenge=True)` produces 407 with
      `Proxy-Authenticate` and one `challenge` log line
- [x] Every connection on the background socket is answered 403 `background`, including with
      `allowed_hosts` invalid, and the client reads the full response even after sending a request body
- [x] A handler forced to raise `ValueError("<sentinel>")` yields 500 `internal_error`, one
      `internal_error type=ValueError` line, `refusals.internal_error` +1, and the next connection is
      served; the sentinel appears in no captured output (root handler captured)
- [x] `ConnectionHandle.abort()` on a connection parked in head read, in a stub `decide()` and in a
      tunnel ends its handler with no `internal_error`, no ERROR record and `release` called once
- [x] `abort("session_closed")` on a tunnel logs exactly one `close reason=session_closed session=<id>
      kind=connect` and `refusals.session_closed` +1; a second `abort("idle_timeout")` changes neither
      the reason nor the count; `abort()` with no reason logs nothing; `abort("busy")` raises
      `ValueError`; `handle.task` is the handler task and cannot be assigned
- [x] An `add_listener` extension socket in `short_socket_dir` accepts, its handler receives a tracked
      handle, its connections do not change `active.pending`/`active.open`, and it is unlinked at
      shutdown; `on_shutdown` callbacks run in order before handles are aborted; an
      `add_background_task` task is cancelled at shutdown; an `add_started_fields` provider's pairs
      appear on `egress_started`, and one returning `{"k": "Has Space"}` raises `ValueError`; any of
      the five called after `start()` raises `RuntimeError`
- [x] `egress_started` carries `overlay=unset` with no overlay variable and `overlay=0` with a
      comments-only overlay
- [x] `tests/egress_helpers.make_server` builds a serving proxy in `short_socket_dir` with no argument
      besides the directory
- [x] A connection that closes before sending any byte (as the stale-socket probe does) increments
      `outcomes.client_gone` and logs nothing
- [x] SIGTERM to `tests/egress_serve_stub.py` with one client parked mid-head and one CONNECT blocked in
      the stub resolver removes both socket files, logs `egress_stopped` and exits 0 within 5 s
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` reports 0 errors

---

### US-006: The bounded byte pump

**Priority:** P1

**Description:** As the proxy, I want one tested pump that moves bytes between client and upstream
under a single idle clock, per-direction byte caps, a lifetime limit and a slow-reader limit, that
delivers every byte on a normal finish, and that can forward exactly one framed request body, so
CONNECT and plain HTTP share one bounded implementation.

**Independent Test:** Can be fully tested with in-memory or `socketpair` stream pairs and sub-second
`Bounds` values constructed directly; delivers `pump()` with every close reason, without any listener.

**Implementation Hints:**
- **Module** `egress/pump.py`:
  `async def pump(client: Streams, upstream: Streams, bounds: Bounds, *, on_bytes,
  request_body: BodyForwarder | None = None) -> PumpOutcome`, where `Streams` is a
  `(StreamReader, StreamWriter)` pair and `PumpOutcome.reason` is `None` (normal finish) or one of
  `byte_cap`, `idle_timeout`, `lifetime_exceeded`, `slow_reader`, `client_gone`, `upstream_gone`,
  `bad_request`.
- **Modes.**
  - **Tunnel** (`request_body is None`, CONNECT): both directions raw; half-close propagates
    (`write_eof`); the pump ends when both directions have seen EOF.
  - **Framed request** (plain HTTP): the client→upstream direction runs `request_body` (US-008's
    forwarder), which forwards exactly the framed body and then keeps reading the client only to
    detect a trailing byte → `bad_request` (one request per connection). It **never** calls
    `write_eof` upstream — measured: a default Node v22 `http` server returned 0 bytes when the client
    half-closed after the body. The upstream→client direction runs **concurrently** from the start, so
    `Expect: 100-continue` and an early 4xx/413 reach the client while the body is pending. The pump
    ends at upstream EOF.
- **Rules.**
  - **One idle clock per tunnel**: any byte moved in either direction resets it; the pump closes with
    `idle_timeout` only when **no** byte has moved in either direction for `idle_timeout`. A download
    with a silent upload is not idle. It also bounds a stalled request body.
  - **Byte caps per direction**: each half counts its own bytes against `max_tunnel_bytes`
    (`byte_cap`).
  - **Slow reader**: a `drain()` blocked for longer than `idle_timeout` closes with `slow_reader`.
  - **Precedence between `slow_reader` and `idle_timeout`** (round 3): when the idle clock expires,
    the token is `slow_reader` if a `drain()` toward that peer is pending (its transport's write
    buffer is above the high-water mark, so bytes are waiting on the peer); otherwise
    `idle_timeout`. A peer that stops reading while the other side keeps sending is therefore always
    `slow_reader`, and a silent tunnel is always `idle_timeout`.
  - **Lifetime**: one overall `max_lifetime` (`lifetime_exceeded`).
  - **Normal finish** (both directions done): `drain()` the client writer, then `close()` and
    `wait_closed()` — **not** `abort()` — all three under **one** `asyncio.timeout(idle_timeout)`
    (round 3: `wait_closed()` can itself block on a peer that stopped reading). Measured: aborting on
    completion dropped 33,344 of 1,000,000 bytes still buffered for a slow reader. On expiry, abort
    both transports; the outcome is `slow_reader`.
  - **Upstream EOF with unread client input** (framed mode, round 3): an upstream that answers early
    (a 413 before the body, or any response while the body is pending) and closes ends the
    client→upstream direction: the body forwarder stops forwarding, and before the client side is
    closed the pump reads and **discards** client input until EOF, 1 s or `max_request_line` bytes,
    whichever comes first (US-005's early-refusal rule). Closing an AF_UNIX socket with unread input
    resets the peer on Linux and loses the response. Discarded bytes are never forwarded, are not a
    `bad_request`, and the outcome is a normal finish.
  - **Abort** (`transport.abort()` on both sides) only for a limit, a refusal, revoke or shutdown, so
    both sockets are gone within 1 s even with buffered data.
  - A reset from one side is `client_gone` / `upstream_gone`, never a traceback.
- Timing uses the loop clock (`asyncio.timeout`, `loop.time()`); there is no injected clock. Tests use
  `Bounds(idle_timeout=0.2, max_lifetime=0.5, …)` built directly (US-002: the dataclass is
  unvalidated).
- `on_bytes(direction, n)` feeds `EgressMetrics.bytes.upstream` / `bytes.downstream` (US-001).

**Acceptance Criteria:**
- [x] With `idle_timeout=0.2`, a download that sends a chunk downstream every 0.05 s for 1 s with a
      silent upload survives; 0.3 s with no byte in either direction closes with `idle_timeout`
- [x] Each direction is capped independently: `max_tunnel_bytes + 1` downstream while 0 upstream →
      `byte_cap`, and the reverse; `max_tunnel_bytes` exactly in both directions passes
- [x] A client that reads slowly receives all 1,000,000 bytes of a normal finish (byte-for-byte
      equal); a client that stops reading entirely closes with `slow_reader` after `idle_timeout` and
      both transports are aborted within 1 s
- [x] `max_lifetime` closes an active tunnel with `lifetime_exceeded`
- [x] Tunnel mode propagates half-close in each direction; a reset on either side yields
      `client_gone` / `upstream_gone` and no ERROR record
- [x] Framed mode never half-closes upstream (the fake upstream sees no EOF before it replies), reads
      the response while the body is still pending (an upstream that answers `100 Continue` first
      receives the body after the client sees the 100), and a trailing client byte ends with
      `bad_request` without forwarding it
- [x] At a normal finish, a client that stops reading with bytes still buffered makes the pump return
      `slow_reader` within `idle_timeout` + 0.2 s even when `wait_closed()` is the blocking step (a
      writer stub whose `wait_closed` never returns)
- [x] An upstream that writes a 413 and closes while the client is still sending a `Content-Length`
      body delivers the full 413 to the client over a real `socketpair` (no reset), the remaining body
      bytes are not forwarded, and the outcome is a normal finish, not `bad_request`
- [x] With the idle clock expiring, a pending drain toward the client yields `slow_reader` and a
      silent tunnel yields `idle_timeout`
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` reports 0 errors

---

### US-007: Tunnel `CONNECT` to the pinned address

**Priority:** P1

**Description:** As a browser-side client, I want `CONNECT host:443` to open a byte tunnel to the one
address the proxy checked, so HTTPS works and nothing is resolved twice.

**Independent Test:** Can be fully tested in-process: the fake upstream is an in-memory stream pair
handed to the server through the injected `open_upstream` (the spike's `Upstream` class,
`tests/spike_browser_egress/test_proxy.py:82`, is the model), with a stubbed resolver; uses US-005's
`AllowAllAuthenticator` and US-006's pump. pytest-socket blocks loopback TCP, so no real upstream.

**Implementation Hints:**
- **Module** `egress/tunnel.py`. Order for CONNECT (normative):
  1. Parse (US-003), authenticate (US-005 seam). Refusal → pre-response.
  2. `allowed = await decide(raw_host, port, config, resolver, session_denied=ctx.denied_hosts)`
     (spec 1 US-005). `Refused` → pre-response with the decision token. A
     `Refused("internal_error", exc_type=…)` is logged `internal_error type=<exc_type>` (not
     `refuse reason=`), answered 500 `internal_error` and counted once under
     `refusals.internal_error`.
  3. `ctx.admit(handle)`; a `Refusal` (spec 3: `session_closed`, `session_busy`) → pre-response.
  4. `open_upstream(allowed.pin, timeout=connect_timeout)` → 504 `connect_timeout` / 502
     `connect_failed`. The dial seam takes a `Pinned`, never a host string.
  5. Reply `200 Connection Established`.
  6. On every port except 80: read the first **5 bytes** within `first_byte_timeout` and require a TLS
     record header — content type `0x16`, major version `0x03`, minor `0x00`–`0x04`, length
     1–18432. Otherwise, or on timeout, abort both sides with `not_tls` (post-response: log and counter
     only); none of those bytes is forwarded. Port 80 stays raw, because Chromium tunnels `ws://` with
     CONNECT; the exemption applies only to a port that already passed `decide()`.
  7. Forward the 5 bytes (counted against the upstream byte cap and `on_bytes`), then `pump()` in
     tunnel mode (US-006).
  8. `ctx.release(handle)` in a `finally`.
- **Why dial before the 200:** connect failures become client-visible 502/504 with a token, and the
  pump is never entered for an unreachable address. The cost is that a client that then fails the TLS
  check has opened (and immediately aborted) an upstream TCP connection to an already-allowed
  destination; no byte reaches it. The TLS check "raises the bar" against non-TLS protocols on
  non-80 ports; it is not a protocol proof (spec 6 lists it as a residual).
- `allow` log line: `allow session=<id> host=<allowed.host> ip=<pin.ip> port=<n> kind=connect`, written
  after the dial succeeds. The session id is the proxy-issued opaque id (spec 3), never the secret.
  Host and IP in `allow` lines are deliberate operator audit data (see Decisions); refused hosts are
  never logged. Every post-response end logs `close reason=<token> session=<id> kind=connect`.

**Acceptance Criteria:**
- [x] CONNECT to an allowed host on 443 tunnels bytes both ways; the injected `open_upstream` receives
      a `Pinned` equal to `allowed.pin` and never a host string
- [x] A refused decision never calls `open_upstream`; the client receives the token's status and
      token and one `refuse reason=<token> session=<id>` line is logged; a stub `decide` returning
      `Refused("internal_error", exc_type="KeyError")` yields 500, one `internal_error type=KeyError`
      line and `refusals.internal_error` +1
- [x] `open_upstream` raising timeout / refusal → 504 `connect_timeout` / 502 `connect_failed` with the
      header, and no 200 is sent
- [x] After the 200, a first record header that is not TLS (on 443 and on a configured non-80 port), or
      no 5 bytes within `first_byte_timeout`, aborts both sides, forwards nothing upstream, logs
      `close reason=not_tls session=<id> kind=connect` and increments `refusals.not_tls`
- [x] Port 80 CONNECT tunnels raw bytes (WebSocket upgrade bytes pass)
- [x] An allow-all context sees `admit` before `open_upstream` and `release` after close, and its
      tracked set is empty after the tunnel ends; an `admit` returning `Refusal("session_closed", 403)`
      never dials
- [x] The `allow` line carries `allowed.host`; a refused host appears in no log line
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` reports 0 errors

---

### US-008: Forward one strictly framed plain-HTTP request

**Priority:** P1

**Description:** As a browser-side client, I want `GET http://host/path` (or a small `POST`) through
the proxy to reach the pinned address with hop-by-hop headers removed and the body framed exactly, so
plain HTTP pages work and no second request can ride along unchecked.

**Independent Test:** Can be fully tested in-process with a fake HTTP upstream behind the injected
`open_upstream` and a stubbed resolver; uses US-005's seam, US-006's pump in framed mode and US-007's
decision order; delivers plain-HTTP forwarding with no smuggling path.

**Implementation Hints:**
- Same order as US-007 steps 1–4 (`bad_port` comes from `decide()` because the port must be in
  `config.ports`), then write the rewritten head and run `pump()` in framed mode with this story's
  `BodyForwarder`.
- **Head rewrite.** Port `_forward_plain` (`proxy.py:948`):
  - origin-form request line;
  - `Host: <authority>`, where the host part is `allowed.host`, wrapped in brackets when it is an
    IPv6 literal (`":" in allowed.host`; spec 1 keeps `Allowed.host` unbracketed), followed by
    `:<port>` when the port is not 80 — e.g. `Host: example.com`, `Host: 10.0.0.5:8080`,
    `Host: [2001:db8::5]:8080`, `Host: [fd00::1]`;
  - drop `_DROPPED_FORWARD_HEADERS` (host, proxy-authorization, proxy-connection, connection,
    keep-alive, te, trailer, upgrade, content-length, transfer-encoding) and any header named in
    `Connection` (US-003 already refused a `Connection` naming a framing header);
  - the proxy writes its **own** framing header from US-003's classification: `Content-Length: n` for
    `Length(n)`, `Transfer-Encoding: chunked` for `Chunked`, none for `NoBody`;
  - force `Connection: close`. `Expect` is forwarded unchanged; the concurrent response direction
    delivers a `100 Continue`.
- **`BodyForwarder`** (`egress/body.py`):
  - `NoBody`: forward nothing.
  - `Length(n)`: forward exactly `n` bytes (including any already buffered after the head).
  - `Chunked`: parse chunk-size lines (each ≤ 1024 bytes, CRLF-terminated, the size matched by
    US-003's ASCII regex `[0-9A-Fa-f]{1,16}` after extensions are dropped) through the
    terminating zero chunk, re-framing each chunk; trailers are read (bounded by `max_header_bytes`)
    and **discarded**, never forwarded, so no `Content-Length`/`Host`-style field rides past the
    dropped-header list. A parse error before the first body byte reaches upstream → 400
    `bad_request`; after → `close reason=bad_request` (post-response).
  - After the body, **any further client byte ends the connection** with `bad_request` and is never
    forwarded: one request per connection. Upstream is never half-closed.
- The response is pumped until upstream EOF with US-006's caps, then delivered in full before close.
  An over-cap response is cut (`byte_cap`, post-response).
- The URL's path and query are never logged. `allow … kind=plain` log line; post-response ends log
  `close reason=<token> session=<id> kind=plain`. A redirect is the next request and gets its own
  decision; the proxy never follows redirects.

**Acceptance Criteria:**
- [x] `GET http://allowed/x?y=1` reaches the fake upstream as `GET /x?y=1 HTTP/1.1` with
      `Host: <allowed.host>`, `Connection: close` and none of the dropped headers (including one named
      in `Connection:`); `Proxy-Authorization` never reaches upstream
- [x] An IPv6-literal destination is sent `Host: [fd00::1]` on port 80 and `Host: [fd00::1]:8080` on
      port 8080 (with 8080 in `allowed_ports`); an IPv4 literal and a name carry no brackets
- [x] A request to a port outside `allowed_ports` → `bad_port`, upstream not dialled
- [x] A `Content-Length: 5` request followed by a pipelined `GET http://other/ HTTP/1.1` delivers
      exactly 5 body bytes upstream with `Content-Length: 5`; the second request never reaches upstream
      or `decide()`, and the connection ends with `bad_request`
- [x] A chunked body is forwarded through its zero chunk with its trailers removed; a malformed
      chunk-size line before any body byte is refused 400 `bad_request`
- [x] The fake upstream never observes EOF on its read side before it has written its response; a
      Node-style upstream that replies only after reading the full body returns its full response
- [x] A request with `Expect: 100-continue` whose client waits for the 100 before sending the body
      completes; an upstream that answers 413 before reading the body delivers the 413 to the client
- [x] A request whose `Content-Length` exceeds `max_tunnel_bytes` → 400 `bad_request` (US-003); a
      response over the cap closes the connection and increments `refusals.byte_cap`
- [x] A stalled body (CL 1000, 10 bytes sent, then silence) ends with `idle_timeout`
- [x] No log line contains the path or the query (sentinel in both)
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` reports 0 errors

---

### US-009: Connection limits and proof that the log vocabulary is closed

**Priority:** P1

**Description:** As an operator, I want a hard connection cap that unauthenticated clients cannot
exhaust, and tests proving every refusal is counted and no log line carries browsing content,
credentials or exception text.

**Independent Test:** Can be fully tested by opening `max_pending + 1` and `max_connections + 1`
connections in-process and by checking captured logs and counter snapshots after a sentinel-laden
request mix; delivers the limits and the vocabulary proof spec 4 relies on.

**Implementation Hints:**
- **Two limits.**
  - `max_pending`: an `asyncio.Semaphore` held from accept until authentication succeeds (and for the
    whole life of a background-listener connection). Bounds unauthenticated slots to `max_pending` ×
    `header_timeout`. Background connections share it: both are reachable by the same socket group, and
    a background connection is answered immediately, so it holds a slot only briefly.
  - `max_connections`: a second semaphore acquired after authentication, held until close.
  - **`busy` without queueing:** check `sem.locked()`; if locked, write 503 `busy` immediately without
    reading the request (US-005's early-refusal close); otherwise `await sem.acquire()`, which does not
    suspend when unlocked, so the check and the acquire cannot interleave.
  - The global caps are availability protection, not a security boundary: any member of the socket
    group can exhaust them. Spec 3 adds a per-session cap (`session_busy`) through `admit`.
  - `active.pending` and `active.open` gauges track the two semaphores.
- **Refusal parity test.** A test parametrised over `REFUSAL_TOKENS` names each token's trigger
  (config, small `Bounds`, injected dialer error, stub authenticator, stub `admit`, …). Spec 3's tokens
  are triggered through a stub context until spec 3 lands, then by spec 3's own tests.
- **Log-vocabulary scan.** A test parses every `logger.*` / `LOGGER.*` call in `egress/` with `ast` and
  asserts each format string starts with one of `LOG_FORMATS` and interpolates only closed values
  (token, session id, canonical host, IP, port, kind, exception type name, counts, switch states).

**Acceptance Criteria:**
- [x] With `max_pending=4`, a fifth connection that has not finished its head gets 503 `busy` within
      100 ms and `refusals.busy` is 1; after one completes or times out, a new connection is accepted
- [x] With `max_connections=4` and four authenticated tunnels open, a fifth authenticated request gets
      503 `busy` immediately; after one closes, a new one is accepted
- [x] For each token in `REFUSAL_TOKENS`, its trigger changes the `refusals` section of the snapshot by
      exactly `{<token>: +1}` (other sections such as `connections` and gauges are not compared)
- [x] A request mix — CONNECT refused, plain refused, plain allowed, `bad_request` with a sentinel in
      the target, a background request with a sentinel host, and sentinels in the path, query, a header
      value and `Proxy-Authorization` — leaves no sentinel in the root handler's captured output
- [x] The `ast` scan passes over `egress/` and fails on a deliberately bad fixture string and on a
      format not in `LOG_FORMATS`
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` reports 0 errors

## Edge Cases

| Case | Handling | Story |
|---|---|---|
| Foreign logger (`asyncio`, root) emits a traceback | Rewritten to `foreign_log …`, no text | US-001 |
| Uncaught exception in a thread, in `__del__`, or at top level | Interpreter hooks log only `internal_error type=` | US-001 |
| Loop exception handler context carries text | Only `internal_error type=` | US-001 |
| Overlay sets one bound | Flat leaves merge per key; others keep shipped values | US-002 |
| Over-long or relative socket path, equal paths | Boot refusal, exit 2 | US-002, US-004 |
| Slow-loris head | `header_timeout` 408 | US-003 |
| Request line over the StreamReader default limit | Explicit `limit`; 414 `request_too_large`, never `internal_error` | US-003 |
| CL+TE, duplicate CL, odd TE, `Connection: Content-Length` | 400 `bad_request` | US-003 |
| Alternate IPv4 spellings, trailing dot | Raw host to `decide()`; spec 1 canonicalises | US-003 |
| Zone id / percent-encoding in authority | 400 `bad_request` | US-003 |
| Stale socket file / live socket / regular file / symlink at socket path | Replaced / boot refused | US-004 |
| Umask 0 in the container | Bind under a restrictive umask; never wider than the mode | US-004 |
| Probe connection closes before any byte | `outcomes.client_gone`, no log line | US-005 |
| Early refusal written before the request is read (Linux AF_UNIX reset) | Drain, discard input briefly, then close | US-005 |
| Cancellation from `abort()` or shutdown | Normal close; `release` runs; no `internal_error` | US-005 |
| SIGTERM with a stuck resolver and an idle client | Handles aborted, bounded wait, exit 0 within 5 s; thread backstop exits 1 | US-005 |
| Download with a silent upload | One idle clock; tunnel stays up | US-006 |
| Slow reader at a normal finish | Bounded drain then close; every byte delivered | US-006 |
| Peer stops reading | `slow_reader`, transports aborted | US-006 |
| Client or upstream resets mid-tunnel | `client_gone` / `upstream_gone`, counted, no traceback | US-006 |
| Upstream unreachable | 502/504 with token, no 200 | US-007 |
| CONNECT to a non-80 allowed port with non-TLS bytes | `not_tls`, log + counter only, nothing forwarded | US-007 |
| Link-local IPv6 pin with a scope id | Dialled with its scope via the 4-tuple sockaddr | US-005, US-007 |
| Revoke between decide and dial | `admit` refuses (`session_closed`) | US-007 (spec 3 fills) |
| Pipelined second plain request | Never forwarded; `bad_request` close | US-008 |
| Origin that drops a request after a client half-close | Upstream is never half-closed | US-006, US-008 |
| `Expect: 100-continue`, early 413 | Response read concurrently with the body | US-006, US-008 |
| Chunked trailers carrying framing fields | Trailers discarded | US-008 |
| Stalled request body | `idle_timeout` | US-006, US-008 |
| Unauthenticated flood | `max_pending` 503 `busy`; authenticated cap untouched | US-009 |
| Connection 257 (authenticated) | 503 `busy` without queueing | US-009 |
| Refused destination is attacker-chosen text | Never logged | US-007, US-009 |
| `egress.*` record with `exc_info`, or a record whose formatting fails | Traceback stripped; `handleError` writes `internal_error type=logging` | US-001 |
| Bare LF, control byte in a header value, `Content-Length: 1_0` | 400 `bad_request` (ASCII regex, CRLF only) | US-003 |
| Connection aborted by spec 3 with a reason | Listener writes the one `close reason=` line and counter | US-005 |
| `wait_closed()` blocks at a normal finish | Bounded by the same `idle_timeout`; `slow_reader` | US-006 |
| Upstream answers 413 and closes mid-body | Client input discarded (bounded) before close; 413 delivered | US-006, US-008 |
| IPv6-literal plain-HTTP destination | `Host: [<host>]` (with `:port` off 80) | US-008 |
| `decide` returns `Refused("internal_error")` | `internal_error type=<exc_type>`, 500, counted | US-007 |

## Out of Scope

- TCP listeners, TLS interception, HTTP/2 to the proxy, keep-alive on plain-HTTP connections.
- Session registration, credentials and the per-session cap (spec 3); admin socket and status (spec 4).
- Address fallback after a connect failure.
- A config switch to drop host/IP from `allow` lines (Decisions).
- Forwarding chunked trailers.

## Assumptions

- Browser-side clients reach the proxy over a unix socket via a relay (topology B), so the proxy's
  `asyncio` unix server is the only inbound path.
- One plain-HTTP request per connection is acceptable for render-and-read.
- Spec 5 provisions `/run/forage/egress` (gid 3001, mode 2770) in the image; the proxy and its clients
  share that group via `group_add`.
- Spec 1's `Resolver` runs lookups on its own daemon threads, never the loop's default executor, and
  `close()` stops its workers.

## Technical Considerations

- Port, don't import: `spikes/` is deleted by T4.4 and must not become a dependency.
  `tests/spike_browser_egress/test_proxy.py` (899 lines) is a checklist of behaviours worth porting as
  tests.
- Socket tests use `short_socket_dir` (US-004), never `tmp_path`: measured 111+ bytes on macOS, over the
  104-byte `sun_path` limit.
- The autouse `pytest-socket` guard blocks loopback TCP. Every upstream in tests goes through the
  injected `open_upstream` (in-memory streams or `socket.socketpair()`); unix sockets are allowed
  (`tests/conftest.py:101`).
- `asyncio.run` joins the default executor at exit; that is why lookups must never use it.

## Related Documentation

- `spikes/browser_egress/proxy.py` (`EgressProxy` :497, `_run` :688, `_connect_tunnel` :903,
  `_forward_plain` :948, `Bounds` :164, `REFUSE_REASONS` :82, `_start_unix` :1081)
- `mcp_relay.py` (`LibraryLogFilter` :102, `configure_logging` :135, `_RelayArgumentParser`)
- `pipeline/config_overlay.py` (`_SAFE_KEY` :41, `merge_config_overlay` :166)
- `docs/spikes/browser-egress.md` §4 "T4.3 — proxy"
- `kit_tools/arch/DECISIONS.md` 2026-09-01 "Closed log vocabularies"

## Implementation Notes

## Refinement Notes

### Research Findings

**Decision:** Treat every non-80 CONNECT port as TLS-only (5-byte TLS record header).
**Rationale:** The spike raw-tunnelled port 80 and checked only 443. With operator-configurable ports,
a raw tunnel to any allowed port would carry arbitrary protocols. A full record header is a better bar
than one `0x16` byte; it is still not a protocol proof.
**Alternatives considered:** A per-port TLS flag. Rejected for now: more config, and no measured need.

**Decision:** One idle clock per tunnel, byte caps per direction, a separate slow-reader limit.
**Rationale:** Per-direction idle clocks would cut every TLS download at `idle_timeout` (the upload is
silent). The spike's real defect was one shared byte counter.

**Decision:** No TCP listener.
**Rationale:** Topology B reaches the proxy over a unix socket; the spike's `parse_bind` existed to stop
a wildcard bind, which is moot without TCP.

**Finding (measured by round-1 reviewers):** `server.wait_closed()` never returns with an idle client,
and `asyncio.run` joins a stuck default-executor thread (40 s observed). Hence tracked handles, abort,
bounded wait, and no default executor. Round 2 re-measured the design: shutdown under 10 ms with three
parked clients and a stuck daemon thread.

**Finding (measured):** `asyncio`'s own logger emits tracebacks with exception text; a source scan of
`logger.*` calls cannot see them. Hence the root filter and loop exception handler. Round 2 measured
that `sys.excepthook`, `threading.excepthook` and `sys.unraisablehook` bypass the filter (6 sentinel
hits), hence the process hooks.

**Finding (measured):** under umask 0 the socket is 0777 between bind and `chmod`; a second server can
unlink and steal a live socket path.

**Finding (measured, round 2):** `transport.abort()` on a normal finish dropped 33,344 of 1,000,000
bytes for a slow reader; a default Node v22 `http` server returned 0 bytes when the client half-closed
after the body; the default `StreamReader` limit raises `LimitOverrunError` at 65540 bytes.

### Scope Adjustments

- Round 1 split the old five stories into eight.
- Round 2 split the old US-004 into the socket helper (US-004) and the server shell (US-005), moved
  `EgressMetrics` into US-001 so counters exist before the stories that increment them, and moved the
  catch-all into the server shell. Nine stories.

### Decisions Made

- **Dial before the 200** for CONNECT, so connect failures are client-visible; `not_tls` and later
  outcomes are log + counter only (Token delivery table).
- **Strict plain-HTTP framing** rather than refusing bodies, so T4.5 form posts over `http://` stay
  possible; one request per connection; trailing client bytes end the connection; upstream is never
  half-closed; the response is read concurrently with the body.
- **`allow` lines keep host and IP** as deliberate operator audit data ("logged and counted" in the
  vision); refused hosts are never logged. Spec 6 documents it and its retention implications.
- **Two global limits** (`max_pending`, `max_connections`); spec 3 adds the per-session cap.

## Clarifications

### Session 2026-12-28

- **Q:** Packaging? **A:** Same image, new command (`python -m egress serve`).
- **Q:** Ports? **A:** 80 and 443 by default, operator-configurable.

### Session 2026-12-28 (validate-epic round 1)

- **CONNECT order:** decide → admit → dial → 200 → TLS record check → pump. Pre-200 refusals carry
  `X-Egress-Refused`; `not_tls`, caps, idle, lifetime, slow reader are log + counter only.
- **Idle semantics:** one idle clock per tunnel; per-direction byte caps; `slow_reader` for a blocked
  drain.
- **Shutdown:** every connection handle tracked and aborted; bounded wait; resolver not joined;
  `os._exit` backstop; unlink tolerates a missing file.
- **Logging:** root filter rewrites foreign records; loop exception handler logs only the type; tests
  capture the root logger.
- **Tokens:** `egress/tokens.py` is the single registry, created in US-001, extended in place by spec 3.
- **Auth seam:** `Refusal(token, status, challenge)`, `SessionContext.admit/release`,
  `ConnectionHandle.abort()` (transport abort + task cancel) defined here for spec 3.
- **Sockets:** bind under a restrictive umask in spec 5's 2770 directory; stale = connect refused.
- **Plain HTTP:** strict CL/TE framing, one request per connection, trailing bytes never forwarded.
- **Limits:** `max_pending` (pre-auth + background) and `max_connections` (authenticated).

### Session 2026-12-28 (validate-epic round 2)

Applied the epic's binding round-2 interface contract (`R2_FIX_DECISIONS.md`):
- **Decision seam:** `decide(raw_host, port, config, resolver, *, session_denied)` returns
  `Allowed(host, pin)`; the `Host` header, `allow` line and denylist matching use `allowed.host`; the
  dial takes only `allowed.pin` via `open_upstream(pin, *, timeout)`, which keeps an IPv6 scope id.
- **Config:** every listener key is a direct leaf of `egress:` (the nested `bounds:` block is gone);
  `serve` uses spec 1's `load_proxy_config()`; `Bounds` is unvalidated so tests build sub-floor values.
- **Tokens:** `TOKEN_DELIVERY` maps a token to a **set** of deliveries; `TOKEN_STATUSES` gives
  per-token status sets; session status rules fixed (absent header 407, bad credential 403
  `no_session`, revoked 403 `session_closed`, per-session cap 503 `session_busy`; no
  `session_denied`). Registry wire tokens stay in spec 3's `registry_protocol`.
- **Logs:** `LOG_FORMATS` exported; `close reason=` added for post-response ends; interpreter hooks
  installed.
- **Pump:** normal finish drains then closes (abort only on limits, refusals, revoke, shutdown);
  framed-body mode for plain HTTP; upstream never half-closed; response read concurrently with the
  body; no injected clock.
- **Parser:** explicit `StreamReader` limit; header-name token grammar; `Connection` naming a framing
  header refused; proxy writes its own framing; trailers discarded.
- **Server:** `bind_unix_socket` and `short_socket_dir` (US-004) reused by specs 3–5; cancellation is a
  normal close; EOF before any byte is a silent `client_gone`; early refusals drain and discard before
  close; SIGTERM test runs a test-only entry script; thread-based `os._exit(1)` backstop.
- **Metrics:** `EgressMetrics` moved to US-001; `active: {open, pending}`; spec 4 mirrors totals only.
- **Not taken:** a separate background-listener limit (shared `max_pending`, stated as availability
  only); forwarding chunked trailers.

### Session 2026-12-28 (validate-epic round 3)

- **Config seam:** `parse_listener_config(config)` runs inside spec 1 US-006's `load_proxy_config()`
  and fills `ProxyConfig.listener` / `.bounds`; `BOOT_TOKENS ⊇ PROXY_CONFIG_TOKENS`. The proxy has no
  separate overlay line: `egress_started` carries `overlay=<unset|n>`.
- **Abort seam:** `ConnectionHandle.abort(reason=None)` (first reason kept, must be post-response
  deliverable) and read-only `handle.task`. The listener writes the one `close reason=` line and
  counter for an aborted connection; spec 3 logs nothing per connection. `release` is called once.
- **`EgressServer` extension points:** `add_listener`, tracked handles, `on_shutdown`,
  `add_background_task`, `add_started_fields`; test factory `tests/egress_helpers.make_server`.
- **Pump:** drain + close + `wait_closed` under one `idle_timeout` (`slow_reader` on expiry);
  `slow_reader` vs `idle_timeout` precedence stated; on upstream EOF with unread client input, discard
  it (bounded) before closing so an early 413 arrives.
- **Plain HTTP:** IPv6 literals are bracketed in `Host:`.
- **Logging:** `egress_decide_internal_error —` removed; `Refused("internal_error")` logs
  `internal_error type=`; `exc_info` stripped from `egress.*` records; `handleError` and
  `raiseExceptions=False`; `configure_logging()` idempotent with a `restore_logging` fixture.
- **Parser:** CRLF only, control bytes refused in header values, ASCII-regex numbers with digit caps.

## Open Questions
