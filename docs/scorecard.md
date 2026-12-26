# Retrieval scorecard: baseline

How often does `/retrieve` return real page content from sites behind a bot-detection vendor?
This page records the baseline that later changes are measured against, including any TLS
impersonation work. It holds **counts only**: no page text and no per-URL results. The per-URL
JSON stays on the operator's machine.

The tools are `scripts/retrieval_scorecard.py` (one `POST /retrieve` per URL in
`scripts/data/scorecard_sites.json`, six closed outcome tokens) and `scripts/searxng_url_probe.py`
(per-engine result counts through the SearXNG companion). Both are operator scripts outside CI;
`kit_tools/specs/feature-retrieval-scorecard.md` defines the outcome order and the rules for the
site list.

## Run record (2026-12-01)

| Field | Value |
|---|---|
| Date | 2026-12-01, 04:34–04:38 UTC (pass 2, the recorded run) |
| Host | the owner's lab host, **residential** IP (cable ISP), 48 cores, CPU inference |
| Image | built from `epic/forage-web-fidelity` at `9cb153d`, local image `sha256:a830dabdc1311ecc6afd79bab5edc7131ad126540afe5727f7aa3ac5a9dbf0d8` (not published) |
| SearXNG | built from the same commit's `searxng/` (`keep_only` engine list) |
| Health snapshot | `status: healthy`, `degraded_reasons: []`, `promptguard_loaded: true`, 86M on cpu, `cache_backend: memory` |
| Contract | `1.7.0` |
| Config | shipped `config.yaml`, no overlay; `cache_ttl_hours: 0`, `extract_mode: full`, one worker, 2 s interval |

Sites judge the IP as much as the client, so a datacentre host would score differently. Compare
like with like.

## Results

### Per vendor (pass 2)

| Vendor | N | content | quarantined | flagged | refused | silent_miss | error |
|---|---|---|---|---|---|---|---|
| Cloudflare | 8 | 4 (50%) | 0 | 4 (50%) | 0 | 0 | 0 |
| Akamai | 8 | 3 (38%) | 0 | 0 | 3 (38%) | 1 (12%) | 1 (12%) |
| DataDome | 7 | 2 (29%) | 0 | 0 | 3 (43%) | 2 (29%) | 0 |
| PerimeterX | 7 | 2 (29%) | 0 | 1 (14%) | 4 (57%) | 0 | 0 |
| Kasada | 6 | 1 (17%) | 0 | 0 | 3 (50%) | 2 (33%) | 0 |
| AWS WAF | 6 | 2 (33%) | 0 | 2 (33%) | 1 (17%) | 1 (17%) | 0 |
| Imperva | 6 | 4 (67%) | 0 | 1 (17%) | 1 (17%) | 0 | 0 |
| **Total** | **48** | **18 (38%)** | **0** | **8 (17%)** | **15 (31%)** | **6 (12%)** | **1 (2%)** |

Vendor attribution is best-effort (sites change vendors), so the per-vendor rows are indicative and
the total is the headline. The one error is `http_422:fetch_timeout`.

### Control group (not in the total)

| Group | N | content | other |
|---|---|---|---|
| Control | 4 | 4 (100%) | 0 |

### Outcome shape

| Outcome | N | median `body_chars` | range |
|---|---|---|---|
| content | 18 | 1,162 | 125–3,748 |
| flagged | 8 | 41 | 0–143 |
| refused | 15 | 43 | 0–1,091 |
| silent_miss | 6 | 13 | 6–461 |

- Upstream status across `flagged` and `refused`: 403 × 17, 429 × 3, 202 × 3.
- Flagged signals: `challenge_header` with `challenge_marker` × 4, `challenge_header` alone × 4.
- 12 of 15 `refused` bodies are under 200 characters.

### Per engine (SearXNG URL probe, pass 2)

20 fixed queries, the first results page each. 9 of the 20 queries returned no results at all.

| Engine | Results seen | Unusable by the parse rule | Status |
|---|---|---|---|
| duckduckgo | 0 | n/a | upstream CAPTCHA on every query |
| brave | 0 | n/a | upstream `too many requests` on every query |
| startpage | 110 | 0 (0.0%) | answered (after a container restart; pass 1 got CAPTCHAs) |
| mojeek | 0 | n/a | upstream `access denied` on every query |

