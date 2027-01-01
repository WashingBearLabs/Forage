# Contract governance

How `contract/openapi.yaml` and `CONTRACT_VERSION` are versioned, what each class of
change costs the consumer on the other end, and the rulings this repository has already
recorded so nobody has to re-derive them. Written by `feature-forage-contract` US-003.

The promise every rule below serves:

> A consumer written against contract `X.Y.Z` keeps working on any later `X.*.*`, and is
> expected to **refuse to activate** on a major mismatch rather than guess.

Classifying a change is therefore always the same question asked three ways: does it move
a wire byte, can a consumer written against today's version still parse and act on every
response, and does every name it already knows still mean what it meant?

---

## What this document governs

| Artifact | Where | Generated? |
|---|---|---|
| `CONTRACT_VERSION` | `pipeline/contract.py` | no — hand-bumped, and the only hand-edit in this list |
| The frozen document | `contract/openapi.yaml` | **yes** — `uv run python -m scripts.export_contract` |
| The trust anchor | `contract/openapi.yaml.sha256` | **yes**, same command |
| The MCP tool artifact | `contract/mcp-tools.json` | **yes**, same command |
| The MCP trust anchor | `contract/mcp-tools.json.sha256` | **yes**, same command |
| The drift check's committed failure case | `tests/fixtures/contract/unregenerated_openapi.yaml` | **yes**, same command |
| Schema fixtures | `tests/golden/contract_X_Y_Z.json` | by hand, one per contract version |
| What the running service serves | `/openapi.json` `info.version`, `/health`'s `contract_version` | from `CONTRACT_VERSION` at import |

The current contract version is **1.11.0**. *(That sentence is checked against
`pipeline/contract.py` by `tests/test_governance_docs.py`; a bump that leaves it stale is
a red test, not a stale doc.)*

**Not** governed here, and deliberately independent:

- the **image tag** — [`docs/releases.md`](../docs/releases.md) owns it (see "Two semvers,"
  below);
- `pyproject.toml`'s `version`, which is packaging metadata nothing in the release path
  reads;
- `sanitizer_revision`, a mechanically-derived hash of pipeline *behaviour*
  (`pipeline/sanitizer_revision.py`). It rotates on its own schedule, it is not a semver,
  and it is not a contract change — `kit_tools/docs/GOTCHAS.md` carries its rotation
  history and the rule for taking one deliberately.

---

## Two semvers, independent — and the mapping is mechanized

Forage publishes two version numbers that move for different reasons:

| | Moves when | Example |
|---|---|---|
| **Image tag** (`ghcr.io/washingbearlabs/forage:X.Y.Z`) | anything ships — a bug fix, a dependency bump, a doc change in the image | `v1.0.0` |
| **`CONTRACT_VERSION`** | the wire shape changes, by the rules below | `1.1.0` |

They are not expected to agree and usually will not. **The first release cut after this
spec is image `v1.0.0` serving contract `1.1.0`** — a 1.0 image because the repository is
publishing a frozen, sha256-anchored contract for the first time, and a contract still at
1.1.0 because freezing a document changes no wire byte. (That tag is cut by this spec's
**US-004**, whose job it is to land the in-image `COPY` and the Release assets first; a
`v1.0.0` tagged before them would ship a contract-less release that nothing can re-cut.)

`v1.1.0` shipped on **2026-09-18**, serving contract `1.2.0`.
Image `v1.2.0` published contract `1.3.0` on **2026-09-23**, but failed
healthy-model verification and must not be deployed. The corrected image
`v1.2.1` published and passed verification on **2026-09-23**; it retains
contract `1.3.0`, whose window opened in
`hardening-search-sanitization` US-004 and was frozen by `hardening-release`
US-002. Withdrawing a defective image does not withdraw its contract version.
The archived release spec's US-005 handoff records replacement verification;
`docs/releases.md` records completed recovery and withdrawal.
The next mapping is **prepared, not yet published**: image `v1.6.0` serves contract `1.11.0`,
which carries 1.10.0 too (it was not published separately). The last published mapping is
image `v1.5.0` (2026-12-27, verified): contract `1.9.0`, which
carries 1.6.0, 1.7.0 and 1.8.0 too (none was published separately). Before it, image `v1.4.0`
(2026-10-11, verified) served contract `1.5.0`, which
carries 1.4.0 too (image `v1.3.0` was never published, owner ruling 2026-10-10). Before that,
image `v1.2.2` (2026-10-04, verified) served contract `1.3.0`, unchanged from `v1.2.1`. Both "next MINOR" windows are **closed in 1.4.0** (2026-10-07): ruling (g)'s
`retrieve.max_promptguard_chunks` flip (to `64`) and ruling (l)'s validation-422 key drop.
**No compatibility window is open.** A process built from this tree reports contract
`1.11.0` on `/health`: `1.11.0` is on `main`, prepared as image `v1.6.0` and not yet published,
and `1.9.0` ships in image `v1.5.0`.
The `1.11.0` entry (`egress-proxy`) is closed: `/health` capabilities gains `egress_proxy`,
`degraded_reasons` gains `egress_proxy_unavailable` and `egress_proxy_degraded`, and `/metrics`
gains an `egress` section of totals (ruling (r)).
The `1.10.0` entry (`mcp-surface`) is closed: `/health` capabilities gains `mcp`, `/metrics`
gains an `mcp` section, and `contract/mcp-tools.json` joins the governed artifacts (ruling (q)).
Contract `1.6.0` (`extract-route-env`), `1.7.0` (`fetch-outcome`), `1.8.0`
(`fetch-transport-surface`) and `1.9.0` (`policy-core`, ruling (n)) were published together
in `v1.5.0`. `contract_1_5_0.json`, published in `v1.4.0`, is frozen beside
`contract_1_6_0.json`, `contract_1_7_0.json`, `contract_1_8_0.json`, `contract_1_9_0.json`, `contract_1_10_0.json` and `contract_1_11_0.json`.
Image `v1.0.0` serving contract `1.11.0` is not a mapping that exists; the example above stays the one that shows
the two semvers diverging.

**1.7.0 classification (`fetch-outcome`): MINOR, no new ruling.** `RetrievedContent` gains two
response fields, `upstream_status` and `challenge_signals`, which is additive. The same entry
tightens cache admission: a non-2xx or challenge-flagged response is no longer written to the
content cache. That refuses nothing a consumer previously received, so it carries no bump of its
own. A later `challenge_signals` member arrives under this same MINOR row; consumers treat an
unknown member as evidence of a challenge, so no ruling is needed for it either.

**1.8.0 classification (`fetch-transport-surface`): MINOR, no new ruling.** `/health` gains two
always-present response fields, `fetch_transport` and `fetch_impersonation_version`: the
standing-example added-field case. `fetch_transport` is an **open vocabulary** (`impersonate` and
`httpx` today), so a later transport is another additive MINOR, not a MAJOR. Publishing the
curl_cffi version on the unauthenticated `/health` is a deliberate disclosure, following the
precedent of `promptguard_model` and `sanitizer_revision`: the impersonated fingerprint is already
visible to every site Forage fetches through its TLS and HTTP/2 handshake, so the version adds
little, and operability (seeing a stale bundled native stack) outweighs the marginal help to an
attacker who can already reach an unauthenticated, SSRF-capable service.

