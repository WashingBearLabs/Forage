<!-- Template Version: 2.8.0 -->
---
feature: spike-browser-control
status: active
session_ready: true
depends_on: [spike-egress-containment]
vision_ref: "Phase 6.5 spike — T4.1 policy propagation, T4.3 session identity, T4.4 browser control and packaging"
type: epic-child
size: L
epic: forage-browser-egress-spike
epic_seq: 2
epic_final: true
created: 2026-12-23
updated: 2026-12-23
---

# Feature Spec: Spike — Browser Control, Session Identity and Packaging (Q2–Q4)

## Overview

Spec 1 proves (or disproves) that the browser has one way out. This spec answers the three questions
the T4.x epics need next:

- **Q2 — control.** Forage must drive Chromium without holding the raw Docker socket, which is root
  on the host. The candidate built in full is a **long-lived browser service** that a controller
  drives over CDP (or Playwright's browser-server protocol) on the `control` network, which the
  Forage API is not on. The alternative, **per-session containers** started through a restricted
  launcher, is measured lightly.
- **Q3 — session identity.** A forward proxy sees `CONNECT host:port` and nothing else. The
  candidate is a **per-session proxy credential**: each browser context authenticates to the proxy
  with its own random credential, and the proxy maps credential → session → policy.
- **Q4 — packaging.** With both halves built, recommend how the proxy, the browser and the
  controller are packaged and deployed.

It ends with the findings record that the T4.1, T4.3, T4.4 and T4.6 epics are planned from.

## Goals

- A controller on `control` renders an allowlisted page and returns its accessibility-tree text,
  with the controller listening on no port the browser can reach (canary case from spec 1 stays
  `ok:`)
- Two concurrent sessions with different allowlists are enforced independently: zero requests
  allowed for a session outside its own allowlist across the test run
- A session's proxy credential appears in no log line and cannot be used after its context closes
- Measured and recorded: browser-service idle memory, memory per additional context, context
  creation time, first-render latency for the positive-control page; and for per-session containers,
  cold-start time and memory per container
- `docs/spikes/browser-egress.md` gives one recommendation for each of Q1–Q4 with the measurements
  behind it, and names the change each one makes to T4.1, T4.3, T4.4 and T4.6

## User Stories

### US-001: Long-lived browser service driven from the control network

**Priority:** P1

**Description:** As the planner of T4.4, I want a controller that drives a long-lived Chromium over
the control network so that we know whether this control model works without the Docker socket and
without giving the browser a route to its controller.

**Independent Test:** Running the controller against the spec 1 topology renders the
positive-control page in a fresh context, prints its accessibility-tree text length and timings, and
spec 1's "reach the controller" canary case stays `ok:`.

**Implementation Hints:**
- Replace spec 1's controller placeholder in `spikes/browser-egress/compose.yml` with
  `spikes/browser-egress/controller.py`. The controller **connects out** to the browser; it binds no
  listening socket on `control`.
- Two ways to expose the browser to the controller; try the first, fall back to the second, record
  which worked and why:
  1. Chromium's remote-debugging endpoint on the `control` interface, used with
     `playwright.chromium.connect_over_cdp(...)`. Recent Chromium releases restrict remote debugging
     (non-default `--user-data-dir` required, and the endpoint checks the `Host` header); verify the
     behaviour of the pinned version rather than assuming it.
  2. Playwright's browser server (`launch_server` / `playwright run-server`) in the browser
     container, used with `playwright.chromium.connect(ws_endpoint)`.
- Either endpoint is a full remote-control surface. Record who can reach it (only the controller, by
  network membership) and whether a page inside the browser can reach it on loopback (Chromium sends
  loopback direct; spec 1's loopback case covers port 9222 or the server port explicitly — add it if
  missing).
- Each request: `browser.new_context(...)`, open a page, navigate, read the accessibility tree
  (`page.accessibility.snapshot()` or an `aria_snapshot` call — check the pinned Playwright API),
  close the context. Assert cookies/storage from one context are absent in the next.
- Measure with simple timers and `docker stats --no-stream`: idle service memory, memory with 1, 5
  and 10 open contexts, context-creation time, first-render latency (median of 10). Record raw
  numbers, platform and versions.
- Hermetic tests cover the controller's pure parts (argument handling, result shaping, timing
  aggregation); the live run is a script.