The refusals came from the upstream engines, which judge the source IP. They began with the scratch
companion's first query, so the probe's 20 queries did not trigger them. This is **not** only a
cold-instance effect: later the same day, production counters showed the host's long-running
SearXNG returning nothing as well, with every Poppy search falling back to Forage's paid Brave
provider (`requests 1, fallback_fired 1, paid_calls 1`; see `kit_tools/docs/GOTCHAS.md`, "SearXNG's
upstream engines refuse the lab host's IP"). The upstream engines refuse this host's IP. Nothing in
this epic changes how SearXNG queries its engines, and the engine that answered (startpage) did so
through the new `keep_only` config with every URL usable.

> Corrected 2026-12-23: an earlier version of this paragraph said the long-running SearXNG
> "showed no comparable degradation in day-to-day use". The production counters above contradict
> that, and they were already known when the paragraph was written.

**Rerun (later the same day).** A second fresh companion built from this commit was refused by all
four engines on all 20 queries, and so was one built from `main`'s `searxng/` and probed side by
side. The block therefore does not come from this epic's `settings.yml` change; it is how the
upstream engines treat a fresh instance from this IP.

## Hand check of silent misses

Pass 1 had 20 silent misses: 19 in the vendor groups and 1 control. Each was hand-checked against
Forage's served `body` and the raw HTML:

- **14 were stale phrases.** The seed phrases were navigation words (`Sign`, `Search`, `Contact`,
  `Shop`), which extraction correctly strips from `body`. For the control, the `<h1>` is served
  as `title`, not `body`. Each phrase was replaced with a short generic word from the site's own
  body (its purpose, not campaign copy). Pass 2 confirmed all 14 as `content`.
- **6 are real misses**, kept in the list because they measure Forage, not the phrase:
  - an **undetected challenge page** (Kasada group): a 1.9 KB 200 whose title names a challenge,
    which no `challenge_signals` marker matched. This is input for the marker list and the sparse
    heuristic.
  - a **tiny JS gate** (DataDome group): a 1.5 KB 200 whose body is the brand name alone.
  - a **client-rendered shell** served three times: one site appears under two hostnames in two
    vendor groups (Kasada and AWS WAF), each with a body of the brand name alone. The other is a
    page whose body is loading placeholders.
  - a **variable page** (DataDome group): between requests it serves either real content or a
    thin shell, so it may flip between `content` and `silent_miss` across runs.

The duplicate site under two hostnames double-counts one shell. Fix the site list at the next
refresh.

## Brave SearXNG engine decision

**Deferred (2026-12-01); `brave` stays in the SearXNG engine list.** This was the implementing
agent's recommendation, which the owner did not rule on; an earlier version of this section
recorded it as an owner decision (corrected 2026-12-23). The rule is
to remove `brave` if its unusable share exceeds an owner-set threshold. No run on this host
produced a Brave sample: 0 results in 20 queries, rate-limited upstream on every one, in both
passes and the rerun. So no share was measured and no threshold was set. Revisit when SearXNG
reaches its engines from this host (for example through the planned VPN egress epic). Production
search now goes to Forage's paid Brave provider first (Poppy's chain is `brave,searxng`), so this
engine choice does not affect what Poppy serves today. This is the SearXNG engine, not Forage's
paid Brave provider.

## Inputs for the deferred decisions

- **TLS impersonation: decided.** Built and on by default in
  [`epic-forage-tls-impersonation`](../kit_tools/specs/epic-forage-tls-impersonation.md); see
  [`impersonation.md`](impersonation.md). Its evidence is the experiment below.
- **Sparse-page heuristic.** Five of the six real misses have bodies of 6–161 characters
  (`content` has a minimum of 125, so a pure size bar would misfire). The undetected challenge page
  is a marker gap, not a size signal.
- **Search.** The per-engine numbers above are a transient snapshot. Re-run the probe on a warm,
  long-running instance before using them for the Brave decision.

## Experiment: TLS impersonation (2026-12-01, 19:31–19:46 UTC)

A throwaway build swapped only `fetch_url`'s transport for `curl_cffi` 0.11.4 with
`impersonate="chrome"`. That profile supplies the TLS/HTTP2 fingerprint, headers and User-Agent;
the configured UA pool is ignored, since a mismatched UA is itself a signal. SSRF validation and
DNS pinning were kept (every hop validated, connection pinned with `CURLOPT_RESOLVE`), and a
loopback URL still returned `private_ip`. Same host, same weights, same site list, run back to
back with the stock image so both see the same IP state. Nothing from the prototype is committed.

| Arm | content | flagged | refused | silent_miss | error |
|---|---|---|---|---|---|
| Stock (`httpx`) | 16 (33%) | 8 (17%) | 15 (31%) | 8 (17%) | 1 |
| `curl_cffi` chrome | 25 (52%) | 3 (6%) | 8 (17%) | 12 (25%) | 0 |

Controls were 4/4 on both arms. Per URL: **no URL got worse.** 9 moved to `content` from
flagged, refused, error or silent_miss, and 6 moved from refused/flagged to `silent_miss`.

Hand check of the `curl_cffi` silent misses:

- Six are real pages whose phrases had never been checked: those URLs had only ever been refused,
  so pass 1's phrase review never saw them. The phrases were fixed after this run.
