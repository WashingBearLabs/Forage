<!-- Template Version: 2.6.0 -->
---
feature: impersonated-transport
status: active
session_ready: true
depends_on: [fetch-decoding]
vision_ref: "T2.2 — Forage hardening (fetch fidelity: reach the page a browser reaches)"
type: epic-child
size: L
epic: forage-tls-impersonation
epic_seq: 2
epic_final: false
created: 2026-12-01
updated: 2026-12-01
---

# Feature Spec: Impersonated Transport — A Browser Handshake Behind the Same Fetch Rules

## Overview

`fetch_url` in `pipeline/stage5_url_audit.py` does two jobs in one function:

- **Rules:** the redirect loop, `validate_url` on every hop (SSRF and blocklist), DNS pinning to
  the validated IP, the redirect bound, the `Content-Length` precheck, bounded reading and the
  challenge-header booleans.
- **Transport:** one `httpx.AsyncClient`, the pinned URL, `Host`, SNI, `Accept-Encoding` and a
  rotated User-Agent.

This spec separates them. Then it adds a second transport, `curl_cffi` with
`impersonate="chrome"`, which reproduces Chrome's TLS and HTTP/2 fingerprint and its headers. The
rules stay in `fetch_url`, identical for both transports. Finally it makes the transport
configurable, defaulting to impersonation (owner decision 2026-12-01).

The thelab A/B on 2026-12-01 (`docs/scorecard.md`) took bot-protected content from 16 to 25 of 48,
with no URL worse. That was on curl_cffi 0.11.4; this spec ships ≥ 0.17.0 (see Research).

## Goals

- The impersonating transport passes every SSRF, redirect and bounds test the `httpx` transport
  passes.
- With `fetch_transport: httpx`, every `/retrieve` response is byte-identical to today's.
- The shipped default fetches with Chrome's fingerprint, and boot refuses an invalid transport
  value without echoing it.
- Cancelling a fetch at any point releases everything it holds.

## User Stories

### US-001: Transport seam with the httpx path unchanged

**Priority:** P1

**Description:** As the maintainer, I want `fetch_url`'s rules separated from the HTTP client, so
that a second transport inherits the rules instead of copying them.

**Independent Test:** All existing stage-5 and fetch-outcome tests pass unchanged, and a fake
transport injected into `fetch_url` sees exactly one pinned request per hop.

**Implementation Hints:**
- `fetch_url` is at `pipeline/stage5_url_audit.py:118`. The loop body that changes is the
  `async with client.stream(...)` block. Put the transport in a new module
  `pipeline/fetch_transport.py` (not hashed, like `stage5_url_audit.py`):
  - a `Protocol` for one hop: given the URL, the validated IP, the hostname and the timeout, an
    async context manager yielding a response view with `status_code`, header lookup (single value
    and all values, for `cf-mitigated` and `x-amzn-waf-action`), and an async iterator of **raw**
    (undecoded) chunks;
  - `HttpxTransport`, which keeps today's behaviour exactly: one `httpx.AsyncClient` per
    `fetch_url` call with `follow_redirects=False` and the stdlib SSL context, the pinned URL,
    the `Host` header, `extensions={"sni_hostname": ...}`, `Accept-Encoding: gzip, deflate`, and
    one User-Agent chosen per `fetch_url` call from the pool.
- `fetch_url` gains a keyword-only `transport` argument whose default is the `httpx` transport,
  so every existing caller and test behaves as before. It keeps the redirect decision (3xx with
  `Location`), `TooManyRedirectsError` before the append, `urljoin`, the precheck, and the
  `FetchResult` construction. Reading goes through `read_bounded_stream` (spec 1) with the hop's
  raw chunks and its two header values.
- `tests/test_stage5_url_audit.py` patches `httpx.AsyncClient.stream` (46 tests). Those patches
  must keep working: `HttpxTransport` still calls `client.stream`.
- `tests/test_app.py` patches `pipeline.orchestrator.fetch_url` in several places. Keep the name
  and the import path.

**Acceptance Criteria:**
- [ ] `pipeline/fetch_transport.py` defines the hop `Protocol` and `HttpxTransport`; `fetch_url`
      contains no `httpx` client construction
- [ ] `tests/test_stage5_url_audit.py` and `tests/test_retrieve_fetch_outcome.py` pass with no
      edits to existing test bodies
- [ ] A fake transport test pins, for a three-hop redirect chain: one request per hop, each with
      the IP `validate_url` returned for that hop, and `validate_url` called before each request
- [ ] A test pins that the over-limit `Location` is never passed to `validate_url` or the
      transport (the existing bound behaviour, now via the seam)
