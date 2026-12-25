"""Browser-container entrypoint for the browser-egress spike (throwaway).

Builds Chromium's flag list and ``exec``s the image's bundled Chromium directly,
**not** through Playwright's ``launch()``: Playwright adds the sandbox-off switch
unless ``chromium_sandbox=True``, and the point of this container is a Chromium
whose own sandbox is on (``sandbox_check.py`` proves it in every run).

Before the ``exec`` it starts a helper as a child, chosen by
``FORAGE_SPIKE_TOPOLOGY``:

* ``bridge`` (default, topology A) - ``cdp_forwarder``, so CDP clients on the
  ``control`` network reach Chromium's loopback-only DevTools port;
* ``none`` (topology B) - ``relay browser``, and Chromium is exec'd only once
  the relay's ``cdp.sock`` exists (both relay listeners are then up).

Modes (argv, plus ``FORAGE_SPIKE_BROWSER_ARGS`` split with :mod:`shlex`):

* default - proxy, WebRTC and QUIC flags on;
* ``--flags-off`` - omit the proxy, WebRTC and QUIC flags (a pass is then
  attributable to the network, not to a flag);
* ``--force-quic=<host>`` (requires ``--flags-off``) - add
  ``--origin-to-force-quic-on=<host>:443`` and a ``--host-resolver-rules``
  mapping of the host to ``--force-quic-ip`` (default ``QUIC_DEFAULT_IP``), so
  the QUIC attempt needs no DNS (US-007);
* ``--session=<N>`` (spec 2 US-004, process per session): one of several
  Chromium processes in this container. Profile ``/tmp/profile-N``, loopback
  debug port ``9222+N`` (1 <= N <= 99), NetLog ``/out/netlog-N.json``, and no
  helper child: the harness exposes the port. The proxy is whatever
  ``FORAGE_SPIKE_PROXY`` holds for *this* process, so each process may carry its
  own ``--proxy-server``. Not combinable with the pipe, pool or relay modes;
* ``--no-sandbox-negative-control`` - add the sandbox-off switch. Used only by the
  sandbox negative control, which must make ``sandbox_check`` fail.

``PLAYWRIGHT_DEFAULT_SWITCHES`` is copied verbatim from the pinned Playwright
(1.66.1), ``chromiumSwitches`` in
``playwright/driver/package/lib/coreBundle.js`` (line 37119 of the installed
package; ``disabledFeatures`` at line 37074, ``enabledFeatures`` at 37112, with
``PLAYWRIGHT_LEGACY_SCREENSHOT`` unset and ``options.android`` false).
``tests/spike_browser_egress/test_browser_launch.py`` re-derives it from the
installed package, so a Playwright bump that changes the list fails the suite.
"""

from __future__ import annotations

import contextlib
import glob
import os
import shlex
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

CHROMIUM_GLOB = "/ms-playwright/chromium-[0-9]*/chrome-linux*/chrome"
CDP_PORT = 9222
NETLOG_PATH = "/out/netlog.json"
USER_DATA_DIR = "/tmp/profile"
QUIC_DEFAULT_IP = "9.9.9.9"

# The one place in spikes/ the sandbox-off switch is spelled. Used only by the
# negative control, and by sandbox_check to recognise it in a live cmdline.
NEGATIVE_CONTROL_SWITCH = "--no-sandbox"
NEGATIVE_CONTROL_MODE = "--no-sandbox-negative-control"
# spec 2 US-001: CDP on fds 3/4 instead of a loopback port (cdp_pipe.py).
CDP_PIPE_MODE = "--cdp-pipe"
BACKGROUND_RELAY_MODE = "--background-relay"
SESSION_POOL_MODE = "--session-pool"
SESSION_MODE = "--session="
SESSION_MIN = 1
SESSION_MAX = 99


def session_profile_dir(n: int) -> str:
    return f"{USER_DATA_DIR}-{_checked_session(n)}"


def session_debug_port(n: int) -> int:
    return CDP_PORT + _checked_session(n)


