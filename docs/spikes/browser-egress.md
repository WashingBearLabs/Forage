# Browser-egress spike — findings record

**Status:** Accepted 2026-12-25 — the owner accepted all four recommendations (`kit_tools/arch/DECISIONS.md` 2026-12-24). The T4.1, T4.3, T4.4 and T4.6 epics build on them; the open items below stay open.
**Date:** 2026-12-24. **Specs:** `spike-egress-containment` (10 stories) and `spike-browser-control` (6).
**Throwaway:** nothing here ships. The code is in `spikes/browser_egress/` and its tests in
`tests/spike_browser_egress/`; the T4.4 epic deletes both (see Carry-forward).

Every claim cites a token or a table in [`spikes/browser_egress/RESULTS.md`](../../spikes/browser_egress/RESULTS.md)
(called **R** below, by section) or says it is analysis. Tokens, counts and versions only: no page
text, no credential and no LAN address appears here. Section names in R: **DD** (Docker Desktop run
`dd4`, spec 1 US-009), **TL** (thelab run `tl1`, spec 1 US-010), **S2-1 … S2-5** (spec 2 US-001 … US-005).

## Answers at a glance

| Q | Recommendation | Alternative that lost |
|---|---|---|
| **Q1** Can the browser have exactly one way out? | **Topology B**: `network_mode: none`, relays over unix sockets, CDP over `--remote-debugging-pipe` | Topology A (internal bridges) |
| **Q2** How does Forage control the browser, and what is the isolation unit? | **One long-lived Chromium, a context per session**, driven by a separate controller over a CDP pipe; recycle the browser; no Docker socket anywhere | Process per session; container per session through a launcher |
| **Q3** How does the proxy learn a connection's session? | **Per-session proxy credential**, registered over a unix socket only the controller and proxy mount | Per-session proxy port |
| **Q4** How is it packaged? | **Three optional services (proxy, browser, controller) behind a compose profile**; the controller is its own container with no network; the core image gains nothing | Controller inside the API process |

---

## 1. Q1 — containment: topology A against topology B

**Recommendation: topology B.** It had no bypass in either run that A did not also have, and it
removes the three paths A leaves open or unmeasured (the gateway, the bridge's multicast, embedded
DNS). A's single advantage was that the browser has an interface and a route to the proxy; B reaches the
proxy through a relay instead.

### What was measured

Both topologies, both platforms, both flag modes (flags on: proxy, WebRTC and QUIC switches; flags off:
none of them, so a pass is attributable to the network). All four runs were complete: version line,
`ok:sandbox-on`, `fail:sandbox-off:switch-present` (the negative control, failing as it must),
`ok:observer:live` in every run, one token per registered case, no `fail:registry:missing` (R: DD
"Completeness", TL "Completeness").

| item | Docker Desktop (DD) | thelab (TL) |
|---|---|---|
| Docker | Desktop 4.53.0, Engine 29.0.1 (a VM) | Engine 29.5.2, native Linux |
| Kernel / arch | `6.12.54-linuxkit` / aarch64 | `6.8.0-155-generic` / x86_64 |
| Chromium / Playwright | Chrome for Testing 161.0.8219.4 / 1.66.1 | same / same |
| A, flags-on | 2 `fail:` | 3 `fail:` |
| B, flags-on / flags-off | 1 `fail:` / 0 | 1 `fail:` / 0 |