**Acceptance Criteria:**
- [ ] The controller renders the positive-control page in a fresh context and prints the
      accessibility-tree text length, context-creation time and render latency
- [ ] The controller binds no listening socket on `control` (asserted by inspecting the container's
      listening sockets in the run output), and spec 1's controller-reach canary case is `ok:`
- [ ] The browser's control endpoint (CDP or browser server) is unreachable from a page loaded in the
      browser, recorded as a canary token
- [ ] Cookies and storage set in one context are absent from the next context
- [ ] Memory (idle, 1/5/10 contexts) and latency measurements are recorded with platform and versions
- [ ] Which endpoint was used, and why the other was not, is recorded in the Implementation Notes
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .` and `uv run ruff format --check .` pass
- [ ] `uv run pyright` passes with zero errors

### US-002: Per-session proxy identity

**Priority:** P1

**Description:** As the planner of T4.1 and T4.3, I want each browser context to identify itself to
the proxy so that the proxy can apply that session's policy to every connection, including ones a
page's scripts open.

**Independent Test:** Two contexts open concurrently with different allowlists; a page in each
requests both allowlisted hosts; the proxy allows each only its own, and the counts match exactly.

**Implementation Hints:**
- Per-context proxy credentials: `browser.new_context(proxy={"server": ..., "username": <session-id>,
  "password": <random secret>})`. Check the pinned Playwright/Chromium behaviour for per-context
  proxies (some combinations required a launch-level proxy placeholder); record what was needed.
- The proxy (spec 1 US-002) gains a credential table: on `CONNECT` or absolute-form requests, read
  `Proxy-Authorization`, map it to a session, apply that session's allowlist; missing or unknown
  credentials → `407` and `refuse reason=no_session`. Secrets are compared in constant time
  (`hmac.compare_digest`) and **never logged**: log only a session id derived by the controller,
  never the credential.
- Revocation: when the controller closes a context it removes the credential; a reused credential is
  refused with `refuse reason=session_closed`.
- Cover every connection type a page can open and record which carry the credential: top-level
  navigation, subresources, `fetch`/XHR, WebSocket, a service worker's fetches (service workers are
  disabled in the topology; record that they are refused or never start), and a redirect to another
  allowlisted host.
- The controller-to-proxy channel for registering sessions is part of the finding: the spike may use
  a shared in-process table or a small registration endpoint on a network the browser is **not** on.
  Record the option chosen and the one T4.1/T4.3 should adopt (this is how policy travels from a
  call to a session to a connection).
- Hermetic tests: credential parsing, constant-time compare, unknown/closed credential handling,
  and the never-logged rule (a test feeds a credential and asserts it appears in no log record).

**Acceptance Criteria:**
- [ ] Two concurrent contexts with different allowlists: each is allowed only its own hosts; the
      proxy's allow/refuse counts per session match the expected table exactly
- [ ] Missing or unknown credentials get `407` and `no_session`; a credential used after its context
      closed gets `session_closed`
- [ ] The run records, per connection type (navigation, subresource, fetch/XHR, WebSocket, service
      worker, cross-host redirect), whether it carried the session credential
- [ ] No credential appears in any log line or in `RESULTS.md` (asserted by a hermetic test and by a
      grep of the run output)
- [ ] The session-registration channel used, and the one recommended for T4.1/T4.3, are recorded
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .` and `uv run ruff format --check .` pass
- [ ] `uv run pyright` passes with zero errors

### US-003: Measure per-session containers through a restricted launcher

**Priority:** P2

**Description:** As the planner of T4.4, I want the per-session container model measured enough to
compare honestly with the long-lived service, without building it in full.

**Independent Test:** A script starts and stops N browser containers through the chosen launcher
and records cold-start time, memory per container and what the launcher is permitted to do.

**Implementation Hints:**
- Forage must never hold the raw Docker socket. Candidate launchers, pick one and record why:
  rootless Podman (`podman run` with a user namespace), or a Docker socket proxy restricted to
  create/start/stop/remove of one image (for example a socket-proxy container with only those API
  endpoints enabled). Record exactly which API calls the launcher allows and what an attacker who
  owned the controller could still do with it.
