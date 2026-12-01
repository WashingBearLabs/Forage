<!-- Template Version: 2.1.0 -->
---
epic: forage-tls-impersonation
status: active
vision_ref: "T2.2 — Forage hardening (fetch fidelity: reach the page a browser reaches)"
depends_on_epic: forage-web-fidelity
created: 2026-12-01
updated: 2026-12-01
---

# Epic: TLS Impersonation — Fetch Pages With a Browser's Handshake, Keep Every Bound

> Planned 2026-12-01 with `/kit-tools:plan-epic`. Evidence is the thelab A/B recorded in
> `docs/scorecard.md` (on `epic/forage-web-fidelity`, `f4123e2`). Landscape research the same day
> changed the design (see "Research that shaped this epic"). Validate with
> `/kit-tools:validate-epic` before executing.

## Goal

`/retrieve` fetches with `httpx`. Its TLS handshake and HTTP/2 settings form the Python/OpenSSL
fingerprint, while its User-Agent claims Chrome or Firefox. Bot-management vendors check that
mismatch passively, before any page script runs, and refuse the request.

A throwaway build swapped only the transport for `curl_cffi` with `impersonate="chrome"`. Run
back to back with the stock image from a residential IP, against 48 bot-protected homepages:

| | content | flagged | refused |
|---|---|---|---|
| stock `httpx` | 16 | 8 | 15 |
| `curl_cffi` chrome | 25 | 3 | 8 |

No URL got worse. Counting real pages by hand: about 35% → 62%.

This epic ships that transport properly:

1. **Bounded decoding stays Forage's.** `curl_cffi` advertises Chrome's `gzip, deflate, br, zstd`.
   libcurl has no decoded-size cap, so Forage turns libcurl's decoding off
   (`CURLOPT_HTTP_CONTENT_DECODING=0`) and its own bounded decoder (`pipeline/bounded_body.py`)
   learns Brotli and zstd. One decoder bounds every fetched byte, and libcurl's bundled Brotli
   never runs.
2. **The transport becomes a seam.** The redirect loop, per-hop SSRF validation, DNS pinning,
   bounds and challenge headers stay in `fetch_url`; a transport only performs one pinned request.
   `httpx` remains a selectable transport with byte-identical behaviour.
3. **Impersonation is on by default** (owner decision 2026-12-01). `retrieve.fetch_transport:
   impersonate | httpx`, overridden by `FORAGE_FETCH_TRANSPORT`.
4. **`/health` says which transport is live**, plus the `curl_cffi` version so a stale native
   stack is visible. Contract **1.7.0 → 1.8.0, MINOR**.
5. **Two challenge-marker gaps close**, found by the same A/B: an AWS WAF challenge served as 202
   without its header, and a newer Akamai variant the existing marker misses.
6. **Operations:** docs, a fingerprint and native-stack update runbook, a memory soak, and a
   `[HUMAN]` thelab A/B on the shipped version, recorded only.

Out of scope: headless browsers and JS challenge solving (declined in `epic-forage-web-fidelity`),
Proton VPN egress (its own epic, after secret-handling planning), SearXNG (its requests are its
own), and `/search` provider transports.

## Decomposition

| Seq | Feature spec | Concern | Stories | Size | Depends on |
|---|---|---|---|---|---|
| 1 | `feature-fetch-decoding.md` | Source-agnostic bounded decoder; Brotli and zstd with per-call output bounds and an 8 MiB zstd window cap | 2 | M | — |
| 2 | `feature-impersonated-transport.md` | Transport seam; `curl_cffi` ≥ 0.17.0 dependency; the impersonating transport with parity tests; selection config, default impersonate | 4 | L | fetch-decoding |
| 3 | `feature-fetch-transport-surface.md` | Contract 1.8.0: `/health.fetch_transport` and `fetch_impersonation_version`; golden, export, governance, smoke | 1 | M | impersonated-transport |
| 4 | `feature-transport-rollout.md` | Challenge markers; transport smoke in CI; docs, runbook, DECISIONS, Poppy note; soak script; `[HUMAN]` thelab A/B | 5 | M | fetch-transport-surface |

## Dependencies

- **`epic-forage-web-fidelity` must merge first.** This epic builds on contract 1.7.0,
  `detect_challenge`/`challenge_signals`, the fetch outcome fields and the scorecard. The specs
  were authored on `plan/tls-impersonation`, branched from `epic/forage-web-fidelity` at
  `f4123e2`. Rebase onto `main` after that epic merges, before executing.
- `sanitizer_revision` rotates: `orchestrator.py` moves in spec 2 (the transport reaches
  `fetch_url`) and `contract.py` in spec 3. `stage5_url_audit.py`, `bounded_body.py` and the new
  transport module are not `_REVISION_SOURCES` members. Each rotation is measured by revert and
  recorded the usual way (bootstrap notes, CLAUDE.md narrative, GOTCHAS table). Not replayed to
  Poppy.

## Research that shaped this epic (2026-12-01)

Landscape research, verified against PyPI where load-bearing:

- **`curl_cffi` ≥ 0.17.0, not the prototype's 0.11.4.** 0.11.4's bundled curl-impersonate has a
  reported Brotli memory-corruption bug reachable from any compressed response (fixed in
  curl-impersonate 2.3.1 / curl_cffi 0.17.0, 2026-10-26), and predates a redirect-SSRF fix
  (0.15.0). 0.17.0 is current on PyPI with manylinux/musllinux wheels for x86_64 and aarch64.
  The CVE identifiers came from secondary reporting; the floor stands regardless.
- **libcurl cannot cap decoded size**, so decoding moves to Forage (goal 1).
- **Cancellation:** curl_cffi issue #908 (open) loses a cancellation raised while an
  `AsyncSession` closes. Spec 2 tests cancellation at every await and prefers one session per
  fetch over one per hop.
- **Memory:** issue #677 reported a leak in long-running sessions using `CURLOPT_RESOLVE`, closed
  stale. Spec 4 adds a soak script outside the hermetic suite.
- **Pinning:** use the `chrome` alias and let `uv.lock` pin the version, so UA, headers and TLS
  stay coherent; never set a custom UA alongside impersonation.
- **Alternatives** (wreq-python/rnet, primp, impit) document no Python DNS override and no way to
  disable decoding. wreq is recorded as the deferred alternative.

## Owner decisions (2026-12-01)

1. Impersonation **on by default**; `httpx` is the opt-out.
2. Report the transport on `/health` with a **contract 1.8.0** MINOR bump.
3. Landscape research before stories (done; above).
4. The thelab acceptance A/B is **recorded only**, with no numeric threshold.
5. Decoding change accepted: `CURLOPT_HTTP_CONTENT_DECODING=0` plus Forage-side Brotli and zstd.

## Validation History

_Not yet validated._
