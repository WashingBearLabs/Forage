<!-- Template Version: 2.0.0 -->
# CODE_ARCH.md

> Last updated: 2026-12-27
> Updated by: Claude (posture-rewrite US-003: policy_core, session_policy, auth)

---

## Overview

Forage is a **single-process FastAPI service, 10,337 lines** (plus 1,538 lines of CI-only
smoke drivers and 1,439 lines of operator scripts under `scripts/` (measured `wc -l`, sum of the table below), none of which ship in
any image; all figures measured outside `tests/`), with a deliberately flat
module layout: the top-level modules sit at the repo root rather than inside a `forage/`
package. That is a decision, not an accident — it keeps the Dockerfile's `COPY` lines,
`pipeline/sanitizer_revision.py`'s hashed source paths, and the whole moved test suite
working unchanged after the extraction from Poppy. A cosmetic rename into a `forage/`
package is deferred to a later epic; **do not do it opportunistically.**

Design principles:

1. **Report, don't decide.** Every stage emits signals and confidence. Trust decisions
   belong to the calling agent. Nothing here silently drops content on a policy judgment
   the caller cannot see.
2. **Fail loud, never silently degrade.** A missing model, an unreachable cache, or a
   refused URL surfaces in `/health`'s body and in the response envelope. The service
   returns 200 with an honest body far more often than it returns an error code.
3. **Deterministic before probabilistic.** The cheap regex scan (stage 2) runs before ML
   inference (stage 3) so obvious attacks never reach the model.
4. **12-factor config.** Environment variables at container start plus a mounted
   `config.yaml`. No vault client, no config database, no secret-bearing runtime API.

---

## Directory Structure

```
.
├── retrieval_app.py         # FastAPI app: the 5 endpoints, startup, health/metrics,
│                            # and every response model the contract documents
├── models.py                # Pydantic request/response models
├── mcp_surface.py           # optional /mcp (Streamable HTTP), SDK imported lazily
├── mcp_relay.py             # stdio relay to a running Forage's /mcp
├── egress_watch.py          # the API's background poller of the egress proxy's admin
│                            # socket (feeds /health and /metrics); never on a request path
├── cache.py                 # Valkey/Redis content cache (closed log vocabulary)
├── url_validator.py         # SSRF defense: RFC1918 rejection, DNS-rebinding checks
├── model_fetcher.py         # Weight acquisition: the pinned revision, the HF fetch,
│                            # the GHCR mirror fallback (oras), exact-set manifest
│                            # verification, safetensors-only allowlist,
│                            # one-generation quarantine, and the single-flight
│                            # backoff retry that converges a degraded sidecar
├── weights_manifest.json    # The committed weight pin — the real five-entry
│                            # manifest since US-003's supervised vendoring run
├── contract_smoke.py        # CI-only: asserts a running image's /health contract.
├── searxng_smoke.py         # CI-only: stands the companion image up beside a
│                            # Valkey on an --internal network and probes it.
│                            # Not in the image — the Dockerfile COPY list is explicit
├── config.yaml              # UA pool, trusted domains, blocklist, thresholds, limits
├── Dockerfile               # one image: CUDA torch on amd64, CPU torch on arm64;
│                            # digest-pinned base, uv.lock install,
│                            # secret-free (no build ARG, no baked weights), ships
│                            # contract/ at /app/contract/, and normalized for
│                            # reproducibility (no apt logs, no import-time .pyc)
├── docker-entrypoint.sh     # 17 lines: `exec "$@"`. Vault-free by design.
├── pyproject.toml           # uv/hatchling/ruff/pyright/pytest config
├── uv.lock                  # torch per arch (cu130 amd64 / CPU arm64); CUDA payload only
│                            # in the `cuda` extra (scripts/check_lock_cuda_scope.py)
├── pipeline/                # the five sanitization stages + orchestrator + contract
├── egress/                  # the egress proxy, its own process (`python -m egress serve`):
│                            # policy (config, addresses, decide, resolve), listener
│                            # (server, request, plain, tunnel, pump, body, sockets),
│                            # sessions (sessions, registry*, session_auth, wiring, keygen),
│                            # health (status, admin, metrics) and the closed vocabulary
│                            # (tokens, logs). Imports no API module, only pipeline config and session_policy
├── compose/                 # minimal.yml, full.yml, gpu.yml and egress.yml (the overlay
│                            # that adds the `egress` profile: egress-keygen + egress-proxy)
├── promptguard/             # Llama Prompt Guard 2: classify_windows + max-score classify
├── searxng/                 # the forage-searxng companion image: Dockerfile
│                            # (digest-pinned base) + config/ (settings.yml, limiter.toml)
├── contract/                # the frozen wire contract: openapi.yaml (generated) and
│                            # openapi.yaml.sha256, the committed anchor every other
│                            # copy is verified against (generated, never hand-edited),
│                            # plus GOVERNANCE.md — the semver rules, the nineteen recorded
│                            # rulings, and the consumer vendoring procedure. Copied
│                            # whole into the image and published as Release assets
├── SECURITY.md              # reporting channel, supported versions, in/out of scope;
│                            # the posture itself stays in README.md
├── scripts/                 # operator-only, run by hand: vendor_weights.py vendors the
│                            # pinned weights to the private GHCR mirror;
│                            # export_contract.py regenerates contract/;
│                            # generate_confusables.py regenerates
│                            # pipeline/confusables.py. Ships in no
│                            # image — the Dockerfile COPY list names nothing here
├── tests/                   # 129 test_*.py modules (+ conftest.py, fakes.py, __init__.py); flat, one module per subject
├── docs/                    # configuration.md, weights.md, releases.md, searxng.md,
│                            # bootstrap-notes.md, bootstrap-scan.txt
└── kit_tools/               # this documentation framework + feature specs
```

---

## Key Modules

