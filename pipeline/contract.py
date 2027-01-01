"""Wire contract constants for the retrieval sidecar.

Every literal that crosses the sidecar's HTTP boundary — degraded reasons,
withheld-result reasons, quarantine diagnostics, PromptGuard examination
states, the error-code vocabulary, the metrics overflow bucket, and the
contract version itself — is
defined exactly once here. ``retrieval_app.py``, ``orchestrator.py``,
``stage3_promptguard.py``, ``stage4_structuring.py``, and the sidecar tests
import from this module rather than restating the strings.

This module lives under ``pipeline/`` (not the sidecar root) so that
``derive_sanitizer_revision`` (``pipeline/sanitizer_revision.py``) hashes it
as part of the mechanically-derived revision: a change to a diagnostic label
or ``PromptGuardState`` must invalidate cached extractions that were sanitized
under the old contract.
"""

from __future__ import annotations

from typing import Literal, get_args

CONTRACT_VERSION = "1.11.0"
"""The retrieval sidecar's wire-shape version, carried on ``/health``.

Bump MAJOR when a field is removed/renamed or its semantics change; bump
MINOR when fields are only added.

* ``1.0.0`` — the frozen Epic 1 surface.
* ``1.1.0`` — ``/health`` gained ``cache_backend`` (``"valkey"`` | ``"memory"``),
  an additive field naming the storage the content cache selected at start
  (``feature-forage-cache-fallback`` US-003). Nothing was removed and no field
  changed meaning, so a consumer comparing MAJOR keeps working untouched.
* ``1.2.0`` — ``/search``'s ``SearchResult`` gained ``content_kind``
  (``"snippet"`` | ``"chunk"``, defaulted), ``date`` (a strict
  ``YYYY-MM-DD`` calendar date or ``None``, defaulted) and ``domain`` (the
  lower-cased hostname of ``url``, required); ``SearchResponse`` gained
  ``provider_used`` (required — the serving provider's name),
  ``fallback_fired`` (defaulted) and ``provider_errors`` (defaulted);
  ``SearchRequest`` gained ``providers`` and ``allow_paid_fallback`` (both
  defaulted — a restrict-only per-request policy over the configured
  chain); ``HealthResponse`` gained ``search_providers`` (the resolved
  chain's names, in traversal order) and its ``capabilities`` description
  now names ``brave_api_key`` alongside ``search_sanitization``; and
  ``search_unavailable`` joined the ``/search`` 422 vocabulary, naming an
  exhausted provider chain — a new enum *member*, MINOR under
  ``contract/GOVERNANCE.md`` ruling (b) and carrying that ruling's
  announcement obligation. ``/metrics``'s ``search`` section gained three
  counters — ``fallback_fired``, ``paid_calls`` and
  ``policy_unknown_provider`` — pinned against the handler by
  ``tests/test_contract_metrics.py`` rather than by the golden fixture.
  Two ``/search`` refusal ``reason`` *texts* also narrowed in
  ``search-provider-abstraction`` US-002 and ride this bump:
  ``searxng_error`` now reads ``SearXNG returned HTTP error (http_<status>)``
  and ``searxng_unavailable`` now reads ``SearXNG not reachable at
  <scheme://host:port>: <detail>`` — no exception text, no userinfo — neither
  changing a code, a status, or the body shape. Every addition above is
  additive — a new field, a new enum member, or a new counter — so a
  consumer comparing MAJOR keeps working untouched; nothing was removed and
  no field changed meaning. The ``/search``/``/retrieve`` boundary text
  written into both routes' descriptions and the
  ``SearchRequest``/``RetrieveRequest`` model docstrings
  (``search-policy-and-health`` US-003): the description edits landed inside
  the same unreleased window and are subsumed by this MINOR.
* ``1.3.0`` — ``SearchResponse.omitted_by_reason`` gains ``blocked_url``
  (``OMIT_BLOCKED_URL``) for the search-time URL audit and domain policy.
  ``SearchResult.engine`` is NFC-normalised, stripped of C0/C1 controls,
  whitespace-collapsed and truncated to 64 characters; non-string or empty
  values become ``None``. It remains outside structural and PromptGuard
  scanning (GOVERNANCE ruling (e)). ``title`` and ``snippet`` are truncated
  after Stage 1 extraction, not before: padded and markup-dense inputs can
  serve different byte counts, and payload-shaped escaped markup is blocked
  as ``structural_blocked`` rather than served stripped. Both newline-preserving
  and whitespace-collapsed text forms are scanned. ``SearchResult.domain`` is
  the canonicalised ASCII host (UTS-46 punycode for internationalised names);
  ``url`` retains the provider's spelling. On ``/retrieve`` and ``/extract``,
  IPv6 literals embedding private IPv4 (6to4, Teredo, NAT64 and IPv4-compatible)
  and names under ``.localhost`` are refused ``private_ip`` rather than
  fetched (expedited MINOR without a compatibility window, ruling (f)).
  ``Pipeline422ErrorResponse.error`` gains ``busy`` and ``extraction_failed``
  (ruling (b)): both arrive only on ``/retrieve``, though the shared model
  also widens ``/search``'s enum. Admission refusal is 422 ``busy`` /
  ``admission_queue_full``, not ``/extract``'s 429; queue depth and reserved
  bytes are bounded by ``retrieve.admission_queue_depth`` and
  ``retrieve.max_queued_fetch_bytes``, with ``retrieve.fetch_concurrency``
  fixed at one. Fetched PDFs run in ``/extract``'s rlimited worker; failures
  formerly answered 500 now use ``extraction_failed`` with ``pdf_encrypted``,
  ``pdf_no_text``, ``pdf_extraction_error`` or ``pdf_spool_error`` reasons.
  A PDF over ``extraction.max_promptguard_chunks`` is ``content_too_large`` /
  ``promptguard_budget``. That reason also refuses pages over the opt-in
  ``retrieve.max_promptguard_chunks`` budget: ``0`` preserves the unbounded
  default for this minor release, ``retrieve_budget_unset`` warns of the next
  MINOR's default 256, and ``0`` remains an opt-out afterwards (ruling (g)).
  ``RetrievedContent.effective_promptguard_fail_closed``,
  ``RetrievedContent.effective_promptguard_threshold``,
  ``SearchResponse.effective_promptguard_fail_closed`` and
  ``SearchResponse.effective_promptguard_threshold`` are defaulted fields
  stamped on every 200, including cache hits. They report policy, not scanning;
  the operator floor bounds fail-closed on both fetch routes and the ceiling
  bounds both thresholds, without overriding trusted-tier classification skip
  or VERIFIED unavailable fail-open. ``/extract`` remains fail-closed and
  carries neither field. ``SearchRequest.promptguard_threshold`` is optional;
  both it and ``RetrieveRequest.promptguard_threshold`` accept null or omission
  for the validated configured default (shipped 0.85), before the operator
  ceiling (ruling (i)). Route/model boundary descriptions name the shared
  threshold, fail-closed and blocked-domain policy. Threshold descriptions
  apply to the max-score rule only: the opt-in server-side contiguity rule
  can block independently and ships disabled.
  The three ``RetrieveRequest`` domain-list descriptions specify directional
  matching: multi-label denylists cover subdomains, while bare allowlist
  entries match exactly and a leading dot opts into apex and subdomains.
  IP literals and single-label denylists match exactly. Leading-dot
  ``trusted_domains`` skips classification across the suffix;
  ``verified_domains`` degrades open when unavailable, even under the floor
  or a classification wait timeout; neither should name a multi-tenant apex.
  Canonical private-name rejection precedes caller denylists: a host matching
  both becomes ``private_ip`` rather than ``blocked_domain`` (ruling (h)).
  Optional ``SearchRequest.blocked_domains`` merges after the operator's
  ``seed_blocklist``; either omits matching results as ``blocked_url`` before
  content scanning without paid fallback. An over-budget denylist is refused
  whole with ``policy_domain_list_too_large``: ``content_too_large`` on
  ``/retrieve``, ``search_unavailable`` on ``/search``, non-retryable policy
  refusals. Allowlists instead drop their over-budget remainder.
  ``SearchResult.suspicious``'s corrected description includes unscanned
  results: on ``promptguard_unavailable: true``, consumers treat suspicious
  results as unscanned, not scanned-and-flagged. A single response can mix
  scanned and unscanned results because classification wait is one budget
  per request. ``SearchRequest.providers`` documents the paid-prefix rule
  and ``provider_used`` diagnosis: later-paid-only selection on an all-paid
  chain yields ``search_unavailable`` / ``policy_excluded_all_providers``.
  With one registered paid backend and duplicate collapse this changed
  outcome is not production-reachable (ruling (k), on (a2)'s basis);
  ``search.policy_unknown_provider`` counting is unchanged.
  ``HealthResponse.degraded_reasons`` gains ``cache_unauthenticated`` for
  unsigned Valkey; ``capabilities`` gains ``cache_hmac_key`` when Valkey
  signing is enabled at boot, independent of connectivity and absent in
  memory mode. ``HealthResponse.promptguard_model`` reports the configured
  model id whether loaded or not; ``promptguard_loaded`` still reports serving
  state. Both healthcheck descriptions now call the shipped Compose
  ``curl -fsS -o /dev/null`` probe status-only liveness, not body health;
  Docker-healthy does not imply loaded weights and Compose does not restart
  on an unhealthy probe.
  ``/metrics`` adds ``retrieve.classification_wait_timeouts``,
  ``search.classification_wait_timeouts``, ``retrieve.semaphore_saturation``,
  ``retrieve.busy_rejections``, ``retrieve.policy_invalid_domain_entry``,
  ``retrieve.policy_suffix_trusted_skip``, ``search.policy_invalid_domain_entry``
  and ``search.policy_suffix_trusted_skip`` (the last stays zero on standard-tier
  search). Domain counters report invalid/over-budget allowlist drops and
  wildcard trusted/verified resolutions. ``cache.corrupt_entries`` counts
  stored JSON/schema failures treated as misses rather than 500s; parse
  success is not authenticity. ``cache.integrity_rejects`` counts rejected
  signatures, envelopes, byte bounds and Valkey types before parsing.
  ``cache.storage_oversize_skips`` now counts Forage's write-side byte-bound
  refusals on both backends, not just memory (same meaning, wider producers,
  ruling (j)). ``search.provider_compressed_body`` and
  ``search.provider_timeouts`` count bounded upstream interactions; on a
  configured ``[searxng]``-only chain, ``searxng_unavailable`` reasons may
  end in ``unsupported_encoding``. Brave details stay internal, with only
  failure class wire-visible. ``search.promptguard_latency_target_exceeded``
  counts requests over the configurable target once per request;
  ``search.sanitization_latency_max_ms`` is the process-lifetime high-water
  mark of the whole result loop (structural scan, PromptGuard and semaphore
  wait), not a single wait. ``retrieve.promptguard_contiguity_detections``,
  ``search.promptguard_contiguity_detections`` and
  ``extraction.promptguard_contiguity_detections`` count contiguity blocks,
  including both-rule verdicts. These metrics are pinned by
  ``tests/test_contract_metrics.py``, not the schema golden.
  The request-validation 422 body no longer echoes the request:
  ``loc``, ``msg``, ``type`` per entry, at most ``_MAX_VALIDATION_ERRORS``
  (100) entries, and for this contract version ``input``, ``ctx`` and ``url``
  present with the fixed value ``"[redacted]"`` — an expedited MINOR under
  Example 6 step 1: the shipped description documented pydantic's extra keys;
  consumers reading ``detail[].input`` must stop — the three keys are dropped
  at the next MINOR (GOVERNANCE ruling (l)).
  Every addition above is additive except the request-validation 422 trim
  (ruling (l)); a consumer comparing MAJOR keeps working untouched.
* ``1.4.0`` — ``extraction_failed`` on ``/retrieve`` gains the reason
  ``html_extraction_error``: a fetched HTML body above
  ``retrieve.html_worker_threshold_bytes`` is parsed in the rlimited worker,
  and one the worker cannot turn into a result (deadline, CPU or address-space
  kill, oversized or forged frame, spawn failure) is refused 422 where it was
  previously parsed in-process. The causes are deliberately indistinguishable.
  A spool fault on this path reuses ``pdf_spool_error``. This is a served-outcome
  change for large pages, not a new enum member: the ``Pipeline422ErrorResponse``
  ``error`` description names the reason. ``/metrics`` adds
  ``retrieve.html_worker_spawns`` (large bodies handed to the worker) and
  ``retrieve.html_worker_refusals`` (the worker's refusals, a spool fault
  excluded). Both are pinned by ``tests/test_contract_metrics.py``, not the
  schema golden. ``retrieve.promptguard_budget_refusals`` counts ``/retrieve``
  requests refused 422 ``content_too_large`` / ``promptguard_budget``; it is
  pinned the same way. ``retrieve.max_promptguard_chunks`` now defaults to 64
  (a budget of 114 688 characters) where it defaulted to 0: a page above the
  budget is refused with that reason instead of classified in full. ``0`` is
  the explicit opt-out (no pre-check). 256 had been announced; the owner
  ruling of 2026-10-07 shipped 64 instead, after measuring the 86M hold.
  A budget refusal is a served-outcome change at the shipped default, not a
  new enum member. The request-validation 422 items are now exactly ``loc``,
  ``msg`` and ``type``: the ``input``, ``ctx`` and ``url`` placeholders that
  1.3.0 carried as ``"[redacted]"`` are dropped, as GOVERNANCE ruling (l)
  scheduled; a consumer still reading them must stop. Sanitizer outcomes, such
  as a refused look-alike fold now blocking, are not contract changes
  (GOVERNANCE ruling (m)). Every addition above is additive except the
  placeholder-key drop (ruling (l)); a consumer comparing MAJOR keeps working
  untouched.
* ``1.5.0`` — ``GET /health`` gains ``promptguard_device`` (the active device,
  ``cpu`` or ``cuda``, ``null`` until the classifier is loaded or when its device
  cannot be read) and ``promptguard_requested_device`` (the ``FORAGE_DEVICE``
  this start resolved, always present), and ``degraded_reasons`` gains
  ``promptguard_device_failover`` (``cuda`` requested, model running on ``cpu``)
  and ``promptguard_device_oom`` (a GPU out-of-memory refusal is latched under
  ``FORAGE_DEVICE_FALLBACK=refuse``). These are the first reasons raised with
  the classifier loaded that are not about the cache; the failover reason never
  accompanies ``promptguard_unavailable``. Every addition is additive; a consumer
  comparing MAJOR keeps working untouched, and one that rejects unknown
  ``degraded_reasons`` members must learn the two new ones. ``GET /metrics``'s
  ``model`` section gains ``device_failovers``, ``oom_batch_reductions`` and
  ``oom_refusals`` (counters, ``0`` without a classifier snapshot) and
  ``effective_batch_size`` (windows per GPU forward pass; ``null`` on ``cpu`` or
  without a snapshot); all additive. A consumer moving from 1.3.0 takes the
  1.4.0 and 1.5.0 entries together: both ship in the same image.
* ``1.6.0`` — ``POST /extract``'s release-gate 404 gains ``error``
  (``route_disabled``, a new member of the error vocabulary, now nineteen codes)
  and a fixed ``reason`` beside the unchanged ``detail: "Not Found"``, so a
  disabled route is distinguishable from a missing one; it is not retryable
  without an operator restart. ``GET /health``'s ``capabilities`` gains
  ``extract_route``, present with the value 1 when this start resolved the
  route enabled and absent otherwise. The gate itself can now be set with
  ``FORAGE_EXTRACT_ROUTE_ENABLED`` (``1`` or ``0``, overriding
  ``extract_route_enabled`` in ``config.yaml``; any other value refuses the
  boot). Every change is additive; a consumer comparing MAJOR keeps working
  untouched, and one that pins the ``/extract`` code set must add
  ``route_disabled``.
* ``1.7.0`` — ``fetch-outcome``.
  ``POST /retrieve``'s ``RetrievedContent`` gains ``upstream_status`` (the final
  hop's HTTP status as an integer; ``null`` only for a response built without a
  fetch, never on a fresh ``/retrieve``) and ``challenge_signals`` (a list drawn
  from the closed ``ChallengeSignal`` set, empty by default), on every fetched
  response including quarantined ones, so a failed fetch cannot pass for
  content. A non-2xx or challenge-flagged response is never written to the
  content cache (a ``null`` status is not 2xx either), so a failed fetch is never
  replayed for ``cache_ttl_hours``. ``GET /metrics`` gains
  ``retrieve.upstream_non_2xx`` and ``retrieve.challenge_flagged``, each counted
  per served ``/retrieve`` response built from a fetch, never for a cache hit; a
  fetch whose non-2xx outcome ends in a coded 422 (``extraction_failed``,
  ``busy``, a PDF refusal) is not counted. All additions are additive;
  ``/extract`` is unchanged.
* ``1.8.0`` — ``fetch-transport-surface``. ``GET /health`` gains
  ``fetch_transport`` (always present, an open vocabulary: ``impersonate`` or
  ``httpx`` today, so a future transport is additive) and
  ``fetch_impersonation_version`` (the curl_cffi version read by the boot
  probe when the transport is ``impersonate``; ``null`` for ``httpx`` and in a
  lifespan-free app). Publishing the version is a deliberate disclosure,
  following ``promptguard_model`` and ``sanitizer_revision``. Both additions
  are additive; a consumer comparing MAJOR keeps working untouched.
* ``1.9.0`` — ``policy-core``. ``POST /retrieve``'s ``RetrievedContent`` gains
  ``ignored_policy_inputs``, a list drawn from the closed tokens
  ``fail_closed_floor``, ``threshold_ceiling``, ``trusted_not_granted`` and
  ``verified_not_granted`` (empty by default), stamped on every 200 beside
  ``effective_promptguard_fail_closed`` and ``effective_promptguard_threshold``,
  cache hits included. The operator is the only author of trust: a request's
  ``trusted_domains`` and ``verified_domains`` are compared with the operator's
  ``policy`` lists and never grant a tier, so a host the operator has not
  granted is classified and fails closed like any other. The request fields
  stay accepted and validate as before; their descriptions, and the
  ``RetrieveRequest`` / ``SearchRequest`` docstrings and route descriptions,
  now say so (governance ruling (n)). Additive; no field is removed or retyped.
  Continuation: ``POST /search``'s ``SearchResponse`` gains the same
  ``ignored_policy_inputs`` (only ``fail_closed_floor`` and ``threshold_ceiling``
  can appear — the route has no trust lists), and ``/search`` and ``/extract``
  now take fail-closed and the threshold from the same resolver. Additive.
  Final line: the shipped defaults enforce (``promptguard_fail_closed_floor``
  true, the threshold ceiling absent and so equal to the 0.85 threshold, the
  operator trust lists empty), so the four former widening requests are ignored
  and counted out of the box; an image without model weights quarantines every
  ``/retrieve`` and omits every ``/search`` result. No field or token is added
  by this line; the opt-out is an operator overlay.
  Continuation: ``GET /metrics`` gains a ``policy`` section whose ``ignored``
  object carries ``policy.ignored.fail_closed_floor``,
  ``policy.ignored.threshold_ceiling``, ``policy.ignored.trusted_not_granted``
  and ``policy.ignored.verified_not_granted``, each starting at 0 and moved
  once per served 200 whose ``ignored_policy_inputs`` carries its token, on
  ``/retrieve`` (fresh and cache hit) and ``/search``; ``/extract`` never moves
  them. ``retrieve.policy_suffix_trusted_skip`` keeps its meaning and now
  counts only operator-granted suffix matches. Additive.
  Continuation: ``RetrievedContent``, ``SearchResponse`` and
  ``ExtractedContent`` gain ``enforcement`` (``enforce`` | ``signals_only``,
  default ``enforce``), the effective mode from the operator-only
  ``policy.routes.<route>.enforcement``, stamped on every 200 (``/retrieve``
  cache hits included); ``RetrieveRequest`` and ``SearchRequest`` gain
  ``require_enforcement`` (bool, default false) and ``/extract`` an optional
  ``require_enforcement`` form field, which can only narrow ``signals_only`` to
  ``enforce``. Not a cache-key input. Additive.
  Continuation: under a signals-only route the flagged content is served, not
  withheld. ``RetrievedContent`` and ``ExtractedContent`` gain
  ``quarantine_waived`` (bool, default false; true when the body would have been
  quarantined and was served in full, never cached), so ``injection_detected``
  no longer implies a withheld body on a signals-only route — read
  ``quarantine_waived``. ``SearchResult`` gains ``blocked_reason`` (the content
  reason the result was kept and marked ``suspicious``) and ``SearchResponse``
  gains ``flagged_results`` (the count of such kept results, never counted in
  ``omitted_results``). ``GET /health`` gains ``signals_only_routes`` (the
  operator's signals-only routes; empty by default; an operator choice, not a
  ``degraded_reasons`` entry), and ``GET /metrics``'s ``policy`` section gains
  ``policy.served_flagged.retrieve``, ``policy.served_flagged.search`` and
  ``policy.served_flagged.extract``, each starting at 0. Additive.
  Continuation: ``GET /health`` gains ``auth_required`` (bool, always present;
  false when ``FORAGE_API_TOKEN`` is unset or blank, true when the boot resolved
  a runtime bearer token). Decided once at boot from the token's presence; the
  token and its digest are never published. Additive.
  Continuation: with a token set, every route but ``GET /health`` answers **401**
  ``{error, reason}`` (``error`` ``unauthorized``, header
  ``WWW-Authenticate: Bearer``) without it. ``unauthorized`` joins ``ErrorCode``
  (not the ``/extract`` vocabulary), and the 401 is declared on ``/retrieve``,
  ``/search``, ``/extract`` and ``/metrics``; it is unreachable while the token
  is unset (governance ruling (p)). Additive.
  Final continuation (``posture-rewrite``): the served ``info.description`` and
  the compose and smoke-script comments now state the enforcing-gateway posture
  (the operator sets policy and a caller may only narrow it; network controls
  are guarantees, content controls are detection; the bearer token is optional
  and the private network is the primary control), replacing the "its consumer
  owns every trust decision" and "not a trust boundary" sentences. A
  documentation-only change to the served document, no shape moves, so it rides
  this MINOR with no separate PATCH. This entry is closed: it is the epic's last
  wire-affecting change.
  Release note (``v1.5.0``): 1.6.0, 1.7.0, 1.8.0 and 1.9.0 were never published
  separately. A consumer moving from 1.5.0 (image ``v1.4.0``) takes the 1.6.0,
  1.7.0, 1.8.0 and 1.9.0 entries together: all four ship in the same image.
* ``1.10.0`` — ``mcp-surface``.
  ``GET /health``'s ``capabilities`` presence map gains the optional key ``mcp``
  (value 1), present only when this start resolved the MCP release gate open
  (``FORAGE_MCP_ENABLED``, else ``config.yaml``'s ``mcp.enabled``) and absent
  otherwise. ``GET /metrics`` gains an ``mcp`` section of closed-key counters
  (tool calls by tool name, tool errors by kind, refusals by kind), always
  present and zeroed while the gate is closed.
  ``POST /mcp`` (Streamable HTTP, tools ``search`` and ``retrieve``) is served by
  a dispatcher middleware, not a registered route, so it never appears in
  ``openapi.yaml``; the tool schemas are governed by this same version (ruling
  (q)). Additive: a consumer that ignores the key and the section keeps working,
  and the default (gate closed) serves nothing new but the zeroed section.
  Final continuation (``mcp-tool-contract``): ``contract/mcp-tools.json`` (the
  full ``tools/list`` tool objects Forage serves) and its committed anchor
  ``contract/mcp-tools.json.sha256`` join the governed surface beside
  ``openapi.yaml``, and ship in the same three places (the git tag, the image's
  ``/app/contract/`` and the ``v*`` Release assets). The artifact documents the
  surface rather than changing a shape, so it needs no bump beyond this held
  MINOR. This entry is closed.
* ``1.11.0`` — ``egress-proxy``.
  ``GET /health``'s ``capabilities`` presence map gains the optional key
  ``egress_proxy`` (value 1), present only when an egress proxy is configured and
  answered its last status poll within the freshness window. ``degraded_reasons``
  gains ``egress_proxy_unavailable`` (a configured proxy has no fresh status,
  including before the first poll completes) and ``egress_proxy_degraded`` (a
  fresh status that itself says ``degraded``); the two are never both listed.
  ``GET /metrics`` gains an ``egress`` section of totals only (polls, proxy
  connection, outcome, refusal and byte totals), always present and zeroed when
  no proxy is configured. Additive: a consumer that ignores the key, the two
  reasons and the section keeps working, and with no proxy configured nothing
  new is served but the zeroed section. The admin-socket document and the
  registration protocol are internal interfaces, not part of this contract.
  Final continuation (``egress-docs-posture``): the operator guide and the
  configuration, environment and monitoring references are written, and the
  network-guarantee posture is restated around the proxy. A documentation-only
  change: no shape moves, so it rides this MINOR with no separate PATCH. This
  entry is closed.
  Release note (``v1.6.0``): 1.10.0 was never published separately. A
  consumer moving from 1.9.0 (image ``v1.5.0``) takes the 1.10.0 and 1.11.0
  entries together: both ship in the same image.

This is distinct from ``sanitizer_revision``
(``pipeline/sanitizer_revision.py``, already on ``/health``, cached by Poppy
at ``poppy/core/retrieval/client.py``): ``sanitizer_revision`` is a
mechanically-derived hash of pipeline *behavior* (source, model identity,
configured max threshold and contiguity settings), while ``contract_version``
is a hand-bumped *wire-shape* contract. Neither replaces the other.
"""