def session_netlog_path(n: int) -> str:
    stem, _, ext = NETLOG_PATH.rpartition(".")
    return f"{stem}-{_checked_session(n)}.{ext}"


def _checked_session(n: int) -> int:
    if not SESSION_MIN <= n <= SESSION_MAX:
        raise LaunchError("session out of range")
    return n


PLAYWRIGHT_DISABLED_FEATURES: tuple[str, ...] = (
    "AvoidUnnecessaryBeforeUnloadCheckSync",
    "DestroyProfileOnBrowserClose",
    "HttpsUpgrades",
    "HttpsFirstBalancedModeAutoEnable",
    "LensOverlay",
    "MediaRouter",
    "PaintHolding",
    "SuppressFullscreenFromUnfocusedView",
    "ThirdPartyStoragePartitioning",
    "AvoidCorsURLLoaderRestartOnRedirect",
    "TcpPortRandomizationWin",
    "OptimizationHints",
    "NetworkTimeServiceQuerying",
    "AimEnabled",
    "PreconnectToSearch",
    "msForceBrowserSignIn",
    "msEdgeUpdateLaunchServicesPreferredVersion",
)
PLAYWRIGHT_ENABLED_FEATURES: tuple[str, ...] = (
    "CDPScreenshotNewSurface",
    "SkipListAccountsWithoutGaiaCookies",
)
PLAYWRIGHT_DEFAULT_SWITCHES: tuple[str, ...] = (
    "--disable-field-trial-config",
    "--disable-background-networking",
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-back-forward-cache",
    "--disable-breakpad",
    "--disable-component-extensions-with-background-pages",
    "--disable-component-update",
    "--no-default-browser-check",
    "--disable-default-apps",
    "--disable-dev-shm-usage",
    "--disable-edgeupdater",
    "--disable-extensions",
    "--disable-features=" + ",".join(PLAYWRIGHT_DISABLED_FEATURES),
    "--enable-features=" + ",".join(PLAYWRIGHT_ENABLED_FEATURES),
    "--allow-pre-commit-input",
    "--disable-hang-monitor",
    "--disable-ipc-flooding-protection",
    "--disable-popup-blocking",
    "--disable-prompt-on-repost",
    "--disable-renderer-backgrounding",
    "--disable-updater-scheduler",
    "--force-color-profile=srgb",
    "--metrics-recording-only",
    "--optimization-guide-performance-class=8",
    "--no-first-run",
    "--password-store=basic",
    "--use-mock-keychain",
    "--no-service-autorun",
    "--disable-search-engine-choice-screen",
    "--unsafely-disable-devtools-self-xss-warnings",
    "--enable-unsafe-swiftshader",
    "--edge-skip-compat-layer-relaunch",
    "--disable-stack-profiler",
    "--disable-infobars",
    "--disable-sync",
    "--do-not-de-elevate",
)


class LaunchError(Exception):
    """Invalid launcher arguments or environment. Carries no environment text."""


@dataclass(frozen=True)
class LaunchOptions:
    proxy: str | None
    flags_off: bool = False
    force_quic_host: str | None = None
    force_quic_ip: str = QUIC_DEFAULT_IP
    negative_control: bool = False
    cdp_pipe: bool = False
    background_relay: bool = False
    session_pool: bool = False
    session: int | None = None


