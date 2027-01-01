# CLAUDE.md

**Forage** — extraction and telemetry service for safe web access by LLM agents.
By WashingBearLabs. Apache-2.0.

Read `README.md` for what Forage is and `kit_tools/AGENT_README.md` for how to navigate
this repo. This file carries only the invariants — the things that are expensive to
rediscover.

---

## Hard Invariants

### 1. Never import from `poppy`. Never depend on Poppy at all.

Forage was extracted from the Poppy monorepo on 2026-09-07 and is standalone. There is no
`poppy` package here, no path to one, and no circumstance in which importing one is
correct.

**Origin lesson (US-004).** The 24 service source files came out of the split clean, but
*one test* — `tests/test_orchestrator.py` — did `from poppy.core.abilities.builtin.canvas
import FILE_RECALL_FAILURE_MESSAGES` to assert that Forage's document-failure codes were a
subset of Poppy's recall-message vocabulary. A single line, easy to miss in review, and it
made the suite unrunnable outside the monorepo. The fix was not to vendor Poppy's constant
— it was to recognise the assertion as a *Poppy-side* property (Poppy owns both
vocabularies) and re-home it there. The import and the assertion were deleted here.

The generalisation: **if an assertion needs to see both sides of the boundary, it belongs
on the consumer's side, not here.** Forage may define and publish its own vocabulary; it
may never reach across to check what someone does with it.

Legacy `POPPY_*` environment-variable names survive only as back-compat aliases with a
`FORAGE_*` primary. No new name contains "poppy".

### 2. No secret may enter the image build. Ever.

