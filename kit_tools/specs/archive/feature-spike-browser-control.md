<!-- Template Version: 2.8.0 -->
---
feature: spike-browser-control
status: completed
session_ready: true
depends_on: [spike-egress-containment]
vision_ref: "Phase 6.5 spike — T4.1 policy propagation, T4.3 session identity, T4.4 browser control and packaging"
type: epic-child
size: L
epic: forage-browser-egress-spike
epic_seq: 2
epic_final: true
created: 2026-12-23
updated: 2026-12-25
completed: 2026-12-25
---

# Feature Spec: Spike — Browser Control, Session Identity and Packaging (Q2–Q4)

## Overview

Spec 1 measures whether the browser has one way out, in two topologies. This spec answers the
three questions the T4.x epics need next:

- **Q2 — control and isolation.** Forage must drive Chromium without holding the raw Docker socket,
  which is root on the host. Two questions sit inside it: *what is the isolation unit per session*,
  and *how does Forage control it*. This spec measures the ladder: **context per session** in one
  long-lived browser (built in full), **process per session** in one browser container (measured),
  and **container per session** through a launcher (measured lightly, Docker Desktop only).
  Cross-session isolation is the property most likely to decide it, so it is analysed explicitly.
- **Q3 — session identity.** A forward proxy sees `CONNECT host:port` and nothing else. Two
  candidates are measured side by side: a **per-session proxy credential** and a **per-session proxy
  port**. Validation established how credentials behave: Chromium sends a context's first request
  **without** credentials and retries after a `407` carrying `Proxy-Authenticate`, answered by
  Playwright over CDP; a WebSocket opened first in a fresh context is never retried; and the split
  between challenged and refused requests varies between runs when Chromium is launched directly.
  Port identity has no challenge round (a WebSocket-first connection works).
- **Q4 — packaging.** With the pieces measured, recommend how the proxy, browser and controller are
  packaged and where the controller runs.

It ends with the findings record the T4.1, T4.3, T4.4 and T4.6 epics are planned from.

**Wiring** (on top of spec 1): the controller joins `control` (topology A) or the `cdp-sock` volume
(topology B) to reach CDP, and reaches the proxy's **registration socket** on the `registry-sock`
volume, which only the controller and proxy mount, in **both** topologies. The browser never mounts
`registry-sock`. The controller runs with spec 1's standard hardening (non-root, `cap_drop: [ALL]`,
`no-new-privileges`, resource limits).

**Story order.** US-001 (controller, context per session) → US-002 (credentials and registration)
→ US-003 (port per session) → US-004 (process per session) → US-005 (container per session) →
US-006 (findings).

## Goals

- The controller renders an allowlisted page in a fresh context and returns its accessibility-tree
  text, listening on no socket the browser can reach
- Two concurrent sessions with different allowlists: the set of allowed (session, host) pairs equals
  the expected set exactly, zero allowed requests outside a session's own allowlist, each session's
  `refuse` count and the run's total `challenge` count equal the expected values
- No credential or registration key appears in any log line, results file or artefact kept after a
  run; a credential or port stops working the moment its session is revoked or its lease lapses,
  including tunnels already open
- Measured for each rung of the isolation ladder: idle memory, memory per extra session,
  session-creation time, first-render latency; plus image sizes and the controller's client footprint
- `docs/spikes/browser-egress.md` gives one recommendation for each of Q1–Q4 with the measurement
  behind it and the alternative that lost, and names the change each makes to T4.1, T4.3, T4.4 and T4.6

## User Stories

### US-001: Long-lived browser service driven from the control network

**Priority:** P1

**Size:** XL

**Description:** As the planner of T4.4, I want a controller that drives one long-lived Chromium over
CDP, a context per session, so that we know whether this control model works without the Docker
socket and without giving the browser a route to its controller.

**Independent Test:** The controller renders the positive-control page in a fresh context in both
topologies and prints its accessibility-tree text length and timings; spec 1's `cdp-loopback` case is
recorded for this setup.

**Implementation Hints:**
- `spikes/browser_egress/controller.py`, a CLI the harness invokes inside the `controller` service
  (`controller.Dockerfile` from the pinned Playwright base). It **connects out** with
  `playwright.chromium.connect_over_cdp("http://<browser control IP>:<forwarder port>")` in topology
  A, or through spec 1's client-side relay to `cdp.sock` in B. Verified: Chromium ignores
  `--remote-debugging-address` and binds `127.0.0.1`, so the spec 1 forwarder is the path; Chromium
  rejects a name `Host` header, so connect by IP; `--remote-allow-origins=*` is never set; Playwright
  answered 407 challenges through a TCP forwarder on loopback (the compose-network path is measured
  here). Playwright's Python API has no `launch_server`.
