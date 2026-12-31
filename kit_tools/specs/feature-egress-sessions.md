---
feature: egress-sessions
status: active
session_ready: true
depends_on: [egress-listener]
vision_ref: "T4.3 — Egress proxy: per-session identity over an authenticated registration channel (DECISIONS 2026-12-24 Q3)"
type: epic-child
size: L
epic: forage-egress-proxy
epic_seq: 3
epic_final: false
created: 2026-12-28
updated: 2026-12-28
---

# Feature Spec: Egress Sessions — Registration Channel and Per-Session Credentials

## Overview

A forward proxy sees `CONNECT host:port` and nothing else, so a connection's session must be supplied.
DECISIONS 2026-12-24 (Q3) chose per-session proxy credentials. They are issued over a registration
unix socket that only the controller (T4.4) and the proxy mount.

This spec builds:
- one small wire module shared by server and client (`egress/registry_protocol.py`);
- the session table, with leases and tombstones;
- the registration socket server, with HMAC authentication and the replay protection the spike lacked;
- `Proxy-Authorization` checking with a 407 challenge, on CONNECT and plain-HTTP alike;
- revoke and lease expiry, which **abort** every connection a session owns;
- the wiring of all of it into `python -m egress serve`;
- a typed client module that T4.4's controller and spec 5's conformance stand-in import.

The registration payload is the T4.1 `SessionPolicy` snapshot (`pipeline/session_policy.py`, DECISIONS
2026-12-27 item 4). The proxy enforces its `denied_hosts` by union with the operator's denylist
(spec 1 `decide()`), so a snapshot can only narrow. The origin sets are the browser layer's job (T4.5).

**Threat model for the registry socket.** The socket lives in its own 2770 directory owned by group
`forage-egress-registry` (gid 3002, spec 5). Any process in that group can connect; only a holder of
the registry key can produce an accepted message. The replay adversary is a process that can read a
past message (a captured log, a debugging tap, a co-tenant in the group) but does not hold the key.

## Goals

- No connection is carried without a live, registered session credential (owner ruling 8).
- The proxy issues session ids and secrets, so ids are never reused and the controller never chooses
  one.
- A captured registration message cannot be replayed: a nonce, a timestamp window, and a process-start
  floor so a restart does not reopen the window.
- Revoking a session, or letting its lease lapse, aborts every connection it owns (CONNECT tunnels,
  plain-HTTP forwards, and connections still dialling) before the revoke is acknowledged, including a
  connection whose peer has stopped reading.
- No secret, registry key, MAC, nonce, snapshot or `Proxy-Authorization` value ever appears in a log,
  a refusal or an exception.

## Protocol semantics (normative; US-001, US-003, US-007)

| Op | Session state | Reply |
|---|---|---|
| `register` | n/a | `{"ok": true, "id", "secret", "expires"}`; or `bad_snapshot` / `bad_lease` / `too_many_sessions` |
| `renew` | live | `{"ok": true, "expires"}`; expiry becomes `now + lease` (not added to the old expiry); `lease` bounded per call by `min_lease_seconds`..`max_lease_seconds`, else `bad_lease`. Total lifetime is unbounded by design: a long browser session renews. |
| `renew` | closed (revoked, or `now >= expires_at` even if not yet reaped) | `session_closed` — a closed session is never resurrected |
| `renew` | unknown (never issued, or tombstone evicted) | `unknown_session` |
| `revoke` | live | aborts the session's connections, then `{"ok": true}` |
| `revoke` | closed | aborts any connections still tracked for it (a lapsed session the reaper has not reached yet), then `{"ok": true}` (idempotent; teardown after a lapse is the happy path) |
| `revoke` | unknown | `unknown_session` |

- **Lost register reply.** If the controller's read times out, the session still exists and counts
  against `max_sessions` until its lease lapses. The message cannot be resent (it would be `replay`).
  The controller registers again with a fresh nonce; the orphan expires on its own. The guidance for
  T4.4 is a short first lease, renewed once the reply is in hand.
- **Restart.** Sessions are not persisted. After a proxy restart every previously issued credential is
  refused `no_session` (the new table never saw it) and its open connections died with the process.
  The controller re-registers. Messages stamped before the new process started are refused `stale`.
- **Strict field types** (each violation is `malformed`; `mac`'s shape is checked before the MAC, every
  other field after it):
  - `op` ∈ {`register`, `renew`, `revoke`};
  - `nonce`: exactly 32 lowercase hex chars;
  - `ts`, `lease`: `type(x) is int` (no `bool`, no float, no `1.0`), `ts` > 0;
  - `id`: exactly 32 lowercase hex chars;
  - `mac`: exactly 64 lowercase hex chars (checked **before** `hmac.compare_digest`, which raises
    `TypeError` on non-ASCII text; a non-string or malformed `mac` is `malformed`);
  - `snapshot`: a JSON object;
  - exactly the op's fields, no extras, no duplicates at any depth; `NaN`/`Infinity` refused.

## User Stories

### US-001: The shared registry wire module

**Priority:** P1

**Description:** As both the registry server and its client, I want one dependency-light module that
owns the message format, the MAC, the field rules, the token tuples, the credential type and the key
format, so the two sides cannot drift.

**Independent Test:** Can be fully tested by calling the module's pure functions on hand-built
messages; delivers canonicalisation, signing, verification, strict decoding and key parsing with no
socket.

**Implementation Hints:**
- **Module** `egress/registry_protocol.py`. Imports only the stdlib and `pipeline.session_policy`
  (measured: importing that loads neither torch nor `retrieval_app`). It must not import
  `egress.registry`, `egress.sessions`, `egress.config` or any listener module.
- **Canonical form.** `canonical(fields: Mapping[str, object]) -> bytes` =
  `json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
  allow_nan=False).encode("ascii")`. It is applied to every field except `mac`, **including the nested
  `snapshot` object**, so the snapshot travels as a JSON object, not as an escaped string (an escaped
  string grew a valid snapshot by 10–12%, measured in round 1, and broke the size cap).
- `sign(key, fields) -> str` (HMAC-SHA256 hex) and `verify(key, fields, mac) -> bool`. `verify`
  returns `False` without calling `hmac.compare_digest` unless `mac` is a `str` matching
  `^[0-9a-f]{64}$` (`compare_digest` raises `TypeError` on non-ASCII `str`, measured).
- **Strict decode.** `decode_line(line: bytes) -> dict[str, object]` uses `json.loads` with an
  `object_pairs_hook` that refuses duplicate keys at any depth and a `parse_constant` that refuses
  `NaN`/`Infinity` (the same pattern as `session_policy._load`, :448–:470). It never chains the decoder
  exception (that holds the input). Failure → `ProtocolError("malformed")`. It also maps
  `RecursionError` (deeply nested JSON — not a `ValueError`; measured on a 1 MiB nested line),
  `TypeError` and `UnicodeDecodeError` to `malformed`, so no hostile line can escape as an unhandled
  exception before the MAC check.
- `validate_fields(message) -> ...` enforces the Protocol semantics table's field types. It is called
  only after `verify` passes (the server's ordering, US-003).
- `snapshot_bytes(obj) -> bytes` = `canonical(obj)`; the server passes that to
  `session_policy.parse`, which enforces `MAX_SNAPSHOT_BYTES` on it.
- **Size constant.** `MAX_LINE_BYTES = 262144` (256 KiB), excluding the terminating newline.
  `session_policy`'s count caps (`MAX_ORIGINS_PER_SET` 64 per set, `MAX_SESSION_DENIED` 256) hold the
  largest **valid** snapshot to about 105 KB in canonical form (measured in round 2), far below
  `MAX_SNAPSHOT_BYTES` (1 MiB). 256 KiB covers the largest valid snapshot plus the envelope (under 300
  bytes) with more than 2× headroom, and bounds the pre-MAC decode/HMAC cost of one hostile line to a
  quarter of what a 1 MiB cap allowed (25–39 ms per 1 MB line was measured on the event loop the data
  plane shares). The module docstring records this derivation.
- **Tokens** (closed tuples, `Literal` + tuple each):
  - `REGISTRY_REASONS` (server replies): `bad_mac`, `malformed`, `oversize`, `stale`, `replay`,
    `registry_busy`, `registry_unavailable`, `bad_snapshot`, `bad_lease`, `too_many_sessions`,
    `unknown_session`, `session_closed`;
  - `CLIENT_REASONS` (raised by the client only, never sent by the server): `registry_unreachable`,
    `registry_timeout`, `registry_bad_reply`;
  - `REGISTRY_COUNTER_KEYS: tuple[str, ...] = ("ok", *REGISTRY_REASONS)` lives **here** (round 3), not
    in `egress/registry.py`, so spec 4's `egress.status` imports it from this stdlib-plus-
    `session_policy` module without pulling in the server.
- **`SessionCredential`**: a frozen dataclass `(id: str, secret: str, expires_at: int)` whose
  `__repr__` and `__str__` redact the secret; `proxy_authorization()` returns `"Basic " +
  base64(id:secret)`. The table (US-002) returns it and the client (US-007) returns it: one class.
- **Key format.** `parse_key(data: bytes) -> bytes`: the file's bytes minus at most one trailing
  `b"\n"`, at least 32 bytes, used verbatim as the HMAC key. Raises `ProtocolError("key_invalid")` with
  no length or content in the message.
  - `generate_key() -> bytes` returns the file contents a new key is written as: 64 lowercase hex chars
    from `secrets.token_hex(32)` plus `b"\n"`. Spec 5's `keygen` calls it (it does not invent its own
    format), and `parse_key(generate_key())` round-trips.
  - `key_from_file(path) -> bytes`: `os.open(path, O_RDONLY | O_NOFOLLOW)`, `fstat` the descriptor; not
    a regular file, or group- or world-**writable** (`st_mode & 0o022`) → `ProtocolError("key_unsafe")`
    (group-**readable** 0440 is the shipped mode and is accepted); then read and `parse_key`. A missing
    or unreadable file raises `ProtocolError("key_unavailable")`. The server and client both use these
    functions.
  - Key tokens: `KEY_REASONS = ("key_unavailable", "key_invalid", "key_unsafe")`.