def parse_args(argv: Sequence[str], env: Mapping[str, str]) -> LaunchOptions:
    flags_off = False
    negative = False
    quic_host: str | None = None
    quic_ip = QUIC_DEFAULT_IP
    cdp_pipe = False
    background_relay = False
    session_pool = False
    session: int | None = None
    for arg in argv:
        if arg.startswith(SESSION_MODE):
            number = arg[len(SESSION_MODE) :]
            if not (number.isascii() and number.isdigit()):
                raise LaunchError("bad --session")
            session = _checked_session(int(number))
        elif arg == CDP_PIPE_MODE:
            cdp_pipe = True
        elif arg == SESSION_POOL_MODE:
            session_pool = True
        elif arg == BACKGROUND_RELAY_MODE:
            background_relay = True
        elif arg == "--flags-off":
            flags_off = True
        elif arg == NEGATIVE_CONTROL_MODE:
            negative = True
        elif arg.startswith("--force-quic="):
            quic_host = arg.partition("=")[2]
        elif arg.startswith("--force-quic-ip="):
            quic_ip = arg.partition("=")[2]
        else:
            raise LaunchError("unknown argument")
    if quic_host is not None:
        if not flags_off:
            raise LaunchError("--force-quic requires --flags-off")
        if not quic_host or any(c in quic_host for c in ":/ ,;"):
            raise LaunchError("bad --force-quic host")
    if session is not None and (cdp_pipe or session_pool or background_relay):
        raise LaunchError("--session excludes the pipe, pool and relay modes")
    proxy = env.get("FORAGE_SPIKE_PROXY", "").strip() or None
    if not flags_off and proxy is None:
        raise LaunchError("FORAGE_SPIKE_PROXY is required unless --flags-off")
    return LaunchOptions(
        proxy=None if flags_off else proxy,
        flags_off=flags_off,
        force_quic_host=quic_host,
        force_quic_ip=quic_ip,
        negative_control=negative,
        cdp_pipe=cdp_pipe,
        background_relay=background_relay,
        session_pool=session_pool,
        session=session,
    )


def build_flags(opts: LaunchOptions) -> list[str]:
    """The full Chromium argument list (without argv[0]) for one mode."""
    if opts.session is None:
        profile, port, netlog = USER_DATA_DIR, CDP_PORT, NETLOG_PATH
    else:
        profile = session_profile_dir(opts.session)
        port = session_debug_port(opts.session)
        netlog = session_netlog_path(opts.session)
    flags = [
        "--headless=new",
        f"--user-data-dir={profile}",
        "--remote-debugging-pipe"
        if opts.cdp_pipe
        else f"--remote-debugging-port={port}",
    ]
    if not opts.flags_off:
        if opts.proxy is None:
            raise LaunchError("proxy missing")
        flags += [
            f"--proxy-server={opts.proxy}",
            "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
            "--disable-quic",
        ]
    if opts.force_quic_host is not None:
        flags += [
            f"--origin-to-force-quic-on={opts.force_quic_host}:443",
            f"--host-resolver-rules=MAP {opts.force_quic_host} {opts.force_quic_ip}",
        ]
    flags.append(f"--log-net-log={netlog}")
    flags += PLAYWRIGHT_DEFAULT_SWITCHES
    if opts.negative_control:
        flags.append(NEGATIVE_CONTROL_SWITCH)
    return flags


def find_chromium() -> str:
    matches = sorted(glob.glob(CHROMIUM_GLOB))
    if len(matches) != 1:
        raise LaunchError("expected exactly one bundled Chromium")
    return matches[0]


TOPOLOGIES = ("bridge", "none")


def helper_command(
    topology: str,
    cdp_pipe: bool = False,
    background: bool = False,
    session_pool: bool = False,
) -> list[str] | None:
    """The child started before Chromium for one topology (``None``: no child).

    With ``--cdp-pipe`` the launcher itself serves CDP, so topology A needs no
    forwarder and topology B's relay carries only the proxy socket.
    """
    if topology == "bridge":
        if cdp_pipe:
            return None
        return [sys.executable, "-m", "spikes.browser_egress.cdp_forwarder"]
    if topology == "none":
        relay = [sys.executable, "-m", "spikes.browser_egress.relay", "browser"]
        if cdp_pipe:
            relay.append("--no-cdp")
        if background:
            relay.append("--background")
        if session_pool:  # spec 2 US-003: 127.0.0.1:3200+N -> sess-N.sock
            relay.append("--session-pool")
        return relay
    raise LaunchError("FORAGE_SPIKE_TOPOLOGY must be bridge or none")