- **CDP over a pipe, not loopback (spec 1 US-009 finding, 2026-12-24).** Spec 1's Docker Desktop
  run recorded `fail:cdp-loopback:readable` in both topologies: a page fetched the loopback DevTools
  endpoint, read the browser-level WebSocket URL and connected to it. Do not build on a loopback
  CDP port. Launch Chromium with `--remote-debugging-pipe` (CDP on fds 3/4, NUL-delimited JSON) from
  `browser_launch.py`, which holds the pipe and bridges it to the existing forwarder's listen side
  (the control-network IP in A, `cdp.sock` in B), so nothing in the browser's namespace listens on
  loopback. The bridge must speak the WebSocket/HTTP endpoint `connect_over_cdp` expects, or the
  controller may use whatever Playwright pipe/socket transport is measured to work. Re-run spec 1's
  `cdp-loopback` case against this setup and record the token; `ok:` is the expected result. If the
  pipe bridge proves unworkable inside this story, record why in `RESULTS.md`, keep the loopback
  path for the measurements, and mark the control model as carrying the finding.
- The controller binds no listening socket.
- Each request: `browser.new_context(...)` with ≤ 10 open contexts, open a page, navigate, read the
  accessibility tree with `page.locator("body").aria_snapshot()` (`page.accessibility` is gone),
  close the context. Assert cookies and `localStorage` from one context are absent from the next, and
  that a popup opened by a page stays in its opener's context.
