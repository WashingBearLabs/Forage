<!-- Template Version: 2.0.0 -->
# BACKLOG.md

> Last updated: 2027-01-01
> Updated by: Claude (close-session: forage-egress-proxy merged)

Work that is real but not yet scheduled into a feature spec. Items with an owning spec
live in `MILESTONES.md` instead.

## Prioritized Items

| Priority | Item | Type | Feature Spec | Status |
|----------|------|------|--------------|--------|
| P0 | Re-apply the three deferred GitHub settings (secret scanning, push protection, branch protection) at the public flip | Tech Debt | `feature-forage-ci-and-image` (US-008) | Done |
| P1 | `ruff format --check` backlog — 6 files | Tech Debt | `feature-forage-ci-and-image` | Done |
| P1 | `pyright` strict backlog — 214 errors (22 service / 192 tests, incl. 35 `reportPrivateUsage`) | Tech Debt | `feature-forage-ci-and-image` | Done |
| P1 | Committed hermeticity canary test (deliberately omitted at bootstrap to keep the exact-count gate) | Tech Debt | `feature-forage-ci-and-image` (US-002) | Done |
| P2 | Rotate the SearXNG placeholder `secret_key` before the repo goes public | Security | — | Done (no baked key; `SEARXNG_SECRET` required at runtime) |
| P2 | Automated container smoke (`docker build` + `docker run` + `/health`) — manual today | Tech Debt | `feature-forage-ci-and-image` | Done |

---

## Forage Egress Proxy — T4.3 (Completed 2027-01-01, PR #72; contract 1.11.0)
- [Epic Overview](../specs/epic-forage-egress-proxy.md) — Forage-owned HTTP forward proxy, the browser tier's only route out: `egress/` package run from the same image (`python -m egress serve`) behind a compose profile; unix-socket listeners (topology B); `*` hosts, ports 80/443, private reachable by default (owner ruling), loopback/link-local/metadata refused; per-session credentials over an HMAC + replay-protected registration socket; admin-socket health surfaced in the API's `/health`/`/metrics`; proxy-level conformance CI job gating publish
  - [feature-egress-policy.md](../specs/archive/feature-egress-policy.md) — 6 stories (6 × P1)
  - [feature-egress-listener.md](../specs/archive/feature-egress-listener.md) — 9 stories (9 × P1; depends on: egress-policy)
  - [feature-egress-sessions.md](../specs/archive/feature-egress-sessions.md) — 7 stories (7 × P1; depends on: egress-listener)
  - [feature-egress-health.md](../specs/archive/feature-egress-health.md) — 6 stories (4 × P1, 2 × P2; depends on: egress-listener, egress-sessions)
  - [feature-egress-packaging.md](../specs/archive/feature-egress-packaging.md) — 7 stories (7 × P1; depends on: listener, sessions, health)
  - [feature-egress-docs-posture.md](../specs/archive/feature-egress-docs-posture.md) — 5 stories (4 × P1, 1 × P2; final)

## Forage MCP Surface — T4.2 (Completed 2026-12-28, PR #71; contract 1.10.0)
- [Epic Overview](../specs/epic-forage-mcp-surface.md) — `search` and `retrieve` as MCP tools over Streamable HTTP at `/mcp` (opt-in `FORAGE_MCP_ENABLED`, SDK Host/Origin allowlist, bearer token) on the same policy path as HTTP; stdio relay; tool schemas anchored and drift-gated in the one contract
  - [feature-mcp-service-layer.md](../specs/archive/feature-mcp-service-layer.md) — 3 stories (3 × P1)
  - [feature-mcp-http-surface.md](../specs/archive/feature-mcp-http-surface.md) — 6 stories (4 × P1, 2 × P2; depends on: mcp-service-layer)
  - [feature-mcp-tool-contract.md](../specs/archive/feature-mcp-tool-contract.md) — 5 stories (3 × P1, 2 × P2; depends on: mcp-http-surface)
  - [feature-mcp-stdio-relay.md](../specs/archive/feature-mcp-stdio-relay.md) — 2 stories (2 × P1; depends on: mcp-http-surface)
  - [feature-mcp-docs-posture.md](../specs/archive/feature-mcp-docs-posture.md) — 4 stories (3 × P1, 1 × P2; final)

