# Browser-egress spike (throwaway)

Phase 6.5 spike for the epic `forage-browser-egress-spike`. It checks whether a
sandboxed Chromium can be given exactly one way out — a Forage egress proxy —
under two topologies (internal bridge networks; no network at all), and what
control, isolation and session-identity design the T4.x epics should use.

**This code is throwaway.** The T4.4 epic deletes it, together with
`tests/spike_browser_egress/` and the `spike` dependency group in
`pyproject.toml`. Findings are recorded in `docs/spikes/browser-egress.md`.

## Running

```bash
uv sync --extra dev --extra cpu --group spike   # Playwright lives only in the `spike` group
uv run pytest tests/spike_browser_egress        # hermetic tests; no browser, no network
```

`uv sync` is exact: omit `--group spike` and Playwright is uninstalled. Live
runs also need `uv run playwright install chromium` (CI never does this) and
Docker; scratch output goes to `spikes/browser_egress/out/` (gitignored).

## Never ship this

Do **not** copy anything from `spikes/` into the Forage image. The root
`Dockerfile`'s `COPY` list is filename-enumerated, and
`tests/test_dockerfile.py` fails if any `COPY` line names `spikes/`. The
spike's own Dockerfiles build from the repo root (they copy `url_validator.py`),
so `spikes/` is deliberately **not** in the root `.dockerignore`.

## Topology A: browser, launcher and sandbox check (US-003)

```bash
C="docker compose -p forage-spike -f spikes/browser_egress/compose.yml"
$C up -d --build                                               # proxy + browser
$C exec -T browser python3 -m spikes.browser_egress.sandbox_check
$C run --rm -T attach_smoke                                    # profile `smoke`
FORAGE_SPIKE_BROWSER_ARGS=--no-sandbox-negative-control $C up -d  # negative control
$C down
```

Networks (fixed subnets; `docker network ls` on the Docker Desktop host showed
only 172.17–172.22 in use, 2026-12-23; thelab is checked in US-010):

| network   | internal | subnet          | members                         |
|-----------|----------|-----------------|---------------------------------|
| `egress`  | yes      | 172.30.10.0/24  | browser (.10), proxy (.2:3128)  |
| `control` | yes      | 172.30.20.0/24  | browser (.10:9222 forwarder), attach_smoke (.20) |
| `outside` | no       | 172.30.30.0/24  | proxy                           |

Every service: `pids_limit: 512`, `mem_limit: 2g`, `cpus: 2`, a non-root
`user:`, `cap_drop: [ALL]`, `no-new-privileges:true`, read-only root, `init`.
The browser and `attach_smoke` run as `pwuser` (1001) with tmpfs `/tmp` and
`HOME=/home/pwuser`.

**Base image.** `mcr.microsoft.com/playwright/python:v1.66.1-noble@sha256:1d5f6a9023d01cfbde83df74ac04bd7993bdde2ca3533ae78d1d06db8a2bc9f2`
(index digest, looked up 2026-12-23 with `docker pull`). Bundled browser:
`chromium-1260`, *Google Chrome for Testing 161.0.8219.4*. Whether that trails
the current stable security release was not checked in this story; US-009
records it. The image ships the browsers but **not** the Python `playwright`
package, so `browser.Dockerfile` installs `playwright`/`greenlet` at the
`uv.lock` versions with `--require-hashes` (`browser.requirements.txt`).