def _child_fds(cmd_read: int, out_write: int) -> None:
    """In the child: Chromium reads CDP on fd 3 and writes on fd 4."""
    import fcntl

    high_in = fcntl.fcntl(cmd_read, fcntl.F_DUPFD, 10)
    high_out = fcntl.fcntl(out_write, fcntl.F_DUPFD, 10)
    os.dup2(high_in, 3)
    os.dup2(high_out, 4)


def run_with_pipe(chromium: str, flags: list[str], topology: str) -> int:
    """Run Chromium as a child on a CDP pipe and serve it on the control side."""
    import asyncio

    from spikes.browser_egress.cdp_forwarder import validate_bind
    from spikes.browser_egress.cdp_pipe import PipeBridge
    from spikes.browser_egress.relay import CDP_SOCKET, SOCKET_MODE

    cmd_r, cmd_w = os.pipe()
    out_r, out_w = os.pipe()
    child = subprocess.Popen(
        [chromium, *flags],
        pass_fds=(3, 4),
        preexec_fn=lambda: _child_fds(cmd_r, out_w),
    )
    os.close(cmd_r)
    os.close(out_w)

    async def serve() -> None:
        bridge = PipeBridge(cmd_w, out_r)
        bridge.start_reader()
        if topology == "none":
            with contextlib.suppress(FileNotFoundError):
                os.unlink(CDP_SOCKET)
            server = await asyncio.start_unix_server(bridge.handle, path=CDP_SOCKET)
            os.chmod(CDP_SOCKET, SOCKET_MODE)
        else:
            host, port = validate_bind(os.environ.get("FORAGE_SPIKE_CDP_BIND"))
            server = await asyncio.start_server(bridge.handle, host, port)
        async with server:
            await bridge.browser_gone.wait()

    asyncio.run(serve())
    return child.wait()


def _wait_for_path(path: str, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if os.path.exists(path):
            return True
        time.sleep(0.05)
    return False


def _wait_for_port(addr: tuple[str, int], timeout: float = 10.0) -> bool:
    import socket

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with contextlib.suppress(OSError), socket.create_connection(addr, 0.5):
            return True
        time.sleep(0.05)
    return False


def main() -> None:
    argv = sys.argv[1:] + shlex.split(os.environ.get("FORAGE_SPIKE_BROWSER_ARGS", ""))
    try:
        opts = parse_args(argv, os.environ)
        flags = build_flags(opts)
        chromium = find_chromium()
        topology = os.environ.get("FORAGE_SPIKE_TOPOLOGY", "bridge")
        helper = (
            None
            if opts.session is not None
            else helper_command(
                topology, opts.cdp_pipe, opts.background_relay, opts.session_pool
            )
        )
    except LaunchError as exc:
        print(f"browser_launch: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    # The helper outlives the exec: it stays a child of the Chromium process.
    if helper is not None:
        subprocess.Popen(helper)
    if topology == "none" and opts.cdp_pipe:
        from spikes.browser_egress.relay import (
            BACKGROUND_LISTEN,
            PROXY_LISTEN,
            session_pool,
        )

        waits: list[tuple[str, int]] = [PROXY_LISTEN]
        if opts.background_relay:
            waits.append(BACKGROUND_LISTEN)
        if opts.session_pool:
            waits.append(session_pool()[-1][0])
        if not all(_wait_for_port(addr) for addr in waits):
            print("browser_launch: relay did not come up", file=sys.stderr)
            raise SystemExit(1)
    elif topology == "none" and opts.session is None:
        from spikes.browser_egress.relay import CDP_SOCKET

        if not _wait_for_path(CDP_SOCKET):
            print("browser_launch: relay did not come up", file=sys.stderr)
            raise SystemExit(1)
    if opts.cdp_pipe:
        raise SystemExit(run_with_pipe(chromium, flags, topology))
    os.execv(chromium, [chromium, *flags])


if __name__ == "__main__":
    main()
