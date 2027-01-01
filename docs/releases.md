# Releases and published images

How a Forage version becomes a pullable image, what each tag promises, and what
the gate chain does and does not cover. Written by `forage-ci-and-image` US-007.

The service image is **`ghcr.io/washingbearlabs/forage`**. The companion SearXNG
image (`ghcr.io/washingbearlabs/forage-searxng`) has its own independent tag
lane and is documented separately in `docs/searxng.md` (US-004).

> **Public since US-008's 2026-09-10 flip** — repository and packages; anonymous
> pulls verified at the gate.

## Unreleased

Nothing yet: everything merged so far is in the v1.6.0 entry below.

## Released versions

Every non-pre-release tag, newest first. The `contract:`, `anchor:`, `index digest:` and
`tagged commit:` lines are the same fields `search-release` US-003's handoff record carries
into `kit_tools/specs/feature-search-release.md`'s Implementation Notes — that table is what
the Poppy `epic-search-policy` session reads to pin a digest; nothing here pushes to Poppy.

### v1.6.0 — 2027-01-01

Contract 1.10.0 was never published separately, so a consumer on `v1.5.0` (contract 1.9.0)
moves straight to 1.11.0 and takes the 1.10.0 and 1.11.0 entries in `pipeline/contract.py` at once
(the Release body carries the 1.11.0 entry, which says so).

- contract: 1.11.0
- anchor: `492fcb51f589847aa86d256801b76e059e761408d19fa6ee0ad2336842e3331c`
- mcp-tools anchor: `b12fadef3c1993ef2802dbda6e8791069f65ab668e8d323800bfd759e33aa9a5`
- index digest: `sha256:1f118949d2e6f64de37e2db97f090c888ed1620ecb434f08c63173311c519182`
  (`linux/amd64`, `linux/arm64`)