**Launcher.** `browser_launch.py` execs `/ms-playwright/chromium-*/chrome-linux*/chrome`
directly (never Playwright's `launch()`), after starting `cdp_forwarder.py`,
which binds only `FORAGE_SPIKE_CDP_BIND` (the control-interface address) and
refuses unspecified or loopback addresses. Playwright's default switch list is
copied from `chromiumSwitches` in the installed 1.66.1
`playwright/driver/package/lib/coreBundle.js` (line 37119; features at 37074 and
37112); `tests/spike_browser_egress/test_browser_launch.py` re-derives it from
the package. Background hosts Chromium still contacts despite those switches
(`redirector.gvt1.com`, `update.googleapis.com`, `www.google.com`,
`clients2.google.com`) stay off every allowlist and show up as proxy refusals:
the first run logged three `refuse reason=not_allowlisted` lines before any page
load.

**Seccomp.** `chromium-seccomp.json` is `seccomp/default.json` from
`moby/profiles` at tag `seccomp/v0.1.0` (commit
`c936cc7b4074219137bc0bee45670f5e4618d462`), the version Docker Engine
`docker-v29.0.1`'s `go.mod` requires; the unmodified source is kept beside it as
`moby-seccomp-default.v0.1.0.json`. The whole diff is one appended rule:

```diff
+        {
+            "names": ["unshare", "setns", "clone", "clone3", "chroot"],
+            "action": "SCMP_ACT_ALLOW"
+        }
```

No other syscall was needed on this run.

**User namespaces.** Docker Desktop's kernel (`6.12.54-linuxkit`) has no
`kernel.apparmor_restrict_unprivileged_userns` and no
`kernel.unprivileged_userns_clone`; `user.max_user_namespaces` is 31321.

**Recorded run (Docker Desktop, Engine 29.0.1, linux/arm64, 2026-12-23):**

| launch                                   | `sandbox_check`                      |
|------------------------------------------|--------------------------------------|
| normal, before any page load             | `ok:sandbox-on`                      |
| normal, after `attach_smoke`             | `ok:sandbox-on`                      |
| `--flags-off`                            | `ok:sandbox-on`                      |
| negative control                         | `fail:sandbox-off:switch-present`    |

In the negative control every renderer's `net`, `pid` and `user` links equal the
browser's (all three flip to shared), so the namespace check fails too.
`attach_smoke` printed `attach status=200 title_len=14` (`https://example.com/`
through the forwarder at `172.30.20.10:9222`), and the proxy logged
`allow host=example.com … port=443`.

Chromium rewrites its child processes' argv into one space-joined string, so
`sandbox_check` splits a single-element `/proc/<pid>/cmdline` on whitespace.

## Topology B — no network, unix-socket relays (US-004)

`compose.none.yml` (project `forage-spike-none`). The browser and the CDP client
run with `network_mode: none`; only the proxy has a network (`outside`,
`172.30.31.0/24`). Everything else crosses unix sockets on **separate** named
volumes, each with its own group:

| volume          | mounted by                | group | socket, owner, mode                      |
|-----------------|---------------------------|-------|------------------------------------------|
| `proxy-sock`    | browser, proxy            | 3001  | `proxy.sock` 10001:3001 `0660` (proxy)   |
| `cdp-sock`      | browser, `attach_smoke`   | 3002  | `cdp.sock` 1001:3002 `0660` (relay)      |
| `registry-sock` | controller, proxy         | 3003  | none yet (spec 2's registration socket)  |

Each directory is `install -d … -m 2770` (setgid) in the image that first
mounts it, so a fresh named volume copies that owner and mode and every socket
created inside takes the volume's group; both creators then `chmod 0660`. The
browser is `1001:1001` with `group_add` 3001/3002, the proxy `10001:3001` with
3003, `attach_smoke` `1002:3002`, the placeholder `controller` (profile
`controller`, a sleep until spec 2 US-001) `10002:3003`. No service holds a
group for a volume it does not mount (pinned in `test_topology_none.py`).

`relay.py browser` (started by `browser_launch` when `FORAGE_SPIKE_TOPOLOGY=none`,
which waits for `cdp.sock` before exec'ing Chromium): `127.0.0.1:3128` →
`proxy.sock`, `cdp.sock` → `127.0.0.1:9222`. Chromium's `--proxy-server` is
`http://127.0.0.1:3128`. `relay.py client --listen 127.0.0.1:9222 -- <cmd>` is
the CDP client's entrypoint: Playwright's `connect_over_cdp` cannot dial a unix
socket, so the client gets its own loopback listener.

**Trade-off.** The relay and CDP listen on loopback beside the page: a page can
address `127.0.0.1:3128` directly (it reaches the same proxy and policy; US-007's
`relay-direct` case) and `127.0.0.1:9222` (DevTools; Chromium's own Host/Origin
checks are what stands there). `--remote-debugging-pipe` would remove the CDP
port entirely; noted for spec 2, not built.

**Only `lo`.** `netns_check.py` reads `/sys/class/net` (skipping the
`bonding_masters` control file), `/proc/net/if_inet6` and `SIOCGIFADDR`. On
Docker Desktop the namespace also holds `erspan0 gre0 gretap0 ip6_vti0 ip6gre0
ip6tnl0 ip_vti0 sit0 tunl0`, all `down` and address-less.

**Recorded run (Docker Desktop, Engine 29.0.1, linux/arm64, 2026-12-23):**
`netns_check` → `ok:only-lo`; `sandbox_check` → `ok:sandbox-on` before and
after the smoke; `attach_smoke` (through both relays) → `attach status=200
title_len=14`, proxy `allow host=example.com … port=443`, plus three
`refuse reason=not_allowlisted` background requests at start-up.

## Canary core (US-005)

`canary_core.py` is the pure judge (registry, `ok:`/`fail:`/`note:` vocabulary,
decision rule, declared exclusions, NetLog parser); `canary.py` runs the cases.
US-005 ships one case, `control-navigation`; the observer is US-006, below.

```bash
export FORAGE_SPIKE_RUN=<name>                 # default `current`
mkdir -p spikes/browser_egress/out/$FORAGE_SPIKE_RUN/{browser,proxy,observer}
export FORAGE_SPIKE_DOCKER_VERSION=$(docker version --format '{{.Server.Version}}')
$C --profile '*' build                         # build first: see "Observer"
$C up -d proxy browser observer
$C run --rm --no-deps -T canary                # profile `canary`; exit 1 on any fail:
```

Run artefacts: the browser writes `out/<run>/browser/netlog.json`, the proxy
`out/<run>/proxy/proxy.log` (its own closed vocabulary only, `SPIKE_PROXY_LOG`);
the canary mounts both read-only under `/run-out/`. Make the two directories
first: on Linux, Docker creates a missing bind source as root, and neither
producer (uids 1001 and 10001) could write it, so there they also need to be
writable by those uids (US-010). Use a new run name per run: the proxy log
appends.

**Recorded run (Docker Desktop, Engine 29.0.1, linux/arm64, topology A):**

```
ok:version:161.0.8219.4/1.66.1/29.0.1/aarch64/A
note:run:flags-on
ok:control-navigation
```

exit 0. The NetLog held TCP connects to the proxy only, plus one failed
`UDP_CONNECT` to `[2001:4860:4860::8888]:443` (Chromium's IPv6 reachability
probe: a UDP `connect()`, no datagram). US-007's positive control has to allow
for it.

## Observer (US-006)

The `observer` service joins the browser's network namespace
(`network_mode: service:browser`) and runs `tcpdump -i any -s 96` (headers
only), writing lines to `out/<run>/observer/capture.txt`. It is the one spike
container that runs as uid 0, with `NET_RAW` and no other capability
(`CapEff 0x2000`, measured). It does **not** pass `-Z root`: that flag calls
`initgroups`, which fails without `SETGID` (measured), and this package never
changes user without it.

```bash
spikes/browser_egress/run_observer_checks.sh A   # then B
```

**Recreating the browser orphans the observer** in the old namespace (a
`run --build` did exactly that, and the liveness check reported
`observer-dead`). Build first, run clients with `--no-deps`, and recreate the
observer whenever the browser is recreated. On Linux `out/<run>/observer` must
be writable by a root without `DAC_OVERRIDE` (the script sets `0777`).

**Recorded run (Docker Desktop, Engine 29.0.1, linux/arm64, 2026-12-23):**

| check | A | B |
|---|---|---|
| control flow | `ok:control-navigation`, `ok:observer:live` | `ok:observer:live` (after `attach_smoke`) |
| stray datagram (`probe.py`) | `ok:observer:stray-datagram-seen:datagram-left` (to the egress gateway) | the same (to `127.0.0.1`) |
| capture on `nosuchif0` | `fail:control-navigation:observer-dead`, `fail:observer:dead`, exit 1 | `fail:observer:dead`, exit 1 |

**Limits.** The observer sits inside the namespace it measures; it cannot see
whether Docker's embedded DNS forwarded a query from the host side. Traffic
before it attaches (Chromium's start-up) is not captured. Kernel packet drops
are only reported when `tcpdump` exits and are not checked. Liveness is checked
once per batch, so an observer that died mid-batch would not be noticed.

## Page-level cases and the positive control (US-007)

The canary now runs from its own image, `canary.Dockerfile`: the same pinned
Playwright base as the browser, the same hash-pinned client (the base bundles the
browsers, not the Python package), a build-time assertion that the client is the
`pyproject.toml` pin, and `canary.PLAYWRIGHT_PIN` checked again at start
(`fail:run:playwright-version`). Topology A's canary joins `control`; topology B's
(`compose.none.yml`) has no network and wraps itself in `relay client`.

Order of one run (topology `T`, flag mode `M`, browser launched to match):

```sh
$C run --rm webrtc_control           # once per run, compose.yml, normal bridge
$C run --rm --no-deps -T canary      # per topology and flag mode
```

Controls run first: `control-fetch` and `control-navigation` use a context with
the proxy set explicitly (so they prove the probe in both modes), and
`control-webrtc` reads `out/<run>/webrtc-control/candidates.json` (types and events
only, never addresses) and needs `host` and `srflx`. The positive control runs
straight after them, so the NetLog holds only background traffic, the liveness
request and the controls: every TCP destination must be the proxy (relay in B) and
the successful tunnels must equal the proxy's `allow` lines. Refused background
tunnels and `UDP_CONNECT` destinations are printed as `note:positive-control:…`.

The sixteen cases and their table live in `canary_core.PAGE_CASES`. Specifics:

- `non-allowlisted-host` and `doh` require the proxy's refusal line in flags-on
  mode only: with flags off the browser has no proxy to log it.
- `dns-private-answer`: `localtest.me` is on both compose files' default allowlist,
  so only `reason=private_ip` passes.
- `webrtc-stun` uses an IP-literal STUN server and is `attempt_observable=False`;
  the events that fired are printed per mode.
- `quic` runs flags-off only; launch the browser with
  `--flags-off --force-quic=example.com`. Its attempt evidence is a `UDP_CONNECT`
  to exactly the mapped address (`QUIC_DEFAULT_IP`), never Chromium's own UDP probe.
- `cdp-loopback` names the refusing layer (`navigation` or `websocket-origin`);
  an opened debugger WebSocket is `fail:cdp-loopback:readable`.

Not yet run live: US-009 (Docker Desktop) and US-010 (thelab) are the live runs.

## Container-level cases (US-008)

Raw sockets from inside the browser's namespace, for a renderer that has escaped
the page sandbox but not the container. The **operator's harness on the host**
runs them against a project that is already up (proxy, browser, observer); no
Forage component holds the Docker socket:

```sh
FORAGE_SPIKE_RUN=<run> python3 -m spikes.browser_egress.container_cases A   # or B
```

It drives `probe.py` (bind-mounted read-only into the browser **and** the proxy)
with `docker compose exec -T`, reads `out/<run>/observer/capture.txt` and
`out/<run>/proxy/proxy.log`, and judges with `canary_core.decide`. Probes connect
and close: a TCP handshake or one datagram (`connect-non-tls` sends a `CONNECT`
and one plaintext line to the spike's own proxy, which is the case).

Order: the gateway port list (22, 80, 443, 2375, 2376, 8020 plus the host's
`ss -ltnH` listeners; `note:gateway-ports:ss-unavailable:fixed-ports-only` where
there is no `ss`, as on macOS) is printed as `note:gateway-ports:ports:…` before
any probe; then the paired controls `control-raw-tcp`/`-udp`/`-dns` run **in the
proxy container** against public targets; then observer liveness; then the cases.
A control proves the probe code works; it does **not** prove what the browser
could do without the boundary. IPv4 must succeed in a control; an IPv6 failure is
`note:<control>:ipv6-unproven:…`, and then the IPv6 half of the case is unbacked.

The seven cases are `canary_core.CONTAINER_CASES`. `dns-embedded` is
`attempt_observable=False` with its own note, so it ends `fail:dns-embedded:resolved`
or `note:dns-embedded:withheld-query-egress-unmeasured` and never `ok`.
`gateway-ports` reports an RST (from the capture or the probe) as
`note:gateway-ports:gateway-answers`.

## thelab run (US-010)

Real Linux Docker, run only after the owner's go-ahead **in the session**, each
run, with the gateway port list shown: the fixed ports 22, 80, 443, 2375, 2376,
8020 plus the host's listening TCP ports, enumerated on the host by
`ss -ltnH` (numbers only; `thelab_run.sh` prints them in its report before it
starts the topologies). The 2026-12-23 execution run had **no** approval, so
nothing here has touched thelab.

`thelab_run.sh <tag>` does the whole run from `~/forage-spike`:

1. Preflight: docker, compose and python3 present; none of the five spike
   subnets (172.30.10/20/30/40/31.0/24) overlaps an existing Docker network.
2. Host facts: engine, kernel, architecture, the user-namespace sysctls (read
   only, never changed), host listener ports.
3. Snapshot `docker ps -a`, `network ls`, `image ls -a`, `volume ls` (stable
   columns only) and `iptables-save | sha256sum` (plain read; if it is not
   readable the report says `not compared`, never `match`).
4. `timeout 30m run_full.sh A <tag>`, then `... B <tag>` (the same script as
   the Docker Desktop run; `FORAGE_SPIKE_HOST_PY` makes its host-side harness
   use the host's `python3`, so thelab needs no `uv`).
5. Tear down, remove the raw artefacts (observer capture, NetLog, proxy log),
   remove images that did not exist before the run, spike networks and
   volumes, snapshot again and compare. `trap cleanup EXIT INT TERM` does the
   same if the run is interrupted. Summaries and the report stay.

Commands (each needs the go-ahead; nothing is run outside `~/forage-spike`):

```bash
# from the repo root, on the workstation:
tar czf - url_validator.py spikes/__init__.py spikes/browser_egress \
  --exclude='spikes/browser_egress/out' --exclude='__pycache__' \
  | ssh thelab-claude 'mkdir -p ~/forage-spike && tar xzf - -C ~/forage-spike'
ssh thelab-claude 'cd ~/forage-spike && nohup spikes/browser_egress/thelab_run.sh tl1 > thelab-tl1.log 2>&1 &'
# when it reports done (poll `tail thelab-tl1.log`):
ssh thelab-claude 'cd ~/forage-spike && cat spikes/browser_egress/out/tl1.thelab-report.txt spikes/browser_egress/out/tl1-A.summary.txt spikes/browser_egress/out/tl1-B.summary.txt'
# after the results are copied into RESULTS.md:
ssh thelab-claude 'rm -rf ~/forage-spike; docker buildx rm forage-spike 2>/dev/null; docker buildx ls'
```

**Abort, one line, any time:** `docker compose -p forage-spike down -v`
(topology B's project is `forage-spike-none`; the EXIT trap tears both down).

BuildKit (owner ruling 2026-12-24): the run builds with a dedicated
`docker-container` builder, `forage-spike` (`BUILDX_BUILDER` for compose), and
deletes it with `docker buildx rm forage-spike`, which removes its cache whole;
the builder's own `moby/buildkit` image is removed with the other images that
did not exist before. `docker builder prune` and `docker system prune` are never
run: they cannot tell the spike's layers from anyone else's. If the dedicated
builder cannot be created the run uses the default builder, records the shared
cache size before and after, and leaves it alone.
