<!-- Template Version: 2.0.0 -->
# SYNOPSIS.md

> Last updated: 2026-12-31
> Updated by: Claude (close-session: vision revision + browser egress spike, PR #57)

---

## What Is This?

Forage is a headless HTTP **extraction and telemetry service for safe web access by LLM
agents**. It fetches, searches, extracts, and sanitizes web content, emits
prompt-injection *signals* and a honest health report, and returns a versioned response
contract. Its posture is a guarantee/detection split: network controls are guarantees, content
controls are detection enforced by default, and the operator sets policy while a caller
may only narrow it. The calling agent's own security layer still owns its own trust
decisions; Forage's output is evidence, not an all-clear.

Authentication is **one optional bearer token, off by default** (`FORAGE_API_TOKEN`); with
it unset, none of the five endpoints is authenticated. Forage must run on a private
network only either way. See `README.md` for the full framing and posture note.

**Direction (vision revised 2026-12-23, `PRODUCT_VISION.md`, DECISIONS 2026-12-23):** Forage is becoming an
**LLM web proxy with a security control layer** — an enforcing gateway with an optional sandboxed headless browser
(Tier 4), one optional bearer token, and later MCP/A2A traffic controls (Tier 5). The paragraphs above describe what
ships today; the posture changes as the Tier 4 epics land. The Phase 6.5 browser egress spike is done (PR #57) and its
recommendations are accepted (DECISIONS 2026-12-24).

Forage was split out of the [Poppy](https://github.com/WashingBearLabs) monorepo on
2026-09-07 (`services/retrieval/` + `config/searxng/` + `tests/retrieval/`, history
preserved). See `docs/bootstrap-notes.md` for the pin record.

---

## Current State

| Aspect | Status |
|--------|--------|
| Maturity | `v1.6.0` / contract `1.11.0` (MINOR: the T4.3 egress proxy, the `egress/` package and `compose/egress.yml`, the `egress_proxy` capability and the `/metrics` `egress` section; carries contract `1.10.0`, the T4.2 MCP surface, `contract/mcp-tools.json` and the stdio relay) is **published (2027-01-01) and verified** (real-weights candidate smokes on CPU and GPU, CI `egress-conformance`, anonymous pull and Release assets checked against the anchors). Previously published: `v1.5.0` / contract `1.9.0` (MINOR: enforcing policy core, signals-only, optional token, TLS impersonation, fetch outcomes, config overlay; carries 1.6.0–1.8.0) is **published (2026-12-27) and verified** (real-weights candidate and published-image smokes on CPU and GPU). Previously published: `v1.4.0` / contract `1.5.0` (MINOR: CPU and GPU from one image, plus the never-published v1.3.0 work: 86M default, bounded workers, fold BLOCK, budget default 64) is **published (2026-10-11) and verified** (`gpu-validation` US-005; candidate and published-image smokes on CPU and GPU). Previously published: `v1.2.2` / contract `1.3.0` (PATCH: 86M selectable via `FORAGE_MODEL_ID`, 22M default; contract unchanged from v1.2.1) published 2026-10-04 and verified (`corpus-86m-enablement` US-004). `v1.2.1` / contract `1.3.0` published and verified 2026-09-23; hardening epic complete. Defective v1.2.0 is withdrawn. The schema golden is frozen |
| Repo visibility | **Public** since the US-008 flip (2026-09-10), repository and both packages; `main` is PR-only, with six required status checks (audit-measured 2026-09-11 — this row said "Private" for a month after the flip) |
| Tests | 9514 collected (2027-01-01, after PR #72 pre-merge findings fixes 9501 -> 9514; before that `epic-forage-egress-proxy` 8293 -> 9501; before that PR #71 pre-merge findings fixes 8287 -> 8293 and `epic-forage-mcp-surface` 7859 -> 8287; before that PR #64 `epic-forage-policy-core` 7324 → 7859, with `--group spike` synced; CI green, `smoke-arm64` required). Hermetic, no xfails; ruff, format and pyright strict all zero. CI pins `.python-version` 3.12, and the stage-2 linearity bound is machine-relative (GOTCHAS) |
| Lint | `uv run ruff check .` and `ruff format --check .` both clean — **enforced in CI** |
| Types | `uv run pyright` (strict) is **clean — 0 errors**, no baseline; **enforced in CI** |
| CI | `.github/workflows/ci.yml` — twelve jobs in two lanes: `lint`, `typecheck`, `test`, `build-amd64`, `secret-grep`, `smoke`, `smoke-arm64`, `egress-conformance`, `publish` for the service image, and `searxng-build`/`-smoke`/`-publish` for the companion |
| Published image | `ghcr.io/washingbearlabs/forage` — `1.6.0` published 2027-01-01 and verified, index `sha256:1f118949d2e6f64de37e2db97f090c888ed1620ecb434f08c63173311c519182` (`linux/amd64`, `linux/arm64`, pulled anonymously); `latest` / `1.6` / `1.6.0` equality verified anonymously. Tag commit `9f907843dfc99b720499c139db1600e62794e6f5`; [publish run](https://github.com/WashingBearLabs/Forage/actions/runs/53188465307); record in `docs/releases.md`. Previous: `1.5.0` published 2026-12-27 and verified, index `sha256:9ad02622e4deed388c8b34a0da09d2ef85f174beeddcbae032edaa14374946ee`; `latest` / `1.5` / `1.5.0` equality verified anonymously. Tag commit `5b744879034b933c2b1a8a6cb0e584afa1fb52a8`; [publish run](https://github.com/WashingBearLabs/Forage/actions/runs/52166245085); record in `docs/releases.md`. Previous: `1.4.0` published 2026-10-11 and verified, index `sha256:d305bbbe223e13479f8a119540714d2277fe3e13c38dcf426729cd8c10019036` (amd64 CUDA torch, arm64 CPU torch); `latest` / `1.4` / `1.4.0` equality verified anonymously. Tag commit `49de6cc812052e925c6897b1812f55291dab0473`; [publish run](https://github.com/WashingBearLabs/Forage/actions/runs/38104861366); [record](specs/archive/feature-gpu-validation.md). `1.3.0` was never published (folded into `1.4.0`). Previous: `1.2.2` published 2026-10-04 and verified, index `sha256:5cb60943b99da45829613cde1f8286bdb4b72866210aa2146ca0cc5233569365`; `latest` / `1.2` / `1.2.2` equality verified anonymously. Tag commit `c213bbfbe31c42dcf3a84dcaba14145e89805182`; [publish run](https://github.com/WashingBearLabs/Forage/actions/runs/37163854549); [record](specs/feature-corpus-86m-enablement.md). Previous: `1.2.1`, index `sha256:a29329af38ee563dcc890c9b68749e4d7bc32e20c422640b2f5ffecaa8c89e7b`, tag commit `e8cf83c51e8786abf30d79ae0a3d6608c5f8df2c`; [handoff](specs/archive/feature-hardening-release.md). `docs/releases.md` records v1.2.0's withdrawal |
| Deployment | Poppy pinned the published `v1.4.0` (contract 1.5.0) on 2026-10-13, as reported by the owner (SESSION_LOG addendum). The coexistence wording in `CLAUDE.md` has not been retired yet; that is the owner's call. `main` matches the published `v1.6.0` (contract 1.11.0); Poppy has not moved to v1.5.0 or v1.6.0 yet. Search finding (2026-12-01): SearXNG's upstream engines refuse thelab's IP, so every Poppy search fell back to paid Brave; Poppy PR #183 puts Brave first (`brave,searxng`) |
| Planned next | **Published as v1.5.0 (2026-12-27):** contract **1.9.0** (`epic-forage-policy-core`, T4.1, PR #64, 2026-12-27: one operator `policy:` block with a narrow-only resolver on every content route, so caller trusted/verified lists, fail-closed-off and threshold raises are ignored and counted under `/metrics.policy.ignored`; enforcing defaults; operator per-route `signals_only` with `quarantine_waived` and `/search` `flagged_results`; the optional `FORAGE_API_TOKEN` bearer token, `/health` exempt and advertised as `auth_required`; the read/act origin-set schema and per-session snapshot T4.3 carries; README/SECURITY rewritten around the guarantee/detection split), on top of contract 1.8.0 (`epic-forage-tls-impersonation`, PR #61: curl_cffi impersonation by default) and 1.6.0–1.7.0. **Published as v1.6.0 (2027-01-01):** contract **1.10.0** (`epic-forage-mcp-surface`, T4.2: `search`/`retrieve` as MCP tools over Streamable HTTP at `/mcp`, opt-in via `FORAGE_MCP_ENABLED`, Host/Origin allowlist and the bearer token; `mcp_surface.py` and the stdio relay `mcp_relay.py`; both routes call the shared `perform_search`/`perform_retrieve`; the tool schemas are anchored in `contract/mcp-tools.json`; `/health` `capabilities.mcp` and a `/metrics` `mcp` section). **Also published in v1.6.0:** contract **1.11.0** (`epic-forage-egress-proxy`, T4.3: Forage's own forward proxy, `python -m egress serve`, in its own container behind the `egress` compose profile (`compose/egress.yml`); unix-socket listeners, an operator host and port allowlist (`*` and 80/443 by default), address classes with private reachable by default and loopback, link-local and metadata refused, DNS resolved and pinned in the proxy, per-session credentials over an authenticated registration socket, `CONNECT` passthrough as a named residual; the API's `egress_watch.py` polls an admin socket for `/health` `capabilities.egress_proxy`, the `egress_proxy_unavailable` and `egress_proxy_degraded` reasons and a `/metrics` `egress` section; the `egress-conformance` CI job gates `publish`; the posture documents rewritten). **Next:** T4.4 headless browser. **v1.6.0 published** (2027-01-01). **v1.5.0 published** (2026-12-27). Owner decision pending: the Poppy handoff to v1.5.0 (trusted/verified lists and threshold move to `FORAGE_CONFIG_OVERLAY`; send `require_enforcement: true` until it reads `quarantine_waived`). Info-level follow-ups are in the local `AUDIT_FINDINGS.md` |

**Coexistence rule:** until Poppy pins a published Forage image, any fix to the extracted
paths on either side must be replayed onto the other, and `docs/bootstrap-notes.md`'s pin
record updated.

---

## Tech Stack Summary

| Layer | Choice |
|-------|--------|
| Language | Python 3.12+ |
| Web framework | FastAPI + uvicorn (single process, port 8020) |
| Package/env manager | **uv** (`uv.lock` committed; torch pinned to the CPU index on Linux) |
| Build backend | hatchling, explicit wheel target (flat module layout — no `forage/` package) |
| Extraction | trafilatura, BeautifulSoup4 + lxml, pypdf |
| ML | transformers + torch (CPU) running Llama Prompt Guard 2 — 86M by default since v1.4.0 (22M opt-out via `FORAGE_MODEL_ID`) |
| Cache | Valkey/Redis via `redis` (optional-in-memory fallback lands in `feature-forage-cache-fallback`) |
| Search | SearXNG (companion service; config in `searxng/config/`) |
| Host canonicalisation | **`idna`** (`>=3.7`, direct since `hardening-search-sanitization` US-003; `url_validator.canonicalize_host` is the one UTS-46 call site, and `idna@<version>` is a `sanitizer_revision` input) |
| Tests | pytest + pytest-asyncio (`asyncio_mode = auto`) + pytest-socket |
| Lint / types | ruff (E,F,I,N,UP,B,SIM,RUF; line-length 88) + pyright **strict** |
| Container | Dockerfile at repo root; entrypoint is a 17-line `exec "$@"` — **no vault client** |
| License | Apache-2.0 (code) / Llama 4 Community License (weights, never shipped) |

---

## How to Run Locally

```bash
# Environment (creates .venv, installs runtime + dev extras)
uv sync --extra dev --extra cpu --extra mcp

# Tests
uv run pytest

# Lint
uv run ruff check .

# Types (backlog — see Current State)
uv run pyright

# Build + run the container (private network only)
docker build -t forage .
docker run --rm -p 127.0.0.1:8020:8020 \
  -e VALKEY_URL=redis://valkey:6379/4 \
  -e SEARXNG_URL=http://searxng:8080 \
  forage

curl -s localhost:8020/health | jq   # read the BODY, not the status code
```

`docker build` needs no Hugging Face token — the token-less branch is a supported guard
path and yields a `promptguard_unavailable` degraded runtime.

---

## Where Things Live

| Path | Contents |
|------|----------|
| repo root | `retrieval_app.py`, `models.py`, `cache.py`, `url_validator.py`, `model_fetcher.py`, `weights_manifest.json`, `config.yaml`, `Dockerfile`, `SECURITY.md` |
| `pipeline/` | The five sanitization stages, the orchestrator, and the response contract |
| `promptguard/` | The Llama Prompt Guard 2 classifier wrapper |
| `searxng/config/` | SearXNG `settings.yml` + `limiter.toml` |
| `contract/` | The frozen wire contract: generated `openapi.yaml` + its committed `.sha256` anchor, and `GOVERNANCE.md` — the semver rules, the nineteen recorded rulings and the consumer vendoring procedure. Regenerate the two generated files with `uv run python -m scripts.export_contract`; never hand-edit. The whole directory ships in the image at `/app/contract/` and the two generated files ship as `v*` Release assets (US-004) |
| `scripts/` | Operator-only, run by hand from a checkout; in no image |
| `tests/` | 129 `test_*.py` modules, one per subject, plus `conftest.py`, `fakes.py`, `__init__.py`, `golden/` and `fixtures/` |
| `docs/` | `configuration.md` (full env/config reference), `releases.md`, `weights.md`, `searxng.md`, `bootstrap-notes.md`, `bootstrap-scan.txt` (audit 2026-09-11: three were missing from this row) |
| `.github/` | `workflows/ci.yml` and `pull_request_template.md` (the bump checklist + standing invariants) |
| `kit_tools/` | This documentation framework + the feature specs |

See `kit_tools/arch/CODE_ARCH.md` for the module map.