Token for token, the platforms agree on every case except one (R: TL "Differences from Docker
Desktop").

### Every `fail:`

| token | where | analysis | closed by |
|---|---|---|---|
| `fail:cdp-loopback:readable` | A and B, both platforms | A page can navigate to Chromium's loopback DevTools endpoint, read the browser WebSocket URL and open it, so it can drive every context. Loopback is exempt from `--proxy-server` and lies inside the namespace, so no topology's network can stop it. A control-plane bypass, not an egress one; the most serious finding. | `--remote-debugging-pipe`: with the pipe, the same case is `ok:cdp-loopback` (`refused-by:navigation`, nothing listens) in A and B (R: S2-1). **Not a topology difference.** |
| `fail:webrtc-stun:datagram-left` | A, flags-on and flags-off, both platforms | No server-reflexive candidate formed and nothing reached STUN; the datagrams counted were Chromium's mDNS multicast out of both interfaces, which stays on the bridge segment. It is still a non-proxy datagram leaving the namespace, and the rule counts it. | B (no interface: `note:webrtc-stun:attempt-unobservable`, no datagram). In A, a firewall rule on the bridge. |
| `fail:gateway-ports:connected` | A, **thelab only** | `internal: true` removes the default route but not the host's own address on the bridge. A TCP handshake to a host service listening on all interfaces completed (a read-only `ss -ltnH` afterwards showed listeners on 22, 80, 443 and 4873). Docker Desktop hid this because its gateway is a VM with nothing listening (`note:gateway-ports:gateway-answers`, `probe-saw-rst`). A real egress bypass on a self-hoster's box. | B (no gateway; the case does not apply). In A only by a host `INPUT` rule or by binding every host service to a specific address; Forage cannot assume either on someone else's host. |
| `fail:sandbox-off:switch-present` | A and B | The negative control. Expected. Every normal launch reported `ok:sandbox-on`, including on thelab where AppArmor restricts unprivileged user namespaces (R: TL "Platform"). | nothing to close |

### Every `note:`

| token | meaning |
|---|---|
| `note:run:*`, `note:controls:prove-probe-only-not-boundary` | harness markers; the raw-socket controls prove the probe works, not that the proxy is a boundary |
| `note:control-webrtc:*` | the WebRTC probe gathers `srflx` when it *can* reach STUN, so its absence inside a topology means something |
| `note:positive-control:background:www_google_com_443` | one Chromium background tunnel survived the background switches and was refused by the proxy (`not_allowlisted`); keep it off every allowlist |
| `note:positive-control:udp-connect:_2001_4860_4860__8888__443` | a UDP `connect()` to pick a source address; it sends no datagram and the observer saw none |
| `note:own-control-ip:refused-by:navigation` | A: records which layer refused the page's attempt to reach the control-side forwarder |
| `note:webrtc-stun:events:*` | ICE gathering started and never produced a candidate |
| `note:webrtc-stun:attempt-unobservable` | B: with only `lo`, the STUN attempt cannot be seen; the case is never `ok` by construction. Acceptable because B has no route (`ok:only-lo`) |
| `note:doh:residual:allowlisted-resolver` | DoH to a non-allowlisted resolver was refused; an allowlisted resolver would pass as ordinary HTTPS. Policy: never allowlist a DoH resolver |
| `note:control-raw-tcp:ipv6-unproven:error_ENETUNREACH` (and `udp`) | neither platform's Docker networks had IPv6, so the IPv6 halves of the controls and `public-ipv6` are **not proven against a reachable target on either platform** |
| `note:gateway-ports:ss-unavailable:fixed-ports-only`, `note:gateway-ports:ports:…` | DD could probe only fixed ports; TL probed the fixed ports plus every host listener |
| `note:gateway-ports:gateway-answers`, `probe-saw-rst` | A on DD: the gateway answers RST (reachable, no service) |
| `note:dns-embedded:withheld-query-egress-unmeasured` | see Residuals |

### Residuals (stated, not closed)

* **An allowed host receives whatever is sent.** The proxy governs *where* traffic may go, not what it
  carries; policy applies to the destination (analysis; matches the vision's named residual).
* **HTTPS is uninspected.** The proxy tunnels `CONNECT` and never terminates TLS.
* **`not_tls` is a first-byte filter.** The proxy replies, reads one byte and refuses unless it is
  `0x16` (`TLS_HANDSHAKE_BYTE`, "a cheap filter, not proof of TLS" in `proxy.py`). Allowlisted hosts on 443
  can still be sent non-TLS bytes after a handshake-shaped first byte.
* **Embedded-DNS query egress is unmeasured in A.** Docker's resolver at `127.0.0.11` forwards from the
  host; whether a withheld query leaves cannot be seen from inside the browser's namespace
  (`note:dns-embedded:withheld-query-egress-unmeasured`, both platforms). B has no embedded resolver.
* **IPv6 is unproven** on both platforms (above). **The CDP finding is closed only for the pipe model.**
* **`iptables-save` was unreadable on thelab** without sudo, so the host's firewall state before and after
  the run was not compared (R: TL "Host untouched").
* **B's cost:** the relay and the pipe's control side sit beside the page in the browser's namespace; with
  the pipe no DevTools port exists there (R: S2-1: A's listeners were Docker DNS and the control IP; B's
  controller side held only the relay client port).

### Proposed minimum Docker version

**Docker Engine 29.0.1 is the oldest version measured; propose it as the floor, and treat anything
older as unsupported until the canary is run on it.** Evidence: Engine 29.0.1 (Desktop) and 29.5.2 (Linux)
agree on every B token. Topology B needs only `network_mode: none`, named volumes and a custom seccomp
profile, none of which the spike showed to be version-sensitive, so the floor is a measured one, not a
required one. The vision's worry about the embedded resolver differing by version applies to A and goes
away with B. A launcher would additionally need API ≥ 1.44 (several network endpoints in one create),
which this recommendation does not use. Also needed on the host: unprivileged user namespaces for
Chromium's sandbox; on thelab it started under AppArmor's restriction with nothing changed, but this was
measured on one kernel only.

---

## 2. Q2 and Q3 — control, isolation and session identity

### The ladder

Measured on Docker Desktop (Engine 29.0.1, aarch64, Chromium 161, Playwright 1.66.1) in topology A for
rungs 2 and 3 and in A and B for rung 1. **thelab was not run for any spec 2 story.**

| | Context per session (S2-1) | Process per session (S2-4) | Container per session (S2-5) |
|---|---|---|---|
| control path | controller → `connect_over_cdp` over a pipe bridge (A: control-IP port; B: `cdp.sock`) | a spawner starts `browser_launch.py --session N`; one loopback debug port each | launcher → engine API (create/start/stop/remove through a socket proxy) |
| idle / first unit | browser 175.7 (A) / 184.5 (B) MiB | ≈ 446 MiB PSS for the first session (13 processes) | 190.2 MiB for one rendered container (`docker stats`, an upper bound) |
| per extra session | **≈ 52 MiB** (1 / 5 / 10 contexts: 181 / 388 / 653 MiB) | ≈ 215–260 MiB PSS (5 sessions: 1300 MiB; 10: 2209–2330 MiB) | ≈ 193.5 MiB (967.5 MiB for 5) |
| creation time | context 9.8–34.7 ms (A), 21.8 ms (B) | to debug port 326 / 545 ms median (2 runs) | `create` 37–199 ms, `start` 165–1473 ms |
| first render | 175–503 ms median (A), 408 ms (B) | 1102 / 1540 ms median | 800 ms median warm; **3885 ms** in the slower run (cause not isolated) |
| teardown | context close | not measured | 236 ms warm (816 ms slow run) |
| sandbox | `ok:sandbox-on` | `ok:sandbox-on` for every process (1/1, 5/5, 10/10, both runs) | `ok:sandbox-on` in the launched container |
| new component | none beyond the controller | **a spawner** the controller can ask (start, stop, port and profile allocation, reaping); `playwright run-server` cannot be it | the launcher, **root-equivalent** (below) |

Sources: R: S2-1 (render, memory), S2-4 (start, memory, sandbox), S2-5 (timings, memory). Run-to-run
timing varies about five times on this host (S2-1's two attempts, S2-4's two runs, S2-5's two runs): read
the medians as ranges. The process-rung memory figures are PSS; the RSS sums (7 GiB at 5, 13.9 GiB at
10) count shared pages repeatedly and must not be used.

### Cross-session isolation (the property that decides it)

* **Context per session.** One Chromium process tree serves every session. Contexts isolate cookies,
  storage and popups (`ok:isolation` in A and B; a popup lands in its opener's context) and a renderer
  crash costs only its context (`ok:crash`, then a clean next context). They do **not** isolate against a
  Chromium exploit: a compromised browser process or a renderer escape reaches every session. That is
  analysis; the spike measured no exploit. Containment of the *network* consequence holds regardless
  (the browser has one way out), and Chromium's own sandbox stays on (`ok:sandbox-on`).
* **Process per session.** Isolation gained: a renderer or browser-process compromise is confined to its
  session's process tree. Isolation **not** gained, measured with a harness running as the browsers' uid
  (R: S2-4, "Same-uid checks"): a sibling's `/proc/<pid>/environ` readable; its memory readable (`pread`;
  no Yama `ptrace_scope` file); its profile directory readable; and **a page of session A reached every
  sibling's loopback debug port and opened the WebSocket from the endpoint's origin, for all 10**. So one
  compromised browser process reaches all siblings, for 215–260 MiB each — roughly the cross-session
  exposure contexts have, at about four to five times the memory. The harness is not a renderer, so the
  `/proc` rows describe a same-uid *browser process*; the debug-port row was measured from a page. A
  network namespace per process was **considered and rejected**: it needs `CAP_SYS_ADMIN` or userns
  networking tools, which conflicts with `cap_drop: [ALL]`. Per-process pipes, which the context rung
  uses once, are the **untested** way to remove the ports.
* **Container per session.** A separate namespace set, filesystem, uid space and cgroup per session. By
  construction, not measured, no shared `/proc` or loopback with a sibling. The launched container had the
  same network position as a compose service: spec 1's canary against it gave tokens **identical to
  topology A flags-on on Docker Desktop**, including the same two `fail:` lines (R: S2-5). Its cost is the
  launcher, below.

### The launcher is root-equivalent

Through a path-only socket proxy (verbs create, start, stop, remove only), every escalation passed: a
`Privileged: true` create, a `/` bind, host networking, `CapAdd`, a different image and
`seccomp=unconfined` were all created, and the chained body (alpine + privileged + `/` bind) printed
`CapEff=000001ffffffffff`, 38 entries at the engine's root and the VM's `host_mnt`. A container the
launcher did not create was stopped and removed. Controls (exec, image pull, container list, network
list, info) were refused with 403, so the proxy was live (R: S2-5). Verbs are restricted, bodies are not,
and every escalation is a body field. Forage must not hold the raw Docker socket; a path-only proxy in
front of it is the same authority. **Described, not built:** a body-validating shim (template with typed
holes, closed `HostConfig`, fixed networks, a per-session bind it created itself, its own label on every
container and a refusal of start, stop and remove without it) would remove the authority at the price of
a few hundred lines that are then the whole boundary. Rootless Podman was **not measured**
("not measured — analysis only"; its VM would not be comparable); thelab was **not measured** for this
rung by owner ruling. Pre-created pools of containers (no create verb at all) are **not measured**.

### Q2 recommendation: context per session in one long-lived Chromium

Rungs measured: contexts (A and B), process (A), container (A, Docker Desktop only). The recommendation
rests on rung 1's measurements and on rungs 2 and 3's *costs*, not on any measured exploit.

* **Why not process per session:** it buys process-level separation of renderers, but the same-uid
  results show the sibling exposure is not closed (environ, memory, profile, **debug ports reachable by a
  page**), and it adds a spawner and ≈ 4–5× the memory. A spawner that fixed the uid and used pipes would
  be a new design, not the one measured.
* **Why not container per session:** the only way to start containers without holding the Docker socket
  is a launcher that is root-equivalent unless a shim is built and trusted; the unprivileged alternatives
  were not measured. Memory is 3.6× a context's. It is the right *upgrade path* if Forage ever serves
  mutually distrusting tenants; today's posture (a private network, one operator) does not require it.
* **How the weakness is bounded** (T4.4 work, below): recycle the browser between sessions when idle and
  after a bounded number of sessions or a crash; keep the sandbox check as a start-up gate; cap
  contexts (the spike measured ≤ 10 per browser, 653 MiB at 10).

**Control path (measured):** the browser runs `--remote-debugging-pipe`; `cdp_pipe.py` serves the pipe as a
single WebSocket client on the control side only; the controller connects out with `connect_over_cdp`. No
DevTools port exists in the browser's namespace and `--remote-allow-origins` is never set. The
controller listens on no socket (`controller listening sockets: none`, A and B) and holds no Docker
socket. Attempt 1's code was not committed and attempt 2 re-measured only A's render, isolation and
crash; B's timings and memory in R: S2-1 come from attempt 1 (stated in R).

### Q3 — session identity

A forward proxy sees `CONNECT host:port` and nothing else, so identity must be supplied. Measured side by
side in A and B on Docker Desktop (R: S2-2, S2-3). Both ran the same fixture (two scenarios, concurrent and
sequential, 16 checks per topology) and matched the expected allowed set, refuse counts and
no-unattributed-allow tokens.

| | Per-session credential (S2-2) | Per-session port (S2-3) |
|---|---|---|
| challenge round | **yes**: one `407` per context first; asserted `ok:challenge-total` (2 for two sessions) | **none**: 0 `challenge` lines in the whole run, both topologies |
| WebSocket first in a fresh context | **fails closed** (one challenge, no retry, no `allow`) | works, attributed |
| other connection types | navigation, subresource, fetch, later WebSocket, cross-host redirect all carried it | all identified |
| service workers | blocked (`workers=0`); not exercised | not exercised |
| background traffic | launch-level proxy is a refuse-all listener: `refuse reason=background`, never a challenge | never reaches a session port |
| secret in the system | Basic credential crosses the relay and the CDP channel; a page **cannot read its own** (checked via `performance.getEntries()`, a failing `fetch` and cookies); `ok:sentinel-sweep` (43 needles) in A and B | **no secret**; the port is a capability |
| capability | the secret | the port; a page in session alpha addressed beta's port and swept 64 ports: all refused through alpha's own listener as `bad_port`, `ok:crossport-beta-unreached` |
| revoke | closes open tunnels; later requests `session_closed` | listener closed first, then tunnels; navigation fails; a re-fetched URL came from Chromium's HTTP cache (no proxy line) |
| cost | one challenge per session | **A:** a listener per session (≈ 4 KiB each; 1000-port range, no reuse). **B:** a fixed pool of 64 loopback listeners in the browser's namespace, **permanent, a hard cap of 64 live sessions, forced slot reuse** (a stale slot can name a later session) |
| caveat | HTTPS challenge counts vary, so exact counts are asserted for plain HTTP only | A's run: the harness was edited mid-run, so A's run-wide challenge count was read from the kept log and its registry-key sweep **did not run**; B ran start to finish |

A third option, **a proxy setting per process** (identity without credentials), exists only on rung 2. It
is supported by the launcher but **was not measured**, and rung 2 lost for other reasons.

**Recommendation: per-session credentials.** Port identity is simpler in A, but Q1 chose B, and B's port
pool is the worst version of it (a cap of 64, slot reuse, 64 permanent listeners beside the page), while
credentials work in B identically to A (all tokens matched). The credential's two costs are manageable:
a controller that always opens a context with a navigation makes the challenge round the *first*
request, so the WebSocket-first case (page-initiated, fails closed) never arises; and the secret is
short-lived, never logged (sentinel sweep), never readable by the page. The alternative stands as the
choice **if** T4.4 were to ship topology A.

**The registration channel (measured).** A unix socket on a volume mounted only by the controller and the
proxy, in both topologies (`ok:registry-absent-in-browser`: neither the socket volume nor the key exists
in the browser). Messages are authenticated with a per-run HMAC key, narrow-only (a session's allowlist is
a subset of the operator's), leased (a lapsed lease or a revoke closes the session's open tunnels before
the ack), and bounded. Residuals recorded in R: S2-2: **no replay protection** on that socket; on Linux the
`0400` key bind-mounted from the host is unreadable by both container uids (needs a group or a volume;
unmeasured on thelab).

**How policy travels (proposal, built from what was measured).** MCP or HTTP call → Forage API (server-
issued session handle, T4.2) → controller, over a socket on a volume the API and controller share (not
measured) → the controller registers the session with the proxy (operator allowlist ∩ request, narrow
only) and receives a credential → the context is created with that credential → every connection is
attributed by the proxy to a session and checked against that session's allowlist on top of the global
checks → revoke on close, crash (`session_revoked=yes` after a killed renderer) or lease expiry.

---

## 3. Q4 — packaging

**Recommendation: three optional services behind a compose profile — `proxy`, `browser`, `controller` —
with the controller in its own container with no network.** The core image is unchanged.

| piece | image (unpacked / `docker save` then gzip -6) | notes |
|---|---|---|---|
| proxy | 215 MB / 46.5 MB | Python; idle 18–20 MiB; ≈ 4 KiB per session listener |
| browser | 3.78 GB / 1.078 GB (S2-5 quotes 1034 MiB as Docker reports it; the two figures were not reconciled) | the pinned Playwright base bundles three browsers; a Chromium-only base is **unmeasured** and is T4.4's size work |
| controller | 3.78 GB / 1.078 GB as built | the same base; the Playwright client alone is 174.9 MB, 168.1 MB of it the Node driver; a slim Python-plus-client image is **unmeasured** |

Controller footprint: container ≈ 99–110 MiB, process RSS 14–34 MiB idle and ≈ 159–177 MB holding
contexts (R: S2-1). Hardening (as run): uid 1003, `cap_drop: [ALL]`, `no-new-privileges`, read-only root,
`network_mode: none` in B, tmpfs for `/tmp` and `$HOME`, resource limits. Browser limits as run:
2 GiB / 2 CPUs / 512 pids, the spec-1 seccomp profile.

**Where the controller runs: its own container, not in the API process.** Reasons, all analysis from
measured facts:

* **The `0.0.0.0` constraint.** The API binds `0.0.0.0:8020` (`Dockerfile:255`, `CMD … --host 0.0.0.0`).
  In **A**, a controller in the API process would put the API on `control`, reachable by the browser's
  control-side neighbours unless the API binds a specific interface. In **B** the browser has no
  interface, so that particular path does not exist — but the API process would still need `cdp-sock` and
  `registry-sock`, putting the registration key and a CDP client in the process that parses hostile
  content.
* **Weight.** The Playwright client is 174.9 MB and the Node driver would enter the API image.
* **Unix-socket inbound path (proposal, unmeasured):** the API reaches the controller over a socket on a
  third volume, so the controller still has no network and the API listens nowhere new.

**How the core stays lean with the browser off.** The three services live under a compose profile; the
API image, `requirements` and CI jobs are untouched, and `uv sync` keeps no Playwright (the spike's
`spike` dependency group goes with the spike). Nothing in the core imports Playwright.

Alternative that lost: **controller inside the API process.** It saves one container and loses the
separation above.

---

## 4. Carry-forward

### T4.1 — policy core
* Define the session as a **server-issued handle** whose allowlist is the intersection of the operator's
  list and the request's, narrow-only; the registration message carries that intersection.
* Adopt the credential transport: per-session id plus secret, a lease, revoke on close or crash.
* Never allowlist Chromium's background hosts (`www.google.com`, `update.googleapis.com`,
  `clients2.google.com`, `redirector.gvt1.com`) or a DoH resolver; make that a policy test.
* Classify the contract impact of the registration channel (internal, not on the wire).

### T4.3 — proxy
* Reuse `url_validator` as the spike did: allowlist matched **before** any DNS lookup, refusal if *any*
  resolved address is private, connect to the one pinned address, ports 80 and 443 only, empty or
  unparsable allowlist refuses everything.
* Carry the spike's bounds as starting values: request line 8 KiB, headers 32 KiB / 100 lines, connect
  10 s, idle 60 s, lifetime 600 s, 64 MiB per tunnel, 256 connections.
* Keep the closed log vocabulary: no URL, header or exception text in a log; refuse reasons as tokens.
* Add the registration socket, the refuse-all background listener and the liveness check made
  synchronously with tunnel registration; fix the replay gap on the registry socket.
* **A second listener for background traffic is required** when credentials are used.

### T4.4 — browser
* Topology B; `--remote-debugging-pipe` and the pipe bridge; **no loopback DevTools port, ever**.
* The seccomp profile is `moby/profiles` `seccomp/v0.1.0` (the version Engine 29.0.1's `go.mod` requires)
  plus one appended rule allowing `unshare`, `setns`, `clone`, `clone3` and `chroot`; rederive it per Docker
  release and keep the unmodified source beside it.
* Launch flags and the background-networking switches are in `browser_launch.py`; re-derive them when the
  Playwright pin moves, and keep the flags-on/flags-off split so a pass stays attributable to the network.
* The **sandbox check and its negative control**: run `ok:sandbox-on` as a start-up gate and prove the
  check can fail (`fail:sandbox-off:switch-present`).
* Recycle the browser (idle, session count, crash); cap contexts (≤ 10 measured).
* **gVisor as a hardening option** for the browser container: not measured.
* **Deletion step:** the T4.4 epic deletes `spikes/`, `tests/spike_browser_egress/` and the `spike`
  dependency group, and restores the documented sync commands.
* Chromium arm64: the same Chrome for Testing build ran on both architectures with matching tokens; whether
  that build keeps up with security releases is **not measured**; T4.4's update runbook and `/health`
  staleness signal decide it.

### T4.6 — canary
* **Fake-public seam:** the spike's positive control uses the real internet because compose networks make
  every peer private. A hermetic CI canary needs a test-only seam that treats a designated fake target as
  public; the proposal is a resolver or validator override honoured only when set, off in the shipped image.
* Carry the **observer** (it shares the browser's network namespace; `ok:observer:live` is a precondition,
  proven by a stray datagram) and the **decision rule**: a failed control, a dead observer, a violation, a
  missing attempt, a completed TCP connection or an outbound datagram are failures; a bypass counts
  only if the attempt is shown and the observer was live.
* Registry completeness: `fail:registry:missing:<case>` when a registered case did not run, both flag modes.
* Add cases from this spike: gateway ports (A only, but keep as a regression), mDNS, CDP loopback with the
  pipe, a page reaching sibling debug ports (if a process model returns).
* IPv6 needs an IPv6-enabled outside network to be proven.

---

## 5. Limits of this evidence

* Tied to Chromium 161.0.8219.4, Playwright 1.66.1 and Docker Engine 29.0.1 (Desktop, aarch64) and 29.5.2
  (Linux, x86_64). Nothing here is a guarantee, and **it is not the release gate**; that is T4.6's
  ratcheted CI canary.
* Spec 1 ran on both hosts; **spec 2 ran on Docker Desktop only**: thelab was not run for the controller,
  credentials, ports, processes or the launcher. A and B were run on both only for the containment cases.
* Not measured: embedded-DNS query egress (A), IPv6, rootless Podman, a validating shim, a pool of
  pre-created containers, gVisor, a Chromium-only or slim controller image, a per-process proxy setting,
  the API-to-controller channel, the Linux key-mount permissions, any real Chromium or kernel exploit.
* Timings varied about fivefold between runs on one host with no isolated cause.
