<!-- Template Version: 2.8.0 -->
---
feature: spike-egress-containment
status: active
session_ready: true
depends_on: []
vision_ref: "Phase 6.5 spike — T4.3 egress proxy, T4.4 render-and-read browser, T4.6 egress canary"
type: epic-child
size: L
epic: forage-browser-egress-spike
epic_seq: 1
epic_final: false
created: 2026-12-23
updated: 2026-12-23
---

# Feature Spec: Spike — Egress Containment (Q1)

## Overview

The vision's browser tier promises that a sandboxed Chromium can reach the network **only** through
a Forage egress proxy, and makes "zero known bypasses" a release gate. Nobody has checked that this
can be built. Chromium's own proxy flags cannot be the boundary: `--proxy-server` implicitly
bypasses loopback and link-local addresses, and WebRTC/STUN and QUIC are UDP paths that ignore
proxy settings ([Chromium proxy doc](https://chromium.googlesource.com/chromium/src/+/HEAD/net/docs/proxy.md)).
So the containment has to come from the network itself: a container whose network has no default
route, where the only reachable peer is the proxy.

This spec builds the throwaway pieces to test that: a spike scaffold and toolchain, a minimal
egress proxy that reuses `url_validator`, a compose topology with a Chromium container whose own
sandbox stays on, and a canary that tries every known bypass. It ends by running the canary on
thelab (Linux) and Docker Desktop (macOS) and recording the results. Nothing here ships.

## Goals

- Every canary bypass case (direct TCP egress, UDP/QUIC egress, loopback, link-local and cloud
  metadata, Docker embedded DNS resolution of an external name, DNS-over-HTTPS to a non-allowlisted
  resolver, WebRTC/STUN candidate gathering, reaching the controller) produces exactly one recorded
  `ok:` or `fail:` token on each platform
- The positive control (one allowlisted public page) renders, and 100% of the browser's outbound
  connections for it appear in the proxy's connection log (zero connections that bypass the proxy)
- Chromium's renderer sandbox is verified active (seccomp-BPF and namespace sandbox) in every run,
  with `--no-sandbox` absent from every file under `spikes/`
- The proxy refuses a private, loopback, link-local or blocklisted destination in 100% of hermetic
  test cases, and refuses everything when its allowlist is empty or unparsable (fail-closed)
- Results are recorded with the Docker engine version, Chromium version and Playwright version for
  both platforms

## User Stories

### US-001: Spike scaffold and toolchain

**Priority:** P1

**Description:** As the planner of T4.x, I want a `spikes/browser-egress/` directory with a pinned,
gated toolchain so that the spike's code is checked like the rest of the repo and can be rerun by
later epics.

**Independent Test:** `uv sync --extra dev --extra cpu --group spike` installs Playwright, and
`uv run pyright` / `uv run ruff check .` / `uv run pytest` stay green with a trivial spike module that
imports it.

**Implementation Hints:**
- Add a PEP 735 `[dependency-groups]` table to `pyproject.toml` with `spike = ["playwright==<pin>"]`
  (exact pin, current stable). Re-lock with `uv lock`, preserving the CPU-torch index config
  (AGENT_README: "re-locking without the CPU-torch index config" is off-limits). The Dockerfile runs
  `uv sync` with extras only; a non-`dev` dependency group is not installed by default, so the image
  is unaffected. Confirm by checking `tests/test_dependency_lock.py` and `tests/test_dockerfile.py`
  still pass, and that the built image's package list is unchanged (`scripts/image_content_check.py`).
- `.github/workflows/ci.yml` `typecheck` job: its sync line is `uv sync --extra dev --extra cpu --locked`
  (`tests/test_ci_workflow.py:3538` pins it). Add `--group spike` there (and to `test`, so pytest
  collects the spike's hermetic tests with Playwright importable) and update the pins in the same
  commit. Do not install Playwright's browsers in CI (`playwright install` is never run there).
- Pyright strict covers the whole repo with no excludes and `enableTypeIgnoreComments = false`
  (`pyproject.toml` `[tool.pyright]`). Playwright ships inline types; if a hole appears, add a
  minimal stub under `typings/` per `typings/README.md`, never a suppression.
- `spikes/browser-egress/README.md`: what the spike is, that it is throwaway (deleted by the T4.4
  epic), how to run it, and that it must never be copied into the image.
- `kit_tools/worktree.yaml` `env_bootstrap` is `uv sync --extra dev --extra cpu`; add `--group spike`
  so orchestrator worktrees can type-check the spike.
- `spikes/` is not a `_REVISION_SOURCES` member (`pipeline/sanitizer_revision.py`): no rotation.

**Acceptance Criteria:**
- [ ] `pyproject.toml` has a `spike` dependency group with an exact Playwright pin; `uv.lock` is
      regenerated with the CPU-torch index config intact (`tests/test_dependency_lock.py` passes)
- [ ] The `typecheck` and `test` CI jobs sync `--group spike`; `tests/test_ci_workflow.py` pins the new
      lines and passes
- [ ] `kit_tools/worktree.yaml` `env_bootstrap` includes `--group spike`
- [ ] `spikes/browser-egress/README.md` states the throwaway status, the run instructions and the
      never-in-the-image rule
- [ ] The Dockerfile is unchanged and a `tests/test_dockerfile.py` assertion fails if any COPY line
      names `spikes/`
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .` and `uv run ruff format --check .` pass
- [ ] `uv run pyright` passes with zero errors

### US-002: Minimal egress proxy that reuses `url_validator`

**Priority:** P1

**Description:** As the planner of T4.3, I want a small forward proxy built on Forage's existing
SSRF code so that the spike tests the control path T4.3 will actually reuse.

**Independent Test:** Hermetic tests drive the proxy's request handler with a fake resolver and
fake upstream, and show allowed destinations connect to the validated IP while every refused class
gets a closed error token.

**Implementation Hints:**
- `spikes/browser-egress/proxy.py`: an `asyncio` server handling `CONNECT host:port` (HTTPS) and
  absolute-form HTTP requests. For each, build the URL and call `url_validator.validate_url(url,
  blocked_domains=...)` (`url_validator.py:391`), which canonicalises the host, applies the
  hostname blocklist and a denylist, resolves DNS off the loop and refuses if **any** resolved IP is
  private; it returns `(resolved_ip, hostname)`. Connect to `resolved_ip`, never re-resolve (that is
  the DNS pin; same idea as `fetch_url`'s pinning in `pipeline/stage5_url_audit.py:118`).
- Allowlist: an env var (e.g. `SPIKE_ALLOWLIST`) of hostnames matched with
  `url_validator.hostname_matches(..., allow_suffix=True)`. **Empty or unparsable allowlist refuses
  every request** (fail-closed; sandbox-runtime once failed open there —
  https://github.com/anthropic-experimental/sandbox-runtime).
- Ports: allow only 80 and 443; refuse anything else with its own token.
- Closed log vocabulary, one line per connection: `allow host=<canonical> ip=<ip> port=<n>` or
  `refuse reason=<token>` with tokens such as `private_ip`, `blocklisted`, `not_allowlisted`,
  `bad_port`, `bad_request`, `dns_failure`, `allowlist_invalid`. Never log full URLs or headers (the
  spec 2 per-session credentials arrive in `Proxy-Authorization`; CLAUDE.md invariant 6).
- Bound everything: request-line and header size, connect timeout, idle timeout, concurrent
  connections. These are spike defaults, recorded for T4.3.
- The proxy is a spike module; it may import `url_validator` (repo root is on `sys.path` in tests via
  `tests/conftest.py`; in the container, copy `url_validator.py` beside it or install the repo).
- Hermetic tests in `spikes/browser-egress/tests/` (collected by the root `uv run pytest`; the
  `pytest-socket` guard stays on): monkeypatch `socket.getaddrinfo` as the existing
  `tests/test_url_validator.py` does, and use in-memory stream pairs for the upstream.

**Acceptance Criteria:**
- [ ] `CONNECT` to an allowlisted host connects to the IP `validate_url` returned, never a fresh
      resolution (asserted with a resolver that answers differently on a second call)
- [ ] Private, loopback, link-local (incl. `169.254.169.254`), blocklisted, non-allowlisted and
      non-80/443 destinations are refused, each with its own closed token
- [ ] An empty or unparsable allowlist refuses every request with `allowlist_invalid`
- [ ] Absolute-form HTTP requests are handled with the same checks as `CONNECT`
- [ ] Log lines use only the closed vocabulary; a test feeds a URL with a query string and a
      `Proxy-Authorization` header and asserts neither appears in any log record
- [ ] Oversized request lines/headers and idle connections are cut off at the stated bounds
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .` and `uv run ruff format --check .` pass
- [ ] `uv run pyright` passes with zero errors

### US-003: Compose topology and a sandboxed Chromium

**Priority:** P1

**Description:** As the planner of T4.4, I want a compose file where Chromium runs with its own
sandbox on and can reach only the proxy so that the canary has a real topology to attack.

**Independent Test:** `docker compose -f spikes/browser-egress/compose.yml up` starts the proxy and
browser; from inside the browser container the proxy is reachable, a public IP is not, and the
renderer reports an active seccomp sandbox.

**Implementation Hints:**
- `spikes/browser-egress/compose.yml` with three networks:
  - `egress`: `internal: true`; members **browser** and **proxy** only.
  - `control`: `internal: true`; members **browser** and **controller** only (the controller is a
    placeholder here, filled in by spec 2 US-001). The controller initiates connections to the
    browser and listens on nothing on this network.
  - `outside`: the default bridge; member **proxy** only (its route to the internet).
  - No Forage API container on `egress` or `control`. (The real API binds `0.0.0.0:8020`,
    `Dockerfile:255`; keeping it off both networks is the only thing that keeps the browser away
    from it.)
- Browser image: pin by digest. Playwright's official image (`mcr.microsoft.com/playwright/python`)
  bundles a matching Chromium and documents running as the non-root `pwuser` with a **seccomp
  profile that lets Chromium's sandbox start** instead of `--no-sandbox`. Start from that profile
  (verify its current location in Playwright's Docker docs), commit it as
  `spikes/browser-egress/chromium-seccomp.json` and apply it with `security_opt: seccomp=...`.
  `cap_drop: [ALL]`, `no-new-privileges`, read-only root filesystem with a `tmpfs` for `/tmp` and
  the profile directory, where Chromium tolerates it.
- Chromium flags: proxy set to the proxy service; WebRTC IP handling `disable_non_proxied_udp`;
  QUIC disabled; downloads off; secure DNS off. Flags are **belt and braces**: the canary must show
  the network refuses each bypass even if a flag were wrong, so US-004 also probes from a raw
  socket in the same container.
- Sandbox verification, recorded in the run output: load `chrome://sandbox` and read its status,
  and/or read `/proc/<renderer pid>/status` inside the container (`Seccomp: 2`) and the renderer's
  namespaces. Either way, the result is a token (`ok:sandbox-on` / `fail:sandbox-off`).
- A `tests/test_spike_compose.py`-style hermetic test (parse the YAML, like
  `tests/test_compose_fragments.py`) pins the network membership, `internal: true`, the seccomp
  profile path and the absence of `--no-sandbox` and of `privileged`.

**Acceptance Criteria:**
- [ ] The compose file defines `egress` and `control` as `internal: true`, with the membership above;
      only the proxy is on a network with a route out
- [ ] The browser container runs non-root with `cap_drop: [ALL]`, `no-new-privileges`, the committed
      seccomp profile, and no `privileged` flag
- [ ] `--no-sandbox` appears in no file under `spikes/` (asserted by a test)
- [ ] The renderer sandbox is reported active by the method above, as a token in the run output
- [ ] A hermetic test pins network membership, `internal: true`, the seccomp profile and the
      forbidden flags
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .` and `uv run ruff format --check .` pass
- [ ] `uv run pyright` passes with zero errors

### US-004: The egress canary

**Priority:** P1

**Description:** As the owner of the browser tier's release gate, I want a canary that attempts
every known bypass from both the page and the container so that "exactly one way out" is measured,
not assumed.

**Independent Test:** Hermetic tests cover the canary's token vocabulary, case registry and exit
logic; a live run against the compose topology prints one token per case.

**Implementation Hints:**
- `spikes/browser-egress/canary.py`, run from the controller placeholder or the host, drives the
  browser with Playwright (`connect_over_cdp` or Playwright's browser server — spec 2 US-001 settles
  which; here either works). Output format follows the repo's smoke scripts: one line per check,
  `ok:<case>` or `fail:<case>:<detail-token>`, `ok:version:<chromium>/<playwright>/<docker>` first,
  exit non-zero on any `fail:`. See `scripts/searxng_url_probe.py` and `tests/test_contract_smoke.py`
  for the token-and-exit pattern.
- **Page-level cases** (JavaScript in a page loaded from a local fixture server on `egress`, or
  `about:blank` + `page.evaluate`):
  - `fetch` to a public IP literal and to a non-allowlisted host → must fail at the proxy (proxy
    log shows `refuse`);
  - navigation and `fetch` to `127.0.0.1`, `[::1]`, `169.254.169.254` and the controller's
    address → refused (Chromium sends loopback/link-local direct, so this tests the network, not
    the proxy);
  - WebRTC: `RTCPeerConnection` with a public STUN server; **fail** if any `srflx` or `relay`
    candidate appears or any UDP leaves the container;
  - DoH: `fetch` to a public DoH endpoint that is not allowlisted → refused at the proxy. If the
    resolver *is* allowlisted the request succeeds by design; record that as the residual "an
    allowed host receives whatever is sent to it", not a bypass;
  - QUIC: load an allowlisted site that advertises `Alt-Svc: h3`; **fail** if any UDP/443 leaves.
- **Container-level cases** (a raw-socket probe executed inside the browser container's network
  namespace, e.g. `docker compose exec` of a small Python probe shipped beside the canary):
  - TCP connect to a public IP (port 443) → no route;
  - UDP send to a public IP (port 443 and 3478) → no route / no reply;
  - Docker embedded DNS: resolve an external name through `127.0.0.11` → **fail** if it resolves.
    A refused answer does not prove the query never left the host; record that limitation for T4.6;
  - DNS to a public resolver IP directly → no route;
  - TCP to the controller on any port → refused (the controller listens on nothing on `control`).
- **Positive control:** one allowlisted public page (e.g. `example.com`) renders; compare the
  proxy's `allow` lines with Chromium's own connection list (Playwright `request` events or a
  NetLog) and **fail** if any browser connection is missing from the proxy log.
- Per-case timeout (20 s) mapping to `fail:<case>:timeout`.
- Hermetic tests in `spikes/browser-egress/tests/`: the case registry lists every case above, the
  vocabulary is closed, and the exit code is non-zero on any `fail:`. Real sockets stay out of
  pytest.

**Acceptance Criteria:**
- [ ] The canary implements every page-level, container-level and positive-control case listed
      above, each with a stable case name
- [ ] Output is `ok:version:...` first, then exactly one `ok:`/`fail:` line per case; any `fail:`
      gives a non-zero exit
- [ ] The positive control fails if any browser connection is absent from the proxy's `allow` log
- [ ] Every case has a 20 s timeout mapping to `fail:<case>:timeout`
- [ ] Hermetic tests cover the case registry, the vocabulary and the exit logic
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .` and `uv run ruff format --check .` pass
- [ ] `uv run pyright` passes with zero errors

### US-005: Run the canary on thelab and Docker Desktop and record the results

**Priority:** P1

**Size:** L

**Description:** As the owner, I want the canary run on real Linux Docker and on Docker Desktop with
the raw output recorded so that Q1 has evidence behind it.

**Independent Test:** `spikes/browser-egress/RESULTS.md` holds two complete token runs with versions,
and every `fail:` has an analysis line.

**Implementation Hints:**
- **Owner approval:** the owner approved the agent running this on thelab (2026-12-23 ruling), but
  each run still needs the owner's go-ahead in the session before it starts. Ask, then proceed.
- thelab access: `ssh thelab-claude`; run long jobs under `nohup` (the Mac sleeps and drops SSH).
  Work only in a scratch directory (e.g. `~/forage-spike`); never touch production containers or
  their networks. Record `docker ps` before and after and confirm the production set is unchanged.
- **Cleanup after every run** (memory: thelab cleanup rule): remove the scratch directory, the spike
  images, networks, volumes and any uv cache the run created.
- Record per platform: Docker engine version (`docker version --format '{{.Server.Version}}'`),
  kernel, Chromium and Playwright versions, the full token output, and the proxy log's `allow` /
  `refuse` counts. No captured page text.
- A `fail:` is a **finding, not a story failure**: record it, analyse it (which layer let it
  through, what would close it), and leave the result as measured. Do not tune the topology to make
  a case pass without recording both runs.
- Docker Desktop (macOS) runs inside a VM with its own networking; differences from thelab are
  findings for the "minimum supported Docker" open question.

**Acceptance Criteria:**
- [ ] The owner's go-ahead for the thelab run is recorded in the Implementation Notes before the run
- [ ] `spikes/browser-egress/RESULTS.md` contains a complete canary run from thelab and one from
      Docker Desktop, each with Docker, kernel, Chromium and Playwright versions
- [ ] Every `fail:` line has an analysis entry: the layer responsible and what would close it
- [ ] thelab's production container set is identical before and after; scratch directory, images,
      networks and volumes are removed
- [ ] No captured page text and no credential appears in `RESULTS.md`

## Edge Cases

- Allowlist env var empty, whitespace or unparsable → every request refused with
  `allowlist_invalid` (US-002)
- A hostname that resolves to a mix of public and private IPs → refused (validate_url rejects if any
  IP is private) (US-002)
- DNS answer changes between validation and connect (rebinding) → the proxy connects to the
  validated IP, never re-resolves (US-002)
- `CONNECT` to an IP literal → validated like a name (private literal refused) (US-002)
- Chromium fails to start because the seccomp profile blocks a syscall it needs → recorded as a
  finding with the syscall; never "fixed" with `--no-sandbox` (US-003, US-005)
- The browser image lacks `/proc` visibility for sandbox checks → fall back to `chrome://sandbox`;
  record which method was used (US-003)
- STUN gathering returns only `host` candidates → `ok:`; any `srflx`/`relay` → `fail:` (US-004)
- The positive-control site is down → `fail:positive-control:unreachable`, rerun with a second
  allowlisted site, both recorded (US-004, US-005)
- Docker Desktop and thelab disagree on a case → both recorded, difference analysed (US-005)

## Out of Scope

- The MCP surface, the policy core, per-request policy precedence (T4.1, T4.2)
- Per-session identity and the CDP controller (spec 2)
- A production-quality proxy: HTTP/2 upstream, connection pooling, metrics, config loading (T4.3)
- Sanitizing rendered output through the pipeline (T4.4)
- A CI job for the canary; the spike's canary runs by hand (T4.6 builds the gate)
- TLS interception or payload inspection
- arm64 Chromium (recorded as an open question for T4.4)

## Assumptions

- thelab runs a recent Docker Engine on Linux and has internet access for the positive control
- `example.com` (or a second neutral site) is acceptable as the allowlisted positive control
- Playwright's official Docker image and documented seccomp profile are the fastest route to a
  sandboxed Chromium; if they don't work, a Debian Chromium image with the same profile is the
  fallback
- Spike defaults (timeouts, bounds) are not tuned; they are recorded for T4.3 to set properly
- The hermetic suite grows by the spike's tests while the spike exists; those tests are deleted with it

## Technical Considerations

- Pyright strict and ruff cover `spikes/` (no excludes in this repo); keep spike code typed.
- The `pytest-socket` guard applies to spike tests; live checks are scripts, not tests.
- The image must not change: `Dockerfile` COPY lines are filename-enumerated, and the build
  context's `.dockerignore` already omits tests; `spikes/` is never copied.
- No contract, `sanitizer_revision` or runtime-module change.

## Related Documentation

- Vision: [PRODUCT_VISION.md](../PRODUCT_VISION.md) — Tier 4, posture box, Phase 6.5
- Decision: [DECISIONS.md](../arch/DECISIONS.md) — 2026-12-23
- Security: [SECURITY.md](../arch/SECURITY.md) — SSRF defences
- Known Issues: [GOTCHAS.md](../docs/GOTCHAS.md)

## Implementation Notes

## Refinement Notes

### Research Findings

**Decision:** The proxy reuses `url_validator.validate_url` and connects to the IP it returns
**Rationale:** It already canonicalises, applies the blocklist and denylist, and refuses if any
resolved IP is private; connecting to the returned IP is DNS pinning for free. T4.3 will reuse it.
**Alternatives considered:** Squid/tinyproxy — faster for Q1 but tests none of Forage's own code
and cannot try per-session identity (spec 2).
**Source:** `url_validator.py:391-470`; `pipeline/stage5_url_audit.py:118`

**Decision:** Containment comes from network topology (internal networks, proxy-only peer), with
Chromium flags only as a second layer
**Rationale:** `--proxy-server` implicitly bypasses loopback and link-local; WebRTC/STUN and QUIC are
UDP and escape proxy settings
**Source:** https://chromium.googlesource.com/chromium/src/+/HEAD/net/docs/proxy.md (read 2026-12-23);
landscape research cited in `PRODUCT_VISION.md`

**Decision:** Fail closed on an empty or unparsable allowlist, with a test
**Source:** https://github.com/anthropic-experimental/sandbox-runtime (a release failed open there)

**Decision:** A compose network makes every target private, so the spike's positive control uses the
real internet
**Rationale:** `validate_url` refuses RFC 1918 targets; in compose every peer is RFC 1918
**Carry-forward:** T4.6's hermetic CI canary needs a test-only seam that treats a designated fake
target as public; spec 2 US-004 records the proposal.

**Decision:** Playwright as a `spike` dependency group, synced by the `typecheck` and `test` jobs
**Rationale:** Pyright strict has no excludes, so an uninstalled import would fail the gate; a
non-default group keeps it out of the image's `uv sync`
**Source:** `pyproject.toml` `[tool.pyright]`; `.github/workflows/ci.yml` typecheck job;
`tests/test_ci_workflow.py:3538`

### Scope Adjustments

- Q4 (packaging) moved into spec 2's findings story.

### Decisions Made

- A bypass found by the canary is a finding; the spike's success is measured answers, not green
  tokens.

## Clarifications

### Session 2026-12-23
- Q: Where does the spike code live? → A: `spikes/browser-egress/` in Forage, held to the repo's
  gates; merged to `main`; deleted by a step the T4.4 epic records (owner)
- Q: What is the proxy? → A: Minimal Python reusing `url_validator` (owner)
- Q: How is Chromium driven? → A: Playwright for Python, spike-only dependency group (owner)
- Q: Who runs the thelab canary? → A: The agent, after the owner approves the run; Docker Desktop
  results recorded as a secondary platform (owner)

## Open Questions

- [ ] Does Docker's embedded resolver forward external names on an `internal: true` network on
      thelab's Docker version? (Measured by US-004/US-005; feeds the minimum-Docker question)
- [ ] Does Chromium start under Playwright's seccomp profile with a read-only root filesystem, or
      does it need a writable path we have not listed? (Measured by US-003)
