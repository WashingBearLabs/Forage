# Forage configuration reference

Forage is 12-factor. Everything it needs at run time arrives as an **environment
variable** at container start, plus a mounted **`config.yaml`**. There is no OpenBao
client, no secret-bearing runtime API, and no configuration database — the entrypoint is
a bare `exec "$@"` shim, so nothing is fetched from a secret store at boot.

This file is the complete reference: every environment variable, every `config.yaml`
key, their defaults, and the deployment posture you must respect for any of it to be
safe.

---

## Deployment posture

Read this before you configure anything else.

**Authentication is one optional bearer token, off by default.** When `FORAGE_API_TOKEN`
is set, every endpoint but `GET /health` answers 401 without
`Authorization: Bearer <token>`:

| Endpoint | Auth |
|----------|------|
| `GET /health` | none |
| `GET /metrics` | optional bearer token (off by default) |
| `POST /search` | optional bearer token (off by default) |
| `POST /retrieve` | optional bearer token (off by default) |
| `POST /extract` | optional bearer token (off by default); also gated off by default — see `extract_route_enabled` |
| `POST /mcp` (and `/mcp/`) | optional bearer token (off by default); only with `FORAGE_MCP_ENABLED=1` — otherwise the unknown-route 404 (after the token check, when one is set) |

<!-- boundary-text:start -->

`/search` finds and returns provider-extracted content for a query across sources —
snippets or chunks, per result `content_kind` — from the configured provider chain, every
result sanitized, never cached; `/retrieve` fetches and sanitizes one caller-named URL
through the full pipeline, cached by `sanitizer_revision`. Only `/retrieve` honours
`cache_ttl_hours`, `extract_mode`, `trusted_domains` and `verified_domains`; only
`/search` honours `allow_paid_fallback`, `num_results` and `providers` and scans every
result at trust tier `standard`. Shared by both routes: `blocked_domains`,
`promptguard_threshold`, `promptguard_fail_closed` and `require_enforcement`. On both routes
an omitted or null threshold uses the validated `config.yaml` default (shipped as 0.85), then
`promptguard_threshold_ceiling` bounds the requested or default value.

<!-- boundary-text:end -->

**And so are the three documentation endpoints FastAPI serves alongside them** — easy to
forget, because nothing in this repo declares them:

| Endpoint | Auth | What it exposes |
|----------|------|-----------------|
| `GET /openapi.json` | optional bearer token (off by default) | The generated OpenAPI document: every route, every response shape, every error code, and the service's `contract_version` as `info.version`. |
| `GET /docs` | optional bearer token (off by default) | Swagger UI over that document — **interactive**, so a reader can issue real `/retrieve`, `/search` and `/extract` calls from the browser. |
| `GET /redoc` | optional bearer token (off by default) | ReDoc over the same document; read-only rendering. |

Swagger UI also registers `GET /docs/oauth2-redirect`, an inert OAuth callback page —
Forage configures no OAuth flow, so it has nothing to redirect.

None of the three leaks a secret (the document is generated from the same models this
repo publishes as `contract/openapi.yaml`, and Forage holds no user data), but `/docs` is
a working client for an SSRF-capable service, and the document is a map
of the attack surface. Treat all three as part of what network placement protects. If you
want them gone on a particular deployment, FastAPI takes `docs_url=None`,
`redoc_url=None` and `openapi_url=None` — Forage does not expose that as configuration,
because turning the contract off is not a substitute for putting the service on a private
network.

There is no allowlist and no rate limit. **With no token set (the default), anyone who can
reach port 8020 can make Forage fetch arbitrary URLs on your behalf, can read every
counter `/metrics` exposes, and can read the full API contract.**

Consequences you must design around:

- **Run Forage only on a private network.** A Docker bridge network shared with its
  consumer, a loopback-bound host port (`-p 127.0.0.1:8020:8020`), or a VPN segment.
  **Never publish port 8020 to the internet or to any untrusted network segment.**
- **Network placement is the access control.** Forage is a natural server-side-request-
  forgery target — making outbound requests *is its job*. On the fetch routes it defends itself (RFC1918
  rejection, DNS-rebinding checks via manual redirect following, domain blocklists), but
  those are defence in depth behind your network boundary, not a substitute for it.
