<!-- Template Version: 2.1.0 -->
<!-- Seeding:
  explorer_focus: none
  required_sections: []
  skip_if: always
  note: Created via plan-epic, not auto-seeded
-->
---
epic: forage-browser-egress-spike
status: active
vision_ref: "Phase 6.5 spike — feeds T4.1 (policy core), T4.3 (egress proxy), T4.4 (render-and-read browser)"
created: 2026-12-23
updated: 2026-12-23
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

1. **Containment.** With the browser in a network that has no default route and only a proxy
   reachable, is every bypass refused: direct egress, loopback and link-local, Docker's embedded DNS
   resolver, DNS-over-HTTPS, WebRTC/STUN, QUIC?
2. **Control.** How does Forage drive the browser without holding the raw Docker socket? The
   long-lived browser service over CDP is built in full; per-session containers through a restricted
   launcher are measured lightly.
3. **Session identity.** A forward proxy sees only `CONNECT host:port`. How does it learn which
   session (and so which policy) a connection belongs to?
4. **Packaging.** How should the proxy, the browser and their controller be packaged?

A bypass found by the spike is a **finding, not a failure**: the spike succeeds when every question
has a measured answer, whatever the answer is.

## Decomposition

| Seq | Feature Spec | Status | Dependencies |
|-----|-------------|--------|--------------|
| 1 | [feature-spike-egress-containment.md](feature-spike-egress-containment.md) | Planned | None |
| 2 | [feature-spike-browser-control.md](feature-spike-browser-control.md) | Planned | feature-spike-egress-containment |

Spec 1 builds the topology, the proxy, the sandboxed browser and the canary, and records Q1 on
thelab (Linux) and Docker Desktop (macOS). Spec 2 adds the CDP controller, per-session proxy
identity and the launcher measurement, then writes the findings record (Q2–Q4, with Q1 carried
over). Packaging (Q4) is answered in spec 2's findings story rather than its own spec: it can only
be decided once both halves exist.

## Completion Criteria

- [ ] Both feature specs completed and archived
- [ ] Every canary case has a recorded `ok:` or `fail:` result on thelab (Linux Docker, version
      recorded) and on Docker Desktop (macOS, version recorded); every `fail:` is analysed in the
      findings record
- [ ] Chromium's own sandbox is verified on in every run; `--no-sandbox` appears nowhere in
      `spikes/`
- [ ] Two concurrent sessions with different policies are enforced independently by the proxy, with
      zero cross-session allowed requests
- [ ] `docs/spikes/browser-egress.md` answers Q1–Q4 with measurements and names what each answer
      changes in T4.1, T4.3, T4.4 and T4.6
- [ ] A DECISIONS entry records the control-model and packaging recommendation as **proposed**, for
      the T4.x epics to adopt or overturn
- [ ] thelab scratch artefacts are removed after every run (production containers untouched)
- [ ] No change to the image, the contract, `sanitizer_revision`, or any runtime module

## Notes

- **Owner rulings (2026-12-23), recorded in each spec's Clarifications:** code lives in
  `spikes/browser-egress/` in Forage, held to ruff, ruff format, pyright strict and the hermetic
  suite like everything else; merged to `main` so later epics can rerun it, and deleted by a step
  the T4.4 epic records. The proxy is minimal Python that reuses `url_validator`. Playwright for
  Python drives Chromium, as a spike-only `spike` dependency group (the one dependency this epic
  adds). The CDP model is built fully; per-session containers are measured lightly. The agent runs
  the thelab canary after the owner approves the run.
- **Invariants:** nothing under `spikes/` is copied into the image (the Dockerfile's COPY list is
  filename-enumerated); `spikes/` is not a `_REVISION_SOURCES` member, so no rotation; no response
  shape changes; nothing logs a credential (the per-session proxy credentials included).
- **Runs alongside the TLS epic.** No file overlap is expected beyond `pyproject.toml`, `uv.lock`,
  `.github/workflows/ci.yml` and `tests/test_ci_workflow.py` (the typecheck job's sync line).
  Whichever merges second rebases.
- **Carry-forward already known:** in a compose network every address is RFC 1918, so the real
  `validate_url` refuses even a fake "public" target. The spike uses the real internet for its one
  positive check; the T4.6 CI canary will need a test-only seam that treats a designated fake target
  as public. The findings record must say how.