- No logging in this module.

**Acceptance Criteria:**
- [ ] `canonical` is key-order independent, compact and ASCII, and covers the nested snapshot object
      (a test reorders keys at both levels and gets identical bytes)
- [ ] `verify(key, fields, sign(key, fields))` is true; flipping one byte of any field, of the nested
      snapshot, or of the MAC makes it false
- [ ] `decode_line` refuses non-JSON, non-object top level, a duplicate key at the top level, a
      duplicate key inside `snapshot`, and `NaN`, each as `malformed`, and the raised exception's
      `__cause__` and `__context__` are `None`
- [ ] `validate_fields` refuses each row of the strict-type list (one parametrised case per row,
      including `ts=true`, `ts=1.0`, `lease="60"`, a 31-char nonce, an uppercase-hex id, an extra
      field) as `malformed`
- [ ] The largest valid snapshot (64 read and 64 act origins, each at the maximum host length `parse`
      accepts, and 256 denied hosts of 253 characters), wrapped in a signed register message, is at most
      `MAX_LINE_BYTES`; the test prints its size so the headroom is visible
- [ ] `decode_line` on 100 000 nested `[` characters, on invalid UTF-8, and on a top-level number each
      raise `ProtocolError("malformed")` (no `RecursionError` or `TypeError` escapes)
- [ ] `verify` returns `False` (and raises nothing) for a `mac` of `None`, `123`, `"é"*64`, 63 hex
      chars and 64 uppercase hex chars
- [ ] `parse_key`: 32 bytes accepted; 31 refused; `b"<64 hex>\n"` yields the 64 bytes; `b"x"*40 +
      b"\n\n"` keeps one newline; the exception text contains neither the bytes nor a length
- [ ] `parse_key(generate_key())` returns 64 bytes; two calls differ
- [ ] `key_from_file`: a 0440 and a 0400 regular file load; a 0460 (group-writable) file, a 0442
      (world-writable) file, a symlink and a directory each raise `key_unsafe`; a missing path raises
      `key_unavailable`; no exception text contains the path's contents
- [ ] `repr(cred)` and `str(cred)` do not contain the secret; `proxy_authorization()` round-trips
- [ ] A subprocess import of `egress.registry_protocol` leaves none of `retrieval_app`, `torch`,
      `egress.registry`, `egress.sessions` in `sys.modules`
- [ ] Tests written/updated for new functionality (`tests/test_egress_registry_protocol.py`)
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .` and `uv run ruff format --check .` pass
- [ ] `uv run pyright` reports 0 errors

---

### US-002: Keep the session table, with its config

**Priority:** P1

**Description:** As the proxy, I want a bounded table of live sessions with leases and tombstones,
configured from flat `egress.*` keys, so every connection maps to a live session or is refused.

**Independent Test:** Can be fully tested by calling the table's methods with an injected monotonic
clock, and the config parser on YAML fragments; delivers register, renew, revoke, expire and
authenticate without any socket.

**Implementation Hints:**
- **Module** `egress/sessions.py`. Port the pure parts of `spikes/browser_egress/sessions.py`
  (`SessionTable` :105, `authenticate` :189), with these changes:
  - **Proxy-issued identity.** `register(snapshot, lease_seconds, now, wall_now) ->
    SessionCredential`:
    - `id` = `secrets.token_hex(16)`, regenerated if it collides with a live id or a tombstone (so an
      id is never reissued while the table remembers it); `secret` = `secrets.token_urlsafe(32)`.
    - Capacity counts only live sessions (`now < expires_at`); a lapsed session not yet reaped does not
      block a new registration.
    - Store only `sha256(secret)`, compared with `hmac.compare_digest`.
  - **Clocks.** The table runs on an injected **monotonic** `now` (float seconds) for leases and the
    reaper. The wire `expires` is computed once at reply time as `int(wall_now + remaining_lease)`.
    The table never reads a clock itself.
  - **Snapshot.** `register` takes a parsed `SessionPolicy`. The table keeps `denied_hosts` (a
    frozenset) for `decide()`; the rest is stored, not enforced (origin sets are T4.5). Say so in the
    module docstring.
  - **Tombstones keep the secret digest.** `authenticate(id, secret, now)` returns `live` / `closed` /
    `unknown`. The secret is checked first in **every** state: a wrong secret for a live **or** closed
    id is `unknown`, so the reply never reveals that an id exists (ids are not secret: they are in
    every `allow` line). The tombstone set is bounded at 4 × `max_sessions`; an evicted id becomes
    `unknown`.
  - `is_live(id, now)` (no secret; the registry and the liveness step use it), `renew(id, lease, now,
    wall_now)` and `revoke(id, now)` follow the Protocol semantics table. A session with `now >=
    expires_at` is closed whether or not `expire` has run yet.
  - `expire(now) -> list[str]` moves lapsed sessions to tombstones and returns their ids.
  - **Read accessors for spec 4:** `live_count(now) -> int` and the `max_sessions` property. The
    `SessionsStatus` dataclass (US-006) is defined in this module.
  - Pure: no logging, no sockets, no clock reads.
- **Config.** All keys are **direct leaves of `egress:`** (no nested block: `merge_config_overlay`
  replaces a nested block whole, measured in round 2). The parser is
  `sessions_settings_from_config(config) -> SessionsConfig` (whole merged mapping, parameter named
  `config`, literal key reads); this story adds its call to spec 1 US-006's `_parse_sections` and the
  `sessions: SessionsConfig` field to `ProxyConfig` (default: the shipped values). Same boot-refusal
  rules:
  ```yaml
  egress:
    max_sessions: 64                    # 1..1024
    max_lease_seconds: 900              # 60..3600
    max_connections_per_session: 64     # 1..4096, clamped to egress.max_connections (spec 2)
    registry_socket_path: /run/forage/egress-registry/registry.sock
    registry_key_file: /run/forage/egress-key/registry.key   # spec 5 owns the volume
  ```
  - `min_lease_seconds` is a module constant (30), not configurable.
  - Out of range, `bool`, or non-int for the three integers → `SessionsInvalid` (the
    `EgressConfigError` subclass for `sessions_invalid`),
    a boot refusal like spec 1's `dns_timeout_seconds`. These are ceilings an operator can check, not
    fail-closed allowlists, so they do not use the soft-closed path. An unknown `egress.*` leaf is
    spec 1's `egress_unknown_key` (the keys join `KNOWN_CONFIG_KEYS`, so the derived set covers them).
  - `max_connections_per_session` above `egress.max_connections` is **clamped** to it (not refused:
    lowering the global cap must not break boot over a key the operator never set). `SessionsConfig`
    holds the configured value; the effective value is `effective_session_cap(cfg) =
    min(cfg.sessions.max_connections_per_session, cfg.bounds.max_connections)` (a function in
    `egress/sessions.py` over spec 1's `ProxyConfig`), which the authenticator uses, and US-006
    registers an `add_started_fields` provider adding `session_cap=clamped` (or `session_cap=ok`) to
    `egress_started`.
  - `registry_socket_path` and `registry_key_file`: a non-empty string holding an absolute path, else
    `RegistryPathInvalid` (`registry_path_invalid`). The socket path's length is checked at bind
    (US-003, spec 2's `socket_path_too_long`).
  - **Distinct directory, as a cross-check.** This story appends `check_registry_dir` to spec 1
    US-006's `_CROSS_CHECKS`: `registry_socket_path` equal to the proxy or background socket path, or
    in the same directory as either, raises `RegistryPathInvalid`. Spec 4 US-001 appends the
    four-socket `socket_dirs_shared` check after it, so a registry/proxy clash reports
    `registry_path_invalid` and only an admin clash reports `socket_dirs_shared`.
  - `sessions_invalid` and `registry_path_invalid` join spec 1's `EGRESS_CONFIG_TOKENS` (and so spec
    2's `BOOT_TOKENS`).
  - The new keys join spec 1's guards in the same story: `KNOWN_CONFIG_KEYS`, rows in the `### The
    \`egress:\` block` table of `docs/configuration.md` (columns `| Key | Default | Allowed range |
    Purpose |`), a security classification per key in `tests/test_contract_metrics.py`, and the
    shipped `config.yaml` values equal the code defaults.