## Forage Policy Core — T4.1 (Completed 2026-12-27, PR #64; contract 1.9.0)
- [Epic Overview](../specs/epic-forage-policy-core.md) — operator-owned policy with narrow-only caller overrides, enforcing defaults, per-route signals-only, optional bearer token, read/act session schema, posture rewrite; foundation for T4.2/T4.3
  - [feature-policy-core.md](../specs/feature-policy-core.md) — 6 stories (5 × P1, 1 × P2)
  - [feature-signals-only.md](../specs/feature-signals-only.md) — 4 stories (3 × P1, 1 × P2; depends on: policy-core)
  - [feature-api-token.md](../specs/feature-api-token.md) — 3 stories (2 × P1, 1 × P2; depends on: policy-core)
  - [feature-session-policy-schema.md](../specs/feature-session-policy-schema.md) — 2 stories (2 × P1; depends on: policy-core)
  - [feature-posture-rewrite.md](../specs/feature-posture-rewrite.md) — 3 stories (3 × P1; depends on: signals-only, api-token, session-policy-schema)

## Forage Browser Egress Spike (Completed 2026-12-25, PR #57; recommendations accepted)
- [Epic Overview](../specs/epic-forage-browser-egress-spike.md) — Phase 6.5 throwaway prototype proving the browser has exactly one way out (two topologies — internal networks and `network_mode: none` — a `url_validator`-based proxy, sandboxed Chromium, an attempt-proving egress canary), then browser control without the Docker socket, an isolation ladder, per-session proxy identity (credentials vs port) and packaging; findings feed T4.1/T4.3/T4.4/T4.6
  - [feature-spike-egress-containment.md](../specs/archive/feature-spike-egress-containment.md) — 10 stories (10 × P1)
  - [feature-spike-browser-control.md](../specs/archive/feature-spike-browser-control.md) — 6 stories (4 × P1, 2 × P2; depends on: spike-egress-containment)
  - Deletion step (findings: [docs/spikes/browser-egress.md](../../docs/spikes/browser-egress.md)): the T4.4 epic deletes `spikes/`, `tests/spike_browser_egress/` and the `spike` dependency group, and restores the documented sync commands.

## Forage TLS Impersonation (Completed 2026-12-26, PR #61; unreleased)
- [Epic Overview](../specs/epic-forage-tls-impersonation.md) — `/retrieve` fetches with Chrome's TLS/HTTP2 fingerprint (curl_cffi ≥ 0.17.0, on by default, `httpx` opt-out) behind a transport seam that keeps every SSRF/redirect/bounds rule; Forage decodes Brotli and zstd itself (libcurl decoding off); `/health` reports the transport (contract 1.8.0); two challenge-marker gaps; real-curl CI smoke; runbook; `[HUMAN]` thelab A/B. Depends on web fidelity merging first
  - [feature-fetch-decoding.md](../specs/feature-fetch-decoding.md) — 4 stories (4 × P1)
  - [feature-impersonated-transport.md](../specs/feature-impersonated-transport.md) — 6 stories (6 × P1; depends on: fetch-decoding)
  - [feature-fetch-transport-surface.md](../specs/feature-fetch-transport-surface.md) — 1 story (P1; depends on: impersonated-transport)
  - [feature-transport-rollout.md](../specs/feature-transport-rollout.md) — 7 stories (4 × P1, 2 × P2, 1 × [HUMAN] P3; depends on: fetch-transport-surface)

## Forage Web Fidelity (Completed 2026-12-01, PR #55; unreleased)
- [Epic Overview](../specs/epic-forage-web-fidelity.md) — fixes found by comparing with Belluxx/sharp-search: SearXNG query syntax as text plus no paid fallback on a SearXNG redirect, charset-aware decoding, upstream status and challenge signals on `/retrieve` (contract 1.7.0, never cached), exact redirect bound, operator retrieval scorecard
  - [feature-search-query-guard.md](../specs/feature-search-query-guard.md) — 3 stories (3 × P1)
  - [feature-extraction-fidelity.md](../specs/feature-extraction-fidelity.md) — 1 story (P1)
  - [feature-fetch-outcome.md](../specs/feature-fetch-outcome.md) — 5 stories (4 × P1, 1 × P2; depends on: extraction-fidelity)
  - [feature-retrieval-scorecard.md](../specs/feature-retrieval-scorecard.md) — 5 stories (1 × P1, 3 × P2, 1 × [HUMAN] P3; depends on: fetch-outcome)
  - Follow-up, outside the epic: [feature-react-stream-placement.md](../specs/feature-react-stream-placement.md) — 2 stories, **on hold, prototype first** (React streamed content; split out after three validation rounds of criticals)

