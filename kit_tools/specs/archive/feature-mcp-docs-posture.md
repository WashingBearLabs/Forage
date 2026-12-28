---
feature: mcp-docs-posture
status: completed
session_ready: true
depends_on: [mcp-service-layer, mcp-http-surface, mcp-tool-contract, mcp-stdio-relay]
vision_ref: "T4.2 — MCP surface: operator docs, image proof, contract close"
type: epic-child
size: L
epic: forage-mcp-surface
epic_seq: 5
epic_final: true
created: 2026-12-27
updated: 2026-12-28
completed: 2026-12-28
---

# Feature Spec: MCP Docs, Image Proof and Contract Close

## Overview

The last spec makes the surface usable and proven:

- **Operator docs.** How to enable `/mcp`, allow a compose host safely, use the token without putting
  it on a command line, and connect common clients over HTTP or the stdio relay.
- **Image proof.** CI's candidate smoke checks two things on the built image:
  - the default container keeps `/mcp` closed;
  - a dedicated MCP-on container with a token serves exactly the anchored tools and refuses a bad
    Host and a missing token.
- **Contract close.** The held 1.10.0 entry is closed, and every project record that states the
  contract version, revision, counts or feature list is current.

## Goals

- An operator can go from a running v1.5.x compose to a working MCP client by following one doc page,
  without reading code.
- CI fails if the built image:
  - by default, serves anything at `/mcp` other than the unknown-route 404;
  - with `FORAGE_MCP_ENABLED=1` and a token, does not serve exactly the anchored tools;
  - with MCP on, does not refuse a foreign `Host` (421) or a missing token (401).
- Contract 1.10.0 is closed. Every doc that states the contract version, the live revision, the
  rotation count, the ruling count, the test count or the feature list is current.

## User Stories

### US-001: Write the MCP operator and client docs

**Priority:** P1

**Description:** As an operator, I want one page that tells me how to turn MCP on safely and connect my
client.

**Independent Test:** Can be fully tested by:
- the docs guard tests named below: defaults cross-check, no token on a command line, posture wording;
- a reviewer following the page against a local container.

**Implementation Hints:**
- New `docs/mcp.md` covers, in order:
  - **What is served:** `search` and `retrieve`, under the same operator policy as HTTP. What is not
    served: `/extract`, browse.
  - **Enabling:** `FORAGE_MCP_ENABLED`, and the boot WARNING when it is enabled without a token.
  - **The `mcp:` block and its defaults.** Quote the loopback `allowed_hosts` defaults and the empty
    `allowed_origins`.
    - Explain that entries are exact `host`, `host:port` or `host:*`, and that wildcards and schemes
      are refused at boot.
    - Give a `FORAGE_CONFIG_OVERLAY` example that adds **one named compose service** (`forage:8020`
      or `forage:*`).
    - Warn plainly: this list is the DNS-rebinding defence. Add only names your own clients use, never
      a broad or public name.
  - **Token and HTTP clients.** Use a client **config file** with environment-variable expansion, for
    example a `.mcp.json` entry whose header is `"Authorization": "Bearer ${FORAGE_API_TOKEN}"` where
    the client supports `${VAR}` expansion.
    - **Never** a `--header "Authorization: Bearer …"` command-line form: the expanded value lands in
      argv and shell history.
    - If a client can't expand variables in a config file, use the stdio relay instead.
  - **stdio relay, primary path:** `docker exec -i <forage-container> python -m mcp_relay --url
    http://127.0.0.1:8020/mcp`. It works on every platform, inherits the service's own token from the
    container environment, and loopback is allowed by default.
  - **stdio relay, from a checkout:** `uv run python -m mcp_relay --url …`, with `FORAGE_API_TOKEN` in
    the launching environment. Use the client's env pass-through, never a literal value in a JSON
    `env` block.
  - **`docker run --network host`:** mention it only as Linux-only, and note that it hands the relay the
    host's network namespace.
  - **Troubleshooting:** 401, 421 (add the host to `mcp.allowed_hosts`), 403, 404 (gate closed), 413,
    and redirects (`/mcp` never redirects; a 3xx means a proxy in front).
