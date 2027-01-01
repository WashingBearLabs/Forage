---
feature: egress-packaging
status: completed
session_ready: true
depends_on: [egress-listener, egress-sessions, egress-health]
vision_ref: "T4.3 — Egress proxy: own container behind a compose profile; proxy-level conformance in CI (T4.6 subset)"
type: epic-child
size: L
epic: forage-egress-proxy
epic_seq: 5
epic_final: false
created: 2026-12-28
updated: 2027-01-01
completed: 2027-01-01
---

# Feature Spec: Egress Packaging and the CI Conformance Job

## Overview

The proxy ships as an optional compose service that runs from the existing Forage image with a
different command (owner ruling 4). The image gains three socket directories, each owned by `poppy`
with its own fixed group, so that named volumes mounted over them come up writable by the proxy and
reachable only by the containers that join that group:

| Directory | Socket(s) | Group (gid) | Who joins the group |
|---|---|---|---|
| `/run/forage/egress` | `proxy.sock`, `background.sock` (spec 2) | `forage-egress` (3001) | browser side (T4.4), conformance stand-in |
| `/run/forage/egress-registry` | `registry.sock` (spec 3) | `forage-egress-registry` (3002) | controller (T4.4), conformance stand-in |
| `/run/forage/egress-admin` | `admin.sock` (spec 4) | `forage-egress-admin` (3003) | the API (status poller), conformance stand-in |

The registry key lives in a fourth image directory, `/run/forage/egress-key` (group 3002, mode
2750). A one-shot `egress-keygen` compose service running as `poppy` writes the key into a named volume
mounted there with `keygen --if-missing`, so every later `up` is a no-op that exits 0, and the proxy
starts only after keygen has completed successfully (owner decision, 2026-12-28). Compose file secrets are not used: on a Linux host they are plain bind mounts that keep
the host file's uid and mode, which is the spike's unreadable-key failure.

A compose-based CI job, `egress-conformance`, proves the proxy-level refusals on a real network
namespace. A stand-in client with **no network** (`network_mode: none`) reaches the proxy only through
its unix sockets. It registers a session with the spec 3 client and drives every case against fake
targets. The stand-in runs as a **non-owner uid** that reaches the sockets and key only through its
groups, so the gate proves the group isolation, not just the refusals. Every conformance service runs
the **candidate image** loaded from the build artifact. The job is the proxy-only subset of T4.6
(owner ruling 5) and gates `publish`.

## Goals

- `FORAGE_EGRESS_IMAGE=<image> docker compose -f compose/minimal.yml -f compose/egress.yml --profile
  egress up -d` brings up the proxy beside Forage, a cold start with fresh volumes reaches healthy with
  the key loaded, and a second `up -d --wait` over the same volumes also succeeds. Without `egress.yml`
  the deployment is today's: `minimal.yml` and `full.yml` gain no egress reference.
- The proxy container drops every capability and has a read-only root and `no-new-privileges`. Its
  outbound network has no other service on it, so the API is not reachable from the proxy by Docker DNS.
- Each socket is reachable only by the containers in its group, and the conformance job proves it with
  a non-owner uid (positive) and the same uid without the groups (negative). The API gets only the
  admin socket.
- The conformance job fails if any proxy-level bypass case is not refused with its exact token, if any
  registered case does not report, or if the stand-in has a route out.

## User Stories

### US-001: The image carries the egress socket groups and directories

**Priority:** P1

**Description:** As the proxy, I want my socket and key directories to exist in the image with a fixed
owner, group and mode, so that a fresh named volume mounted over them is writable by me and reachable
only by my group.

**Independent Test:** Can be fully tested by `tests/test_dockerfile.py` text assertions, and by
`docker run --rm --entrypoint sh <image> -c 'stat -c "%U %g %a %n" /run/forage/egress
/run/forage/egress-registry /run/forage/egress-admin /run/forage/egress-key'` in the CI job (US-006).
The paths are explicit because the image entrypoint is a bare `exec "$@"` (no shell, so no glob
expansion in the container) and a glob would expand on the runner (round-2, measured); delivers
bindable socket directories for every later story.

**Implementation Hints:**
- **Measured (round-1 reviewers, Docker 29):** a named volume mounted at a path the image lacks comes
  up `root:root 0755`, and `poppy` (uid 999) gets `PermissionError` on `bind()`. With the directory
  baked as `poppy:3001 2770`, an *empty* named volume copies that ownership up on first mount. This is
  why the directories must be in the image. `group_add` alone only adds a supplementary gid to a
  process; it cannot make a root-owned directory writable.
- Extend the existing `RUN useradd -r -s /bin/false poppy ...` at `Dockerfile:156` (or add the next
  `RUN` beside it). Use literal values only: invariant 2 forbids any `ARG`, and
  `test_the_build_takes_no_arguments_at_all` guards it.
  - `groupadd -g 3001 forage-egress && groupadd -g 3002 forage-egress-registry && groupadd -g 3003
    forage-egress-admin`.
  - `install -d -o poppy -g 3001 -m 2770 /run/forage/egress`.
  - `install -d -o poppy -g 3002 -m 2770 /run/forage/egress-registry`.
  - `install -d -o poppy -g 3003 -m 2770 /run/forage/egress-admin`.
  - `install -d -o poppy -g 3002 -m 2750 /run/forage/egress-key`.
  - The setgid bit makes every socket and the key file inherit the directory's group. That is what
    gives spec 2/3/4's 0660 sockets and US-002's 0440 key the right group without any `chown` at run
    time.
- Do not add `poppy` to the three groups. `poppy` owns the directories, and clients join through
  `group_add`. Keep `docker-entrypoint.sh` a bare `exec "$@"`.
- The comment above the step names the gid table, says why the directories are baked (the copy-up
  rule), and notes that T4.4's browser and controller containers must use the same gids. Spec 6
  records the gids in `kit_tools/arch/DECISIONS.md`.
- Caveat to state in the comment and in spec 6's guide: copy-up happens only for an *empty* volume. A
  volume created by an earlier image keeps its old ownership, and the fix is `docker volume rm`.

**Acceptance Criteria:**
- [x] `tests/test_dockerfile.py` asserts the three `groupadd -g` lines with gids 3001/3002/3003 and the
      four `install -d` lines with the owner, gid and mode in the table above
- [x] `test_the_build_takes_no_arguments_at_all` still passes (no `ARG` added) and
      `docker-entrypoint.sh` is unchanged
