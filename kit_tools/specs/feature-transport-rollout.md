<!-- Template Version: 2.6.0 -->
---
feature: transport-rollout
status: active
session_ready: true
depends_on: [fetch-transport-surface]
vision_ref: "T2.2 — Forage hardening (fetch fidelity: reach the page a browser reaches)"
type: epic-child
size: M
epic: forage-tls-impersonation
epic_seq: 4
epic_final: true
created: 2026-12-01
updated: 2026-12-01
---

# Feature Spec: Transport Rollout — Markers, Real-Curl Smoke, Runbook and the Thelab A/B

## Overview

Specs 1–3 ship the transport. This spec makes it safe to run and keep running:

1. **Two challenge-marker gaps.** The 2026-12-01 A/B and a follow-up capture found an AWS WAF
   challenge served as 202 with no WAF header, and a newer Akamai variant that the existing
   `id="sec-if-cpt-container"` marker misses.
2. **A real-curl smoke in CI.** The hermetic suite only tests the transport through fakes. Real
   libcurl behaviour — decoding really off, bombs refused, HTTP/1.1 fallback — is checked inside
   the candidate image.
3. **Operations docs:** configuration, a fingerprint and native-stack update runbook, DECISIONS,
   GOTCHAS, and a Poppy note.
4. **A memory soak script** for the reported long-session leak, outside the hermetic suite.
5. **A `[HUMAN]` thelab A/B** on the shipped version, recorded only.

## Goals

- Both captured challenge shapes produce `challenge_signals`.
- CI proves, on the built image, that libcurl hands Forage compressed bytes and that a bomb in
  each advertised encoding is refused.
- An operator can update the fingerprint and native stack from a written runbook.

## User Stories

### US-001: Challenge markers for the AWS WAF 202 page and the newer Akamai variant

**Priority:** P1

**Description:** As a consumer, I want these two challenge pages flagged, so that they are never
served or cached as ordinary content.

**Independent Test:** Synthetic pages carrying each new marker produce `challenge_marker`, and a
benign page that mentions the vendor or a captcha in prose does not.

**Implementation Hints:**
- `_CHALLENGE_MARKERS` is at `pipeline/stage5_url_audit.py:79`, matched in the first 64 KiB
  (`_CHALLENGE_MARKER_WINDOW`) by `detect_challenge`. Markers are exact structural byte strings,
  never prose.
- Evidence (captured 2026-12-01 from the dev host with curl_cffi 0.17.0; structural tokens only, no
  page text kept):
  - **AWS WAF challenge, served 202 with no `x-amzn-waf-action` header**: an element
    `id="challenge-container"` and a script under a path beginning `/__challenge_` (then a
    random-looking segment and `/challenge.js`). Use the path prefix `b"/__challenge_"` as the
    marker. Decide whether `id="challenge-container"` alone is distinctive enough; if not, leave it
    out and say why.
  - **Akamai, newer variant** (title "Challenge Validation", about 1.9 KB): ids
    `sec-if-container`, `sec-cpt-if`, `sec-text-container`, `sec-text-if`. Add
    `b'id="sec-if-container"'` and `b'id="sec-cpt-if"'`. Keep the existing
    `id="sec-if-cpt-container"`.
- Fixtures are **synthetic** minimal HTML containing only the marker. Commit no captured vendor
  markup (standing rule). Never paste the random path segment: token-shaped literals are banned in
  specs and fixtures.
- Marker matches feed only `challenge_signals` and the cache skip, never sanitization, so
  `sanitizer_revision` does not move (`stage5_url_audit.py` is not hashed). Confirm by measurement.
- Negative tests: a page whose prose says "verify you're not a robot" or mentions "Akamai" without
  the structural tokens yields no marker.

**Acceptance Criteria:**
- [ ] `_CHALLENGE_MARKERS` gains `b"/__challenge_"`, `b'id="sec-if-container"'` and
      `b'id="sec-cpt-if"'` (plus `id="challenge-container"` only if justified in Implementation
      Notes), each with a one-line comment naming the vendor
- [ ] Synthetic fixtures for each new marker yield `challenge_marker`; a 202 AWS WAF fixture with
      no header yields `challenge_marker` only
- [ ] Prose-only negatives yield no signal
- [ ] A marker beyond the 64 KiB window is not matched (existing behaviour, re-pinned for the new
      markers)