- **Update the existing docs:**
  - `docs/configuration.md`: the variable and the block.
  - `kit_tools/docs/ENV_REFERENCE.md`.
  - `kit_tools/docs/API_GUIDE.md`: an MCP section pointing to `docs/mcp.md`.
  - `kit_tools/docs/DEPLOYMENT.md` and `kit_tools/docs/TROUBLESHOOTING.md`.
  - `README.md`: one feature line and a link.
- **`SECURITY.md` section.** Give it its own `##` heading: the `## Deployment posture` section is
  capped at 30 lines by a guard. Keep the guarantee/detection split wording. Cover:
  - the Host/Origin allowlist as the DNS-rebinding defence;
  - the one shared token: any MCP client holding it can use the whole API, not just the tools;
  - no OAuth;
  - the private network as the primary control;
  - **output trust**: MCP tool results are third-party web content. Forage's content verdicts are
    detection, not a guarantee, so a client must still treat results as untrusted input to the model.
- **No token-shaped literals.** Token examples must not contain them (memory rule). Use
  `${FORAGE_API_TOKEN}` / `"$FORAGE_API_TOKEN"` references.
- **Guards** (place them in a docs test, e.g. `tests/test_governance_docs.py` or a new
  `tests/test_mcp_docs.py`):
  - a cross-check that the `allowed_hosts`/`allowed_origins` defaults quoted in `docs/mcp.md` equal
    `config.yaml`'s;
  - a scan of `docs/mcp.md` code blocks that fails on `--header` with `Authorization`, on
    `--token`-style flags, and on any 32+-character token-shaped literal next to `Bearer`.
- **Posture wording.** `tests/test_posture_wording.py` scans every tracked doc. Its `ALLOWLIST`
  (~line 92) is for historical records that may quote stale wording. **Do not** add `docs/mcp.md`
  there. The page must pass the guard as written.

**Acceptance Criteria:**
- [x] `docs/mcp.md` exists with the sections above, leading with `docker exec -i` for the relay
- [x] `docs/configuration.md`, `ENV_REFERENCE.md`, `API_GUIDE.md`, `DEPLOYMENT.md`, `TROUBLESHOOTING.md`
      and `README.md` describe MCP consistently with the shipped defaults
- [x] `SECURITY.md` covers the allowlist, the shared token, no OAuth, the private network and output
      trust
- [x] A test asserts the defaults quoted in `docs/mcp.md` equal `config.yaml`'s
- [x] A test fails on a command-line token form or a token-shaped literal in `docs/mcp.md`
- [x] The posture-wording guard passes with `docs/mcp.md` not allowlisted
- [x] Full test suite passes (`uv run pytest`)

### US-002: Prove the built image keeps `/mcp` closed and serves the anchored tools when enabled

**Priority:** P1

**Description:** As the release gate, I want the candidate smoke to prove the default image keeps MCP
closed and an MCP-on image serves exactly the anchored tools behind its controls.

**Independent Test:** Can be fully tested by:
- `tests/test_contract_smoke.py` against the real app over an ASGI transport, both closed and open
  (hermetic; no fakes for the MCP wire);
- the CI workflow assertions.

**Implementation Hints:**
- **Shared listing code.** Spec 3's export already renders the served tools into the `tools` list of
  `mcp-tools.json`. Put that projection in one function in `scripts/export_contract.py` and use it in
  both places, so the smoke and the export can never disagree about what "the tools" means.