- Context crash: the harness kills a renderer mid-render; the controller closes the context and the
  next context starts clean. (Revocation of the crashed session's identity is US-002.)
- **Background traffic:** with spec 1's background-networking switches on, record every destination
  Chromium contacts that no page asked for, per topology. (Without the switches, validation saw
  `update.googleapis.com`, `www.google.com` and `clients2.google.com`.)
- Measurements (median of 10 where timed; `docker stats --no-stream` for memory): idle service
  memory; memory with 1, 5 and 10 contexts; context-creation time; first-render latency of the
  positive-control page; compressed and uncompressed sizes of the browser, proxy and controller
  images; the controller's resident memory and the installed size of the Playwright client.
- Live runs on Docker Desktop, both topologies. The optional thelab run of these measurements is
  **skipped in the 2026-12-23 execution run** (no approval given); record it as not run.
- Hermetic tests in `tests/spike_browser_egress/test_controller.py`: argument handling, result
  shaping (text length and timings, never page text), timing aggregation, the context bound.

**Acceptance Criteria:**
- [x] The controller renders the positive-control page in a fresh context and prints the
      accessibility-tree text length, context-creation time and render latency, in both topologies
- [x] The controller binds no listening socket (its listening sockets are recorded in the run output)
- [x] Spec 1's `cdp-loopback` case is run for this setup and its token recorded, naming the refusing
      layer or `readable`
- [x] Cookies and `localStorage` from one context are absent from the next; a popup stays in its
      opener's context
- [x] After a renderer is killed mid-render, the context is closed and the next context starts clean
- [x] Background destinations with the switches on are recorded per topology
- [x] Memory, latency, image-size and controller-footprint measurements are recorded with platform,
      architecture and versions
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` passes with zero errors

### US-002: Per-session proxy credentials and the registration channel

**Priority:** P1

**Size:** XL

**Description:** As the planner of T4.1 and T4.3, I want each browser context to identify itself to
the proxy so that the proxy applies that session's policy to every connection, including ones a
page's scripts open.

**Independent Test:** Two contexts open concurrently with the allowlists in
`tests/spike_browser_egress/fixtures/sessions.yaml`; each page requests both hosts; the allowed
(session, host) set, each session's `refuse` count and the total `challenge` count equal the fixture.

**Implementation Hints:**
- Files: `spikes/browser_egress/proxy.py` (extended), `spikes/browser_egress/sessions.py` (the
  session table, pure), `spikes/browser_egress/controller.py` (registration client), tests in
  `tests/spike_browser_egress/test_sessions.py`.
- **Credentials:** `browser.new_context(proxy={"server": <proxy>, "username": <opaque id>,
  "password": <secret>})`; the id is random (`secrets.token_hex(8)`), the secret
  `secrets.token_urlsafe(32)`. Verified with Playwright 1.66.1: credentials are carried on HTTPS
  `CONNECT`, subresources, `fetch`, cross-host redirects and WebSocket (`CONNECT host:80`) after the
  first challenge.
- **Responses:** no `Proxy-Authorization` → `407` with `Proxy-Authenticate: Basic
  realm="forage-spike"`, logged `challenge`. Unknown credential → `403` **without**
  `Proxy-Authenticate`, `refuse reason=no_session`. Revoked or lapsed credential → `403` without the
  header, `refuse reason=session_closed`. (A `407` with the header makes Chromium retry once and
  double-logs; validated.)
- **What is asserted exactly:** the set of allowed (session, host) pairs, per-session `refuse`
  counts, and the **run-wide** `challenge` count (a challenge is logged before the proxy knows the
  session, so it carries none). Exact per-line counts are asserted only for plain-HTTP requests.
  Validation round 3: 60 runs (idle, under CPU load, with switches) gave identical results under
  these assertions. Every case has a hard 10 s timeout: a context with **no** credential hangs rather
  than failing (measured), while a wrong credential fails at once.
- **Launch-level proxy and default context:** Chromium's launch-level `--proxy-server` points at the
  proxy's **background** listener (spec 1 US-002), which refuses everything as `background`, so
  traffic outside any session never appears as `challenge` lines. The controller never opens pages
  in `browser.contexts[0]` (it uses the launch-level proxy). Measured: page traffic lands on its own
  context's proxy; background traffic goes only to the launch-level proxy; Playwright commands
  generate no proxy traffic; a `403` to `CONNECT` or plain HTTP is neither retried nor sent direct.
- **WebSocket first:** a case opens a WebSocket as the first connection in a fresh context
  (validation: 407, no retry, fails closed). Record it.
- **Registration channel:** the proxy listens on `registry-sock/registry.sock` (both topologies; no
  TCP listener), mounted only into the controller and proxy (pinned by spec 1 US-004's compose test
  and a topology-A equivalent added here). Messages `register`, `renew`, `revoke`, each authenticated
  with a per-run key: the harness generates `out/registry.key` (mode `0400`) and mounts it read-only
  into the controller and proxy only, deleted at teardown; compared with `hmac.compare_digest` (as
  `cache.py:960`). **Narrow-only:** a session's allowlist must be a subset of the global allowlist,
  else `registration_widens`. Re-registering a live id → `session_exists`. Bounds: ≤ 64 live sessions,
  ≤ 64 hosts per session, message ≤ 16 KiB.
- **Lease:** each session has a 15-minute lease the controller renews; `revoke` or lapse removes the
  credential **and closes that session's open tunnels** (validated: an open WebSocket gets close code
  1006 and an in-flight fetch fails, no retry). Test the race: a `revoke` concurrent with a new
  `CONNECT` must never yield an `allow` after the revoke is acknowledged.
- **Crash revocation:** when US-001's crash path closes a context, the controller revokes its session.
- **Logging:** extend spec 1's frozenset: `session=<id>` on `allow`/`refuse`, plus `challenge`,
  `no_session`, `session_closed`, `registration_widens`, `session_exists`. Never the secret, the key or
  the header. Model: `cache.py:369-374`, `tests/test_cache.py:660-676`, root logger.
- **Sentinel sweep after each live run:** grep for every secret and the key across the proxy and
  controller logs, compose logs, Chromium stderr and the NetLog (default capture mode); `DEBUG=pw:*`
  is never enabled.
- **Cross-session checks:** after context A closes and B opens, no connection is attributed to A; two
  contexts using the same allowlisted host are attributed by credential; record what the launch-level
  `--proxy-server` does for traffic outside any context.
- **Residuals to record, not fix:** Basic credentials cross the `egress` network (or the relay) and
  the CDP channel in cleartext; whether a page can observe its own credential (check `performance`
  entries and error text).
- Record per connection type whether the credential was carried: navigation, subresource,
  `fetch`/XHR, WebSocket (first and later), service-worker fetches (expected disabled; record whether
  they start), cross-host redirect, background traffic.

**Acceptance Criteria:**
- [x] `sessions.yaml` defines two sessions, their allowlists, the requests each page makes, the
      expected allowed (session, host) set, per-session `refuse` counts and the total `challenge`
      count; the live run matches all three, and plain-HTTP requests also match exact counts
- [x] Chromium's launch-level proxy is the background listener, the default context is never used,
      and every case has a 10 s timeout
- [x] Missing credential → `407` with `Proxy-Authenticate` and `challenge`; unknown → `403` and
      `no_session`; revoked or lapsed → `403` and `session_closed`, neither with the header
- [x] The WebSocket-first case is run and recorded
- [x] The registration socket exists only in the controller and proxy containers (compose pin plus a
      live check that the path is absent in the browser); a message with a missing or wrong MAC is
      refused (hermetic test); widening and duplicate registrations are refused
- [x] Revoke and lease lapse close open tunnels; the revoke/connect race test never allows after an
      acknowledged revoke; a crashed context's session is revoked
- [x] Two contexts on the same host are attributed by credential; no connection is attributed to a
      closed context
- [x] The run records, per connection type above, whether the credential was carried
- [x] The sentinel sweep finds no credential or key in any log or kept artefact (hermetic sentinel
      test plus the live sweep)
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` passes with zero errors

### US-003: Per-session proxy port, measured beside credentials

**Priority:** P1

**Description:** As the planner of T4.3, I want the port-per-session alternative measured on the same
cases so that the identity mechanism is chosen with evidence.

**Independent Test:** The `sessions.yaml` run repeated with a proxy port per session gives the same
allowed (session, host) set with zero `challenge` lines, and the WebSocket-first case is recorded.

**Implementation Hints:**
- Files: `spikes/browser_egress/proxy.py` and `sessions.py` (extended), tests in
  `tests/spike_browser_egress/test_session_ports.py`.
- Topology A: on `register`, the proxy opens a listener on a port drawn at random from a configured
  range on its `egress` address and returns it; the context uses `proxy={"server":
  "http://<proxy>:<port>"}` with no credential. Ports are never reused within a run. Same bounds,
  lease and tunnel closure as US-002.
- Topology B: Chromium's proxy setting cannot use a unix socket, so the browser-side relay pre-opens a
  fixed pool of 64 loopback ports, port `3200+N` → `proxy-sock/sess-N.sock`; `register` binds
  session N to `sess-N.sock` on the proxy. Record whether the pool is practical.
- Measure on the same cases as US-002: WebSocket-first, background traffic, connection types,
  cross-session attribution, listener count and memory at 10 and 64 sessions.
- **Port as capability:** a page in session A addresses session B's port and sweeps the configured
  range (bounded to 64 ports): record what happens. Validation: such requests go through A's own
  proxy (Playwright does not bypass the proxy for loopback) and are refused as private addresses —
  confirm in both topologies.

**Acceptance Criteria:**
- [x] The `sessions.yaml` run with a port per session produces the expected allowed (session, host) set
      and no `challenge` lines
- [x] WebSocket-first, background traffic and every connection type from US-002 are recorded for this
      mechanism
- [x] The cross-port and range-sweep cases are run and recorded in both topologies
- [x] Listener count and memory at 10 and 64 sessions, the port-selection range and the no-reuse rule
      are recorded
- [x] Tests written/updated for new functionality (listener lifecycle, port allocation, revoke closes
      tunnels, lease)
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` passes with zero errors

### US-004: Process per session (the middle rung)

**Priority:** P2

**Description:** As the planner of T4.4, I want one Chromium process per session inside the browser
container measured so that the isolation ladder has its middle rung.

**Independent Test:** `spikes/browser_egress/measure_processes.py` starts N Chromium processes in one
browser container through `browser_launch.py --session N`, renders the positive-control page in each,
and records start time, memory per process, the sandbox check per process and the same-uid checks.

**Implementation Hints:**
- This story adds the `--session N` mode to `browser_launch.py` (profile dir, debug port and
  optionally a per-process `--proxy-server`).
- **Not `playwright run-server`:** in its default mode it drops the client's `chromiumSandbox` and
  always passes `--no-sandbox`; with `--unsafe` anyone on `control` can pass arbitrary arguments and
  an executable path (validated). Processes are started by the harness with `browser_launch.py
  --session N` (profile dir `/tmp/profile-N`, debug port `9222+N`, the same flags and background
  switches), exposed by spec 1's forwarder or relay. A production version needs a spawner the
  controller can ask; count that service in the findings as part of this rung's cost.
- Each process can have its **own** `--proxy-server` (a port or socket per session), which gives
  identity without credentials; record it as an option for US-006.
- Measure: start to first render (median of 5); memory per process at 1, 5 and 10; `sandbox_check.py`
  per process.
- **Same-uid checks:** can a process of session A read session B's `/proc/<pid>/environ`,
  `/proc/<pid>/mem` (ptrace scope) or profile directory? Can a page in session A reach B's debug port
  on loopback (extend `cdp-loopback` to every `9222+N`)? Record each.
- A network namespace per process needs `CAP_SYS_ADMIN` or userns networking tools, which conflicts
  with `cap_drop: [ALL]`: recorded as considered and rejected.
- Docker Desktop only. Pure parts unit-tested in `tests/spike_browser_egress/test_measure_processes.py`:
  port/profile allocation and timing aggregation.

**Acceptance Criteria:**
- [x] N processes each render the positive-control page; start time (median of 5) and memory at 1, 5
      and 10 processes are recorded
- [x] `sandbox_check.py` reports `ok:sandbox-on` for every process
- [x] The same-uid checks (environ, mem, profile dir, sibling debug ports) are run and recorded
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` passes with zero errors

### US-005: Container per session through a launcher (Docker Desktop only)

**Priority:** P2

**Description:** As the planner of T4.4, I want the per-session container model measured enough to
compare honestly, with the launcher's real privilege measured, never on the production host.

**Independent Test:** `spikes/browser_egress/measure_launcher.py` starts and stops N browser
containers through a restricted Docker socket proxy on Docker Desktop, records timings, and records
the outcome of each privilege-escalation attempt against the proxy.

**Implementation Hints:**
- **Docker Desktop only; never on thelab** (owner ruling after validation round 1).
- Launcher: a Docker socket proxy (pinned by digest) allowing only container create, start, stop and
  remove. Rootless Podman is optional: `podman machine` runs its own VM, so its numbers are not
  comparable with Docker Desktop's; record it only if it is quick.
- **Measured privilege attempts** through the socket proxy, scratch resources only: create with
  `Privileged: true`; create with a `/` bind mount; create with host networking; create with an added
  capability; create from a different image; stop and remove a scratch container the launcher did not
  create. Record each outcome. The analysis must state whether the launcher is root-equivalent and
  describe (not build) a validating shim that rejects such create bodies.
- Measure: cold start to first render (median of 5), memory per container, teardown time. Point spec
  1's canary at one launched container by passing its CDP address (or socket volume) on the canary's
  command line; record its tokens.
- Pure parts unit-tested in `tests/spike_browser_egress/test_measure_launcher.py`: the create-body
  builder for each attempt and timing aggregation.

**Acceptance Criteria:**
- [x] Each privilege attempt above is run and its outcome recorded, with a conclusion on whether the
      launcher is root-equivalent
- [x] Cold-start-to-render (median of 5), memory per container and teardown time are recorded with
      platform, architecture and versions
- [x] Spec 1's canary runs against one launched container and its tokens are recorded
- [x] Nothing in this story runs on thelab
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` passes with zero errors

### US-006: The findings record and the proposed decision

**Priority:** P1

**Description:** As the planner of T4.1, T4.3, T4.4 and T4.6, I want one document that answers Q1–Q4
with evidence so that those epics are planned from measurements, not guesses.

**Independent Test:** A reader can take `docs/spikes/browser-egress.md` and, for each of Q1–Q4, find
the answer, the measurement behind it (US-004 and US-005 if they ran), the alternative that lost, and
the change it makes to each T4.x area.

**Implementation Hints:**
- `docs/spikes/browser-egress.md` (a new `docs/` subdirectory; no test globs `docs/`), sections:
  1. **Q1 containment:** topology A vs B from both platforms' `RESULTS.md` sections; each `fail:` and
     `note:` with its analysis; residuals (an allowed host receives whatever is sent; HTTPS
     uninspected; `not_tls` is a first-byte filter; embedded-DNS query egress unmeasured in A); the
     proposed minimum Docker version.
  2. **Q2 and Q3 together:** the ladder (context, process, container) with US-001, US-004 and US-005
     numbers, each rung's control path and cost (including a spawner for process-per-session), and
     **cross-session isolation** (one shared Chromium means a browser exploit crosses sessions; same
     uid between processes). Identity is presented with it, because the rung changes the answer: a
     process per session can carry its own proxy setting. Credentials vs port from US-002/US-003
     (challenge cost, WebSocket-first, background traffic, capability and recycling); the
     registration channel; how T4.1's policy travels from an MCP/HTTP call to a session to a
     connection. One recommendation for Q2 and one for Q3.
  3. **Q4 packaging:** images and services with sizes; where the controller runs. Known constraint:
     the Forage API binds `0.0.0.0:8020` (`Dockerfile:255`), so a controller inside the API process
     would put the API on `control`, reachable by the browser, unless the API binds a specific
     interface. Include the controller footprint and hardening, and how the core stays lean with the
     browser off.
  4. **Carry-forward:** per T4.1, T4.3, T4.4, T4.6 — e.g. the T4.6 fake-public seam for a hermetic CI
     canary; the seccomp derivation, flags and background switches; the sandbox check and its negative
     control; the observer and decision rule; proxy bounds; gVisor as a T4.4 hardening option (not
     measured).
  5. **Limits of this evidence:** tied to the recorded Chromium, Playwright and Docker versions on two
     hosts; not a guarantee and not the release gate, which is T4.6's ratcheted CI canary.
- **Unmeasured rungs:** if US-004 or US-005 was skipped or could not run, mark that rung "not measured
  — analysis only" and state which rungs the Q2 recommendation rests on.
- Append to `kit_tools/arch/DECISIONS.md` (format `### YYYY-MM-DD: Title`, after the last entry)
  `### 2026-MM-DD: Browser control model and packaging (proposed)` with **Status: Proposed** — a new
  status value (every existing entry is Accepted), with one line saying the T4.x epics adopt or
  overturn it.
- Update `kit_tools/PRODUCT_VISION.md`'s Open Questions: annotate **"Packaging and browser control"**,
  **"Minimum Docker version"** and **"Chromium on arm64"** with what the spike found and a link to the
  findings record; leave the others.
- Record the deletion step in the T4.4 entry of `kit_tools/PRODUCT_VISION.md` and in the
  browser-spike section of `kit_tools/roadmap/BACKLOG.md`: "the T4.4 epic deletes `spikes/`,
  `tests/spike_browser_egress/` and the `spike` dependency group, and restores the documented sync
  commands".
- Docs only: no code change in this story.

**Acceptance Criteria:**
- [x] `docs/spikes/browser-egress.md` exists with the five sections above, every claim traced to a
      recorded measurement or token
- [x] Q1, Q2, Q3 and Q4 each have exactly one recommendation, with the alternative and why it lost;
      any unmeasured rung is marked as such
- [x] The carry-forward section names concrete changes for T4.1, T4.3, T4.4 and T4.6
- [x] A DECISIONS entry with **Status: Proposed** (and the one-line explanation) records the Q2–Q4
      recommendations
- [x] The vision's "Packaging and browser control", "Minimum Docker version" and "Chromium on arm64"
      Open Questions are annotated with links
- [x] The deletion step is recorded in the vision's T4.4 entry and in `kit_tools/roadmap/BACKLOG.md`
- [x] No captured page text and no credential appears in the findings record

## Edge Cases

- A context crashes mid-render → context closed, next context clean (US-001); its session revoked
  (US-002)
- The first connection in a fresh context is a WebSocket → recorded per mechanism (US-002, US-003)
- No credential → `challenge`; unknown → `no_session` (403); revoked → `session_closed` (403) (US-002)
- Two contexts use the same allowlisted host → attributed by credential or port, not host (US-002,
  US-003)
- A revoke races a new `CONNECT` → never allowed after an acknowledged revoke (US-002)
- The controller crashes → leases lapse, tunnels close (US-002)
- A registration widens the allowlist or reuses a live id → refused (US-002)
- Chromium sends background traffic → recorded, refused unless attributed (US-001, US-002)
- A page in one session addresses another session's port → recorded (US-003)
- One session's process reads another's memory or profile → recorded (US-004)
- The launcher cannot run on Docker Desktop → the top rung is "analysis only" (US-005, US-006)
- Spec 1 recorded a containment `fail:` → the findings record carries it with its effect on the
  recommendation; the spike does not stall on it (US-006)

## Out of Scope

- MCP tools, the policy model's precedence rules and the bearer token (T4.1, T4.2)
- Read/act origin sets and model actions (T4.5); the controller's CDP Fetch-domain interception is
  T4.5's natural enforcement point, not an egress boundary (it never sees `CONNECT`, preconnects or
  WebSocket frames)
