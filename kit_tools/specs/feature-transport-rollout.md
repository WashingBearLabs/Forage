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

# Feature Spec: Transport Rollout — Prove It on the Image, Then Make It the Default

## Overview

Specs 1–3 ship the impersonating transport with the default still `httpx`. This spec proves it
and switches it on, in order:

1. **Two challenge-marker gaps**, found by the 2026-12-01 A/B and a structural capture: an AWS WAF
   challenge served as 202 with no WAF header, and a newer Akamai variant the existing marker
   misses (US-001).
2. **A real-curl smoke in CI.** It runs the candidate image's own interpreter against loopback
   servers and proves, through libcurl itself, what specs 1–2 could only test through fakes:
   decoding off, bombs refused, pin applied, proxy variables ignored, protocols restricted, hop
   abort, profile headers (US-002).
3. **A memory soak script**, Linux-only and outside CI (US-003).
4. **The update runbook** (US-004).
5. **The default flip** to `impersonate`, after the smoke is green and the runbook exists (US-005),
   then docs, DECISIONS and the handoff (US-006).
6. **A `[HUMAN]` thelab A/B** on the shipped build, recorded only (US-007).

## Goals

- Both captured challenge shapes produce `challenge_signals` and are not cached.
- CI proves on the built image that libcurl delivers compressed bytes, applies the pin, ignores
  proxy variables, refuses non-HTTP protocols and aborts an abandoned hop, and that a bomb in each
  advertised encoding is refused.
- Impersonation is the shipped default at the end of the epic, with a written runbook to update
  the stack or turn it off.

## User Stories

### US-001: Challenge markers for the AWS WAF 202 page and the newer Akamai variant

**Priority:** P1

**Description:** As a consumer, I want these two challenge pages flagged and kept out of the
cache, so that a challenge is never mistaken for, or cached as, page content.

**Independent Test:** Synthetic pages carrying each marker produce `challenge_marker` from
`detect_challenge`, prose-only negatives do not, and a 202 page carrying the AWS WAF marker is not
cached through `/retrieve`.

**Implementation Hints:**
- `_CHALLENGE_MARKERS` (`pipeline/stage5_url_audit.py:79`) is matched in the first 64 KiB by
  `detect_challenge(*, cf_challenge, waf_challenge, body)` with `window.find(marker)`. Markers are
  structural byte strings, never prose. Status is not an input: caching of a 2xx without signals
  is decided in the orchestrator.
- Evidence (captured 2026-12-01 from the dev host with curl_cffi 0.17.0; structural tokens only,
  no page text kept):
  - **AWS WAF challenge, 202, no `x-amzn-waf-action`:** a `<script src="https://<site>/__challenge_<random
    segment>/<…>/challenge.js">`. The src is absolute, so a `src="/__challenge_` anchor would miss
    it. Add an **all-of group**: `_CHALLENGE_MARKERS` gains support for a tuple meaning every part
    must appear in the window. The AWS entry is `(b"/__challenge_", b"/challenge.js")`. Existing
    single markers keep working unchanged.
  - **Akamai, newer variant** (about 1.9 KB): ids `sec-if-container` and `sec-cpt-if`. Add
    `b'id="sec-if-container"'` and `b'id="sec-cpt-if"'`, and keep `id="sec-if-cpt-container"`.
- **Decided: leave out `id="challenge-container"`.** It is a generic id that captcha widgets and
  ordinary templates use, and the AWS all-of group already identifies the page.
- Accepted residual (record it in Implementation Notes): any page can plant a marker in its first
  64 KiB to be flagged and skip the cache. That is true of every existing marker. The cost is a
  flag and a refetch bounded by admission, and sanitization is not affected.
- Fixtures are synthetic minimal HTML. Commit no captured markup, and never paste the random path
  segment: token-shaped literals are banned.
- `stage5_url_audit.py` is not hashed: confirm `sanitizer_revision` is unchanged.

**Acceptance Criteria:**
- [ ] `_CHALLENGE_MARKERS` supports all-of tuples; the AWS group `(b"/__challenge_",
      b"/challenge.js")` and the two Akamai ids are added, each with a one-line vendor comment;
      `id="challenge-container"` is not added