- **`--expect-mcp` in `contract_smoke.py`:**
  - Use the SDK's high-level client: `mcp.Client(streamable_http_client(url, http_client=...),
    mode="auto")`, which negotiated 2026-07-28 in round 2. (`ClientSession` has no mode parameter and
    only does the legacy handshake.) The `http_client` is an injectable `httpx2` client.
  - Import `mcp` and `httpx2` **lazily**, inside the `--expect-mcp` code path, so the rest of the smoke
    runs without them.
  - The script's existing seams are GET-only (`Fetcher`, `http_get`, `run_smoke(fetch=…)`), and the
    raw 2026-07-28 wire needs the `_meta` envelope, `Mcp-Method`/`Mcp-Name` headers and the right
    `Accept`. Hand-written urllib JSON-RPC would get these wrong.
  - Read `FORAGE_API_TOKEN` from the environment, as `--expect-auth` does. **No `--token` flag.**
  - Steps:
    1. List the tools.
    2. Compare the projected listing with the `tools` list of this tree's committed
       `contract/mcp-tools.json`. The anchors are hash files, not the document.
    3. Check `/health` `capabilities.mcp == 1`.
    4. Send one raw POST that passes every earlier check (the token, `Content-Type: application/json`,
       `Accept: application/json, text/event-stream`, a valid JSON-RPC body) but carries
       `Host: evil.example`, and expect 421. Auth runs first and Content-Type before Host, so a probe
       without the token gets 401 and one without the JSON content type gets 400.
    5. Send one raw POST with a valid Host and no token, and expect 401.
- **`--expect-mcp-closed`**, a separate flag passed **only** on the default run: `POST /mcp` returns
  the unknown-route 404, and `/health` has no `capabilities.mcp`. The default run starts with no `-e`
  at all (`test_smoke_passes_no_environment_to_the_container`), so it is the gate-closed proof. Do not
  fold it into every run: on the `-token` run an anonymous `/mcp` correctly gets 401.
- **The relay in the image.** The docs lead with `docker exec -i … python -m mcp_relay`, so prove it.
  Add a step that pipes a fixed initialize → tools/list sequence into
  `docker exec -i ${SMOKE_CONTAINER}-mcp python -m mcp_relay --url http://127.0.0.1:8020/mcp` and
  asserts the stdout lines are JSON-RPC and list exactly `search` and `retrieve`. A small helper in
  `contract_smoke.py` (`--expect-relay-output <file>`) or a test-covered script can do the assertion.
  The container's own `FORAGE_API_TOKEN` is inherited by the exec'd process.
- **CI (`.github/workflows/ci.yml` `smoke` job):**
  - Add a new step and container `${SMOKE_CONTAINER}-mcp` on its own host port (e.g. 8024), started
    with `-e FORAGE_MCP_ENABLED=1 -e FORAGE_API_TOKEN`. Generate the token in the step and pass it by
    bare name, exactly like the `-token` step (~line 768).
  - Add the new container to the failure log-dump and cleanup loops (~lines 905-917).
  - The default run gains the closed check.
  - The MCP-on container logs the boot WARNING only when tokenless; here it has a token, so no WARNING
    is expected. Don't grep for it.
  - `smoke-arm64` runs only `transport_smoke.py` (no Python env) and stays out of scope.
- **Tests.** `tests/test_ci_workflow.py` asserts the new step's env-by-bare-name, the flags, and the
  loop membership.

**Acceptance Criteria:**
- [x] `--expect-mcp` passes against the real app with MCP on (ASGI-transport test). It fails, each with a
      clear message (tests), on:
  - [ ] a missing tool
  - [ ] an extra tool
  - [ ] a schema difference from the committed `mcp-tools.json`
  - [ ] a missing `capabilities.mcp`
  - [ ] a foreign Host that is not refused
  - [ ] a tokenless request that is not refused
- [x] The closed check passes against the real app with the gate closed, and fails if `/mcp` answers
      anything but the unknown-route 404 (tests)
- [x] `contract_smoke.py` has no token argument; it reads the token from the environment (test)
- [x] `contract_smoke.py` runs its non-MCP checks without `mcp`/`httpx2` importable (subprocess test)
- [x] CI runs the relay via `docker exec -i` in the MCP-on container and asserts it lists exactly the
      two tools; `tests/test_ci_workflow.py` asserts the step
- [x] CI's `smoke` job runs the closed check on the default container. It runs `--expect-mcp` on a new
      MCP-on, token-protected container, which is included in the dump and cleanup loops.
      `tests/test_ci_workflow.py` asserts this; actionlint passes
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-003: Close contract 1.10.0 and bring CLAUDE.md and GOVERNANCE current

**Priority:** P1

**Description:** As a maintainer, I want the held MINOR closed and the invariant files exact, so v1.6.0
can be cut from `main`.