A human line in a release note claiming "this image serves contract 1.1.0" would be the
last unmechanized integrity claim in the release path, so it is not a human line. The
`publish` job in [`.github/workflows/ci.yml`](../.github/workflows/ci.yml) does three
things on a `v*` tag:

1. **Read the contract version from the tagged tree** — parses `CONTRACT_VERSION` out of
   `pipeline/contract.py` at the tagged commit. No version literal exists anywhere in that
   job's shell; `tests/test_ci_workflow.py` asserts the absence.
2. **Create the GitHub Release** — whose body carries the line `contract: <version>`,
   interpolated from step 1.
3. **Assert the Release body advertises the tagged tree's contract version** — reads the
   published body back with `gh release view` and fails the run on an anchored regex miss.

Emitting and asserting in the same job is the point: the claim and its check cannot drift
apart, because one value feeds both. `tests/test_ci_workflow.py::TestReleaseContractMapping`
guards the shape of all three steps, including that they fire on the service lane's `v*`
tags only and never on the companion image's `searxng-v*`.

**A withdrawn image tag does not withdraw a contract version.** When a publish run fails
its own layer-identity gate, the rule (set when `v0.9.2-rc` did exactly that) is to
withdraw the git tag *and* delete the GHCR package version —
[`docs/releases.md`](../docs/releases.md), "Withdrawn tags". Contract versions are not
withdrawn and never reused: the number describes a wire shape, and a shape that was
published once stays described. Re-cut the image, not the contract.

---

## Classifying a change

Work down the table; the first row that matches wins — with one boundary exception: before the freeze boundary (§ The freeze boundary), a documentation-only change that a row would classify as PATCH is **no bump**; the section below owns that call.

| Class | The change | Consumer cost |
|---|---|---|
| **MAJOR** | A response field is removed, renamed, or changes type. A status code a client observes changes. An existing enum member's **meaning** changes. A request field becomes required, or an accepted request value stops being accepted. A route disappears. | Breaks. The consumer is expected to refuse to activate. |
| **MINOR** | A new **optional** request field or parameter. A new response field. A new member of a vocabulary consumers bucket unknowns for (`degraded_reasons`, `omitted_by_reason`, `capabilities`, the error codes). A new route. An expedited security tightening shipped with a compatibility window (below). | None, if the consumer ignores what it does not know. |
| **PATCH** | The **published document** moves but the wire does not: a description fix, a corrected example, a tightened schema annotation, a dependency bump that reflows the render. | None. Regenerate; do not re-read the code. |
| **no bump** | Neither the wire nor the published document moves: tests, comments, internals, a refactor behind an unchanged surface. | None, and nothing to announce. |

Two mechanical helpers decide the top two rows for you, so the judgement call is smaller
than it looks:

- **"Does it move a wire byte?"** — `tests/test_contract_errors.py` and
  `tests/test_contract_metrics.py` compare each emission site's serialized bytes against
  its mirror model. If a change moves a wire byte, one of them goes red and tells you
  which site.
- **"Does it move the document?"** — `tests/test_contract_export.py` regenerates
  `contract/openapi.yaml` in memory and diffs it against the committed file. If it moves
  the document, that test is red until you run the exporter.

A change that makes **neither** test red is a no-bump change, whatever else it touched.

### The freeze boundary, and why "pre-freeze / post-freeze" appears below

Before this spec, `contract/openapi.yaml` did not exist: the document was generated
per-request by FastAPI and no consumer held a copy to diff. A documentation-only change
therefore moved nothing anybody had — hence ruling (a)'s *no bump*.

From the first release that publishes the document as an artifact (image `v1.0.0`, serving
contract `1.1.0` — US-004), the document **is** an artifact, with a committed sha256 anchor
and consumers who vendor it. A documentation-only change now moves bytes those consumers
can see and must re-vendor, which is exactly what PATCH is for.

So: *pre-freeze, a doc-only change is no bump; post-freeze it is a PATCH.* That boundary is
crossed once, by US-004, and this paragraph is the whole of the difference.

---

## The six worked examples

The questions this document must answer without a human in the loop. Every row is decided
by the table above; the "Why" column shows which rule fired.

| # | The change | Class | Why | What you do |
|---|---|---|---|---|
| 1 | **Remove a response field** (say, `sanitizer_revision` off the `/extract` 422 body) | **MAJOR** | A field the consumer reads disappears. Poppy hard-rejects that exact body without it, which is what a major mismatch is *for*. | Bump major, regenerate, add `tests/golden/contract_2_0_0.json`, announce. |
| 2 | **Add an optional request parameter** | **MINOR** | Old callers omit it and get today's behaviour; nothing they send stops being accepted. | Bump minor, regenerate, add the new golden, note it in the Release body. |
| 3 | **Fix a description** (a typo, a clarified sentence) | **PATCH** post-freeze / **no bump** pre-freeze | No wire byte moves; the published document does. | Bump patch (post-freeze), regenerate — the drift check is red until you do. |
| 4 | **Change an enum member's meaning** (e.g. `degraded` stops meaning "PromptGuard absent" and starts meaning "cache absent") | **MAJOR** | The name is unchanged, so no consumer can detect it — the most dangerous change in this table and the reason "meaning" is called out separately from "shape". | Bump major, regenerate, announce loudly. Prefer adding a *new* member (MINOR) over redefining an old one. |
| 5 | **A schema-doc tightening with no wire-byte change** (an enum rendered where a bare `string` was, a field documented as required that always was) | **no bump** pre-freeze / **PATCH** post-freeze | `model_json_schema()` moves, the wire does not — the parity tests prove which. Ruling (a) is this case, decided pre-freeze. | Regenerate the contract **and** the golden fixture in the same commit; bump patch post-freeze. |
| 6 | **An urgent security tightening** (a value that used to be accepted must stop being accepted) | **expedited MINOR, with a compatibility window** — never a silent break | Stopping acceptance of something is a MAJOR-shaped change; shipping it as a silent MINOR is how consumers break in production on a patch upgrade. The window is what makes the MINOR honest. | See the next section. |

### Example 6 in full: expedited security changes

An urgent fix does not get to skip the rules; it gets a faster lane through them.

1. **Ship the tightening compatibly where that is possible.** The new, stricter behaviour
   arrives alongside the old one — a new field, a new refusal code, an opt-in flag — so a
   consumer upgrading on a MINOR is not broken by the upgrade itself. That is the
   expedited MINOR.
2. **State the compatibility window in the Release body**: what still works, until when.
   At minimum the window spans one further minor release; a dated deadline is better.
   "It will change soon" is not a window.
3. **The removal of the old behaviour is the MAJOR**, cut when the window closes, and it
   is announced again then.
4. **If the vulnerability cannot be fixed compatibly, it is a MAJOR — cut immediately, not
   an expedited MINOR wearing a disguise.** A break announced as a break is recoverable;
   a break shipped as a MINOR is a consumer refusing traffic at 3am with a version number
   that promised it would not.