- [ ] `detect_challenge(cf_challenge=False, waf_challenge=False, body=<fixture>)` returns
      `("challenge_marker",)` for the AWS fixture and for each Akamai fixture
- [ ] Negatives return `()`: a page with only `/__challenge_` in prose, a page with only
      `/challenge.js`, a page whose prose says "verify you're not a robot", a page mentioning
      "Akamai"
- [ ] A marker beyond the 64 KiB window is not matched, for the new markers
- [ ] Through `/retrieve`, a 202 response carrying the AWS group is served with
      `challenge_signals` and not cached (modelled on the test at `tests/test_orchestrator.py`
      ~7818)
- [ ] `sanitizer_revision` is unchanged (measured)
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .` and `uv run ruff format --check .` pass
- [ ] `uv run pyright` passes with zero errors

### US-002: Real-curl transport smoke in the CI `smoke` job

**Priority:** P1

**Description:** As the maintainer, I want the built image to prove libcurl's real behaviour, so
that a curl_cffi upgrade cannot silently re-enable decoding, unpin a connection, honour a proxy or
drain a body.

**Independent Test:** The smoke passes on the current lock. Its hermetic helper tests show each
check reporting `fail:` against a deliberately wrong server or transport.

**Implementation Hints:**
- **Delivery, with no Dockerfile change**: copy the existing "CPU parity" step (`ci.yml` ~794). The
  image keeps smoke drivers out; its `COPY` list is enumerated. The step runs:

  ```
  docker run --rm --network none --memory 1g -e PYTHONPATH=/app
    -v "${PWD}/transport_smoke.py:/smoke/transport_smoke.py:ro"
    --entrypoint /app/.venv/bin/python "${IMAGE_REF}" /smoke/transport_smoke.py
  ```

  `--network none` enforces loopback-only; loopback still works. Add a `tests/test_dockerfile.py`
  assertion that `transport_smoke.py` is not copied into the image.
- `transport_smoke.py` at the repo root (flat layout), beside `contract_smoke.py`. It drives
  `ImpersonateTransport` **at the seam** with `PinnedRequest`s whose `ip` is `127.0.0.1` and whose
  hostname is `pinned.invalid`, which only `RESOLVE` can resolve under `--network none`. It never
  calls `fetch_url`, because `validate_url` correctly refuses loopback. Servers bind `127.0.0.1`
  on ephemeral ports. Each check has a 20 s timeout, and a timeout maps to `fail:<check>`.
- Checks, one closed token each, printed in order; exit non-zero on any failure:
  - `ok:version:<curl_cffi version>` (first line, for diagnosis).
  - `ok:undecoded-gzip`, `ok:undecoded-br`, `ok:undecoded-zstd`: the raw iterator yields bytes
    equal to the exact compressed bytes served, and `read_bounded_stream` with
    `IMPERSONATE_ENCODINGS` decodes them to the fixture.
  - `ok:bomb-refused-gzip`, `-br`, `-zstd`: about 4 MiB or less compressed, decoding just above
    `max_bytes`; the zstd bomb uses a window ≤ 2 MiB. Each raises `BodyTooLarge`.
  - `ok:pin-applied`: a request to `pinned.invalid` succeeds (it resolves only via `RESOLVE`) and
    `primary_ip == "127.0.0.1"`.
  - `ok:proxy-env-ignored`: with `ALL_PROXY`, `all_proxy`, `HTTP_PROXY`, `http_proxy`,
    `HTTPS_PROXY` and `https_proxy` pointing at a listener that counts connections, the request
    succeeds and the listener sees zero connections.
  - `ok:protocols-restricted`: an `ftp://` request is refused without a connection to an ftp
    listener.
  - `ok:redirect-abort`: a 302 carrying a 512 MiB body; the hop exits within 2 s and process RSS
    (`/proc/self/status` VmRSS) grows by less than 64 MiB.
  - `ok:profile-headers`: the server saw a Chrome User-Agent and an `Accept-Encoding` containing
    `br` and `zstd`.
  - `ok:plaintext-http11`: a plain-HTTP/1.1 server returns the fixture. Record the observed
    `Upgrade: h2c` / `HTTP2-Settings` headers as pinned behaviour (validation saw the chrome
    profile send them on `http://`). **TLS ALPN fallback is not tested in CI**; the docstring says
    so.