**Independent Test:** Can be fully tested by the governance/contract doc tests and the CLAUDE.md
value checks.

**Implementation Hints:**
- **`pipeline/contract.py`:** add one closing continuation on the 1.10.0 entry that covers the MCP
  artifact (spec 3) and says "This entry is closed". The precedent is the 1.9.0 closing line (~line
  322, rotation eighty-three). The file is hashed, so record the rotation in `docs/bootstrap-notes.md`
  and the GOTCHAS table. Use read-only reversal controls (default, `config.yaml`, `bench/config.yaml`)
  and note the cuda value.
- **`CLAUDE.md`:** update every value that moved during the epic. Add a small test (in
  `tests/test_governance_docs.py`) asserting CLAUDE.md's stated contract version equals
  `CONTRACT_VERSION` and its quoted live revision prefix equals the default-config
  `derive_sanitizer_revision()` prefix; the rotation and test counts are checked by hand and recorded
  in Implementation Notes. The values:
  - contract version (several mentions);
  - live sanitizer revision and rotation count;
  - GOVERNANCE ruling count;
  - collected-test count (`uv run pytest --collect-only -q`);
  - the dev sync command (spec 2 already added `--extra mcp`; confirm).
- **`contract/GOVERNANCE.md`:** **rewrite** the version-to-image mapping paragraph to say "contract
  1.10.0 on `main`, unreleased; 1.9.0 ships in v1.5.0". Check the current-version sentence and ruling
  (q).
- **Test counts:** update `kit_tools/AGENT_README.md` and `kit_tools/testing/TESTING_GUIDE.md`, and add
  the new test files to TESTING_GUIDE's table.

**Acceptance Criteria:**
- [x] The 1.10.0 entry is closed. The rotation is recorded in both places with reversal controls and a
      no-behaviour-change statement
- [x] CLAUDE.md's contract version and live revision prefix match the tree (new test), and its rotation,
      ruling and test counts are updated (verified by hand, recorded in Implementation Notes)
- [x] GOVERNANCE's mapping paragraph says 1.10.0 is on `main`, unreleased
- [x] Test counts in `AGENT_README.md` and `TESTING_GUIDE.md` match `--collect-only`
- [x] `tests/test_governance_docs.py` and `tests/test_contract_export.py` pass
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-004: Update the project records for T4.2

**Priority:** P2

**Description:** As a future reader, I want the vision, architecture and release records to describe
T4.2 as built.

**Independent Test:** Can be fully tested by a grep for stale contract-version and feature-list
statements, and a read-through.

**Implementation Hints:**
- **`docs/releases.md`:** add an "Unreleased" entry summarising contract 1.10.0 (MCP surface, the
  artifact, the relay) for the next tag.
- **Vision:** in `kit_tools/PRODUCT_VISION.md`, update the T4.2 Status and Feature Spec(s) fields.
- **Other records:**
  - `kit_tools/SYNOPSIS.md`;
  - `kit_tools/arch/CODE_ARCH.md`: `mcp_surface.py`, `mcp_relay.py` and the shared `perform_*`
    functions;
  - `kit_tools/arch/SERVICE_MAP.md`;
  - `kit_tools/arch/INFRA_ARCH.md`: the image now carries the extra;
  - `kit_tools/arch/DECISIONS.md`: the topology and governance rulings;
  - `kit_tools/roadmap/MILESTONES.md`.
- **Stale versions.** Grep for "1.9.0" in docs that state the *current* contract, and update them.
  Leave historical records alone.

**Acceptance Criteria:**
- [x] `docs/releases.md` has an Unreleased entry for contract 1.10.0
- [x] The vision, SYNOPSIS, CODE_ARCH, SERVICE_MAP, INFRA_ARCH, DECISIONS and MILESTONES describe T4.2
      as built
- [x] No doc that states the current contract version still says 1.9.0 (grep listed in Implementation
      Notes)
- [x] Full test suite passes (`uv run pytest`)

## Edge Cases

- **The MCP-on smoke container is token-protected:** no `mcp_enabled_without_token` WARNING is expected,
  and none is grepped (US-002).
