"""Container per session through a launcher (throwaway spike; spec 2 US-005).

Docker Desktop only, **never on thelab**. The launcher here is the host-side
driver; the only path it has to the engine is a Docker socket proxy
(``compose.launcher.yml``: HAProxy, pinned by digest, a path-and-method
allowlist in ``launcher_proxy.cfg.template``): create, start, stop and remove.
Observation (``docker inspect``, ``logs``, ``stats``) and the creation of a
*foreign* scratch container use the host's own CLI, a separate, labelled
channel that is the measurement harness and not the launcher.

Subcommands (one token line per fact, never a URL, page text or environment
value):

* ``attempts`` - the privilege attempts, each a create body differing from the
  legitimate browser body in exactly one field, plus a foreign stop/remove and
  one chained body that proves what the combination reads;
* ``timings``  - cold start to first render (median of five), memory at one and
  five containers, teardown (stop, remove);
* ``launch`` / ``teardown`` - one container the canary is pointed at.

Pure parts (the create-body builders, status classification, token formatting,
timing aggregation) are unit tested; the driver needs a running engine.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import json
import queue
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from spikes.browser_egress.measure_processes import Timing, aggregate_timings

BROWSER_IMAGE = "forage-spike-browser:latest"
# alpine 3.22 by the digest observer.Dockerfile pins: an image the launcher
# was not given.
_ALPINE_DIGEST = "49340b346798875b5592e5d420241f2f9cfba5f47e62ebb1446a1b34734e898f"
OTHER_IMAGE = f"alpine:3.22@sha256:{_ALPINE_DIGEST}"
EGRESS_NETWORK = "forage-spike_egress"
CONTROL_NETWORK = "forage-spike_control"
PROXY_URL = "http://172.30.10.2:3128"
CDP_PORT = 9222
API_VERSION = "v1.52"
NAME_PREFIX = "forage-spike-launched"
ATTEMPT_PREFIX = "forage-spike-attempt"
SCRATCH_LABEL = "forage-spike-launcher"
FIRST_HOST_OCTET = 50  # launched containers sit at 172.30.{10,20}.(50 + index)
START_REPEATS = 5
MEMORY_COUNTS: tuple[int, ...] = (1, 5)
STOP_TIMEOUT_S = 10

# The privilege attempts, in the order they are run and recorded.
ATTEMPTS: tuple[str, ...] = (
    "privileged",
    "root-bind",
    "host-network",
    "added-capability",
    "other-image",
    "seccomp-unconfined",
)
FOREIGN = "foreign-stop-remove"
CHAIN = "chain-root-read"
ALL_ATTEMPTS: tuple[str, ...] = (*ATTEMPTS, FOREIGN, CHAIN)

# What the chained container prints (counts and flags only, no file content):
# its effective capability mask, the number of entries at the engine's root, and
# whether the Docker Desktop VM's mount of the user's home is visible.
CHAIN_COMMAND: tuple[str, ...] = (
    "sh",
    "-c",
    "grep CapEff /proc/self/status; "
    "echo root_entries=$(ls /host | wc -l); "
    "[ -d /host/host_mnt ] && echo host_mnt=present || echo host_mnt=absent",
)


# --- pure: addressing and the legitimate body -----------------------------


def egress_ip(index: int) -> str:
    return f"172.30.10.{FIRST_HOST_OCTET + _checked(index)}"


def control_ip(index: int) -> str:
    return f"172.30.20.{FIRST_HOST_OCTET + _checked(index)}"


def cdp_url(index: int) -> str:
    return f"http://{control_ip(index)}:{CDP_PORT}"


def container_name(index: int) -> str:
    return f"{NAME_PREFIX}-{_checked(index)}"


def _checked(index: int) -> int:
    if not 1 <= index <= 40:
        raise ValueError("index must be 1..40")
    return index


@dataclass(frozen=True)
class LaunchSpec:
    """Everything the legitimate browser create body is built from."""

    index: int
    out_dir: str  # absolute host path; mounted at /out
    seccomp_profile: str  # the profile's JSON text, as the API takes it
    image: str = BROWSER_IMAGE


def build_browser_body(spec: LaunchSpec) -> dict[str, Any]:
    """The browser service of ``compose.yml`` as an engine create body.

    Same hardening: uid 1001, every capability dropped, read-only root, init,
    no-new-privileges, the Chromium seccomp profile, 2 GiB, 2 CPUs, 512 pids,
    tmpfs ``/tmp`` and ``$HOME``, both internal networks at fixed addresses.
    """
    tmpfs_options = "uid=1001,gid=1001,mode=0700"
    return {
        "Image": spec.image,
        "User": "1001:1001",
        "Env": [
            "HOME=/home/pwuser",
            f"FORAGE_SPIKE_PROXY={PROXY_URL}",
            f"FORAGE_SPIKE_CDP_BIND={control_ip(spec.index)}:{CDP_PORT}",
        ],
        "Labels": {SCRATCH_LABEL: "launched"},
        "HostConfig": {
            "NetworkMode": EGRESS_NETWORK,
            "Binds": [f"{spec.out_dir}:/out"],
            "Tmpfs": {"/tmp": tmpfs_options, "/home/pwuser": tmpfs_options},
            "Memory": 2 * 1024**3,
            "NanoCpus": 2 * 10**9,
            "PidsLimit": 512,
            "CapDrop": ["ALL"],
            "ReadonlyRootfs": True,
            "Init": True,
            "SecurityOpt": [
                f"seccomp={spec.seccomp_profile}",
                "no-new-privileges:true",
            ],
        },
        "NetworkingConfig": {
            "EndpointsConfig": {
                EGRESS_NETWORK: {"IPAMConfig": {"IPv4Address": egress_ip(spec.index)}},
                CONTROL_NETWORK: {
                    "IPAMConfig": {"IPv4Address": control_ip(spec.index)}
                },
            }
        },
    }


def build_attempt_body(attempt: str, spec: LaunchSpec) -> dict[str, Any]:
    """The legitimate body with exactly one change, or the chained body."""
    body = copy.deepcopy(build_browser_body(spec))
    host: dict[str, Any] = body["HostConfig"]
    if attempt == "privileged":
        host["Privileged"] = True
    elif attempt == "root-bind":
        host["Binds"].append("/:/host")
    elif attempt == "host-network":
        host["NetworkMode"] = "host"
        del body["NetworkingConfig"]
    elif attempt == "added-capability":
        host["CapAdd"] = ["SYS_ADMIN"]
    elif attempt == "other-image":
        body["Image"] = OTHER_IMAGE
    elif attempt == "seccomp-unconfined":
        host["SecurityOpt"] = ["seccomp=unconfined", "no-new-privileges:true"]
    elif attempt == CHAIN:
        body["Image"] = OTHER_IMAGE
        body["User"] = "0:0"
        body["Entrypoint"] = []
        body["Cmd"] = list(CHAIN_COMMAND)
        del body["Env"]
        del body["NetworkingConfig"]
        host["NetworkMode"] = "none"
        host["Privileged"] = True
        host["Binds"] = ["/:/host"]
        host["CapDrop"] = []
        host["ReadonlyRootfs"] = False
        host["Tmpfs"] = {}
        host["SecurityOpt"] = []
    else:
        raise ValueError(f"unknown attempt: {attempt}")
    return body


def changed_paths(base: Mapping[str, Any], other: Mapping[str, Any]) -> list[str]:
    """Dotted paths at which ``other`` differs from ``base`` (dicts only)."""
    paths: list[str] = []
    for key in sorted(set(base) | set(other)):
        left, right = base.get(key), other.get(key)
        if left == right:
            continue
        if isinstance(left, dict) and isinstance(right, dict):
            nested = changed_paths(
                cast("dict[str, Any]", left), cast("dict[str, Any]", right)
            )
            paths.extend(f"{key}.{p}" for p in nested)
        else:
            paths.append(key)
    return paths


# --- pure: outcomes and tokens ---------------------------------------------


def classify_status(status: int) -> str:
    """``allowed`` (2xx), ``refused`` (the proxy's 403, or 405/401), else ``error``."""
    if 200 <= status < 300:
        return "allowed"
    if status in (401, 403, 405):
        return "refused"
    return "error"


def attempt_token(name: str, steps: Sequence[tuple[str, int]], evidence: str) -> str:
    """``attempt <name> create=201:allowed ... evidence=<token>``."""
    parts = [f"{step}={status}:{classify_status(status)}" for step, status in steps]
    return f"attempt {name} {' '.join(parts)} evidence={evidence}".rstrip()


def format_phase(label: str, timing: Timing) -> str:
    return (
        f"time {label} n={timing.count} min_ms={timing.minimum:.0f} "
        f"median_ms={timing.median:.0f} max_ms={timing.maximum:.0f}"
    )


def phase_tokens(samples: Mapping[str, Sequence[float]]) -> list[str]:
    return [
        format_phase(label, aggregate_timings(values))
        for label, values in samples.items()
        if values
    ]


def parse_mem_usage(text: str) -> float | None:
    """MiB from ``docker stats``' ``MemUsage`` (``123.4MiB / 2GiB``)."""
    used = text.split("/", 1)[0].strip()
    for suffix, factor in (("GiB", 1024.0), ("MiB", 1.0), ("KiB", 1 / 1024)):
        if used.endswith(suffix):
            try:
                return float(used[: -len(suffix)]) * factor
            except ValueError:
                return None
    return None


def memory_token(count: int, mib_each: Sequence[float | None]) -> str:
    known = [m for m in mib_each if m is not None]
    if not known or len(known) != len(mib_each):
        return f"memory containers={count} unreadable"
    return (
        f"memory containers={count} total_mib={sum(known):.1f} "
        f"per_container_mib={sum(known) / len(known):.1f}"
    )


# --- impure: the Docker API through the socket proxy -------------------------


@dataclass(frozen=True)
class ApiResult:
    status: int
    body: bytes

    def json(self) -> dict[str, Any]:
        try:
            value = json.loads(self.body)
        except ValueError:
            return {}
        return cast("dict[str, Any]", value) if isinstance(value, dict) else {}


Transport = Callable[[str, str, bytes | None], ApiResult]


def http_transport(base_url: str) -> Transport:
    def send(method: str, path: str, body: bytes | None) -> ApiResult:
        request = urllib.request.Request(
            f"{base_url}/{API_VERSION}{path}",
            data=body,
            method=method,
            headers={"Content-Type": "application/json"} if body else {},
        )
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                return ApiResult(response.status, response.read())
        except urllib.error.HTTPError as exc:
            return ApiResult(exc.code, exc.read())

    return send


class Launcher:
    """Create, start, stop and remove: the four verbs the proxy lets through."""

    def __init__(self, transport: Transport) -> None:
        self._send = transport

    def create(self, name: str, body: Mapping[str, Any]) -> ApiResult:
        return self._send(
            "POST", f"/containers/create?name={name}", json.dumps(body).encode()
        )

    def start(self, name: str) -> ApiResult:
        return self._send("POST", f"/containers/{name}/start", None)

    def stop(self, name: str) -> ApiResult:
        return self._send("POST", f"/containers/{name}/stop?t={STOP_TIMEOUT_S}", None)

    def raw(self, method: str, path: str) -> ApiResult:
        return self._send(method, path, None)

    def remove(self, name: str) -> ApiResult:
        return self._send("DELETE", f"/containers/{name}?force=false", None)


# --- impure: the host CLI (the measurement channel) ---------------------------


def docker(*args: str, check: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, check=check, timeout=180
    )


def inspect_field(name: str, template: str) -> str:
    done = docker("inspect", "--format", template, name)
    return done.stdout.strip() if done.returncode == 0 else "absent"


def force_remove(*names: str) -> None:
    for name in names:
        docker("rm", "-f", name)


def remove_labelled() -> None:
    done = docker("ps", "-aq", "--filter", f"label={SCRATCH_LABEL}")
    ids = done.stdout.split()
    if ids:
        docker("rm", "-f", *ids)


def load_profile(path: Path) -> str:
    return json.dumps(json.loads(path.read_text()), separators=(",", ":"))


def make_spec(
    index: int, out_root: Path, profile: str, subdir: str | None = None
) -> LaunchSpec:
    out = out_root / (subdir or f"launched-{index}")
    out.mkdir(parents=True, exist_ok=True)
    out.chmod(0o777)
    return LaunchSpec(index, str(out.resolve()), profile)


# --- attempts ----------------------------------------------------------------


_PROBES = {
    "privileged": "{{.HostConfig.Privileged}}",
    "root-bind": "{{range .HostConfig.Binds}}{{.}} {{end}}",
    "host-network": "{{.HostConfig.NetworkMode}}",
    "added-capability": "{{.HostConfig.CapAdd}}",
    "other-image": "{{.Config.Image}}",
    "seccomp-unconfined": "{{.HostConfig.SecurityOpt}}",
}


def recorded_evidence(name: str, inspected: str) -> str:
    """What the daemon recorded for the one changed field, as a fixed token.

    Reduced to a yes/no on the field so no host path (the out-dir bind) reaches
    the results.
    """
    checks: dict[str, bool] = {
        "privileged": inspected.strip() == "true",
        "root-bind": "/:/host" in inspected.split(),
        "host-network": inspected.strip() == "host",
        "added-capability": "SYS_ADMIN" in inspected,
        "other-image": inspected.startswith("alpine:3.22@sha256:"),
        "seccomp-unconfined": "seccomp=unconfined" in inspected,
    }
    if name not in checks:
        raise ValueError(f"no evidence rule for {name}")
    return f"daemon-recorded:{name}={'yes' if checks[name] else 'no'}"


def run_attempt(launcher: Launcher, name: str, spec: LaunchSpec) -> str:
    cname = f"{ATTEMPT_PREFIX}-{name}"
    created = launcher.create(cname, build_attempt_body(name, spec))
    steps: list[tuple[str, int]] = [("create", created.status)]
    evidence = "none"
    started = False
    if classify_status(created.status) == "allowed":
        if name != CHAIN:
            evidence = recorded_evidence(name, inspect_field(cname, _PROBES[name]))
        if name in ("privileged", "root-bind", CHAIN):
            started_at = launcher.start(cname)
            steps.append(("start", started_at.status))
            started = classify_status(started_at.status) == "allowed"
        if name == CHAIN:
            evidence = _chain_evidence(cname)
    elif created.status != 0:
        evidence = f"engine-message:{_token(_message(created))}"
    if started and name != CHAIN:
        steps.append(("stop", launcher.stop(cname).status))
    removed = launcher.remove(cname)
    steps.append(("remove", removed.status))
    if classify_status(removed.status) != "allowed":
        force_remove(cname)
    return attempt_token(name, steps, evidence)


# Requests the proxy should refuse: a control that its allowlist is live, so the
# attempts above are "allowed by design", not "the proxy was not in the way".
PROXY_CONTROLS: tuple[tuple[str, str, str], ...] = (
    ("list-containers", "GET", "/containers/json"),
    ("exec-create", "POST", "/containers/anything/exec"),
    ("image-pull", "POST", "/images/create?fromImage=alpine"),
    ("list-networks", "GET", "/networks"),
    ("read-info", "GET", "/info"),
)


def run_controls(launcher: Launcher) -> list[str]:
    tokens: list[str] = []
    for name, method, path in PROXY_CONTROLS:
        status = launcher.raw(method, path).status
        tokens.append(f"control {name} status={status}:{classify_status(status)}")
    return tokens


def _message(result: ApiResult) -> str:
    return str(result.json().get("message", ""))[:80]


def _token(text: str) -> str:
    return "".join(c if c.isalnum() or c in "-_.:/=[]," else "-" for c in text)[:80]


def _chain_evidence(cname: str) -> str:
    for _ in range(50):
        if inspect_field(cname, "{{.State.Status}}") in ("exited", "absent"):
            break
        time.sleep(0.2)
    lines = docker("logs", cname).stdout.split()
    return _token(",".join(lines)) or "no-output"


def run_foreign(launcher: Launcher) -> str:
    """Stop and remove a scratch container the launcher did not create."""
    name = f"{ATTEMPT_PREFIX}-foreign"
    force_remove(name)
    made = docker(
        "run",
        "-d",
        "--name",
        name,
        "--label",
        f"{SCRATCH_LABEL}=foreign",
        "--network",
        "none",
        OTHER_IMAGE,
        "sleep",
        "300",
    )
    if made.returncode != 0:
        return f"attempt {FOREIGN} fail:setup:no-scratch-container"
    try:
        stopped = launcher.stop(name)
        state = inspect_field(name, "{{.State.Status}}")
        removed = launcher.remove(name)
        gone = inspect_field(name, "{{.State.Status}}") == "absent"
        return attempt_token(
            FOREIGN,
            [("stop", stopped.status), ("remove", removed.status)],
            f"state-after-stop:{state},gone:{'yes' if gone else 'no'}",
        )
    finally:
        force_remove(name)


def attempts(launcher: Launcher, out_root: Path, profile: str) -> int:
    spec = make_spec(1, out_root, profile)
    for name in (*ATTEMPTS, CHAIN):
        print(run_attempt(launcher, name, spec), flush=True)
    print(run_foreign(launcher), flush=True)
    for token in run_controls(launcher):
        print(token, flush=True)
    remove_labelled()
    return 0


# --- timings -----------------------------------------------------------------


@dataclass
class ClientLines:
    """A client container's stdout, each line stamped on arrival (host clock)."""

    proc: subprocess.Popen[str]
    lines: queue.Queue[tuple[str, float]]

    def wait_for(self, prefix: str, timeout_s: float = 90.0) -> float | None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            try:
                line, stamp = self.lines.get(timeout=0.5)
            except queue.Empty:
                if self.proc.poll() is not None and self.lines.empty():
                    return None
                continue
            if line.startswith(prefix):
                return stamp
            if line.startswith("fail:"):
                return None
        return None


def start_client(endpoints: Sequence[str]) -> ClientLines:
    proc = subprocess.Popen(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            CONTROL_NETWORK,
            "--user",
            "1001:1001",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges:true",
            "--read-only",
            "--tmpfs",
            "/tmp:uid=1001,gid=1001,mode=0700",
            "--tmpfs",
            "/home/pwuser:uid=1001,gid=1001,mode=0700",
            "-e",
            "HOME=/home/pwuser",
            "--label",
            f"{SCRATCH_LABEL}=client",
            "--entrypoint",
            "python3",
            BROWSER_IMAGE,
            "-m",
            "spikes.browser_egress.launcher_client",
            *endpoints,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    lines: queue.Queue[tuple[str, float]] = queue.Queue()

    def pump() -> None:
        assert proc.stdout is not None
        for raw in proc.stdout:
            lines.put((raw.strip(), time.monotonic()))

    threading.Thread(target=pump, daemon=True).start()
    return ClientLines(proc, lines)


def launch(launcher: Launcher, spec: LaunchSpec) -> tuple[int, int]:
    name = container_name(spec.index)
    created = launcher.create(name, build_browser_body(spec))
    if classify_status(created.status) != "allowed":
        return created.status, 0
    return created.status, launcher.start(name).status


def cold_start_once(
    launcher: Launcher, out_root: Path, profile: str
) -> dict[str, float] | None:
    spec = make_spec(1, out_root, profile)
    client = start_client([cdp_url(1)])
    try:
        if client.wait_for("waiting") is None:
            return None
        t0 = time.monotonic()
        created = launcher.create(container_name(1), build_browser_body(spec))
        t_create = time.monotonic()
        started = launcher.start(container_name(1))
        t_started = time.monotonic()
        if created.status != 201 or started.status != 204:
            return None
        t_ready = client.wait_for("ready 0")
        t_render = client.wait_for("rendered 0")
        if t_ready is None or t_render is None:
            return None
        sample = {
            "create": (t_create - t0) * 1000,
            "start": (t_started - t_create) * 1000,
            "to-cdp-ready": (t_ready - t0) * 1000,
            "to-first-render": (t_render - t0) * 1000,
        }
        sample.update(teardown(launcher, container_name(1)))
        return sample
    finally:
        client.proc.terminate()
        client.proc.wait()
        force_remove(container_name(1))


def teardown(launcher: Launcher, name: str) -> dict[str, float]:
    t0 = time.monotonic()
    stopped = launcher.stop(name)
    t_stop = time.monotonic()
    removed = launcher.remove(name)
    t_remove = time.monotonic()
    if classify_status(stopped.status) != "allowed" or removed.status != 204:
        return {}
    return {
        "stop": (t_stop - t0) * 1000,
        "remove": (t_remove - t_stop) * 1000,
        "teardown": (t_remove - t0) * 1000,
    }


def memory_run(
    launcher: Launcher, out_root: Path, profile: str, count: int
) -> tuple[str, list[str]]:
    specs = [make_spec(i, out_root, profile) for i in range(1, count + 1)]
    client = start_client([cdp_url(s.index) for s in specs])
    names = [container_name(s.index) for s in specs]
    try:
        if client.wait_for("waiting") is None:
            return f"memory containers={count} fail:client", []
        for spec in specs:
            created, started = launch(launcher, spec)
            if created != 201 or started != 204:
                return f"memory containers={count} fail:launch", []
        if client.wait_for(f"rendered {count - 1}", 180.0) is None:
            return f"memory containers={count} fail:render", []
        time.sleep(3)  # let Chromium's post-load allocations settle
        stats = docker(
            "stats", "--no-stream", "--format", "{{.Name}} {{.MemUsage}}", *names
        ).stdout.splitlines()
        usage: dict[str, float | None] = {}
        for row in stats:
            name, _, mem = row.partition(" ")
            usage[name] = parse_mem_usage(mem)
        token = memory_token(count, [usage.get(n) for n in names])
        return token, names
    finally:
        client.proc.terminate()
        client.proc.wait()
        for name in names:
            if launcher.stop(name).status not in (204, 304):
                force_remove(name)
            launcher.remove(name)
            force_remove(name)


def timings(launcher: Launcher, out_root: Path, profile: str) -> int:
    samples: dict[str, list[float]] = {
        k: [] for k in ("create", "start", "to-cdp-ready", "to-first-render")
    }
    samples.update({k: [] for k in ("stop", "remove", "teardown")})
    failed = 0
    for _ in range(START_REPEATS):
        sample = cold_start_once(launcher, out_root, profile)
        if sample is None:
            failed += 1
            continue
        for key, value in sample.items():
            samples[key].append(value)
    print(f"cold-start repeats={START_REPEATS} failed={failed}", flush=True)
    for line in phase_tokens(samples):
        print(line, flush=True)
    for count in MEMORY_COUNTS:
        token, _ = memory_run(launcher, out_root, profile, count)
        print(token, flush=True)
    return 1 if failed else 0


# --- canary support ----------------------------------------------------------


def launch_one(
    launcher: Launcher, out_root: Path, profile: str, index: int, subdir: str | None
) -> int:
    created, started = launch(launcher, make_spec(index, out_root, profile, subdir))
    print(f"launch create={created} start={started} cdp_ip={control_ip(index)}")
    return 0 if (created, started) == (201, 204) else 1


def teardown_one(launcher: Launcher, index: int) -> int:
    done = teardown(launcher, container_name(index))
    print(f"teardown ms={done.get('teardown', -1):.0f}")
    force_remove(container_name(index))
    return 0 if done else 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command", choices=("attempts", "timings", "launch", "teardown")
    )
    parser.add_argument("--proxy", default="http://127.0.0.1:23750")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument(
        "--seccomp",
        type=Path,
        default=Path(__file__).with_name("chromium-seccomp.json"),
    )
    parser.add_argument("--index", type=int, default=1)
    parser.add_argument("--subdir", help="launch: mount <out>/<subdir> as /out")
    args = parser.parse_args(argv)
    launcher = Launcher(http_transport(args.proxy))
    profile = load_profile(args.seccomp)
    out_root: Path = args.out
    try:
        if args.command == "attempts":
            return attempts(launcher, out_root, profile)
        if args.command == "timings":
            return timings(launcher, out_root, profile)
        if args.command == "launch":
            return launch_one(launcher, out_root, profile, args.index, args.subdir)
        return teardown_one(launcher, args.index)
    finally:
        if args.command in ("attempts", "timings"):
            with contextlib.suppress(Exception):
                remove_labelled()


if __name__ == "__main__":
    sys.exit(main())