- Hermetic helper tests (`tests/test_transport_smoke.py`, mirroring `tests/test_contract_smoke.py`):
  the token vocabulary and exit-code logic, plus negatives where a server that returns a decoded
  body yields `fail:undecoded-*` and a never-refusing decoder yields `fail:bomb-refused-*`. Real
  sockets stay out of pytest.
- `tests/test_ci_workflow.py` (`TestSmokeJob`): pin the step's command, `--network none`, the
  read-only mount, no `continue-on-error`, and a step `timeout-minutes`.
- JA4 verification is optional. If added, compare JA4, not a fixed JA3 hash: Chrome permutes its
  extension order.

**Acceptance Criteria:**
- [ ] The CI `smoke` job runs `transport_smoke.py` through `docker run --rm --network none
      --memory 1g` with a read-only mount and the image's interpreter; `transport_smoke.py` is
      not in the image (a `tests/test_dockerfile.py` assertion)
- [ ] It prints `ok:version:<v>` first and one token for each listed check
- [ ] `ok:undecoded-gzip|br|zstd`: the raw bytes equal the served compressed bytes and decode
      correctly
- [ ] `ok:bomb-refused-gzip|br|zstd` within the stated bomb bounds
- [ ] `ok:pin-applied`, `ok:proxy-env-ignored`, `ok:protocols-restricted` as specified
- [ ] `ok:redirect-abort`: exit within 2 s, RSS growth < 64 MiB
- [ ] `ok:profile-headers` and `ok:plaintext-http11` as specified; the docstring states TLS ALPN
      fallback is untested
- [ ] Each check has a 20 s timeout mapping to `fail:<check>`; any failure exits non-zero
- [ ] `tests/test_transport_smoke.py` covers the vocabulary, the exit logic and the negative cases;
      `tests/test_ci_workflow.py` pins the step
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .` and `uv run ruff format --check .` pass
- [ ] `uv run pyright` passes with zero errors

### US-003: Memory soak script for per-hop impersonated sessions

**Priority:** P2

**Description:** As the operator, I want a soak tool for many per-hop sessions, so that native
leaks can be checked on a real Linux host before and after an upgrade.

**Independent Test:** Its argument validation, RSS parsing and slope maths are unit-tested
hermetically; on Linux it prints samples and a slope.

**Implementation Hints:**
- `scripts/transport_soak.py`, run as `uv run python -m scripts.transport_soak` or, like the
  smoke, inside the image. It imports the loopback server and body helpers from the root
  `transport_smoke` module (the same way `tests/test_contract_smoke.py` imports
  `contract_smoke`).
- **Linux-only.** Read current RSS from `/proc/self/status` (`VmRSS`). Elsewhere, print
  `fail:unsupported-platform` and exit 2. `ru_maxrss` is a peak value, in different units per OS,
  and is not a leak signal.
- The server runs in a separate process (`multiprocessing`), so its memory does not confound the
  measurement. Fetches go through `ImpersonateTransport.open()`/`hop()` exactly as `fetch_url`
  makes them: a session per hop, closed on exit.
- Defaults `N=20000` fetches, sampled every `K=1000`. Output lines `rss:<fetches>:<kib>` and a
  final `slope_kib_per_1000:<float>` (least squares). Report only: exit 0 whatever the slope.
- The docstring states what it covers (per-hop session create and close over plaintext loopback)
  and what it does not (TLS, HTTP/2, BoringSSL contexts).
- Never a CI gate.

**Acceptance Criteria:**
- [ ] `scripts/transport_soak.py` runs N per-hop fetches through `ImpersonateTransport` against a
      server in a separate process and prints `rss:` lines and `slope_kib_per_1000:`
- [ ] On non-Linux it prints `fail:unsupported-platform` and exits 2
- [ ] Hermetic tests cover argument validation, `VmRSS` parsing and the slope
- [ ] It is not invoked by `uv run pytest` or CI
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .` and `uv run ruff format --check .` pass
- [ ] `uv run pyright` passes with zero errors

