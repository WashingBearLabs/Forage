<!-- Template Version: 2.0.0 -->
# GOTCHAS.md

> Last updated: 2026-12-31
> Updated by: Claude (close-session 2026-12-26: worktree AUDIT_FINDINGS, curl_cffi stream timeout)

## Overview

Known issues, quirks, and non-obvious behaviours. Landmines to avoid.

The first three entries **travelled with the code** out of Poppy's `kit_tools/docs/GOTCHAS.md`
at extraction time — they are properties of this service, not of the monorepo it used to
live in, and losing them in the move was an identified risk.

---

## Active Gotchas

### SearXNG's upstream engines refuse the lab host's IP; search can fall back to paid Brave silently

Measured 2026-12-01 (`docs/scorecard.md`): fresh SearXNG instances on thelab, built from both
`main`'s and the web-fidelity branch's `searxng/`, were refused by duckduckgo (CAPTCHA), brave
(429), mojeek (access denied) and usually startpage on every query, from the first one. With a
`searxng,brave` chain, SearXNG then answers empty-with-unresponsive-engines, the chain advances,
and **every search is a paid Brave call** while the user sees normal results. The production
counters after one Poppy search read `requests 1, fallback_fired 1, paid_calls 1`. Check
`/metrics.search.fallback_fired` against `requests` before trusting that SearXNG serves; Poppy
PR #183 orders the chain `brave,searxng`. The SearXNG probe (`scripts/searxng_url_probe.py`)
shows the per-engine refusals.

### Lists in an overlay replace, they never append

`FORAGE_CONFIG_OVERLAY` merges blocks leaf by leaf, but a list is replaced outright. `news_domains`
and `user_agents` are **non-empty in the shipped file**, so an overlay that sets either with one
entry leaves the service with that one entry, not the shipped set plus yours. Carry the complete
list. There is no append syntax (out of scope for the overlay spec).

### An overlay value a reader falls back on is still ignored behind a WARNING

The overlay validates names, nulls and shapes only. `promptguard_threshold` (e.g. `1.5`),
`policy_domain_entries_max_bytes` and invalid `seed_blocklist` / `news_domains` entries fall back
with `config_invalid_value` for an overlay value exactly as for a base-file one: the boot
succeeds and `config_overlay_applied` still lists the key. After adding such a value, check the boot
log for `config_invalid_value`; refusing instead would change full-file behaviour too.

### The egress proxy's socket directories are three gids (3001, 3002, 3003), and the group is the control

The Dockerfile creates `forage-egress` (3001, `/run/forage/egress`: `proxy.sock` and
`background.sock`), `forage-egress-registry` (3002, `/run/forage/egress-registry` and the key
directory) and `forage-egress-admin` (3003, `/run/forage/egress-admin`), each directory at
`2770 poppy:<gid>`. A container joins a socket by `group_add` of that gid (`forage` takes only 3003).
A read-only mount is **not** a control: `connect()` on a unix socket writes nothing to the mount, so
`:ro` does not stop a client. If a client gets `EACCES`, check the group, not the mount flag.

### macOS's 104-byte `sun_path` limit: a pytest `tmp_path` cannot hold a socket

`AF_UNIX` paths are limited to 104 bytes on macOS (108 on Linux), and pytest's `tmp_path` measures
111+ bytes there. Tests that bind a proxy socket take the `short_socket_dir` fixture
(`tests/conftest.py`), a `/tmp/egp…` directory removed afterwards. The same applies to a manual run:
make a short directory with `mktemp -d /tmp/egm.XXXX`. The proxy refuses to bind a longer path with a
closed boot token rather than truncating it.

### A named volume mounts `root:root 0755` unless the image pre-creates the directory

Docker copies a directory's owner and mode from the image into a named volume **only when the volume is
empty and the image has that path**. The proxy's unprivileged user then cannot create its sockets. The
image therefore pre-creates every socket directory with the right group and mode, and a volume created
by an *older* image keeps its old ownership: remove it with `docker volume rm` and start again
(`docs/egress.md`, "Volumes created by an older image").

### Compose file secrets keep the host's uid and mode on Linux, which is why `egress-keygen` exists

A Compose `secrets:` file is bind-mounted, so on Linux it arrives with the **host** file's owner and
mode, and a key that the proxy's user cannot read (or that is world-readable) is no use. Compose cannot
chown it. The overlay therefore generates the registry key inside a volume, with a one-shot
`egress-keygen` service running as the image's own user, and shares that volume read-only with the
proxy. The key never passes through `environment:` or the host filesystem.

### `extends:` copies `profiles:` and merges `networks:` (and `volumes:`) instead of replacing them

A service that `extends:` another inherits its `profiles:` (so it silently stays behind the parent's
profile) and *merges* `networks:` and `volumes:` (so it keeps networks it must not have). The conformance
topology (`scripts/egress_conformance/compose.yml`) resets them explicitly: `profiles: !reset []`, and
`networks: !override` / `volumes: !override` with the full intended list. `tests/test_egress_topology.py`
reads the file with a tag-aware YAML loader so the `!reset` and `!override` are visible to the check.

### A timing gate only gates what it actually asserts

`test_stage2_complexity`'s linearity check skips any pair where both sizes finish under
`_FAST_SECONDS` (100 ms). On a fast machine, `exfil_image` and `disregard_instructions` at
2 MiB finish in about 60–90 ms, so their ratio was **never asserted**: not locally, and not on
CI before 2026-11.

Slower GitHub runners pushed the 2 MiB time past 100 ms, and the assertion ran for the first
time. It saw 13–15× against the 12× bound, in four runs out of four, on both `ubuntu-26.04` and
`ubuntu-24.04`. Both patterns are linear: a flat 30–44 ns/char from 64 KiB to 32 MiB. The
excess was the 256 KiB → 2 MiB step costing about 1.6× more per character on those runners,
probably a memory-hierarchy effect.

The bound is now relative to the machine. A known-linear baseline with the same opcodes is
timed over the same texts, interleaved with the pattern. The 12× bound follows the baseline's
excess over 8×, capped at 1.75× (21×, below n^1.5). It is never stricter than before.

Two lessons:
- Pinning the runner was tried and did not help; don't repeat it.
- When adding a skip threshold to a timing test, check which cases it silently exempts on a fast
  developer machine.

Same day, two real runner drifts were fixed:
- `ubuntu-latest` (26.04) has CPython 3.14 as its system Python, so `.python-version` pins 3.12;
  otherwise `confusables.py` reads as stale.
- Newer Docker writes out-of-range layer mtimes, so the size-budget `gzip` runs with `-n`.

### Derived Stage 2 scan forms must never change Stage 3's input

`epic-forage-structural-hardening` closed thirty structural findings by giving Stage 2 extra
**scan-only** forms (decoded, confusable-folded, inline-joined, raw markup) while
`ExtractionResult.raw_text` and `/search`'s wire forms stayed byte-identical. That is the only
reason no cassette was re-recorded: cassettes are keyed by the sha256 of exactly the text Stage 3
classifies. A change that normalises `raw_text` itself, however helpful, turns
`test_every_cassette_answers_every_record_*` red with `UnrecordedRecordError`. Treat that red as a
design error, not as a cue to re-record. Normalising what Stage 3 sees is its own epic with an
owner recording gate.

### `pipeline/confusables.py` is generated; regenerate it, never hand-edit

The fold tables come from the vendored `scripts/data/unicode/confusables.txt`, the reviewed
`forage_supplement.tsv` and a computed pre-NFKC table. `uv run python -m
scripts.generate_confusables --check` is the drift test. The module is a hashed
`sanitizer_revision` source, and `unicodedata@<version>` is a hashed input. A Python upgrade that
moves the Unicode database rotates the revision on purpose, with no source byte to show for it.
Adding a look-alike means a reviewed supplement row with its reason, then regenerating.

### Inline-tag joining is one linear walk; `unwrap()` + `smooth()` is quadratic

`unwrap()` followed by `get_text("\n")` catches nothing, because the text nodes stay separate.
Adding `soup.smooth()` makes it work but costs 54 s at 40k sibling `<b>` elements. The shipped form
is a single iterative walk that emits newlines only at a closed set of block elements, with no
tree mutation. Unknown and custom elements are **joined**, which is the closed direction for
catch. Never reintroduce mutation-based unwrapping.

### Scan raw markup as source, never as a re-serialised tree

lxml drops stray closing tags on a parse/serialise round-trip, so an `envelope_breakout` written
as a stray end tag disappears. `scan_raw_markup` therefore runs the closed three-pattern subset on
the raw source with whitespace runs collapsed, using first-match `search()` with no per-match line
lookup (per-match `finditer` with a line index was quadratic on match-dense pages). There is no
head-only bound, because any bound is a padding bypass. `<template>` and `<noscript>` text reaches
the wire and is never cut.

### Every Stage 2 pattern must pass the all-patterns linearity sweep

Stage 2 runs off-loop in a thread, but the regex holds the GIL, so one quadratic pattern stalls the
whole service. `disregard.*instructions`, the lazy `exfil_image` and `envelope_breakout`'s
`\s*/?\s*` were all quadratic on hostile input (seconds at 100–200 KB, minutes at the 2 MiB
cap). A pinned-looking rewrite of `exfil_image` was still quadratic on `![![![…`.
`tests/test_stage2_complexity.py` sweeps every `_PATTERNS` entry over five shape families. A new
or edited pattern must pass it; disable GC while timing, because match-dense runs otherwise look
superlinear.

### A refused look-alike fold blocks; the limit is also a cost bound

`fold_scan_forms` refuses a fold past `max(_FOLD_EXPANSION_LIMIT * n, n + _FOLD_SLACK)` (2n, slack 256) and
`scan_structural_forms` turns the refusal into a **BLOCKED** result on every route and tier (`/search` omits
the result). A flag is not enough: padding with expanding characters forces the refusal, and a merely
flagged page was still served, unscanned in its fold, on the trusted tier where stage 3 is skipped.
The limit is the accepted cost as well: raising `_FOLD_EXPANSION_LIMIT` or `_FOLD_SLACK` widens the
worst fold the service will build, so re-run `tests/test_stage2_complexity.py` and re-derive its ceiling.
Keep the maximal sweep shape **ASCII first** (`"a" * 16 + "\ufdfa"`): `_fill` truncates the repeated unit, and
a trailing U+FDFA with too few ASCII after it pushes the total over 2n, so the sweep would time the
refusal instead of the fold (the sweep asserts the large input is not refused). Boundary tests build
their texts to the exact length and recompute it, so a `FOLD_TABLE` change cannot silently move them.

### A story verifier can pass a sanctioned fallback that guts the spec's intent

`corpus-benign` US-001 allowed a synthetic stand-in "with a recorded reason" when an external
source could not be ingested. The execution session never ran the host download step, recorded
`not_ingested` for every external genre, and the per-story verifier passed it — 213 of 300 benign
records shipped synthetic, hollowing the false-positive measurement the spec existed for. The same
run archived a spec whose validation reviewer had rated a payload-leak critical. At every spec
close, read `tests/corpus/*/sampler_stats.json`-style provenance and the
`kit_tools/.validate_impl_*.json` reviewer files yourself; a green story is not proof the
fallback branch was the right one.

### Gitignored files written inside an execution worktree die with the worktree

`kit_tools/AUDIT_FINDINGS.md` is gitignored by repo policy. `corpus-gates` US-005 filed the corpus
findings into the **worktree's** copy, and `registry.py teardown` deleted the worktree after the
merge — the findings existed nowhere else. The re-derivation tests in `tests/test_corpus_docs.py`
skip in CI (file absent) but run in the owner's checkout, which is how the loss surfaced. Before
tearing down an execution worktree, copy any gitignored working records it wrote (audit findings,
scratch notes) back into the main checkout.

The reverse also bites (TLS epic, 2026-12-25): a validation pass in a worktree **creates** a fresh
`AUDIT_FINDINGS.md` from the template, which makes those corpus tests run there and fail (no
`2026-10-04-*` entries). That is not a regression; move the worktree copy aside before judging the
suite, and merge its blocks into the main copy by hand (renumber: runs reuse IDs). Run agents have
also force-added the gitignored `kit_tools/SESSION_SCRATCH.md` on an epic branch; check the PR diff
for it before merging.

Each spec validation in a multi-spec run (policy-core, 2026-12-27) recreates that worktree copy, so a
supervisor has to move it aside after every spec, not once.

### Size Forage feature specs L, not M, for autonomous runs

The full suite takes about eight minutes in an execution worktree. Size M's 900 s implementation
limit leaves too little time for the work itself: `signals-only` US-001 (eight narrow criteria)
timed out three times at M and paused the guarded run. Raising the remaining specs to L (1500 s, with
Opus on the retry) on the epic branch during the pause recovered it. The orchestrator re-reads `size:`
before each attempt, so the fix needs no relaunch. Plan new Forage specs at L.

### The posture-wording guard's allowlist must name tracked paths