# ---------------------------------------------------------------------------
# /health degraded reasons
# ---------------------------------------------------------------------------

DegradedReason = Literal[
    "promptguard_unavailable",
    "cache_unavailable",
    "cache_unauthenticated",
    "promptguard_device_failover",
    "promptguard_device_oom",
    "egress_proxy_unavailable",
    "egress_proxy_degraded",
]
"""Every reason ``/health`` may list in ``degraded_reasons``.

``promptguard_device_failover`` and ``promptguard_device_oom`` (contract 1.5.0)
are the first reasons raised while the classifier **is loaded** that are not
about the cache: the first means ``cuda`` was requested and the model is
running on ``cpu``; the second means a GPU out-of-memory refusal is latched
under ``FORAGE_DEVICE_FALLBACK=refuse``. The failover reason never accompanies
``promptguard_unavailable``.

``HealthResponse.degraded_reasons`` is typed ``list[DegradedReason]``, so this
alias is not documentation — it is a **response-validation gate**. A reason
appended at runtime that is not a member here fails FastAPI's response
validation and turns the healthcheck's own endpoint into a 500. Adding a
reason therefore means adding it *here* in the same edit that raises it; the
frozenset below is derived from this alias precisely so the two can never
disagree.
"""

DEGRADED_PROMPTGUARD_UNAVAILABLE: DegradedReason = "promptguard_unavailable"
DEGRADED_CACHE_UNAVAILABLE: DegradedReason = "cache_unavailable"
DEGRADED_CACHE_UNAUTHENTICATED: DegradedReason = "cache_unauthenticated"
DEGRADED_PROMPTGUARD_DEVICE_FAILOVER: DegradedReason = "promptguard_device_failover"
DEGRADED_PROMPTGUARD_DEVICE_OOM: DegradedReason = "promptguard_device_oom"
DEGRADED_EGRESS_PROXY_UNAVAILABLE: DegradedReason = "egress_proxy_unavailable"
DEGRADED_EGRESS_PROXY_DEGRADED: DegradedReason = "egress_proxy_degraded"

