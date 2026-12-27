<!-- Template Version: 2.8.0 -->
---
feature: session-policy-schema
status: completed
session_ready: true
depends_on: [policy-core]
vision_ref: "T4.1 — read/act schema and how policy travels"
type: epic-child
size: L
epic: forage-policy-core
epic_seq: 4
epic_final: false
created: 2026-12-25
updated: 2026-12-27
completed: 2026-12-27
---

# Feature Spec: Session Policy Schema — Read/Act Origin Sets and the Per-Session Snapshot

## Overview

T4.1 owns the **read/act schema** (first enforced by T4.5) and **how policy travels** from an HTTP or MCP
call to a browser session to a proxy connection. The accepted spike decision (`arch/DECISIONS.md`
2026-12-24, Q3) is per-session proxy credentials registered over a unix socket that only the controller
and the proxy mount; T4.3 builds that channel. This spec pins, in code, the data both ends carry: an
origin type with one canonical form, read and act origin sets (act ⊆ read, fixed at creation, after
Chrome's Agent Origin Sets), and a versioned, serialisable per-session snapshot derived from the resolved
policy by narrowing only. Library code with tests; no runtime consumer yet.

**Who enforces what (vision T4.5):** the read set governs top-level navigation and frames shown to the
model, and the act set governs the model's own actions; both are enforced in the browser-control layer
(T4.5). The proxy (T4.3) enforces the operator egress policy on every connection: SSRF refusal and the
snapshot's denylist. The proxy does not enforce the read set, so pages can load third-party
subresources.

## Goals

- One origin type with one canonical form (IPv6 compared by value)
- Constructing origin sets with act ⊄ read, or with an origin the policy denies, is impossible
- A snapshot can never be looser than the policy it was derived from, checked by a function T4.3 can call
  against the live policy
- Snapshot serialisation round-trips exactly, refuses anything outside the documented shape, and fits a
  byte cap derived from the maximum sizes

## User Stories

### US-001: Origin and read/act origin-set types

**Priority:** P1

**Description:** As the T4.5 implementer, I want origins and read/act origin sets defined and validated in
one module, so that every component compares origins the same way.

**Independent Test:** Can be fully tested by constructing origins and sets from strings.

**Implementation Hints:**
- New module `pipeline/session_policy.py` (not hashed; not imported by any route in this epic).
- `Origin(scheme, host, port)`: scheme `http` or `https` only; port explicit, defaulted to 80/443.
- **A strict parser of its own**, not `urllib.parse.urlsplit` (validation round 1 showed `urlsplit`
  accepts an empty `?`, `#` or `:`, port `0`, and strips tabs, unlike browsers). Grammar:
  `scheme "://" host [":" port] ["/"]`, nothing else. Refuse userinfo, any path other than empty or `/`,
  any `?` or `#` (even empty), an empty port, a port that is not ASCII digits only, port 0 or above 65535,
  control characters, whitespace, backslashes and `%` (so IPv6 zone ids are refused). Each refusal has a
  closed reason token; no refusal, exception text or log line echoes the offending input.
- Hostnames: `url_validator.canonicalize_host` (the one UTS-46 call site); store the canonical A-label.
  A trailing dot is refused.
- IPv6 literals: `canonicalize_host` deliberately keeps the literal as written, so `Origin` stores
  `ipaddress.IPv6Address(...).compressed` in brackets. `[::1]` and `[0:0:0:0:0:0:0:1]` become equal and
  hash equal. IPv4-mapped IPv6 and zone ids are refused. When matching against host lists, pass the bare
  address (no brackets) to `url_validator`'s matcher.
- `OriginSets(read, act)`: frozen frozensets; refuse an empty read set, `act - read` non-empty, and sizes
  above `MAX_ORIGINS_PER_SET = 64`.

**Acceptance Criteria:**
- [x] `Origin.parse` yields equal, equally-hashing origins for `https://Example.COM`, `https://example.com:443`
      and `https://example.com/`, and for `https://[::1]` and `https://[0:0:0:0:0:0:0:1]`
- [x] `Origin.parse` refuses, each with a closed token: non-http(s) schemes, userinfo, a path, `?`, `#`
      (including empty ones), an empty port, port 0, port 65536, a trailing-dot host, whitespace, a
      backslash, an IPv4-mapped IPv6 literal, and a host that fails canonicalisation
- [x] `Origin.parse` refuses a zone id (`https://[fe80::1%25eth0]`) and a non-ASCII-digit port; refusal
      messages never contain the input (test)
- [x] `OriginSets` refuses act ⊄ read, an empty read set and more than 64 origins in either set
- [x] Both types are immutable and hashable
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-002: Versioned per-session snapshot, derivation and the within-policy check

**Priority:** P1

**Description:** As the T4.3 and T4.5 implementers, I want a per-session snapshot derived from the resolved
policy plus explicit session narrowing, a strict serialised form, and a check that a snapshot sits within
a given policy, so that the controller and proxy carry policy without re-resolving it and the proxy can
reject a snapshot looser than live policy.

**Independent Test:** Can be fully tested by deriving snapshots, round-tripping them and checking them
against policies, including session inputs that try to widen.

**Implementation Hints:**
- `SessionNarrowing` (frozen): extra denied hosts, an optional lower threshold, an optional
  `fail_closed=True`. It is the session's input to precedence (operator → request → session).
- `SessionPolicy` (frozen): `schema_version` (int, starts at 1), `origin_sets`, `denied_hosts` (the
  effective blocklist plus the session's extra entries), `fail_closed`, `threshold` (float in [0, 1]),
  `ignored` (closed tokens, e.g. `threshold_not_lowered`). Its **constructor** refuses origin sets with a
  host matched by `denied_hosts` or classified private/reserved/localhost by `url_validator`'s static
  checks (a name that only resolves to a private address is the proxy's job at connect time, T4.3), so
  every path — `derive` and `parse` — enforces it. No enforcement mode
  (a browser session is not a content route; T4.4 decides which route policy rendered content uses). No
  trust tier (sessions are untrusted; written down here). No credentials, tokens or session handles.
- `derive(effective: EffectivePolicy, sets: OriginSets, narrowing: SessionNarrowing) -> SessionPolicy`:
  - a narrowing threshold above the effective threshold is ignored and recorded in `ignored`
  - `fail_closed=False` cannot be expressed
  - extra denied hosts are normalised by `url_validator`'s domain-entry normaliser, at most
    `MAX_SESSION_DENIED = 256` entries (more refuses)
- `is_within(snapshot, effective) -> bool`: true only if the snapshot's threshold ≤ effective, its
  fail-closed ≥ effective, and every normalised entry of the effective denylist appears in the snapshot's
  `denied_hosts` ("covers"). T4.3 calls this against live
  operator policy when it registers a snapshot, because `parse` alone cannot know the operator's policy.
- Serialisation: JSON, UTF-8, sorted keys, no whitespace, origins and denied hosts emitted as sorted
  arrays (deterministic bytes). The byte cap is checked on the raw bytes before decoding. `parse(bytes)` uses a strict loader that refuses
  duplicate keys, `NaN`/`Infinity`, booleans where integers are expected and unknown keys or schema
  versions, then re-validates everything through the US-001 constructors.
- Byte cap: a fixed documented constant (`MAX_SNAPSHOT_BYTES`, e.g. 1 MiB). The seed blocklist has no
  byte budget and the request budget is operator-tunable, so no derived bound holds; instead `derive` and
  `parse` both refuse an oversize snapshot with `snapshot_oversize`.
- Property tests: Hypothesis is not a dependency (adding one needs owner approval); use a seeded
  generator loop or parametrised tables.
- The snapshot is an internal interface, not part of `contract/openapi.yaml`.

**Acceptance Criteria:**
- [x] Over at least 200 generated cases, including narrowing inputs that try to widen (threshold above,
      empty extra list), `derive` never produces a snapshot looser than its `EffectivePolicy`, and
      `is_within(derive(e, s, n), e)` is true
- [x] `is_within` returns false for a snapshot with a higher threshold, fail-closed off where the policy has
      it on, or a missing denylist entry
- [x] `derive` and `parse` both refuse origin sets with a denied host or a private/localhost origin, each
      with a closed token (the check lives in the `SessionPolicy` constructor)
- [x] A narrowing threshold above the effective one is not applied and appears in `ignored`
- [x] More than `MAX_SESSION_DENIED` extra denied hosts is refused
- [x] `serialise` → `parse` round-trips exactly for every generated case
- [x] `parse` refuses duplicate keys, NaN, a boolean where an integer is expected, unknown keys, a missing or
      unknown `schema_version`, input over the byte cap, act ⊄ read and malformed origins, each with a
      closed token
- [x] `derive` and `parse` refuse a snapshot over `MAX_SNAPSHOT_BYTES` with `snapshot_oversize`
- [x] `parse` refuses a non-number or out-of-range threshold and non-UTF-8 input
- [x] Serialisation is deterministic: equal snapshots give identical bytes (test)
- [x] The serialised keys are exactly the documented set (test)
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

## Edge Cases

- The same origin given twice in a set: deduplicated by canonical equality (US-001)
- `http://example.com` and `https://example.com`: different origins (US-001)
- An internationalised host: canonicalised to its A-label; one that fails UTS-46 is refused (US-001)
- A snapshot from a newer schema version: refused, never partially read (US-002)
- A snapshot that was within policy when created but the operator tightened policy since: `is_within`
  against live policy returns false; T4.3 refuses it (US-002)

## Out of Scope

- The registration socket, credential issuance and binding (T4.3)
- Enforcing act sets on model actions and hiding iframes (T4.5)
- Any route or MCP tool that creates sessions

## Assumptions

- Origin sets are fixed at session creation; there is no update operation
- The spike's per-session credential (Q3) is the binding; the snapshot is what it maps to
- Sessions carry no trust tier

## Technical Considerations

- Building ahead of the consumer: keep the module small and the schema versioned so T4.3/T4.5 bump it
  rather than work around it.

## Related Documentation

- [docs/spikes/browser-egress.md](../../docs/spikes/browser-egress.md) Q3
- [arch/DECISIONS.md](../arch/DECISIONS.md) 2026-12-24

## Implementation Notes

## Refinement Notes

### Research Findings

**Decision:** Schema in code here; the channel is T4.3's.
**Rationale:** The spike proved per-session credentials over a controller/proxy-only unix socket (spec 2
US-002: 16/16 isolation checks); the policy payload was not pinned.

**Decision:** Own strict origin parser; IPv6 stored compressed; `is_within` for live-policy checks.
**Rationale:** Validation round 1 (prototyped against `urlsplit` and `canonicalize_host`):
`canonicalize_host` keeps IPv6 as written; `urlsplit` accepts empty `?`/`#`/`:` and port 0; `parse` alone
cannot detect a snapshot looser than live operator policy.

### Scope Adjustments

- Round 1: `SessionNarrowing` input added; enforcement mode dropped from the snapshot; proxy vs.
  browser-control responsibilities written down; byte cap derived from maximum sizes.

### Decisions Made

## Clarifications

### Session 2026-12-25
- Q: How much of "how policy travels" should T4.1 build? → A: Schema in code: the policy model, the read/act
  origin-set schema and a versioned, serialisable per-session snapshot with tests; T4.3 builds the
  registration socket and credential binding.
- Validation round 1: 3 criticals (IPv6 equality, lenient parsing, narrowing with no input) folded in.