- **Docs drift on defaults:** guarded by the cross-check test (US-001).
- **An operator on Docker Desktop:** the docs lead with `docker exec -i`; `--network host` is labelled
  Linux-only (US-001).

## Out of Scope

- Cutting v1.6.0 (owner gate, after the epic merges)
- Client-specific integrations beyond config examples
- MCP checks on `smoke-arm64`

## Assumptions

- Assumes the CI runner can start one more candidate container within the smoke job's time budget (the
  job already runs several).
- Assumes target clients that use HTTP config files support `${VAR}` expansion in headers. Where they
  don't, the docs direct them to the relay.

## Technical Considerations

- Keep CI's pinned actions and `persist-credentials: false`; `tests/test_ci_workflow.py` asserts this
  posture.
- The token in the smoke is generated in the step and passed by bare name, never on argv and never
  printed.

## Related Documentation

- `docs/mcp.md` (new), `SECURITY.md`, `contract/GOVERNANCE.md`, `docs/releases.md`

## Implementation Notes

- **US-003 hand-check (recorded after the run, finding 2026-12-27-087).** At the close of US-003:
  rotation count eighty-six, 8286 tests collected, eighteen GOVERNANCE rulings (also in
  `docs/bootstrap-notes.md`). The PR #71 pre-merge findings pass then moved them to eighty-seven
  rotations (`35fcaf83…`, the 1.10.0 entry's `/metrics` wording) and 8293 collected.
- **US-004 1.9.0 sweep.** `grep -rln "1\.9\.0" --include='*.md' --exclude-dir=.venv
  --exclude-dir=archive --exclude-dir=.git .` (2026-12-28). Every remaining mention is the published
  `v1.5.0` / contract 1.9.0 pin or historical contract behaviour, so all are kept: `README.md`
  (99, 107, 304, 307), `kit_tools/AGENT_README.md:76`, `kit_tools/docs/API_GUIDE.md:201` (the
  1.9.0 field's introduction), `docs/configuration.md:418`, `kit_tools/docs/DEPLOYMENT.md`
  (89, 120, 242, 266), `kit_tools/arch/INFRA_ARCH.md` (161, 202), `kit_tools/arch/SERVICE_MAP.md:196`,
  `kit_tools/docs/CI_CD.md` (417, 662), plus the history files (`contract/GOVERNANCE.md`,
  `docs/bootstrap-notes.md`, `docs/releases.md`, `kit_tools/arch/DECISIONS.md`,
  `kit_tools/docs/GOTCHAS.md`, `kit_tools/PRODUCT_VISION.md`, `kit_tools/roadmap/`,
  `kit_tools/SESSION_LOG.md`, `kit_tools/specs/epic-forage-policy-core.md`, `kit_tools/SYNOPSIS.md`).
- **Epic-wide validation.** One critical (the relay log filter missed the SDK's `client` logger),
  fixed in `e7bd9cc`; the doc-drift warnings and the info findings were fixed in the pre-merge
  findings pass on PR #71.

## Refinement Notes

### Research Findings

**Decision:** Put the live image check in `contract_smoke.py`, using the SDK client, not a new script or
hand-written urllib JSON-RPC.
**Rationale:** The script already owns the candidate's health, metrics and in-image contract checks. The
SDK client handles the 2026-07-28 envelope and headers that the validation round found easy to get
wrong.

### Scope Adjustments

- 2026-12-27 validation round 1:
  - The command-line token example is replaced by config-file env expansion.
  - The posture-allowlist hint is reversed.
  - A separate token-protected MCP-on smoke container, with the default container proving the gate is
    closed.
  - Refusal checks were added on the image.
  - SECURITY.md gains the output-trust and shared-token points.
  - Docs guards are mandatory.
  - The CLAUDE.md value sweep is explicit.
  - The old US-003 is split into the contract close (US-003) and the records sweep (US-004).

### Decisions Made

## Clarifications

### Session 2026-12-27

- Q: Separate docs spec? → A: Yes, five specs with a final docs/close spec (owner).

## Open Questions

- [ ] None blocking.