- Measure only: cold start to first render of the positive-control page (median of 5), memory per
  running container, teardown time, and whether each container still meets spec 1's topology (only
  the proxy reachable). Reuse spec 1's canary against one launched container.
- Do not wire per-session containers into the controller or the proxy beyond what the measurement
  needs.
- Run on thelab under the same owner-approval and cleanup rules as spec 1 US-005, and on Docker
  Desktop if the launcher works there.

**Acceptance Criteria:**
- [ ] The launcher chosen, the exact operations it permits, and what a compromised controller could
      still do with it are recorded
- [ ] Cold-start-to-render time (median of 5), memory per container and teardown time are recorded
      with platform and versions
- [ ] Spec 1's canary runs against one launched container and its tokens are recorded
- [ ] thelab's production container set is unchanged and all spike artefacts are removed after the
      run; the owner's go-ahead is recorded first
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .` and `uv run ruff format --check .` pass
- [ ] `uv run pyright` passes with zero errors

### US-004: The findings record and the proposed decision

**Priority:** P1

**Description:** As the planner of T4.1, T4.3, T4.4 and T4.6, I want one document that answers Q1–Q4
with evidence so that those epics are planned from measurements, not guesses.

**Independent Test:** A reader can take `docs/spikes/browser-egress.md` and, for each of Q1–Q4, find
the answer, the measurement behind it, and the change it makes to each T4.x area.

**Implementation Hints:**
- `docs/spikes/browser-egress.md` sections:
  1. **Q1 containment:** the canary table from `spikes/browser-egress/RESULTS.md` (both platforms),
     each `fail:` with its analysis, the residuals (an allowed host receives whatever is sent; HTTPS
     uninspected; embedded-DNS query leakage if measured), and the proposed minimum Docker version.
  2. **Q2 control:** long-lived service vs per-session containers, with the US-001 and US-003
     numbers, the endpoint used, and the security of each control path. One recommendation.
  3. **Q3 session identity:** what carried the credential and what didn't; the registration
     channel; how T4.1's policy should travel from an MCP/HTTP call to a session to a connection.
  4. **Q4 packaging:** images and services for the proxy, the browser and the controller (is the
     controller inside the Forage API process or its own service?), with sizing from the
     measurements, and how this keeps the core lean with the browser off.
  5. **Carry-forward:** per T4.1, T4.3, T4.4, T4.6, the concrete changes (for example the T4.6
     fake-public seam for a hermetic CI canary; the Chromium flags and seccomp profile that worked;
     the proxy bounds to set properly).
- Append a DECISIONS entry `### 2026-MM-DD: Browser control model and packaging (proposed)`, status
  **Proposed**, summarising the Q2–Q4 recommendations and naming the T4.x epics as the place they
  are adopted or overturned.
- Update `kit_tools/PRODUCT_VISION.md` Open Questions: tick or annotate packaging and browser
  control, minimum Docker version and anything else the spike answered, linking the findings record.
- Record in the T4.4 area of the vision (or BACKLOG) that the T4.4 epic must include a step deleting
  `spikes/browser-egress/` and its `spike` dependency group.
- Docs only: no code change in this story.

**Acceptance Criteria:**
- [ ] `docs/spikes/browser-egress.md` exists with the five sections above, every claim traced to a
      recorded measurement or token
- [ ] Each of Q1–Q4 has exactly one recommendation, with the alternative and why it lost
- [ ] The carry-forward section names concrete changes for T4.1, T4.3, T4.4 and T4.6
- [ ] A DECISIONS entry with status **Proposed** records the Q2–Q4 recommendations
- [ ] The vision's Open Questions are updated to point at the findings, and the T4.4 deletion step for
      `spikes/browser-egress/` is recorded
- [ ] No captured page text and no credential appears in the findings record

## Edge Cases

- The pinned Chromium refuses remote debugging on a non-loopback interface → fall back to the
  browser-server endpoint; both outcomes recorded (US-001)
- A context crashes mid-render → the controller closes it, its credential is revoked, and the next
  context starts clean (US-001, US-002)
- A page opens a WebSocket or `fetch` without the credential (a browser that doesn't attach proxy
  auth to some connection type) → the proxy refuses it with `no_session`; recorded as a finding for
  that connection type (US-002)
- Two contexts use the same allowlisted host → each connection is attributed to the right session by
  credential, not by host (US-002)
