---
epic: forage-mcp-surface
status: completed
vision_ref: "T4.2 — MCP surface (PRODUCT_VISION.md, Tier 4, Phase 8)"
created: 2026-12-27
updated: 2026-12-28
---

# Epic: MCP Surface (T4.2)

## Goal

Any MCP-capable LLM client can call Forage's `search` and `retrieve` as MCP tools, with the same
operator policy, sanitization, token and metrics as the HTTP API. MCP is a second way into the same
functions, not a second pipeline. Streamable HTTP is mounted in the Forage process at `/mcp` behind an
opt-in gate. A thin stdio relay serves clients that only speak stdio. The tool schemas become part of
the versioned, anchored contract. This is the transport the browser tier (T4.4/T4.5) will expose its
tools through, so schema governance decided here carries forward.

## Decomposition

| Seq | Feature Spec | Status | Dependencies |
|-----|-------------|--------|--------------|
| 1 | [feature-mcp-service-layer.md](archive/feature-mcp-service-layer.md) | Completed | None |
| 2 | [feature-mcp-http-surface.md](archive/feature-mcp-http-surface.md) | Completed | feature-mcp-service-layer.md |
| 3 | [feature-mcp-tool-contract.md](archive/feature-mcp-tool-contract.md) | Completed | feature-mcp-http-surface.md |
| 4 | [feature-mcp-stdio-relay.md](archive/feature-mcp-stdio-relay.md) | Completed | feature-mcp-http-surface.md |
| 5 | [feature-mcp-docs-posture.md](archive/feature-mcp-docs-posture.md) (final) | Completed | all of the above |

## Completion Criteria

- [x] All five feature specs completed and archived
- [x] With `FORAGE_MCP_ENABLED` unset, the published image serves byte-for-byte what v1.5.0 serves except
      the additive contract 1.10.0 fields; `/mcp` answers 404
- [x] With it set, an MCP client lists exactly `search` and `retrieve` and calling each returns the same
      sanitized result, policy fields and error codes as the matching HTTP route for the same input
- [x] A request to `/mcp` with a non-allowlisted `Host` or `Origin` is refused, and so is a request
      without the token when one is set; each refusal is counted in `/metrics`
- [x] A stdio-only client works through the relay against a running Forage, with nothing but protocol
      messages on stdout
- [ ] `contract/mcp-tools.json` and its anchor ship in git, in the image and as Release assets, each copy
      checked against the anchor; contract **1.10.0** is closed with a golden and ruling (q)
      (git and image copies checked in CI; the Release-asset copy is checked by the `publish` job at the next tag)
- [x] `uv run pytest`, `uv run ruff check .`, `uv run ruff format --check .`, `uv run pyright` all green

## Notes

- **Completed 2026-12-28:** guarded run, 20/20 stories in 27 attempts and 59 sessions; PR #71. Epic-wide validation found one critical (relay log filter, fixed in `e7bd9cc`); the doc-drift warnings were fixed on the branch before merge.

### Owner rulings (2026-12-27, plan-epic session)

1. **Next Tier 4 area is T4.2**, before T4.3 egress proxy.
2. **The official `mcp` Python SDK (2.x) is approved as an optional extra** (`mcp`), pinned through
   `uv.lock` and covered by `dependency-audit.yml`. It brings 9 new transitive packages (attrs,
   cryptography, jsonschema, jsonschema-specifications, opentelemetry-api, pyjwt, referencing,
   rpds-py, sse-starlette); measured 2026-12-27 with `mcp==2.4.1`.
3. **Topology:** Streamable HTTP mounted in-process at `/mcp`, calling the same shared functions as the
   HTTP routes. stdio is a thin relay that forwards to `/mcp` and loads no model. This reverses the
   vision's "stdio first": `/mcp` lands first because the relay needs it.
4. **Image:** the published image installs the `mcp` extra; `/mcp` exists only with
   `FORAGE_MCP_ENABLED=1` (invalid value refuses boot), like the `/extract` gate. Off by default.
5. **Schema governance:** tool input/output schemas are generated from the same Pydantic models as the
   HTTP routes, exported to `contract/mcp-tools.json` with a committed sha256 anchor, drift-gated like
   `openapi.yaml`, and versioned by the one `contract_version`. Every MCP tool must mirror an HTTP route
   (test-enforced). `/extract` (file upload) is not exposed over MCP.
6. **Auth:** enabling MCP without `FORAGE_API_TOKEN` is allowed, with a boot WARNING (the HTTP API's
   posture: private network first, token optional). Host/Origin validation is always on.

### Contract

One held MINOR, **1.10.0**, opened by spec 2 (`/health` `capabilities.mcp`, `/metrics` `mcp` section,
GOVERNANCE ruling (q)), extended by spec 3 (`mcp-tools.json` as a governed artifact), and closed by spec
5. `pipeline/contract.py` is a hashed source: every edit is a `sanitizer_revision` rotation recorded in
`docs/bootstrap-notes.md` and the GOTCHAS table. Keep its edits to the opening story (spec 2) and the
closing story (spec 5); put no continuation lines in between unless a shape moves.

### Sizing

Every spec is size L (GOTCHAS: "Size Forage feature specs L, not M, for autonomous runs"; the suite
takes ~9 minutes).

### Out of scope for the epic

MCP traffic controls for *other* MCP servers (T5.1); `/extract` over MCP; MCP resources, prompts,
sampling or elicitation; OAuth (only if remote use appears); browse tools (T4.4/T4.5 add them later
through this surface); a PyPI package for the relay.