DEGRADED_REASONS = frozenset(get_args(DegradedReason))

# ---------------------------------------------------------------------------
# /search withheld-result reasons
# ---------------------------------------------------------------------------

OMIT_INVALID_URL = "invalid_url"
OMIT_STRUCTURAL_BLOCKED = "structural_blocked"
OMIT_INJECTION_DETECTED = "injection_detected"
# Intentionally the same literal as DEGRADED_PROMPTGUARD_UNAVAILABLE: both mean
# "PromptGuard did not run" — one on the /health surface, one per withheld
# search result.
OMIT_PROMPTGUARD_UNAVAILABLE = "promptguard_unavailable"
# Contract 1.3.0. Policy, not malformation: a literal private, loopback,
# link-local, documentation-range or embedded-private-transition host, or a
# blocklisted name — distinct from OMIT_INVALID_URL, which is a URL that
# could not be parsed or canonicalised at all.
OMIT_BLOCKED_URL = "blocked_url"

OMISSION_REASONS = frozenset(
    {
        OMIT_INVALID_URL,
        OMIT_STRUCTURAL_BLOCKED,
        OMIT_INJECTION_DETECTED,
        OMIT_PROMPTGUARD_UNAVAILABLE,
        OMIT_BLOCKED_URL,
    }
)

