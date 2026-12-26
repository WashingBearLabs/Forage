<!-- Template Version: 2.1.0 -->
---
epic: forage-tls-impersonation
status: completed
vision_ref: "T2.2 — Forage hardening (fetch fidelity: reach the page a browser reaches)"
depends_on_epic: forage-web-fidelity
created: 2026-12-01
updated: 2026-12-26
---

# Epic: TLS Impersonation — Fetch Pages With a Browser's Handshake, Keep Every Bound

> Planned 2026-12-01 with `/kit-tools:plan-epic`. Evidence is the thelab A/B recorded in
> `docs/scorecard.md` (on `epic/forage-web-fidelity`, `f4123e2`). Landscape research the same day
> changed the design (see "Research that shaped this epic"). Validate with
> `/kit-tools:validate-epic` before executing.

> **Completed 2026-12-26, merged as PR #61 (`0f86bba`); contract 1.8.0, unreleased.** Executed
> guarded in a worktree: 18/18 stories (US-007, the thelab A/B, done by hand with the owner's
> go-ahead: content 18 → 30 of 48 on the shipped build, no URL worse, soak slope 0.000 KiB per
> 1000 fetches; `docs/scorecard.md`). Pre-merge findings pass `f80bb7d` (one pre-release-strict
> version policy, curl `TIMEOUT_MS`, `PROXY`/`NOPROXY`, `RAW_BODY_CAP_FACTOR`). `smoke-arm64` is a
> required check on `main`. Deferred: passing `max_content_bytes` through to the transport
> (AUDIT 2026-12-25-016; `orchestrator.py` is hashed).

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
3. **Impersonation becomes the default** (owner decision 2026-12-01), selected by
   `retrieve.fetch_transport: impersonate | httpx` and overridden by `FORAGE_FETCH_TRANSPORT`.
   Spec 2 ships the transport with the default still `httpx`. Spec 4 flips it once a real-curl
   smoke on the built image has proven pinning, proxy isolation, protocol limits, decoding-off and
   hop abort, and the update runbook exists.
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
| 1 | `feature-fetch-decoding.md` | Source-agnostic core with per-caller accepted encodings; dependencies; Brotli; zstd with an 8 MiB window cap | 4 | M | — |
| 2 | `feature-impersonated-transport.md` | Transport seam; curl_cffi ≥ 0.17.0 with floor and hermetic guard; request shape and pinning; hop lifecycle; closed-token errors; selection with boot probe (default still httpx) | 6 | L | fetch-decoding |
| 3 | `feature-fetch-transport-surface.md` | Contract 1.8.0: `/health.fetch_transport` and `fetch_impersonation_version`; golden, export, governance, every live version reference, smoke `--expect-transport` | 1 | M | impersonated-transport |
| 4 | `feature-transport-rollout.md` | Challenge markers; real-curl CI smoke; soak; update runbook; **default flip**; docs and handoff; `[HUMAN]` thelab A/B | 7 | M | fetch-transport-surface |

## Dependencies

- **`epic-forage-web-fidelity` must merge first.** This epic builds on contract 1.7.0,
  `detect_challenge`/`challenge_signals`, the fetch outcome fields and the scorecard. The specs
  were authored on `plan/tls-impersonation`, branched from `epic/forage-web-fidelity` at
  `f4123e2`. Rebase onto `main` after that epic merges, before executing.
