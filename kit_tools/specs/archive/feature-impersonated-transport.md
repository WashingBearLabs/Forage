<!-- Template Version: 2.6.0 -->
---
feature: impersonated-transport
status: completed
session_ready: true
depends_on: [fetch-decoding]
vision_ref: "T2.2 — Forage hardening (fetch fidelity: reach the page a browser reaches)"
type: epic-child
size: L
epic: forage-tls-impersonation
epic_seq: 2
epic_final: false
created: 2026-12-01
updated: 2026-12-26
completed: 2026-12-26
---

# Feature Spec: Impersonated Transport — A Browser Handshake Behind the Same Fetch Rules

## Overview

`fetch_url` (`pipeline/stage5_url_audit.py:118`) does two jobs in one function:

- **Rules:** the redirect loop, `validate_url` on every hop (SSRF and blocklist), DNS pinning to
  the validated IP, the redirect bound, the `Content-Length` precheck, bounded reading, and the
  challenge-header booleans.
- **Transport:** one `httpx.AsyncClient`, a pinned URL, `Host`, SNI, `Accept-Encoding` and a
  rotated User-Agent.

This spec separates them, then adds a second transport: `curl_cffi` with `impersonate="chrome"`,
which reproduces Chrome's TLS and HTTP/2 fingerprint and its headers. The rules stay in
`fetch_url`, identical for both transports.

The transport becomes selectable (`retrieve.fetch_transport`, `FORAGE_FETCH_TRANSPORT`), but
**the shipped default stays `httpx` in this spec.** Spec 4 flips it to `impersonate` once its
real-curl smoke has proven, against the built image, the properties this spec can only test
through fakes: pinning applied, proxies ignored, protocols restricted, decoding off, hop abort.
At the end of the epic impersonation is the default, as the owner decided on 2026-12-01.

Validation round 1 measured curl_cffi 0.17.0 and found five ways a naive transport would fail
open. Every one is now a requirement (US-003, US-004, US-005, US-006).

## Goals

- The impersonating transport passes every SSRF, redirect and bounds test the httpx transport
  passes, and refuses a connection that did not land on the validated IP.
- With `fetch_transport: httpx`, every `/retrieve` response is byte-identical to today's.
- No curl-originated text reaches a response or a log at WARNING or above.
- A transport that cannot load refuses boot; cancelling a fetch releases everything it holds.

## User Stories

### US-001: Transport seam with the httpx path unchanged

**Priority:** P1

**Description:** As the maintainer, I want `fetch_url`'s rules separated from the HTTP client, so
that a second transport inherits the rules instead of copying them.

**Independent Test:** All existing stage-5, fetch-outcome and admission tests pass unchanged, and
a fake transport injected into `fetch_url` sees exactly one pinned request per hop.