## Forage Config Overlay (Completed 2026-11-12, PR #53; unreleased)
- [Epic Overview](../specs/epic-forage-config-overlay.md) — `FORAGE_CONFIG_OVERLAY`: a strict partial YAML overlay merged over the baked `config.yaml` (blocks merge, lists replace, unknown/null/shape refuse boot, one WARNING naming the keys set); no contract bump, no revision rotation; follows PR #52 (`FORAGE_EXTRACT_ROUTE_ENABLED`, contract 1.6.0)
  - [feature-config-overlay.md](../specs/archive/feature-config-overlay.md) — 3 stories (2 × P1, 1 × P2)

## Forage Inference Backends (Completed 2026-10-11, released as v1.4.0)
- [Epic Overview](../specs/epic-forage-inference-backends.md) — CPU and GPU PromptGuard from one image: `FORAGE_DEVICE` + failover, GPU-only batching, OOM failover, `/health` device (contract 1.5.0), cu130 torch on amd64 / CPU torch on arm64 in one lock and Dockerfile, corpus parity on thelab, v1.4.0 prep
  - [feature-inference-device.md](../specs/archive/feature-inference-device.md) — 4 stories
  - [feature-inference-surface.md](../specs/archive/feature-inference-surface.md) — 3 stories
  - [feature-unified-image.md](../specs/archive/feature-unified-image.md) — 7 stories
  - [feature-gpu-parity-tool.md](../specs/archive/feature-gpu-parity-tool.md) — 2 stories
  - [feature-gpu-validation.md](../specs/archive/feature-gpu-validation.md) — 5 stories (supervised; 3 owner gates)

## Forage v1.3.0 Release (Merged 2026-10-08, PR #44; never tagged, folded into v1.4.0)
- [Epic Overview](../specs/epic-forage-v1-3-0-release.md) — bound the stage-1 parse (rlimited worker above a size threshold, `/search` off the event loop), refused look-alike fold BLOCKs at max(2n, n+256), close the two next-MINOR windows (budget 64, 422 placeholders) → contract 1.4.0, cut v1.3.0 (tag/publish owner gates)
  - [feature-release-resource-bounds.md](../specs/feature-release-resource-bounds.md) — 8 stories
  - [feature-release-padding-gate.md](../specs/feature-release-padding-gate.md) — 1 story
  - [feature-release-1-3-0.md](../specs/feature-release-1-3-0.md) — 5 stories

## Forage Structural Hardening (Completed)
- [Epic Overview](../specs/epic-forage-structural-hardening.md) — closes the corpus's 30 structural findings with derived stage-2 scan forms; stage-3 input byte-identical (no re-record); ratchet both ways
- [Scan forms](../specs/archive/feature-structural-scan-forms.md) — case-insensitive patterns; linear patterns; shared decoded form; generated confusable tables and fold forms (5 stories)
- [Markup surface](../specs/archive/feature-structural-markup-surface.md) — inline-joined form (linear walk); first-match raw-source markup scan (2 stories; depends on: scan-forms)
- [Wire closure](../specs/archive/feature-structural-wire-closure.md) — quarantined titles null (ruling (m)); body-only visibility pass (2 stories; depends on: markup-surface)
- [Close-out](../specs/archive/feature-structural-closeout.md) — floors ratchet script, findings re-file (owner step), docs, records preflight (4 stories; depends on: wire-closure)

---

## Injection Regression Corpus (Completed)
- [Epic Overview](../specs/epic-forage-injection-corpus.md) — T2.3; six specs, 25 stories (`86m-enablement` 4, `harness` 3, `attacks` 5, `benign` 4, `recording` 4, `gates` 5); the 86M became selectable as `v1.2.2`, the epic's only release. Guide: `../../docs/corpus.md`. Findings (leaks, over-defence, blocked-but-leaked) are filed in `../AUDIT_FINDINGS.md`, none fixed

---

