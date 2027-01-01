<!-- Template Version: 2.0.0 -->
<!-- Seeding:
  explorer_focus: infrastructure, operations
  required_sections:
    - "Pipeline Overview"
  skip_if: no-ci
-->
# CI_CD.md

> **TEMPLATE_INTENT:** Document build pipelines, deployment triggers, and automation. How code gets to production.

> Last updated: 2026-12-27
> Updated by: Claude (transport-rollout US-006: transport smoke, two contract-smoke runs)

---

## Overview

**CI/CD Platform:** GitHub Actions — GitHub-hosted `ubuntu-latest` runners, no matrix, no self-hosted runners
**Pipeline Config:** `.github/workflows/ci.yml` — one workflow file, about 2,300 lines, twelve jobs in two lanes
**Dashboard:** https://github.com/WashingBearLabs/Forage/actions (there is no status badge in `README.md`)

Everything lives in one file on purpose: `needs:` cannot span workflow files, and the whole
point of the chain is that `publish` hangs off every gate at once. There is no continuous
*deployment*. CI ends at a published image on GHCR (`ghcr.io/washingbearlabs/forage`), and
putting that image into service is the consumer's pull-and-pin, described in
`docs/releases.md` and `kit_tools/docs/DEPLOYMENT.md`. The workflow's shape is itself under
test: `tests/test_ci_workflow.py` evaluates its `if:` expressions and asserts roughly 190
properties (SHA pins, permissions, gate edges, banned triggers) on every `uv run pytest`.

Related docs, cross-referenced rather than repeated here: `kit_tools/arch/INFRA_ARCH.md`
(image, registry, tag scheme), `kit_tools/arch/SECURITY.md` (supply chain),
`kit_tools/docs/MONITORING.md` (the smoke probes as operator tools),
`kit_tools/docs/LOCAL_DEV.md` (running the gates locally), and
`kit_tools/testing/TESTING_GUIDE.md` (the suite itself).

---

## Pipeline Overview

```
   PR  /  push to main  /  tag v*                            tag searxng-v*  (also PR + main)
┌──────┐ ┌───────────┐ ┌──────┐ ┌─────────────┐              ┌───────────────┐
│ lint │ │ typecheck │ │ test │ │ build-amd64 │              │ searxng-build │
└──┬───┘ └─────┬─────┘ └──┬───┘ └──────┬──────┘              └───────┬───────┘
   │           │          │     artifact: forage-amd64-image         │  artifact: forage-searxng-image
   │           │          │      ┌──────┴───────┐                    ▼
   │           │          │      ▼              ▼            ┌───────────────┐
   │           │          │ ┌─────────────┐ ┌───────┐        │ searxng-smoke │
   │           │          │ │ secret-grep │ │ smoke │        └───────┬───────┘
   │           │          │ └──────┬──────┘ └───┬───┘                │
   └───────────┴──────────┴────────┴────────────┘                    │
                          ▼  push to main, or tag v*                 ▼  tag searxng-v* (+ test)
                    ┌───────────┐                            ┌─────────────────┐
                    │  publish  │                            │ searxng-publish │
                    └───────────┘                            └─────────────────┘
```

In order:

