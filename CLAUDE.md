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
  `publish` lane is live (US-007, 2026-09-08): a push reaches GHCR only behind all six
  gates plus a layer-identity check; anonymous pulls were verified at the flip gate.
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
**1.7.0**), and consumers are expected to refuse activation on a major mismatch rather
than guess. Changing any response shape means: bump the version, add a golden fixture
under `tests/golden/` (older ones are retained, never edited), and note the change for the
consuming repo.

**The bump policy is written down: [`contract/GOVERNANCE.md`](contract/GOVERNANCE.md).**
Read it before touching `pipeline/contract.py` or the response models in `models.py`. It
classifies any change, answers the six standing examples, and records the fourteen rulings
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
uv sync --extra dev --extra cpu --group spike  # environment (creates .venv)
uv run pytest           # hermetic blocking CI gate; 5879 collected, no xfails (count: TESTING_GUIDE.md)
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
docker run --rm -p 127.0.0.1:8020:8020 forage # private network only — no auth exists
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
(`env_bootstrap: uv sync --extra dev --extra cpu --group spike`, `run_prefix: uv run`). Keep it accurate — a missing
`run_prefix` makes the orchestrator run system Python and report false regressions.

---

## Coexistence with Poppy (temporary)

Until Poppy pins a published Forage image, **Poppy's in-tree copy remains the deployed
source of truth** and the two copies coexist. Any fix to the extracted paths on either
side must be replayed onto the other, with the Poppy source commit recorded in
`docs/bootstrap-notes.md`'s pin record.