`Dockerfile` takes **no build arguments at all**, and it must stay that way. A build ARG is
not a secret: Docker records it in the image's layer history, where `docker history
--no-trunc` reads it straight back out of any registry the image reaches. Deleting the
downloaded file afterwards does nothing about it.

The old `ARG HF_TOKEN` + `from_pretrained` bake block was removed in
`forage-ci-and-image` US-003, and two mechanical guards keep it removed —
`tests/test_dockerfile.py` on the file's text (every `uv run pytest`) and CI's
`secret-grep` job on the built image's layer history. Adding a credential back to the
build means defeating both on purpose. Pass secrets at **runtime**, through the container
environment (`docs/configuration.md`); Forage reads no secret store at boot either.

`test_the_build_takes_no_arguments_at_all` asserts the *absolute*, not just the
secret-shaped names, because the absolute is the part that survives review: once "the
Dockerfile declares no ARG" stops being true, the next argument only has to clear "is it
as harmless as that one?". `forage-model-bootstrap` US-004 is the worked example — it
needed a per-architecture download, declined the conventional `ARG TARGETARCH`, and used
`dpkg --print-architecture` inside the `RUN` instead.

Two things that closure does not license:

- **Publishing.** The image is secret-free AND public (US-008's flip, 2026-09-10). The
  `publish` lane is live (US-007, 2026-09-08): a push reaches GHCR only behind every
  required gate (`docs/CI_CD.md` lists them) plus a layer-identity check; anonymous pulls were verified at the flip gate.
  `docs/releases.md` is the reference for the tag scheme and what a green publish proves.
- **Poppy's copy.** `services/retrieval/Dockerfile` in the monorepo still carries
  `ARG HF_TOKEN` and will until spec 6 pins Poppy to a published Forage image. Never push
  an image built from *that* file.

### 3. The module layout is flat, and that is a decision.

`retrieval_app.py`, `models.py`, `cache.py`, `url_validator.py` sit at the repo root;
`pipeline/` and `promptguard/` are the only package directories. Do not reorganise them
into a `forage/` package. Three things depend on the current paths: the Dockerfile's
`COPY` lines, `pipeline/sanitizer_revision.py`'s `_REVISION_SOURCES` (which hashes files
by relative path), and the entire test suite. The rename is deferred to a scheduled epic
that will handle all three together.

Corollary: `retrieval_app.py` keeps its name. It was renamed from `app.py` to avoid a
`sys.modules['app']` collision, and while that collision cannot happen here, the filename
is now load-bearing for the two consumers above.

### 4. A change to a response shape is a contract change.

The response contract is versioned (`pipeline/contract.py`, `contract_version` currently
**1.11.0**), and consumers are expected to refuse activation on a major mismatch rather
than guess. Changing any response shape means: bump the version, add a golden fixture
under `tests/golden/` (older ones are retained, never edited), and note the change for the
consuming repo.

**The bump policy is written down: [`contract/GOVERNANCE.md`](contract/GOVERNANCE.md).**
Read it before touching `pipeline/contract.py` or the response models in `models.py`. It
classifies any change, answers the six standing examples, and records the nineteen rulings
the contract and hardening epics already made — including the one that is not obvious from the code: the
`/extract` 413 is documented but unreachable (FastAPI turns it into a 400), documenting it
carried no bump, and *correcting* it is a MAJOR. `.github/pull_request_template.md` is the
short form of the same checklist.

Since US-002 the frozen surface is a file, `contract/openapi.yaml`, with a committed
`openapi.yaml.sha256` anchor beside it — the trust root every other copy of the contract
is verified against, because Release assets and registry tags are mutable and a checksum
in the git history is not. Both are **generated**; hand-editing either is always wrong.
Anything that moves the document — a response model, a `responses=` declaration, a field
description, a FastAPI bump — is followed by `uv run python -m scripts.export_contract`,
and `tests/test_contract_export.py` is red until it is.

Since US-004 that file ships in three places — the git tag, the `v*` Release's assets, and
`/app/contract/openapi.yaml` inside the image — and two of the three are *checked* rather
than promised: the `smoke` job reads the in-image copy back out of the candidate image and
the `publish` job reads the Release assets back out of the API, both verifying against the
committed anchor. Consumers vendor by the procedure in `contract/GOVERNANCE.md`; the rule
is always "verify against the anchor from the same tag, never against another copy".

### 5. Degradation is loud, never silent.

`/health` always returns 200; the truth is in the body (`status`, `degraded_reasons`,
`promptguard_loaded`, `cache_connected`). Never make a missing model, an unreachable
cache, or a refused fetch look healthy. A silent version of exactly this failure ran
unnoticed in production for nine days, and the honest-health contract is the fix. Do not
regress it in the name of a cleaner status code.

### 6. Never log a credential-bearing value.

`VALKEY_URL` may carry a password. `cache.py` keeps a *closed log vocabulary* — failures
map to fixed reason strings rather than interpolating the URL — and
`tests/test_cache.py` asserts it. The entrypoint deliberately prints nothing for the same
reason. Any new startup or cache code must preserve this.

---

## Development

```bash
uv sync --extra dev --extra cpu --extra mcp --group spike  # environment (creates .venv)
uv run pytest           # hermetic blocking CI gate; 9514 collected, no xfails (count: TESTING_GUIDE.md)
uv run ruff check .     # must stay clean — blocking CI gate
uv run ruff format .    # must stay clean — blocking CI gate
uv run pyright          # strict, ZERO errors — blocking CI gate
```

Always go through `uv run` — the lock pins the toolchain, and a system-installed ruff or
pyright will report numbers that don't reproduce.

All three are zero, with no baseline and no excludes. The single type-checking carve-out
in the repo is `reportPrivateUsage` for `tests/`; type-ignore comments are switched off
outright, so a suppression cannot quietly restore the green. The policy lives in
`pyproject.toml`'s `[tool.pyright]` comment and is asserted by
`tests/test_pyright_policy.py`. Third-party gaps go in `typings/` — minimal stubs
declaring only the symbols this repo calls; read `typings/README.md` before adding one.

The suite is hermetic: an autouse `pytest-socket` guard in `tests/conftest.py` fails any
test that touches the real network. Mock at the seam; never relax the guard.

Container:

```bash
docker build -t forage .                      # works with no HF token (degraded runtime)
docker run --rm -p 127.0.0.1:8020:8020 forage # private network only — no auth unless FORAGE_API_TOKEN is set
```

---

## Spec Execution

Feature specs live in `kit_tools/specs/` and execute **here** via
`/kit-tools:execute-epic`. The Forage-side epic wrapper is
`kit_tools/specs/epic-forage-extraction-forage-side.md`.

The four feature specs were authored in Poppy and copied here at bootstrap. **Poppy's
copies are canonical**; edits flow Poppy → Forage, one way, at handoff only. Poppy's
copies are `status: on-hold` and its epic wrapper marks them "Moved to Forage — do not
execute here". Record work done here in this repo's Implementation Notes, not in Poppy's
originals.

`kit_tools/worktree.yaml` is the environment contract the orchestrator reads
(`env_bootstrap: uv sync --extra dev --extra cpu --extra mcp --group spike`, `run_prefix: uv run`). Keep it accurate — a missing
`run_prefix` makes the orchestrator run system Python and report false regressions.

---

## Coexistence with Poppy (temporary)

Until Poppy pins a published Forage image, **Poppy's in-tree copy remains the deployed
source of truth** and the two copies coexist. Any fix to the extracted paths on either
side must be replayed onto the other, with the Poppy source commit recorded in
`docs/bootstrap-notes.md`'s pin record.

One thing has diverged deliberately: `derive_sanitizer_revision()`. It rotates whenever a
hashed source or hashed input moves, and has rotated eighty-nine times here; the live value is
`6450ac56…` (contract 1.11.0). **Do not assume Poppy↔Forage revision parity** — compare
contracts, not revisions.

The full record of every rotation lives in `docs/bootstrap-notes.md` (one heading per
rotation) and the summary table in `kit_tools/docs/GOTCHAS.md`. It holds the before and
after values, which hashed files moved, the reversal controls, and whether sanitization
behaviour changed. This file deliberately does not repeat it. When a change rotates the
revision, record it in **those two places only**:

- name every hashed source that moved (`_REVISION_SOURCES` and `_ROOT_REVISION_SOURCES` in
  `pipeline/sanitizer_revision.py`) and any hashed input that joined or changed;
- measure each by a read-only whole-file reversal, with an all-reverted control reproducing
  the previous value under default, `config.yaml` and `bench/config.yaml`;
- say plainly whether it changes sanitization behaviour, and whether it was replayed to
  Poppy.

---

## Session Scratchpad

After completing significant work (feature, bug fix, refactor, investigation, decision), append a note to `kit_tools/SESSION_SCRATCH.md`:

```
[HH:MM] Brief description of what was done
- Files: key files changed (if any)
- Decision: any non-obvious choices (if applicable)
```

Keep notes terse — one line plus optional details. This file survives context refreshes and gets processed on session close.
