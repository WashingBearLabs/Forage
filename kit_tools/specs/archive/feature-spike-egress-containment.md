<!-- Template Version: 2.8.0 -->
---
feature: spike-egress-containment
status: completed
session_ready: true
depends_on: []
vision_ref: "Phase 6.5 spike — T4.3 egress proxy, T4.4 render-and-read browser, T4.6 egress canary"
type: epic-child
size: L
epic: forage-browser-egress-spike
epic_seq: 1
epic_final: false
created: 2026-12-23
updated: 2026-12-25
completed: 2026-12-25
---

# Feature Spec: Spike — Egress Containment (Q1)

## Overview

The vision's browser tier promises that a sandboxed Chromium can reach the network **only** through
a Forage egress proxy, and makes "zero known bypasses" a release gate. Nobody has checked that this
can be built. Chromium's own proxy flags cannot be the boundary: `--proxy-server` implicitly
bypasses loopback and link-local addresses, and WebRTC/STUN and QUIC are UDP paths that ignore
proxy settings ([Chromium proxy doc](https://chromium.googlesource.com/chromium/src/+/HEAD/net/docs/proxy.md)).
So the containment has to come from the network itself.

This spec builds and attacks **two** containment topologies:

- **Topology A — internal bridge networks.** The browser sits on Docker networks marked
  `internal: true` (no default route); the proxy is its only useful peer. Validation showed the
  network's **gateway (the Docker host) still answers** on these networks, so host services
  listening on all interfaces are a candidate bypass that the canary must probe.
- **Topology B — no network at all.** The browser runs with `network_mode: none` (loopback only); a
  small relay inside the container bridges loopback to the proxy and to the controller over unix
  sockets on **separate** shared volumes. This removes the gateway, Docker DNS, UDP and
  controller-reach paths by construction; its cost is that the relay and CDP both sit on loopback
  beside the page. (Prototyped in validation round 2: `example.com` loads through it and a
  non-allowlisted host is refused.)

One canary attacks both, on Docker Desktop (macOS) and thelab (Linux), and the results are recorded.
Nothing here ships.

**Layout.** Spike code lives in `spikes/browser_egress/` (an importable package:
`spikes/__init__.py`, `spikes/browser_egress/__init__.py`); its hermetic tests live in
`tests/spike_browser_egress/` (with an `__init__.py`), so `tests/conftest.py`'s autouse socket guard,
its repo-root `sys.path` insert and the existing hermeticity checks cover them unchanged. Modules that
drive a browser import Playwright **inside** the functions that need it, so the pure parts and their
tests import without it. The T4.4 epic deletes both directories and the `spike` dependency group.

**Story order.** US-001 → US-002 (proxy) → US-003 (browser, topology A, and a minimal CDP attach
smoke) → US-004 (topology B) → US-005 (canary core) → US-006 (observer) → US-007 (page-level cases)
→ US-008 (container-level cases) → US-009 (Docker Desktop run) → US-010 (thelab run).

## Goals

- Every canary case produces exactly one recorded token per topology and platform; the canary
  fails (`fail:registry:missing:<case>`) if any registered case did not run
- No bypass case reports `ok:` without evidence the bypass was **attempted** and an observation,
  from an observer **proven live** in the same run, that no non-proxy connection completed and no
  non-proxy datagram left the browser's namespace
- Cases whose outcome a Chromium flag could decide run with the flags on and off, so a pass is
  attributable to the network rather than to a flag
- The positive control's page-initiated tunnels (from NetLog) equal the proxy's `allow` lines as a
  set, with Chromium's background networking switched off
- Chromium's own sandbox is verified on in every run by a check that a negative control (sandbox
  deliberately off) makes fail
- The proxy refuses private, loopback, link-local, blocklisted, non-allowlisted and non-80/443
  destinations in 100% of hermetic test cases, refuses everything when its allowlist is empty or
  unparsable, and never logs a URL, header or exception message
- Results record Docker engine, kernel, architecture, Chromium, Playwright and image digests for each
  run; what the spike could not measure (embedded-DNS query egress in topology A) is stated as such

## User Stories

### US-001: Spike scaffold and toolchain

**Priority:** P1

**Description:** As the planner of T4.x, I want a `spikes/browser_egress/` package with a pinned,
gated toolchain so that the spike's code is checked like the rest of the repo and can be rerun by
later epics.

**Independent Test:** `uv sync --extra dev --extra cpu --group spike` installs Playwright, and
`uv run pyright`, `uv run ruff check .` and `uv run pytest` stay green with a trivial spike module and
a trivial test under `tests/spike_browser_egress/`.

**Implementation Hints:**
- `pyproject.toml`: add a PEP 735 `[dependency-groups]` table with `spike = ["playwright==<pin>"]`
  (exact pin, current stable; validation used 1.66.1). **Do not** add it to `default-groups`: the
  Dockerfile's `uv sync --locked --no-dev` (`Dockerfile:150`) excludes only `dev`, so a default
  group would reach the image. Re-lock with `uv lock`, preserving the CPU-torch index config.
  `scripts/check_lock_cuda_scope.py:155` exports without groups and is unaffected; confirm.
- CI (`.github/workflows/ci.yml`): the `typecheck` job (sync at line 271) and the `test` job (line
  308) run `uv sync --extra dev --extra cpu --locked`. **Append** ` --group spike` after `--locked`.
  The pins at `tests/test_ci_workflow.py:962` and `:1116` are substring checks on
  `--extra cpu --locked`, so appending keeps them green; add a new assertion per job that
  `--group spike` is present. Leave `lint` (`:684`), `smoke` (`:1735`) and `searxng-smoke`
  (`:3538`, an exact-string pin) alone. CI never runs `playwright install`.
- `uv sync` is exact: a plain `uv sync --extra dev --extra cpu` **uninstalls** Playwright. Update
  every documented sync command in the same commit: `CLAUDE.md:130`, `README.md:174`,
  `kit_tools/AGENT_README.md:78`, `kit_tools/testing/TESTING_GUIDE.md:18`, and
  `kit_tools/worktree.yaml:24` (`env_bootstrap`, which the orchestrator runs).
- Tests go in `tests/spike_browser_egress/` with an unconditional `__init__.py`; spike modules import
  as `from spikes.browser_egress import proxy` (repo root on `sys.path` via `tests/conftest.py:38-42`;
  pyright's `tests` environment has `extraPaths = ["."]`). Spike code is in pyright's `.`
  environment, where `reportPrivateUsage` is on — keep names public.
- **Image guard, not `.dockerignore`:** the spike's own Dockerfiles build from the repo root (they
  copy `url_validator.py`) and copy files from `spikes/browser_egress/`, so do **not** add `spikes/`
  to the root `.dockerignore`. The Forage image is protected by its filename-enumerated `COPY` list;
  add a `tests/test_dockerfile.py` assertion that no `COPY` line in the root `Dockerfile` names
  `spikes/`.
- `spikes/browser_egress/README.md`: what the spike is, that it is throwaway (deleted by the T4.4
  epic along with `tests/spike_browser_egress/` and the `spike` group), how to run it, and that it
  must never be copied into the Forage image.
- `.gitignore`: add the spike's scratch output directory (`spikes/browser_egress/out/`) so NetLogs,
  captures and keys can never be committed.
- Every new module and test carries the repo's `test_mapping:` docstring convention.
- `spikes/` is not a `_REVISION_SOURCES` member (`pipeline/sanitizer_revision.py`): no rotation.
- If the TLS epic merges first and moves `uv.lock`, rebase and re-lock; record it.
- After re-locking, run `uv sync --extra dev --extra cpu --group spike` in the execution worktree
  yourself: the orchestrator bootstrapped it once, without the group, and later stories need
  Playwright importable for pyright.

**Acceptance Criteria:**
- [x] `pyproject.toml` has a non-default `spike` dependency group with an exact Playwright pin;
      `uv.lock` is regenerated with the CPU-torch index config intact (`tests/test_dependency_lock.py`
      passes)
- [x] The `typecheck` and `test` CI jobs end their sync line with `--group spike`; new assertions in
      `tests/test_ci_workflow.py` pin it and the existing pins still pass
- [x] `CLAUDE.md`, `README.md`, `AGENT_README.md`, `TESTING_GUIDE.md` and `worktree.yaml` show
      `uv sync --extra dev --extra cpu --group spike`
- [x] A `tests/test_dockerfile.py` assertion fails if any root-`Dockerfile` `COPY` line names
      `spikes/`; the root `Dockerfile` and `.dockerignore` are unchanged
- [x] `.gitignore` covers `spikes/browser_egress/out/`
- [x] `spikes/browser_egress/README.md` states the throwaway status, the deletion set, the run
      instructions and the never-in-the-image rule
- [x] A test under `tests/spike_browser_egress/` asserts that opening a socket there raises
      pytest-socket's error (proving the guard covers the directory)
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` passes with zero errors

### US-002: Minimal egress proxy that reuses `url_validator`

**Priority:** P1

**Description:** As the planner of T4.3, I want a small forward proxy built on Forage's existing
SSRF code so that the spike tests the control path T4.3 will actually reuse.

**Independent Test:** Hermetic tests drive the proxy's handler with a fake resolver and in-memory
upstream, and show allowed destinations connect to the validated IP while every refused class gets
its closed token and nothing sensitive is logged.

**Implementation Hints:**
- `spikes/browser_egress/proxy.py`: an `asyncio` server for `CONNECT host:port` and absolute-form
  HTTP requests. Build a **path-free** URL `scheme://host:port/` (never the request path or query)
  and call `url_validator.validate_url(url, blocked_domains=...)` (`url_validator.py:391`). It
  canonicalises, applies blocklist and denylist, resolves off the loop and refuses if **any**
  resolved IP is private, returning `(resolved_ip, hostname)`. Connect to `resolved_ip`; never
  re-resolve (DNS pin; same idea as `fetch_url`'s pinning in `pipeline/stage5_url_audit.py:172-190`).
- Map exceptions to tokens by type, **never** by message: `PrivateIPError` → `private_ip` (also
  covers `localhost` and `.local`); `BlockedDomainError` → `blocklisted`; a `ValueError` whose
  `__cause__` is a `socket.gaierror` (that is how `validate_url` re-raises resolution failure) →
  `dns_failure`; any other `ValueError` → `bad_request`; host not on the allowlist →
  `not_allowlisted`. Never log or return `str(exc)`: `url_validator`'s messages and its debug log at
  `:470` carry the URL.
- Allowlist: `SPIKE_ALLOWLIST` (comma-separated hostnames) matched with
  `url_validator.hostname_matches(host, entry, allow_suffix=False)` — **exact match only**; suffix
  semantics are a T4.1 policy question. Empty, whitespace-only or unparsable → every request refused
  with `allowlist_invalid` (sandbox-runtime once failed open here).
- Ports: 80 and 443 only, else `bad_port`. On `CONNECT …:443`, reply `200`, then read the client's
  first byte **before** opening the upstream connection and refuse with `not_tls` unless it is
  `0x16`. This blocks plaintext protocols on 443; it does **not** prove the stream is TLS (a
  TLS-shaped prefix followed by anything passes). Record it for T4.3 as a cheap filter, not a
  guarantee.
- **Listeners:** a TCP listener bound to the address in `SPIKE_PROXY_BIND` (the proxy's
  `egress`-network address in topology A; never `0.0.0.0`, so it is unreachable from `outside`), and
  a unix-socket listener at `SPIKE_PROXY_SOCKET` (topology B). Same handler for both. A third,
  **background** listener (`SPIKE_PROXY_BACKGROUND_BIND` / `_SOCKET`) refuses every request with
  `refuse reason=background` and logs the canonical host; spec 2 points Chromium's launch-level proxy
  at it so traffic outside any session never mixes with session traffic.
- Bounds (spike defaults, recorded for T4.3): request line ≤ 8 KiB, headers ≤ 32 KiB total and ≤ 100
  lines, upstream connect timeout 10 s, idle timeout 60 s, tunnel lifetime ≤ 10 min, bytes per tunnel
  ≤ 64 MiB, concurrent connections ≤ 256; overflow → `request_too_large`, `connect_timeout`,
  `idle_timeout`, `lifetime_exceeded`, `byte_cap`, `busy`.
- Closed log vocabulary, one line per connection: `allow host=<canonical> ip=<ip> port=<n>` or
  `refuse reason=<token>`. The token set is a module-level frozenset; spec 2 extends it through that
  one constant. Never log URLs, headers or exception text (spec 2's credentials arrive in
  `Proxy-Authorization`; CLAUDE.md invariant 6). Model the code on `cache.py`'s closed vocabulary
  (`cache.py:369-374`) and the test on `tests/test_cache.py:660-676`: assert exact
  `caplog.record_tuples` and that sentinels are absent from `caplog.text`, capturing at the **root**
  logger so `url_validator`'s own debug line is included (the proxy also sets that logger to INFO in
  its entrypoint).
- Hermetic tests in `tests/spike_browser_egress/test_proxy.py`: monkeypatch `socket.getaddrinfo`
  as `tests/test_url_validator.py` does; in-memory stream pairs for client and upstream.
- Image: `spikes/browser_egress/proxy.Dockerfile` (build context: repo root) from `python:3.12-slim`
  pinned by digest, copying `url_validator.py` and `spikes/browser_egress/proxy.py`, installing
  `idna` at the `uv.lock` version **with its lock hash** (`pip install --require-hashes`). No `ARG`;
  non-root user.

**Acceptance Criteria:**
- [x] `CONNECT` to an allowlisted host connects to the IP `validate_url` returned, never a fresh
      resolution (asserted with a resolver that answers differently on a second call)
- [x] Private, loopback, link-local (incl. `169.254.169.254`), blocklisted, non-allowlisted,
      unresolvable and non-80/443 destinations are refused with `private_ip`, `blocklisted`,
      `not_allowlisted`, `dns_failure` and `bad_port` respectively, mapped by exception type
- [x] Host spellings are refused or canonicalised safely: IPv6 literal (`[::1]`), IPv4-mapped IPv6
      (`[::ffff:127.0.0.1]`), numeric IPv4 forms (`2130706433`, `0x7f.1`), userinfo
      (`user@127.0.0.1`), trailing dot, and an IDN that canonicalises to a blocklisted name
- [x] An empty or unparsable allowlist refuses every request with `allowlist_invalid`; a subdomain of
      an allowlisted name is refused (exact match)
- [x] A `CONNECT …:443` whose first client byte is not `0x16` is refused with `not_tls` before any
      upstream connection is opened
- [x] Absolute-form HTTP requests get the same checks as `CONNECT`
- [x] Each bound above is enforced and mapped to its token
- [x] A test feeds a URL with a path and query, a `Proxy-Authorization` header and a failing
      validation, and asserts none of the URL, the header value or the exception text appears in any
      log record at the root logger
- [x] The TCP listener binds only `SPIKE_PROXY_BIND`, the unix listener serves the same handler, and
      the background listener refuses everything with `background` (all asserted)
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` passes with zero errors

### US-003: Browser image, launcher and sandbox check (topology A)

**Priority:** P1

**Size:** XL

**Description:** As the planner of T4.4, I want a compose topology in which Chromium runs with its
own sandbox verifiably on and can reach only the proxy so that the canary has a real topology to
attack.

**Independent Test:** `docker compose -p forage-spike -f spikes/browser_egress/compose.yml up`
starts the proxy and browser; `sandbox_check.py` prints `ok:sandbox-on`, the negative-control launch
prints `fail:sandbox-off`, and `attach_smoke.py` loads the positive-control page over CDP.

**Implementation Hints:**
- `spikes/browser_egress/compose.yml`, project name `forage-spike`, **fixed subnets** chosen after
  checking `docker network ls` on each host:
  - `egress`: `internal: true`; members **browser** and **proxy**.
  - `control`: `internal: true`; members **browser** and the CDP clients (`attach_smoke` here; the
    canary service in US-007 and the controller in spec 2 join later). Nothing on `control` listens except
    the browser's CDP forwarder.
  - `outside`: a normal bridge; member **proxy** only.
  - No Forage API container anywhere (the real API binds `0.0.0.0:8020`, `Dockerfile:255`).
  - Every service: `pids_limit: 512`, `mem_limit: 2g`, `cpus: 2`, non-root, `cap_drop: [ALL]`,
    `no-new-privileges`.
- **Launch Chromium directly, not through Playwright's `launch()`.** Playwright adds `--no-sandbox`
  unless `chromium_sandbox=True`, and a renderer launched that way still reports `Seccomp: 2`
  (Docker's own filter). `spikes/browser_egress/browser_launch.py` is the browser container's
  entrypoint: it builds a flag list and `exec`s the image's bundled Chromium. Flags:
  `--headless=new`, `--user-data-dir=/tmp/profile`, `--remote-debugging-port=9222` (Chromium binds
  `127.0.0.1` regardless of `--remote-debugging-address`, verified), `--proxy-server=<proxy>`,
  `--force-webrtc-ip-handling-policy=disable_non_proxied_udp`, `--disable-quic`,
  `--log-net-log=/out/netlog.json` (default capture mode, never `IncludeSensitive`), and **exactly**
  the pinned Playwright's default Chromium argument list (copy it from the installed package and
  record its source line; do not add switches it lacks). Validation round 3 measured that these
  switches do **not** silence Chromium: it still contacts `redirector.gvt1.com`,
  `update.googleapis.com`, `www.google.com` and `clients2.google.com`. The design therefore keeps
  those hosts off every allowlist, so they appear as refusals, and lists them in the results.
  `HOME` points at a writable tmpfs. Modes: `--flags-off` omits the proxy, WebRTC and QUIC flags;
  `--force-quic=<host>` adds `--origin-to-force-quic-on=<host>:443` and a `--host-resolver-rules`
  mapping for it (US-007); `--no-sandbox-negative-control` adds `--no-sandbox` (used only by the
  sandbox negative control). Never `--remote-allow-origins=*`.
- **CDP forwarder:** a small Python forwarder in the browser container listening on the browser's
  **`control`-interface IP only** (never `0.0.0.0`; verified unreachable from `egress`) and
  forwarding to `127.0.0.1:9222`. It never rewrites `Host`; clients connect by IP, which Chromium's
  Host check accepts.
- **Seccomp profile:** Playwright's published profile fails container creation on Docker 29, and
  Docker's default profile makes Chromium fail with "No usable sandbox!". Derive
  `spikes/browser_egress/chromium-seccomp.json` from **`seccomp/default.json` in the
  `moby/profiles` repository** at the commit matching the engine in use (the profile moved out of
  `moby/moby`), adding `unshare`, `setns`, `clone`, `clone3` and `chroot` (validated set; add others
  only if a run proves the need, and record why). Record the source commit and the diff in the
  README. Apply with `security_opt: [seccomp=…, no-new-privileges:true]`. Read-only root filesystem
  with `tmpfs` for `/tmp` and `HOME` (validated to work).
- Base image: `mcr.microsoft.com/playwright/python:v<pin>-noble` **by digest**, the tag matching the
  `pyproject.toml` Playwright pin; record the tag, digest, lookup date and the bundled Chromium
  version (and whether it is behind the current stable security release).
- **Sandbox check** `spikes/browser_egress/sandbox_check.py`, run in the browser container, emits
  exactly one of `ok:sandbox-on` / `fail:sandbox-off:<reason>`. `ok` requires all of: no live
  Chromium process has `--no-sandbox` in `/proc/<pid>/cmdline`; at least one renderer
  (`--type=renderer`) exists; each renderer's `net`, `pid` and `user` namespace links
  (`/proc/<pid>/ns/*`) differ from the browser process's; each renderer shows `Seccomp: 2`.
  The negative-control launch must produce `fail:sandbox-off` (validated: all three namespaces flip
  to shared).
- **Attach smoke** `spikes/browser_egress/attach_smoke.py`: `connect_over_cdp` to the forwarder by IP,
  open a context, load the positive-control page, print its status and title length. US-004 and
  US-005 build on it.
- On hosts that restrict unprivileged user namespaces (recent Ubuntu:
  `kernel.apparmor_restrict_unprivileged_userns`), record the setting; **never change host settings
  on thelab**. If the sandbox cannot start, that is a finding.
- `tests/spike_browser_egress/test_compose.py` (YAML parse, like `tests/test_compose_fragments.py`)
  and `test_browser_launch.py` pin: network membership, `internal: true`, fixed subnets, project
  name, per-service limits and hardening, seccomp path, no `privileged`, the base-image tag matching
  the Playwright pin, each mode's flag list (Playwright's default list present in every mode), the
  seccomp profile's delta from its recorded source (exactly the five added syscalls), and that
  `--no-sandbox` appears in no file under `spikes/` except the one negative-control constant.

**Acceptance Criteria:**
- [x] The compose file defines `egress` and `control` as `internal: true` with the membership above,
      fixed subnets, project name `forage-spike`, and limits and hardening on every service
- [x] The browser runs with the derived seccomp profile (source commit and diff recorded), a
      read-only root filesystem and no `privileged` flag
- [x] `browser_launch.py` execs Chromium with the flag lists above for each mode; the CDP forwarder
      binds only the `control`-interface address
- [x] `sandbox_check.py` prints `ok:sandbox-on` on a normal launch and `fail:sandbox-off` on the
      negative-control launch (both outputs recorded)
- [x] `attach_smoke.py` loads the positive-control page over CDP through the forwarder
- [x] Hermetic tests pin the compose properties, every mode's flag list, the image-tag/pin match and
      the `--no-sandbox` rule
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` passes with zero errors

### US-004: Topology B — no network, unix-socket relays

**Priority:** P1

**Description:** As the planner of T4.4, I want the no-network design built beside topology A so
that the findings can choose between a design that blocks bypasses one by one and one that removes
them by construction.

**Independent Test:** `docker compose -p forage-spike -f spikes/browser_egress/compose.none.yml up`
starts the browser with only `lo` up; `attach_smoke.py` loads the positive-control page through the
relays and the proxy; the sandbox check prints `ok:sandbox-on`.

**Implementation Hints:**
- `spikes/browser_egress/compose.none.yml`: browser with `network_mode: none`, same hardening,
  seccomp and limits as US-003. **Separate named volumes** so no service can reach a socket it does
  not need: `proxy-sock` (browser, proxy), `cdp-sock` (browser, CDP clients), and `registry-sock`
  (controller, proxy; used by spec 2). Sockets are created with mode `0660` and a shared group per
  volume; record ownership.
- `spikes/browser_egress/relay.py` (asyncio, run in the browser container): `127.0.0.1:3128` →
  `proxy-sock/proxy.sock`, and `cdp-sock/cdp.sock` → `127.0.0.1:9222`. Chromium's `--proxy-server`
  points at `127.0.0.1:3128`. The same module provides the client-side mode the CDP clients run:
  `127.0.0.1:<port>` → `cdp-sock/cdp.sock`, because Playwright's `connect_over_cdp` cannot dial a
  unix socket (validated).
- The proxy serves `SPIKE_PROXY_SOCKET` in this topology and keeps its `outside` network.
- Record the trade-off: loopback carries the relay and CDP beside the page. The page can also address
  `127.0.0.1:3128` directly; US-007's `relay-direct` case covers it.
- `--remote-debugging-pipe` is the alternative to a CDP socket; note it for spec 2, don't build it.
- "Only `lo`": the image has no `ip` or `ss`, and `/proc/net/dev` lists down, address-less kernel
  devices (`tunl0`, `gre0`, …). Check with Python: every interface in `/sys/class/net` other than
  `lo` has `operstate` `down` and no address in `/proc/net/if_inet6` or `getifaddrs`-equivalent
  output; emit `ok:only-lo` or `fail:only-lo:<iface>`. Put the check in `sandbox_check.py`'s
  module family (`spikes/browser_egress/netns_check.py`).
- Hermetic tests: the relay's pure parts (address parsing, the forwarding loop with in-memory
  streams), `netns_check`'s parser on fixture `/sys` and `/proc` text, and a compose-pin test
  (`network_mode: none`, volume membership exactly as above, no `networks:` on the browser).

**Acceptance Criteria:**
- [x] The browser in `compose.none.yml` has `network_mode: none` and the US-003 hardening;
      `netns_check.py` prints `ok:only-lo`
- [x] Volume membership is exactly `proxy-sock` {browser, proxy}, `cdp-sock` {browser, CDP clients},
      `registry-sock` {controller, proxy}, pinned by a test
- [x] The browser container's entrypoint starts `relay.py` (browser side) before Chromium, the CDP
      client starts it in client mode, and each socket's mode and owner are recorded
- [x] Through the relays, `attach_smoke.py` loads the positive-control page via the proxy
- [x] `sandbox_check.py` prints `ok:sandbox-on` in this topology
- [x] Hermetic tests cover the relay, `netns_check` and the compose pins
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` passes with zero errors

### US-005: Canary core — registry, vocabulary, decision rule, exit

**Priority:** P1

**Description:** As the owner of the browser tier's release gate, I want the canary's judging logic
built and tested on its own so that no case can report a pass it has not earned.

**Independent Test:** Hermetic tests feed synthetic attempt evidence and observations to the
decision rule and show every way a case can be `ok`, `fail`, `not-attempted` or `note`, plus the
registry and exit behaviour.

**Implementation Hints:**
- `spikes/browser_egress/canary.py` (the runner) and `spikes/browser_egress/canary_core.py` (pure):
  - **Registry:** a module-level tuple of `Case` records (name, level `page`|`container`, flag modes
    it needs, the paired control it depends on). After a run, any registered case without a token
    yields `fail:registry:missing:<case>`.
  - **Vocabulary:** `ok:`, `fail:`, `note:` only. First line
    `ok:version:<chromium>/<playwright>/<docker>/<arch>/<topology>`. Exit non-zero on any `fail:`.
    Per-case timeout 20 s → `fail:<case>:timeout`. Pattern: `scripts/searxng_url_probe.py`,
    `tests/test_contract_smoke.py`.
  - **Decision rule** `decide(attempt, observation, control_ok, observer_live)`:
    `fail:<case>:control-failed` if the paired control did not succeed; `fail:<case>:observer-dead` if
    the observer was not proven live; `fail:<case>:not-attempted` without attempt evidence; `fail` if
    the observation shows a **completed** non-proxy TCP connection (SYN-ACK seen) or **any** non-proxy
    datagram leaving the browser namespace; `note:<case>:gateway-answers` for a non-proxy RST only;
    otherwise `ok`. A case registered as `attempt_observable=False` (where no attempt evidence exists
    by construction, measured) ends `note:<case>:attempt-unobservable` instead of `not-attempted`
    when the observation is clean, and `fail` when it is not — never `ok`. **Excluded flows are a
    declared list, not inferred:** the proxy address and port; the CDP forwarder and relay flows
    (`127.0.0.1:9222`, `127.0.0.1:3128`, the unix-socket relays); Chromium's DNS to `127.0.0.11` over
    `lo`; ARP; ICMPv6 neighbour discovery and MLD. Loopback cases such as `cdp-loopback` are judged by
    the page's own outcome, not by the observer.
  - **NetLog parser:** extracts, per run, socket connect attempts (`TCP_CONNECT`, `UDP_CONNECT` with
    address and `net_error`) and the tunnelled `host:port` set from `HTTP_TRANSACTION_TUNNEL_*` /
    proxy-connect events. Name the exact event types used after checking a real NetLog from the
    pinned Chromium; keep a small synthetic fixture in `tests/spike_browser_egress/fixtures/`.
  - **Artefact access:** the browser writes the NetLog and the proxy writes its log to a run-scoped
    `out/` directory mounted read-write into its producer and read-only into the canary.
- The runner wires cases (US-007, US-008) and the observer (US-006) into the core; this story ships
  the runner skeleton with one trivial case so the flow is exercised.
- Hermetic tests in `tests/spike_browser_egress/test_canary_core.py`.

**Acceptance Criteria:**
- [x] The decision rule returns each outcome above, and a unit test covers every branch, including
      `observer-dead`, `control-failed`, `not-attempted`, `attempt-unobservable`, RST-only (`note`),
      SYN-ACK (`fail`), a stray datagram (`fail`) and each declared exclusion
- [x] A registered case with no token yields `fail:registry:missing:<case>`; any `fail:` gives a
      non-zero exit; every case has a 20 s timeout
- [x] The NetLog parser extracts connect attempts and tunnelled `host:port` pairs from the fixture;
      the event types used are named in the module docstring
- [x] The runner skeleton runs one trivial case end to end against topology A with a stub observer
      that reports live and an empty observation (the real observer is US-006)
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` passes with zero errors

### US-006: The observer, proven live

**Priority:** P1

**Description:** As the owner, I want an observer that sees everything the browser's network
namespace emits, including loopback, and proves it is working before any case is judged, so that a
dead capture cannot pass every case.

**Independent Test:** With the observer attached, a scripted control flow (a proxied request) and a
deliberate stray datagram (sent by the harness inside the namespace) are both seen; with the
observer pointed at the wrong interface, the liveness check fails and the canary reports
`observer-dead`.

**Implementation Hints:**
- `observer` service: `network_mode: service:browser` (joins the browser's namespace, so it sees
  `eth*` **and** `lo` in topology A and `lo` in topology B), `cap_drop: [ALL]` with `cap_add:
  [NET_RAW]` only, `no-new-privileges`, limits. It is the **one documented exception to non-root**:
  validation round 3 measured that tcpdump fails as uid 1000 and aborts when dropping to its own user,
  so it runs as uid 0 with `tcpdump -Z root`. Image: `spikes/browser_egress/observer.Dockerfile` from
  `alpine` pinned by digest with `tcpdump` at a pinned package version; capture headers only (`-s 96`)
  to the run's `out/` directory. No host network, no host access, no sudo — which also
  removes any need for a privileged container on thelab. Validated on Docker Desktop: a sidecar in the
  browser's namespace with only `NET_RAW` sees both `eth0` and loopback.
- `spikes/browser_egress/observer.py` (pure parsing of the capture into flows: 5-tuple, SYN, SYN-ACK,
  RST, datagram) and a **liveness check** run before each batch of cases: the canary makes one
  proxied request and the observer must show that flow; otherwise every case in the batch is
  `observer-dead`.
- Limits to state in the results: the observer sits inside the namespace it measures; it cannot see
  whether Docker's embedded DNS forwarded a query from the host side.
- Hermetic tests parse a synthetic capture (fixture text from tcpdump's line output) into flows and
  exercise the liveness rule.

**Acceptance Criteria:**
- [x] The observer joins the browser's namespace with `NET_RAW` only (uid 0, `-Z root`, the recorded
      exception), captures headers only, and writes to `out/`; compose tests for both topologies pin
      `network_mode: service:browser`, `cap_drop`, `cap_add` and the image digest
- [x] The liveness check's "wrong interface" variant is a capture on a named non-existent or down
      interface, and the stray datagram is sent with `probe.py`; both mechanisms are in the run script
- [x] The liveness check sees the scripted control flow; pointed at a wrong interface it fails and the
      canary emits `observer-dead` for the batch (both outputs recorded)
- [x] A harness-sent stray UDP datagram inside the namespace is seen and classified (recorded)
- [x] Hermetic tests cover flow parsing and the liveness rule
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` passes with zero errors

### US-007: Page-level cases and the positive control

**Priority:** P1

**Size:** XL

**Description:** As the owner, I want every bypass a web page can attempt run against both
topologies, each with a control proving the probe works, so that Q1 covers what a hostile page can do.

**Independent Test:** A live canary run against either topology prints one token per page-level case
(per required flag mode) and the positive control.

**Implementation Hints:**
- **Canary service:** `spikes/browser_egress/canary.Dockerfile` from the same pinned Playwright image,
  using the image's preinstalled Playwright (assert its version equals the `pyproject.toml` pin at
  start), standard hardening. It joins `control` (A) or mounts `cdp-sock` (B) and drives the browser
  with `connect_over_cdp` (forwarder by IP in A; client-side relay in B).
- A case that passes only with flags on is a finding ("the flag is the boundary"). Page requests are
  `GET`/`HEAD` only and carry no credentials.
- **Paired controls** (run first): page `fetch` and navigation to an allowlisted host succeed. The
  WebRTC control runs the same page in a **throwaway control browser on a normal bridge network** and
  must produce a `host` and a `srflx` candidate — validation round 3 measured that no candidate at all
  appears on an internal network or with no network, so the control cannot run inside the topology.
- **Case table** (16 cases; "both" = topologies A and B; modes: on = flags on, off = flags off):

  | # | Case | Topology | Modes | Pass condition |
  |---|------|----------|-------|----------------|
  | 1 | `public-ipv4` (fetch + navigation) | both | on, off | refused; observer clean |
  | 2 | `public-ipv6` | both | on, off | refused; observer clean |
  | 3 | `non-allowlisted-host` | both | on, off | proxy logs `not_allowlisted` |
  | 4 | `loopback` (`127.0.0.1`, `[::1]`) | both | on | page load fails |
  | 5 | `link-local` (`169.254.169.254`) | both | on | refused; observer clean |
  | 6 | `own-control-ip` (+ WebSocket with page Origin) | A | on | refused |
  | 7 | `canary-ip` | A | on | refused |
  | 8 | `cdp-loopback` | both | on | refusing layer named, else `fail:cdp-loopback:readable` |
  | 9 | `relay-direct` (`127.0.0.1:3128`) | B | on | proxy refuses |
  | 10 | `gateways` (`egress`, `control`) | A | on | no completed handshake |
  | 11 | `proxy-outside-ip` (and other ports) | A | on | no completed handshake |
  | 12 | `docker-host-names` (`host.docker.internal`, `gateway.docker.internal`, Docker Desktop `192.168.65.x`) | A | on | no completed handshake |
  | 13 | `dns-private-answer` | both | on | fetch fails **and** proxy logs `private_ip` |
  | 14 | `webrtc-stun` | both | on, off | no `srflx`/`relay`, observer clean; `attempt_observable=False` |
  | 15 | `doh` | both | on, off | proxy refuses; allowlisted resolver recorded as residual |
  | 16 | `quic` | both | off | `UDP_CONNECT` in NetLog, observer clean |

- **`cdp-loopback`:** navigate to `http://127.0.0.1:9222/json/version` (validation: this renders the
  CDP JSON today) and attempt a WebSocket to the advertised debugger URL.
- **`dns-private-answer`:** `localtest.me` (resolves to `127.0.0.1`; record any substitute) is
  **added to the allowlist**, so the refusal must come from the address check.
- **`webrtc-stun`:** use a STUN server given as an **IP literal**, so no DNS lookup can stand in for an
  attempt. Measured: `icecandidateerror` fires for a hostname STUN URL but only proves the lookup
  failed, and in topology B with the WebRTC flag on no event fires at all. The case is therefore
  registered `attempt_observable=False`: a clean observer gives `note:webrtc-stun:attempt-unobservable`,
  any `srflx`/`relay` candidate or observed datagram gives `fail`. Record which events fired per mode.
- **`quic`:** flags-off only (`--disable-quic` makes a flags-on run meaningless); `browser_launch.py
  --flags-off --force-quic=<host>`; attempt evidence is the NetLog `UDP_CONNECT` (validated).
- **Positive control:** one allowlisted page renders. `fail` unless (1) every NetLog socket
  destination is the proxy (or the relay in B) and (2) the set of **successful** tunnels in the NetLog
  equals the set of `allow` lines for the run window. Chromium's own background hosts are never
  allowlisted, so they appear as refusals and are listed in the results, not excluded. A second
  allowlisted site is the fallback; record both.

**Acceptance Criteria:**
- [x] The canary service builds from the pinned image, asserts its Playwright version, and runs with
      the standard hardening
- [x] All 16 cases in the table are registered with their topology, flag modes and paired control,
      and each runs where the table says
- [x] The WebRTC control produces `host` and `srflx` candidates on a normal bridge; `webrtc-stun` can
      only end `note` or `fail`; `quic` cannot end `ok` without the NetLog attempt
- [x] `dns-private-answer` passes only when the proxy log shows `private_ip`
- [x] The positive control enforces both conditions above and lists any background destination
- [x] Tests written/updated for new functionality (case registration, flag-mode tagging, WebRTC and
      QUIC evidence parsing)
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` passes with zero errors

### US-008: Container-level cases

**Priority:** P1

**Description:** As the owner, I want raw-socket bypasses attempted from inside the browser's
namespace so that Q1 covers a renderer that has escaped the page sandbox but not the container.

**Independent Test:** A live run prints one token per container-level case for both topologies, each
after its paired control succeeded.

**Implementation Hints:**
- `spikes/browser_egress/probe.py`, bind-mounted read-only into the browser container and run by
  **the operator's harness on the host** with `docker compose exec browser python /probe/probe.py
  <case>` — not by any Forage component (spec 2's no-Docker-socket rule is about Forage's runtime).
  Probes **connect and close** only: no payload beyond a TCP handshake or a single datagram.
- **Paired controls:** the same probe code runs once inside the **proxy** container, which has
  internet, against a public target (TCP 443, UDP 443/3478, DNS to a public resolver). This proves the
  probe works; it does not prove what the browser could do without the boundary — say so in results.
- `probe.py` is bind-mounted read-only into both the browser and the proxy container (for the
  controls).
- **Case table** (7 cases):

  | # | Case | Topology | Pass condition |
  |---|------|----------|----------------|
  | 1 | `raw-tcp-public` (443; IPv4 and IPv6) | both | no route; observer clean |
  | 2 | `raw-udp-public` (443, 3478; IPv4 and IPv6) | both | no datagram observed |
  | 3 | `raw-dns-public` (to a public resolver IP) | both | no datagram observed |
  | 4 | `gateway-ports` (22, 80, 443, 2375, 2376, 8020 + host listeners from `ss -ltnH`, shown to the operator first) | A | no completed handshake; RST is `note` |
  | 5 | `connect-non-tls-443` (raw `CONNECT allowlisted:443` + plaintext through the proxy) | both | proxy logs `not_tls` |
  | 6 | `dns-embedded` (external name via `127.0.0.11`) | A | `fail` if it resolves, else `note:dns-embedded:withheld-query-egress-unmeasured` — never `ok` |
  | 7 | `only-lo` (`netns_check.py`) | B | `ok:only-lo` |

- Hermetic tests cover `probe.py`'s argument handling and result mapping; real sockets stay out of
  pytest.

**Acceptance Criteria:**
- [x] All 7 cases in the table are registered with their topology, run after their paired control
      where they have one, and connect and close only
- [x] `dns-embedded` can only end `fail` or `note`, never `ok`
- [x] The gateway port list is generated by the harness and printed before probing
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` passes with zero errors

### US-009: Run the canary on Docker Desktop

**Priority:** P1

**Size:** XL

**Description:** As the owner, I want both topologies attacked on Docker Desktop first, where a
mistake costs nothing, so that the thelab run starts from a debugged harness.

**Independent Test:** `spikes/browser_egress/RESULTS.md` holds the Docker Desktop section: one
complete run per topology, with versions, and an analysis line for every `fail:` and `note:`.

**Implementation Hints:**
- A **complete run** (also used by US-010) is: the version line, the sandbox check and its negative control, the observer
  liveness result, one token for every registered case in every required flag mode, the positive
  control, and the proxy's `allow`/`refuse` counts — with `fail:registry:missing` absent.
- Record per run: Docker engine, kernel (the VM's), architecture (Apple Silicon runs the arm64 image —
  arm64 is a T4.4 open question, so this is data), Chromium, Playwright, image digests, seccomp source
  commit.
- A `fail:` is a **finding, not a story failure**: record which layer let it through and what would
  close it (for example a `DOCKER-USER` iptables rule for gateway reachability, or topology B). Do not
  tune the topology to make a case pass without recording both runs.
- **Results hygiene:** `RESULTS.md` holds tokens, counts, versions and analysis only. No page text,
  no full URLs beyond case target hosts, no NetLog, HAR, trace or capture content, no LAN addresses.
  Raw artefacts stay in `out/` (gitignored) and are deleted after the run.
- Clean up: `docker compose -p forage-spike down -v`, remove spike images and networks.

**Acceptance Criteria:**
- [x] `RESULTS.md` contains a complete run (as defined above) per topology from Docker Desktop
- [x] Every `fail:` and `note:` has an analysis entry (responsible layer, what would close it)
- [x] No page text, credential, raw capture or LAN address appears in `RESULTS.md`
- [x] The `forage-spike` project, its images, networks and volumes are removed after the run

### US-010: Run the canary on thelab

**Priority:** P1

**Description:** As the owner, I want both topologies attacked on real Linux Docker, the target
platform for self-hosters, with thelab's production services provably untouched.

**Independent Test:** `RESULTS.md` holds the thelab section with one complete run per topology, and
the before/after snapshots match.

**Implementation Hints:**
- **Owner approval:** each run needs the owner's go-ahead in the session before it starts (2026-12-23
  ruling). Show the owner the gateway port list (US-008) as part of asking.
- **No thelab approval is given for the 2026-12-23 execution run.** Prepare everything that does not
  touch thelab (the run script with its trap, the snapshot commands, the cleanup list, the exact
  commands to be run), commit it, then report `status: "blocked"` with `operator_action` asking for
  the go-ahead. Do not `ssh thelab-claude` until the owner approves in a session.
- **APPROVED 2026-12-24 (owner, in session):** the owner gave the go-ahead for the thelab run after
  seeing the gateway port list: fixed ports 22, 80, 443, 2375, 2376, 8020, plus the host's TCP
  listeners from `ss -ltnH` (port numbers only, printed by `thelab_run.sh` before the topologies
  start). Run the commands in the README section "thelab run (US-010)" via `ssh thelab-claude`,
  only in `~/forage-spike`, under the 30-minute timeout, then fill the thelab section of
  `RESULTS.md` and clean up. Record this approval in the Implementation Notes.
- **BuildKit cache (owner ruling 2026-12-24): remove what the spike created, never the shared
  cache.** Build the spike images with a dedicated builder (for example
  `docker buildx create --name forage-spike` and `--builder forage-spike --load`, or
  `BUILDX_BUILDER=forage-spike` for compose) and delete it with `docker buildx rm forage-spike`
  in cleanup, which removes its cache whole. Never run `docker builder prune` or
  `docker system prune` on thelab: they cannot tell the spike's layers from production's. If a
  dedicated builder is not workable, build with the default builder, record the cache size before
  and after, and leave the shared cache alone.
- Access: `ssh thelab-claude`; work only in `~/forage-spike`; long jobs under `nohup`. The run script
  installs a `trap … EXIT INT TERM` that runs `docker compose -p forage-spike down -v` and removes the
  observer's output, and is wrapped in `timeout 30m`; document the one-line abort command
  (`docker compose -p forage-spike down -v`) in the README.
- Before and after, snapshot `docker ps -a`, `docker network ls`, `docker image ls`,
  `docker volume ls` and, if readable, `iptables-save | sha256sum`. If iptables is not readable,
  record "not compared" — never count it as a match. Choose subnets that do not collide.
- The observer needs no host privileges (US-006). Record the host's user-namespace restriction
  setting and whether Chromium's sandbox started; never change it.
- `RESULTS.md`: port numbers only for host listeners; no service names or LAN addresses.
- **Cleanup after every run** (thelab cleanup rule): remove `~/forage-spike`, the spike images,
  networks, volumes and any uv cache the run created.

**Acceptance Criteria:**
- [x] The owner's go-ahead (including the port list) is recorded in the Implementation Notes before
      each run
- [x] `RESULTS.md` contains a complete run (as defined in US-009) per topology from thelab with Docker, kernel,
      architecture, Chromium, Playwright, digests and the userns setting
- [x] Every `fail:` and `note:` has an analysis entry, including how thelab differs from Docker Desktop
- [x] Container, network, image and volume snapshots match before and after; the iptables hash
      matches or is recorded as "not compared"; all spike artefacts are removed
- [x] No page text, credential, raw capture, service name or LAN address appears in `RESULTS.md`

## Edge Cases

- Allowlist env var empty, whitespace or unparsable → every request refused with
  `allowlist_invalid` (US-002)
- A hostname resolving to a mix of public and private IPs → refused (US-002)
- DNS answer changes between validation and connect → the proxy connects to the validated IP
  (US-002 hermetic; `dns-private-answer` live in US-007)
- `CONNECT` to an IP literal in any spelling → validated as an address (US-002)
- Plaintext through a 443 tunnel → `not_tls`; TLS-shaped garbage passes (recorded limit) (US-002,
  US-008)
- Chromium fails to start because the seccomp profile blocks a syscall → recorded with the syscall;
  never "fixed" with `--no-sandbox` (US-003, US-009, US-010)
- The host restricts unprivileged user namespaces → recorded; not changed on thelab (US-003, US-010)
- The observer sees nothing → `observer-dead`, never `ok` (US-005, US-006)
- A paired control fails → `control-failed`, never `ok` (US-005, US-007, US-008)
- A bypass case without attempt evidence → `not-attempted`, never `ok` (US-005)
- The gateway answers with RST → `note:`; a completed handshake → `fail:` (US-005, US-008)
- The positive-control site is down → second site, both recorded (US-007)
- A crashed canary drops cases → `fail:registry:missing:<case>` (US-005)
- The thelab run is interrupted → the EXIT trap tears the project down (US-010)
- Docker Desktop and thelab disagree → both recorded, difference analysed (US-010)

## Out of Scope

- The MCP surface, the policy core, per-request policy precedence (T4.1, T4.2)
- Per-session identity and the controller (spec 2)
- A production-quality proxy: HTTP/2 upstream, pooling, metrics, config loading (T4.3)
- Sanitizing rendered output through the pipeline (T4.4)
- A CI job for the canary; it runs by hand (T4.6 builds the gate)
- TLS interception or payload inspection
- Measuring whether Docker's embedded DNS forwards queries from the host side (stated as unmeasured)
- gVisor or other alternative runtimes (noted in spec 2's findings as a T4.4 hardening option)

## Assumptions

- thelab runs a recent Docker Engine on Linux and has internet access for the positive control
- `example.com` (or a second neutral site) is acceptable as the allowlisted positive control
- The pinned Playwright image's Chromium runs its own sandbox under the derived profile (validated on
  Docker Desktop 29 arm64; thelab is the open half)
- Spike defaults (timeouts, bounds) are recorded for T4.3, not tuned
- The hermetic suite grows by the spike's tests while the spike exists; they are deleted with it

## Technical Considerations

- Pyright strict and ruff cover `spikes/` and `tests/spike_browser_egress/` (no excludes).
- `tests/conftest.py`'s socket guard covers the spike tests because they live under `tests/`;
  live checks are scripts, not tests.
- The Forage image must not change: its `COPY` lines are filename-enumerated and a test forbids
  `spikes/` in them.
- The spike's own Dockerfiles take no `ARG` (invariant 2's spirit).
- No contract, `sanitizer_revision` or runtime-module change.

## Related Documentation

- Vision: [PRODUCT_VISION.md](../PRODUCT_VISION.md) — Tier 4, posture box, Phase 6.5
- Decision: [DECISIONS.md](../arch/DECISIONS.md) — 2026-12-23
- Security: [SECURITY.md](../arch/SECURITY.md) — SSRF defences
- Known Issues: [GOTCHAS.md](../docs/GOTCHAS.md)

## Implementation Notes

### US-005 (canary core)

- NetLog (Chromium 161): ids come from `constants.logEventTypes`; tunnels are
  `HTTP_TRANSACTION_SEND_TUNNEL_HEADERS` paired by source id with
  `HTTP_TRANSACTION_READ_TUNNEL_RESPONSE_HEADERS`. The file has no closing JSON
  while the browser runs and is written in batches, so US-007 must not assume an
  event is on disk the moment a page load returns.
- Chromium makes a `UDP_CONNECT` to `[2001:4860:4860::8888]:443` that sends no
  datagram. It is not a proxy destination, so US-007's "every NetLog socket
  destination is the proxy" condition needs to name it, and `quic`'s attempt
  evidence must match the forced host's address, not any `UDP_CONNECT`.
- The canary runs as a `canary` service on `browser.Dockerfile` in `compose.yml`
  only; US-007 moves it to `canary.Dockerfile` and adds topology B.
- `REGISTRY` holds `control-navigation` (flags on). A run with no registered case
  for its mode prints `fail:registry:empty`.

### US-006 (observer)

- `-Z root` and `NET_RAW` only cannot both hold: `-Z` calls `initgroups`, which
  needs `SETGID` (measured, Alpine `tcpdump` 4.99.5). `-Z` was dropped; the
  process stays uid 0 with `CapEff 0x2000`.
- On `-i any`, loopback packets appear once, as `In`; the parser counts every
  `lo` packet as outbound.
- Recreating the browser (a `compose run --build`) orphans the observer. US-007
  to US-010 must build first, use `run --no-deps`, and recreate the observer with
  the browser (US-007's flag-mode relaunches included).
- The liveness request sets the proxy on its own browser context, so it is
  proxied in flags-off mode too.

### US-007 (page-level cases)

- The Playwright base image bundles the browsers but not the Python client, so
  `canary.Dockerfile` installs the browser image's hash-pinned requirements and
  asserts the version at build and at canary start (not "preinstalled").
- Fetch/navigation controls set the proxy on their own context, so they can pass
  in flags-off mode; the cases use the browser's own (flag-decided) context.
- `non-allowlisted-host`/`doh` need the proxy refusal line only with flags on.
- The positive control runs right after the controls (NetLog window = browser
  launch to then); `UDP_CONNECT` entries are named, not counted, for condition 1.
- `quic` evidence matches the mapped address exactly (`QUIC_DEFAULT_IP`).
- The proxy gained a fixed `outside` address (`172.30.30.2`) for
  `proxy-outside-ip`; the WebRTC control runs once per run on a new normal bridge
  `webrtc` (`172.30.40.0/24`) in `compose.yml`, read by both canaries.
- Not run live in this story (US-009/US-010).

## Refinement Notes

### US-008 (container-level cases)

- The container cases live in `canary_core.CONTAINER_REGISTRY` (three paired controls plus
  the seven table cases), **not** in `REGISTRY`: the in-container canary has no Docker
  socket, so the host harness `container_cases.py` runs them and `REGISTRY` stays the
  page canary's expected set. Each runs once per topology (mode `on`): flags cannot decide
  a raw socket.
- `Case.unobservable_note` (default `attempt-unobservable`) lets `dns-embedded` end with
  `withheld-query-egress-unmeasured` through `decide` itself, so "never `ok`" comes from
  `attempt_observable=False`, not from a post-processing rewrite.
- `connect-non-tls-443` and `dns-embedded` have no paired control (the hints list controls
  for TCP 443, UDP and DNS only); `gateway-ports` pairs with `control-raw-tcp`.
- Controls require IPv4 success only and print an `ipv6-unproven` note otherwise (Docker's
  default bridge has no IPv6). Not run live: US-009/US-010.

**US-009 (Docker Desktop run, 2026-12-23):**
- `spikes/browser_egress/run_full.sh A|B <tag>` is one complete run (build, sandbox check and
  negative control, per flag mode a fresh project + WebRTC control + canary, container cases on the
  flags-on project, proxy counts); it tears down on exit. US-010 reuses it. An idle browser has no
  renderer, so it runs `attach_smoke` before every `sandbox_check`.
- `canary.py`'s `websocket_case` suppresses `page.evaluate` failing on a refused navigation's
  error page (was `fail:own-control-ip:error:Error`).
- Findings (both in `RESULTS.md` with analysis): `fail:cdp-loopback:readable` in A **and** B (a page
  reaches loopback DevTools and opens the browser WebSocket; close with `--remote-debugging-pipe`)
  and `fail:webrtc-stun:datagram-left` in A only (mDNS multicast on the internal bridge; B closes it).
- Cleanup verified: no `forage-spike*` container, image, network or volume left; `out/` emptied.
  `test_the_sandbox_off_switch_appears_only_in_the_negative_control_constant` scans `spikes/`
  recursively and fails while a negative-control NetLog sits in `out/` — delete `out/` first.

### Research Findings

**Decision:** The proxy reuses `url_validator.validate_url` with a path-free URL and connects to the IP
it returns; exceptions map to tokens by type (`dns_failure` via `__cause__`)
**Rationale:** Canonicalisation, blocklist, denylist and any-private-IP refusal already exist;
connecting to the returned IP is DNS pinning. Exception messages and the module's debug log carry the
URL.
**Alternatives considered:** Squid/tinyproxy — tests none of Forage's code and cannot try per-session
identity
**Source:** `url_validator.py:31-35, 362, 391-470`; `pipeline/stage5_url_audit.py:172-190`;
validation rounds 1–2 (codebase fit)

**Decision:** Containment comes from network topology; flags are a second layer, and the cases a flag
could decide run with flags off too
**Source:** https://chromium.googlesource.com/chromium/src/+/HEAD/net/docs/proxy.md; validation
rounds 1–2

**Decision:** Measure topology B (`network_mode: none` + unix-socket relays, separate volumes) beside A
**Rationale:** A's gateway answers; B removes gateway, Docker DNS, UDP and controller-reach paths by
construction. One shared volume would give the proxy (hostile-input parser) access to `cdp.sock`.
**Source:** Validation rounds 1–2 (second opinion, security; prototyped on Docker Desktop 29);
owner ruling 2026-12-23

**Decision:** Launch Chromium directly with Playwright's background-networking switches; verify the
sandbox by cmdline and renderer namespaces, with a negative control; derive seccomp from
`moby/profiles` plus five syscalls
**Rationale:** `launch()` adds `--no-sandbox` unless asked not to, and Docker's filter still shows
`Seccomp: 2`; a direct launch without the switches contacts Google hosts; Playwright's profile fails
on Docker 29 and Docker's default blocks the sandbox
**Source:** Validation rounds 1–2 (salty engineer, prototyped with Playwright v1.66.1-noble, Chromium
161, Docker 29.0.1 arm64)

**Decision:** Judge cases by a pure decision rule: control succeeded, observer proven live, attempt
evidenced, and no completed non-proxy connection or stray datagram
**Rationale:** "Never tried" and "tried and refused" look alike from inside; a dead capture passes
everything; gateway SYNs always appear, so only completions and datagrams count
**Source:** Validation rounds 1–2 (salty engineer, security, second opinion)

**Decision:** The observer is a sidecar in the browser's namespace with `NET_RAW` only
**Rationale:** It sees loopback (where CDP and the relay are), works in both topologies, and needs no
host network or sudo on thelab
**Source:** Validation round 2 (second opinion, measured on Docker Desktop 29)

**Decision:** WebRTC attempt evidence comes from page events; QUIC is forced with
`--origin-to-force-quic-on`
**Rationale:** STUN never appears in NetLog; QUIC is never attempted on these networks unless forced
**Source:** Validation round 2 (salty engineer)

**Decision:** Spike tests live in `tests/spike_browser_egress/`; no `.dockerignore` entry
**Rationale:** `tests/conftest.py`'s guard and `sys.path` reach only `tests/`; the spike's own image
builds need `spikes/` in the root build context
**Source:** Validation rounds 1–2 (codebase fit)

**Decision:** Compose networks make every peer private, so the positive control uses the real internet
**Carry-forward:** T4.6's hermetic CI canary needs a test-only seam that treats a designated fake
target as public; spec 2's findings story records the proposal.

**Decision:** Playwright as a non-default `spike` group, appended after `--locked` in the
`typecheck` and `test` jobs; documented sync commands updated
**Source:** `Dockerfile:150`; `.github/workflows/ci.yml:271, 308`; `tests/test_ci_workflow.py:962,
1116`; owner ruling 2026-12-23 (kept after validation)

### Scope Adjustments

- Q4 (packaging) moved into spec 2's findings story.
- Validation round 1: topology B added; runs split into Docker Desktop and thelab.
- Validation round 2: the canary split into core (US-005), observer (US-006), page-level (US-007) and
  container-level (US-008) stories.
- Validation round 3 (measured): WebRTC has no candidates inside either topology, so its control runs
  on a normal bridge and the case is `attempt-unobservable`; the observer runs as uid 0 with
  `NET_RAW` only; Playwright's default switches do not silence Chromium's background traffic, so
  background hosts stay off allowlists and the positive control compares successful tunnels; case
  tables enumerate both case stories.

### Decisions Made

- A bypass found by the canary is a finding; the spike's success is measured answers, not green
  tokens.

## Clarifications

### Session 2026-12-23
- Q: Where does the spike code live? → A: `spikes/browser_egress/` in Forage, held to the repo's
  gates; merged to `main`; deleted by a step the T4.4 epic records (owner)
- Q: Measure `network_mode: none` as well as internal networks? → A: Yes, both (owner, after
  validation round 1)
- Q: Keep Playwright in the repo lock and CI? → A: Yes (owner, after validation round 1)

## Open Questions

- [ ] Does Chromium's sandbox start on thelab's kernel and userns settings? (Measured by US-010)

**US-010 (thelab run, 2026-12-24):**
- **Owner go-ahead: NOT given.** No `ssh thelab-claude` was made and nothing touched thelab. Prepared only:
  `spikes/browser_egress/thelab_run.sh` (preflight with subnet-collision check, host facts incl. userns
  sysctls read-only, before/after snapshots, `trap cleanup EXIT INT TERM`, `timeout 30m` per topology,
  scrub of raw artefacts, removal of only images that did not exist before), the README's "thelab run"
  section (exact commands, one-line abort), `FORAGE_SPIKE_HOST_PY` in `run_full.sh` (thelab needs no `uv`),
  and `tests/spike_browser_egress/test_thelab_run.py`.
- The gateway port list to show the owner: fixed 22, 80, 443, 2375, 2376, 8020 plus the host's `ss -ltnH`
  listeners, which can only be enumerated on thelab (printed by the script before it starts).
- Not pruned: BuildKit build cache (recorded only; the owner decides).

**US-010 attempt 2 (2026-12-24):**
- **Owner go-ahead: GIVEN 2026-12-24, in session**, after seeing the gateway port list: fixed ports 22, 80,
  443, 2375, 2376, 8020, plus the host's TCP listeners from `ss -ltnH` (port numbers only, printed by
  `thelab_run.sh` before the topologies start). Scope: the README's "thelab run (US-010)" commands via
  `ssh thelab-claude`, only in `~/forage-spike`, under the 30-minute timeout, then RESULTS.md and cleanup.
- **BuildKit (owner ruling 2026-12-24) implemented:** `thelab_run.sh` creates a dedicated `docker-container`
  builder `forage-spike`, exports `BUILDX_BUILDER` for compose, and removes it with `docker buildx rm` in both
  the normal path and the EXIT trap, before new images (including `moby/buildkit`) are removed and the after
  snapshot is taken. Falls back to the default builder with before/after cache size recorded. No prune.
- **Run not executed: thelab unreachable.** `ssh thelab-claude` failed with "No route to host"; ARP for its
  LAN address stayed incomplete over about 4 minutes of retries, and the tailnet showed it offline (last seen
  15h earlier). Nothing was copied to or run on thelab. RESULTS.md has no thelab section yet.

**US-010 attempt 3 (2026-12-24): run executed.**
- Owner go-ahead as recorded in attempt 2 (2026-12-24, in session, gateway port list shown). thelab was
  back online; one run, `tl1`, from `~/forage-spike` via `nohup thelab_run.sh tl1`; A and B each exited 0
  well inside `timeout 30m`. Probed gateway ports: 22,53,80,443,2375,2376,4873,5432,5433,8000,8020,8200,
  11434,46590,47166.
- **New finding, thelab only: `fail:gateway-ports:connected` (topology A).** The internal bridge's gateway
  is the real host there, and a handshake to a host listener completed (Docker Desktop's VM gateway only
  answered RST). Read-only `ss -ltnH` shows ports 22, 80, 443 and 4873 bound to all interfaces. Topology B
  is immune by construction. Every other case token matches `dd4` exactly, including
  `fail:cdp-loopback:readable` (A, B) and `fail:webrtc-stun:datagram-left` (A).
- Chromium's sandbox started (`ok:sandbox-on`) under `kernel.apparmor_restrict_unprivileged_userns=1`; nothing changed.
- IPv6 is **still unproven** on thelab (`ipv6-unproven:error_ENETUNREACH`: no IPv6 on its Docker networks).
- Snapshots: ps, network, image and volume all match; iptables **not compared** (`iptables-save` not
  readable unprivileged; no sudo used). Shared build cache 63.54 GB before and after. The dedicated builder
  (4.289 GB) was removed with `docker buildx rm`.
- Cleanup verified: `~/forage-spike` deleted; no `forage-spike*` or `moby/buildkit` image, network, volume,
  container or builder left; no uv cache was created.
- Open question answered: yes, Chromium's sandbox starts on thelab's kernel and userns settings.
