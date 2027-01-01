<!-- Template Version: 2.0.0 -->
<!-- Seeding:
  explorer_focus: none
  required_sections: []
  skip_if: always
  note: Created interactively by create-vision skill, not auto-seeded
-->
# PRODUCT_VISION.md

> **TEMPLATE_INTENT:** Singular strategic document capturing the product's why, who, and what. Guides feature planning and prioritization. One per project.

> Last updated: 2026-12-23
> Updated by: Claude (create-vision revise with the owner, 2026-12-23; landscape research the same day, sources cited inline). Earlier drafts came from the Poppy Web Access family context, the 2026-08-28 provider-independence ADR and the 2026-09-12 §10 ADR

---

## Product Vision Statement

Forage is **an LLM web proxy with a security control layer, self-hosted**: the "network condom" an
LLM puts on before it touches the network. Any LLM — an agent stack like Poppy, or a hobbyist's
local model — sends its web access through Forage, and Forage decides what may go out and what may
come back. It searches, fetches and (next) drives a real browser on the model's behalf; every
request crosses Forage's network controls (SSRF and DNS-rebinding defence, domain policy), the
model's browser actions are held to a per-session policy, and everything returned crosses its content controls (a multi-stage structural
pipeline plus an injection classifier). Later, the same control layer extends beyond the web to the
MCP and agent-to-agent (A2A) traffic an LLM sends and receives.

It ships as a headless, 12-factor service that runs next to the models: provider-independent,
local-first, and honest about its own health and its own limits. The name stays deliberately
un-boastful — a forager goes out, finds food, and washes it before eating. Forage **enforces**, and
it says exactly which of its controls are guarantees and which are best-effort detection.

> **Evolution, not reversal (2026-12-23).** Forage began as "an extraction + telemetry service, not a
> trust boundary". In practice it was already attacked and validated as the boundary (the owner's
> BadMushroom lab exists to get past it), so it is now billed as what it is: an enforcing gateway.
> The decisions this supersedes are recorded in `arch/DECISIONS.md` (the 2026-11-30 declines of
> page-script execution and of an in-repo MCP surface).

---

## Target Users & Personas

| Persona | Role / Context | Primary Need | Pain Point |
|---------|---------------|--------------|------------|
| Agent builder | Indie/OSS developer wiring web access into an LLM agent | Search, page-read and browsing that don't pipe attacker-controlled text straight into the model or let the model reach anything it likes | Raw search APIs and browser tools return unsanitized content; hand-rolling SSRF, egress and injection defence is hard and easy to get wrong |
| Self-hosting operator | Privacy-conscious operator running their own AI stack (e.g. Poppy) | Provider-independent, local-first web access with no vendor lock-in, and one place to set network policy for it | SaaS search/answer engines leak queries and lock you to their model; every tool an agent gets is another unguarded way out |
| Platform / security engineer | Team giving agents a defensible network boundary | An auditable, measured boundary with honest failure signals and published evidence | Injection defence is usually *asserted*, not measured; failures are silent; "secure" browser tools disclaim being a boundary |
| Local-LLM hobbyist | Runs a model in Ollama, LM Studio or similar and wants it to search and browse | Point an MCP-capable client at Forage and get safe web tools, with no agent stack and no code | Off-the-shelf browser tools give a local model the whole network and the whole web's text, with no controls |

**Primary persona for Tier 4: the self-hosting operator** (owner ruling, 2026-12-23) — Forage beside a real assistant (Poppy) on a home-lab host, the deployment that exists and the one BadMushroom attacks. When the personas' needs conflict, design for that deployment first; the hobbyist path must still work, but does not drive trade-offs.

---

## Value Proposition