- Running rendered text through the sanitization pipeline (T4.4)
- A production controller or spawner, pooling, autoscaling or crash recovery beyond "close and start
  clean"
- Building per-session containers into the controller or proxy (measured only)
- A network namespace per process inside one container (needs capabilities the hardening drops)
- Any thelab run of the launcher
- A CI job for any of this

## Assumptions

- Spec 1's topologies, proxy, observer and canary are in place, or their failures are understood
- Playwright answers proxy-auth challenges over the compose-network forwarder and the unix-socket
  relay as it did over a loopback forwarder in validation (measured by US-001/US-002)
- Measurements are indicative (a home-lab host and a laptop), recorded with platform and versions,
  not benchmarks
- The controller in this spike is a stand-in; where the real one runs is a Q4 output

## Technical Considerations

- Same gates as spec 1: ruff, ruff format, pyright strict, hermetic pytest; live runs are scripts.
- CLAUDE.md invariant 6 applies to the per-session credentials and the registration key: never
  logged, never in results.
- No image, contract, `sanitizer_revision` or runtime-module change.

## Related Documentation

- Spec 1: [feature-spike-egress-containment.md](feature-spike-egress-containment.md)
- Vision: [PRODUCT_VISION.md](../PRODUCT_VISION.md) — T4.1, T4.3, T4.4, T4.6; Open Questions
- Decision: [DECISIONS.md](../arch/DECISIONS.md) — 2026-12-23