| Module | Lines | Responsibility |
|--------|------:|----------------|
| `pipeline/provider_transport.py` | 191 | HTTPX/httpcore HTTP/1.1 network-stream adapter: enforces the remaining raw entity budget before each read, observes framing through public h11 events, and preserves verified TLS and closed error mapping. Both providers share it. |
| `pipeline/config_overlay.py` | 215 | `FORAGE_CONFIG_OVERLAY`: reads the overlay file (bytes, size-bounded, strict loader refusing aliases, merge keys and duplicates), validates names, nulls and shapes against the caller's `known_keys`, and merges (blocks per leaf, lists and scalars replace). Raises `ConfigOverlayError` with one of six closed tokens, always `from None`. Imports nothing from `retrieval_app`; `retrieval_app._apply_config_overlay` runs it (through `config_load.apply_config_overlay`) right after `_load_config()`. Not a `_REVISION_SOURCES` member. |
| `pipeline/config_load.py` | 132 | `KNOWN_CONFIG_KEYS`, the `config.yaml` file loader, the overlay step and the `policy_domain_entries_max_bytes` reader, importable without `retrieval_app` or torch. Logs nothing; `retrieval_app`'s wrappers own the log lines. Not a `_REVISION_SOURCES` member. |
| `egress/config.py` | 491 | `egress_settings_from_config` and `load_proxy_config`: the operator's `egress:` block. A broken `allowed_hosts` / `allowed_ports` is soft-closed (`Invalid`, reported, nothing allowed); any other malformed value raises an `EgressConfigError` subclass whose `str()` is a closed token. Logs nothing. |
| `egress/types.py` | 149 | Every shared egress type, so the modules that use them never import each other. |
| `egress/hostnames.py` | 38 | `canonical_host`: `url_validator.canonicalize_host` plus ASCII names with `_` (compose service names); refuses `%` and brackets. No `egress/` file is a `_REVISION_SOURCES` member. |
| `egress/addresses.py` | 169 | Address classes from explicit network tables (never the `ipaddress` properties); pure, no DNS. Local-use NAT64 (`64:ff9b:1::/48`) is reserved, never read. |
| `egress/decide.py` | 118 | `decide`: the ten-step policy for every destination, returning the first refusal token. Logs nothing. |
| `egress/resolve.py` | 223 | Bounded DNS resolution on daemon threads (admission capped at four queued-or-running lookups per worker) and address pinning; the connection goes to the one pinned address. |
| `egress/server.py` | 714 | The server shell: listeners, catch-all, extension points, shutdown; an unexpected exception becomes `internal_error` by type name only. |
| `egress/request.py`, `egress/responses.py` | 301, 40 | The request-head parser (bounded, never raises on peer input) and the one refusal-response builder. |
| `egress/plain.py`, `egress/tunnel.py`, `egress/forward.py`, `egress/body.py`, `egress/pump.py` | 163, 131, 102, 149, 333 | Plain-HTTP forwarding, `CONNECT` tunnels, the dial / `allow` line / close helpers both share (`forward.py`), framed request-body forwarders and the bounded byte pump (idle, byte-cap, lifetime and slow-reader limits) they share. |
| `egress/sockets.py` | 91 | Hardened binding of the unix sockets: fits `sun_path`, never steals a live socket, never wider than the intended mode. |
| `egress/sessions.py` | 243 | The session table: injected clocks, leases, per-session origin sets. Pure. |
| `egress/registry_protocol.py` | 265 | The registry wire format shared by both sides: canonical form, MAC, strict decode, closed token tuples, key-file format. Standard library only. |
| `egress/registry.py`, `egress/registry_client.py` | 379, 198 | The authenticated registration socket (one signed JSON line per connection) and its typed client. |
| `egress/auth.py`, `egress/session_auth.py`, `egress/wiring.py` | 125, 279, 92 | The listener's session seam, `Proxy-Authorization` authentication and per-connection admission, and the assembly of the session machinery onto the listener. |
| `egress/keygen.py` | 148 | `python -m egress keygen`: create or rotate the registry key file; closed output. |
| `egress/listener_config.py`, `egress/sessions_config.py`, `egress/admin_config.py`, `egress/bounds.py` | 160, 67, 40, 59 | Parsers for the flat `egress.*` socket-path, bound and session keys, and the plain bound values; every failure is a closed token. |
| `egress/status.py`, `egress/admin.py`, `egress/metrics.py` | 173, 206, 74 | The status document (strict `StatusDocument` on the proxy, tolerant `StatusView` on the API), the admin socket serving `GET /status` only, and the counters over closed key sets. |
| `egress/tokens.py`, `egress/logs.py` | 118, 171 | The single registry of the proxy's closed vocabulary (refusal tokens, where each is seen), and process-wide logging with closed formats and nothing foreign. |
| `egress/__main__.py` | 212 | `python -m egress` (`serve`, `keygen`, `status`): a fixed usage line, nothing heavy imported. |
| `egress_watch.py` | 274 | The API's `EgressWatch`: polls the admin socket on an interval, keeps the last good `StatusView`; readers take an in-memory `snapshot()`, so no request path waits on the proxy. Feeds `/health` `capabilities.egress_proxy`, the two `egress_proxy_*` degraded reasons and `/metrics.egress`. |
| `pipeline/search_targets.py` | 42 | Frozen search latency targets, validated unconditionally at boot through shared `config_bounds.bounded_int`. Neither target is a deadline or sanitizer-revision input. `/search` reads `app.state.search_targets`; the first-token target is log-only. |
| `pipeline/orchestrator.py` | 1128 | Drives the five stages end to end. Since `search-provider-abstraction` US-002 it reaches search backends through the `SearchProvider` seam rather than calling SearXNG itself: it sets the candidate budget, re-applies its own slice, bounds `unresponsive_engines`, and maps a `ProviderFailure`'s closed `detail` onto `searxng_error` / `searxng_unavailable`. `_DEFAULT_SEARXNG_URL` and `_SEARXNG_ENGINES` survive here as **assigned aliases** of `pipeline/search_providers/searxng.py`'s public constants (three test modules import the private names from here); the definitions live in the provider. Since `hardening-search-sanitization` US-001 the per-result sanitization loop keeps **two forms** of `title` and `snippet`: `_scan_forms_for_search_text` returns `(wire_form, scan_form)`, where the scan form is what Stages 2 and 3 see and the wire form is its whitespace collapse (`wire_form == " ".join(scan_form.split())`, so nothing reaches the wire unscanned). The scan form keeps line breaks, which is what lets Stage 2's line-anchored patterns fire anywhere in the field. Order: NFC → a **first** control strip on the raw provider value (the parser maps a raw NUL to U+FFFD, outside the strip's class) → a parser-input bound of `_SEARCH_PARSER_INPUT_MULTIPLIER * max_length` (4×, measured — truncation now follows extraction, so without it the parser would see the whole provider body per field) → `extract_html` on the `<div>`-wrapped text (one entity level) → `html.unescape` (the second level) → a **second** control strip for what those decodes produced → `normalize_text` → truncate once at the field's cap. `_sanitize_search_text` survives for the URL call site only. Since `hardening-search-sanitization`
US-004, `SearchResult.engine` is also routed through `_normalize_search_text`
(`_MAX_SEARCH_ENGINE_LENGTH = 64`) rather than passed through unexamined; it is not routed
through the structural scan or PromptGuard, unlike `title`, `url` and `snippet`. The busiest
file in the repo. |
| `retrieval_app.py` | 1824 | FastAPI app + the five endpoints, startup wiring, `/health` body assembly, the legacy-capability break-glass warning. Since `forage-contract` it also carries the documentation surface: the five per-shape error **mirrors** (US-001) and the six `/metrics` response models (US-005), all `extra="forbid"`, none of which any emission site routes through — the emission sites are unchanged and parity tests hold the models to them. The `FastAPI(...)` call serves `title="Forage"`, `version=CONTRACT_VERSION` and the no-auth/private-network posture, so `/openapi.json` cannot disagree with `/health` about which contract this process implements. Since `hardening-promptguard-86m` US-006 the lifespan alone refuses a disallowed `FORAGE_MODEL_ID`, passes the resolved id into `WeightAcquisition` and the memory advisory, and publishes `app.state.promptguard_model`; `/health` reads that id unconditionally without re-reading the environment. `perform_retrieve(state, body)` and `perform_search(state, body)` are the single paths behind `POST /retrieve` and `POST /search` (normalization, policy resolution, metrics, effective-policy stamp; for search also provider-chain request policy); each route is one call to its function. |
| `cache.py` | 860 | Valkey content cache. **Never logs the connection URL** — it may carry a password; enforced by a closed log vocabulary and a dedicated regression test. |
| `models.py` | 470 | Pydantic models for every request and response shape. |
| `pipeline/stage4_structuring.py` | 309 | Assembles the response object and the composite trust score. `finalize_quarantine` builds every quarantined result with `title=None` beside the fixed body (`structural-wire-closure` US-001, GOVERNANCE ruling (m)); summary mode reads `main_content_is_fallback` instead of inferring it from `main_content == raw_text`. |
| `pipeline/stage1_extraction.py` | 663 | HTML extraction → `raw_text` (for scanning) + `main_content` (for the agent). One parse also feeds two `structural-hardening` additions: `_extract_inline_text`, the scan-only inline-joined text (`extract_html(with_inline=True)` → `scan_text_inline`), built by one iterative walk with a block-element allowlist and no tree mutation; and `_prune_hidden`, the body-only visibility pass over inline signals that runs on a `copy.copy` of the soup (the original is untouched when no body descendant carries `hidden`, `aria-hidden` or `style`) and feeds only `main_content`. When trafilatura fails on a pruned page, the fallback is the pruned flattened text and `main_content_is_fallback=True`; it is `None` when nothing was pruned. |
| `pipeline/stage5_url_audit.py` | 237 | Outbound fetch with manual redirect following and redirect-chain auditing. `FetchResult` carries `cf_challenge` and `waf_challenge`, header booleans set from the final hop only; the pure `detect_challenge` turns them plus the first 64 KiB of body into `ChallengeSignal` members that the orchestrator captures, with `status_code`, before `del fetch_result`. `ERROR_HANDLING.md` is unchanged: no new error code. |
| `pipeline/pdf_subprocess.py` | 297 | PDF parsing isolated in a subprocess (pypdf is not trusted with hostile input in-process), for both routes; also `spool_dir()`, the process-private `0700` spool directory, and `extract_pdf_bytes_in_subprocess`, `/retrieve`'s bytes entry point. |
| `pipeline/stage2_structural.py` | 608 | Deterministic regex injection scan: 24 case-insensitive, linear patterns in `_PATTERNS`, plus the scan-form builder (`structural_scan_forms` → lazy `ScanForms`; `decode_scan_text`; `fold_scan_forms`), `scan_structural_forms` (worst verdict across forms, stop at first `blocked`, refusal flag), `combine_scan_results` (worst verdict wins, flags and penalty from the first result at it) and `scan_raw_markup` over the `_MARKUP_PATTERNS` subset. |
| `pipeline/confusables.py` | 2443 | **Generated — never hand-edit.** `FOLD_TABLE`, `PRE_NFKC_TABLE`, `AMBIGUOUS_IL` and the provenance constants (`UNICODE_VERSION`, `CONFUSABLES_SHA256`, `NFKC_UNICODE_VERSION`). A `_REVISION_SOURCES` member since `structural-scan-forms` US-005. |
| `scripts/generate_confusables.py` | 335 | Writes `pipeline/confusables.py` from the sha256-pinned UTS #39 `scripts/data/unicode/confusables.txt` plus the reviewed `forage_supplement.tsv`; computes the pre-NFKC table from the running interpreter's `unicodedata`. `--check` (and `tests/test_confusables.py` via `drift_report`) fails on any drift, so a Python Unicode upgrade can legitimately fail it: regenerate and review. Ships in no image. |
| `pipeline/smart_extraction.py` | 207 | Summary mode that preserves high-signal content (stats, quotes, references). |
| `url_validator.py` | 336 | Private-IP rejection and DNS-rebinding protection, plus the service's one host canonicaliser. `canonicalize_host` / `canonical_host` (literals first: an IPv6 literal is recognised by its colons and never reaches the encode; every other host loses exactly one trailing dot, is lower-cased, is UTS-46-encoded via **`idna`** — a direct dependency, floor `>=3.7` for CVE-2024-3651 — and only then classified as numeric or named) and `private_address_class`, which reports *how* an address was reached (`private_literal` / `embedded_private`) and unwraps IPv4-mapped, 6to4, Teredo, prefix-guarded NAT64 and prefix-guarded IPv4-compatible embeddings. In `_ROOT_REVISION_SOURCES` since `hardening-search-sanitization` US-003. |
| `pipeline/extraction_limits.py` | 181 | Resource limits from `config.yaml`'s `extraction:` block. |
| `pipeline/stage1_upload.py` | 172 | Upload path for `/extract` (gated by `extract_route_enabled`). |
| `promptguard/classifier.py` | 296 | Loads and runs Llama Prompt Guard 2 (`use_safetensors=True` — the loader can never fall back to a pickle); absent weights → degraded, never silent. `classify_windows(text, *, max_chunks=None)` returns per-window scores and chunk texts in document order, enforcing the budget before inference; `classify()` delegates to it and preserves max-score pooling and all tied chunks. Stage 3 consumes `classify_windows()` for both verdict rules. The classifier source is not a sanitizer-revision input; the stage-3 rule is. |
| `model_fetcher.py` | 1995 | Per-model weight acquisition. `_manifest_entry(path, model_id)` memoises both entries and failures; `resolve_revision(model_id)` is total (shaped override, selected pin, default-only fallback, otherwise `unpinned`). `acquire_and_load` refuses an unusable/unknown entry or unpinned revision before any snapshot lookup, then verifies cache → **Hugging Face → GHCR mirror**. All legs verify the requested pair against `weights_manifest.json.models`, exact-set and safetensors-only, with symlink containment and one-generation quarantine. The mirror extracts with `filter="data"` into bounded staging, verifies there and installs by rename. `_load_verified` independently re-derives requested and manifest snapshot paths, requiring equality and existence before loading from `$HF_HOME/hub` offline. `WeightAcquisition(model_id=...)` forwards identity through its single-flight, 30 s→10 min jittered retry loop. Six runtime environment variables since US-006: `resolve_model_id()` returns `(id, allowed)` for `FORAGE_MODEL_ID`; only the lifespan raises `ModelConfigurationError`, keeping revision fallbacks total. The allowlist is 22M and 86M; `DEFAULT_MODEL_ID` is the 86M since the 2026-10-06 owner ruling, and `DEFAULT_MODEL_REVISION` is its pin `a8ded8e697ce7c355e395a0df51f94adb4a2fd27`. |
| `pipeline/stage1_pdf.py` | 156 | PDF branch of stage 1. |
| `pipeline/stage3_promptguard.py` | 282 | ML injection scan: strict max-score rule OR opt-in consecutive-window contiguity rule; trusted domains skip both. Frozen `PromptGuardSettings`, `PromptGuardConfigurationError` and the once-at-boot `promptguard_settings_from_config` builder live beside the rule. Windows `0` ships disabled, otherwise 2–8; threshold defaults to an absolute server-side 0.5. Flags union window indices in document order; stage 4 remains unchanged and publishes diagnostic labels only. |
| `pipeline/policy_core.py` | 167 | The one pure place a request is resolved against operator policy: precedence operator, then request, then session; the operator owns trust and a caller may only narrow (no `promptguard_fail_closed` off, no threshold at the ceiling, no self-exemption through `trusted_domains` or `verified_domains`). Carries the per-route `enforce` / `signals_only` setting, which only the operator can set. Not a `_REVISION_SOURCES` member. |
| `pipeline/session_policy.py` | 571 | The read/act origin-set schema (act ⊆ read, fixed at creation) and the per-session policy snapshot the egress proxy (T4.3) and interactive sessions (T4.5) carry: `derive` narrows only, `is_within` checks it against live policy, `serialise` / `parse` are its ASCII-JSON wire form. No enforcement mode, trust tier or credential in it; refusals are closed tokens that never echo the input. Internal interface, not part of `contract/openapi.yaml`. |
| `mcp_surface.py` | 525 | The optional MCP surface. Resolves the gate (`FORAGE_MCP_ENABLED`, else `mcp.enabled`; invalid refuses boot) and the Host/Origin allowlists once at boot, then serves `search` and `retrieve` over stateless Streamable HTTP at `/mcp` through the SDK's low-level `Server`, with tool schemas generated from the Pydantic models. The `mcp` SDK is imported lazily and only from here; nothing is imported while the gate is closed. Mounted by a dispatcher middleware, not a route, so `/mcp` is absent from `openapi.yaml`. Refusals are closed reasons that never echo the value. |
| `mcp_relay.py` | 580 | The stdio relay: `python -m mcp_relay --url …/mcp`. Speaks MCP over stdin/stdout to the client and Streamable HTTP to a running Forage; loads no model, holds no policy. Token from `FORAGE_API_TOKEN` only, never argv; stdout is protocol messages only. |
| `perform_retrieve` / `perform_search` (in `retrieval_app.py`) | — | The shared service layer: each lifts the handler body (budget refusal, `resolve()`, provider-chain policy, metrics, effective-policy stamping). The HTTP routes and the MCP tools both call them, so there is one policy path. |
| `pipeline/auth.py` | 34 | `verify_bearer`: the one header check behind the optional `FORAGE_API_TOKEN` (off by default; `/health` exempt). Exactly one `Authorization` header, `Bearer`, SHA-256 digests compared in constant time; never logs. |
| `pipeline/contract.py` | 358 | The versioned response contract (`contract_version`, currently **1.11.0**), the 19-code error vocabulary, and the `ContentKind` Literal. |
| `contract_smoke.py` | 759 | CI's published-image smoke: polls a running container's `/health`, validates it against the same `HealthResponse` model the golden test pins, and reads every wire value from `pipeline/contract.py` at run time. Two modes via `--expect-status`: `degraded` (the default, CI's weights-free image) and `healthy` (a container started with weights — the three PromptGuard-coupled checks invert, every other check is identical); the wait polls until `/health` answers 200 with the expected `status`, not merely the first 200. With `--image` (US-004) it also `cat`s `/app/contract/openapi.yaml` out of the candidate image, hashes it against the `--anchor` file (default the committed anchor) and compares its `info.version` with the version the container serves. Ships in no image. |
| `searxng_smoke.py` | 779 | CI's companion-image smoke: creates an egress-free Docker network, runs SearXNG beside a Valkey and probes it from a third container. Docker goes through an injected runner and every judgement is a pure function, so `tests/test_searxng_smoke.py` covers the failure branches without a daemon. Ships in no image. |
| `scripts/vendor_weights.py` | 1198 | Operator-only, supervised: `--model-id` (default `DEFAULT_MODEL_ID`, now the 86M; no environment selection) and `--revision` flow through download, per-model manifest merge and scoped diff, deterministic symlink-dereferenced tarball, real-verifier self-check and revision-tagged push. The safetensors allowlist is enforced **at generation time**, other model entries are preserved, and GHCR privacy is checked after push. No credential reaches an argv. Ships in no image; `docs/weights.md` is the procedure. |
| `scripts/export_contract.py` | 327 | Operator-only: renders `app.openapi()` into `contract/openapi.yaml` in a canonical form pinned here (JSON round-trip, no anchors, sorted keys, `width=88`), writes the sha256 anchor, and writes the drift check's own committed failure case. Byte-stable across processes and hash seeds — `tests/test_contract_export.py` calls `drift_report()` directly, so the gate runs on every `uv run pytest` rather than in a lane someone has to remember. |
| `pipeline/sanitizer_revision.py` | 94 | Hashes ten source files — the nine `pipeline/` sources (`_REVISION_SOURCES`, `confusables.py` the ninth since `structural-scan-forms` US-005) plus repo-root `url_validator.py` (`_ROOT_REVISION_SOURCES`, resolved against `pipeline_dir.parent`) — the model identity, `idna@<version>`, `unicodedata@<version>`, max threshold, contiguity windows and contiguity threshold into a `sanitizer_revision` string. The last three inputs are ASCII, in that order, even when contiguity is disabled. See the gotcha below. |
| `pipeline/search_providers/searxng.py` | 262 | `SearxngProvider` — the key-less free floor behind the protocol, and the home of `DEFAULT_SEARXNG_URL`, `SEARXNG_ENGINES`, `HTTP_STATUS_DETAIL_PREFIX` and the closed `_SEARXNG_FAILURE_DETAILS` vocabulary. A behavior-preserving extraction of the `httpx` block that used to sit inline in `run_search_pipeline`, with two recorded deviations: `trust_env=False` on the client and a `reason` text that no longer carries `str(exc)` or userinfo. Not in `_REVISION_SOURCES`, for the same reason as `base.py`. |
| `pipeline/search_providers/base.py` | 146 | The `SearchProvider` protocol (`name`, `paid`, `origin`, `search()`) plus the internal `ProviderSearchResult` / `ProviderFailure` types and the closed `FailureClass` vocabulary every backend implements. First nested package under `pipeline/` (its `__init__.py` is the registry, below, not a bare marker); not in `_REVISION_SOURCES` — provider code changes what is fetched, not how it is sanitized. |
| `pipeline/search_providers/brave.py` | 504 | `BraveApiProvider` (`feature-brave-provider`) — the paid Brave LLM-Context backend, `paid = True`, returning content chunks (`content_kind="chunk"`, `engine="brave-api"`, deliberately distinct from SearXNG's own `brave` sub-engine) parsed against one owner-captured pinned sample (`tests/fixtures/brave/llm_context_sample.json`). A hardened per-call `httpx.AsyncClient` (`trust_env=False`, `follow_redirects=False`, TLS verified) against a fixed constant endpoint, a response body bounded before any `json.loads`, and `config.yaml`-tunable timeout/chunk/query caps read unconditionally in the lifespan. Also home of `brave_key_present()` — strip, non-empty; the one key-presence helper the registry and `/health` share (ruling 28) — and of the closed `_BRAVE_FAILURE_DETAILS` vocabulary every failure's `detail` token is drawn from (`http_401`/`http_403` → `auth`, `http_429` → `rate_limited`, everything else → `hard_error`). Not in `_REVISION_SOURCES`, for the same reason as the other two provider modules. |
| `pipeline/search_providers/__init__.py` | 154 | The provider **registry and chain builder**: `build_provider_chain(...)` turns the `FORAGE_SEARCH_PROVIDERS` names into ordered `SearchProvider` instances, refuses boot on an unknown name, and skips a configured `brave` that has no usable key with the WARNING `brave_skipped_missing_key` (the key-less floor); `_KNOWN_PROVIDER_NAMES` is the closed set of chain tokens (ruling 23). Not in `_REVISION_SOURCES`. |
| `pipeline/search_providers/policy.py` | 88 | `apply_request_policy(...)` (`search-policy-and-health` US-010, `hardening-provider-bounds` US-004): four docstring-mirrored blocks normalise the first eight entries, match names/count ignored entries, keep the longest named paid prefix and all free providers, then remove all paid providers if fallback is forbidden. Configured order is preserved; a paid provider after an unnamed paid provider is never promoted. Known prefix drops have no counter or log; ignored entries retain per-entry `search.policy_unknown_provider` counting. Not in `_REVISION_SOURCES`. |

---

## Patterns That Matter

**Stages 1, 2 and 4 run off the event loop, on both routes.** Since
`hardening-retrieve-parity` US-002, `extract_html` (a fetched page's HTML), `scan_structural`
and `structure_sanitization_result` are called through `asyncio.to_thread`, as stage 3's
inference already was — the latter two inside `sanitize_and_structure`, so `/retrieve` and
`/extract` share them, with byte-identical output. A pathological page therefore cannot stall
`/health`. `/retrieve`'s fetch and stage 1 run under a second `ExtractionAdmissionController`
(`app.state.retrieve_admission`, built by `from_retrieve_settings`), acquired after the cache
read and released in `finally` after stage 1, and the fetched body is deleted with the slot
so a request waiting on the classification permit holds only its extracted text. `/search`'s
per-result `scan_structural` over bounded fields stays on the loop.

**Both routes parse PDFs in the worker.** Since `hardening-retrieve-parity` US-003 a fetched
PDF on `/retrieve` goes through `extract_pdf_bytes_in_subprocess`, which spools the body to a
`0600` `forage-retrieve-pdf-*` file in `spool_dir()` (`<TMPDIR>/forage-spool-<uid>`, `0700`,
created on first use and verified with `lstat` on every call, never repaired) and calls the
same `extract_pdf_in_subprocess` `/extract`'s uploads use — spawned, under `/extract`'s
rlimits and `extraction.max_promptguard_chunks` — inside `asyncio.to_thread` and the
admission slot, unlinking in `finally`. The in-process `stage1_pdf.extract_pdf` is now
reached only by `run_extract_pipeline`, the bytes-in `/extract` path. The mapping around the
call is most-specific first — `PDFClassifiableTextLimitError` (→ `content_too_large` /
`promptguard_budget`), `PDFEncryptedError`, `PDFNoTextError`, `PDFExtractionError`, `OSError`
(→ `extraction_failed` with the four `contract.RETRIEVE_PDF_*` reasons) — because every PDF
failure subclasses `PDFExtractionError`. `_spool_upload` writes into the same directory, and
the lifespan checks it once so a planted directory refuses boot.
The fetched-PDF task remains owned until the bounded worker is reaped and the spool is
unlinked, even if the request is cancelled repeatedly. `asyncio.wait` does not cancel the
worker task; the pipeline retrieves its outcome and propagates pending cancellation only
after cleanup, before leaving the admission slot. Merely cancelling a `to_thread` await
would detach the still-running thread and release admission early.

**The sanitizer revision is a content hash of source files *and of the model pin*.**
`sanitizer_revision.py` resolves `_REVISION_SOURCES` relative to its own file and
`_ROOT_REVISION_SOURCES` against its parent, and hashes the ten files in that order, then
the model identity (`MODEL_ID@revision`), then `idna@<version>`, then `unicodedata@<version>`, then the configured threshold;
the value ships in every `/health` body and response envelope so a consumer can tell which
sanitizer version produced a result. Editing any of those ten files — or bumping `idna` or Python's Unicode database,
whose UTS-46 tables decide which hosts the search audit drops and `validate_url` refuses —
changes it. That
is the intent, but it means Forage's revision has **deliberately diverged** from Poppy's
since the vault-free config work (`e6b2b56d…` → `2b8d7e9a…`), moved again when the
`ruff format` CI gate reformatted `stage2_structural.py` (`2b8d7e9a…` → `cd00a8b4…`) — a
format-only rotation, taken deliberately at gate installation — a third time when the
pyright-strict burn-down retyped `stage1_extraction.py` and `stage2_structural.py`
(`cd00a8b4…` → `0537316d…`), a fourth when the weights became a runtime input and the
pinned revision joined the identity (`0537316d…` → `5927038d…`, no source byte moved), and
a fifth with the contract bump to `1.1.0` (`5927038d…` → `fa4691c5…`, `contract.py` +
`orchestrator.py`) — the first rotation taken *for* the invalidation rather than despite
it, now that the revision keys the content cache — and a sixth when the error vocabulary
joined `contract.py` (`fa4691c5…` → `8b1b7f78…`, `forage-contract` US-001: typing and
docstrings only, zero wire bytes changed, contract still `1.1.0` then). The three most
recent are `search-provider-abstraction`'s: a seventh when the inline SearXNG call left
`orchestrator.py` for `SearxngProvider` (`8b1b7f78…` → `ee4450d9…`, US-002 — the provider
module is not hashed, so `orchestrator.py` alone moved), an eighth for the `providers=`
chain seam (`ee4450d9…` → `e7038672…`, US-003), and a ninth with the contract bump to
`1.2.0` (`e7038672…` → `b7871b20…`, US-004 — `contract.py` + `orchestrator.py`, the epic's
only two-file rotation, each file's contribution measured by reverting it in turn). Four
more followed from `search-fallback` and `search-policy-and-health`: a tenth for free-first
chain traversal (`b7871b20…` → `55e2af1b…`, US-001 — `orchestrator.py` alone), an eleventh
for fallback telemetry and per-result provenance (`55e2af1b…` → `5249def6…`, US-003 —
`orchestrator.py` alone; `models.py`'s matching wire fields are not hashed), a twelfth for
failure-class discrimination (`5249def6…` → `f0b93318…`, US-002 — `orchestrator.py` alone,
a lone-`searxng` chain carved out and unaffected), a thirteenth for the per-request
policy literal (`f0b93318…` → `dc3ff92a…`, `search-policy-and-health` US-010 —
`contract.py` alone; `retrieval_app.py`, where the new 422 is raised, is not hashed), and a
fourteenth when `contract.py`'s `CONTRACT_VERSION` docstring gained the completed 1.2.0
change record (`dc3ff92a…` → `41ac98ca…`, `search-policy-and-health` US-003 —
`contract.py` alone; `retrieval_app.py` and `models.py`, where the new
`/search`/`/retrieve` boundary text lives, are not hashed), and a fifteenth — **the first
rotation that changes sanitization behaviour** — when `orchestrator.py` gained
`_scan_forms_for_search_text` (`41ac98ca…` → `b0ca8d9a…`,
`hardening-search-sanitization` US-001 — `orchestrator.py` alone, measured from a clean
tree), and a sixteenth — **the second** — when `_canonicalize_search_url` became the
`_SEARCH_URL_RULES` registry (`b0ca8d9a…` → `42485686…`,
`hardening-search-sanitization` US-002 — `orchestrator.py` alone, measured from a clean
tree), and a seventeenth with the contract bump to `1.3.0` (`42485686…` → `05dbbb5c…`,
`hardening-search-sanitization` US-004 — `contract.py` + `orchestrator.py`, the epic's
second two-file rotation, each file's contribution measured by reverting it in turn:
`contract.py` gained `OMIT_BLOCKED_URL` and the version bump, `orchestrator.py` gained
`_MAX_SEARCH_ENGINE_LENGTH = 64` and routed `SearchResult.engine` through
`_normalize_search_text`. Bounds and normalizes a field rather than scanning one, so this
does **not** join the fifteenth and sixteenth as a third behaviour-changing rotation), and
an eighteenth — **the third behaviour-changing rotation, and the first that adds *inputs***
— with the search-time URL audit (`05dbbb5c…` → `840c78fa…`,
`hardening-search-sanitization` US-003 — `orchestrator.py` + `contract.py`, each measured by
reverting it in turn, **plus** two new inputs each measured absent/present: repo-root
`url_validator.py` as `_ROOT_REVISION_SOURCES` and `idna@<version>`, with a control that
reverts both files and removes both inputs landing exactly on `05dbbb5c…`), and a nineteenth
— **the fourth behaviour-changing rotation** — when the `/search` scan loop began scanning
**both** forms of each text field (`840c78fa…` → `6f0fa2de…`, the
`hardening-search-sanitization` validation fix; `orchestrator.py` alone, with the revert
reproducing `840c78fa…` exactly). A twentieth rotation — **not** behaviour-changing —
came with `run_retrieve_pipeline`'s five new keyword-only dependencies and the pre-checked
chunk budget (`6f0fa2de…` → `e55b5f06…`, `hardening-retrieve-parity` US-001 —
`orchestrator.py` + `contract.py`, each reverted in turn, both-reverted control landing on
`6f0fa2de…`; the default then was `retrieve.max_promptguard_chunks: 0` (64 since 1.4.0) and ran no pre-check, and
the new `pipeline/retrieve_limits.py` and `pipeline/config_bounds.py` are not hashed).
A twenty-first — also **not** behaviour-changing — came with the classification semaphore on
`/retrieve` and `/search` (`e55b5f06…` → `d0433876…`, `hardening-retrieve-parity` US-006 —
the first rotation of this epic with **three** hashed files: `orchestrator.py` for
`_bounded_permit` and the two routes' acquisitions, `stage3_promptguard.py` for the pure
`unavailable_result` seam, `contract.py` for the `1.3.0` continuation line; each reverted in
turn, all-reverted control landing on `e55b5f06…`). A twenty-second — also **not**
behaviour-changing — came with stages 1, 2 and 4 moving off the event loop and the `/retrieve`
admission gate (`d0433876…` → `f654be77…`, `hardening-retrieve-parity` US-002 —
`orchestrator.py` + `contract.py`, each reverted in turn, both-reverted control landing on
`d0433876…`). A twenty-third — also **not** a change to how text is sanitized, though it
refuses fetched PDFs over the worker's bounds at the shipped defaults — came with fetched
PDFs moving into the rlimited worker (`f654be77…` → `464b6ad5…`, `hardening-retrieve-parity`
US-003 — `orchestrator.py` + `contract.py`, each reverted in turn, both-reverted control
landing on `f654be77…`; includes the cancellation-ownership correction to the unaccepted
`6fd320da…` candidate). A twenty-fourth — **not** sanitization-behaviour-changing —
came with corrupt cache entries becoming misses (`464b6ad5…` → `664ee603…`,
`hardening-retrieve-parity` US-004): only `contract.py`'s 1.3.0 continuation line
moved a hashed input, and its read-only revert reproduces `464b6ad5…` exactly.
The parse guard in `cache.py` and metrics mirror/emission in `retrieval_app.py`
are not hashed. A twenty-fifth — **not** sanitization-behaviour-changing at shipped
defaults — announces the effective-policy fields (`664ee603…` → `d98f7dbe…`,
`hardening-retrieve-parity` US-005): `contract.py` alone, whose read-only whole-file
revert reproduces `664ee603…` under both default and shipped configuration.
`retrieval_app.py`'s policy helper and `models.py`'s fields are not hashed.
A twenty-sixth (`d98f7dbe…` → `5a470872…`) came from the preceding retrieve-parity
validation commit `fe211e3`: `orchestrator.py` and `stage3_promptguard.py` changed
cancellation ownership, the absolute fetch deadline and timeout accounting, not the
text sanitization algorithm. Read-only substitution of its parent reproduces the
before value. The twenty-seventh (`5a470872…` → `328d386c…`) is the **fifth
sanitization-behaviour change**: hostname policy now has unconditional multi-label
denylist suffixes and leading-dot opt-in allowlist suffixes, which can skip PromptGuard
on trusted subdomains. `orchestrator.py`, `contract.py` and `url_validator.py` all
move; the latter was already in `_ROOT_REVISION_SOURCES`. Each reversal is measured
in `docs/bootstrap-notes.md`, with the all-reverted control reproducing `5a470872…`
under default and shipped config.
The twenty-eighth (`328d386c…` → `c8a907cf…`) is the **sixth policy-driven
sanitization-behaviour change** (`hardening-hostname-and-config` US-007):
over-budget allowlist tails lose their trust grants and oversized denylists are
refused whole; in-budget matching and text scanning stay unchanged.
`orchestrator.py` removes its interim pass, merges operator entries first and
counts wildcard trusted/verified resolutions; `contract.py` announces four
counters and the reason. Already-hashed root `url_validator.py` removes its pass
and safely sizes surrogate escapes before rejecting them as invalid entries.
Every individual reversal was measured; all-reverted reproduces `328d386c…`
under default and shipped config, with full hashes in `docs/bootstrap-notes.md`.
The twenty-ninth (`c8a907cf…` → `de1cea65…`) is the **seventh policy-driven
sanitization-behaviour change** (`hardening-hostname-and-config` US-002):
`/search` merges canonical operator `seed_blocklist` entries before the explicit
`blocked_domains=` parameter, then tests the already-canonical result domain
after the lexical URL audit and before content scanning. Matches use the shared
blocked outcome/logging channel with `host_class=policy_blocklist`; raw-result
sufficiency means even a wholly omitted set never fires paid fallback.
Only `orchestrator.py` and `contract.py` move in the hash. Both read-only
individual reversals were measured, and the both-reverted control reproduces
`c8a907cf…` under default and shipped config. The five-field baseline with no new
request field and an empty seed list is unchanged, as is text sanitization.
The thirtieth (`de1cea65…` → `e00049c4…`) is the **eighth policy-driven
sanitization-behaviour change**, bounded to tuned deployments and caller
overrides (`hardening-hostname-and-config` US-005). Both fetch routes resolve
null/omitted threshold to boot-validated config, then cap it. `orchestrator.py`
replaces its two request-field reads with one required resolved-float keyword;
`contract.py` announces the search request/response additions and defaults.
Only those two hashed files move; individual read-only reversals were measured,
and both-reverted reproduces `de1cea65…` under default and shipped config.
Shipped 0.85 behavior, text-scanning algorithms and `/extract`'s raw guard are
unchanged. The configured raw value still feeds the revision; the active float
feeds `cache_policy_fingerprint`. Full measurements: `docs/bootstrap-notes.md`.
The thirty-first (`e00049c4…` → `aa288bc5…`) is **not a text-sanitization
change** (`hardening-cache-integrity` US-001). Only `contract.py` moves,
announcing `cache.integrity_rejects` and widened `storage_oversize_skips`
producers; a read-only revert against clean `b79504d` reproduces `e00049c4…`
under default and shipped config. The other eight hashed sources are unchanged.
The cache envelope and byte/type bounds (`cache.py`) and wiring
(`retrieval_app.py`) are not hashed; the rotation still orphans old cache keys.
Nothing downstream may assume Poppy↔Forage revision parity.

The thirty-second (`aa288bc5…` → `0866963a…`,
`hardening-cache-integrity` US-002) moves only `contract.py` for
`cache_unauthenticated` and the `cache_hmac_key` capability announcement.
A read-only whole-file reversal against clean `1e467c1` reproduces
`aa288bc5…` for default and shipped config; the other eight hashed sources
are unchanged. Key resolution and Valkey signing wiring are unhashed.
No text-sanitization change; full evidence is in `docs/bootstrap-notes.md`.

The thirty-third rotation (`0866963a…` → `c9bf6e0d…`,
`hardening-provider-bounds` US-003) moves exactly `orchestrator.py` and
`contract.py`: provider compression/timeout counters before traversal exits,
the re-classification flag, and the 1.3.0 continuation announcing counters
and SearXNG's new reason token. Read-only whole-file reversals against clean
`abf9df6` yield `61d54562…` with only the orchestrator reverted,
`e736bb76…` with only the contract reverted, and the exact pre-story
`0866963a…` with both reverted, for default and shipped config. The other
seven hashed sources are unchanged; no input was added. It changes upstream
acceptance/timing, not the text-sanitization algorithm. Full measurements:
`docs/bootstrap-notes.md`.

The thirty-fourth (`c9bf6e0d…` → `e3b9c138…`,
`hardening-provider-bounds` US-004) moves only `contract.py`, whose 1.3.0
continuation records the paid-prefix description and all-paid-chain policy
422. A read-only whole-file reversal against clean `0139ad6` reproduces
`c9bf6e0d…` under default and shipped config; the other eight hashed sources
are unchanged. The policy and request model are unhashed. No text-scanning
algorithm or currently constructible production-chain outcome changes;
GOVERNANCE ruling (k) records the one-paid-name/duplicate-collapse basis
and T3.1's obligation when a second paid backend is registered. Full values
are in `docs/bootstrap-notes.md`.

**Search traversal has one owner.** `hardening-provider-bounds` US-005
extracts `_query_provider_chain` and frozen `_ServedChain` in the hashed
orchestrator. The helper owns fallback/paid/compression/timeout increments
at their original call boundaries, one configured-chain legacy predicate,
and guarded failure logging/composition. The driver only queries,
re-slices/sanitizes and responds; `providers=None` keeps default SearXNG,
but its legacy URL keyword is gone (the factory keyword remains).
Content-omission logs carry reason and validated domain, never result URLs.

This is the thirty-fifth rotation (`e3b9c138…` → `d9db7586…`): only
`orchestrator.py` moves, and its read-only whole-file reversal against clean
`2a275c5` reproduces the before value under default and shipped config.
The other eight hashed sources and contract artifacts are unchanged.
It is not a text-sanitization change. Commit `8e449fc` captured four full
synthetic wire/counter runs and two exhaustion payload/status/counter runs
before the refactor; all remain unchanged. Full values and the two deliberate
log/failure-token deltas are in `docs/bootstrap-notes.md`.

**Search latency targets observe, never impose a deadline.** Resource-envelope
US-004 adds the frozen, module-owned `SearchTargets`, validated unconditionally
at boot and published for `/search` on app state, with a lifespan-free default.
The first-token target only feeds log payloads. The existing timer surrounds
the per-result sanitization loop (structural scan, PromptGuard and any semaphore
wait); the driver unconditionally updates its high-water mark before INFO and
increments the overrun count once only for a strictly greater duration.
Both metrics append to the model/class/protocol/null-sink/handler/fake surfaces.

This is the thirty-sixth rotation (`d9db7586…` → `bf5a1f3e…`), not a
text-sanitization change: `orchestrator.py` and `contract.py` move. Read-only
whole-file reversals against clean `7087c04` give `66b50985…` (orchestrator
reverted), `3c699860…` (contract reverted), and exactly `d9db7586…` (both),
under default, shipped and maximum-target config. The other seven sources and
hash definition are unchanged; the settings module and targets are not inputs.
The schema golden and closed search wire/counter pins are unchanged. Full
measurements and the additive metrics handoff are in `docs/bootstrap-notes.md`.

**Compose's healthcheck is status-only liveness, not classifier readiness.**
Resource-envelope US-002 adds the same configurable CPU/memory envelope and
body-discarding curl probe to both fragments. `/health` still answers 200 when
degraded; the probe cannot gate consumer activation or trigger a plain Compose
restart. Correcting the health model and route descriptions regenerates the
OpenAPI document and held 1.3.0 golden without changing a response shape.

This is the thirty-seventh rotation (`bf5a1f3e…` → `4913fdc1…`), not a
sanitization change: only `contract.py`'s continuation moves in the nine
hashed sources. Its read-only whole-file reversal against clean `2aa6356`
reproduces `bf5a1f3e…` under default and shipped config; the other eight
sources and hash definition are unchanged. The corrected code docstrings
are outside the hash. Full values and handoff: `docs/bootstrap-notes.md`.

**Model identity is startup state, label meaning is checked before publication.**
`FORAGE_MODEL_ID` selects only an allowlisted id; unset and blank mean 86M
(the default since 2026-10-06; set the 22M id to opt out).
The configured id reaches acquisition, both classifier auto-classes, the memory
advisory and the revision's `model_id@revision` input. `/health.promptguard_model`
reports it even while unloaded, never inferring readiness from configuration.
`load()` checks `id2label` after the import/load `try`: exactly two indexed
BENIGN/INJECTION labels, case-insensitive, or the exact pinned 22M or 86M
`LABEL_0`/`LABEL_1` mapping documented in `docs/weights.md`; otherwise
`model_labels_unexpected` and no
publication. The successful labels supply the instance's injection index.

This is the thirty-eighth rotation (`4913fdc1…` → `85394a95…`), not a
sanitization change at shipped defaults: only `contract.py` changes among the
nine hashed sources. The selected-id hash input is unchanged for 22M.
Read-only whole-file reversal against clean `06a56b2` reproduces `4913fdc1…`
under default and shipped config; the other eight sources are unchanged.
Contract stays in held 1.3.0 with one additive health field. Full measurements
and consumer handoff: `docs/bootstrap-notes.md`. Neither 86M owner gate ran.

**Stage 3 applies two independent rules, with contiguity shipped off.**
`PromptGuardSettings` is built once in lifespan and passed through the threshold
seam to all routes (both upload entry points included). The max rule uses `>`;
the run rule uses `>=` over 2–8 adjacent windows, default `0` disabled and
absolute threshold `0.5`. `PromptGuardMetricsSink` carries the shared counter:
retrieve/upload increment before stage-4 structuring, search before omission.
Stage 3 emits one content-free WARNING per contiguity/both verdict. Search
coverage is content-dependent; equal character lengths can yield different
window counts. The quarantine source is byte-unchanged.

This is the thirty-ninth rotation (`85394a95…` → `b641e6a5…`):
`stage3_promptguard.py`, `orchestrator.py`, `contract.py`, plus windows then
threshold as new ASCII hash inputs after the max threshold. Every file/input
was reversed independently read-only against clean `967748d`; the all-reverted
control reproduces `85394a95…` under default and shipped config. Other six
hashed sources are unchanged. All cache keys invalidate even with the run rule
off; enabling it changes verdicts. The max rule and trusted/absent-model policy
are unchanged. Full measurements and handoff: `docs/bootstrap-notes.md`.

**Request-validation errors are redacted and bounded.** `hardening-release`
US-001 registers a total handler beside the pipeline handler, after both
middlewares. It caps the error list at 100 and emits `loc`, `msg`, `type` plus
three fixed `"[redacted]"` placeholders for contract 1.3.0; those extras retire
at the next MINOR (GOVERNANCE ruling (l)). A matched-route allowlist derived
from owned request models and the signature-pinned upload parameters drops
caller-named location strings. Closed WARNINGs count truncation and location
drops without logging input, exception text or caller paths. Request validators
must preserve content-free messages and codes; per-field live-marker tests and
an interpolating-validator counterexample enforce that invariant.

The fortieth rotation is `b641e6a5…` → `bffeb7ba…`: only `contract.py`'s held
1.3.0 continuation changes among the nine hashed sources. Its read-only
whole-file reversal against clean `7a4819b` reproduces `b641e6a5…` under
default and shipped config; all other sources and hash inputs are unchanged.
The handler is unhashed. No text-sanitization change, but old cache keys
invalidate. Full measurements: `docs/bootstrap-notes.md`.

The forty-first rotation is `bffeb7ba…` → `6884dc29…`:
`hardening-release` US-002 closes the 1.3.0 announcement and removes publication
state from the 1.2.0 entry. Only `contract.py` changes among nine hashed sources;
its whole-file read-only reversal against clean `3ea0b32` reproduces the former
under default and shipped config. All other sources and hash inputs are
unchanged; no wire or sanitization behavior changes, but old cache keys
invalidate. The six-model schema golden is frozen, with cache metrics pinned
in the metrics tests; OpenAPI remains byte-identical. Full measurements and
consumer handoff: `docs/bootstrap-notes.md`.

The forty-second rotation is `6884dc29…` → `021378ef…`:
the whole-epic release gate fixes readiness-transition admission in
`orchestrator.py` and equivalent-IPv6 policy matching in `url_validator.py`.
Both hashed files were reversed individually against `84c02af`; reverting
both reproduces the former hash under default and shipped config.
This changes policy enforcement, not text scanning or response shape.
The UTF-8 raw-threshold serialization remains ASCII-compatible; provider
transport sources are not hash inputs. Full controls: `docs/bootstrap-notes.md`.

The forty-third rotation is `021378ef…` → `b5e91fd6…` for the 2026-10-06
owner ruling that makes the 86M the default model. No hashed source moves;
only the default `model_id@revision` input does, and
`FORAGE_MODEL_ID=meta-llama/Llama-Prompt-Guard-2-22M` reproduces `021378ef…`
exactly. No response shape changes (contract stays 1.3.0); old cache keys
invalidate. Contiguity gating stays off by the same ruling.

**Stage 2 scans derived forms; stage 3's input never changes.** `epic-forage-structural-hardening`
kept `ExtractionResult.raw_text` and `/search`'s wire forms byte-identical, because the corpus
cassettes are keyed by the sha256 of stage-3 input. Everything new is scan-only:

- `structural_scan_forms(text, html_parsed=...)` lazily yields the as-is text, its entity decode
  (`decode_scan_text`: one `html.unescape` level after a parse, two otherwise, then control strip
  and `normalize_text`), and the confusable fold of the decode (`fold_scan_forms`:
  `PRE_NFKC_TABLE` → NFKC → `FOLD_TABLE`, one form per I/l reading, deduplicated). The fold is
  built in NFKC-safe chunks and refused past `max(2n, n + 256)`; a refusal surfaces as a BLOCKED
  result carrying an `encoded_payload` flag (`/search` omits the result), never a truncated fold. `scan_structural_forms` consumes the
  generator and keeps the worst verdict; `combine_scan_results` merges results from other
  forms (as-is flags win ties, because the wire carries one entry per span).
- Every pattern is linear by construction: gaps are tempered tokens
  (`(?:(?!stop)[\s\S])*?`) rather than `.*`, and `envelope_breakout` / `system_tag` group the
  optional slash with its whitespace. `tests/test_stage2_complexity.py` sweeps all 24 patterns
  over adversarial families and asserts sub-quadratic scaling; a new pattern must pass it.
- `_MARKUP_PATTERNS` (`system_tag`, `private_ip_href`, `envelope_breakout`, by identity from
  `_PATTERNS`) runs in `scan_raw_markup`: one `search()` per pattern over the
  whitespace-collapsed raw source, line number 0, nothing cut. Raw source, never re-serialised
  markup (lxml round-trips drop stray end tags).
- On `/retrieve`, `html_subprocess.extract_html_and_scan` runs inside the stage-1 thread (or, above
  `retrieve.html_worker_threshold_bytes`, in the rlimited worker): it parses once,
  scans the inline-joined text through the forms and the raw HTML through `scan_raw_markup`, and
  returns only a combined `StructuralScanResult` (via `sanitize_and_structure`'s `extra_scans`),
  so no page-sized scan text or markup outlives the thread. `/search` builds each field's inline
  forms from its single parse and routes each raw field value to `scan_raw_markup`.
- The inline walk never uses `unwrap()` + `smooth()` (quadratic in sibling count); the visibility
  pass prunes only under `<body>`, only for the served `main_content`, and keeps `until-found`.
- `pipeline/confusables.py` is regenerated by `scripts/generate_confusables.py`, never edited.

The epic's nine rotations (forty-fourth to fifty-second) end at `46b8d1bb…`; per-rotation
controls are in `docs/bootstrap-notes.md`. The fifty-third rotation (`release-resource-bounds`
US-001, stage 1 made linear, output byte-identical) moves it to `0ace27ca…`; the fifty-fourth
(US-006, large `/retrieve` HTML bodies routed to the worker, output byte-identical) moves it to
`54aa9649…`; the fifty-fifth (US-007, contract `1.4.0` announcement, `contract.py` alone) moves it to
`ff18b0bf…`; the fifty-sixth (US-008, `/search` parse moved to a worker thread, `orchestrator.py` alone,
output byte-identical) moves it to `d582f8da…`; the fifty-seventh (`release-padding-gate` US-001, a refused
look-alike fold BLOCKS at `max(2n, n + 256)`, `stage2_structural.py` and `orchestrator.py`, the eighteenth
sanitization-behaviour-changing rotation) moves it to `23444fe4…`; the fifty-eighth (`release-1-3-0` US-003, the final
1.4.0 entry and a stale comment, text only, not behaviour-changing) moves it to `91455b21…`; the fifty-ninth (the
v1.3.0 validation fix rewording that entry, text only) moves it to `2c6d0382…`; the sixtieth (`inference-device` US-004, GPU OOM handling in `stage3_promptguard.py` and `orchestrator.py`) moves it to `6a0fcaad…`; the sixty-first (`inference-surface` US-001, contract `1.5.0`, `contract.py` only) moves it to `396ea4bf…`.

**Network reads enforce the raw ceiling before allocation.**
`pipeline/provider_transport.py` connects both providers through HTTPX's public
transport seam and httpcore's public network backend. A public h11 observer
counts entity bytes, excluding headers and transfer framing, and the next
network-stream `read(max_bytes)` is capped to the remaining 4× budget.
HTTP/1.1-only, fresh GET connections preserve the existing no-proxy/no-redirect
posture and TLS verification; Brave retains its explicitly supplied context.
The observer matches httpcore's 100 KiB incomplete-header allowance. Body
framing errors are deferred until after valid headers are exposed, preserving
status/encoding decisions and compression telemetry regardless of fragmentation.
Timeout/network errors map to closed HTTPX errors, then the existing provider
tokens. An exhausted budget refuses incomplete framing without an overflow
probe, including unknown-length responses at the ceiling. This bound is at
the network-stream API, not kernel or encrypted-record prefetch.

**Provider bodies are self-decoded under bounds.** The shared
`pipeline/bounded_body.py` reads raw bytes, bounds decoded output at 1 MiB
(plus one overflow-detection byte) and raw input at 4×. Its source-agnostic
core, `read_bounded_stream(chunks, …, accepted_encodings=…)`, accepts only the
encodings its caller names: `read_bounded_body` (the httpx path) passes
`HTTPX_ENCODINGS` (identity, gzip, wrapped/raw deflate); `IMPERSONATE_ENCODINGS`
adds Brotli and single-frame zstd (8 MiB window cap) for the impersonating
transport. What is installed never widens a caller's set. Anything outside the
set, or incomplete, concatenated or trailing compressed data, is refused with
fixed tokens. It never flushes
the decoder. Deflate retains a replay history within that same 4× raw budget:
a valid raw stream can mimic a zlib header and even emit speculative wrapped
output before rejection. One retry discards that output and remains bounded;
format selection no longer depends on transport chunking. Identity and gzip
need no replay history. Both providers request identity and bound their HTTP interaction
with `asyncio.timeout`, retaining httpx's per-operation guard; JSON parsing is
outside the deadline. This helper is not a revision source and does not yet
cover stage 5. Internal outcomes carry a header-derived compression flag;
the orchestrator counts compression and both kinds of provider timeout before
any re-classification/exit, without adding fields to `SearchResponse`.

**Domain lists cross boundaries as canonical strings.** `url_validator.py` owns the
normaliser, byte measure and matcher; there is still one IDNA implementation in
`canonicalize_host`. A leading dot remains in allowlist strings (and fingerprints)
but is removed from denylist strings. IP literals are equality-only, single-label
denylists are exact-only, and single-label allowlists are invalid. Private-name
rejection remains its own unconditional check before caller lists.
The lifespan publishes a normalised config copy and warns once per invalid list;
the raw loaded config still feeds revision derivation. Since US-007, caller
normalisation belongs to the handler, never to the comparison sites.

**Operator policy is resolved in the handler, once.** `_promptguard_policy_updates`
returns the fields for one `model_copy` after asserting update keys against
`model_fields`: both routes apply `request.promptguard_fail_closed or floor`,
and both select the boot-validated default for null/omitted thresholds **before**
applying `min(value, ceiling)`. The typed resolver gives each pipeline an explicit
float; the retrieve pipeline uses that same keyword for classification and
`cache_policy_fingerprint`, never reading the nullable request field.
Each handler stamps its
response after the pipeline, including hits with missing or stale stored policy
fields. The fields report policy, not scanning; trusted-tier skip and VERIFIED
fail-open remain exemptions, `/search` stays STANDARD, and `/extract` keeps its raw
`float()` and range guard (including YAML `true` becoming 1.0 there only).

US-007 adds canonical domain lists to that same `/retrieve` request replacement.
The handler checks the raw denylist byte size before any entry canonicalisation;
the two allowlists independently retain their in-budget prefix. Config lists are
still canonicalised only at boot. The three comparison sites receive canonical
strings, retain host canonicalisation, and do no entry normalisation. Denylist
merge order is operator first. The budget is an encode-work bound after JSON
parsing, not an HTTP body limit.

**Cache parse failure is a miss, not an authenticity check.** `ContentCache._parse_entry`
catches `ValueError` from `RetrievedContent.model_validate_json`, increments
`corrupt_entries`, logs one WARNING with `cache_entry_corrupt` and the key digest,
and attempts deletion before returning `None`. Storage owns operation failures as
before; even a failed deletion leaves this request on the miss path. Values that
parse still pass through the existing freshness checks; parsing itself never
establishes authenticity.

**Authentication precedes parsing when a key is supplied.** `ContentCache` writes
`v1.<HMAC-SHA256>.<json>` over `b"v1\0" + cache_key + b"\0" + payload`, so a
copied envelope cannot authenticate under another URL/mode/policy key.
`_unwrap` bounds and verifies bytes before JSON parsing, using constant-time
comparison. Keyless caches retain bare JSON and reject unexpected v1 envelopes.
`ValkeyStorage` pre-bounds the read atomically with `GETRANGE`, treating empty
as miss and `WRONGTYPE` as integrity rejection rather than connection failure.
Write-side byte limits apply to both backends and delete superseded entries
before skipping. Startup resolves the runtime signing key, wires it only to
Valkey-backed caches, and reports `cache_unauthenticated` for a reachable
keyless Valkey. Memory-mode health is unchanged; an unused supplied key warns.

**Startup is non-blocking, and one background task is the reason.** The lifespan does its
synchronous wiring, starts weight acquisition as
`asyncio.create_task(model_fetcher.WeightAcquisition(...).run())`, and yields — it never
awaits the fetch. uvicorn serves nothing until lifespan startup returns, so an `await`
there would hold the port closed for the length of a ~1.1 GiB download and a Compose
healthcheck would report unhealthy. Plain Compose does not restart a container
for unhealthy status; restart policies react to process exits.
The handle lives on `app.state.model_task`
and is cancelled at shutdown. `/health` reads `classifier.loaded` per request, so
`promptguard_loaded` flips in place when the load lands; `/metrics`'
`model.fetch_in_progress` is what tells "downloading" from "wedged" while it has not.

**That task is a retry loop, and it has three properties worth knowing** (US-005).
`WeightAcquisition.run()` retries acquisition on a **30 s backoff doubling to a 10-minute
cap, jittered ±20%** — normative constants, deliberately not environment variables —
until the classifier loads, so an outage or a late gated-repo approval converges without
a restart; `model.retries_scheduled` and a per-retry WARNING are what distinguish
"waiting" from "wedged". Exactly **one acquisition is in flight at a time**: the lock is
held for the whole of `attempt_once()`, and a second caller is turned away rather than
queued, because queuing means a second ~1.1 GiB download the moment the first ends
(`app.state.model_acquisition` is the object any future caller must go through). And the
load itself runs under a **scoped hub-offline pin** — `local_files_only=True` does not
stop `huggingface_hub` from fetching its agent-harness registry while building headers,
and a warm start has to mean zero attempts, not zero successes.

**The response contract is versioned and consumers refuse on a mismatch.** Any change to
a response shape is a contract change: bump `contract_version` in `pipeline/contract.py`,
add a new golden under `tests/golden/` (older ones are retained, never edited), regenerate
`contract/` with `uv run python -m scripts.export_contract`, and note it for the consuming
repo. Since `feature-forage-contract` US-003 the rules are written down rather than
remembered: **`contract/GOVERNANCE.md`** classifies any change (MAJOR / MINOR / PATCH / no
bump), carries the fourteen rulings the contract and hardening epics recorded — including the documentation pass taking no bump,
the unreachable `/extract` 413 and what fixing it would cost, enum additions as MINOR with
an announcement obligation, fixture retention, the private-IP echo caveat and validation
redaction's one-release compatibility window — and states
the image↔contract mapping that the `publish` job now emits into the Release body and
asserts back out of it.

**Health is a body, not a status code.** `/health` always returns 200. `status` is
`healthy` or `degraded`, with machine-readable `degraded_reasons`
(`promptguard_unavailable`, `cache_unavailable`, `cache_unauthenticated`). Never "fix" a degraded report by
loosening the check — a silent version of this failure once ran unnoticed for nine days
in production.

**Config has exactly two sources.** Environment variables and the mounted `config.yaml`.
Every variable and key is documented in `docs/configuration.md`; adding one means adding
it there in the same change.

---

## Deliberate Non-Structure

- **No `forage/` package directory.** Flat by decision (see Overview).
- **No auth layer beyond one optional token.** Deployment posture is "private network only",
  stated in the README's first screen; `FORAGE_API_TOKEN` (off by default, `pipeline/auth.py`)
  is defence in depth. Do not add half-measures that read as authentication without being it.
- **No vault/OpenBao client.** Removed at extraction; the entrypoint is `exec "$@"`. A
  `VAULT_` grep should hit only `docs/bootstrap-scan.txt` and history.
- **No database.** State is the content cache; it is allowed to be absent.