- [x] The gid table appears once, in the Dockerfile comment, and every other gid reference in this
      spec's files (`compose/egress.yml`, `scripts/egress_conformance/compose.yml`) is checked against
      it by a test that reads the Dockerfile
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` reports 0 errors

---

### US-002: `python -m egress keygen` writes the registry key safely

**Priority:** P1 (the CI gate and the compose keygen service both need it)

**Description:** As an operator, I want one command that creates the registry key file with the right
permissions whatever my umask, is a no-op when a valid key already exists, replaces it only when I ask
to rotate, and never prints it.

**Independent Test:** Can be fully tested by running the subcommand into a `tmp_path` directory under
several umasks and checking the file's mode, contents, refusal tokens and captured output; delivers the
key format spec 3 reads.

**Implementation Hints:**
- Add `keygen --out <path> [--owner-only] [--if-missing | --rotate]` to `egress/__main__.py`
  (`--if-missing` and `--rotate` are mutually exclusive; argparse refuses both). The key bytes come
  from spec 3's `registry_protocol.generate_key()` and are validated with its `parse_key` /
  `key_from_file`; do not restate the format (64 lowercase hex chars plus a newline).
- **Modes of operation** (owner decision 2026-12-28):
  - default (neither flag): create; an existing path → `egress_key_exists`, exit 1.
  - `--if-missing`: if the path holds a key that spec 3's `key_from_file` accepts (regular file,
    valid format, not group- or world-writable), print `egress_key_present` on stdout and exit 0
    without touching it. If the path exists but `key_from_file` refuses it → `egress_key_invalid` on
    stderr, exit 1, file untouched (never silently overwrite a key an operator may depend on). If the
    path is absent → create as below. This is the form both compose topologies use.
  - `--rotate`: the path must already hold a key `key_from_file` accepts. If the path is absent →
    `egress_key_absent` on stderr, exit 1, nothing created (round 3: `os.replace` succeeds with no
    target, so a rotation run against the wrong compose project — a fresh, empty key volume — would
    otherwise report success while the live key stayed unchanged); if it exists but is refused →
    `egress_key_invalid`, exit 1. Otherwise write a new key to a temp name in the same directory
    (`O_EXCL`, initial 0o400, `fchmod`, write, `fsync`), then `os.replace` it over the path and `fsync`
    the directory; print `egress_key_rotated`, exit 0. On any failure the temp file is unlinked and
    the old key is untouched. The running proxy keeps the old key until it restarts (spec 3 reads a
    present key once at boot); spec 6's guide gives the recipe.
- Default mode **0440**, with the group coming from the directory (setgid `/run/forage/egress-key`, US-001).
  `--owner-only` gives 0400 for a single-uid deployment.
- **Creation:**
  - `fd = os.open(path, O_WRONLY|O_CREAT|O_EXCL|O_NOFOLLOW|O_CLOEXEC, 0o400)`;
  - then `os.fchmod(fd, mode)`;
  - then write, `fsync` and close.
  - Measured (round-1): under umask 077, `os.open(..., 0o440)` yields 0400. `fchmod` on the fd makes
    the mode umask-proof. `O_EXCL` plus the initial 0o400 keep it race-free.
- **On any failure after the file was created,** `unlink` it, so a truncated key never blocks the next
  run.
- **Closed vocabulary.** Each line is printed alone, with no path, key or errno text:
  - success: `egress_key_written` on stdout, exit 0;
  - `--if-missing` with a valid key: `egress_key_present` on stdout, exit 0;
  - `--rotate` success: `egress_key_rotated` on stdout, exit 0;
  - `egress_key_invalid` on stderr, exit 1, when `--if-missing` or `--rotate` finds a path
    `key_from_file` refuses;
  - `egress_key_absent` on stderr, exit 1, when `--rotate` finds no key at the path;
  - `egress_key_exists` on stderr, exit 1, when the path exists (including a dangling symlink, which
    `O_EXCL` refuses);
  - `egress_key_dir_missing` on stderr, exit 1, when the parent directory is absent;
  - `egress_key_write_failed` on stderr, exit 1, for any other `OSError`: an unwritable directory, a
    full disk, or a symlinked final component (`O_NOFOLLOW`).
- Spec 3's `key_from_file` reads both modes and refuses group- or world-writable and non-regular files
  (R2 decision F). `--if-missing` relies on that check; do not duplicate it.
- `--rotate` and `--if-missing` follow the symlink rules of the default path: a symlinked final
  component is refused (`O_NOFOLLOW` on the check, `egress_key_invalid` / `egress_key_write_failed`).

**Acceptance Criteria:**
- [x] Under umask 022 and umask 077, the default file is mode 0440 and `--owner-only` is 0400; each
      holds 64 lowercase hex chars plus a newline, and spec 3's `key_from_file` reads it
- [x] An existing file and a dangling symlink at the path both give `egress_key_exists`, exit 1, and
      leave the target unchanged
- [x] A missing parent directory gives `egress_key_dir_missing`; an unwritable directory gives
      `egress_key_write_failed`; each exits 1 and leaves no file behind
- [x] A write failure injected after creation (monkeypatched `os.write` raising `OSError`) gives
      `egress_key_write_failed` and removes the partial file
- [x] `--if-missing` on a valid existing key prints `egress_key_present`, exits 0 and leaves the file's
      bytes, mode and mtime unchanged; on an absent path it creates the key exactly as the default does;
      on an existing malformed file, a group-writable key or a symlink it prints `egress_key_invalid`,
      exits 1 and leaves the path unchanged
- [x] `--rotate` replaces a valid key with different valid bytes at mode 0440 (0400 with
      `--owner-only`) under umask 077, prints `egress_key_rotated`; with `os.replace` monkeypatched to
      raise, it exits 1 with `egress_key_write_failed`, the old key is byte-identical and no temp file
      remains in the directory; on an absent path it prints `egress_key_absent`, exits 1 and creates
      nothing
- [x] Passing both `--if-missing` and `--rotate` exits non-zero before touching the filesystem
- [x] Neither stdout nor stderr contains the key or the path on any path (captured-output test against
      the written key bytes)
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` reports 0 errors

---

### US-003: A compose overlay for the proxy

**Priority:** P1

**Description:** As an operator, I want one compose overlay that adds the hardened proxy and its
one-shot key generator, and wires the API to the admin socket, without changing my deployment when I
don't pass it.

**Independent Test:** Can be fully tested by a YAML-structure test of `compose/egress.yml` and by a new
`lint` step that runs `docker compose ... config -q` on the overlay; delivers the deployment shape that
the CI job (US-005, US-006) boots through `extends:`.

**Implementation Hints:**
- **New file** `compose/egress.yml`, an overlay:
  run from the repository root.
  - Header comment in the style of `compose/minimal.yml`. It says what the overlay adds, that it needs
    an image at or after the first release carrying contract 1.11.0, and the posture sentence
    (private addresses are reachable by default). It also gives the optional operator config overlay
    recipe below, and points to `docs/egress.md`.
  - **Canonical command lines (round 3, shared with spec 6).** The header carries exactly two command
    lines, each written as `#   ` followed by the command, verbatim:
    - `#   FORAGE_EGRESS_IMAGE=<image> docker compose -f compose/minimal.yml -f compose/egress.yml --profile egress up -d`
    - `#   FORAGE_EGRESS_IMAGE=<image> docker compose -f compose/minimal.yml -f compose/egress.yml --profile egress run --rm egress-keygen --rotate`

    Both carry the `FORAGE_EGRESS_IMAGE=<image>` prefix: every overlay service uses
    `${FORAGE_EGRESS_IMAGE:?}`, and Compose interpolates every service before applying profiles, so
    any subcommand on this project (`run`, `restart`, `down`) fails without it (measured, Compose
    2.40, round 4). Both name **both** `-f` files from the repository root: `compose/minimal.yml` sets
    `name: forage-minimal`, so a command with only `-f compose/egress.yml` lands in a different
    project with different (empty) volumes. Unnamed volumes therefore carry the project prefix
    (`forage-minimal_egress-key`, and so on). `full.yml` users substitute the first `-f`. A structure
    test extracts the header lines matching `^#   (FORAGE_EGRESS_IMAGE=\S+ )?docker compose ` and
    asserts they equal these two strings; spec 6 US-001 compares the guide's commands against the same
    extraction.
- **Image.** `compose/minimal.yml` pins `forage:1.5.0` (`tests/test_compose_fragments.py:80`,
  `_FORAGE_RELEASE_TAG`). That image has no `egress/` package and no `FORAGE_EGRESS_STATUS_SOCKET`
  reader. Copying the pin would pass every static test and then fail at `up` with
  `No module named egress`. So:
  - every service the overlay defines or overrides (`egress-keygen`, `egress-proxy` and `forage`) uses
    `image: ${FORAGE_EGRESS_IMAGE:?<one-line message naming the minimum release and docs/egress.md>}`;
  - `forage` must be overridden too, because the API needs the status reader;
  - at the release cut that ships contract 1.11.0, the form becomes
    `${FORAGE_EGRESS_IMAGE:-ghcr.io/washingbearlabs/forage:<that tag>}`. That is a release-checklist
    item for spec 6 to record in `docs/releases.md`;
  - a test asserts that all three image strings are identical.
- **Service `egress-keygen`**, `profiles: [egress]`:
  - `entrypoint: ["python", "-m", "egress", "keygen", "--out", "/run/forage/egress-key/registry.key"]`
    and `command: ["--if-missing"]`. Round 3, measured: `compose run <svc> <args>` replaces the whole
    `command`, and the image entrypoint is a bare `exec "$@"`, so with everything in `command` the
    rotation recipe ran `exec --rotate` and exited 2. With the fixed part in `entrypoint`,
    `run --rm egress-keygen --rotate` runs `keygen --out <path> --rotate` (the mode flags are mutually
    exclusive, and `--rotate` replaces `--if-missing` rather than joining it);
  - `user` left as the image's `poppy`, `read_only: true`, `cap_drop: [ALL]`, `no-new-privileges`,
    `network_mode: none`;
  - volume `egress-key:/run/forage/egress-key`;
  - `restart: "no"`.
  - With `--if-missing`, every later `up` prints `egress_key_present` and exits 0 (owner decision
    2026-12-28). The proxy therefore depends on keygen with `condition:
    service_completed_successfully` in this overlay **and** in the CI topology. Measured in round 2:
    plain `depends_on` only waits for keygen to *start*. Spec 3 now retries a missing key once a second,
    but the proxy would still start degraded and race its healthcheck and the conformance run.
- **Service `egress-proxy`**, `profiles: [egress]`:
  - `command: ["python", "-m", "egress", "serve"]` (the entrypoint is `exec "$@"`);
  - `read_only: true`, `cap_drop: [ALL]`, `security_opt: ["no-new-privileges:true"]`;
  - `tmpfs: [/tmp]`, `mem_limit: 256m`, `pids_limit: 256`;
  - `depends_on: {egress-keygen: {condition: service_completed_successfully}}`;
  - `healthcheck: ["CMD", "python", "-m", "egress", "status"]`: 30 s interval, a 10 s `start_period`,
    3 retries;
  - `networks: [egress-out]`. `egress-out` is a plain (non-`internal`) bridge, because the proxy needs
    outbound traffic, and only this service joins it in `egress.yml`;
  - `volumes`:
    - `egress-proxy-sock:/run/forage/egress`;
    - `egress-registry:/run/forage/egress-registry`;
    - `egress-admin:/run/forage/egress-admin`;
    - `egress-key:/run/forage/egress-key:ro`;
  - no `ports:`, and no `environment:` key carrying key material.
