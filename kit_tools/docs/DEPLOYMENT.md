<!-- Template Version: 2.0.0 -->
<!-- Seeding:
  explorer_focus: infrastructure, operations
  required_sections:
    - "Deployment Procedure"
  skip_if: no-infrastructure
-->
# DEPLOYMENT.md

> **TEMPLATE_INTENT:** Document deployment procedures and rollback processes. How to ship safely.

> Last updated: 2026-10-06
> Updated by: Claude (86M default ruling)

---

## Overview

Forage ships as one container image, `ghcr.io/washingbearlabs/forage`, and nothing in this
repository deploys it anywhere: CI builds, gates, and publishes the image to GHCR, and
deployment is a **consumer-side pull-and-pin**. The operator's unit of deployment is an
image tag (`X.Y.Z` from a `v*` git tag, `sha-<short>` from a push to `main`, `latest` for
the newest non-pre-release; any tag containing `-` is a pre-release and gets only its exact
tag). A green `publish` job proves that every gate it `needs:` (`lint`, `typecheck`, `test`,
`build-amd64`, `secret-grep`, `smoke`, `smoke-arm64` and `egress-conformance`) passed on that commit; the published amd64
layers are byte-identical to the tarball `smoke` executed; the published image config
carries no secret-shaped string; and, for `v*` tags, the Release body names the contract
version and the Release assets verify against the committed `contract/openapi.yaml.sha256`
anchor. The arm64 leg is built under qemu but never executed by CI. `docs/releases.md` is
the authoritative account of the tag scheme and what a green publish proves; how the image
is built and gated lives in `kit_tools/docs/CI_CD.md`.

What the operator owns: network placement (authentication is off unless `FORAGE_API_TOKEN` is set, and then guards every endpoint but `/health`),
secrets injected at runtime, the `forage-model-cache` volume, and the companions (SearXNG
for `/search`, optionally Valkey for the content cache). See `kit_tools/arch/INFRA_ARCH.md`
for the shape of the deployment and `kit_tools/arch/SECURITY.md` for the posture.

---

## Environments

There is one artefact and no staging environment in this repository. The environments that
exist, in the order a change passes through them:

| Environment | What it is | Image | Notes |
|-------------|------------|-------|-------|
| CI `smoke` | Ephemeral pre-publish run on `ubuntu-latest` | `forage:ci` (amd64 tarball) | Started with **no environment at all**, so it exercises the weights-free degraded path; `contract_smoke.py --image forage:ci` must pass within 120 s |
| GHCR | The published registry | `ghcr.io/washingbearlabs/forage:<tag>` | Public, anonymous pulls; `publish` runs only on pushes to `main` and `v*` tags, after every required gate |
| Reference deployment | `compose/minimal.yml` and `compose/full.yml` | pinned tags in the fragments | The shape this document describes; runs on any Docker host on a private network |
| Poppy (downstream) | The consuming agent's own private network | Poppy's in-tree copy, until Poppy spec 6 pins a published image | Out of scope here except for the coexistence rule below |

**Coexistence rule (temporary).** Until Poppy pins a published Forage image, Poppy's
in-tree `services/retrieval` copy remains the deployed source of truth and the two copies
coexist. Any fix to `services/retrieval/`, `config/searxng/`, or `tests/retrieval/` on
either side is replayed by hand onto the other, and the Poppy source commit in the "Pin
record" table of `docs/bootstrap-notes.md` (currently `f73e209165e7c74a3a91024caf4ae8f0f9c0036a`)
is updated. Two further constraints (`CLAUDE.md` invariant 2 and the pin record): never push an image built from
Poppy's `services/retrieval/Dockerfile` (it still carries `ARG HF_TOKEN`), and do not point
Poppy at this image before its `env_file` becomes `required: true`, or production silently
drops to memory-cache mode. Full text: `CLAUDE.md`, "Coexistence with Poppy".

---

## Prerequisites

- A Docker host with `docker compose` on a **private network** (a bridge network, a
  host-local port, or a VPN). Forage binds `127.0.0.1:8020` in the reference fragments and
  that binding is the only access control; see the "Deployment posture" note in `README.md`.