**Acceptance Criteria:**
- [ ] `register` returns a 32-hex-char id and a secret of at least 43 characters; with
      `secrets.token_hex` monkeypatched to return a live id, then a tombstoned id, then a fresh value,
      `register` returns the fresh value
- [ ] With `max_sessions` live sessions of which one has lapsed but not been reaped, a new register
      succeeds
- [ ] After `register`, a recursive walk of `vars(table)` (dicts, lists, sets, frozensets, tuples,
      dataclass fields) finds no `str` or `bytes` equal to the issued secret or its UTF-8 encoding, and
      `repr(table)` does not contain it
- [ ] `authenticate` returns `live` for the right secret on a live id, `closed` for the right secret on
      a revoked or lapsed id, and `unknown` for a wrong secret on a live id, a wrong secret on a closed
      id, and a never-issued id
- [ ] At `now == expires_at` (before `expire` runs), `authenticate`, `is_live` and `renew` all treat
      the session as closed
- [ ] `renew` on a live id sets expiry to `now + lease`; `renew` with a lease of 29 or
      `max_lease_seconds + 1` → `bad_lease`; `renew` on a closed id → `session_closed`; on an unknown
      id → `unknown_session`
- [ ] `revoke` on a live id closes it; on a closed id is a no-op success; on an unknown id →
      `unknown_session`
- [ ] Boundary tests: `max_sessions` (the next register → `too_many_sessions`), lease 30 and
      `max_lease_seconds` accepted with 29 and +1 refused, the tombstone bound (the oldest tombstone
      becomes `unknown`)
- [ ] `expire(now)` returns exactly the sessions whose lease has passed; `live_count(now)` agrees
- [ ] The wire `expires` equals `int(wall_now + lease)` under injected clocks
- [ ] A fresh table refuses a credential issued by another table instance as `unknown` (restart
      semantics)
- [ ] Config: the shipped `config.yaml` yields the defaults above; `max_sessions` 0 and 1025,
      `max_lease_seconds` 59 and 3601, `max_connections_per_session` 0 and 4097, `true` for any of them
      and a string value each raise `SessionsInvalid` (`str(exc) == "sessions_invalid"`) without
      echoing the value;
      a relative or empty `registry_socket_path` or `registry_key_file` raises `registry_path_invalid`;
      an unknown `egress.*` leaf raises `egress_unknown_key`
- [ ] `max_connections_per_session: 64` with `egress.max_connections: 8` gives
      `effective_session_cap(cfg) == 8` (the startup-line field is asserted in US-006)
- [ ] `load_proxy_config()` with `registry_socket_path` equal to, or in the directory of, the proxy or
      background socket path raises `RegistryPathInvalid` from `check_registry_dir`
