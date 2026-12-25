<!-- Template Version: 2.8.0 -->
---
feature: session-policy-schema
status: active
session_ready: true
depends_on: [policy-core]
vision_ref: "T4.1 — read/act schema and how policy travels"
type: epic-child
size: M
epic: forage-policy-core
epic_seq: 4
epic_final: false
created: 2026-12-25
updated: 2026-12-25
---

# Feature Spec: Session Policy Schema — Read/Act Origin Sets and the Per-Session Snapshot

## Overview

T4.1 owns the **read/act schema** (first enforced by T4.5) and **how policy travels** from an HTTP or MCP
call to a browser session to a proxy connection. The accepted spike decision (`arch/DECISIONS.md`
2026-12-24, Q3) is per-session proxy credentials registered over a unix socket that only the controller
and the proxy mount; T4.3 builds that channel. This spec pins, in code, the data both ends will carry: an
origin type, read and act origin sets (act ⊆ read, fixed at creation, after Chrome's Agent Origin Sets),
and a versioned, serialisable per-session policy snapshot derived from the resolved policy by narrowing
only. Nothing in this spec has a runtime consumer yet; it is library code with tests.

## Goals

- One origin type with one canonical form, built on `url_validator`'s host canonicalisation
- Constructing origin sets with act ⊄ read is impossible (refused at construction)
- A snapshot derived from an `EffectivePolicy` can never be looser than it (property-tested)
- Snapshot serialisation round-trips exactly, refuses unknown keys and unknown schema versions, and is
  bounded in size

## User Stories

### US-001: Origin and read/act origin-set types

**Priority:** P1

**Description:** As the T4.5 implementer, I want origins and read/act origin sets defined and validated in
one module, so that every component compares origins the same way.

**Independent Test:** Can be fully tested by constructing origins and sets from strings; delivers the
schema T4.5 enforces.

**Implementation Hints:**
- New module `pipeline/session_policy.py`. `Origin` = scheme (`http`/`https` only) + canonical host +
  port (explicit, default filled in: 80/443). Canonicalise the host with
  `url_validator.canonicalize_host` (the one UTS-46 call site); IPv6 literals compared by value, as the
  policy matcher already does (`url_validator.py`, forty-second rotation).
- `OriginSets(read: frozenset[Origin], act: frozenset[Origin])`, frozen; construction refuses
  `act - read` non-empty, empty `read`, and set sizes above a bound (pick and document one, e.g. 64).
- Origins with userinfo, a path other than `/` or empty, a query or a fragment are refused (an origin is
  not a URL).
- `pipeline/session_policy.py` is not a hashed source and is not imported by any route in this epic.

**Acceptance Criteria:**
- [ ] `Origin.parse` accepts `https://Example.COM`, `https://example.com:443/` and an IPv6 literal, and
      yields equal origins for spellings of the same origin
- [ ] `Origin.parse` refuses non-http(s) schemes, userinfo, paths, queries, fragments and hosts that fail
      canonicalisation, each with a closed reason token
- [ ] `OriginSets` refuses act ⊄ read, an empty read set and oversize sets
- [ ] Both types are immutable and hashable
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

### US-002: Versioned per-session policy snapshot

**Priority:** P1

**Description:** As the T4.3 and T4.5 implementers, I want a per-session snapshot derived from the
resolved policy that serialises to a strict, versioned, bounded form, so that the controller and proxy
can carry it over the registration channel without re-resolving policy.

**Independent Test:** Can be fully tested by deriving snapshots from `EffectivePolicy` values and round-
tripping them; delivers the interface T4.3 consumes.

**Implementation Hints:**
- `SessionPolicy` (frozen): `schema_version` (int, starts at 1), the origin sets, the egress denylist
  (operator seed blocklist + request blocklist, from `EffectivePolicy`), fail-closed and threshold for
  content that comes back through the pipeline, and the route enforcement mode (from feature-signals-only
  if merged; otherwise `enforce`). No credentials, tokens or session handles inside — those belong to
  T4.3's channel.
- `derive(effective: EffectivePolicy, sets: OriginSets) -> SessionPolicy` may only narrow; a session can
  add denied hosts or lower the threshold, never widen.
- Serialisation: JSON with sorted keys, strict schema (unknown keys and unknown `schema_version` refused),
  a byte cap (document it), and `parse(bytes) -> SessionPolicy` that re-validates everything (never
  trusts the producer).
- Property test (Hypothesis is not a dependency — use a seeded generator loop or a parametrised table;
  adding a dependency needs owner approval).
- Record the snapshot shape as an internal interface, not a contract surface: it is not in
  `contract/openapi.yaml`.

**Acceptance Criteria:**
- [ ] `derive` never produces a snapshot looser than the `EffectivePolicy` it came from (fail-closed,
      threshold, denylist), checked over a generated table of at least 200 cases
- [ ] `serialise` → `parse` round-trips exactly for every generated case
- [ ] `parse` refuses unknown keys, a missing or unknown `schema_version`, oversize input, act ⊄ read and
      malformed origins, each with a closed reason token
- [ ] The snapshot type has no field that can hold a credential (review note plus a test that the
      serialised keys are exactly the documented set)
- [ ] Tests written/updated for new functionality
- [ ] Full test suite passes (`uv run pytest`)
- [ ] `uv run ruff check .`, `uv run ruff format --check .` and `uv run pyright` pass

## Edge Cases

- The same origin given twice in a set: deduplicated by canonical equality (US-001)
- `http://example.com` and `https://example.com`: different origins (US-001)
- Internationalised host: canonicalised to its A-label; a mixed-script host that fails UTS-46 is refused
  (US-001)
- A snapshot produced by a newer schema version: refused, never partially read (US-002)

## Out of Scope

- The registration socket, credential issuance and binding (T4.3)
- Enforcing act sets on model actions, iframe hiding (T4.5)
- Any route or MCP tool that creates sessions

## Assumptions

- Origin sets are fixed at session creation (vision T4.5); there is no update operation
- The spike's per-session credential (Q3) is the binding; the snapshot is what it maps to

## Technical Considerations

- Building ahead of the consumer: keep the module small and the schema versioned so T4.3/T4.5 can bump it
  rather than work around it.

## Related Documentation

- [docs/spikes/browser-egress.md](../../docs/spikes/browser-egress.md) Q3
- [arch/DECISIONS.md](../arch/DECISIONS.md) 2026-12-24

## Implementation Notes

## Refinement Notes

### Research Findings

**Decision:** Schema in code here; the channel is T4.3's.
**Rationale:** The spike proved per-session credentials over a controller/proxy-only unix socket
(`spikes/browser_egress/RESULTS.md`, spec 2 US-002: 16/16 isolation checks); what was not pinned is the
policy payload. Pinning the read/act schema in code is what T4.1 owns.
**Alternatives considered:** Design doc only — rejected by the owner; build the channel too — rejected
as building ahead of the consumer.

### Scope Adjustments

### Decisions Made

## Clarifications

### Session 2026-12-25
- Q: How much of "how policy travels" should T4.1 build? → A: Schema in code: the policy model, the
  read/act origin-set schema and a versioned, serialisable per-session snapshot with tests; T4.3 builds
  the registration socket and credential binding.