- [ ] `sanitizer_revision` is unchanged (no hashed file moves in this story; measured)
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .` and `uv run ruff format --check .` pass
- [ ] `uv run pyright` passes with zero errors

### US-002: Pin curl_cffi with a version floor guard

**Priority:** P1

**Description:** As the operator, I want curl_cffi pinned at or above the release that fixes the
known Brotli and redirect issues, so that a lock change cannot quietly reintroduce them.

**Independent Test:** The lock resolves curl_cffi ≥ 0.17.0 for both architectures, the package
imports under strict pyright, and a test fails if the installed version drops below the floor.

**Implementation Hints:**
- Add `curl_cffi>=0.17.0` to `pyproject.toml` `dependencies` with an inline reason (the
  0.11.4-era bundled Brotli memory-corruption bug fixed in curl-impersonate 2.3.1 / curl_cffi
  0.17.0, and the redirect-SSRF fix in 0.15.0), in the style of the `idna` entry. `uv lock`, then
  confirm `uv.lock` lists manylinux wheels for x86_64 and aarch64.
- The wheel bundles its own curl-impersonate, BoringSSL, Brotli, zstd and zlib. Debian security
  updates never reach them; spec 4 writes the update runbook. Record the resolved version in
  Implementation Notes.
- Version guard: a test reading `importlib.metadata.version("curl_cffi")` and comparing it to the
  floor as a parsed version, not a string.
- Strict pyright: check whether curl_cffi ships `py.typed`. If anything the transport calls is
  untyped, add minimal stubs under `typings/curl_cffi/` per `typings/README.md`.
- `Dockerfile` needs no change: dependencies come from the lock (`uv sync --locked`), and the
  file must still declare no `ARG` (`tests/test_dockerfile.py`).
- Licences: curl_cffi and curl-impersonate are MIT; BoringSSL is under OpenSSL/ISC-style terms.
  Check whether `NOTICE` lists bundled third-party licences, and follow its convention if so.

**Acceptance Criteria:**
- [ ] `curl_cffi>=0.17.0` is a direct dependency with an inline reason, and `uv.lock` carries
      linux x86_64 and aarch64 wheels for it
- [ ] A test fails when the installed curl_cffi version is below 0.17.0
- [ ] `uv run pyright` is clean with any needed stubs under `typings/`, and no type-ignore comments
- [ ] `tests/test_dockerfile.py` passes unchanged (no build arguments)
- [ ] `NOTICE` is updated if its convention lists bundled licences (or Implementation Notes say
      why not)
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .` and `uv run ruff format --check .` pass

### US-003: The impersonating transport

**Priority:** P1

**Description:** As an agent fetching a page, I want Forage to connect with Chrome's handshake
while keeping every fetch rule, so that bot-management vendors stop refusing it at the
fingerprint layer.

**Independent Test:** With a fake curl session injected, the transport passes the same SSRF,
redirect, bounds, header and cancellation tests as `HttpxTransport`, and configures the session
exactly as specified.

**Implementation Hints:**
- `ImpersonateTransport` in `pipeline/fetch_transport.py`, built on
  `curl_cffi.requests.AsyncSession(impersonate="chrome", ...)`. Use the `chrome` alias, pinned
  by the lock: the profile owns the User-Agent, header order and `Accept-Encoding`. **Never set a
  User-Agent or `Accept-Encoding` on this transport**; the configured `user_agents` pool is
  ignored here, because a UA that disagrees with the TLS fingerprint is itself a bot signal.
- Per request:
  - `allow_redirects=False`: `fetch_url` owns redirects. Do not use curl_cffi's
    `CurlFollow.SAFE`; it checks a fixed private-range list and does not pin per hop.
  - DNS pinning with `CurlOpt.RESOLVE` as `["{host}:{port}:{ip}"]`, using the IP `validate_url`
    returned and the scheme's default port when none is given. **Verify the IPv6 form** (bracketed
    or not) against libcurl's documentation for the bundled version, and test both families.
  - `CurlOpt.HTTP_CONTENT_DECODING = 0`, so raw bytes reach `read_bounded_stream`. A test must
    prove a compressed body arrives compressed.
  - Proxies off: no proxy argument, and environment proxies ignored (`trust_env=False` or the
    0.17 equivalent). A test sets `HTTPS_PROXY`/`HTTP_PROXY` and asserts the session sees none.
  - TLS verification on (the default). Stream the body (`stream=True`) and iterate raw chunks.
- **Session lifetime:** in the prototype, curl_cffi 0.11.4 accepted `curl_options` only on the
  session. Check 0.17: if per-request `curl_options` exist, use **one session per `fetch_url`
  call** with pinning set per request; otherwise one session per hop. Record which in
  Implementation Notes. The prototype is in the session scratchpad, not the repo.