**For** anyone putting an LLM on the network — agent builders, self-hosters and local-model users
**Who** need search, page-reading and browsing that can't be turned against them by what's on the web
**This product** is a self-hosted proxy that enforces network policy on every request a model's tools make, and runs everything returned through a structural pipeline and an injection classifier, behind a versioned contract and an MCP surface, with honest fail-loud health
**Unlike** raw search APIs (Brave/Tavily/Serper) that return unsanitized text; answer engines (Perplexity) that do the reasoning and lock you in; browser tools like Playwright MCP, which state outright that they are "not a security boundary" ([playwright-mcp](https://github.com/microsoft/playwright-mcp)); and AI gateways that inspect prompt text but not the network ([Cloudflare guardrails](https://blog.cloudflare.com/guardrails-in-ai-gateway/))
**Our approach** is local-first, provider-independent defence in depth: enforcement at the **network layer** (where a guarantee is possible) plus detection at the **content layer** (where it is not), measured in CI and in a real attack lab, with the results published.

> **Honest posture: what Forage guarantees and what it doesn't.**
> - **Network controls are guarantees: they hold as configured, or they are a bug.** On
>   `/retrieve`, `/search` and `/extract`, SSRF and DNS-rebinding defence and private-address
>   refusal are not configurable. On the egress proxy, address classes are operator policy. The
>   egress proxy reaches private and LAN addresses by default; set `egress.allow_private: false` to
>   refuse them. Loopback, link-local and metadata are refused by default, and unspecified,
>   multicast and reserved addresses are always refused. These controls, with the browser's single
>   egress route, govern **where** traffic may go. A known bypass of the browser's egress route blocks a
>   release. What they do not see is **what** is sent: HTTPS passes the proxy uninspected.
> - **Outbound-action policy is enforced, but it is not a network guarantee.** A session's act set
>   is enforced in Forage's browser-control layer for the actions the model takes through Forage's
>   tools (typing, submitting). A page's own scripts can still send data to any origin the network
>   policy allows; that is a named residual, not a gap the proxy can close.
> - **Content controls are detection, enforced by default.** Flagged content is quarantined or
>   omitted by default, and an operator can drop a route to signals-only. They block what they
>   detect, and they are known to miss: Forage's own corpus measures the Prompt Guard 2 classifiers
>   catching 0 (22M) and 15 (86M) of 372 stage-3 attack texts, and even frontier labs' layered
>   browser defences let roughly 1–2% of adaptive attacks through
>   ([Anthropic, 2025-11-24](https://www.anthropic.com/research/prompt-injection-defenses)).
> - **Screenshots are not sanitized.** The text pipeline cannot read pixels, and near-invisible text
>   in a screenshot has hijacked a browsing agent ([Brave, 2025-10-21](https://brave.com/blog/unseeable-prompt-injections/)).
>   Screenshots are opt-in and labelled as unsanitized.
> - **An allowed destination receives whatever is sent to it.** Policy decides *where* a model may
>   write, not whether what it writes is wise. Judging intent (an alignment check) stays with the
>   consumer, which still owns its own trust decisions; Forage is the boundary, not the whole defence.

---

## Success Criteria

| Criterion | Metric | Target |
|-----------|--------|--------|
| Genuinely reusable | A third party runs Forage from the example compose fragment with only `HF_TOKEN` (+ `SEARXNG_SECRET`) and gets working `/search` + `/retrieve` | Achieved (Epic: extraction, v1.0.0); holds for every release |
| Key-less floor | A deployment with **no** paid search key still returns results on free engines | No crash, no new required secret, no degradation of the default path |
| Every text result is screened | Every returned text result (snippet, chunk, page, rendered page) passes the sanitization pipeline; injection signals emitted, never silently dropped | 100% of text results classified; discards counted in telemetry. Screenshots are the declared exception (opt-in, labelled unsanitized) |
| Fails loud, never silent | `/health` reports every degraded state and provider/component status; a missing paid key or a disabled browser is a supported mode, never a degraded state | Each degraded condition has a distinct, documented `/health` signal; never exposes a key |
| Safe to depend on | Contract is versioned + drift-gated; the published images carry no secret; the **core** image is byte-reproducible | Consumers refuse on major mismatch; `docker history` shows no secret; identical diff_ids on rebuild of the core image. The browser image pins its Chromium build and is rebuilt on Chromium security releases (runbook), so it promises a pinned, recorded build rather than identical diff_ids |
| Operator-sizable | CPU/memory + classifier latency targets are documented operator config, not baked to one host | Sizing table in `docs/configuration.md`; defaults sane, overridable by env |
| **Nothing leaves without policy** | Every request the browser makes (document, subresource, XHR/fetch, websocket) crosses Forage's egress proxy; the browser has no other route out | **Zero known bypasses — a release gate for the browser tier.** The gate is the egress canary (T4.6), a compose-based CI job beside `smoke` (the hermetic test suite's socket guard rightly forbids it from `uv run pytest`): it attempts direct egress, loopback/link-local, DNS exfiltration through Docker's embedded resolver, DNS-over-HTTPS (with a defined pass/fail rule), WebRTC/STUN and QUIC, and every attempt must be refused. BadMushroom lab results are published as supporting evidence, not a gate Forage depends on; any bypass the lab finds becomes a new canary case, which then gates (owner ruling, 2026-12-23) |
| **Model actions are governed** | Typing and form submissions the model performs through Forage's browser tools go only to origins in the session's act set | 100% of off-policy model actions refused, logged and counted in `/metrics`. Page-script traffic to network-allowed origins is outside this criterion and named as a residual |
| **Enforcement is measured, not asserted** | The injection corpus extends to the browser tier; a public agent-hijacking benchmark (WASP-style: did the attacker's goal succeed, reported separately from whether it was detected) and BadMushroom lab runs add live-agent evidence | The deterministic results (the corpus and the egress canary) are **ratcheted**: a drop fails CI, as the corpus floors do today. Benchmark and lab results need a live agent and are not deterministic, so they are published per release, tied to an image digest, including what gets through |
| **Any local LLM can use it** | An MCP-capable client (LM Studio, an Ollama front-end, …) connects to Forage's MCP surface: over stdio (`docker run -i`) or over Streamable HTTP from the example compose file | Both paths work with no code written; documented in the README quickstart. Stdio offers search and retrieve; browsing needs the compose deployment (the proxy and browser are separate services). A mounted weights volume keeps a stdio cold start inside client timeouts |
| **The lean core stays lean** | With the browser off, default sizing and image behaviour are unchanged | Core defaults (~1 CPU / 1 GB) hold; the browser is an opt-in component with its own documented sizing |
| **Honest limits, stated up front** | The README and `/health` say which controls are guarantees (network) and which are detection (content) | The "not a trust boundary" wording is replaced by the guarantee/detection split above; no doc overclaims content enforcement |

---

## Feature Areas

<!--
Major capability areas organized by tier. Tier-prefixed IDs (T1.1, T1.2, T2.1) avoid renumber pain.
Link to feature specs / epics as they are created.
IDs are stable: T3.1 is cited by contract/GOVERNANCE.md ruling (k), so new areas take new tiers.
Tiers group by theme; the Build Order section gives the sequence.
-->

### Tier 1 — Core (shipped)

#### T1.1 — Extraction & sanitization pipeline
- **Description:** `/retrieve` (fetch + sanitize a URL), `/extract` (internal-upload extraction), `/search` (SearXNG metasearch + snippet sanitization); the 5-stage structural pipeline; the PromptGuard injection tripwire; SSRF / DNS-rebinding defense; the optional content cache.
- **Feature Spec(s):** `epic-forage-extraction-forage-side` (shipped 2026-09-12)
- **Status:** Shipped

#### T1.2 — Packaging, contract & operability
- **Description:** Reproducible, secret-free multi-arch GHCR image (`forage` + `forage-searxng`); weights fetched at start (HF → GHCR mirror), never baked; optional Valkey / in-memory cache; the frozen, versioned OpenAPI contract + drift gate + bump governance; honest fail-loud `/health`.
- **Feature Spec(s):** `epic-forage-extraction-forage-side` (shipped 2026-09-12)
- **Status:** Shipped

### Tier 2 — Extended (shipped and continuing)

#### T2.1 — Search-provider abstraction & reliable search
- **Description:** A pluggable `SearchProvider` seam; an optional paid backend (Brave LLM-Context) behind an env-var key; free-first → paid-on-failure fallback with failure-class discrimination; provider/fallback telemetry (metadata only, per ToS), per-request policy params and `/health` provider status. SearXNG stays the key-less free floor.
- **Feature Spec(s):** `epic-search-providers` (shipped 2026-09-18 at `v1.1.0`, contract `1.2.0`)
- **Status:** Shipped

#### T2.2 — Forage hardening (including fetch fidelity)
- **Description:** `/retrieve` sanitization parity with `/search`; cache integrity (HMAC); hostname matching; search-result URL audit; model selection and contiguity gating; a configurable resource envelope; CPU/GPU inference from one image. Continued by fetch fidelity: SearXNG query neutralisation, charset-aware decoding, honest `upstream_status` / `challenge_signals` (`epic-forage-web-fidelity`, contract 1.7.0) and Chrome TLS impersonation for `/retrieve` (`epic-forage-tls-impersonation`, contract 1.8.0).
- **Feature Spec(s):** `epic-forage-hardening` (v1.2.1), `epic-forage-inference-backends` (v1.4.0), `epic-forage-web-fidelity` (merged, unreleased), `epic-forage-tls-impersonation` (planned and validated)
- **Status:** Shipped through v1.4.0 / contract 1.5.0; contracts 1.6.0–1.7.0 on `main`, unreleased; TLS impersonation planned. Impersonated fetch stays the cheap tier beside the browser (T4.4), not a casualty of it.

#### T2.3 — Injection regression corpus (CI)
- **Description:** A curated indirect-injection attack corpus + classifier/pipeline gates wired into Forage CI, so injection-defense efficacy is *measured on every change* rather than asserted.
- **Feature Spec(s):** `epic-forage-injection-corpus`
- **Status:** Shipped (2026-10-04). 86M default and contiguity off ruled 2026-10-06. Extended to the browser tier by T4.7.

#### T2.4 — Structural hardening
- **Description:** Close the stage-2 leaks the T2.3 corpus measured: scan-only derived forms (decoded, confusable-folded, inline-joined), case-insensitive and linear patterns, a raw-markup scan, null titles on quarantined responses, and a body-only visibility pass. Bounded heuristics, measured on the corpus, not guarantees.
- **Feature Spec(s):** `epic-forage-structural-hardening`
- **Status:** Shipped in v1.4.0 (merged 2026-10-07, PR #42).

### Tier 3 — Future web-content work

#### T3.1 — Additional providers & adapters
- **Description:** More `SearchProvider` impls as operators want them (Tavily, Exa), and a `LiteLLMProvider` adapter delegating to a LiteLLM `/search` gateway. All optional, operator-supplied, cloud-only — never the free floor. Inherits GOVERNANCE ruling (k) when it registers a second paid backend.
- **Feature Spec(s):** —
- **Status:** Future, on operator demand

#### T3.2 — Provenance & datamarking hooks
- **Description:** Per-result provenance metadata (engine/domain) so a consumer can do source-trust weighting; clear per-snippet/chunk boundaries so a consumer can datamark/spotlight untrusted text into its model prompt.
- **Feature Spec(s):** — (provenance fields shipped incidentally: `SearchResult.engine`, `SearchResult.domain`, `SearchResponse.provider_used`)
- **Status:** Partly shipped (per-result provenance); datamarking boundaries future

#### T3.3 — Web image/vision ingestion
- **Description:** Ingesting images from the web for multimodal agents. Gated on its own trust review — PromptGuard doesn't see pixels. Browser screenshots (T4.4) are the first place this bites, and ship opt-in and labelled unsanitized until this area answers it.
- **Feature Spec(s):** —
- **Status:** Future (needs trust review first)

### Tier 4 — LLM web proxy (next)

#### T4.1 — Enforcing posture & policy core
- **Description:** Make the enforcing-gateway posture explicit and configurable in one place. Network controls hold as configured; private-address refusal is fixed on the fetch routes and is operator policy on the egress proxy. Content verdicts enforce by default (quarantine or omit, as `/search` and `/retrieve` already do on a block), with an operator setting to drop a route to signals-only. One policy model that the egress proxy, the browser and the MCP surface all read. T4.1 owns: **precedence** (operator config, then per-request parameters, then per-session origin sets, where a caller may only narrow what the operator allows, never widen it); the **read/act schema** (defined here, first enforced by T4.5); the **scope of signals-only** and what a blocked result returns in that mode; and **how policy travels** from an MCP or HTTP call to a browser session to a proxy connection (for example a per-session proxy credential, since a forward proxy otherwise sees only `CONNECT host:port`). Rewrite the README / SECURITY posture to the guarantee/detection split, and record the superseded decisions in `arch/DECISIONS.md`. Adds **one optional runtime bearer token** (env var, never in the image) that, when set, guards both the HTTP API and the MCP HTTP transport; unset keeps today's private-network-only behaviour (owner ruling, 2026-12-23). `/health` is exempt (the compose healthcheck calls it without a token), and the token is never logged (invariant 6). Classify the contract impact first: if enforce-by-default changes what an existing route serves, that is a MAJOR and gates the rest of Tier 4. GOVERNANCE ruling (m) ("sanitizer outcome, no bump") may make it a no-bump change; the classification decides.
- **Feature Spec(s):** [epic-forage-policy-core](specs/epic-forage-policy-core.md) (planned 2026-12-25)
- **Status:** Built on the `forage-policy-core` epic (2026-12-27; contract 1.9.0): the policy core, the session snapshot, the optional token and the posture rewrite; recorded in `arch/DECISIONS.md` (2026-12-27). Merged as PR #64 (2026-12-27), unreleased. Foundation for T4.2–T4.5.

#### T4.2 — MCP surface
- **Description:** Forage exposes its tools (search, retrieve, later browse) over MCP so any MCP-capable local LLM client can call them, beside the HTTP API. Built on the official Python SDK v2 (`MCPServer`, [mcp 2.4.1](https://pypi.org/project/mcp/)) and the stateless 2026-07-28 spec ([changelog](https://modelcontextprotocol.io/specification/2026-07-28/changelog.md)): no protocol sessions, so browser sessions are server-issued handles passed back as tool arguments. Both transports are in scope (the success criterion needs both): stdio first, then Streamable HTTP with **mandatory `Origin`/`Host` validation** ([transports](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/streamable-http.md); CVE-2025-9611 was a web page using DNS rebinding to drive a local Playwright MCP server) and the T4.1 bearer token; OAuth only if remote use appears ([authorization](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization.md)). Over stdio, stdout carries protocol messages only (logs go to stderr). T4.2 also decides whether MCP tool schemas are versioned and drift-gated like `contract/openapi.yaml`, and whether every MCP tool has a matching HTTP route.
- **Feature Spec(s):** `epic-forage-mcp-surface` (`feature-mcp-service-layer`, `feature-mcp-http-surface`, `feature-mcp-tool-contract`, `feature-mcp-stdio-relay`, `feature-mcp-docs-posture`).
- **Status:** Built (2026-12-27; contract 1.10.0, unreleased). Streamable HTTP at `/mcp` behind `FORAGE_MCP_ENABLED` (off by default), Host/Origin allowlist, the T4.1 token; a stdio relay for stdio-only clients; tool schemas anchored as `contract/mcp-tools.json` and governed by the one contract version, with every tool mirroring an HTTP route (owner rulings). The `mcp` SDK is an optional extra shipped in the image.

#### T4.3 — Egress proxy
- **Description:** A Forage-owned HTTP forward proxy that applies per-request controls (address-class policy, DNS resolution and pinning inside Forage, domain policy, bounded reads) to every connection it carries, and refuses everything else. Private and LAN addresses are reachable by default (`egress.allow_private: false` refuses them); loopback, link-local and metadata are refused by default, and unspecified, multicast and reserved addresses are always refused. It runs as its **own listener in its own container**: the browser's network contains the proxy port and nothing else, so the browser can reach the proxy but never Forage's API. It is the browser's only route out, and a reusable building block for any tool traffic later. Scope boundary with T5.1: T4.3 governs *where* traffic may go (destinations, addresses, bytes); T5.1 governs *which MCP calls* may be made and what their payloads carry. Modelled on host-side deny-by-default proxies ([Anthropic sandbox-runtime](https://github.com/anthropic-experimental/sandbox-runtime), [Docker Sandboxes](https://docs.docker.com/ai/sandboxes/security/)), including a **fail-closed test for an empty or unparsable allowlist** (a sandbox-runtime release once failed open there). An HTTP proxy, not SOCKS, so name resolution happens in Forage. HTTPS passes through uninspected (CONNECT); policy applies to the destination, not the payload — a named residual. Connection count, lifetime and byte caps are part of this area from its first release, in the spirit of the existing admission gates.
- **Feature Spec(s):** [epic-forage-egress-proxy](specs/epic-forage-egress-proxy.md) (`feature-egress-policy`, `feature-egress-listener`, `feature-egress-sessions`, `feature-egress-health`, `feature-egress-packaging`, `feature-egress-docs-posture`).
- **Status:** Built and merged (PR #72, 2027-01-01; contract 1.11.0, unreleased). See [`docs/egress.md`](../docs/egress.md) and `arch/DECISIONS.md` (2026-12-28).

#### T4.4 — Headless browser, phase 1: render-and-read
- **Description:** An optional, sandboxed Chromium component. It runs in a container whose network namespace has **no default route**: its only path out is the T4.3 proxy, because Chromium's own flags cannot be the boundary (`--proxy-server` implicitly bypasses loopback and link-local, and WebRTC/STUN and QUIC escape proxy settings — [Chromium proxy doc](https://chromium.googlesource.com/chromium/src/+/HEAD/net/docs/proxy.md)). WebRTC, QUIC, downloads, file access and service workers are off; the container can never reach Forage's own API. **Chromium's own sandbox stays on** (owner ruling, 2026-12-23): the component ships a dedicated seccomp profile that lets the renderer sandbox run, and `--no-sandbox` is not acceptable, so a renderer exploit faces two layers, not one. How Forage controls the browser (a long-lived browser service driven over CDP on a control network the API is not on, or per-session containers through a launcher) is **decided by the spike** (owner ruling, 2026-12-23); Forage holding the raw Docker socket is not an option. A page is rendered with JavaScript, and its accessibility tree / text goes back through the sanitization pipeline before the model sees it; redirects are policed by the proxy per hop. Screenshots are opt-in and labelled unsanitized. Page weight, render time and concurrent-page bounds, a Chromium update runbook and a staleness signal in `/health` ship with it. Sized and documented separately from the core.
- **Feature Spec(s):** —
- **Spike cleanup:** the T4.4 epic deletes `spikes/`, `tests/spike_browser_egress/` and the `spike` dependency group, and restores the documented sync commands.
- **Status:** Next (supersedes the 2026-11-30 decline of page-script execution)

#### T4.5 — Headless browser, phase 2: interactive sessions
- **Description:** Stateful sessions (navigate, click, scroll, type) addressed by server-issued handles. Each session is created with two origin sets, after Chrome's Agent Origin Sets ([Google, 2025-12-08](https://blog.google/security/architecting-security-for-agentic/)): a **read** set the model may see and a smaller **act** set (a subset of the read set) it may type into or submit to; iframes from unlisted origins are hidden from the model, and the sets are fixed at creation. The sets govern **top-level navigation, frames shown to the model, and the model's own actions** (owner ruling, 2026-12-23); subresources still cross the proxy under the operator's egress policy (address-class policy, denylist, bounds), so pages that load from third-party CDNs keep working. The act set is enforced in the browser-control layer, not the proxy (see the posture box). Off-policy model actions are refused, logged and counted. Session handles are bound to the caller that created them, with a lifetime and a per-deployment cap. A quarantined page inside a session is withheld like any other quarantined result. The separate "alignment critic" model that vetoes actions belongs on the consumer's side.
- **Feature Spec(s):** —
- **Status:** Next, after T4.4

#### T4.6 — Egress canary (release gate)
- **Description:** A compose-based CI job, beside `smoke`, that runs the browser container (and, before T4.4 exists, a stand-in client in the same network namespace) against fake external targets and asserts every bypass attempt is refused: direct egress, loopback and link-local, Docker's embedded DNS resolver, DNS-over-HTTPS, WebRTC/STUN, QUIC. It is the browser tier's release gate. A bypass found anywhere (CI, BadMushroom, a report) becomes a new canary case. Deterministic, so it is ratcheted.
- **Feature Spec(s):** —
- **Status:** Next, with T4.3 (Phase 8); gates T4.4

#### T4.7 — Browser-tier measurement & published evidence
- **Description:** Extend the T2.3 corpus to rendered pages and browser actions (deterministic, ratcheted); adopt a public agent-hijacking benchmark that scores whether the attacker's goal succeeded separately from detection ([WASP](https://arxiv.org/abs/2504.18575v3); [BrowseSafe-Bench](https://arxiv.org/abs/2511.20597v1), licence to confirm); and link the owner's **BadMushroom** lab results (attacks run against real agents with and without Forage) as published evidence for the zero-known-bypass claim and the browser-tier rates. Benchmark and lab runs need a live agent, so they are published per release against an image digest, not ratcheted in CI. BadMushroom is a separate repo and a consumer of Forage; Forage links its published results and never depends on it.
- **Feature Spec(s):** —
- **Status:** Next, after T4.4 (Phase 10)

### Tier 5 — Beyond the web (later)

#### T5.1 — MCP traffic controls
- **Description:** Forage as a gateway for the MCP traffic an LLM sends to *other* MCP servers: policy on which servers and tools may be called, inspection of tool descriptions and results through the content pipeline. The 2026-07-28 spec's `Mcp-Method` / `Mcp-Name` headers exist so gateways can route and inspect without parsing bodies. Prior art: Docker MCP Gateway and similar interceptors ([Docker, MCP security](https://www.docker.com/blog/mcp-security/)). Distinct from T4.2, which is Forage's own MCP surface.
- **Feature Spec(s):** —
- **Status:** Later

#### T5.2 — A2A traffic controls
- **Description:** Controls on agent-to-agent traffic. The documented surface today is mostly Agent Card poisoning and spoofing ([2026-11 survey](https://arxiv.org/pdf/2611.18887)); prior art is thin, so this area starts with research.
- **Feature Spec(s):** —
- **Status:** Later (research first)

---

## Build Order

### Dependency Graph

| Feature | Depends On | Notes |
|---------|-----------|-------|
| T1.1 / T1.2 | — | Shipped foundation (extraction epic, v1.0.0 @ contract 1.1.0) |
| T2.1 | T1.1, T1.2 | Search providers build on the shipped pipeline + versioned contract |
| T2.2 | T1.1, T1.2 | Hardening deepens the shipped pipeline |
| T2.3 | T2.2 (partly) | The corpus gates the classifier improvements T2.2 makes |
| T2.4 | T2.3 | The corpus measured the structural leaks; its ratchet gates the fixes |
| T3.1 / T3.2 | T2.1 | Ride the provider abstraction and result shape |
| T2.2 (TLS impersonation) | — | Validated and independent of Tier 4; impersonated fetch stays the cheap tier beside the browser |
| Spike (Phase 6.5) | — | Throwaway prototype: egress proxy + Chromium + canary in compose, no MCP, no policy core. Proves the one-way-out assumption first and decides browser control and packaging |
| T4.1 | T1.x, spike findings | Foundation: the policy model every Tier 4 area reads; its contract classification decides whether a MAJOR gates the tier. **Conditional gate:** if it is a MAJOR, Tier 4 waits on that release and on Poppy's §10 ADR update |
| T4.2 | T4.1 | Needs the token and policy model; exposes today's search/retrieve before any browser exists |
| T4.3 | T4.1 | Reuses the existing address classification and DNS pinning; enforces T4.1's domain policy |
| T4.6 | T4.3 | The egress canary needs the proxy (and, until T4.4, a stand-in client) |
| T4.4 | T4.3, T4.6, T4.2 | The proxy is its only route out; the canary gates its release; the skeleton reaches it over MCP |
| T4.7 | T4.4, T4.5 | Benchmarks and lab evidence need the browser |
| T4.5 | T4.4, T4.2 | Builds on rendering; sessions are server-issued MCP handles |
| T5.1 | T4.2, T4.3 | Gateway for MCP traffic to other servers |
| T5.2 | research | Prior art is thin |

### Suggested Build Sequence

1. **Phases 1–5 (done):** T1.1–T1.2, T2.1–T2.4 — through v1.4.0.
2. **Phase 6:** TLS impersonation (`epic-forage-tls-impersonation`, validated; contract 1.8.0).
3. **Phase 6.5 — spike** (owner ruling, 2026-12-23): a throwaway prototype of the egress proxy, a sandboxed Chromium (own sandbox on) and the canary, in compose, with no MCP and no policy core. Like the React-stream "prototype first" ruling, it is not shipped. It must answer: does the browser have exactly one way out; how Forage controls the browser without the Docker socket; how the proxy learns a connection's session; and how the three components are packaged. Its findings feed T4.1, T4.3 and T4.4 planning. It can run alongside Phase 6.
4. **Phase 7:** T4.1 — policy core, the optional bearer token, the posture rewrite, the contract classification, and the packaging decision the spike informs.
5. **Phase 8:** T4.2 (MCP over today's search/retrieve, including the schema-governance decision) and T4.3 (egress proxy) with the T4.6 egress canary.
6. **Phase 9:** T4.4 — render-and-read browser, released only behind a green canary (the walking skeleton below is its first slice).
7. **Phase 10:** T4.5 — interactive sessions, and T4.7 — benchmarks and published BadMushroom evidence.
8. **Later:** T5.1, T5.2 (research first), and T3.x on operator demand.

Sequence confirmed by the owner, 2026-12-23. Releases between phases (for example cutting v1.5.0 for contracts 1.6.0–1.7.0) remain owner decisions.

---

## Walking Skeleton

**Current slice (shipped):** A caller `POST`s a query to `/search`, Forage queries a backend, sanitizes each result through the pipeline, and returns structured results with honest telemetry — reachable from a bare `docker compose up` with only `HF_TOKEN` (+ `SEARXNG_SECRET`) set.

**Layers touched:** the FastAPI endpoints; `run_search_pipeline` → provider → 5-stage sanitization → PromptGuard; the optional cache; the SearXNG companion + optional paid API.

**Proves:** the extraction + sanitization path end to end from a reusable compose fragment (validated at v1.0.0).

**Tier 4 slice (confirmed 2026-12-23):** an MCP client calls a `browse_read` tool → Forage, through the control path the spike chose (never the raw Docker socket), opens a page in a sandboxed Chromium whose container has no network route → Chromium loads one allowlisted page, every request crossing the Forage egress proxy (domain policy + address-class policy + DNS pinning) → the accessibility-tree text comes back through the stage 1–4 pipeline → the MCP result. Alongside it, the egress canary proves that a direct connection from the browser container is refused.

**Layers touched:** the MCP surface (T4.2); the policy model and token (T4.1); the egress proxy in its own container (T4.3); the browser control path and the sandboxed browser (T4.4); the existing sanitization pipeline and PromptGuard; the canary (T4.6).

**Proves:** the architectural assumption the whole tier rests on — **the browser has exactly one way out, and it is Forage** — the second, that Forage can drive the browser without a control path the browser could turn around and use, and the claim that rendered content reuses the existing pipeline rather than needing a new one.

---

## Constraints & Assumptions

### Constraints
- **Resources and timeline:** one maintainer (the owner) plus AI agents executing planned epics. Work is sequenced by dependency with **no target dates**; each epic is planned and validated (`/kit-tools:validate-epic`) before it executes, and release, publish and lab gates are the owner's.
- **Provider-independent and local-first is a hard architectural constraint** (2026-08-28 ADR): provider-native web/answer tools are excluded; only raw-result search APIs qualify as backends; a self-hosted free path (SearXNG) is always the default.
- **12-factor, no secrets manager:** all config + keys arrive as environment variables at container start. No secret enters the image build (CLAUDE.md invariant 2).
- **Lean core, optional heavy components:** no UI; the core's default sizing (~1 CPU / 1 GB) stays operator-configurable and unchanged by Tier 4. Chromium costs hundreds of MB and seconds per page, so the browser is an opt-in component with its own sizing and image or service, never a new requirement of the core.
- **Authentication stays minimal; private network stays the primary control.** One optional runtime bearer token guards both the HTTP API and MCP HTTP when set (T4.1); MCP HTTP always validates `Origin`/`Host`; full auth (OAuth) is out of scope until remote use appears. This supersedes the "no auth exists, by design" wording and gets its own DECISIONS entry. The browser container must never reach Forage's API.
- **Licensing:** service code Apache-2.0; PromptGuard weights under the Llama Community License; provider result payloads are subject to each provider's ToS, so telemetry stores metadata, never raw paid-provider bodies. Benchmark corpora are adopted only with a compatible licence.
- **Release discipline:** `main` is PR-only behind required checks; images publish through the gated lane; multi-arch (amd64 + arm64); the contract is frozen + drift-gated + governed. Tier 4 adds a release gate: zero known egress bypasses for the browser tier.
- **Standalone:** Forage depends on no consumer — not Poppy, not BadMushroom. Assertions that need both sides live on the consumer's side (CLAUDE.md invariant 1).

### Assumptions
- The operator brings their own keys (HF token; optional paid search key); a key-less deployment is a first-class supported mode.
- Forage is the enforcing boundary for network access and the first, best-effort filter for content. The **consumer** still owns intent and trust decisions above that (what to ask, whether an action is wise, how to weight a source); Poppy's §10 ADR will need a matching update on Poppy's side.
- Measurement comes from four places: the hermetic CI corpus (T2.3, T4.7) and the egress canary (T4.6), both ratcheted; a public benchmark and BadMushroom's lab runs, published per release.
- The flat module layout is preserved; a `forage/` package rename stays deferred (CLAUDE.md invariant 3). New components (proxy, browser, MCP) may need their own images or packages; that is a planning question, not a licence to reorganise the core.

---

### Risks
- **Contract break at the foundation:** if enforce-by-default changes what an existing route serves, T4.1 is a MAJOR, and every Tier 4 area waits on that release and on Poppy's matching ADR update.
- **Chromium patch cadence:** a browser engine ships security fixes every few weeks; a stale browser image is an exploitable one. The browser tier needs an update runbook and a staleness signal in `/health`, like the curl_cffi version in the TLS epic.
- **Sandbox escape:** a renderer exploit lands in the browser container. The no-route namespace, the absent API route and seccomp limit what it reaches, but this is a residual to name, not a solved problem.
- **Denial of service through sessions or the proxy:** sessions, tabs and proxied connections hold memory and sockets. Session count, lifetime, page weight and connection caps need bounds from the first release, in the spirit of the existing admission gates.
- **Detection ceiling:** content controls will miss adaptive attacks (see the posture box). The release story must never depend on the classifier being right.

## Open Questions

- [ ] **What changes on existing routes under "enforce by default"?** `/search` and `/retrieve` already quarantine or omit on a block. The T4.1 epic must inventory what moves: for example, whether a caller may still lower `fail_closed` (today `promptguard_fail_closed_floor` is `false`), whether an absent classifier fails open on any route, and what signals-only returns for a blocked result.
- [ ] **Contract impact of T4.1–T4.4.** New routes/tools are additive (MINOR); any change to what existing routes serve may be MAJOR under GOVERNANCE. Classify before planning.
- [ ] **Packaging and browser control:** answered by the Phase 6.5 spike, decided in Phase 7 (separate images/services are likely, given Chromium's size and the "never reaches the API" rule). **Spike finding (2026-12-24, proposed, decided in Phase 7):** three optional services (proxy, browser, controller) behind a compose profile; the controller in its own container with no network; one long-lived Chromium with a context per session, driven over a CDP pipe; per-session proxy credentials; topology B (`network_mode: none`). See the [findings record](../docs/spikes/browser-egress.md).
- [ ] **Minimum Docker version:** Docker's embedded resolver behaviour on internal networks differs by version; the canary pins what is supported. **Spike finding:** Engine 29.0.1 (Desktop) and 29.5.2 (Linux) agree on every topology-B token, so 29.0.1 is proposed as the floor (the oldest measured, not a required minimum); the embedded resolver concern applies to topology A only and goes away with B. See the [findings record](../docs/spikes/browser-egress.md).
- [ ] **Chromium on arm64:** which build keeps up with security releases on both architectures? **Spike finding:** the same Chrome for Testing 161.0.8219.4 (Playwright 1.66.1 base image) ran on aarch64 and x86_64 with identical canary tokens; whether that build keeps up with security releases is not measured and stays open for T4.4's update runbook. See the [findings record](../docs/spikes/browser-egress.md).
- [ ] **Local MCP client support:** which clients speak the 2026-07-28 protocol today (the SDK serves older clients too, so this sets the documented minimum, not a blocker).
- [ ] **Representation for the model:** accessibility tree vs. text vs. both, and how it maps onto the existing stage 1–4 pipeline and the PromptGuard budget.
- [ ] **HTTPS inspection:** the proxy sees destinations, not payloads. Is that residual acceptable for the release, or does a later phase need TLS interception?
- [ ] **MCP SDK fit and footprint:** confirm the SDK v2 (and its httpx2 dependency) passes strict pyright with `typings/` stubs only, and measure what it adds to the core image before deciding whether the MCP surface lives in the core image or beside it (the lean-core criterion).
- [ ] **Benchmark licences:** confirm WASP and BrowseSafe-Bench terms before adopting either.
- [ ] **BadMushroom evidence format:** what Forage's docs link to (a results page, a versioned report), and how a result is tied to a Forage image digest.
- [ ] **Poppy:** its §10 ADR ("Forage is not a trust boundary") needs a matching update in a Poppy session.