## Implementation Notes

### US-002 (2026-12-25)

* Session mode is opt-in (`SPIKE_REGISTRY_SOCKET`); the base compose files only gain the
  `registry-sock` volume. The key mount, the background listener and the launch-level proxy switch
  live in `compose.sessions.yml` / `compose.sessions.none.yml`, driven by `run_sessions.sh`.
* Topology B needed a second relay port (`--background`, `127.0.0.1:3129` -> `proxy-bg.sock`),
  enabled by `--background-relay` in the launcher.
* A and B ran live on Docker Desktop with identical tokens (see `RESULTS.md`, "Spec 2 US-002").
  thelab not run. Measured differences from the spec's validation: a context with no credential
  failed inside the 10 s timeout rather than hanging; `navigator.serviceWorker` is absent on a
  plain-HTTP page, so service-worker fetches cannot start there.
* Gotchas: `tests/test_pyright_policy.py` forbids `# pyright: ignore` even in `tests/` (the
  `reportPrivateUsage` relaxation already covers private access); the Linux `0400` key mount is
  unreadable by the container uids.

### US-003 (2026-12-24)

* Port mode is opt-in (`SPIKE_SESSION_PORT_RANGE` + `SPIKE_SESSION_PORT_HOST` in A,
  `SPIKE_SESSION_SOCKET_DIR` in B) on top of session mode; a port-mode `register` must carry no
  secret. Overrides `compose.ports*.yml`, harness `run_session_ports.sh`, relay/launcher flag
  `--session-pool`. Results in `RESULTS.md`, "Spec 2 US-003".