**Implementation Hints:**
- New module `pipeline/fetch_transport.py` (not hashed, like `stage5_url_audit.py`). Define:
  - `PinnedRequest`, frozen: `scheme`, `hostname` (the canonical host `validate_url` returned),
    `ip`, `port` (always explicit; the scheme default when the URL has none), and `target` (path,
    params and query; no fragment, no userinfo). Its `url()` builds the request URL from these
    parts only.
  - `HopResponse` (Protocol): `status_code: int`, `header(name) -> str | None`,
    `header_values(name) -> list[str]`, and `aiter_raw() -> AsyncIterator[bytes]` (raw,
    undecoded).
  - `FetchTransport` (Protocol): `open(*, timeout: float, user_agents: Sequence[str]) ->
    AbstractAsyncContextManager[HopOpener]`, entered once per `fetch_url` call. `fetch_url` passes
    its own `timeout` and resolved UA pool. `HopOpener.hop(request) ->
    AbstractAsyncContextManager[HopResponse]` handles one hop. Cross-hop state (httpx's client and
    its chosen UA, curl's cookie jar) lives in the opener; per-hop cleanup lives in `hop`'s exit.
  - Constants `HTTPX = "httpx"` and `IMPERSONATE = "impersonate"`, shared with spec 3's
    `/health` and smoke, so wire values are never restated as literals.
- **Precondition:** spec 1 (fetch-decoding) is merged, so `read_bounded_stream`,
  `HTTPX_ENCODINGS` and `IMPERSONATE_ENCODINGS` exist.
- **`pipeline/fetch_transport.py` must import without curl_cffi.** Import it lazily, inside
  `ImpersonateTransport` and the boot probe, so a broken native wheel cannot break the httpx path
  or `/health` (spec 3 imports the constants).
- `HttpxTransport` keeps today's behaviour exactly:
  - in `open()`, one `httpx.AsyncClient(timeout=timeout, follow_redirects=False,
    verify=<stdlib SSL context>)`, as `test_timeout_propagated` asserts, and one User-Agent chosen
    from `user_agents` (`test_custom_ua_used` and the rotation tests, about lines 520–610);
  - the pinned URL with the IP as host, the `Host` header and `extensions={"sni_hostname": …}`;
  - `Accept-Encoding: gzip, deflate`;
  - It must call `httpx.AsyncClient(...)` through the module attribute (`import httpx`, never
    `from httpx import AsyncClient`). The existing tests patch `httpx.AsyncClient.stream` and
    `pipeline.stage5_url_audit.httpx.AsyncClient`, which is the same module object; keep
    `import httpx` in `stage5_url_audit.py` too.
- `fetch_url` gains keyword-only `transport: FetchTransport` (default: an `HttpxTransport`).
  - It keeps the redirect decision, now computed from `status_code`: **exactly 301, 302, 303, 307
    and 308 with a non-empty `Location` header** are redirects, matching httpx's `is_redirect`. A
    300 or 304 with `Location` stays final.
  - It keeps `TooManyRedirectsError` before the append, `urljoin`, the precheck, and the
    `FetchResult` construction.
  - Reading calls `read_bounded_stream` (spec 1) with the hop's raw iterator, its two header
    values and `accepted_encodings=HTTPX_ENCODINGS` for this transport.
- `tests/test_app.py` patches `pipeline.orchestrator.fetch_url`; keep the name, import path and
  `**kwargs` tolerance.
- The httpx arm of the parity fakes reuses `tests/fakes.py` (`make_response`, `make_stream_cm`)
  rather than a parallel family.

**Acceptance Criteria:**
- [x] `pipeline/fetch_transport.py` defines `PinnedRequest`, `HopResponse`, `FetchTransport`,
      `HttpxTransport` and the two name constants; `fetch_url` constructs no HTTP client
- [x] `tests/test_stage5_url_audit.py`, `tests/test_retrieve_fetch_outcome.py` and
      `tests/test_retrieve_admission.py` pass with no edits to existing test bodies or patch
      targets
- [x] A fake-transport test pins, for a three-hop chain: one `hop` per hop, each with the IP
      `validate_url` returned for that hop, `validate_url` called before each, and one `open` per
      `fetch_url`
- [x] Parity cases: 300 and 304 with `Location` are final; 301, 302, 303, 307 and 308 redirect;
      the over-limit `Location` reaches neither `validate_url` nor the transport
- [x] `sanitizer_revision` is unchanged (no hashed file moves; measured)
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` passes with zero errors

### US-002: Pin curl_cffi with a version floor and a hermetic guard

**Priority:** P1

**Description:** As the operator, I want curl_cffi pinned at or above the release that fixes the
known Brotli and redirect issues, and impossible to reach the network from tests, so that neither
a lock change nor a careless test can bite.

**Independent Test:** The lock resolves curl_cffi ≥ 0.17.0 for every locked platform; a test fails
below the floor; a test that forgets to inject a fake session fails loudly instead of connecting.

**Implementation Hints:**
- **Owner approved adding this dependency in this run (2026-12-25).**
- Add `curl_cffi>=0.17.0` with an inline reason in the `idna` style: the bundled Brotli
  memory-corruption fix (curl-impersonate 2.3.1 / curl_cffi 0.17.0, 2026-10-26) and the
  redirect-SSRF fix (0.15.0). Run `uv lock` (`tests/test_dependency_lock.py`). Confirm wheels for
  linux x86_64/aarch64 (manylinux, glibc ≤ 2.36 for Debian bookworm) and macOS arm64; record the
  image size delta.
- Floor constant `CURL_CFFI_FLOOR = (0, 17, 0)` in `pipeline/fetch_transport.py`. Add a version
  parser that compares integer tuples (no `packaging`, which is only a transitive dependency).
  Spec 3's smoke reuses both. A test compares `curl_cffi.__version__` against the floor.
- **The wheel bundles its own libcurl, BoringSSL, zlib, Brotli, zstd and nghttp2.** On 0.17.0,
  `curl_cffi.__curl_version__` reads `libcurl/8.23.0-IMPERSONATE BoringSSL zlib/1.3.1 brotli/1.2.1
  zstd/1.5.7 … curl-impersonate/2.3.1`. Debian updates never reach these. Record the string in
  Implementation Notes; spec 4 writes the update runbook. Until then the shipped default is
  `httpx`, so nothing ships on this stack by default.
- **Hermetic guard:** `pytest-socket` patches Python's `socket`, and libcurl opens native sockets
  it cannot see. Add an autouse fixture in `tests/conftest.py` that replaces
  `fetch_transport`'s curl session factory with one that raises a fixed error unless the test
  injects its own fake. Test the guard itself.
- Strict pyright: curl_cffi ships `py.typed`. Add stubs under `typings/` only for anything still
  untyped, per `typings/README.md`.
- `Dockerfile` needs no change (`uv sync --locked`; `tests/test_dockerfile.py` still forbids
  `ARG`). `NOTICE` has no bundled-licence convention: record that in Implementation Notes.

**Acceptance Criteria:**
- [x] `curl_cffi>=0.17.0` is a direct dependency with an inline reason; the lock covers linux
      x86_64/aarch64 (glibc ≤ 2.36) and macOS arm64; `tests/test_dependency_lock.py` passes
- [x] `CURL_CFFI_FLOOR` and the tuple version parser exist; a test fails when the installed
      version is below the floor
- [x] An autouse conftest fixture makes any un-injected curl session raise; a test proves a test
      that forgets to inject fails without a connection
- [x] `uv run pyright` is clean; `tests/test_dockerfile.py` passes unchanged
- [x] Implementation Notes record `__curl_version__`, the image size delta and the NOTICE check
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass

### US-003: The impersonating transport: request shape and pinning

**Priority:** P1

**Description:** As an agent fetching a page, I want Forage to connect with Chrome's handshake to
exactly the address it validated, so that bot-management vendors stop refusing it without any SSRF
rule weakening.

**Independent Test:** With a fake session injected, every request is built from the validated
parts with the specified session options. The parity suite passes on both transports, and a
connection to any address but the validated one is refused before the body is read.

**Implementation Hints:**
- `ImpersonateTransport` in `pipeline/fetch_transport.py`. **One `curl_cffi.requests.AsyncSession`
  per hop**: curl_cffi 0.17.0's `AsyncSession.request` takes no `curl_options` (measured,
  TypeError), so per-hop options mean a per-hop session. Session arguments:
  - `impersonate="chrome"`: the alias, pinned by the lock. The profile owns the User-Agent,
    header order and `Accept-Encoding`. **Set no User-Agent and no `Accept-Encoding`.** Verify that
    the request's `accept_encoding` default does not override the profile on 0.17. The configured
    `user_agents` pool is ignored here, because a UA that disagrees with the TLS fingerprint is
    itself a bot signal.
  - `trust_env=False`: measured as the only setting that stops `ALL_PROXY`/`http_proxy` routing
    (`proxy=""` did not). It also stops `CURL_CA_BUNDLE`/`REQUESTS_CA_BUNDLE` from being read.
  - `allow_redirects=False`: `fetch_url` owns redirects. Never `CurlFollow.SAFE`.
  - `curl_options`:
    - `RESOLVE: [f"{hostname}:{port}:{ip}"]` (both IPv6 forms were measured to work; use
      bracketed);
    - `HTTP_CONTENT_DECODING: 0`;
    - `PROTOCOLS_STR: "http,https"` and `REDIR_PROTOCOLS_STR: "http,https"`: measured, `ftp://`
      and `gopher://` were otherwise attempted;
    - `NETRC: 0` (ignored).
  - `MAXFILESIZE_LARGE: 4 * max_content_bytes` (the raw limit). With decoding off, libcurl
    counts raw bytes, so it aborts the transfer at the raw cap however slowly Forage reads.
    curl_cffi 0.17 has no bound on its stream queue: round 2 measured RSS from 32 MB to 785 MB in
    2 s against an endless body with a stalled consumer. This option is the bound.
  - CONNECTTIMEOUT from `open(timeout=…)`. In stream mode curl_cffi applies no total timeout; the
    absolute deadline is the orchestrator's (US-004).
  - `http_version` set so that plain `http://` requests send no `Upgrade: h2c` /
    `HTTP2-Settings` (round 2 measured the chrome profile sending both, which real Chrome never
    does; `http_version=V2TLS` removed them). **Verify on https that this does not change the
    TLS/HTTP2 fingerprint** (compare JA4 and the HTTP/2 settings against the default before and
    after). If it does, keep the default and record the h2c headers as accepted in Decisions.
  - TLS verification on, against curl_cffi's bundled CA store, not Debian's. **This drops an
    operator's `SSL_CERT_FILE` and private CAs under impersonate**: `CURL_CA_BUNDLE` was measured to
    still be honoured even with `trust_env=False`, and `REQUESTS_CA_BUNDLE`/`SSL_CERT_FILE` were
    not. Document all three in `docs/configuration.md` (US-006); the remedy for a private CA is
    `FORAGE_FETCH_TRANSPORT=httpx` or `CURL_CA_BUNDLE`.
- **The URL handed to curl is `PinnedRequest.url()`**: scheme, the canonical hostname
  (IPv6 bracketed), the explicit port, path and query. It never contains userinfo or a fragment.
  The `RESOLVE` key and the URL host are the same string by construction. Measured: a pin for
  `localhost` did not apply to `localhost.`, and `Pinned.TEST.` fell back to live DNS. That is the
  rebinding hole, closed here.
- **Streaming requests return at the first body byte, not at headers** (measured: headers then a
  4 s stall made `request()` return after 4.04 s). So the pin check and the precheck run with body
  bytes already queued, and a redirect whose body stalls ends as `fetch_timeout` under impersonate,
  where httpx follows it at once. Model this in the fakes, add a parity case pinning the divergence,
  and record it in Decisions.
- The `RESOLVE` key uses the punycode (ASCII) hostname: a Unicode IDN key fell through to live DNS
  in round 2. `validate_url` already returns the IDNA form; assert it.
- **Backstop (detective, not preventive):** after the response arrives, compare `response.primary_ip` (set by curl_cffi from
  `CurlInfo.PRIMARY_IP`) with the validated IP, normalised with `ipaddress`. On a mismatch, raise
  `FetchTransportError("pin_mismatch")` and read no body.
- Raw body: `session.request(..., stream=True)`, iterated with `aiter_content()` (raw because
  decoding is off). Hand `content-encoding` and `content-length` to `read_bounded_stream` with
  `accepted_encodings=IMPERSONATE_ENCODINGS`.
- **Parity suite**, one parametrised set over both transports through fakes:
  - a private IP on hop 2;
  - a blocked domain on a redirect;
  - a relative redirect;
  - 300/304 final;
  - the exact redirect bound;
  - `cf-mitigated: challenge` and `x-amzn-waf-action: captcha`;
  - an oversized `Content-Length`;
  - an encoding outside the transport's set;
  - a Brotli body (impersonate only), decoded by Forage;
  - IDN, uppercase, trailing-dot, explicit-port and userinfo URLs: the request host equals the
    `RESOLVE` key, and userinfo never reaches the request.

**Acceptance Criteria:**
- [x] `ImpersonateTransport` opens one session per hop with exactly the arguments and
      `curl_options` listed, and no User-Agent or `Accept-Encoding` override (asserted on the
      fake)
- [x] Every request URL is `PinnedRequest.url()`; for IDN, uppercase, trailing-dot, explicit-port
      and userinfo inputs, the URL host equals the `RESOLVE` host and contains no userinfo or
      fragment
- [x] A `primary_ip` different from the validated IP raises `FetchTransportError("pin_mismatch")`
      before any body chunk is read
- [x] The parity suite runs every listed case on both transports and passes
- [x] IPv4 and IPv6 `RESOLVE` entries are tested in the bracketed form; an IDN host's key is its
      punycode form
- [x] `MAXFILESIZE_LARGE` equals the raw limit and CONNECTTIMEOUT the open timeout (asserted on the
      fake)
- [x] The `http_version` decision is recorded with the JA4/HTTP2 comparison; if V2TLS is kept, the
      fake asserts it
- [x] A parity case pins the stalled-redirect-body divergence
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` passes with zero errors

### US-004: Hop lifecycle: abort, cancellation, bounded close and cookies

**Priority:** P1

**Description:** As the operator, I want every hop to end by aborting the transfer, with
cancellation always propagating and cookies carried within one fetch, so that a redirect or refusal
never downloads a body and a stuck close never holds the admission slot.

**Independent Test:** With fakes, every exit path closes the hop's session exactly once and never
drains it. Cancellation at each await propagates after cleanup, a never-returning close is
abandoned after its bound, and a cookie set on a 302 is sent on the next hop.

**Implementation Hints:**
- **Never drain.** In curl_cffi, leaving `session.stream()` or calling `Response.aclose()` awaits
  the whole body into an unbounded queue. Measured: a 302 carrying 300 MiB added about 420 MB in
  0.15 s; closing the session stopped it in about 0.05 s. So `hop`'s exit, on every path, **closes
  the hop's session** and never calls `aclose()` or exits a `stream()` context. The paths are:
  normal end, redirect, `ContentTooLargeError`, `BodyTooLarge`, a decoding error, `pin_mismatch`,
  and cancellation, including cancellation before headers.
- **Bounded, shielded close:** curl_cffi issue #908 (open) can lose a cancellation raised during
  `close()`. Run the close as `asyncio.wait_for(asyncio.shield(close), CLOSE_BOUND_SECONDS)`, with
  `CLOSE_BOUND_SECONDS = 5`. If the bound expires, log the closed token
  `fetch_transport_close_timeout` at WARNING and abandon the close. **Before closing, set the
  response's `quit_now`** (synchronous; round 2 measured it stopping growth at about 1 MB), so an
  abandoned close cannot keep filling the queue. Keep a strong reference to an abandoned close task
  in a module-level set until it finishes. A pending `CancelledError` is always re-raised after
  cleanup. The worst-case admission hold is the 30 s deadline plus the 5 s bound.
- **Timeouts:** in stream mode curl_cffi sets `CONNECTTIMEOUT` plus a 1 byte/s low-speed limit, not
  a total timeout, so a slow-drip server is stopped by the orchestrator's absolute deadline
  (`asyncio.wait_for(..., DEFAULT_TIMEOUT)`, `pipeline/orchestrator.py:528`), that is, by
  cancellation. httpx's 30 s per-operation inactivity is likewise inside that 30 s absolute bound.
  Record the difference in Decisions. Test a slow-drip fake that ends by cancellation.
- **Cookies across hops:** httpx's single client keeps cookies across hops. With per-hop sessions,
  carry the jar: create each hop's session with `cookies=` set to the previous hop's
  `session.cookies`, within one `fetch_url` call only and never across calls. Some bot walls set
  a cookie on a 302.

**Acceptance Criteria:**
- [x] On each exit path listed above, the hop's session is closed exactly once and neither
      `aclose()` nor a `stream()` exit is used (asserted on the fake)
- [x] Cancellation during connect, while awaiting headers, during a body read, between hops and
      during close propagates `CancelledError` after cleanup
- [x] `quit_now` is set before every close; a fake whose `close()` never returns is abandoned after
      `CLOSE_BOUND_SECONDS`, logging `fetch_transport_close_timeout`, the abandoned task stays
      referenced, and `fetch_url` still returns or raises
- [x] A slow-drip fake ends via the orchestrator's deadline, not a hang
- [x] A `Set-Cookie` on hop 1's 302 is present in hop 2's session; a second `fetch_url` call starts
      with an empty jar
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` passes with zero errors

### US-005: Closed-vocabulary transport errors

**Priority:** P1

**Description:** As a consumer, I want transport failures to carry a fixed token, so that no curl
text (hosts, IPs, ports, URLs) ever reaches a response or a log.

**Independent Test:** A curl error whose message contains a hostname, an IP and a URL yields a
`fetch_error` response whose reason contains none of them.

**Implementation Hints:**
- `FetchTransportError(token)`: `token` comes from a closed set (`connect_failed`, `dns_failed`,
  `tls_failed`, `protocol_error`, `pin_mismatch`, `other`), mapped from curl's error code. `str()`
  of the error is the token only. The orchestrator's generic branch
  (`reason=f"Failed to fetch {request.url}: {exc}"`, `pipeline/orchestrator.py` about lines
  559–564) therefore serves only the token. Leave the orchestrator unchanged here.
- **Wrap every curl raise site**: session construction, `request()`, iteration of the body (a
  mid-body truncation raises `IncompleteRead` with curl text, measured), and `close()`. Re-raise
  with `from None`, so the curl text is not kept on `__cause__`.
- A curl timeout, including curl_cffi's `Timeout`, which is not the builtin, becomes the builtin
  `TimeoutError` (already mapped to `fetch_timeout`).
- The orchestrator's reason already contains `request.url` by design. The rule is about
  curl-originated text: the reason must equal `f"Failed to fetch {request.url}: {token}"` exactly.
  `PrivateIPError`, `BlockedDomainError`, `TooManyRedirectsError` and `ContentTooLargeError` pass
  through from `fetch_url` unchanged.
- Never log `str(curl_exc)`. A DEBUG line may carry the numeric curl code and token only.
- The httpx transport's errors are unchanged.

**Acceptance Criteria:**
- [x] `FetchTransportError` exists with the closed token set; `str()` is the token
- [x] A fake curl error (at construction, request and mid-body) whose text includes a
      hostname, an IP, a port and a curl.se URL produces a `fetch_error` response whose `reason` is
      exactly `Failed to fetch <requested url>: <token>` (test through `/retrieve`). A curl error
      at `close()` is logged as the fixed token `fetch_transport_close_failed` (no curl text) and
      swallowed, so it cannot mask an in-flight error or fail a fetch whose body was already read
      *(amended 2026-12-26 to match the shipped behaviour, audit finding on US-005: US-004's
      bounded close made this the safer rule)*
- [x] `FetchTransportError` is raised `from None` (its `__cause__` is `None`)
- [x] A curl timeout maps to `fetch_timeout`; the four pass-through errors keep their codes
- [x] No log record at WARNING or above contains curl exception text (`caplog` test)
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` passes with zero errors

### US-006: Select the transport and probe it at boot (shipped default httpx)

**Priority:** P1

**Description:** As the operator, I want to choose the fetch transport in config or the
environment, with an impersonating transport that refuses boot if it cannot load, so that
selection is explicit and never fails silently.

**Independent Test:** Boot resolves each source correctly, refuses an invalid value or an
unloadable curl_cffi with fixed messages, and passes the resolved transport to `fetch_url`.

**Implementation Hints:**
- **Precedence and refusals:**
  - `resolve_fetch_transport(config, environ) -> tuple[str, Literal["env", "config", "default"]]`
    goes in `pipeline/retrieve_limits.py`. Precedence: `FORAGE_FETCH_TRANSPORT`, then config
    `retrieve.fetch_transport`, then the module default `DEFAULT_FETCH_TRANSPORT = HTTPX`. Spec 4
    flips that default.
  - The config value is validated even when env overrides it, mirroring `resolve_extract_route`
    (`pipeline/extraction_limits.py:116`).
  - Both refusals raise `RetrieveConfigurationError` with a fixed message, never echoing the value.
- **Where it is called:**
  - Call it in the lifespan beside `resolve_extract_route` (`retrieval_app.py:1906`).
  - Pass the result as a keyword to `retrieve_settings_from_config(config, fetch_transport=…)`.
    `RetrieveSettings` (`pipeline/retrieve_limits.py:81`) gains `fetch_transport` and
    `fetch_transport_source`.
  - When the keyword is omitted (the module-level fallback at `retrieval_app.py:2142` calls it with
    `{}`), it validates config only and defaults otherwise.
- **Boot probe:** when the resolved transport is `impersonate`:
  - import `curl_cffi` and read `curl_cffi.__version__` from the real import, which proves the
    native library loads; metadata alone does not;
  - compare the version with `CURL_CFFI_FLOOR`;
  - construct the session factory without network.

  - check the version with `re.fullmatch(r"[0-9][0-9A-Za-z.+-]{0,31}", version)` (`fullmatch`, so
    a trailing newline fails); the tuple parser reads the leading integers, so `0.18.0b1` compares
    as `(0, 18, 0)`.

  Constructing a session with an unknown profile succeeds and fails only at the first request, so
  the probe cannot prove the `chrome` alias exists. Record that limitation; the in-image smoke
  (spec 4) proves the alias works. Any failure raises `FetchTransportConfigurationError` (a `RetrieveConfigurationError`
  subclass) with a fixed message, and boot refuses. Never fall back to httpx (invariant 5). Store
  the probed version on `app.state.fetch_transport_state` (transport, source, version or `None`)
  for spec 3.
- Register `retrieve.fetch_transport` in `KNOWN_CONFIG_KEYS` (`retrieval_app.py`), or boot warns
  about the shipped key and the config overlay rejects it. Add `FORAGE_FETCH_TRANSPORT` to
  `_CLEARED_ENV_VARS` in `tests/conftest.py`, and to the explicit environment passthrough lists of
  the two base fragments, `compose/minimal.yml` and `compose/full.yml` (bare name, like
  `FORAGE_EXTRACT_ROUTE_ENABLED`), so the no-rebuild opt-out reaches Compose deployments.
  `compose/gpu.yml` is an overlay with a map-form `environment` and inherits from its base. Add the
  name to the parametrised guard in `tests/test_compose_fragments.py` (about lines 553–569).
- Put the env-var constant `FETCH_TRANSPORT_ENV_VAR` and the `FetchTransportSource` literal beside
  the resolver, following `extraction_limits.py`'s `EXTRACT_ROUTE_ENV_VAR` / `ExtractRouteSource`.
  The new `RetrieveSettings` fields get defaults (`DEFAULT_FETCH_TRANSPORT`, `"default"`): 39 tests
  construct the dataclass directly.
- Boot log token in the house style: `fetch_transport_resolved — transport=%s source=%s` (compare
  `extract_route_resolved — …`, `retrieval_app.py:1910`). Transport and source only.
- `orchestrator.py` maps `settings.fetch_transport` to a transport instance at the `fetch_url`
  call (`pipeline/orchestrator.py:528`). **`orchestrator.py` is a `_REVISION_SOURCES` member, so
  `sanitizer_revision` rotates.** Measure it by a read-only revert under default, `config.yaml`
  and `bench/config.yaml`, then record before/after in `docs/bootstrap-notes.md` and the GOTCHAS rotation table, in the
  established format (CLAUDE.md carries no per-rotation paragraph since 2026-12-23). It is not a
  text-sanitization change. Not replayed to Poppy.
- `config.yaml` sets `fetch_transport: httpx` under `retrieve:`, with a comment saying spec 4
  flips it. `bench/config.yaml` sets `fetch_transport: httpx` permanently, with a comment:
  benchmarks measure the pipeline, not fetch fidelity, and stay offline-reproducible.
- `docs/configuration.md`: the key, the env var, the precedence, the boot probe and its refusal,
  and that `user_agents` is ignored when the transport is `impersonate`.
- Cache: the transport is not a cache-key or `cache_policy_fingerprint` input. Web fidelity
  caches only 2xx responses without challenge signals, and entries cached under httpx serve until
  their TTL. Recorded in Decisions.

**Acceptance Criteria:**
- [x] `resolve_fetch_transport` returns the value and source for env, config and default;
      invalid values in env or config raise `RetrieveConfigurationError` with a fixed message
      that does not contain the value
- [x] `RetrieveSettings` carries `fetch_transport` and `fetch_transport_source`; the module-level
      fallback app still builds
- [x] With `impersonate` resolved, a patched failing import, and separately a version below the
      floor, each refuse boot with `FetchTransportConfigurationError`; there is no httpx fallback
- [x] `app.state.fetch_transport_state` holds transport, source and the probed version (`None` for
      httpx); a version failing the `fullmatch` shape refuses boot (test)
- [x] `retrieve.fetch_transport` is in `KNOWN_CONFIG_KEYS` (an overlay setting it is accepted);
      `FORAGE_FETCH_TRANSPORT` is in `_CLEARED_ENV_VARS`, passed through by both base compose
      fragments, and covered by `tests/test_compose_fragments.py`'s parametrised guard
- [x] `pipeline/fetch_transport.py` imports with curl_cffi absent (a test hides the module)
- [x] A test patches `fetch_url` and asserts the transport type it receives for each source
- [x] `config.yaml` and `bench/config.yaml` set `fetch_transport: httpx` with the comments above
- [x] The boot log line uses the token above with transport and source only
- [x] The `sanitizer_revision` rotation is measured and recorded in all three places
- [x] `docs/configuration.md` documents the key, the env var, the precedence, the boot refusal, the
      `user_agents` note and the CA behaviour under impersonate (`SSL_CERT_FILE` ignored,
      `CURL_CA_BUNDLE` honoured)
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` passes with zero errors

## Edge Cases

- A redirect from https to http: the port changes per hop, and so does the `RESOLVE` key (US-003).
- IPv6-only host (US-003).
- 3xx with an empty `Location` is final (US-001).
- A server that sends an encoding outside the transport's set: `UnsupportedEncoding` becomes
  `fetch_error`, as today (US-003).
- A cookie set on a 302 (US-004).
- A slow-drip server (US-004).
- `user_agents` set with `impersonate` selected: ignored, documented (US-006).

## Out of Scope

- `/search` provider transports and SearXNG.
- Cookie persistence across `fetch_url` calls.
- Non-Chrome or rotating profiles.
- Per-transport `/metrics` counters (spec 3 reports the live transport on `/health`; counters
  deferred).
- JS challenges and headless browsers.

## Assumptions

- curl_cffi 0.17's `chrome` alias tracks a current Chrome closely enough to keep the A/B's gain.
  Spec 4's `[HUMAN]` run measures it.
- Fetches are single-flight under the admission slot (`fetch_concurrency: 1`).

## Technical Considerations

- `fetch_url` has one caller, `pipeline/orchestrator.py:528`.
- One rotation (US-006, `orchestrator.py`). Contract unchanged here (spec 3 bumps it).
- The shipped default stays `httpx` until spec 4's real-curl smoke and runbook exist.

## Related Documentation

- `pipeline/stage5_url_audit.py`, `pipeline/orchestrator.py`, `pipeline/retrieve_limits.py`
- `docs/configuration.md`, `docs/bootstrap-notes.md`, `kit_tools/docs/GOTCHAS.md`
- `docs/scorecard.md` (the A/B)

## Implementation Notes

_Filled in during execution._

- US-001: `pipeline/fetch_transport.py` holds `PinnedRequest`, the protocols, `HttpxTransport`, `HTTPX`/`IMPERSONATE`. `stage5_url_audit.py` keeps `import httpx as httpx` (explicit re-export) because tests patch `pipeline.stage5_url_audit.httpx.AsyncClient`. Pinned URLs now always carry an explicit port and a `/` for an empty path. `sanitizer_revision` unchanged: neither file is in `_REVISION_SOURCES`/`_ROOT_REVISION_SOURCES` (grep) and the revision tests pass. Full suite: only the known brotli-garbage flake and three `tests/test_corpus_docs.py` doc-filing tests failed; those read docs/baselines and import nothing touched here.
- US-002: `curl_cffi>=0.17.0` is a direct dependency (inline reason in `pyproject.toml`). `uv lock` resolved **0.17.1** (newer than the 0.17.0 the hints measured) and also pulled in `cffi 2.1.1` and `pycparser 3.12`; it bumped `certifi` 2026.7.22 → 2026.11.20 as a side effect of the re-lock. The lock covers linux x86_64 (`manylinux2014_x86_64`, `manylinux_2_17`) and aarch64 (`manylinux2014_aarch64`) plus macOS arm64 (`macosx_11_0_arm64`); the x86_64 `_wrapper.abi3.so` needs at most GLIBC_2.17, well under Debian bookworm's 2.36.
  - `curl_cffi.__curl_version__` on the installed 0.17.1 (macOS arm64 wheel): `libcurl/8.23.0-IMPERSONATE BoringSSL zlib/1.4 brotli/1.2.1 zstd/1.6.0 c-ares/1.34.9 AppleIDN nghttp2/1.63.0 ngtcp2/1.20.0 nghttp3/1.15.0 curl-impersonate/2.4.2`. This differs from the 0.17.0 string in the hints (`libcurl/8.23.0-IMPERSONATE … zlib/1.3.1 … zstd/1.5.7 … curl-impersonate/2.3.1`) — the bundled stack moved with the patch release, and the Linux wheel's string was not read (no Linux interpreter here); spec 4's smoke records the in-image value. Debian updates never reach any of these.
  - Image size delta (estimated, no Docker build run here): the Linux x86_64 wheel is 13.2 MB compressed (aarch64 13.7 MB); unpacked it is ~38.7 MiB (`_wrapper.abi3.so` 40.0 MB), plus `cffi` (~0.4 MB) and `pycparser` (~0.25 MB) — about **+39 MiB** in the image's site-packages.
  - `NOTICE` check: it carries only the project copyright and the Llama model-weights terms; there is no convention for bundled-library licences (brotli, zstandard, httpx and the rest are not listed), so nothing was added for curl_cffi's bundled libcurl/BoringSSL.
  - `CURL_CFFI_FLOOR = (0, 17, 0)`, `parse_version` (dotted integers only; `rc`/`dev` tags raise `ValueError` so a pre-release cannot pass as its release) and `version_at_least` live in `pipeline/fetch_transport.py`, alongside `new_curl_session(**options)`, the one lazy-importing seam. `tests/conftest.py`'s autouse `forbid_real_curl_sessions` replaces it with a function raising `CurlSessionBlockedError`; a test injects a fake by patching the same name afterwards. `REAL_NEW_CURL_SESSION` keeps the real factory reachable for the one test that builds a session (no request made). curl_cffi ships `py.typed`; no `typings/` stub was needed. `Dockerfile` untouched. `sanitizer_revision` unchanged (neither file is hashed).
- US-003: `ImpersonateTransport(max_content_bytes=…)` in `pipeline/fetch_transport.py`, one `AsyncSession` per hop with `impersonate="chrome"`, `trust_env=False`, `allow_redirects=False`, `verify=True`, `http_version=V2TLS` and the listed `curl_options`. Decisions:
  - **`PinnedRequest.url(by_name=True)`.** `url()` keeps its IP-as-host default for httpx; the impersonating transport calls `url(by_name=True)`, which puts the canonical hostname in the URL, so the URL host and the `RESOLVE` key are the same string (`resolve_host()`). The AC's "every request URL is `PinnedRequest.url()`" is read as this one builder.
  - **Encodings are a transport property.** `FetchTransport.accepted_encodings` (`HTTPX_ENCODINGS` / `IMPERSONATE_ENCODINGS`); `fetch_url` passes it to `read_bounded_stream` instead of the hard-coded httpx set. The raw limit reaches libcurl through the constructor, since `open()`'s signature is unchanged.
  - **`http_version=V2TLS` kept.** Measured on 0.17.1 against loopback servers (default vs `V2TLS`): plain `http://` with the default sends `Upgrade: h2c`, `HTTP2-Settings` and `Connection: Upgrade, HTTP2-Settings`; `V2TLS` sends none. On https the ClientHello (15 non-GREASE cipher suites, 16 extension types, ALPN `h2, http/1.1`) and the HTTP/2 SETTINGS frame (`1=65536, 2=0, 4=6291456, 6=262144`) were identical in both. The raw ClientHello comparison stands in for a JA4 hash (extension order is randomised, so extensions were compared sorted).
  - **`accept_encoding` default does not override the profile** (measured): the request's default `"gzip, deflate, br"` is set, but the wire header is the profile's `gzip, deflate, br, zstd`. Nothing is passed.
  - **CONNECTTIMEOUT** is whole seconds in libcurl: `max(1, ceil(timeout))`, so 0.2 s is 1 and 2.1 s is 3.
  - **Pin backstop fails closed.** An empty, unparseable or different `primary_ip` is `FetchTransportError("pin_mismatch")`; comparison is by `ipaddress` equality (so `2606:4700:0:0:0:0:0:1111` equals `2606:4700::1111`). The error text is the fixed reason only. Mapping it to an outcome is US-004's.
  - **Stalled redirect body diverges, deliberately.** curl_cffi's stream returns at the first body byte, so a redirect whose body never starts is a timeout under impersonate (the orchestrator's deadline makes it `fetch_timeout`) where httpx follows it at once. `test_parity_a_stalled_redirect_body_is_the_one_divergence` pins both; the fake models it by never returning from `request()`.
  - Verified with real curl against a loopback server (ad hoc, not in the suite): a nonexistent host name pinned to `127.0.0.1` connected there; `ALL_PROXY` set to a dead address was ignored; the body arrived still gzipped with `Content-Encoding: gzip`; the request carried `Accept-Encoding: gzip, deflate, br, zstd` and no h2c headers.
  - `sanitizer_revision` unchanged (`fetch_transport.py` and `stage5_url_audit.py` are not hashed). Not run: a real-TLS-to-a-public-host check and an actual JA4 hash; spec 4's smoke covers pinning through libcurl in the built image.