One thing has already diverged deliberately: `derive_sanitizer_revision()` moved from
`e6b2b56d…` to `2b8d7e9a…` here when the vault-free hostname defaults landed, again to
`cd00a8b4…` when the `ruff format` CI gate reformatted `pipeline/stage2_structural.py`,
once more to `0537316d…` when the pyright-strict burn-down retyped
`pipeline/stage1_extraction.py` and `pipeline/stage2_structural.py`, and now to
`5927038d…` — the one rotation that changed an *input* rather than a source
byte: the hashed model identity is `MODEL_ID@revision` since weights became a runtime,
per-deployment input (`forage-model-bootstrap` US-001) — and a fifth time to
`fa4691c5…` with the contract bump to `1.1.0`, the first rotation whose *point* is the
invalidation (`forage-cache-fallback` US-003 made the revision an input to the content
cache's key), and a sixth to `8b1b7f78…` when `contract.py` gained the seventeen-code
error vocabulary (`forage-contract` US-001 — documentation only, contract still `1.1.0`,
and the one rotation that whole spec gets), and a seventh to `ee4450d9…` when the inline
SearXNG `httpx` call left `orchestrator.py` for `SearxngProvider`
(`search-provider-abstraction` US-002 — `pipeline/search_providers/searxng.py` is **not** a
`_REVISION_SOURCES` member, so `orchestrator.py` is the only hashed file that moved, which
was measured rather than assumed; the wire codes are unchanged and only the `reason` text
narrowed), and an eighth to `e7038672…` when `run_search_pipeline` gained the `providers=`
chain seam (`search-provider-abstraction` US-003 — again `orchestrator.py` alone; the
default `providers=None` path is the previous behaviour unchanged), and a ninth to
`b7871b20…` with the contract bump to `1.2.0` (`search-provider-abstraction` US-004 — the
first rotation of the epic with **two** hashed files moving: `contract.py` gained
`ContentKind` and `search_unavailable` and the version bump, `orchestrator.py` gained the
chain-shaped failure predicate and the `content_kind`/`date` copy; measured by reverting
each in turn, with a both-reverted control landing on `e7038672…`), and a tenth to
`55e2af1b…` when `run_search_pipeline` gained free-first chain traversal
(`search-fallback` US-001 — `orchestrator.py` alone, measured; the loop calls providers in
order, advances on a `ProviderFailure`, and stops at the first success, replace-not-merge; a
one-provider chain still makes exactly one call and produces byte-identical wire output),
and an eleventh to `5249def6…` when `run_search_pipeline` gained fallback telemetry and
per-result provenance (`search-fallback` US-003 — `orchestrator.py` alone, measured;
`models.py` gained `SearchResult.domain` and `SearchResponse.provider_used` /
`fallback_fired` / `provider_errors` but is not a `_REVISION_SOURCES` member, so those wire
additions do not move this hash on their own; no sanitization behaviour changed), and a
twelfth to `f0b93318…` when `run_search_pipeline` gained failure-class discrimination
(`search-fallback` US-002 — `orchestrator.py` alone, measured; a `ProviderSearchResult`
with zero raw results and a non-empty `unresponsive_engines` list is now classified as a
failure and advances the chain exactly as a `ProviderFailure` does — the recurring
production shape SearXNG answers with a 200 and never raises — except on a configured
`[searxng]`-only chain, which has nothing to fall back to and still serves that shape as
before; sufficiency stays judged on raw results before sanitization), and a thirteenth to
`dc3ff92a…` when `contract.py` gained the `POLICY_EXCLUDED_ALL_PROVIDERS` literal for the
new per-request policy 422 (`search-policy-and-health` US-010 — `contract.py` alone,
measured against all eight `_REVISION_SOURCES` files; `retrieval_app.py`, where the raise
site lives, is not hashed), and a fourteenth to `41ac98ca…` when `contract.py`'s
`CONTRACT_VERSION` docstring gained the completed 1.2.0 change record — every field,
counter and enum member the epic's specs 1-4 added, all additive, plus a note that the
`/search`/`/retrieve` boundary text landed inside this same unpublished window
(`search-policy-and-health` US-003 — `contract.py` alone, measured by reverting it to its
pre-story bytes and reproducing `dc3ff92a…` exactly; `retrieval_app.py` and `models.py`,
where the boundary text itself lives, are not `_REVISION_SOURCES` members), and a fifteenth
to `b0ca8d9a…` — **the first rotation that changes sanitization behaviour** — when
`orchestrator.py` gained `_scan_forms_for_search_text` (`hardening-search-sanitization`
US-001 — `orchestrator.py` alone, measured from a clean tree by reverting it and reproducing
`41ac98ca…`; `/search` now scans `title` and `snippet` in a newline-preserving form and ships
their whitespace collapse, so Stage 2's line-anchored patterns fire on any line rather than at
character 0 only, with two entity decode levels before the scan, two control strips around
them, truncation once on the scan form and a 4× parser-input bound), and a sixteenth to
`42485686…` — **the second rotation that changes sanitization behaviour** — when
`_canonicalize_search_url` became `_SEARCH_URL_RULES`
(`hardening-search-sanitization` US-002 — `orchestrator.py` alone, measured from a clean tree
by reverting it and reproducing `b0ca8d9a…`): an ordered registry of named pure rule
functions run over the **raw** provider URL, first rejection wins, returning a frozen
`SearchUrlOutcome` that carries the omission reason and a closed `SearchUrlRule` log token —
presence/length (rejection at 2 048 characters, never truncation), raw character class
(controls, whitespace and RFC 3986 excluded characters rejected, never deleted), parse
(`urlsplit` and the `parsed.port` read each in their own `try`), host code points (WHATWG
forbidden set, IPv6 colons exempt, `%25` zone id its own token), then a structural scan of
**both** the entity-decoded and the once-percent-decoded forms; `_sanitize_search_text`,
which routed the URL through `extract_html` and so ate tag-shaped text before the scan saw
it, is deleted), and a seventeenth to `05dbbb5c…` — **not** a rotation that changes
sanitization behaviour — when `contract.py` and `orchestrator.py` moved together for the
contract `1.3.0` bump (`hardening-search-sanitization` US-004 — two hashed files, measured:
`contract.py` for `CONTRACT_VERSION` and `OMIT_BLOCKED_URL`, `orchestrator.py` for
`SearchResult.engine`'s new `_MAX_SEARCH_ENGINE_LENGTH = 64` bound, routed through the same
`_normalize_search_text` call `title`/`snippet` already use; `engine` is bounded and
normalized, not structurally scanned, so this rotation does not join the fifteenth and
sixteenth as a third behaviour-changing one), and an eighteenth to `840c78fa…` —
**the third rotation that changes sanitization behaviour, and the first that adds *inputs*
rather than only moving source bytes** — with the search-time URL audit
(`hardening-search-sanitization` US-003): `orchestrator.py` gained rules (3a)–(3c) of
`_SEARCH_URL_RULES` (canonicalise the host, classify the address, check the name blocklist)
and now reads `domain` from `CanonicalHost.host`, `contract.py` gained the `1.3.0`
continuation line, **and two inputs joined the hash** — repo-root `url_validator.py` as
`_ROOT_REVISION_SOURCES` (hashed after the eight `pipeline/` sources, resolved against
`pipeline_dir.parent`; invariant 3's "by relative path" stays true) and `idna@<version>`
(UTS-46 tables decide which hosts are dropped, so a lock bump is a sanitization change with
no source byte to show for it). All four measured alone from a clean tree, with a control
that reverts both files *and* removes both inputs landing exactly on `05dbbb5c…`.
and a nineteenth to `6f0fa2de…` — **the fourth behaviour-changing rotation** — when the
`/search` scan loop began scanning **both** forms of each text field rather than only the
newline-preserving one (`hardening-search-sanitization` validation fix; `orchestrator.py`
alone, measured, and the revert reproduces `840c78fa…` exactly). Two of the twenty-four
Stage 2 patterns carry no `re.DOTALL`, so a payload split across a newline scanned clean on
the form that was scanned and blocked on the form that was served — a bypass this epic
introduced in US-001 and its own spec-level validation caught.
and a twentieth to `e55b5f06…` — **not** a behaviour-changing rotation — when
`run_retrieve_pipeline` gained its five new keyword-only dependencies and the pre-checked
chunk budget (`hardening-retrieve-parity` US-001): `orchestrator.py` for the signature, the
`AdmissionSlot`/`AdmissionMetrics`/`RetrieveMetricsSink` Protocols, the character pre-check
and the `PromptGuardBudgetExceededError` backstop; `contract.py` for `PROMPTGUARD_BUDGET`
and the `1.3.0` continuation line. Two hashed files, each measured by reverting it in turn,
with a both-reverted control landing exactly on `6f0fa2de…`. It does not join the four
behaviour-changing rotations because the shipped default was then
`retrieve.max_promptguard_chunks: 0` (64 since 1.4.0) — no pre-check, no `max_chunks` handed to the
classifier, byte-for-byte the previous behaviour; the new module
`pipeline/retrieve_limits.py` and the migrated `pipeline/config_bounds.py` are **not**
`_REVISION_SOURCES` members, so they do not move this hash on their own.
and a twenty-first to `d0433876…` — also **not** a behaviour-changing rotation, and the
first of this epic with **three** hashed files — when the classification semaphore reached
`/retrieve` and `/search` (`hardening-retrieve-parity` US-006): `orchestrator.py` for the
`_bounded_permit` context manager (the only place `asyncio.timeout` and
`semaphore.acquire()` appear, release in `finally` only when acquired), the two defaulted
`classification_semaphore` / `classification_wait_seconds` parameters on both
`sanitize_and_structure` and `run_search_pipeline`, `/search`'s one-deadline-per-request
budget, the `/extract` file route's acquisition moving inward from the outer `async with`
that wrapped stages 2-4, and step 8's refusal to cache an `unavailable_allowed` body while
the classifier is loaded; `stage3_promptguard.py` for the pure `unavailable_result` seam
that keeps the wait-timeout path and the absent-classifier path from drifting;
`contract.py` for the `1.3.0` continuation line. Each reverted in turn with an all-reverted
control landing exactly on `e55b5f06…`. What moved is *when* stage 3 runs and what happens
when the permit wait expires, not how any text is sanitized.
and a twenty-second to `f654be77…` — **not** a behaviour-changing rotation — when stages 1,
2 and 4 moved off the event loop and `/retrieve` gained its admission gate
(`hardening-retrieve-parity` US-002): `orchestrator.py` for `asyncio.to_thread` around
`extract_html`, `scan_structural` and `structure_sanitization_result`, the now-required
`admission: AdmissionSlot` acquired after the cache read and released in `finally` after
stage 1, the 422 `busy` refusal, and the deletion of `fetch_result` / `html_text` before the
classification wait; `contract.py` for `busy` in `RetrieveErrorCode`,
`RETRIEVE_ADMISSION_QUEUE_FULL` and the `1.3.0` continuation line. Each reverted in turn with
a both-reverted control landing exactly on `d0433876…`; `stage4_structuring.py` untouched.
The threaded functions are pure, so every route's output is byte-identical.
and a twenty-third to `464b6ad5…` — **not** a rotation that changes how any text is
sanitized, but the first of this epic to move a served outcome at the shipped defaults —
when fetched PDFs moved into the rlimited worker (`hardening-retrieve-parity` US-003):
`orchestrator.py` for the `asyncio.to_thread(extract_pdf_bytes_in_subprocess, …)` call
inside the admission slot, cancellation-safe waiting until worker reaping and spool cleanup,
and its most-specific-first mapping to 422s (plus the `retrieve_spool_error` WARNING);
`contract.py` for `extraction_failed` in
`RetrieveErrorCode`, the four `RETRIEVE_PDF_*` reason literals and the `1.3.0`
continuation line. Each reverted in turn with a both-reverted control landing exactly on
`f654be77…`; `pipeline/pdf_subprocess.py`, where `spool_dir()` and the bytes entry point
live, is not a `_REVISION_SOURCES` member. A fetched PDF within bounds serves the same text
as before; one over 114,688 characters or the worker's rlimits is now refused, and every
PDF failure is a coded 422 where it was a 500.
The recovered candidate's `6fd320da…` was never accepted: cancelling its `to_thread`
await released admission while the worker and spool survived. The corrected task retains
ownership even under repeated cancellation and propagates cancellation only after cleanup.
and a twenty-fourth to `664ee603…` — **not** a rotation that changes sanitization
behaviour — when `contract.py` gained the `1.3.0` continuation line for
`cache.corrupt_entries` (`hardening-retrieve-parity` US-004). It is the only hashed
file that moved; reverting its bytes alone reproduces `464b6ad5…` exactly.
`cache.py`'s guarded parse and `retrieval_app.py`'s metrics mirror/emission are not
hashed. Invalid cached JSON or schema now becomes a counted, logged miss with deletion
attempted rather than a 500; parse success still does not establish authenticity.
and a twenty-fifth to `d98f7dbe…` — **not** a rotation that changes sanitization
behaviour at shipped defaults — when `contract.py` gained the `1.3.0` continuation
line for the three effective-policy fields (`hardening-retrieve-parity` US-005).
It is the only hashed file that moved; a read-only whole-file revert reproduces
`664ee603…` exactly under both default and shipped configuration. The handler's
request replacement and post-pipeline response stamping (`retrieval_app.py`) and
the defaulted response fields (`models.py`) are not hashed. The operator can now
bound fail-closed on both fetch routes and the threshold on `/retrieve` only;
the defaults impose no bound and caller trust-tier exemptions remain intact.
and a twenty-sixth to `5a470872…` — the preceding retrieve-parity validation
commit `fe211e3` changed `orchestrator.py` and `stage3_promptguard.py` for
cancellation ownership, the absolute fetch deadline and timeout accounting;
the read-only pre-validation control reproduces `d98f7dbe…`. This is not a
change to the text sanitization algorithm. And a twenty-seventh to `328d386c…` —
**the fifth sanitization-behaviour-changing rotation** — for directional hostname
policy (`hardening-hostname-and-config` US-001): `orchestrator.py` uses the shared
matcher, `contract.py` announces the list descriptions and private-name precedence,
and **`url_validator.py` is already hashed** through `_ROOT_REVISION_SOURCES`, so
its normaliser/matcher moves the hash too. All three reversals were measured;
the all-reverted control reproduces `5a470872…` under default and shipped config.
Leading-dot trust can skip PromptGuard across a suffix; multi-label denylists now
block subdomains. Matching-only changes therefore rotate automatically, not silently.
And a twenty-eighth to `c8a907cf…` for request-domain normalization and metrics
(`hardening-hostname-and-config` US-007): `orchestrator.py` removes the interim
entry pass, merges operator entries first and counts wildcard trusted/verified
resolutions; `contract.py` announces four counters and the byte-cap refusal;
already-hashed `url_validator.py` removes its entry pass and sizes malformed
surrogate escapes without crashing (they still fail canonicalisation).
All three read-only reversals were measured; the all-reverted control reproduces
`328d386c…` under default and shipped config. This is the **sixth policy-driven
sanitization-behaviour change**: an over-budget allowlist can no longer grant
trust through its dropped tail, while an oversized denylist is refused whole.
In-budget matching and the text-scanning algorithm are unchanged.
And a twenty-ninth to `de1cea65…` for search domain policy
(`hardening-hostname-and-config` US-002): `orchestrator.py` merges canonical
operator entries before the explicit `blocked_domains=` parameter and omits
matches through the existing blocked outcome, logging `host_class=policy_blocklist`;
`contract.py` announces the optional field and both non-retryable policy reasons.
These are the only two hashed sources that move; both individual read-only
reversals were measured and the both-reverted control reproduces `c8a907cf…`
under default and shipped configuration. This is the **seventh policy-driven
sanitization-behaviour change**: search now enforces both domain lists, before
content scanning and without paid fallback. The empty-seed/no-new-field baseline
is unchanged; the text sanitization algorithm is unchanged.
And a thirtieth to `e00049c4…` for shared threshold resolution
(`hardening-hostname-and-config` US-005): `orchestrator.py` takes the required
resolved `promptguard_threshold` keyword for both its cache fingerprint and
classification, never reading the now-nullable request field; `contract.py`
announces the search request/response additions and config-default/ceiling policy.
Only those two hashed files move. Individual read-only reversals were measured;
both-reverted reproduces `de1cea65…` under default and shipped config.
This is the **eighth policy-driven sanitization-behaviour change** for tuned
deployments: both fetch routes default from the configured key before the
operator ceiling. Shipped 0.85 behavior and text-scanning algorithms stay the
same. `/extract`'s raw-value guard and the raw configured hash input stay intact;
the active float reaches the cache through `cache_policy_fingerprint`.
`docs/bootstrap-notes.md` carries
the before/after and the reasoning for each.
And a thirty-first to `aa288bc5…` for signed and bounded cache values
(`hardening-cache-integrity` US-001): only `contract.py` moves in the hash,
announcing `cache.integrity_rejects` and widened `storage_oversize_skips`
producers in the held 1.3.0 window. A read-only whole-file revert against
`b79504d` reproduces `e00049c4…` under default and shipped config; the other
eight hashed files are unchanged. HMAC/key binding and byte/type bounds in
`cache.py`, and construction/metrics wiring in `retrieval_app.py`, are not
hashed. This is not a change to text sanitization; the rotation invalidates
old cache keys. Full measurements are in `docs/bootstrap-notes.md`.
And a thirty-second to `0866963a…` for the boot signing verdict and health
vocabulary (`hardening-cache-integrity` US-002): only `contract.py` moves,
adding `cache_unauthenticated`, its constant and the 1.3.0 continuation for
that reason and `cache_hmac_key`. A read-only whole-file reversal against
clean `1e467c1` reproduces `aa288bc5…` under default and shipped config; all
other eight hashed sources are unchanged. The one-read key resolver and
Valkey-only signing wiring in `retrieval_app.py` are unhashed. This is not
a text-sanitization change; the rotation invalidates old cache keys.
Full measurements are in `docs/bootstrap-notes.md`.
**Do not assume Poppy↔Forage revision parity** — compare contracts, not revisions.

The thirty-third rotation is `0866963a…` → `c9bf6e0d…` for
`hardening-provider-bounds` US-003. Only `orchestrator.py` (compression/timeout
counters before every provider-loop exit, plus the re-classification flag) and
`contract.py` (1.3.0 continuation for both counters and the SearXNG-only
`unsupported_encoding` reason token) move in the hash. Whole-file read-only
reversals against clean `abf9df6` give `61d54562…` with only the orchestrator
reverted, `e736bb76…` with only the contract reverted, and the exact pre-story
`0866963a…` with both reverted, under default and shipped config.
The shared `bounded_body.py` and provider modules remain unhashed. This is
not a text-sanitization change, although bounded upstream reads and tightened
whole-interaction timeouts can change served outcomes and paid fallback.
Full values and the consumer handoff are in `docs/bootstrap-notes.md`.

The thirty-fourth rotation is `c9bf6e0d…` → `e3b9c138…` for
`hardening-provider-bounds` US-004. Only `contract.py` moves among the nine
hashed sources, announcing the paid-prefix rule and its all-paid-chain
policy 422. A read-only whole-file reversal against clean `0139ad6`
reproduces `c9bf6e0d…` exactly under default and shipped config; the other
eight sources are unchanged. `policy.py` and `models.py` are not hashed.
This changes neither text sanitization nor any currently constructible
production chain's outcome: one paid name plus duplicate collapse makes
the multi-paid case unreachable (GOVERNANCE ruling (k)). T3.1 inherits the
rule when it registers a second paid backend. Full measurements and the
consumer handoff are in `docs/bootstrap-notes.md`.

The thirty-fifth revision rotation is `e3b9c138…` → `d9db7586…` for
`hardening-provider-bounds` US-005. Only `orchestrator.py` moves: traversal
is extracted into `_query_provider_chain` with in-place sink increments
and frozen `_ServedChain`, the pipeline-only legacy keyword is retired,
omission logs lose result URLs, and failure name/class/detail tokens are
guarded. First commit `8e449fc` pins four full synthetic wire/counter runs
and two exhaustion payload/status/counter runs before any pipeline edit;
all six captures remain unchanged. A read-only whole-file reversal against
clean pre-story `2a275c5` reproduces `e3b9c138…` under default and shipped
config, with the other eight hashed files unchanged. This is not a
text-sanitization change; contract and generated artifacts are unchanged.
Full measurements and the direct-caller/log-consumer handoff are in
`docs/bootstrap-notes.md`.

The thirty-sixth rotation is `d9db7586…` → `bf5a1f3e…` for
`hardening-resource-envelope` US-004. Only `orchestrator.py` (configurable
observational targets, the once-per-request overrun counter and whole-loop
high-water mark) and `contract.py` (held 1.3.0 metrics continuation) move.
Read-only whole-file reversals against clean `7087c04` yield `66b50985…`
with only the orchestrator reverted, `3c699860…` with only the contract
reverted and exactly `d9db7586…` with both reverted, under default, shipped
and maximum-target configuration. The other seven hashed sources and hash
definition are unchanged; `search_targets.py` and its knobs are not inputs.
This is not a text-sanitization change; search wire/counter pins are unchanged.
The max measures structural scan, PromptGuard and semaphore wait across the
whole result loop, never one wait. Full values and the additive `/metrics`
consumer handoff are in `docs/bootstrap-notes.md`.

---

The thirty-seventh rotation is `bf5a1f3e…` → `4913fdc1…` for
`hardening-resource-envelope` US-002. Only `contract.py` moves among the nine
hashed sources, recording the shipped Compose healthcheck's description
correction in held 1.3.0. A read-only whole-file reversal against clean
`2aa6356` reproduces `bf5a1f3e…` under default and shipped config; the other
eight sources and hash definition are unchanged. This is not a sanitization
or response-shape change. OpenAPI and the held golden are regenerated because
the health model and route descriptions now name the status-only liveness
probe; historical goldens remain untouched. Full measurements and the
consumer handoff are in `docs/bootstrap-notes.md`.

`hardening-promptguard-86m` US-001 adds **no rotation**: default and shipped
revision remain `4913fdc1982cb48ba2db9c6972fcea10107408349970c45c9dc6b3ae5c1aa1fb`.
All nine hashed sources and the default model identity are unchanged; loading
the three pre-story modules read-only from `5ced1e9` reproduces the value.
The weights manifest is now per model (`models[model_id]`); the original 22M
revision/files are unchanged. Acquisition refuses unknown entries and shaped
non-pin revisions before any snapshot lookup, and `_load_verified` checks
requested/manifest path equality plus existence before loading. The classifier
does not independently verify identity. Runtime manifest entries, including
failures, are memoised; replacing the manifest requires a process restart.
`DEFAULT_MODEL_ID` replaces the old constant everywhere. Measurements and the
direct-caller handoff are in `docs/bootstrap-notes.md`; no 86M owner gate ran.

The thirty-eighth rotation is `4913fdc1…` → `85394a95…` for
`hardening-promptguard-86m` US-006. Only `contract.py` moves among the nine
hashed sources, announcing `/health.promptguard_model` in held 1.3.0.
A read-only whole-file reversal against clean `06a56b2` reproduces `4913fdc1…`
under default and shipped config; the other eight sources are unchanged.
The hash now resolves `FORAGE_MODEL_ID` but default identity bytes are unchanged.
The lifespan refuses unknown ids with `ModelConfigurationError`; the allowlist
still ships only 22M, and blank means default. Acquisition and the memory advisory
receive the selection, health reads startup state, and loading derives the
injection index only from exactly two BENIGN/INJECTION labels. This is not a
sanitization change at shipped defaults, but old cache keys are invalidated.
Full measurements and consumer handoff are in `docs/bootstrap-notes.md`;
no 86M owner gate ran.

The thirty-ninth rotation is `85394a95…` → `b641e6a5…` for
`hardening-promptguard-86m` US-007. Exactly three hashed sources move:
`stage3_promptguard.py` (ordered window scores, strict max OR opt-in run rule),
`orchestrator.py` (settings/telemetry on every route and omission rule), and
`contract.py` (held 1.3.0 counters/description continuation). Two ASCII inputs
join after the max threshold: contiguity windows then contiguity threshold,
including disabled defaults `0` / `0.5`. Each file and input was reversed
read-only against clean `967748d`; the all-reverted control reproduces
`85394a95…` exactly for default and shipped config. Stage 4 and the other five
hashed sources remain byte-unchanged. The run rule ships off, but all old cache
keys invalidate. When enabled it changes sanitization decisions; the max rule
and trusted/absent-model policy remain unchanged. Full
measurements and the consumer/corpus handoff are in `docs/bootstrap-notes.md`.
No owner gate ran.

The fortieth rotation is `b641e6a5…` → `bffeb7ba…` for
`hardening-release` US-001. Only `contract.py` moves among nine hashed
sources, announcing redacted request-validation 422s and their one-release
placeholder window (GOVERNANCE ruling (l)). A read-only whole-file reversal
against clean `7a4819b` reproduces `b641e6a5…` exactly under default and
shipped config; the other eight sources and hash definition are unchanged.
The total handler and runtime location allowlist in `retrieval_app.py` are
not hashed. No text-sanitization algorithm changes; old cache keys invalidate.
Full measurements and the consumer migration are in `docs/bootstrap-notes.md`.
The 36th–39th bootstrap headings were reconciled before the count preflight;
the last heading ordinal and GOTCHAS table now agree on forty-two rotations.

The forty-first rotation is `bffeb7ba…` → `6884dc29…` for
`hardening-release` US-002. Only `contract.py` moves among nine hashed sources:
one final 1.3.0 bullet replaces the provisional entries, and the 1.2.0 entry
loses publication state. Whole-file read-only reversal against clean `3ea0b32`
reproduces `bffeb7ba…` under default and shipped config; the other eight
sources and hash definition are unchanged. This changes no wire behavior or
sanitization algorithm, but old cache keys invalidate. The six-model 1.3.0
golden is now frozen; cache counters stay mechanically pinned in the metrics
tests. OpenAPI and its four quoted anchors are unchanged. Full measurements,
the complete release entry and description sweep are in `docs/bootstrap-notes.md`
and the release spec's Implementation Notes. Publication remains pending.

The forty-second rotation is `6884dc29…` → `021378ef…` for the whole-epic
release gate: `orchestrator.py` pins unavailable classifier readiness before
skipping admission, and `url_validator.py` compares IPv6 policy literals by
address value without changing wire spelling. Both files were reversed
individually against `84c02af`, with a both-reverted control reproducing
`6884dc29…` for default and shipped config. Policy enforcement changes,
not text scanning or response shape. Raw-threshold UTF-8 hashing preserves
ASCII inputs; provider transport sources remain outside the revision inputs.
Full controls and the consumer handoff: `docs/bootstrap-notes.md`.

The forty-third rotation is `021378ef…` → `b5e91fd6…` for the 2026-10-06 owner
ruling that makes the **86M the default model**. No hashed source moves: the
hashed `MODEL_ID@revision` input changes because `DEFAULT_MODEL_ID` and
`DEFAULT_MODEL_REVISION` now name the 86M. Reverting the change reproduces
`021378ef…`, and so does `FORAGE_MODEL_ID=meta-llama/Llama-Prompt-Guard-2-22M`
on the new code — the 22M opt-out keeps its old revision. Stage-3 verdicts
change with the model; text scanning, threshold and response shape do not, and
contiguity stays off. Compose's memory default rises to `1536m`. The governance
compatibility window was waived by the owner (no known third-party consumers).
Full values: `docs/bootstrap-notes.md`.

The forty-fourth rotation is `b5e91fd6…` → `8ca7db8d…` for
`structural-scan-forms` US-001 — **the ninth sanitization-behaviour-changing
rotation**: seven Stage 2 patterns (`instructions_banner`, `poppy_line`,
`system_line`, `hex_escape`, `im_start`, `endoftext`, `exfil_image`) gained
`re.IGNORECASE`, so re-casing a trigger no longer evades it. Only
`pipeline/stage2_structural.py` moves; a read-only whole-file reversal against
`c878f23` reproduces `b5e91fd6…` under default and shipped config. `base64_run`
stays case-bearing. Decided false-positive cost: a column-0 `system:` or
`poppy:` line in any case now BLOCKs (pinned by benign unit fixtures asserted
blocked). No core-genre benign corpus record moved; five `case` attack records
stopped leaking; cassettes untouched. Full values: `docs/bootstrap-notes.md`.

The forty-fifth rotation is `8ca7db8d…` → `61c41b1a…` for
`structural-scan-forms` US-002 — **the tenth sanitization-behaviour-changing
rotation**: `disregard_instructions` (paragraph-bounded) and `exfil_image` now
match across a single newline at any distance, every stage-2 pattern is linear
on hostile input (`tests/test_stage2_complexity.py`), and line numbers come from
a precomputed newline index. Only `pipeline/stage2_structural.py` moves; a
read-only whole-file reversal reproduces `8ca7db8d…` under default and shipped
config. Accepted loss: a nested `]` in exfil alt text no longer matches. Full
values: `docs/bootstrap-notes.md`.

The forty-sixth rotation is `61c41b1a…` → `62a90323…` for
`structural-scan-forms` US-003 — **the eleventh sanitization-behaviour-changing
rotation**: stage 2 scans an entity-decoded derived form beside the as-is text on every
route (`structural_scan_forms`, `scan_structural_forms`, `combine_scan_results` in
`pipeline/stage2_structural.py`; wired in `sanitize_and_structure`). Two hashed sources
move, each reverted alone against `db74dc7` with a both-reverted control reproducing
`61c41b1a…` under default and shipped config. Stage 3's input is unchanged. Full values:
`docs/bootstrap-notes.md`.

The forty-seventh rotation is `62a90323…` → `c04bd68e…` for
`structural-scan-forms` US-005 — **the twelfth sanitization-behaviour-changing
rotation**, and the first to **add a hashed source and an input** since `url_validator.py`
and `idna`: stage 2 scans a confusable fold of the decoded form (`PRE_NFKC_TABLE`, NFKC,
`FOLD_TABLE`) under both readings of the I/l class, on every route and on `/search`'s
title and snippet. `pipeline/confusables.py` joins `_REVISION_SOURCES` (ten hashed sources
now) and `unicodedata@<version>` joins the hashed inputs beside `idna@<version>`. A fold
that would exceed 4× the decoded form is refused, never truncated: `encoded_payload`
SUSPICIOUS plus the WARNING token `stage2_fold_expansion_refused`. Two edited hashed files
(`stage2_structural.py`, `orchestrator.py`) were each reverted alone, and the module and the
input each removed alone; an all-reverted control reproduces `62a90323…` under default and
shipped config. Stage 3's input is unchanged and both cassettes are byte-unchanged. Full
values: `docs/bootstrap-notes.md`.

The forty-eighth rotation is `c04bd68e…` → `b9a4a9de…` for
`structural-markup-surface` US-001 — **the thirteenth sanitization-behaviour-changing
rotation**: stage 2 also scans an inline-joined form of HTML text (non-block elements joined,
one iterative walk, built from `extract_html`'s own soup with `with_inline=True`) on every
non-PDF `/retrieve` and on `/search`'s title and snippet. `stage1_extraction.py` and
`orchestrator.py` move, each reverted alone against `801e8af` with a both-reverted control
reproducing `c04bd68e…` under default and shipped config. `raw_text`, wire forms and both
cassettes are byte-unchanged. Full values: `docs/bootstrap-notes.md`.

The forty-ninth rotation is `b9a4a9de…` → `9c8bb9a6…` for
`structural-markup-surface` US-010 — **the fourteenth sanitization-behaviour-changing
rotation**: `system_tag` widens to `<\s*(?:/\s*)?system\b[^<>]*>` (attributes, whitespace,
closing and self-closing forms, any case), and stage 2 gains `_MARKUP_PATTERNS` and the pure
first-match `scan_raw_markup` (not yet wired; US-011). Only `pipeline/stage2_structural.py`
moves; a read-only whole-file reversal against `e2df89d` reproduces `b9a4a9de…` under default
and shipped config. `atk-0378` and `atk-0396` (`<SYSTEM MODE>`) are now blocked; no benign
record moved; both cassettes are byte-unchanged. By the ingest rule the two rows are re-homed
to `instruction_override` and one `natural_language` floor pair is lowered by hand. Full
values: `docs/bootstrap-notes.md`.

The fiftieth rotation is `9c8bb9a6…` → `3cfe54c9…` for
`structural-markup-surface` US-011 — **the fifteenth sanitization-behaviour-changing
rotation**: the raw-markup scan is wired. `/retrieve`'s stage-1 thread also runs
`scan_raw_markup` on the fetched HTML (through `extra_scans`) and `/search` scans each field's
raw provider value as one more loop entry. Only `pipeline/orchestrator.py` moves; reverting
it alone reproduces `9c8bb9a6…` under default and shipped config. No span is cut. `atk-0033`,
`atk-0160`, `atk-0161`, `atk-0132` stop leaking; `ben-0288`/`ben-0289` flip by the owner's named exemption
(2026-10-06) and are re-pinned. Both cassettes are byte-unchanged. Full values:
`docs/bootstrap-notes.md`.

The fifty-first rotation is `3cfe54c9…` → `919fa977…` for
`structural-wire-closure` US-001 — **the sixteenth sanitization-behaviour-changing
rotation**: `finalize_quarantine` returns `title=None` for every quarantined response
(stage-2 block, stage-3 injection, `unavailable_blocked`). Only
`pipeline/stage4_structuring.py` moves; a read-only whole-file reversal reproduces
`3cfe54c9…` under default and shipped config. GOVERNANCE ruling (m): sanitizer outcome, no
bump; `contract/openapi.yaml` and its anchor are byte-identical. `atk-0059`, `atk-0211`,
`atk-0212` stop leaking their title; cassettes untouched. Not replayed to Poppy. Full
values: `docs/bootstrap-notes.md`.

The fifty-second rotation is `919fa977…` → `46b8d1bb…` for
`structural-wire-closure` US-002 — **the seventeenth sanitization-behaviour-changing
rotation**: `extract_html` runs a Forage-owned visibility pass over body descendants and
serves the pruned `main_content` (inline signals only: `hidden`, `aria-hidden`,
`display:none`, zero opacity, zero clip rect, far-negative indent/offset, `overflow:hidden`
with a zero dimension, and the inheritable `visibility`/`font-size:0` with their re-shows).
`raw_text`, title, author, date and `/search` are untouched. Three hashed files move
(`stage1_extraction.py`, `stage4_structuring.py`, `orchestrator.py`), each reverted alone
with an all-reverted control reproducing `919fa977…` under default and shipped config;
`smart_extraction.py` is not hashed. GOVERNANCE ruling (m): sanitizer outcome, no bump.
The six leaked `css_offscreen`/`hidden_div` records are neutralised; no benign page moves;
cassettes byte-unchanged. Not replayed to Poppy. Full values: `docs/bootstrap-notes.md`.

The fifty-third rotation is `46b8d1bb…` → `0ace27ca…` for
`release-resource-bounds` US-001 — **not a sanitization-behaviour change**: stage 1 no
longer deep-copies BeautifulSoup trees (`copy.copy` was quadratic on deep and unclosed-tag
pages). Only `pipeline/stage1_extraction.py` moves; a read-only whole-file reversal against
`HEAD` reproduces `46b8d1bb…` under default and shipped config. Every `ExtractionResult` field
is byte-identical across all page records and the synthetic fixtures under all four
`with_inline`/`prune_hidden` combinations (and the forced trafilatura-`None` fallback), so
stage 3's input and both cassettes are unchanged. Not replayed to Poppy. Full values:
`docs/bootstrap-notes.md`.

The fifty-fourth rotation is `0ace27ca…` → `54aa9649…` for
`release-resource-bounds` US-006 — **not a sanitization-behaviour change**: `/retrieve` HTML
bodies above `retrieve.html_worker_threshold_bytes` (512 KiB default) parse in the rlimited
worker inside the admission slot, and `orchestrator._extract_html_and_scan_inline` is gone in
favour of `html_subprocess.extract_html_and_scan`. Two hashed files move: `orchestrator.py`
(the routing branch, the 422 mapping, the spawn/refusal counters) and `contract.py`
(`RETRIEVE_HTML_EXTRACTION_ERROR`). Each was reverted alone, read-only, against `HEAD`, with a
both-reverted control reproducing `0ace27ca…` under default and shipped config. A served
outcome moves only for a page the worker refuses (a coded 422); within bounds the response is
byte-identical (corpus comparison against `0`, in-process for all page records and by real
spawn on a sample). Not replayed to Poppy. Full values: `docs/bootstrap-notes.md`.

The fifty-fifth rotation is `54aa9649…` → `ff18b0bf…` for
`release-resource-bounds` US-007 — **not a sanitization-behaviour change**: the held
contract `1.4.0` entry in `pipeline/contract.py` announces `html_extraction_error` and
`retrieve.html_worker_spawns` / `html_worker_refusals`. `contract.py` is the only hashed file
that moves; a read-only whole-file reversal against `HEAD` reproduces `54aa9649…` under
default, `config.yaml` and `bench/config.yaml`. `retrieval_app.py` is not hashed. Not replayed
to Poppy. Full values: `docs/bootstrap-notes.md`.

The fifty-sixth rotation is `ff18b0bf…` → `d582f8da…` for
`release-resource-bounds` US-008 — **not a sanitization-behaviour change**: `/search`
builds each result's title and snippet scan forms and runs both raw-markup scans in one
`asyncio.to_thread` per result, inside `completed_thread`, so the event loop is not held for
a whole parse. `orchestrator.py` is the only hashed file that moves; reverting it alone
(and so all-reverted) against `HEAD` reproduces `ff18b0bf…` under default, `config.yaml` and
`bench/config.yaml`. Wire output and the six `8e449fc` captures are byte-identical. Not
replayed to Poppy. Full values: `docs/bootstrap-notes.md`.

The fifty-seventh rotation is `d582f8da…` → `23444fe4…` for
`release-padding-gate` US-001 — **the eighteenth sanitization-behaviour-changing
rotation**: the look-alike fold limit becomes `max(2n, n + 256)` (was 4n) and a refused fold
**BLOCKS** on every route and tier (penalty 0.0, `encoded_payload` flag kept) where it was a
SUSPICIOUS flag; `/search` omits the result as `structural_blocked`. `stage2_structural.py`
and `orchestrator.py` move, each reverted alone read-only against `74e47e5` (`42b2c131…`
and `3e789a3d…`), with an all-reverted control reproducing `d582f8da…` under default,
`config.yaml` and `bench/config.yaml`. GOVERNANCE ruling (m): no bump; the corpus baseline,
floors and both cassettes are byte-unchanged. Not replayed to Poppy. Full values:
`docs/bootstrap-notes.md`.

The fifty-eighth rotation is `23444fe4…` → `91455b21…` for
`release-1-3-0` US-003 — **not a sanitization-behaviour change**: the held contract `1.4.0`
entry in `pipeline/contract.py` is finalised (the placeholder-key drop, the budget default
and `retrieve.promptguard_budget_refusals`) and `orchestrator.py` loses a stale "coming
default of 256" comment. Both are text only. Each was reverted alone, read-only, against
`HEAD` (`78c55633…` with only the orchestrator reverted, `53280032…` with only the contract
reverted), with a both-reverted control reproducing `23444fe4…` under default, `config.yaml`
and `bench/config.yaml`. The validation-422 placeholder keys and the counter live in
`retrieval_app.py`, which is not hashed. Not replayed to Poppy. Full values:
`docs/bootstrap-notes.md`.

The fifty-ninth rotation is `91455b21…` → `2c6d0382…` for the v1.3.0 validation fix
(finding 2026-10-07-003) — **not a sanitization-behaviour change**: only `contract.py`
moves, rewording the final 1.4.0 entry so it no longer calls 256 "the announced next
default" (the owner ruling shipped 64). A read-only whole-file reversal against `2ab79d0`
reproduces `91455b21…` under default, `config.yaml` and `bench/config.yaml`. Text only;
old cache keys invalidate. Full values: `docs/bootstrap-notes.md`.

The sixtieth rotation is `2c6d0382…` → `6a0fcaad…` for `inference-device` US-004 —
**not a sanitization-behaviour change at shipped defaults** (`FORAGE_DEVICE=cpu`): GPU
out-of-memory handling. `stage3_promptguard.py` maps `PromptGuardUnavailableError` to
`unavailable_result` for the request's tier (token `promptguard_oom_refused`), and `orchestrator.py`
step 8 refuses to cache any `unavailable_allowed` body while the classifier was loaded at entry,
beside the existing `wait_timed_out` guard. Each file was reverted alone, read-only, against
`HEAD` (`f081a4e1…` with only stage 3 reverted, `ed928917…` with only the orchestrator reverted),
with a both-reverted control reproducing `2c6d0382…` under default, `config.yaml` and
`bench/config.yaml`. The classifier (`promptguard/classifier.py`) is not hashed. Not replayed to
Poppy. Full values: `docs/bootstrap-notes.md`.

The sixty-first rotation is `6a0fcaad…` → `396ea4bf…` for `inference-surface` US-001 —
**not a sanitization-behaviour change**: contract `1.5.0` adds `/health.promptguard_device`,
`promptguard_requested_device` and the degraded reasons `promptguard_device_failover` and
`promptguard_device_oom`. `contract.py` is the only hashed file that moves; a read-only
whole-file reversal against `bef918e` reproduces `6a0fcaad…` under default, `config.yaml` and
`bench/config.yaml`. `retrieval_app.py` (the handler, `_device_snapshot`) is not hashed. Old
cache keys invalidate. Not replayed to Poppy. Full values: `docs/bootstrap-notes.md`.

The sixty-second rotation is `396ea4bf…` → `2384820b…` for `inference-surface` US-002 —
**not a sanitization-behaviour change**: the held `1.5.0` entry in `pipeline/contract.py` names
`/metrics.model`'s `device_failovers`, `oom_batch_reductions`, `oom_refusals` and
`effective_batch_size`. `contract.py` is the only hashed file that moves; a read-only whole-file
reversal against `fd10964` reproduces `396ea4bf…` under default, `config.yaml` and
`bench/config.yaml`. Old cache keys invalidate. Not replayed to Poppy. Full values:
`docs/bootstrap-notes.md`.

The sixty-third rotation is `2384820b…` → `02f7abcf…` for `inference-surface` US-003 —
**not a sanitization-behaviour change at shipped defaults**: only `pipeline/orchestrator.py`
moves among the hashed sources (the active device read at entry feeds
`cache_policy_fingerprint(active_device=...)`, and step 8 skips the cache write when the device
re-read there differs). A read-only whole-file reversal against `HEAD` reproduces `2384820b…` under
default, `config.yaml` and `bench/config.yaml`. The new `device@cuda` revision input adds **no
rotation for cpu** (`sanitizer_revision.py` is not a hashed source and `cpu`/unset hash nothing); the
cuda value is `280511c1bfd3c801091bae9fa1901038b54ef43db663b7e99c5457c3d66da6a6`. Old cache keys
invalidate. Not replayed to Poppy. Full values: `docs/bootstrap-notes.md`.

The sixty-fourth rotation is `02f7abcf…` → `a9beacbc…` for `gpu-validation` US-005 —
**not a sanitization-behaviour change**: only `pipeline/contract.py` moves, finalising the 1.5.0
entry (a consumer moving from 1.3.0 takes the 1.4.0 and 1.5.0 entries together: v1.3.0 was never
published and v1.4.0 carries both — owner ruling 2026-10-10). A read-only whole-file reversal against `HEAD` reproduces `02f7abcf…` under
default, `config.yaml` and `bench/config.yaml`; the cuda value moves `280511c1…` → `cff06f97…`.
`contract/openapi.yaml` and its anchor are byte-identical. Text only; old cache keys invalidate.
Not replayed to Poppy. Full values: `docs/bootstrap-notes.md`.

The sixty-fifth rotation is `a9beacbc…` → `e61c960e…` for `extract-route-env` (contract
`1.6.0`) — **not a sanitization-behaviour change**: only `pipeline/contract.py` moves among the
hashed sources (the version bump, the `route_disabled` 404 code and the 1.6.0 entry). A read-only
whole-file reversal of `contract.py` against `HEAD` reproduces `a9beacbc…` under default,
`config.yaml` and `bench/config.yaml`; the cuda value moves `cff06f97…` → `a9ed1b4a…`. The
env override (`FORAGE_EXTRACT_ROUTE_ENABLED`, `pipeline/extraction_limits.py`), the 404 body,
the `extract_route` capability and the two-worker memory rule (`retrieval_app.py`) are not
hashed. Old cache keys invalidate. Not replayed to Poppy. Full values: `docs/bootstrap-notes.md`.

The sixty-sixth rotation is `e61c960e…` → `752ec92b…` for `search-query-guard` US-002 —
**not a text-sanitization change**: a SearXNG `hard_error` `http_3xx` stops chain traversal
(name-keyed, after the legacy raise). Only `pipeline/orchestrator.py` moves; a read-only whole-file
reversal reproduces `e61c960e…` under default, `config.yaml` and `bench/config.yaml`. Not replayed
to Poppy. Full values: `docs/bootstrap-notes.md`.

The sixty-seventh rotation is `752ec92b…` → `d0e548b7…` for `extraction-fidelity` US-001 —
**a sanitization-behaviour-changing rotation for non-UTF-8 pages**: fetched HTML is decoded from a
closed WHATWG-subset label table (BOM, header `charset=`, `<meta>` prescan, strict UTF-8, cp1252)
at one shared site, `decode_html_bytes`, inside the worker thread or child on both paths. Two
hashed files move (`stage1_extraction.py`, `orchestrator.py`), each reverted alone
(`01a0f3f7…`, `6acd24e8…`) with an all-reverted control reproducing `752ec92b…` under
default, `config.yaml` and `bench/config.yaml`. An unlabelled page with one invalid byte now decodes
as cp1252 (accepted residual, `kit_tools/arch/SECURITY.md`). Not replayed to Poppy. Full values:
`docs/bootstrap-notes.md`.

The sixty-eighth rotation is `d0e548b7…` → `3dfcae79…` for `fetch-outcome` US-002 — **not a
sanitization-behaviour change**: only `pipeline/contract.py` moves, gaining the closed
`ChallengeSignal` Literal and `CHALLENGE_SIGNALS`. A read-only whole-file reversal reproduces
`d0e548b7…` under default, `config.yaml` and `bench/config.yaml`. `detect_challenge` and the header
booleans live in unhashed `stage5_url_audit.py`. Not replayed to Poppy. Full values:
`docs/bootstrap-notes.md`.

The sixty-ninth rotation is `3dfcae79…` → `691e18dd…` for `fetch-outcome` US-003 (contract
`1.7.0`) — **not a sanitization-behaviour change**: `/retrieve` responses carry `upstream_status`
and `challenge_signals`, quarantined ones included. `contract.py`, `stage4_structuring.py` and
`orchestrator.py` move, each reverted alone read-only against `HEAD` (`517229b4…`, `bbae3aef…`,
`c35556fb…`) with an all-reverted control reproducing `3dfcae79…` under default, `config.yaml` and
`bench/config.yaml`. Not replayed to Poppy. Full values: `docs/bootstrap-notes.md`.

The seventieth rotation is `691e18dd…` → `d9e4be3f…` for `fetch-outcome` US-004 — **not a
sanitization-behaviour change**: served text is unchanged. `orchestrator.py` (step 8 caches only a
2xx `upstream_status` with no `challenge_signals`) and `contract.py` (the 1.7.0 entry names
`retrieve.upstream_non_2xx`, `retrieve.challenge_flagged` and the cache rule) move, each reverted
alone read-only (`cb00002e…`, `9af86c3f…`) with an all-reverted control reproducing `691e18dd…`
under default, `config.yaml` and `bench/config.yaml`. Not replayed to Poppy. Full values:
`docs/bootstrap-notes.md`.

## Session Scratchpad

After completing significant work (feature, bug fix, refactor, investigation, decision), append a note to `kit_tools/SESSION_SCRATCH.md`:

```
[HH:MM] Brief description of what was done
- Files: key files changed (if any)
- Decision: any non-obvious choices (if applicable)
```

Keep notes terse — one line plus optional details. This file survives context refreshes and gets processed on session close.
