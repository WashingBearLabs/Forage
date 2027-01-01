# Forage

**Forage is an extraction and telemetry service for safe web access by LLM agents.**
It fetches, searches, extracts, and sanitizes web content, and it emits prompt-injection
*signals* plus honest health.

> ### Honest posture — what Forage guarantees and what it doesn't
>
> - **Network controls are guarantees: they hold as configured, or they are a bug.** On `/retrieve`,
>   `/search` and `/extract`, SSRF and DNS-rebinding defence and private-address refusal are not
>   configurable. On the egress proxy, address classes are operator policy. The egress proxy reaches
>   private and LAN addresses by default; set `egress.allow_private: false` to refuse them. Loopback,
>   link-local and metadata are refused by default, and unspecified, multicast and reserved addresses
>   are always refused. These controls govern **where** traffic may go. HTTPS passes uninspected, so
>   they do not see **what** is sent. The browser tier is a direction,
>   not shipped: its design is a single egress route through Forage's proxy, and a known bypass of
>   that route will block a release.
> - **Outbound-action policy is enforced, but it is not a network guarantee.** The direction for the
>   browser is a per-session act set enforced in Forage's browser-control layer for the actions the
>   model takes through Forage's tools. A page's own scripts could still send data to any origin the
>   network policy allows; that is a named residual, not a gap the proxy can close.
> - **Content controls are detection, enforced by default.** Flagged content is quarantined or omitted
>   by default, and an operator can drop a route to *signals-only* (below). They block what they
>   detect and they are known to miss: [`docs/corpus.md`](docs/corpus.md) and the generated
>   `tests/corpus/baseline.json` publish what the classifiers catch and what gets through, and those
>   figures are deliberately not copied here. Weights are not shipped: with no model Forage reports
>   itself `degraded`, and an enforcing route fails closed rather than pretend content was scanned.
> - **Screenshots are not sanitized.** The text pipeline cannot read pixels, so any future screenshot
>   output will be opt-in and labelled unsanitized.
> - **An allowed destination receives whatever is sent to it.** Policy decides *where* a model may
>   write, not whether what it writes is wise. Judging intent stays with the calling agent, which owns
>   its own trust decisions: Forage is the boundary, not the whole defence. Treat its output as
>   *evidence*, never as an all-clear.
>
> **The operator sets policy; a caller may only narrow it.** A request can ask for stricter handling
> (`require_enforcement`, a lower threshold, a longer blocklist) and nothing in a request loosens what
> the operator configured. An operator can set `policy.routes.<route>.enforcement: signals_only` per
> route (default `enforce`), which serves flagged content with its signals instead of withholding it
> and says so in the response; see [`docs/configuration.md`](docs/configuration.md#signals-only-mode).
> An **optional bearer token** (`FORAGE_API_TOKEN`, off by default) guards every endpoint but `/health`.

> ### Deployment posture — read before you run it
>
> **Authentication is an optional bearer token, off by default.** Setting `FORAGE_API_TOKEN` requires an
> `Authorization: Bearer` header on every endpoint but `/health`, which stays open so the container
> healthcheck works. The token is defence in depth, not a reason to publish the port: with or
> without it, run Forage **only on a private network** — a Docker bridge network, a host-local port, or a VPN. Never
> publish port 8020 to the internet or to any untrusted network segment. Anyone who can
> reach the port can make Forage fetch arbitrary URLs on your behalf.
>
> Forage is a good server-side-request-forgery target by nature: making outbound requests
> is its job. It defends its fetch routes (RFC1918 rejection, DNS-rebinding checks, redirect
> auditing), but network placement is your first control, not its.
>
> **A configured paid key raises the stakes.** With `FORAGE_BRAVE_API_KEY` set and `brave`
> in the provider chain, anyone who can reach the port can spend the operator's money on
> Brave queries — Forage enforces no budget cap. Network placement and a front-side proxy or rate limit are your controls;
> `/health` discloses key presence to anyone who can reach it, and `/metrics`
> `search.paid_calls` / `search.fallback_fired` are how spend is seen.

## Why "Forage"?

Raccoons — the WashingBearLabs mascot, and literally *Waschbär*, "wash bear" — go out,
find things, and wash them before eating. That is exactly the job: go out to the web,
bring back only what is safe to eat, and be honest about what could not be washed. The
name deliberately does not overclaim security.

## What it does — the pipeline

Every fetched or searched document runs the same five stages:

| Stage | Does |
|-------|------|
| **1 — Extraction** | HTML/PDF/upload → two outputs: full flattened `raw_text` for scanning, and boilerplate-free `main_content` for the agent. Invisible-Unicode and control characters normalized out. |
| **2 — Structural scan** | Fast, deterministic regex pass for prompt-injection patterns. Runs before any ML inference so obvious attacks never reach the model. |
| **3 — PromptGuard** | Llama Prompt Guard 2 classifies `raw_text` for injection. Skipped for trusted domains; when the model is absent the service reports itself **degraded** rather than pretending the content was scanned. |
| **4 — Structuring** | Assembles the response object and computes a composite trust score from the stage outputs plus source metadata. Summary mode preserves high-signal content (statistics, quotes, references). |
| **5 — URL audit + fetch** | Outbound fetching with private-IP rejection, DNS-rebinding protection via manual redirect following, domain blocklists, a Chrome TLS/HTTP2 fingerprint by default (User-Agent rotation under the `httpx` opt-out), and redirect-chain tracking. |

Stage 5 runs first chronologically for `/retrieve` and `/search` (it *is* the fetch);
the numbering follows the sanitization order the contract reports.

### Measured injection defence

The stage 2 and stage 3 defences are measured, not asserted: a corpus of indirect prompt-injection attacks (search snippets, page bodies, page metadata, chunk-boundary interleavings) and a benign counter-corpus are driven through the real `/search`, `/retrieve` and `/extract` routes on every `uv run pytest`, and a change that moves a catch rate or false-positive rate fails the build. The numbers live in the generated `tests/corpus/baseline.json` and in the CI job summary, not here. Because CI has no model weights, the real classifier's scores are recorded once per model revision and replayed. The corpus lists, in public, what gets through; content controls are detection, not a guarantee. [`docs/corpus.md`](docs/corpus.md) explains what the numbers do and do not claim.

### HTTP surface

<!-- boundary-text:start -->

| Endpoint | Purpose |
|----------|---------|
| `GET /health` | Always 200. Body carries `status` (`healthy`/`degraded`), `degraded_reasons`, `promptguard_loaded`, `cache_connected`, `cache_backend`, `search_providers`, `sanitizer_revision`, `contract_version`. **Check the body, not the status code.** |
| `GET /metrics` | Extraction, search, retrieve, and cache counters. |
| `POST /search` | Finds and returns provider-extracted content for a query across sources — snippets or chunks, per result `content_kind` — from the configured provider chain, every result sanitized, never cached. Only `/search` honours `allow_paid_fallback`, `num_results` and `providers`; every result is scanned at trust tier `standard`. Shared by both routes: `blocked_domains`, `promptguard_threshold`, `promptguard_fail_closed` and `require_enforcement`. An omitted or null threshold uses the validated `config.yaml` default (shipped as 0.85); `promptguard_threshold_ceiling` bounds either choice on both routes. |
| `POST /retrieve` | Fetches and sanitizes one caller-named URL through the full pipeline, cached by `sanitizer_revision`. Only `/retrieve` honours `cache_ttl_hours`, `extract_mode`, `trusted_domains` and `verified_domains`; the shared knobs are listed above. |
| `/mcp` (optional) | The `search` and `retrieve` tools over MCP, same policy as HTTP; off by default (`FORAGE_MCP_ENABLED=1`). See [`docs/mcp.md`](docs/mcp.md). |
| `POST /extract` | Extract from an uploaded document (off by default: enable with `FORAGE_EXTRACT_ROUTE_ENABLED=1`, or `extract_route_enabled` in `config.yaml`). |

<!-- boundary-text:end -->

The response contract is versioned (`contract_version`, currently **1.11.0** on `main`;
v1.6.0, prepared and not yet published, serves 1.11.0; the published v1.5.0 serves 1.9.0). Consumers should refuse to activate on a
mismatch rather than guess.

### Egress proxy (optional)

Forage can run its own forward proxy for tool traffic, off by default behind a compose profile. It is a network guarantee for **where** traffic goes: address classes, ports, hosts, sessions and DNS pinning.
The egress proxy reaches private and LAN addresses by default; set `egress.allow_private: false` to refuse them.
Setup, policy and refusal tokens are in [`docs/egress.md`](docs/egress.md). Content controls are detection, unchanged.

## Quickstart

Two containers, one token. [`compose/minimal.yml`](compose/minimal.yml) is the whole
deployment:

The Forage pin is **v1.6.0 / contract 1.11.0**, prepared and **not yet published**: until the
v1.6.0 tag publishes, the pull fails with `manifest unknown`; pin `1.5.0` (contract 1.9.0,
published 2026-12-27 and verified) meanwhile. [`docs/releases.md`](docs/releases.md) has the
release record, index digests and upgrade notes (v1.5.0 enforces by default, so read them before
moving from v1.4.0). v1.2.0 was
withdrawn because its classifier rejected the verified default model.

```bash
git clone https://github.com/WashingBearLabs/Forage && cd Forage/compose

# HF_TOKEN is optional, but without it Forage runs degraded AND closed: the shipped
# defaults enforce, so every /retrieve is quarantined and every /search result omitted
# (opt out with promptguard_fail_closed_floor: false in an overlay — see below).
# SEARXNG_SECRET is required: upstream SearXNG exits 1 without one.
{
  echo "HF_TOKEN=hf_your_token_here"
  echo "SEARXNG_SECRET=$(head -c 32 /dev/urandom | base64)"
} > .env

docker compose -f minimal.yml up -d

# Health — read the body, not just the code
curl -s localhost:8020/health | jq
```

Set `FORAGE_CPUS` / `FORAGE_MEM_LIMIT` to size your deployment; see
[`docs/configuration.md` § Sizing the container](docs/configuration.md#sizing-the-container)
for the CPU/memory rules and delivery of the runtime tuning keys.

[`compose/full.yml`](compose/full.yml) is the same thing with a Valkey under the content
cache. Both publish Forage's port to `127.0.0.1` only and publish nothing else at all —
The optional token is defence in depth, so that binding is your first control, not Forage's
own SSRF defenses. Read the posture note above before widening it.
For `full.yml`, set `FORAGE_CACHE_HMAC_KEY` in `compose/.env`: without it the
external Valkey serves cached content unsigned and `/health` reports
`cache_unauthenticated`.

**On a GPU host**, add the overlay to either fragment — same image tag, one GPU, needs
NVIDIA driver ≥ 580, the NVIDIA Container Toolkit and Docker Compose ≥ 2.30:

```bash
docker compose -f minimal.yml -f gpu.yml up -d     # or: -f full.yml -f gpu.yml
```

Set `FORAGE_DEVICE_FALLBACK=refuse` in `compose/.env` to refuse to start without a usable GPU
(default `cpu`). See [`docs/configuration.md` § Installing on a GPU
host](docs/configuration.md#installing-on-a-gpu-host).

Or run the image directly (private network only):

```bash
docker build -t forage .
docker run --rm -p 127.0.0.1:8020:8020 forage
```

`SEARXNG_URL` defaults to `http://searxng:8080` and `VALKEY_URL` is unset by default, so a
compose network with a service literally called `searxng` needs neither.

### The two cache modes

Forage wants one companion and can use a second. **SearXNG** backs `/search`: on the
default chain an unreachable SearXNG surfaces per request as a `/search` 422
(`searxng_unavailable`), never as a `degraded_reasons` value — `/health`'s
`search_providers` field is the resolved chain's names, a configuration echo, not a
liveness probe. **Valkey/Redis** backs the
content cache and is genuinely optional — which mode you are in is `cache_backend` in
`/health`:

| | Memory mode | Valkey mode |
|---|---|---|
| How you select it | leave `VALKEY_URL` **fully unset** | set `VALKEY_URL` |
| `/health` `cache_backend` | `"memory"` | `"valkey"` |
| `/health` with an operational cache and signing enabled | `healthy` (no key needed) | `healthy` with a usable `FORAGE_CACHE_HMAC_KEY` |
| `/health` with an operational cache but no signing key | `healthy` (process-private) | `degraded`, `cache_unauthenticated` |
| `/health` when it is not | n/a — nothing to lose | `degraded`, `cache_unavailable` |
| Survives a container restart | **no** | yes |
| Shared between replicas | **no** — one uvicorn worker's process, per-container | yes |
| Bounded by | `cache.max_entries` (256), `cache.max_bytes` (32 MiB), `cache.max_value_bytes` (4 MiB per value) | your Valkey's total capacity; `cache.max_value_bytes` (4 MiB) per read/write |
| Example | [`compose/minimal.yml`](compose/minimal.yml) | [`compose/full.yml`](compose/full.yml) |

Health rows assume PromptGuard is loaded; otherwise `promptguard_unavailable` also
appears. An unreachable, unsigned Valkey reports both cache reasons.

Two things are easy to get wrong. **Only a *fully unset* `VALKEY_URL` means memory
mode** — an empty string, or a `VALKEY_URL=${VALKEY_URL}` that rendered nothing, is a
Valkey you asked for and did not get, and Forage reports `degraded: cache_unavailable`
rather than silently substituting a per-process cache. And the cache serves `POST
/retrieve` only; `/search` has never been cached, in either mode.

A multi-replica or restart-sensitive deployment should set `VALKEY_URL` and
`FORAGE_CACHE_HMAC_KEY` (one CSPRNG-generated signing key shared by every replica).
Without signing, cached `/retrieve` content is served without proof that Forage wrote
it or re-sanitization; shared Valkey remains an open cache-poisoning path.
[`docs/configuration.md`](docs/configuration.md) § "Cache backend selection" has the full
six-case table and the credential recipe. Rotation is **stop every replica, change the
key, start**, never a mixed-key rolling restart.

Local development:

```bash
uv sync --extra dev --extra cpu --extra mcp --group spike
uv run pytest
uv run ruff check .
```

## Configuration

Forage is 12-factor: everything comes from environment variables at container start
plus the mounted `config.yaml`. It has **no** OpenBao/Vault client, no secret-bearing
runtime API, and no config database.

- `VALKEY_URL` (**unset by default** — the content cache runs in memory) — content-cache
  connection string. Only a fully unset value selects memory mode; an empty or broken one
  is a configured Valkey that reports `cache_unavailable`; pair `VALKEY_URL` with
  `FORAGE_CACHE_HMAC_KEY` to authenticate cached values. Supply both through an env file
  or your secret store, not inline `-e` flags (shell history). The signing key is
  runtime-only, at least 32 UTF-8 bytes from a CSPRNG, never a passphrase or build argument;
  see [credential handling](docs/configuration.md#credential-handling-for-forage_cache_hmac_key).
- `SEARXNG_URL` (default `http://searxng:8080`) — SearXNG base URL for `/search`.
- `FORAGE_SEARCH_PROVIDERS` (default `searxng`) — ordered, comma-separated chain of search
  backends `POST /search` resolves once at container start; no `config.yaml` key.
  `FORAGE_SEARCH_PROVIDERS=searxng,brave` tries SearXNG first and falls back to Brave.
- `FORAGE_BRAVE_API_KEY` (unset by default) — API key for Brave's paid LLM-Context
  (chunks) endpoint, under a per-provider name with no generic alias. The key alone
  changes nothing about `/search`: enabling Brave takes both variables,
  `FORAGE_SEARCH_PROVIDERS=searxng,brave` plus `FORAGE_BRAVE_API_KEY`. No key configured
  means **SearXNG-only**, and a deployment with no key is fully supported — no error, no
  new required secret. With Brave enabled, what Forage sends is the caller's verbatim query
  text, under your account, to `api.search.brave.com` — the one outbound host an egress
  allowlist needs for it. Brave has no free tier ($5/1,000 queries). Forage caches no
  search result from any provider; the providers' terms bind what a consumer of `/search`
  may keep, and Brave forbids persisting or redistributing result payloads, so Forage's
  own telemetry stores metadata only (SearXNG-served results carry no such restriction).
  Runtime environment only, never a build argument — see
  [Credential handling for `FORAGE_BRAVE_API_KEY`](docs/configuration.md#credential-handling-for-forage_brave_api_key)
  for the full credential, data-flow and spend posture.
- `config.yaml` — user-agent pool, news-domain trust list, seed blocklist, PromptGuard
  threshold, the `extract_route_enabled` gate, and the `extraction:` resource limits.
- `FORAGE_FETCH_TRANSPORT` (`impersonate`, the default, or `httpx`) — the client that fetches pages.
  `impersonate` presents Chrome's TLS and HTTP/2 fingerprint; see
  [`docs/impersonation.md`](docs/impersonation.md) for what it does, how to turn it off and
  how to update its bundled native stack.
- SearXNG's own settings are baked into the companion image built from `searxng/`
  (`ghcr.io/washingbearlabs/forage-searxng`) — see [`docs/searxng.md`](docs/searxng.md).
  `SEARXNG_SECRET` is required when you run it.

The complete reference — every variable, every `config.yaml` key, defaults, the
break-glass caveat, and credential-handling guidance — lives in
[`docs/configuration.md`](docs/configuration.md).

## PromptGuard weights and the Hugging Face gated repo

Stage 3 runs `meta-llama/Llama-Prompt-Guard-2-86M` by default (the smaller
`meta-llama/Llama-Prompt-Guard-2-22M` is a supported opt-out via `FORAGE_MODEL_ID`); each lives in
its own **gated** Hugging Face repository, and Meta grants access per repository. You must accept Meta's license on Hugging Face and supply your own
token to obtain the weights; Forage cannot and does not distribute them for you.

**Without the weights, Forage runs degraded**: `/health` reports
`promptguard_unavailable`, and the ML injection scan does not happen. That is a loud,
machine-readable state on purpose — an earlier silent version of this failure went
unnoticed for nine days in production. Do not treat a degraded Forage as a scanned one.

**The image ships no weights, and takes no build argument.** `docker build .` needs
nothing but the source: no credential enters the build, because a Docker build argument is
recoverable from the finished image's layer history and would therefore be published along
with the image. The weights are fetched at **run time** instead, into the `HF_HOME`
volume, from a pinned revision and verified against a committed sha256 manifest before
anything is loaded. Set `HF_TOKEN` in the container's environment to enable it; leave it
unset and Forage runs degraded, indefinitely and honestly. **Degraded now also means
closed:** the shipped defaults enforce (`promptguard_fail_closed_floor: true`), so an image
run without weights quarantines every `/retrieve` and omits every `/search` result, whatever
the request asks. To run degraded *and open*, set `promptguard_fail_closed_floor: false` in a
`FORAGE_CONFIG_OVERLAY` file ([`docs/configuration.md`](docs/configuration.md), "The `policy:`
block"). Either way the service starts
and serves immediately — the download runs behind a live `/health`, and
`promptguard_loaded` flips to `true` in place when it completes.

The step-by-step — Hugging Face account, Meta's access approval, the token scope to
pick, what `/health` and `/metrics` show while the download converges, and the license
obligations that travel with the weights — is
[`docs/weights.md` § "Bring your own token"](docs/weights.md#bring-your-own-token).

## Licensing

Forage's licensing splits in two, and the split matters:

| What | License |
|------|---------|
| **This repository's source code** | Apache License 2.0 — see [`LICENSE`](LICENSE) |
| **Llama Prompt Guard 2 model weights** (downloaded by you at run time, never shipped here) | Llama 4 Community License Agreement + Llama 4 Acceptable Use Policy |

Built with Llama.

See [`NOTICE`](NOTICE) for the full attribution and the obligations that travel with the
weights — in particular, if you redistribute an image or artifact that *contains* the
weights, the Llama terms come with it.

## Status

Forage is **post-1.0**. **v1.6.0 / contract 1.11.0** is prepared and not yet published (a MINOR:
the optional egress proxy behind a compose profile and the optional MCP surface at `/mcp`, both
off by default; it carries contract 1.10.0). The current published release is
**v1.5.0 / contract 1.9.0 (2026-12-27, verified)** (a MINOR:
operator-owned enforcing policy with narrow-only caller overrides, per-route signals-only, the
optional bearer token, browser-grade TLS fingerprinting by default, and fetch-outcome fields; it
carries contracts 1.6.0 to 1.9.0). v1.5.0 succeeds
**v1.4.0 / contract 1.5.0 (2026-10-11, verified)** (a MINOR making the 86M the default
classifier, bounding worker resources, and serving CPU and GPU hosts from one image; it folds
in the never-published v1.3.0).
v1.4.0 succeeds v1.2.2 (published and verified 2026-10-04) and v1.2.1 (2026-09-23),
which replaced withdrawn v1.2.0. The code and its full history were split
out of the [Poppy](https://github.com/WashingBearLabs) monorepo (`services/retrieval/`,
`config/searxng/`, `tests/retrieval/`) on 2026-09-07; see
[`docs/bootstrap-notes.md`](docs/bootstrap-notes.md) for the pin record and the split
command.

**Coexistence rule while the extraction finishes:** Poppy's in-tree copy remains the
**deployed source of truth** until Poppy pins a Forage image. Until that pin lands, the
two copies coexist, and any fix to the three extracted paths on either side must be
replayed onto the other — with the Poppy source commit recorded in the pin record.

**CI and published images are live.** Every push and PR runs lint, strict types, the full
suite, an image build, a baked-secret scan and a contract smoke against the built
container; a `v*` tag or a push to `main` publishes a multi-arch image to
`ghcr.io/washingbearlabs/forage` behind every required gate (`docs/CI_CD.md` lists them). The tag scheme, the pre-release
policy and what a green publish does and does not prove are in
[`docs/releases.md`](docs/releases.md).

A second, independently versioned lane publishes the **companion SearXNG image**,
`ghcr.io/washingbearlabs/forage-searxng` — upstream's SearXNG at a digest-pinned base
plus a baked config with honest public defaults (no wildcard pass list, no baked secret,
no client-header trust) — behind its own hermetic cross-container smoke.

> ⚠️ **`forage-searxng` is not built for direct internet exposure.** It ships with rate
> limiting **off** — measured on the pinned digest, a working SearXNG limiter refuses the
> JSON API this image exists to serve (HTTP 429 on the first request from a header-bare
> client, and a hard 4-requests/hour cap on API formats via an upstream module constant no
> config can raise). Run it on an internal network behind your own service, the way the
> official Redis and Postgres images assume. If a deployment must expose it, the opt-in
> (`SEARXNG_LIMITER=true` + `SEARXNG_VALKEY_URL` + a `pass_ip` passlist for your own
> client's network) and its measured consequences are documented in
> [`docs/searxng.md`](docs/searxng.md).

[`docs/searxng.md`](docs/searxng.md) has the runbook. **The repository and both packages
went public at the 2026-09-10 US-008 flip**; anonymous pulls verified at the gate.

The optional in-memory cache shipped with contract `1.1.0` (the current contract is
`1.11.0`), and the **frozen OpenAPI
contract** is in the tree: [`contract/openapi.yaml`](contract/openapi.yaml), generated and
checked against a committed `openapi.yaml.sha256` anchor, with the versioning rules — what
counts as MAJOR, MINOR, PATCH or no bump, and how to vendor a verified copy — in
[`contract/GOVERNANCE.md`](contract/GOVERNANCE.md). It now ships three ways — the git
tag, the assets on every `v*` Release, and `/app/contract/openapi.yaml` inside the image
(`docker run --rm --entrypoint cat <image> /app/contract/openapi.yaml`) — all verified
against that one committed anchor, two of them by CI on every release. The first
non-pre-release tag, `v1.0.0`, shipped 2026-09-12; [`docs/releases.md`](docs/releases.md)
is the reference for the current release and the tag scheme.

**Security reports** go through GitHub private vulnerability reporting; the policy, the
supported-versions rule and what is and is not in scope are in
[`SECURITY.md`](SECURITY.md).