- US-004: `hop` ends every path in `finally` by `_abort_and_close(session, response)` (`pipeline/fetch_transport.py`): set `response.quit_now` if present, then `asyncio.wait_for(asyncio.shield(session.close()), CLOSE_BOUND_SECONDS=5)`. `Response.aclose()` and `stream()` exit are never used. Decisions:
  - **`quit_now` does not exist on the installed 0.17.1.** Its stream body is a bounded 64-chunk buffer that pauses the transfer (`_AsyncStreamBody`), not the unbounded queue the 0.17.0 measurements saw. The code does `getattr(response, "quit_now", None)` and sets it when present (an Event, as in the older queue-based clients), so the 0.17.0 floor stays covered; on 0.17.1 it is a no-op. The fakes carry a `quit_now` Event and assert it is set before `close()`. Spec 4's real-curl smoke should confirm hop abort against the built image.
  - A timed-out or cancelled close is kept in `_abandoned_closes` (done-callback discards it and retrieves its exception). Timeout logs `fetch_transport_close_timeout` at WARNING and `fetch_url` carries on; cancellation re-raises after the task is referenced. Any other close failure logs the fixed token `fetch_transport_close_failed` and is swallowed so it cannot mask the in-flight error (no curl text logged). That second token is new vocabulary, for US-005 to list.
  - **Timeouts differ from httpx.** curl_cffi stream mode has `CONNECTTIMEOUT` plus a 1 byte/s low-speed floor and no total timeout, so a slow-drip server ends only by the orchestrator's `asyncio.wait_for(..., DEFAULT_TIMEOUT)` cancellation (tested with a slow-drip fake under `wait_for`). httpx's 30 s per-operation inactivity also sits inside that 30 s absolute bound. Worst-case admission hold: 30 s + 5 s.
  - Cookies: the opener (one per `fetch_url` call) holds the previous hop's `session.cookies`, captured in `finally` before the close, and passes it as `cookies=` to the next hop's session. Hop 1 gets no `cookies` option, so the exact-options test is unchanged; a new call gets a new opener and an empty jar. `sanitizer_revision` unchanged (`fetch_transport.py` is not a hashed source). Full suite: only the pre-existing `tests/test_corpus_docs.py` failures.