- A weights source, or a decision to run without one: an `HF_TOKEN` (fine-grained read
  token on an account that has accepted the Meta license for the default
  `meta-llama/Llama-Prompt-Guard-2-86M`, which needs its own gated-access grant; a
  22M-only grant boots degraded unless `FORAGE_MODEL_ID=meta-llama/Llama-Prompt-Guard-2-22M`
  opts back to the smaller model), or a reachable oras mirror via
  `FORAGE_WEIGHTS_MIRROR` plus `FORAGE_MIRROR_TOKEN` (the default mirror
  `ghcr.io/washingbearlabs/forage-weights` is private to WashingBearLabs). With neither,
  Forage runs in the supported, loud, `degraded` mode. `docs/weights.md` covers all of this.
- A `SEARXNG_SECRET` for the companion (`head -c 32 /dev/urandom | base64`); the SearXNG
  container refuses to start without one.
- For the verification steps: a checkout of this repository at the same tag you are
  deploying (for `git show` and the smoke scripts, which are not shipped in the image), `uv`,
  and optionally `gh`.
- Where each variable is set and what it defaults to: `kit_tools/docs/ENV_REFERENCE.md` and
  `docs/configuration.md`.

---

## Pre-deploy Checklist

1. **Pick a tag.** The current release is `v1.5.0` / contract `1.9.0`,
   published 2026-12-27 and verified (`v1.6.0` / contract `1.11.0` is prepared and not yet
   published; the compose fragments already pin it). Pin its full semver (`1.5.0`) or the `@sha256:` digest
   recorded in `docs/releases.md` (v1.5.0: `sha256:9ad02622e4deed388c8b34a0da09d2ef85f174beeddcbae032edaa14374946ee`; v1.4.0: `sha256:d305bbbe223e13479f8a119540714d2277fe3e13c38dcf426729cd8c10019036`; v1.2.2: `sha256:5cb60943b99da45829613cde1f8286bdb4b72866210aa2146ca0cc5233569365`);
   never pin `latest`, and treat `sha-<short>` tags from `main` as unreleased.
   Neither v1.2.0 (default model rejected) nor v0.9.2-rc (cold parity failure)
   is suitable for deployment.
   `release-1-3-0` US-005's owner sequence records the verified `latest` / `1.3` / `1.3.0`
   digest equality after publication.
2. **Confirm the tag published green.** The tag's workflow run must show `publish` green
   and, for a `v*` tag, a GitHub Release carrying `openapi.yaml`, `openapi.yaml.sha256`, and
   a `contract: X.Y.Z` line in its body. A red `publish` after a push means the tags exist
   but are untrusted ("a red publish is not a release", `docs/releases.md`).
3. **Pull and verify the image yourself.** The in-image contract is read back and checked
   against the anchor committed *at the same tag*, never against another copy
   (`contract/GOVERNANCE.md`, Consumers). The history grep uses the same four patterns as
   CI's `secret-grep` job, including the name-only `FORAGE_CACHE_HMAC_KEY` pattern.

   ```bash
   TAG=1.3.0
   docker pull ghcr.io/washingbearlabs/forage:$TAG
   docker run --rm --entrypoint cat ghcr.io/washingbearlabs/forage:$TAG /app/contract/openapi.yaml > openapi.yaml
   docker run --rm --entrypoint cat ghcr.io/washingbearlabs/forage:$TAG /app/contract/openapi.yaml.sha256 > openapi.yaml.sha256
   git show v$TAG:contract/openapi.yaml.sha256 | cmp - openapi.yaml.sha256   # anchor from the same tag
   sha256sum -c openapi.yaml.sha256                                          # macOS: shasum -a 256 -c
   docker history --no-trunc ghcr.io/washingbearlabs/forage:$TAG | grep -Ei 'HF_TOKEN|hf_[A-Za-z0-9]{20,}|FORAGE_BRAVE_API_KEY|FORAGE_CACHE_HMAC_KEY'   # must print nothing
   ```

   `gh release download v$TAG --pattern 'openapi.yaml*'` is the alternative route to the
   same two files. The anchor at `HEAD` is
   `492fcb51f589847aa86d256801b76e059e761408d19fa6ee0ad2336842e3331c`.