* Live A and B: 16/16 fixture tokens with zero `challenge` lines; WebSocket-first is attributed;
  cross-port and 64-port sweeps all refused by the page's *own* port as `bad_port`, beta never
  reached; one listener per session, ~4 KiB proxy memory each, all released on revoke.
* After a revoke `fetch` of an already-fetched URL returned `ok` from Chromium's HTTP cache (no
  proxy line at all, the listener was closed); navigation failed.
* Gotchas: never edit a bash harness while it runs (bash reads it incrementally; A's tail broke and
  its key sweep did not run). `session_check crossport` must ignore the session's own `registry`
  lines. B's fixed pool forces slot reuse, so the no-reuse rule holds only in A.

## Refinement Notes

### Research Findings

**Decision:** Frame Q2 as an isolation ladder (context, process, container) and present Q3 with it
**Rationale:** The isolation unit and the control mechanism are separate questions; a process per
session can carry its own proxy setting, which changes the identity answer
**Source:** Validation rounds 1–2 (second opinion); owner ruling 2026-12-23

**Decision:** CDP through spec 1's forwarder by IP; no `launch_server`; no `run-server` for process
per session
**Rationale:** Chromium binds loopback and rejects name Host headers; Playwright Python has no
`launch_server`; `run-server` forces `--no-sandbox` by default and is an arbitrary-argument surface
with `--unsafe`
**Source:** Validation rounds 1–2 (salty engineer, second opinion; Playwright 1.66.1, Chromium 161)

