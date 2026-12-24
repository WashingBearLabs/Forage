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