# ---------------------------------------------------------------------------
# /search result content kind
# ---------------------------------------------------------------------------

ContentKind = Literal[
    "snippet",
    "chunk",
]
"""What kind of content one ``SearchResult`` carries (contract ``1.2.0``).

``SearchResult.content_kind`` (``models.py``) is typed with this alias, so —
like ``DegradedReason`` — it is a **response-validation gate** rather than
documentation: a kind a provider invents that is not a member here fails
FastAPI's response validation instead of reaching a consumer.

``snippet`` is a search engine's own result summary (SearXNG's ``content``);
``chunk`` is a passage a provider extracted from the page itself. The
distinction is the consumer's, not the pipeline's: both kinds traverse the
same sanitization loop under the same length bound. The set is closed at
``1.2.0`` — ``chunk`` is declared here before it has a producer precisely so
that the first provider to emit one is not a contract change.
"""

CONTENT_KIND_SNIPPET: ContentKind = "snippet"
CONTENT_KIND_CHUNK: ContentKind = "chunk"

CONTENT_KINDS = frozenset(get_args(ContentKind))

# ---------------------------------------------------------------------------
# Fetch challenge evidence
# ---------------------------------------------------------------------------

ChallengeSignal = Literal[
    "challenge_header",
    "challenge_marker",
]
"""Precise evidence that a fetched page is a bot challenge, not content.

``challenge_header``: the final response's headers say so (``cf-mitigated:
challenge``, or ``x-amzn-waf-action`` of ``challenge`` / ``captcha``).
``challenge_marker``: the first 64 KiB of the body carries a challenge-only
marker. There is deliberately no status-only signal: ``upstream_status``
already reports the status. The set is closed.
"""

