<!-- Template Version: 2.1.0 -->
---
epic: forage-web-fidelity
status: completed
vision_ref: "T2.2 — Forage hardening (fetch and search fidelity, honest outcomes)"
created: 2026-11-30
updated: 2026-11-30
---

# Epic: Web Fidelity — Read Pages as a Browser Does, Report Fetches Honestly

> Planned 2026-11-30 with `/kit-tools:plan-epic`. The gaps came from comparing Forage with
> [Belluxx/sharp-search](https://github.com/Belluxx/sharp-search) (MIT, read in full at `ba28252`),
> a similar SearXNG-plus-fetch service, and were each confirmed against Forage's own code before
> planning. Validate with `/kit-tools:validate-epic` before executing.

## Goal

Forage currently gets six things wrong about the web. Each one either serves the wrong text,
hides a failed fetch, or lets a caller steer the search chain:

1. **`/search` passes SearXNG query syntax through.** SearXNG parses *every* whitespace token
   (`searx/query.py`, `RawTextQuery._parse_query`), not just leading ones:
   - `<1` forces a one-second engine timeout. The resulting empty, unresponsive answer is a
     failure under `search-fallback` US-002, so the chain moves on to paid Brave.
   - `!!x` (an external bang) makes SearXNG answer 302. Validation measured this on the
     pinned image; a bare `!!` does not redirect under `format=json`. The 302 becomes a
     `hard_error` that also moves the chain on.
   - `!engine` selects any engine the image loads. That is about 84 upstream defaults,
     including `ahmia` (a Tor search engine), not only the engines settings.yml names.

   A caller can therefore spend the operator's paid quota by choosing their words.
2. **Fetched HTML is always decoded as UTF-8**, at two sites: `orchestrator.py:650` and the
   worker child at `html_subprocess.py:214`. Pages in Windows-1252, Shift-JIS, GBK or UTF-16
   reach stage 2 and PromptGuard garbled. For UTF-16, both scanners see nothing.
3. **The visibility pass drops React streamed content.** React/Next.js streaming SSR sends
   late-arriving content inside `<div hidden id="S:…">` and moves it into place with
   `$RC(…)`/`$RS(…)` script calls. `_is_non_overridable_hidden` prunes it, so `main_content`
   loses content a person sees. **Split out of this epic on 2026-11-30** into the
   prototype-first `feature-react-stream-placement.md` (on hold), after three validation rounds
   each found new criticals in the DOM surgery.
4. **The upstream HTTP status is ignored.** `FetchResult.status_code` is never read outside
   `stage5`. A 403 bot check, a 404 or a 503 is extracted and served as ordinary content, and is
   cached when it scans clean.
5. **Bot-check pages are not identified.** A challenge page looks like a short page. Cloudflare,
   AWS WAF, Akamai and Anubis mark theirs with exact headers or markers, and Forage reads none
   of them.
6. **The redirect bound is off by one.** `max_redirects=5` follows 4 redirects, and
   `max_redirects=0` returns an empty body with status 0.

This epic fixes five of the six; item 3 is deferred to its own spec. It then adds an operator scorecard that measures, against a running
Forage, how often retrieval actually returns the page. That gives a baseline to decide on the
one deferred lever (TLS fingerprint impersonation) with numbers rather than guesses.

The response contract gains two fields on `/retrieve` (`upstream_status`, `challenge_signals`):
**contract 1.6.0 → 1.7.0, MINOR**. Several hashed sources move, so `sanitizer_revision` rotates
more than once. Every rotation is measured and recorded the usual way.

## Decomposition

| Seq | Feature Spec | Status | Dependencies |
|-----|-------------|--------|--------------|
| 1 | [feature-search-query-guard.md](feature-search-query-guard.md) | Planned | None |
| 2 | [feature-extraction-fidelity.md](feature-extraction-fidelity.md) | Planned | None |
| 3 | [feature-fetch-outcome.md](feature-fetch-outcome.md) | Planned | extraction-fidelity |
| 4 | [feature-retrieval-scorecard.md](feature-retrieval-scorecard.md) | Planned | fetch-outcome |

- **search-query-guard** (3 stories) — neutralise SearXNG modifier tokens, list only the engines
  Forage uses, and make a SearXNG redirect stop the chain instead of handing off to paid.
- **extraction-fidelity** (1 story) — charset decoding from a closed WHATWG-derived label
  table at one shared site, identical on the in-process and worker paths.
- **fetch-outcome** (5 stories) — the exact redirect bound, a precise challenge detector
  (exact headers and challenge-only markers; the sparse heuristic is deferred), the upstream
  status and signals on the wire (contract 1.7.0), no caching of non-2xx or flagged responses
  plus two counters, and docs with the consumer handoff. It depends on extraction-fidelity
  because both edit the orchestrator's HTML path in hashed files.
- **retrieval-scorecard** (5 stories) — an operator-run runner and classifier for `/retrieve`
  success, the curated site list with its validating loader, a per-engine SearXNG URL probe
  (settling the Brave relative-URL question), the decision record for deferred and declined
  ideas, and a `[HUMAN]` baseline run.

## Completion Criteria

- [x] All four feature specs completed and archived
- [x] A `/search` query containing `<1`, `!!`, `!!w` or `!ahmia` reaches SearXNG with no token any
      SearXNG parser treats as control syntax. A SearXNG redirect never reaches a later
      provider. The companion loads exactly Forage's four engines. Pinned by tests and the
      blocking smoke check.
- [x] A Windows-1252, a Shift-JIS and a UTF-16 (BOM) page each produce byte-identical
      `main_content` on the in-process and worker paths, and contain the expected non-ASCII text
- [x] `/retrieve` of a 403 page returns 200 with `upstream_status: 403`, and is never cached.
      A fixture Cloudflare challenge returns `["challenge_header", "challenge_marker"]`.
- [x] Contract `1.7.0` frozen: `contract/openapi.yaml` and its anchor regenerated, a new golden
      added (the seven older ones untouched), the GOVERNANCE classification recorded, a Poppy consumer
      note written
- [x] Both corpus cassettes byte-unchanged and `tests/corpus/baseline.json` unchanged, or every
      moved entry explained in the spec's Implementation Notes
- [ ] The scorecard baseline is recorded (counts only, no captured page text) and the Brave
      SearXNG engine decision is made from it — **partly met** (checked 2026-12-23): the baseline
      is recorded, but no Brave sample existed, so the engine decision was deferred rather than
      made from it, on the agent's recommendation (`docs/scorecard.md`). Criteria above were
      ticked on 2026-12-23 after checking the merged tests, golden and corpus diff of PR #55

## Notes

- **Ruled out:** a JavaScript challenge solver (running untrusted page scripts adds an attack
  surface Forage exists to avoid), the Slack/iMessage User-Agent fallback, and an MCP adapter
  inside Forage (an adapter is a consumer and lives outside this repo, invariant 1's spirit).
- **Deferred, decided after the scorecard baseline:** the sparse-page challenge heuristic
  (validation measured it flagging an ordinary short blog post), and TLS fingerprint
  impersonation (`curl_cffi`). If pursued it becomes its own epic: it replaces the fetcher, adds a native
  dependency and moves Forage toward evading detection, which is the owner's policy call.
- **Declined:** SearXNG answers/infoboxes, a per-start SearXNG secret, and offset paging.
  Reasons are in `feature-retrieval-scorecard` US-004, which records all of the above in
  `kit_tools/arch/DECISIONS.md`.
- **Test counts:** each story adds its `test_mapping` entries. The collected-count literals in
  `kit_tools/testing/TESTING_GUIDE.md` and `CLAUDE.md` are reconciled once at epic close, not per
  story, so the four specs never collide on one number.
- **Contract version:** 1.6.0 is unpublished. The default is a separate 1.7.0, because 1.6.0's
  golden and consumer note were finalised at PR #52. `fetch-outcome` US-003 checks GOVERNANCE
  first and stops if 1.6.0 is still marked open.
- **Split out (2026-11-30, owner ruling):** React streamed-content placement now lives in
  `feature-react-stream-placement.md` (on hold, `session_ready: false`, outside this epic), with
  all of round 3's blocking findings listed as its Open Questions.
- **Validation round 1 (2026-11-30):** 24 reviewers found 7 criticals (4 distinct defects) and
  108 warnings; all are folded into the specs. See each spec's Scope Adjustments.
- **Release:** `main` already carries unreleased contract 1.6.0 and the config overlay. This
  epic lands 1.7.0 on top. Cutting `v1.5.0` remains the owner's call, and is not a story here.
- **Coexistence:** none of these fixes is replayed to Poppy. Poppy runs the published image
  (pinned 2026-10-13), so each rotation note says "Not replayed to Poppy", as the last twenty
  have.
- The reference clone was used only for reading. No code is copied. Any adapted idea is
  re-implemented to Forage's patterns, and the scorecard's site list credits its source in its
  `_source` key (MIT).