- tagged commit: `9f907843dfc99b720499c139db1600e62794e6f5` (merge of PR #73)
- sanitizer_revision: `d2ebc60665f0a6b5c3b3cca2a4e794603c58e8643faa2e8ccccad98d8e2d670d`
  (default model, `FORAGE_DEVICE` unset or `cpu`; `024eeed135450c598b004019c0e934179f67eeb320e2c627d55de9e388537896`
  with `FORAGE_DEVICE=cuda`)

Both compose fragments pin the verified `1.6.0`, and `compose/egress.yml`'s `FORAGE_EGRESS_IMAGE`
defaults to the same image (it was required, with no default, while no published image carried the
proxy). The pin landed in PR #73; the tag went on `9f90784`, that PR's merge commit, in the same
sitting. The recorded index digest is the **pinnable form** (`ghcr.io/washingbearlabs/forage@sha256:…`)
for deployments that need immutability. The full-semver tag pin remains the quickstart default. The
merge-to-publication window is closed.

Published 2027-01-01 through [run 53188465307](https://github.com/WashingBearLabs/Forage/actions/runs/53188465307)
(lint, typecheck, test, build-amd64, secret-grep, smoke, smoke-arm64, egress-conformance and publish
green; the `searxng-*` jobs skipped on a service tag). Checked anonymously, with an anonymous registry
token and no credentials:
- `latest`, `1.6` and `1.6.0` resolve to the recorded index;
- the index carries `linux/amd64` (`sha256:b8997dfcf64f…`) and `linux/arm64`
  (`sha256:fff32100292a…`), both pulled anonymously (no registry login).

The GitHub Release is a full release (not a pre-release) carrying `openapi.yaml`,
`openapi.yaml.sha256`, `mcp-tools.json` and `mcp-tools.json.sha256`. The `openapi.yaml` and
`mcp-tools.json` assets hash to the anchors committed at the `v1.6.0` tag.

**Real-weights candidate smoke** on the lab host, built from `230c978` (the PR #73 head; its tree
`6043cb4e…` is identical to the tagged merge commit's), each on a fresh volume with a cold download
(the token piped from the operator's secret store into the container environment, never written to
disk):
- **CPU:** the default 86M at `1536m` (`--cpus 4`) passed `contract_smoke.py --expect-status healthy
  --expect-device cpu --expect-requested-device cpu`: healthy, contract 1.11.0, `sanitizer_revision`
  `d2ebc606…`, in-image `openapi.yaml` and `mcp-tools.json` equal to their anchors. Right after the
  download the cgroup read 1.61 GB of 1.5 GiB (reclaimable page cache, as in v1.5.0); it settled at
  791 MiB.
- **GPU** (RTX 4070 Ti, `docker run --gpus device=0`, `FORAGE_DEVICE=cuda`,
  `FORAGE_DEVICE_FALLBACK=refuse`, `1536m`): passed `--expect-device cuda --expect-requested-device
  cuda`, healthy, `sanitizer_revision` `024eeed1…` (the cuda value).
- **Not run on the lab host:** the egress overlay (`--profile egress`) and `compose/gpu.yml`. The
  proxy was proven by CI's `egress-conformance` job against the candidate image on the tagged
  commit (24 cases, key readable with the group and unreadable without it).

**Published image:** no published-image smoke was run on the lab host this time. v1.6.0's
verification is the candidate smokes above, the anonymous pull and alias check, and the Release
asset check.

**Upgrade notes — read before moving from v1.5.0:**

- **Nothing new is on by default.** The MCP surface is closed unless `FORAGE_MCP_ENABLED=1`
  (`/mcp` answers 404), and the egress proxy starts only with the `compose/egress.yml` overlay and
  `--profile egress`. With both off, the only wire change is additive: `/metrics` gains zeroed
  `mcp` and `egress` sections.
- **Two new `degraded_reasons` tokens**, `egress_proxy_unavailable` and `egress_proxy_degraded`,
  appear only when an egress proxy is configured (`FORAGE_EGRESS_STATUS_SOCKET`, which the overlay
  sets). A consumer that keys on the reasons list should learn them before turning the overlay on.
- **The egress proxy reaches private and LAN addresses by default.** It refuses loopback,
  link-local and cloud metadata; narrow `egress.allowed_hosts` or set `egress.allow_private: false`
  ([`docs/egress.md`](egress.md)). HTTPS passes through uninspected (`CONNECT`), a named residual.
- **The `/mcp` token.** With `FORAGE_MCP_ENABLED=1`, the existing `FORAGE_API_TOKEN` guards `/mcp`
  too, and Host and Origin validation is always on (loopback by default;
  [`docs/mcp.md`](mcp.md)).
- **The content cache re-keys** once (six `sanitizer_revision` rotations, the eighty-fifth to the
  ninetieth in [`docs/bootstrap-notes.md`](bootstrap-notes.md), from `d7509b4e…`).

What ships (draft, pending the owner cut):

**The T4.3 egress proxy** (`epic-forage-egress-proxy`, contract 1.11.0):

1. **The proxy.** `python -m egress serve` is a forward proxy that runs as its own process from
   the same image, in its own container, behind the `egress` compose profile (`compose/egress.yml`,
   an overlay on `minimal.yml` or `full.yml`). It listens on unix sockets only and carries traffic
   only for sessions registered over an authenticated registration socket.
2. **Additive wire fields.** `/health` `capabilities.egress_proxy` (present while a configured
   proxy answered its last status poll within the freshness window), the two `degraded_reasons`
   tokens above, and a `/metrics` `egress` section of closed-key totals (always present, zeroed
   with no proxy). GOVERNANCE ruling (r).
3. **A conformance gate.** `egress-conformance` boots the conformance topology from the candidate
   image and runs every refusal case; it is in `publish`'s `needs:`. Making it a required status
   check on `main` is a pending owner action (`kit_tools/docs/CI_CD.md`).

**The T4.2 MCP surface** (`epic-forage-mcp-surface`, contract 1.10.0):

4. **MCP tools over Streamable HTTP.** `search` and `retrieve` at `/mcp`, inside the main process,
   behind `FORAGE_MCP_ENABLED=1`; both call the same `perform_search` / `perform_retrieve` as the
   HTTP routes, so operator policy, sanitization, admission and metrics are unchanged. `/health`
   gains `capabilities.mcp` (only while the gate is open) and `/metrics` an `mcp` section.
   GOVERNANCE ruling (q). The `mcp` SDK is an optional extra, shipped in the image.
5. **A second governed artifact.** `contract/mcp-tools.json` and its `mcp-tools.json.sha256`
   anchor ship in the git tag, the image (`/app/contract/`) and the `v*` Release assets, checked by
   the `smoke` and `publish` jobs against the committed anchor.
6. **The stdio relay.** `python -m mcp_relay --url http://127.0.0.1:8020/mcp` bridges a stdio MCP
   client to a running Forage; it loads no model and holds no policy.

Operator docs: [`docs/egress.md`](egress.md) and [`docs/mcp.md`](mcp.md).

### v1.5.0 — 2026-12-27

Contracts 1.6.0, 1.7.0 and 1.8.0 were never published separately, so a consumer on
`v1.4.0` (contract 1.5.0) moves straight to 1.9.0 and takes the 1.6.0 to 1.9.0 entries in
`pipeline/contract.py` at once (the Release body carries the 1.9.0 entry, which says so).

- contract: 1.9.0
- anchor: `9ed66f99f2e218fc425dabbd863ddd70aa70a27d17ce9eefd81dcae0ff56b8c7`
- index digest: `sha256:9ad02622e4deed388c8b34a0da09d2ef85f174beeddcbae032edaa14374946ee`
- tagged commit: `5b744879034b933c2b1a8a6cb0e584afa1fb52a8`
- sanitizer_revision: `d7509b4ec72d7d1dca0cb51ed844dad95d17cc5f66af24b77f201354e1859f06`
  (default model, `FORAGE_DEVICE` unset or `cpu`; `0e6348f07d6096a255f2a2913806781bed6b723a685ee55b2616f953ac77981c`
  with `FORAGE_DEVICE=cuda`)

Compose pins the verified `v1.5.0` (pin commit `9145f01`, merged via PR #68 at `7643950`). The
tag went on `5b74487`, the merge of PR #69, in the same sitting. The recorded index digest is
the **pinnable form** (`ghcr.io/washingbearlabs/forage@sha256:…`) for deployments that need
immutability. The full-semver tag pin remains the quickstart default. The merge-to-publication
window is closed.

Published 2026-12-27 through [run 52166245085](https://github.com/WashingBearLabs/Forage/actions/runs/52166245085)
(lint, typecheck, test, build-amd64, secret-grep, smoke, smoke-arm64 and publish green; the
`searxng-*` jobs skipped on a service tag). Checked anonymously, with an anonymous registry
token and no credentials:
- `latest`, `1.5` and `1.5.0` resolve to the recorded index;
- the index carries `linux/amd64` (`sha256:20b7841f0cea…`) and `linux/arm64`
  (`sha256:2292d46ca192…`);
- an anonymous `docker pull` of `1.5.0` on the lab host, from an empty Docker config,
  succeeded at the recorded digest.

The GitHub Release is a full release (not a pre-release) carrying `openapi.yaml` and
`openapi.yaml.sha256`. The downloaded document hashes to the anchor, as do its asset and the
anchor committed at the tag.

**Real-weights candidate smoke: first attempt failed and caught a blocker.** The first
candidate, built from `7643950` on the lab host, downloaded the 86M on a cold volume and then
refused it: `weights_verification_failed — … symlink_escape:model.safetensors,
symlink_escape:tokenizer.json`. It quarantined the weights and retried forever, while `/health`
honestly reported `degraded` / `promptguard_unavailable`. The cause was huggingface-hub v2's
cache-wide shared blob store, which places Xet blobs outside the model directory the verifier
contains. CI cannot see this because it has no weights. PR #69 turns the store off for the
download (GOTCHAS: "huggingface_hub 2.x's shared blob store fails weight verification"). A
warm cache in the v1 layout was never affected.

**Real-weights candidate smoke on the exact tagged commit** (`5b74487`, the same tree as the
validated branch head `6a8554c`), before the tag was pushed, on the lab host with a fresh
volume and a cold download:
- **CPU:** the default 86M at `1536m` (`--cpus 4`) passed `contract_smoke.py --expect-status
  healthy --expect-device cpu --expect-requested-device cpu`. The in-image contract equals the
  anchor and `sanitizer_revision` was `d7509b4ec72d…`. Right after the download the cgroup
  reported 1.61 GB of 1.5 GiB in use; that is reclaimable page cache from the download, and the
  container stayed healthy.
- **GPU** (RTX 4070 Ti, `--gpus device=0`, `FORAGE_DEVICE=cuda`, `FORAGE_DEVICE_FALLBACK=refuse`,
  `1536m`): passed `--expect-device cuda --expect-requested-device cuda`.

**Published image:** `1.5.0`, pulled anonymously, booted on the same GPU (`FORAGE_DEVICE=cuda`,
`3072m`, `/extract` gate open) with a cold download on a fresh volume. It passed
`contract_smoke.py` against the anchor committed at the `v1.5.0` tag: healthy on `cuda`, contract
1.9.0, `sanitizer_revision` `0e6348f07d60…` (the cuda value), `effective_batch_size` 16, 0
failovers or OOM refusals, 1.16 GiB in use, and `capabilities.extract_route: 1`. `/extract`
returned 200, `promptguard_state: scanned`, `enforcement: enforce`.

**Corpus cassettes re-recorded** on the lab host from the release source (`6a8554c`) under
transformers 5.27.1 / torch 2.14.0+cpu, for both models (760 records, 585 texts, 0 unscanned).
Against the 5.16.1 cassettes, the median per-window score delta is 0. Eleven (22M) and eight
(86M) windows moved by more than 0.001, and no window crossed the 0.85 threshold or changed its
window count. `cassette_versions_differ` is cleared and the baseline moved no per-record
outcome.

**Production attestation** on the lab host: 22 containers, none restarted during the session,
`poppy-forage` still on the v1.4.0 index `d305bbbe223e`. The scratch area, its uv cache, the
Hugging Face token file, the candidate and pulled images, and the volume were removed
afterwards. The shared BuildKit cache was left in place.

**Upgrade notes — read before moving from v1.4.0:**

- **Enforcing by default.** `promptguard_fail_closed_floor` ships `true` and the threshold
  ceiling equals the 0.85 threshold, so an image **without model weights quarantines every
  `/retrieve` and omits every `/search` result** instead of serving unscanned content. Provide
  weights ([`docs/weights.md`](weights.md)) or opt out with an operator overlay.
- **The operator owns trust.** A request's `trusted_domains` / `verified_domains` no longer grant
  a tier, and a caller can no longer turn fail-closed off or raise the threshold. These requests
  are accepted, ignored and counted (`ignored_policy_inputs`, `/metrics.policy.ignored`). Move
  trust lists and the threshold into the operator `policy:` block, for example through
  `FORAGE_CONFIG_OVERLAY` ([`docs/configuration.md`](configuration.md)).
- **The fetch transport changed.** `/retrieve` fetches through curl_cffi with a browser TLS/HTTP2
  fingerprint by default; `FORAGE_FETCH_TRANSPORT=httpx` restores the previous client
  ([`docs/impersonation.md`](impersonation.md)).
- **Opening `/extract` adds a worker:** with the gate open the default 86M needs
  `FORAGE_MEM_LIMIT` ≥ `1792m`.
- **The content cache re-keys** once (twenty `sanitizer_revision` rotations, the sixty-fifth to the
  eighty-fourth in [`docs/bootstrap-notes.md`](bootstrap-notes.md), from `a9beacbc…`).

What ships (draft, pending the owner cut):

**Enforcing policy core** (`epic-forage-policy-core`, contract 1.9.0):

1. **One operator policy, narrow-only callers.** An operator `policy:` block (trust lists,
   fail-closed floor, threshold ceiling, per-route enforcement) feeds one resolver on
   `/retrieve`, `/search` and `/extract`; request inputs can only narrow it. `RetrievedContent`
   and `SearchResponse` gain `ignored_policy_inputs`; `/metrics` gains `policy.ignored.*`.
2. **Per-route signals-only.** `policy.routes.<route>.enforcement: signals_only` serves flagged
   content marked instead of withholding it: `quarantine_waived` on `/retrieve` and `/extract`,
   `blocked_reason` and `flagged_results` on `/search`, `/health.signals_only_routes` and
   `/metrics.policy.served_flagged.*`. A caller can force enforcement back with
   `require_enforcement`, never the reverse. Responses carry `enforcement`.
3. **Optional bearer token.** `FORAGE_API_TOKEN` guards every route but `/health` (401
   `unauthorized`, `WWW-Authenticate: Bearer`); `/health.auth_required` says whether it is on.
   Off by default; the private network stays the primary control.
4. **Session policy schema.** The read/act origin-set types and the versioned per-session snapshot
   the egress proxy will carry exist in code (no route uses them yet).
5. **Posture rewrite.** README, `SECURITY.md` and the served description state the
   guarantee/detection split: network controls are guarantees, content controls are detection.

**Browser-grade fetching** (`epic-forage-tls-impersonation`, contract 1.8.0):

6. **curl_cffi impersonation by default**, behind the same SSRF, redirect, DNS-pinning and size
   rules; Brotli and zstd decoded under Forage's own bounds. `/health` gains `fetch_transport`
   and `fetch_impersonation_version`. Shipped-build A/B on 48 hard pages: content 18 → 30, no
   URL worse ([`docs/scorecard.md`](scorecard.md)).

**Honest fetch outcomes** (`epic-forage-web-fidelity`, contract 1.7.0):

7. `RetrievedContent` gains `upstream_status` and `challenge_signals`; a non-2xx or
   challenge-flagged page is never cached; `/metrics.retrieve` gains `upstream_non_2xx` and
   `challenge_flagged`.

**Operator configuration** (contract 1.6.0 and no-contract changes):

8. `FORAGE_CONFIG_OVERLAY=<path>` merges a small YAML file over `config.yaml` (blocks merge, lists
   replace, six closed `overlay_*` refusal tokens).
9. `FORAGE_EXTRACT_ROUTE_ENABLED=1|0` sets the `/extract` gate; a closed gate answers 404
   `route_disabled` (the nineteenth error code), and `/health.capabilities.extract_route` appears
   while it is open.

**Dependencies:** security floors for pypdf (7.4.2), transformers (5.27.1, which brings
huggingface-hub v2; its cache-wide shared blob store is turned off for the weight download,
because it places blobs outside the model directory the verifier contains, which the candidate
smoke caught on a cold cache) and python-multipart (0.0.37), plus urllib3, soupsieve, filelock,
lxml-html-clean and setuptools (PR #62). A daily `pip-audit` workflow watches the lock.

### v1.4.0 — 2026-10-11

**v1.3.0 was never published.** Its prepared
work (items 1–15) ships here, folded into v1.4.0 by owner ruling (2026-10-10). A consumer on
v1.2.2 moves straight to contract 1.5.0 and takes the 1.4.0 and 1.5.0 entries at once. There
is no `v1.3.0` tag.

- contract: 1.5.0
- anchor: `9e17c9133c4a5e6c39c0ee9073ccc1f33f18efc120d3d3985e8030b944703e0d`
- index digest: `sha256:d305bbbe223e13479f8a119540714d2277fe3e13c38dcf426729cd8c10019036`
- tagged commit: `49de6cc812052e925c6897b1812f55291dab0473`

Compose pins the verified `v1.4.0` (pin commit `f2c9e53`, merged via PR #48 at `49de6cc`). The
recorded index digest is the **pinnable form** (`ghcr.io/washingbearlabs/forage@sha256:…`) for
deployments that need immutability; the full-semver tag pin remains the quickstart default.

Published 2026-10-11 through [run 38104861366](https://github.com/WashingBearLabs/Forage/actions/runs/38104861366)
(lint, typecheck, test, build-amd64, secret-grep, smoke and publish green; the `searxng-*` jobs
skipped on a service tag). Checked anonymously from an empty Docker config:
- `latest`, `1.4` and `1.4.0` resolve to the recorded index;
- the index carries `linux/amd64` (`sha256:5ed1b7574e6b…`) and `linux/arm64`
  (`sha256:9411c330b2be…`);
- an anonymous `docker pull` of `1.4.0` succeeded.

The GitHub Release is a full release (not a pre-release) carrying `openapi.yaml` and
`openapi.yaml.sha256`.

**Real-weights candidate smoke** on the exact tagged commit, before the tag was pushed. It ran on
the lab host with the image built from `49de6cc` (ID `4760c351716d`, build check `amd64 ok, torch
2.14.0+cu130`).
- **CPU:** the default 86M at `1536m` (`--cpus 4`) passed `contract_smoke.py --expect-status
  healthy --expect-device cpu`. The in-image contract equals the anchor; `sanitizer_revision` was
  `a9beacbc306b…` and memory 787 MiB.
- **GPU** (RTX 4070 Ti, `--gpus device=0`, `FORAGE_DEVICE=cuda`, fallback `cpu`, `3072m`): passed
  `--expect-device cuda`, with `effective_batch_size` 16 and 0 failovers or OOM events.
  `PYTORCH_CUDA_ALLOC_CONF` is present in the image, and `/extract` returned 200 `scanned`.

**Published image:** `1.4.0` booted on the same GPU and passed `contract_smoke.py` against the anchor
committed at the `v1.4.0` tag. It was healthy on `cuda` with contract 1.5.0 and `sanitizer_revision`
`cff06f974e27…` (the cuda value), and `/extract` returned 200 `scanned`.

**Production attestation** on the lab host was equal before and after each run (23 containers),
and the scratch area and images were removed afterwards. The full record is in
`kit_tools/specs/archive/feature-gpu-validation.md` (US-005). The merge-to-publication window is closed.

What ships. Items 1–15 are the never-published v1.3.0 work:

1. **The 86M is the default model** (owner ruling 2026-10-06). With `FORAGE_MODEL_ID`
   unset the service loads `meta-llama/Llama-Prompt-Guard-2-86M`; the 22M stays allowlisted
   as the opt-out ([`docs/weights.md`](weights.md), [`docs/corpus.md`](corpus.md)). The
   Hugging Face token needs the 86M repository's own gated grant (otherwise `degraded` /
   `promptguard_unavailable`), and Compose's `FORAGE_MEM_LIMIT` default is now `1536m`
   ([`docs/configuration.md`](configuration.md)).
2. **`/retrieve` bounds its decoder** (`pipeline/bounded_body.py`): `Accept-Encoding: gzip,
   deflate` is pinned, and an unsupported or malformed body is `fetch_error`
   (`unsupported_encoding` / `malformed_body`) instead of being passed through undecoded.
3. **Stage 2 scans more forms of the same 24 patterns**: entity-decoded, confusable-folded,
   inline-joined and raw-markup forms, case-insensitively. **Quarantined responses carry
   `title: null`** (GOVERNANCE ruling (m)); stage 3's input is byte-unchanged.
4. **Hidden text is removed from the served `body`** (inline signals only, best effort;
   scanning still reads the full text). Two over-defence probes, `ben-0288` and `ben-0289`,
   are re-pinned under a named exemption (`kit_tools/arch/DECISIONS.md`, 2026-10-06).
5. **Stage 1 is linear**: BeautifulSoup trees are no longer deep-copied, so deeply nested or
   unclosed-tag pages no longer cost quadratic time. Output is byte-identical.
6. **Large `/retrieve` HTML parses in the rlimited worker.** Bodies above
   `retrieve.html_worker_threshold_bytes` (512 KiB default) go to the worker; a page it
   refuses is a coded 422 `html_extraction_error`, the large-page envelope is documented in
   [`docs/configuration.md`](configuration.md).
7. **Worker isolation:** extraction workers launch with an allowlisted environment and the
   parent is non-dumpable on Linux; stale spool files are swept at startup.
8. **`/search` parses titles and snippets off the event loop**, one worker thread per result.
   Output is byte-identical.
9. **A refused look-alike fold BLOCKs** at `max(2n, n + 256)` (was 4n, and a SUSPICIOUS flag)
   on every route and tier; `/search` omits the result as `structural_blocked`.
10. **`retrieve.max_promptguard_chunks` defaults to 64.** `256` was announced; `64` shipped
    because the measured per-window cost of the 86M does not fit 256 windows in the wait
    ([`docs/configuration.md`](configuration.md) "Sizing"). Over-budget bodies are refused
    `promptguard_budget`; `0` stays a legal opt-out and the boot warning is retired.
11. **Request-validation 422 items are exactly `loc`, `msg`, `type`.** The `"[redacted]"`
    `input` / `ctx` / `url` placeholder keys are dropped (GOVERNANCE ruling (l)).
12. **Three new `/metrics` counters:** `retrieve.html_worker_spawns`,
    `retrieve.html_worker_refusals` and `retrieve.promptguard_budget_refusals`.
13. **`promptguard_wait_seconds` defaults to 90.0** (was 30.0), and the recommended envelope is
    8 CPUs. Measured on a native x86 server, the 86M holds the permit ~55-70 s for a
    64-chunk page even at 8+ CPUs, so a 30 s wait would have timed concurrent requests out
    into unclassified service. Sizing tables for both models: [`docs/configuration.md`](configuration.md).
14. **`sanitizer_revision` rotates twenty-two times** (the forty-third to the sixty-fourth
    rotations in [`docs/bootstrap-notes.md`](bootstrap-notes.md)). It goes from `021378ef…` to
    `a9beacbc306b300df987d91916c94a8a04a567d6ea3783809c5a8c3e3b4e7dba` at the default model with
    `FORAGE_DEVICE` unset or `cpu`. With `FORAGE_DEVICE=cuda` it is
    `cff06f974e271422f134d2c1ce304a2a2a62d6ead5dfef1773015f1791076cfc`: the `device@cuda` input
    (item 21) changes it, and so does the active device in the cache key.
    - A deployment sees **one** cache-invalidating window.
    - Setting `FORAGE_MODEL_ID=meta-llama/Llama-Prompt-Guard-2-22M` no longer reproduces
      `021378ef…`.
15. **Compatibility windows: none open.** The `max_promptguard_chunks` window closed at `64`
    and the 422 placeholder window closed with the key drop; GOVERNANCE worked example 6's
    announce-then-flip window was waived by the owner for the default-model change (no known
    third-party consumers). The consumer note is in `docs/bootstrap-notes.md`.

**CPU and GPU inference from one image** (`epic-forage-inference-backends`, contract 1.5.0):

16. **One tag, both devices.** `forage:<version>` carries CUDA torch (`2.14.0+cu130`) on amd64 and
    CPU torch on arm64. The architecture is selected inside the build `RUN`, with no build `ARG`,
    and a build-time check asserts the torch suffix and the allowlisted CUDA payload. **The
    amd64 image is larger:** the gzip layer sum is about 3.14 GB and the uncompressed size about
    5.96 GB (CI run 37962323278). CPU scores on amd64 are `==` to the CPU wheel's.
17. **The device is chosen at install time.** `FORAGE_DEVICE=cpu|cuda` (default `cpu`) with
    `FORAGE_DEVICE_FALLBACK=cpu|refuse` (default `cpu`). An unusable GPU either falls back to CPU,
    reporting `degraded` / `promptguard_device_failover`, or refuses at boot under `refuse`
    (exit 3, fixed message). **The NVIDIA driver must be ≥ 580** (cu130), with the NVIDIA
    Container Toolkit installed.
18. **GPU batching:** `promptguard_cuda_batch_size` (1–64, default 16) applies on cuda only. CPU
    classification stays one window per forward pass.
19. **GPU out-of-memory handling:**
    - an OOM halves the batch once per event, sticky until restart;
    - at batch 1 it fails over to a CPU copy (`cpu`), or refuses the classification (`refuse`).
    - A refusal is served as the tier's `unavailable_result`. That is **fail-open**
      (`unavailable_allowed`) unless `promptguard_fail_closed` is set, and the body is never
      cached.
20. **Device telemetry:**
    - `/health` gains `promptguard_device` and `promptguard_requested_device`, and the reasons
      `promptguard_device_failover` and `promptguard_device_oom`;
    - `/metrics.model` gains `device_failovers`, `oom_batch_reductions`, `oom_refusals` and
      `effective_batch_size`.
21. **Revision and cache key follow the device.** `sanitizer_revision` gains a `device@cuda` input
    when cuda is requested, and nothing for cpu. The content-cache fingerprint carries the active
    device, and a body is not cached if the device changed mid-request.
22. **`compose/gpu.yml` overlay:**
    - one GPU, `FORAGE_DEVICE: cuda`, and `FORAGE_DEVICE_FALLBACK` from `.env` (default `cpu`);
    - `mem_limit` default `3072m`, confirmed on hardware (cgroup peak 2.19 GiB).
23. **CUDA allocator setting in the image:**
    `PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True,garbage_collection_threshold:0.6`. Without it,
    varied page lengths grew the 86M's VRAM reservation past 4.2 GiB; with it the same corpus
    drive peaked at 2,834 MiB. It is inert on CPU.
24. **Measured on an RTX 4070 Ti** (`gpu-validation` US-001/US-002, 2026-10-09/10):
    - **Latency:** the 86M's marginal per-window cost is 16.0 ms (p95 16.5 ms), against about
      1.2 s per window on 8 CPUs; the projected 64-window p95 is 1.10 s and the VRAM peak
      about 2.9 GiB. The 22M's marginal cost is 8.8 ms and its projected p95 0.64 s.
    - **Parity:** against the CPU cassettes, 0 verdict changes for both models at batch 16 and
      batch 1 over 760 records. The maximum window drift is 2.8e-5; the CPU controls drift 0.

    Sizing is in [`docs/configuration.md`](configuration.md) "Measured per-window cost".
25. **Developers install torch through an extra:** `uv sync --extra dev --extra cpu` (or
    `--extra cuda`). A bare `uv sync` now installs no torch, and the test session fails up front
    with the install hint.

### v1.2.2 — 2026-10-04

- contract: 1.3.0 (unchanged from v1.2.1)
- anchor: `74b9db01ab0b536e92cc54efe20c58ba4ed18ec531fe42a8ed4872f01115fa72`
- index digest: `sha256:5cb60943b99da45829613cde1f8286bdb4b72866210aa2146ca0cc5233569365`
- tagged commit: `c213bbfbe31c42dcf3a84dcaba14145e89805182`

Compose pins the verified `v1.2.2` (pin commit `c933673`, merged via PR #36 at
`c213bbf`). The recorded index digest is the **pinnable form**
(`ghcr.io/washingbearlabs/forage@sha256:…`) for deployments that need
immutability; the full-semver tag pin remains the quickstart default.

Published 2026-10-04 through [run 37163854549](https://github.com/WashingBearLabs/Forage/actions/runs/37163854549)
(lint, typecheck, test, build-amd64, secret-grep, smoke and publish green;
the `searxng-*` jobs skipped on a service tag). `latest`, `1.2` and `1.2.2`
resolve to the recorded index, checked anonymously from an empty Docker
config, and an anonymous `docker pull` of `1.2.2` succeeded.

Real-weights candidate smoke on the exact tagged commit, before the tag was
pushed (lab host, image built from `c213bbf`): the 86M at `1536m` was healthy
in 21 s with `promptguard_model` 86M, `sanitizer_revision` `b5e91fd64727…`,
`/extract` 200 `scanned` and a peak of 658,604,032 bytes, no OOM; the 22M
default at `1024m` was healthy in 15 s with `sanitizer_revision`
`021378efee6a…` (unchanged), `/extract` 200 `scanned` and a peak of
527,351,808 bytes, no OOM. The published image was then booted with the 86M
at `1536m`: `healthy`, no degraded reasons, `promptguard_loaded` true,
contract 1.3.0, `/extract` 200 `scanned`. The full record is in
`kit_tools/specs/archive/feature-corpus-86m-enablement.md` (US-004). The
merge-to-publication window is closed.

**Why a PATCH** (owner decision 18, `epic-forage-injection-corpus`): the 86M is
an opt-in addition behind an existing configuration key (`FORAGE_MODEL_ID`),
the default model is unchanged, and the contract is unchanged. This is not
the "next MINOR" that v1.2.1's notes and `contract/GOVERNANCE.md` promise, so
**both compatibility windows below stay open** and neither promise is
reinterpreted.

What ships:

- **`meta-llama/Llama-Prompt-Guard-2-86M` is selectable** via
  `FORAGE_MODEL_ID` — one model per process, chosen at startup. The allowlist
  is now exactly the 22M and the 86M; any other id still refuses boot with
  `model_id_not_allowed`. The 86M is pinned at revision
  `a8ded8e697ce7c355e395a0df51f94adb4a2fd27` in `weights_manifest.json`,
  digest-verified at acquisition like the 22M, and mirrored at
  `ghcr.io/washingbearlabs/forage-weights:a8ded8e697ce7c355e395a0df51f94adb4a2fd27`
  (private).
- Its generic `LABEL_0` / `LABEL_1` config is accepted only for that exact
  model/revision pair, with index 1 as the injection score — established by a
  direction test against the 22M control (owner decision 19), not by a wider
  rule. Unknown pins, reversed generic labels and non-binary configurations
  still fail closed (`model_labels_unexpected`).
- `CLASSIFIER_RESIDENT_DELTA_BYTES_BY_MODEL` carries the 86M's measured
  resident delta, **405 MiB** over the 22M, so the boot memory-rule advisory
  (`envelope_memory_rule_unmet`) accounts for it instead of failing on a
  missing entry.
- `docs/configuration.md` § "Sizing the container" now carries measured
  classify latencies for both models at 1 and 4 vCPU (warm p50, one window /
  max budget): at 1 vCPU / `1024m`, 22M 13.1 s / 501 s and 86M 26.2 s /
  1,316 s; at 4 vCPU, 22M 3.1 s / 104 s and 86M 6.4 s / 368 s. Single request
  in flight, one host; absolute latencies are host-specific.

What is unchanged:

- **The 22M remains the default.** With `FORAGE_MODEL_ID` unset the service
  behaves as v1.2.1 did, and `sanitizer_revision` at the default model is
  unchanged (selecting the 86M changes the hashed `MODEL_ID@revision` input,
  by design).
- **Contract 1.3.0, unchanged from v1.2.1** — the frozen `contract/openapi.yaml`
  and its anchor are byte-identical to v1.2.1's. Nothing about v1.2.x's patch
  number is linked to the contract version.
- **Contiguity stays off**: the consecutive-window rule still ships disabled.
- Compose's `FORAGE_MEM_LIMIT` default stays `1024m`.

**Operator notes:**

- **Selecting the 86M:** set `FORAGE_MODEL_ID=meta-llama/Llama-Prompt-Guard-2-86M`
  and raise the limit to **`FORAGE_MEM_LIMIT=1536m`**. The memory rule adds up to
  ~1,397 MiB for the 86M at the shipped extraction and cache settings; the
  benchmark's measured single-in-flight peak was 855 MB at `1024m` with no OOM,
  but that is not concurrency headroom. Its first boot acquires ~1.1 GB
  (against ~270 MiB for the 22M).
- **The 86M needs its own Hugging Face gated-access grant.** Meta grants access
  per repository; a token approved for the 22M does not reach the 86M. Without
  the grant (and without a mirror token) the service stays honestly `degraded`
  with `promptguard_unavailable`. `/health.promptguard_model` names the
  configured model even while unloaded; check `promptguard_loaded`.
- **Poppy coexistence:** Poppy's in-tree copy remains the deployed source of
  truth until Poppy pins a published Forage image. v1.2.2 adds a pin option
  for that consumer: the same contract 1.3.0 as v1.2.1, plus the 86M as an
  opt-in `FORAGE_MODEL_ID`. Compare contracts, not `sanitizer_revision`.

**Compatibility windows — both closed in 1.4.0:**

- `retrieve.max_promptguard_chunks` still defaults to `0` and boot still warns
  `retrieve_budget_unset coming_default=256`; the next MINOR was to flip the
  default (`0` stays a legal opt-out). *Closed in 1.4.0 at `64`, not `256`
  (owner ruling 2026-10-07, measured); the warning is retired.*
- Request-validation 422s still carry `input` / `ctx` / `url` as
  `"[redacted]"`; the next MINOR drops them. *Closed in 1.4.0: the items carry
  exactly `loc`, `msg` and `type`.* Consumers reading `detail[].input` must stop.

### v1.2.1 — 2026-09-23

- contract: 1.3.0
- anchor: `74b9db01ab0b536e92cc54efe20c58ba4ed18ec531fe42a8ed4872f01115fa72`
- index digest: `sha256:a29329af38ee563dcc890c9b68749e4d7bc32e20c422640b2f5ffecaa8c89e7b`
- tagged commit: `e8cf83c51e8786abf30d79ae0a3d6608c5f8df2c`

Compose pinned the verified replacement `v1.2.1` until v1.2.2 superseded it.
The recorded index digest is the **pinnable form**
(`ghcr.io/washingbearlabs/forage@sha256:…`) for deployments that need
immutability; the full-semver tag pin remains the quickstart default.

Published at 18:06:50Z through [run 35899600447](https://github.com/WashingBearLabs/Forage/actions/runs/35899600447).
`latest`, `1.2` and `1.2.1` resolve to the recorded index; all four contract
hashes agree. Actual-image runtime verification completed at 18:09:41Z:
healthy/degraded boot, keyed/keyless Valkey posture, signed-cache hit, real
search, runtime redaction and an anonymous pull after local-reference removal.
The full [handoff record](../kit_tools/specs/archive/feature-hardening-release.md)
records the accepted merge-to-publication windows and the withdrawn v1.2.0.

This replacement repairs v1.2.0's rejection of the authentic default 22M
configuration. Its generic `LABEL_0` / `LABEL_1` labels are accepted only for
the exact verified model/revision pair; index 1 is the maliciousness score.
Unknown pins, reversed generic labels and non-binary configurations still
fail closed. Named BENIGN/INJECTION label handling is unchanged. The model
manifest, contract 1.3.0, frozen OpenAPI and sanitizer revision are unchanged.
The regression fixture is the real pinned config, hash-checked against the
manifest. A read-only, network-disabled real-model probe also confirms loading
and the score direction before publication.

What shipped (hardening changes carried forward):

- Search scans both newline-preserving and whitespace-collapsed title/snippet
  forms, truncating after extraction; escaped injection-shaped markup is blocked
  rather than stripped and served. URL auditing rejects malformed, private and
  blocked hosts before content scanning, with `blocked_url` in
  `omitted_by_reason`. `domain` is canonical ASCII/UTS-46 while `url` retains
  provider spelling; `engine` is NFC-normalised and bounded to 64 characters
  but remains outside structural/PromptGuard scanning.
- Fetch routes refuse private-IPv4-embedding IPv6 forms and `.localhost` names
  as `private_ip`. Directional hostname policy gives bare allowlists exact
  matching and leading-dot allowlists apex-plus-subdomain matching; multi-label
  denylists cover subdomains, but IP literals and single-label entries remain
  exact. Private-name rejection precedes caller denylists.
- `/retrieve` gains bounded admission (`busy` / `admission_queue_full`, 422,
  not `/extract`'s 429), off-event-loop extraction and cancellation-safe worker
  ownership. Fetched PDFs use the rlimited worker; former 500s become
  `extraction_failed` with `pdf_encrypted`, `pdf_no_text`,
  `pdf_extraction_error` or `pdf_spool_error`. PDF chunk overflows use
  `content_too_large` / `promptguard_budget`.
- The page-level `retrieve.max_promptguard_chunks` budget ships at `0` for
  this compatibility window, warning `retrieve_budget_unset`; `0` is retained
  as an explicit opt-out. *Closed in 1.4.0 at `64` (owner ruling 2026-10-07,
  measured), not the announced `256`; the warning is retired.*
- Both fetch responses report `effective_promptguard_fail_closed` and
  `effective_promptguard_threshold` on every 200, including cache hits.
  Omitted/null thresholds use the validated configured default (shipped 0.85)
  before the operator ceiling. The fail-closed floor does not override trusted
  classification skips or VERIFIED unavailable fail-open; `/extract` stays
  fail-closed and gains neither response field.
- Search accepts `blocked_domains` after the operator seed list without
  triggering paid fallback. Oversized denylists are refused whole with
  `policy_domain_list_too_large` (`content_too_large` on retrieve,
  `search_unavailable` on search), non-retryable without changing policy;
  allowlists drop their over-budget tail. Leading-dot trust must never name
  a multi-tenant apex.
- Classification waits are bounded; search can mix scanned and unscanned
  results in one response. With `promptguard_unavailable: true`, treat
  `suspicious` results as unscanned rather than scanned-and-flagged. Paid
  selection retains only the named paid prefix; later-paid-only selection on
  an all-paid chain yields `policy_excluded_all_providers` (not reachable with
  today's single registered paid backend).
- Cached JSON/schema failures become counted misses. Valkey reads and writes
  are bounded and optionally HMAC-authenticated with key binding.
  **Upgrade action:** every external-Valkey deployment sets
  `FORAGE_CACHE_HMAC_KEY` to a **high-entropy, per-deployment** value; without it
  cached content is served unsigned and `/health` reports
  `cache_unauthenticated`. Follow the
  [generation and rotation procedure](configuration.md#credential-handling-for-forage_cache_hmac_key),
  not a verification placeholder. Stop every replica, change the key, then
  start; do not mix keyed/keyless replicas or rotate one at a time.
- `/health.capabilities.cache_hmac_key` reports boot-enabled Valkey signing
  independently of connectivity (absent in memory mode); `promptguard_model`
  reports the configured model even while unloaded. Model selection is wired,
  but **the allowlist still contains only 22M**: the 86M vendoring and benchmark
  owner gates have not run. The optional consecutive-window contiguity rule
  ships disabled and can block independently of the caller's max threshold.
- Compose exposes CPU/memory tuning and a status-only liveness probe:
  Docker-healthy does not imply loaded weights, and Compose does not restart
  on an unhealthy probe. Search latency targets are observational, not deadlines.
- `/metrics` adds `retrieve.classification_wait_timeouts`,
  `search.classification_wait_timeouts`, `retrieve.semaphore_saturation`,
  `retrieve.busy_rejections`, both routes' `policy_invalid_domain_entry` and
  `policy_suffix_trusted_skip` (search's suffix counter stays zero),
  `cache.corrupt_entries`, `cache.integrity_rejects`,
  `search.provider_compressed_body`, `search.provider_timeouts`,
  `search.promptguard_latency_target_exceeded`,
  `search.sanitization_latency_max_ms`, and `promptguard_contiguity_detections`
  in retrieve/search/extraction. `cache.storage_oversize_skips` keeps its
  meaning but now counts write-side refusals on both backends. The latency
  maximum covers the whole result loop, not one semaphore wait.
- Request-validation 422s no longer echo caller content; the cap and one-MINOR
  placeholder window below are the consumer migration. Pipeline refusals
  remain unchanged.

**Request-validation 422 compatibility window (contract 1.3.0):**
`/search`, `/retrieve` and enabled `/extract` now return at most
`_MAX_VALIDATION_ERRORS` (100) entries with content-free `loc`, `msg`, `type`.
`input`/`ctx`/`url` carry `"[redacted]"` in contract 1.3.0 and are dropped at the
next MINOR; consumers reading `detail[].input` must stop. The one-minor-release
window preserves key presence, not the old values or `ctx`'s mapping type.
This is an expedited MINOR under Example 6 step 1, with a second MINOR for
the drop of description-admitted, never-declared keys (GOVERNANCE ruling (l)).
Delete `_VALIDATION_PLACEHOLDER`, `_VALIDATION_WINDOW_KEYS` and the tests'
`_strip_window_keys` helper with those keys. Pipeline refusals, including
`/retrieve`'s private-IP `reason`, are unchanged. The cap bounds response
entries only: large requests are still fully parsed.

**Upgrade actions:** Search provider timeouts now bound the **whole HTTP interaction**
(connect, headers and body), rather than each socket operation separately; their
values are unchanged (SearXNG 10.0 seconds, Brave 15.0 seconds). A previously working
slow SearXNG may now produce a 422 `searxng_unavailable` ending in `: timeout` on
the default chain, or a `searxng: timeout` `provider_errors` entry **with a paid call**
on `[searxng, brave]`. Read `search.provider_timeouts` and raise
`search_searxng_timeout_seconds` for such an instance. No four-engine fan-out latency
distribution has been measured; parsing, sanitization and classification remain
outside the budgets. The chain has no overall deadline.

Both providers request `Accept-Encoding: identity` but serve bounded gzip and
deflate replies from a compressing proxy. `search.provider_compressed_body` counts
every non-identity response header, including failed replies; `unsupported_encoding`
means this build cannot decode it. On a configured `[searxng]`-only chain this new
closed token can appear in the 422 reason; Brave's detail remains log-only.
Contract 1.3.0 adds these two counters without changing `SearchResponse`.

### v1.1.0 — 2026-09-18

- contract: 1.2.0
- anchor: `11435a17aabe7c11faf71aee0fd066a3784d5e9de557c451153e7f47d0d5615f`
- index digest: `sha256:e1b875ccbf6505d674e70802c07eeb5ad6c62548ae14dde0a18be0bf9cb47a52`
- tagged commit: `06b01b145d592787b32eb0425061fa8c1914d31f`

What shipped:

- The `SearchProvider` seam and `FORAGE_SEARCH_PROVIDERS` — an ordered, comma-separated
  provider chain (default `searxng`, the key-less free floor), resolved once in the
  lifespan.
- The Brave LLM-Context paid provider behind `FORAGE_BRAVE_API_KEY`. With the key set,
  anyone who can reach port 8020 can spend the operator's money — Forage enforces no
  budget cap by decision (ruling 12); the budget breaker is the consumer's. Network
  placement and a front-side proxy or rate limit are your controls;
  `/health` discloses key presence to anyone who can reach it, and `/metrics`
  `search.paid_calls` / `search.fallback_fired` are how spend is seen.
- Free-first, paid-on-failure fallback, with the `search_unavailable` code added to the
  `/search` 422 vocabulary for an exhausted provider chain.
- Per-request search policy on `SearchRequest` and provider status (`search_providers`) on
  `/health`.
- Three new `/metrics` `search.*` counters: `search.paid_calls`, `search.fallback_fired`
  and `search.policy_unknown_provider`.

### v1.0.0 — 2026-09-12

- contract: 1.1.0
- anchor: `00b1dbaa5971895e7e7f1532f52ab46026df5e789ee5572380fd822f6bb295c0`
- index digest: `sha256:d83639ccb0c186d1eeb0b67dce784348c6243a29a157a23b3e2e37f7e0c178da`
- tagged commit: `f4c2b16ae634b35814831e5d7a358ea3e8a739de`

What shipped:

- The first published, secret-free, multi-arch Forage image (extracted from the Poppy
  monorepo), minting `latest`, `1.0` and `1.0.0` for the first time.
- The frozen, versioned OpenAPI contract (`contract/openapi.yaml`) with a committed
  sha256 anchor, verified across the repository copy, the Release assets and the in-image
  copy.
- Reproducible, byte-identical multi-arch builds: a commit-derived `SOURCE_DATE_EPOCH`,
  an apt log scrub, and `rewrite-timestamp=true` on every exporter.
- `contract_smoke.py`, verifying a running container's `/health` against the contract and,
  with `--image`, the in-image contract against the committed anchor.

## Withdrawn tags

### v1.2.0 — withdrawn 2026-09-23

**Do not deploy.** Published 2026-09-23 at commit
`d747a2bd41da993914229c7f31622ab20148dc32`, index
`sha256:f96827955cd8b43c6b5a2c46d53637eded8b2030fda7f864f7f2f6ae62ea4858`
([publish run](https://github.com/WashingBearLabs/Forage/actions/runs/35892927967)).
The six CI gates, layer identity and contract publication checks passed, but
the owner healthy-model smoke failed: the pinned 22M config omits label names,
transformers supplies `LABEL_0` / `LABEL_1`, and the classifier rejected them
with `model_labels_unexpected`. PromptGuard stayed unavailable.

After v1.2.1 verification, the owner-authorized withdrawal deleted the remote
git tag and GHCR package version `1285701898`. Read-back confirmed no remote
tag, package API 404, and `1.2.0` image not found; replacement aliases were
unchanged. The old GitHub Release is now a draft, not a public release.
The 86M owner gates remain unrun.

**Withdrawal gotcha:** editing that Release after deleting its tag caused
GitHub to recreate `v1.2.0` at the current `main` commit (`e8cf83c`), triggering
run `35900738954`. The tag was deleted again and the run cancelled; its publish
job executed **zero steps**, and no replacement `1.2.0` image was pushed.
Final withdrawal read-back completed at 18:14:07Z. Do not edit a withdrawn
Release after final tag deletion; finalize any draft/notice first, delete the
tag last, and verify both the ref and registry absence.

### Layer-identity withdrawal policy

A publish run that fails the layer-identity gate leaves its tag pointing at an image
whose layers are NOT the ones `smoke` executed — the workflow's own doctrine calls that
tag untrusted. The rule, set when `v0.9.2-rc` did exactly this on a cold cache
(2026-09-11): **withdraw the git tag AND delete the GHCR package version.** Deleting the
version needs `delete:packages` (obtained ad hoc, dropped after); until both halves are
done the registry is advertising an ungated image, which is worse than none.
`0.9.2-rc`'s package version is pending deletion under this rule.

## The tag scheme

| You push | The registry gets | A GitHub Release? |
|---|---|---|
| `v1.2.3` | `1.2.3`, `1.2`, `latest` | yes |
| `v1.2.3-rc`, `v0.9.0-rc.2`, any tag with a `-` | `1.2.3-rc` only | yes, flagged **pre-release** |
| a commit on `main` | `sha-<short>` | no |
| `searxng-v*` | nothing on this image (US-004's lane) | no |

Four rules, one per line, in `.github/workflows/ci.yml`'s `docker/metadata-action`
step. Each carries its own `enable=` condition rather than leaning on the
action's `latest=auto` heuristic or on a `type=semver` rule quietly emitting
nothing for a branch ref: `tests/test_ci_workflow.py` *evaluates* those
conditions against sample refs, so the table above is a test, not a comment.

### The git tag is the version

There is no version string in the image, no `VERSION` file to bump, and
`pyproject.toml`'s `version = "0.1.0"` is packaging metadata that nothing in
the release path reads. **The tag you push is the version**, and `v` is a
prefix on the git ref only — the image tag is the bare semver.

The consequence worth stating: you cannot re-cut a version. Registry tags are
mutable in principle, but re-pushing `v1.2.3` at a different commit would leave
consumers holding a digest that no longer matches the tag they pinned. Cut a
new patch instead.

### Pre-releases move nothing consumers follow

A tag containing `-` is a semver pre-release. It publishes its exact version
and **neither `latest` nor the `X.Y` alias**, because both are pointers a
consumer follows and a release candidate is by definition not something to be
followed into. The corresponding GitHub Release is created with
`--prerelease`, which also keeps GitHub's own "latest release" pointer off it.

`latest` has existed since `v1.0.0` — the first non-pre-release `v*` tag,
cut by `feature-forage-contract` once the OpenAPI contract froze. `v1.1.0`
(`search-release` US-002) moved it again, alongside `1.1`. See "Released
versions" above for what each tag serves.

## What has to be green first

`publish` declares `needs: [lint, typecheck, test, build-amd64, secret-grep,
smoke, smoke-arm64, egress-conformance]` — every other job in the workflow. This is the reason all of them live
in one file: `needs:` cannot span workflow files, so a split would turn the
release gates into wishful thinking.

A tag pushed onto a red tree still *runs* the gates. They fail, and `publish`
never starts.

**The contract 1.3.0 window is closed and v1.2.1 is published and verified;**
**v1.2.2 (PATCH, contract 1.3.0 unchanged) is published (2026-10-04) and verified;**
**v1.3.0 was never published (folded into v1.4.0); v1.4.0 (MINOR, contract 1.5.0) is published (2026-10-11) and verified.**
**v1.5.0 (MINOR, contract 1.9.0) is published (2026-12-27) and verified.**
**v1.6.0 (MINOR, contract 1.11.0) is published (2027-01-01) and verified.**
`hardening-release` US-002 froze the six-model
`tests/golden/contract_1_3_0.json` and `_EXPECTED_ONE_THREE_ZERO_DIFF`.
The exact-additions sweep and the release-entry completeness/tense guards run
in the hermetic suite. Historical goldens remain untouched; no further
in-place regeneration is permitted. That freeze is not authorization to cut
a tag: US-003's owner gate and its full-suite pre-flight still apply.

**The `retrieve.max_promptguard_chunks` compatibility window (closed).** The release that
shipped contract `1.3.0` kept that key's default at `0` — no pre-check on `/retrieve` — with
a boot WARNING announcing a flip to `256`. **1.4.0 closes it at `64`** (owner ruling
2026-10-07, measured; `256` was announced, `64` shipped): the default is now bounded, the
character ceiling is 114,688, and the warning is retired. `0` remains a legal, documented
opt-out, so no MAJOR is cut for it (`contract/GOVERNANCE.md` ruling (g)).

**Consumer note for the shipped hardening release (spec 8 handoff).** From
`hardening-retrieve-parity`, a caller sending `promptguard_fail_closed: false` is
exposed to an unscanned-but-marked response whenever the classification permit is
contended for longer than `promptguard_wait_seconds`, signalled by `promptguard_state`
on `/retrieve` and `suspicious` / `promptguard_unavailable` / `unscanned_results` on
`/search`; `promptguard_fail_closed_floor: true` is the operator-side control
(`config.yaml`-only until spec 6's bind-mount procedure), bounding the flag but not
the caller's trusted-tier skip or VERIFIED fail-open exemption.

## Architectures

| Platform | Built | Gated | Notes |
|---|---|---|---|
| `linux/amd64` | yes | **yes** | built by `build-amd64`, history-scanned by `secret-grep`, executed by `smoke`, and verified layer-for-layer at publish time |
| `linux/arm64` | yes, under qemu emulation | **no** | same commit, same lock, same digest-pinned base — and nothing in CI has ever run it |

That asymmetry is deliberate and is the honest shape of the pipeline, so it is
written here rather than left for a consumer to discover. If you run Forage on
arm64, the image you pull has been *built* from gated sources but has not been
*executed* by anything before you. The cheapest way to close that today is to
run the committed `contract_smoke.py` against your own container:

```
uv run python contract_smoke.py --base-url http://127.0.0.1:8020
```

### The amd64 identity chain

A multi-arch push cannot ship the artifact the gates inspected: buildx builds a
manifest list across platforms, and `docker load` puts a single-platform image
in a daemon buildx does not push from. So the amd64 leg is **rebuilt** at
publish time — from `type=gha`, the cache `build-amd64` wrote with `mode=max`
earlier in the same run, at the same commit.

"Rebuilt from the same cache" is a claim, and the job checks it rather than
asserting it. `publish` downloads the same artifact `smoke` ran, reads its
`RootFS.Layers` (the diff IDs — the sha256 of each layer's *uncompressed* tar,
i.e. the filesystem itself), and after the push reads the published amd64
manifest's `rootfs.diff_ids` back out of the registry. They must be equal,
layer for layer and in order. Equal diff IDs mean an identical filesystem:
same base, same wheels, same source.

What it deliberately does not claim is that the published image *is* the loaded
one — the image IDs differ, legitimately, because the config records the
exporter's own metadata. Asserting on those would be asserting on a storage
detail.

### The emulation budget

Measured 2026-09-08 on a GitHub-hosted `ubuntu-latest` runner, cold — no cache
of any kind, every layer built:

| Step | Time |
|---|---|
| `apt-get install curl` | 44 s |
| `uv sync --locked --no-dev` (torch 151.9 MiB aarch64 wheel, 66 packages) | 39 s |
| `RUN python -c "import retrieval_app"` — the genuinely emulated CPU work | 54 s |
| base pull, context, rest | ~5 s |
| **total** | **2 m 22 s** |

Against a 30-minute feasibility budget, so multi-arch went ahead with no
amd64-only fallback. It is cheap because nothing in this image is *compiled* —
it is a wheel install, and qemu only slows the interpreter work.

**If that ever stops being true**, the fallback is one line:
`PUBLISH_PLATFORMS` in the workflow's `env:` block. Trim it to
`linux/amd64`, and the QEMU setup step drops out on its own (it is conditioned
on the platform list) and the verification step keeps working (it handles a
single-platform manifest). Update the table above in the same commit —
`tests/test_ci_workflow.py` ties the built platform list to that one variable,
but nothing can make it tie the documentation to reality except doing it.

The arm64 layers live in their own GHA cache scope (`scope=publish`). They
cannot share `build-amd64`'s: that job writes an amd64-only manifest on every
run, so a shared scope would evict the emulated layers each time and pay the
cold cost forever.

## What a GitHub Release means

The Release is created **last** — after the push and after the layer
verification. That ordering is the contract: *a Release implies a pullable,
gated image*. The reverse is not promised and does not need to be; a `main`
push produces a `sha-` image and no Release at all.

### The body says which contract the image serves

Since `feature-forage-contract` US-003 every Release body carries a line:

```
contract: <version>
```

where `<version>` is the tagged tree's `CONTRACT_VERSION` (`pipeline/contract.py`
at the tagged commit) — never a number typed into the workflow.

The image tag and the wire contract are **independent semvers**
([`contract/GOVERNANCE.md`](../contract/GOVERNANCE.md)), so the mapping between
them has to be stated — and it is stated mechanically rather than typed by a
human. Three steps in `publish` do it, on `v*` tags only:

1. `Read the contract version from the tagged tree` parses `CONTRACT_VERSION`
   out of the tagged commit's `pipeline/contract.py`;
2. `Create the GitHub Release` writes the body from that value;
3. `Assert the Release body advertises the tagged tree's contract version`
   reads the published body back with `gh release view` and fails the run on an
   anchored regex miss.

Emitting and asserting off one value in one job is the point: the claim and its
check cannot drift apart. No version literal appears anywhere in that job's
shell, and `tests/test_ci_workflow.py::TestReleaseContractMapping` keeps it that
way.

Since `search-release` US-004 the body also says **what changed**. Each version
has a **per-version entry** in the docstring under `CONTRACT_VERSION` — one
bullet at column 0 naming the version, continuation lines indented two spaces
([`contract/GOVERNANCE.md`](../contract/GOVERNANCE.md), step 7 of "Bumping the
contract"). Step 1 copies the tagged version's entry into
`${RUNNER_TEMP}/contract-entry.md` with a POSIX `awk` program and fails the run
when there is none: a release with an unannounced contract is the failure it
exists to catch. Step 2 writes the body to a notes file,
`${RUNNER_TEMP}/release-notes.md` — the fixed text with its `contract:` line,
then a `What changed in contract <version>:` heading, then the entry appended
byte-for-byte with `cat`, never interpolated into the shell — and publishes it
with `gh release create --notes-file`. Step 3 checks every line of the entry is
in the published body with a fixed-string `grep`. The version travels between
steps as a step output; the entry travels only as that file.

**`publish` runs nothing from the tagged tree in its job shell, and nothing
from the tree sees the token.** The job *reads* the tagged commit's files —
`pipeline/contract.py`, the contract and its anchor — but runs no `python3`, no
`uv` and no `scripts/` helper from it. That is a narrower claim than "executes
nothing": the tagged `Dockerfile`'s `RUN` steps do execute, inside BuildKit,
which has no `GH_TOKEN`; and on a tag push the workflow file itself is the
tagged copy. The boundary that actually holds is **who can push a `v*` tag**.
`publish` is the one job holding `contents: write`, `packages: write` and a
token, and it pushes the public image, so tag-push rights are publish rights; a
helper script run in the job shell would let a merged docstring change plus a
tag run arbitrary code with that token, which is why none is. A missing entry
is caught earlier than the tag in any case: `test_the_current_contract_version_has_a_docstring_entry` runs
the same `awk` program on the PR.

**If step 3 fails**, the image is pushed and the Release exists but advertises
the wrong contract or is missing a line of its entry — a red run with a wrong
Release rather than a missing one.
`gh release create` refuses a tag that already has a Release, so recovery is
`gh release edit "$TAG" --notes-file <file>` with the corrected body — the entry
extracted locally from the tagged tree (`git show "$TAG":pipeline/contract.py`
through the same `awk` program) so the Release carries it verbatim — or
deleting the Release and re-running the job.

### Cache-integrity upgrade note for the shipped hardening release

**Spec 8 Release-body handoff:** `/metrics.cache` gains `integrity_rejects`.
`storage_oversize_skips` keeps its meaning but can now rise on Valkey as well
as memory, at the new `cache.max_value_bytes` bound (4 MiB by default).
No published contract golden is changed; these additions ride the held 1.3.0
window. The revision rotation orphans old cache keys.

Remove `decode_responses`, `encoding`, `encoding_errors` and `protocol` from
`VALKEY_URL` query options before upgrading: their presence now refuses boot
with a key-only diagnostic, because they can break byte-bounded reads.
Socket timeout tuning remains allowed. Use the same byte bound across all
replicas sharing Valkey; lowering it can reject past larger writes as
`oversize`, which is not by itself tampering. See
[`configuration.md`](configuration.md#the-cache-block) for the memory-sizing
relationship. The constructor-level HMAC machinery lands in US-001;
environment-key wiring and keyless-Valkey health reporting follow in US-002.

### Domain-list upgrade note for the shipped hardening release

**Spec 8 Release-body handoff, the 1.3.0 window:** existing multi-label
`blocked_domains` and `seed_blocklist` entries now cover subdomains; review apex
entries before upgrading, because a multi-tenant apex removes every tenant.
Single-label entries keep matching exactly as before. Bare allowlist entries
stay exact; add a leading dot to opt into the apex and all subdomains. The six
shipped `news_domains` entries now opt in, so `www.bbc.co.uk` gets the one-hour TTL.
Canonical private-name rejection precedes caller denylists (`blocked_domain` →
`private_ip` when both match). GOVERNANCE ruling (h) records the explicit
Example 6 exception; this paragraph is the upgrade announcement, not a claim
that an opt-in compatibility window was implemented.

US-007 adds a **64 KiB raw UTF-8 budget per caller domain list**, configurable
with `policy_domain_entries_max_bytes` (4 KiB–1 MiB). `/retrieve` refuses an
oversized `blocked_domains` list whole with 422 `content_too_large` and reason
`policy_domain_list_too_large`; retrying unchanged cannot help. Allowlists keep
their in-budget prefix, counting invalid entries and over-budget remainders on
`retrieve.policy_invalid_domain_entry`. The operator's denylist cannot be evicted.
`retrieve.policy_suffix_trusted_skip` measures wildcard trusted **and verified**
resolutions; both corresponding `search.*` counters are also declared, with
search drop increments enabled by US-002 and suffix skips permanently zero.
Consumer-size evidence available in this checkout: **none** (no production
request capture); the default is the specified configurable bound, not a claim
about measured production headroom. This bounds encode work, not request-body
admission.

US-002 adds optional `/search` `blocked_domains`, merged after the operator's
`seed_blocklist` using the same directional hostname semantics as `/retrieve`.
Matching results are omitted whole as `blocked_url` before content scanning,
without firing paid fallback even when no result survives. This closes the
previous search bypass of an operator's existing seed policy. Invalid caller
entries increment `search.policy_invalid_domain_entry`; an over-budget list is
refused whole as 422 `search_unavailable` / `policy_domain_list_too_large`.
Like `policy_excluded_all_providers`, that reason is a permanent client error,
not retryable unchanged. The baseline for callers sending neither new field,
with the shipped empty seed list, remains unchanged.

US-005 adds optional `/search` `promptguard_threshold` and reports
`effective_promptguard_threshold` on every search 200. Both fetch routes now
interpret null/omitted threshold as the validated `config.yaml` default, then
cap it with `promptguard_threshold_ceiling`. Shipped 0.85 behavior is unchanged.
**Upgrade in both directions:** a key raised above 0.85 to quiet upload false
positives now **loosens** `/retrieve` and `/search` blocking unless capped; below
0.85 **tightens** them. The old upload-only config knob is gone and the content
cache re-keys. Invalid defaults warn and fall back to 0.85 on the fetch routes,
but `/extract` retains its raw guard, including YAML `true` becoming 1.0.
Consumers should use the effective field as policy, not proof of scanning.

### The Release carries the contract itself

Since `feature-forage-contract` US-004 every `v*` Release carries the OpenAPI pair, and
since contract 1.10.0 (`mcp-tool-contract`) it carries the MCP tool pair too — four assets:

| Asset | What it is |
|---|---|
| `openapi.yaml` | the frozen wire contract at that tag |
| `openapi.yaml.sha256` | its committed anchor — a `sha256sum`-format line naming the basename, so it verifies from any directory |
| `mcp-tools.json` | the served MCP `tools/list` tool objects and accepted protocol versions at that tag |
| `mcp-tools.json.sha256` | its committed anchor, same format |

They are attached by `gh release create` itself, not by a later upload step, so a
Release that exists without them is a failed step rather than a quietly
incomplete Release.

**A Release asset is mutable.** Anyone with write access can replace one
afterwards and nothing on the Release records it. That is the whole reason the
anchor is *committed at the tag*, and why
[`contract/GOVERNANCE.md`](../contract/GOVERNANCE.md)'s Consumers section tells
you to verify against it rather than against another copy. The publish job runs
that verification against the freshly published assets — downloading them back
out of the API into a scratch directory, comparing the downloaded anchor against
the committed one, then running the same `sha256sum -c` a consumer would. The
comparison against the *committed* anchor is the load-bearing half: a tampered
document and anchor replaced together verify perfectly against each other.

The third copy — `/app/contract/openapi.yaml` inside the image — is checked by
the `smoke` job on every run, against the same anchor and against the running
container's own `contract_version`.
The same holds for the MCP pair: the publish job downloads and verifies both
assets against the anchors committed at the tag, and `smoke` checks
`/app/contract/mcp-tools.json` in the image (images older than 1.10.0 are skipped).

## Reproducible builds

`publish` rebuilds the amd64 leg and then asserts its layers are the ones
`smoke` executed. Until US-004 that assertion only held while buildx served
every layer from cache: the first tag cut after a cache eviction failed it
twice, correctly, because two builds of the same commit genuinely produced
different layers.

Two normalizations make a cold rebuild reproducible, and both are required:

| Where | What |
|---|---|
| `.github/workflows/ci.yml` | `SOURCE_DATE_EPOCH` (the commit's committer date) plus `rewrite-timestamp=true` on every building job's exporter — all four compute the epoch with the same script |
| `Dockerfile` | the apt/dpkg logs and `ldconfig`'s `aux-cache` are removed, and the build-time import check runs under `PYTHONDONTWRITEBYTECODE=1` |

The Dockerfile half is there because `rewrite-timestamp` rewrites timestamps in
the layer's tar *headers*; a timestamp written *inside* a file — an apt log
line, a `.pyc`'s recorded source mtime — is out of its reach.

Measured at US-004, two `--no-cache` builds from two checkouts with different
file mtimes, layers compared one at a time: **19 of 19 identical** with both
halves; 16 of 18 with the exporter attribute alone; 7 of 19 with neither.

Two consequences worth knowing:

- **The image ships no bytecode cache.** It never had a usable one under
  timestamp rewriting — the sources read `SOURCE_DATE_EPOCH` while the `.pyc`
  recorded the build clock — so this drops dead files rather than a working
  optimisation. Cost, measured in the image: importing the app takes ~2.3 s
  instead of ~0.9 s, once per container start, against a 120 s health budget.
- **The known bound is one UTC day.** `useradd` stamps a "last changed" day
  count into `/etc/shadow`, so two builds either side of UTC midnight differ in
  that one layer. The parity gate compares two builds of the same run — but
  `publish` starts ~4–6 minutes after `build-amd64`, so a run STRADDLING UTC
  midnight can genuinely trip the gate on this layer (verifier correction
  2026-09-11: "unaffected" was too strong; exposure ≈0.3–0.5% of runs). A
  parity failure within ~10 minutes of 00:00 UTC: check the two `passwd`-layer
  timestamps FIRST, and re-run — that one is not a finding. A "rebuild this
  image next year and get the same digest" claim would also not hold, and is
  not made. Note also the clamp precondition: `rewrite-timestamp` CLAMPS
  timestamps newer than `SOURCE_DATE_EPOCH` down to it — it does not raise
  older ones — so reproducibility assumes checkout mtimes postdate the commit
  (always true in CI checkouts; not necessarily for a hand-built tree with
  backdated mtimes).

A cold publish is therefore expected to pass. The **first** one to do so will be
whichever release is cut after this change — until then the fix is proven
locally and by the workflow-shape tests, not by a live cold publish.

## Cutting a release

```
git switch main && git pull
# make sure every required gate is green for the commit you are about to tag
git tag v0.9.1-rc
git push origin v0.9.1-rc
```

Then watch the run. The tag push triggers the full workflow; `publish` is the
last job.

**At the release cut, move the egress overlay's image with the fragments.** `compose/egress.yml`
takes its image from `FORAGE_EGRESS_IMAGE`, which defaults to the forage release the fragments pin.
It was *required* (no default) until the v1.6.0 release prep, the first release with contract
1.11.0, set the default to `ghcr.io/washingbearlabs/forage:1.6.0`. On every later release move it
in the same commit as the two fragment pins: `tests/test_compose_fragments.py` fails while the
default and the pins disagree.

## When something goes wrong

**A gate fails.** Nothing was pushed — `publish` never started. Fix, and push a
new tag; do not move the old one.

**The push itself is interrupted.** buildx uploads blobs, then the per-platform
manifests, then the index — and a registry tag only moves when the index lands.
An interrupted push therefore leaves orphan blobs rather than a half-formed
tag. Re-running the same tag re-pushes and skips every blob the registry
already holds, so **re-running a failed publish is safe**.

**The layer verification fails after the push.** The tags exist but point at an
image that was never gated, the run is red, and the Release step never ran.
Treat those tags as untrusted: **a red publish is not a release.** Investigate
before re-running — a genuine mismatch means the publish build did not come
from the cache the gates filled, which is a finding, not a flake.

**The Release step fails after a successful push.** The image is live and the
Release is missing or wrong. The direction that would matter — a Release
advertising an image nobody can pull — is the one the ordering rules out.
Whether re-running helps depends on which step failed; the announcement steps
split two ways:

- **`gh release create` itself failed (network, API) with a correct entry.**
  Re-running the job is safe: the push skips every blob the registry already
  holds and the Release is created on the second pass.
- **The extractor found no entry, or the read-back found the wrong one.** A
  re-run reads the same immutable tagged tree and fails the same way. If the
  docstring entry is correct and only the extraction or read-back misfired,
  extract the entry locally from the tagged tree and repair the Release body
  with `gh release edit "$TAG" --notes-file <file>`; the tags stay. If the
  docstring entry is wrong or missing, no re-run can help: withdraw the tag
  (see "Withdrawn tags" above) and cut the next patch version with the
  corrected entry.

## Required status checks

**Registered** — measured against the branch-protection API on 2026-09-11, not
assumed. The deferral this section used to describe (Free plan + private
repository → `403 Upgrade to GitHub Pro or make this repository public`, recorded
in [`docs/bootstrap-notes.md`](bootstrap-notes.md)) ended at the US-008 public
flip, and the settings were applied then; this section was simply not updated
with them.

`smoke-arm64` joined the `publish` gates after that measurement: it has to be added
to branch protection by the owner.

On `main`:

| Setting | Value |
|---|---|
| Required status checks | `lint`, `typecheck`, `test`, `build-amd64`, `secret-grep`, `smoke`, `smoke-arm64` — the seven `publish` hangs off |
| Pull request required | yes (`required_approving_review_count: 0` — a solo maintainer cannot approve their own PR) |
| Force pushes / deletions | blocked |
| Strict (up-to-date before merge) | off |

`.github/pull_request_template.md` states that list to contributors, and
`tests/test_governance_docs.py` ties its sentence to the workflow's own
`publish` `needs:` so the document cannot fall behind a seventh gate.

The complementary control remains that the gates are `needs:` edges rather than
merge policy: nothing can be published over a red gate whether or not a human
can merge over one.