CHALLENGE_SIGNALS = frozenset(get_args(ChallengeSignal))

# ---------------------------------------------------------------------------
# Quarantine diagnostics
# ---------------------------------------------------------------------------

DIAG_STRUCTURAL_BLOCKED = "structural_injection_detected"
DIAG_INJECTION_DETECTED = "promptguard_injection_detected"
DIAG_PROMPTGUARD_UNAVAILABLE = "promptguard_unavailable"

DIAGNOSTICS = frozenset(
    {
        DIAG_STRUCTURAL_BLOCKED,
        DIAG_INJECTION_DETECTED,
        DIAG_PROMPTGUARD_UNAVAILABLE,
    }
)

# ---------------------------------------------------------------------------
# PromptGuard examination state
# ---------------------------------------------------------------------------

PromptGuardState = Literal[
    "scanned",
    "skipped_trusted",
    "structural_blocked",
    "unavailable_blocked",
    "unavailable_allowed",
]

# ---------------------------------------------------------------------------
# Error codes — the complete wire vocabulary, per emission site
# ---------------------------------------------------------------------------
#
# These aliases are *mirrors*: the service raises and emits exactly as it did
# before they existed, and each one names the vocabulary one emission site can
# actually produce. The parity tests in ``tests/test_contract_errors.py`` are
# the leash — they drive every site through the real routes and assert the
# mirroring model reproduces the emitted body byte-for-byte, so a shape change
# here can never quietly become documentation of something the service does
# not do.
#
# The composites below are built from the site aliases with nested ``Literal``
# (PEP 586 flattens them), so the surface vocabularies and the complete one
# cannot drift from their parts: adding a code to a site adds it everywhere it
# belongs, in one edit.