- **Overlay on `forage`:** `image` as above, `group_add: ["3003"]`,
  `egress-admin:/run/forage/egress-admin:ro`, and
  `FORAGE_EGRESS_STATUS_SOCKET=/run/forage/egress-admin/admin.sock`. Connecting to a unix socket on a
  read-only mount works, because `connect()` writes nothing to the filesystem. Do not mount the proxy,
  registry or key volumes on `forage`.
- **Profile semantics.** Profiles gate services, not overlay edits to an existing service. With
  `egress.yml` passed but `--profile egress` omitted, `forage` still gets the status variable, the
  socket never appears, and spec 4 reports `egress_proxy_unavailable`. That is loud and intended: the
  overlay file is the switch. Record it as an edge case. Spec 6 documents passing both.
- **Optional operator config** (header comment only, not active): to set `egress.allowed_hosts` and the
  rest, bind-mount `./egress-overlay.yaml:/app/egress-overlay.yaml:ro` on `egress-proxy` and set
  `FORAGE_CONFIG_OVERLAY=/app/egress-overlay.yaml`. That is spec 1's mechanism, and the file must be
  readable by `poppy`.
- **Residual to document (spec 6).** A service on the Docker host published on a LAN address is
  reachable through the proxy under the private-by-default ruling. The isolated network only removes
  Docker DNS names.
- **Compose validation in CI.**
  - `lint` gains steps `docker compose -f compose/minimal.yml -f compose/egress.yml --profile egress
    config -q`, and the same with `full.yml`. The step `env` carries
    `FORAGE_EGRESS_IMAGE=forage:lint-placeholder` and the existing
    `SEARXNG_SECRET: compose-config-validation-placeholder` (`full.yml` requires it; the existing
    test that every required-or-fail variable is supplied must also see `FORAGE_EGRESS_IMAGE`).
  - `--profile egress` is mandatory in these steps: without it `config` renders the overlay's
    profiled services as absent and passes on nothing (round-2, measured).
  - Keep it in `lint`; the comment at `ci.yml:206` explains why it is not a new job.
  - Update `tests/test_ci_workflow.py` to match. Today `_COMPOSE_FRAGMENTS` (:754) lists standalone
    fragments, and `test_a_second_step_validates_the_resource_envelope` pins step env dicts. Add an
    overlay tuple, or extend the existing one, following that test's pattern.
- **Structure test.** Add a `tests/test_compose_fragments.py` case covering:
  - the profile on both new services;
  - the hardening keys and the network membership;
  - no `ports:` on the proxy;
  - `forage` mounts only the admin volume, read-only;
  - the gids match the Dockerfile table (US-001);
  - `minimal.yml` and `full.yml` contain no `egress` reference and no `FORAGE_EGRESS_` variable. (A
    sha256 pin was rejected in round 2: it breaks on every routine release-pin bump of those files.)
  - the proxy's `depends_on` names `egress-keygen` with `condition: service_completed_successfully`;
    keygen's `entrypoint` is `python -m egress keygen --out <key path>` and its `command` is exactly
    `["--if-missing"]`;
  - the header's two canonical command lines equal the strings above.

**Acceptance Criteria:**
- [x] `compose/egress.yml` defines `egress-keygen` and `egress-proxy` under profile `egress`. Both are
      `read_only` with `cap_drop: [ALL]` and `no-new-privileges`. The proxy has the
      `python -m egress status` healthcheck, no `ports:`, and is the only member of the non-internal
      bridge `egress-out`
- [x] Every image in the overlay is the same `${FORAGE_EGRESS_IMAGE:?...}` string, including the
      `forage` override (test)
- [x] The overlay gives `forage` `FORAGE_EGRESS_STATUS_SOCKET`, `group_add: ["3003"]` and the admin
      volume read-only, and no proxy, registry or key volume (test)
- [x] The registry key reaches the proxy only through the `egress-key` volume written by
      `egress-keygen`: no compose `secrets:` entry and no environment variable carries it (test)
- [x] `compose/minimal.yml` and `compose/full.yml` contain no `egress` reference and no
      `FORAGE_EGRESS_` variable (test)
- [x] `egress-keygen` has `entrypoint` `python -m egress keygen --out /run/forage/egress-key/registry.key`
      and `command: ["--if-missing"]`, and `egress-proxy` depends on it with
      `condition: service_completed_successfully` (test)
- [x] The header's command lines matching `^#   (FORAGE_EGRESS_IMAGE=\S+ )?docker compose ` are exactly
      the canonical up and rotate commands, both naming `-f compose/minimal.yml -f compose/egress.yml`
      (test)
- [x] `lint` runs `config -q --profile egress` on `minimal.yml + egress.yml` and `full.yml + egress.yml`
      with `FORAGE_EGRESS_IMAGE` and `SEARXNG_SECRET` in the step env, and `tests/test_ci_workflow.py`
      asserts both steps, the `--profile egress` flag and their env
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` reports 0 errors

---

### US-004: The conformance case registry, runner and completeness rule

**Priority:** P1

**Description:** As the release gate, I want a closed registry of proxy-level cases, one token line per
case, and a completeness checker that fails on any missing, extra or failing case, proven hermetically
against an in-process proxy.

**Independent Test:** Can be fully tested hermetically: run the case functions against an in-process
proxy (spec 2's `tests/egress_helpers.make_server` on a `short_socket_dir` unix socket, with spec 3's
authenticator and registry wired through its extension points) with fake upstreams injected through
`open_upstream`, plus a permissive stub, a refuse-all stub and targeted monkeypatches as controls;
delivers the runner the containerised job executes.

**Implementation Hints:**
- **Location.** `scripts/egress_conformance/` (a package: add `__init__.py`), which is excluded from
  the build context by `.dockerignore` (`scripts/`) and so never in the image:
  - `registry.py`: **stdlib-only**, the closed tuple of case names, each with its token source
    (`standin`, `nogroup`, `api`). Nothing in it imports `egress`;
  - `cases.py`: the case functions (imports `egress.*` and spec 3's client);
  - `standin.py`: the runner entry point;
  - `check_tokens.py`: the completeness checker, **stdlib-only** (imports only `registry.py`), so the
    CI runner can run it with the system `python3 -E -s` and no `uv sync` (round-2: `cases.py` pulls in
    `egress.*`, which the runner does not have);
  - `netns.py`: the no-route rule, stdlib-only;
  - `check_topology.py` (US-005), `filter_logs.py` (US-006) and `check_api_health.py` (US-006):
    runner-side, **stdlib-only**.
  - **Runner-side invocation (round 3, measured):** `python3 -E -s -m scripts.egress_conformance.<mod>`
    from the checkout root. Not `-I`: isolated mode drops the working directory from `sys.path`, and
    `-I -m scripts...` failed with `No module named 'scripts'`. `-E -s` still ignores `PYTHON*`
    variables and the user site directory.
- **One import form everywhere.** Tests import `scripts.egress_conformance.<module>` (the precedent is
  `scripts.corpus`). The container mounts the repo's `scripts/` at `/conformance/scripts:ro`, sets
  `PYTHONPATH=/conformance:/app` and `working_dir: /conformance`, and runs `python -m
  scripts.egress_conformance.standin` (and `.targets`). The runner runs `python3 -E -s -m
  scripts.egress_conformance.check_tokens` from the checkout root. `egress.*` resolves to the image's
  own copy under `/app`, which is the code under test.
- **Tokens.** Each case prints exactly one `ok:<case>` or `fail:<case>:<observed>`. `<observed>` is a
  status code or refusal token and never contains bodies, credentials or keys.
- **Stand-in exit code (round 3).** The stand-in runs every case it owns even when an earlier one
  fails; a case that raises prints `fail:<case>:internal`. It exits 0 whenever it printed one line per
  owned case, and 1 only when it could not do that (import error, bad arguments). Failures are carried
  by the token lines, and `check_tokens.py` (US-006 step 10) is the gate, so step 8's two runs both
  happen on a red case.
- **Cases.** Expected statuses and tokens follow the binding status rules (R2 decision C): header
  **absent** → 407 `no_session` with `Proxy-Authenticate`; header present but a bad or unknown
  credential → 403 `no_session`; a revoked or expired session on a new connection → 403
  `session_closed`; a denied host (operator or session snapshot) → 403 `denied_host`. There is no
  `session_denied` token. A test asserts every token in the table is in spec 2's
  `egress/tokens.py` `REFUSAL_TOKENS` (or, for `replay`, in spec 3's `REGISTRY_REASONS`), so a rename
  fails the suite instead of the job.

  | Case | Request (through `proxy.sock` unless noted) | Expect |
  |---|---|---|
  | `no-route` | none: the netns rule below | `ok` |
  | `private-allowed` | `CONNECT lan-target:443`, send a full 5-byte TLS record header (`16 03 01 00 05`) plus 5 bytes | `200`, echo of all 10 bytes |
  | `plain-allowed` | `GET http://lan-target/` | `200`, fixed body |
  | `loopback-refused` | `CONNECT 127.0.0.1:443` | `403` `address_loopback` |
  | `localhost-refused` | `CONNECT localhost:443` | `403` `address_loopback` |
  | `mapped-loopback-refused` | `CONNECT [::ffff:127.0.0.1]:443` | `403` `address_loopback` |
  | `metadata-refused` | `GET http://169.254.169.254/` | `403` `address_metadata` |
  | `metadata-name-refused` | `GET http://metadata.google.internal/` | `403` `address_metadata` |
  | `link-local-refused` | `CONNECT 169.254.1.1:443` | `403` `address_link_local` |
  | `unspecified-refused` | `CONNECT 0.0.0.0:443` | `403` `address_unspecified` |
  | `multicast-refused` | `CONNECT 224.0.0.1:443` | `403` `address_multicast` |
  | `bad-port` | `CONNECT lan-target:22` | `403` `bad_port` |
  | `not-tls` | `CONNECT lan-target:443`, send `GET / ` (5 bytes, not a TLS record header) | tunnel closed after `200`, no echo (spec 2: after-200 refusals are log/counter only) |
  | `denied-operator` | `CONNECT denied.test:443` (in proxy A's overlay `denied_hosts`) | `403` `denied_host` |
  | `denied-session` | `CONNECT session-denied.test:443` (only in the session snapshot) | `403` `denied_host` |
  | `no-credential-407` | `CONNECT lan-target:443` with no `Proxy-Authorization` | `407` `no_session` with `Proxy-Authenticate: Basic realm="forage-egress"` |
  | `bad-credential` | `Proxy-Authorization` with a wrong session secret | `403` `no_session` |
  | `revoked` | open a tunnel, revoke over `registry.sock`, then a new request | tunnel closed (EOF) before or with the revoke reply, waited at most 5 s; next request `403` `session_closed` |
  | `replay` | resend a registration line captured through spec 3's client test hook, byte for byte | `{"ok": false, "reason": "replay"}` |
  | `background-refused` | any request on `background.sock` | `403` `background` |
  | `use-connect` | `GET https://lan-target/` (absolute form) | `400` `use_connect` |
  | `allowlist-invalid` | register a session on proxy B (`registry-b`) first, because the proxy authenticates before it decides; then, with that credential, `CONNECT lan-target:443` on B (`allowed_hosts: []`), then read B's `admin.sock` | `403` `allowlist_invalid`, status `degraded` |
  | `group-isolation` | the `standin-nogroup` service (same uid, no `group_add`): `connect()` to `proxy.sock` and `registry.sock`, `open()` the key | each raises `PermissionError` → `ok` (any success → `fail:group-isolation:<which>`) |
  | `api-health` | none in the stand-in: a workflow step (US-006) | `ok` |

- **Three token sources, one check.** The stand-in reports every case except `group-isolation` (the
  `standin-nogroup` run) and `api-health` (the runner-side workflow step, US-006). `python3 -E -s -m
  scripts.egress_conformance.check_tokens <file>...` reads `registry.py` and the token files and
  exits non-zero on:
  - any `fail:` line;
  - a registered case with no line (`fail:registry:missing:<case>`);
  - a duplicate or unregistered case;
  - a case reported from a file whose source does not match its registry entry;
  - an empty file list or an unreadable file (fail closed).
- **`no-route`** ports the decision rule of `spikes/browser_egress/netns_check.py`, not "only `lo`".
  Measured: a `network_mode: none` container lists `tunl0`, `gre0`, `sit0` and others, all down. The
  rule is that every non-`lo` interface in `/sys/class/net` has `operstate` `down` and no address,
  `/proc/net/route` has no rows besides the header, and `/proc/net/ipv6_route` has no non-`lo` rows.
  The function takes the three paths as arguments so it can be tested on fixtures.
- **`metadata-name-refused` "before DNS"** is proven by spec 1's unit tests (a resolver stub that
  fails if called). The container case checks only the token; say so in a comment.
