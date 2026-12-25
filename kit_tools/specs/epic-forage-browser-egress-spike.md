<!-- Template Version: 2.1.0 -->
<!-- Seeding:
  explorer_focus: none
  required_sections: []
  skip_if: always
  note: Created via plan-epic, not auto-seeded
-->
---
epic: forage-browser-egress-spike
status: completed
vision_ref: "Phase 6.5 spike — feeds T4.1 (policy core), T4.3 (egress proxy), T4.4 (render-and-read browser)"
created: 2026-12-23
updated: 2026-12-25
---

# Epic: Browser Egress Spike — Prove the Browser Has Exactly One Way Out

> Planned 2026-12-23 with `/kit-tools:plan-epic`, directly after the vision revision that made
> Forage "an LLM web proxy with a security control layer" (`kit_tools/PRODUCT_VISION.md`,
> `arch/DECISIONS.md` 2026-12-23). This is a **throwaway prototype**: nothing here ships in the
> image, and the code is deleted when T4.4 lands. What survives is the findings record. Validate
> with `/kit-tools:validate-epic` before executing.

## Goal

Tier 4 rests on one architectural claim: **a sandboxed Chromium has exactly one way out, and it is
Forage.** The feasibility review of the vision found that claim untested until Phase 9, behind the
policy core and the MCP surface. This spike tests it first, in compose, with no MCP and no policy
core, and answers the four questions the T4.1/T4.3/T4.4 epics cannot be planned without:

1. **Containment.** Is every bypass refused (direct egress, gateway and host, loopback and
   link-local, CDP on loopback, Docker's embedded DNS, DNS-over-HTTPS, WebRTC/STUN, QUIC) in two
   topologies: internal bridge networks (A) and `network_mode: none` with a unix-socket relay (B)?
2. **Control and isolation.** How does Forage drive the browser without holding the raw Docker
   socket, and what is the isolation unit per session? Context per session in a long-lived browser is
   built in full; process per session is measured; container per session through a launcher is
   measured lightly on Docker Desktop only.
3. **Session identity.** A forward proxy sees only `CONNECT host:port`. Per-session proxy credentials
   and a per-session proxy port are measured side by side.
4. **Packaging.** How should the proxy, the browser and their controller be packaged?

A bypass found by the spike is a **finding, not a failure**: the spike succeeds when every question
has a measured answer, whatever the answer is.

## Decomposition

| Seq | Feature Spec | Status | Dependencies |
|-----|-------------|--------|--------------|
| 1 | [feature-spike-egress-containment.md](archive/feature-spike-egress-containment.md) | Completed | None |
| 2 | [feature-spike-browser-control.md](archive/feature-spike-browser-control.md) | Completed | feature-spike-egress-containment |

Spec 1 (ten stories) builds both topologies, the proxy, the sandboxed browser and the canary, and
records Q1 on Docker Desktop (macOS) then thelab (Linux). Spec 2 (six stories) adds the CDP
controller, both session-identity mechanisms and the isolation-ladder measurements, then writes the
findings record (Q2–Q4, with Q1 carried
over). Packaging (Q4) is answered in spec 2's findings story rather than its own spec: it can only
be decided once both halves exist.

## Completion Criteria

- [x] Both feature specs completed and archived
- [x] Every canary case has a recorded token for both topologies on thelab and on Docker Desktop
      (versions recorded); no bypass case is `ok:` without attempt evidence and a clean observation;
      every `fail:` and `note:` is analysed in the findings record
- [x] Chromium's own sandbox is verified on in every run by a check whose negative control fails
- [x] Two concurrent sessions with different policies are enforced independently by the proxy, with
      zero cross-session allowed requests, under both identity mechanisms
- [x] `docs/spikes/browser-egress.md` answers Q1–Q4 with measurements and names what each answer
      changes in T4.1, T4.3, T4.4 and T4.6
- [x] A DECISIONS entry records the control-model and packaging recommendation as **proposed**, for
      the T4.x epics to adopt or overturn
- [x] thelab scratch artefacts are removed after every run (production containers untouched)
- [x] No change to the image, the contract, `sanitizer_revision`, or any runtime module

## Notes

- **Validation round 1 (2026-12-23):** 12 reviewers, 10 criticals. Owner rulings after it: measure
  topology B beside A; launcher on Docker Desktop only; measure port per session and process per
  session; keep Playwright in the lock and CI. Spike tests moved to `tests/spike_browser_egress/` so
  the existing socket guard covers them.
- **Validation round 2 (2026-12-23):** 9 reviewers, 2 criticals (canary story too big; exact proxy
  counts non-deterministic). Canary split into four stories; set-and-total assertions; observer as a
  namespace sidecar proven live; WebRTC/QUIC attempt evidence fixed; registration on a unix socket in
  both topologies.
- **Owner rulings (2026-12-23), recorded in each spec's Clarifications:** code lives in
  `spikes/browser_egress/` in Forage, held to ruff, ruff format, pyright strict and the hermetic
  suite like everything else; merged to `main` so later epics can rerun it, and deleted by a step
  the T4.4 epic records. The proxy is minimal Python that reuses `url_validator`. Playwright for
  Python drives Chromium, as a spike-only `spike` dependency group (the one dependency this epic
  adds). The CDP model is built fully; per-session containers are measured lightly. The agent runs
  the thelab canary after the owner approves the run.
- **Invariants:** nothing under `spikes/` is copied into the image (the Dockerfile's COPY list is
  filename-enumerated); `spikes/` is not a `_REVISION_SOURCES` member, so no rotation; no response
  shape changes; nothing logs a credential (the per-session proxy credentials included).
- **Runs alongside the TLS epic.** No file overlap is expected beyond `pyproject.toml`, `uv.lock`,
  `.github/workflows/ci.yml` and `tests/test_ci_workflow.py` (the `typecheck` and `test` sync lines),
plus the documented sync command in `CLAUDE.md`, `README.md`, `AGENT_README.md`, `TESTING_GUIDE.md`
and `worktree.yaml`.
  Whichever merges second rebases.
- **Carry-forward already known:** in a compose network every address is RFC 1918, so the real
  `validate_url` refuses even a fake "public" target. The spike uses the real internet for its one
  positive check; the T4.6 CI canary will need a test-only seam that treats a designated fake target
  as public. The findings record must say how.
- **Completed (2026-12-25, PR #57, merged after #56):** 16/16 stories, 26 attempts, 45 sessions, guarded
  run with one thelab outage (~9 h) and one relaunch after the 24 h safety net tripped. Every completion
  criterion was checked against `spikes/browser_egress/RESULTS.md` and `docs/spikes/browser-egress.md`
  before ticking; the merge changed no runtime module, image or contract file. Spec 2 stories ran on
  Docker Desktop only (thelab ran spec 1). Q2's topology-B timing and memory figures come from US-001
  attempt 1, whose code was not committed — re-measure before T4.4 relies on them. Validation: 27
  findings (6 warnings, no critical) in the local `AUDIT_FINDINGS.md`.
- **Owner ruling (2026-12-25):** all four recommendations accepted (Q1 topology B, Q2 context per session
  in one long-lived Chromium, Q3 per-session proxy credentials, Q4 three optional services behind a
  compose profile). `arch/DECISIONS.md` 2026-12-24 is now Accepted.