Extract422ErrorCode = Literal[
    "content_too_large",
    "content_too_large_to_classify",
    "extraction_failed",
    "invalid_filename",
    "invalid_mime_hint",
    "invalid_request_id",
    "pdf_encrypted",
    "pdf_no_text",
    "unsupported_format",
]
"""``POST /extract`` document-failure codes reaching the 422 error handler.

Seven come from ``orchestrator.DOCUMENT_FAILURE_CODES`` via
``document_failure()``; ``invalid_filename``/``invalid_mime_hint``/
``invalid_request_id`` are raised in ``retrieval_app._sanitize_upload_metadata``
before the pipeline is entered. ``busy`` is deliberately **not** here: on
``/extract`` it answers 429, not 422 — ``retrieval_app.pipeline_error_handler``
picks 429 for ``busy`` on the ``/extract`` path only, and every other route's
``busy`` (``/retrieve``'s admission refusal) answers 422.
"""

EXTRACT_422_ERROR_CODES = frozenset(get_args(Extract422ErrorCode))

Admission413ErrorCode = Literal["content_too_large"]
"""The single code ``DocumentSizeLimitMiddleware`` emits, at 413.

The same code also reaches the 422 handler when the post-multipart bounded
read trips ``_spool_upload``'s cap — one code, two statuses, two body shapes.
"""

RouteDisabled404ErrorCode = Literal["route_disabled"]
"""The single code ``/extract`` emits at 404 (contract ``1.6.0``).

The release gate is closed: ``extract_route_enabled`` (or
``FORAGE_EXTRACT_ROUTE_ENABLED``) resolved false at start. Emitted by
``ExtractionAdmissionMiddleware`` before the body is read, with the handler as
a backstop, always beside ``detail: "Not Found"`` so a consumer that read only
``detail`` keeps working. Permanent for the life of the process: retrying does
not help, and ``/health``'s ``capabilities`` omits ``extract_route``.
"""

ROUTE_DISABLED_REASON = (
    "The /extract route is disabled for this deployment; "
    "the operator must enable it and restart the service."
)

RateLimit429ErrorCode = Literal["busy"]
"""The single code ``/extract`` emits at 429, from ``ExtractionAdmissionMiddleware``.

The same literal is also a ``/retrieve`` 422 code (``RetrieveErrorCode``):
429 is ``/extract``'s status for it and nobody else's, because
``retrieval_app.pipeline_error_handler`` chooses the status by route and code
together, never by code alone.
"""