4. **Check contract compatibility.** The image tag and `contract_version` are independent
   semvers — image `1.6.0` serves contract `1.11.0`. Compare the consumer's expected MAJOR
   against `info.version` in the `openapi.yaml` you just extracted; a MAJOR mismatch means
   **do not deploy** (the consumer is expected to refuse activation, `CLAUDE.md`
   invariant 4). Compare contracts, never `sanitizer_revision`, which has deliberately
   diverged from Poppy's sixty-one times (`docs/bootstrap-notes.md` keeps the record).
5. **Confirm the weights source is reachable** from the host: an `HF_TOKEN` with gated-repo
   access, or mirror credentials. Weights are fetched at runtime, so a wrong token is a
   `degraded` boot, not a failed one.
6. **Confirm `compose/.env`** holds `HF_TOKEN` and `SEARXNG_SECRET`, plus
   `FORAGE_SEARCH_PROVIDERS` and `FORAGE_BRAVE_API_KEY` only if you enable the Brave
   fallback (it is gitignored), and that no variable is being passed inline with `-e`.
   For a contract-1.3.0 Valkey deployment, supply `FORAGE_CACHE_HMAC_KEY` alongside
   `VALKEY_URL`; full compose supplies the URL and passes the key from this file.
   Follow the [CSPRNG recipe](../../docs/configuration.md#credential-handling-for-forage_cache_hmac_key).
   For first enable or rotation on an existing fleet: **stop every replica, change
   the key, start**; mixed keys or keyed/keyless replicas delete each other's entries.
7. **Confirm placement.** The `127.0.0.1:8020:8020` binding stays unless you have put your
   own access control in front; SearXNG and Valkey publish no ports at all.

---

## Deployment Procedure

### Compose path (reference)

Both fragments are standalone (no `extends`), validated by CI's `lint` job with
`docker compose config -q`, and share the fixed-name volume `forage-model-cache`. **They
pin `ghcr.io/washingbearlabs/forage:1.6.0` and
`ghcr.io/washingbearlabs/forage-searxng:0.1.1-rc`.** The companion is published;
`1.6.0` is **not yet published** (pulls fail with `manifest unknown` until the `v1.6.0` tag
publishes); `1.5.0` was published 2026-12-27 and verified (its merge-to-publication window, PR #68 merged
as `7643950` and tagged at `5b74487`, is closed); `1.4.0` was published 2026-10-11 and verified (its merge-to-publication window, PR #48 merged as `49de6cc`, is closed); `1.2.2` was published 2026-10-04 and verified (index
`sha256:5cb60943b99da45829613cde1f8286bdb4b72866210aa2146ca0cc5233569365`; its window, PR #36 merged as `c213bbf`, is closed). `1.2.1` remains published and
verified; never roll back to withdrawn v1.2.0.

| Fragment | Starts | Env it needs | Cache mode |
|----------|--------|--------------|------------|
| `compose/minimal.yml` (project `forage-minimal`) | `forage` + `searxng` | `HF_TOKEN`, `FORAGE_SEARCH_PROVIDERS`, `FORAGE_BRAVE_API_KEY` (bare pass-through, genuinely unset if absent), `SEARXNG_SECRET` (required-or-fail) | in-memory; `VALKEY_URL` is deliberately absent |
| `compose/full.yml` (project `forage-full`) | `forage` + `searxng` + `valkey` (`valkey/valkey:8` digest-pinned, 8.1.10) | the same, plus `FORAGE_CACHE_HMAC_KEY` (bare passthrough, Forage only) for signed caching at contract 1.3.0 | `VALKEY_URL=redis://valkey:6379/4` as a literal; Valkey persists to `forage-valkey-data` (`--save 60 1`, no password, no ports). Without the key, a 1.3.0 service is `degraded: cache_unauthenticated` even when reachable |

Common to both: `forage` publishes only `127.0.0.1:8020:8020`, runs with
`restart: unless-stopped`, `mem_limit: ${FORAGE_MEM_LIMIT:-1536m}` (default `1536m`, sized for the 86M)
and `cpus: ${FORAGE_CPUS:-0}` (`0` omits the CPU cap), mounts `forage-model-cache:/app/model-cache`,
and leaves `SEARXNG_URL` unset so the built-in default `http://searxng:8080` resolves to the
companion by service name (the name `searxng` is load-bearing). There is no `depends_on`:
Forage starts without SearXNG and reports `/search` failures
honestly as `searxng_unavailable`.

Size the host and deliver runtime knobs using
[`docs/configuration.md` § Sizing the container](../../docs/configuration.md#sizing-the-container).
The fragments require Docker Compose v2 (Compose Spec; verified v2.40.3);
they do not mount `config.yaml`, so tuning requires the documented full-file bind mount.

Both fragments ship `curl -fsS -o /dev/null http://127.0.0.1:8020/health`,
every 30 s, timeout 5 s, three retries and start period 30 s. This is **liveness
only**, not classifier readiness: `/health` always returns 200 and the body is
discarded. Never gate traffic, `depends_on: service_healthy`, or a consumer's
activation on it; read `/health`'s `promptguard_loaded` / `degraded_reasons` plus
`/metrics` `search.unscanned_results`. Plain Compose does not restart unhealthy
containers; `restart:` reacts to process exits.
The probe calls `/health`, which pings the cache when due, detecting
`cache_connected` recovery within one probe interval even without traffic.
A reconnect can take 2 s of the 5 s probe timeout. With Valkey down, at most one
reconnect WARNING and one `reconnect_failures` increment occur per probe for as
long as it stays down: one per probe on connection refused, about one per two
on connect timeout. That is the down-Valkey heartbeat, not flapping unless
`reconnect_successes` climbs too.

```bash
cd /path/to/Forage/compose
{ echo "HF_TOKEN=hf_..."; echo "SEARXNG_SECRET=$(head -c 32 /dev/urandom | base64)"; } > .env
docker compose -f minimal.yml up -d        # or: docker compose -f full.yml up -d
curl -s http://127.0.0.1:8020/health | jq
```

`docker compose down -v` deletes the weights volume; use `down` without `-v` for a routine
stop.

#### GPU host (overlay)

`compose/gpu.yml` is an overlay, not a third fragment: it has no image and no ports and is merged
onto either base. Prerequisites: amd64, NVIDIA driver ≥ 580 (cu130), the NVIDIA Container Toolkit,
Docker Compose ≥ 2.30. A missing Toolkit fails at `compose up`, not as a degraded boot.

```bash
cd /path/to/Forage/compose
docker compose -f minimal.yml -f gpu.yml up -d     # or: -f full.yml -f gpu.yml
curl -s http://127.0.0.1:8020/health | jq '{degraded_reasons, promptguard_device, promptguard_requested_device}'
```

It requests one `nvidia` GPU, sets `FORAGE_DEVICE=cuda` and `FORAGE_DEVICE_FALLBACK`
(`${FORAGE_DEVICE_FALLBACK:-cpu}`; `refuse` makes the service refuse to start without a usable GPU),
and sets `mem_limit: ${FORAGE_MEM_LIMIT:-3072m}`, which is **provisional** until measured on a GPU
host. GPU memory is not reserved and the GPU is shared and non-isolated: no multi-tenant hosts, keep
the loopback binding. Full guide: [`docs/configuration.md` § Installing on a GPU
host](../../docs/configuration.md#installing-on-a-gpu-host).

### Plain `docker run` path

```bash
docker run --rm -p 127.0.0.1:8020:8020 \
  --env-file ./forage.env \
  -v forage-model-cache:/app/model-cache \
  -v "$PWD/config.yaml:/app/config.yaml:ro" \
  ghcr.io/washingbearlabs/forage:1.6.0
```

The env file carries `HF_TOKEN` and, if you run a Valkey, `VALKEY_URL`; only a *fully
unset* `VALKEY_URL` selects memory mode, so do not set it to an empty string. Without a
compose network there is no service called `searxng`, so set `SEARXNG_URL` in the env file
to wherever your SearXNG runs. The `config.yaml` mount is optional; a missing file logs a
warning and every key falls back to its code default, while a malformed `extraction:` or
`cache:` block fails the boot loudly.

### Post-deploy verification

1. **Read the `/health` body.** It always returns HTTP 200; the truth is in the body
   (`CLAUDE.md` invariant 5). On the first boot against an empty volume, expect
   `status: "degraded"` with `degraded_reasons: ["promptguard_unavailable"]` while the
   weight set downloads (~1.1 GiB for the default 86M; the 22M's ~270 MiB measured 19 s cold, 9 s warm on the reference envelope (1 vCPU / 1 GB),
   configurable via `FORAGE_CPUS` / `FORAGE_MEM_LIMIT` — see `docs/configuration.md` § Sizing the container).
   Once weights land, expect `promptguard_loaded: true`,
   `capabilities.search_sanitization: 1`, `contract_version` matching the image's own
   contract (`"1.11.0"` for `v1.6.0`; `"1.9.0"` for `v1.5.0`; `"1.5.0"` for `v1.4.0`; `"1.3.0"` for `v1.2.2` and `v1.2.1`), and
   `cache_backend` reading `valkey` (with `cache_connected: true`) under `full.yml` or
   `memory` under `minimal.yml`. A failed acquisition retries in the background at 30 s,
   doubling to a 600 s ceiling with +/-20% jitter, forever; it converges in place without a
   restart once the token or network is fixed.

   At contract 1.3.0, full compose additionally needs a usable
   `FORAGE_CACHE_HMAC_KEY`: expect `capabilities.cache_hmac_key: 1` and no
   `cache_unauthenticated`. Without it that reason persists after weights load and
   Valkey connects. Memory mode needs no signing key. Credential presence may also
   add `brave_api_key`; the capability map is not limited to sanitization.

   ```bash
   curl -s http://127.0.0.1:8020/health | jq
   curl -s http://127.0.0.1:8020/health | jq .promptguard_loaded
   ```

2. **Read `/metrics`** (typed JSON, not Prometheus). `model.fetch_in_progress` and
   `model.retries_scheduled` tell downloading from waiting-out-backoff from wedged, which
   `/health` alone cannot; `model.fetch_failures` climbing with `weights_fetch_failed`
   lines in `docker logs` means the token or mirror is wrong.

   ```bash
   curl -s http://127.0.0.1:8020/metrics | jq .model
   curl -s http://127.0.0.1:8020/openapi.json | jq -r .info.version   # 1.11.0 on v1.6.0
   ```

3. **Run the contract smoke** from a checkout at the deployed tag. It polls `/health` until
   it answers 200 *and* reports the status you asked for (default budget 120 s), validates
   the body against `HealthResponse`, checks `contract_version` against the checkout's
   `pipeline/contract.py`, checks `/metrics` reports the same version, and with `--image`
   reads `/app/contract/openapi.yaml` out of the image and hashes it against the anchor
   `--anchor` names (default: the checkout's committed `contract/openapi.yaml.sha256`).
   Pick `--expect-status` by how the container was started: `degraded` (the default, what
   CI uses) for one with no token or weights, `healthy` for one started with them (an
   `--env-file` carrying `HF_TOKEN`, or the mirror), **and an operational cache**.
   At contract 1.3.0 a Valkey-backed container also needs a usable
   `FORAGE_CACHE_HMAC_KEY` in that runtime env file; reachable-but-unsigned Valkey
   cannot become healthy. The healthy mode inverts the status,
   `promptguard_unavailable` and `search_sanitization` checks — raise `--timeout-seconds`
   for a cold weights fetch. Take the anchor from the committed file at the tag
   (`git show` or a clean checkout), never from the Release assets or the image. Exit `0`
   prints a PASSED line naming the mode it checked —
   `Contract smoke PASSED: degraded, honest, and on-contract.` or
   `Contract smoke PASSED: healthy, honest, and on-contract.`; exit `1` prints one
   `::error::` line per violation. Both flags ship from `v1.1.0`; a checkout at an older
   tag has neither and asserts only the weights-free contract.

   ```bash
   TAG=1.3.0
   git show v$TAG:contract/openapi.yaml.sha256 > anchor-v$TAG.sha256   # the committed anchor at the tag
   # container started with no token or weights
   uv run python contract_smoke.py --base-url http://127.0.0.1:8020 \
     --expect-status degraded --anchor anchor-v$TAG.sha256 \
     --timeout-seconds 120 --poll-interval-seconds 2 \
     --image ghcr.io/washingbearlabs/forage:$TAG
   # Weights and operational cache; for Valkey at contract 1.3.0, the container's
   # runtime --env-file must also carry FORAGE_CACHE_HMAC_KEY (not a CLI argument).
   # Healthy, with room for a cold fetch:
   uv run python contract_smoke.py --base-url http://127.0.0.1:8020 \
     --expect-status healthy --anchor anchor-v$TAG.sha256 \
     --timeout-seconds 600 --poll-interval-seconds 2 \
     --image ghcr.io/washingbearlabs/forage:$TAG
   ```

4. **Smoke the companion image** if you changed its pin. `searxng_smoke.py` runs five
   hermetic phases against a throwaway container (secret required, JSON envelope, request
   budget, limiter on with Valkey, limiter inert without) and exits `0`/`1`; `--live` swaps
   in the advisory real-engine probe, `--keep` leaves the containers up for debugging. It
   tests the image, not your running deployment.

   ```bash
   uv run python searxng_smoke.py --image ghcr.io/washingbearlabs/forage-searxng:0.1.1-rc
   ```

For anything that does not come up clean, `kit_tools/docs/TROUBLESHOOTING.md` is organised
by symptom, and `kit_tools/docs/MONITORING.md` explains each `/health` field and `/metrics`
counter.

---

## Upgrading

1. Verify the new tag (Pre-deploy Checklist, steps 1 to 4).
2. Change the `image:` pin in the fragment you run; the companion has its own tag lane
   (`searxng-v*` publishes `ghcr.io/washingbearlabs/forage-searxng`) and its own bump
   procedure in `docs/searxng.md`.
3. Recreate and re-verify.

   ```bash
   docker pull ghcr.io/washingbearlabs/forage:1.0.1
   docker compose -f minimal.yml up -d
   curl -s http://127.0.0.1:8020/health | jq
   ```

Things that change across versions and are expected, not bugs:

- **`sanitizer_revision` rotates** whenever one of the eight hashed `pipeline/*.py` files,
  the pinned model revision, or `promptguard_threshold` changes. The revision is an input
  to Forage's own content-cache key, so every cached entry becomes a miss after the
  upgrade, and any consumer cache keyed on it must flush too. Every rotation is recorded
  with before/after values in `docs/bootstrap-notes.md` (six so far).
- **`contract_version` bumps** are governed by `contract/GOVERNANCE.md`: a MAJOR means the
  consumer refuses activation until it is updated; MINOR and PATCH move bytes the consumer
  may have vendored, so re-vendor the contract by the procedure there.
- **The weights revision moves** only when a maintainer re-vendors (`docs/weights.md`,
  "Re-vendoring": pick the upstream sha, update `model_fetcher.DEFAULT_MODEL_REVISION`
  for the default model, run `uv run python -m scripts.vendor_weights --model-id <id> --revision <sha>`, commit any constant change and
  `weights_manifest.json` together, record the rotation). For the operator that means the
  next start is cold again (a fresh fetch into `hub/`, ~1.1 GiB for the 86M). Drop any
  `FORAGE_MODEL_REVISION` override when upgrading: an override that does not match the
  selected model's manifest entry refuses before a snapshot lookup
  (`weights_revision_unpinned`), by design.
- **`VALKEY_URL` and the `/extract` gate (`FORAGE_EXTRACT_ROUTE_ENABLED`, else
  `extract_route_enabled`) are read once at start**, so changing either needs a container
  restart, not just an edit.
- **`FORAGE_CONFIG_OVERLAY` is read once at start** too, and so is the file it names. Mount the
  overlay `:ro`; a defective one refuses the boot with a closed `overlay_*` token.

---

## Rollback

There is no in-repo rollback mechanism and registry tags are treated as immutable by
policy; a rollback is a re-pin.

1. Set the `image:` line back to the previous verified tag.
2. Recreate: `docker compose -f minimal.yml up -d` (or `full.yml`).
3. Re-verify: `curl -s http://127.0.0.1:8020/health | jq`, and read `promptguard_loaded`,
   `cache_backend`, and `contract_version`.

What the exploration supports about state across a rollback:

- **The model-cache volume** is keyed by revision. A rollback between two tags that share
  the same `DEFAULT_MODEL_REVISION` is a warm, network-free start. Across a revision
  change, the volume layout keeps one `snapshots/<revision>/` tree per revision under
  `hub/` and nothing sweeps `hub/`, so the older set is normally still there; but a warm
  rollback across revisions is not something CI or the docs verify, so budget for a cold
  re-fetch (~1.1 GiB for the 86M, ~270 MiB for the 22M). Losing the volume entirely costs a re-download, never a rebuild.
- **There is no database**, so there are no migrations to reverse. Content-cache entries
  written under the newer `sanitizer_revision` simply become misses; under `full.yml` they
  persist harmlessly in the `forage-valkey-data` volume and are never read again.
- **A weights rollback** on the maintainer side is a revert of the one commit that moved
  the constant and the manifest, then a redeploy; old mirror tags are never deleted.
- **Never move or re-cut a tag.** A bad release is superseded by a new patch tag; a tag
  whose `publish` went red after the push is withdrawn (git tag deleted and GHCR package
  version deleted, the `v0.9.2-rc` precedent). `docs/releases.md`, "When something goes
  wrong", has the maintainer-side recovery for each failure.

---

## MCP surface

Off by default. To serve `/mcp`, set `FORAGE_MCP_ENABLED=1` in the container environment and a
`FORAGE_API_TOKEN` (without a token boot logs a WARNING). A client reaching Forage by a compose
service name needs that name in `mcp.allowed_hosts`, added through `FORAGE_CONFIG_OVERLAY`. The
stdio relay runs inside the container with `docker exec -i`. Full procedure:
[`docs/mcp.md`](../../docs/mcp.md).

---

## Egress proxy

Off by default, and not part of either standalone fragment. `compose/egress.yml` is an **overlay**:
merge it onto `minimal.yml` (or `full.yml`), name both `-f` files, pass `--profile egress`, and run from
the repository root. It adds `egress-keygen` (a one-shot that writes the registry key) and
`egress-proxy` (`python -m egress serve`, the only service on the outbound bridge, `mem_limit: 256m`),
and gives `forage` read access to the proxy's admin socket so `/health` and `/metrics` can report it.

```bash
docker compose -f compose/minimal.yml -f compose/egress.yml --profile egress up -d
```

Every overlay service takes its image from `FORAGE_EGRESS_IMAGE`, which defaults to
`ghcr.io/washingbearlabs/forage:1.6.0`, the same release the fragments pin and the first carrying
contract 1.11.0 (**not yet published**: the pull fails with `manifest unknown` until the `v1.6.0` tag
publishes). Set it only to run another image at or after that release, and then put it on every
command (`run`, `restart`, `down`), because Compose interpolates every service before it applies
profiles. Images before `1.6.0` have no `egress/` package. Passing the
file without the profile starts no proxy, and `/health` reports `egress_proxy_unavailable` on purpose.
The proxy reaches private and LAN addresses by default; narrow `egress.allowed_hosts` to change that.
Socket groups, key rotation, volumes created by an older image and the refusal tokens are in
[`docs/egress.md`](../../docs/egress.md); the conformance job that proves the refusals is in `docs/CI_CD.md`.

---

## Secrets

Secrets enter at **runtime only**. The `Dockerfile` declares no `ARG` of any kind, because
a build argument is recorded in layer history and readable with `docker history --no-trunc`
from any registry the image reaches; `tests/test_dockerfile.py` and CI's `secret-grep` job
both keep it that way (`CLAUDE.md` invariant 2). Forage reads no secret store at boot; the
container environment is the only channel.

The credential-bearing variables Forage itself reads are `HF_TOKEN`, `FORAGE_MIRROR_TOKEN`,
`FORAGE_BRAVE_API_KEY`, `VALKEY_URL` (which may embed a password), and
`FORAGE_CACHE_HMAC_KEY` (the CSPRNG-generated cache-signing key); the companion additionally needs
`SEARXNG_SECRET`. Provide them through `compose/.env`, `--env-file`, or your secret store,
never as an inline `-e` flag (shell history, `ps`). Remember that `docker inspect` shows a
container's full environment to anyone who can reach the Docker socket, and that rotating
`VALKEY_URL` means a restart because it is read once. For the signing key, stop
**all** replicas first, replace the key everywhere, then start; never roll different
keys across the shared cache. None of these values ever reach a
log line: `cache.py` and `model_fetcher.py` log closed reason vocabularies, and the
entrypoint prints nothing. The vendoring credentials (`GHCR_USER`, `GHCR_TOKEN`,
`GITHUB_TOKEN`) are human-only and never given to CI. Details: `kit_tools/arch/SECURITY.md`
and `kit_tools/docs/ENV_REFERENCE.md`.

---

## Resource Envelope

Reference figures, measured or declared in the repository; they are a starting point, not a
guarantee under your traffic.

| Resource | Reference figure | Source |
|----------|------------------|--------|
| Host | Reference envelope (1 vCPU / 1 GB), configurable via `FORAGE_CPUS` / `FORAGE_MEM_LIMIT`; 19 s cold weights boot, 9 s warm, not classify latency | `docs/configuration.md` § Sizing the container |
| Container memory | `mem_limit: ${FORAGE_MEM_LIMIT:-1536m}` (default `1536m`): 512 MiB parent + 405 MiB 86M resident delta + 384 MiB pypdf child + 32 MiB cache + 64 MiB provisional classifier working set = 1397 MiB, 139 MiB margin at reference defaults (the 22M opt-out is 992 MiB and fits `1024m`) | `compose/*.yml`; `docs/configuration.md` § Sizing the container |
| Weights volume | ~1.1 GiB for the default 86M (`model.safetensors` is 1,115,268,200 bytes); ~270 MiB for the 22M (283,347,432 bytes); a mirror pull needs roughly 2.2x the manifest bytes free during the fetch | `docs/weights.md` |
| Image | single stage; arm64 ~348 MB with CPU torch (recorded), amd64 ~3.14 GB compressed, ~5.96 GB on disk with CUDA torch (CI-measured) | `Dockerfile`, CI notes |
| Concurrency | one uvicorn worker; `/extract` concurrency pinned at 1 with queue depth 1 (excess is a 429 `busy`); `/retrieve` fetches time out at 30 s and cap bodies at 10 MiB | `config.yaml`, `pipeline/stage5_url_audit.py` |

Counters in `/metrics` are in-process and per container; if you run more than one
replica, aggregate them yourself.

---

## Monitoring

- **Logs:** `docker logs <container>`. Nothing configures the root logger, so only
  WARNING and ERROR lines from Forage reach the stream (plus uvicorn's own per-request
  access lines); the `weights_*` markers and the closed cache vocabulary are the lines to
  grep for. The entrypoint prints nothing by design.
- **Metrics:** `GET /metrics`, JSON only; there is no Prometheus exporter, OpenTelemetry,
  or hosted APM in the repository. Poll it with your own tooling.
- **Alerts:** none are defined in this repository. The image ships no `HEALTHCHECK`; both compose fragments declare a status-only liveness probe.
  `/health` is always 200; the body, not Docker's health column, is where degradation shows.

`kit_tools/docs/MONITORING.md` has the field-by-field reference and the alert-worthy
signals; `kit_tools/docs/TROUBLESHOOTING.md` maps each symptom to its remedy.