- [ ] An overlay setting only `egress.max_sessions` leaves the other four keys at their shipped values
- [ ] The `test_contract_metrics.py` key guards pass with the new keys
- [ ] Tests written/updated for new functionality (`tests/test_egress_sessions.py`)
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .` and `uv run ruff format --check .` pass
- [ ] `uv run pyright` reports 0 errors

---

### US-003: Serve the authenticated registration socket

**Priority:** P1

**Description:** As T4.4's controller, I want to register, renew and revoke sessions over a unix
socket with messages the proxy authenticates and never accepts twice.

**Independent Test:** Can be fully tested by running `RegistryServer` on a socket under the
`short_socket_dir` fixture (spec 2 US-004) with a recording `on_close` stub and sending signed, unsigned, replayed, stale,
oversize and slow messages from a raw client; delivers the registration channel without the listener.

**Implementation Hints:**
- **Module** `egress/registry.py`:
  `RegistryServer(table, key: bytes | None, *, on_close: Callable[[str], Awaitable[int]], clock_wall,
  clock_mono, started_at_wall: float, key_path: Path)`. `key=None` means the key could not be loaded.
  `on_close` is US-005's `abort_and_wait`.
  - **Mounting (round 3).** The server does not bind its own socket in production. It exposes
    `async handle_connection(reader, writer, handle)` (the signature of spec 2 US-005's
    `add_listener` handler) and `close()`. US-006 mounts it with
    `server.add_listener(cfg.sessions.registry_socket_path, registry.handle_connection,
    limit=MAX_LINE_BYTES + 2)` and `server.on_shutdown(registry.close)`, so binding (spec 2's
    `bind_unix_socket`), unlinking and shutdown aborts come from spec 2. This story's tests mount
    `handle_connection` on `asyncio.start_unix_server(..., sock=bind_unix_socket(path),
    limit=MAX_LINE_BYTES + 2)` in a small test helper, without the proxy listener.
- **Key state.** `serve` (US-006) loads the key through `registry_protocol.key_from_file`. A missing or
  invalid key does **not** refuse boot: the server binds, answers every message
  `registry_unavailable`, and exposes `key_available: bool` for spec 4's degraded reason
  `registry_unavailable`. With no sessions every connection is refused `no_session`, so this is still
  closed. Never log the key, its length, or the file's contents.
  - **Late key.** While `key is None`, an incoming message first retries `key_from_file(key_path)`, at
    most once per second (monotonic). Once a key loads it is kept for the process's life (rotation is
    a restart). Spec 5's `service_completed_successfully` ordering already prevents the first-boot
    race; this retry makes a proxy that lost it anyway recover without a restart instead of staying
    degraded while reporting healthy.
- **Socket.** Spec 2 US-004's `bind_unix_socket` (umask guard, mode 0660, live-socket probe, lstat
  checks, `sun_path` length check → boot token), always with an explicit reader
  `limit=MAX_LINE_BYTES + 2`; asyncio's default 64 KiB refused a realistic 70 KB line (measured).
- **Distinct directory.** `registry_socket_path` must differ from the proxy and background socket
  paths and must not share their **directory** (a registry socket in `/run/forage/egress` would be
  reachable by every browser-side client in gid 3001) → boot token `registry_path_invalid`, raised by
  US-002's `check_registry_dir` cross-check inside `load_proxy_config()`.
- **Handler tracking.** The server keeps the set of its handler tasks. On shutdown (US-006) it closes
  the listening socket, cancels every handler task and awaits them under one bounded timeout; it never
  relies on `wait_closed()` alone (round 2 measured `wait_closed()` blocking past 3 s with one idle
  registry connection open on Python 3.12).
- **Concurrency cap.** At most 16 concurrent registry connections are served
  (`MAX_REGISTRY_CONNECTIONS = 16`). The 17th gets `registry_busy` by the early-refusal rule below.
  This bounds pre-MAC buffering to 16 × `MAX_LINE_BYTES` (4 MiB).
  - **Discarding connections are bounded too** (round 3): a connection in read-and-discard (a busy
    refusal or an `oversize` reply) holds a slot in a second pool, `MAX_DISCARDING = 16`. An
    `oversize` connection moves from its serving slot to a discard slot. When the discard pool is
    also full, a new connection gets the `registry_busy` line written without waiting for drain and
    is closed at once (the client may see `EPIPE`; accepted, and counted `registry_busy`). Live
    registry connections — and so file descriptors and the 5 s discard timers — are therefore at most
    32, whatever a gid-3002 co-tenant does.
  **Accepted residual:** a co-tenant in gid 3002 that holds 16 idle connections delays registration by
  up to the 5 s read deadline per wave; the group is meant to hold only the proxy and the controller.
- **Framing.** One message per connection: a newline-terminated line, read with `readuntil(b"\n")`
  within 5 s total. One reply line, drained, then close.
  - **Explicit length check.** After `readuntil` returns, a line whose content (excluding the newline)
    exceeds `MAX_LINE_BYTES` is `oversize`. The reader limit alone is off by one (round 2 measured
    `limit=MAX_LINE_BYTES+1` returning a `MAX_LINE_BYTES+1`-byte line whole); `LimitOverrunError` covers
    lines far beyond the limit. Boundary: exactly `MAX_LINE_BYTES` content bytes is accepted.
  - **Early-refusal rule.** Every refusal written before the whole line has been read (`oversize` and
    the 17th-connection `registry_busy`) is: write the reply line, drain it, then read-and-discard
    until EOF or the 5 s deadline, then close. Discarding lets a client that is still writing finish
    and read the reply instead of seeing `EPIPE`/`BrokenPipeError` (measured in rounds 1 and 2,
    including a 300 KB register against a busy registry on macOS).
  - Nothing (or a partial line) by 5 s → `malformed`, then close.
- **Verification order** (each step only if the previous passed; nothing touches the nonce store or
  the table before step 3):
  1. `decode_line` (any failure, including the `RecursionError`/`TypeError` cases US-001 maps) →
     `malformed`; `mac` shape check → `malformed`; then `verify` over every field except `mac` →
     `bad_mac`. Any other exception in this step is caught, logged `internal_error type=<Exc>`, and
     answered `malformed`; it never reaches the loop's exception handler.
  2. `validate_fields` → `malformed`. Then the time checks on **one clock, the wall clock**, with a
     **high-water mark** `wall_hw = max(wall_hw, wall_now)` updated on every message:
     - `ts < floor(started_at_wall)` → `stale` (closes replay across a restart; `ts` is an int, so the
       floor keeps a fresh message signed in the proxy's first second valid — round 2 found the
       int-vs-float comparison refusing it);
     - `ts < wall_hw - 30` or `ts > wall_now + 30` → `stale` (±30 accepted, ±31 refused while the clock
       is steady). Using the high-water mark for the lower bound means a **backward** clock step cannot
       make an old captured message fresh again.
     - **Clock regression is reported** (round 3). The cost of the high-water mark: after a forward
       jump larger than the 30 s window followed by a correction, `wall_hw` stays ahead and every
       fresh message is `stale` until real time catches up. `RegistryServer.clock_regressed` is true
       while `wall_now < wall_hw - 30` (evaluated on each message and at status time), and US-006's
       `SessionsStatus.clock_regressed` carries it to spec 4, which maps it to a proxy degraded reason
       (`registry_clock_regressed`). It is never cleared by resetting `wall_hw`: that would reopen the
       replay window.
  3. Nonce store: purge entries whose own `ts + 30 + 5` (window + margin) is before `wall_hw`; a hit
     → `replay`; full (4096 unexpired) → `registry_busy`, evicting nothing; else insert. Purging by the
     high-water mark and checking staleness against it means a purged nonce always belongs to a
     message step 2 already refuses `stale`, through forward **and** backward clock steps.
  4. Only now interpret the op against the table.
  - A nonce is consumed by every message that reaches step 3, including ones later refused
    `bad_snapshot`, `bad_lease` or `too_many_sessions`: the client always signs a fresh nonce per call.
- **Snapshot.** `session_policy.parse(registry_protocol.snapshot_bytes(obj))`; any `SessionPolicyError`
  → `bad_snapshot`, never logging the parser's token. There is **no** widening check: `decide()` unions
  the session's `denied_hosts` with the operator's denylist, so a snapshot cannot widen anything (the
  round-1 `snapshot_widens` check would have refused every controller registration once an operator
  set `egress.denied_hosts`, which `session_policy.derive` never sees).
- **Revoke ordering.** `revoke` on a live **or closed** session: `table.revoke` (a no-op if closed),
  then `await on_close(id)` (bounded: `asyncio.wait_for(..., 1.0)`; a timeout is logged
  `internal_error type=TimeoutError` and the reply is still sent, because the table already refuses the
  session), then the reply. `on_close` on a closed session aborts any connections still tracked for it
  (a lapsed session the reaper has not reached), so "aborted before acknowledged" holds for both.
- **Log lines.** Add to spec 2's `egress.logs.LOG_FORMATS` in place: `registry ok op=` (field values:
  `op` ∈ {`register`, `renew`, `revoke`}, `session=<32 hex>`) and `registry refuse reason=` (a
  `REGISTRY_REASONS` token). Never the secret, MAC, nonce, ts or snapshot. Spec 2's closed-vocabulary
  scan reads `LOG_FORMATS`, so it covers these.
- **Counters.** `REGISTRY_COUNTER_KEYS` (US-001, `egress/registry_protocol.py`); the server keeps
  one int per key. Spec 4 US-001 serves them as the status
  document's `registry` group. They are separate from the proxy's `refusals` (registry replies are not
  proxy refusals).

**Acceptance Criteria:**
- [ ] A correctly signed `register` returns an id, a secret and an expiry, and the session is live in
      the table
- [ ] A wrong MAC, a non-JSON line, a missing field, an unknown op and each strict-type violation
      return their token, and none changes the table or the nonce store
- [ ] 4096 bad-MAC messages leave the nonce store empty, and a valid message afterwards succeeds
- [ ] Replaying a byte-identical accepted message returns `replay`; a message stamped `now+30` accepted
      at `now` and replayed at `now+60` returns `replay` and at `now+61` returns `stale` (the time check
      runs before the nonce lookup); `ts` at ±30 is accepted and ±31 is `stale`
- [ ] With `started_at_wall = 1000.7`, a message with `ts = 1000` is accepted and `ts = 999` is `stale`
- [ ] Backward step: a message accepted at wall 2000, then the wall clock set to 1990 and later back to
      2040 — the captured message replayed at every point returns `replay` or `stale`, never `ok`; a
      fresh message signed at 1990 while `wall_hw` is 2000 is accepted (within 30 of the mark)
- [ ] With the store full of unexpired nonces, a new valid message gets `registry_busy` and no
      unexpired nonce is evicted; after the clock passes their `ts + 35`, the next message succeeds
- [ ] A register carrying the largest valid snapshot (US-001) succeeds (above the 64 KiB asyncio
      default); a line of exactly `MAX_LINE_BYTES` content bytes is decoded (and refused on content, not
      size); lines of `MAX_LINE_BYTES + 1` and 2 MiB each receive an `oversize` reply line that the raw
      client reads after finishing its write
- [ ] A line of 100 000 nested `[`, a `mac` of `"é"*64`, and a `mac` of `null` each return `malformed`;
      the server keeps serving and no traceback reaches any logger
- [ ] With 16 connections held open, a 17th client writing a 300 KB line reads a `registry_busy` reply
      (not `BrokenPipeError`)
- [ ] With 16 serving and 16 discarding connections held, a 33rd connection is closed within 100 ms
      and `registry_busy` is counted; the number of open server-side registry transports never exceeds
      32 (test over 100 connection attempts)
- [ ] A wall clock stepped forward 120 s for one message and then back sets `clock_regressed` true; a
      fresh message is then `stale`; once the wall clock passes `wall_hw - 30` it is false again and a
      fresh message is accepted
- [ ] `registry_socket_path` equal to the proxy socket path, or in the proxy socket's directory, refuses
      boot with `registry_path_invalid` (through US-002's cross-check)
- [ ] With `key=None` and a valid key file created afterwards, the next message more than 1 s later
      loads it and succeeds; messages within that second do not re-read the file
- [ ] `close()` with one idle and one half-written registry connection returns within 1 s and leaves no
      pending handler task
- [ ] `REGISTRY_COUNTER_KEYS` is importable from `egress.registry_protocol` in a subprocess that then
      has no `egress.registry` or `egress.server` in `sys.modules`
- [ ] A client that connects and sends nothing gets `malformed` and is closed at 5 s (injected
      deadline); the 17th concurrent connection gets `registry_busy`
- [ ] Renew and revoke follow every row of the Protocol semantics table (one test per row)
- [ ] Revoke of a live session, and of a lapsed-but-unreaped session, awaits the `on_close` stub before
      the reply is written (the stub records ordering); a stub that never returns delays the reply by at
      most ~1 s and the session is still closed
- [ ] With `key=None`: every op returns `registry_unavailable`, `key_available` is false, and no
      captured log line contains the key file's contents or a key length
- [ ] The socket file is mode 0660 after start; a live socket at the path is not replaced; a regular
      file at the path refuses start
- [ ] Captured logs (all loggers) contain no secret, MAC, nonce or snapshot sentinel, and every line
      matches a `LOG_FORMATS` prefix
- [ ] `REGISTRY_COUNTER_KEYS` counters increment once per reply with the matching key
- [ ] Tests use the `short_socket_dir` fixture for socket paths (macOS 104-byte `sun_path` limit)
- [ ] Tests written/updated for new functionality (`tests/test_egress_registry.py`)
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .` and `uv run ruff format --check .` pass
- [ ] `uv run pyright` reports 0 errors

---

### US-004: Require a session credential on every proxied request

**Priority:** P1

**Description:** As the proxy, I want every request on the main socket (CONNECT and plain HTTP) to
carry a live session's credential, so each connection is attributed, decided under that session's
denylist, tracked for revoke, and capped per session.

**Independent Test:** Can be fully tested in-process with the listener, a table holding a registered
session and a fake upstream via the injected `open_upstream`; delivers attributed connections, the 407
challenge, the per-session cap and connection tracking.

**Implementation Hints:**
- **Module** `egress/session_auth.py`: `SessionAuthenticator(table, clock_mono, *,
  max_connections_per_session)` implements spec 2's `Authenticator` seam, and a
  `SessionConnections` registry (`id -> set[ConnectionHandle]`).
- **Seam contract with spec 2** (spec 2 owns the listener side; this is what spec 3 relies on):
  - `authenticate(headers) -> SessionContext | Refusal` runs **before** `decide()` and before any
    dial, for CONNECT and for plain HTTP (plain HTTP is one request per connection, so one
    authentication per connection). It checks the credential only.
  - `ctx.admit(handle) -> Refusal | None` runs after `decide()` and **before** the dial (spec 2
    US-007 CONNECT step 3, US-008 plain HTTP likewise). It is where liveness, the per-session cap and tracking happen.
  - `handle` is the listener's per-connection object; `handle.abort(reason)` calls
    `transport.abort()` on the client transport and on the upstream transport if one exists, and
    cancels the connection task `handle.task` (which cancels a dial in progress). The listener, not
    this spec, writes the one `close reason=<reason>` line and counter for an aborted connection
    (spec 2 US-005).
  - `Refusal(token, status, challenge)`; when `challenge` is true the listener writes `407`,
    `Proxy-Authenticate: Basic realm="forage-egress"` and `X-Egress-Refused: no_session`, logs
    `challenge` instead of a refuse line, and counts it under `refusals.no_session`. Statuses follow
    the epic-wide rule: header absent → 407 `no_session`; present but bad/unknown → 403 `no_session`;
    closed session → 403 `session_closed`; per-session cap → 503 `session_busy`.
  - The `SessionContext` (`session_id`, `denied_hosts`) is released with `ctx.release(handle)` in the
    listener's `finally`. **`release` is idempotent** (round 3): it discards the handle from the
    session's set if present and is a no-op otherwise — for a handle never admitted, for a second
    call, and for a handle `abort_session` already popped.
- **Liveness and tracking in one step.** In `admit`, check `table.is_live(id, now)` (else
  `session_closed`), check the per-session cap (else `session_busy`), and add `handle` to the
  session's set **synchronously, with no `await` between**. Because `admit` runs before the dial
  (not after it, as the spike's `_admit` did), a revoke acknowledged before `admit` makes `admit`
  refuse, and a revoke after `admit` finds the connection tracked and aborts it (cancelling a dial in
  progress): no SYN leaves after the revoke is acknowledged. A revoke during `decide()`'s DNS lookup is
  caught by `admit`'s liveness check.
- **Header cases at `authenticate`** (each a test row):

  | `Proxy-Authorization` | Result |
  |---|---|
  | absent | 407 challenge |
  | present but empty | 403 `no_session` |
  | scheme not `Basic` (case-insensitive match on `basic`) | 403 `no_session` |
  | base64 invalid, non-canonical (`base64.b64decode(..., validate=True)`, re-encode must match), or padding wrong | 403 `no_session` |
  | decoded value not ASCII, no colon, or more than one colon | 403 `no_session` |
  | id not 32 lowercase hex, or secret outside the `token_urlsafe` alphabet, or value over 256 bytes | 403 `no_session` |
  | well-formed, `table.authenticate` → `unknown` | 403 `no_session` |
  | well-formed, `table.authenticate` → `closed` | 403 `session_closed` |
  | well-formed, `table.authenticate` → `live` | returns the `SessionContext`; then `decide(..., session_denied=ctx.denied_hosts)` |

- **Cases at `ctx.admit`** (after `decide()`, before the dial; each a test row):

  | State | Result |
  |---|---|
  | session closed since `authenticate` (revoked or lapsed) | 403 `session_closed` |
  | live, session at its effective connection cap | 503 `session_busy` |
  | live, under the cap | `None` (admitted and tracked) |

  Duplicate `Proxy-Authorization` headers are spec 2's `bad_request` (it rejects duplicate headers
  before the seam). Only the absent case carries the challenge: Chromium retries a challenged
  connection with credentials, and challenging a wrong credential double-counts (spike `_authenticate`
  :726). Every refusal closes the connection (`Connection: close`), so there is no keep-alive 407 path.
- **Tokens.** Add to spec 2's `egress/tokens.py` in place:
  - `REFUSAL_TOKENS` gains `session_closed` and `session_busy` (and so spec 2's fixed metrics keys).
  - `TOKEN_DELIVERY["session_closed"] = {pre_response, post_response}` (pre-response on a new
    connection; post-response when an established connection is aborted by revoke or expiry — the
    listener's `close reason=` line and counter only);
    `TOKEN_DELIVERY["session_busy"] = {pre_response}`.
  - `TOKEN_STATUSES["session_closed"] = {403}`, `TOKEN_STATUSES["session_busy"] = {503}`;
    `TOKEN_STATUSES["no_session"]` becomes `{403, 407}`.
- The credential never appears in a log, the `allow` line (id only) or any exception. The
  authenticator parses the header value into locals only; neither the `SessionContext` nor a `Refusal`
  holds the header value or the secret, and their `repr` shows the session id at most.

**Acceptance Criteria:**
- [ ] Every row of the header-case table has its own test with the expected status and
      `X-Egress-Refused` token; only the absent row carries `Proxy-Authenticate`
- [ ] A live session's CONNECT and plain-HTTP request are both allowed; their `allow` lines carry the
      session id and never the secret
- [ ] A host in the session's `denied_hosts` but not the operator's is refused `denied_host` for that
      session and allowed for another session
- [ ] With `max_connections_per_session=2`, a third concurrent connection for the same session gets
      503 `session_busy` while another session still connects; after one closes, a new one succeeds
- [ ] After a connection closes (normally, refused, or by error), it is no longer in
      `SessionConnections` (no leak across 100 connections); `ctx.release` called twice, on a
      never-admitted handle, and after `abort_session` popped the set each succeed with no error
- [ ] A recursive walk of the `SessionContext`'s and every `Refusal`'s attributes, and their `repr`,
      finds no sentinel secret or header value; the sentinel is absent from every captured log line (all
      loggers) and exception text across allow, challenge and refuse paths
- [ ] A session revoked between `authenticate` and `admit` (the test revokes inside a stub resolver)
      gets 403 `session_closed` from `admit` and is never dialled
- [ ] `session_closed` and `session_busy` are in `REFUSAL_TOKENS`, `TOKEN_DELIVERY` and
      `TOKEN_STATUSES` as above, spec 2's token-table tests pass, and spec 2's log-vocabulary scan passes
- [ ] Tests use `short_socket_dir` for sockets and the injected `open_upstream` for upstreams
- [ ] Tests written/updated for new functionality (`tests/test_egress_session_auth.py`)
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .` and `uv run ruff format --check .` pass
- [ ] `uv run pyright` reports 0 errors

---

### US-005: Revoke and lease expiry abort a session's connections

**Priority:** P1

**Description:** As the operator's controller, I want revoking a session, or its lease lapsing, to
cut every byte of its traffic at once, even when a peer has stopped reading.

**Independent Test:** Can be fully tested in-process with the listener, `SessionAuthenticator`, real
unix-socket clients (one deliberately not reading) and a fake upstream; delivers abort-on-revoke and
abort-on-expiry.

**Implementation Hints:**
- `SessionConnections.abort_session(id) -> list[asyncio.Task[None]]`: pops the set, calls
  `handle.abort("session_closed")` on each, and returns their `handle.task`s.
  **Abort, never `writer.close()`**: `close()` is a graceful close that waits for the write buffer to
  drain. Round 1 measured a tunnel with 8–50 MiB buffered toward a non-reading peer still open 1.5–2 s
  after `close()`, while `transport.abort()` closed it at once. The spike's `close_session` (:785)
  used `close()`; do not port that part.
- `abort_session` is synchronous (abort and cancel do not await). It **logs and counts nothing**
  (round 3): the listener writes `close reason=session_closed session=<id> kind=<k>` and increments
  `refusals.session_closed` once per aborted connection (spec 2 US-005), so a connection can never be
  logged twice.
- **Wait for the close before acknowledging.** `transport.abort()` marks the transport closing but the
  socket's file descriptor is released on the **next** loop iteration (round 2 measured: `fileno()`
  still valid right after `abort()`, `-1` after one `await asyncio.sleep(0)`; without the yield a
  two-process client saw EOF before the revoke reply in only 12 of 30 runs, with it 30 of 30). So the
  sequence has one home, `SessionConnections.abort_and_wait(id) -> int` (round 3), returning the
  number of connections aborted:
  ```python
  async def abort_and_wait(self, id: str) -> int:
      tasks = self.abort_session(id)             # the handler tasks it cancelled
      await asyncio.sleep(0)                     # let the loop release the aborted fds
      if tasks:
          await asyncio.wait(tasks, timeout=0.5) # bounded; cancelled handlers unwind
      return len(tasks)
  ```
  The registry's `on_close` (US-003) **is** `connections.abort_and_wait`, and the revoke reply is
  written only after it returns. The reaper calls the same function for each lapsed session; nothing
  else calls `abort_session` directly.
- **Reaper.** `Reaper(table, connections, clock_mono, interval=1.0)` in `egress/session_auth.py`,
  with `async run()`: every tick, `for id in table.expire(now): await connections.abort_and_wait(id)`.
  An exception in one tick is logged `internal_error type=<ExcType>` and the loop continues.
  `last_tick_mono` is set to `clock_mono()` **at construction** and advanced **only after a tick
  completes without an exception** (round 3), so a reaper that fails every tick shows a growing
  `reaper_age_s` and trips spec 4's `reaper_stalled`. One `session_reaped session=<id> count=<n>` line
  per lapsed session (a prefix this story appends to `LOG_FORMATS`); the per-connection lines are the
  listener's. Started and cancelled by `serve` through `add_background_task` (US-006).
- The connection task's cancellation (from `abort`) must not be logged as `internal_error`: the
  listener treats `CancelledError` after abort as a normal close.

**Acceptance Criteria:**
- [ ] Revoking a session with one open CONNECT tunnel, one in-flight plain-HTTP forward mid-response
      and one connection still dialling (dialler blocked on an event) aborts all three before the
      revoke reply is received; the dialler is never completed; the next request with that credential
      gets `session_closed`
- [ ] Stalled reader: a client that stopped reading with at least 8 MiB queued toward it observes EOF
      or `ConnectionResetError` before the revoke reply arrives (repeated 30 times, 30 of 30)
- [ ] When `on_close` returns, every aborted connection's client and upstream socket reports
      `fileno() == -1` (the testable form of "closed, not merely closing")
- [ ] A session whose lease lapses has its open tunnel and plain forward aborted within 2 s of expiry
      (injected monotonic clock plus a reaper tick), with exactly one `close reason=session_closed`
      line per connection (written by the listener), one `session_reaped` line for the session, and
      `refusals.session_closed` +2
- [ ] A reaper tick that raises (injected failure) logs `internal_error type=<ExcType>` and leaves
      `last_tick_mono` unchanged; the next successful tick aborts a lapsed session and advances it; a
      freshly constructed reaper's `last_tick_mono` equals the construction-time clock
- [ ] `on_close` is `abort_and_wait` (identity), and `abort_and_wait` returns the number of aborted
      connections; `abort_session` itself writes no log record
- [ ] No `internal_error` is logged for a connection cancelled by an abort, and a revoked connection
      produces one `close reason=session_closed` line, never also a `refuse` line
- [ ] Revoking a session whose lease lapsed before the reaper ran aborts its still-tracked tunnel
      before the `{"ok": true}` reply
- [ ] A sentinel secret is absent from captured logs across the revoke and expiry paths
- [ ] Tests written/updated for new functionality (`tests/test_egress_revoke.py`)
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .` and `uv run ruff format --check .` pass
- [ ] `uv run pyright` reports 0 errors

---

### US-006: Wire sessions into `python -m egress serve`

**Priority:** P1

**Description:** As an operator, I want `serve` to run the registry, the session authenticator and
the reaper with the listener, so the real process (not a hand-assembled test fixture) is closed by
default and registrable.

**Independent Test:** Can be fully tested by starting `serve` in-process with config pointing at
`short_socket_dir` paths and a key file, registering through a raw signed message, and connecting through
the proxy socket; delivers a working end-to-end process. Socket paths come from `short_socket_dir`.

**Implementation Hints:**
- In `egress/__main__.py` `serve` (spec 2 US-002/US-005): from `cfg = load_proxy_config()` (spec 1
  US-006), build the `SessionTable` from `cfg.sessions`, load the key via `key_from_file` (failure →
  `key=None`, degraded, still serving), create `SessionConnections`, `SessionAuthenticator` with
  `max_connections_per_session=effective_session_cap(cfg)` (replacing spec 2's refuse-all default),
  and `RegistryServer` with `on_close=connections.abort_and_wait`. Then wire them only through spec 2
  US-005's extension points:
  - `server.add_listener(cfg.sessions.registry_socket_path, registry.handle_connection,
    limit=MAX_LINE_BYTES + 2)`;
  - `server.on_shutdown(registry.close)`;
  - `server.add_background_task(reaper.run)`;
  - `server.add_started_fields(lambda: {"session_cap": "clamped" if <clamped> else "ok"})`.
- **Startup order:** spec 2 binds every socket (proxy, background, registry) before `egress_started`
  is logged once. **Shutdown order** is spec 2's (within its 5 s SIGTERM budget): listening servers
  close; `registry.close` runs as an `on_shutdown` callback; tracked handles (proxy and registry
  connections) are aborted; the reaper is cancelled and awaited as a background task.
- **Status for spec 4.** `SessionsStatus` (frozen dataclass in `egress/sessions.py`): `live: int`,
  `max_sessions: int`, `key_available: bool`, `reaper_age_s: float` (seconds since the reaper's
  last successful tick, monotonic; a stalled or always-failing reaper shows a growing age),
  `clock_regressed: bool` (US-003; spec 4 maps it to `registry_clock_regressed`). `serve` exposes
  `sessions_status() -> SessionsStatus` and the registry's counter dict keyed by
  `REGISTRY_COUNTER_KEYS`. Spec 4 US-001 serves both; this spec does not add the admin socket.

**Acceptance Criteria:**
- [ ] `serve` with a valid key: a signed register over the registry socket returns a credential, a
      CONNECT through the proxy socket with it is allowed, a revoke aborts that tunnel before the
      reply, and a request without a credential gets 407
- [ ] `serve` with no key file: it starts, registrations return `registry_unavailable`, every proxy
      request is refused, and `sessions_status().key_available` is false
- [ ] SIGTERM with an open tunnel and a pending (idle, connected) registry connection exits within
      5 s, the reaper task and the registry handler are cancelled, and no `internal_error` is logged
- [ ] `sessions_status()` reports `live` and `max_sessions` matching the table, `key_available`
      matching the key state, `clock_regressed` matching the registry, and a `reaper_age_s` that stays
      under 2 s while the reaper runs and grows when the reaper task is cancelled
- [ ] With `max_connections_per_session: 64` and `egress.max_connections: 8`, `egress_started` carries
      `session_cap=clamped`; with the shipped values it carries `session_cap=ok`
- [ ] The registry socket is bound through `add_listener` (the server's `tracked_handles()` includes
      an open registry connection) and is unlinked at shutdown; the reaper runs as a background task
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .` and `uv run ruff format --check .` pass
- [ ] `uv run pyright` reports 0 errors

---

### US-007: Ship a typed registration client

**Priority:** P1

**Description:** As T4.4's controller (and spec 5's conformance stand-in), I want one importable client
that signs, sends and parses registration messages, so no caller hand-rolls the protocol.

**Independent Test:** Can be fully tested against `serve` from US-006 on `short_socket_dir` sockets;
delivers `EgressRegistryClient`. (P1: spec 5's P1 conformance stand-in registers through it.)

**Implementation Hints:**
- **Module** `egress/registry_client.py`, importing only the stdlib, `pipeline.session_policy` and
  `egress.registry_protocol`:
  - `EgressRegistryClient(socket_path: str, key: bytes, *, clock=time.time, timeout=5.0)`;
  - `async register(snapshot: SessionPolicy, lease_seconds: int) -> SessionCredential`;
  - `async renew(session_id, lease_seconds) -> int`;
  - `async revoke(session_id) -> None`.

  Each call opens one connection, builds a fresh nonce (`secrets.token_hex(16)`), `ts` and MAC with
  `registry_protocol.canonical`/`sign`, sends the snapshot as `json.loads(session_policy.serialise(s))`
  (an object), and reads one reply line (with its own `limit=`).
- **Raw-line hook (for spec 5's replay case and tests).** `build_line(op, **fields) -> bytes` returns
  the exact signed, newline-terminated line a call would send (fresh nonce and `ts`), and
  `send_line(line: bytes) -> dict` sends a prebuilt line and returns the parsed reply. `register` /
  `renew` / `revoke` are thin wrappers over the two, so replaying a captured line is "call `send_line`
  twice with the same bytes". Neither logs.
- **Local size check.** A message over `MAX_LINE_BYTES` raises `EgressRegistryError("oversize")`
  without connecting.
- **Errors.** `{"ok": false, "reason": r}` with `r` in `REGISTRY_REASONS` → `EgressRegistryError(r)`.
  Connect failure, or a reset/`BrokenPipeError` before any reply **that is not followed by a readable
  reply line** → `registry_unreachable` (on `BrokenPipeError` the client still tries to read one reply
  line within the timeout, so the server's early-refusal reply wins); no reply within `timeout` →
  `registry_timeout`; a non-JSON reply, a missing field, or a reason not in `REGISTRY_REASONS` →
  `registry_bad_reply`.
- Re-export `SessionCredential`, `key_from_file` and `generate_key` from `registry_protocol` (spec 5's
  `keygen` writes `generate_key()` and its tests read the key back through
  `egress.registry_client.key_from_file`).

**Acceptance Criteria:**
- [ ] Register → CONNECT with `credential.proxy_authorization()` → allowed; renew moves `expires`
      forward; revoke → the next request is `session_closed` (all against `serve`)
- [ ] Each server refusal reachable from a client surfaces as `EgressRegistryError` with the matching
      token; an absent socket raises `registry_unreachable`; a stub server that never replies raises
      `registry_timeout`; a stub that replies garbage or an unknown reason raises `registry_bad_reply`
- [ ] An oversize message raises `oversize` without opening a connection
- [ ] `send_line(build_line("register", ...))` registers; sending the same bytes again returns
      `{"ok": false, "reason": "replay"}`
- [ ] Against a server holding 16 connections, a 300 KB register raises `EgressRegistryError
      ("registry_busy")`, not `registry_unreachable`
- [ ] The client and server use the same `registry_protocol.canonical` function object (identity
      test)
- [ ] A subprocess import of `egress.registry_client` leaves none of `retrieval_app`, `torch`,
      `egress.registry`, `egress.sessions`, `egress.tunnel` in `sys.modules`
- [ ] Tests written/updated for new functionality (`tests/test_egress_registry_client.py`)
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .` and `uv run ruff format --check .` pass
- [ ] `uv run pyright` reports 0 errors

## Edge Cases

| Case | Handling | Story |
|---|---|---|
| Caller-chosen or reused session id | Impossible: the proxy issues ids | US-002 |
| Tombstone evicted | Id becomes `unknown` → `no_session` (still refused) | US-002 |
| Wrong secret for a closed id | `unknown`, so closed ids are not an existence oracle | US-002 |
| Lease lapsed but not yet reaped | Treated as closed by authenticate, is_live and renew | US-002 |
| Invalid session config value | Boot refusal `sessions_invalid` / `registry_path_invalid` | US-002 |
| Per-session cap above the global cap | Clamped, noted `session_cap=clamped` | US-002 |
| Overlay sets one session key | Flat leaves merge one at a time | US-002 |
| Snapshot escaped as a string grows past the cap | Not possible: snapshot is a JSON object; `limit=` set explicitly | US-001, US-003 |
| Oversize message from a client still writing | `oversize` reply, then discard to EOF/5 s so the client reads it | US-003 |
| Client pre-checks size | Client raises `oversize` locally | US-007 |
| Line exactly at, or one byte over, the cap | Explicit length check after `readuntil` | US-003 |
| Deeply nested JSON or non-ASCII `mac` before the MAC check | `malformed`, never an unhandled exception | US-001, US-003 |
| `registry_busy` to a client still writing | Early-refusal rule: reply, drain, discard to EOF/5 s | US-003, US-007 |
| Captured registration replayed | `replay` (nonce kept until its own `ts + 35`), `stale` outside ±30 s | US-003 |
| Replay after a proxy restart | `ts < floor(started_at_wall)` → `stale` | US-003 |
| Message signed in the proxy's first second | Accepted (floor comparison) | US-003 |
| Wall clock steps backward | High-water mark for the staleness lower bound and the nonce purge | US-003 |
| Nonce-store flooding without the key | Impossible: nonce store touched only after MAC and ts pass | US-003 |
| Slow or idle registry clients | 5 s deadline; 16 concurrent connections, then `registry_busy` | US-003 |
| Key missing or short | Proxy serves, refuses all registrations, reports degraded; retries the key file at most once a second | US-003, US-006 |
| Key file group- or world-writable, or a symlink | `key_unsafe`, treated as no key | US-001 |
| Registry socket in the proxy socket's directory | Boot refusal `registry_path_invalid` | US-003 |
| Idle registry connection at SIGTERM | Handler tasks tracked and cancelled | US-003, US-006 |
| Lost register reply | Orphan session expires with its lease; controller registers again | Protocol table |
| Revoke races a new connection | Liveness, cap and tracking in one synchronous step in `ctx.admit`, before the dial | US-004 |
| Revoke while resolving or dialling | Connection already tracked; abort cancels the dial | US-004, US-005 |
| Revoke with a peer that stopped reading | `transport.abort()`, not `close()`; yield one loop iteration so the fd is released before the reply | US-005 |
| Revoke of a lapsed, not-yet-reaped session | Its tracked connections are aborted before the reply | US-003, US-005 |
| Session revoked between `authenticate` and `admit` | `admit` refuses `session_closed`; never dialled | US-004 |
| Plain-HTTP forward in flight at revoke | Tracked like a tunnel; aborted | US-004, US-005 |
| One session floods connections | `max_connections_per_session` → `session_busy` | US-004 |
| Reaper tick raises | Logged, loop continues; `last_tick_mono` does not advance, so spec 4 sees `reaper_stalled` if it keeps failing | US-005 |
| Wall clock jumped forward then corrected | Registrations `stale` until time catches up; `clock_regressed` reported to spec 4 | US-003, US-006 |
| Co-tenant floods busy registry connections | Discard pool bounded at 16; beyond it, close at once | US-003 |
| Connection aborted by revoke or expiry | Listener writes the single `close reason=session_closed` line | US-004, US-005 |
| `release` called twice or for a never-admitted handle | Idempotent no-op | US-004 |
| Chromium retries after a 403 | Only the missing-header case carries the challenge | US-004 |
| Proxy restart | All credentials become `no_session`; controller re-registers | Protocol table, US-002 |

## Out of Scope

- The controller (T4.4). The API never talks to the registry socket.
- Enforcing the snapshot's read and act origin sets (T4.5).
- Key rotation without a restart (documented as: restart both processes).
- Persisting sessions or nonces across a restart.
- Serving session status (spec 4 owns the admin socket; this spec exposes `SessionsStatus`).

## Assumptions

- Controller and proxy share the host kernel clock (containers on one host), so skew is well under
  the ±30 s window and `ts ≥ process start` holds for fresh messages.
- 64 concurrent sessions is the right default (the spike measured up to 10 contexts per browser), and
  64 connections per session leaves headroom under spec 2's global 256.

## Technical Considerations

- `pipeline/session_policy.py` is not a hashed source, and this spec does not edit it.
- Registration happens on a separate socket and volume from the proxy socket, so the browser-side
  container never mounts the registry (`ok:registry-absent-in-browser` in the spike).
- Spec 2 seam this spec relies on (spec 2 US-005 owns it): `authenticate(headers)`,
  `ctx.admit(handle)`, `handle.abort(reason)` and `handle.task`, `Refusal(token, status, challenge)`,
  `ctx.release(handle)`, the `EgressServer` extension points (`add_listener`, `on_shutdown`,
  `add_background_task`, `add_started_fields`), `tests/egress_helpers.make_server`,
  duplicate-header rejection before the seam, `CancelledError` after abort treated as a normal close,
  `egress.sockets.bind_unix_socket`, the `short_socket_dir` fixture, and `TOKEN_DELIVERY` /
  `TOKEN_STATUSES` / `LOG_FORMATS`, which this spec extends in place.
- Spec 1 seam: `load_proxy_config()` (spec 1 US-006) runs this spec's `sessions_settings_from_config`
  and its `check_registry_dir` cross-check; `EGRESS_CONFIG_TOKENS` gains `sessions_invalid` and
  `registry_path_invalid`; `decide(..., session_denied=...)` (spec 1 US-005).
- Spec 4 seam: `SessionsStatus` (including `clock_regressed`) from US-006 and
  `registry_protocol.REGISTRY_COUNTER_KEYS` from US-001; spec 4 US-001 appends the four-socket
  `socket_dirs_shared` cross-check after this spec's `check_registry_dir`.
- Spec 5 seam: `keygen` writes `registry_protocol.generate_key()` with mode 0440 into the
  `/run/forage/egress-key` volume; the conformance stand-in uses `EgressRegistryClient` (P1) and its
  `build_line`/`send_line` hook for the replay case. Expected statuses there follow US-004's tables.

## Related Documentation

- `spikes/browser_egress/sessions.py` (`SessionTable` :105, `authenticate` :189, messages :214–:307),
  `spikes/browser_egress/proxy.py` (`_authenticate` :726, `_admit` :740, `close_session` :785,
  `handle_registry` :850)
- `pipeline/session_policy.py` (`MAX_SNAPSHOT_BYTES` :60, `serialise` :431, `_load` :459, `parse` :541)
- `tests/spike_browser_egress/test_proxy.py:717` (`short_dir`, which spec 2 US-004 ports to `tests/conftest.py` as `short_socket_dir`)
- `docs/spikes/browser-egress.md` §2 "Q3 — session identity"; DECISIONS 2026-12-24, 2026-12-27 item 4

## Implementation Notes

## Refinement Notes

### Research Findings

**Decision:** The proxy issues session ids and secrets in the register reply.
**Rationale:** The spike let callers choose ids, and tombstone eviction allowed reuse. Issuing them
removes reuse and caller-controlled ids, at no cost: the secret crossed the same socket either way.
**Alternatives considered:** Caller-chosen ids with an unbounded used-id set. Rejected: memory grows
without bound.

**Decision:** Nonce + timestamp window for replay protection, both on the wall clock, with nonces
expiring by their own `ts` and a process-start floor.
**Rationale:** The spike's open residual. Mixing a monotonic nonce lifetime with a wall-clock `ts`
check reopened replays at the window edge and after a clock step (round 1, three reviewers). Expiring
a nonce at its own `ts + window + margin` on the same clock makes "nonce forgotten" imply "message
stale". The start floor closes replay across a restart without persisting anything.
**Alternatives considered:** A monotonic sequence number per controller. Rejected: it breaks across a
controller restart without shared state. Monotonic retention of `2 × window + margin`. Rejected: still
two clocks.

**Decision (round 1):** Abort, not close, on revoke and expiry; track connections in `ctx.admit`, before the dial.
**Rationale:** Measured: `close()` left a stalled tunnel open for 1.5–2 s with its buffer intact;
`abort()` closed it at once. Tracking after the dial (the spike's `_admit`) let a dial started before
the revoke complete after it.

**Decision (round 1):** Snapshot as a nested JSON object, explicit `limit=`, oversize drained.
**Rationale:** Measured: asyncio's 64 KiB default refused a 70 KB line; the escaped-string form grew a
snapshot 10–12%; closing on oversize gave the client `EPIPE` instead of the reply.

### Scope Adjustments

- Round 1: US-001 (wire module) and US-006 (wiring into `serve`) added; the old US-003 split into
  US-004 (authentication) and US-005 (revoke/expiry); the client moved to US-007 and P2.
- `snapshot_widens` dropped.
- Round 2: the client returned to P1 (spec 5's P1 CI job needs it); config flattened to direct
  `egress.*` leaves; `MAX_LINE_BYTES` fixed at 256 KiB.

### Decisions Made

## Clarifications

### Session 2026-12-28

- **Q:** What does T4.3 ship for session registration? **A:** The registration server and a typed
  client module; every connection needs a session credential; no credential-free mode.

### Session 2026-12-28 (validate-epic round 1)

- **snapshot_widens** dropped: the controller cannot know `egress.denied_hosts`, set-superset is wrong
  under suffix matching, and `decide()` already unions every denylist.
- **Framing:** snapshot is a JSON object inside the canonical message; `limit=` set to the line cap;
  `oversize` replied and drained; the client checks size locally.
- **Replay:** MAC → field types → `ts` (±30 s inclusive, and not before process start) → nonce
  (expires at its own `ts + 35`, wall clock). Nothing before the MAC touches the nonce store.
- **Revoke/expiry:** `transport.abort()` plus task cancel, covering tunnels, plain-HTTP forwards and
  dials in progress; connections are tracked in `ctx.admit`, before the dial.
- **Protocol semantics** written down: renew sets `now + lease`, never resurrects; revoke of a closed
  session is idempotent success; unknown ids → `unknown_session`; closed → `session_closed`.
- **Tombstones** keep the secret digest; a wrong secret on any id is `unknown`.
- **Shared module** `egress/registry_protocol.py` holds canonicalisation, MAC, tokens,
  `SessionCredential` and the key format, so the client never imports the server.
- **Config** session bounds are boot refusals (`sessions_invalid`); `min_lease_seconds` is a
  constant; a per-session connection cap (`session_busy`) added.
- **Restart** drops sessions; documented; clients re-register.
- **Client** is P2 (reversed in round 2: P1).
- Not taken: refusing registrations when the nonce store is merely busy versus evicting — kept refuse
  (evicting an unexpired nonce reopens a replay). Base64-encoding the snapshot — rejected in favour of
  the object form (no growth at all, and the MAC covers the parsed structure).

### Session 2026-12-28 (validate-epic round 2)

Binding interface names from the epic-wide round-2 decisions are adopted as written.
- **Revoke timing:** `on_close` yields one loop iteration and waits (bounded) for the cancelled handler
  tasks before the reply; AC is `fileno() == -1`, the observable form of "closed".
- **Revoke of a lapsed-unreaped session** aborts its tracked connections too.
- **Pre-MAC robustness:** `RecursionError`/`TypeError`/`UnicodeDecodeError` → `malformed`; the `mac`
  shape is checked before `hmac.compare_digest`.
- **Line cap:** 256 KiB (largest valid snapshot ≈105 KB), with an explicit length check after
  `readuntil` because the reader limit is off by one.
- **Early refusals** (`oversize`, `registry_busy`) all reply, drain and discard to EOF; the client reads
  a reply after `BrokenPipeError` before calling the registry unreachable.
- **Clock:** `ts < floor(started_at_wall)`; a wall-clock high-water mark bounds staleness and purges
  nonces, so a backward step cannot reopen a purged nonce. The replay AC at `now+61` now expects
  `stale` (time check precedes the nonce lookup).
- **Config:** direct `egress.*` leaves; per-session cap clamped (not refused) to `max_connections`;
  absolute-path checks; unknown leaves use spec 1's `egress_unknown_key`.
- **Registry socket:** bound via spec 2's `bind_unix_socket`; must not share the proxy socket's
  directory; handler tasks tracked and cancelled at shutdown.
- **Key:** `generate_key()` defines the format spec 5 writes; `key_from_file` refuses
  writable/non-regular files (`key_unsafe`); a missing key is retried at most once a second, so a
  first-boot race self-heals (spec 5 also orders keygen with `service_completed_successfully`).
- **Seams:** `authenticate` vs `admit` cases split into two tables; statuses follow the epic rule (407
  only for an absent header; 403 bad credential and `session_closed`; 503 `session_busy`);
  `session_closed` has both pre-response and post-200 delivery; registry tokens stay in
  `registry_protocol` with their own `REGISTRY_COUNTER_KEYS`; `SessionsStatus` exported for spec 4;
  log prefixes added to `LOG_FORMATS`; fixture is `short_socket_dir`.
- **Client:** P1; `build_line`/`send_line` raw-line hook for the replay case.
- **Ids:** collision regeneration replaces the vacuous 10 000-iteration test; capacity counts only
  live sessions.
- Not taken: shrinking the stored snapshot to `denied_hosts` only (the rest is small, bounded by
  `max_sessions`, and T4.5 will need it); re-reading the key on rotation (rotation stays a restart).
- Accepted residual: a gid-3002 co-tenant holding 16 idle connections delays registration by up to
  the 5 s deadline; stated in US-003.

### Session 2026-12-28 (validate-epic round 3)

- **Config seam:** `sessions_settings_from_config(config)` runs inside spec 1 US-006's
  `load_proxy_config()` (field `ProxyConfig.sessions`); errors are the `SessionsInvalid` /
  `RegistryPathInvalid` subclasses; the distinct-directory rule is the `check_registry_dir`
  cross-check, run before spec 4's `socket_dirs_shared`. The per-session clamp is
  `effective_session_cap(cfg)`, reported through `add_started_fields`.
- **Abort seam:** `abort_session(id) -> list[Task]` calls `handle.abort("session_closed")` and logs
  nothing; the listener writes the one `close reason=session_closed` line and counter.
  `abort_and_wait(id) -> int` is the single abort-yield-wait sequence, used as `on_close` and by the
  reaper. `TOKEN_DELIVERY["session_closed"]` uses `post_response` (not `post_200`). `ctx.release` is
  idempotent.
- **Wiring:** the registry is mounted with spec 2's `add_listener` (`handle_connection`), closed via
  `on_shutdown`; the reaper runs via `add_background_task`.
- **Registry:** `REGISTRY_COUNTER_KEYS` moves to `registry_protocol.py`; read-and-discard connections
  are bounded (`MAX_DISCARDING = 16`, then close at once); `clock_regressed` reported when the wall
  clock is more than 30 s behind the high-water mark.
- **Reaper:** `last_tick_mono` initialised at construction and advanced only on a successful tick;
  one `session_reaped` line per lapsed session.

## Open Questions