- Credential reuse after close → `session_closed` (US-002)
- The launcher cannot run on Docker Desktop → recorded; thelab numbers stand alone (US-003)
- Spec 1 recorded a containment `fail:` → the findings record carries it, with its effect on the
  recommendation; the spike does not stall on it (US-004)

## Out of Scope

- MCP tools, the policy model's precedence rules and the bearer token (T4.1, T4.2)
- Read/act origin sets and model actions (T4.5)
- Running rendered text through the sanitization pipeline (T4.4)
- A production controller, pooling, autoscaling or crash recovery beyond "close and start clean"
- Building per-session containers into the controller or proxy (measured only)
- A CI job for any of this

## Assumptions

- Playwright's per-context proxy credentials reach Chromium as `Proxy-Authorization` on proxied
  connections (to be confirmed per connection type by US-002)
- Spec 1's topology and proxy are in place and its canary passes, or its failures are understood
- Measurements are indicative (a home-lab host and a laptop), recorded with platform and versions,
  not benchmarks
- The controller in this spike is a stand-in; whether the real one lives in the Forage API process
  is a Q4 output

## Technical Considerations

- Same gates as spec 1: ruff, ruff format, pyright strict, hermetic pytest; live runs are scripts.
- CLAUDE.md invariant 6 applies to the per-session credentials: never logged, never in results.
- No image, contract, `sanitizer_revision` or runtime-module change.

## Related Documentation

- Spec 1: [feature-spike-egress-containment.md](feature-spike-egress-containment.md)
- Vision: [PRODUCT_VISION.md](../PRODUCT_VISION.md) — T4.1, T4.3, T4.4, T4.6; Open Questions
- Decision: [DECISIONS.md](../arch/DECISIONS.md) — 2026-12-23

## Implementation Notes

## Refinement Notes

### Research Findings

**Decision:** Build the long-lived service fully; measure per-session containers lightly
**Rationale:** The long-lived service needs no Docker socket and keeps cold starts off the request
path; per-session containers give stronger isolation but need a launcher whose privileges must be
measured, not assumed
**Alternatives considered:** Build both fully (doubles this spec); paper-only comparison (leaves
the launcher's real privileges unknown)
**Source:** Owner ruling 2026-12-23; vision feasibility review (Docker socket is root-equivalent)

**Decision:** Per-session proxy credentials as the session-identity candidate
**Rationale:** A forward proxy sees only `CONNECT host:port`; a credential per context is the one
identity Chromium attaches to every proxied connection without page cooperation. Playwright exposes
per-context proxy settings with credentials.
**Alternatives considered:** A proxy port per session (simple, but ports and listeners scale with
sessions); source-IP attribution (one browser container shares one IP)
**Source:** Vision readiness review (T4.3 "no mechanism for the proxy to know which session");
Playwright `browser.new_context(proxy=...)` API

**Decision:** The controller connects out and listens on nothing on `control`
**Rationale:** The browser shares the `control` network with the controller; if the controller
listened there, a compromised renderer would have a route to it
**Source:** Vision feasibility review (Forage API binds `0.0.0.0:8020`, `Dockerfile:255`)

**Decision:** MCP 2026-07-28 is stateless; browser sessions will be server-issued handles
**Rationale:** Shapes how the controller identifies sessions (a handle maps to a context and a
credential)
**Source:** https://modelcontextprotocol.io/specification/2026-07-28/changelog.md (cited in the vision)

### Scope Adjustments

- Q4 (packaging) folded into US-004 rather than a separate spec.

### Decisions Made

- The DECISIONS entry this spec writes is **Proposed**; the T4.x epics adopt or overturn it.

## Clarifications

### Session 2026-12-23
- Q: How deep on each control model? → A: Build the CDP/long-lived service fully; measure
  per-session containers lightly (owner)
- Q: Where does the spike live, and what happens to it? → A: `spikes/browser-egress/`, merged to
  `main`, deleted by a step in the T4.4 epic (owner)
- Q: Who runs the thelab measurements? → A: The agent, with the owner's go-ahead per run (owner)

## Open Questions

- [ ] Does the pinned Chromium attach per-context proxy credentials to WebSocket and service-worker
      connections? (Measured by US-002)
- [ ] Does the controller belong inside the Forage API process or in its own service? (Answered by
      US-004 from the measurements)