5. Either way the reporting channel, the supported versions and the posture are in
   [`SECURITY.md`](../SECURITY.md).

---

## Recorded rulings

Nineteen rulings — five from `feature-forage-contract`, eight from
`epic-forage-hardening`, one from `forage-structural-hardening`, three from
`forage-policy-core`, one from `forage-mcp-surface`, one from `forage-egress-proxy` — kept here so the next change re-reads them instead of
re-litigating them. Each cites its source.

### (a) The documentation pass does not bump the contract

**Ruling:** US-001's and US-005's work — the per-status error mirrors, the typed `/metrics`
body, the app metadata — is a **no bump**. The contract stays at `1.1.0`.

**It holds only because the design provably changes zero wire bytes.** The round-1 design
(emit every error through one envelope model) would *not* have qualified: it dropped
`sanitizer_revision`, homogenized four distinct body shapes and omitted five refusal
codes. The corrected design mirrors each emission site and the parity tests hold the
mirror to it, which is what turns "documentation only" from a claim into a measurement.

**Source:** `kit_tools/specs/archive/feature-forage-contract.md`, *Clarifications → Session
2026-09-02* ("does the typing/envelope pass bump the contract? → No — and round 2 tightened
the ruling's premise: it holds only because the design now provably changes zero wire bytes
(parity tests)"), and the US-001 / US-005 *Implementation Notes* in the same file.

### (a2) The documented-but-unreachable `/extract` 413

Added at US-001's verification, 2026-09-11, and **load-bearing for codegen consumers** —
they read statuses, not descriptions.

**What is true:** `DocumentSizeLimitMiddleware` emits
`413 {"error": "content_too_large", "reason": ...}`, and on `/extract` **no HTTP client can
ever observe it**. The middleware refuses by raising out of the ASGI `receive` callable;
FastAPI's form parsing wraps that into `HTTPException(400, "There was an error parsing the
body")` *inside* the middleware's own downstream call, so its `except` never runs. Measured:
a multipart or urlencoded over-sized body gets **400**, a JSON one gets **422**. The byte
cap itself works — nothing over the limit is spooled or extracted.

**Ruling, current state — no bump.** The contract declares **both** statuses on `/extract`:
the 400 that reality sends, and the 413 whose description says it is shadowed. Documenting
a declared-but-unreachable status alongside the reachable one changes no wire byte, so it
carries no bump. A generated client will produce a 413 branch it never enters; that is the
honest shape of the service today, and better than a document that silently promises the
400 does not exist.

**Ruling, the future fix — a wire change, and by this document's table a MAJOR.** Correcting
400 → 413 moves a status code a client observes, which is the MAJOR row. It belongs to
whoever owns the next contract bump, never to a passing refactor. Do not "fix it while
you're in there".

**Source:** `kit_tools/docs/GOTCHAS.md`, *"An over-sized upload gets 400, not the 413 the
size middleware emits"* (the three measurements and the two tests that pin them), and
`kit_tools/specs/archive/feature-forage-contract.md`, US-001 *Implementation Notes* → "⚠ Finding:
the spec's emission map is one shape short, and its 413 is unreachable".

### (b) New omission / degraded enum members are MINOR — with an announcement obligation

**Ruling:** adding a member to `degraded_reasons`, `omitted_by_reason`, `capabilities` or
the error-code vocabulary is a **MINOR**. The first consumer (Poppy) buckets reasons it does
not recognise rather than failing on them, so an added member costs a current consumer
nothing.

**The obligation attached to it:** when the new member is a **security-block reason** — a
reason that means content was withheld or a fetch refused — it must be **announced in the
Release body**, not merely added. A consumer bucketing it as "unknown" is behaving
correctly and silently under-reporting a refusal to its own users; the announcement is what
lets them promote it deliberately.

**Mechanically**, the vocabularies in `pipeline/contract.py` are frozensets derived from
their own `Literal` aliases (`frozenset(get_args(...))`), so a new member updates the type
and the set atomically and cannot half-land. It *will* move `model_json_schema()` and the
document: regenerate the contract and add the golden fixture in the same commit.

**Source:** `kit_tools/specs/archive/feature-forage-contract.md`, US-003 *Implementation Hints*
ruling (b), and US-001 *Implementation Notes* (the derived-Literal composition).

### (c) Golden fixtures are retained, never replaced

**Ruling:** every historical `tests/golden/contract_X_Y_Z.json` stays in the tree.
`contract_1_0_0.json` did not go away when `1.1.0` landed, and `1.1.0` will not go away
when the next version lands.

They are the only artifact that says what an *older* contract looked like in a form a test
can read. A replaced fixture makes "what changed between 1.0.0 and 1.1.0?" a git-archaeology
question instead of a diff of two committed files.

Note what the fixtures pin: `model_json_schema()`, which is strictly more than the wire —
it moves for description and enum-rendering changes too. A documentation-only change
regenerates the *current* fixture (ruling (a)); a wire change adds a **new** file beside it.

**The current version's own fixture is regenerated in place until that version ships.**
Retention is about *published* contracts: a version nobody can pull is not yet a thing a
consumer could have been written against. `1.2.0` went through exactly this window across
`search-provider-abstraction` specs 2-4, with `contract_1_2_0.json` rewritten by each
story that moved the shape, exactly as a documentation-only change rewrites the current
fixture under ruling (a) — and froze the moment `v1.1.0` published it.
**`contract_1_3_0.json` is now frozen**, ahead of the release cut, by
`hardening-release` US-002. Its window opened in `hardening-search-sanitization`
US-004 and allowed in-place regeneration only through that close-out. Later
shape or description changes require a new version and a new golden, never an
edit to this one. This is not a seventh worked example and adds no row to the
table below (`test_there_are_exactly_six`); it qualifies *when* retention starts.

**Source:** `kit_tools/specs/archive/feature-forage-contract.md`, US-003 *Implementation Hints*
ruling (c); the fixture semantics are recorded in US-001 *Implementation Notes* and
`kit_tools/testing/TESTING_GUIDE.md`.

### (d) `/retrieve`'s refusal `reason` echoes resolved private IPs — a documented caveat

**Ruling:** the wire is **unchanged** by this epic and this is a documented caveat, not a
defect to fix in passing. Epic 5 owns any change to it.

**What a consumer must know:** a `private_ip` refusal reports
`URL '<url>' resolves to private IP <ip>` (`url_validator.py`), and `pipeline/orchestrator.py`
passes that text through to the 422 body's `reason` field verbatim. Anyone who can call
`/retrieve` can therefore use Forage as a **DNS-resolution oracle for the network Forage
sits on**: ask it to fetch a name, read the internal address out of the refusal.

Under Forage's stated posture — private network only, with the bearer token optional and
off by default — the caller
already reaches that network, so the echo gives them nothing new. **The caveat is for
deployments that break the posture**: anyone exposing Forage beyond a private network is
exposing internal name resolution with it. Redaction is a wire change (a `reason` string
consumers may parse) and belongs to a contract bump, which is why it is not in this
zero-wire-byte epic.

**Note (2026-12-27):** the posture in this ruling's reasoning was written when Forage had no
authentication at all. It has since moved to an optional bearer token, operator-set policy that a
caller may only narrow, and per-route signals-only; see rulings (n)–(p). The ruling itself is
unchanged: the echo is still a caveat for deployments that break the private-network posture.

**Source:** `kit_tools/specs/archive/feature-forage-contract.md`, US-003 *Implementation Hints*
ruling (d) (round-2 security note); the emission path is `url_validator.py:174` →
`pipeline/orchestrator.py`'s `private_ip` raise sites. Repeated for reporters in
[`SECURITY.md`](../SECURITY.md).

### (e) Bounding and normalising an unexamined pass-through field is additive-behavioural, not PATCH

**Ruling:** routing `SearchResult.engine` through the same normalisation as `title` and
`snippet` — NFC, C0/C1 control deletion, whitespace-run collapse — and truncating it to 64
characters is a **MINOR**, not a PATCH, even though nothing about it adds a field or an
enum member.

**Why PATCH does not fit.** This document's PATCH row is scoped to "the published document
moves but the wire does not" — a description fix, a tightened annotation, a schema render
that changes with no served byte moving. `engine` fails that test on inspection: before this
change it was a bare `isinstance(engine, str)` pass-through with no cap and no
normalisation, so a provider-asserted value over 64 characters, or carrying a control
character, a decomposed Unicode form, or a run of whitespace, now serves differently than it
did — four distinct emitted-value moves (truncation past 64, NFC normalisation, control and
whitespace normalisation, and an empty-after-normalisation value serving as `null` where an
unexamined `""` served before). A `maxLength: 64` annotation is not the only thing that
moved; real response bytes did too, on inputs well under the old (nonexistent) bound.

**Why it is additive rather than breaking.** No existing consumer read anything out of
`engine` that this change removes or renames, and every value the field can still take was
already a legal value of the old, wider type (`str | None`). A consumer that stored the raw
value verbatim sees a narrower one for a minority of inputs; a consumer that did nothing
with it is unaffected. That is the MINOR row's "new response field" case, restated for a
field whose *shape* is unchanged but whose *emitted values* have moved for the first time —
the same class as ruling (b), but a behavioural narrowing on an existing field rather than a
new vocabulary member, so it does not carry ruling (b)'s announcement obligation.

**What does not change.** `engine` remains outside Stage 2's structural scan and outside the
Stage 3 PromptGuard input — it is provider-controlled provenance metadata, not page content
a result's website controls, and this rotation does not add scanning. The residual is
recorded in [`kit_tools/arch/SECURITY.md`](../kit_tools/arch/SECURITY.md)'s
documented-non-vulnerabilities row.

**Source:** `kit_tools/specs/feature-hardening-search-sanitization.md`, US-004 *Implementation
Hints* ("The `engine` bound"); the normalisation function is
`pipeline/orchestrator.py::_normalize_search_text`, already applied to
`unresponsive_engines` under `_MAX_UNRESPONSIVE_ENGINE_LENGTH`.

---

## Bumping the contract: the procedure

1. **Classify** with the table above. If it is a no-bump change, skip to 4.
2. **Bump `CONTRACT_VERSION`** in `pipeline/contract.py`, and extend its docstring's version
   list with one line saying what moved and whether a consumer comparing MAJOR keeps
   working.
3. **Add the golden fixture** `tests/golden/contract_<X>_<Y>_<Z>.json` — a new file; never
   edit an older one (ruling (c)).
4. **Regenerate**, in the same commit:

   ```bash
   uv run python -m scripts.export_contract
   ```

   It writes `contract/openapi.yaml`, `contract/openapi.yaml.sha256` and
   `tests/fixtures/contract/unregenerated_openapi.yaml`. They are consistent only as a set —
   commit all three together, and never hand-edit any of them.
5. **Run the suite.** `tests/test_contract_export.py` is red until step 4 is done, and the
   parity tests are red if you moved a wire byte you thought you hadn't.
6. **Update what states the version in prose**: this document's "current contract version"
   line, `CLAUDE.md`'s invariant 4, `README.md`'s HTTP-surface section.
7. **Announce**: the next Release body carries `contract: <version>` mechanically; a MAJOR,
   or a MINOR under ruling (b)'s announcement obligation, also gets a sentence saying what
   changed and what a consumer must do. That sentence *is* the version's `CONTRACT_VERSION`
   docstring entry from step 2 — not a separate note — and every version needs one: one
   bullet at column 0 opening with the version in double backticks, continuation lines
   indented two spaces, no blank line inside it (a blank line ends the entry). On the tag,
   `publish` extracts that docstring entry, appends it to the Release body under
   `What changed in contract <version>:`, and fails the tag when the version has none;
   `tests/test_ci_workflow.py::TestReleaseContractMapping::test_the_current_contract_version_has_a_docstring_entry`
   fails the PR first.

---

## Consumers

**Get the contract from whichever artifact you already consume, and verify it against the
committed anchor — never against another copy.**

`contract/openapi.yaml.sha256` is the trust root: a `sha256sum`-format line naming the
basename, so it verifies identically from a repository checkout, from a directory of
downloaded Release assets, or from inside the image. Registry tags and Release assets are
mutable; a checksum in the git history at a tag is not.

| Route | How you get it |
|---|---|
| The git tag | `contract/openapi.yaml` + `openapi.yaml.sha256` at `v<version>` |
| Release assets | `gh release download v<version> --pattern 'openapi.yaml*'` |
| In-image | `docker run --rm --entrypoint cat <image> /app/contract/openapi.yaml` |

The MCP tool artifact, `contract/mcp-tools.json` with its anchor `mcp-tools.json.sha256`,
travels by the same three routes (`--pattern 'mcp-tools.json*'` for Release assets, and
`/app/contract/mcp-tools.json` in the image). Vendor it as a second, independent pair with
the procedure below: verify against the anchor from the same tag, never against another
copy. The OpenAPI anchor covers `openapi.yaml` alone, and the MCP anchor covers
`mcp-tools.json` alone. Images older than contract 1.10.0 do not carry the pair.

All three are byte-identical by construction, and two of them are checked on every
release rather than promised:

- the **in-image** copy is read out of the candidate image by `contract_smoke.py` in CI's
  `smoke` job, hashed against the committed anchor, and its `info.version` compared with
  the `contract_version` the running container reports — so the document an image ships
  and the contract it serves cannot disagree;
- the **Release assets** are downloaded back out of the API by the `publish` job, their
  anchor compared against the one committed at the tag, and then verified with the same
  `sha256sum -c` you would run.

The in-image `contract/` directory also carries this governance document, deliberately:
the rules travel with the artifact they govern. It is not part of any checksum — the
anchor covers `openapi.yaml` alone.

**Vendoring procedure** (the shape Poppy's own copy follows):

1. **Pick a tag**, not `latest`. Everything below is "from the same tag" — a document
   from one tag verified against another tag's anchor proves nothing.
2. **Fetch the document and the anchor** by any one of the three routes. They may come
   from different routes, as long as both come from the same tag; the anchor from the
   git tag is the strongest choice, because a registry tag and a Release asset are both
   mutable and a commit is not.
3. **Verify before you look at the content**:

   ```bash
   sha256sum -c openapi.yaml.sha256   # from the directory holding both files
   sha256sum -c mcp-tools.json.sha256 # the MCP pair, if you vendor it
   ```

4. **Commit the verified copy and the anchor together.** Two files, one commit: an
   anchor committed without its document, or a document without its anchor, is a
   re-vendoring nobody can check afterwards.
5. **Re-run the verification in your own test suite.** This is the step that matters
   most and the one most often skipped: without it, a future re-vendoring that forgot
   step 3 lands silently, and the copy you are shipping against is whatever someone
   pasted in.
6. **Record the tag** you vendored from beside the files, so "which contract is this?"
   is answerable without a registry lookup.

At activation, compare **contracts, not revisions**: `/health` carries both
`contract_version` and `sanitizer_revision`, and only the first is a compatibility
statement. `sanitizer_revision` has deliberately diverged between Forage and Poppy's
in-tree copy and says nothing about wire compatibility. The **image tag** is not a
compatibility statement either — image `v1.0.0` serves contract `1.1.0`, and the two move
for different reasons ("Two semvers", above).

### (f) The search audit's fetch-time narrowing is an expedited MINOR

**Source:** `hardening-search-sanitization` US-003.

**Ruling:** `/retrieve` and `/extract` stop accepting two classes of URL they accepted
before — an IPv6 literal that *embeds* a private IPv4 (6to4 `2002:7f00:1::`, Teredo
`2001:0:0:0::80ff:fffe`, NAT64 `64:ff9b::a00:1`, IPv4-compatible `::127.0.0.1`), and any
name under the `.localhost` suffix (`api.localhost`). Each is now refused 422 `private_ip`
where it was fetched. This ships as an **expedited MINOR** inside the open `1.3.0` window,
with **no compatibility window**.

**Why it is not the MAJOR the table says.** The table's "an accepted request value stops
being accepted" row exists to protect a consumer whose working request suddenly breaks. The
values being withdrawn here are exactly the SSRF vectors the row's own security carve-out
(worked example 6) names: an IPv6 literal that embeds a private IPv4 *is* the private IPv4
request, spelled so the guard did not recognise it, and `api.localhost` is `localhost` with
a label prepended — RFC 6761 §6.3 reserves the whole domain for loopback. No legitimate
consumer fetch names one of these; a consumer that does is the request the guard was always
meant to refuse. Worked example 6 routes precisely this to an expedited MINOR.

**Why no compatibility window.** A compatibility window means continuing to serve the
vulnerable behaviour for a named period. For a documentation change that is cheap; for an
SSRF bypass it is the vulnerability, on purpose, for longer. The narrowing is announced
instead: the `1.3.0` docstring entry in `pipeline/contract.py` names both tightenings, and
`kit_tools/docs/TROUBLESHOOTING.md`'s `private_ip` row enumerates the newly refused classes
so an operator reading a 422 finds the reason rather than guessing.

**Scope.** One ruling, two tightenings — the embedded-address classes and the `.localhost`
suffix — because they are the same argument applied to an address and to a name. The
prefix guards are part of the ruling: the NAT64 and IPv4-compatible unwraps only fire
inside `64:ff9b::/96` and `::/96`, because an unguarded low-32 mask would refuse ordinary
public IPv6 (a real Google AAAA, `2a00:1450:4001:80e::200e`, masks to `0.0.32.14`) and
*that* would be a MAJOR-shaped break on legitimate traffic.

### (g) A security tightening that arrives as a new refusal condition on an accepting route

**Source:** `hardening-retrieve-parity` US-001.

**Ruling:** `/retrieve`'s `content_too_large` gains a second `reason`, the fixed literal
`promptguard_budget` (`pipeline/contract.py`). With `retrieve.max_promptguard_chunks` set,
a fetched page whose extracted text exceeds the derived character ceiling is refused rather
than chunked and classified in full. This is **worked example 6 step 1** — a security
tightening shipped compatibly — inside the open `1.3.0` window, and it is the epic's ruling
for this whole *class* of change: a new refusal condition added to a route that previously
accepted the request.

**The four steps, by number** (`contract/GOVERNANCE.md:150-167`):

1. *Shipped compatibly, off by default with the knob.* `retrieve.max_promptguard_chunks`
   ships at `0`, which means no pre-check and no `max_chunks` handed to the classifier —
   byte-for-byte today's behaviour. A consumer upgrading on this MINOR sees no new refusal
   at all. The new reason exists in the vocabulary before anything raises it, the shape
   `1.2.0`'s `chunk` and `1.3.0`'s `blocked_url` both used.
2. *The window is one minor release, and it is named.* The release that ships contract
   `1.3.0` keeps the default at `0`; the next MINOR flips it to `256`. That window is
   stated in `docs/releases.md` and belongs in the Release body, and boot logs one WARNING
   `retrieve_budget_unset coming_default=256` so an operator finds it without reading
   either. *Continuation (2026-10-07): closed in 1.4.0 at `64`, owner ruling 2026-10-07,
   measured; `256` was announced. The WARNING is retired and `0` stays the opt-out.*
3. *The MAJOR is never reached.* Step 3 cuts a MAJOR when the old behaviour is removed.
   It is not removed: `0` stays a legal, documented opt-out after the flip, so an operator
   who needs the old behaviour keeps it by configuration rather than by pinning a version.
4. *Not the step-4 case.* Step 4 is for a vulnerability that cannot be fixed compatibly.
   This one can — the knob is the proof — so it does not get step 4's immediate MAJOR.
   Ruling (f) is the contrasting case in this same epic: an SSRF bypass, where continuing
   to serve the vulnerable behaviour for a named window *is* the vulnerability, so it
   shipped as an expedited MINOR with no window at all.

**What this ruling does not cover.** The two later refusals this spec adds are a different
lane, and the consumer note lists all three with their lanes so nobody merges them:

- `busy` (US-002) is a **capacity** refusal, not a security tightening — a new 422 code,
  MINOR under ruling (b) and carrying that ruling's announcement obligation. The operator's
  knobs are `retrieve.admission_queue_depth` and `retrieve.max_queued_fetch_bytes`;
  `retrieve.fetch_concurrency` is pinned at 1 and is **not** a knob.
- `extraction_failed` (US-003) turns an uncoded 500 into a coded 422, also under ruling (b).
  Nothing that used to be accepted stops being accepted; a failure that used to be shapeless
  gains a shape.

Neither is a worked-example-6 tightening, and neither needs step 2's window.

### (h) Directional domain matching tightens denylists and adds opt-in allowlist suffixes

**Source:** `kit_tools/specs/feature-hardening-hostname-and-config.md`, US-001,
the epic's R8 and ruling 42.

**Ruling:** in the 1.3.0 window, existing multi-label denylist entries cover their
subdomains as well as their apex. This is a pure tightening: single-label denylist
entries remain accepted and exact-only, with **no single-label loosening**.
Bare allowlist entries retain their existing meaning; the leading-dot suffix form
is additive. IP literals remain equality-only.

**Example 6 ("expedited security changes") applies explicitly.** Step 1's compatible
alternative — opt-in leading dots on denylists too — was considered and declined:
it leaves `www.evil.com` unblocked for every existing `evil.com` entry, which is the
bug. For this tightening, the upgrade note in `docs/configuration.md` and the
Release-body line carried by spec 8 stand in for step 2's compatibility window;
this is an explicit expedited MINOR exception, not a claim that an opt-in window
was shipped. Operators must review apex entries before upgrading: a multi-tenant
denylist apex removes every tenant. The old suffix gap is not retained.

The same ruling classifies the `blocked_domain` → `private_ip` precedence swap:
canonical private-name rejection now runs before caller-list comparison, so
`https://evil.local/` with `blocked_domains: ["evil.local"]` returns the latter.
It is a value swap between two existing 422 codes, not a status or shape change,
and rides this announced tightening in the 1.3.0 window.

Ruling 42's `policy_domain_list_too_large` is a **new closed reason** on each
route's existing 422 code (`content_too_large` on `/retrieve`, `search_unavailable` on
`/search`), not a new status or response shape. Its raisers and byte cap belong
to US-007 and US-002 respectively; they do not ship in US-001. US-007 now ships
the `/retrieve` raiser, the configurable 65536-byte per-list default and four
additive metrics fields. `/search`'s raiser remains US-002's. A denylist over
budget is refused whole rather than silently truncated; allowlists retain the
in-budget prefix and count the dropped remainder. The byte cap bounds encode
work after JSON parsing, not request-body admission.

### (i) Shared configurable thresholds are MINOR, with an operator upgrade note

**Source:** `kit_tools/specs/archive/feature-hardening-hostname-and-config.md`, US-005,
epic rulings R10 and R36.

**Ruling:** `SearchRequest.promptguard_threshold` and
`SearchResponse.effective_promptguard_threshold` are additive and ride the held
1.3.0 MINOR. Both request models accept null, meaning the validated configured
default, with the operator ceiling applied **after** default selection on both
fetch routes. `/retrieve`'s default changes from literal 0.85 to the configured
default, shipped as 0.85. This is MINOR because a 1.2.0 client on shipped config
sees identical behavior; the visible default change is bounded to operators who
tuned that key.

The upgrade note must travel to the consumer/release in both directions: a key
above 0.85 now loosens fetch-route blocking unless the ceiling bounds it; below
0.85 tightens it. The old upload-only config knob is gone and the content cache
re-keys. Caller overrides remain bounded. `/extract`'s raw-value coercion and
guard are unchanged, including YAML `true` becoming 1.0; the boot warning names
that exception rather than implying service-wide rejection. Its closure remains
an open question, not an unannounced change in this MINOR.

### (j) Cache oversize skips gain a backend, not a new meaning

**Ruling:** widening `cache.storage_oversize_skips` from memory-only to both
backends is additive behaviour, not a redefinition. It still counts values
Forage itself refused to store as over a per-entry byte bound.
`ContentCache.put` now produces it at `cache.max_value_bytes` on either backend;
`InMemoryStorage.set` still produces it at `cache.max_bytes`. Correcting the
description that promised "Always 0 on Valkey" is documentation-only within
the unpublished 1.3.0 window and carries no additional bump.

**Example 4 was considered:** it does not apply because the counter's meaning
has not changed, only the set of backends that can produce it. Memory-only
`storage_evictions` is unchanged. The separate new `cache.integrity_rejects`
field is an additive counter in the same held MINOR, not part of this
description-only ruling.

**Source:** `kit_tools/specs/archive/feature-hardening-cache-integrity.md`, US-001,
round-4 widening ruling and round-5 counter ownership clarification.

### (k) The paid-prefix rule changes an outcome no production chain can reach

**Ruling:** keeping only the longest named prefix of the configured paid
sequence carries **no additional bump** inside the unpublished 1.3.0 window.
On an all-paid configured chain, a later-paid-only selection now returns
422 `search_unavailable` / `policy_excluded_all_providers`, without calling
any provider, instead of serving the later provider's results. This is a
behavioural consequence, not merely a schema-description edit.

**Basis: ruling (a2)'s unreachability reasoning, and only that.** A status
code a client observes changing is a MAJOR under the classification table.
Here no production client can observe the flipped case:
`pipeline/search_providers/__init__.py`'s `_KNOWN_PROVIDER_NAMES` contains
`searxng` (free) and `brave` (the only paid name), and `parse_provider_names`
collapses duplicates before chain construction. A multi-paid configured
chain is therefore unconstructible today. The regression's two paid fakes
exercise the future rule, not a currently deployable configuration.
As in (a2), setting the documented behaviour of an unreachable case right
does not change a status any existing client can observe.

The case becomes reachable the day **T3.1 registers a second paid backend**.
That story inherits this ruling and the already-documented prefix rule;
it must preserve this policy 422 rather than introduce an undocumented
MAJOR by promoting a later paid provider. The `SearchRequest.providers`
description and held golden are regenerated now; no new field, enum member,
counter or log is added.

**Source:** `kit_tools/specs/feature-hardening-provider-bounds.md`, US-004
and Edge Cases; `pipeline/search_providers/policy.py`;
`tests/test_search_policy.py` and `tests/test_app.py`.

### (l) Request-validation 422 redaction: expedited MINOR with a compatibility window

**Ruling:** `hardening-release` US-001 ships an **expedited MINOR with a
compatibility window** in contract 1.3.0, the category already named in the
MINOR row. The shipped `contract/openapi.yaml` description of
`ValidationErrorDetail` explicitly admitted pydantic's extra `input` and
sometimes `ctx`/`url` keys. This is documented-behaviour tightening, not a
PATCH and not an enum addition under ruling (b).

**Example 6 in full: expedited security changes**, applied step by step:
its trigger is "a value that used to be accepted must stop being accepted".
Here nothing the caller sends stops being accepted; this is the response-side
mirror, so the steps apply to what consumers read.

1. **Step 1 is taken.** Every item keeps `input`, `ctx` and `url`, each with
   the fixed string `"[redacted]"`, alongside `loc`, `msg`, `type`. A consumer
   reading a key still finds it while the reflector closes immediately.
   An opt-in flag preserving real values was rejected: it leaves the reflector
   open for the consumers who never read the note. The window preserves key
   presence, not the old values or `ctx`'s mapping type; no known consumer
   depends on those. No declared property is removed or retyped, so no MAJOR
   was chosen for this first step.
2. **Step 2's window is one minor release.** `input`/`ctx`/`url` carry
   `"[redacted]"` in contract 1.3.0 and are dropped at the next MINOR;
   consumers reading `detail[].input` must stop. The contract docstring and
   `docs/releases.md` carry that exact migration obligation for the Release body.
3. **Step 3's drop is a second MINOR, not a MAJOR.** This is an explicit
   description-admitted-key carve-out: only `loc`, `msg`, `type` were declared
   properties. Removing the three extras moves no declared property, so the
   classification table's MAJOR row ("a response field is removed") does not
   reach them. Announce the drop again, and delete the window constants and
   test helper with the keys. This is not a general exception for declared fields.
4. **Step 4 is not entered.** Compatible key presence actually survives the
   window, unlike an immediate drop accompanied by a note-only window.

**Invariants:** no value from the request reaches a log or a traceback from the
request-validation path. Neither `exc.body` nor `str(exc)`/`repr(exc)` may be
logged; the exception object is never passed to a logger or re-raised. The
handler catches construction, coercion and JSON rendering failures and returns
the fixed `422 {"detail": []}` rather than chaining the original exception into
a server traceback. Non-mapping errors are dropped; `msg` and `type` are
string-coerced. Request validators must not interpolate input into their
messages or raise `PydanticCustomError` with a caller-derived code: `msg` stays
stock, content-free validation text and `type` stays a fixed identifier.

`loc` admits integer indexes and only framework strings (`body`, `query`,
`path`, `header`) or names from the matched route's owned fields:
`SearchRequest.model_fields`, `RetrieveRequest.model_fields`, and `/extract`'s
six Form/File parameter names, pinned against its signature. The only route
source is `request.scope["route"].path`, checked against `/search`, `/retrieve`,
`/extract`; absent or unknown routes use the closed token `other` and drop all
non-framework strings. Other segment types are dropped too, never replaced
with caller text. One WARNING `validation_422_loc_dropped — dropped=<n>
route=<token>` counts drops per request. Structural canaries prohibit
`extra="forbid"` and mapping-typed fields on request models; the runtime
allowlist is the guarantee even if those canaries are violated.

`_MAX_VALIDATION_ERRORS = 100` caps emitted entries only. A larger error list
emits at most one WARNING `validation_422_truncated — count=<n> route=<token>`
per request, using the same closed route vocabulary, never the raw URL path.
The request was still fully parsed; neither that cost nor WARNING volume is
bounded by this response cap. Both stay under the unchanged "resource
exhaustion by an admitted caller" row in `kit_tools/arch/SECURITY.md`, with
network placement as the control.

The closure is limited to request-validation 422s on the three POST routes.
Pipeline 422 `reason` is unchanged; ruling (d)'s private-IP echo survives.
Both extraction middlewares still refuse before routing.

**Closure (2026-10-07):** step 3 is executed in contract 1.4.0 (`release-1-3-0` US-003).
Request-validation 422 items carry exactly `loc`, `msg`, `type`; the `"[redacted]"`
`input`/`ctx`/`url` placeholders, their window constants and the test helper are deleted.
Announced as a MINOR (the carve-out in step 3), not a MAJOR. No window remains open.

**Source:** `retrieval_app.py`; `tests/test_contract_errors.py` (per-field
marker liveness, interpolating-validator counterexample, never-raises guards
and closed-log captures); `tests/test_models.py` (structural canaries);
`kit_tools/arch/SECURITY.md`; `docs/releases.md`.

### (m) A quarantined response's `title` becoming `null` is a sanitizer outcome, no bump

**Ruling:** `structural-wire-closure` US-001 makes `finalize_quarantine` return
`title=None` for every quarantined response — stage-2 BLOCKED, stage-3
INJECTION_DETECTED and `unavailable_blocked`. That is a **sanitizer outcome, not a
contract change: no bump**. The contract stays at `1.3.0`, and `contract/openapi.yaml`
and its anchor are byte-identical (no description edit).

**Why no bump.** `title` is `str | None` with default `None` on both response models, so
the shape is unchanged, and the title is *document text*. Which document text a
quarantined response carries is decided by the sanitizer — exactly as it already decides
that the body is replaced by a fixed notice. A consumer must already treat `title` as
nullable.

**Distinguished from ruling (e).** (e) classed the normalisation of `SearchResult.engine`
as a MINOR because `engine` is *provider-asserted metadata*: a field whose emitted values
moved for inputs the sanitizer had never judged. A title is not metadata about the
document; it is the document's own text, and quarantine is the sanitizer withholding
hostile document text. The two rulings do not generalise into each other: normalising a
metadata field stays MINOR; withholding document text on quarantine is a sanitizer
outcome.

**Source:** `kit_tools/specs/archive/feature-structural-wire-closure.md`, US-001 *Implementation
Hints* (owner pre-resolution, 2026-10-06); `pipeline/stage4_structuring.py`
`finalize_quarantine`; `tests/test_stage4_structuring.py` and `tests/test_orchestrator.py`.

### (n) Removing caller widening and enforcing defaults is an expedited MINOR, window waived

**Source:** `kit_tools/specs/archive/feature-policy-core.md`, US-001 and Clarifications (session
2026-12-25); precedents (g), (h), (i) and (l).

**Ruling:** `forage-policy-core` makes the operator the only author of policy; a caller
may only narrow it. Four request-borne paths could loosen policy: `promptguard_fail_closed`
set `false`, `promptguard_threshold` raised to the ceiling (shipped at 1.0), a
`trusted_domains` entry (PromptGuard skipped for the host), and a `verified_domains` entry
(fail open when the classifier is unavailable). They stop having any effect, and the
shipped defaults flip to enforcing. That is a **security tightening** under worked
example 6 and **MINOR**, not MAJOR: no request value stops being *accepted* (the fields stay
in the schema, validate as before and are ignored when they would widen), and no response
field is removed, renamed or retyped. The nearest MAJOR row ("an accepted request value
stops being accepted") is not reached for that reason, as in (h).

**Window: waived by the owner on 2026-12-25** (Clarifications), as the owner waived it
for the 86M default on 2026-10-06. Step 1's compatible shipping and step 2's announced
flip collapse into one release because the loosening is the vulnerability: continuing to
honour it for a named window would be the exposure. The caller-list refinement stands:
caller `trusted_domains` / `verified_domains` are compared and recorded, never used to
downgrade, because omitted lists default to empty. Downgrading stays possible through
`blocked_domains`.

**Behaviour a consumer can observe.** A caller that sent a widening value on a
shipped-config deployment now gets the operator's policy: PromptGuard runs on hosts it
used to skip, and an unavailable classifier quarantines `/retrieve` and omits on `/search`
for every request. The request's `effective_promptguard_fail_closed` and
`effective_promptguard_threshold` already report what applied; read them, not the request.

**Release-body announcement required:** the four removed paths; that the defaults are
enforcing; that no compatibility window exists (owner waiver, 2026-12-25); and the
**Poppy handoff** — Poppy sends these fields today from `CoreRetrievalSettings.tsx` and
must move its trusted/verified lists into operator configuration. Operators who relied on
caller trust must set the operator lists before upgrading.

### (o) Operator signals-only mode is MINOR: new optional fields, default enforce, never caller-selectable

**Source:** `kit_tools/specs/archive/feature-policy-core.md`, US-001; precedents (b) and (i).

**Ruling:** an operator may configure a route as **signals-only**: PromptGuard still runs
and its verdict is reported, but a block does not withhold the body. This adds optional
response fields (including `quarantine_waived`) and optional operator configuration. New
optional response fields are **MINOR**. The default is **enforce**, so a deployment that
changes nothing sees identical behaviour, and the mode is **never selectable by a
caller** — no request field, header or query parameter can turn it on, so it cannot
re-open the widening (n) closes.

**Consumer-visible meaning change, stated plainly.** On a signals-only route
`injection_detected=true` **no longer implies a withheld body**. Consumers that treated
`injection_detected` as "the content was quarantined" must read **`quarantine_waived`**
to learn whether the body was withheld. On an enforcing route (the default) the old
implication holds. Because the new meaning is reachable only by operator opt-in, no
shipped-config consumer observes it; this is why it is not a MAJOR "enum member's meaning
changes" case. The fields are absent or at their enforcing value by default.

**Window:** none needed — the new behaviour is off unless an operator enables it; the
owner waiver of 2026-12-25 for the policy epic also applies.

**Release-body announcement required:** the new fields, that signals-only is
operator-only and default-off, and the `injection_detected` / `quarantine_waived`
reading rule above.

### (p) The opt-in bearer token adds `/health.auth_required` and a 401: MINOR

**Source:** `kit_tools/specs/archive/feature-policy-core.md`, US-001;
`tests/test_contract_errors.py`; precedent (b).

**Ruling:** `FORAGE_API_TOKEN` enables an optional runtime bearer token. The contract
gains a new response field, `/health.auth_required`, and a declared **401** on the guarded
routes. Both are **MINOR**: a new response field, and a status that is **unreachable
unless `FORAGE_API_TOKEN` is set**. A deployment without the token never emits it, so a
shipped-config consumer observes no changed status (the MAJOR row "a status code a client
observes changes" is not reached). The declaration is the vocabulary arriving before
anything raises it, the shape (b) records.

**The declared-but-never-returned caveat.** The guarded routes, **`/metrics` included**,
declare a 401 that an unset deployment never returns. Consumers must not read the
declaration as "this deployment authenticates"; `/health.auth_required` is the signal.
`tests/test_contract_errors.py::test_declared_error_statuses_match_the_emission_map` and
its docstring forbid an unreachable declared status, and `/health` and `/metrics` as
"only ever answer 200". That test and its docstring must be **updated by
`feature-api-token`**, which owns the first story that declares the 401; until then no
401 may be declared.

**Window:** none — nothing is removed or tightened for an existing consumer; the token is
opt-in. The owner waiver of 2026-12-25 covers the epic.

**Release-body announcement required:** `auth_required` on `/health`; the 401 on the
guarded routes (and `/metrics`) that is only emitted when `FORAGE_API_TOKEN` is set; that
the token is not a secret store and is passed at runtime, never in the image build.

### (q) The MCP surface is MINOR: a capability key, a metrics section and a gated endpoint outside the OpenAPI document

**Source:** `kit_tools/specs/archive/feature-mcp-http-surface.md`, US-004, US-005 and US-006;
`mcp_surface.py`; `tests/test_mcp_metrics.py`; precedent (b) and (p).

**Ruling:** serving MCP tools at `/mcp` is **MINOR**. It adds a new optional
`/health` capability key (`mcp`), a new `/metrics` section (`mcp`) and a new gated endpoint.
The endpoint is served by the dispatcher middleware, not a registered route, so it never
appears in `contract/openapi.yaml`. The default (gate closed, `FORAGE_MCP_ENABLED` unset)
serves nothing new except the zeroed `mcp` metrics section, so a consumer that ignores the
key and the section observes no change.

- **Tool schemas are governed artifacts**, versioned by `contract_version`. The artifact is
  `contract/mcp-tools.json` with anchor `contract/mcp-tools.json.sha256`, both generated by
  `uv run python -m scripts.export_contract`. It is drift-gated (the committed file must
  equal what the code serves) and mirror-enforced (every tool mirrors an HTTP route, in its
  models and in the function it calls). Its content is the full served `tools/list` tool
  objects plus the accepted protocol versions. It ships in the git tag, the image and the
  Release assets; the `smoke` job checks the image copy and the `publish` job checks the
  Release copy against the committed anchor.
- **A tool's input or output change is classified by the same rules as its mirrored route.**
  A tool mirrors `POST /retrieve` or `POST /search`, so a field the route would add
  optionally is MINOR on the tool, and a field the route would remove or retype is MAJOR on
  the tool. **Removing or renaming a tool is MAJOR.**
- **An SDK upgrade that changes the served tool JSON without a model change** is classified
  like a FastAPI bump that moves `openapi.yaml`: the document moved, so the artifact is
  regenerated and the change is classified by what moved (a rendering-only move is PATCH, no
  bump, with the regenerated artifact committed).
- **The 413 difference is recorded.** On `/mcp` a body over the SDK's 4 MiB default is
  refused with 413 (counted as `too_large`); HTTP `/retrieve` has no body cap, and
  `/extract`'s documented 413 is unreachable (ruling (a2)). The difference is a property of
  the transport, not a contract promise on the tools.
- **`isError` structured content is not the success `outputSchema`.** A tool error carries
  `isError: true` and one of three shapes: a pipeline error carries `structuredContent`
  `{error, reason, request_id}` with `error` drawn from the route's error-code vocabulary;
  invalid arguments carry `{detail: [...]}` (the route's redacted validation errors); an
  unknown tool or an internal error carries text only, with no `structuredContent`. A client
  must branch on `isError` before validating against the tool's `outputSchema`.

**Window:** none: nothing is removed or tightened for an existing consumer, and the surface
is off by default.

**Release-body announcement required:** `capabilities.mcp` on `/health`; the `mcp` section
on `/metrics`; that `/mcp` exists only when `FORAGE_MCP_ENABLED=1`, is guarded by Host and
Origin validation and the bearer token, and is not in `openapi.yaml`.

### (r) The egress proxy's API-side view is MINOR: an optional capability key, two degraded reasons and an always-present `/metrics` section of totals

**Source:** `pipeline/contract.py` (the two reasons); `egress/status.py` (the internal status
document); `kit_tools/specs/feature-egress-health.md`, US-004; precedent (b), (p) and (q).

**Ruling:** reporting the egress proxy in the API is **MINOR**. `/health` `capabilities`
gains the optional key `egress_proxy`, `degraded_reasons` gains `egress_proxy_unavailable`
and `egress_proxy_degraded`, and `/metrics` gains an always-present `egress` section of
totals. Each is additive in a shape the contract already allows: a new optional capability
key is precedent (q)'s `mcp`, new reasons arriving in a closed vocabulary are precedent (b)'s
shape, and a new always-present metrics section that is zeroed by default is (q)'s `mcp`
section. With no proxy configured, the default serves nothing new but the zeroed section, so
a consumer that ignores the key, the reasons and the section observes no change.

- **The admin-socket document and the registration protocol are internal interfaces**, not
  part of this contract, like the T4.1 session snapshot. They version themselves
  (`schema_version`) and are not in `openapi.yaml`.
- **An egress refusal token is not a contract change.** `/metrics.egress` carries totals only,
  never per-token keys, so adding a refusal token to the proxy's vocabulary moves no
  response shape.
- **The proxy's own reasons are not copied into `/health`.** One API reason says "look at the
  proxy"; the detail is in `python -m egress status`.

**Window:** none: nothing is removed or tightened for an existing consumer, and the proxy is
off unless configured.

**Release-body announcement required:** `capabilities.egress_proxy` and the two egress
reasons on `/health`; the `egress` section on `/metrics`; that all three are absent or zeroed
while no proxy is configured.