**Decision:** Assert the allowed (session, host) set and per-session `challenge + refuse` totals;
403 without `Proxy-Authenticate` for unknown or closed sessions
**Rationale:** With a directly launched Chromium the challenge/refuse split and `CONNECT` counts vary
with timing; a 407 with the header triggers a retry that double-logs
**Source:** Validation round 2 (salty engineer, 20-run measurement)

**Decision:** Measure port per session beside credentials
**Rationale:** No challenge round (WebSocket-first works), no secret to keep out of logs; costs a
listener per session, a guessable capability and recycling discipline
**Source:** Validation rounds 1–2 (second opinion, prototyped); owner ruling 2026-12-23

**Decision:** Registration over a unix socket on a volume only the controller and proxy mount, in
both topologies; HMAC-authenticated, narrow-only, leased
**Rationale:** One code path, no fourth network, and the browser cannot see the socket; a lease avoids
cutting long sessions while bounding a crashed controller
**Source:** Validation rounds 1–2 (security, second opinion)

**Decision:** The launcher is measured on Docker Desktop only, with real privilege-escalation attempts
**Rationale:** Docker socket proxies filter by path, not body; a paper analysis can be optimistic
**Source:** Validation rounds 1–2 (security, second opinion); owner ruling 2026-12-23

**Decision:** MCP 2026-07-28 is stateless; browser sessions will be server-issued handles
**Source:** https://modelcontextprotocol.io/specification/2026-07-28/changelog.md (cited in the vision)