- **Network controls are guarantees; content controls are detection.** Network controls hold as
  configured, or they are a bug. On `/retrieve`, `/search` and `/extract`, SSRF and DNS-rebinding
  defence and private-address refusal are not configurable. On the egress proxy, address classes
  are operator policy. The egress proxy reaches private and LAN addresses by default; set
  `egress.allow_private: false` to refuse them. Loopback, link-local and metadata are refused by
  default, and unspecified, multicast and reserved addresses are always refused. They govern
  *where* traffic may go. Injection screening
  quarantines or omits what it flags **by default** (`enforce`), and an operator may drop a route
  to [`signals_only`](#signals-only-mode); it is known to miss, and
  [`docs/corpus.md`](corpus.md) is where what gets through is published. A `healthy` Forage is
  not a promise that the content it returned is safe, and the calling agent's own security layer
  still owns its trust decisions. **The operator sets policy; a caller may only narrow it.** The
  browser tier (a single egress route, a per-session act set) is a direction, not shipped.
- The token is defence in depth, not a substitute for network placement. If you need
  per-caller identities or scopes, terminate them in front of Forage (reverse proxy,
  service mesh, or the consuming service itself).
- **A configured paid key raises the stakes.** With `FORAGE_BRAVE_API_KEY` set and
  `brave` in `FORAGE_SEARCH_PROVIDERS`, anyone who can reach port 8020 can spend the
  operator's money on Brave queries — Forage enforces no budget cap. Network placement and a front-side proxy or rate limit are your
  controls; `/health` discloses key presence (`capabilities.brave_api_key`) to anyone who
  can reach it. `/metrics` `search.paid_calls` and `search.fallback_fired` are how spend
  is seen.

The bundled SearXNG configuration (`searxng/config/`) makes the same assumption: its
rate limiter is off and its `secret_key` is a non-secret placeholder, because that
instance is private-network-only and Forage is its only client.

---

## Environment variables

### Runtime

| Variable | Default | Purpose |
|----------|---------|---------|
| `VALKEY_URL` | **unset** — the content cache runs in memory | Connection string for the Valkey/Redis content cache. Standard `redis://` URL, including the database index. Setting it selects the Valkey backend; leaving it unset selects the bounded in-memory one. **May carry a password — see credential handling below. Upgrade note:** remove query options `decode_responses`, `encoding`, `encoding_errors` and `protocol` before upgrading: their presence now refuses boot with `CacheConfigurationError` and one `valkey_url_option_forbidden` WARNING naming only the option. redis-py's URL options override keyword arguments, so these options cannot safely coexist with the atomic byte-bounded read. `socket_timeout` and `socket_connect_timeout` remain operator-overridable tuning; the independent 2 s connect deadline is unchanged. |
| `FORAGE_API_TOKEN` | unset — auth off | Optional runtime-only bearer token, read once at boot. When set, every route but `GET /health` needs it. Invalid or shorter-than-32-byte values refuse boot. See [credential handling](#credential-handling-for-forage_api_token). |
| `FORAGE_CACHE_HMAC_KEY` | unset | Optional runtime-only cache signing secret, read once at boot. An unsigned Valkey reports `cache_unauthenticated`; memory mode needs no key and warns if one is set. Invalid or shorter-than-32-byte keys refuse boot. See [credential handling](#credential-handling-for-forage_cache_hmac_key) for validation, the CSPRNG recipe and stop-all rotation. |
| `SEARXNG_URL` | `http://searxng:8080` | Base URL of the SearXNG instance backing `POST /search`. |
| `FORAGE_SEARCH_PROVIDERS` | `searxng` | Ordered, comma-separated chain of search backends `POST /search` resolves at container start. Known names are `searxng` and `brave`; **any entry other than `searxng` sends the caller's query to that provider**, so add one only if you mean to. An unknown name refuses the boot (the resolved names are in the startup log); a set-but-blank value logs a WARNING and resolves to the default. Read once at start — restart to apply. |
| `FORAGE_BRAVE_API_KEY` | unset | API key for Brave's paid LLM-Context search endpoint. **Carries a credential** — supply it the same way as `VALKEY_URL`, with `--env-file` or an explicit `environment:` entry until spec 5 US-004 adds the compose passthrough. With it set, a `brave` entry in `FORAGE_SEARCH_PROVIDERS` sends the caller's query text — whatever the calling agent put in it, truncated to `search_brave_query_max_chars` — to Brave's API under the operator's account and terms; the call needs direct HTTPS egress and ignores proxy variables by design. A key-less `brave` entry is skipped (WARNING `brave_skipped_missing_key`) rather than refusing the boot, and a chain where every entry was skipped this way falls back to SearXNG alone (a second WARNING, `search_chain_defaulted_to_searxng`, marks the substitution): **no key means SearXNG-only, fully supported.** Read once at start — restart to apply. |
| `FORAGE_BREAK_GLASS_ADVERTISE_SANITIZATION` | unset | **Break-glass only** — see below. |
| `POPPY_RETRIEVAL_LEGACY_CAPABILITY` | unset | Deprecated alias of `FORAGE_BREAK_GLASS_ADVERTISE_SANITIZATION`, kept so a pre-extraction deployment keeps working. Identical semantics. |
| `HF_HOME` | `/app/model-cache` (set by the image) | Hugging Face cache directory the PromptGuard weights are fetched into and read from. Override only if you mount the weights elsewhere. Mount a volume here or the weights are re-fetched on every container recreate. |
| `HF_TOKEN` | unset | Hugging Face access token for the **gated** repository of the selected model — `meta-llama/Llama-Prompt-Guard-2-86M` by default, `meta-llama/Llama-Prompt-Guard-2-22M` if `FORAGE_MODEL_ID` selects it. Meta grants access per repository: the token needs the grant for the model you actually run. Optional — see "Weights acquisition" below. **Carries a credential**; supply it the same way as `VALKEY_URL`. |
| `FORAGE_FETCH_TRANSPORT` | unset | Selects the fetch transport, overriding `config.yaml`'s [`retrieve.fetch_transport`](#fetch-transport). Exactly `httpx` or `impersonate` after stripping whitespace; unset or blank defers to `config.yaml`, then to `impersonate`. **Any other value refuses boot** with `RetrieveConfigurationError`, never echoing the value; `impersonate` also refuses boot if curl_cffi cannot load (see [Fetch transport](#fetch-transport), including the CA store `impersonate` uses: `SSL_CERT_FILE` is ignored, `CURL_CA_BUNDLE` is honoured). Boot logs `fetch_transport_resolved — transport=<name> source=<env/config/default>`. Both Compose fragments pass it through as a bare name. Restart to apply. |
| `FORAGE_EXTRACT_ROUTE_ENABLED` | unset | Opens (`1`) or closes (`0`) the `POST /extract` release gate, overriding `config.yaml`'s [`extract_route_enabled`](#top-level-keys) without copying the whole file. Exactly `1` or `0` after stripping whitespace; unset or blank defers to `config.yaml`, then to closed. **Any other value (`true`, `yes`, …) refuses boot** with `ExtractionConfigurationError`, never echoing the value, so a typo cannot silently leave the route closed. Boot logs `extract_route_resolved — enabled=<0/1> source=<env/config/default>` (WARNING when open, INFO when closed); `/health` advertises `capabilities.extract_route` when open. **Open means reachable by anything on the network unless `FORAGE_API_TOKEN` is set** — and costs a second worker in the [memory rule](#memory-rule). Both Compose fragments pass it through as a bare name. Restart to apply. |
| `FORAGE_MCP_ENABLED` | unset | Opens (`1`) or closes (`0`) the optional MCP surface at `/mcp`, overriding `config.yaml`'s [`mcp.enabled`](#the-mcp-block). Exactly `1` or `0` after stripping whitespace; unset or blank defers to `config.yaml`, then to closed. **Any other value (`true`, `yes`, …) refuses boot** with `McpConfigurationError`, never echoing the value. Boot logs `mcp_resolved — enabled=<0/1> source=<env/config/default>`; open without `FORAGE_API_TOKEN` also logs one `mcp_enabled_without_token` WARNING. Open with the `mcp` extra missing refuses boot. Both Compose fragments pass it through as a bare name. Restart to apply. |
| `FORAGE_EGRESS_STATUS_SOCKET` | unset | Absolute path of the egress proxy's admin socket. With it set, the API polls `GET /status` on that socket and surfaces the result in `/health` (`capabilities.egress_proxy`, `egress_proxy_unavailable`, `egress_proxy_degraded`) and `/metrics` (`egress`); unset or blank means no proxy is configured and nothing is polled. **Not a secret.** A relative path or one with a control character refuses boot with `EgressStatusConfigurationError` (`egress_status_socket_invalid`), never echoing the value. `compose/egress.yml` sets it; see [`docs/egress.md`](egress.md). Read once at start — restart to apply. |
| `FORAGE_CONFIG_OVERLAY` | unset | Path of a YAML file merged over the base `config.yaml` (the baked file, or a full replacement mounted at `/app/config.yaml`), so changing one key needs a file with only that key. **Recommended over copying the whole file** — see [Delivering `config.yaml` through the fragments](#delivering-configyaml-through-the-fragments). Surrounding whitespace is stripped and unset or blank means no overlay. Any defect refuses boot with `ConfigOverlayError` and one of six tokens (`overlay_missing`, `overlay_unreadable`, `overlay_not_mapping`, `overlay_unknown_key`, `overlay_null_value`, `overlay_shape_mismatch`), never echoing the path, a value or operator text. One WARNING per boot, `config_overlay_applied — keys=<dotted,keys> count=<n>`, names the keys it set. Read once at start — restart to apply. Mount the file `:ro`. |
| `FORAGE_DEVICE` | `cpu` | Where the classifier runs: `cpu` or `cuda`, case-insensitive; blank is unset. Invalid values refuse boot with `DeviceConfigurationError`, never echoing the value. See [Device selection](#device-selection). |
| `FORAGE_DEVICE_FALLBACK` | `cpu` | Failover policy when `FORAGE_DEVICE=cuda`: `cpu` or `refuse`. Ignored, with an INFO log, when the device is `cpu`. See [Device selection](#device-selection). |
| `FORAGE_MODEL_ID` | `meta-llama/Llama-Prompt-Guard-2-86M` | Model selected at startup; surrounding whitespace is stripped and unset or blank uses the default. Unknown values refuse boot with `ModelConfigurationError` and WARNING `model_id_not_allowed`, never echoing the value. The allowlist is exactly two ids: `meta-llama/Llama-Prompt-Guard-2-86M` (the default since the 2026-10-06 owner ruling) and `meta-llama/Llama-Prompt-Guard-2-22M`, the smaller opt-out. Each needs its own Hugging Face gated-access grant (one does not cover the other). The 86M's measured resident delta in `CLASSIFIER_RESIDENT_DELTA_BYTES_BY_MODEL` is 405 MiB, which is why the Compose default `FORAGE_MEM_LIMIT` is `1536m`; the 22M fits `1024m` — see [Sizing the container](#sizing-the-container). Both Compose fragments pass this and `FORAGE_MODEL_REVISION` through as bare names. Restart to apply; `/health.promptguard_model` reports the configured id even while unloaded. |
| `FORAGE_MODEL_REVISION` | the selected model's committed pin (a 40-character commit sha) | Uses the selected model's committed pin; a malformed value falls back to the pin with `model_revision_invalid`; a well-formed value that is not that pin refuses to verify (`weights_revision_unpinned`). Each pin lives at `weights_manifest.json` → `models[model_id].revision`; acquisition refuses before any cache lookup or fetch. |
| `FORAGE_WEIGHTS_MIRROR` | `ghcr.io/washingbearlabs/forage-weights` | The OCI **repository** holding the vendored weights, used when Hugging Face cannot supply them. A repository, never a tag: the tag is always `FORAGE_MODEL_REVISION`, so redirecting the mirror cannot also redirect which revision it serves. Validated to a lower-case `<registry>/<owner>/<name>`, optionally prefixed `https://` — anything else (an `http://` scheme, embedded credentials, a tag or digest) is refused with an error and the mirror is treated as unconfigured. |
| `TMPDIR` | the platform default (`/tmp` in the image) | Parent of the process-private spool directory `forage-spool-<uid>` that `/extract` uploads and `/retrieve`'s fetched PDFs are written to for the PDF worker. **Must be sticky or not writable by other users**; tmpfs recommended. See "The spool directory" below. |
| `FORAGE_MIRROR_TOKEN` | unset | Registry credential for `FORAGE_WEIGHTS_MIRROR`. Optional — without it the mirror is skipped exactly as a missing `HF_TOKEN` skips Hugging Face. **Carries a credential**; supply it the same way as `VALKEY_URL`. A **read-only** token, scoped as narrowly as your registry allows — see `docs/weights.md` § "The mirror read token". |

`SEARXNG_URL`'s default is a deliberately neutral service name — it assumes a compose
network with a service literally called `searxng`, and nothing more. On the default
chain an unreachable SearXNG surfaces per request as a `/search` 422
(`searxng_unavailable`), never as a `degraded_reasons` value — `/health` never probes
SearXNG. Provider *status* is instead
the `search_providers` field on `/health`: the resolved chain's names, a configuration
echo rather than a liveness probe. A missing PromptGuard (`promptguard_unavailable`),
a configured-but-unreachable Valkey (`cache_unavailable`), or Valkey without signing
(`cache_unauthenticated`, see the table below) degrades the service.

### The spool directory (`TMPDIR`)

The PDF worker is a spawned child that re-opens its input **by path**, so both PDF routes
write the document to a spool file first: `/extract` its upload (`forage-extract-*`) and,
since `hardening-retrieve-parity` US-003, `/retrieve` every fetched PDF
(`forage-retrieve-pdf-*`). Both land in one directory,
`<TMPDIR>/forage-spool-<uid>`, which Forage creates for you on first use with mode `0700`
— never wider at any instant, because it is created with that mode rather than chmod-ed
after. The boot checks it once and each spool checks it again: if the path already
exists as a symlink, as a non-directory, owned by another user, or with any group or other
permission bit, the boot is **refused** (`RetrieveConfigurationError` with a closed token
such as `spool_dir_mode`) and a `/retrieve` fetched PDF is refused 422 `extraction_failed`
/ `pdf_spool_error`. Forage never repairs such a directory: one already present with the
wrong owner or mode is evidence that something else put it there. Remove it and restart.

**The parent requirement.** `TMPDIR` itself must be **sticky** (like `/tmp`, mode `1777`)
**or not writable by other users**. The per-call check re-establishes owner and mode before
every spool, but inside a world-writable, non-sticky parent another local user could
delete and re-create the directory between two requests; the sticky bit, or a parent
nobody else can write, is what stops that.

**Why it matters — confidentiality, not only integrity.** A spool file holds fetched
third-party content, possibly from an internal or authenticated URL the agent was asked to
read. It is `0600` inside a `0700` directory and unlinked on every normal exit path —
success, every worker failure, a failed spool write and a cancelled request. A **tmpfs**
`TMPDIR` keeps that content off durable storage altogether. On a non-tmpfs `TMPDIR`, a
process killed with SIGKILL (an OOM kill, `docker kill`) mid-parse leaves its
`forage-retrieve-pdf-*` or `forage-extract-*` file behind, and those orphans are
**content-bearing** until the next boot's sweep (below) removes them.

**At-rest lifecycle and the startup sweep** (`release-resource-bounds` US-004). Spool
files are named `forage-extract-*` (`/extract` uploads), `forage-retrieve-pdf-*` (fetched
PDFs) and `forage-retrieve-html-*` (the HTML worker). Every boot sweeps the spool
directory once, right after the directory check, and unlinks each entry that is a
**regular file**, **owned by Forage's euid**, named with a `forage-extract-` or
`forage-retrieve-` prefix (or the legacy `poppy-extract-` of releases before 1.3.0), and
whose `mtime` is older than the **maximum permitted** `extraction.wall_clock_seconds` (90)
plus 60 s. The gate uses the bound, not the running value, so several processes with
different configs sharing the per-euid directory (uvicorn `--workers`, a restart
overlapping a draining process, a shared `/tmp` volume) never sweep each other's live
spools; a worker spool can never be that old. The directory is held open by fd, each entry
is `stat`-ed without following symlinks and unlinked `dir_fd`-relative, so a symlink, a
subdirectory (never recursed into), a foreign-prefix file or a name swapped for a symlink
after the check is never followed. A vanished or undeletable entry is skipped silently. The
only log line is INFO `spool_sweep removed=<n>` — a count, never a name or path.
**Accepted effect:** an `/extract` upload spool's `mtime` advances only on writes, so an
upload stalled past the gate while another process boots can have its spool swept; that
request then fails closed with a coded 422. This is an availability effect on a stalled
client only. Between boots nothing sweeps, so a tmpfs `TMPDIR` remains the way to keep
spooled content off disk entirely.

**Cancellation ownership.** Cancelling a `/retrieve` task cannot stop its Python
worker thread. The request therefore keeps its admission slot and waits for the existing
bounded PDF worker to finish (or hit its wall-clock limit and be killed/reaped), then
unlinks the spool before propagating cancellation. Repeated cancellation does not detach
that work or admit a replacement early. Shutdown must allow this cleanup time; SIGKILL
still bypasses it. This does not change `/extract`'s cancellation behavior.

**Disk footprint.** The combined worst case is the two routes' reservations added
together: `/extract`'s existing `extraction_concurrency × max_input_bytes` +
`admission_queue_depth × max_input_bytes` (50 MiB + 50 MiB ≈ 100 MiB at the defaults)
plus `/retrieve`'s `fetch_concurrency × 10 MiB` active + `max_queued_fetch_bytes` queued
(10 MiB + 30 MiB = 40 MiB) — about **140 MiB** at the defaults. It is an upper bound: a
queued request has not spooled yet. On a tmpfs `TMPDIR` that figure is **memory**, and it
sits beside the container's memory ceiling rather than inside the worker's 384 MiB rlimit
— size the tmpfs and the container limit together.

**Latency.** The worker spawns a fresh interpreter per call
(`multiprocessing.get_context("spawn")`), which costs on the order of **hundreds of
milliseconds** on a cold spawn. A fetched PDF now pays that on its first fetch; repeat
fetches of the same URL are served by the content cache and spawn nothing. Set the
consumer's `/retrieve` request timeout accordingly.

### Cache backend selection

`VALKEY_URL` decides which storage the content cache runs over, once per container
start. There are two backends and one rule:

| `VALKEY_URL` | Backend | `/health` `cache_backend` | `/health` `status` |
|---|---|---|---|
| **Fully unset** | Bounded in-memory (see the `cache:` block below) | `memory` | `healthy` — nothing is missing, this is a supported deployment |
| Reachable, usable signing key | Valkey | `valkey` | `healthy` |
| Reachable, no signing key | Valkey | `valkey` | `degraded`, `cache_unauthenticated` |
| Set but unreachable | Valkey | `valkey` | `degraded`, `cache_unavailable`, plus `cache_unauthenticated` without a key |
| Set to an unparseable URL | Valkey | `valkey` | `degraded`, `cache_unavailable`, plus `cache_unauthenticated` without a key — never a failed boot from the malformed URL |
| **Set to the empty string** | Valkey | `valkey` | `degraded`, `cache_unavailable`, plus `cache_unauthenticated` without a key |

The table assumes PromptGuard is loaded; otherwise `promptguard_unavailable` also
appears. A usable signing key is independent of connectivity and does not repair an
unreachable Valkey.

`cache_backend` reports the choice this container made, not the one its environment would
make now: it is decided once, at start, and fixed for the life of the process. Changing
`VALKEY_URL` takes a restart, and until then `/health` keeps telling you what is actually
running.

The rule is that **only a fully unset variable means "no Valkey"**. Anything else is a
Valkey you asked for, and a Valkey you asked for and did not get is reported, never
silently replaced with an in-memory cache: the memory backend is per-process and
non-persistent, so quietly substituting it would hand a broken deployment a cache
nothing else in it shares.

The empty string is deliberately on the "configured" side of that line, which is worth
stating plainly because it is the case most likely to surprise. `VALKEY_URL=${VALKEY_URL}`
in a compose file, an `env_file` line with nothing after the `=`, or a templating step
that rendered nothing all produce an empty value, and every one of them is a mistake
someone should hear about rather than a request for memory mode.

There is **no connection attempt at all** when the variable is unset — not to a default
host, not to `localhost`. Forage has no baked-in Valkey address.

Consequences of memory mode, in one place:

- The cache lives in the one uvicorn worker's process. Nothing is shared with another
  container and nothing survives a restart.
- It is bounded by `cache.max_entries` and `cache.max_bytes` and evicts rather than
  grows; `cache.max_value_bytes` also bounds each value on either backend.
- `cache_connected` in `/health` means "the selected backend is operational", so it is
  always `true` in memory mode. It is not a statement that Valkey is present —
  `cache_backend` is the field that answers that one.
- The cache serves `POST /retrieve` only. `/search` has never been cached, in either
  backend.

> **Production deployments should set it.** Poppy — the consumer this service was
> extracted from — runs Valkey and keeps doing so: its Forage environment file **will
> be** declared `required: true` on the Poppy side when it adopts this image (the
> extraction epic's spec 6 — as of this story Poppy still builds the vendored tree and
> its env_file is `required: false`; do NOT point Poppy at this image before that flag
> flips, or a missing env file silently drops prod to memory mode), so a missing or
> unmounted env file fails that deployment loudly instead of quietly dropping it into
> memory mode, and the
> epic's live checklist asserts `cache_backend == "valkey"` on the running container
> rather than trusting the config. If you run more than one Forage replica, or want the
> cache to survive a restart, set `VALKEY_URL`.

### Device selection

`FORAGE_DEVICE` and `FORAGE_DEVICE_FALLBACK` are read from the environment once, at
startup. Values are case-insensitive and stripped, then normalised to lowercase. There is
no `auto` value. With `cuda`, the GPU is probed (an allocation on `cuda:0`) before the app
serves; the probe logs only the closed token `promptguard_device_probe result=ok|unavailable|oom`,
at WARNING for `unavailable` and `oom` (so the image's stock uvicorn logging prints it) and at
INFO for `ok`.

| `FORAGE_DEVICE` | `FORAGE_DEVICE_FALLBACK` | No usable GPU at boot (probe) | CUDA failure while loading weights | GPU OOM at batch 1 mid-run |
|---|---|---|---|---|
| `cpu` (default) | ignored | n/a | n/a | n/a |
| `cuda` | `cpu` (default) | model loads on CPU, **failed over** | model loads on CPU, **failed over** | switch to a CPU copy, **failed over** |
| `cuda` | `refuse` | **startup refuses** (`DeviceConfigurationError`) | `load()` returns False, so degraded `promptguard_unavailable`; weight acquisition retries on its normal schedule | the request gets `unavailable_result` per its tier; latched `oom_refused` state until a later GPU classification succeeds |

#### GPU out of memory mid-run

An OOM during classification (`torch.cuda.OutOfMemoryError` only) first **halves the batch**
(`promptguard_cuda_batch_size`, down to 1) and retries the remaining windows; concurrent requests
hitting the same event halve it once. The reduction is **sticky**: it never grows back, so a crowded
card does not repeat the OOM-and-halve cycle. It is visible as `effective_batch_size` in the device
state (and through `/metrics` once that surface lands); **restart to recover** the configured size.

If batch 1 still runs out of memory:

- Under fallback `cpu`, the model is rebuilt on CPU from host-side tensors (never cloned on the GPU)
  and swapped in once; in-flight requests finish on the GPU model they started with. The failover
  needs host RAM for a second copy of the weights, about **1.1 GB for the 86M** (on top of the
  `CLASSIFIER_RESIDENT_DELTA_BYTES_BY_MODEL` advisory in `pipeline/extraction_limits.py`, which
  sizes the CPU-resident model only). If that copy cannot be built, the request takes the `refuse`
  outcome (`promptguard_oom_refused reason=copy_failed`), the service is **not** marked failed
  over, and a later OOM tries again.
- Under `refuse`, the request gets `unavailable_result` for its tier and the model stays on the
  GPU. `oom_refused` latches until a later GPU classification succeeds.

**Security note for `refuse`.** A refused request on a fail-open tier (VERIFIED, or any tier when
`promptguard_fail_closed` is false) is served `unavailable_allowed`, which is **unscanned**. Pair
`refuse` deployments with `promptguard_fail_closed` and keep `max_promptguard_chunks` non-zero
(default 64) so an attacker cannot cheaply craft pages that induce the OOM. An OOM-refused body is
never written to the content cache.

On `cuda` the model is loaded at full fp32 (`fp32_precision = "ieee"`, or `allow_tf32 = False`
on older torch) and moved with `.to("cuda")`. A failed move is recovered to CPU before anything
else; under `cpu` fallback the classifier then runs on CPU, marked failed over
(`promptguard_device_failover reason=unavailable|oom|load_error`), and under `refuse` the load
returns False (`promptguard_device_load_failed reason=...`), which is degraded
`promptguard_unavailable`. Weight acquisition retries on its existing schedule, so a transient
GPU fault self-heals under `refuse`. If the recovery itself fails, CUDA is latched unusable for
the process: `refuse` keeps failing, `cpu` loads on CPU as `load_error` on the next attempt.

#### Which device settings key what

| Setting | Sanitizer-revision input | Content-cache key input |
|---|---|---|
| `FORAGE_DEVICE=cuda` | **Yes** — hashes `device@cuda` after the model identity (`cpu`, unset and invalid hash nothing, so a CPU install's revision is unchanged) | Through the revision |
| The **active** device (`cpu` or `cuda`, or none without a loaded classifier) | No — a failover never changes `/health`'s `sanitizer_revision` | **Yes** — `cache_policy_fingerprint(active_device=...)`, independent of `classifier_loaded` |
| `FORAGE_DEVICE_FALLBACK` | No | No (its effect arrives as the active device) |
| `promptguard_cuda_batch_size` | No | No |

A GPU-scored verdict and a CPU-scored verdict therefore never share a key, even after a failover. A
request in flight when a failover lands is served scanned but not cached: the active device is re-read
at the cache write, and a difference from the one used for the key skips it (conservative, and rare).
Residual: batch size moves GPU scores only within parity tolerance, yet it is in neither key, so a
changed `promptguard_cuda_batch_size` keeps serving cached entries scored under the old value.

### Installing on a GPU host

The same image tag serves both device classes; the GPU is a Compose overlay, not a second image.

1. **Host requirements.** An NVIDIA driver **≥ 580** (the image's torch is built for CUDA 13.0,
   `cu130`), the [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html)
   configured for Docker, and Docker Compose **≥ 2.30**. amd64 only; arm64 images are CPU-only.
2. **Start with the overlay**, from `compose/`:

   ```bash
   docker compose -f minimal.yml -f gpu.yml up -d     # or: -f full.yml -f gpu.yml
   curl -s localhost:8020/health | jq '{status, degraded_reasons, promptguard_device, promptguard_requested_device}'
   ```

   `compose/gpu.yml` requests one `nvidia` GPU, sets `FORAGE_DEVICE=cuda` and
   `FORAGE_DEVICE_FALLBACK` (from `compose/.env` or your shell; default `cpu`), and raises the
   memory default. It pins no image and changes no port, so the loopback binding is unchanged.
   Set `FORAGE_DEVICE_FALLBACK=refuse` to make the service refuse to start without a usable GPU
   rather than run on CPU. See [Device selection](#device-selection) for the failover rules.
3. **A missing Toolkit fails at `compose up`**, with Docker's "could not select device driver
   `nvidia`" error, not as a degraded boot: the container is never created, so `/health` is not
   there to say so. Fix the host, not Forage's configuration.

What `/health` says (contract `1.5.0`):

| Situation | `promptguard_requested_device` | `promptguard_device` | `degraded_reasons` |
|---|---|---|---|
| CPU install (default) | `cpu` | `cpu` | none from the device |
| GPU in use | `cuda` | `cuda` | none from the device |
| No usable GPU at boot or load, fallback `cpu` | `cuda` | `cpu` | `promptguard_device_failover` |
| GPU out of memory at batch 1, fallback `cpu` | `cuda` | `cpu` | `promptguard_device_failover` |
| GPU out of memory at batch 1, fallback `refuse` | `cuda` | `cuda` | `promptguard_device_oom` until a later GPU classification succeeds |
| No usable GPU, fallback `refuse` | — | — | the service does not start (probe), or `promptguard_unavailable` (load failure) |

**GPU memory is not reserved.** The device request gives the container access to the card; it
does not set aside VRAM. The 86M model needs well under 1 GiB, but other processes can take the
rest, and the failover above is what happens when they do. To coexist with Ollama or another GPU
workload, leave headroom on the card (Ollama's `OLLAMA_KEEP_ALIVE` or a smaller loaded model
frees VRAM when idle), expect `promptguard_cuda_batch_size` to halve under pressure, and watch
`effective_batch_size` on `/metrics`.

**The GPU is a shared, non-isolated resource.** Forage's authentication is off by default, and a card
shared with other tenants offers no isolation between their workloads and this one. Do not run
the overlay on a multi-tenant host, and keep the `127.0.0.1` binding.

**Memory default is provisional.** The overlay sets `mem_limit: ${FORAGE_MEM_LIMIT:-3072m}`
because the CUDA context and libraries add host RSS beyond the CPU deployment's `1536m`. The
figure has not been measured on a GPU host yet; the GPU validation spec measures it and adjusts
the default. Set `FORAGE_MEM_LIMIT` to override it. Under fallback `cpu`, an OOM failover needs
about 1.1 GB more host RAM for a second copy of the weights (see below).

### Credential handling for `FORAGE_API_TOKEN`

`FORAGE_API_TOKEN` is read once during startup; changing it needs a restart.
Leading/trailing spaces, tabs and LF newlines are stripped; blank means absent, so
auth is off. Every remaining character must be printable ASCII without whitespace or
controls (including CR), and the value must be at least **32 UTF-8 bytes**. This is a
length floor, **not an entropy check**, so generate the value from a CSPRNG:

```bash
# From the repository root.
set +x
umask 077
touch compose/.env
chmod 600 compose/.env
printf 'FORAGE_API_TOKEN=%s\n' "$(head -c 32 /dev/urandom | base64)" >> compose/.env
```

Keep exactly one assignment. Both `compose/minimal.yml` and `compose/full.yml` pass it
through to Forage; for a direct container use `docker run --env-file compose/.env ...`.
Runtime environment only, **never a build argument**, never on a command line and never
in a log. Docker socket access can reveal container environment values. A malformed or
too-short value refuses boot with `ApiTokenConfigurationError`, after a WARNING
(`api_token_invalid` or `api_token_too_short`) that names the variable, never its value.

**Check that it took effect:** `/health` `auth_required` must be `true`. An image older
than contract `1.9.0` (image `1.4.0` and earlier; `1.5.0` and the `1.6.0` compose pin honour it) ignores
the variable and stays unauthenticated.

**Guarded routes.** When the token is set, `/metrics`, `/search`, `/retrieve`,
`/extract`, `/openapi.json`, `/docs`, `/redoc` and every other path answer 401 (with
`WWW-Authenticate: Bearer`) unless the request carries exactly one
`Authorization: Bearer <token>` header. `GET /health` is exempt, because the container
healthcheck sends no headers; its `auth_required` field says whether a token is in force.

**Anything that polls `/metrics` must send the token** — scrapers, monitoring jobs and
dashboards alike, or they get 401. `contract_smoke.py` reads it from `FORAGE_API_TOKEN`
in its own environment, and `--expect-auth` checks that the service enforces it.

**The private network stays the primary control.** The token is defence in depth: it is
one shared secret with no per-caller identity, and it travels in the clear over plain
HTTP. Setting it is no reason to publish port 8020 on an untrusted network.

### Credential handling for `FORAGE_CACHE_HMAC_KEY`

`FORAGE_CACHE_HMAC_KEY` is read once during startup. Leading/trailing spaces, tabs
and LF newlines are stripped; blank means absent. Every remaining character must
be printable ASCII without whitespace or controls (including CR), and the value
must be at least **32 UTF-8 bytes**. This is a length floor, **not an entropy
check**: a same-length passphrase passes the boot check but is not an acceptable
substitute. The value **must come from a CSPRNG**. Generate 32 random bytes and encode
them as 44 printable characters; Forage uses those characters as **UTF-8 bytes,
never base64-decoded**:

```bash
# From the repository root; first enable only, not a rotation command.
set +x
umask 077
touch compose/.env
chmod 600 compose/.env
printf 'FORAGE_CACHE_HMAC_KEY=%s\n' "$(head -c 32 /dev/urandom | base64)" >> compose/.env
```

The command writes directly into the gitignored runtime file without printing the key.
Keep exactly one assignment for this variable. `compose/full.yml` passes it to Forage
only; `compose/minimal.yml` deliberately does not. For a direct container use
`docker run --env-file compose/.env ...`. Runtime environment only, **never a build
argument**; no secret store is read at boot. Never paste the value into a command line,
print the env file, enable shell tracing around the recipe, or log the value.
Docker socket access can reveal container environment values even with an env file.

Startup refuses a malformed or too-short value with `CacheConfigurationError`,
even in memory mode. Read **stderr / `docker logs`** for the preceding WARNING
`cache_hmac_key_invalid` or `cache_hmac_key_too_short`; diagnostics name only the
variable, never its value. A keyless Valkey logs `cache_hmac_key_missing` once and
reports `status: degraded` with `cache_unauthenticated` on `/health` (still HTTP 200),
even when Valkey is reachable. Cached `/retrieve` content cannot be proven to be
Forage's own and is served without re-sanitization: on shared Valkey this is an
**open cache-poisoning path** until a key is set. Memory mode is
process-private and never signs: a configured key logs `cache_hmac_key_unused`
once, without adding a degraded reason. `/health.capabilities.cache_hmac_key`
is `1` only for a usable key on Valkey, absent otherwise; it says signing is
enabled, not that the cache is reachable or the key has adequate entropy.

**Rotate safely: stop every replica, change the key, start.** Generate a fresh CSPRNG
value with the recipe above, replacing the old assignment while every replica is
stopped, and distribute the same private env-file value to every replica sharing
Valkey before starting any. Use this stop-all procedure for first enable on an existing
fleet too. Do not use a rolling restart: replicas with different keys delete each
other's entries for as long as both run; a mixed keyed/keyless fleet does the same.
The key is read once at boot. Rotation invalidates every old signature; reads delete
those entries and refetch. There is no key id or narrower revocation.

**Read `cache.integrity_rejects` with the logs, not alone.** Upgrading to the 1.3.0
image changes `sanitizer_revision` and `cache_policy_fingerprint`, hence every cache
key: old bare JSON is orphaned, not rejected. Expect a cold cache, near-zero `unsigned`,
and no first-enable burst on that upgrade. Enabling or rotating just the key on an
existing 1.3.0 fleet does not change cache keys: expect a working-set-bounded burst of
`unsigned` on enable or `bad_mac` on rotation. A bound reduction can likewise produce
`oversize` against old larger writes; keep `cache.max_value_bytes` equal across replicas.
Forage's new over-bound writes increment `storage_oversize_skips`, not integrity rejects.

With a key set and no migration/rotation in flight, sustained `unsigned`, `bad_mac`
or `wrong_type` rejects are a security event: rotate safely, audit Valkey ACLs and
network placement, and identify foreign writers. The `cache_integrity_reject` reason
and `ret:<sha256>` digest are the discriminator; the digest is an opaque,
credential-free correlation handle, **not URL concealment** (a guessed URL is
confirmable). A flat counter is not evidence of an unpoisoned cache if the key may
be compromised: a forged envelope under the real key verifies and counts nothing.
See the [incident runbook](../kit_tools/docs/MONITORING.md#reading-cacheintegrity_rejects)
for all six reasons and the four residual risks in
[`kit_tools/arch/SECURITY.md`](../kit_tools/arch/SECURITY.md#cache-poisoning-and-signed-values).

### Credential handling for `VALKEY_URL`

`VALKEY_URL` is the one variable that routinely carries a secret
(`redis://:PASSWORD@host:6379/4`). Forage never logs it: `cache.py` maps every failure
to a closed reason vocabulary (`connect_failed` / `operation_failed` / `timeout`) and
never emits `str(exc)` or the URL itself, and the entrypoint prints nothing at all. A
test asserts this for both the cache-connect and service-startup paths.

Do your half:

- **Prefer an env file or a secret store.** `docker run --env-file ./forage.env …`,
  compose `env_file:`, a Kubernetes `Secret` projected as an env var, or your
  orchestrator's equivalent.
- **Avoid an inline `-e VALKEY_URL=redis://:hunter2@…` flag.** It lands in your shell
  history, in `ps` output, and in any process listing on the host.
- Remember that `docker inspect` shows a container's full environment to anyone who can
  reach the Docker socket, whichever method you used. Restrict socket access
  accordingly.
- Rotating the password means restarting the container — the URL is read once per start,
  when the cache backend is selected.

### Credential handling for `FORAGE_BRAVE_API_KEY`

`FORAGE_BRAVE_API_KEY` is another variable that carries a secret, and the generic
mechanics match `VALKEY_URL` above — that subsection is the fuller treatment; this one
spends its length on what is Brave-specific.

- **Runtime container environment only.** The key reaches Forage through the running
  container's environment and nowhere else; Forage reads no secret store at boot.
- **Never a build argument.** `Dockerfile` takes no build arguments at all (`CLAUDE.md`
  invariant 2), so a `--build-arg FORAGE_BRAVE_API_KEY=…` attempt is the exact leak shape
  the repo went private over: a build argument is recorded in the image's layer history,
  where `docker history --no-trunc` reads it straight back out of any registry the image
  reaches.
- **Supply it through `compose/.env` (git-ignored) or a secret store, never an inline `-e`
  flag** — the same shell-history and `ps` exposure as for `VALKEY_URL`, and `docker
  inspect` shows it to anyone who can reach the Docker socket either way.
- **Forage never logs the value, and `/health` shows presence only** — the
  `capabilities.brave_api_key` entry (ruling 15), never the key and never its validity.
- **Rotating the key is a restart.** It is read once, in the lifespan, so a new value
  takes effect only when the container starts again.
- **A leaked key is metered spend with no cap in Forage.** Brave bills per query with no
  free tier ($5/1,000), and Forage enforces no spend ceiling (see "Consequences you must
  design around" above) — whoever holds a leaked key spends on your account until you
  revoke it with Brave.

**Enablement is two variables.** `FORAGE_BRAVE_API_KEY` alone changes nothing about
`/search`: the default chain is `searxng`, so the key takes effect only once `brave` is
also named in `FORAGE_SEARCH_PROVIDERS` — `FORAGE_SEARCH_PROVIDERS=searxng,brave` plus
`FORAGE_BRAVE_API_KEY=example-not-a-real-key` in the same env file. No key configured
means **SearXNG-only**: fully supported, no error, no new required secret.

**Data flow.** Forage sends the caller's verbatim query text (truncated to
`search_brave_query_max_chars`), under the operator's account, to exactly one outbound
host, `api.search.brave.com` — a fixed constant endpoint with no operator override, so an
egress allowlist needs that host and no other for Brave traffic. What comes back is
chunks (`content_kind: "chunk"`) that enter the unchanged sanitization pipeline; nothing
paid is retained, and `/search` has never been cached (see "Consequences of memory mode"
above). The key-less floor adds no outbound destination beyond the self-hosted SearXNG
and its configured engines.

**Per-provider ToS — a constraint on consumers, not a Forage cache.** Forage persists no
search result from any provider; these terms govern what a downstream consumer of
`/search` may keep. SearXNG-served results carry no persistence restriction. Brave
forbids persisting or redistributing result payloads, so Forage's own telemetry stores
metadata only — never a result body (decision 6) — and a consumer that stores Brave-served
results is bound by Brave's terms, not Forage's.

**Presence, not validity.** `capabilities.brave_api_key` reports presence, not validity: a
rejected, expired or unentitled key never changes `/health` and surfaces only per request,
as a `brave: <failure_class>` entry drawn from the closed failure-class vocabulary
(`rate_limited`, `timeout`, `hard_error`, `auth`, `quota`). When every provider in the
chain failed, the entries appear in the 422 `search_unavailable` error's `reason`
(e.g. `searxng: rate_limited; brave: auth`); when a later provider served, they appear in
the successful response's `provider_errors`. Brave maps a `401`/`403` to `auth`, and maps
plan exhaustion to `rate_limited`, because Brave answers it with the same `429` as a
per-second limit; `quota` is a class in the vocabulary that Brave does not emit today. The
per-class diagnosis is in
[`kit_tools/docs/TROUBLESHOOTING.md`](../kit_tools/docs/TROUBLESHOOTING.md).

### Break-glass: the sanitization-advertisement override

`FORAGE_BREAK_GLASS_ADVERTISE_SANITIZATION` (or its deprecated alias
`POPPY_RETRIEVAL_LEGACY_CAPABILITY`) set to **exactly `1`** forces `GET /health` to
advertise `capabilities: {"search_sanitization": 1}` even when the PromptGuard
classifier is not loaded.

- **Exact-match semantics on both names.** Only the literal string `1` arms it. `true`,
  `TRUE`, `yes`, `on`, `0`, `11`, `" 1"`, and the empty string all leave it disarmed.
  There is deliberately no truthiness parsing — a typo must fail safe.
- **It fires a loud warning on every boot**, naming whichever variable actually armed
  it, so an operator reading the log knows which one to unset.
- **Only `capabilities.search_sanitization` lies.** `status`, `degraded_reasons`,
  `promptguard_loaded`, `search_providers`, `capabilities.brave_api_key`, and
  `capabilities.cache_hmac_key` all stay
  honest — a Forage running with the override still reports itself `degraded` with
  `promptguard_unavailable`.

> **Caveat — this is a break-glass switch, not a configuration option.**
>
> Its only legitimate use is a transition window: your consuming agent gates its
> web-search feature on Forage advertising `search_sanitization`, and you need that
> feature to keep working for a short period while the consumer-side gate catches up.
> While it is set, **your agent is being told a capability is available when the ML
> injection scan is not actually running**. That is precisely the silent-degradation
> failure the honest-health design exists to prevent (an earlier silent version of this
> failure went unnoticed for nine days in production).
>
> Set it knowingly, for a bounded window, with the boot warning visible in your logs,
> and unset it as soon as the consumer's own gate is deployed. Never bake it into a
> long-lived deployment.

### Build-time arguments

**There are none, and that is deliberate.** `Dockerfile` declares no `ARG`, so
`docker build .` takes nothing but the source tree; every setting Forage has arrives as a
runtime environment variable, from the tables above.

This replaced an `HF_TOKEN` build argument that pre-downloaded the gated
`meta-llama/Llama-Prompt-Guard-2-22M` weights into the image. A build argument is
recorded in the finished image's layer history, where `docker history --no-trunc` reads it
straight back out of any registry the image reaches — so an image built with a token was a
published token, and no amount of cleaning the filesystem changed that. The path was
removed in full (`forage-ci-and-image` US-003); `tests/test_dockerfile.py` and CI's
`secret-grep` job both fail if it comes back.

> **Consequence: every image ships without PromptGuard weights.** They are acquired at
> *run time* instead, into the `HF_HOME` volume — see the next section.

### Weights acquisition

`feature-forage-model-bootstrap` US-001/US-004. At start Forage checks the model cache
and, if it does not already hold the pinned weight set, fetches it — from Hugging Face
first, then from the OCI mirror. Three things about that are worth knowing before you
configure it:

- **The fetch never blocks the service.** Startup yields immediately and the download runs
  behind it, so `/health` answers throughout and a container healthcheck never sees a
  hung boot. While it runs, `/metrics`' `model.fetch_in_progress` is `true` — that is what
  distinguishes "downloading ~270 MiB" from "wedged", since `/health` reports `degraded`
  for both. `promptguard_loaded` flips to `true` in place when the load completes; no
  restart is involved.
- **Nothing unverified is ever loaded.** The download is checked against the committed
  `weights_manifest.json` — an exact file set with per-file sha256, safetensors only —
  before `from_pretrained` is allowed to open it. A set that fails is quarantined, not
  loaded.
- **Every credential is optional, and their absence is a supported mode.** The Hugging
  Face repository is gated and the mirror is private, so a source without its credential
  is *skipped*, not failed. Nothing else about the service changes: extraction, the
  structural scan and the URL audit all still work. Getting a token is
  `docs/weights.md`'s subject.

#### Two sources, in order

Hugging Face is tried first, then `FORAGE_WEIGHTS_MIRROR`. The mirror is the fallback and
not an alternative: it is a copy we refresh by hand at vendor cadence, so reaching for it
while the upstream answers would let a stale artifact quietly become the source of truth.
It is what keeps the service buildable when the gated repository is unavailable — an
outage, a revoked token, or a vendor decision.

Both sources land in the same place and pass the same gate. The mirrored artifact is
pulled with `oras` (shipped in the image), extracted into a staging directory under
`HF_HOME`, checked against `weights_manifest.json` **there**, and only then moved into the
cache the loader reads. Unverified bytes never enter it. The staging directory is removed
on every path, successful or not, along with `huggingface_hub`'s own `$HF_HOME/xet/`
chunk cache — on the reference 1 GB container those are the space the next fetch needs
(see [Sizing the container](#sizing-the-container)).

#### When neither source answers

Forage stays `degraded` with `promptguard_unavailable` and logs a single *terminal* ERROR naming both
sources and what each did — `weights_unavailable — … Attempts: huggingface=…, mirror=…` —
(a source that was genuinely reached and failed also logs its own leg-level diagnostic
first, so a real outage produces the terminal record plus one per failed attempt) —
and `/metrics`' `model.fetch_failures` moves. That is true of a container with no
credentials at all, which is the stock image's honest state: it is a supported mode, but
not a quiet one. The outcome codes are a closed set; `skipped_no_token` means no
credential was configured for that source, `misconfigured` means `FORAGE_WEIGHTS_MIRROR`
could not be used, and anything else means the source was reached and did not deliver.

#### Warm starts, and what makes the second boot fast

Once the volume holds a verified set at the pinned revision, start-up **verifies it and
loads it, and that is all** — no download, no `oras`, and no request to Hugging Face at
any point, so a warm start works on a container with no egress whatsoever. Measured on
the reference envelope (1 vCPU / 1 GB), configurable via `FORAGE_CPUS` /
`FORAGE_MEM_LIMIT`: **19 s cold, 9 s warm** — the warm figure taken with `--network none`.
These are weights-boot latencies, not classify latencies; see
[Sizing the container](#sizing-the-container) for the separate classify benchmark.

`FORAGE_MODEL_REVISION` must match the selected model's committed manifest entry,
including on a warm boot; a different shaped revision refuses before a snapshot
lookup. `HF_TOKEN` and `FORAGE_MIRROR_TOKEN` are never read for their purpose when
the cache already satisfies that pin. A re-vendored manifest and its matching
revision make the next start cold if that snapshot is not on the volume.

> **If you do not mount a volume at `HF_HOME`, the cache lives in the container's writable
> layer.** That works and is not an error — it just means every `docker run` is a cold
> boot and re-fetches ~270 MiB. The volume is named `forage-model-cache` by convention;
> `docs/weights.md` § "The model cache volume" is the canonical spelling and describes
> what is inside it.

#### When a source is only temporarily unavailable

A failed acquisition is not final. The service retries in the background — **30 s,
doubling to a 10-minute ceiling, with ±20% jitter** — until the classifier loads, so a
Hugging Face outage, a registry hiccup, or a gated-repo approval that arrives an hour
after the container started all converge **without a restart**. The schedule is fixed in
code rather than configurable: it bounds the load a fleet of sidecars puts on someone
else's registry, and that bound is worth more than the flexibility.

Two things follow for an operator:

- **`/metrics`' `model.retries_scheduled`** counts the retries armed so far. Combined with
  `fetch_in_progress` it separates the three states `/health` reports identically:
  `fetch_in_progress: true` is downloading, `retries_scheduled > 0` with
  `fetch_in_progress: false` is waiting for the next attempt, and both at zero on a
  degraded container means the first attempt has not finished yet. Each armed retry also
  logs a WARNING naming the delay.
- **A credential-less container keeps saying so.** It retries at the ceiling for as long
  as it runs, logging its terminal ERROR each time. That is deliberate — a service that
  has been missing a capability for six hours should still be saying so — and it is the
  same choice the Valkey reconnect makes.

#### Credentials in logs

Neither token is ever logged. Failures are reported through closed reason vocabularies —
`http_401`, `timeout`, `io_failed`, `fetch_failed` for the Hugging Face leg; an exit
status plus `pull_failed` / `timeout` / `oras_missing` and friends for the mirror — rather
than by interpolating an exception or a captured subprocess stream, for the same reason
`cache.py` never prints `VALKEY_URL`: `huggingface_hub`'s errors carry request context and
a registry can put anything it likes in an error body. `FORAGE_MIRROR_TOKEN` reaches
`oras` on stdin, never as an argument, because `ps` is world-readable. Supply both through
an env file or a secret store, exactly as for `VALKEY_URL` above.

Check it with `curl -s localhost:8020/health | jq .promptguard_loaded`, and treat
standard-tier content as unscanned while it reads `false`.

---

## Sizing the container

The host envelope is an operator choice, not a fixed box. These are starting
recommendations, not measured throughput guarantees. The reference envelope (1 vCPU /
1.5 GB for the default 86M; 1 GB suffices for the 22M opt-out) is configurable via
`FORAGE_CPUS` / `FORAGE_MEM_LIMIT`; the fragments' defaults are **no CPU limit**,
`1536m` (raised from `1024m` with the 86M default), threads `0` and classification
concurrency `1`, not the tuned first row below.

| Host envelope | FORAGE_CPUS | FORAGE_MEM_LIMIT | promptguard_threads | classification_concurrency | cache.max_bytes | `/extract` end-to-end latency, fresh container (one window / max budget) |
|---|---|---|---|---|---|---|
| 1 vCPU / 1.5 GB (reference envelope) | 1 | 1536m (`1024m` for the 22M) | 1 | 1 | 33554432 | measured at `1024m`: 86M **26.2 s / 1,316 s** (55 windows); 22M **13.1 s / 501 s** (40 windows) |
| 2 / 2 GB | 2 | 2048m | 2 | 1 | 67108864 | not measured |
| 4 / 4 GB | 4 | 4096m | 2 | 2 | 134217728 | not measured at this row's settings; at `--cpus 4`, `1024m`, default threads: 22M **3.1 s / 104 s**, 86M **6.4 s / 368 s** |

The latency column is **end-to-end `/extract` latency in a fresh container** (model load, fetch
and every stage), not the per-window classification cost; for that, see
[Measured per-window cost](#measured-per-window-cost) below.

Measured 2026-10-02 by `corpus-86m-enablement` US-003 on one host (AMD Ryzen Threadripper
2970WX, Docker 29.5.2, cgroup v2; image commit `43279910`, manifest revisions 22M
`11614a15…` / 86M `a8ded8e6…`), single request in flight, fresh container per input, through
`scripts/bench_promptguard.py`. `--cpus` pins the envelope, but **absolute latencies are
host-specific** — re-measure on your own hardware before sizing a deployment. No run was
OOM-killed; the 86M's highest `memory.peak` at `1024m` was 855 MB.

**The default 86M** needs the `1536m` Compose default — the memory rule below adds up to
~1,397 MiB for it at the shipped extraction and cache settings, even though the benchmark's
single-in-flight peak stayed under 1 GB. Its first boot acquires ~1.1 GB, and the Hugging Face
token must hold the gated-access grant for the 86M repository. **The 22M opt-out**
(`FORAGE_MODEL_ID=meta-llama/Llama-Prompt-Guard-2-22M`) classifies about twice as fast,
acquires ~270 MiB and fits `FORAGE_MEM_LIMIT=1024m`, at the cost of the stage-3 catch the
injection corpus measured (`docs/corpus.md` "Decision inputs").

See [Benchmarking the classifier](weights.md#benchmarking-the-classifier) for the
host-side service harness: each input uses a separate fresh service for process-cold
timing; measurements are **single-in-flight latency** and do not characterise
behaviour at `classification_concurrency > 1`.

The `4 / 4 GB` row's `cache.max_bytes` `134217728` sits **at**
`_MAX_CACHE_MAX_BYTES` (`cache.py`, 128 MiB): the column does not keep doubling with
the host, and the ceiling is not configurable. The search sanitization loop runs
once per served result; figures are comparable only at the same `num_results`
(1–20). Spec 7 must record the result count alongside any measured figure.

### Memory rule

`FORAGE_MEM_LIMIT ≥ PARENT_RESERVATION_BYTES + CLASSIFIER_RESIDENT_DELTA_BYTES_BY_MODEL[selected model] + classification_concurrency × CLASSIFIER_WORKING_SET + workers × extraction.child_address_space_bytes + (cache.max_bytes if the in-memory backend is selected, else cache.max_value_bytes)`,
where `workers = retrieve.fetch_concurrency + (extraction.extraction_concurrency if /extract is enabled, else 0)`.

These five terms count each reservation once. `PARENT_RESERVATION_BYTES` is the
named 512 MiB reservation in `pipeline/extraction_limits.py`: the parent with the
22M classifier resident and **no classification in flight**. The model's additional
resident memory is shared, not multiplied by concurrency:

| Selected model | Resident delta over 22M (`CLASSIFIER_RESIDENT_DELTA_BYTES_BY_MODEL`) | Per-classification working set |
|---|---|---|
| `meta-llama/Llama-Prompt-Guard-2-22M` (opt-out) | 0 MiB (baseline) | provisional 64 MiB |
| `meta-llama/Llama-Prompt-Guard-2-86M` (default) | 405 MiB (measured, `corpus-86m-enablement` US-003) | not measured — model-independent provisional constant |

`CLASSIFIER_WORKING_SET` is currently
`PROVISIONAL_CLASSIFIER_WORKING_SET_BYTES = 64 MiB`. It has **no measurement behind
it**: the residual `1024 − 512 − 384 − 32 = 96 MiB` leaves 64 MiB after reserving a
32 MiB margin. It is one model-independent constant, so the rule applies the
22M-derived working set to both models; measuring a per-model working set (the RSS delta
between classification concurrency 1 and 2) is a recorded follow-up (`roadmap/BACKLOG.md`).
The 86M's resident delta is measured: the larger of its process `VmRSS` differences over the
22M at the same settings, taken after load and after the benchmark's maximum-budget run
(404.3 MiB, rounded up). The idle, before-first-request difference is only ~115 MiB because
the weights are memory-mapped and page in on first use, so it would under-reserve.

The child term uses the **configured** `extraction.child_address_space_bytes`
(384 MiB shipped, 128–512 MiB allowed), never a fixed 384 MiB or a classifier
estimate. The cache term is `cache.max_bytes` under the in-memory backend, or
`cache.max_value_bytes` for **one in-flight read** under Valkey. `full.yml`'s Valkey
moves the cache's storage memory into its own container and leaves one read's worth
here. Concurrent reads and decoding copies need extra headroom: cache reads have
no concurrency bound. The worker term counts every route that can spawn the bounded
worker: `/retrieve`'s fetched PDFs and large HTML bodies always, and `/extract`'s uploads
only while its gate is open, because both can be resident at once. The advisory boot
rule is not a measured peak-RSS guarantee.

The worked reference row on `minimal.yml` with the default 86M is
`512 + 405 + 64 + 384 + 32 = 1,397 MiB` under `1536m`, a **139 MiB margin**; on
`full.yml` it is `512 + 405 + 64 + 384 + 4 = 1,369 MiB`, a 167 MiB margin. With the 22M
opt-out at `1024m` the rows are `512 + 0 + 64 + 384 + 32 = 992 MiB` (a 32 MiB margin) and
`964 MiB` (60 MiB): that ~128 MiB headroom holds the 32 MiB cache, the 64 MiB provisional
classifier working set and a 32 MiB margin; it is not all classifier working set.
**Opening `/extract` adds a second worker:** the default 86M on `minimal.yml` becomes
`512 + 405 + 64 + 2 × 384 + 32 = 1,781 MiB`, which **does not fit `1536m`** — raise
`FORAGE_MEM_LIMIT` to at least `1792m` (or run the 22M, `1,376 MiB`) before setting
`FORAGE_EXTRACT_ROUTE_ENABLED=1`.
Boot warns `envelope_memory_rule_unmet` when the cgroup limit is readable and strictly
below the rule; above it the failure is an OOM kill `/health` cannot report.
Here "above it" means allocations above the container limit, not a guarantee that
meeting the advisory rule prevents OOM. Equality and unreadable/unlimited cgroup
limits do not warn. If spec 7's measurement exceeds the available budget (a working
set above 96 MiB at the other reference defaults), **the shipped default does not
move**: the reference row's recommended `FORAGE_MEM_LIMIT` rises and 1 GiB hosts
get the WARNING.

**Under-sizing is a security decision.** Under spec 2 US-006, a classification wait
that outlives `promptguard_wait_seconds` is `unavailable_blocked` for fail-closed
requests and `unavailable_allowed` (served unscanned and marked) for fail-open ones;
an envelope that cannot keep the loop under the target is choosing between
availability and scanning for its fail-open callers. The latency targets are
observational, not deadlines; the wait budget is what selects that outcome.

### CPU rule and verification

**When `FORAGE_CPUS` is set to a non-zero value**, keep
`promptguard_threads × classification_concurrency ≤ FORAGE_CPUS`; with `FORAGE_CPUS`
unset or `0` the container sees every host core and the rule does not apply — size
`promptguard_threads` to the cores you actually intend Forage to use, since torch
cannot see a cgroup quota. With no variable set the fragment imposes no CPU limit
(Compose omits the key). Below 1 vCPU is unsupported.

Use **Docker Compose v2 (Compose Spec; verified v2.40.3)** for service-level `cpus`.
Set `FORAGE_CPUS` and `FORAGE_MEM_LIMIT` in `compose/.env` or the Compose invocation's
environment; they are substitution-only variables, **never read by Forage**.
`FORAGE_MEM_LIMIT` uses Docker byte-unit syntax; invalid syntax fails before boot.
Confirm `FORAGE_MEM_LIMIT` landed via `/metrics`
`extraction.cgroup_memory_max_bytes` (`retrieval_app._cgroup_memory_snapshot`;
`null` where cgroup v2 is unavailable).
Confirm the CPU quota with
`docker inspect -f '{{.HostConfig.NanoCpus}}' <container>` — there is no in-service
CPU-quota signal; auto-detection is deferred.

With `extraction.classification_concurrency` above one, model inference may run
in parallel. The classifier serializes each shared tokenizer operation (encoding,
decoding and per-chunk tensor construction, including backend configuration),
not inference: another request cannot enable truncation during the initial
full-document encode and silently leave a tail unscanned. This lock is separate
from `TOKENIZERS_PARALLELISM`, which controls the tokenizer's internal worker
pool, not concurrent callers. The default remains one classification permit.

### The egress proxy

The memory rule above is for the API container. The egress proxy (`compose/egress.yml`,
`python -m egress serve`) is a separate, much smaller process, and the overlay caps it at
`mem_limit: 256m` with `pids_limit: 256`. It loads no model and no torch.

**Measured idle resident set: 21.2 MiB** (21,696 KiB, best of 3; the three runs read 21,712, 33,040
and 21,696 KiB). Measured 2026-12-31 on one host: an Apple M3 Pro, macOS 26.5.1 (arm64), Python 3.12.12,
run through `uv run` from a checkout at this story's commit. Each run started the proxy, let it idle
with **no sessions registered and no connections open**, and read the resident set after 30 seconds:

```bash
d=$(mktemp -d /tmp/egm.XXXX); mkdir "$d"/p "$d"/r "$d"/a "$d"/k
uv run python -m egress keygen --out "$d/k/registry.key"
# overlay: egress.socket_path=$d/p/proxy.sock, background_socket_path=$d/p/background.sock,
#          registry_socket_path=$d/r/registry.sock, admin_socket_path=$d/a/admin.sock,
#          registry_key_file=$d/k/registry.key   (every path under 104 bytes)
FORAGE_CONFIG_OVERLAY="$d/overlay.yaml" uv run python -m egress serve &
sleep 30; ps -o rss= -p "$(pgrep -f 'python -m egress serve')"   # KiB; uv execs, so this is the proxy
```

The four directories are separate on purpose: the proxy refuses to boot when the registry or admin
socket shares a directory with another egress socket.

**What this is, and is not.** It is the proxy *process's* RSS on a macOS laptop, not a container
measurement: it excludes the container's page cache and `tmpfs`, differs from a Linux cgroup's
accounting, and says nothing about load, because no session, tunnel or pooled buffer existed. Against
`mem_limit: 256m` it leaves about 235 MiB of headroom when idle (the idle process uses roughly 8% of
the limit), so the statement is **indicative**: the cap is not derived from a measurement under traffic. Per-connection cost is bounded by the
proxy's own limits (`egress.max_connections: 256` and the other `egress:` bounds in `config.yaml`), but the resident set with many live tunnels is unmeasured. Re-measure in the container
(`docker stats`, or `/sys/fs/cgroup/memory.peak`) before lowering the cap.

### Delivering `config.yaml` through the fragments

**Recommended: a one-key overlay.** Set `FORAGE_CONFIG_OVERLAY` to a small YAML file that holds
only the keys you change. Forage merges it over the baked `/app/config.yaml`, so every other
tuned value, security bounds included, stays at the shipped setting and follows each upgrade.
`Dockerfile` bakes `config.yaml` and Forage's only shipped volume is `forage-model-cache`, so the
overlay needs a bind mount, **read-only** (`:ro`). Add the mount and the variable to the existing
service, retaining the model volume (from `compose/`):

```yaml
# overlay.yaml — only the keys you change
promptguard_threads: 2
cache:
  max_bytes: 67108864
```

```yaml
services:
  forage:
    volumes:
      - forage-model-cache:/app/model-cache
      - ./overlay.yaml:/app/overlay.yaml:ro
    environment:
      - FORAGE_CONFIG_OVERLAY=/app/overlay.yaml
```

The host path must already exist as a **file** (a missing short-syntax bind source mounts a
*directory*, which refuses boot as `overlay_missing`). Both fragments carry this recipe as a
commented block. `compose/gpu.yml` is itself an overlay merged onto those two fragments and carries
no recipe: put the mount and variable in `minimal.yml` or `full.yml`'s `forage` service.

Rules, all enforced at boot:

- **Blocks merge.** `cache:`, `extraction:` and `retrieve:` merge leaf by leaf: an overlay with
  `cache: {max_bytes: …}` leaves every other `cache` key alone.
- **Lists replace, never append.** A list in the overlay replaces the base list outright.
  `news_domains` and `user_agents` are non-empty in the shipped file, so an overlay that sets
  either must carry the **complete** list.
- **Other values replace** the base value outright.
- **Null is refused.** `key:` with no value, or `~`/`null`, for a key or as a list item is
  `overlay_null_value`. An overlay cannot unset a key; set the value you want.
- **Shape is checked.** A block key (`cache`, `extraction`, `retrieve`) must hold a mapping; any
  other key must not hold a mapping; a key whose base value is a list must be given a list, and a
  key whose base value is a scalar must not be given one. A mismatch is `overlay_shape_mismatch`.
  Value *types and ranges* are not checked here — the existing readers own them.
- **Dotted keys are names, not syntax.** Write the nested form; `cache.max_bytes` is **not**
  accepted as a top-level overlay key. Dotted names appear in the `config_overlay_applied` line
  and in refusals. Anything that is not a known key, at the top level or one level inside a block,
  is `overlay_unknown_key` — unlike the base file, where
  [unknown keys are ignored](#configyaml) with a WARNING. The refusal echoes the key only when it
  is a plain lower-case name; anything else is reported as `<unprintable key>`.
- **YAML aliases, merge keys and duplicate keys are refused** (`overlay_unreadable`), as are
  files over **1 MiB** (1,048,576 bytes), non-UTF-8 text and invalid YAML. A missing path or a
  non-regular file is `overlay_missing`; an I/O or permission error is `overlay_unreadable`; a
  document that is not a mapping is `overlay_not_mapping`.
- **Precedence** for `extract_route_enabled`, the one key with its own variable:
  `FORAGE_EXTRACT_ROUTE_ENABLED`, then the overlay, then the base file, then the code default.

An overlay may loosen a security-relevant key as well as tighten it. That is allowed because the
operator wrote it, and it is never silent: `config_overlay_applied` names every dotted key it
set, at WARNING, on every boot. The line never carries the path or a value.

**Check the boot log after adding an overlay value a reader can fall back on.** The overlay
validates names, nulls and shapes only. The readers that warn and fall back with
`config_invalid_value` — `promptguard_threshold`, `policy_domain_entries_max_bytes`, and entries
in `seed_blocklist` / `news_domains` — do exactly the same for an overlay value: the value is
ignored behind a WARNING and the boot continues on the default.

**Full replacement.** To replace the file instead, copy the running image's, edit the copy and
mount it over `/app/config.yaml` (from `compose/`):

```bash
docker compose -f minimal.yml cp forage:/app/config.yaml ./config.yaml
# Use -f full.yml instead for that deployment.
```

```yaml
services:
  forage:
    volumes:
      - forage-model-cache:/app/model-cache
      - ./config.yaml:/app/config.yaml:ro
```

Edit keys **in that full copied file**, not by replacing it with this excerpt:

```yaml
# Excerpt only: these values show the tuned reference row, not a complete file.
promptguard_threshold: 0.85
promptguard_contiguity_windows: 0
promptguard_contiguity_threshold: 0.5
extract_route_enabled: false
seed_blocklist: []
promptguard_fail_closed_floor: true
# promptguard_threshold_ceiling is absent: it equals promptguard_threshold
promptguard_threads: 1
search_promptguard_latency_target_ms: 1000
search_first_token_target_ms: 5000
extraction:
  classification_concurrency: 1
  child_address_space_bytes: 402653184
cache:
  max_bytes: 33554432
```

**A full replacement replaces; an overlay merges.** `_load_config` replaces the baked file; it
does not merge missing keys back in (that is what `FORAGE_CONFIG_OVERLAY` is for). **For a full
mount, replace never merges.** A two-line file silently drops `user_agents` and `news_domains`
to their empty code defaults **and resets every omitted security-relevant key to
its code default**: `promptguard_threshold`, both contiguity keys, `extract_route_enabled` (unless
`FORAGE_EXTRACT_ROUTE_ENABLED` sets it — the one key with an environment override, so opening
`/extract` needs no copied file at all), `seed_blocklist`,
`promptguard_fail_closed_floor`, `promptguard_threshold_ceiling`, and the four
envelope keys — `promptguard_threads` (back to `0`: torch sizes to the host's cores
under a CPU quota, the 2026-09-12 incident), `extraction.classification_concurrency`
(back to `1`), `search_promptguard_latency_target_ms` (1000) and
`search_first_token_target_ms` (5000). Sandbox limits and classification budgets
also revert. An envelope reset to defaults on a tuned host pushes fail-open requests
toward `unavailable_allowed` under spec 2 US-006.

An operator who hardened one copy and later mounts a shorter one silently loses
the hardening, and **nothing but this warning protects the operator's own
baseline**. The shipped-equals-code-default test over
`SECURITY_RELEVANT_CONFIG_KEYS` proves only that a short file cannot loosen those
keys relative to the **shipped** file, not relative to your tuned file. As the
reference below says, **the shipped file is not always the code default**:
`user_agents` and `news_domains` deliberately differ.

The host path must already exist as a **file**: a missing short-syntax bind source
mounts a *directory*, and the container will not boot. Recreate the service after
editing (`docker compose -f minimal.yml up -d --force-recreate`, or `full.yml`).
For envelope tuning, pulling the updated fragments changes nothing until a variable
or key is set; the status-only liveness probe is the separately shipped visible
addition, not a readiness or classifier check.

## `config.yaml`

Loaded from the directory containing `retrieval_app.py` — inside the image that is
`/app/config.yaml`. Mount your own over it:

```bash
docker run --rm -p 127.0.0.1:8020:8020 \
  --env-file ./forage.env \
  -v "$PWD/config.yaml:/app/config.yaml:ro" \
  forage
```

If the file is missing, Forage logs a warning and every key below falls back to its code
default. The repository ships a working `config.yaml`; the "shipped" column records what
that file sets, which is not always the code default.

Unknown keys are ignored in this **base file** (the [overlay](#delivering-configyaml-through-the-fragments)
is stricter and refuses them), with one boot WARNING per key:
`config_unknown_key — key=<dotted.name>`. The message names only the key, never
its value. An unknown top-level block gets one warning, not one per child;
known blocks are checked one level deep. Correct the spelling and restart.
This is not value validation: an invalid known safety setting still refuses boot
through its reader's typed error (`ExtractionConfigurationError`,
`CacheConfigurationError`, or the corresponding retrieve/Brave error).
The warn-and-fall-back exceptions are `promptguard_threshold` (fetch routes use
0.85; `/extract` retains its raw-value guard), `policy_domain_entries_max_bytes`
(65536), and invalid entries in `seed_blocklist` / `news_domains` (dropped at boot).
Those emit `config_invalid_value`, not `config_unknown_key`.

### Top-level keys

| Key | Type | Code default | Shipped | Purpose |
|-----|------|--------------|---------|---------|
| `user_agents` | list of strings | `[]` | 5 desktop browser UAs | Pool rotated across outbound fetches. Empty means the fetcher's own built-in default is used. **Ignored when [`retrieve.fetch_transport`](#fetch-transport) is `impersonate`**, which sends the Chrome profile's own User-Agent. |
| `promptguard_threads` | integer, 0–16 | `0` | `0` | `0` leaves torch's and the tokenizer's defaults (every visible core) untouched. Set a positive count to the CPU quota the container actually runs under — `FORAGE_CPUS`, a Kubernetes limit, a host-level cgroup or an orchestrator's cap — because torch reads the host's core count, not the quota. At model load, sets torch's intra-op threads and disables the tokenizer pool with `TOKENIZERS_PARALLELISM=false`, overriding the operator's environment value. Read at boot by `promptguard_threads_from_config`; invalid values (including booleans) refuse boot with `PromptGuardThreadsConfigurationError`. Apply failures warn `promptguard_threads_apply_failed` without disabling the model. This is not a sanitizer-revision input, but latency can exhaust `promptguard_wait_seconds` and make a fail-open request serve unscanned content. |
| `promptguard_cuda_batch_size` | integer, 1–64 | `16` | `16` | Windows per forward pass when the classifier runs on `cuda`: a page's windows are tokenized in one call and scored in slices of this size. The CPU path ignores it and stays at one window per pass, byte-for-byte the previous scores. Read at boot by `promptguard_cuda_batch_size_from_config`; invalid values (including booleans) refuse boot with `PromptGuardCudaBatchSizeConfigurationError`. Set per classifier instance and reported as `effective_batch_size` in its device state. Not security-relevant and not a sanitizer-revision input; the chunk-budget refusal still fires before any inference. |
| `news_domains` | list of strings | `[]` | 6 leading-dot wire/major outlets | Domains whose cached entries expire after **at most 1 hour**. Bare entries match only the apex; a leading dot covers the apex and every subdomain. **Upgrade note:** your bare entries stay exact; add the dot for subdomains. The six shipped entries now have it (`.bbc.co.uk` covers `www.bbc.co.uk`). |
| `seed_blocklist` | list of strings | `[]` | `[]` | Deployment-wide denylist merged into both routes, `/retrieve` and `/search`, before caller `blocked_domains`; caller entries cannot evict it. **Upgrade note:** existing multi-label entries now cover subdomains; review apex entries before upgrading, because a multi-tenant apex removes every tenant. Single-label entries keep matching exactly as before. This list is policy, not a secret: observable through `/retrieve`'s refusal message and `/search`'s `blocked_url` counts. |
| `promptguard_threshold` | float | `0.85` | `0.85` | Max-score rule only: a score strictly above this marks content as injected; the server-side contiguity rule can block independently. `/retrieve` and `/search` use this boot-validated default when the request omits the field or sends `null`, then apply `min(value, promptguard_threshold_ceiling)`; an explicit request value is capped too. Numeric strings remain accepted. Invalid values (including YAML booleans, non-finite or out-of-range numbers) warn once with `config_invalid_value` and fall back to `0.85`, never refusing boot for this validation; `promptguard_threshold_resolved` logs the validated default once at INFO. `/extract` takes the same operator threshold through the resolver (it sends no request inputs, so there is no caller value to cap), so YAML `true` no longer disables max-score blocking there. A value that is not a number in `[0, 1]` (after `float()` conversion) still refuses every `/extract` request with its existing unsupported-format response, decided from a flag computed once at boot; the WARNING's wording (`/extract reads the raw value through its own guard`) is unchanged. The raw configured value still feeds `sanitizer_revision`; the resolved active threshold feeds `cache_policy_fingerprint`. **Upgrade note (1.3.0):** raising this key above `0.85` to quiet `/extract` false positives now **loosens** max-score blocking on `/retrieve` and `/search` unless `promptguard_threshold_ceiling` bounds it; a value below `0.85` **tightens** both. The old per-route config knob is gone (caller overrides remain), and the content cache re-keys. |
| `promptguard_contiguity_windows` | integer, 0 or 2–8 | `0` | `0` | Opt-in run rule on all three routes: `0` disables it; otherwise at least this many consecutive windows must score at or above the absolute contiguity threshold. `1`, booleans, non-integers and out-of-range values refuse boot with `PromptGuardConfigurationError`. Read once by `promptguard_settings_from_config`; restart to change it. Both contiguity keys enter `sanitizer_revision`, even when disabled. No per-request override. |
| `promptguard_contiguity_threshold` | float, 0.0–1.0 | `0.5` | `0.5` | Absolute server-side run threshold (`>=`), independent of the caller's max-score threshold. Both rules apply; raising the max threshold cannot override this one. Booleans, strings, non-finite and out-of-range values refuse boot with `PromptGuardConfigurationError`, even when the rule is off. See the opt-in recipe below. |
| `policy_domain_entries_max_bytes` | integer | `65536` (64 KiB) | `65536` | Raw UTF-8 bytes per caller domain list, including newline separators; range **4096–1048576** (4 KiB–1 MiB). Each `/retrieve` list and `/search`'s denylist has its own budget. An over-budget denylist is refused whole with 422 `content_too_large` on `/retrieve` or `search_unavailable` on `/search`, reason `policy_domain_list_too_large`; allowlists retain the in-budget prefix and count all remaining entries as drops. Invalid configuration logs `config_invalid_value — key=policy_domain_entries_max_bytes` and falls back to 65536, never refuses boot. Read once at startup; restart after changing it. |
| `extract_route_enabled` | boolean | `false` | `false` | Release gate for `POST /extract`. While `false` the route returns **404** `{"detail": "Not Found", "error": "route_disabled", "reason": …}` (the code since contract 1.6.0) and `/health` omits `capabilities.extract_route`. `FORAGE_EXTRACT_ROUTE_ENABLED` overrides it in either direction; a non-boolean value here refuses boot even under that override. Requires a restart to take effect. Remember only the optional `FORAGE_API_TOKEN` (off by default) guards it, and opening it adds a worker to the [memory rule](#memory-rule). |
| `search_promptguard_latency_target_ms` | integer, 100–60000 | `1000` | `1000` | Observational target for the per-result sanitization loop: structural scan, PromptGuard and any semaphore wait. A strictly greater duration increments `search.promptguard_latency_target_exceeded` once per request; `search.sanitization_latency_max_ms` records the per-process maximum even below target. Scales with `num_results` (1–20); compare only at the same `num_results`. Each result's title/snippet parse and raw-markup scans run in one worker-thread hop, so the duration — and therefore `search.promptguard_latency_target_exceeded` and `search.sanitization_latency_max_ms` — **includes thread-hop time**; `search.classification_wait_timeouts` counts only expired semaphore waits, but its per-request `promptguard_wait_seconds` deadline is wall-clock from before the result loop, so hop time spends that budget too. Not a deadline or sanitizer-revision input. Validated unconditionally at boot by `search_targets_from_config`; invalid values, including booleans, raise `SearchTargetsConfigurationError`. Restart after changes. |
| `search_first_token_target_ms` | integer, 100–120000 | `5000` | `5000` | **log-only today**: tunes the `search_promptguard_complete` log line; no counter compares it. Also appears on the overrun WARNING's `extra` dict; neither payload renders under default container logging. Not a deadline or sanitizer-revision input. The same unconditional boot reader refuses invalid values with `SearchTargetsConfigurationError`; restart after changes. |
| `search_brave_timeout_seconds` | float | `15.0` | `15.0` | Wall-clock budget for one Brave call — connect, headers and body together; a request on an N-provider chain can take the sum of the configured budgets. Out of range (1.0 to 60.0) or wrong-typed refuses boot. The caller's timeout must exceed the sum of the configured per-provider budgets — 25 s at the shipped defaults on a `searxng,brave` chain — plus parse, sanitization and classification time. Raise this budget for a slow Brave instance; for a slow SearXNG raise `search_searxng_timeout_seconds`. Defaults are unchanged but now bound the whole interaction, not each socket operation separately. |
| `search_brave_chunk_max_chars` | integer | `2000` | `2000` | Cap on each Brave result's extracted-chunk text before it reaches sanitization. Out of range (200 to 2000) or wrong-typed refuses boot. |
| `search_searxng_timeout_seconds` | float | `10.0` | `10.0` | Wall-clock budget for one SearXNG call — connect, headers and body together; a request on an N-provider chain can take the sum of the configured budgets. Validated unconditionally at boot; range 1.0 to 60.0, wrong-typed or out-of-range values raise `SearxngConfigurationError`. Raise `search_searxng_timeout_seconds` for a slow instance: four-engine fan-out waits for the slowest, and its latency distribution has not been measured. The unchanged default now bounds the whole interaction rather than each socket operation, so a previously working slow instance can time out and buy a paid call on `searxng,brave`; read `search.provider_timeouts`. |
| `search_searxng_query_max_chars` | integer | `400` | `400` | Cap on the outbound SearXNG query only; results reflect the first N characters; the echoed `query` is the caller's. Validated unconditionally at boot, even without SearXNG in the chain; range **50–400**, wrong-typed or out-of-range values raise `SearxngConfigurationError`. Restart after changing it. Truncation is **deliberately unobservable**: no response flag, counter or log (INFO is not rendered by default; a WARNING per request would be noise). To diagnose results that look truncated, compare the caller's query length with this cap. At 400 characters even four-byte UTF-8 needs at most 4,800 percent-encoded bytes, below the common 8 KB request-line limit; this is a guardrail, not routine truncation. |
| `search_brave_query_max_chars` | integer | `400` | `400` | Cap on the outbound query text sent to Brave. Out of range (50 to 400) or wrong-typed refuses boot. |
| `cache` | mapping | `{}` (all defaults) | all three keys at their defaults | Bounds for individual values on both backends and total in-memory content-cache storage — see below. |
| `extraction` | mapping | `{}` (all defaults) | all keys at their defaults | Resource limits for untrusted document extraction — see below. |
| `retrieve` | mapping | `{}` (all defaults) | all four keys at their defaults | Fetch-route admission and classification limits — see the `retrieve:` block below. |
| `mcp` | mapping | `{}` (gate closed, loopback hosts) | all three keys at their defaults | The optional MCP surface at `/mcp` — see [the `mcp:` block](#the-mcp-block). |
| `egress` | mapping | `{}` (refuse all) | proxy defaults | The egress proxy — see [the `egress:` block](#the-egress-block). |
| `policy` | mapping | `{}` (empty lists) | both lists empty | The operator's trusted and verified host lists — see the `policy:` block below. |
| `promptguard_fail_closed_floor` | boolean | `true` | `true` | Operator fail-closed floor on both fetch routes; see "Top-level PromptGuard policy keys" below. |
| `promptguard_threshold_ceiling` | float | `0.85` (absent) | absent | Operator threshold ceiling on both fetch routes; see "Top-level PromptGuard policy keys" below. The shipped files carry **no** key, so the operator policy's ceiling equals `promptguard_threshold` (0.85); an explicit value below the threshold refuses boot (`promptguard_threshold_ceiling: below_threshold`). |
| `promptguard_wait_seconds` | float | `90.0` | `90.0` | Classification-permit wait budget on both fetch routes; see "Top-level PromptGuard policy keys" below. |

Domain matching is directional: denylist `evil.com` blocks `evil.com` and
`www.evil.com`, never `notevil.com` or `evil.com.attacker.net`. Allowlist
`example.com` matches only itself; `.example.com` includes every subdomain.
IP literals match only themselves; single-label denylists are exact-only and
single-label allowlists are rejected. All entries use the same UTS-46 host
canonicaliser (case and one trailing dot normalised). Config lists are unbudgeted,
normalised at boot, and invalid entries produce one `config_invalid_value` WARNING
per list naming the dropped entries; misplaced credential/URL-shaped entries are redacted.
Non-string YAML members (including `null`, booleans, numbers and nested collections)
are dropped with the fixed `[non-string]` token, never their values; valid members
remain canonicalised in order. A non-list container (including a scalar string,
`null` or a mapping) publishes `[]` and warns once with
`dropped=1 entries=[invalid-container]`, without iterating or logging its contents.
Missing lists and empty lists are quiet. These fallbacks affect only `seed_blocklist`
and `news_domains`; malformed whole documents and other subsystem blocks retain
their existing startup refusal behavior. The loaded raw configuration is not mutated.

Request lists are normalised once in the `/retrieve` and `/search` handlers before pipeline entry.
`blocked_domains` is measured before **any** caller entry is canonicalised, then
normalised in full if in budget. `trusted_domains` and `verified_domains` consume
raw bytes in order before normalising each retained entry; the first entry that
exceeds the budget and every following entry are dropped. There is no entry-count
cap. The operator's canonical `seed_blocklist` is merged first and has no caller
budget, so caller entries can never evict it. Invalid entries and over-budget
allowlist drops increment `retrieve.policy_invalid_domain_entry` once per entry,
without logging or storing the offending value. `/search` counts invalid denylist
entries on `search.policy_invalid_domain_entry`; an oversized denylist on either
route is refused before normalisation, not partially enforced or counted as drops.

**This is an encode-work bound, not request-body admission.** FastAPI has already
parsed the entire JSON body into `list[str]` before the handler runs; neither
`/retrieve` nor `/search` has a request-body size limit here. Retain private-network
placement and enforce body-size limits at the caller-facing proxy as appropriate.

| Per-request allowlist | Consequence and caution |
|---|---|
| `trusted_domains` | A leading-dot entry skips injection classification for every host under the suffix. Never name a multi-tenant or registry-level apex (`.co.uk`, `.github.io`, `.s3.amazonaws.com`). `retrieve.policy_suffix_trusted_skip` counts wildcard-caused resolutions on uncached retrievals. |
| `verified_domains` | A leading-dot entry makes every host under the suffix degrade open when the classifier is unavailable, including under `promptguard_fail_closed_floor` and a load-triggered classification wait timeout. Never name a multi-tenant or registry-level apex (`.co.uk`, `.github.io`, `.s3.amazonaws.com`). The same `retrieve.policy_suffix_trusted_skip` counts these resolutions, even when classification is available. |

### Opting in to contiguity gating

The rule ships **off** pending false-positive and evasion measurements in
`epic-forage-injection-corpus`. To opt in, set these keys in the mounted
`config.yaml` and restart:

```yaml
promptguard_contiguity_windows: 2
promptguard_contiguity_threshold: 0.5
```

Stage 3 blocks if **either** `max_score > promptguard_threshold` or any run of
at least two scores is `>= 0.5`. The absolute server-side run threshold does
not track per-request max thresholds. A caller lowering the max threshold
below the run threshold gets the stricter of the two rules; raising it to
`1.0` still cannot bypass contiguity. This independent policy and its unmeasured
false-positive rate are why it ships off. `1` window is refused because it
would merely add a second, lower max rule rather than test adjacency.

The rule applies to `/retrieve`, both upload pipeline entry points behind
`/extract`, and `/search`. Search coverage is **content-dependent**: the same
maximum-length title/URL/snippet input can occupy one tokenizer window or
several. One window cannot trigger a rule requiring two. Hermetic fixture
tokenizer tests pin both shapes; production-tokenizer counts and performance
are measured only at the US-004 owner gate, not inferred from character length.
Trusted-tier skips and unavailable-model policy remain unchanged.

Two residuals need measurement before changing the default: injection fragments
separated by a benign roughly 448-token window can still evade both rules;
conversely, sustained mid-band text in an attacker-controlled comment/review can
aim to block the whole page or omit its result. Adjacent windows share 64 tokens,
so their scores are correlated, not independent evidence.

`/metrics` is the aggregate signal: `promptguard_contiguity_detections` in
`retrieve`, `search` and `extraction` counts both contiguity-only and both-rule
verdicts (search counts results, not requests). The per-event signal is WARNING
`promptguard_contiguity_verdict — run=<n> windows=<m>`: longest qualifying run
and total windows only, never scores or text. Quarantine still exposes only
the existing diagnostic label in `injection_spans`; no new omission reason
or block-reason key is introduced.

### The `cache:` block

Bounds for individual cache values on both backends and for `InMemoryStorage`, the
bounded in-process storage selected by an unset `VALKEY_URL` (see "Cache backend
selection" above). They are validated at startup regardless of which storage
is active, so an invalid known value refuses boot rather than silently widening a
memory bound. A misspelled key instead warns and is ignored.

The reference budget uses `mem_limit: ${FORAGE_MEM_LIMIT:-1536m}` (default `1536m`): 512 MiB
for the parent FastAPI + torch + PromptGuard process, plus the default 86M's 405 MiB resident
delta, and 384 MiB for the spawned extraction worker leave roughly 235 MiB (with the 22M
opt-out at `1024m`, roughly 128 MiB). The 32 MiB cache spends a quarter of it;
64 MiB is the provisional classifier working set and 32 MiB is margin. See
[Sizing the container](#sizing-the-container) before changing any operand.

| Key | Default | Allowed range | Purpose |
|-----|---------|---------------|---------|
| `max_entries` | `256` | 1 – 4096 | Maximum cached responses held in memory. Beyond it, entries are evicted — already-expired ones first, then least-recently-used. |
| `max_bytes` | `33554432` (32 MiB) | 1 MiB – 128 MiB | Maximum total serialised bytes held in memory, accounted exactly (values are stored as the same JSON bytes Valkey would hold). A single response larger than this bound is never cached: it is served uncached and counted in `/metrics` as `cache.storage_oversize_skips`. |
| `max_value_bytes` | `4194304` (4 MiB) | 512 KiB – 8 MiB | Per-value UTF-8 byte bound on both backends, including a signed envelope's **68-byte** prefix. The default leaves headroom above `MAX_EXTRACTED_OUTPUT_BYTES` (2 MiB) for JSON escaping and metadata; unusually inflated serialization can still be served uncached. Over-bound writes delete the superseded entry and increment `cache.storage_oversize_skips`, never `integrity_rejects`. Valkey reads use one atomic `GETRANGE key 0 max_value_bytes` (at most bound + 1 bytes). If `cache.max_value_bytes > cache.max_bytes`, boot **warns**, not refuses: `cache_bounds_inverted` says memory storage applies `cache.max_bytes`. Peak cache-read allocation scales as `max_value_bytes × in-flight /retrieve requests` (plus decoding/verification copies); cache reads sit under **no concurrency bound**. See [Sizing the container](#sizing-the-container), which includes `+ cache.max_value_bytes` for one in-flight Valkey read. **Every replica sharing Valkey must use the same bound**, just as signed writers must use the same key: the cache block is not a cache-key input. Lowering the bound causes a bounded burst of `oversize` rejects against Forage's own larger past writes, a tuning consequence rather than proof of tampering. |

The cache serves `POST /retrieve` only — `/search` has never been cached. Memory
storage is per-process (one uvicorn worker, nothing persisted across a restart);
Valkey can be shared.

Two layers of counter appear in `/metrics` and are not duplicates of each other:
`retrieve.cache_hits` / `cache_misses` count **request** outcomes, while
`cache.storage_hits` / `storage_misses` / `storage_evictions` /
`storage_oversize_skips` count cache/storage operations. `storage_evictions` stays
memory-only; `storage_oversize_skips` counts Forage's own write-side refusals at
`cache.max_value_bytes` on either backend and at `cache.max_bytes` in memory.
`cache.integrity_rejects` counts rejected reads, with six log reasons: `unsigned`,
`bad_mac`, `malformed_envelope`, `oversize`, `unexpected_envelope`, `wrong_type`.
Empty reads are ordinary misses, never tampering signals. Valkey's oversize and
wrong-type rejects move neither storage hits nor misses; later envelope rejects
leave the storage's existing count alone.

### The `extraction:` block

Every value is validated at startup. A non-integer, a boolean, or an out-of-range value
raises `ExtractionConfigurationError` and the service refuses to start — these are
safety limits. A misspelled key instead warns and is ignored.

Shipped values equal the maxima except three keys that may be raised:
`classification_concurrency` (1–8, under the memory rule), `child_address_space_bytes`
(128–512 MiB — a sandbox limit: raising it widens the untrusted-PDF child's `RLIMIT_AS`)
and `admission_queue_depth` (0–4).

| Key | Default | Allowed range | Purpose |
|-----|---------|---------------|---------|
| `max_input_bytes` | `52428800` (50 MiB) | 1 MiB – 50 MiB | Hard ceiling on an uploaded document. Enforced by streaming byte count, not by `Content-Length`. |
| `max_pages` | `500` | 1 – 500 | Maximum PDF pages parsed before the extraction is abandoned. |
| `child_cpu_seconds` | `20` | 1 – 20 | CPU-time rlimit on the spawned pypdf worker process. |
| `child_address_space_bytes` | `402653184` (384 MiB) | 128 MiB – 512 MiB | Address-space rlimit on that worker, raisable above shipped. The reference parent reservation is 512 MiB; see [Sizing the container](#sizing-the-container) for the full rule before widening this sandbox. |
| `wall_clock_seconds` | `90` | 1 – 90 | Total wall-clock budget for one extraction, worker included. |
| `max_promptguard_chunks` | `64` | 1 – 64 | PromptGuard chunk budget for one document. Derives the classifiable character ceiling: `(512 − 64) × chunks × 4` = 114,688 characters at the default. Fetched PDFs run under `extraction.max_promptguard_chunks`; fetched HTML under `retrieve.max_promptguard_chunks` — a fetched PDF over this ceiling is refused 422 `content_too_large` / `promptguard_budget` (`hardening-retrieve-parity` US-003). |
| `extraction_concurrency` | `1` | 1 – 1 | Concurrent extractions. Pinned at 1 — the memory reservation above assumes exactly one worker. |
| `classification_concurrency` | `1` | 1 – 8 | Bounds the shared classification semaphore on `/extract`, `/retrieve` and `/search` (the fetch routes since `hardening-retrieve-parity` US-006). Memory rule: container limit ≥ `PARENT_RESERVATION_BYTES + CLASSIFIER_RESIDENT_DELTA_BYTES_BY_MODEL[model_id] + classification_concurrency × PROVISIONAL_CLASSIFIER_WORKING_SET_BYTES + extraction_concurrency × child_address_space_bytes + cache_term_bytes`; see [Sizing the container](#sizing-the-container). Exceeding available memory can cause an OOM kill, which `/health` cannot report; boot warns `envelope_memory_rule_unmet` when the cgroup limit is readable and below the rule. This is not a sanitizer-revision input, but latency can exhaust `promptguard_wait_seconds` and make a fail-open request serve unscanned content. |
| `admission_queue_depth` | `1` | 0 – 4 | Requests allowed to wait for the extraction slot. `0` means reject immediately with `busy` (HTTP 429) whenever the slot is taken. |
| `max_queued_upload_bytes` | `52428800` (50 MiB) | 0 – 50 MiB | Total bytes of queued uploads held in flight. `0` disables queuing of upload bodies. |

#### The HTML worker's envelope

`pipeline/html_subprocess.py` runs a fetched page's stage-1 work (`extract_html` plus the
inline-form and raw-markup scans) in the same rlimited worker the PDF path uses, under the
`extraction:` limits above (`child_cpu_seconds`, `child_address_space_bytes`,
`wall_clock_seconds`). `/retrieve` sends it every fetched HTML body above
`retrieve.html_worker_threshold_bytes` (see [The `retrieve:` block](#retrieve--fetch-route-limits));
this section records what the worker itself costs. Any failure — a limit kill, a deadline, a malformed or
forged frame, an oversize frame, a spawn error — is one `HTMLExtractionError`.

**Import CPU counts against `child_cpu_seconds`.** The child applies `RLIMIT_CPU` before it
imports its parsers, so the interpreter start and imports (about 0.33 s) are spent from the same
budget as the parse. `child_cpu_seconds: 1` therefore leaves about 0.67 s of parsing.

**Measured on Linux** (`docker run --cpus 1 -m 1536m`, python 3.12, aarch64, no rlimits applied
so the peak is observable; realistic pages built from `div`/`h2`/`p`/`a`/`em`/nested `ul`).
`VmPeak` is the child's peak *virtual* size — what `RLIMIT_AS` bounds — not its RSS. CPU is
user+system for the whole child including import:

| Body | Extracted chars | Child `VmPeak` | Child CPU | Under 384 MiB / 20 s |
|---|---|---|---|---|
| 0.5 MiB (524,361 B) | 249,140 | 143.3 MiB | 1.30 s | yes |
| 1 MiB (1,048,783 B) | 498,390 | 215.4 MiB | 2.50 s | yes |
| 2 MiB (2,097,364 B) | 996,765 | 361.9 MiB | 5.82 s | yes |
| 2.1 MiB (2,202,301 B) | 1,046,640 | 376.9 MiB | 6.00 s | yes |
| 2.2 MiB (2,306,975 B) | 1,096,390 | 388.2 MiB | 6.44 s | **no** (address space) |
| 4 MiB (4,194,515 B) | 1,993,802 | 642.9 MiB | 16.41 s | **no** (address space) |

**The largest realistic page that parses under 384 MiB / 20 s is about 2.1 MiB**
(2,202,301 bytes measured); memory binds first, at roughly 140 MiB of virtual size per MiB of
page. Raising `child_address_space_bytes` (up to 512 MiB) moves that to about 3 MiB; at 4 MiB
the CPU is already 16.4 s of the 20 s limit. Hostile shapes (deep, unclosed or
sibling-dense markup) cost more per byte than these pages and are cut off by the same limits.

**The frame cap.** The worker answers with one JSON frame carrying `raw_text` and `main_content`;
`MAX_HTML_FRAME_BYTES` (96 MiB) is both the cap on the whole frame and on every string field
(`title`, `author` and `date` are not capped by `extract_html`, so the frame cap bounds them).
A frame over the cap is refused, never truncated. Derivation, with
`retrieve.max_promptguard_chunks: 0` (the explicit opt-out; the default 64 would refuse such a body first) so both fields of a `DEFAULT_MAX_CONTENT_BYTES`
(10 MiB) body cross:

- Stage 1 does **not** strip C0 controls, and JSON escapes each as `\u00XX`: 6 bytes per source
  byte, the worst case. Anything else grows at most 3x (an invalid byte becomes U+FFFD). Both
  fields cross, so the unconstrained worst case is 2 x 6 x 10 MiB = 120 MiB; every
  non-control-character 10 MiB body is at most 60 MiB and fits.
- Parent peak RSS while receiving, decoding and validating a frame (fresh interpreter, 54.4 MiB
  baseline; macOS arm64, `ru_maxrss`): 120 MiB frame (budget off, worst case) peaks at 442.4 MiB,
  a 388.0 MiB increase — over 25% of 1536 MiB (384 MiB). A 96 MiB frame peaks at 390.8 MiB, a
  336.4 MiB increase, which fits. A 60 MiB frame of U+FFFD (the 3x case) peaks at 269.8 MiB. The
  64-chunk case (114,688 characters per field, worst-case controls, a 1.3 MiB frame) peaks at
  57.3 MiB, a 2.8 MiB increase.
- So the cap is 96 MiB, and the only bodies refused are ones that are mostly C0 control bytes
  (more than about 8 million of them) — those fail as an `HTMLExtractionError`.

<a id="html-worker-threshold"></a>

#### HTML worker threshold

`retrieve.html_worker_threshold_bytes` is calibrated on two axes, on the pinned hostile shapes
in `tests/stage1_shapes.py` (linear stage 1, GC off, median of 3, macOS arm64 dev machine, each
sample in a fresh process; parent peak-RSS delta is `ru_maxrss` after minus before the parse,
with the body and its decoded copy already held). The default is the largest power-of-two KiB at
which **both** hold: the worst shape parses in-thread in ≤ 2 s, and the parent's peak-RSS delta
is ≤ 25% of the 1536 MiB Compose default (384 MiB). Seconds / RSS delta in MiB:

| Shape | 256 KiB | **512 KiB (default)** | **1 MiB (maximum)** | 2 MiB |
|---|---|---|---|---|
| sibling-dense | 0.41 / 78 | 0.88 / 156 | 2.28 / 313 | 5.24 / 624 |
| deep span | 0.17 / 39 | 0.29 / 48 | 0.52 / 66 | 0.97 / 102 |
| attribute-heavy | 0.18 / 39 | 0.35 / 76 | 0.70 / 152 | 1.41 / 319 |
| unclosed span | 0.34 / 37 | 0.68 / 75 | 1.38 / 147 | 2.72 / 296 |
| deep span, hidden | 0.27 / 48 | 0.48 / 66 | 0.90 / 102 | 1.76 / 176 |
| unclosed span, hidden | 0.60 / 74 | **1.19 / 149** | **2.39 / 303** | 4.79 / 608 |

At the default the worst shape is unclosed-hidden at 1.19 s / 149 MiB. At 1 MiB it is
2.28–2.39 s and 303–313 MiB: the time limit is already exceeded, which is why 1 MiB is the
**maximum** and not a safe default, and why raising the key above 512 KiB weakens the bound.
The in-thread parse holds a thread (and the single admission slot) for those seconds and cannot
be cancelled or killed; the worker can. The key is not a cache-fingerprint or revision input,
because both paths return byte-identical results (pinned by a corpus comparison against `0`).
Per spawn, expect a few hundred milliseconds of launch plus about 0.33 s of import CPU, which is
why small pages stay in-thread: median HTML is tens of KiB, far under the default.

#### Advisory memory rule

The boot check reads cgroup v2 `memory.max`, not an environment-variable string.
`FORAGE_MEM_LIMIT` denotes the intended container ceiling in both fragments.
See [Sizing the container](#sizing-the-container) for the rule and worked rows.
Missing/unlimited cgroup values are supported and produce no warning.
A limit **strictly below** the sum warns once and still boots; equality is silent.
This is an advisory reservation, not a measured peak-RSS guarantee.
The WARNING includes `memory_max`, `required`,
`classification_concurrency`, `worker_count`, `extract_route_enabled`,
`child_address_space_bytes`, `model_id`, `parent_bytes`, `cache_backend` and
`cache_term_bytes`.

<a id="retrieve--fetch-route-limits"></a>

### The `retrieve:` block

The `/retrieve` counterpart to `extraction:`, read by
`pipeline/retrieve_limits.py` at boot: an out-of-range value refuses startup rather than
surfacing as a strange refusal on the first request.

Unlike `extraction:`, which is bounded *at* its defaults on every key but three because its
memory reservation assumes exactly one worker, three of these four keys are **raisable**.
They bound queued and classified text, which the 10 MB fetch cap already bounds per body.
`fetch_concurrency` is the exception and is pinned at `1` for the same worker reason
`extraction.extraction_concurrency` is: a fetched PDF spawns the same bounded child under
the same `child_address_space_bytes` rlimit, so N fetch slots would put N × 384 MiB of
worker address space in a 1 GiB container. The constraint is worker address space, not
fetched-body size — which means an HTML-only deployment, whose large pages (above
`html_worker_threshold_bytes`) spawn the same worker, is throttled to single flight by a
bound sized for PDFs. That is accepted; sizing
the envelope is covered in [Sizing the container](#sizing-the-container), without
widening these worker counts.

**Admission.** Since `hardening-retrieve-parity` US-002 the fetch and stage 1 run under a
second admission controller — the same class `/extract` uses, with its own counters. A
request takes a slot after the cache read (a cache hit never waits) and before the fetch, and
gives it back once stage 1 is done. When no slot is free it queues, holding **nothing** — it
has not fetched — behind a queue bounded in depth (`admission_queue_depth`) and in reserved
bytes (`max_queued_fetch_bytes`, one 10 MB fetch-cap reservation per queued request). Beyond
either bound it is refused at once: **422 `busy`, reason `admission_queue_full`**, counted
under `retrieve.busy_rejections` (every request that found no free slot, queued or refused,
counts under `retrieve.semaphore_saturation`). There is no timer on the queue wait; it is
bounded by construction. At the shipped defaults that means single flight, at most four
queued by depth and three by bytes — the byte bound binds first — so the fifth concurrent
`/retrieve` (one fetching, three queued) is refused.

**Worst-case queue latency** is a derived number, not a knob:
`admission_queue_depth / fetch_concurrency × max(fetch timeout 30 s, PDF worker wall clock)`
— at the defaults, 4 × 30 s = **120 s** before a queued request reaches the fetch, plus the
stage-1 time of the requests ahead of it. A request ahead of you may be a fetched PDF or a
large HTML page in the worker, so the wall-clock term is the worker's `wall_clock_seconds`
(90 s at the default), not only the fetch timeout: `max(fetch timeout, worker wall clock)`
applies to HTML above the threshold exactly as it does to PDFs. The in-thread path keeps
today's latency.

**Memory, honestly.** At most `fetch_concurrency` bodies are alive during fetch and stage 1;
a queued request holds nothing; the queue is bounded in depth and reserved bytes; a request
waiting on the classification permit holds only its extracted text, because the body and its
decoded copy are released with the slot. The stage-1 peak is
`fetch_concurrency × (10 MB body + its decoded str + the ExtractionResult's raw_text and
main_content)` — the body and its decoded copy are alive together while HTML extraction
runs, so an in-flight page costs three to five times the 10 MB body term, and the 10 MB cap
bounds the body term only. What is **not** bounded is the population of classification
waiters: `uvicorn` runs with no `--limit-concurrency` and both middlewares gate on `/extract`
alone, so admission bounds the *rate* through stage 1, not the number of requests past it.
At the default budget of 64 chunks each such waiter costs at most
`max_extracted_characters(64)` ≈ 115 KB of text for at most `promptguard_wait_seconds`, so
the waiter term is `arrival rate × promptguard_wait_seconds × ≤ 0.12 MB`. Under the `0`
opt-out a waiter's text is unbounded except by the 10 MB fetch cap. `--limit-concurrency` is the envelope
knob that bounds it, and the resource-envelope spec owns it.

**Disk.** An HTML body at or below `html_worker_threshold_bytes` writes nothing to disk: it
lives in memory, inside the slot, and nowhere else. A larger one is spooled like a PDF
(`0600`, `forage-retrieve-html-*`, the request URL in a small header rather than argv) and
unlinked after the worker is reaped, on every outcome — including cancellation. The PDF path (`hardening-retrieve-parity` US-003) spools the fetched
body to a `0600` `forage-retrieve-pdf-*` file in the process-private spool directory and parses
it in `/extract`'s spawned, rlimited worker, under `extraction.max_promptguard_chunks`
rather than this block's budget; the file is unlinked as soon as the worker returns, on
every outcome. See "The spool directory (`TMPDIR`)" above for the requirement, the footprint and
the spawn latency. Every fetched-PDF failure is a 422 — `extraction_failed` with reason
`pdf_encrypted`, `pdf_no_text`, `pdf_extraction_error` or `pdf_spool_error`, or
`content_too_large` / `promptguard_budget` over the ceiling — never a 500. Stage 1 runs on the default thread pool (`asyncio.to_thread`, shared
with stage 3's inference), which is uncancellable — the slot is what keeps hostile pages from
starving the classifier of threads. No wall clock is put on **in-thread** HTML extraction
(bodies at or below the threshold); the 30 s fetch timeout, the 10 MB cap and the threshold
bound its input. A larger body runs in the worker under `extraction.wall_clock_seconds`,
`child_cpu_seconds` and `child_address_space_bytes`, and a failure there is a 422
`extraction_failed` / `html_extraction_error` (a spool fault is `pdf_spool_error`, as for
PDFs) — never a 500.

There is **no environment-variable override for any key below except `fetch_transport`**
(`FORAGE_FETCH_TRANSPORT`, see [Fetch transport](#fetch-transport)). `config.yaml` is copied
into the image, so changing one in a deployed container means bind-mounting a replacement
file — the procedure the resource-envelope spec documents.

| Key | Default | Allowed range | Purpose |
|-----|---------|---------------|---------|
| `max_promptguard_chunks` | `64` | 0 – 1024 | PromptGuard chunk budget for one **fetched page**. Non-zero derives the classifiable character ceiling `(512 − 64) × chunks × 4` (114,688 at the default of 64); a page over it is refused 422 `content_too_large` with reason `promptguard_budget`. `0` is the explicit opt-out: **no pre-check** and no `max_chunks` handed to the classifier, the pre-1.4.0 behaviour. Default set to 64 in 1.4.0 (owner ruling 2026-10-07, measured; `256` had been announced) — `contract/GOVERNANCE.md` ruling (g). Every refusal on this budget (the character pre-check, a fetched PDF over the ceiling, and the classifier's own backstop) increments `retrieve.promptguard_budget_refusals` on `/metrics`; it stays `0` under the `0` opt-out. |
| `fetch_concurrency` | `1` | 1 – 1 | Admission slots: concurrent `/retrieve` fetch-and-stage-1 work. Fixed at one for the PDF worker budget above; widening remains deferred. |
| `admission_queue_depth` | `4` | 0 – 16 | Requests allowed to wait for the fetch slot, holding no body while they wait. Beyond it a request is refused 422 `busy` / `admission_queue_full` (`retrieve.busy_rejections`). `0` means refuse immediately whenever the slot is taken. Worst-case queue latency is `admission_queue_depth / fetch_concurrency × 30 s` — 120 s at the defaults. |
| `html_worker_threshold_bytes` | `524288` (512 KiB) | 0 – 1048576 (1 MiB) | Fetched HTML bodies **larger than** this many bytes (compared on the fetched byte length, before decoding) parse in the rlimited worker inside the admission slot; a body of exactly this size parses in-thread. `0` routes every body to the worker. A worker failure is 422 `extraction_failed` / `html_extraction_error`. **Security-relevant: raising it weakens the bound** — see [HTML worker threshold](#html-worker-threshold). Not a cache-fingerprint or `sanitizer_revision` input, because the served output is byte-identical on either path. |
| `fetch_transport` | `impersonate` | `httpx`, `impersonate` | The HTTP client that carries each pinned fetch hop. See [Fetch transport](#fetch-transport). Not a cache-key, `cache_policy_fingerprint` or `sanitizer_revision` input. |
| `max_queued_fetch_bytes` | `31457280` (30 MiB) | 10 MiB – 160 MiB | Bytes reserved for queued requests, one 10 MB fetch-cap reservation each — three at the default. A request whose reservation would exceed it is refused 422 `busy` / `admission_queue_full` (`retrieve.busy_rejections`). Deliberately **not** `admission_queue_depth × 10 MB`, so at the shipped defaults the byte bound binds before the depth bound and both are exercisable. |

#### Fetch transport

`retrieve.fetch_transport` chooses the HTTP client that carries each `/retrieve` fetch hop. The
rules (`validate_url` on every hop, DNS pinning to the validated IP, the redirect bound, the
`Content-Length` precheck, bounded decoding, the challenge signals) are the same under both.

- `httpx` — the opt-out. One `httpx.AsyncClient` per fetch, rotating `user_agents`.
- `impersonate` — the shipped value. `curl_cffi` with the `chrome` profile: Chrome's TLS and HTTP/2 fingerprint
  and its headers. **`user_agents` is ignored** under `impersonate`; a User-Agent that disagrees
  with the handshake is itself a bot signal. When the pool is non-empty, boot logs
  `fetch_transport_user_agents_ignored — count=<n>` at INFO.

**Precedence:** `FORAGE_FETCH_TRANSPORT`, then `retrieve.fetch_transport`, then `impersonate`. The
config value is validated even when the environment overrides it. Either value outside
`httpx` / `impersonate` refuses boot with `RetrieveConfigurationError` and a fixed message that
never echoes the value. Boot logs one line, `fetch_transport_resolved — transport=<name>
source=<env/config/default>`, naming the transport and the source only.

**Boot probe.** With `impersonate` resolved (the default), boot imports `curl_cffi` for real (which loads its
bundled native libcurl; package metadata alone would not prove that), checks that
`curl_cffi.__version__` looks like a version and is at or above the floor (`0.17.0`; a
pre-release counts as below its own release, so `0.17.0rc1` refuses while `0.18.0b1` passes,
and a `+local` label is ignored; `contract_smoke` applies the same rule), and constructs a session without making a request. Any
failure **refuses boot** with `FetchTransportConfigurationError` and a fixed message. There is
**no fallback to `httpx`**: a process runs exactly the transport it was asked for, proven
loadable, or does not start. To opt out without rebuilding, set `FORAGE_FETCH_TRANSPORT=httpx`.
The probe cannot prove the `chrome` profile alias exists — curl_cffi accepts an unknown profile
at construction and fails only at the first request — so CI's in-image transport smoke
proves that instead.

**CA store under `impersonate`.** TLS verification stays on, but against **curl_cffi's bundled
CA store**, not Debian's system store or certifi (which `httpx` uses). Under `impersonate`:

- `SSL_CERT_FILE` and `REQUESTS_CA_BUNDLE` are **ignored**;
- `CURL_CA_BUNDLE` is **honoured**, even though the transport sets `trust_env=False` (measured
  on curl_cffi 0.17).

So a private or corporate CA that works under `httpx` fails verification under `impersonate`
(a `fetch_error`). The remedy is `FORAGE_FETCH_TRANSPORT=httpx`, or `CURL_CA_BUNDLE` pointing at
a PEM bundle that contains the CA. Under `httpx`, nothing changes.

**Cache.** The transport is not a cache-key or `cache_policy_fingerprint` input. Web fidelity
caches only 2xx responses without challenge signals, so entries cached under `httpx` stay valid
and serve until their TTL after a switch.

### The `mcp:` block

The optional MCP surface at `/mcp`. It exists only when the gate is open and needs the `mcp`
extra. Every value is validated at startup, closed gate or not; a malformed value refuses boot
without echoing it. A misspelled key instead warns and is ignored. [`docs/mcp.md`](mcp.md) is the
operator page: enabling, the allowlist, the token and client setup.

| Key | Default | Allowed range | Purpose |
|-----|---------|---------------|---------|
| `enabled` | `false` | boolean | Release gate for `/mcp`. `FORAGE_MCP_ENABLED` overrides it in either direction; a non-boolean here refuses boot even under that override. |
| `allowed_hosts` | `127.0.0.1`, `127.0.0.1:*`, `localhost`, `localhost:*`, `[::1]`, `[::1]:*` | list of up to 64 strings, each up to 300 characters | `Host` header allowlist. An entry is `host`, `host:port` or `host:*` (port 1–65535), where `host` is a DNS name, an IPv4 literal or a bracketed IPv6 literal. Entries match only exactly or as `host:*`, so keep the bare forms for clients that send no port. `*`, `*.example`, schemes and paths are refused. Empty with the gate open refuses boot. |
| `allowed_origins` | `[]` | list of up to 64 strings, each up to 300 characters | `Origin` header allowlist: `http` or `https` `scheme://host`, `scheme://host:port` or `scheme://host:*`. Scheme wildcards and paths are refused. A request with no `Origin` header (every non-browser client) passes. |

### The `egress:` block

What the egress proxy may reach. This table is the canonical key reference; the operator guide is [`docs/egress.md`](egress.md) and does not repeat it. The proxy is a separate process; the API itself does not read
this block. Every key is a direct scalar or list leaf, so an overlay changes one at a time. A
missing, empty or unparsable `allowed_hosts` or `allowed_ports` does not stop the proxy: it boots,
refuses every destination and reports why. Any other malformed value (a bound outside its range, a socket path that is relative, too long or equal to the other), an unknown key under
`egress:`, or a bad `seed_blocklist` entry stops the proxy from booting.

| Key | Default | Allowed range | Purpose |
|-----|---------|---------------|---------|
| `allowed_hosts` | none (refuse all); ships `["*"]` | `["*"]` alone, or exact names, IP literals and `.suffix` entries within `policy_domain_entries_max_bytes` | Hosts the proxy may reach. A `.suffix` entry needs at least two labels. |
| `allowed_ports` | none (refuse all); ships `[80, 443]` | non-empty list of integers 1–65535 | Destination ports the proxy may reach. |
| `allow_private` | `true` | boolean | Permits RFC 1918, CGNAT `100.64.0.0/10`, `198.18.0.0/15`, IPv6 ULA `fc00::/7` and site-local `fec0::/10`. |
| `allow_loopback` | `false` | boolean | Permits `127.0.0.0/8` and `::1`. |
| `allow_link_local` | `false` | boolean | Permits `169.254.0.0/16` and `fe80::/10`. |
| `allow_metadata` | `false` | boolean | Permits the fixed cloud-metadata addresses and names. |
| `denied_hosts` | `[]` | list of names, IP literals and `.suffix` entries | Refused in addition to the top-level `seed_blocklist`. An entry covers its subdomains; a single-label entry matches only that name. |
| `dns_timeout_seconds` | `5` | number, 0.5–30 | Time allowed for one name lookup, queueing included. |
| `socket_path` | `/run/forage/egress/proxy.sock` | absolute path, under 104 encoded bytes, different from `background_socket_path` | The unix socket clients reach the proxy on. |
| `background_socket_path` | `/run/forage/egress/background.sock` | absolute path, under 104 encoded bytes, different from `socket_path` | The unix socket for background traffic, refused with `background`. |
| `max_request_line` | `8192` | integer bytes, 1024–65536 | Longest request line read before `request_too_large`. |
| `max_header_bytes` | `32768` | integer bytes, 4096–262144 | Largest request head, and trailer block, read. |
| `max_header_lines` | `100` | integer, 16–1000 | Most header lines in one request head. |
| `header_timeout` | `10` | integer seconds, 1–60 | Time allowed to read a whole request head. |
| `first_byte_timeout` | `10` | integer seconds, 1–60 | Time allowed to see the first TLS record of a `CONNECT` tunnel. |
| `connect_timeout` | `10` | integer seconds, 1–60 | Time allowed to open the upstream connection. |
| `idle_timeout` | `60` | integer seconds, 5–3600 | Time a tunnel may carry no byte in either direction. |
| `max_lifetime` | `600` | integer seconds, 10–86400 | Longest a tunnel may live. |
| `max_tunnel_bytes` | `67108864` | integer bytes, 1048576–4294967296 | Byte cap per direction of one tunnel. |
| `max_connections` | `256` | integer, 1–4096 | Authenticated connections served at once. |
| `max_pending` | `64` | integer, 1–1024 | Connections awaiting authentication, plus background ones. |
| `max_sessions` | `64` | integer, 1–1024 | Most live sessions the proxy holds. Closed sessions are remembered (4 × this many) so a stale credential is told apart from a never-issued one. |
| `max_lease_seconds` | `900` | integer seconds, 60–3600 | Longest lease one `register` or `renew` may ask for. The shortest is fixed at 30. |
| `max_connections_per_session` | `64` | integer, 1–4096 | Most connections one session may hold. Above `max_connections` it is clamped to it, not refused; `egress_started` then reports `session_cap=clamped`. |
| `registry_socket_path` | `/run/forage/egress-registry/registry.sock` | absolute path; not equal to, and not in the directory of, `socket_path` or `background_socket_path` | The unix socket sessions are registered on. |
| `registry_key_file` | `/run/forage/egress-key/registry.key` | absolute path | The file holding the registry's HMAC key. |
| `admin_socket_path` | `/run/forage/egress-admin/admin.sock` | absolute path under 104 encoded bytes, no control characters; not equal to any other egress socket, and in a directory no other egress socket uses | The unix socket the proxy serves `GET /status` on. Keep it out of the browser side's reach. |

### The `policy:` block

The operator's trust lists, read once at boot by `pipeline/policy_config.py` into the
`OperatorPolicy` that `pipeline/policy_core.resolve` narrows each request against. The
fail-closed floor, threshold and ceiling stay the top-level keys below; this block holds only
what is new. **A caller can never add to these lists**: a request's own `trusted_domains` /
`verified_domains` are compared against them and an entry the operator does not grant is
ignored and counted (the closed token `trusted_not_granted` / `verified_not_granted` in the
response's `ignored_policy_inputs`; an entry the operator grants produces nothing). The routes
resolve every request through it, and the shipped defaults enforce.

**Precedence: the operator sets policy, a caller may only narrow it.** Fail-closed is
`request or floor` (a caller can turn it on, never off); the threshold is
`min(requested or default, ceiling)` (a caller can lower it, never raise it above the
ceiling); trust tiers come only from the operator lists; a caller's `blocked_domains` add to
the seed blocklist and never remove from it. Each ignored widening is named in
`ignored_policy_inputs` (`fail_closed_floor`, `threshold_ceiling`, `trusted_not_granted`,
`verified_not_granted`).

**Shipped defaults enforce.** `promptguard_fail_closed_floor: true`;
`promptguard_threshold_ceiling` is **absent**, so it equals `promptguard_threshold` (0.85);
both trust lists are empty. Consequence: **an image run without model weights quarantines every
`/retrieve` and omits every `/search` result**, whatever the request asks (`/health` says why:
`promptguard_unavailable`). The opt-out is an overlay, not a request:

```yaml
# FORAGE_CONFIG_OVERLAY file
promptguard_fail_closed_floor: false
promptguard_threshold_ceiling: 1.0   # only if callers may raise the threshold
```

> **Warning: a wildcard entry trusts every tenant under it.** `.github.io`, `.pages.dev`,
> `.s3.amazonaws.com` and any other shared-hosting suffix are multi-tenant: a leading-dot
> entry in `trusted_domains` (PromptGuard skipped) or `verified_domains` (fail open when the
> classifier is unavailable) covers *every* host under it, including ones an attacker
> registers. Name exact hosts, or suffixes you alone control.

The lists are deployment-wide: they apply to every caller of this Forage, not per request or
per user. A single-user deployment's user is its operator and writes them into its own overlay.

Entries are hostnames, normalised like a request's (`.example.com` covers subdomains). Boot is
refused, naming the key and never the value, for a `policy` that is not a mapping, an unknown
`policy.*` leaf, an unknown `policy.routes.<route>.enforcement` value, a leaf that is not a list, an entry that is not a valid hostname, or a list over
`policy_domain_entries_max_bytes`. An entry the `seed_blocklist` also matches boots with a
`policy_trusted_also_blocked` WARNING: blocked wins at runtime. The block merges leaf by leaf
under `FORAGE_CONFIG_OVERLAY`.

| Key | Default | Allowed range | Purpose |
|-----|---------|---------------|---------|
| `trusted_domains` | `[]` | list of hostnames | Hosts whose content skips PromptGuard (trust tier `trusted`). Security-relevant: only the operator can grant it. |
| `verified_domains` | `[]` | list of hostnames | Hosts that fail open when the classifier is unavailable (trust tier `verified`). Security-relevant: only the operator can grant it. |
| `routes` | `{}` | mapping of `retrieve` / `search` / `extract` | Per-route settings. An unknown route or leaf refuses boot. Replaced whole under `FORAGE_CONFIG_OVERLAY`. |
| `routes.retrieve` | `{}` | mapping | `/retrieve`'s route settings. |
| `routes.retrieve.enforcement` | `enforce` | `enforce` \| `signals_only` | `/retrieve`'s enforcement mode. Operator-only: a request's `require_enforcement: true` narrows `signals_only` to `enforce` and nothing widens `enforce`; the effective mode is the response's `enforcement`. Any other value refuses boot (`unknown_value`). Security-relevant. |
| `routes.search` | `{}` | mapping | `/search`'s route settings. |
| `routes.search.enforcement` | `enforce` | `enforce` \| `signals_only` | `/search`'s enforcement mode. Operator-only: a request's `require_enforcement: true` narrows `signals_only` to `enforce` and nothing widens `enforce`; the effective mode is the response's `enforcement`. Any other value refuses boot (`unknown_value`). Security-relevant. |
| `routes.extract` | `{}` | mapping | `/extract`'s route settings. |
| `routes.extract.enforcement` | `enforce` | `enforce` \| `signals_only` | `/extract`'s enforcement mode. Operator-only: a request's `require_enforcement: true` narrows `signals_only` to `enforce` and nothing widens `enforce`; the effective mode is the response's `enforcement`. Any other value refuses boot (`unknown_value`). Security-relevant. |

#### Signals-only mode

`policy.routes.<route>.enforcement: signals_only` is an **operator-only, per-route** choice. The
default is `enforce` on every route, and an unknown value refuses boot. Under `signals_only` Forage
serves what `enforce` would have withheld, and says so:

- `/retrieve` and `/extract` serve a quarantined body in full with `quarantine_waived: true`,
  `injection_detected: true` and the label quarantine would have used in `injection_spans`. A waived
  body is never cached.
- `/search` keeps a result enforce would omit for a content reason (`structural_blocked`,
  `injection_detected`, `promptguard_unavailable`), marked `suspicious: true` with a `blocked_reason`,
  and counts them in `flagged_results` (never in `omitted_results`).

**Consumer warning.** `injection_detected: true` no longer means the body was withheld on a
signals-only route. A consumer that treats it as "content-free, safe to pass on" must read
`quarantine_waived` and `blocked_reason` first, or send `require_enforcement: true`, which narrows
a signals-only route back to `enforce` for that request and can never widen one.

**Unaffected.** Network controls (`blocked_url`, `invalid_url`, SSRF and private-address refusals,
the blocklist) and every other refusal (size, budget, content-type, fetch errors) behave as under
`enforce`. Operators can see the mode in `/health` `signals_only_routes` (empty by default; an
operator choice, not a `degraded_reasons` entry) and the served volume in `/metrics`
`policy.served_flagged.{retrieve,search,extract}`.

### Top-level PromptGuard policy keys

Read at boot by `retrieve_settings_from_config`, which owns the fetch-route policy.
A non-boolean floor or a non-numeric, non-finite or out-of-range ceiling refuses boot
with a closed-vocabulary `RetrieveConfigurationError`; values are never echoed.
Numeric bounds are checked before conversion to float, so even arbitrarily large
YAML integers receive the same range refusal; integer endpoints `0` and `1` are valid.
These are **config.yaml-only**, with no environment override. For a deployed container,
bind-mount a complete replacement over `/app/config.yaml` read-only and restart; start
from the shipped file, because replacement **never merges** and omitted security keys
reset to code defaults. The full Compose delivery procedure is tracked by
[resource-envelope spec 6 US-003](../kit_tools/specs/feature-hardening-resource-envelope.md#us-003-operator-documentation--the-sizing-section-and-the-by-value-sweeps);
it has not landed yet.

| Key | Default | Allowed range | Route | Purpose |
|-----|---------|---------------|-------|---------|
| `promptguard_fail_closed_floor` | `true` | `true` / `false` | `/retrieve` and `/search` | Effective flag is `request.promptguard_fail_closed or floor`: `true` blocks STANDARD/UNTRUSTED content when the classifier is absent or the classification wait expires, even if the caller requests fail-open. `false` imposes no floor (the opt-out). Every 200 reports `effective_promptguard_fail_closed`; trust-tier exemptions remain. Set through the deployed-container bind mount described above. |
| `promptguard_threshold_ceiling` | absent (= `promptguard_threshold`, 0.85) | 0.0 – 1.0 | `/retrieve` and `/search` | Effective threshold is `min(requested value or validated config default, ceiling)` where only null/omitted selects the default (zero remains zero). The default is resolved **before** capping. A lower ceiling blocks at a lower classifier score; `1.0` imposes no ceiling. Every 200 reports `effective_promptguard_threshold`, including retrieve cache hits. Set through the deployed-container bind mount described above. |
| `promptguard_wait_seconds` | `90.0` | 0.05 – 300.0 | **both fetch routes** (`/retrieve` and `/search`) | How long a request waits for a classification slot before giving up. A float, so sub-second values are expressible. On `/search` it is one budget for the whole request, not per result. `/extract` takes the same permit but waits without a deadline. |

The threshold ceiling applies to both fetch routes, including their configured default.
`/extract` stays permanently fail-closed and runs at the operator threshold; it carries no
effective field. These fields report **policy, not proof of scanning**. Trust tiers come only
from the operator's `policy:` lists: a request's `trusted_domains` / `verified_domains` grant
nothing, while an operator `trusted_domains` entry skips classification (`trusted_tier`) and an
operator `verified_domains` entry (VERIFIED) degrades open when the classifier is unavailable,
even under a true floor. Read
`promptguard_state` on `/retrieve` and omissions / `suspicious` /
`promptguard_unavailable` / `unscanned_results` on `/search`. Refusal 422 bodies carry
no policy fields. The handler resolves policy before caching and stamps after the
pipeline, so fingerprint inputs and reported values agree on hits and misses.

#### Sizing `promptguard_wait_seconds` against `retrieve.max_promptguard_chunks`

`extraction.classification_concurrency` defaults to one permit (configurable 1–8), and since
`hardening-retrieve-parity` US-006 all three classifying routes take it: `/retrieve` and
`/search` around their own stage 3, `/extract` around its own. So the wait one request
faces is the time the *other* routes hold the permit, and the rule is a single sentence:

> `promptguard_wait_seconds` must exceed the worst-case single permit hold, which is
> `retrieve.max_promptguard_chunks` × the per-window classify latency on the operator's
> CPU.

A wait timeout under ordinary mixed traffic therefore means the permit holder exceeded the
wait — not that the model is missing. The fix is to raise `promptguard_wait_seconds` or to
lower `retrieve.max_promptguard_chunks`, and lowering the budget is the better of the two:
it bounds the hold rather than waiting longer for an unbounded one.

#### Measured per-window cost

One window is one forward pass over 512 tokens (`MAX_SEQ_LEN`) at batch size 1: the
classifier loops over chunks and runs `model(**inputs)` once per chunk, so a permit hold is
`chunks × per-window latency`. Measured 2026-10-07 (`release-1-3-0` US-002) with a
**weights-free** harness: `DebertaV2ForSequenceClassification` built from a random-init
mDeBERTa-v3-base-shaped `DebertaV2Config` (the 86M's architecture; no network, no gated
download), 512 random token ids, warm, median of 20, torch 2.14 / transformers 5.16.

**Native x86 server (the reference for sizing).** Measured 2026-10-07 on an AMD Ryzen
Threadripper 2970WX (24 cores / 48 threads, Zen+, AVX2, 4 NUMA nodes of which two have no
local memory), Ubuntu, native Docker, the published `forage:1.2.2` image (torch 2.14 CPU,
MKL), same weights-free harness, batch 1 × 512 tokens, warm, median of 15. `--cpus N` with
`torch.set_num_threads(N)` unless noted.

| CPUs (threads) | 22M ms/window | 86M ms/window | 86M windows/s at best concurrency |
|---|---|---|---|
| 1 | 1,135 | 3,315 | 0.30 |
| 2 | 719 | 2,036 | 0.49 |
| 4 | 634 | 1,446 | 0.69 |
| 8 | 493 | 1,077 | 1.21 (`classification_concurrency` 4 × 2 threads) |
| 16 | 494 | 1,080 | 1.33 (4 × 4 threads) |
| 24 | 481 | 1,192 | 1.25 (3 × 8 threads) |
| 12, `--cpuset-cpus 0-11` (memory-bearing NUMA nodes only) | — | **861** | 1.13 |

What it shows:

- **Per-window latency stops improving at about 8 CPUs.** One 512-token window does not
  parallelise further. Cores beyond that buy only modest throughput through
  `classification_concurrency`, never a shorter permit hold.
- **The 22M is about 2.2× faster** at every size.
- **NUMA placement matters on multi-die CPUs.** Pinning to memory-bearing nodes with
  `cpuset` gained about 20% over a plain `--cpus` quota.
- **GPU.** See the measured service figures below. The shipped image carries CUDA torch on
  amd64 but defaults to `FORAGE_DEVICE=cpu`.
- This 2018 Zen+ part is about 3–4× slower per window than the Apple-silicon bare-host row
  below, partly because torch's MKL backend is weak on AMD. Newer x86 parts will land
  between the two.

**GPU, measured end to end (the reference for GPU sizing).** Measured 2026-10-09
(`gpu-validation` US-001) on the same server's RTX 4070 Ti (12 GB, driver 590), through the
running service with `scripts/bench_promptguard.py`: image `main@2c9b28f`, `FORAGE_DEVICE=cuda`,
batch 16, `--cpus 8`, warm, 20 runs per input, fresh container per input. Unlike the
weights-free CPU rows above, these are whole `/extract` requests, so they include extraction and
HTTP. The per-window costs are derived from the 1-window and budget-document runs:
`m50 = (p50 budget − p50 1w) / (windows − 1)` and `p = (p95 budget − p50 1w) / (windows − 1)`.

| Model | 1-window p50 / p95 | Budget document (windows) p50 / p95 | m50 per window | p (p95) per window | Projected 64-window p95 | VRAM peak |
|---|---|---|---|---|---|---|
| 86M | 61 / 83 ms | (55) 927 / 951 ms | 16.0 ms | 16.5 ms | 1.10 s | 2,879 MiB |
| 22M | 61 / 79 ms | (40) 404 / 420 ms | 8.8 ms | 9.2 ms | 0.64 s | 1,311 MiB |

- **About 65× the best CPU figure.** About 60 ms of each request is fixed overhead: fetch,
  extraction and HTTP, not inference.
- **VRAM.** The model holds about 1.1 GiB loaded (86M) and peaks near 2.9 GiB at batch 16. That
  figure holds only with the image's `PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True,…`.
  Without it, a varied workload grew the 86M's reservation past 4.2 GiB (`gpu-validation`
  US-002), so keep the image's value if you override the environment.
- **Host memory** stayed under 2.2 GiB of cgroup memory, so the GPU overlay's `3072m` default
  holds.
- **Accuracy.** Parity against the CPU cassettes found 0 verdict changes for both models at
  batch 16 and batch 1. The maximum window drift was 2.8e-5 (86M); see `docs/corpus.md`
  "Backend parity".

**Apple-silicon reference (development machine).**

| Environment | 1 CPU/thread | 4 CPUs/threads |
|---|---|---|
| Repo image, `docker run --cpus 1` / `--cpus 4` (Docker Desktop, arm64 Linux VM on an M-series Mac) | **2,989 ms** | **694 ms** |
| Same host, no container, `torch.set_num_threads(1)` / `(4)` | 283 ms | 189 ms |

Caveats. The container row is the figure to size against; the bare-host row is a **lower
bound** on hold time (no VM, a different torch build, no cgroup throttling). Random weights
have the same arithmetic cost as trained ones, but this is not a production x86 server: a
Linux host with native Docker will differ, and the 1-CPU container figure here is
likely pessimistic. Re-measure on your own hardware before trusting either row —
`scripts/bench_promptguard.py` is the end-to-end tool.

**Permit hold, in seconds, against `promptguard_wait_seconds` (90.0).** The permit is shared
by `/extract`, `/retrieve` and `/search` at `classification_concurrency: 1`, so a request
that arrives with *k* holders queued ahead waits about *k* × the hold. The fit is a
statement **per single holder** (k = 1); with more holders ahead, the budget that fits is
the wait ÷ k.

| Budget | Model, environment (native x86 unless noted) | Hold (k = 1) | k = 2 |
|---|---|---|---|
| 64 | 86M, 1 CPU | 212 s | 424 s |
| 64 | 86M, 4 CPUs | 93 s | 185 s |
| 64 | 86M, 8 CPUs (**recommended**) | 69 s | 138 s |
| 64 | 86M, 12 CPUs pinned to memory-bearing NUMA nodes | 55 s | 110 s |
| 64 | 22M, 4 CPUs | 41 s | 81 s |
| 64 | 22M, 8 CPUs | 32 s | 63 s |
| 64 | 86M, Docker Desktop container, 4 CPUs | 44 s | 89 s |
| 64 | 86M, GPU (RTX 4070 Ti, batch 16) | 1.1 s | 2.1 s |
| 64 | 22M, GPU (RTX 4070 Ti, batch 16) | 0.6 s | 1.2 s |
| 1,024 | 86M, GPU (RTX 4070 Ti, batch 16) | 16.9 s | 33.8 s |

**Recommended CPU envelope (since v1.4.0, prepared as v1.3.0).** 8 CPUs (`FORAGE_CPUS=8`, `promptguard_threads: 8`) with
the shipped pair `retrieve.max_promptguard_chunks: 64` and `promptguard_wait_seconds: 90.0`:
a worst-case 64-chunk page holds the 86M permit about 69 s, which fits the 90 s wait at
k = 1. On a multi-die CPU, pin the container to memory-bearing NUMA nodes (`cpuset`) for
another ~20%. Below 8 CPUs, or for k = 2 headroom, lower the budget to
`floor(wait / per-window latency)` for your host: at 90 s that is about **27** chunks at 1 CPU,
**62** at 4 CPUs and **83** at 8 CPUs for the 86M; **79**, **141** and **182** for the 22M.
Re-measure on your own hardware; per-window cost varies 3–4× across CPU generations.

**GPU envelope (measured, not the default).** On a GPU host, size the budget so a worst-case
page uses at most half of the wait:

`retrieve.max_promptguard_chunks = min(1024, floor(0.5 × promptguard_wait_seconds / p))`

`p` is the measured p95 per-window cost (in seconds), and the wait stays `90.0`:

- 86M: `min(1024, floor(0.5 × 90 / 0.0165))` = `min(1024, 2727)` = **1024**, for a hold of about
  16.9 s;
- 22M: `min(1024, floor(0.5 × 90 / 0.0092))` = `min(1024, 4891)` = **1024**, for a hold of about
  9.4 s.

The page character ceiling is derived from the budget (1,792 characters per chunk: 114,688 at
`64`, 1,835,008 at `1024`), so raising the budget also admits larger pages. At `1024` the worst
case is a full 1,024-window page, which holds the permit for the hold shown, within half the wait
as the formula intends. **The shipped defaults stay `64` and `90.0`.** They are sized for CPU
hosts, and the GPU values are an operator setting.

Raising the wait rather than lowering the budget trades queue latency for coverage: a
request may wait up to 90 s behind a large page, but pages up to the 114,688-character
ceiling are still classified rather than refused. The default was raised from 30.0 to 90.0
in v1.4.0 (prepared as v1.3.0) for exactly that reason (owner ruling, 2026-10-07).

**What a waiter gets when its wait expires.** Its stage 3 is not run. The request receives
`stage3_promptguard.unavailable_result`: with `promptguard_fail_closed` off it is
**`unavailable_allowed`** — served **unclassified**, verdict `SAFE`, penalty `-0.1`, skip
reason `model_unavailable`. With `promptguard_fail_closed` on, STANDARD and UNTRUSTED tiers
get `unavailable_blocked` (`INJECTION_DETECTED`, quarantined) instead; VERIFIED stays
`unavailable_allowed`. The log line is `classification_wait_timeout route=…`, and the counters
are `retrieve.classification_wait_timeouts` and `search.classification_wait_timeouts` on
`/metrics`. An `unavailable_allowed` body is never cached while the classifier is loaded.

One honest qualification: **if an operator sets `retrieve.max_promptguard_chunks` to `0`
the rule does not hold**, because there is no chunk budget to multiply — the worst-case hold
is bounded only by the 10 MB fetch cap, which is far more windows than any wait in range
covers.

**Known risk.** The shipped pair (`64` and `90.0`) bounds the hold, and fits the wait at
k = 1 only where the per-window cost is at most about 1.4 s: 8 or more native x86 CPUs for
the 86M, or 4 or more for the 22M. Below that, or with several large pages queued, the
budget exceeds the fitting one. The `0` opt-out removes the bound altogether. Any of these
lets a large fetched page time out other requests' waits, and fail-open those requests
serve unscanned. The signal is `retrieve.classification_wait_timeouts` and
`search.classification_wait_timeouts` rising while `/health` still reports
`promptguard_loaded: true`, which means contention, not a missing model. Watch both
counters after enabling `/retrieve` at volume; set `promptguard_fail_closed` if unscanned
service is unacceptable. GPU inference (`FORAGE_DEVICE=cuda`, see "Installing on a
GPU host") removes the hold almost entirely: a 64-chunk page holds the 86M permit about 1.1 s.

---

## SearXNG configuration

`searxng/config/` holds the settings for the companion SearXNG instance, not for Forage
itself. **You no longer mount it**: since `forage-ci-and-image` US-004 it is baked into
`ghcr.io/washingbearlabs/forage-searxng`, over a digest-pinned upstream base.
[`docs/searxng.md`](searxng.md) is the full reference — running it, the pin-bump cadence,
and what CI proves. The short version:

| File | Purpose |
|------|---------|
| `settings.yml` | Instance name, enabled engines and their timeouts, `search.formats` (**`json` is required** — Forage calls the JSON API), bind address and port. **No `secret_key`**: `SEARXNG_SECRET` is required at runtime and an unset one is a hard start failure. |
| `limiter.toml` | Bot-detection settings. **Hardened, not relaxed** — no wildcard pass list, no `trusted_proxies` additions, `link_token` off. |

| Variable | Required | What it does |
|---|---|---|
| `SEARXNG_SECRET` | **yes** | Signs the SearXNG HTML UI's session cookies. No default, no baked literal. |
| `SEARXNG_VALKEY_URL` | no | `valkey://host:6379/0`. The verified current name; `SEARXNG_REDIS_URL` still works but is deprecated upstream. |
| `SEARXNG_LIMITER` | no | `true` turns the rate limiter on. See the warning below. |

Three coupling points to keep in mind:

- Forage pins an explicit engine list on every query. It must stay in sync with the
  engines enabled in `settings.yml` — otherwise a query names an engine SearXNG does not
  have. `tests/test_searxng_docker.py` asserts the two sets are equal.
- The upstream base **is** digest-pinned now, so a `:latest` bump can no longer enable
  engines this configuration never vetted. The trade is that engine fixes no longer
  arrive on their own: see the pin-bump cadence in `docs/searxng.md`.
- **The limiter is off, deliberately.** Turning it on refuses Forage's own client: an
  httpx request is 429'd on the first call (no `Accept-Language` header) and even a
  browser-shaped client gets four `format!=html` requests per hour. `docs/searxng.md`
  carries the measurements and the opt-in for a deployment that needs one anyway.

---

## Verifying a running instance

```bash
# Read the BODY, not the status code — /health is always 200.
curl -s localhost:8020/health | jq
```

| Field | What it tells you |
|-------|-------------------|
| `status` | `healthy` or `degraded`. |
| `degraded_reasons` | `promptguard_unavailable` (no weights — the ML scan is not running), `cache_unavailable` (a *configured* Valkey is unreachable or its URL is unusable), `cache_unauthenticated` (Valkey signing is not enabled), `promptguard_device_failover` (`cuda` requested, classifier running on `cpu`; contract `1.5.0`), `promptguard_device_oom` (a GPU out-of-memory refusal is latched under `FORAGE_DEVICE_FALLBACK=refuse`; contract `1.5.0`), `egress_proxy_unavailable` (a configured egress proxy has no fresh status, including before its first poll; contract `1.11.0`), `egress_proxy_degraded` (its fresh status says degraded; contract `1.11.0`). Both cache reasons can coexist; memory mode reports neither. |
| `capabilities.cache_hmac_key` | Present as `1` only when a usable `FORAGE_CACHE_HMAC_KEY` was resolved at boot and the backend is Valkey. Independent of connectivity and the break-glass override; absent in memory mode. |
| `promptguard_loaded` | Always honest, even with the break-glass override set. |
| `promptguard_model` | The startup-selected model id, even when unloaded; a configuration echo, not readiness. |
| `promptguard_device` | The device the classifier runs on now (`cpu` or `cuda`); `null` until it is loaded, and `null` for a loaded classifier that reports no device state. Added in contract `1.5.0`. |
| `promptguard_requested_device` | The `FORAGE_DEVICE` this start resolved (`cpu` or `cuda`), always present. After a failover it is `cuda` while `promptguard_device` is `cpu`. Added in contract `1.5.0`. |
| `fetch_transport` | The fetch transport this start resolved and loaded, always present: `impersonate` or `httpx` today. An **open vocabulary**: read the values you know and tolerate the rest, so a future transport is an additive change. Added in contract `1.8.0`. |
| `fetch_impersonation_version` | curl_cffi's version, read at boot by the transport probe, when `fetch_transport` is `impersonate`; it identifies the bundled native stack (libcurl, BoringSSL, Brotli, zstd, nghttp2) for update tracking. `null` when the transport is `httpx`, and `null` in a lifespan-free app that never ran the probe. **A deliberate disclosure**, following `promptguard_model` and `sanitizer_revision`: `/health` is unauthenticated, but the impersonated fingerprint is already visible to every site Forage fetches, so the version adds little and operability outweighs it. Added in contract `1.8.0`. |
| `cache_connected` | "The selected backend is operational." A live ping in Valkey mode, subject to reconnect backoff; always `true` in memory mode, where there is no connection to lose. It is **not** a statement that Valkey is present — read `cache_backend` for that. |
| `cache_backend` | `valkey` or `memory` — which storage the content cache selected at start, decided once from `VALKEY_URL` and fixed for the life of the process. Added in contract `1.1.0`. This is the field that separates "healthily in memory mode" from "silently lost its Valkey"; `cache_connected` alone reports `true` for both. |
| `search_providers` | The resolved search-provider chain's names, in traversal order, after key-gated skips — e.g. `["searxng"]` or `["searxng", "brave"]`. Configuration echo fixed for the life of the process, not a liveness probe. Added in contract `1.2.0`. |
| `sanitizer_revision` | Opaque hash of the sanitization sources, the model identity, `idna@version`, `promptguard_threshold`, then `promptguard_contiguity_windows` and `promptguard_contiguity_threshold`. Changes when sanitization behaviour changes; adding the disabled defaults also invalidates old cache keys. |
| `contract_version` | Response-contract version. Consumers should refuse to activate on a mismatch rather than guess. |

```bash
# The served contract's version, which is the same number by construction.
curl -s localhost:8020/openapi.json | jq -r .info.version
```

Both read `pipeline/contract.py`'s `CONTRACT_VERSION` — one constant, so the two can only
disagree if something in front of Forage is rewriting responses. The suite pins the tie
(`tests/test_contract_metrics.py`); there is no deployment-time setting that moves either
value.