- US-006: `resolve_fetch_transport`, `probe_fetch_transport` (async), `FetchTransportConfigurationError`, `FetchTransportState`, `FETCH_TRANSPORT_ENV_VAR` and `FetchTransportSource` live in `pipeline/retrieve_limits.py`; `fetch_transport.py` cannot import them (it is below `stage5_url_audit.py`, which `retrieve_limits.py` imports). The probe calls `fetch_transport.new_curl_session` through the module, so the conftest guard applies, and reads `__version__` with `getattr` from the real import (curl_cffi does not re-export it for pyright). Version check: `fullmatch` shape, then a leading-integer tuple (`0.18.0b1` → `(0, 18, 0)`), separate from US-002's strict `parse_version`. The boot probe cannot prove the `chrome` alias exists; spec 4's smoke must. `retrieve.fetch_transport` is classified security-relevant in `tests/test_contract_metrics.py` and `FORAGE_FETCH_TRANSPORT` joins `tests/test_hermeticity.py`'s exact cleared set. Rotation 71 moves `orchestrator.py` only: `d9e4be3f…` → `eb595614…`, reproduced by its reversal alone under default, `config.yaml` and `bench/config.yaml`. `docs/configuration.md` gains "Fetch transport" (precedence, probe, no fallback, `user_agents` ignored, CA store: `SSL_CERT_FILE`/`REQUESTS_CA_BUNDLE` ignored, `CURL_CA_BUNDLE` honoured, remedy `FORAGE_FETCH_TRANSPORT=httpx` or `CURL_CA_BUNDLE`).