### US-004: The impersonation update runbook

**Priority:** P1

**Description:** As the operator, I want a written procedure to update, verify, roll back or turn
off the impersonating transport, so that its bundled native stack is maintained deliberately.

**Independent Test:** `docs/impersonation.md` exists, is linked from README, and contains each
named section with runnable commands.

**Implementation Hints:**
- New `docs/impersonation.md`, linked from `README.md`, with these sections:
  - **What it does and does not do:** the passive TLS/HTTP2 fingerprint only; no JS, no IP change,
    no cookies across fetches.
  - **Default and opt-out:** `FORAGE_FETCH_TRANSPORT=httpx` (the emergency switch; no rebuild).
  - **Bundled stack:** curl_cffi bundles libcurl, BoringSSL, zlib, Brotli, zstd and nghttp2
    (`curl_cffi.__curl_version__`); Debian updates and image scanners reading the Debian package
    database do not see them.
  - **Advisory watch:** GitHub security advisories and releases for `lexiforest/curl_cffi` and
    `lexiforest/curl-impersonate`, checked by the repo owner at each Forage release and within
    7 days of a published advisory.
  - **Tier 1, security bump** (stack advisory, no profile change):
    1. bump the floor and lock (`uv lock --upgrade-package curl_cffi`), checking the new wheel
       hashes in `uv.lock`;
    2. `uv run pytest` (the floor guard and the conftest guard);
    3. build a local candidate and run the transport smoke with the exact `docker run` command
       from US-002;
    4. run the soak (US-003) on a Linux host and compare slopes;
    5. merge.
  - **Tier 2, profile change or rising refusals:** Tier 1, plus the thelab scorecard A/B
    (`docs/scorecard.md` procedure), recorded there.
  - **Rollback:** revert the lock change, or set `FORAGE_FETCH_TRANSPORT=httpx`.
  - **Upstream issues to recheck on upgrade:** curl_cffi #908 (lost cancellation on close) and
    #677 (session memory with `RESOLVE`).

**Acceptance Criteria:**
- [ ] `docs/impersonation.md` exists, is linked from `README.md`, and has each section listed
      above, with the Tier 1 commands written out
- [ ] Full test suite passes (`uv run pytest`)

### US-005: Flip the shipped default to impersonate

**Priority:** P1

**Description:** As the owner, I want impersonation on by default now that the image-level proof
and runbook exist, so that every deployment gets the gain and `httpx` remains the opt-out.

**Independent Test:** With no key and no env var, boot resolves `impersonate` (source `default`).
Shipped `config.yaml` says `impersonate`, the CI smoke expects `impersonate`, and
`sanitizer_revision` is unchanged.