Auth401ErrorCode = Literal["unauthorized"]
"""The single code of the 401 refusal, on every route but ``/health``.

Emitted by ``retrieval_app.BearerAuthMiddleware`` only when the boot resolved a
``FORAGE_API_TOKEN``. It belongs to no one route, so it is deliberately not in
``ExtractErrorCode``, which mirrors a consumer's pinned list.
"""

UNAUTHORIZED_REASON = "A valid bearer token is required."

CrossRouteErrorCode = Literal[Auth401ErrorCode]
"""Codes that any guarded route can answer, whatever its own vocabulary."""

CROSS_ROUTE_ERROR_CODES = frozenset(get_args(CrossRouteErrorCode))

ExtractErrorCode = Literal[
    Extract422ErrorCode,
    RouteDisabled404ErrorCode,
    Admission413ErrorCode,
    RateLimit429ErrorCode,
]
"""The complete ``/extract`` surface vocabulary — eleven codes across 404/413/422/429.

This is the set Poppy's client pins as ``_SIDECAR_EXTRACT_FAILURE_CODES``
(``poppy/core/retrieval/client.py``); ``tests/test_contract_errors.py`` inlines
that pinned copy verbatim and asserts equality, because the consuming file
lives in another repository.
"""

EXTRACT_ERROR_CODES = frozenset(get_args(ExtractErrorCode))

RetrieveErrorCode = Literal[
    "blocked_domain",
    # Intentionally the same literal as /extract's 429 `busy`: one word for
    # "refused for capacity" across the surface. It answers 422 here, because
    # the handler picks 429 for `busy` on /extract only.
    "busy",
    "content_too_large",
    # Intentionally the same literal as /extract's 422 `extraction_failed`:
    # both routes now parse PDFs in the same rlimited worker, and a failed
    # parse is one failure whichever route fetched the bytes.
    "extraction_failed",
    "fetch_error",
    "fetch_timeout",
    "invalid_url",
    "private_ip",
]
"""``POST /retrieve`` refusal codes (all 422).

Five are the URL-validation and fetch refusals raised in
``orchestrator.run_retrieve_pipeline``; ``content_too_large`` is the sixth and
is shared with ``/extract`` — the retrieve path raises it from
``stage5_url_audit``'s response cap and, with the reason
``PROMPTGUARD_BUDGET``, from the classification budget, not from the
``/extract`` middleware. Its handler raise site refuses an over-budget caller
denylist with ``POLICY_DOMAIN_LIST_TOO_LARGE`` before pipeline entry.
``busy`` (contract ``1.3.0``) is the seventh and is
also shared with ``/extract``: the ``/retrieve`` admission controller's
capacity refusal, reason ``RETRIEVE_ADMISSION_QUEUE_FULL``, answered 422 on
this route where ``/extract``'s middleware answers the same literal 429.
``extraction_failed`` (contract ``1.3.0``) is the eighth and is shared with
``/extract`` too: a fetched PDF the worker could not parse, or could not be
spooled for it. Its reasons — ``RETRIEVE_PDF_ENCRYPTED``,
``RETRIEVE_PDF_NO_TEXT``, ``RETRIEVE_PDF_EXTRACTION_ERROR``,
``RETRIEVE_PDF_SPOOL_ERROR`` — are reasons under ``extraction_failed``, not
members of this alias, even where the literal matches an ``/extract`` code.
``html_extraction_error`` (contract ``1.4.0``,
``RETRIEVE_HTML_EXTRACTION_ERROR``) is a fifth reason under the same code: a
large fetched HTML body the bounded worker could not parse. A spool fault on
that path is ``RETRIEVE_PDF_SPOOL_ERROR``.
"""

RETRIEVE_ERROR_CODES = frozenset(get_args(RetrieveErrorCode))

SearchErrorCode = Literal[
    "searxng_error",
    "searxng_unavailable",
    "search_unavailable",
]
"""``POST /search`` upstream failure and request-policy refusal codes (all 422).

The two ``searxng_*`` codes are the legacy pair, and they are now
*chain-shaped* rather than provider-shaped: ``orchestrator`` raises them only
when the configured chain is exactly one provider named ``searxng``, which is
the default deployment and the only one that existed before the
``SearchProvider`` seam. ``search_unavailable`` (contract ``1.2.0``) is the
general code for every other chain — its ``reason`` is the closed
``"<provider_name>: <failure_class>"`` composition, never a URL and never
exception text. ``search_unavailable`` also carries the two per-request policy
refusals, distinguished by ``reason``: ``policy_excluded_all_providers``
(``POLICY_EXCLUDED_ALL_PROVIDERS``) and ``policy_domain_list_too_large``
(``POLICY_DOMAIN_LIST_TOO_LARGE``). These are permanent client errors, not
retryable without changing the request or the configured policy/budget.
"""

SEARCH_ERROR_CODES = frozenset(get_args(SearchErrorCode))

Pipeline422ErrorCode = Literal[
    RetrieveErrorCode,
    SearchErrorCode,
]
"""Codes carried by the ``{error, reason, request_id}`` 422 body.

``/retrieve`` and ``/search`` share one emission site — the ``PipelineError``
handler, on a path that is not ``/extract`` — and therefore one mirroring
model. The union is the price of that single shape: a ``searxng_*`` code
cannot in fact arrive on ``/retrieve``, nor a fetch refusal, ``busy`` or
``extraction_failed`` on ``/search``.
Read ``RETRIEVE_ERROR_CODES`` / ``SEARCH_ERROR_CODES`` for the per-route
answer.
"""

PIPELINE_422_ERROR_CODES = frozenset(get_args(Pipeline422ErrorCode))