## Forage Hardening (Completed)
- [Epic Overview](../specs/epic-forage-hardening.md) — Web Access family Epic 4, Forage half; shipped and verified 2026-09-23 as `v1.2.1` at contract 1.3.0; v1.2.0 withdrawn
- [Search sanitization](../specs/archive/feature-hardening-search-sanitization.md) — newline-preserving structural scan, URL wire-form scan, search-result URL audit, contract window opens
- [Retrieve parity](../specs/archive/feature-hardening-retrieve-parity.md) — chunk budget + semaphore, off-loop extraction, corrupt cache entry = miss, operator fail-closed floor (depends on: search-sanitization)
- [Hostname and config](../specs/archive/feature-hardening-hostname-and-config.md) — dot-boundary hostname matching, `/search` `blocked_domains` + honoured threshold, `config.yaml` key registry (depends on: retrieve-parity)
- [Cache integrity](../specs/archive/feature-hardening-cache-integrity.md) — optional `FORAGE_CACHE_HMAC_KEY`, loud `cache_unauthenticated` when absent (depends on: hostname-and-config)
- [Provider bounds](../specs/archive/feature-hardening-provider-bounds.md) — streamed body caps, wall-clock timeouts, query cap, policy monotonicity, the orchestrator cleanup rotation (depends on: cache-integrity)
- [Resource envelope](../specs/archive/feature-hardening-resource-envelope.md) — `FORAGE_CPUS` / `FORAGE_MEM_LIMIT`, threads, latency target on `/metrics`, sizing table (depends on: provider-bounds)
- [PromptGuard selection](../specs/archive/feature-hardening-promptguard-86m.md) — model selection, contiguity gating and benchmark harness shipped; 86M vendoring/benchmark owner gates not run, only 22M allowlisted
- [Release](../specs/archive/feature-hardening-release.md) — validation-422 trim, contract 1.3.0 frozen, verified `v1.2.1` cut and completed recovery

---

## Future Work (no spec yet)

### Optional GPU acceleration for PromptGuard
> Now planned: `epic-forage-inference-backends` (2026-10-08). Kept for the measured basis.
**Priority:** Medium · **Effort:** Large
Measured 2026-10-07 on thelab's RTX 4070 Ti: 15.4 ms/window for the 86M, against ~0.86–1.1 s on the
Threadripper's CPUs. A 64-chunk page then holds the permit for about 1 s, not 55–70 s. Needs:
- a CUDA image variant (~2.7 GB of wheels) behind a separate tag;
- Compose GPU passthrough;
- an owner-tested lane (no GPU CI runners);
- device reported in `/health`, and probably in the sanitizer revision, since float differences can
  flip near-threshold scores;
- a corpus re-measure.

### Evaluate ONNX Runtime for CPU classification
**Priority:** Low · **Effort:** Medium
torch's MKL backend is weak on AMD. ONNX Runtime (optionally int8) is often 2–3× faster on CPU, which
helps hosts without a GPU. Scores shift slightly, so it needs a corpus and cassette re-measure.

### Evaluate a compiled HTML parser
**Priority:** Low · **Effort:** Medium
`selectolax` (lexbor) or a Rust extension could cut normal-page stage-1 cost 10–50×, so the
v1.3.0 worker threshold trips less often. Changes stage-1 output, so it forces a cassette
re-record (owner gate) and a corpus re-baseline. A bound, not a speed-up, closed 2026-10-06-001.

### Rename modules into a `forage/` package
**Priority:** Low · **Effort:** Medium
Deliberately deferred at extraction — the flat layout keeps the Dockerfile,
`sanitizer_revision`'s hashed source paths, and the whole suite working unchanged.
Cosmetic only, and it touches `sanitizer_revision`, so it needs its own change.

### Structured request logging / tracing
**Priority:** Low · **Effort:** Small
`/metrics` carries counters only. Any per-request logging must respect the closed log
vocabulary — no credential-bearing values, ever.

---

## Explicit Non-Goals

- **Authentication.** Forage is private-network-only by design; the README says so on its
  first screen. Adding a half-measure that reads as auth without being it is worse than
  none.
- **A UI.** Forage is headless. The consuming agent owns the UI.
- **A PyPI package.** The deliverable is the image.
- **Distributing the PromptGuard weights.** Gated, Llama-licensed, downloaded by the
  operator.

- **Per-model classifier working set** (from `corpus-86m-enablement` US-003, 2026-10-02).
  `PROVISIONAL_CLASSIFIER_WORKING_SET_BYTES` (64 MiB) is one model-independent constant with no
  measurement behind it, so the memory rule applies a 22M-derived working set to the 86M too.
  Measure the RSS delta between `classification_concurrency` 1 and 2 per model and make it a
  per-model map, as `CLASSIFIER_RESIDENT_DELTA_BYTES_BY_MODEL` now is.
- **`/extract` classify latency is high on the reference host** (same benchmark): one window
  warm p50 13.1 s (22M) / 26.2 s (86M) at 1 vCPU, 3.1 s / 6.4 s at 4 vCPU, scaling with
  `FORAGE_CPUS`, with the host otherwise idle. That is far above a bare forward pass at these
  model sizes; profile where an `/extract` request spends its time (worker spawn, tokenizer,
  forward pass) before treating these numbers as the classifier's cost.
