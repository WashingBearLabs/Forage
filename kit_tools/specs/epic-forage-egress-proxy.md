---
epic: forage-egress-proxy
status: completed
vision_ref: "T4.3 — Egress proxy (PRODUCT_VISION.md, Tier 4, Phase 8)"
created: 2026-12-28
updated: 2027-01-01
---

# Epic: Egress Proxy (T4.3)

## Goal

Forage gains its own HTTP forward proxy. It is the browser tier's only route out and a reusable
building block for later tool traffic. It runs as its own process from the existing Forage image
(`python -m egress serve`) in its own container, behind a compose profile. It listens on a unix socket
that a `network_mode: none` client reaches, and it carries traffic only for sessions registered over an
authenticated registration socket. Every connection is checked before any byte leaves:
- the operator's host allowlist (`*` by default) and port list (80 and 443 by default);
- address classes: private allowed by default; loopback, link-local and cloud metadata refused by
  default; unspecified, multicast and reserved always refused;
- the operator's and the session's denylists.

DNS is resolved inside the proxy, every answer is classified, and the connection goes to the one
pinned address. HTTPS passes through uninspected (`CONNECT`), which is a named residual. The proxy
reports honest health on an admin socket, and the API surfaces it in `/health` and `/metrics`
(contract **1.11.0**). A compose-based CI job proves the proxy-level refusals on a real network
namespace before the browser (T4.4) exists.

## Decomposition

| Seq | Feature Spec | Status | Dependencies |
|-----|-------------|--------|--------------|
| 1 | [feature-egress-policy.md](archive/feature-egress-policy.md) | Completed | None |
| 2 | [feature-egress-listener.md](archive/feature-egress-listener.md) | Completed | feature-egress-policy.md |
| 3 | [feature-egress-sessions.md](archive/feature-egress-sessions.md) | Completed | feature-egress-listener.md |
| 4 | [feature-egress-health.md](archive/feature-egress-health.md) | Completed | feature-egress-listener.md, feature-egress-sessions.md |
| 5 | [feature-egress-packaging.md](archive/feature-egress-packaging.md) | Completed | feature-egress-listener.md, feature-egress-sessions.md, feature-egress-health.md |
| 6 | [feature-egress-docs-posture.md](archive/feature-egress-docs-posture.md) (final) | Completed | all of the above |

## Completion Criteria

- [ ] All six feature specs completed and archived
- [ ] With the compose profile off, the published image serves exactly what contract 1.10.0 serves
      except the additive 1.11.0 fields (`/metrics` `egress` section zeroed, no `egress_proxy` capability)
- [ ] With the profile on, a client with no network route reaches a private and a public fake target
      through the proxy only, with a registered session credential, and every proxy-level bypass case in
      the conformance job is refused with its closed token
- [ ] An empty or unparsable `egress.allowed_hosts` or `egress.allowed_ports` makes the proxy refuse every
      connection and report `degraded`; the API's `/health` shows it
- [ ] `egress-conformance` is a CI job and a `publish` gate; contract **1.11.0** is closed with a golden
      and GOVERNANCE ruling (r)
- [ ] `uv run pytest`, `uv run ruff check .`, `uv run ruff format --check .`, `uv run pyright` all green

## Notes

### Owner rulings (2026-12-28, plan-epic session)

1. **T4.3 is next.** The release cut (contract 1.10.0) and the Poppy handoff to v1.5.0 are deferred.
2. **Public hosts are allowed by default.** `egress.allowed_hosts` ships as `["*"]`, meaning any host.
   Nobody maintains a site list for ordinary browsing. An operator may narrow it to named hosts.
   Empty, missing or unparsable refuses everything (the vision's fail-closed test).
3. **Private/LAN addresses are allowed by default** (owner ruling, after the risk was stated: a page's
   JavaScript can then reach the LAN, other containers and, by DNS rebinding, private services behind
   public names). "Network condom" includes LAN use cases.
   - **Loopback is refused by default**, and an operator can open it.
   - **Cloud metadata and the link-local range are refused by default** and must be named explicitly.
   - This reverses, for the egress proxy only, the rule that private-address refusal is never optional
     (DECISIONS 2026-12-23). `/retrieve` and `/search` keep refusing private addresses.
   - The docs must say plainly that a page can reach the LAN unless the operator narrows it.
4. **Ports default to 80 and 443**, operator-configurable (`egress.allowed_ports`). Empty or unparsable
   refuses everything.
5. **Packaging:** the proxy runs from the existing Forage image with a different command, as a
   compose-profile service. No second image or publish lane.
6. **Canary scope:** this epic ships a proxy-level conformance job (stand-in client in a
   `network_mode: none` container). The browser bypass cases (WebRTC, QUIC, mDNS, DoH, CDP) wait for a
   T4.6 epic alongside T4.4.
7. **Layout:** a new `egress/` package, recorded in DECISIONS. Existing modules do not move.
8. **Sessions:** every connection needs a registered session credential; there is no credential-free
   mode. T4.3 ships the registration server and a typed client module that T4.4's controller imports.
9. **Health:** the proxy's state appears in the API's `/health` and `/metrics` now (contract MINOR
   1.11.0), read from the proxy's admin socket when the operator configures it.

### Binding inputs

- `docs/spikes/browser-egress.md` §4 "T4.3 — proxy" (bounds, closed log vocabulary, background
  listener, registration channel, replay gap) and DECISIONS 2026-12-24 (topology B, per-session
  credentials, three optional services, controller never in the API process).
- DECISIONS 2026-12-27 item 4: the T4.1 `SessionPolicy` snapshot (`pipeline/session_policy.py`) is the
  registration payload. Its origin sets are enforced by the browser layer (T4.5), not the proxy; the
  proxy enforces its `denied_hosts`.

### Out of scope for the epic

TLS interception or payload inspection; a credential-free proxy mode; SOCKS; the browser, controller
and relay (T4.4); the browser bypass cases (T4.6); routing `/retrieve` through the proxy; MCP traffic
controls (T5.1); IPv6 egress proof (no IPv6 CI network).