- **Cancellation (curl_cffi issue #908, open):** a cancellation raised while
  `AsyncSession.close()` awaits can be lost. The orchestrator cancels the fetch through
  `asyncio.wait_for(..., timeout=DEFAULT_TIMEOUT)` (`pipeline/orchestrator.py:528`). Close in
  `finally` so that a `CancelledError` always propagates after cleanup: for example, shield the
  close and re-raise. Test cancellation during connect, during a body read and during close.
- **Exception mapping**, so `orchestrator.py` needs no curl import: a curl timeout becomes the
  builtin `TimeoutError` (the orchestrator already maps `TimeoutError` to `fetch_timeout`);
  `PrivateIPError`, `BlockedDomainError`, `TooManyRedirectsError` and `ContentTooLargeError` pass
  through from `fetch_url` unchanged; any other curl error becomes one transport error class, which
  falls to the existing `fetch_error` branch. Never put exception text from curl into a log line at
  WARNING or above (closed vocabulary, as in `cache.py`).
- Parity suite: parametrise one set of tests over both transports through fakes, covering a
  private IP on hop 2, a blocked domain on a redirect, a relative redirect, a 3xx without
  `Location` (final), the exact redirect bound, `cf-mitigated: challenge`, `x-amzn-waf-action:
  captcha`, an oversized `Content-Length`, an unsupported encoding, and a Brotli body decoded by
  Forage.
- Hermetic: inject a session factory so tests never construct a real curl handle. The
  `pytest-socket` guard stays; real-curl checks belong to spec 4's in-image smoke.

**Acceptance Criteria:**
- [ ] `ImpersonateTransport` exists and sets, per request: `impersonate="chrome"`, no
      redirects, `RESOLVE` pinned to the validated IP, content decoding off, proxies off, TLS
      verification on, and no User-Agent or `Accept-Encoding` override
- [ ] The parity suite runs every listed case against both transports and passes
- [ ] IPv4 and IPv6 `RESOLVE` entries are tested in the verified libcurl form
- [ ] A compressed (gzip and Brotli) body reaches `read_bounded_stream` undecoded and is decoded
      by Forage
- [ ] With `HTTPS_PROXY` and `HTTP_PROXY` set, the session is configured with no proxy
- [ ] Cancellation during connect, body read and close propagates `CancelledError` and leaves no
      session open (asserted on the fake)
- [ ] A curl timeout surfaces as `TimeoutError`; another curl error surfaces as the transport
      error and maps to `fetch_error`; no curl exception text is logged at WARNING or above
- [ ] Implementation Notes record the session-lifetime choice and the IPv6 `RESOLVE` form, with
      the documentation consulted
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .` and `uv run ruff format --check .` pass
- [ ] `uv run pyright` passes with zero errors

### US-004: Select the transport, default impersonate

**Priority:** P1

**Description:** As the operator, I want to choose the fetch transport in config or the
environment, with impersonation by default, so that the gain ships out of the box and remains
reversible.

**Independent Test:** Boot resolves `impersonate` from shipped config, `httpx` from the
environment override, and refuses an invalid value in either place without echoing it; the
resolved transport reaches `fetch_url`.

**Implementation Hints:**
- Config key `retrieve.fetch_transport` with values `impersonate` and `httpx`. The shipped
  `config.yaml` sets `impersonate` under the existing `retrieve:` block, with a comment in its
  house style. Decide `bench/config.yaml` deliberately and say why.
- Environment override `FORAGE_FETCH_TRANSPORT`, mirroring `resolve_extract_route` at
  `pipeline/extraction_limits.py:116`. Precedence is env, then config, then the default
  `impersonate`. The config value is validated even when env overrides it. Neither refusal echoes
  the value. Return the value with its source (`env`/`config`/`default`).
- Carry the result on `RetrieveSettings` (`pipeline/retrieve_limits.py:81`, not hashed), resolved
  at boot next to `retrieve_settings_from_config(config)` (`retrieval_app.py:1918`). The handler
  already passes `settings=retrieve_settings` into `run_retrieve_pipeline`
  (`retrieval_app.py:2585`), so `orchestrator.py` changes only where it calls `fetch_url`
  (`pipeline/orchestrator.py:528`), mapping the setting to a transport instance.
- **`orchestrator.py` is a `_REVISION_SOURCES` member, so `sanitizer_revision` rotates.** Measure
  it by a read-only revert of `orchestrator.py` under default, `config.yaml` and
  `bench/config.yaml` config, and record before/after in `docs/bootstrap-notes.md`, the CLAUDE.md
  Coexistence narrative and the GOTCHAS rotation table, in the established format. It is not a
  text-sanitization change. Not replayed to Poppy.
- Under the shipped default, any test exercising the real `fetch_url` through the app must pin
  `fetch_transport: httpx` or inject a fake. The suite stays hermetic and every existing test
  stays green.
- One INFO log line at boot names the resolved transport and its source (a closed vocabulary; no
  config values).
- Cache: the transport is **not** a cache-key or `cache_policy_fingerprint` input. It changes
  reachability, not sanitization (Decisions).

**Acceptance Criteria:**
- [ ] `retrieve.fetch_transport` accepts `impersonate` and `httpx`; shipped `config.yaml` sets
      `impersonate`; `bench/config.yaml` is decided and commented
- [ ] `FORAGE_FETCH_TRANSPORT` overrides config; an invalid value in env or config refuses boot
      with a fixed message that does not contain the value
- [ ] An unset key and env resolve to `impersonate` with source `default`
- [ ] The resolved transport reaches `fetch_url`: a test patches `fetch_url` and asserts the
      transport it received, for each source
- [ ] A boot INFO line names transport and source only
- [ ] The `sanitizer_revision` rotation is measured and recorded in all three places
- [ ] `docs/configuration.md` documents the key and the env var
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .` and `uv run ruff format --check .` pass
- [ ] `uv run pyright` passes with zero errors

## Edge Cases

- A redirect from `https` to `http`: the default port changes per hop in `RESOLVE` (US-003).
- An IPv6-only host (US-003).
- A 3xx with an empty `Location` is final (US-001, unchanged).
- A server that ignores `Accept-Encoding` and sends an unsupported encoding: `UnsupportedEncoding`
  becomes `fetch_error`, as today (US-003).
- An HTTP/1.1-only server: the impersonating transport must still work (HTTP/2 is negotiated, not
  forced). Covered by a fake at the seam; the real negotiation runs in spec 4's smoke (US-003).
- `user_agents` set in config with `impersonate` selected: ignored by design and documented
  (US-004).
- Cancellation while the session is closing (US-003).

## Out of Scope

- `/search` provider transports and SearXNG.
- Cookie persistence across requests (each `fetch_url` call is a fresh session).
- Choosing a non-Chrome profile, or rotating profiles.
- JS challenges and headless browsers.

## Assumptions

- curl_cffi 0.17's `chrome` alias tracks a current Chrome closely enough to keep the A/B's gain.
  Spec 4's `[HUMAN]` run measures it.
- Each `fetch_url` call is single-flight under the admission slot (`fetch_concurrency: 1`), so the
  transport needs no shared connection pool.

## Technical Considerations

- `fetch_url` has one caller, `pipeline/orchestrator.py:528`.
- The `httpx` transport stays a supported, tested path, not deprecated code.
- One rotation (US-004, `orchestrator.py`). Contract unchanged in this spec (spec 3 bumps it).

## Related Documentation

- `pipeline/stage5_url_audit.py`, `pipeline/orchestrator.py`, `pipeline/retrieve_limits.py`
- `docs/configuration.md`, `docs/bootstrap-notes.md`, `kit_tools/docs/GOTCHAS.md`
- `docs/scorecard.md` (the A/B)

## Implementation Notes

_Filled in during execution._

## Refinement Notes

### Research Findings

**Decision:** curl_cffi ≥ 0.17.0 rather than the prototype's 0.11.4.
**Rationale:** 0.11.4 bundles a Brotli decoder with a reported memory-corruption bug and predates
the 0.15.0 redirect-SSRF fix (landscape research 2026-12-01; PyPI confirms 0.17.0 current with
both architectures' wheels).
**Alternatives considered:** wreq-python/rnet, primp, impit — no documented Python DNS override or
decoding switch; wreq recorded as the deferred alternative (spec 4).

**Decision:** Keep redirects, validation and pinning in `fetch_url`; transports do one request.
**Rationale:** The SSRF rules are the security-critical part. One copy, tested across both
transports, cannot drift.

**Decision:** Prototype evidence (session scratchpad `tls-exp/`): per-hop sessions with
`curl_options={RESOLVE: …}` worked on 0.11.4, `private_ip` still fired for a loopback URL, and
`example.com` loaded.

### Scope Adjustments

- The dependency pin is its own story so the native-stack review is not buried in transport code.

### Decisions Made

- Transport is not a cache-key input.
- No profile knob: the `chrome` alias plus the lock.

## Clarifications

### Session 2026-12-01

- Q: Default on or opt-in? → A: On by default; `httpx` is the opt-out (owner).
- Q: Library? → A: curl_cffi after research; ≥ 0.17.0.