- [ ] `sanitizer_revision` is unchanged (measured)
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .` and `uv run ruff format --check .` pass
- [ ] `uv run pyright` passes with zero errors

### US-002: Real-curl transport smoke in the CI `smoke` job

**Priority:** P1

**Description:** As the maintainer, I want the built image to prove libcurl's real behaviour, so
that a curl_cffi upgrade cannot silently re-enable internal decoding or break the bounds.

**Independent Test:** The smoke script, run inside the candidate image against a loopback server it
starts itself, passes on the current lock and fails if content decoding is turned back on.

**Implementation Hints:**
- New `transport_smoke.py` at the repo root beside `contract_smoke.py` (the flat layout is an
  invariant). It runs **inside** the candidate container (`docker exec`) in the CI `smoke` job
  (`.github/workflows/ci.yml`, job `smoke`, which already runs `contract_smoke.py` at about line
  748). Add a step with a comment in the file's house style.
- The script starts a loopback HTTP server in-process and drives `ImpersonateTransport` **at the
  transport seam**, passing `127.0.0.1` as the pinned IP. It never calls `fetch_url`:
  `validate_url` correctly refuses loopback. It checks:
  - a gzip, a Brotli and a zstd body each reach the raw iterator still compressed, and
    `read_bounded_stream` decodes them correctly;
  - a bomb in each of `gzip`, `br` and `zstd` is refused with `BodyTooLarge`;
  - the request carried a Chrome `User-Agent` and an `Accept-Encoding` naming `br` and `zstd`
    (proves the profile is applied);
  - an HTTP/1.1-only server works.
- Output is closed tokens only (`ok:<check>` / `fail:<check>`), exit non-zero on any failure.
- It is not part of `uv run pytest` (the socket guard stays). Give its pure helpers a small
  hermetic unit test if they have logic worth pinning.
- Verifying the TLS fingerprint itself (JA4) needs a TLS server and is optional here. If added,
  compare JA4, not a fixed JA3 hash: Chrome permutes its extension order per connection.

**Acceptance Criteria:**
- [ ] `transport_smoke.py` exists and the CI `smoke` job runs it inside the candidate container
- [ ] It checks undecoded delivery for gzip, `br` and `zstd`, a bomb refusal per encoding, the
      profile's User-Agent and `Accept-Encoding`, and an HTTP/1.1-only server
- [ ] Output uses closed tokens only, and any failure exits non-zero
- [ ] A local run with decoding forced back on (a one-line patch in a scratch copy, described in
      Implementation Notes) fails the undecoded-delivery check
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .` and `uv run ruff format --check .` pass
- [ ] `uv run pyright` passes with zero errors

### US-003: Memory soak script for pinned impersonated fetches

**Priority:** P2