### Scope Adjustments

- Q4 (packaging) folded into US-006.
- Validation round 1: port per session (US-003) and process per session (US-004) added; the launcher
  (US-005) restricted to Docker Desktop.
- Validation round 2: registration moved to a unix socket in both topologies; `run-server` dropped;
  exact counts replaced by set and total assertions.
- Validation round 3 (measured): challenges are counted run-wide; the launch-level proxy is a
  refuse-all background listener; 10 s hard timeout per case.

### Decisions Made

- The DECISIONS entry this spec writes is **Proposed**; the T4.x epics adopt or overturn it.

### US-004 (2026-12-24)

* `browser_launch.py --session=N` (1-99): profile `/tmp/profile-N`, debug port `9222+N`, NetLog
  `/out/netlog-N.json`, no helper child, per-process proxy from that process's own
  `FORAGE_SPIKE_PROXY`; refuses combination with the pipe, pool and relay modes. The harness
  `measure_processes.py` runs inside the browser container (`compose.processes.yml` replaces the
  entrypoint, raises mem/pids limits) via `run_processes.sh`. Results: `RESULTS.md`, "Spec 2 US-004".
* Live on Docker Desktop (two runs): median start to first render 1.1-1.5 s; PSS ≈ 446 MiB for one
  session, ≈ 220-260 MiB per session at 5 and 10; `ok:sandbox-on` per process 1/1, 5/5, 10/10.
  Same-uid: environ, `/proc/<pid>/mem` (no Yama) and profile dir all readable by a sibling, and a
  page of A opened the WebSocket of every sibling's debug port on loopback.
* Gotchas: summed RSS counts shared pages per process (13 processes each) and is useless; use PSS.
  `sandbox_check` is container-wide, so it is scoped per launcher tree here. A docstring that
  spells the sandbox-off switch trips `test_the_sandbox_off_switch_appears_only_in_...`.
  The harness is not a renderer; the table says what a same-uid browser process can do.
  thelab not run.

## Clarifications

### Session 2026-12-23
- Q: How deep on each control model? → A: Build the long-lived service fully; measure the others
  lightly (owner)
- Q: Where does the spike live, and what happens to it? → A: `spikes/browser_egress/`, merged to
  `main`, deleted by a step in the T4.4 epic (owner)
- Q: Who runs the thelab measurements? → A: The agent, with the owner's go-ahead per run (owner)
- Q: Which extra candidates? → A: Port per session and process per session (owner, after validation
  round 1)
- Q: Where may the launcher run? → A: Docker Desktop only (owner, after validation round 1)

### US-005 (2026-12-24)

* Docker Desktop only (`run_launcher.sh` refuses any other engine); thelab not run; rootless Podman
  not run. The launcher is the host driver behind a **path-and-method** HAProxy allowlist
  (`launcher_proxy.cfg.template`, digest-pinned `tecnativa/docker-socket-proxy`): the image's own env
  switches are path prefixes and cannot name the four verbs.
* Every privilege attempt (privileged, `/` bind, host network, `CapAdd`, other image, plus
  `seccomp=unconfined`) was **allowed**; foreign stop/remove allowed; a chained body read the engine's
  root with all 41 capabilities. Conclusion in `RESULTS.md`: root-equivalent; a body-validating shim
  is described there, not built.
* Timings differ ~5x between two runs (to first render 3.9 s then 0.8 s median); both are recorded
  and the cause of the slow one was not isolated. Memory ~190 MiB per container (`docker stats`).
* Spec 1's canary against one launched container: tokens identical to topology A flags-on.
* Gotchas: bash `&&` chains hide a failed `sed`; started attempt containers must be stopped before
  `DELETE` (409 otherwise); Compose creates only the networks of services it starts, so an `anchor`
  service holds `control` open for containers the launcher attaches to it.

## Open Questions

- [ ] Does Playwright answer proxy-auth challenges the same way over the compose forwarder and the
      unix-socket relay as on a loopback forwarder? (Measured by US-001/US-002)
- [ ] Where does the controller run? (Answered by US-006 from the measurements)