- `sanitizer_revision` rotates: `orchestrator.py` moves in spec 2 (the transport reaches
  `fetch_url`) and `contract.py` in spec 3. `stage5_url_audit.py`, `bounded_body.py` and the new
  transport module are not `_REVISION_SOURCES` members. Each rotation is measured by revert and
  recorded in `docs/bootstrap-notes.md` and the GOTCHAS table only (since 2026-12-23 CLAUDE.md
  carries a pointer, not a per-rotation paragraph; PR #56). Not replayed to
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
  `AsyncSession` closes. Spec 2 tests cancellation at every await, bounds the close and sets
  `quit_now` first. curl_cffi 0.17 has no per-request `curl_options`, so it is one session per hop,
  with the cookie jar carried within a fetch.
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

### Round 1 (2026-12-01): full panel, 24 reviewers

Matrix (worst score per spec): fetch-decoding 6, impersonated-transport 5, fetch-transport-surface 7,
transport-rollout 5. 16 criticals (about nine distinct), 111 warnings, 73 info. Several reviewers
measured curl_cffi 0.17.0, brotli 1.2.1 and zstandard 0.25.0 directly. Resolved in the specs:

- **DNS pin fail-open:** `localhost.` and `Pinned.TEST.` fell back to live DNS. Fixed by building
  curl's URL from the validated parts, plus a `primary_ip` backstop.
- **Proxy env:** variables bypassed the pin. Fixed with `trust_env=False`, mandated.
- **Protocols:** ftp and gopher were attempted. Fixed with `PROTOCOLS_STR` /
  `REDIR_PROTOCOLS_STR` limited to `http,https`.
- **Hop drain:** a 302 with 300 MiB added about 420 MB. Fixed: hop exit closes the session.
- **curl text on the wire:** fixed with closed-token errors.
- **Import failure undefined:** fixed with a boot probe that refuses to start.
- **Session lifetime:** 0.17 has no per-request options. One session per hop, with the cookie jar
  carried within a fetch.
- **Global br/zstd acceptance changed current callers:** fixed with per-caller accepted encodings.
- **Decoder mechanisms:** soft Brotli limit, silent zstd truncation and second frame, blind
  `tracemalloc`. Each is now specified from the measurements.
- **The smoke couldn't run as planned:** delivered with `docker run --network none` and a
  read-only mount.
- **Fake-only verification of the security properties:** the default flip moved to spec 4,
  after the real-curl smoke.

Re-review: the affected reviewers on all four specs (round 2).

### Round 2 (2026-12-01): 15 affected reviewers

Every round-1 critical was confirmed resolved, by re-measurement on curl_cffi 0.17.0, brotli 1.2.1
and zstandard 0.25.0. Worst score per spec: decoding 6, transport 6, surface 7, rollout 7. There
were 3 new criticals (2 distinct), 60 warnings and 58 info. Resolved in the specs:

- **Brotli drained only at the end:** real pages failed mid-stream. Fixed: drain after every chunk.
- **The seam's `open()` carried no timeout or UA pool:** fixed with `open(*, timeout,
  user_agents)`.
- **Unbounded stream queue while reading:** fixed with `MAXFILESIZE_LARGE` at the raw limit.
- **Abandoned close:** fixed with `quit_now` first and the task kept referenced.
- **Error mapping:** now wraps every raise site, re-raises `from None`, and pins the exact reason.
- **zstd:** half-budget slices, offset consumption, and the magic/skippable-frame rule.
- **Missing registrations:** `KNOWN_CONFIG_KEYS`, the compose passthrough and the cleared test
  env vars.
- **Version shape:** owned by spec 2, with `fullmatch`.
- **CA behaviour under impersonate:** documented.
- **h2c headers on `http://`:** `http_version` fixed if JA4 is unchanged.
- **Smoke:** stronger pin checks, TLS verification and HTTP/1.1-over-TLS fallback via a throwaway
  certificate, a raw-cap abort, and a server-side byte count. The vacuous protocol check is
  dropped.
- **CI:** a second contract-smoke run boots `impersonate` before the flip.
- **The flip:** a conftest migration, and a notice when the `user_agents` pool is ignored.

Round-2 defaults (2026-12-01). These were recorded as owner decisions, but the owner had
accepted an option worded "assuming … unless you say otherwise". An independent review on
2026-12-23 flagged that, and the owner then ruled on each explicitly:
- **Flip before the thelab A/B: confirmed** (owner, 2026-12-23). `httpx` stays a no-rebuild opt-out.
- **h2c suppressed where the fingerprint allows: confirmed** (owner, 2026-12-23).
- **arm64: changed** (owner, 2026-12-23). It is no longer an accepted risk. CI must execute the
  transport smoke on an arm64 candidate before the flip, and impersonation is on by default on
  both architectures only once that is green. `feature-transport-rollout` US-002 carries it.

### Round 3 (2026-12-01): narrow re-check, 3 reviewers

- **No criticals.** The round-2 criticals were confirmed fixed by prototype: Brotli decodes
  byte-exactly from 1 B to 1 MiB chunks with the per-chunk drain, and `open(*, timeout,
  user_agents)` keeps the existing httpx tests green with no edits.
- **Warnings applied:**
  - `ZSTD_MAX_IDLE_CALLS`: both decoding reviewers measured about 5 s of event-loop CPU from
    zero-output padding near the cap;
  - zstd magic gathered across chunks;
  - a `finish()` completeness method on the shared decoder base;
  - tighter `<=` bounds and extra chunking tests;
  - compose passthrough corrected to the two base fragments plus the parametrised guard.
- **Deferred alternative:** `backports.zstd` (a true `max_length`), recorded in the decoding spec.

Final matrix: every reviewer of every spec at 7–8, and no open criticals. Overall: **needs-work**,
with only warnings recorded as applied.
