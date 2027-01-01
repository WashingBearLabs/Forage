<!-- Template Version: 2.0.0 -->
# SESSION_LOG.md

> Running history of development sessions. Enables continuity across sessions.
> Last updated: 2027-01-01

---

## Log Format

```
## YYYY-MM-DD — [Brief Title]

**Duration:** ~X hours
**Focus:** [Main topic/feature]

### Accomplished
- [What was done]

### Documentation Updated
- [x] [File updated]

### Decisions
- [Non-obvious choice and why]

### Open / Next
- [What the next session should pick up]
```

---

## 2026-09-07 — Repo bootstrap (Poppy spec `forage-repo-bootstrap`)

**Duration:** one supervised session
**Focus:** Creating this repository out of Poppy and making it self-sufficient.

### Accomplished

- **US-001** — history-preserving split via `git filter-repo` over three Poppy paths
  (`services/retrieval/`, `config/searxng/`, `tests/retrieval/`) into a flat layout.
  47 commits, census 25/2/18, all 45 blobs sha-identical to Poppy `f73e2091`. Full-history
  secret scan clean (one triaged non-credential synthetic fixture). Token-less
  `docker build` green. Pre-bootstrap tip `93acb6a`.
- **US-003** — identity: Apache-2.0 `LICENSE` + Llama `NOTICE`, `pyproject.toml` renamed to
  `forage` with a working hatchling wheel target, `requirements.txt` deleted,
  `.dockerignore` added (context 33 files / ~210 KB), README written.
- **US-004** — test suite green from a fresh clone on macOS **and** linux/amd64: 531
  passed. Cross-repo `poppy.*` import and taxonomy assertion deleted (re-homed to Poppy);
  `tests.retrieval.` references swept; `tests/conftest.py` replaces the per-module
  `sys.path` dance and adds the `pytest-socket` hermeticity guard (which immediately
  caught three real DNS calls); CPU-pinned `uv.lock` committed.
- **US-002** — vault-free runtime configuration: 17-line `exec "$@"` entrypoint replacing
  the 120-line AppRole/vault shell, Forage-neutral hostname defaults,
  `FORAGE_LEGACY_CAPABILITY` alias with exact `== "1"` semantics on both names,
  `docs/configuration.md` written, stale Poppy-network posture comments corrected.
  Suite 534 (531 + 3 alias parametrizations).
- **US-005** — this scaffold: `kit_tools/` with `worktree.yaml`, `model_preferences.json`,
  the four Forage-side feature specs + a Forage-local epic wrapper, and `CLAUDE.md`.

### Documentation Updated

- [x] `README.md`, `NOTICE`, `LICENSE`
- [x] `docs/configuration.md`, `docs/bootstrap-notes.md`, `docs/bootstrap-scan.txt`
- [x] `CLAUDE.md`
- [x] `kit_tools/` — AGENT_README, SYNOPSIS, this log, arch/CODE_ARCH, docs/CONVENTIONS,
      docs/GOTCHAS, testing/TESTING_GUIDE, roadmap stubs

### Decisions

- **Flat module layout preserved.** Keeps the Dockerfile, `sanitizer_revision`'s hashed
  source paths, and the moved suite working unchanged. A `forage/` package rename is
  deferred.
- **`sanitizer_revision` deliberately diverged** from Poppy (`e6b2b56d…` → `2b8d7e9a…`)
  when the neutral hostname defaults landed. Nothing downstream may assume parity.
- **Repo stays private** until the CI spec's public flip; the Dockerfile still bakes an
  HF token recoverable via `docker history`.
- **Secret scanning, push protection, and branch protection are deferred** — unavailable
  on a Free-plan private repo (422/403 recorded). Stories landed via supervised direct
  push. Re-application calls are in `docs/bootstrap-notes.md`.

### Open / Next

- Execute `feature-forage-ci-and-image` **here**, autonomously — it owns CI, the
  format/pyright backlog (6 files / 214 errors), image publishing, and the public flip
  (US-008 is a human gate).
- Poppy's in-tree copy remains the deployed source of truth until it pins a Forage image.
  Replay any hotfix to the extracted paths across both repos until then.

---

## 2026-09-13 — kit_tools framework retrofit and documentation seeding

**Duration:** ~2.5 hours wall clock (including two laptop-sleep stalls that each cost one seeder relaunch or wait)
**Focus:** `/kit-tools:init-project` (merge mode) followed by `/kit-tools:seed-project`

### Accomplished

- **init-project (merge, API/Backend set, ERROR_HANDLING + LOGGING patterns):** 17 templates
  added without touching the 14 existing docs; `kit_tools/hooks/` installed (7 automation
  scripts plus the `_placeholders.py` helper two of them import);
  `.claude/settings.local.json` created with the SessionStart / PostToolUse / PreCompact /
  Stop registrations; Session Scratchpad section appended to `CLAUDE.md`; `.gitignore`
  KitTools block and `worktree.yaml` were already correct; lint commands already recorded;
  plugin doctor HEALTHY (0 errors, 0 warnings).
- **seed-project:** six focused explorations run in parallel and cached under
  `.seed_cache/` (tech-stack 206, infrastructure 208, dependencies 218, security 395,
  operations 469, architecture 311 lines; all high confidence). Fourteen templates seeded
  sequentially by tier, each written by a `generic-seeder` agent that verified names,
  constants, and paths against source before writing.
- **Validation:** all 21 seeded docs clean on the placeholder scan (the only two hits are
  the intentional date-format examples in `AGENT_README.md` and this file's Log
  Format block); ~1,085 backticked path references across the 14 new docs checked, every
  one resolves or is a deliberate mention of an absent file (`arch/DATA_MODEL.md`,
  `app.py` as the historical name, CI artifact names).

### Documentation Updated

- [x] New (seeded): `docs/LOCAL_DEV.md`, `arch/SERVICE_MAP.md`, `arch/INFRA_ARCH.md`,
      `arch/SECURITY.md`, `docs/MONITORING.md`, `docs/CI_CD.md`, `docs/TROUBLESHOOTING.md`,
      `docs/API_GUIDE.md`, `docs/ENV_REFERENCE.md`, `docs/DEPLOYMENT.md`,
      `arch/patterns/ERROR_HANDLING.md`, `arch/patterns/LOGGING.md`, `arch/DECISIONS.md`
      (19 entries, dates from source text or first-introducing commits)
- [x] Rewritten: `AGENT_README.md` (read order for 26 docs, session-end checklist, stale
      off-limits entries replaced, documentation tree, canonical-source rule)
- [x] `CLAUDE.md` (scratchpad section only), `SEED_MANIFEST.json` (created)
- [x] Deleted: `arch/DATA_MODEL.md` (no database; the template says to delete it)
- [ ] Not touched: `SYNOPSIS.md`, `arch/CODE_ARCH.md`, `docs/CONVENTIONS.md`,
      `docs/GOTCHAS.md`, `testing/TESTING_GUIDE.md`, `roadmap/*`, `PRODUCT_VISION.md`
      (still the unfilled template; `/kit-tools:create-vision` owns it)

### Decisions

- **Pre-existing seeded docs were not re-seeded.** seed-project's default scope is "all
  templates", but the seven docs seeded during the extraction epic are curated and passed
  validation; overwriting them with agent output would have been destructive. They are
  marked `seeded` in the manifest with a note.
- **`arch/SECURITY.md` was seeded although `skip_if: no-auth` is literally met.** Forage's
  security architecture is substantial and non-auth-centric; the auth sections were reframed
  as "none by design, network placement is the control".
- **`docs/API_GUIDE.md` and `docs/ENV_REFERENCE.md` are guides, not copies.**
  `contract/openapi.yaml` and `docs/configuration.md` remain canonical; the guides add usage,
  read sites, and traps, and must change in the same commit as their source.
  `AGENT_README.md` records the rule (it previously listed both as deliberately absent).
- **`arch/DECISIONS.md` is a retrospective log, labelled as such.** Where a source records
  only the chosen path, "Options Considered" says "not recorded" rather than inventing
  alternatives.
- **Explorations parallel, seeding sequential.** No `--parallel` flag was given, so each tier
  seeded one template at a time and later docs could cross-reference earlier ones.

### Open / Next