1. **A PR is opened or updated.** The required gates run: `lint`, `typecheck`, `test` and
   `build-amd64` are siblings (none reads another's output, so a failure in one does not
   delay the others' reports); `secret-grep` and `smoke` consume `build-amd64`'s artifact.
   `publish` does not run on PRs.
2. **Merge to `main`.** The same gates, then `publish` pushes one tag, `sha-<short>`, to GHCR.
   No GitHub Release.
3. **Tag `vX.Y.Z` on `main`.** The same gates, then `publish` pushes `X.Y.Z`, `X.Y` and
   `latest`, creates a GitHub Release carrying `contract/openapi.yaml` and its `.sha256`,
   then reads the assets back from the API and verifies them against the committed anchor.
4. **Tag `vX.Y.Z-rc`** (any `v*` tag containing `-`). The exact tag only, and a Release
   flagged pre-release.
5. **Tag `searxng-vX.Y.Z`.** The companion lane: `test`, `searxng-build` and
   `searxng-smoke` gate `searxng-publish`. The service lane's `build-amd64`,
   `secret-grep`, `smoke` and `publish` are skipped by their `if:`.

The image travels between jobs as an **artifact, never a rebuild**: each job runs on a fresh
runner with an empty image store, so `build-amd64` ends with `docker save` and every
consumer `docker load`s the tarball and asserts the loaded image ID equals the one
`build-amd64` recorded. Two builds of "the same" Dockerfile are not the same image; one
artifact with an asserted identity is.

---

## Triggers

The `on:` block, verbatim in shape:

```yaml
on:
  pull_request:
    types: [opened, synchronize, reopened]
  push:
    branches: [main]
    tags:
      - "v*"
      - "searxng-v*"
```

- **No `workflow_dispatch`** and no schedule: there is no manual trigger. Re-running a
  failed run from the Actions UI is the only manual action, and for `publish` that is
  documented as safe (see the failure playbook).
- **`pull_request_target` is banned** outright (a guard test in `tests/test_ci_workflow.py`).
  Fork PRs run the gates as ordinary `pull_request` events on a hosted runner with a
  read-only token and no repository secrets.
- **Both tag patterns are load-bearing**: `v*` does not match `searxng-v*`, so without the
  second pattern the companion image has no publish path.

**Concurrency:** group `ci-<workflow>-<ref>` (from `github.workflow` and `github.ref`), with
`cancel-in-progress` true **only for `pull_request` events**. Superseded PR pushes collapse to
the newest commit; `main` and tag runs are never cancelled, because a tag run is the gate
chain for a publish.

**Permissions:** top level is `contents: read` only. `publish` raises its own job-scoped
`contents: write` (for `gh release create`) and `packages: write` (for the GHCR push);
`searxng-publish` raises `packages: write` only. Nothing else inherits either. Every
`actions/checkout` sets `persist-credentials: false`.

### On Pull Request

- `lint`, `typecheck`, `test`, `build-amd64`, `secret-grep`, `smoke` (the six required checks: the branch-protection setting on `main`, not the `publish` `needs:` list, which is longer)
- `searxng-build`, `searxng-smoke` also run (their `if:` only excludes `v*` tags) but are not in the required-check set

### On Merge to Main

- The same jobs
- `publish` → `ghcr.io/washingbearlabs/forage:sha-<short>` (e.g. `sha-a92d373` for the current HEAD)

### On Tag Push

- `v*`: every required gate, then `publish` (semver tags, `latest` for non-pre-releases, Release with contract assets)
- `searxng-v*`: `lint`, `typecheck`, `test`, `searxng-build`, `searxng-smoke`, then `searxng-publish`

---

## Jobs

All jobs run on `ubuntu-latest`. Every `uses:` is pinned to a 40-hex commit SHA with a
`# vX.Y.Z` comment (`actions/checkout` v7.0.1, `astral-sh/setup-uv` v10.0.1,
`docker/setup-buildx-action` v4.3.0, `docker/setup-qemu-action` v4.3.0,
`docker/build-push-action` v7.3.0, `docker/login-action` v4.6.0,
`docker/metadata-action` v6.2.0, `actions/upload-artifact` v7.0.1,
`actions/download-artifact` v8.0.1). Durations are from the `forage-ci-and-image` US-007
measurement run; "cold" means an empty GHA build cache.

| Job | Purpose | Blocking | `needs:` | `if:` | Timeout | Measured |
|-----|---------|----------|----------|-------|---------|----------|
| `lint` | ruff, lock hygiene, actionlint, compose validation | yes, required check | none | always | 15 min | 17 s |
| `typecheck` | `uv run pyright` (strict, zero errors) | yes, required check | none | always | 15 min | 28 s |
| `test` | full hermetic pytest suite | yes, required check | none | always | 20 min | 38 s |
| `build-amd64` | reproducible amd64 image, saved as artifact | yes, required check | none | not a `searxng-v*` tag | 45 min | 1m39s (3m00s cold) |
| `secret-grep` | grep the image's layer history for secrets | yes, required check | `build-amd64` | not a `searxng-v*` tag | 20 min | 47 s |
| `smoke` | run the candidate image, verify `/health`, `/metrics`, in-image contract | yes, required check | `build-amd64` | not a `searxng-v*` tag | 20 min | 1m11s |
| `egress-conformance` | boot the egress conformance topology from the candidate image, run every case | yes, a `publish` gate (required-check registration is an owner action, below) | `build-amd64` | not a `searxng-v*` tag | 45 min (initial) | not measured |
| `publish` | multi-arch push to GHCR, layer parity, Release + asset verification | consumer of every gate | `lint, typecheck, test, build-amd64, secret-grep, smoke, smoke-arm64, egress-conformance` | `push` to `main` or `refs/tags/v*` | 60 min | 1m02s warm, 4m37s cold |
| `searxng-build` | companion image (amd64), saved as artifact | gates `searxng-publish` | none | not a `v*` tag | 20 min | seconds (no `RUN` steps) |
| `searxng-smoke` | `searxng_smoke.py` hermetic phases, plus advisory live probe | gates `searxng-publish` | `searxng-build` | not a `v*` tag | 30 min | not measured |
| `searxng-publish` | multi-arch push of the companion image, layer parity | consumer | `test, searxng-build, searxng-smoke` | `push` of a `searxng-v*` tag | 30 min | not measured |

### `lint`

1. `astral-sh/setup-uv` at `UV_VERSION: "0.9.28"` (the same pin the `Dockerfile` copies
   from `ghcr.io/astral-sh/uv:0.9.28`), `enable-cache: true`, `cache-dependency-glob: uv.lock`.
2. `uv sync --extra dev --extra cpu --locked` — `--locked` fails if `uv.lock` is stale relative to
   `pyproject.toml`, so a forgotten re-lock is a red job rather than a drifting environment.
3. Two CUDA-scope guards: the synced `cpu` environment's package list must contain no
   `nvidia-*`, `cuda-*` or `triton` package, and `scripts/check_lock_cuda_scope.py` proves
   from the lock's markers that the CUDA payload appears only in the `cuda` extra on x86_64
   Linux, against an exact-set allowlist. `uv.lock` itself now legitimately carries
   `nvidia-*` entries: the amd64 image ships CUDA torch (measured in CI on 2026-10-09, run
   37962323278: gzip layer sum 3,143,866,537 B ≈ 3.14 GB; uncompressed 5,961,397,760 B ≈
   5.96 GB; largest layer 5,751,717,376 B, the dependency sync), while arm64 keeps CPU torch
   (~348 MB recorded).
4. `uv run ruff check .` and `uv run ruff format --check .`.
5. `actionlint` 1.7.12, downloaded from GitHub releases and verified against
   `ACTIONLINT_SHA256` before it runs, then `./actionlint -color` on the workflow itself.
   actionlint checks that the file is *valid*; `tests/test_ci_workflow.py` checks that it is *safe*.
6. `docker compose -f compose/minimal.yml config -q` and the same for `compose/full.yml`,
   with a placeholder `SEARXNG_SECRET` so the required-or-fail interpolation resolves.

### `typecheck`

Same setup-uv and `--locked` sync, then `uv run pyright`. Strict mode, zero errors, no
baseline, no excludes, `enableTypeIgnoreComments=false` — the policy is asserted by
`tests/test_pyright_policy.py`. Third-party gaps are stubbed in `typings/`.

### `test`

Same setup-uv and `--locked` sync, then two steps: a named
`uv run pytest -q tests/test_sanitizer_revision.py` (so an unintended rotation of
`derive_sanitizer_revision()` is the first line of the failure, not one of many), then
`uv run pytest -q` for the whole suite. The suite is hermetic: an autouse `pytest-socket`
guard in `tests/conftest.py` fails any test that touches the network. Several CI-relevant
guards run *inside* this job rather than as separate jobs:

- `tests/test_dockerfile.py` — the `Dockerfile` declares zero `ARG`s, a single `FROM`,
  digest-pinned base and `COPY --from`, per-arch oras checksums, no `HF_TOKEN` or
  `hf_…` literal anywhere, `uv sync --locked`, every `COPY`'d file exists, `contract/` is copied.
- `tests/test_ci_workflow.py` — the workflow's own posture (pins, permissions, `needs:` edges, tag rules).
- `tests/test_contract_export.py` — the committed `contract/openapi.yaml` and its anchor are current (see Contract Gate below).
- `tests/test_governance_docs.py` — `.github/pull_request_template.md`'s list of required checks matches `publish`'s `needs:`.
- `tests/test_compose_fragments.py`, `tests/test_searxng_docker.py`, `tests/test_contract_smoke.py`, `tests/test_searxng_smoke.py`.

See `kit_tools/testing/TESTING_GUIDE.md` for the suite's layout and current count.

### `build-amd64`

1. `docker/setup-buildx-action`.
2. Compute `SOURCE_DATE_EPOCH` from `git log -1 --format=%ct` (the commit's committer date);
   an empty value fails the step with an explicit error rather than producing an
   unreproducible build.
3. `docker/build-push-action` with `platforms: linux/amd64`, `push: false`,
   `outputs: type=docker,rewrite-timestamp=true`, `provenance: false`,
   `cache-from: type=gha` / `cache-to: type=gha,mode=min` written **only on a push to
   `main`** (the default scope; PR runs read main's cache and never write, because GitHub
   isolates caches per ref), and `DOCKER_BUILD_RECORD_UPLOAD: false`. No login,
   no registry reference — the image is tagged locally as `forage:ci` (`IMAGE_REF`).
4. Record the daemon image ID to `image-id.txt`, `docker save | zstd -T0 -3`, and upload as the
   artifact `forage-amd64-image` with `retention-days: 1`.

### `secret-grep`

Runs with **no checkout** — it downloads the artifact into an empty working directory,
`docker load`s it, asserts the loaded ID equals the recorded ID, then runs
`docker history --no-trunc forage:ci` and greps the output for four patterns: the literal
`HF_TOKEN` (the variable name the deleted bake path used), `hf_[A-Za-z0-9]{20,}` (the
shape of a Hugging Face token), `FORAGE_BRAVE_API_KEY` (Brave search), and
`FORAGE_CACHE_HMAC_KEY` (cache signing). The latter two match credential variable
names only, never key-shape regexes. The set is pinned by
`tests/test_ci_workflow.py::_REQUIRED_GREP_PATTERNS`. Scope is layer *metadata* —
build-arg, `ENV` and `RUN` lines — which is exactly where a build ARG lands and exactly
what `docker history` reads back out of any registry. It is not a filesystem scanner.
This is the second of the two mechanical guards behind `CLAUDE.md` invariant 2; the first
is `tests/test_dockerfile.py`.

### `smoke`

Checks the repository out (so `contract_smoke.py` imports the *same commit's*
`pipeline.contract.CONTRACT_VERSION`), downloads the artifact into `downloaded-image/`,
loads it and asserts identity, then:

```bash
docker run -d --name forage-smoke -p 127.0.0.1:8020:8020 forage:ci   # no environment at all; loopback only
uv run python contract_smoke.py \
  --base-url http://127.0.0.1:8020 \
  --timeout-seconds 120 \
  --image forage:ci \
  --expect-transport impersonate

# Second contract-smoke run: the opt-out on the same image (own name and port)
docker run -d --name forage-smoke-httpx -p 8022:8020 -e FORAGE_FETCH_TRANSPORT=httpx forage:ci
uv run python contract_smoke.py \
  --base-url http://127.0.0.1:8022 \
  --timeout-seconds 120 \
  --expect-transport httpx

# Token run: the bearer token is enforced (handed over by name, never on argv)
export FORAGE_API_TOKEN="$(head -c 32 /dev/urandom | base64)"
docker run -d --name forage-smoke-token -p 8023:8020 -e FORAGE_API_TOKEN forage:ci
uv run python contract_smoke.py --base-url http://127.0.0.1:8023 --expect-auth
unset FORAGE_API_TOKEN
```

The token run proves the image enforces `FORAGE_API_TOKEN` (`--expect-auth`); the token is off by default, so the other runs set none. The first two
contract-smoke runs prove both transports boot in the candidate: the default run
expects `/health.fetch_transport` to be `impersonate`, the second expects `httpx`.

With no `HF_TOKEN` the container must come up **degraded and honest**: `/health` returns 200
with `status: degraded`, `degraded_reasons: ["promptguard_unavailable"]`, no
`search_sanitization` capability, and `contract_version` equal to the tree's; `/metrics`
must report the same version. `--image` adds the in-image contract leg: the script reads
`/app/contract/openapi.yaml` back out of the candidate image, checks its `info.version`, and
hashes it against the committed `contract/openapi.yaml.sha256`. The 120 s budget
(`SMOKE_TIMEOUT_SECONDS`) is deliberate: a cold start imports torch before uvicorn binds,
and a guard test ties the number to the script's own default. On failure the job dumps the
container log; the container is removed either way. `kit_tools/docs/MONITORING.md` covers
running the same probe against a deployment.

After the contract smoke, two more steps run in the same job. **CPU parity** runs
`scripts/promptguard_tiny_model.py` (seeded, weights-free; one `float.hex()` score per line)
in the candidate (`--entrypoint /app/.venv/bin/python`, `CUDA_VISIBLE_DEVICES=` empty,
`scripts/` mounted read-only) and in the job's `+cpu` environment, and `diff`s the two — exact
equality is expected; a difference is an owner decision, not a retry. **Size budget** sums each
layer's gzip size from `docker save` and fails above 5 GB, reporting the uncompressed total and
the largest layer. First CI run (2026-10-09, run 37962323278): parity `==` (7 scores
identical); gzip sum 3,143,866,537 B, uncompressed 5,961,397,760 B, largest layer
5,751,717,376 B.

The `mcp` extra (US-001 of `forage-mcp-surface`, 2026-12-27) adds the MCP SDK and its ten new
lock packages to the image; they are pure-Python wheels plus `cryptography`, a few tens of MB
uncompressed against a 3.14 GB gzip sum, so the 5 GB budget is unchanged. The new compressed
size is recorded by the next CI run; not measured locally (no image build).

**Real-curl transport smoke** (step `timeout-minutes: 10`). `transport_smoke.py` is mounted
read-only, never copied into the image, and runs under the image's own interpreter with
`--network none` (loopback only). The step first generates a throwaway certificate for
`pinned.invalid` with `openssl`, valid one day, and mounts it read-only for the TLS checks:

```bash
tls_dir="$(mktemp -d)"
openssl req -x509 -newkey rsa:2048 -nodes -days 1 \
  -subj /CN=pinned.invalid -addext subjectAltName=DNS:pinned.invalid \
  -keyout "${tls_dir}/key.pem" -out "${tls_dir}/cert.pem"
chmod 755 "${tls_dir}"   # the image runs as a non-root user
chmod 644 "${tls_dir}/key.pem" "${tls_dir}/cert.pem"
docker run --rm --network none --memory 1g -e PYTHONPATH=/app \
  -v "${PWD}/transport_smoke.py:/smoke/transport_smoke.py:ro" \
  -v "${tls_dir}:/smoke/tls:ro" \
  --entrypoint /app/.venv/bin/python forage:ci /smoke/transport_smoke.py
```

Every line must be `ok:`. The `smoke-arm64` job (`ubuntu-24.04-arm`) builds an arm64
candidate and runs the identical command; it is in `publish`'s `needs:`.

**Where the image's content checks run.** The Dockerfile's `scripts/image_content_check.py`
step (torch suffix `+cu130`/`+cpu`; payload equals `scripts/cuda_payload_allowlist.txt` on
amd64, empty on arm64) runs at build time on whatever architecture is being built. PR CI builds
amd64 only, so the arm64 assertions run in the `publish` lane's multi-arch build, where a
failure aborts before any push. The PR-time arm64 guarantee is static: the lock checker's rule 2
(linux/aarch64 resolves `+cpu`, no payload). No qemu build is added to PR CI.

CI passes neither `--expect-status` nor `--anchor` and relies on their defaults:
`--expect-status degraded` (the weights-free contract above; `/health` is polled until it
answers 200 *and* reports that status) and `--anchor` pointing at the committed
`contract/openapi.yaml.sha256`. An operator probing a container started **with** weights
(an `--env-file` carrying `HF_TOKEN`, or the mirror) passes `--expect-status healthy`,
which inverts the three PromptGuard-coupled checks — `status: healthy`, no
`promptguard_unavailable`, `search_sanitization` present — and should raise
`--timeout-seconds` for a cold weights fetch. The rule is which flag matches which
container: `degraded` for one started with no token or weights, `healthy` for one started
with them and an operational cache. At contract 1.3.0 a Valkey-backed container also
needs `FORAGE_CACHE_HMAC_KEY` in the runtime env file; unsigned Valkey remains
`degraded: cache_unauthenticated` even with weights and connectivity.
When verifying a release image from a checkout other than its tag, `--anchor`
takes the file `git show vX.Y.Z:contract/openapi.yaml.sha256` prints — never a Release
asset or the image's own copy.

### `egress-conformance`

**A `publish` gate, and the owner action it needs.** `egress-conformance` is in `publish`'s
`needs:`, so `publish` never pushes an image that has not passed proxy conformance. Making it a
*required status check* on `main` is an owner action on GitHub (Settings → Branches → the `main`
protection rule → add `egress-conformance` to the required checks); the repository cannot do it
itself. Until the owner does, a red run blocks `publish` but not the merge button.

Boots `scripts/egress_conformance/compose.yml` from the candidate image and runs all 24
conformance cases (`scripts/egress_conformance/registry.py`) against real proxies on real
network namespaces. amd64 only: arm64 conformance is a known gap (same code), stated in a
comment beside `smoke-arm64` in `ci.yml`. Job-level `env` carries `COMPOSE_FILE`,
`COMPOSE_PROJECT_NAME=egress-conformance` and `FORAGE_EGRESS_IMAGE=forage:ci`, so no step
repeats `-f` or the variable. Permissions are `contents: read`; there are no secrets.

Steps, in order: free disk (20 GiB floor), checkout, download and load the image with the
identity assertion, then:

1. **Image directories.** `stat` of the four baked `/run/forage/egress*` directories by
   explicit path must equal the Dockerfile's gid table, and `--user 4000:4000` must import
   `egress.registry_client`.
2. `docker compose up -d --wait --wait-timeout 300`, then the same command again
   (idempotency: keygen `--if-missing` prints `egress_key_present`). The stand-ins are under
   profile `standin` and are not started.
3. Wait up to 60 s for `capabilities.egress_proxy` in the API's `/health`.
4. Run `standin` and `standin-nogroup`, each redirected to `tokens-standin.txt` and
   `tokens-nogroup.txt`. A red case does not stop the second run.
5. `api-health`: the API's own `/health` through `check_api_health` into `tokens-api.txt`.
6. `check_tokens` over the three files: fails on any `fail:`, a missing case, a wrong source
   or a count mismatch. Runner-side modules run as `python3 -E -s -m
   scripts.egress_conformance.<mod>` from the checkout root (not `-I`: isolated mode drops
   the working directory and `scripts` fails to import).
7. Upload `tokens-*.txt` (`if: always()`). Container logs are never uploaded.
8. On failure only: `docker compose ps -a`, then each proxy's `logs --no-log-prefix
   --no-color` through `filter_logs`, an allowlist of `egress.logs.LOG_FORMATS` prefixes that
   prints nothing on any error. The key is never read.
9. `docker compose down -v` (`if: always()`).

**Local reproduction** (from the repository root, with a locally built image):

```bash
docker build -t forage:ci .
export COMPOSE_FILE=scripts/egress_conformance/compose.yml COMPOSE_PROJECT_NAME=egress-conformance FORAGE_EGRESS_IMAGE=forage:ci
docker compose up -d --wait
docker compose --profile standin run --rm -T standin > tokens-standin.txt
docker compose --profile standin run --rm -T standin-nogroup > tokens-nogroup.txt
docker compose exec -T api curl -fsS http://127.0.0.1:8020/health | python3 -E -s -m scripts.egress_conformance.check_api_health
python3 -E -s -m scripts.egress_conformance.check_tokens tokens-standin.txt tokens-nogroup.txt tokens-api.txt
docker compose down -v
```

**First green run** (PR #72, run 53115806258, 2027-01-01): 4m10s wall time, 24 `ok:` lines and
no `fail:` across the three token files, `ok:registry:24`. The run before it passed every case
but failed `check_tokens` on the `tokens-` file-name prefix (fixed in `cc88c27`).

**Timeout and re-pin.** 45 min is the smoke precedent (`docker load` of the ~3 GB image plus
the API's cold start; its healthcheck `start_period` is 120 s). It is an initial value:
after the first measured runs re-pin to `ceil(1.5 x measured)` here and in
`tests/test_ci_workflow.py::_TIMEOUT_MINUTES`.

**Reading a red run.** Start with the `check_tokens` step output: each problem is one
`fail:<case>:<observed>` line from a closed vocabulary (`observed` is a status or refusal
token). A key the proxy cannot read shows as a degraded proxy and the registration cases
fail; a key the stand-in cannot read through gid 3002 fails registration; a key it can read
without the group fails `group-isolation`. If the token lines do not explain it (usually a
topology problem: permissions, wait, DNS), read the diagnostics step: `compose ps -a` and
the allowlisted log lines per proxy. An empty diagnostics section means the proxy logged
nothing in the vocabulary, or the filter failed closed.

---

## The `publish` Job

**Runs when:** `github.event_name == 'push'` and the ref is `refs/heads/main` or starts with
`refs/tags/v`. Never on a PR, never on a `searxng-v*` tag.

**Gated by:** `needs: [lint, typecheck, test, build-amd64, secret-grep, smoke, smoke-arm64, egress-conformance]` — every gate
in the file at once. A tag pushed onto a red tree runs the gates, they fail, and this job
never starts. Job permissions are `contents: write` and `packages: write`; the login is
`docker/login-action` to `ghcr.io` with `secrets.GITHUB_TOKEN`.

Steps, in order:

1. **QEMU** (`docker/setup-qemu-action`), only because `PUBLISH_PLATFORMS` is
   `linux/amd64,linux/arm64`. The arm64 leg is emulated and is the one lever to trim if
   the budget is ever exceeded; the platform list is single-sourced in `env:` because
   `docs/releases.md` documents it and a guard test reads it.
2. **Same `SOURCE_DATE_EPOCH` computation** as `build-amd64`.
3. **Download the gated artifact**, load it, assert identity, and record its
   `RootFS.Layers` (the ordered diff IDs) to `gated-layers.json`. This is the reference
   the published image will be compared against.
4. **Compute tags** with `docker/metadata-action`, `flavor: latest=false` and four explicit
   rules, each carrying its own `enable=` so the policy reads on its own:
   - `type=semver` full version — enabled when the ref starts with `refs/tags/v`
   - `type=semver` major.minor — enabled when the ref starts with `refs/tags/v` **and does not contain `-`**
   - `type=sha,prefix=sha-,format=short` — enabled when the ref is exactly `refs/heads/main`
   - `type=raw,value=latest` — enabled when the ref starts with `refs/tags/v` **and does not contain `-`**

   | You push | The registry gets | GitHub Release |
   |---|---|---|
   | `v1.2.3` | `1.2.3`, `1.2`, `latest` | yes |
   | `v1.2.3-rc`, `v0.9.0-rc.2`, any `v*` with a `-` | `1.2.3-rc` only | yes, flagged pre-release |
   | a commit on `main` | `sha-<short>` | no |
   | `searxng-v*` | nothing on this image | no |

5. **Build and push** multi-arch with `outputs: type=image,push=true,rewrite-timestamp=true`,
   `provenance: false`, `sbom: false` (attestations deliberately off), reading
   `cache-from: type=gha` (the gated amd64 layers) and `type=gha,scope=publish` (the arm64
   layers, kept in their own scope so `build-amd64`'s amd64-only manifest cannot evict them),
   writing `cache-to: type=gha,mode=max,scope=publish`.
6. **Layer-identity assertion.** `docker buildx imagetools inspect` on the published
   reference; the `linux/amd64` config's `rootfs.diff_ids` must equal `gated-layers.json`
   layer for layer, and the comparison is asserted non-vacuous. This is what makes the push
   a *release of the image the gates ran* rather than a rebuild that resembles it.
7. **Published-config secret grep.** The same four patterns as `secret-grep` (`HF_TOKEN`,
   `hf_[A-Za-z0-9]{20,}`, `FORAGE_BRAVE_API_KEY`, `FORAGE_CACHE_HMAC_KEY`), run over the published image config
   JSON for all platforms.
8. **On `v*` tags only — Release.** `CONTRACT_VERSION` is grepped out of the *tagged tree's*
   `pipeline/contract.py` (currently `1.11.0`; a non-semver read fails the step), and the
   same step copies that version's **per-version entry** — its bullet at column 0 in the
   `CONTRACT_VERSION` docstring plus the two-space-indented lines under it — into
   `${RUNNER_TEMP}/contract-entry.md` with a POSIX `awk` program; an empty file (a contract
   nobody announced) fails the step, and `$GITHUB_OUTPUT` still carries only `version=`.
   The job *reads* the tagged tree and executes nothing from it — no `python3`, no `uv`, no
   `scripts/`. The body is then written to `${RUNNER_TEMP}/release-notes.md`: the fixed
   heredoc text with its line `contract: X.Y.Z`, a `What changed in contract X.Y.Z:`
   heading, and the entry appended byte-for-byte with `cat` (never interpolated).
   `gh release create <tag> --notes-file` publishes it, with `--prerelease` when the tag
   contains `-` and the assets `contract/openapi.yaml` and `contract/openapi.yaml.sha256`
   uploaded by the same command. Ordering matters: the Release exists only after the push
   and its verification, so a Release can never advertise an image nobody can pull.
9. **Read the Release back.** `gh release view --json body` must match `^contract: X.Y.Z$`
   anchored, and every line of the per-version entry must appear in it (`grep -qF`); then
   `gh release download --pattern 'openapi.yaml*'` into a scratch directory,
   `cmp` the downloaded anchor against the committed `contract/openapi.yaml.sha256`, and
   `sha256sum -c openapi.yaml.sha256` beside the downloaded document.

**What a green `publish` proves** (`docs/releases.md` is canonical): every gate `publish` `needs:` was
green on that commit; the published amd64 filesystem is layer-identical to the image
`smoke` executed and `secret-grep` cleared; the published config carries no secret pattern;
the Release exists only after push and verification; its body's contract line matches the
tagged tree and carries that version's per-version entry; its assets verify against the
committed anchor. **What it does not prove:**
`linux/arm64` is built from the same commit and the same digest-pinned multi-arch base but
is never executed by CI — a consumer on arm64 should run `contract_smoke.py` against their
own container, with the `--expect-status` that matches how they started it. Two publishes have run green through this lane, both
verified against GHCR afterwards rather than assumed: `v1.0.0` (commit `f4c2b16`, 2026-09-12 UTC)
minted `latest`, `1.0` and `1.0.0` at index digest `sha256:d83639cc…`, and `v1.1.0` (commit
`06b01b14`, 2026-09-18 UTC) moved `latest` and minted `1.1` and `1.1.0` at `sha256:e1b875cc…`.
`docs/releases.md` § "Released versions" carries the full digests, anchors and tagged commits.
`v1.6.0` / contract `1.11.0` is published (2027-01-01, run 53188465307) and verified; `latest`, `1.6` and `1.6.0` resolve to `sha256:1f118949d2e6f64de37e2db97f090c888ed1620ecb434f08c63173311c519182`. `v1.5.0` / contract `1.9.0` was published (2026-12-27, run 52166245085) and verified; `latest`, `1.5` and `1.5.0` resolve to `sha256:9ad02622e4deed388c8b34a0da09d2ef85f174beeddcbae032edaa14374946ee`. `v1.4.0` / contract `1.5.0` was published (2026-10-11, run 38104861366) and verified (v1.3.0 was folded in, never published). The previous release, **v1.2.2 / contract 1.3.0** (a PATCH; contract
unchanged from v1.2.1), published 2026-10-04 and verified: `latest`, `1.2` and
`1.2.2` resolve to `sha256:5cb60943b99da45829613cde1f8286bdb4b72866210aa2146ca0cc5233569365`; `corpus-86m-enablement` US-004 records the cut.
The previous release, **v1.2.1 / contract 1.3.0**, published and passed
artifact/runtime verification 2026-09-23; the archived US-003/US-005 handoff
records its digest, alias equality and the v1.2.0 withdrawal.

---

## The Companion Lane (`forage-searxng`)

`ghcr.io/washingbearlabs/forage-searxng` is upstream SearXNG plus a baked config
(`searxng/Dockerfile`, `searxng/config/`). It has its own build, smoke and publish, keyed
off `searxng-v*` tags, and shares nothing with the service lane except the `test` job —
which it does need, because the config-regression and engine-parity guards that would stop
a relaxation reaching a published image live in the suite.

- `searxng-build`: context `searxng/`, `linux/amd64`, same `SOURCE_DATE_EPOCH` and
  `rewrite-timestamp=true` exporter, cache scope `searxng`, artifact `forage-searxng-image`
  (1-day retention).
- `searxng-smoke`: `uv run python searxng_smoke.py --image forage-searxng:ci` — blocking
  hermetic phases on a Docker network created with `--internal` (no egress, so no
  third-party engine is contacted from a gate): the secret is required, the JSON envelope
  answers 200, six requests exceed `API_MAX` without a 429, and the limiter installs with
  Valkey but is inert without it. A live-engine probe (`--live`) follows with
  `continue-on-error: true` and its verdict written to the job summary.
- `searxng-publish`: `if: push && startsWith(github.ref, 'refs/tags/searxng-v')`,
  `needs: [test, searxng-build, searxng-smoke]`, `packages: write`. The version is the tag
  with `searxng-v` stripped, and the pre-release test runs on that stripped string — the
  service lane's `!contains(github.ref, '-')` would be always-false here because the prefix
  itself contains a hyphen. `searxng-v0.1.0` → `0.1.0`, `0.1`, `latest`;
  `searxng-v0.2.0-rc` → `0.2.0-rc` only. No `main`-push publish, no GitHub Release. The
  same `rootfs.diff_ids` parity check runs after the push; cache scope `searxng-publish`.

`docs/searxng.md` is the canonical reference for this lane, including the pin-bump procedure.

---

## Dependency Audit (`dependency-audit.yml`)

A second workflow, separate from `ci.yml` on purpose: it runs `pip-audit` (pinned, `2.10.1`) against
`uv export --frozen` output with `--require-hashes`, once for each torch profile (`cpu`, `cuda`), so it
audits exactly the hashed pins in `uv.lock` and installs nothing. It runs daily at 06:17 UTC, on
`workflow_dispatch`, and on any PR or `main` push that changes `uv.lock`, `pyproject.toml` or the
workflow itself.

It is **not** a `publish` gate and not a required check. Advisories land on their own schedule, so a
gate on them would turn unrelated PRs red the day a CVE is published, and the release gates must stay
a function of the commit alone. A red run is a prompt to bump the affected package (the 2026-12-26
security bump, PR #62, is the precedent). Local equivalent:

```bash
uv export --frozen --extra dev --extra cpu --all-groups --no-emit-project \
  --format requirements-txt -o /tmp/req.txt
uvx --from pip-audit==2.10.1 pip-audit -r /tmp/req.txt --disable-pip --require-hashes
```

Added for AUDIT 2026-12-25-051; both profiles were clean when it landed (2026-12-27).

## Required Checks and Branch Protection

Branch protection is a GitHub setting, not a file in this repository. The record of what
was applied is `docs/releases.md` ("Required status checks"), measured against the
branch-protection API on 2026-09-11 after the public flip:

| Setting on `main` | Value |
|---|---|
| Required status checks | `lint`, `typecheck`, `test`, `build-amd64`, `secret-grep`, `smoke` — the six required status checks, the branch-protection setting (what `publish` waits on is the `needs:` list in `ci.yml`, which is longer) |
| Pending owner action (2026-12-31) | Making `egress-conformance` a required status check on `main` is an owner action in GitHub settings, **pending**. Until the owner acts the setting stays as listed in the row above; `egress-conformance` already gates `publish` through `needs:` (see its section above). When the owner acts, update the lines that describe the setting (this row, `CI_CD.md` "On Pull Request", `INFRA_ARCH.md`, `SYNOPSIS.md`, `TESTING_GUIDE.md`) and the contexts named in `ci.yml` and `tests/test_ci_workflow.py` |
| Pull request required | yes, with `required_approving_review_count: 0` (a solo maintainer cannot approve their own PR) |
| Force pushes and deletions | blocked |
| Strict (branch must be up to date before merge) | off |
| Secret scanning and push protection | enabled at the public flip |

Two things keep the list honest without the UI: `.github/pull_request_template.md` names
the required checks to contributors (by name, with no count to go stale), and
`tests/test_governance_docs.py` ties that sentence to `publish`'s `needs:` so the document
cannot fall behind a new gate. The complementary
control is that the gates are `needs:` edges rather than merge policy — nothing can be
*published* over a red gate whether or not a human can merge over one. No other branch is
protected.

---

## Local Equivalents

The CI gates are the same four commands developers run, and all of them must go through
`uv run` — the lock pins the toolchain, and a system-installed ruff or pyright reports
numbers that do not reproduce:

```bash
uv sync --extra dev --extra cpu --extra mcp # once; CI adds --locked
uv run pytest                   # = the `test` job
uv run ruff check .             # = half of `lint`
uv run ruff format --check .    # = the other half of `lint` (fix with: uv run ruff format .)
uv run pyright                  # = the `typecheck` job
```

`.github/pull_request_template.md` carries the one-line form,
`uv run pytest && uv run ruff check . && uv run ruff format --check . && uv run pyright`.
The image side of the chain is `docker build -t forage .` (no token needed; the runtime
comes up degraded), and the companion is
`docker build -t forage-searxng:ci searxng/ && uv run python searxng_smoke.py --image forage-searxng:ci`.
`kit_tools/docs/LOCAL_DEV.md` covers environment setup and the macOS notes (cgroup metrics
are `null`, use `shasum -a 256`, Docker Desktop's containerd store makes builder and daemon
image IDs differ — a notice, not a failure).

---

## Contract Gate

`contract/openapi.yaml` and `contract/openapi.yaml.sha256` are **generated**; hand-editing
either is always wrong. Anything that moves the served OpenAPI document — a response model
in `models.py` or `retrieval_app.py`, a `responses=` declaration, a field description, a
FastAPI bump — must be followed by:

```bash
uv run python -m scripts.export_contract
```

which rewrites the document, the anchor and the current golden fixture. Until it runs,
`tests/test_contract_export.py` is red inside the `test` job: the committed contract must
be byte-for-byte what the app generates today, and the committed anchor must be the sha256
of those bytes. The same file also verifies the checker can fail (a committed
un-regenerated twin under `tests/fixtures/contract/`), that rendering is byte-stable across
`PYTHONHASHSEED`s, and that `/extract` is in the document even though the route is off by default.

The anchor (`492fcb51f589847aa86d256801b76e059e761408d19fa6ee0ad2336842e3331c` at HEAD) is
the trust root every other copy is verified against: `smoke` hashes the in-image copy
against it, `publish` hashes the Release assets against it, and consumers verify the copy
they vendor against the anchor *at the same tag*, never against another copy. Whether a
change is PATCH, MINOR or MAJOR — and therefore whether `contract_version` in
`pipeline/contract.py` must move and a golden fixture be added under `tests/golden/` — is
decided by `contract/GOVERNANCE.md`; `CLAUDE.md` invariant 4 is the short form.

---

## Secrets in CI

The workflow references exactly one secret: **`secrets.GITHUB_TOKEN`**, in four places —
`docker/login-action`'s password in `publish` and `searxng-publish`, and `GH_TOKEN` for the
three `gh release` steps in `publish`. There are no repository secrets, no organisation
secrets, and no environment secrets; the header comment records this as the intended
posture for fork PRs. Nothing needs adding to run CI on a fork.

That is a consequence of `CLAUDE.md` invariant 2: **no secret may enter the image build**.
The `Dockerfile` takes no build arguments at all, so there is nothing for CI to pass in,
and the model weights are a *runtime* input (`HF_TOKEN` or the private OCI mirror, both
via the container environment — see `docs/configuration.md` and `docs/weights.md`). The
one human-only credential flow around the image, vendoring weights with
`scripts/vendor_weights.py`, never runs in CI.

---

## Timeout and Cache Budgets

Set by `forage-inference-backends` US-005 for the ~3 GB amd64 dependency layer. The image jobs
(`build-amd64`, `secret-grep`, `smoke`, `publish`) each start with a **Free runner disk space**
step that removes the preinstalled dotnet, Android, GHC and CodeQL toolchains and fails the job
if `df` shows under 20 GiB free on `/`. `publish` has its own step because it builds rather
than only loading. All four are pinned in `tests/test_ci_workflow.py::TestImageJobBudgets`.

**Baseline** (the old ~350 MB image; `main` run 37863820132, merge of PR #45, 2026-10-09):

| Job | Duration | Notable steps |
|---|---|---|
| `build-amd64` | 2m43s | build 137s, `docker save \| zstd` 8s, artifact upload 4s |
| `secret-grep` | 41s | artifact download 9s, `docker load` 28s |
| `smoke` | 53s | artifact download 3s, `docker load` 33s |
| `publish` | 4m48s | artifact download 4s, `docker load` 17s, multi-arch build and push 246s |

Artifact `forage-amd64-image`: 298,264,769 B (zstd). Repo-wide Actions cache at that time:
6.12 GB across 302 entries (all refs, all scopes).

**Initial timeouts** (set before the larger image existed, so generous):

| Job | Was | Initial | Measured | Final `ceil(1.5 x measured)` |
|---|---|---|---|---|
| `build-amd64` | 45 | 90 | _fill at PR time_ | _fill_ |
| `secret-grep` | 20 | 45 | _fill at PR time_ | _fill_ |
| `smoke` | 20 | 45 | _fill at PR time_ | _fill_ |
| `publish` | 60 | 90 (floor: it rebuilds both architectures) | _fill at PR time_ | _fill_ (`max(90, ceil(1.5 x measured))`) |

**Adjustment procedure** (after the PR's first green run):

1. Read each job's wall-clock from the run (`gh run view <id> --json jobs`), cold-cache run for
   `build-amd64` and `publish`.
2. Set `timeout-minutes` to `ceil(1.5 x measured minutes)`, in `ci.yml` and in
   `_TIMEOUT_MINUTES` in the test, in the same commit. `publish` is the one exception: its value
   is `max(90, ceil(1.5 x measured))`. The 90-minute floor is fixed and pinned by
   `test_publish_timeout_covers_a_two_architecture_rebuild`, because it rebuilds both architectures and the
   emulated arm64 leg is slow when the cache is cold.
3. Fill the "Measured" and "Final" columns above and the matching line in the spec's
   Implementation Notes. Record the artifact size and the upload and download times too.
4. After the first push to `main`, read `gh api repos/{owner}/{repo}/actions/cache/usage` and
   re-run the cache decision below with the real figure.

**Cache decision.** Two scopes write to the 10 GB GHA cache: `build-amd64`'s default scope
(`mode=min`, main pushes only) and `scope=publish` (`mode=max`, both architectures). Projected
~3.2 GB + ~3.6 GB = ~6.8 GB, below the 80% line (8 GB), so **both are kept unchanged**. The
Dockerfile is single-stage, so `mode=max` adds no layers over `mode=min` and moving publish
would save nothing. The margin is thin and the figure is an estimate. If the measured total
crosses 8 GB, drop `build-amd64`'s `cache-to` or move publish to `mode=min`, and record it
here. The diff_ids layer-identity gate compares layers by digest, not size; it is exercised
by the first `publish` run on `main` with the large layer.

## Caching and Reproducibility

| Cache | Where | Key / scope | Notes |
|---|---|---|---|
| uv environment | `astral-sh/setup-uv` `enable-cache: true` | `cache-dependency-glob: uv.lock` | used by `lint`, `typecheck`, `test`, `smoke`, `searxng-smoke` |
| amd64 image layers | GHA build cache (`type=gha,mode=min`) | default scope | written by `build-amd64` on main pushes only; read first by `publish` |
| arm64 image layers | GHA build cache | `scope=publish` | written and read by `publish` only, so the amd64-only manifest cannot evict the emulated layers |
| companion layers | GHA build cache | `scope=searxng`, `scope=searxng-publish` | same split for the companion lane |
| gated image | artifact `forage-amd64-image` | per run | `retention-days: 1`; identity asserted by every consumer |

Builds are reproducible so that `publish`'s rebuild-from-cache can be asserted identical to
the gated tarball even on a cold cache. Two halves, in two files: CI sets
`SOURCE_DATE_EPOCH` to the commit's committer date and `rewrite-timestamp=true` on every
exporter (rewrites the layer tar headers), and the `Dockerfile` removes the apt logs and
`ldconfig` aux-cache in the install `RUN` and sets `PYTHONDONTWRITEBYTECODE=1` on the
build-time import check (removes timestamps *inside* files, which no exporter can reach).
Measured: 19 of 19 layers identical across two `--no-cache` builds. Base image, `uv` and
`oras` are digest- or checksum-pinned. The known bound is one UTC day — `useradd` stamps a
day count into `/etc/shadow`, so a run that straddles midnight can trip the parity gate on
that one layer (re-run; not a finding). `kit_tools/docs/GOTCHAS.md` records the incident
that produced this design.

### Invalidating Cache

There is no cache-bust switch. The one case that needs it is a **poisoned `publish`
scope**: a failed publish rebuild writes its wrong layers to `scope=publish`, and because
`publish` prefers its own scope, later publishes keep failing parity. Recovery:

```bash
gh cache list                       # find the index-publish-* entries
gh cache delete <id>                # delete each index-publish-* entry
# re-run the failed publish; it falls through to the gated buildkit scope
```

---

## Cutting a Release and Rolling Back

The git tag **is** the version (`pyproject.toml`'s `version` is inert packaging metadata),
and the image tag and `contract_version` are independent semvers:
image `v1.4.0` (published 2026-10-11) serves contract `1.5.0`; the previous, `v1.2.2`, serves `1.3.0`;
`v1.5.0` (published 2026-12-27) serves `1.9.0`;
the latest, `v1.6.0` (published 2027-01-01), serves `1.11.0`.

`v1.2.2` is cut and published; never re-run a cut for an existing tag. For any
later release, choose a new version and repeat all owner gates (`vX.Y.Z` below).

```bash
git switch main && git pull
# owner gate only: confirm authorization and every required gate for the merge commit
git tag vX.Y.Z
git push origin vX.Y.Z
# then watch the run; publish is the last job
```

Never move or re-cut a tag; cut a new patch. Registry tags are treated as immutable by
policy. If the layer verification fails **after** a push, the tags point at an ungated image:
withdraw the git tag **and** delete the GHCR package version (needs `delete:packages`; the
`0.9.2-rc` precedent is recorded as pending deletion in `docs/releases.md`). A red publish is
not a release.

**Rollback** is entirely consumer-side — there is no in-repo rollback mechanism and no
deploy stage to revert. Re-pin the previous tag in the consumer's compose file
(`image: ghcr.io/washingbearlabs/forage:<previous>`) and `docker compose -f <file> up -d`.
`kit_tools/docs/DEPLOYMENT.md` has the operator view, including the pull/pin/verify
sequence. The compose fragments pin `1.6.0` (and `compose/egress.yml`'s `FORAGE_EGRESS_IMAGE` defaults to it), published 2027-01-01: its merge-to-publication window (the pin landed in PR #73, merged as `9f90784` and tagged there, the same sitting) is closed. The previous pin, `1.5.0`, published 2026-12-27: its merge-to-publication window (pin commit `9145f01`, merged via PR #68; the tag went on `5b74487` after the PR #69 weights fix, the same sitting) is closed. Before it, `1.4.0`, published 2026-10-11: its merge-to-publication window (PR #48 merged as `49de6cc`, tagged and published the same sitting) is closed, as is the v1.2.2 window, PR #36 merged as `c213bbf` at 2026-10-03T23:18:28Z and published 2026-10-04, is closed). A future pin that lands ahead of its tag reopens such a
window: cut from the release PR's merge commit in the same sitting or revert the
pin commit, and name it in the release PR description. The previous pin, `1.2.2`,
remains published and verified; never restore withdrawn v1.2.0.
Finalize withdrawal notices before deleting a tag: editing the old Release
after deletion recreated its tag at `main` during this recovery.
`docs/releases.md` records the corrected state and cancelled workflow.

---

## Failure Playbook

Every cause below is one the workflow's own comments, `docs/releases.md`, or
`kit_tools/docs/GOTCHAS.md` documents.

| Red job | Symptom | Cause | Fix |
|---|---|---|---|
| `lint` | `ruff format --check` lists files | format drift | `uv run ruff format .` and commit |
| `lint` | `uv sync --locked` fails | `uv.lock` stale relative to `pyproject.toml` | update `uv.lock` and commit it; never edit it by hand |
| `lint` | `CUDA wheels were installed by the cpu extra` or `check_lock_cuda_scope` violations | a torch source dropped or the payload leaked outside the `cuda` extra | restore the three torch sources in `pyproject.toml` and re-lock; edit `scripts/cuda_payload_allowlist.txt` only for a reviewed torch bump |
| `lint` | actionlint error | invalid workflow YAML or expression | fix the workflow; `tests/test_ci_workflow.py` will also fail on posture regressions |
| `typecheck` | errors CI reports but local pyright does not | local run used a system pyright, not the locked one | `uv run pyright` |
| `test` | `tests/test_contract_export.py` red | response model or route metadata changed without a regen | `uv run python -m scripts.export_contract`, commit the three outputs, classify per `contract/GOVERNANCE.md` |
| `test` | `tests/test_sanitizer_revision.py` red (the named first step) | a hashed source or the model identity changed | if deliberate, update the pinned revision and record before/after in `docs/bootstrap-notes.md`; otherwise revert |
| `test` | `tests/test_dockerfile.py` red | an `ARG`, a secret-shaped `ENV`, a lost digest pin, a second `FROM`, a missing `COPY` source | revert; the build takes no arguments, ever |
| `test` | `tests/test_ci_workflow.py` red | unpinned action, widened permissions, `pull_request_target`, changed `needs:`/`if:` | restore the guarded property; the test names it |
| `secret-grep` | `HF_TOKEN`, `hf_…`, `FORAGE_BRAVE_API_KEY` or `FORAGE_CACHE_HMAC_KEY` in `docker history` | a credential reached a build-arg, `ENV` or `RUN` line | remove it; secrets are runtime-only (`docs/configuration.md`) |
| `secret-grep` / `smoke` | loaded image ID differs from `image-id.txt` | artifact/identity mismatch | not a flake — investigate the artifact hand-off before re-running |
| `smoke` | `/health` never reaches 200 within 120 s | the container did not bind (config error, import failure) | read the container log the job dumps on failure |
| `smoke` | in-image contract sha256 or `info.version` mismatch | contract not re-exported, or `contract/` not copied | `uv run python -m scripts.export_contract`; check the `Dockerfile`'s `COPY contract/` line |
| `egress-conformance` | `fail:<case>:<observed>` from `check_tokens` | the proxy-level behaviour for that case changed, or the topology is wrong | read the token, then the diagnostics step; reproduce locally with the commands in the job's section |
| `publish` | diff_ids parity fails after push | rebuild did not come from the gated cache (cold cache, poisoned `publish` scope, or UTC-midnight bound) | tags are untrusted: withdraw tag + delete package version; `gh cache delete` the `index-publish-*` entries; re-run |
| `publish` | push interrupted | orphan blobs, no tag moved | re-run the same tag; blobs already present are skipped |
| `publish` | Release step fails after a successful push | image live, Release missing | re-run; if `gh release create` refuses an existing tag, delete the Release first |
| `publish` | Release body does not match `^contract: X.Y.Z$` | body edited or wrong | `gh release edit <tag> --notes ...`, or delete the Release and re-run |
| `publish` | asset verification (`cmp` / `sha256sum -c`) fails | wrong or missing Release assets | `gh release upload --clobber`, or delete the Release and re-run |

---

## Troubleshooting CI

### "It works locally but fails in CI"

1. **Toolchain.** CI runs every gate through `uv run` with `--locked`; a green from a
   system `ruff` or `pyright` does not count. Re-run the exact command from the job.
2. **Platform.** CI is `linux/amd64`. On macOS the cgroup fields in `/metrics` are `null`
   and `sha256sum` is `shasum -a 256`; the suite is verified green on both, but an
   assertion you wrote against macOS-only behaviour will not be.
3. **Network.** The suite is hermetic — `pytest-socket` fails any real connection. A test
   that passed locally because something was cached will fail in CI. Mock at the seam;
   never relax the guard.
4. **Image identity.** Under Docker Desktop's containerd store the builder and daemon image
   IDs differ; that is a notice locally, but CI's identity assertion compares the daemon ID
   `build-amd64` recorded, so a local mismatch is not the CI failure.
5. **Logs.** The `smoke` job dumps the container log on failure; the same log is invisible
   at `INFO` in any container because nothing configures logging
   (`kit_tools/docs/GOTCHAS.md`, "Nothing configures logging").