**Description:** As the operator, I want a soak tool for many pinned fetches, so that the reported
curl_cffi long-session leak (issue #677) can be checked on a real host before and after upgrades.

**Independent Test:** The script runs N fetches through the impersonating transport against a
loopback server and reports RSS at intervals and the growth slope; its argument parsing and slope
maths are unit-tested hermetically.

**Implementation Hints:**
- `scripts/transport_soak.py`, run with `uv run python -m scripts.transport_soak`. It reuses
  US-002's loopback server approach and drives the transport seam, not `fetch_url`.
- Report RSS (from `/proc/self/status` on Linux; `resource.getrusage` elsewhere) every K fetches,
  plus a least-squares slope in KiB per 1,000 fetches. Closed output, no page text.
- Defaults sized for a few minutes; flags for N, K and concurrency 1.
- Document it in the runbook (US-004) as a pre- and post-upgrade check. It is never a CI gate.

**Acceptance Criteria:**
- [ ] `scripts/transport_soak.py` runs N pinned fetches and prints RSS samples and a slope
- [ ] Its pure functions (argument validation, slope) have hermetic tests
- [ ] It is not invoked by `uv run pytest` or CI
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .` and `uv run ruff format --check .` pass
- [ ] `uv run pyright` passes with zero errors

### US-004: Docs, runbook, DECISIONS and handoff

**Priority:** P1

**Description:** As the operator, I want the transport, its default and its upkeep written down,
so that the next person can turn it off, update it or judge it without rediscovery.

**Independent Test:** The listed documents exist and cover each named item; doc tests pass.

**Implementation Hints:**
- `docs/configuration.md`: `retrieve.fetch_transport`, `FORAGE_FETCH_TRANSPORT`, the
  `user_agents`-ignored note, and the two `/health` fields (cross-check what specs 2 and 3
  already added; complete rather than duplicate).
- New `docs/impersonation.md` (or a section in `docs/releases.md`; pick one and link it from
  README):
  - what it does and doesn't do (passive fingerprint only; no JS, no IP change);
  - the default and how to opt out;
  - **the update runbook**: bump curl_cffi in the lock, rerun `transport_smoke.py` and the soak,
    rerun the scorecard A/B on thelab, record the result in `docs/scorecard.md`, and watch
    curl_cffi and curl-impersonate security advisories, because the bundled BoringSSL, Brotli, zstd
    and zlib are not Debian's;
  - the cancellation and leak issues to recheck on upgrade (#908, #677).
- `kit_tools/DECISIONS.md` (house format):
  - the on-by-default stance and why: an agent fetching on a user's behalf, as a browser would;
    owner decision 2026-12-01;
  - decoding in Forage, not libcurl;
  - wreq-python/rnet as the deferred alternative, and why;
  - transport not a cache-key input.
- `kit_tools/docs/GOTCHAS.md`:
  - never set a custom UA with impersonation;
  - `HTTP_CONTENT_DECODING=0` is load-bearing;
  - the curl_cffi cancellation issue.
- `kit_tools/arch/SECURITY.md`, if it lists fetch defences: the transport seam, and that SSRF
  rules are transport-independent.
- Poppy note in `docs/bootstrap-notes.md`: the default changes Poppy's fetch fingerprint; Poppy
  needs no config change; the opt-out is `FORAGE_FETCH_TRANSPORT=httpx`.
- `docs/scorecard.md`: replace "TLS impersonation" under "Inputs for the deferred decisions" with
  a pointer to this epic.
- Refresh test counts in CLAUDE.md and `kit_tools/testing/TESTING_GUIDE.md` (`uv run pytest
  --collect-only -q | tail -1`).

**Acceptance Criteria:**
- [ ] `docs/configuration.md` covers the key, the env var, the UA note and both `/health` fields
- [ ] The impersonation doc covers scope, default, opt-out, the update runbook (lock bump,
      transport smoke, soak, thelab A/B, advisory watch) and the two upstream issues
- [ ] DECISIONS has the four entries listed above
- [ ] GOTCHAS has the three entries listed above
- [ ] The Poppy note and the scorecard pointer are written
- [ ] CLAUDE.md and TESTING_GUIDE test counts match `--collect-only`
- [ ] Full test suite passes (`uv run pytest`)

### US-005: [HUMAN] Thelab A/B on the shipped version

**Priority:** P3

**Description:** As the owner, I want the A/B rerun on the version this epic ships, so that the
recorded gain reflects curl_cffi ≥ 0.17.0 rather than the 0.11.4 prototype.

**Independent Test:** `docs/scorecard.md` gains a dated section with both arms' tables, the hand
check, and the image digests.

**Implementation Hints:**
- On thelab, from an image built from this epic's branch: run it twice, back to back, with
  `FORAGE_FETCH_TRANSPORT=httpx` and with the default, and the scorecard against each (procedure
  in `docs/scorecard.md`). Hand-check every `silent_miss` in the impersonated arm and fix stale
  phrases per the site-list rules. Record counts only. **No threshold** (owner decision
  2026-12-01).
- Optionally run `scripts/transport_soak.py` on thelab and record the slope.
- Clean up per the thelab rule: scratch dirs, images and volumes; never production. BuildKit cache
  is the owner's call.

**Acceptance Criteria:**
- [ ] `docs/scorecard.md` records date, host class, both image digests and both arms' outcome
      tables with the per-URL transition summary (counts only)
- [ ] Every impersonated-arm `silent_miss` was hand-checked
- [ ] Thelab scratch artefacts are cleaned up

## Edge Cases

- A challenge page carrying both a header and a new marker yields both signals in fixed order
  (US-001, existing ordering).
- The CI runner has no IPv6: the smoke uses IPv4 loopback only (US-002).
- `transport_smoke.py` must not need network beyond loopback, or the weights-free CI smoke breaks
  (US-002).

## Out of Scope

- Any change to sanitization driven by challenge signals.
- JA4 verification as a required gate.
- Proton VPN egress (separate epic).

## Assumptions

- The captured structural tokens are stable enough to be worth matching; they are cheap to replace
  when vendors change them.

## Technical Considerations

- No hashed source moves in this spec; no contract change.

## Related Documentation

- `pipeline/stage5_url_audit.py`, `contract_smoke.py`, `.github/workflows/ci.yml`
- `docs/scorecard.md`, `docs/configuration.md`, `kit_tools/DECISIONS.md`, `kit_tools/docs/GOTCHAS.md`

## Implementation Notes

_Filled in during execution._

## Refinement Notes

### Research Findings

**Decision:** Marker tokens from a 2026-12-01 structural capture (title, element ids, script hosts
only), not from memory or other projects. sharp-search carries only the two markers Forage already
has.

**Decision:** Real-curl checks live in the image smoke, not pytest.
**Rationale:** The hermetic socket guard is an invariant; the smoke job already runs the candidate
image.

### Scope Adjustments

- Markers were folded into rollout rather than a separate spec: one small story, independent of
  the transport.

### Decisions Made

- The A/B is recorded only.

## Clarifications

### Session 2026-12-01

- Q: Acceptance gate? → A: Record only, no threshold (owner).