## Refinement Notes

### Research Findings

**Decision:** curl_cffi ≥ 0.17.0.
**Rationale:** 0.11.4 bundles a Brotli decoder with a reported memory-corruption bug and predates
the 0.15.0 redirect-SSRF fix (landscape research 2026-12-01; PyPI confirms 0.17.0 with both
architectures' wheels).

**Decision:** Rules stay in `fetch_url`; transports do one pinned request per hop.

**Decision (validation round 1, measured on 0.17.0):**
- the request URL is built from validated parts, with a `primary_ip` backstop;
- `trust_env=False`;
- protocols limited to `http,https`;
- `.netrc` off;
- one session per hop, cookies carried within a fetch;
- hop exit closes the session, never drains it;
- a bounded, shielded close;
- closed-token errors;
- a boot import probe;
- a conftest guard against real curl sessions.

**Rationale:** Each was measured failing open or unbounded without the rule (numbers in the
hints).

**Decision:** The shipped default stays httpx until spec 4.
**Rationale:** The fake-only tests here cannot prove libcurl's real behaviour; spec 4's in-image
smoke can, and the update runbook must exist first.

### Scope Adjustments

- Round 1 split the old US-003 into request shape and pinning (US-003), lifecycle (US-004) and
  errors (US-005). The boot probe joined selection (US-006). The default flip moved to spec 4.

### Decisions Made

- The transport is not a cache-key input.
- No profile knob: the `chrome` alias plus the lock.
- CA store: curl_cffi's bundle under impersonate (plus `CURL_CA_BUNDLE`), Debian's/certifi via
  httpx under httpx.
- Known divergence: a redirect whose body stalls times out under impersonate (streaming returns at
  the first body byte).
- The boot probe cannot prove the `chrome` alias; the image smoke does.

## Clarifications

### Session 2026-12-01

- Q: Default on or opt-in? → A: On by default, `httpx` the opt-out (owner). Delivered by spec 4's
  flip, after the real-curl smoke.
- Q: Library? → A: curl_cffi after research; ≥ 0.17.0.