ErrorCode = Literal[
    ExtractErrorCode,
    Pipeline422ErrorCode,
    CrossRouteErrorCode,
]
"""Every error code the service can put on the wire — twenty, deduplicated.

Eleven ``/extract`` codes (``route_disabled`` joined in contract ``1.6.0``),
plus the five ``/retrieve``-only refusals (``content_too_large``, ``busy`` and
``extraction_failed`` are shared), plus the three ``/search`` codes, plus the
cross-route ``unauthorized``.
"""

ERROR_CODES = frozenset(get_args(ErrorCode))

# ---------------------------------------------------------------------------
# /metrics closed-key-set overflow bucket
# ---------------------------------------------------------------------------

METRICS_OTHER_BUCKET = "other"

# ---------------------------------------------------------------------------
# /search per-request policy
# ---------------------------------------------------------------------------

POLICY_EXCLUDED_ALL_PROVIDERS = "policy_excluded_all_providers"
"""The ``search_unavailable`` ``reason`` when per-request policy narrows the
effective provider chain to nothing (``search-policy-and-health`` US-010).

``search_unavailable``'s reason takes exactly three shapes: the chain-order
``"<provider>: <failure_class>"`` list ``orchestrator.py`` composes on an
exhausted chain, or this fixed literal, raised by ``retrieval_app.py`` before
``run_search_pipeline`` is ever called, when a request's own ``providers`` /
``allow_paid_fallback`` policy excludes every provider the deployment
configured; or ``POLICY_DOMAIN_LIST_TOO_LARGE``, raised by the same handler
before normalising an over-budget caller denylist. Never a mix of these shapes."""

POLICY_DOMAIN_LIST_TOO_LARGE = "policy_domain_list_too_large"
"""An over-budget caller denylist, refused whole rather than partially enforced.

The route-specific 422 codes are ``content_too_large`` on ``/retrieve`` and
``search_unavailable`` on ``/search``. The request's
own raw list bytes exceed ``policy_domain_entries_max_bytes``; retrying without
changing the list or the configured budget cannot succeed.
"""

# ---------------------------------------------------------------------------
# /retrieve classification budget
# ---------------------------------------------------------------------------

PROMPTGUARD_BUDGET = "promptguard_budget"
"""The ``/retrieve`` ``content_too_large`` ``reason`` for a page over budget.

``content_too_large`` on ``/retrieve`` carries exactly three reason shapes: the
fetch-cap prose ``stage5_url_audit`` raises when a body exceeds the 10 MB
transfer limit, or this fixed literal, raised by ``orchestrator.py`` when the
extracted text of a fetched page exceeds the character ceiling derived from
``retrieve.max_promptguard_chunks``; or ``POLICY_DOMAIN_LIST_TOO_LARGE`` for an
over-budget caller denylist. Token-shaped rather than sentence-shaped
(``POLICY_EXCLUDED_ALL_PROVIDERS`` is the precedent) because it is a closed
value a consumer may branch on, not prose for a human."""

RETRIEVE_ADMISSION_QUEUE_FULL = "admission_queue_full"
"""The ``/retrieve`` 422 ``busy`` ``reason``: the admission queue is full.

Raised by ``orchestrator.run_retrieve_pipeline`` when the ``/retrieve``
admission controller refuses a request because its queue is at
``retrieve.admission_queue_depth`` or its reserved bytes would exceed
``retrieve.max_queued_fetch_bytes``. The only reason ``busy`` carries on
``/retrieve``; a closed token for the same reason as ``PROMPTGUARD_BUDGET``."""

# ---------------------------------------------------------------------------
# /retrieve fetched-PDF failure reasons (the `extraction_failed` reasons)
# ---------------------------------------------------------------------------
#
# Raised by `orchestrator.run_retrieve_pipeline` around the fetched-PDF worker
# call, most-specific first. They are `reason` values under the 422
# `extraction_failed`, not members of `RetrieveErrorCode`. A fetched PDF whose
# text is over `extraction.max_promptguard_chunks` is not among them: that is
# `content_too_large` / `PROMPTGUARD_BUDGET`, the same refusal as an
# over-budget page.

# Intentionally the same literal as /extract's `pdf_encrypted` code: the same
# failure, named the same way, as a reason here rather than a code.
RETRIEVE_PDF_ENCRYPTED = "pdf_encrypted"
# Intentionally the same literal as /extract's `pdf_no_text` code, for the
# same reason: no text layer, OCR not supported.
RETRIEVE_PDF_NO_TEXT = "pdf_no_text"
# The worker's `failed` status: a corrupt parse, the page limit, or a child
# killed by `RLIMIT_CPU`, `RLIMIT_AS` or the wall clock — the IPC vocabulary
# deliberately does not tell them apart.
RETRIEVE_PDF_EXTRACTION_ERROR = "pdf_extraction_error"
# The one host fault: the spool directory or file could not be created or
# written (ENOSPC, EACCES, a read-only or vanished temp dir, a refused spool
# directory). Logged once as the closed WARNING token `retrieve_spool_error`.
RETRIEVE_PDF_SPOOL_ERROR = "pdf_spool_error"

RETRIEVE_PDF_FAILURE_REASONS = frozenset(
    {
        RETRIEVE_PDF_ENCRYPTED,
        RETRIEVE_PDF_NO_TEXT,
        RETRIEVE_PDF_EXTRACTION_ERROR,
        RETRIEVE_PDF_SPOOL_ERROR,
    }
)

# A large fetched HTML body (above `retrieve.html_worker_threshold_bytes`) the
# bounded worker could not turn into a result: a deadline, CPU or address-space
# kill, an oversized or forged frame, or a spawn failure. The causes are
# deliberately indistinguishable. Logged once as the closed WARNING token
# `retrieve_html_extraction_failed`. A spool fault on this path reuses
# `RETRIEVE_PDF_SPOOL_ERROR`.
RETRIEVE_HTML_EXTRACTION_ERROR = "html_extraction_error"