- One is a challenge page served as 202 with no challenge header and wording no marker matches.
  The stock client got a flagged result from the same site, so impersonation trades a detected
  challenge for an undetected one there. This is a second marker gap.
- The rest are the known shells and gates from the baseline.
- One `content` result is footer navigation only. The phrase matched a nav word, so the true
  content count is one lower.

**Counting real pages by hand:** about 17 of 48 (35%) on the stock client against about 30 of 48
(62%) with impersonation. Refusals by status halved (15 to 8) and header-detected challenges fell
from 8 to 3. That is a single run on a residential IP, so treat the size of the gain as
indicative. Its direction is consistent across every vendor group.

## A/B on the shipped build (2026-12-26, 06:08–06:15 UTC)

The rerun of the 12-01 experiment on the build this epic ships (`epic/forage-tls-impersonation`
US-007), instead of the throwaway 0.11.4 prototype.

| Field | Value |
|---|---|
| Date | 2026-12-26, arm 1 06:08–06:11 UTC, arm 2 06:11–06:15 UTC, back to back |
| Host | the owner's lab host, **residential** IP (cable ISP), 48 cores, CPU inference: same egress class as 2026-12-01 |
| Image | one image built from `epic/forage-tls-impersonation` at `4350219`, local `sha256:8e8293b5aaae64a2a8baf9c7fb802c7173142140548260d8b6d3bc1fc6a915c4` (not published) |
| Arms | `FORAGE_FETCH_TRANSPORT=httpx`, then the shipped default (`impersonate`, curl_cffi 0.17, per-hop cookies) |
| Health snapshot | both arms `status: healthy`, `degraded_reasons: []`, `promptguard_loaded: true`, 86M on cpu, `cache_backend: memory` |
| Contract | `1.8.0` |
| Config | shipped `config.yaml`, no overlay; `HF_HUB_OFFLINE=1` over a verified cache, 1.5 GB memory limit per arm |

| Arm | content | flagged | refused | silent_miss | error |
|---|---|---|---|---|---|
| `httpx` | 18 (38%) | 8 (17%) | 14 (29%) | 7 (15%) | 1 |
| `impersonate` (default) | 30 (62%) | 3 (6%) | 7 (15%) | 8 (17%) | 0 |

Controls were 4/4 on both arms. **Per URL:**

- 33 URLs had the same outcome on both arms.
- 12 moved to `content`: 6 from refused, 5 from flagged and 1 from error.
- 2 moved to `silent_miss`, 1 from refused and 1 from flagged. Both are real pages (see below).
- 1 moved from `silent_miss` to `flagged`. Under `httpx` that site returned an empty 200; under
  `impersonate` it returned an AWS WAF 202 that the challenge header caught.
- No URL went from `content` to anything else.

Hand check of the 8 `impersonate` silent misses:

- Two are real pages with stale phrases. One site now serves French, and the other's landing page
  no longer carries its word. Both phrases were fixed after this run.
- One is a real page showing a temporary notice (a weekly closure), so its phrase was absent
  tonight. Left unchanged.
- Four are the JavaScript shells known from the baseline (three return only the site name, one
  only loading placeholders).
- One is a challenge interstitial served as 200 with no challenge header and wording no marker
  matches. The `httpx` arm got the same page, so it is a marker gap, not an impersonation effect.

The `content` results were checked too:

- One is a JavaScript-required gate whose "reload the homepage" link matched its phrase. That
  phrase was changed after this run.
- Seven returned only navigation text on recheck (skip links, sign-in links, store pickers).

No redirect in the checked URLs depended on cookies: the two redirects seen were single-hop
host canonicalisations.

**Counting real pages by hand:** about 16 of 48 (33%) on `httpx` against about 25 of 48 (52%) on
`impersonate`. That count drops navigation-only pages from `content` and adds real pages from
`silent_miss`. It is stricter than the 12-01 hand count, which only removed one footer-only
result, so compare the raw rows across the two dates. Refusals by status halved (14 to 7) and
flagged results fell from 8 to 3. This is a single run on a residential IP, so treat the size of
the gain as indicative. Its direction matches 12-01: the raw `content` gain is 12 here against 9
on the prototype, and no URL got worse.

The [soak](impersonation.md#soak-baseline) ran on the same host and image: 20,000 fetches, slope
0.000 KiB per 1000.

## Re-running

On a host with Docker:

1. Build the service image and `searxng/` from the commit under test, and run them on loopback
   ports with real weights (`HF_HUB_OFFLINE=1` over a verified model cache is enough).
2. Run `uv run python -m scripts.retrieval_scorecard --base-url … --sites
   scripts/data/scorecard_sites.json --json <scratch path> --image-digest <id>`, then
   `uv run python -m scripts.searxng_url_probe --searxng-url …`.
3. Hand-check every `silent_miss` before recording, as above.
4. Record counts here and keep the JSON out of the repo. Clean up the host's scratch images and
   volumes.