**Implementation Hints:**
- Depends on US-002 (smoke green in CI) and US-004 (runbook written), which precede it by ID.
- `DEFAULT_FETCH_TRANSPORT = IMPERSONATE` in `pipeline/retrieve_limits.py`. Shipped `config.yaml`:
  `fetch_transport: impersonate`, with the comment rewritten (the opt-out is
  `FORAGE_FETCH_TRANSPORT=httpx`). `bench/config.yaml` stays `httpx` (spec 2's decision).
- CI `smoke`: `--expect-transport impersonate` (`tests/test_ci_workflow.py` pin updated).
- Tests that exercise the real `fetch_url` through the app must still pin `httpx` or inject a
  fake. The conftest guard (spec 2 US-002) fails any that do not.
- `fetch_transport` is not a revision input: confirm `sanitizer_revision` is unchanged under
  default, `config.yaml` and `bench/config.yaml` by measurement.
- Update `docs/configuration.md`'s default column and the boot-probe note.

**Acceptance Criteria:**
- [ ] `DEFAULT_FETCH_TRANSPORT` is `impersonate`; with no key and no env var, boot resolves
      `impersonate` with source `default` (test)
- [ ] Shipped `config.yaml` sets `impersonate` with an opt-out comment; `bench/config.yaml` stays
      `httpx`
- [ ] The CI smoke passes `--expect-transport impersonate`, pinned in `tests/test_ci_workflow.py`
- [ ] `sanitizer_revision` is unchanged under all three configs (measured)
- [ ] `docs/configuration.md` shows the new default
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .` and `uv run ruff format --check .` pass
- [ ] `uv run pyright` passes with zero errors

### US-006: Docs, DECISIONS, GOTCHAS and handoff

**Priority:** P2

**Description:** As the next maintainer, I want the transport, its default and its trade-offs
written where the repo keeps them, so that nobody has to rediscover them.

**Independent Test:** Each listed file contains the named entry, and the doc guard tests pass.

**Implementation Hints:**
- `docs/configuration.md` checklist: `retrieve.fetch_transport`, `FORAGE_FETCH_TRANSPORT`, the
  precedence, the boot probe and its refusal, the `user_agents`-ignored note, and the `/health`
  fields `fetch_transport` and `fetch_impersonation_version`. Complete what specs 2–3 added;
  do not duplicate.
- `kit_tools/arch/SECURITY.md` (unconditional): replace the "User-Agent rotation … from
  `user_agents`" statement in the `fetch_url` section with the transport seam. SSRF rules are
  transport-independent; the impersonating transport builds its URL from validated parts and
  checks `primary_ip`.
- `kit_tools/docs/ENV_REFERENCE.md`: `FORAGE_FETCH_TRANSPORT`. `kit_tools/docs/CI_CD.md`: the
  transport smoke step.
- `kit_tools/arch/DECISIONS.md` (`### YYYY-MM-DD: <title>` entries; update "Last updated"):
  1. Impersonation on by default: an agent fetching on a user's behalf, as a browser would; owner
     decision 2026-12-01; `httpx` the opt-out.
  2. Decoding in Forage, not libcurl; per-caller accepted encodings.
  3. wreq-python/rnet deferred: no documented Python DNS override or decoding switch.
  4. The transport is not a cache-key input.
  5. One curl session per hop with the cookie jar carried within a fetch; hop exit closes the
     session.
- `kit_tools/docs/GOTCHAS.md`:
  - never set a custom UA with impersonation;
  - `HTTP_CONTENT_DECODING=0` and `trust_env=False` are load-bearing;
  - never `aclose()` or drain a hop;
  - curl_cffi #908.
- Poppy note in `docs/bootstrap-notes.md`: the default changes Poppy's fetch fingerprint; Poppy
  needs no config change; the opt-out is `FORAGE_FETCH_TRANSPORT=httpx`.
- `docs/scorecard.md`: replace "TLS impersonation" under "Inputs for the deferred decisions" with
  a pointer to this epic.
- **Last step:** refresh the test count in CLAUDE.md (~line 131) and prepend a
  `(transport-rollout: A -> B; …)` delta to the `kit_tools/testing/TESTING_GUIDE.md` history line
  in its existing format, from `uv run pytest --collect-only -q | tail -1`. A later test change
  reopens it.

**Acceptance Criteria:**
- [ ] `docs/configuration.md` covers each checklist item
- [ ] `kit_tools/arch/SECURITY.md`'s UA-rotation statement is replaced as described;
      `ENV_REFERENCE.md` and `CI_CD.md` are updated
- [ ] `kit_tools/arch/DECISIONS.md` has the five entries, and its "Last updated" is current
- [ ] `kit_tools/docs/GOTCHAS.md` has the four entries
- [ ] The Poppy note and the scorecard pointer are written
- [ ] CLAUDE.md and the TESTING_GUIDE delta match `--collect-only`, done as the last step
- [ ] `tests/test_governance_docs.py` and `tests/test_corpus_docs.py` pass
- [ ] Full test suite passes (`uv run pytest`)

### US-007: [HUMAN] Thelab A/B on the shipped build

**Priority:** P3

**Description:** As the owner, I want the A/B rerun on the build this epic ships, so that the
recorded gain reflects curl_cffi ≥ 0.17.0 and per-hop cookies, not the 0.11.4 prototype.

**Independent Test:** `docs/scorecard.md` gains a dated section with both arms' tables, the hand
check, the image digest and the egress class.

**Implementation Hints:**
- Precondition: the epic branch is rebased onto `main` after web fidelity merges. Execution stops
  here for the owner.
- On thelab: build **one** image from this epic's branch. Run it twice back to back, with
  `FORAGE_FETCH_TRANSPORT=httpx` and with the default, and run the scorecard against each arm
  (procedure in `docs/scorecard.md`). Hand-check every `silent_miss` in the impersonated arm and fix
  stale phrases per the site-list rules. Note any site where cookies on a redirect plausibly
  mattered. Record counts only; **no threshold** (owner decision 2026-12-01).
- Record the egress class beside the 2026-12-01 numbers, with a comparability caveat if it
  differs.
- Optionally run the soak on thelab and record the slope.
- Clean up per the thelab rule (scratch dirs, images, volumes; never production; BuildKit cache is
  the owner's call).

**Acceptance Criteria:**
- [ ] `docs/scorecard.md` records date, host and egress class, the image digest, the env value per
      arm, and both arms' outcome tables with the per-URL transition summary (counts only)
- [ ] Every impersonated-arm `silent_miss` was hand-checked
- [ ] Thelab scratch artefacts are cleaned up

## Edge Cases

- A challenge page carrying a header and a new marker yields both signals in fixed order (US-001).
- The CI runner has no IPv6: the smoke uses IPv4 loopback only (US-002).
- `--network none` means no DNS. `pinned.invalid` resolving at all proves `RESOLVE` applied
  (US-002).
- A bomb larger than the container memory would be an OOM kill, not a token: bombs are bounded and
  the container is capped at 1 GiB (US-002).
- Pages cached under httpx before the flip serve until their TTL (US-005; DECISIONS entry 4).

## Out of Scope

- Sanitization changes driven by challenge signals.
- JA4 verification as a required gate; TLS ALPN fallback testing in CI.
- Proton VPN egress (separate epic).

## Assumptions

- The captured structural tokens stay stable long enough to be worth matching; they are cheap to
  replace.

## Technical Considerations

- No hashed source moves in this spec (confirmed per story); no contract change.
- US-005 runs after US-002 and US-004, and the IDs follow execution order.

## Related Documentation

- `pipeline/stage5_url_audit.py`, `contract_smoke.py`, `.github/workflows/ci.yml` (CPU-parity
  step)
- `docs/scorecard.md`, `docs/configuration.md`, `kit_tools/arch/DECISIONS.md`,
  `kit_tools/arch/SECURITY.md`, `kit_tools/docs/GOTCHAS.md`

## Implementation Notes

_Filled in during execution._

## Refinement Notes

### Research Findings

**Decision:** Marker tokens come from a 2026-12-01 structural capture (title, ids, script hosts
only). sharp-search carries only the two markers Forage already has. The AWS script src is
absolute, hence the all-of group.

**Decision:** Real-curl checks live in an image smoke run with `docker run --network none` and a
read-only mount (the CPU-parity pattern), not in pytest and not in the image.
**Rationale:** The hermetic guard is an invariant; the image keeps smoke drivers out; validation
round 1 found the original `docker exec` plan had nothing to exec.

**Decision:** The default flips here, after the smoke and the runbook.

### Scope Adjustments

- Round 1 added US-005 (the flip, moved from spec 2) and split the runbook (US-004) from the docs
  (US-006).

### Decisions Made

- The A/B is recorded only.
- `id="challenge-container"` excluded.

## Clarifications

### Session 2026-12-01

- Q: Acceptance gate? → A: Record only, no threshold (owner).
- Validation round 1 (2026-12-01): smoke delivery, honest HTTP/1.1 naming, Linux-only soak,
  DECISIONS path, flip ordering.