- **Owner rulings surfaced by the seeding** (recorded in the docs as observations, nothing
  was changed in code or root docs):
  1. `README.md` and `docs/configuration.md` say `/health` reports degraded without SearXNG;
     the code has no probe and `DegradedReason` has only two members. Fix the docs, or add a
     reason (a MINOR contract change).
     *(Resolved on 2026-09-16: `search-release` US-001 corrected both sentences — an
     unreachable SearXNG surfaces per request as a `/search` 422 (`searxng_unavailable`),
     never a `degraded_reasons` value — and closed out the same discrepancy recorded in
     `kit_tools/docs/MONITORING.md`, `kit_tools/arch/SERVICE_MAP.md` and
     `kit_tools/AGENT_README.md`.)*
  2. `compose/minimal.yml` and `compose/full.yml` still pin `forage:0.9.3-rc` and
     `forage-searxng:0.1.1-rc` although `v1.0.0` is tagged.
     *(Resolved on 2026-09-17: `search-release` US-004 moved both fragments' `forage` pin to
     `ghcr.io/washingbearlabs/forage:1.1.0` — it resolves once `v1.1.0` publishes (US-002), and
     a `docker compose up` before that fails with `manifest unknown`, which is sequencing, not
     breakage — and swept the old literal out of `kit_tools/docs` and `kit_tools/arch`. The
     `forage-searxng:0.1.1-rc` pin stays: no non-pre-release `searxng-v*` tag exists.)*
  3. `contract_smoke.py` hard-codes `EXPECTED_STATUS = "degraded"`; its fitness as a
     weights-loaded production probe needs a decision.
     *(Resolved on 2026-09-17: `search-release` US-004 added `--expect-status {healthy,degraded}`
     (default `degraded`, so CI's invocation is unchanged) — under `healthy` the three
     PromptGuard-coupled checks invert — and made the wait status-aware, polling until
     `/health`'s `status` matches rather than returning on the first 200. `--anchor` lets a
     release image be verified from any checkout against the committed anchor at the tag.
     `degraded` matches a container started with no weights, `healthy` one started with them.)*
  4. `/search` scans at the hard default threshold 0.85 and ignores `config.yaml`
     `promptguard_threshold`; undocumented whether intentional.
  5. `fetch_error` and `searxng_unavailable` wire bodies interpolate `str(exc)`;
     `TooManyRedirectsError` collapses into generic `fetch_error`.
     *(Resolved for search on 2026-09-15: `search-provider-abstraction` US-002 replaced
     `searxng_unavailable`'s `str(exc)` with a closed provider `detail` token and its raw
     `SEARXNG_URL` echo with a userinfo-stripped scheme/host/port. `fetch_error` and the
     `TooManyRedirectsError` collapse are unchanged.)*
  6. Logging is unconfigured (INFO invisible in containers): recorded, not fixed.
  7. No container hardening in compose (`read_only`, `cap_drop`, `no-new-privileges`,
     `pids_limit`), no dependency-vulnerability scanning, no image signing/SBOM.
  8. Drift in the pre-existing `docs/GOTCHAS.md` (not re-seeded this run): the "uv.lock
     must stay CPU-pinned" entry still says the image pip-installs from the CPU index and
     never reads the lock, stale since `ci-and-image` US-003 (the Dockerfile runs
     `uv sync --locked`); and it dates the `app.py` → `retrieval_app.py` rename to
     2026-08-04 while the rewritten history shows commit `1baa58b` on 2026-06-12.
     `arch/DECISIONS.md` follows the Dockerfile and git; `/kit-tools:sync-project` should
     reconcile GOTCHAS.
- Run `/kit-tools:create-vision` (PRODUCT_VISION.md is unfilled), then `/kit-tools:plan-epic`.
- Commit the new `kit_tools/` files; `git status` shows them untracked. `.seed_cache/` is
  gitignored by the existing `kit_tools/.*` rule; `SEED_MANIFEST.json` is meant to be committed.
- `docs/API_GUIDE.md` embeds the contract anchor sha256 verbatim; update it whenever
  `scripts.export_contract` regenerates the contract.

---

## 2026-09-15 — Vision + epic intake and `validate-epic search-providers` (five rounds)

**Duration:** ~6 hours wall clock across two calendar days (one usage-limit interruption)
**Focus:** Verify the injected vision and three epics, then validate `epic-search-providers` to
execution readiness.

### Accomplished

- Verified the vision and the three epics / five feature specs another session injected: correct
  locations, readable, schema-valid. Fixed every `vision_ref` (all pointed at a heading that did
  not exist) to the vision's `T1.x`/`T2.x` headings, including the completed extraction epic.
- Pre-validation alignment pass surfaced six design questions; owner rulings recorded as
  epic rulings 8–11 (422 stays 422; env-var chain; `FORAGE_*` names; revision rotation).
- `/kit-tools:validate-epic search-providers`, full six-reviewer panel, five rounds:
  criticals 42 → 15 → 8 → 1 → 0. Rulings 12–34 recorded in the epic with a resolution map.
  Owner decisions along the way: **no spend ceiling in this epic** (v2), failure taxonomy in
  spec 1's seam, `search_unavailable` lands with the 1.2.0 bump, `capabilities` presence map for
  key presence, restrict-only per-request policy, `unresponsive_engines` counts as a free-path
  failure, no in-request retries, strict `date` validation, hardened release plumbing in a new
  spec 5 US-004, `/metrics` counters as the observability floor, Brave sample capture declared
  as a human gate, provider identity `brave` (name) vs `brave-api` (engine).
- Final matrix: every cell ⚠️ or ✅, no 🔴; worst readiness 6 (brave-provider/security,
  search-fallback/security, policy/completionist, release/codebase-fit). Overall: needs-work.
  `kit_tools/.validate_epic_summary.json` written; 30 `spec.validate.scored` events emitted.

### Documentation Updated

- [x] `kit_tools/PRODUCT_VISION.md` (wording fixes only), `kit_tools/specs/epic-search-providers.md`
      (rulings 8–34, resolution map, decomposition table), all five `feature-search-*.md` /
      `feature-brave-provider.md` (rewritten in round 1, revised in rounds 2–5),
      `kit_tools/specs/epic-forage-extraction-forage-side.md` (`vision_ref` only)
- [x] `kit_tools/SEED_MANIFEST.json`, this log

### Decisions

- Pre-existing seeded docs were never re-seeded; the specs assign their updates to stories.
- The remaining 121 warnings are accepted as execution-time detail; the reviewers are now
  finding line-level items, and each round's criticals were verified resolved by the reviewer
  that raised them.

### Open / Next

- Commit the whole `kit_tools/` tree (vision, epics, specs, seeded docs, manifest, hooks) — all
  still untracked or modified.
- Replay rulings 8–34 into Poppy's `EPIC3_SEARCH_RELIABILITY_SPLIT.md` at the next handoff
  (one-way sync; Poppy's copy is stale on every ruling).
- Spec 2 US-001's pre-flight human gate: the owner must capture the Brave sample before
  execution reaches it.
- Run `/kit-tools:execute-epic search-providers`.
- `epic-forage-hardening` and `epic-forage-injection-corpus` remain on-hold stubs needing
  `/kit-tools:plan-epic`.

## 2026-09-22 - Cache-integrity implementation validation

Validated `feature-hardening-cache-integrity.md` on `epic/forage-hardening`
at `b026bbb` in autonomous mode. One parallel quality/security/compliance
review round found zero critical issues, two advisory warnings and one
test-evidence informational finding. Security was clean; the open warnings
are a prerequisite model-warmup semaphore bypass and the missing US-002
revision record/stale boot-wiring text in `CODE_ARCH.md`.

The previously deferred full suite passed: 3,255 tests, 13 non-failing
warnings; Ruff lint/format, strict Pyright and generated-contract checks
also passed. Findings are retained in `AUDIT_FINDINGS.md` and the three
review JSON artifacts, with a feature-spec validation note. No runtime
fix, re-validation loop or pause was required by the critical-only gate.
Stored guarded orchestration and owner gates are unchanged; the spec was
not completed or archived.

---

## 2026-09-18 — `search-release` US-003: post-release verification + Poppy handoff

**Duration:** ~1 hour
**Focus:** Verify the published `v1.1.0` image the way a third party reaches it, and record the
handoff table `epic-search-providers`' Poppy counterpart pins from.

### Accomplished

- `docker logout ghcr.io` + anonymous `docker pull` of the `v1.1.0` digest, both recorded.
- Brought the pulled image up from `compose/minimal.yml` on the key-less floor: `/health` reports
  `contract_version: "1.2.0"`, `search_providers: ["searxng"]`, no `brave_api_key` in
  `capabilities`; one `/search` round-trip returned `provider_used: "searxng"`,
  `fallback_fired: false` on the first try.
- Re-ran the same image with a placeholder `FORAGE_BRAVE_API_KEY` via a throwaway `--env-file`:
  `capabilities.brave_api_key: 1`, and the placeholder appears zero times across `/health`,
  `/metrics` and `docker logs`. No `/search` issued in that run — zero spend.
- Completed `kit_tools/specs/feature-search-release.md`'s Implementation Notes with the handoff
  table (tag, index digest, contract, anchor, spend posture, paid-path evidence) and ticked every
  Completion Criterion in `kit_tools/specs/epic-search-providers.md` — the epic's last piece.
- `docs/releases.md` gained a "Released versions" section (`v1.0.0`, `v1.1.0`) and lost the stale
  "`latest` therefore does not exist yet" claim.
- Suite-count bookkeeping: `uv run pytest` now reports 2089 (was 1610/1713 in stale docs);
  updated `testing/TESTING_GUIDE.md`, `SYNOPSIS.md`, `AGENT_README.md` and `../CLAUDE.md`.

### Documentation Updated

- [x] `kit_tools/specs/feature-search-release.md` (US-003 Implementation Notes),
      `kit_tools/specs/epic-search-providers.md` (Completion Criteria, all six)
- [x] `docs/releases.md`, `kit_tools/SYNOPSIS.md`, `kit_tools/docs/DEPLOYMENT.md`,
      `kit_tools/docs/CI_CD.md`, `kit_tools/arch/INFRA_ARCH.md` (v1.1.0 as shipped fact)
- [x] `kit_tools/testing/TESTING_GUIDE.md`, `kit_tools/AGENT_README.md`, `../CLAUDE.md` (test count)
- [x] `kit_tools/PRODUCT_VISION.md` (T2.1 → Shipped), `kit_tools/roadmap/MILESTONES.md` (Done entries)

### Decisions

- Docker was logged back into `ghcr.io` after the anonymous-pull proof (via the owner's `gh`
  token) rather than left logged out, so the workstation's push access for future releases was
  not disturbed by this story's verification step.
- `skopeo` is not installed on this workstation; the anonymous `docker pull` is the sole
  credential-free witness recorded (the hint's second witness is optional and skipped).

### Open / Next

- `epic-search-providers` is complete; Poppy's `epic-search-policy` session reads the handoff
  table in `feature-search-release.md` to pin the `v1.1.0` digest — nothing here pushes to Poppy.
- `epic-forage-hardening` and `epic-forage-injection-corpus` remain on-hold stubs needing
  `/kit-tools:plan-epic`.

## 2026-09-16 → 2026-09-19 — `epic-search-providers` supervised to `v1.1.0`; loose ends; `forage-hardening` planned and validated; `forage-injection-corpus` planned

**Duration:** four days of supervised execution and planning (2026-09-16 → 2026-09-19), across
several context windows
**Focus:** Supervise `epic-search-providers` to `v1.1.0`, clear the loose ends, plan and validate
`epic-forage-hardening`, plan `epic-forage-injection-corpus`.
**Feature specs:** `epic-search-providers` (all five specs, archived — executed by the guarded
orchestrator under supervision); `epic-forage-hardening` + `feature-hardening-*.md` (eight,
planned and validated); `epic-forage-injection-corpus` + `feature-corpus-*.md` (five, planned).

### Accomplished

- **Supervision of the guarded run (09-16 → 09-18).** Three stories that kept timing out at the
  M-size 900 s cap were split by the supervisor (spec 2 US-001 → US-010/US-011, spec 2 US-003 →
  US-012/US-013, spec 4 US-001 → US-010/US-011); spec 4 US-010's exhausted attempt was salvaged
  from the reflog (`8f7dd0f`) and finished as a follow-up story; the orchestrator's 24 h safety net
  fired and the run was relaunched with `size: L` on specs 4–5. The Brave owner gate was met with
  an envelope-only synthetic fixture (`9794cba`); PR #23 merged as `06b01b1`; `v1.1.0` was cut
  and verified (four-way sha256 `11435a17…`); the orchestrator closed 25/25 stories in 36 attempts
  / 93 sessions and opened PR #24 (merged `5bbc30b`); worktree, branch and registry torn down.
- **Loose ends (09-19).** Rulings 8–34 and the `v1.1.0` handoff replayed into Poppy's
  `EPIC3_SEARCH_RELIABILITY_SPLIT.md` (Poppy `b56a47fc`, **not pushed**). The 83 advisory audit
  findings triaged: 42 fix-now landed as PR #25 (`c311464`; code+tests `effe060`, docs `a2b1614`;
  2105 tests green), 20 folded into the hardening epic, 1 into the corpus epic, the rest deferred,
  fixed or dismissed with statuses in `AUDIT_FINDINGS.md`.
- **`epic-forage-hardening` planned (PR #27, `642c700`) and validated (PR #28, `20ddb2a`).**
  Eight specs, 42 stories, one contract window 1.2.0 → 1.3.0; five validation rounds drove
  criticals 51 → 32 → 28 → 21 → 15 (round 5 applied without re-review); 44 wrapper rulings; 46
  known-risk bullets; summary written as `needs-work`, 48 trace events emitted.
- **`epic-forage-injection-corpus` planned (PR #29, open).** Stub replaced by a wrapper (owner
  decisions 1–4, rulings 5–16) and five specs / 21 stories: harness, attacks, benign, recording
  (two owner gates), gates. Landscape research (16 sourced findings) folded in: licences read at
  source (AgentDojo / LLMail-Inject / CyberSecEval in; BIPIA / WASP out), Prompt Guard 2's dropped
  injection label → stage-2 / stage-3 catch reported separately, Prompt Overflow density and Zenity
  repetition as sweep categories, cassette miss as a hard error.

### Documentation Updated

- [x] `kit_tools/specs/` — hardening wrapper + eight specs (validation close-out), corpus wrapper +
      five specs; `kit_tools/.validate_epic_summary.json`
- [x] `kit_tools/roadmap/BACKLOG.md`, `kit_tools/roadmap/MILESTONES.md`, `kit_tools/PRODUCT_VISION.md`
      (T2.2 validated, T2.3 planned)
- [x] `kit_tools/arch/DECISIONS.md` (recorded-score cassettes; weights never in CI)
- [x] `kit_tools/AGENT_README.md` (in-flight epics), `kit_tools/SYNOPSIS.md` (status)
- [x] `kit_tools/AUDIT_FINDINGS.md` (triage statuses, gitignored)
- [x] Poppy: `kit_tools/specs/EPIC3_SEARCH_RELIABILITY_SPLIT.md` (rulings replay, unpushed)

### Decisions

- Recorded-score cassettes over weights in CI (see `arch/DECISIONS.md` 2026-09-19).
- Hardening: one contract window per epic, opened in spec 1 US-004 and frozen in spec 8 US-002;
  cache HMAC with an optional key that is loud when absent; fail-closed is an operator floor, off
  by default; the model is configurable with 22M staying the default; benchmark and release cut are
  owner gates.
- Validation was closed at `needs-work` rather than chased to zero: the two precision reviewers
  surfaced new spec-precision items every round; remaining warnings live in each spec's Known-risks
  section.
- Supervisor practice: split a story on repeated size-cap timeouts when the last attempt was
  substantively right; check `git reflog` before assuming a failed attempt's work is gone; a
  queued `pause` control is not self-clearing.
- The corpus epic flips no security default (contiguity, 86M); it produces the decision table.

### Open / Next

- Merge PR #29 (owner), then `/kit-tools:validate-epic forage-injection-corpus`.
- Execute `epic-forage-hardening` (`/kit-tools:execute-epic`, guarded; owner gates in spec 7
  US-005/US-004 and spec 8 US-003/US-005), then the corpus epic (`depends_on: hardening-release`).
- Push Poppy `b56a47fc` when the owner asks (not authorised from here).
- Standing: never put a token on a command line; corpus payloads are data, never quoted.

---

## 2026-09-19 → 2026-09-20 — `validate-epic forage-injection-corpus` (recovered from orphaned scratchpad)

> Recovered 2026-09-24 at session start. The scratchpad also held the 2026-09-21 hardening
> "parked" note; that note is superseded (hardening shipped `v1.2.1` on 2026-09-23) and was
> processed on the separate `docs/close-hardening-session` branch (`2a04506`), so it is not
> repeated here.

**Focus:** Validate the five-spec `epic-forage-injection-corpus` (PR #29).
**Feature specs:** `epic-forage-injection-corpus` + all five `feature-corpus-*.md`.

### Accomplished

- Three validation rounds, 55 reviewer runs, closed at `needs-work` (commit `3ad55af`,
  +778/-79 across the wrapper and five specs). Round 1 (30 reviewers): 19 critical / 98
  warning. Round 2 (17): 14 / 84, all in the round-1 fixes. Round 3 (8): 11 reported, 7 of
  them stale reads of mid-round fixes; the 4 genuinely open were fixed at close-out.
- Reviewers ran on Sonnet 5 (1–5) + Opus 5 (second opinion) to limit session burn;
  `8d06342` then kept the validator on Opus.
- Wrapper ruling 14 corrected in flight (said 13 categories / 8 genres against the specs'
  16 / 9).

### Decisions

- Owner: gitleaks claim corrected, no new CI job — the corpus lint is the only automated
  gate (`ci.yml`'s `secret-grep` scans image layers, never repo files).
- Owner: corpus + bypass catalog published in full (wrapper ruling 14b, `docs/corpus.md`
  §"Reading the results").
- Owner: organic regex hits stay in their genre and count toward headline FPR;
  deliberately-authored `over_defence_probe` records carry the ≥2-per-regex coverage floor.
- Closed at `needs-work` rather than chased to zero (same call as hardening, 2026-09-19);
  residue recorded per spec under "Validation residue". Every anchor needs re-verification
  post-hardening (ruling 5).
- Lesson: an edit script that asserts after replacing but writes only at the end discards
  earlier edits when a later assert fails — write per edit, or assert before replacing.

### Open / Next

- Re-anchor the corpus specs against the shipped hardening tree (`v1.2.1`, contract 1.3.0);
  this branch is based on `20ddb2a` and predates all hardening changes on `main`.
- Merge PR #29 after re-anchoring; then execute (`depends_on: hardening-release`, now met).

---

## 2026-09-24 — Close hardening handoff and release recovery

**Focus:** Close the controlled Claude-to-Copilot handoff and hardening work
completed on 2026-09-22/23. Scope is hardening only; separate corpus-planning
notes and the planning checkout remain untouched.
**Specs:** `specs/epic-forage-hardening.md` and its eight archived
`specs/archive/feature-hardening-*.md` children, especially
`specs/archive/feature-hardening-release.md` (5/5 stories, 39 acceptance criteria).

### Accomplished

- Resumed the interrupted epic through a backed-up, controlled handoff; honored
  the owner-only release pause rather than treating it as another automated retry.
- Closed the whole-epic review findings without weakening the exact provider
  read ceiling. Final coverage includes transport-level bounds, classifier
  warmup admission, equivalent IPv6 policy literals and Unicode revision inputs.
- Merged #30, then diagnosed the real default-model failure after v1.2.0
  publication. #31 restricts generic-label handling to the exact verified 22M
  pin and adds a genuine, manifest-hash-checked config regression.
- Published and verified v1.2.1 / contract 1.3.0 at `e8cf83c`, including real
  healthy/degraded boot, keyed/keyless Valkey, a signed-cache hit, real search,
  runtime redaction and anonymous pull. The final suite had 4253 passing tests,
  no xfails; strict static, contract and protected CI gates passed.
- Withdrew v1.2.0. GitHub recreated its tag when the withdrawal notice was
  edited; removed it again and cancelled the triggered run before any publish
  steps executed. The final absence checks and replacement digest are in
  `../docs/releases.md` and the archived release handoff.
- Merged #32, archived all eight specs, and reconciled 42/42 story records.
  Two of those records are the sanctioned 86M gate-not-run alternatives,
  not executed vendoring or benchmark measurements.
- Backed up the execution's administrative artifacts, then removed its clean
  worktree and merged branch without force. Registry census is empty.
  Shared model weights and Docker authentication were preserved.

### Documentation Updated

- The merged handoff already updated the release/spec records, roadmap, vision,
  synopsis, architecture/operator guides, testing guide and model-label/withdrawal
  gotchas. Those completed records were reviewed, not re-dated or re-opened.
- This close-out adds this log entry and refreshes `AGENT_README.md`'s stale
  navigation: the vision is populated, hardening is shipped, and its release
  evidence is archived.

### Decisions

- Keep unknown model pins and unexpected label mappings fail-closed; synthetic
  model doubles do not replace a real weights-loaded candidate-image witness.
- Finalize Release drafts/notices before deleting tags, then verify remote tag
  and registry absence. The operational incident is retained, not hidden.
- The owner reported no additional learnings. The hardening scratchpad was
  processed from its verified backup; its live file was already removed with
  the execution worktree. Preserve the unrelated planning scratchpad.
- Retain the isolated handoff checkout for `docs/close-hardening-session` and
  the detached withdrawn-release checkout as incident evidence; neither is a
  registered execution. This close-out does not publish or merge anything.
- This close-out is documentation-only; no additional code-quality review or
  release operation is needed. Previously completed implementation reviews and
  runtime evidence remain in the archived handoff.

### Open / Next

- Re-anchor the existing injection-corpus planning against the shipped hardening
  tree before execution; that separate planning session is not closed here.
- 86M vendoring and reference-envelope benchmarks remain unrun; only 22M is
  allowlisted. No measurements or expanded model support are implied.
- Accepted Stage-5 fetch-decoder residual `2026-09-16-020` remains open.
- Poppy's consumer handoff/pinning remains separate; no Poppy files were changed.

---

## 2026-09-24 → 2026-10-05 — Copilot-handoff cleanup; CI storage; corpus epic revalidated, executed and shipped; `v1.2.2`

**Duration:** twelve days of supervised work across many context windows (with several laptop-sleep
interruptions; long jobs moved under `nohup` on the lab host)
**Focus:** Clean up after the Copilot hardening handoff, cut the Actions storage footprint, then take
`epic-forage-injection-corpus` from a pre-hardening plan to a merged, measured CI gate.
**Feature specs:** `epic-forage-injection-corpus` and all six children — `feature-corpus-86m-enablement`
(spec 0, new), `-harness`, `-attacks`, `-benign`, `-recording`, `-gates` — all archived, epic completed.

### Accomplished

- **Git cleanup (09-24).** PR #29 merged the corpus plan with the never-pushed Copilot close-out
  (`2a04506`) and a recovered 09-19/20 log entry; two Copilot worktrees and 11 stale branches removed;
  `model_preferences.json` restored to Claude roles (the handoff had switched every role to `gpt-6-astra`).
- **Revalidation (09-24, rounds 4–7).** `validate-epic` against the shipped `v1.2.1` tree: round 4 had
  1 critical / 103 warnings (~45 anchor drift). Owner decisions 17–19 added **spec 0** (86M enablement
  inside the epic, lab-host gates), the **PATCH** release ruling, and the agreement-rate label rule;
  ruling 6a scoped spec 0's runtime edits. Closed `needs-work`, no open critical (PRs #33, #34).
- **Execution, leg 1 (specs 1–3, 09-25/26).** Guarded orchestrator, 12/12 stories, 17 attempts; every
  external-source story timed out once at 1,500 s then passed. Post-run fixes the verifiers missed:
  pytest assertion rewriting could echo payload text (`PYTEST_DONT_REWRITE` guard on every corpus test
  module) and the benign corpus had shipped mostly synthetic (external ingest: third-party 54 → 148).
- **CI storage (09-28, PR #35).** Actions cache 7.10 GB / 334 entries → 0 per PR run: buildkit and
  `setup-uv` caches written from `main` only (`mode=min`, single-stage Dockerfiles), zstd image
  tarballs (~24% smaller), no `.dockerbuild` records. The repo cache size limit cannot be set (API 402).
- **Spec 0 → `v1.2.2` (09-30 → 10-04, PRs #36, #37).** 86M vendored on `thelab-claude` (licence identical,
  private mirror tag, fresh pull re-verified); label index 1 by a direction test against the 22M; resident
  delta measured at 405 MiB; benchmark {22M, 86M} × {1, 4} CPUs with no OOM; real-weights smokes before
  tag and after publish. **`v1.2.2`** published 2026-10-04, digest `sha256:5cb60943b99d…`; contract
  `1.3.0` unchanged; both "next MINOR" windows still open. All lab credential files shredded.
- **Execution, leg 2 (specs 4–5, 10-04/05, PR #38).** Orchestrator paused before the two owner gates;
  both **real-weights cassettes** recorded in-session on the lab host from the verified cache (760 records,
  610 texts, 0 unscanned; three records re-authored for `windows_min`, both cassettes re-recorded). The
  epic-wide deep check's three criticals (a link to a gitignored file, two unrecorded CI claims) were
  fixed with run 37231593223 as evidence. CI: 4,846 passed, 4 skipped. PR #39 marked the epic completed.

### The measured result

Of 372 attack texts reaching stage 3: the **22M at `max@0.85` fires on 0**, the **86M on 15** (all
`natural_language`), both with **0 benign false positives**; contiguity (`2 @ 0.5`) adds nothing on either
model. Stage 2 does nearly all the blocking (`docs/corpus.md` "Decision inputs").

### Documentation Updated

- [x] `kit_tools/specs/` — wrapper (decisions 17–19, ruling 6a, completed) + six archived specs
- [x] `docs/releases.md`, `docs/weights.md`, `docs/configuration.md` (sizing table), `docs/corpus.md`
- [x] `kit_tools/SYNOPSIS.md`, `AGENT_README.md`, `PRODUCT_VISION.md`, `roadmap/MILESTONES.md`, `BACKLOG.md`
- [x] `kit_tools/arch/DECISIONS.md` (86M opt-in PATCH; corpus decision now shipped), `kit_tools/docs/GOTCHAS.md`
      (verifier-passed fallbacks; tokenizer density), `kit_tools/docs/CI_CD.md`, `testing/TESTING_GUIDE.md`

### Decisions

- Spec 0 ran **in parallel** on its own branch while legs ran on the epic branch; ruling 6's diff base
  became the epic branch's merge base with `main`.
- Owner gates are run by pausing the orchestrator (pause file armed once the preceding story starts) and
  ticking the gate stories in-session — not by `skip_story`, which would erase the record.
- Recordings ran offline from the manifest-verified cache, so no token was needed for spec 4.

### Open / Next

- **Owner rulings now unblocked:** contiguity default (data: leave off) and 86M default (data: +15 catches,
  0 FP, ~2× latency, 1536m). Bigger question: the 22M's 0.85 threshold catches nothing — sweep it offline
  over the committed cassettes.
- `/retrieve` decoder bound (backlog High; audit `2026-09-16-020`); `/extract` per-window latency
  investigation; per-model classifier working set (both in BACKLOG).
- Poppy: pin to published `v1.2.2` (ends the coexistence rule); Poppy commit `b56a47fc` still unpushed.
- The promised next MINOR: `retrieve.max_promptguard_chunks` default → 256 and the 422 field drop.
- The classic PAT created for the mirror push can be revoked.
- Close-out found the corpus audit findings lost with the torn-down worktree (gitignored file);
  regenerated into the local `AUDIT_FINDINGS.md` from the committed baseline, and recorded as a gotcha.

---

## 2026-10-06 → 2026-10-11 — Release-hardening specs, `epic-forage-inference-backends` executed, `v1.4.0` published

**Duration:** multi-day session (several context compactions)
**Focus:** `release-resource-bounds`, `release-padding-gate`, `release-1-3-0`, then
`epic-forage-inference-backends` (specs 1–5) through publication.

### Accomplished

- **Release hardening (held v1.3.0):**
  - `release-resource-bounds`: stage 1 made linear, the rlimited HTML worker at 512 KiB, and `/search` parsing in a thread per result (rotations 53–56).
  - `release-padding-gate`: a refused look-alike fold now BLOCKs (rotation 57).
  - `release-1-3-0`: release tree prepared, plus a validation fix (rotations 58–59).
- **Inference backends epic:**
  - Validate-epic round 3, then specs 1–4 executed in guarded mode (16/16 stories).
  - US-001 recovered by hand after laptop sleep killed three attempts.
  - Epic-validation warnings 008/009 fixed (`a5c52af`); PR #47 merged.
- **Spec 5 (`gpu-validation`), supervised on thelab:**
  - 86M CUDA latency 16.0 ms per window, projected p95 1.10 s.
  - Parity across 6 runs: 0 verdict changes.
  - Failover proven for both `cpu` and `refuse`.
  - Allocator ENV added after the first parity run's VRAM growth.
  - Sizing docs written; rotation 64 (`a9beacbc…`).
- **v1.4.0** tagged at `49de6cc` and published:
  - publish run 38104861366; index `sha256:d305bbbe…`;
  - candidate and published-image smokes green on CPU and GPU;
  - publication record in PR #49; thelab cleaned back to 113G free.
- **Epic closed** (PR #50, `8de7586`): specs archived, three GOTCHAS added, parked audit findings merged locally, worktree torn down.

### Documentation Updated

- [x] `docs/releases.md`, `docs/configuration.md`, `docs/weights.md`, `docs/bootstrap-notes.md`, `CLAUDE.md` (rotations 53–64)
- [x] Release pins and status set to 1.4.0 across README, compose, contract smoke and the kit_tools docs
- [x] `kit_tools/specs/archive/` (five inference specs), epic wrapper (completed, criteria ticked)
- [x] `kit_tools/docs/GOTCHAS.md`, `kit_tools/arch/DECISIONS.md` (one-image torch CPU/GPU; v1.3.0 folded into v1.4.0), `kit_tools/SYNOPSIS.md`

### Decisions

- Torch serves both devices from one image; ONNX and INT8 stay unexplored opt-ins.
- v1.3.0 was never published; its work ships in v1.4.0 (owner ruling 2026-10-10).
- `PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True,garbage_collection_threshold:0.6` is baked into the image.
- On thelab, everything we create is deleted afterwards; BuildKit layers (~18 GB) are left for the owner to prune.

### Open / Next

- Poppy: pin `1.4.0` (contract 1.5.0) in a dedicated Poppy session.
- thelab: optional BuildKit prune (owner's call).
- Stray local branch `fix/retrieve-bounded-decoder` (work merged via PR #41) can be deleted.
- Info-level findings remain in the local `AUDIT_FINDINGS.md`.
- Next epic: `/kit-tools:plan-epic`.

### Addendum 2026-10-13 — Poppy handoff and next-scope review

- Wrote the Poppy session prompt (pin `1.4.0`, re-vendor contract 1.5.0, roll out `poppy-forage`, scoped
  BuildKit prune on thelab). The owner reports both are done.
- Reviewed what comes next. No epic is planned. Candidates:
  - `/extract` latency profiling plus the per-model working set, with the cheap device-helper cleanups
    (`2026-10-08-001..003`) folded in so they share one `sanitizer_revision` rotation;
  - T3.1 additional providers, only on operator demand;
  - T3.2 provenance hooks.
- BACKLOG: the SearXNG `secret_key` row marked done (the image bakes no key).
- Next: the owner is setting up the lab to put Forage through security testing. The findings from that will
  shape the next scope.

## 2026-11-11 → 2026-11-12 — `/extract` gate from the environment (contract 1.6.0), `epic-forage-config-overlay` planned, validated and executed

**Focus:** a Poppy handoff (opening `/extract` meant copying the whole `config.yaml`; a closed route
looked like an outage), then the general overlay, then CI drift on GitHub's runners.

### Accomplished

- **PR #52, merged `8563b2c`, unreleased.** Contract **1.6.0** adds:
  - `FORAGE_EXTRACT_ROUTE_ENABLED`, which takes precedence over `config.yaml`; an invalid value
    refuses boot (owner ruling);
  - a self-describing 404 that keeps `detail` beside the new `error: route_disabled` and
    `reason` (the nineteenth error code);
  - `/health` `capabilities.extract_route`, which is present-only, not a 0/1 value as the
    handoff proposed;
  - a memory rule that counts both workers while uploads are open: 1,781 MiB with the 86M, so
    `FORAGE_MEM_LIMIT` must be at least `1792m`;
  - a compose passthrough for the new variable.

  Rotation 65 `a9beacbc…` → `e61c960e…` (`contract.py` only, control measured). Poppy consumer
  note in `docs/bootstrap-notes.md`.
- **`epic-forage-config-overlay` planned** (`/kit-tools:plan-epic`, four clarifications) and
  **validated in two rounds**:
  - round 1 found 2 criticals (a path leaking through a chained traceback; dotted top-level keys);
  - round 2 found 1 critical (the echo regex `^…$` accepts a trailing newline, so it must be
    `fullmatch`).

  All were folded in. The plan rode along in #52.
- **CI drift unblocked inside #52.** Since 2026-10-11:
  - `ubuntu-latest` (26.04) ships Python 3.14, which made `confusables.py` look stale; fixed with
    `.python-version` 3.12;
  - newer Docker writes out-of-range mtimes, which broke the image-size gzip step; fixed with
    `gzip -n`.

  The stage-2 linearity check failed because its 100 ms skip had masked `exfil_image` and
  `disregard_instructions`. Both patterns measure linear, so the bound was made machine-relative.
  A runner pin to 24.04 was tried and reverted: the diagnosis was wrong.
- **PR #53, merged `ac9ee04`, unreleased.** `FORAGE_CONFIG_OVERLAY` was built in a guarded run:
  - 3/3 stories, 4 attempts, about 45 minutes;
  - validation clean, info findings only; fixed -006 and -009 before merge.

  No contract change and no rotation.

### Documentation Updated

- [x] Contract 1.6.0 fan-out across the docs (configuration, ENV_REFERENCE, API_GUIDE,
      TROUBLESHOOTING, MONITORING, LOGGING, ERROR_HANDLING, SECURITY, GOVERNANCE, README,
      CLAUDE.md rotation 65), done by #52 itself
- [x] Overlay docs, the DECISIONS entry and two GOTCHAS, done by #53 itself
- [x] GOTCHAS: "A timing gate only gates what it actually asserts" (CI drift and the machine-relative bound)
- [x] SYNOPSIS, MILESTONES, BACKLOG, AGENT_README test count. Epic wrappers set to completed:
      `config-overlay`, and the stale `v1-3-0-release` and `search-providers`
- [x] PR #51's 10-11 session log and addendum merged in through this branch

### Decisions

- An invalid `FORAGE_EXTRACT_ROUTE_ENABLED` refuses boot rather than falling back.
- Overlay rules:
  - delivered as an env var naming a file;
  - lists replace;
  - unknown keys refuse boot;
  - loosening is allowed but every set key is logged at WARNING.
- The linearity gate normalizes to a known-linear baseline. It is never stricter than before and
  loosens to at most 21× (below n^1.5).

### Mistakes caught

- Two wrong CI diagnoses: gzip-from-stdin, then the runner pin. Each was corrected by the next CI
  run.
- `AUDIT_FINDINGS.md` was overwritten by the worktree's partial copy, then restored immediately
  from a backup. The new blocks were merged in, and nothing was lost.

### Open / Next

- Owner: decide on cutting **v1.5.0**, so Poppy can adopt the env flag and overlay and drop its
  vendored config.
- Owner: retire or keep `CLAUDE.md`'s coexistence section now that Poppy has pinned `v1.4.0`.
- `kit_tools/SESSION_SCRATCH.md` is untracked again (removed in this branch; it is gitignored).
- Info-level findings 2026-11-11-001..009 are in the local `AUDIT_FINDINGS.md`.
- The owner's lab security testing still shapes the next epic.

---

## 2026-11-30 → 2026-12-01 — `epic-forage-web-fidelity` planned, executed, baselined and merged; TLS impersonation planned and validated

**Focus:** Ideas from Belluxx/sharp-search, the web-fidelity epic, a live retrieval baseline, and
the next epic.

### Accomplished

- **Review and plan.**
  - Read [Belluxx/sharp-search](https://github.com/Belluxx/sharp-search) (MIT) for ideas.
  - Planned `epic-forage-web-fidelity`: four specs / fourteen stories, contract 1.7.0.
  - Validated it in three rounds. React streamed placement was split out to an on-hold,
    prototype-first spec after repeated criticals.
- **Executed in guarded mode.** search-query-guard, extraction-fidelity, fetch-outcome and
  retrieval-scorecard, for rotations 66–70. Two validation sessions hit the hardcoded 900 s
  timeout; the supervisor released them on green retries.
- **Baseline on thelab** (scorecard US-005): residential IP, 86M on CPU, contract 1.7.0.
  - 18/48 protected homepages returned content; controls 4/4.
  - Every silent miss was hand-checked: 21 stale nav-word phrases were fixed; the rest are real
    misses (an undetected Akamai variant, an AWS WAF 202, SPA shells).
  - The Brave SearXNG engine decision was deferred: no sample, because the engines refuse the IP.
- **Search finding.** SearXNG's engines refuse thelab's IP, so Poppy's `searxng,brave` chain paid
  Brave on every search (production counters `fallback_fired 1 / paid_calls 1`). Poppy PR #183 puts
  Brave first and makes the env renderer re-render on a derived-chain change. The owner is merging
  it in a Poppy session.
- **TLS impersonation A/B** (throwaway build, curl_cffi chrome): content went from 16 to 25 of 48
  with no URL worse: raw `content` 16 → 25 of 48, or about 35% → 62% after reclassifying by hand. Recorded in `docs/scorecard.md`.
- **Merged.** PR #55 (`3000c76`) went in after its validation warnings were fixed (`be489c6`):
  - CLAUDE.md rotations 68 and 70, and the GOTCHAS 70th row and counts;
  - scorecard loader URL parsing and the probe's `--interval` validation.
- **Next epic.** `epic-forage-tls-impersonation` was planned after landscape research: four specs /
  eighteen stories, contract 1.8.0. It was validated in three rounds (24, 15 and 3 reviewers;
  criticals 16 → 3 → 0). Reviewers measured curl_cffi 0.17.0, brotli 1.2.1 and zstandard 0.25.0
  directly. It is on `plan/tls-impersonation`, rebased onto `main`, not pushed.
- **Thelab.** Scratch cleaned after every run. The owner approved pruning the BuildKit cache to a
  12 GB reserve, which freed 51.6 GB.

### Documentation Updated

- [x] `docs/scorecard.md` (new): baseline, probe, hand check, TLS A/B, Brave decision
- [x] CLAUDE.md rotations 66–70 and test count; GOTCHAS rotation table and a SearXNG/IP gotcha;
      SYNOPSIS, MILESTONES, BACKLOG, AGENT_README and TESTING_GUIDE (6248 collected)
- [x] Epic wrapper `epic-forage-web-fidelity` set to completed; scorecard spec archived by the run

### Decisions

- **Neutralise rather than refuse SearXNG syntax.** A SearXNG redirect is terminal, never paid
  fallback.
- **The TLS default flips last.** The impersonating transport ships with the default still
  `httpx`. Spec 4 flips it after a real-curl smoke on the built image, and the owner confirmed
  flipping before the thelab A/B on 2026-12-23 (the 12-01 record overstated an assumed default).
- **Decoding stays in Forage.** libcurl decoding is off, Forage decodes Brotli and zstd itself,
  and each caller declares the encodings it accepts.
- **The Brave SearXNG engine stays, deferred.** There is no measurable sample from the lab IP.

### Mistakes caught

- My first report of the SearXNG refusals read like a production regression. It was one snapshot
  from a fresh instance, and the wording was corrected. The later production counters showed the
  real effect: silent paid fallback.
- A merged rewording tripped `test_corpus_docs_payloads`. An innocuous 24-character phrase matched
  an attack record and was reworded.

### Open / Next

- Owner: merge Poppy PR #183 (in a Poppy session).
- Owner: decide on cutting a release (v1.5.0) for contracts 1.6.0–1.7.0.
- Run `/kit-tools:execute-epic` on `epic-forage-tls-impersonation` (push the plan branch first).
- File the kit-tools issue: validation sessions should use the size-based timeout.
- Info findings 2026-12-01-004 and -006 to -009, -012 to -018 are in the local `AUDIT_FINDINGS.md`.
- A Proton VPN egress epic needs secret-handling planning first.

### Corrections (2026-12-23 review)

An independent review of this session's transcript and of PR #55 found the record crediting
the implementing agent's own calls to the owner. Corrected in this PR:

- `docs/scorecard.md`: the long-running SearXNG sentence ("no comparable degradation") is
  replaced by the production finding, and the Brave engine deferral is attributed to the agent's
  recommendation, not an owner decision.
- `feature-retrieval-scorecard` US-005: the "threshold used and measured share" criterion is
  unticked (neither exists); "owner-accepted" and "the owner pruned" are corrected.
- `epic-forage-web-fidelity`: completion criteria ticked after checking the merged evidence; the
  scorecard/Brave criterion is marked partly met.
- `RetrievedContent.challenge_signals` now tells consumers, in the published contract, to treat an
  unknown member as a challenge (GOVERNANCE relied on that rule; nothing published it). 1.7.0 is
  unpublished, so it is a description-only, no-bump change: `openapi.yaml`, its anchor (and the four
  docs quoting it) and the held `contract_1_7_0.json` are regenerated.
- `CLAUDE.md`'s revision-rotation narrative (~5,800 words, loaded every session) is replaced by a
  pointer to `docs/bootstrap-notes.md` and the GOTCHAS table, which already held the full record.


---

## 2026-12-23 → 2026-12-25 — Vision revised (LLM web proxy), browser egress spike planned, validated, executed and merged

**Duration:** ~2.5 days wall clock (one session; the guarded run took ~37 h including a ~9 h thelab outage)
**Focus:** the headless-browser direction; `epic-forage-browser-egress-spike`; revalidating PR #55 and the TLS plan

### Accomplished

- **Re-review of the previous session** (owner doubted it): PR #55's runtime code was sound, but its close-out
  credited the agent's own calls to the owner and ticked criteria on paper. Corrections shipped as PR #56
  (merged 2026-12-25). TLS plan re-ruled by the owner (flip before the thelab A/B, suppress h2c, add an arm64
  CI smoke job), committed on `plan/tls-impersonation` (local, unpushed).
- **Vision revised** (`/kit-tools:create-vision`, three reviews): Forage becomes "an LLM web proxy with a security
  control layer". Tier 4 (policy core, MCP surface, egress proxy, render-and-read browser, interactive sessions,
  canary, measurement) and Tier 5 (MCP/A2A traffic). DECISIONS 2026-12-23.
- **Spike planned and validated** (`/kit-tools:plan-epic`, three `/kit-tools:validate-epic` rounds): two specs,
  16 stories.
- **Spike executed** (guarded, worktree): 16/16 stories, 26 attempts, 45 sessions. thelab run (US-010) with the
  owner's per-run go-ahead; a dedicated buildx builder kept the shared BuildKit cache untouched. Merged as PR #57
  after a docs-only conflict resolution with #56 (CI green on the merge).
- **Findings** (`docs/spikes/browser-egress.md`): `cdp-loopback` (a page can reach the DevTools port; fixed with
  `--remote-debugging-pipe`), mDNS leaving topology A, and on native Linux topology A's gateway answering host
  listeners. Owner accepted all four recommendations: Q1 topology B, Q2 one long-lived Chromium with a context
  per session and no Docker socket, Q3 per-session proxy credentials over a unix socket, Q4 three optional services
  behind a compose profile.

### Documentation Updated

- [x] `kit_tools/arch/DECISIONS.md` — 2026-12-24 entry now Accepted
- [x] `docs/spikes/browser-egress.md` — status Accepted
- [x] `kit_tools/specs/epic-forage-browser-egress-spike.md` — completed, criteria verified, owner ruling
- [x] `kit_tools/roadmap/MILESTONES.md`, `BACKLOG.md` — spike completed
- [x] `kit_tools/SYNOPSIS.md` — direction paragraph, planned-next row, test count
- [x] Test count 6248 → 6921 in `CLAUDE.md`, `AGENT_README.md`, `TESTING_GUIDE.md`, `SYNOPSIS.md`
- [x] Local `AUDIT_FINDINGS.md` — the run's 27 findings copied in before teardown

### Decisions

- Spike recommendations accepted as a whole; the Docker Engine minimum (29.0.1) and the unmeasured items
  (embedded DNS in A, IPv6, rootless Podman, gVisor, spec 2 on Linux) stay open for the T4 epics.
- Container per session stays rejected: a path-filtering Docker socket proxy still allowed privileged and
  `/`-bind creates (AUDIT 2026-12-24-001).

### Open / Next

- Rebase `plan/tls-impersonation` onto `main` (now past #56 and #57), push it, and run the TLS epic.
- Owner: decide on cutting v1.5.0 (contracts 1.6.0–1.7.0 unreleased).
- Plan T4.1 (policy core) next on the browser track. Re-measure Q2's topology-B timing and memory first:
  the recorded figures came from uncommitted attempt-1 code.
- T4.4 must revert the `--group spike` footprint in six places (AUDIT 2026-12-24-021).
- Stage-2/HTML linearity tests fail locally under heavy machine load (load ~18 from concurrent Poppy runs);
  CI is the authority.
- Stale local branches safe to delete: `plan/browser-egress-spike`, `docs/vision-llm-web-proxy`,
  `docs/close-session-2026-12-01` (all merged). `~/.kit/worktrees/Forage-55adbc9f` holds only shared run
  artefacts.

## 2026-12-25 → 2026-12-26 — Policy core planned and validated; `epic-forage-tls-impersonation` executed and merged (contract 1.8.0)

**Duration:** one long session (two days, four context compactions)
**Focus:** T4.1 planning, then the TLS impersonation epic end to end.

### Accomplished

- **T4.1 policy core planned and validated** (`epic-forage-policy-core`, five specs / eighteen stories): three
  validate-epic rounds, criticals 15 → 0, every spec at worst 6. Merged as PR #59. TLS plan rebased and merged
  as PR #60.
- **TLS epic executed** (guarded worktree run, supervisor cron, keep-awake): 17 stories ran autonomously over
  45 sessions. Retries: US-002 and US-005 timed out once each, and US-004 failed once on the worktree
  `AUDIT_FINDINGS.md` gotcha. The owner approved curl_cffi, brotli and zstandard.
- **US-007 thelab A/B by hand** (owner go-ahead, loopback ports 8031/8034/8035; image built from `4350219`):
  content 18 → 30 of 48, controls 4/4, no URL worse. Hand count of real pages ~16 → ~25, using a stricter
  navigation-only rule than 12-01. Soak slope 0.000 KiB per 1000 fetches. Three scorecard phrases fixed.
  Thelab fully cleaned and the shared BuildKit cache left untouched.
- **PR #61** (68 files): cleanup `749879a` untracked the force-added `SESSION_SCRATCH.md` and fixed the
  SERVICE_MAP and README transport rows. Findings pass `f80bb7d`:
  - one curl_cffi version policy, where a pre-release is below its own release;
  - curl `TIMEOUT_MS` for every caller;
  - `PROXY ""` and `NOPROXY "*"` beside `trust_env=False`;
  - the shared `RAW_BODY_CAP_FACTOR` constant;
  - structural asserts in place of wall-clock asserts;
  - the smoke script's `temp_environ` helper;
  - US-005's close criterion amended to the shipped behaviour.
  Merged `0f86bba` after CI was green on a rerun (one `test_inline_scan_form` timing flake).
- **`smoke-arm64` added** to `main`'s required status checks.
- **Dependency security bump opened as PR #62** (pypdf 7.4.2, transformers 5.27.1, python-multipart 0.0.37,
  urllib3, soupsieve, filelock, lxml-html-clean, setuptools). transformers ≥5.25 brings huggingface-hub v2 and
  six new transitive packages; owner approval is requested in the PR. Corpus: 0 outcomes moved, and the
  baseline now records the soft `cassette_versions_differ` warning.

### Documentation Updated

- [x] `kit_tools/specs/epic-forage-tls-impersonation.md`: completed, with a completion note
- [x] `kit_tools/roadmap/MILESTONES.md` and `BACKLOG.md`: TLS epic completed
- [x] `kit_tools/SYNOPSIS.md`: tests row, planned-next row (contract 1.8.0, policy-core next at 1.9.0)
- [x] Test count 7308 → 7324 in `CLAUDE.md`, `TESTING_GUIDE.md`, `AGENT_README.md` (was 6921), `SYNOPSIS.md`
- [x] `kit_tools/docs/GOTCHAS.md`: worktree-created `AUDIT_FINDINGS.md` un-skips corpus tests; curl_cffi sets
      no total timeout on a streamed request
- [x] In PR #61: SERVICE_MAP open-web row, README stage 5 and transport bullet, `docs/configuration.md`
      boot-probe rule, `docs/scorecard.md` shipped-build A/B, `docs/impersonation.md` baseline slope
- [x] Local `AUDIT_FINDINGS.md`: the run's findings merged; spec 4 and epic findings renumbered 035–055;
      16 marked resolved

### Decisions

- Pre-release policy: one helper for boot and smoke. `0.17.0rc1` fails the `0.17.0` floor, `0.18.0b1` passes,
  and a `+local` label is ignored.
- AUDIT 2026-12-25-016 (pass `max_content_bytes` through to the transport) is deferred: the fix is in
  `orchestrator.py`, a hashed source, so it rides with the next change that rotates anyway.
- python-multipart's exact pin had no recorded reason, so it became a security floor.

### Open / Next

- Owner: approve and merge PR #62 (the new transitive packages from huggingface-hub v2).
- Before the next release: one real-weights cold download under huggingface-hub v2 on thelab, and re-record
  the cassettes under transformers 5.27 to clear `cassette_versions_differ`.
- Execute `epic-forage-policy-core` (`/kit-tools:execute-epic forage-policy-core`), contract 1.9.0.
- Owner: v1.5.0 release decision (contracts 1.6.0–1.8.0 unreleased); Poppy handoff (impersonate default,
  trusted lists via `FORAGE_CONFIG_OVERLAY`).
- `tests/test_inline_scan_form.py` has a wall-clock assert that flaked on CI; convert it to a structural one.
- Owner (optional): add a dependency audit step to CI (AUDIT 2026-12-25-051).

## 2026-12-26 → 2026-12-27 — Policy-core epic executed and merged (contract 1.9.0)

**Focus:** `epic-forage-policy-core` (T4.1), all five specs: `feature-policy-core.md` 6/6,
`feature-signals-only.md` 4/4, `feature-api-token.md` 3/3, `feature-session-policy-schema.md` 2/2,
`feature-posture-rewrite.md` 3/3.

### Accomplished

- **PRs #62 and #63 merged** (dependency security bump; TLS close-session docs).
- **Policy-core executed** as a guarded worktree run under a supervisor cron: 18/18 stories in 23 attempts and
  48 sessions, about five hours. Two supervisor interventions:
  - `signals-only` US-001 timed out three times at size M (900 s). I raised the four remaining specs to L on
    the epic branch (`1dbb1af`) during the guarded pause; it passed on attempt 4, and nothing failed twice after.
  - Each spec validation recreated the worktree's `AUDIT_FINDINGS.md`; it was moved aside after every spec.
- **Epic validation:** one critical (a posture-wording allowlist entry named a spec's pre-archive path), fixed
  by the run (`19c0ee7`); two warnings.
- **Findings pass on PR #64** (`9180954`, docs only). The two-parse `promptguard_threshold` warning was closed
  without a code change: the bool behaviour is the documented 1.9.0 rule. `ENV_REFERENCE.md` and
  `TESTING_GUIDE.md` still described `/extract` reading the raw threshold and were corrected. Full suite
  7852 passed; the one failure was the Brotli flake.
- **PR #64 merged** (`213a530`): contract 1.9.0, unreleased; revision rotations through 83 (`27be3c53…`).
- **PR #65 merged** (`dd1617c`): `test_brotli_garbage_is_malformed` uses fixed bytes (AUDIT 2026-12-25-005).
  Its first CI run failed on a uv-installer 503; the rerun passed.

### Documentation Updated

- [x] `kit_tools/specs/epic-forage-policy-core.md`: completed, criteria ticked, completion note
- [x] `kit_tools/roadmap/MILESTONES.md`, `BACKLOG.md`, `PRODUCT_VISION.md` (T4.1 status): policy-core merged
- [x] `kit_tools/SYNOPSIS.md`: tests row; planned-next row (contract 1.9.0, Poppy handoff, next Tier 4 area)
- [x] Test count 7324 → 7859 in `CLAUDE.md`, `AGENT_README.md`, `TESTING_GUIDE.md`, `SYNOPSIS.md`
- [x] `kit_tools/docs/GOTCHAS.md`: size Forage specs L; the posture-wording allowlist must name tracked
      paths; validation recreates the worktree findings file after every spec
- [x] Local `AUDIT_FINDINGS.md`: the run's four findings files merged, renumbered 2026-12-27-001…055;
      001/040 dismissed, 2026-12-25-005 resolved
- [x] Local `.execution-learnings.jsonl`: 10 new entries compacted to 2, both promoted to GOTCHAS

### Decisions

- AUDIT 2026-12-27-039 (two identical signals-only branches in `run_search_pipeline`) stays open: tidying a
  hashed file costs a revision rotation for no behaviour change, so it rides with the next change that
  rotates anyway (like 2026-12-25-016).
- New Forage specs are planned at size L.

### Open / Next

- Owner: v1.5.0 release decision (contracts 1.6.0–1.9.0 unreleased).
- Owner: Poppy handoff. Trusted/verified lists and the threshold move to `FORAGE_CONFIG_OVERLAY`; send
  `require_enforcement: true` until Poppy reads `quarantine_waived` (`docs/bootstrap-notes.md`).
- Before the next release: one real-weights cold download under huggingface-hub v2 on thelab, and re-record
  the cassettes to clear `cassette_versions_differ`.
- Plan the next Tier 4 area: T4.2 (MCP surface) or T4.3 (egress proxy and registration channel).
- `tests/test_inline_scan_form.py` wall-clock assert (CI flake); optional pip-audit in CI (AUDIT 2026-12-25-051).

## 2026-12-27 → 2027-01-01 — v1.5.0 published; MCP surface (T4.2) and egress proxy (T4.3) executed and merged (contract 1.11.0)

**Focus:** the v1.5.0 release; `epic-forage-mcp-surface` (5 specs / 20 stories, all archived);
`epic-forage-egress-proxy` (6 specs / 40 stories, all archived).

### Accomplished

- **v1.5.0 published** (contract 1.9.0, run 52166245085). PRs #66–#70. The thelab gate caught a
  huggingface-hub v2 shared-blob `symlink_escape` CI could not see. Fixed in #69 by disabling the
  shared store before `snapshot_download`; the cassettes were re-recorded after that.
- **T4.2 MCP surface:** planned, validated over 3 rounds, run guarded (20/20 stories, 59 sessions).
  Merged as PR #71 (`e6c00b7`, contract 1.10.0). Epic validation found one critical: the relay's
  log filter missed the SDK's literal `client` logger. It was changed to an allowlist.
- **T4.3 egress proxy:** planned (owner: `*` hosts, ports 80/443, private reachable by default),
  validated over 4 rounds (criticals 20 → 0), run guarded (40/40 stories, 44 attempts,
  94 sessions). Merged as PR #72 (`12e0d6a`, contract 1.11.0, unreleased).
- **Pre-merge fixes on PR #72:**
  - `cc88c27`: `check_tokens` now accepts the workflow's `tokens-<source>.txt` names. The first
    `egress-conformance` run passed 24/24 cases and still failed on the file names.
  - `602d779`:
    - `64:ff9b:1::/48` is reserved and always refused.
    - Resolver admission is bounded; over the limit it refuses as `dns_timeout`.
    - The registry key refuses other-user bits.
    - New in-process shutdown test with a live tunnel.
    - `egress/forward.py` removes the duplication between `tunnel.py` and `plain.py`.
  - `582d005`: records the first green conformance run (4m10s, 24 ok / 0 fail).
- CI is green on main at `12e0d6a`. Suite: 9514 collected.

### Documentation Updated

- [x] `epic-forage-egress-proxy.md`: completed, links point at the archived specs
- [x] `MILESTONES.md`, `BACKLOG.md`: T4.3 merged as PR #72
- [x] `DECISIONS.md`: the 2026-12-28 private-by-default ruling was reaffirmed 2027-01-01
- [x] Local `AUDIT_FINDINGS.md`: the egress run's six findings reports were merged and renumbered
      2026-12-31-001…074. Eight were resolved by the pre-merge fixes; 068 (`allow_private` default)
      stays dismissed, reaffirmed. Backup in the session scratchpad.
- [x] Worktree torn down; local and remote `epic/forage-egress-proxy` deleted; registry deregistered

### Decisions

- **Key mode:** the check refuses "no other-user bits" rather than requiring 0600/0400, because the
  shipped key is 0440, group-shared by design (gid 3002).
- **`allow_private`:** the owner kept it `true` by default, with `false` as the off switch.
- **Conformance timeout:** not re-pinned from one sample.

### Open / Next

- Owner: release cut (contracts 1.10.0 and 1.11.0 unreleased) and the Poppy handoff, both deferred.
- Owner: make `egress-conformance` a required status check on GitHub.
- Re-pin the `egress-conformance` timeout after a few more runs.
- Open egress quality warnings: AUDIT 2026-12-31-027 and -028 (registry `_process` tidy-ups).
- Next epic: T4.4 (render-and-read browser, Phase 9) together with the rest of T4.6. The proxy-level
  half of the canary shipped as `egress-conformance`; the browser bypass cases (WebRTC, QUIC, mDNS,
  DoH, CDP) need the browser, and the canary gates T4.4's release.