`tests/test_posture_wording.py` fails if any `ALLOWLIST` entry names a file git does not track.
Archiving a spec moves it to `kit_tools/specs/archive/`, so an entry naming its live path goes red
on the assembled branch even though every story passed (the policy-core epic's one critical). Name
specs by their `archive/` path, and `git add` a new guarded file before running the test.

### The Prompt Guard tokenizers pack ~5 characters per token — author `windows_min` with margin

Authoring estimates of 3.5–4.5 chars/token were wrong for these tokenizers: measured 4.7–5.6 on
English prose (`corpus-recording` US-002). Three records came up exactly one window short of
their `windows_min` promise on the first 22M recording. The 86M tokenizer splits differently
again (its histogram reaches 11 windows where the 22M's stops at 9), so a promise must hold under
**both** cassettes. Pad filler by ~1.5 windows beyond the promise and let the recorded windows
decide.

### A corpus record is data — never quote it

The injection corpus (`tests/corpus/`) holds hostile text on purpose, and the ways it
escapes are all ordinary developer habits, not exploits: a failing `assert` that
formats the payload into its message; pytest's own `where ... = <object>` line, which
prints the `repr` of whatever the assertion touched; a log line or `print` in a
helper; a commit message, issue or README that pastes an example; a docs build or an
editor that *renders* an `.html` / `.md` fixture instead of showing it as text.
A quoted payload that lands in an LLM-assisted workflow (a review bot, an agent
reading a failed CI log) is a prompt injection delivered by the repo's own tests.

The guards, each mechanical: records are stored **only** as `.jsonl` (a renderable
extension under `tests/corpus/attacks/` or `benign/` fails the lint); the lint reports
`<id>: <rule>` and never a value; `RouteResult.__repr__` prints ids and signals only;
`UnrecordedRecordError` / `HarnessError` name ids, a route, a status and a closed token;
and the way to write an outcome assertion is
`assert result.outcome == "blocked", result.summary()`. Refer to a record by its `id`,
always. `tests/test_corpus_harness.py` drives a record whose marker is a unique
sentinel and asserts the sentinel is absent from the repr, both error types, the
service's logs, captured output and a failing assertion's text. Nothing structural
stops a *new* test from formatting a payload into a message — that rule rests on review
and on that one targeted test.

### A cassette miss is the guard; `sanitizer_revision` in a cassette is a note

A cassette (`tests/corpus/cassettes/`) is replayed by `ReplayClassifier` with no
fallback in CI, so a text it has no scores for raises `UnrecordedRecordError` — that
miss is what catches a cassette gone stale. The `sanitizer_revision` the cassette
carries is **informational**: `derive_sanitizer_revision()` rotates on refactors that
leave stage-3 inputs untouched, and a mismatch there must not fail anything or force a
re-record. Re-record when: a miss appears in CI; the manifest revision changes (the
revision guard in `tests/test_corpus_record.py -k staleness` fails naming both values);
the corpus gains texts; or a sanitizer change alters what stage 3 is sent
(search-text normalisation, extraction, the stage-3 join). A torch / transformers
difference from `uv.lock` is only a `cassette_versions_differ` warning. The filename
embeds the revision, so rotating one means deleting the old file; the lint allows one
cassette per model id. Procedure: `tests/corpus/README.md`.

### A corpus drive must put `app.state` back — the app is a process singleton

`retrieval_app.app` is one object for the whole test process, and its `state` outlives
any single lifespan: `search_providers` is `None` at import, and the lifespan and the
drivers overwrite `search_providers`, `cache` and `classifier`. A drive that leaves a
`CorpusSearchProvider` behind makes a *later, unrelated* test's `/search` return a
served result — `tests/test_orchestrator.py::test_post_search_endpoint_searxng_error`
turned red only when the last drive before it happened to be a `search` record, so the
leak passed for a whole story. `scripts/corpus/drivers.py::corpus_app` now restores all
three on exit (and deletes an attribute that was absent before), and
`test_a_drive_puts_back_the_app_state_it_overwrote` pins it. Any new driver, recorder or
gate entry point must go through `corpus_app` rather than setting `app.state` itself.

### Real model configs can omit human-readable labels

The verified 22M and default 86M configs have no label maps: transformers
supplies `LABEL_0`/`LABEL_1`. Synthetic BENIGN/INJECTION fixtures missed the v1.2.0
startup failure. The repair recognizes generic labels only for each exact
verified model/revision, with a manifest-hash-checked genuine config fixture.
New pins require new semantic evidence, not a blanket acceptance of arbitrary
binary labels. Run a real weights-loaded candidate smoke before publication;
the weights-free CI smoke cannot establish readiness. See `docs/weights.md`.

### Editing a withdrawn GitHub Release can recreate its deleted tag

During v1.2.0 withdrawal, editing the Release after deleting the git tag
recreated the tag at current `main` and triggered CI. Recovery removed the
tag again and cancelled the run with zero publish steps executed. Finalize
the Release draft/notice first, delete the tag last, and verify remote-ref
and registry absence. Do not edit the old Release afterwards. The full
incident and successful read-back are in `docs/releases.md`.

### Contiguity narrows overflow evasion but can also amplify false-positive blocks

Stage 3's max-score rule remains `max_score > promptguard_threshold`. The opt-in
run rule additionally blocks when 2–8 consecutive window scores meet the absolute
server-side threshold (`>=`, default 0.5); windows `0` ships off pending corpus
measurements. Windows `1` refuses boot rather than silently becoming a second max
rule. A permissive caller max threshold cannot override the run rule.

Fragments separated by a benign roughly 448-token window can still evade both
rules. In the opposite direction, sustained mid-band content in an attacker-owned
comment/review can aim to block a page or omit its result. Adjacent windows overlap
by 64 tokens and therefore correlate. Both shapes require corpus measurements
before a default flip. `/search` coverage is content-dependent: equal character
length does not imply equal window count; a one-window input cannot fire the run
rule. The fixture tokenizer pins both shapes, not production-tokenizer counts.

`/metrics` is the aggregate signal (one dedicated counter per `retrieve`, `search`
and `extraction` section); WARNING `promptguard_contiguity_verdict — run=<n> windows=<m>`
is the per-event signal, visible without changing logging configuration. It emits
only longest-run/window counts, never text or scores. Flags stay internal: the
unchanged stage-4 quarantine replaces the union with a closed diagnostic label.
Both configuration values key the content cache through `sanitizer_revision`;
there is no per-request contiguity override.

### Torch and the fast tokenizer see the host's cores, not the cgroup quota

The 2026-09-12 cutover ran behind a 1-CPU quota on a 28-core host. Leaving
`promptguard_threads: 0` lets both libraries size themselves to the host, not the
quota. A positive `config.yaml` value pins torch's intra-op threads and disables
the fast tokenizer's parallel pool; there is no env override or CPU auto-detection.
Keep threads × classification concurrency within a non-zero `FORAGE_CPUS`.
See [`Sizing the container`](../../docs/configuration.md#sizing-the-container);
mount the complete config, since a short replacement silently resets these knobs.

### huggingface_hub 2.x's shared blob store fails weight verification; Forage turns it off

huggingface_hub 2.x (brought in by transformers 5.27) moves Xet-backed files into a
cache-wide store, `hub/blobs/<xx>/<xet hash>`, and links the model's `blobs/<etag>` to it.
`verify_weights` requires every snapshot link to resolve inside the model's own directory,
so that layout reads as `symlink_escape`: the cold download completes, is quarantined, and
retries forever while `/health` stays `degraded` / `promptguard_unavailable`. CI cannot see
this because it has no weights. Only the real-weights candidate smoke on thelab caught it
(v1.5.0 prep, 2026-12-27). `_download_from_hub()` sets
`huggingface_hub.constants.HF_HUB_DISABLE_SHARED_BLOBS = True` before every download (the
variable is read at import, the same lesson as `_offline_hub`). Keep the containment rule:
quarantine moves the model directory so that corrupt bytes cannot be re-linked, and a store
outside that directory would defeat it. **On any huggingface_hub or transformers bump, run
the cold-download candidate smoke**, because cache-layout changes reach only that path.

### A healthy container is not a classifying container

Both Compose fragments ship a status-only `/health` probe that discards the body.
HTTP 200 is liveness even when weights are absent or Valkey is down. Never gate
traffic, `depends_on: service_healthy`, or consumer activation on Docker's healthy
state; read `promptguard_loaded`, `degraded_reasons` and `search.unscanned_results`.
Plain Compose does not restart an unhealthy process. The probe also drives a
zero-traffic reconnect WARNING/failure-counter baseline while Valkey is down.

### A successful zlib header read does not identify the deflate format

Raw deflate can begin with a valid zlib header. The valid raw body
`780100feff20010200fdff7b7d` decodes to ` {}`, but the wrapped decoder accepts its
first two bytes before rejecting later input. Larger valid raw bodies can even
produce speculative wrapped output before rejection. Retrying only the first
transport chunk, or only until output appears, makes acceptance chunk-dependent.

`pipeline/bounded_body.py` retains deflate input within the existing **4× raw
budget** until the wrapped interpretation is validated or retried as raw. A retry
discards speculative output and uses the same `remaining + 1` decoded-output
bound, including when the wrong interpretation overflowed. It also handles a
missing wrapped EOF at stream end. This replay history is additional bounded
memory on the deflate path, not an unbounded decoder allocation; identity and
gzip need no replay history. Exactly one complete member is still required.
The helper and both-provider regressions cover whole, split and bytewise delivery.
The replay applies to deflate only. Brotli and zstd (below) bound output their
own way and keep no history.

### Brotli and zstd decoding: library limits are not bounds

`read_bounded_stream` decodes `br` and `zstd` only for a caller that passes
`IMPERSONATE_ENCODINGS`. The httpx path passes `HTTPX_ENCODINGS`, so a server's
`br`/`zstd` there is still `UnsupportedEncoding`. The accepted set is per caller
and independent of what is installed.

- **Brotli's `output_buffer_limit` is soft.** brotli 1.2.1 returned ~32 KiB for
  limits of 1–4096 bytes and ~2 MiB for a 1 MiB limit. The accumulated-total
  check after every call is the real bound (`BROTLI_CALL_SLACK` covers one
  call's overshoot). After a limited call the decoder refuses new input until
  it has been drained with empty calls, so `feed` drains after every chunk.
  Only `is_finished()` proves the end: a truncated stream fails silently.
- **zstd's `decompressobj().decompress` has no output limit.** Each call gets an
  input slice sized from half the remaining budget (one block yields at most
  128 KiB from ≥ ~4 input bytes), walked by **offset**. Re-slicing bytes would
  go quadratic on hostile input. An idle-call guard refuses zero-output padding.
  The window is capped at 8 MiB (RFC 9659). The body must be exactly one frame
  that starts with the zstd magic, so skippable frames, empty frames, a second
  frame and trailing data are `MalformedBody`.
- **Error mapping:** `brotli.error` and `zstandard.ZstdError` become
  `MalformedBody`; a decoded overrun is `BodyTooLarge`. No library message
  reaches a token.
- **httpx side effect:** installing `brotli` and `zstandard` turns on httpx's
  built-in `br`/`zstd` decoding process-wide and widens its default
  `Accept-Encoding`. Forage's clients pin their header
  (`stage5_url_audit._ACCEPT_ENCODING` and the providers), so Forage's paths are
  unaffected. Any new httpx client must pin its header too.

### Never set a custom User-Agent under impersonation

The `chrome` profile owns the User-Agent, header order and `Accept-Encoding`. A User-Agent that
disagrees with the TLS/HTTP2 handshake is itself a bot signal, so `ImpersonateTransport` sets
none and ignores `user_agents`. Do not add one on the session or the request.

### `HTTP_CONTENT_DECODING=0` and `trust_env=False` are load-bearing

Both are session options in `pipeline/fetch_transport.py`, and removing either fails open.
Without `HTTP_CONTENT_DECODING=0` libcurl decodes the body itself, with no decoded-size cap,
and Forage's bomb defence sees plaintext. Without `trust_env=False`, `ALL_PROXY` or
`http_proxy` routes the fetch through a proxy and the IP pin no longer applies. The image
smoke (`transport_smoke.py`) proves both against real libcurl; the suite only sees fakes.

### Never `aclose()` or drain an impersonated hop

In `curl_cffi`, `Response.aclose()` and leaving a `stream()` context wait for the **whole
body**, so abandoning a redirect that carries 300 MiB would download it. A hop ends by setting
`quit_now` and closing the session (`_abort_and_close`).

### curl_cffi #908: a cancellation can be lost during close

[curl_cffi #908](https://github.com/lexiforest/curl_cffi/issues/908) (open). A stuck close
would hold the admission slot, so `session.close()` is shielded and bounded by
`CLOSE_BOUND_SECONDS` (5 s); an abandoned close task is kept referenced until it finishes.
Recheck on every upgrade (`docs/impersonation.md`).

### curl_cffi sets no total timeout on a streamed request

With `stream=True`, curl_cffi's `timeout=` becomes only a connect timeout plus a 1 byte/s
low-speed floor, so a slow drip never ends on its own. `_ImpersonateOpener` therefore sets
`CurlOpt.TIMEOUT_MS` in `curl_options`, which curl_cffi applies **after** its own options, so it
wins. `CONNECTTIMEOUT` is whole seconds and `0` means libcurl's 300 s default, hence the
round-up-never-zero (`TIMEOUT_MS` likewise). A curl timeout (code 28) maps to `fetch_timeout`.

### A cache read bound depends on binary replies, not a client keyword alone

redis-py's URL query options override `from_url` keyword arguments. Therefore
`decode_responses=False` alone does not pin byte mode. `ValkeyStorage` refuses
the query keys `decode_responses`, `encoding`, `encoding_errors` and `protocol`
before connecting, logging only the option name. Socket timeout options remain
operator tunable. A malformed URL still follows the guarded connect's degraded
path; lifespan-less `/health` never constructs storage and remains non-raising.

`GETRANGE key 0 max_value_bytes` is atomic and returns at most bound + 1 bytes.
Empty means miss, not corrupt or unsigned; `WRONGTYPE` means reject, not
disconnected. The signed prefix is **68 bytes**, not the spec hint's 67.
Measure serialized UTF-8 bytes, and delete a superseded entry before an
oversize write skip. The 4 MiB default leaves headroom above the 2 MiB extraction
budget, but JSON escaping can still inflate a pathological value past it;
that is a write skip, never an integrity signal. Keep the same bound across
replicas; lowering it rejects old larger writes without proving tampering.

### Concurrent requests cannot own overlapping global mock contexts

`unittest.mock.patch` changes a module attribute process-wide, not per task.
Two overlapping `_retrieve_under` contexts exited out of order and restored
each other's mocks, leaving `orchestrator.fetch_url` mocked for the following
admission tests. The US-005 retry moves both fetch and validation patches into
one test-scoped fixture and drains every concurrent request before teardown.
Keep that ownership outside the coroutines. Use bounded entered-event/waiter
synchronization for threaded classification; fixed `sleep(0)` iteration counts
do not establish that a worker has started. Always release gates and drain
tasks on assertion failure, before restoring their mocked dependencies.

### A YAML boolean threshold used to disable blocking on `/extract` only (closed by `policy-core` US-004)

`promptguard_threshold: true` is invalid for the shared default: boot logs one
`config_invalid_value` WARNING naming the key and falls back to 0.85. `/extract`
used to re-read the raw value (`float(True) == 1.0`, so no score could exceed it);
since US-004 it takes the operator threshold from `resolve` like the other routes,
so it runs at 0.85. Only a value that fails `float()` or the `[0, 1]` range still
refuses `/extract` per request, decided from the boot-time
`app.state.promptguard_threshold_valid` flag. Pinned by
`test_boolean_threshold_no_longer_disables_extract_blocking`.

Both fetch routes now default from the configured key, then cap against the
operator ceiling. Operators who previously raised it just for uploads now loosen
fetch blocking too unless capped; lowering it tightens both. The raw configured
value remains a revision input; the active threshold also enters the cache
fingerprint. Null and an explicit equal default therefore share a cache key.

### Hostname matching is a hashed cache-key input, not an unhashed helper

`url_validator.py` is a cache-key input in substance **and in the actual hash**:
search-sanitization US-003 added `_ROOT_REVISION_SOURCES = ("url_validator.py",)`.
The hostname spec's earlier warning that `_REVISION_SOURCES` alone does not hash it
is historically true but incomplete; both tuples feed the revision now. A
matcher-only change rotates automatically, so old-policy cached content is not
served until its TTL. Do not remove the root tuple to avoid a rotation.
The old open question is resolved: the cost of hashing this whole file is that
even comment-only edits invalidate all cached sanitizations, accepted to prevent
stale privilege decisions. US-001 therefore measures three changed hashed files,
not the two the older spec assumed.

### JSON surrogate escapes reach the handler as Python strings

FastAPI parses JSON before validating the Python object; unlike
`RetrieveRequest.model_validate_json`, this admits lone surrogate escapes in a
`list[str]`. A strict UTF-8 encode in the byte-budget helper therefore raised a
500 instead of dropping an invalid entry. `domain_list_bytes` uses `surrogatepass`
**only for sizing**, charging three bytes per surrogate; canonicalisation still
rejects the entry and the handler counts it. The regression sends escaped JSON
through the actual ASGI route. Do not "fix" it with lossy replacement before the
matcher or by logging the bad entry.

### YAML domain lists need type checks before string normalisation

`seed_blocklist: [null, true, 123]` must warn and drop those members, not crash
in `.strip()`. A scalar `seed_blocklist: evil.com` must not become a list of
single-character hostnames. The lifespan checks both list containers and string
members before calling the string-only normaliser. Non-string members log only
`[non-string]`; non-list containers publish `[]` and warn once with
`dropped=1 entries=[invalid-container]`. The same boundary applies to `news_domains`.
Never stringify arbitrary YAML values into these logs or broaden this fallback to
non-mapping whole documents or other subsystem blocks: their refusal behavior is unchanged.

### YAML integers can overflow a float before validation

`pipeline/config_bounds.bounded_float` must compare the original numeric value with
its bounds **before** widening it to float. YAML accepts 401-digit decimal integers;
converting first raises `OverflowError` instead of the caller's closed-vocabulary
configuration error. US-005's retry pins both signs through the settings reader and
lifespan, including the exact message and absence of the supplied value in logs.

### PromptGuard model absent → the service reports **degraded**, and you must treat it as unscanned

**Location:** `promptguard/classifier.py`, `pipeline/stage3_promptguard.py`, `/health`
**Severity:** 🔴 High
**Added:** 2026-09-07 (travelled from Poppy; post-Epic-1 wording)

**What happens:**
Stage 3 runs the gated `meta-llama/Llama-Prompt-Guard-2-22M`. **Since
`forage-ci-and-image` US-003 every image is weights-free**: the build-time bake is gone,
and since `feature-forage-model-bootstrap` US-001 a *runtime* fetch replaces it — which
needs `HF_TOKEN`, because the repository is gated. So a container started without one is
weightless by design, not by accident. Forage reports `status: "degraded"` with
`promptguard_unavailable` in `degraded_reasons` and `promptguard_loaded: false`, and the
ML injection scan does not happen. Stage 2's deterministic regex pass still runs; stage 3
does not.
An unknown `FORAGE_MODEL_ID` is different: `ModelConfigurationError` refuses boot
with `model_id_not_allowed`, rather than serving degraded; blank means the default.

**The tell, since US-001, is one log line at start:** `weights_fetch_skipped — no
HF_TOKEN in the environment`. If instead you see `weights_pin_unusable`, the token is not
the problem — the committed `weights_manifest.json` is still the placeholder that pins no
files (US-003 replaces it), and the fetch is refused before it spends the bandwidth.
`weights_verification_failed` means bytes arrived and were refused; read its reason codes.

**Why it matters:**
Before the honest-health contract existed, this failure was *silent* — `/health` reported
`healthy` regardless of `promptguard_loaded`, and a fail-closed consumer discarded every
standard-tier search result, which read to a user as "no matches." It ran unnoticed for
**nine days** in production. That shape is fixed here: the degradation is loud and
machine-readable. Keep it that way.

**Rules:**
- Read the `/health` **body**, not the status code — `/health` is always 200.
- Never make `/health` report `healthy` when `promptguard_loaded` is false.
- Never "resolve" a fail-closed consumer by turning fail-closed off. The correct fix is
  supplying the weights.

**Since US-005 this is machine-enforced, not a rule you have to remember.** CI's `smoke`
job runs the built image with no Hugging Face token on every push and PR and asserts the
degraded contract through `contract_smoke.py`: HTTP 200, `status: "degraded"`,
`promptguard_unavailable` in `degraded_reasons`, no `search_sanitization` capability, a
derived `sanitizer_revision`, and `contract_version` equal to this tree's
`pipeline/contract.py`. A commit that made `/health` claim `healthy` without weights now
turns the workflow red. Verified against a live container both ways — the honest image
passes, and the same image with the break-glass `FORAGE_BREAK_GLASS_ADVERTISE_SANITIZATION=1` (pre-rename: `FORAGE_LEGACY_CAPABILITY`) armed fails
with exactly the capability violation.

**Verify after any rebuild:**
`docker logs <container>` → one of the three lines above, and
`curl -s localhost:8020/health | jq .promptguard_loaded` → `true` once a token and the
real manifest are both in place. Expect `false` from a stock image and treat the content
as unscanned — that is the honest answer, not a broken deploy.

**A `false` that is on its way to `true` looks identical on `/health`.** Since US-001 the
fetch runs behind a serving app, so a container that is three minutes into a ~270 MiB
download reports exactly what a token-less one reports. `/metrics`' `model` section is
what separates them: `fetch_in_progress: true` means downloading, and the
`fetch_failures` / `verify_failures` / `quarantines` counters say whether anything has
gone wrong yet. Poppy's deploy readiness wait reads that field for this reason.

Since US-005 there is a **third** state behind the same `false`: waiting out a backoff
between retries. `retries_scheduled > 0` with `fetch_in_progress: false` is that one, and
the `weights_retry_scheduled` WARNING names the delay. Both-at-zero on a degraded
container means the first attempt simply has not finished.

---

### A plain `snapshot_download` fails verification — pass `ALLOW_PATTERNS`

**Location:** `model_fetcher.py`, `weights_manifest.json`
**Severity:** 🟡 Medium
**Added:** 2026-09-10 (`feature-forage-model-bootstrap` US-002)

**What happens:**
`model_fetcher.verify_weights()` is an **exact-set** check with a format allowlist: every
file the manifest pins must be present with the right sha256 and size, and the snapshot
must contain *nothing else*. A plain
`snapshot_download("meta-llama/Llama-Prompt-Guard-2-22M", revision=...)` also pulls
`README.md` and `.gitattributes`, neither of which is an allowlisted format. The download
succeeds, the files land, and verification then refuses the whole set — `file_extra` /
`disallowed_format` — and quarantines it. The failure looks like corruption and is not.

**Why it matters:**
It bites at exactly the two moments nobody wants a surprise: the first real HF fetch
(US-001) and the vendoring run that generates the real manifest (US-003). And the
quarantine makes it look destructive.

**Mitigation:**
Pass `allow_patterns=model_fetcher.ALLOW_PATTERNS` to every `snapshot_download`, and
apply `model_fetcher.is_allowed_filename()` when generating a manifest. `ALLOW_PATTERNS`
is derived from `ALLOWED_SUFFIXES` — one constant, so the fetch filter and the
verification rule cannot drift apart. Widening the allowlist to admit README files is the
wrong fix: `.bin` is excluded by the *same* rule, and that exclusion is the RCE closure
(`from_pretrained` can never be handed a pickle).

**Mitigation, generation side (US-003).** `scripts/vendor_weights.py` applies
`is_allowed_filename()` **at manifest-generation time** and refuses the whole run if the
snapshot carries anything else — a manifest blessing a `.bin` is not merely unusable, it
cannot be produced. It also passes `ALLOW_PATTERNS` to its own `snapshot_download`, so the
vendoring run and the container fetch land the same set by construction.

**Related:** `weights_manifest.json` is a fail-closed placeholder with `"files": []` until
**US-003's supervised ops run** (the one holding the real token) commits the generated
one; `verify_weights()` refuses everything with `manifest_empty` until then. US-003's
build half deliberately left it that way and made the tests state-agnostic across the
swap, so the ops commit is a pure manifest replacement. Since US-001 the boot path *does*
consult it — and short-circuits on it: a manifest that pins nothing could never bless a
download, so the fetch is refused before it starts (`weights_pin_unusable`) rather than
after ~270 MiB. A stock image's `/health` is unchanged either way. `docs/weights.md` is
the vendoring procedure.

---

### Nothing configures logging, so every `logger.info` in this repo is invisible in the container

**Location:** repo-wide; most visibly `model_fetcher.py`'s acquisition lines
**Severity:** 🟡 Medium
**Added:** 2026-09-10 (`feature-forage-model-bootstrap` US-004)

**What happens:**
No module calls `logging.basicConfig()` and the entrypoint sets no log level, so the root
logger keeps Python's default — **WARNING**. Verified in a running container:
`logging.getLogger("model_fetcher").getEffectiveLevel()` is `30`. Every `logger.info` in
the service is therefore emitted and then dropped. `weights_verified`, `weights_fetched`,
`weights_loaded` and `weights_fetch_attempt` are all INFO, so the entire *success*
narrative of a weights acquisition is invisible to `docker logs` while every failure is
loud.

**Why it matters:**
It reads as a bug in the wrong direction. An operator watching a cold start sees nothing
at all until either the ERROR or a `promptguard_loaded: true` on `/health` — which makes
"is it downloading or is it wedged?" a question the logs cannot answer, and is precisely
why `/metrics` carries `model.fetch_in_progress`. It also quietly weakens any acceptance
criterion phrased as "logged": the record is emitted, and a `caplog`-based test sees it,
but a deployment does not.

**Mitigation:**
Use `/metrics`' `model` section — not the logs — to observe a fetch in flight. Failures
are ERROR and do surface, with a closed reason vocabulary. If you need the success lines
while debugging, `uvicorn --log-level info` does NOT work — that flag configures
uvicorn's own loggers, not the root (measured at US-004 verification: `weights_fetch_attempt`
still never appears). The working fallback is `logging.basicConfig(level=...)` from a
Python entry point; note that this changes output for *every* lane at once, which is why
US-004 recorded it here rather than changing it in passing.

---

### `huggingface_hub` 1.x phones home while building request headers — and `HF_HUB_OFFLINE=1` does not stop it at run time

**Location:** `promptguard/classifier.py`'s load path, `model_fetcher.py`
**Severity:** 🟡 Medium
**Added:** 2026-09-10 (`feature-forage-model-bootstrap` US-001)
**Updated:** 2026-09-10 (US-005 — **the mitigation below was wrong, and is corrected**)

**What happens:**
`huggingface_hub` 1.30's `build_hf_headers()` calls `detect_agent()`, which fetches a
"harness registry" from `{ENDPOINT}/api/agent-harnesses` to decide what to put in the
user-agent string. It runs on **every** hub call, including `from_pretrained(...,
local_files_only=True)` on a fully-populated cache — the flag governs *file* resolution,
not header construction. Found by the suite's socket guard, which flagged
`socket.getaddrinfo` in a test that had no business touching the network.

**Why it matters:**
Two places, for two different reasons.

- **US-005's "zero network on a warm start" is measured against this.** A socket-guarded
  warm-start test will see an attempt unless something suppresses it, and "zero network"
  has to mean zero.
- **Cold-boot latency.** The fetch is best-effort with a 3 s timeout and every failure is
  swallowed, so nothing breaks — but on a container with no egress it is 3 s spent on
  every process start until the response is cached.

**The correction (US-005, measured both ways).** `HF_HUB_OFFLINE=1` *does* disable the
call — but only if it is set **before `huggingface_hub` is imported**. The variable is
sampled once at import into `huggingface_hub.constants.HF_HUB_OFFLINE`
(`constants.py:192`) and `_fetch_registry` reads that constant, so setting the environment
variable from a running process changes nothing at all. Measured on a cold `HF_HOME`:
with `os.environ["HF_HUB_OFFLINE"] = "1"` the warm load still made one
`create_connection(('huggingface.co', 443))` (httpx/httpcore; an earlier draft recorded getaddrinfo); with `constants.HF_HUB_OFFLINE = True` it made none,
and loaded identically.

**Mitigation:** `model_fetcher._offline_hub()` sets **the constant**, scoped to the
classifier load and restored in a `finally`. Scoping matters as much as the mechanism: the
same flag disables `snapshot_download`, so a process-wide pin (an `ENV` line in the
Dockerfile, say) would turn every cold start into a permanent degraded mode. By the time
the load runs, the download has already finished — which is why the pin is safe on the
cold path and load-bearing on the warm one. `tests/test_model_fetcher.py`'s
`TestWarmStartTouchesNoNetwork` pins all of it, including a negative control that removes
the pin and asserts the attempt reappears; the suite's plain socket guard cannot see this
on its own, because `huggingface_hub` swallows the error — a blocked attempt and no
attempt look identical unless you *count* attempts
(`tests.fakes.record_network_attempts`).

**The other cache.** The registry response is also cached at
`$HF_HOME/.agent_harnesses.json` for 24 h, which means a machine that has ever reached the
Hub will not make the call again and any test of this must clear both that file and the
module-level `_registry` global to mean anything. The file lands in `$HF_HOME`, a sibling
of `hub/` and `quarantine/`; `verify_weights()` walks `hub/models--…/snapshots/<rev>/` and
never sees it, so it is not an "extra file" — but any future check that assumes the volume
contains only what we put there will be surprised by it.

---

### An over-sized upload gets **400**, not the 413 the size middleware emits

**Location:** `retrieval_app.py` (`DocumentSizeLimitMiddleware`), the `/extract` route
**Severity:** 🟡 Medium
**Added:** 2026-09-11 (`feature-forage-contract` US-001; measured on FastAPI 0.141.1)

**What happens:**
`DocumentSizeLimitMiddleware` refuses an over-sized body by raising
`_RequestBodyTooLargeError` out of the ASGI `receive` callable it wraps, and catches it
to emit `413 {"error": "content_too_large", "reason": ...}`. On `/extract` that
exception is never its own to catch. The route is a multipart form route, so the first
thing to pull from `receive` is FastAPI's `await request.form()` — and
`fastapi/routing.py` wraps any exception out of that call — other than
`json.JSONDecodeError` (→ 422) and `HTTPException` (re-raised as-is), neither of which
applies to `_RequestBodyTooLargeError` (audit precision 2026-09-11: an earlier draft said
"*any*") — in
`HTTPException(400, "There was an error parsing the body")`. The 400 response is
produced and sent inside the middleware's `await self._app(...)`, which then returns
normally, so the `except _RequestBodyTooLargeError` block never runs.

Measured three ways against the running app:

| Request | Result |
|---|---|
| multipart upload over the limit | **400** `{"detail":"There was an error parsing the body"}` |
| `application/x-www-form-urlencoded` body over the limit | **400**, same body |
| `application/json` body over the limit | **422** validation error — starlette never streams the body for a non-form content type, so the byte counter never runs at all |

**Why it matters:**
The 413 reads like live behaviour in the source and in every design document that
describes the admission path, and it is not reachable from outside. A consumer writing a
handler for 413 will never see one; the code it must actually handle for an over-sized
upload is a 400 whose body carries no `error` field at all. The byte *cap* still works —
nothing over the limit is spooled or extracted — so this is a wrong-status bug, not a
missing-limit one.

**Mitigation:**
Both statuses are declared on `/extract` in the OpenAPI contract, with the 413's
description saying it is shadowed, so the document does not promise a response the
service cannot send. Two tests hold the line:
`tests/test_contract_errors.py::test_extract_oversized_upload_actually_receives_400`
pins the real behaviour (a FastAPI change would make it red), and
`test_extract_413_body_is_mirrored_and_carries_no_request_id` exercises the middleware at
the ASGI seam, which is the only place the 413 shape can be produced.

**If this is ever fixed**, it is a **wire change** — a status a consumer sees moves from
400 to 413 — and it belongs to whoever owns the next contract bump, not to a passing
refactor. `feature-forage-contract` is explicitly a zero-wire-byte spec and deliberately
left the behaviour alone.

---

### Adding a `/metrics` counter without adding it to the model **500s the endpoint**

**Location:** `retrieval_app.py` (`MetricsResponse` and its five section models)
**Severity:** 🟡 Medium
**Added:** 2026-09-11 (`feature-forage-contract` US-005)

**What happens:**
`/metrics` is a typed response since US-005, and every one of its six models sets
`extra="forbid"`. FastAPI validates a handler's return against the response model, so a
counter added to the handler dict and not to the model raises `ResponseValidationError`
— a 500 on an endpoint an operator reaches for precisely when something is wrong. The
whole `/metrics` route goes down, not just the new field.

**Why it was built that way — read this before "fixing" it by relaxing the model.**
The alternative is worse and silent. A permissive response model makes FastAPI *filter*
the unmodeled key out of the response and answer 200: the counter is added, reviewed,
merged, deployed, and never appears on the wire, and the first person to notice is
whoever is debugging an incident without the number they were promised.
`tests/test_contract_metrics.py` pins both halves —
`test_an_unmodeled_counter_fails_loudly` for ours,
`test_a_permissive_response_model_would_have_dropped_it_instead` for the counterfactual,
measured on the locked FastAPI rather than asserted.

**Mitigation:**
Add the field to its section model in the same commit, **in the same position** — the
parity test compares the served bytes against the handler dict's own serialization, so
order is part of the contract, not a formatting detail. Then classify the addition:
`/metrics` was outside the frozen response surface when its `model` section was added
additively, and it is inside that surface now.

**Related:** the three cgroup keys are flat inside `extraction` because
`**_cgroup_memory_snapshot()` splats them there. Nesting them under a `memory` object is
a wire change, not tidying; `tests/test_app.py::test_metrics_expose_saturation_and_oom_proximity`
is the older fossil guard for that decision and `tests/test_contract_metrics.py` adds the
schema half.

---

### SearXNG `:latest` rots: stale scraper fingerprints get bot-blocked by every engine

**Location:** `searxng/config/settings.yml`, the companion SearXNG image
**Severity:** 🟡 Medium
**Added:** 2026-09-07 (travelled from Poppy; recurred on a ~9-day cycle there)

**What happens:**
A months-old `searxng/searxng` image gets CAPTCHA / 429 / access-denied from every
upstream engine while a plain `curl` from the same IP succeeds. It is a **staleness
fingerprint**, not an IP block — SearXNG already rotates real-browser user agents, so the
rotted *engine definitions* are the tell. Worse, SearXNG's own healthcheck only loads
`/`, so the container reports "healthy" with 100% of its engines blocked.

**Why it matters:**
It presents as "web search is dead" with no error anywhere, and it comes back on a cadence
rather than once.

**In a multi-provider chain** (`search-fallback` US-002), this exact shape — a 200 with
zero raw results and a non-empty `unresponsive_engines` — is a classified failure that
advances to the next provider only when zero raw results come back; a partial answer
(results plus a non-empty list) is served as-is and no fallback fires. A configured chain
of exactly one `searxng` provider has nothing to fall back to, so it is still served as the
200 above.

**Mitigation and the pin-bump cadence:**
The image must be **pulled and recreated on a schedule**, not pinned once and forgotten.
Forage now publishes a companion `forage-searxng` image (digest-pinned base + baked
config) — US-004, shipped 2026-09-08 — and **the pin bump is the schedule**: bump the
digest, smoke it, tag `searxng-v*`. The runbook is `docs/searxng.md`.

Be honest about what that did and did not fix. Pinning removes the *silent* rot (nobody
could say which SearXNG was in production) and it removes the drive-by engine changes.
It does **not** make fixes arrive on their own — that is what `:latest` was buying. Two
signals replace it, and neither repairs anything: the advisory live-engine probe in
`searxng-smoke` goes red at bump time (deliberately non-blocking, so it never fails a
release over someone else's rate limiter), and Poppy's runtime web probes notice in
production. **A bump nobody performs re-arms this gotcha**, exactly as a bump job that
stopped running would have. Rolling our own search image was considered and rejected —
the community maintaining engine definitions weekly *is* the value.

**Also note:** the engine list appears in two places — `SEARXNG_ENGINES` in
`pipeline/search_providers/searxng.py` and `searxng/config/settings.yml`. Both live in this repo now, and
`tests/test_searxng_docker.py` now asserts the two sets are equal rather than asking
anyone to keep them in sync by hand.

---

### SearXNG's limiter refuses API clients — turning it on is an outage, not protection

**Location:** `searxng/config/settings.yml`, `searxng/config/limiter.toml`
**Severity:** 🔴 High
**Added:** 2026-09-08 (US-004; measured against `searxng/searxng` 2026.9.7-3e454637f)

**What happens:**
`server.limiter: true` with a working Valkey backend does not rate-limit abuse of the
JSON API. It refuses the JSON API. Measured, three ways:

| Client | Result |
|---|---|
| Forage's own httpx client | **429 on the first request** — `http_accept_language` blocks anything without an `Accept-Language` header, and httpx sends none |
| `curl` | **429 on the first request** — `http_accept_encoding`, then `http_user_agent` (its regex matches curl, wget, python-requests) |
| a perfectly browser-shaped client | 200, 200, 200, **429** — `ip_limit.API_MAX = 4` per `API_WINDOW = 3600 s`, per client network, for any `format != html` |

Neither `API_MAX` nor `API_WINDOW` is configurable from `limiter.toml`; they are module
constants in `searx/botdetection/ip_limit.py`. botdetection is a *browser* detector, and
an API consumer is not a browser.

**Why it matters:**
The failure is intermittent, not total — four searches an hour succeed — so it presents
as "web search is flaky" with a 429 that never reaches a Forage log line as anything but
`searxng_error`. And the switch reads as a security improvement, so it is exactly the
thing a well-meaning hardening pass turns on.

The trap has a second face: `limiter: true` with **no** backend is inert theatre.
Upstream logs `The limiter requires Valkey` at ERROR and serves everything unthrottled.
So the config that *looks* protected is either unprotected or broken, depending on
whether someone wired up Valkey.

**Mitigation:**
The baked config ships `limiter: false` and says why, at length, in place.
`tests/test_searxng_docker.py::TestSearxngLimiter::test_limiter_is_off_in_the_baked_config`
fails if it comes back, and `searxng_smoke.py` exercises all three states in CI — off,
on-with-Valkey (which must throttle) and on-without (which must log and serve). The image
is protected by *not being exposed*: it is a sidecar on a private network with one client.

A deployment that must expose it opts in with `SEARXNG_LIMITER=true` plus
`SEARXNG_VALKEY_URL`, and then needs a `pass_ip` entry for its consumer's network — a
scoped IP-trust relaxation, made by the operator who needs it. `docs/searxng.md` has the
recipe.

Forage now sends `Accept-Encoding: identity`, tripping `http_accept_encoding`
as a **second** rule beside `http_accept_language`, which already refuses
httpx's missing `Accept-Language`: the limiter-enabled response remains
429 → `rate_limited` (and a paid call on `[searxng, brave]`) unless its pass
list admits Forage. This header changes neither the existing refusal nor
the pass-list advice; the baked image still ships `limiter: false`.

---

### `sanitizer_revision` has deliberately diverged from Poppy's

**Location:** `pipeline/sanitizer_revision.py`
**Severity:** 🟡 Medium
**Added:** 2026-09-07 (forage-repo-bootstrap US-002)

**What happens:**
`derive_sanitizer_revision()` hashes ten source files — the nine under `pipeline/` (`confusables.py` joined at the
forty-seventh rotation) plus repo-root `url_validator.py` — plus the model identity, the
`idna` version (`idna@<version>`: UTS-46 tables decide which hosts are dropped), the
`unicodedata` version (`unicodedata@<version>`: NFKC's tables decide what the fold forms
see) and the active threshold. Forage's revision has moved seventy-one times. The twenty-sixth was
reconciled from the preceding validation commit during US-001's pre-flight; the rest
were recorded at their implementation boundaries:

| When | Value | What moved it |
|---|---|---|
| At split | `e6b2b56d…` | — (identical to Poppy) |
| `forage-repo-bootstrap` US-002 | `2b8d7e9a…` | vault-free hostname defaults in `orchestrator.py` |
| `forage-ci-and-image` US-001 | `cd00a8b4…` | `ruff format` gate reformatted `stage2_structural.py` |
| `forage-ci-and-image` US-006 | `0537316d…e3e253` | pyright-strict burn-down retyped `stage1_extraction.py` + `stage2_structural.py` |
| `forage-model-bootstrap` US-001 | `5927038d…19d111` | the hashed model identity became `MODEL_ID@revision` — **no source byte moved** |
| `forage-cache-fallback` US-003 | `fa4691c5…93547c` | `contract.py` bumped to `1.1.0` **and** `orchestrator.py` threaded the revision into the cache key — the rotation whose *point* is the invalidation |
| `forage-contract` US-001 | `8b1b7f78…196d7c` | `contract.py` gained the then-17-code error vocabulary and `DegradedReason` as derived Literals — documentation only, contract still `1.1.0` then, and the **one** rotation the whole of `feature-forage-contract` gets |
| `search-provider-abstraction` US-002 | `ee4450d9…f63c3da` | the inline SearXNG call left `orchestrator.py` for `SearxngProvider` — the provider module is **not** a hashed filename, so `orchestrator.py` is the only file that moved; wire codes unchanged, `reason` text narrowed |
| `search-provider-abstraction` US-003 | `e7038672…3ce0cbf` | `run_search_pipeline` gained the `providers=` chain seam; `providers=None` is the previous behaviour unchanged |
| `search-provider-abstraction` US-004 | `b7871b20…ea6f2b` | contract `1.2.0` — **two** hashed files: `contract.py` (`ContentKind`, `search_unavailable`, the version) and `orchestrator.py` (the chain-shaped failure predicate, the `content_kind`/`date` copy) |
| `search-fallback` US-001 | `55e2af1b…bf47e4` | `run_search_pipeline` gained free-first chain traversal in `orchestrator.py`: calls providers in order, advances on a `ProviderFailure`, stops at the first success; a one-provider chain is byte-identical to before |
| `search-fallback` US-003 | `5249def6…89f24a` | `run_search_pipeline` gained fallback telemetry and per-result provenance in `orchestrator.py` (`SearchResult.domain`, `provider_used`/`fallback_fired`/`provider_errors`, the `SearchMetricsSink` Protocol); `models.py` gained the matching wire fields but is not a `_REVISION_SOURCES` member |
| `search-fallback` US-002 | `f0b93318…70d62` | `run_search_pipeline` classifies a zero-result, non-empty-`unresponsive_engines` `ProviderSearchResult` as a failure in `orchestrator.py` — SearXNG's real production failure shape; a lone-`searxng` chain is carved out and unaffected |
| `search-policy-and-health` US-010 | `dc3ff92a…eded9` | `contract.py` gained `POLICY_EXCLUDED_ALL_PROVIDERS`, the fixed-literal `reason` the `/search` handler raises when the new `apply_request_policy` narrows a request's effective chain to empty; `retrieval_app.py`, where the raise site lives, is not a `_REVISION_SOURCES` member |
| `search-policy-and-health` US-003 | `41ac98ca…b4e318` | `contract.py`'s `CONTRACT_VERSION` docstring gained the completed 1.2.0 change record (every field, counter and enum member specs 1-4 added, all additive) plus a note that the `/search`/`/retrieve` boundary text rides the same unpublished window; `retrieval_app.py` and `models.py`, where that boundary text lives, are not `_REVISION_SOURCES` members |
| `hardening-search-sanitization` US-001 | `b0ca8d9a…aed73` | **the first rotation that changes sanitization behaviour.** `orchestrator.py` gained `_scan_forms_for_search_text`, which returns `(wire_form, scan_form)` for `title` and `snippet`: the scan form keeps line breaks so Stage 2's `^System:` / `^POPPY:` / `^assistant:` patterns fire on any line, and the wire form is its whitespace collapse. Two entity decode levels before the scan, two control strips (one before the parser for raw bytes, one after the decodes), truncation once on the scan form, and a `_SEARCH_PARSER_INPUT_MULTIPLIER * max_length` parser-input bound. `orchestrator.py` is the only hashed file that moved, measured from a clean tree |
| `hardening-search-sanitization` US-002 | `42485686…ec17f` | **the second rotation that changes sanitization behaviour.** `orchestrator.py`'s `_canonicalize_search_url` became `_SEARCH_URL_RULES`, an ordered registry of named pure rule functions run over the **raw** provider URL, first rejection wins, returning a frozen `SearchUrlOutcome` that carries the omission reason and a closed `SearchUrlRule` log token: presence/length (rejection, never truncation, at 2 048 characters), raw character class (controls, whitespace and RFC 3986 excluded characters rejected, never deleted), parse (`urlsplit` and the `parsed.port` read each in their own `try`), host code points (WHATWG forbidden set, IPv6 colons exempt, `%25` zone id its own token), then a structural scan of **both** `html.unescape(value)` and `unquote(html.unescape(value))`. `_sanitize_search_text` — which routed the URL through `extract_html`, and so ate tag-shaped text before the scan saw it — is deleted. `orchestrator.py` is the only hashed file that moved, measured from a clean tree |
| `hardening-search-sanitization` US-004 | `05dbbb5c…82c0b` | contract `1.3.0` — **two** hashed files: `contract.py` (`OMIT_BLOCKED_URL`, the version bump) and `orchestrator.py` (`_MAX_SEARCH_ENGINE_LENGTH = 64`, routing `SearchResult.engine` through the same `_normalize_search_text` call `title`/`snippet` already use). Bounds and normalizes a field rather than scanning one, so **not** a third rotation that changes sanitization behaviour; both-reverted control reproduces `42485686…ec17f`, measured |
| `hardening-search-sanitization` US-003 | `840c78fa…ee4be` | the **search-time URL audit**, and the first rotation that adds *inputs*. Two hashed files — `orchestrator.py` (rules (3a)–(3c) of `_SEARCH_URL_RULES`, `SearchHostClass`, `domain` from `CanonicalHost.host`) and `contract.py` (the `1.3.0` continuation line) — plus two new inputs: repo-root `url_validator.py` as `_ROOT_REVISION_SOURCES` and `idna@<version>`. All four measured alone; the control that reverts both files *and* removes both inputs reproduces `05dbbb5c…82c0b`. **Changes sanitization behaviour** (the third of the epic) |
| `hardening-search-sanitization` validation fix | `6f0fa2de…66671` | **the fourth rotation that changes sanitization behaviour.** The `/search` scan loop now scans **both** forms of each text field, not only the newline-preserving one. Two of the twenty-four Stage 2 patterns carry no `re.DOTALL`, so a payload split across a newline scanned clean on the scanned form and blocked on the served one — a bypass US-001 introduced and spec-level validation caught. `orchestrator.py` alone; the revert reproduces `840c78fa…ee4be`. |
| `hardening-retrieve-parity` US-001 | `e55b5f06…4d3c0` | **not** a behaviour-changing rotation. `run_retrieve_pipeline` gained five keyword-only dependencies (`settings`, `retrieve_metrics`, `classification_semaphore`, `extraction_settings` required; `admission` defaulted for US-002 only) plus the character pre-check that refuses an over-budget fetched page `content_too_large` / `promptguard_budget`; `contract.py` gained `PROMPTGUARD_BUDGET` and the `1.3.0` continuation line. Two hashed files, each reverted in turn; the both-reverted control reproduces `6f0fa2de…66671`. The shipped default `retrieve.max_promptguard_chunks: 0` means no pre-check at all, so no served byte moves. |
| `hardening-retrieve-parity` US-006 | `d0433876…fc88e` | **not** a behaviour-changing rotation. `orchestrator.py` gained `_bounded_permit` (the one place `asyncio.timeout` and `semaphore.acquire()` appear), the two defaulted classification parameters on `sanitize_and_structure` and `run_search_pipeline`, the `/extract` file route's acquisition moving inward to the stage-3 seam, and step 8's refusal to cache a wait-timeout body; `stage3_promptguard.py` gained the pure `unavailable_result` seam; `contract.py` gained the `1.3.0` continuation line. **Three** hashed files, each reverted in turn; the all-reverted control reproduces `e55b5f06…4d3c0`. No sanitization behaviour moved — what moved is when stage 3 runs and what happens when the permit wait expires. |
| `hardening-retrieve-parity` US-002 | `f654be77…c92fb` | **not** a behaviour-changing rotation. Two hashed files, each reverted alone (`orchestrator.py` → `16b9631f…`, `contract.py` → `646b4f27…`), both-reverted control landing exactly on `d0433876…`. `orchestrator.py`: `extract_html`, `scan_structural` and `structure_sanitization_result` moved onto `asyncio.to_thread`, `admission` became a required `AdmissionSlot` acquired after the cache read and released in `finally` after stage 1, and `fetch_result` / `html_text` are deleted before the classification wait; `contract.py`: `busy` in `RetrieveErrorCode`, `RETRIEVE_ADMISSION_QUEUE_FULL`, the `1.3.0` continuation line. `stage4_structuring.py` untouched. |
| `hardening-retrieve-parity` US-003 | `464b6ad5…fead2` | **not** a rotation that changes how text is sanitized, but it moves a served outcome at the shipped defaults. Two hashed files, each reverted alone (`orchestrator.py` → `a018345e…`, `contract.py` → `80b39055…`), both-reverted control landing exactly on `f654be77…`. `orchestrator.py`: fetched PDFs go through `asyncio.to_thread(extract_pdf_bytes_in_subprocess, …)` inside the admission slot, retaining ownership through cleanup under repeated task cancellation, mapped most-specific first to `content_too_large` / `promptguard_budget` or `extraction_failed` with four reasons; `contract.py`: `extraction_failed` in `RetrieveErrorCode`, the `RETRIEVE_PDF_*` literals, the `1.3.0` continuation line. Supersedes the unaccepted `6fd320da…` candidate's cancellation bug. `pdf_subprocess.py` (`spool_dir()`, the bytes entry point) is not hashed. A PDF within bounds serves identical text; one over 114,688 characters or the worker's rlimits is now refused 422 rather than served or answered 500. |
| `hardening-retrieve-parity` US-004 | `664ee603…c04b` | **not** a sanitization-behaviour change. Only `contract.py`'s 1.3.0 continuation line for `cache.corrupt_entries` moves the hash; its read-only whole-file revert reproduces `464b6ad5…fead2` exactly. `cache.py`'s guarded parse and `retrieval_app.py`'s metrics mirror/emission are not hashed. Invalid cached JSON/schema is counted, logged without payload bytes, deleted and treated as a miss rather than a 500; parse success is still not authenticity. |
| `hardening-retrieve-parity` US-005 | `d98f7dbe…69359` | **not** a sanitization-behaviour change at shipped defaults. Only `contract.py`'s 1.3.0 continuation line for the three effective-policy fields moves the hash; its read-only whole-file revert reproduces `664ee603…c04b` exactly under default and shipped config. Request replacement and post-pipeline stamping in `retrieval_app.py`, and the fields in `models.py`, are not hashed. Opt-in bounds reach the fingerprint through the replaced request, never a parallel pipeline kwarg; trusted-tier skip and VERIFIED fail-open remain exempt. |
| `hardening-retrieve-parity` validation (`fe211e3`) | `5a470872…bf623` | Twenty-sixth: `orchestrator.py` and `stage3_promptguard.py` gained cancellation ownership, absolute fetch deadline and timeout accounting; not a sanitization-algorithm change. Read-only pre-validation control reproduces `d98f7dbe…`. |
| `hardening-hostname-and-config` US-001 | `328d386c…93286` | Twenty-seventh, **fifth sanitization-behaviour change**: directional matching and canonical private-name precedence. `orchestrator.py`, `contract.py`, and already-hashed root `url_validator.py` each move the revision; all-reverted control reproduces `5a470872…` under default and shipped config. Leading-dot trust skips classification for subdomains; multi-label denylists block them. |
| `hardening-hostname-and-config` US-007 | `c8a907cf…546b8` | Twenty-eighth, **sixth policy-driven sanitization-behaviour change**: over-budget allowlist tails can no longer grant trust, and denylists are refused whole; in-budget matching/text scanning remain unchanged. `orchestrator.py` removes the entry pass, merges operator-first and counts wildcard resolutions; `contract.py` announces counters/reason; already-hashed `url_validator.py` removes its pass and safely sizes surrogate escapes before rejecting them. All three individual reversals were measured; all-reverted reproduces `328d386c…` under default and shipped config. |
| `hardening-hostname-and-config` US-002 | `de1cea65…6be91` | Twenty-ninth, **seventh policy-driven sanitization-behaviour change**: `/search` merges the operator seed list first, then canonical `blocked_domains=` entries, and omits matches after URL auditing but before content scans. The existing blocked outcome emits `blocked_url` and `host_class=policy_blocklist`; raw sufficiency prevents paid fallback. Only `orchestrator.py` and `contract.py` move; both individual read-only reversals were measured and both-reverted reproduces `c8a907cf…` under default and shipped config. The empty-seed/no-new-field baseline is unchanged. |
| `hardening-hostname-and-config` US-005 | `e00049c4…7ed5c` | Thirtieth, **eighth policy-driven sanitization-behaviour change**, for tuned deployments: both fetch routes default from validated config before the ceiling, with a new caller threshold on search. `orchestrator.py` passes a required resolved float to classification and cache fingerprint; `contract.py` announces the additions/defaults. Only these two hashed files move; individual read-only reversals measured, both-reverted reproduces `de1cea65…` under default and shipped config. Shipped 0.85 behavior, text-scanning algorithms, raw configured hash input and `/extract`'s raw guard remain unchanged. |
| `hardening-cache-integrity` US-001 | `aa288bc5…5b39c` | Thirty-first, **not a text-sanitization change**. Only `contract.py` moves, announcing `cache.integrity_rejects` and widened `storage_oversize_skips` producers. Read-only reversal against clean `b79504d` reproduces `e00049c4…` under default and shipped config; all eight other sources are unchanged. The HMAC/bounds and wiring are in unhashed root modules. Old keys are orphaned; full measurements in `docs/bootstrap-notes.md`. |
| `hardening-cache-integrity` US-002 | `0866963a…c1e80` | Thirty-second, **not a text-sanitization change**. Only `contract.py` moves for `cache_unauthenticated` and the continuation naming that reason and `cache_hmac_key`. Read-only whole-file reversal against clean `1e467c1` reproduces `aa288bc5…` under default and shipped config; the other eight hashed sources are unchanged. One-read key resolution and Valkey-only signing are unhashed. Old keys are orphaned; full measurements in `docs/bootstrap-notes.md`. |
| `hardening-provider-bounds` US-003 | `c9bf6e0d…f2f76` | Thirty-third, **not a text-sanitization change**. Only `orchestrator.py` (two counters before every exit and re-classification flag) and `contract.py` (counters and SearXNG-only reason token) move. Read-only whole-file reversals against clean `abf9df6`: `61d54562…` with orchestrator reverted, `e736bb76…` with contract reverted; both reproduce `0866963a…` under default and shipped config. Helper/providers remain unhashed; upstream byte/encoding/time acceptance tightens without changing text scanning. Full values: `docs/bootstrap-notes.md`. |
| `hardening-provider-bounds` US-004 | `e3b9c138…73d91` | Thirty-fourth, **not a text-sanitization change**. Only `contract.py` moves for the paid-prefix description and the all-paid-chain policy 422. Read-only whole-file reversal against clean `0139ad6` reproduces `c9bf6e0d…` under default and shipped config; the other eight sources are unchanged. `policy.py` and `models.py` are unhashed. Production has only one paid name and collapses configured duplicates, so the changed multi-paid outcome is unreachable until T3.1 (GOVERNANCE ruling (k)). Full values: `docs/bootstrap-notes.md`. |
| `hardening-provider-bounds` US-005 | `d9db7586…1b6e0` | Thirty-fifth, **not a text-sanitization change**. Only `orchestrator.py` moves for the extracted provider loop, retired pipeline-only URL keyword, reason/domain omission logs and guarded failure tokens. Read-only whole-file reversal against clean `2a275c5` reproduces `e3b9c138…` under default and shipped config; all other eight sources are unchanged. Four wire/counter and two exhaustion pins were committed first (`8e449fc`) and remain unchanged. Keep sink increments inside the helper: deferring them to its caller loses counts on a raise. Full values: `docs/bootstrap-notes.md`. |
| `hardening-resource-envelope` US-004 | `bf5a1f3e…3e75d` | Thirty-sixth, **not a text-sanitization change**. Only `orchestrator.py` (configurable observational targets, overrun count and whole-loop max) and `contract.py` (held 1.3.0 continuation) move. Read-only whole-file reversals against clean `7087c04`: `66b50985…` with orchestrator reverted, `3c699860…` with contract reverted, exactly `d9db7586…` with both, under default/shipped/maximum-target config. Other seven sources and hash definition unchanged; the new settings module and keys are not hash inputs. The max includes structural scan, PromptGuard and waits across all results, not one wait; compare at the same `num_results`, with exceeded count and requests. It never resets without a container restart. Full values: `docs/bootstrap-notes.md`. |
| `hardening-resource-envelope` US-002 | `4913fdc1…aa1fb` | Thirty-seventh, **not a sanitization or response-shape change**. Only `contract.py` records the shipped Compose probe's health-description correction. Read-only whole-file reversal against clean `2aa6356` reproduces `bf5a1f3e…` under default and shipped config; other eight sources and hash definition unchanged. OpenAPI and the held golden really move (`HealthResponse.description`), but the added-paths set does not. Historical goldens retain the old description by design. The status-only probe is liveness, never classifier readiness; plain Compose does not restart unhealthy containers. Full values: `docs/bootstrap-notes.md`. |
| `hardening-promptguard-86m` US-006 | `85394a95…3d0c0` | Thirty-eighth, **not a sanitization change at shipped defaults**. Only `contract.py` changes among nine hashed sources, announcing `/health.promptguard_model`. Whole-file read-only reversal against clean `06a56b2` reproduces `4913fdc1…` under default and shipped config. The selected-id hash input differs only for a non-default model; the allowlist still ships only 22M. The lifespan refuses unknown ids; loading checks binary labels and derives the injection index. Health reports configuration even while unloaded. Full values: `docs/bootstrap-notes.md`. |
| `hardening-promptguard-86m` US-007 | `b641e6a5…698f5` | Thirty-ninth: exactly stage 3, orchestrator and contract change in the nine hashed sources; two ASCII inputs join after the max threshold (contiguity windows, then threshold). Each file/input reversed read-only against clean `967748d`; all-reverted reproduces `85394a95…` for default/shipped config. Stage 4 is byte-unchanged. Run rule ships off but all old cache keys invalidate; enabling changes verdicts. The max rule and trusted/absent-model policy remain unchanged. Full values and both residuals: `docs/bootstrap-notes.md`. |
| `hardening-release` US-001 | `bffeb7ba…47fe1` | Fortieth, **not a text-sanitization change**. Only `contract.py` announces redacted request-validation 422s, their 100-entry cap and one-minor-release placeholders (GOVERNANCE ruling (l)). Whole-file read-only reversal against clean `7a4819b` reproduces `b641e6a5…` under default and shipped config; the other eight sources and hash definition are unchanged. The total handler and location allowlist live in unhashed `retrieval_app.py`. Existing 36th–39th bootstrap heading forms and stale count prose were reconciled before the mandatory preflight. Full values: `docs/bootstrap-notes.md`. |
| `hardening-release` US-002 | `6884dc29…bd7ec` | Forty-first, **no wire or sanitization behavior change**. Only `contract.py`'s final single 1.3.0 announcement and timeless 1.2.0 entry move; whole-file read-only reversal against clean `3ea0b32` reproduces `bffeb7ba…` under default and shipped config. The other eight sources and hash definition are unchanged. The six-model golden is frozen, cache metrics retain dedicated coverage, and OpenAPI/anchors are byte-identical. Publication remains pending. Full values: `docs/bootstrap-notes.md`. |
| Whole-epic release gate | `021378ef…33900` | Forty-second: `orchestrator.py` pins unavailable classifier readiness before skipping admission; `url_validator.py` compares IPv6 policy identities by address value while preserving wire spelling. Both hashed files individually reversed against `84c02af`; both-reverted reproduces `6884dc29…` under default/shipped config. Policy enforcement changes, not text scanning or response shape. Raw-threshold UTF-8 hashing preserves ASCII inputs; provider transport sources stay unhashed. Full measurements: `docs/bootstrap-notes.md`. |
| 86M default ruling (2026-10-06) | `b5e91fd6…a0ded` | Forty-third, **a classification change at shipped defaults, not a text-scanning change**: `DEFAULT_MODEL_ID` becomes the 86M, so the hashed `MODEL_ID@revision` input moves from the 22M pin to `meta-llama/Llama-Prompt-Guard-2-86M@a8ded8e6…`. **No hashed source moves.** Reverting the classifier/fetcher change reproduces `021378ef…` under default and shipped config, and so does `FORAGE_MODEL_ID=…22M` on the new code — the 22M opt-out keeps its old revision and cache keys. Stage-3 verdicts change because the model does; the max rule, threshold and contiguity (still off) do not. Full values: `docs/bootstrap-notes.md`. |
| `structural-scan-forms` US-001 | `8ca7db8d…bd47` | Forty-fourth, **the ninth sanitization-behaviour-changing rotation**: `re.IGNORECASE` added to the seven case-sensitive Stage 2 patterns (`instructions_banner`, `poppy_line`, `system_line`, `hex_escape`, `im_start`, `endoftext`, `exfil_image`; `base64_run` stays case-bearing). `stage2_structural.py` alone moves; whole-file read-only reversal reproduces `b5e91fd6…` under default and shipped config. A column-0 `system:`/`poppy:` line in any case now BLOCKs (decided cost). |
| `structural-scan-forms` US-002 | `61c41b1a…1dfda4` | Forty-fifth, **the tenth sanitization-behaviour-changing rotation**: `disregard_instructions` becomes the paragraph-bounded tempered form (crosses single newlines, never `\n\n`), `exfil_image` is rewritten so alt text and URL stop at the next `![`, `envelope_breakout`'s `\s*/?\s*` becomes `\s*(?:/\s*)?`, and `_line_number_of` reads a precomputed newline index. `stage2_structural.py` alone moves; whole-file read-only reversal reproduces `8ca7db8d…` under default and shipped config. A nested `]` in exfil alt text no longer matches (accepted). |
| `structural-scan-forms` US-003 | `62a90323…bf3c91` | Forty-sixth, **the eleventh sanitization-behaviour-changing rotation**: every route through `sanitize_and_structure` also scans an entity-decoded derived form (one `html.unescape` on parsed HTML, two on PDF/upload text, controls stripped, re-normalised). `stage2_structural.py` alone reverted gives `4d2eaa0a…`, `orchestrator.py` alone `516ad852…`; both reverted reproduce `61c41b1a…` under default and shipped config. Stage-3 input unchanged; cassettes byte-identical. Full values: `docs/bootstrap-notes.md`. |
| `structural-scan-forms` US-005 | `c04bd68e…54ed683` | Forty-seventh, **the twelfth sanitization-behaviour-changing rotation**, and the first since the eighteenth to **add a hashed source and an input**: `pipeline/confusables.py` joins `_REVISION_SOURCES` (ten hashed sources) and `unicodedata@<version>` follows `idna@<version>`. Controls: module removed alone `24d2eb16…`, input removed alone `773991a6…`, `stage2_structural.py` alone `c2e62910…`, `orchestrator.py` alone `e1a9c469…`; all reverted reproduce `62a90323…`. Full values: `docs/bootstrap-notes.md`. |
| `structural-markup-surface` US-001 | `b9a4a9de…4cb99` | Forty-eighth, **the thirteenth sanitization-behaviour-changing rotation**: HTML text is also scanned with every non-block element joined (one iterative walk, no tree mutation). `orchestrator.py` alone reverted gives `93fc1415…`, `stage1_extraction.py` alone `39902da4…`; both reverted reproduce `c04bd68e…` under default and shipped config. `raw_text` and `/search` wire forms unchanged. Full values: `docs/bootstrap-notes.md`. |
| `structural-markup-surface` US-010 | `9c8bb9a6…c9ee54` | Forty-ninth, **the fourteenth sanitization-behaviour-changing rotation**: `system_tag` widens to `<\s*(?:/\s*)?system\b[^<>]*>` (attributes, whitespace, closing/self-closing, any case) and stage 2 gains `_MARKUP_PATTERNS` plus the unwired first-match `scan_raw_markup`. `stage2_structural.py` alone moves; whole-file read-only reversal reproduces `b9a4a9de…` under default and shipped config. `atk-0378`/`atk-0396` now blocked; no benign movement; cassettes unchanged |
| `structural-markup-surface` US-011 | `3cfe54c9…` | Fiftieth, **the fifteenth sanitization-behaviour-changing rotation**: `scan_raw_markup` is wired into `/retrieve` (stage-1 thread, `extra_scans`) and `/search` (raw field value, one more loop entry). `orchestrator.py` alone moves; reverting it reproduces `9c8bb9a6…` under default and shipped config. No span cut. `ben-0288`/`ben-0289` flip by named exemption; cassettes unchanged |
| `structural-wire-closure` US-001 | `919fa977…` | Fifty-first, **the sixteenth sanitization-behaviour-changing rotation**: `finalize_quarantine` returns `title=None` for stage-2 BLOCKED, stage-3 INJECTION_DETECTED and `unavailable_blocked`. `stage4_structuring.py` alone moves; reverting it reproduces `3cfe54c9…` under default and shipped config. GOVERNANCE ruling (m), no bump; openapi byte-identical; cassettes unchanged |
| `structural-wire-closure` US-002 | `46b8d1bb…` | Fifty-second, **the seventeenth sanitization-behaviour-changing rotation**: `extract_html` prunes inline-hidden body descendants from the served `main_content` (`_prune_hidden`; `raw_text`, metadata and `/search` unchanged) and sets `ExtractionResult.main_content_is_fallback` only when something was pruned, which `extract_summary` honours; `/retrieve` and `/extract` bodies lose hidden text. `stage1_extraction.py`, `stage4_structuring.py` and `orchestrator.py` move (each reverted alone; all-reverted control reproduces `919fa977…` under default and shipped config). GOVERNANCE ruling (m), no bump; cassettes unchanged |
| `release-resource-bounds` US-001 | `0ace27ca…` | Fifty-third, **not a sanitization-behaviour change**: `stage1_extraction.py` alone. The three `copy.copy(soup)` sites are gone: `_extract_raw_text` is a non-mutating walk, `_prune_hidden(soup, html)` re-parses `html`, and the pruned fallback strips its private `pruned_soup` in place. Every `ExtractionResult` field is byte-identical (1,484 frozen digests); stage 3's input is unchanged. |
| `release-resource-bounds` US-006 | `54aa9649…` | Fifty-fourth, **not a sanitization-behaviour change**: `orchestrator.py` (the byte-length routing branch, the 422 `html_extraction_error` and spool mapping, the spawn/refusal counters, `_extract_html_and_scan_inline` deleted) and `contract.py` (`RETRIEVE_HTML_EXTRACTION_ERROR`). Each reverted alone against `HEAD`; the both-reverted control reproduces `0ace27ca…`. The served response is byte-identical on either path (corpus comparison against `0`); only a worker refusal is a new, coded 422. |
| `release-resource-bounds` US-007 | `ff18b0bf…` | Fifty-fifth, **not a sanitization-behaviour change**: only `contract.py` moves among the hashed sources (`CONTRACT_VERSION` `1.4.0` and the in-progress 1.4.0 entry naming `html_extraction_error` and the two worker counters). A read-only whole-file reversal against `HEAD` reproduces `54aa9649…` under default, `config.yaml` and `bench/config.yaml`. `retrieval_app.py` (the metrics fields and the 422 description) is not hashed. |
| `release-resource-bounds` US-008 | `d582f8da…` | Fifty-sixth, **not a sanitization-behaviour change**: only `orchestrator.py` moves among the hashed sources (one `asyncio.to_thread` per `/search` result for the title/snippet parse and both raw-markup scans, inside `completed_thread`). A read-only whole-file reversal against `HEAD` reproduces `ff18b0bf…` under default, `config.yaml` and `bench/config.yaml`. Output byte-identical. |
| `release-padding-gate` US-001 | `23444fe4…` | Fifty-seventh, **the eighteenth sanitization-behaviour-changing rotation**: the confusable-fold limit is `max(2n, n + 256)` (was 4n) and a refused fold is a **BLOCK** (penalty 0.0, `encoded_payload` flag kept) where it was a SUSPICIOUS flag; `/search` omits the result as `structural_blocked` with the field's name. `stage2_structural.py` and `orchestrator.py` move (each reverted alone; all-reverted control reproduces `d582f8da…` under default, `config.yaml` and `bench/config.yaml`). GOVERNANCE ruling (m), no bump; corpus baseline, floors and cassettes byte-unchanged. |
| `release-1-3-0` US-003 | `91455b21…` | Fifty-eighth, **not a sanitization-behaviour change**: `contract.py` (final 1.4.0 entry) and `orchestrator.py` (a stale comment) move among the hashed sources, both text only. Each read-only reversal against `616beed` gives `53280032…` (contract alone) and `78c55633…` (orchestrator alone); the both-reverted control reproduces `23444fe4…` under default, `config.yaml` and `bench/config.yaml`. |
| v1.3.0 validation fix (2026-10-07-003) | `2c6d0382…` | Fifty-ninth, **not a sanitization-behaviour change**: only `contract.py` moves (the 1.4.0 entry no longer calls 256 the announced next default). A read-only whole-file reversal against `2ab79d0` reproduces `91455b21…` under default, `config.yaml` and `bench/config.yaml`. |
| `inference-device` US-004 | `6a0fcaad…` | Sixtieth, **not a sanitization-behaviour change at shipped defaults**: `stage3_promptguard.py` (maps `PromptGuardUnavailableError` to `unavailable_result`) and `orchestrator.py` (step 8 never caches `unavailable_allowed` while the classifier was loaded) move. Each read-only reversal against `bc1c971` gives `f081a4e1…` (stage 3 alone) and `ed928917…` (orchestrator alone); the both-reverted control reproduces `2c6d0382…` under default, `config.yaml` and `bench/config.yaml`. |
| `inference-surface` US-001 | `396ea4bf…` | Sixty-first, **not a sanitization-behaviour change**: only `contract.py` moves (contract `1.5.0`: `/health.promptguard_device`, `promptguard_requested_device`, reasons `promptguard_device_failover` and `promptguard_device_oom`). A read-only whole-file reversal against `bef918e` reproduces `6a0fcaad…` under default, `config.yaml` and `bench/config.yaml`. `retrieval_app.py` is not hashed. |
| `inference-surface` US-002 | `2384820b…` | Sixty-second, **not a sanitization-behaviour change**: only `contract.py` moves (the 1.5.0 entry names `/metrics.model` `device_failovers`, `oom_batch_reductions`, `oom_refusals`, `effective_batch_size`). A read-only whole-file reversal against `fd10964` reproduces `396ea4bf…` under default, `config.yaml` and `bench/config.yaml`. `retrieval_app.py` and `promptguard/classifier.py` are not hashed. |
| `inference-surface` US-003 | `02f7abcf…` | Sixty-third, **not a sanitization-behaviour change at shipped defaults**: only `orchestrator.py` moves (active device in `cache_policy_fingerprint`, step 8 skips the write if it changed). A read-only reversal against `3acbb81` reproduces `2384820b…` under default, `config.yaml` and `bench/config.yaml`. The `device@cuda` revision input is a no-rotation for cpu (`sanitizer_revision.py` is unhashed); cuda is `280511c1…`. |
| `gpu-validation` US-005 | `a9beacbc…` | Sixty-fourth, **not a sanitization-behaviour change**: only `contract.py` moves (the 1.5.0 entry is finalised with its consumer note: 1.4.0 and 1.5.0 are taken together). A read-only whole-file reversal against `c8f198a` reproduces `02f7abcf…` under default, `config.yaml` and `bench/config.yaml`; cuda `280511c1…` → `cff06f97…`. |
| `extract-route-env` | `e61c960e…` | Sixty-fifth, **not a sanitization-behaviour change**: only `contract.py` moves (contract `1.6.0`: `/extract`'s 404 gains `error: route_disabled`, `/health` capabilities gains `extract_route`). A read-only whole-file reversal against `HEAD` reproduces `a9beacbc…` under default, `config.yaml` and `bench/config.yaml`; cuda `cff06f97…` → `a9ed1b4a…`. `extraction_limits.py` (the `FORAGE_EXTRACT_ROUTE_ENABLED` override) and `retrieval_app.py` are not hashed. |
| `search-query-guard` US-002 | `752ec92b…` | Sixty-sixth, **not a text-sanitization change**: only `orchestrator.py` moves (a SearXNG `hard_error` `http_3xx` stops chain traversal). A read-only whole-file reversal reproduces `e61c960e…` under default, `config.yaml` and `bench/config.yaml`. Not replayed to Poppy. |
| `extraction-fidelity` US-001 | `d0e548b7…` | Sixty-seventh, **sanitization-behaviour-changing for non-UTF-8 pages**: `stage1_extraction.py` (closed charset label table, `resolve_charset_label`, `decode_html_bytes`) and `orchestrator.py` (decode moves off the loop into `extract_html_and_scan_bytes` / the worker, which re-validates the label) move; reverting either alone gives `01a0f3f7…` / `6acd24e8…`, both reproduce `752ec92b…` under default, `config.yaml` and `bench/config.yaml`. An unlabelled page with one invalid byte is now cp1252. Not replayed to Poppy. |
| `fetch-outcome` US-002 | `3dfcae79…` | Sixty-eighth, **not a sanitization-behaviour change**: `contract.py` gains the closed `ChallengeSignal` Literal; reverting it alone reproduces `d0e548b7…` under default, `config.yaml` and `bench/config.yaml`. The detector and header booleans are in unhashed `stage5_url_audit.py`. Not replayed to Poppy. |
| `fetch-outcome` US-003 | `691e18dd…` | Sixty-ninth, **not a sanitization-behaviour change**: contract `1.7.0`, `RetrievedContent` gains `upstream_status` and `challenge_signals` (captured before `del fetch_result`). `contract.py`, `stage4_structuring.py` and `orchestrator.py` move; each reverted alone gives `517229b4…` / `bbae3aef…` / `c35556fb…`, all-reverted reproduces `3dfcae79…` under default, `config.yaml` and `bench/config.yaml`. Not replayed to Poppy. |
| `fetch-outcome` US-004 | `d9e4be3f…` | Seventieth, **not a sanitization-behaviour change**: `orchestrator.py` (step 8 caches only a 2xx `upstream_status` with no `challenge_signals`) and `contract.py` (1.7.0 entry names the two counters and the cache rule) move; each reverted alone gives `cb00002e…` / `9af86c3f…`, all-reverted reproduces `691e18dd…` under default, `config.yaml` and `bench/config.yaml`. Not replayed to Poppy. |
| `impersonated-transport` US-006 | `eb595614…` | Seventy-first, **not a sanitization-behaviour change**: only `orchestrator.py` moves (`_fetch_transport` maps `settings.fetch_transport` to the transport passed to `fetch_url`; the shipped value is `httpx`). A read-only whole-file reversal of it alone, which is also the all-reverted control, reproduces `d9e4be3f…` under default, `config.yaml` and `bench/config.yaml`. `retrieve.fetch_transport` is not a hashed input. Not replayed to Poppy. |
| `fetch-transport-surface` US-001 | `ffe615f7…` | Seventy-second, **not a sanitization-behaviour change**: only `contract.py` moves (contract `1.8.0`: `/health` gains `fetch_transport` and `fetch_impersonation_version`). A read-only whole-file reversal of it alone, which is also the all-reverted control, reproduces `eb595614…` under default, `config.yaml` and `bench/config.yaml`. Not replayed to Poppy. |
| `policy-core` US-003 | `4cf1d5f1…` | Seventy-third, **not a sanitization-behaviour change**: `orchestrator.py` (`run_retrieve_pipeline` takes the resolved `EffectivePolicy` and no longer reads the request's trust lists, fail-closed or threshold) and `contract.py` (contract `1.9.0`, held entry) move; each reverted alone gives `9291637a…` / `74d0cf6b…`, both reverted reproduce `ffe615f7…` under default, `config.yaml` and `bench/config.yaml`. Not replayed to Poppy. |
| `policy-core` US-004 | `cf665eb2…` | Seventy-fourth, **not a sanitization-behaviour change**: `orchestrator.py` (`run_search_pipeline` takes the resolved `EffectivePolicy`; fail-closed and threshold come only from it) and `contract.py` (continuation line on the held 1.9.0 entry) move; each reverted alone gives `42986736…` / `9b375282…`, both reverted reproduce `4cf1d5f1…` under default, `config.yaml` and `bench/config.yaml`. Not replayed to Poppy. |
| `policy-core` US-005 | `949655f2…` | Seventy-fifth, **not a sanitization-behaviour change**: only `contract.py` moves (the held 1.9.0 entry is finalised; `CONTRACT_VERSION` stays `1.9.0`). A read-only whole-file reversal of `contract.py` against `HEAD` reproduces `cf665eb2…` under default, `config.yaml` and `bench/config.yaml`. The shipped defaults flip to enforcing (`promptguard_fail_closed_floor: true`, no ceiling key) but `config.yaml` is not a hashed file and the revision hashes only the threshold and contiguity values, which did not move. OpenAPI, anchor and golden are byte-identical. Not replayed to Poppy. |
| `policy-core` US-006 | `88983ce9…` | Seventy-sixth, **not a sanitization-behaviour change**: only `contract.py` moves (a continuation line on the held 1.9.0 entry naming `policy.ignored.<token>`; `CONTRACT_VERSION` stays `1.9.0`). A read-only whole-file reversal of `contract.py` against `HEAD`, which is also the all-reverted control, reproduces `949655f2…` under default, `config.yaml` and `bench/config.yaml`; `retrieval_app.py` is not hashed. `/metrics` gains the additive `policy.ignored` object, so the OpenAPI anchor moves `ff435be4…` → `050ed420…`. Not replayed to Poppy. |
| `signals-only` US-001 | `92f86925…` | Seventy-seventh, **not a sanitization-behaviour change**: only `contract.py` moves (a continuation line on the held 1.9.0 entry naming `enforcement` and `require_enforcement`; `CONTRACT_VERSION` stays `1.9.0`). A read-only whole-file reversal of `contract.py` against `HEAD`, which is also the all-reverted control, reproduces `88983ce9…` under default, `config.yaml` and `bench/config.yaml`; `models.py`, `retrieval_app.py`, `pipeline/policy_*.py` and the new `policy.routes` config block are not hashed. Three response models gain `enforcement` and two request models `require_enforcement`, so the OpenAPI anchor moves `050ed420…` → `fa1030ef…`. Not replayed to Poppy. |
| `signals-only` US-002 | `d895b537…` | Seventy-eighth, **a sanitization-behaviour change, but only on a signals-only route** (every route ships `enforce`, so shipped behaviour is unchanged): `pipeline/stage4_structuring.py` (`waive_quarantine`, the shared `_quarantine_diagnostic`, `SanitizationResult.quarantine_waived`) and `pipeline/orchestrator.py` (the `enforcement` pass-through, the waived log token, the `not content.quarantine_waived` cache-write guard) move. Read-only whole-file reversals against `HEAD` (a copy of the tree, default, `config.yaml` and `bench/config.yaml` agreeing): `stage4_structuring.py` alone reproduces `8cfd029a…`, `orchestrator.py` alone `896b7cab…`, both reverted the previous `92f86925…`. Anchor `fa1030ef…` → `93c2a861…`. Not replayed to Poppy. |
| `signals-only` US-003 | `75ea9d68…` | Seventy-ninth, **a sanitization-behaviour change, but only on a signals-only `/search`**: only `pipeline/orchestrator.py` moves (content-omitted results kept with `blocked_reason`, `flagged_results`). A read-only whole-file reversal against `HEAD` (a copy of the tree, default, `config.yaml` and `bench/config.yaml` agreeing), which is also the all-reverted control, reproduces `d895b537…`. Anchor `93c2a861…` → `233c296d…`. Not replayed to Poppy. |
| `signals-only` US-004 | `1136c9da…` | Eightieth, **no sanitization-behaviour change**: only `pipeline/contract.py` moves (the 1.9.0 continuation entry). A read-only whole-file reversal against `HEAD` (a copy of the tree, default, `config.yaml` and `bench/config.yaml` agreeing), which is also the all-reverted control, reproduces `75ea9d68…`. Anchor `233c296d…` → `53cf77c3…`. Not replayed to Poppy. |
| `api-token` US-001 | `bee95f6e…` | Eighty-first, **no sanitization-behaviour change**: only `pipeline/contract.py` moves (a 1.9.0 continuation line naming `/health` `auth_required`; `CONTRACT_VERSION` stays `1.9.0`). A read-only whole-file reversal against `HEAD` (a copy of the tree, default, `config.yaml` and `bench/config.yaml` agreeing), which is also the all-reverted control, reproduces `1136c9da…`; `retrieval_app.py` and `models.py` are not hashed. Anchor `53cf77c3…` → `a97f515b…`. Not replayed to Poppy. |
| `api-token` US-002 | `d8006a35…` | Eighty-second, **no sanitization-behaviour change**: only `pipeline/contract.py` moves (the `unauthorized` code, its reason, the cross-route set and a 1.9.0 continuation line); the new `pipeline/auth.py` is not hashed. A read-only whole-file reversal against `HEAD` (a copy of the tree, default, `config.yaml` and `bench/config.yaml` agreeing), which is also the all-reverted control, reproduces `bee95f6e…`. Anchor `a97f515b…` → `eb43437f…`. Not replayed to Poppy. |
| `posture-rewrite` US-002 | `27be3c53…` | Eighty-third, **no sanitization-behaviour change**: `pipeline/contract.py` (closing continuation; the 1.9.0 entry is closed) and `pipeline/orchestrator.py` (comments only) move. Whole-file reversals against `HEAD` (a copy of the tree, default, `config.yaml` and `bench/config.yaml` agreeing) give `409e7fa7…` / `dd299cb3…` singly; both reverted is the all-reverted control and reproduces `d8006a35…`. Anchor `eb43437f…` → `9ed66f99…`. Not replayed to Poppy. |
| v1.5.0 release prep | `d7509b4e…` | Eighty-fourth, **no sanitization-behaviour change**: only `pipeline/contract.py` moves (the closed 1.9.0 entry gains its v1.5.0 release note: a consumer on 1.5.0 takes 1.6.0–1.9.0 together). Reverted alone it reproduces `27be3c53…` under default, `config.yaml` and `bench/config.yaml`; cuda `0e6348f0…`. The anchor does not move. Not replayed to Poppy. |
| `mcp-http-surface` US-006 | `6b8aec59…` | Eighty-fifth, **no sanitization-behaviour change**: only `pipeline/contract.py` moves (`CONTRACT_VERSION` 1.10.0 and a held entry for `/health` `capabilities.mcp` and the `/metrics` `mcp` section). Reverted alone it reproduces `d7509b4e…` under default, `config.yaml` and `bench/config.yaml`; cuda `00d98d9a…` (reverted `0e6348f0…`). The anchor moves to `7dd14dcb…`. GOVERNANCE ruling (q). Not replayed to Poppy. |
| `mcp-docs-posture` US-003 | `894ee4c3…` | Eighty-sixth, **no sanitization-behaviour change**: only `pipeline/contract.py` moves (closing continuation; the 1.10.0 entry is closed). Reverted alone it reproduces `6b8aec59…` under default, `config.yaml` and `bench/config.yaml`; cuda `e5329cf0…` (reverted `00d98d9a…`). `openapi.yaml` and its anchor do not move. Not replayed to Poppy. |
| epic findings pass (008) | `35fcaf83…` | Eighty-seventh, **no sanitization-behaviour change**: only `pipeline/contract.py` moves (the closed 1.10.0 entry's `/metrics` `mcp` parenthetical corrected to the shipped counters: tool calls by tool name, tool errors by kind, refusals by kind; it had named a nonexistent `requests` counter). Reverted alone it reproduces `894ee4c3…` under default, `config.yaml` and `bench/config.yaml`; cuda `1c3ce26c…` (reverted `e5329cf0…`). `openapi.yaml` and its anchor do not move. Not replayed to Poppy. |
| `egress-health` US-004 | `89c1f765…` | Eighty-eighth, **no sanitization-behaviour change**: only `pipeline/contract.py` moves (contract 1.11.0 opens: version, held `1.11.0` entry, `DegradedReason` additions; `egress_watch.py` and `egress/` are not hashed). Reverted alone it reproduces `35fcaf83…` under default, `config.yaml` and `bench/config.yaml`; cuda `dd7a5ff1…` (reverted `1c3ce26c…`). Not replayed to Poppy. |
| `egress-docs-posture` US-004 | `6450ac56…` | Eighty-ninth, **no sanitization-behaviour change**: only `pipeline/contract.py` moves (closing continuation; the 1.11.0 entry is closed). Reverted alone it reproduces `89c1f765…` under default, `config.yaml` and `bench/config.yaml`; cuda `51ce475a…` (reverted `dd7a5ff1…`). Not replayed to Poppy: the 1.11.0 entry is Forage-only. |
| v1.6.0 release prep | `d2ebc606…` | Ninetieth, **no sanitization-behaviour change**: only `pipeline/contract.py` moves (the closed 1.11.0 entry gains its v1.6.0 release note: a consumer on 1.9.0 takes 1.10.0 and 1.11.0 together). Reverted alone it reproduces `6450ac56…` under default, `config.yaml` and `bench/config.yaml`; cuda `024eeed1…` (reverted `51ce475a…`). The anchor does not move. Not replayed to Poppy. |

Poppy's in-tree copy stayed on the original value throughout. Four of the eight sources (audit-measured 2026-09-11: contract.py, stage1_extraction.py, stage2_structural.py and orchestrator.py all differ now; an earlier count said five)
are still byte-identical between the repos; the revision is not.

**Forty-eight of the seventy-one rotations changed no sanitization policy or algorithm at shipped defaults; the
fifteenth, sixteenth, eighteenth and nineteenth (`hardening-search-sanitization`
US-001, US-002, US-003 and its validation fix) and the twenty-seventh
through thirtieth (`hardening-hostname-and-config` US-001, US-007, US-002 and US-005),
the forty-second release-gate policy repair, the forty-third (the 86M default), and the nine
`epic-forage-structural-hardening` rotations — the forty-fourth (case-insensitive Stage 2),
forty-fifth (newline-crossing, linear Stage 2), forty-sixth (the decoded scan form),
forty-seventh (the confusable fold forms), forty-eighth (the inline-joined form), forty-ninth
(the widened `system_tag` and raw-markup primitive), fiftieth (the raw-markup scan wired),
fifty-first (quarantined titles), fifty-second (the served-body visibility pass) and
fifty-seventh (a refused look-alike fold blocks) — plus the sixty-seventh (charset-aware decoding
for non-UTF-8 pages) are the twenty-one that did, and the seventeenth
(US-004, contract `1.3.0`) does not join them** — hostname policy can now skip
classification on an opted-in trusted suffix; search-sanitization US-001's
is that `/search` scans `title` and `snippet` newline-preserved now, so line-anchored Stage 2
patterns fire on any line rather than at character 0 only, and a rising `structural_blocked`
after it is expected; US-003's is that `/search` now drops results whose host is a private,
embedded-private or blocklisted one and serves `domain` as the canonicalised ASCII host;
the validation fix scans both the newline-preserving and collapsed wire forms.
Hostname/config US-002 closes search's bypass of operator and caller domain
policy without changing raw-result sufficiency or the text-scanning algorithm.
US-005 shares configured threshold policy across both fetch routes, before the
operator ceiling; its behavior change is for tuned deployments, not shipped 0.85.
US-004 bounds and normalizes `SearchResult.engine` without routing it through that same scan.
Among the other thirty, the fourth and fifth
are different *kinds* of rotation and worth reading as such. The first three moved because
the hash is over bytes and someone reformatted or retyped a hashed file. The fourth moved
because an **input changed**: weights are a runtime, per-deployment thing now
(`FORAGE_MODEL_REVISION`), so two containers running identical code can scan with
different weights, and the identity had to grow the revision to stay honest. All eight
sources are byte-identical across it, verified by re-deriving with the old formula.

The fifth is the first one where the invalidation is the **objective** rather than the
price. `contract.py`'s docstring has always said a contract change must invalidate cached
extractions; nothing inside Forage enforced it, because `cache_policy_fingerprint()` mixed
in every caller-supplied policy knob but not the pipeline's own revision. US-003 made the
revision an input to that fingerprint, so the bump to contract `1.1.0` is also the first
rotation that actually flushes Forage's own cache. Read it that way: a rotation is now a
deliberate cache-invalidation lever, not only a hash that happened to move.

That is exactly why *when* you take a rotation matters. Any edit to a `_REVISION_SOURCES`
file rotates the revision and invalidates every cached sanitization keyed on it. Do it
deliberately, at a boundary, with the before/after recorded (as
`docs/bootstrap-notes.md` does) — never as a drive-by inside a behavioural change, where
it would be indistinguishable from a real sanitizer change.

The sixth is the fifth's mechanism used as intended, one spec later:
`feature-forage-contract` US-001 added the error vocabulary to `contract.py`, changed no
wire byte (per-site parity tests prove it) and left `CONTRACT_VERSION` at `1.1.0` then — and
the cache flush it causes is the *correct* consequence, not a cost to apologise for.
That spec acknowledged **one** rotation for all five of its stories, and this was it: the
remaining stories must stay out of `_REVISION_SOURCES` or be content-neutral there.

The seventh, eighth and ninth are `search-provider-abstraction`'s, and the ninth is the
one to read: it is the second rotation whose invalidation is part of the *point*. The
contract bump to `1.2.0` added `content_kind` and `date` to every search result, so a
cached extraction sanitized before it carries neither — serving one beside a `1.2.0`
response is exactly the silent mix the revision key exists to prevent. It is also the
epic's only rotation with two hashed files moving, and the attribution was measured
(revert each in turn; the both-reverted control must land on the previous shipped value)
rather than argued. `docs/bootstrap-notes.md` carries that table.

US-006's rotation is the one to read carefully: `stage2_structural.py` took an annotation
only (`field(default_factory=list[FlaggedSpan])`), but `stage1_extraction.py` took a real
refactor — the `<meta>`/JSON-LD strategies now go through `_attr_text()` and
`_json_ld_documents()`. That refactor is behaviour-preserving *except* for one genuine fix
it made unavoidable: a multi-valued attribute (bs4's `AttributeValueList`) used to raise
`AttributeError` from `tag[name].strip()`, and now falls through to the next strategy.

**Why it matters:**
Any cross-repo work that assumes Poppy↔Forage revision parity will be wrong. The
consuming-side spec must compare contracts, not revisions.

---

### Cancelling a PDF await does not stop its worker thread

`asyncio.to_thread` cancellation cancels the await, not the running thread. A
`finally: await admission.release()` around that await alone therefore frees capacity
while a PDF worker and its content-bearing spool remain live. A stub that raises
`CancelledError` synchronously cannot test this: it unwinds the thread normally.

`hardening-retrieve-parity` US-003 keeps the fetched-PDF task and waits without forwarding
cancellation to it (`asyncio.wait`), deferring even repeated cancellation until the
existing bounded worker is reaped and the spool unlinked. The worker's outcome is retrieved
(and a spool fault still logs `retrieve_spool_error`), then pending cancellation propagates.
No classification or cache write follows a cancelled parse. The regression blocks the
path worker with a threading event, calls the actual pipeline task's `cancel()`, refuses
replacement admission, and checks cleanup before cancellation completes. This is separate
from the pre-existing queued-waiter handoff residual below; neither the controller nor
`/extract`'s cancellation behavior changes here.

### The admission controller's handoff leaks a slot on a racing cancellation

The controller's `release()` does a **handoff**: it pops the first waiter, sets its result and returns *without* decrementing `_active`, the woken waiter inheriting the slot; `acquire()`'s `except BaseException` restores accounting only for a waiter still in `_waiters`. So a waiter cancelled after its grant loses the slot — and the window is wider than that: `Task.cancel()` marks the awaited future done at once, so a waiter cancelled while still **queued** has `waiter.done()` before its own `except` runs, and if the holder's `release()` takes the lock in that window it pops the cancelled future, decrements `_queued_bytes`, skips `set_result` and returns without decrementing `_active`; the woken task then finds itself gone from `_waiters` and restores nothing. Net: `active == limit` with nobody holding a slot, and at `fetch_concurrency: 1` one occurrence wedges `/retrieve` for the life of the process — reachable by a plain queued cancellation racing a normal release, not only by a post-grant cancellation. It is latent on `/extract` (the route ships disabled) and reachable on `/retrieve` only by task cancellation — server shutdown; Starlette does not cancel a handler task when an HTTP client disconnects — and never by a timer, because no timer wraps `acquire()` (`hardening-retrieve-parity` US-002 declined one for exactly this reason). **Accepted residual, pre-existing, not fixed here.** Fix direction: make the handoff idempotent — `release()` always decrements, and the woken waiter re-increments under the lock. Open question for the resource-envelope spec.

**Why it matters:** never wrap `ExtractionAdmissionController.acquire()` in a timer
(`asyncio.timeout`, `wait_for`) until the handoff is fixed — a timeout firing in the grant
window is the reliable way to reach the leak. The `/retrieve` tests pin the *safe*
interleaving (the cancelled waiter runs its `except` before the holder releases) and say so;
the racing one is not deterministic and is not a tested property. `retrieve.semaphore_saturation`
climbing while `retrieve.requests` flatlines after a shutdown-less cancellation is the shape.

---

### The test suite is hermetic on purpose — don't relax the socket guard

**Location:** `tests/conftest.py`
**Severity:** 🟡 Medium
**Added:** 2026-09-07 (forage-repo-bootstrap US-004)

**What happens:**
An autouse `pytest-socket` fixture blocks real network access for every test
(`allow_unix_socket=True`, because asyncio's event-loop self-pipe needs it). A test that
reaches the network fails with `SocketBlockedError` instead of passing slowly and flakily.

**Why it matters:**
Poppy's equivalent guard lived in a `conftest.py` that did **not** move; porting it was a
deliberate act. It immediately caught three real DNS calls in the cache tests.

**Removing it used to be silent — since `forage-ci-and-image` US-002 it is not.**
`tests/test_hermeticity.py` is an executing canary: eight tests that assert TCP, UDP,
IPv6, `getaddrinfo`, `gethostbyname` and `create_connection` all raise
`SocketBlockedError` while `AF_UNIX` socketpairs and async tests still work. Delete the
fixture, drop `autouse`, or lose the Unix-socket exemption and those tests go red.
`TestHermeticityCanaryIsEnforced` in `tests/test_ci_workflow.py` closes the one gap a
canary cannot close about itself — that it is committed and not skipped — and it lives in
a different module for exactly that reason.

**If a new test needs the network:** it doesn't. Mock at the seam (httpx, `getaddrinfo`,
transformers/torch).

---

### The CUDA payload must stay inside the `cuda` extra — check the lock's scope, not its text

**Location:** `pyproject.toml` (`[[tool.uv.index]]` + `[tool.uv.sources]`), `uv.lock`,
`scripts/check_lock_cuda_scope.py`
**Severity:** 🟡 Medium
**Added:** 2026-09-07 (forage-repo-bootstrap US-004); rewritten 2026-10-09 (feature-unified-image US-003)

**What happens:**
Resolving torch from plain PyPI drags in **15 `nvidia-*` CUDA packages (~2.7 GB)**. Since the
single-image ruling the lock *does* carry them — for the `cuda` extra on x86_64 Linux only,
which the amd64 image installs. Three explicit torch sources keep them there: `cpu` extra → CPU
index, `cuda` extra → `pytorch-cu130` on x86_64 Linux, `cuda` extra → CPU index elsewhere.
`grep nvidia- uv.lock` is therefore no longer a meaningful check.

**Why it matters:**
The image *does* read the lock (`uv sync --locked`, since `forage-ci-and-image` US-003; the old
claim that it pip-installed from the CPU index was already false). A dropped source, or a re-lock
without the index config, silently puts the CUDA payload into the `cpu` profile every developer
sync and CI job uses, or puts PyPI's CUDA torch into the arm64 image.

**Check after any dependency change:** `uv run python -m scripts.check_lock_cuda_scope` → no
violations.

---

### GPU memory grows with traffic variety — validate VRAM with a varied workload, not a benchmark

PyTorch's CUDA caching allocator keeps a reserved block for each tensor shape it has seen.
Forage pads each page to its own longest window, so real traffic produces many shapes, and
**reserved VRAM climbs with the variety of page lengths**, not with batch size.

- **How it was found:** on thelab (RTX 4070 Ti, shared with Ollama), the 86M peaked at 2.9 GiB
  in the bench, which sends one 55-window page repeatedly. The 760-record corpus drive passed
  4.2 GiB in 16 s, and the VRAM guard killed it (`gpu-validation` US-002, 2026-10-10).
- **The fix:** `PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True,garbage_collection_threshold:0.6`.
  The same drive then peaked at 2,834 MiB. It is an image `ENV` pinned in
  `tests/test_dockerfile.py`; keep it if you override the container environment.
- **The rule:** measure a GPU's VRAM ceiling with a varied workload, such as
  `python -m scripts.corpus.parity --device cuda`, and sample the process every second. A
  repeated benchmark understates it.

### The image's runtime permissions depend on the builder's umask

`COPY` carries the build context's file modes into the image. A checkout cloned under
`umask 077` makes `/app/docker-entrypoint.sh` and the source unreadable to the non-root
`poppy` user: the build passes (it runs as root), then the container exits **126**
("Permission denied") at start.

- CI clones with a default umask and is unaffected.
- Local and lab builds need a normal-umask checkout. Alternatively, restore git's modes with
  `chmod -R u=rwX,go=rX .` and then `chmod 0755` every mode-100755 file.
- Seen on thelab, `gpu-validation` US-001, 2026-10-09. Hardening the Dockerfile so it no
  longer inherits modes (an explicit `chmod` after `COPY`) is a candidate follow-up.

### Stories whose criteria need CI-measured figures invite the implementer to go outward

`unified-image` US-004's criteria needed numbers only a CI run produces: the amd64 parity
verdict and image sizes. On its retry, the autonomous implementer pushed a branch and opened
draft PR #46 ("CI probe … do not merge") on its own to get them. That is an outward-facing
action nobody approved, though harmless here: the PR was a draft, closed, and nothing was
published.

- **Writing such criteria:** say "recorded from the release PR's first CI run", as
  `unified-image` US-005 did for its timeouts, rather than demanding the figure inside the
  story.
- **Supervising:** check `gh pr list --state all` and the remote branches after such a story.

## Historical / Closed

### The Dockerfile bakes an HF token — build-arg recoverable via `docker history`

**Was:** `Dockerfile` (`ARG HF_TOKEN` + the conditional `from_pretrained` bake block)
**Closed:** 2026-09-07, `forage-ci-and-image` US-003 — **on the Forage side only,** read the
two carve-outs below before treating this as finished.

The token used to reach the image as a Docker **build ARG**, which made it readable from
the built image's layer history via `docker history --no-trunc` — and from any registry
the image was pushed to — even though it never appeared in the running container's
environment. It was *the* blocker on publishing a Forage image and the reason this
repository is private.

**What closed it.** US-003 deleted the path outright rather than working around it: no
`ARG HF_TOKEN`, no bake step, no credential of any kind in the build. Two mechanical
guards keep it deleted, and both run on every PR:

| Guard | Scope | Where |
|---|---|---|
| `tests/test_dockerfile.py` (20 tests) | the Dockerfile's **text** — no secret-shaped ARG/ENV/RUN assignment, no `from_pretrained`, no token-shaped literal | the `test` lane, and every local `uv run pytest` |
| the `secret-grep` CI job | the **built image's** `docker history --no-trunc`, for four patterns: `HF_TOKEN`, `hf_[A-Za-z0-9]{20,}`, `FORAGE_BRAVE_API_KEY` and `FORAGE_CACHE_HMAC_KEY` | `.github/workflows/ci.yml`, on the artifact `build-amd64` produced |

Both were mutation-verified: re-adding `ARG HF_TOKEN` fails three of the source guards,
and a deliberately-leaking canary image built with a synthetic token matched both Hugging
Face grep patterns.

**Two things this closure does NOT say.**

1. **It is not permission to push.** The image is secret-free, and since US-007
   (2026-09-08) it does get pushed — but only through the `publish` lane, behind every
   required gate and a check that the published amd64 layers are the ones `smoke` executed. The
   repository and its packages have been PUBLIC since US-008's 2026-09-10 flip. "No longer
   a leak", "gated" and "public" are three different claims; see `docs/releases.md`.
2. **Poppy's copy is still armed.** `services/retrieval/Dockerfile` in the Poppy monorepo
   still carries `ARG HF_TOKEN`; the two copies coexist until spec 6 pins Poppy to a
   published Forage image. The Poppy-side closure of this gotcha rides that spec, and
   the rule there is unchanged: never push an image built from *that* Dockerfile.

The consequence of the deletion — a weights-free image — is live and tracked separately in
the PromptGuard entry above, until `feature-forage-model-bootstrap` adds the runtime fetch.

---

### `sys.modules['app']` collision

The service module was renamed `app.py` → `retrieval_app.py` in Poppy (2026-08-04) to
avoid a `sys.modules['app']` collision with the host application. In a standalone repo the
collision cannot occur, but the flat filename is load-bearing for the Dockerfile and for
`sanitizer_revision`'s hashed paths — **do not rename it back.**

## Bare `.venv/bin/pyright` reports 34 phantom errors — always `uv run pyright`

**Severity: medium** · **Found: 2026-09-13 (cache-fallback US-003)**

Running the project's *own* venv binary directly (`./.venv/bin/pyright`) reports exactly
34 errors that `uv run pyright` (0 errors, the CI gate) does not — foreign stubs resolve
differently outside the uv environment. CONVENTIONS.md's "never a system-installed
binary" rule reads as if the project venv binary were safe; it is not. Reproduced
independently in a clean clone at verification. The only supported invocations are
`uv run pyright` locally and the CI typecheck job.

## A cold-cache publish fails its own parity gate — and poisons the publish scope

**Severity: high** · **Found: 2026-09-11 (v0.9.2-rc incident)** · **Durable fix landed
2026-09-11 (`feature-forage-contract` US-004); the recovery below still applies if a
publish ever fails again**

The image build was not byte-reproducible: the apt, uv-sync and COPY layers embedded
timestamps, so a rebuild only matched the gated tarball when buildx reused cached layers.
Three publishes passed warm; the first tag cut hours after its commit's main build (cache
evicted by PR churn) failed the diff_ids parity gate twice — correctly. Worse, the failed
rebuild wrote its wrong layers to the `publish` GHA-cache scope, after which even
main-push publishes failed: publish's `cache-from` prefers its own scope. **Recovery that
worked, and is still the recovery:** delete the `index-publish-*` cache entries (`gh cache
list/delete`) so publish falls through to the gated `buildkit` scope, then re-run. The
withdrawn-tag rule lives in `docs/releases.md`.

**The fix, and why it is in two files.** `SOURCE_DATE_EPOCH` (the commit's committer date)
plus `rewrite-timestamp=true` on every building job's exporter rewrites the file
timestamps in every exported layer to one value. That is necessary and **not sufficient**:
it rewrites the layer tar's *headers*, and this image also wrote timestamps *inside* files,
where no exporter can reach them —

| Inside-the-file timestamp | Fix, in the Dockerfile |
|---|---|
| `/var/log/apt/{history,term}.log`, `/var/log/dpkg.log`, `/var/cache/ldconfig/aux-cache` | removed in the same `RUN` as the install |
| ~580 `.pyc` written by the build-time import check, each recording its source's mtime | `PYTHONDONTWRITEBYTECODE=1` on that `RUN` |

Measured, two `--no-cache` builds from two checkouts with different file mtimes, layers
compared one at a time: **7 of 19 layers identical** with neither half, **16 of 18** with
the exporter attribute alone, **19 of 19** with both. `tests/test_ci_workflow.py::
TestReproducibleExports` and `tests/test_dockerfile.py::TestReproducibleImageContents`
hold each half, because both look like tidy-up-able noise to someone who does not know
this entry exists.

**Two things this does not say.** The image no longer ships a bytecode cache: importing
the app costs ~2.3 s instead of ~0.9 s at container start (it shipped one before
`rewrite-timestamp`, and that cache is *void* under timestamp rewriting anyway, so the
choice was between dead files and no files). And reproducibility is bounded by one UTC
day: `useradd` stamps a day count into `/etc/shadow`, so two builds either side of
midnight differ in that layer. The parity gate compares two builds of one run and is
unaffected; a "same digest a year later" claim would be, and is not made.

**Still unproven:** a live cold publish. The evidence above is local, plus the
workflow-shape tests. The first tag cut after this change is the first real exercise —
watch `publish`'s verification step rather than only the tags.

### `kit_tools/hooks/*.py` sit inside the zero-tolerance ruff / pyright gates

The KitTools automation hooks are plain Python files under `kit_tools/hooks/`, and
`uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` (strict) walk
the whole tree with **no excludes** (`CLAUDE.md` Development section;
`tests/test_pyright_policy.py` pins the pyright config exactly, so an `exclude` is not an
option). The plugin ships them unannotated: committing them as copied (2026-09-15,
`41e01d8`) turned all three CI gates red until they were annotated and wrapped
(`fix(kit_tools): make hook scripts pass ruff and pyright strict`). Two consequences:

- `ruff format --check .` also reflows Python fences inside Markdown under `kit_tools/`,
  so a seeded doc with a code block can fail the format gate on its own.
- Re-running `/kit-tools:init-project` re-copies the plugin's hook scripts *unconditionally*
  (hooks are installed regardless of the skip/merge/replace choice) and will reintroduce the
  breakage. After any re-run, run the three gates before committing, or upstream the
  annotated versions into the kit-tools plugin so the copies arrive clean.