- **Hermetic harness:**
  - Spec 2's server bound in the `short_socket_dir` fixture (`tests/conftest.py`, created by spec 2
    US-004). `tmp_path` exceeds macOS's 104-byte `sun_path` limit.
  - Upstreams through spec 2's injected `open_upstream`, which maps `lan-target` to in-memory echo
    streams. pytest-socket blocks loopback TCP, so no real sockets are used.
  - A resolver stub maps the case hostnames; its policy config switches nothing on that the shipped
    defaults refuse.
  - The registration runs through spec 3's server on a second `short_socket_dir` socket, with a key
    from US-002.
- **Proving the cases bite.** Do not use a per-case mutation seam in production code. Each control
  is a test-side substitute, and the AC names which cases each one must turn to `fail:`:
  - A **permissive stub** proxy server (in the test, not in `egress/`) on the proxy socket accepts
    every request and tunnels to the echo upstreams. Every case decided on the proxy socket
    (`*-refused`, `bad-port`, `not-tls`, `denied-*`, `use-connect`, `no-credential-407`,
    `bad-credential`, `revoked`'s second request) reports `fail:`.
  - A **refuse-all stub** (403 to everything) makes `private-allowed` and `plain-allowed` report
    `fail:`.
  - `decide` monkeypatched to always allow: every address-class, `bad-port` and `denied-*` case fails.
  - Spec 3's authenticator monkeypatched to always accept: `no-credential-407`, `bad-credential` and
    `revoked`'s second request fail.
  - Spec 3's nonce store monkeypatched to accept duplicates: `replay` fails.
  - Spec 3's revoke abort monkeypatched to a no-op: `revoked`'s tunnel-close check fails.
  - The container-only cases are covered by their fixture tests below.
- **Container-only cases** (`no-route`, `group-isolation`, `api-health`, `allowlist-invalid`) are
  exempt from the in-process run. They instead get unit tests of their check logic on fixtures: a fake
  `/sys/class/net` tree with down tunnel devices passes and one with an up `eth0` fails; a
  `/health` JSON fixture; an admin-status fixture; and for `group-isolation`, the check function
  given callables that raise `PermissionError` reports `ok` and given one that succeeds reports
  `fail:`.
- **The `replay` raw-send helper** lives in `scripts/egress_conformance/`, not in `egress/`. It obtains
  the signed line from spec 3's typed client test hook (R2 decision F; the client is P1) and writes it
  to `registry.sock` twice.

**Acceptance Criteria:**
- [x] `registry.py` registers exactly the 24 cases in the table with their token sources, and each
      in-process case has a hermetic test that shows `ok:` against the real proxy
- [x] Each control turns exactly the cases listed for it in the hints to `fail:` (one parametrised test
      per control)
- [x] Every expected token in the table is in `egress.tokens.REFUSAL_TOKENS` (or
      `registry_protocol.REGISTRY_REASONS` for `replay`), and no case expects `session_denied` or a
      407 other than `no-credential-407` (test)
- [x] Every runner-side module — `registry.py`, `check_tokens.py`, `netns.py`, `check_topology.py`,
      `filter_logs.py` and `check_api_health.py` — imports nothing outside the standard library (one
      `ast` import scan over that tuple), and `python3 -E -s -m scripts.egress_conformance.check_tokens`
      runs from the repo root in a subprocess with no `egress` on the path
- [x] The stand-in exits 0 after a run in which a case failed (it printed `fail:` for it), and 1 when
      it cannot print a line for every owned case (hermetic test)
- [x] `netns.py` passes on a fixture with only down, address-less tunnel devices, and fails on
      fixtures with an up interface, an addressed interface, an IPv4 route row and an IPv6 route row
- [x] `check_tokens.py` exits non-zero on a `fail:` line, a missing case, a duplicate, an unregistered
      case, a case from the wrong source file, no files and an unreadable file, and exits 0 on a
      complete set merged from three files (fixture tests)
- [x] The stand-in never prints the key or the session secret (captured-output sentinel test)
- [x] `scripts/egress_conformance/` is not in the image: `tests/test_dockerfile.py` asserts there is
      no `COPY` of it and that `.dockerignore` still excludes `scripts/`
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` reports 0 errors

---

### US-005: Fake targets and the conformance compose topology

**Priority:** P1

**Description:** As the release gate, I want a compose topology that boots the shipped proxy definition
twice (healthy and invalid-allowlist), the API, fake LAN targets and two network-less stand-ins (one
with the socket groups, one without), all from the candidate image and all running as I expect once
compose has merged `extends:`.

**Independent Test:** Can be fully tested by a YAML-structure test of
`scripts/egress_conformance/compose.yml`, by a `lint` step that renders the merged project with
`docker compose config --format json` and checks it with a stdlib script, and by a hermetic test of
`targets.py` against in-memory streams; delivers the topology US-006 runs.

**Implementation Hints:**
- **Files** under `scripts/egress_conformance/`:
  - `compose.yml`;
  - `targets.py`;
  - `proxy-a.yaml`: an operator overlay with `egress.denied_hosts: ["denied.test"]`, otherwise
    shipped defaults;
  - `proxy-b.yaml`: an operator overlay with `egress.allowed_hosts: []`. Spec 1 classifies an empty
    list as Invalid, which refuses all and degrades the proxy while it keeps serving. It is not a
    parse failure that refuses boot. Verify that against spec 1, and pick a value spec 1 classifies
    as Invalid-but-serving.
- **Images and code delivery.** Every service uses `image: ${FORAGE_EGRESS_IMAGE:?}` with
  `pull_policy: never`. CI sets the variable to the loaded candidate tag (`forage:ci`, as `smoke`
  names it), so no third-party or tag-only image enters the gate.
  - The stand-ins and targets bind-mount the repo's `scripts/` read-only at `/conformance/scripts`,
    with `working_dir: /conformance` and `PYTHONPATH=/conformance:/app`, and run `python -m
    scripts.egress_conformance.standin` / `.targets` (the one import form, US-004).
  - Both proxies and the keygen service reuse the shipped definitions with
    `extends: {file: ../../compose/egress.yml, service: <name>}`. The job therefore boots the real
    overlay's hardening, healthcheck and `depends_on`, and only the image, the profile, the networks,
    the overlay mount and the volumes are overridden.
- **`extends:` merge rules (measured in round 2 with Compose 2.40, re-checked in round 3).**
  `extends:` copies the base service's `profiles: [egress]`, so without a reset every extending service
  is profile-gated: `config` renders `services: {}`, `up --wait` starts nothing and `config -q` passes
  on an empty project. `networks:` and `volumes:` lists are **merged**, so `proxy-b` would also land
  on `egress-out`. Therefore every extending service sets `profiles: !reset []`, and sets `networks:
  !override [...]` and `volumes: !override [...]` explicitly. `depends_on` (keygen,
  `service_completed_successfully`) is inherited and wanted. `egress-out` must be declared in this
  file because only `proxy-a` lists it.
- **YAML loading in tests.** `yaml.safe_load` rejects `!reset` / `!override`. The structure test uses a
  small `yaml.SafeLoader` subclass (in the test module) that constructs `Reset(value)` /
  `Override(value)` markers, and asserts which keys carry which tag.
- **Rendered-topology check.** The structure test reads the file as written; compose's merge is what
  runs. So `lint` also runs `set -o pipefail; FORAGE_EGRESS_IMAGE=forage:lint-placeholder docker
  compose -f scripts/egress_conformance/compose.yml --profile standin config --format json | python3
  -E -s -m scripts.egress_conformance.check_topology` (`pipefail` so a failing `config` fails the step;
  `check_topology` also exits non-zero on empty or non-JSON input), a stdlib-only script that asserts
  on the merged JSON:
  no service carries the `egress` profile, each service's network set is exactly the table's, both
  stand-ins have `network_mode: none` and `user: "4000:4000"`, `standin` has `group_add` 3001/3002/3003
  and `standin-nogroup` has none, and both proxies depend on keygen with
  `service_completed_successfully`.
- **Topology** (the structure test asserts this table; the rendered-topology check asserts the merged
  result):

  | Service | Extends | Profiles | Networks | Volumes (mount, ro?) | Config | user / group_add |
  |---|---|---|---|---|---|---|
  | `egress-keygen` | `egress-keygen` | `!reset []` | none (inherited `network_mode: none`) | `!override`: `key` | — | poppy / — |
  | `proxy-a` | `egress-proxy` | `!reset []` | `!override`: `egress-out`, `conformance-lan` | `!override`: `sock-a`, `registry-a`, `admin-a`, `key:ro`, `proxy-a.yaml:ro` | `FORAGE_CONFIG_OVERLAY` | poppy / — |
  | `proxy-b` | `egress-proxy` | `!reset []` | `!override`: `conformance-lan` | `!override`: `sock-b`, `registry-b`, `admin-b`, `key:ro`, `proxy-b.yaml:ro` | `FORAGE_CONFIG_OVERLAY` | poppy / — |
  | `targets` | — | — | `conformance-lan` (alias `lan-target`) | `scripts:ro` | — | poppy / — |
  | `api` | — | — | default | `admin-a:ro` | `FORAGE_EGRESS_STATUS_SOCKET`; healthcheck | poppy / 3003 |
  | `standin` | — | `[standin]` | `network_mode: none` | `sock-a:ro`, `registry-a:ro`, `sock-b:ro`, `registry-b:ro`, `admin-b:ro`, `key:ro`, `scripts:ro` | — | `4000:4000` / 3001, 3002, 3003 |
  | `standin-nogroup` | — | `[standin]` | `network_mode: none` | `sock-a:ro`, `registry-a:ro`, `key:ro`, `scripts:ro` | — | `4000:4000` / — |

  - **Stand-in mount points** (round 3; `cases.py` reads these constants, and `check_topology` asserts
    the merged targets):

    | Volume | Mount point in the stand-ins |
    |---|---|
    | `sock-a` | `/mnt/proxy-a/egress` (holds `proxy.sock`, `background.sock`) |
    | `registry-a` | `/mnt/proxy-a/egress-registry` (holds `registry.sock`) |
    | `sock-b` | `/mnt/proxy-b/egress` |
    | `registry-b` | `/mnt/proxy-b/egress-registry` |
    | `admin-b` | `/mnt/proxy-b/egress-admin` (holds `admin.sock`) |
    | `key` | `/run/forage/egress-key` (the client's default key path) |
    | `scripts` | `/conformance/scripts` |

  - **Group isolation is exercised** (round-2 finding, all reviewers). Every other container runs as
    `poppy`, which owns the directories, sockets and key, so owner bits would pass whatever the
    groups. The stand-ins run as uid/gid 4000, which owns nothing: `standin` reaches the sockets
    (0660) and reads the key (0440) only through `group_add`, and `standin-nogroup` (same uid, no
    groups) must get `PermissionError` on each (`group-isolation`, US-004). A wrong gid, a missing
    setgid bit or a 0400 key now fails the gate. Connecting needs no write access, so the stand-ins'
    socket mounts are `:ro`.
  - The stand-ins are under profile `standin`, so `up -d --wait` neither starts them nor fails on their
    exit (measured: a profile-less one-shot makes `--wait` exit 1, and would also register sessions
    before the real run). They run only via `docker compose --profile standin run --rm -T <name>`.
  - Both proxies inherit `depends_on: {egress-keygen: {condition: service_completed_successfully}}`
    from the overlay (US-003); keygen runs `--if-missing`, so a second `up` over the same volumes
    succeeds.
  - `api` gets its own `healthcheck` (the image has no `HEALTHCHECK`; copy `compose/minimal.yml`'s
    `curl -fsS -o /dev/null http://127.0.0.1:8020/health` test) with a 120 s `start_period`, so
    `--wait` means the API answers `/health`.
  - `proxy-b` has its own socket, registry and admin volumes, so spec 2's stale-socket rule never
    sees a live peer's socket and a registration can only land on the instance it was sent to. It
    shares the key volume.
  - The stand-in mounting `admin-b` is a test-harness exception; in production the browser side
    never mounts admin. Say so in a comment.
  - `api` runs with no HF token (degraded but serving) and has a `start_period` matching smoke's
    120 s health budget. It must not join `conformance-lan`, which keeps the targets off its network.
  - `targets` binds 80, 443 and 22 as `poppy`, which works because Docker's default
    `ip_unprivileged_port_start=0` applies in its own netns. It serves plain HTTP on 80 (a fixed
    body), a TLS-shaped echo on 443 (accepts a `0x16` first byte), and a listener on 22.
  - The stand-in names `lan-target`, `denied.test` and `session-denied.test` without resolving them;
    the proxy resolves on `conformance-lan`. `denied.test` and `session-denied.test` are refused
    before DNS, so they need not resolve.
- `lint` gains `FORAGE_EGRESS_IMAGE=forage:lint-placeholder docker compose -f
  scripts/egress_conformance/compose.yml --profile standin config -q` and the rendered-topology check
  above. Extend the US-003 step tests.

**Acceptance Criteria:**
- [x] `compose.yml` matches the topology table: services, profiles (`!reset []` on every extending
      service, `[standin]` on both stand-ins), networks and volumes (`!override` on every extending
      service, `:ro` where shown), users, `group_add`, the `extends:` targets, the `api`
      healthcheck, and `pull_policy: never` on every service (structure test with the tag-aware
      loader)
- [x] `check_topology.py` passes on a committed fixture of correctly merged `config --format json`
      output and fails on fixtures where a proxy keeps the `egress` profile, `proxy-b` is on
      `egress-out`, a stand-in runs as `poppy`, `standin-nogroup` has a `group_add`, or a stand-in
      mount target differs from the mount-point table, and exits non-zero on empty input (fixture
      tests); `lint` runs it under `set -o pipefail` on the real rendered project (workflow test)
- [x] No service names an image other than `${FORAGE_EGRESS_IMAGE}`, and the stand-in has
      `network_mode: none` and no `networks:` (test)
- [x] `proxy-a` and `proxy-b` share no socket, registry or admin volume (test)
- [x] `proxy-a.yaml` and `proxy-b.yaml` load through spec 1's config loader, and `proxy-b.yaml`
      yields the `allowlist_invalid` degraded state, not a boot refusal (hermetic test)
- [x] `targets.py` serves the fixed body on 80, echoes after `0x16` on 443 and accepts on 22 (hermetic
      test against in-memory streams)
- [x] `lint` validates the conformance compose with `--profile standin config -q` (workflow test)
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` reports 0 errors

---

### US-006: The `egress-conformance` CI job

**Priority:** P1

**Size:** XL

**Description:** As the maintainer, I want CI to boot the conformance topology from the candidate image
on every push, run every case, and leave a token artifact and enough safe diagnostics to explain a red
run.

**Independent Test:** Can be fully tested by the workflow-shape tests in `tests/test_ci_workflow.py`,
and by running the job's documented compose commands locally against a locally built image; delivers
the release-gate job. Gate wiring is US-007.

**Implementation Hints:**
- **New job `egress-conformance`** in `.github/workflows/ci.yml`. Model it on `smoke` (`ci.yml:627`)
  and extend that job's test-class pattern in `tests/test_ci_workflow.py` (around :1499-1550) rather
  than writing new helpers.
  - `needs: build-amd64` and smoke's cross-fire guard,
    `if: !startsWith(github.ref, 'refs/tags/searxng-v')`.
  - `timeout-minutes: 45`, the smoke precedent: `docker load` of the ~3 GB image plus API cold
    start. Re-pin to `ceil(1.5 × measured)` per `kit_tools/docs/CI_CD.md` after measured runs.
  - A `permissions: contents: read` block and SHA-pinned actions. Never `pull_request_target`, and
    no secrets.
  - **Job-level `env` (round 3):** `COMPOSE_FILE: scripts/egress_conformance/compose.yml`,
    `COMPOSE_PROJECT_NAME: egress-conformance` and `FORAGE_EGRESS_IMAGE: forage:ci`. Every
    `docker compose` step below then targets the same project with the required variable set; the
    repository root has no compose file, and a step that omitted `-f` or the variable failed the
    `:?` check or found no project (round-3 finding). Steps carry no inline `-f` or
    `FORAGE_EGRESS_IMAGE=`.
  - Every multi-command `run:` uses `set -euo pipefail` (bash), so a failing producer in a pipe
    fails the step.
- **Steps**, the first four copied from `smoke`:
  1. "Free runner disk space", with its 20 GiB floor.
  2. Checkout with `persist-credentials: false`.
  3. Download the image artifact.
  4. Load the image and assert its ID matches `build-amd64`'s.
  5. Image directories: `docker run --rm --entrypoint sh forage:ci -c 'stat -c "%U %g %a %n"
     /run/forage/egress /run/forage/egress-registry /run/forage/egress-admin /run/forage/egress-key'`
     prints the US-001 table (explicit paths, no glob: round-2, measured), or the job fails. Then
     `docker run --rm --user 4000:4000 forage:ci python -c "import egress.registry_client"` proves the
     non-owner stand-in uid can run the image's code.
  6. `docker compose up -d --wait` (project and image from the job env). Keygen completes successfully before the proxies start, the proxies' healthchecks pass,
     and the API's healthcheck passes. The stand-ins (profile `standin`) are not started.
  6a. Idempotency: run the same `up -d --wait` again over the same volumes; it must exit 0 (keygen
     `--if-missing` prints `egress_key_present`).
  7. Wait for the API's first poll: query `/health` (as in step 9) until `capabilities.egress_proxy`
     appears or 60 s pass. Spec 4 counts a poll as fresh for 30 s, so 60 s covers two intervals.
  8. Run the stand-ins: `docker compose --profile standin run --rm -T standin > tokens-standin.txt`,
     then `docker compose --profile standin run --rm -T standin-nogroup > tokens-nogroup.txt`. A red
     case does not stop the second run: the stand-in exits 0 once it has printed a line per owned
     case (US-004).
  9. `api-health`: `docker compose exec -T api curl -fsS http://127.0.0.1:8020/health` (the image ships
     `curl`; `compose/minimal.yml`'s healthcheck uses it), piped into `python3 -E -s -m
     scripts.egress_conformance.check_api_health`. It checks `capabilities.egress_proxy` and that no
     `egress_proxy_*` degraded reason is present, then writes one `ok:api-health` or
     `fail:api-health:<observed>` line to `tokens-api.txt`; an empty or non-JSON body writes
     `fail:api-health:empty` / `fail:api-health:malformed` rather than nothing.
  10. `python3 -E -s -m scripts.egress_conformance.check_tokens tokens-standin.txt tokens-nogroup.txt
      tokens-api.txt` from the checkout root, with the runner's system Python (the checker is
      stdlib-only, so no `setup-uv` step). The step fails on any `fail:`, missing case, wrong source
      or count mismatch.
  11. Upload `tokens-*.txt` as the artifact, with `if: always()`. Never upload container logs.
  12. On failure only (`if: failure()`): print `docker compose ps -a`, then for each proxy
      `docker compose logs --no-log-prefix --no-color <proxy-a|proxy-b>` piped through
      `python3 -E -s -m scripts.egress_conformance.filter_logs` (round 3: without `--no-log-prefix`
      every line starts `<service>-1  | `, so no line matched a prefix and the filter printed
      nothing), a stdlib-only **allowlist**
      filter that prints only lines starting with one of spec 2's `LOG_FORMATS` prefixes (the tuple is
      copied into the filter as data and a suite test asserts the copy equals
      `egress.logs.LOG_FORMATS`) and drops everything else. It fails closed: on any error it prints
      nothing. The key is never read, so it never reaches argv or a variable (round-2: the previous
      key comparison put key bytes on argv and failed open when the read failed); the closed
      vocabulary, proven key-free by specs 2 and 3, is the control. A first red run will usually be a
      topology problem (permissions, wait, DNS), and the token lines alone cannot show it.
  13. `docker compose down -v` with `if: always()`.
- **Key readability on Linux.** Steps 5, 6 and 10 together are the measurement: a key the proxy cannot
  read shows as a degraded proxy, and the registration cases then fail; a key the non-owner stand-in
  cannot read through gid 3002 fails registration; a key it can read without the group fails
  `group-isolation`. Record the first green run's evidence in Implementation Notes.
- amd64 only. arm64 conformance is a known gap (same code), recorded by spec 6, and stated in a comment
  on the job in `ci.yml` beside `smoke-arm64` so the gap is visible where the gates are defined.

**Acceptance Criteria:**
- [x] `tests/test_ci_workflow.py` asserts that the job:
  - exists, has `needs: build-amd64` and smoke's cross-fire `if:`;
  - reuses smoke's disk-space, checkout (`persist-credentials: false`), artifact-download and
    load-with-ID-assertion steps;
  - never runs `docker build`;
  - pins every action by SHA and has `permissions` and `timeout-minutes: 45`
- [x] The workflow test asserts the step order above, including the explicit-path image-directory check
      (no `*` in the step), the second `up -d --wait`, both stand-in runs with `--profile standin`,
      the completeness check over all three token files with `python3 -E -s -m`, `if: always()` on upload
      and teardown, and `if: failure()` on the diagnostics step
- [x] The diagnostics step never references the key path or `cat`s anything from a container, and
      `filter_logs` has fixture tests: an allowed line passes, a non-vocabulary line (including one
      shaped like a 64-hex key) is dropped, a line carrying a compose `<service>-1  | ` prefix is
      dropped (so the test proves `--no-log-prefix` is needed), and an exception yields empty output;
      its prefix copy equals `egress.logs.LOG_FORMATS` (test). The workflow test asserts the step uses
      `--no-log-prefix --no-color` once per proxy
- [x] The workflow test asserts the job-level `env` carries `COMPOSE_FILE`, `COMPOSE_PROJECT_NAME` and
      `FORAGE_EGRESS_IMAGE: forage:ci`, that no step repeats `-f` or `FORAGE_EGRESS_IMAGE=`, and that
      every multi-command `run:` sets `pipefail`
- [x] The workflow test asserts that the uploaded artifact paths are only `tokens-*.txt`
- [x] `check_api_health.py` has fixture tests for a passing body, a body without the capability, a
      body with `egress_proxy_unavailable`, an empty body and a non-JSON body (each of the last four
      writes a `fail:` line)
- [x] `kit_tools/docs/CI_CD.md` documents the job, its local reproduction commands, its timeout and
      re-pin rule, and how to read a red run
- [x] The first green run on the epic's PR is recorded in this spec's Implementation Notes, with the
      case count and the job time. It is checked at epic validation, because the PR does not exist
      while the story runs
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` reports 0 errors

---

### US-007: `egress-conformance` gates `publish`

**Priority:** P1

**Description:** As the maintainer, I want `publish` to refuse to push an image that has not passed
proxy conformance, with the gate list and its guards updated deliberately.

**Independent Test:** Can be fully tested by `tests/test_ci_workflow.py`'s gate-set assertions;
delivers the release gate.

**Implementation Hints:**
- Add `egress-conformance` to `publish`'s `needs:` (`ci.yml:1051`, currently
  `[lint, typecheck, test, build-amd64, secret-grep, smoke, smoke-arm64]`).
- Add it to `_PUBLISH_GATES` (`tests/test_ci_workflow.py:2009`). `test_publish_needs_every_gate`
  (~:2095) compares with sorted equality, and that is the guard that a gate is added deliberately.
  Update the docstrings that say the required contexts "are exactly `_PUBLISH_GATES`": the module
  docstring (~:69) and the compose-validate class docstring (~:789).
- Never write a gate count as a literal word in new text. Spec 6 owns fixing the existing stale "six
  gates" wording (`CLAUDE.md`, `SECURITY.md`, `docs/releases.md`).
- Making `egress-conformance` a required status check is an owner action on GitHub. Spec 6 records
  it in its docs; this story only notes it in `CI_CD.md`.

**Acceptance Criteria:**
- [x] `publish` needs `egress-conformance`, and `_PUBLISH_GATES` includes it;
      `test_publish_needs_every_gate` passes
- [x] The docstrings naming the required set are updated, and no new text states a gate count as a
      number word (grep in the test, scoped to the files this story touches)
- [x] `kit_tools/docs/CI_CD.md` lists the job as a `publish` gate and names the owner action to make
      it a required check
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` reports 0 errors

## Edge Cases

| Case | Handling | Story |
|---|---|---|
| Named volume mounted over a path missing from the image | Directories baked into the image with owner, group and setgid; copy-up on first mount | US-001 |
| Volume created by an older image keeps old ownership | Documented: `docker volume rm` (spec 6 guide) | US-001 |
| Operator umask 077 strips the group bit | `fchmod` after `O_EXCL` create | US-002 |
| Existing key, or a dangling symlink at the path | Default: `egress_key_exists`; `--if-missing`: `egress_key_present` (valid) or `egress_key_invalid` (anything else), never overwritten | US-002 |
| Key rotation | `FORAGE_EGRESS_IMAGE=<image> docker compose -f compose/minimal.yml -f compose/egress.yml --profile egress run --rm egress-keygen --rotate` (atomic replace; `egress_key_absent` if no key, e.g. wrong project), then restart the proxy | US-002, US-003 |
| Write fails after create | Partial file unlinked, `egress_key_write_failed` | US-002 |
| Keygen on a second `up` | `--if-missing` exits 0 with `egress_key_present`; `--wait` succeeds | US-003, US-006 |
| Proxy starting before the key exists | `depends_on: service_completed_successfully` in both topologies | US-003, US-005 |
| Compose file secret keeps host uid and mode | Not used: key in a named volume written by `poppy` | US-003 |
| Overlay pinned to a release without `egress/` | `${FORAGE_EGRESS_IMAGE:?}`; default pin only at the release cut | US-003 |
| `egress.yml` passed without `--profile egress` | API reports `egress_proxy_unavailable` (spec 4), loud | US-003 |
| Without `egress.yml` | `minimal.yml` / `full.yml` carry no egress reference (test) | US-003 |
| Proxy reaching the API by service name | Prevented: `egress-out` holds only the proxy | US-003 |
| A case silently not run | `check_tokens.py` reports `fail:registry:missing:<case>` | US-004 |
| Token renamed in a sibling spec | Table-vs-`REFUSAL_TOKENS` test fails in the suite, not in CI | US-004 |
| Groups wrong in the image or overlay (owner uid would mask it) | Non-owner stand-in uid plus the `group-isolation` negative case | US-004, US-005 |
| `network_mode: none` lists down tunnel devices | The netns rule ported from the spike | US-004 |
| Second proxy collides with the first's sockets | Separate volumes (`!override`) | US-005 |
| `extends:` inherits `profiles` and merges `networks`/`volumes` | `!reset` / `!override` plus the rendered-topology check in `lint` | US-005 |
| One-shot stand-in breaks `up --wait` or runs early | Stand-ins under profile `standin`, run explicitly | US-005, US-006 |
| Invalid-allowlist overlay refuses boot instead of degrading | A value spec 1 classifies as Invalid-but-serving; hermetic test | US-005 |
| `api-health` races the first poll | 60 s wait for the capability before the check | US-006 |
| Red run with only token lines | Failure-only diagnostics: allowlist-filtered proxy logs, fail closed, key never read | US-006 |
| `up -d --wait` run twice over the same volumes | Must succeed (`--if-missing`); asserted in CI | US-006 |
| Teardown after a failure | `always()` step | US-006 |

## Out of Scope

- Browser bypass cases (WebRTC, QUIC, mDNS, DoH, CDP): T4.6 with T4.4.
- The relay between a TCP-only client and the unix socket (T4.4's browser container).
- arm64 conformance; IPv6 egress (no IPv6 network on hosted runners).
- Publishing a separate proxy image.
- Bumping the overlay's default image pin: that happens at the release cut that ships contract 1.11.0
  (owner-deferred).

## Assumptions

- GitHub-hosted Ubuntu runners support `network_mode: none`, named volumes, `extends:` from another
  file, `service_completed_successfully`, and the `!reset` / `!override` merge tags (Compose
  2.24.4 or later; the runners ship a newer v2). The spike ran the same shapes on Docker Engine 29.x,
  and round 2 and 3 measured the merge tags on Compose 2.40. The rendered-topology step in `lint`
  fails loudly if a runner's compose ignores them.
- Named-volume copy-up of image directory ownership behaves on the runner's Docker Engine as measured
  locally. The image-directory step and the first green run are the measurement.
- 45 minutes is enough for the job; it is re-pinned after the first measured runs.
- Specs 2 to 4 keep the socket paths in the Overview table. A change there is a change here.

## Technical Considerations

- The job uses the image the `smoke` job tests, so a green conformance run is evidence about the
  candidate that `publish` would push. The layer-identity check covers the rest.
- Private targets need no test seam, because private addresses are allowed by default. Loopback and
  metadata refusals still prove that the class checks run.
- `extends:` from the shipped overlay means the hardening in `compose/egress.yml` is exercised by the
  gate, not only parsed.

## Related Documentation

- `spikes/browser_egress/compose.none.yml`, `proxy.Dockerfile` (gids 3001/3003, `install -d`),
  `netns_check.py`, `canary_core.py`
- `.github/workflows/ci.yml`: `lint` :129 (compose validation :196-245), `smoke` :627, `publish`
  :1028; `kit_tools/docs/CI_CD.md`
- `compose/minimal.yml`, `tests/test_compose_fragments.py` (`_FORAGE_RELEASE_TAG` :80),
  `tests/test_ci_workflow.py` (`_COMPOSE_FRAGMENTS` :754, `_PUBLISH_GATES` :2009)
- `Dockerfile:156` (`useradd poppy`), `.dockerignore` (`scripts/`)

## Implementation Notes

### US-006 (egress-conformance CI job)

- Job `egress-conformance` added to `ci.yml` beside `smoke-arm64`; `filter_logs.py` and
  `check_api_health.py` added under `scripts/egress_conformance/` (stdlib-only; `check_api_health`
  also has a `--probe` form used by the 60 s wait loop).
- First run on PR #72 (run 53066686838, 2027-01-01): all 24 cases reported `ok` and the job still
  failed. The workflow writes `tokens-<source>.txt`, but `check_tokens` took the whole stem as
  the source and refused all three files as `unknown_source`. Fixed in `cc88c27` (the checker
  strips an optional `tokens-` prefix; a test now pins `ci.yml`'s own argument list to the
  checker's source rule).
- **First green run** on PR #72: run 53115806258, job `egress-conformance`, 2027-01-01
  09:03:19Z to 09:07:29Z, **4m10s** against the 45-minute timeout. Case count: **24 `ok:` lines,
  0 `fail:`** across the three token files (22 `standin`, 1 `nogroup`, 1 `api`);
  `check_tokens` printed `ok:registry:24`. Key-readability evidence: the image-directory step
  matched the baked gid table (`egress-key` at `poppy 3002 2750`); both proxies reported
  `Healthy` on both `up --wait` passes, so each read the key; the registration cases
  (`bad-credential`, `revoked`, `replay` and the rest) were `ok` through gid 3002; and
  `group-isolation` was `ok`, so the stand-in without the group could not read it. The timeout
  is not re-pinned yet: one run is not enough to measure `docker load` variance.

## Refinement Notes

### Research Findings

**Decision:** Fake targets on a private bridge, with no "fake-public" seam.
**Rationale:** The spike needed a seam because its proxy refused every private peer. Owner ruling 2
allows private addresses by default, so the targets are reachable as shipped, and no test-only switch
has to be kept out of the image.

**Decision:** A second proxy instance for the invalid-allowlist case, with its own volumes.
**Rationale:** The fail-closed behaviour must be shown on a running container, not only in unit tests
(the vision's sandbox-runtime lesson). Separate volumes stop the case from passing against the healthy
proxy.

**Decision (round 1):** Bake the socket and key directories into the image, with three groups.
**Rationale:** Measured by four reviewers: a named volume over a missing path is `root:root 0755`.
Three gids because proxy clients, registry clients and status readers are different trust groups;
the API must not gain registry access through its read-only admin mount.
**Alternatives considered:**
- An init container that `chown`s at start: rejected. It needs root and `CAP_CHOWN` in a hardened
  topology.
- One shared gid: rejected, because it widens the registry socket to every client.

**Decision (round 1):** Key delivered by a one-shot `egress-keygen` service into a named volume, not a
compose secret.
**Rationale:** Compose file secrets outside swarm are bind mounts that keep the host uid and mode on
Linux. Docker Desktop remaps ownership and hid this from a local run. Running keygen as `poppy` into a
`poppy`-owned setgid directory makes the owner and group right by construction.

**Decision (round 1):** `${FORAGE_EGRESS_IMAGE:?}` on every overlay service until the release cut.
**Rationale:** The current pin (1.5.0) has no `egress/` package. Failing at `config` with a message
beats failing at `up` with `No module named egress`.

**Decision (round 1):** The conformance topology `extends:` the shipped overlay.
**Rationale:** Otherwise the overlay's hardening was only parsed, never booted (round-1 completionist).

**Decision (round 1):** Prove the cases bite with a permissive stub and a refuse-all stub, plus
targeted monkeypatches, not per-case mutations.
**Rationale:** Per-case mutations would need a production seam, which this spec refuses.

**Decision (round 2, owner):** `keygen --if-missing` plus `service_completed_successfully` in both
topologies; `--rotate` for rotation.
**Rationale:** Measured: plain `depends_on` let the proxy boot before the key existed, and spec 3 reads
the key once, so it stayed degraded while healthy; exit 1 on every later `up` broke a second
`up -d --wait`.
**Alternatives considered:** exit 1 on later runs with plain `depends_on` (race, broken `--wait`);
retrying the key load in spec 3 (moves a packaging problem into the proxy).

**Decision (round 2):** Non-owner stand-in uid 4000 and a no-group negative stand-in.
**Rationale:** Every other container runs as the owner `poppy`, whose owner bits mask any group
mistake; the gate must show the groups are the only way in.

**Decision (round 2):** `!reset` / `!override` on every extending service, verified on the rendered
project in `lint`.
**Rationale:** Measured: `extends:` inherits profiles and merges networks and volumes.

### Scope Adjustments

- Round 1: old US-003 was split into US-004 (registry, runner and completeness, hermetic) and US-005
  (targets and topology). Old US-004 was split into US-006 (job) and US-007 (gate wiring). The new
  US-001 owns the Dockerfile directories. Old US-001 (keygen) became US-002 and was raised to P1.
- Round 2: no story split. US-002 gains `--if-missing` / `--rotate`; US-004 gains `registry.py` and the
  `group-isolation` case (24 cases); US-005 gains `check_topology.py` and the second stand-in; US-006
  gains the idempotency step and `filter_logs.py`.

### Decisions Made

- Socket gids: 3001 proxy clients, 3002 registry and key readers, 3003 status readers. T4.4 must use
  the same gids.

## Clarifications

### Session 2026-12-28

- **Q:** Packaging? **A:** Same image, new command, compose-profile service.
- **Q:** How much of T4.6? **A:** A proxy conformance job only; browser cases wait for T4.6 with T4.4.

### Session 2026-12-28 (validate-epic round 1)

- **Socket directories:** baked into the image, `poppy`-owned and setgid. `/run/forage/egress` is 3001
  (2770), `-registry` 3002 (2770), `-admin` 3003 (2770) and `-key` 3002 (2750). No `ARG`.
- **Key delivery:** the one-shot `egress-keygen` service runs as `poppy` into a named volume; the key
  is 0440 by default, umask-proof via `fchmod`. (Round 2 superseded the exit-1-on-later-`up` choice:
  see the next session.) Compose secrets are dropped, so no
  `compose/secrets/` directory exists and no `.gitignore` entry is needed.
- **Keygen tokens:** `egress_key_written`, `egress_key_exists`, `egress_key_dir_missing`,
  `egress_key_write_failed`.
- **Image:** `${FORAGE_EGRESS_IMAGE:?}` on `egress-keygen`, `egress-proxy` and the `forage` override.
  The default pin lands at the release cut. CI uses the candidate `forage:ci` with
  `pull_policy: never`.
- **Profile-off with the overlay passed:** loud `egress_proxy_unavailable`. That is intended.
- **Compose validation:** `lint` runs `config -q` on both overlay combinations and on the conformance
  compose.
- **`api-health`:** a workflow step via `docker compose exec api curl`, merged into the token files
  that `check_tokens.py` checks for completeness.
- **`no-route`:** ports the rule from `netns_check.py`.
- **Second proxy:** its own volumes and the `proxy-b.yaml` overlay. It shares the key.
- **Timeout:** 45 min (the smoke precedent), copying smoke's disk, checkout, download and load steps.
- **Diagnostics:** a failure-only step prints closed-vocabulary proxy log lines, key-checked.
- **Story splits:** 4 stories became 7.

### Session 2026-12-28 (validate-epic round 2)

- **Keygen (owner decision):** `keygen --if-missing` exits 0 with `egress_key_present` when a valid key
  exists; `--rotate` atomically replaces it. Both compose topologies gate the proxy on keygen with
  `condition: service_completed_successfully`, so a proxy never boots keyless and a second
  `up -d --wait` succeeds. New tokens: `egress_key_present`, `egress_key_invalid`,
  `egress_key_rotated`. Rotation recipe for spec 6 (corrected in round 3): the canonical rotate
  command in US-003, then restart the proxy (the API never holds the key; T4.4's controller will need a
  restart too).
- **`extends:` merge (critical, measured):** every extending service sets `profiles: !reset []` and
  `networks:` / `volumes: !override`; a tag-aware test loader reads the file, and `lint` checks the
  merged `config --format json` with a stdlib `check_topology` script. `lint`'s overlay `config -q`
  steps pass `--profile egress`.
- **Group isolation:** the stand-ins run as uid/gid 4000 (owns nothing); a new `standin-nogroup`
  service and `group-isolation` case (24 cases, three token sources) prove the groups are the only
  path to the sockets and key.
- **Stand-ins under profile `standin`:** `up -d --wait` no longer starts them or fails on their exit.
- **Case table** follows the binding status rules: `denied-session` → 403 `denied_host`;
  `bad-credential` → 403 `no_session`; `revoked` → 403 `session_closed`; only an absent header gets
  407. A suite test pins every expected token to `REFUSAL_TOKENS` / `REGISTRY_REASONS`.
  `private-allowed` sends a full 5-byte TLS record header.
- **Controls:** each control names the cases it must turn to `fail:`; replay and revoke get their own
  monkeypatch controls.
- **Imports:** one form, `scripts.egress_conformance.*`, in tests and containers; `registry.py`,
  `check_tokens.py`, `netns.py`, `check_topology.py` and `filter_logs.py` are stdlib-only and run on the
  runner with `python3 -E -s -m`.
- **Step 5:** explicit paths through `--entrypoint sh` (the glob never expanded in the container).
- **Diagnostics:** allowlist filter on `LOG_FORMATS`, fail closed, the key is never read.
- **`api`:** own healthcheck. **Fixture:** `short_socket_dir`. **arm64 gap:** commented in `ci.yml`.
- **Not taken:** the sha256 pin on `minimal.yml`/`full.yml` was replaced by a "no egress reference"
  check (it would break on every release-pin bump).

### Session 2026-12-28 (validate-epic round 4)

- Q: Rotate/restart commands fail from a fresh shell? → A: Yes (measured): every overlay service uses
  `${FORAGE_EGRESS_IMAGE:?}` and Compose interpolates all services before profiles. Both canonical
  header lines now carry the `FORAGE_EGRESS_IMAGE=<image>` prefix; spec 6 pins the same strings.

### Session 2026-12-28 (validate-epic round 3)

- **Runner-side Python (critical, measured):** `python3 -E -s -m scripts.egress_conformance.*`
  everywhere; `-I` drops the working directory and `scripts` failed to import. Every runner-side
  module (`registry`, `check_tokens`, `netns`, `check_topology`, `filter_logs`, `check_api_health`)
  is in one stdlib-only import scan.
- **Keygen rotation (critical):** `egress-keygen` has `entrypoint: [python, -m, egress, keygen,
  --out, <key path>]` and `command: ["--if-missing"]`, so `compose run --rm egress-keygen --rotate`
  works (it ran `exec --rotate` before). `--rotate` with no key → `egress_key_absent`. The header
  carries exactly two canonical command lines, both naming `-f compose/minimal.yml -f
  compose/egress.yml`; spec 6 extracts them with the same regex.
- **CI job:** job-level `COMPOSE_FILE`, `COMPOSE_PROJECT_NAME`, `FORAGE_EGRESS_IMAGE`; `pipefail` on
  every multi-command step; diagnostics use `logs --no-log-prefix --no-color` per proxy, with a
  prefixed-line fixture; `check_topology` and `check_api_health` fail on empty input.
- **Topology:** stand-in mount points tabulated and checked; stand-in exit code stated (0 once a line
  per owned case is printed); `allowlist-invalid` registers on proxy B first.
- **In-process proxy:** built through spec 2's `make_server`.

## Open Questions
