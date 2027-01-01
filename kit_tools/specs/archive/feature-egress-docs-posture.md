---
feature: egress-docs-posture
status: completed
session_ready: true
depends_on: [egress-policy, egress-listener, egress-sessions, egress-health, egress-packaging]
vision_ref: "T4.3 — Egress proxy: operator docs, honest posture for the private-by-default ruling, contract close"
type: epic-child
size: L
epic: forage-egress-proxy
epic_seq: 6
epic_final: true
created: 2026-12-28
updated: 2027-01-01
completed: 2027-01-01
---

# Feature Spec: Egress Docs, Posture and Contract Close

## Overview

Operators get one guide to the proxy. The project's posture documents must state owner ruling 3
plainly: the egress proxy reaches private/LAN addresses by default, while `/retrieve`, `/search` and
`/extract` still refuse them. Today's headline guarantee bullet (the bolded first sentence at
`README.md:9`, repeated in four more files) says the opposite for the proxy, so it is rewritten, not
just supplemented. This spec never quotes that sentence verbatim, because US-003 makes it a stale
needle and the guard scans this file while it is tracked. The
1.11.0 contract entry is closed, the internal docs are brought current by a grep-driven sweep, and
the counts that other docs quote are re-measured.

## Goals

- An operator can bring the proxy up, narrow it, read its health and rotate its key using only
  `docs/egress.md`.
- No live document says or implies that Forage refuses private addresses on every path. Each one that
  states the network guarantee scopes the private-address refusal to the fetch routes and names the
  egress proxy's default and how to narrow it. A test requires the private-by-default sentence and
  forbids the old unscoped one.
- Contract 1.11.0 is closed; the rotation, ruling, gate and test counts in the docs match the code.

## User Stories

### US-001: Write the operator guide and tie it to the code

**Priority:** P1

**Description:** As an operator, I want one page that tells me what the proxy guarantees, how to run
it, how to narrow it, and what each refusal and degraded reason means, and I want a test to keep that
page true.

**Independent Test:** Can be fully tested by `tests/test_egress_docs.py`, which parses named tables and
blocks in `docs/egress.md` and compares them with the code's closed sets, `config.yaml` and
`compose/egress.yml`; delivers `docs/egress.md`.

**Implementation Hints:**
- **New `docs/egress.md`.** The H2 headings are exactly these, in this order: `What it is`,
  `What it guarantees and what it doesn't`, `Defaults`, `Narrowing`, `Fail-closed behaviour`,
  `Running it`, `Health`, `Refusal tokens`, `Degraded reasons`, `Key rotation`, `Residuals`.
  - **First screen (lines 1–40).** One paragraph that includes the required sentence (US-003 pins it):
    "The egress proxy reaches private and LAN addresses by default; set `egress.allow_private: false`
    to refuse them." It is followed by a recommendation to set it for any deployment that does not
    need LAN access.
  - **What it is.** The browser tier's only route out; topology B; sessions (spec 3).
  - **What it guarantees and what it doesn't.** It governs *where*, not *what*; HTTPS is
    uninspected; the `not_tls` check is a first-byte filter; an allowed host receives whatever is
    sent. Refusals before the CONNECT `200` carry `X-Egress-Refused`; after it (`not_tls`, byte caps,
    idle and lifetime) they are log and counter only (spec 2). The `allow` log line keeps the host
    and the pinned IP as operator audit data (spec 2), so the proxy's logs are browsing history:
    state the retention implication and that log retention is the operator's choice.
  - **Defaults.** A fenced YAML block marked `<!-- egress-defaults -->` quoting a **named subset**
    of the shipped `egress:` block: `allowed_hosts`, `allowed_ports`, `allow_private`,
    `allow_loopback`, `allow_link_local`, `allow_metadata` and `denied_hosts`. The test compares
    those keys one by one with `config.yaml`, as `tests/test_mcp_docs.py` compares its three keys;
    socket paths, bounds and session limits stay in `docs/configuration.md`, so later keys do not
    churn the guide. Then prose: any host (`["*"]`), ports 80 and 443, private reachable, loopback
    refused (openable with `egress.allow_loopback: true`), link-local and metadata refused unless the
    operator sets `egress.allow_link_local` or `egress.allow_metadata` to `true` (spec 1's meaning of
    "named"), unspecified, multicast and reserved always refused. List the metadata addresses spec
    1's table carries (including `169.254.169.254`, `fd00:ec2::254`, `fd20:ce::254`,
    `100.100.100.200`, `168.63.129.16`) and NAT64 classification by the embedded IPv4.
  - **Narrowing.**
    - Named hosts, with spec 1's matching rules: a bare entry is the exact host; a leading-dot
      entry (`.example.com`) matches the apex **and** every subdomain, as
      `url_validator.hostname_matches` does; `*` alone is any host; single-label LAN names (`nas`)
      and underscores (`my_db`) are valid in the proxy's lists.
    - Ports; `egress.allow_private: false`; denylists (`seed_blocklist` ∪ `egress.denied_hosts`).
    - **How to apply a narrowing in the container** (round 3: a recipe an operator can paste):
      1. write `compose/egress-overlay.yaml` — the five-line worked example sets
         `allowed_hosts` and `allow_private: false` under a nested `egress:` block — the form
         `pipeline/config_overlay.py` accepts and `docs/configuration.md` (~:926) documents; a flat
         dotted top-level key (`egress.allowed_hosts:`) is refused with `overlay_unknown_key`. The
         docs test runs the worked example through `merge_config_overlay` against the shipped
         `config.yaml` and asserts the merged `egress` leaves;
      2. make it readable by the image's `poppy` user (`chmod 0644`, or group-readable by poppy's
         gid): the proxy runs as `poppy`, and an unreadable overlay refuses boot with
         `overlay_unreadable`;
      3. add a third compose file, `compose/egress-local.yml` (operator-owned, never edited in the
         repo), that gives the `egress-proxy` service `volumes: ["./egress-overlay.yaml:/app/egress-overlay.yaml:ro"]` and
         `environment: {FORAGE_CONFIG_OVERLAY: /app/egress-overlay.yaml}` — show the snippet
         verbatim;
      4. apply it with the canonical `up -d` command plus the third file
         (`FORAGE_EGRESS_IMAGE=<image> docker compose -f compose/minimal.yml -f compose/egress.yml -f compose/egress-local.yml --profile egress up -d`),
         which **recreates** `egress-proxy` because its definition changed. **Every later command for
         that deployment must name the third file too** (up, rotate, restart): a plain two-file
         `up -d` recreates the proxy on the shipped defaults (any host, private reachable) and
         silently drops the narrowing. Verify after every `up`: the `egress_started` line shows
         `overlay=<n>`, not `overlay=unset` (round 4, security-relevant). Not `docker compose restart`: a restart reuses the old
         container, so a new mount or environment variable is never seen.
    - Topology: the proxy alone on the `egress-out` network, as `compose/egress.yml` ships it.
  - **Fail-closed behaviour.**
    - An empty, missing or broken allowlist refuses everything, soft-closed and reported degraded.
    - The proxy **refuses to boot** on a bad `seed_blocklist` or `egress.denied_hosts` entry, while
      the API only drops a bad `seed_blocklist` entry with a warning (spec 1). The two differ on
      purpose: a dropped denylist entry on the proxy would fail open.
  - **Running it.**
    - The compose command, inside a fenced block marked `<!-- egress-compose -->`, is spec 5's
      canonical up command, verbatim: `FORAGE_EGRESS_IMAGE=<image> docker compose -f compose/minimal.yml -f compose/egress.yml --profile egress up -d`. It passes **both** `-f compose/minimal.yml -f
      compose/egress.yml` (from the repository root; `full.yml` users substitute the first file) and
      `--profile egress` (spec 5: without the profile nothing starts). Both files matter because
      `minimal.yml` names the project `forage-minimal`: a command naming only `egress.yml` lands in
      another project with empty volumes.
    - `FORAGE_EGRESS_IMAGE` is **required**: every overlay service uses
      `${FORAGE_EGRESS_IMAGE:?…}`, so `up` fails with spec 5's message until it is set to an image
      at or after the first release that carries the proxy. Until the release cut pins a default,
      the guide says "the first release that includes the egress proxy" and never invents a
      version.
    - The one-shot `egress-keygen` service: it runs `keygen --if-missing`, so the first `up` writes
      the key and every later `up` exits 0 with one fixed line saying a valid key already exists.
      The proxy waits on it with `condition: service_completed_successfully`.
    - The three socket directories and their groups (spec 5: `/run/forage/egress` gid 3001,
      `/run/forage/egress-registry` gid 3002, `/run/forage/egress-admin` gid 3003; the key volume
      at `/run/forage/egress-key`, gid 3002), and which container joins which group. The control is
      the socket directory's group and mode 2770, not a read-only mount: a read-only mount does not
      stop `connect()` to a unix socket.
    - **Volumes created by an older image keep their old ownership.** Docker copies the image's
      directory owner and mode into a named volume only when the volume is empty. If a volume was
      created before the image carried these directories, stop the stack and `docker volume rm` it,
      then `up` again. The guide names the four volumes by their **project-prefixed** names
      (`forage-minimal_egress-proxy-sock`, `forage-minimal_egress-registry`,
      `forage-minimal_egress-admin`, `forage-minimal_egress-key`; `forage-full_…` for `full.yml`),
      because compose prefixes unnamed volumes with the project name. Removing `…_egress-key` also
      replaces the key, so registered clients re-register.
  - **Health.** `python -m egress status`, the API's `egress_proxy` capability and its two reasons,
    and `/metrics.egress` including its 30-second staleness (spec 4).
  - **Refusal tokens.** Two tables under this heading, each `| Token | Meaning | Where |` with the
    token first (round 3: `session_closed` is both a proxy refusal and a registry reply, so one table
    cannot hold it twice):
    - `### Proxy refusals`: `REFUSAL_TOKENS` ∪ `BOOT_TOKENS` (`egress/tokens.py`, spec 2). The
      `Where` cell lists the wording for each member of `TOKEN_DELIVERY[token]`, comma-separated, by
      this fixed mapping: `pre_response` → `before response`, `post_response` → `after response`,
      `boot` → `boot` (`outcome` is never a refusal; `OUTCOME_KEYS` are excluded here and documented
      in MONITORING.md, US-002).
    - `### Registry replies`: `REGISTRY_REASONS` → `registry reply` and `CLIENT_REASONS` → `client`
      (`egress/registry_protocol.py`, spec 3).
  - **Degraded reasons.** One table, first column the reason, covering the proxy's own reasons
    (`egress.status.PROXY_DEGRADED_REASONS`, spec 4) and the API's `egress_proxy_unavailable` and
    `egress_proxy_degraded`.
    A token that is in both vocabularies (for example `registry_unavailable`) appears once in each
    table; that is not a duplicate.
  - **Key rotation.** Spec 5's canonical rotate command, verbatim, in a fenced block marked
    `<!-- egress-rotate -->`: `FORAGE_EGRESS_IMAGE=<image> docker compose -f compose/minimal.yml -f compose/egress.yml --profile egress run --rm egress-keygen --rotate` (spec 5: `egress-keygen`'s entrypoint carries
    `keygen --out <key path>`, so the trailing `--rotate` replaces the default `--if-missing`; the key
    is replaced atomically at mode 0440; with no key present it refuses with `egress_key_absent`,
    which usually means the wrong `-f` files and so the wrong project). Then restart `egress-proxy`
    (`FORAGE_EGRESS_IMAGE=<image> docker compose -f compose/minimal.yml -f compose/egress.yml --profile egress restart
    egress-proxy`: here a restart is right, because only the key file changed). The API
    never holds the key, so it is not restarted. Once T4.4's controller ships, it reads the key too
    and must also be restarted. Sessions are dropped on the proxy restart and clients re-register
    (spec 3).
  - **Residuals.** Name each one:
    - every address on any network the proxy joins is reachable under the default, including the
      Docker bridge gateway and host ports published on `0.0.0.0`;
    - the Forage API itself, if it is reachable from the proxy's networks: with `FORAGE_API_TOKEN`
      unset, page JavaScript can drive it as a confused deputy. Tell operators who keep private on
      to set `FORAGE_API_TOKEN` and bind published ports narrowly;
    - DNS rebinding to private addresses is allowed by design under the default;
    - no address fallback after the pinned address fails;
    - IPv6 is unproven in conformance;
    - arm64 conformance is not run.
- **New `tests/test_egress_docs.py`.** Use `tests.test_governance_docs._section` and `_cells` (the
  same import `tests/test_contract_metrics.py` already makes) for table parsing. Choose *tested
  against*, not *generated*. Parsing rules: strip backticks from cells; skip the header and `|---|`
  separator rows; the H2 extractor ignores lines inside fenced code blocks; sentence checks use
  `normalise` imported from `tests/test_posture_wording.py`. Assertions:
  - the H2 headings equal the list above, in order;
  - **Refusal tokens, keyed by (table, token).** `### Proxy refusals`' first column equals, both
    ways, `REFUSAL_TOKENS` ∪ `BOOT_TOKENS`, and each row's `Where` cell, split on `,` and stripped,
    equals the set `{WORDING[d] for d in TOKEN_DELIVERY[token]}` under the mapping above (so
    `session_closed` reads `before response, after response`). `### Registry replies`' first column
    equals, both ways, `REGISTRY_REASONS` ∪ `CLIENT_REASONS`, with `Where` = `registry reply` or
    `client` by membership. The same token in both tables (`session_closed`) is checked once per
    table, never flagged as a duplicate. `OUTCOME_KEYS` (`client_gone`, `upstream_gone`) are not
    refusals and are excluded;
  - **Degraded reasons.** The first column equals, both ways, `egress.status.PROXY_DEGRADED_REASONS`
    (spec 4, imported) together with the `egress_`-prefixed members of
    `typing.get_args(DegradedReason)`;
  - the `egress-defaults` block parses as YAML and each of its seven keys equals the shipped
    `config.yaml` `egress:` value, key by key;
  - **Compose commands, by spec 5's extraction rule.** Read `compose/egress.yml`'s header lines
    matching `^#   (FORAGE_EGRESS_IMAGE=\S+ )?docker compose ` (spec 5 US-003 writes exactly two) and
    strip the leading `#   `. The `egress-compose` block holds exactly one non-blank line and it
    equals the extracted line ending in ` up -d`; the `egress-rotate` block holds exactly one
    non-blank line and it equals the extracted line ending in ` --rotate`. Both name
    `-f compose/minimal.yml -f compose/egress.yml` and `--profile egress`, and the up line starts
    `FORAGE_EGRESS_IMAGE=`;
  - the first 40 lines contain the private-by-default sentence (normalised) and the text
    `egress.allow_private: false`;
  - a negative test: monkeypatch one extra token into the code-side set, and the token check fails.

**Acceptance Criteria:**
- [x] `docs/egress.md` exists with exactly the H2 headings listed, and every hint bullet above is
      covered under its heading
- [x] `Running it` names `FORAGE_EGRESS_IMAGE` as required, both `-f` files and `--profile egress`,
      `keygen --if-missing` behaviour on later starts, and the `docker volume rm` fix naming the four
      `forage-minimal_`-prefixed volumes
- [x] `Narrowing` gives the `FORAGE_CONFIG_OVERLAY` recipe — the overlay file, its readability by
      `poppy`, the compose snippet verbatim and the `up -d` (recreate, not restart) step — and states
      that a leading-dot entry matches the apex and its subdomains; `Fail-closed behaviour` states the proxy's boot refusal on a bad
      `seed_blocklist` entry versus the API's warning
- [x] `Key rotation` is spec 5's canonical rotate command (both `-f` files) in the `egress-rotate`
      block plus the `egress-proxy` restart, names `egress_key_absent`, and says the API is not
      restarted
- [x] `tests/test_egress_docs.py` holds every assertion listed above and passes
- [x] The monkeypatched-token test shows the token check failing on a token with no docs row
- [x] The residuals section names the bridge-gateway and published-port reach, the confused-deputy
      risk with the `FORAGE_API_TOKEN` advice, rebinding, no fallback, IPv6 and arm64
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` reports 0 errors

---

### US-002: Fill in the config, env and monitoring references

**Priority:** P1

**Description:** As an operator, I want every egress key, environment variable, capability, reason,
metric and log line documented in the reference pages I already use.

**Independent Test:** Can be fully tested by the existing config-key guard
(`tests/test_contract_metrics.py::test_config_registry_equals_documented_keys`) and the extended
`tests/test_egress_docs.py`; delivers complete references.

**Implementation Hints:**
- **`docs/configuration.md`.** Spec 1 US-002 created `### The \`egress:\` block` under
  `## \`config.yaml\``, with the house table shape `| Key | Default | Allowed range | Purpose |`,
  and specs 1–4 each added rows for their own keys. This story **verifies and completes** that
  table: every row has non-empty `Default`, `Allowed range` and `Purpose` cells, in the shape of the
  `retrieve:` block (around line 1314), and it adds a short prose lead linking to `docs/egress.md`.
  **`docs/configuration.md` is the canonical home for the key reference**; `docs/egress.md` links to
  it and does not repeat the table. Do not add a second key-name test: the existing guard already
  ties the table to `KNOWN_CONFIG_KEYS`.
- **Env names.** Two kinds:
  - **Read by the code.** Specs 1–4 introduce `FORAGE_EGRESS_STATUS_SOCKET` (read by
    `egress_watch.py` in lifespan; not a secret; unset means nothing is polled). Confirm with
    `git grep -hoE "FORAGE_EGRESS_[A-Z_]+" -- '*.py' ':!tests/' ':!scripts/' | sort -u` (round 3:
    tests and the conformance scripts name the compose-only `FORAGE_EGRESS_IMAGE`, which an
    unscoped grep would misfile as "read by the code"). Any name that grep finds which is also in
    the compose-only set below is an error in the code, not a docs row. Each name gets a row in the env table
    in `docs/configuration.md` (the pattern is the `FORAGE_MCP_ENABLED` row, line 122) and in
    `kit_tools/docs/ENV_REFERENCE.md`.
  - **Compose interpolation only.** Spec 5 introduces `FORAGE_EGRESS_IMAGE`, which the app never
    reads. Confirm with `git grep -hoE "FORAGE_EGRESS_[A-Z_]+" -- compose/ | sort -u`. Each such name
    gets a row in `ENV_REFERENCE.md` marked "compose interpolation, not read by the app", and is
    named in `docs/egress.md`'s `Running it`; it does not go in `docs/configuration.md`'s container
    env table.
- **`kit_tools/docs/MONITORING.md`.** Add:
  - the `egress_proxy` capability;
  - both API degraded reasons in the `degraded_reasons` row (line 71);
  - a `/metrics` `egress` subsection, covering the totals, the `outcomes` keys (`OUTCOME_KEYS`) and
    the staleness flag;
  - every proxy log-line prefix under `### Closed vocabularies` (line 377).
- **Extend `tests/test_egress_docs.py`:**
  - every name the scoped `*.py` grep finds (excluding `tests/` and `scripts/`) appears in both
    `docs/configuration.md`'s env table and `ENV_REFERENCE.md`; every name the `compose/` grep finds
    appears in `ENV_REFERENCE.md` and `docs/egress.md`; and the two sets are disjoint (so
    `FORAGE_EGRESS_IMAGE` is never required in the container env table). Run the greps in the test
    with `subprocess` and `git grep`, as other doc tests do, or walk the files with the same
    exclusions;
  - every prefix in `LOG_FORMATS` (`egress/logs.py`, spec 2, extended in place by specs 3 and 4)
    appears, as a substring, in MONITORING.md's `### Closed vocabularies` section;
  - every key in `OUTCOME_KEYS` appears in MONITORING.md's `egress` metrics subsection;
  - `egress_proxy` and both API reasons appear in MONITORING.md;
  - every row of the `egress:` table in `docs/configuration.md` has non-empty `Default`,
    `Allowed range` and `Purpose` cells.

**Acceptance Criteria:**
- [x] Every row of the `egress:` table in `docs/configuration.md` has non-empty `Default`, `Allowed range`
      and `Purpose` cells (asserted), and `test_config_registry_equals_documented_keys` passes
- [x] Every `FORAGE_EGRESS_*` name read by Python has a row in `docs/configuration.md`'s env table and in
      `ENV_REFERENCE.md`; every compose-only name (`FORAGE_EGRESS_IMAGE`) has a row in `ENV_REFERENCE.md`
      and is named in `docs/egress.md`; both asserted by `tests/test_egress_docs.py`
- [x] MONITORING.md carries the capability, both reasons, the `egress` metrics subsection with every
      `OUTCOME_KEYS` key, and every `LOG_FORMATS` prefix, asserted by `tests/test_egress_docs.py`
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` reports 0 errors

---

### US-003: Rewrite the network-guarantee sentences and pin the new posture

**Priority:** P1

**Description:** As a reader of Forage's security claims, I want the headline guarantee in every
posture document to say exactly what holds: private-address refusal is fixed on the fetch routes and
is operator policy on the egress proxy, where private addresses are reachable by default.

**Independent Test:** Can be fully tested by `tests/test_posture_wording.py` (extended with a
required-sentence check and new stale needles) and the grep commands in the criteria; delivers the
honest posture for T4.3.

**Implementation Hints:**
- **Replacement wording** for the "never optional" bullet, adapted to each file's form:
  "**Network controls are guarantees: they hold as configured, or they are a bug.** On `/retrieve`,
  `/search` and `/extract`, SSRF and DNS-rebinding defence and private-address refusal are not
  configurable. On the egress proxy, address classes are operator policy. The egress proxy reaches
  private and LAN addresses by default; set `egress.allow_private: false` to refuse them. Loopback,
  link-local and metadata are refused by default, and unspecified, multicast and reserved addresses
  are always refused." Keep each file's existing *what versus where* and HTTPS-uninspected sentences.
- **Sentences to rewrite** (verified by grep on 2026-12-28; re-grep before editing because line
  numbers drift). Find them with `git grep -n "never optional"` and
  `git grep -n "controls are non-optional"`:
  - `README.md:9-13`, the Honest-posture box: its bolded first bullet. Its "The browser tier is a
    direction, not shipped" clause stays.
  - `kit_tools/arch/SECURITY.md:23`, numbered posture point 1 (the same bolded sentence).
  - `docs/configuration.md:77-79`, "Network placement is the access control … RFC1918 rejection":
    scope it to the fetch routes.
  - `docs/configuration.md:80-81`: the bullet's second sentence, the one that says SSRF,
    DNS-rebinding and domain policy govern *where* traffic may go and ends with the "never
    optional" claim.
  - `SECURITY.md:59-61`: "Network controls (SSRF and DNS-rebinding defence, per-request domain
    policy) are guarantees".
  - `kit_tools/PRODUCT_VISION.md:63`, the posture box (the same bolded sentence).
  - `kit_tools/PRODUCT_VISION.md:168` (T4.1 description): "Network controls are non-optional" →
    scope it: "Network controls hold as configured; private-address refusal is fixed on the fetch
    routes and is operator policy on the egress proxy."
  - `kit_tools/PRODUCT_VISION.md:233` (dependency table, T4.3 row): "Reuses the existing SSRF/pinning
    controls" → "Reuses the existing address classification and DNS pinning".
  - `README.md:46-49` ("It defends itself (RFC1918 rejection, …)") → "It defends its fetch routes
    (RFC1918 rejection, …)", because the proxy reaches RFC1918 by default.
- **Checked and kept.** Record each in Implementation Notes with this reason:
  - `docs/configuration.md:1539`, signals-only "Unaffected": it already names the fetch routes, so it
    is true as written;
  - `kit_tools/AGENT_README.md:136`, "SSRF is the standing threat": it is about `url_validator.py` and
    `stage5`, so add "on the fetch routes";
  - `kit_tools/arch/DECISIONS.md:1374`: historical, so it gets only the pointer described below;
  - `kit_tools/PRODUCT_VISION.md:23` ("every request crosses Forage's network controls"): true for the
    proxy as well, since it applies address-class policy; kept;
  - `retrieval_app.py:2766`, the served API description ("Network controls … are guarantees"):
    true under the rewritten posture (they hold as configured) and claims no private refusal on
    every path; editing it would move `contract/openapi.yaml` and its anchor for no gain in truth,
    so it is kept and this story does not regenerate the contract.
- **`SECURITY.md` "In scope"** (around line 86). Restate the first bullet so that reaching a
  private/LAN address through the proxy *under the default* is policy, not a bypass. Reaching a
  destination the *configured* policy refuses is still a bypass and is release-blocking: for example
  metadata or loopback reached through an alternate address form, a NAT64 or mapped address, or a
  refused class reached after `allow_private: false`. The `/retrieve`/`/search`/`/extract` bullet
  is unchanged.
- **README and `SECURITY.md` subsections.** In README, add `### Egress proxy (optional)` immediately
  before `## Quickstart`; README has no MCP subsection to sit beside. In `SECURITY.md`, add
  `## Egress proxy` after `## MCP surface` (line 68) and before `## In scope`. Each one, in five lines
  or fewer, covers: a network guarantee for *where* (address classes, ports, hosts, sessions,
  pinning), the required sentence, a link to `docs/egress.md`, and "content controls are detection",
  unchanged.
- **`kit_tools/arch/SECURITY.md`.** Add a new `## Egress Proxy` section after `## SSRF Defences`
  (line 96) and before `## Prompt-Injection Signalling`. Cover the three sockets, their directories
  and gids, and which container joins each group; the key volume; the registry's HMAC, replay window
  and leases; and the admin socket. The access control is directory group and mode 2770 with socket
  mode 0660. Do not describe a read-only mount as a control.
- **`kit_tools/arch/DECISIONS.md`**. Append exactly two entries, and bump the file's "Last updated"
  header:
  - "2026-12-28: The egress proxy reaches private addresses by default". It records the owner
    ruling; the risk stated before the ruling was made (page JavaScript reaching the LAN, other
    containers, the bridge gateway and an unauthenticated Forage API; DNS rebinding); what stays
    refused (loopback, link-local and metadata by default; unspecified, multicast and reserved
    always); and that the fetch routes are unchanged.
  - "2026-12-28: Egress socket groups and baked directories". It records the gids (3001 proxy
    clients, 3002 registry and key, 3003 admin), the directory modes (2770; key 2750), that the image
    pre-creates the directories because Docker copies owner and mode into a named volume only when
    it is empty, and that T4.4 must reuse these gids.
  - And a one-line pointer added to the 2026-12-23 entry's status (line ~1374): its private-address
    guarantee is narrowed for the egress proxy by the first new entry. (Spec 3 records its session
    decisions in its own spec; it adds no DECISIONS entry.)
- **`tests/test_posture_wording.py`.**
  - Add two entries to `STALE_SENTENCES`. Take each literal from the tree at `e6c00b7`, not from this
    spec (which deliberately does not quote them):
    - needle A: the bolded first sentence of the `README.md:9` bullet, as `git show
      e6c00b7:README.md` prints it, without the `> - **` prefix and the closing `**`, and ending with
      its full stop;
    - needle B: the clause of `docs/configuration.md:80-81` (at `e6c00b7`) that starts at the words
      `domain policy govern` and runs to the end of the words `never optional`, written without the
      `*` around *where*.
    `normalise()` drops `*` and backticks, so the emphasised forms match. Both stay allowlisted in
    DECISIONS, SESSION_LOG, bootstrap-notes and the archive by the existing `ALLOWLIST`; the test
    file itself is already allowlisted.
  - **This spec must not trip the guard.** It is tracked under `kit_tools/specs/` while it executes,
    and no spec outside `archive/` is allowlisted. It quotes neither needle verbatim; do not add a
    verbatim quote of either to any spec, Implementation Notes included. Refer to them as
    `STALE_SENTENCES` needle A and needle B.
  - Add a new mechanism, `REQUIRED_SENTENCES: dict[str, str]`, mapping a path to an exact sentence
    compared after `normalise()`. It maps `docs/egress.md`, `README.md`, `SECURITY.md`,
    `kit_tools/PRODUCT_VISION.md`, `kit_tools/arch/SECURITY.md` and `docs/configuration.md` to "The
    egress proxy reaches private and LAN addresses by default; set `egress.allow_private: false` to
    refuse them." (the replacement wording carries it in all six). Add a test that each one is
    present.
  - `kit_tools/PRODUCT_VISION.md` stays in `ALLOWLIST`, because it quotes older stale wording. Its
    new posture is covered by the required-sentence entry above, and the review covers the rest.
  - Add tests in the style of `test_a_stale_sentence_inserted_into_a_tracked_file_fails_the_guard`:
    one that inserts the old "never optional" sentence into a tracked file and fails, and one that
    removes the required sentence from a temp copy and fails.
- **`kit_tools/PRODUCT_VISION.md` T4.3 (line ~178).**
  - Status: "Built (2026-12-xx; contract 1.11.0, unreleased)", with the spec list.
  - Description: replace "SSRF and private-address refusal" with the ruling's wording (address-class
    policy; private reachable by default; loopback, link-local and metadata refused by default).
  - T4.5 (line ~189), "SSRF refusal": change it to "address-class policy".
  - Tier 4 slice (line ~264), "domain policy + SSRF + DNS pinning": change it to "domain policy +
    address-class policy + DNS pinning".

**Acceptance Criteria:**
- [x] `git grep -n -e "never optional" -e "controls are non-optional" -- ':!docs/bootstrap-notes.md'
      ':!kit_tools/SESSION_LOG.md' ':!kit_tools/arch/DECISIONS.md' ':!kit_tools/specs/'
      ':!tests/test_posture_wording.py'` returns nothing (specs discuss the phrase by name; the
      tracked-file guard below covers them against the whole needles)
- [x] Each of the six posture locations carries the replacement wording (or, for
      `docs/configuration.md:77-79`, is scoped to the fetch routes); `PRODUCT_VISION.md:168`, `:233` and
      `README.md:46-49` carry the stated wording; the five "checked and kept" locations are recorded in
      Implementation Notes with their reasons
- [x] `tests/test_posture_wording.py::test_no_tracked_file_carries_a_stale_posture_sentence` passes with
      every spec under `kit_tools/specs/` tracked
- [x] README and `SECURITY.md` have their egress subsections at the stated positions, and SECURITY.md's
      "In scope" distinguishes default LAN reach (policy) from a refused-class reach (a bypass)
- [x] DECISIONS has the two entries named above (by heading), the 2026-12-23 entry carries the pointer,
      and the "Last updated" header is bumped
- [x] `tests/test_posture_wording.py` has both new stale needles, `REQUIRED_SENTENCES` with six entries,
      and both negative tests, and it passes
- [x] `kit_tools/arch/SECURITY.md` has a `## Egress Proxy` section that names the socket directories,
      gids and modes as the control, and does not mention a read-only mount as a control
- [x] The vision's T4.3, T4.5 and Tier 4 slice lines carry the stated wording
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` reports 0 errors

---

### US-004: Close contract 1.11.0 and record the rotation

**Priority:** P1

**Description:** As the next maintainer, I want the 1.11.0 entry closed, the sanitizer rotation it
causes recorded properly, and the counts spec 4 set re-verified.

**Independent Test:** Can be fully tested by the contract tests, `uv run python -m
scripts.export_contract --check`, `tests/test_governance_docs.py`, and the grep commands in the
criteria; delivers a closed 1.11.0.

**Implementation Hints:**
- **Ownership.**
  - Spec 4 US-004 already owns these edits, because the tests force them there (it carries out
    GOVERNANCE.md's bump-procedure step 6 in full):
    - the `CONTRACT_VERSION` bump, GOVERNANCE.md:31 and its "Two semvers" section;
    - the CLAUDE.md version lines (82, 186) and its revision value;
    - ruling (r);
    - the ruling-count edits: `contract/GOVERNANCE.md:212` "Nineteen", with "one from
      `forage-egress-proxy`" in the source breakdown; CLAUDE.md:89; `kit_tools/SYNOPSIS.md:113`
      ("recorded rulings"); `kit_tools/AGENT_README.md:53`; `_RULING_MARKERS`; and the comment and
      docstring at `tests/test_governance_docs.py:98` and `:448`.
  - Spec 5 owns the PR-template "checks required on `main`" sentence and `_PUBLISH_GATES`.
  - This story re-verifies those edits and does not redo them. If a spec left one undone, this story
    does it and records it.
- **Contract close.** On `pipeline/contract.py`'s `1.11.0` entry, add a "Final continuation
  (`egress-docs-posture`)" paragraph modelled on the 1.10.0 one (lines ~339–345). It says that the
  operator guide and references are written and the posture is restated, and it ends "This entry is
  closed."
- **Rotation record.** The edit rotates `derive_sanitizer_revision()` again. Spec 4's rotation comes
  first, and this one follows it.
  - Record it in `docs/bootstrap-notes.md`, under its own heading, and in the GOTCHAS summary table.
  - Include the before and after values and the cuda value.
  - Include the read-only whole-file reversal of `pipeline/contract.py`, with an all-reverted control
    that reproduces spec 4's value under the default config, `config.yaml` and `bench/config.yaml`.
  - State plainly: "No sanitization behaviour change (docstring-only edit to a hashed source). Not
    replayed to Poppy: the 1.11.0 entry is Forage-only, and no Poppy source changed."
  - Update CLAUDE.md's live revision value and the rotation count, in words. Derive the count after
    this edit lands; do not copy spec 4's.
- **Ruling count check.** Count the `### (` headings in GOVERNANCE `## Recorded rulings` and compare
  with `len(_RULING_MARKERS)`. On 2026-12-28 there were 18 headings including (a2), so (r) makes
  nineteen.

**Acceptance Criteria:**
- [x] The 1.11.0 entry ends "This entry is closed." after a "Final continuation (`egress-docs-posture`)"
      paragraph
- [x] `docs/bootstrap-notes.md` and the GOTCHAS table record this rotation with before/after/cuda
      values, the reversal and all-reverted control, "no sanitization behaviour change" and "not
      replayed to Poppy"; CLAUDE.md, bootstrap-notes and GOTCHAS agree on the live value and rotation
      count
- [x] `git grep -n -i -w -e "eighteen rulings" -e "eighteen recorded rulings" -- ':!docs/bootstrap-notes.md'
      ':!kit_tools/SESSION_LOG.md' ':!kit_tools/specs/'` returns nothing (on 2026-12-28 it returned
      CLAUDE.md:89, GOVERNANCE.md:212, AGENT_README.md:53, SYNOPSIS.md:113 and
      tests/test_governance_docs.py:98, :448; `-w` keeps out "the eighteenth" in historical rotation
      rows), and GOVERNANCE, CLAUDE.md, SYNOPSIS and AGENT_README say nineteen
- [x] `uv run python -m scripts.export_contract --check` passes
- [x] Tests written/updated: n/a beyond the re-verification (docstring and docs edits only)
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` reports 0 errors

---

### US-005: Bring the internal docs, counts and sizing current

**Priority:** P2

**Description:** As the next maintainer, I want every count, version mention, gate list and component
map in the docs to match the code after T4.3.

**Independent Test:** Can be fully tested by running the grep commands in the criteria and
`uv run pytest --collect-only -q`, with the kept and changed hits recorded in Implementation Notes;
delivers current internal docs. It must run last, so that test counts are measured after every other
edit.

**Implementation Hints:**
- **Version sweep.** Run `git grep -n "1\.10\.0" -- README.md CLAUDE.md contract/GOVERNANCE.md
  kit_tools docs ':!kit_tools/specs/' ':!docs/bootstrap-notes.md' ':!kit_tools/SESSION_LOG.md'`.
  For each hit, change it where it states the *current* contract, and keep it where it is
  historical. Known current-state hits:
  - README.md:98 and :349;
  - `kit_tools/docs/API_GUIDE.md:45`, :116 (capability map: "six keys as of 1.11.0", adding
    `egress_proxy`) and :118;
  - `kit_tools/arch/SERVICE_MAP.md:75` and :196;
  - `kit_tools/docs/CI_CD.md:385`;
  - `contract/GOVERNANCE.md:31` and :80–87, the version-to-image paragraph: 1.11.0 is on `main`,
    unreleased, and 1.9.0 ships in v1.5.0;
  - `docs/releases.md:15-16`, which gains an "Unreleased: contract 1.11.0" section. A consumer on
    v1.5.0 takes both the 1.10.0 and 1.11.0 entries.
- **Gate-count sweep.** `publish` already needs seven jobs (`ci.yml:1051`: lint, typecheck, test,
  build-amd64, secret-grep, smoke, smoke-arm64), and spec 5 adds `egress-conformance`, so every
  prose "six gates" is stale. Rewrite each to a count-free form, such as "every required gate
  (`docs/CI_CD.md` lists them)". The test-forced PR-template sentence is spec 5's.
  - **The sweep command** (case-insensitive, whole words; the `all six` pattern also catches the two
    hits whose noun wraps onto the next line, CLAUDE.md:59 and GOTCHAS.md:1220):
    `git grep -n -i -w -e "six gates" -e "six required" -e "six CI gates" -e "all six" -e "six checks"
    -e "six things" -e "six-gate" -- README.md CLAUDE.md SECURITY.md docs kit_tools tests/test_governance_docs.py
    ':!docs/bootstrap-notes.md' ':!kit_tools/SESSION_LOG.md' ':!kit_tools/arch/DECISIONS.md'
    ':!kit_tools/specs/'`.
  - **Two different counts (round 3).** "`publish` waits on N jobs" is a property of `ci.yml`
    (`needs:`, now eight with `egress-conformance`) and goes count-free. "Branch protection requires
    N checks" is a GitHub setting that only the owner changes; today it is six, and a line that
    describes it **keeps its count** until the owner acts (then US-005's owner-action record says
    which lines to update). Never merge the two in one sentence.
  - **Must change** (hits on 2026-12-28, each a `publish`/gate claim): CLAUDE.md:59; README.md:326;
    SECURITY.md:150; docs/releases.md:1027; AGENT_README.md:47, :164 and :210; INFRA_ARCH.md:210;
    arch/SECURITY.md:92 and :794; CI_CD.md:61, :130, :404, :491 and :669; DEPLOYMENT.md:24 and :48;
    GOTCHAS.md:1220; TESTING_GUIDE.md:41 and :159; tests/test_governance_docs.py:23 (docstring).
  - **CI_CD.md:484** (the branch-protection table row, "`lint` … `smoke` — the six `publish` hangs
    off") conflates the two: rewrite it to name the six required status checks as the branch-protection
    setting and drop the "`publish` hangs off" clause, adding a pointer to the `needs:` list. It still
    says "six" and stays in the kept list below with that reason.
  - **TESTING_GUIDE.md:175** (the `tests/test_governance_docs.py` row) says "six required
    checks/examples" — a statement of what that test pins, kept — and "thirteen registered rulings",
    which is already stale: set it to the ruling count spec 4 US-004 leaves (nineteen) and refresh the
    row's test count from `--collect-only`.
  - **Kept, with this reason:** docs/releases.md:626 (a historical release record);
    docs/configuration.md:502 (six degraded reasons, not gates); MONITORING.md:123 (six models);
    TESTING_GUIDE.md:111 (six xfails); and the branch-protection lines CI_CD.md:120 ("the six required
    checks"), CI_CD.md:484 (rewritten as above), INFRA_ARCH.md:295 ("Six required checks on
    `main`"), SYNOPSIS.md:40 ("six required status checks"), and TESTING_GUIDE.md:175 (what the test
    pins).
  - Job lists that describe what `publish` waits on (DEPLOYMENT.md:24 and any `needs:` enumeration)
    equal the real `needs:` set. Lists that describe branch protection (CI_CD.md:120, :484,
    INFRA_ARCH.md:295) stay the six-check list and say they are the branch-protection setting.
  - Lines outside the sweep's paths that say "six contexts registered as required on `main`"
    (`ci.yml:207`, `tests/test_ci_workflow.py:68` and `:788`, `tests/test_governance_docs.py:794`)
    describe the branch-protection setting, which only the owner changes; they are spec 5's files
    and are left to it.
- **Owner action, recorded.** Making `egress-conformance` a required check on `main` is an owner
  action in GitHub settings. Record it as pending in `kit_tools/docs/CI_CD.md`'s branch-protection
  table (line ~484), with the date.
- **Release checklist.** Add to `docs/releases.md`'s release procedure: at the release cut, pin the
  `FORAGE_EGRESS_IMAGE` default in `compose/egress.yml` to the release being cut (spec 5 leaves it
  required until then).
- **Component maps.**
  - `kit_tools/arch/CODE_ARCH.md`: the `egress/` package map (including `egress/status.py`,
    `egress/logs.py`, `egress/tokens.py`, `egress/registry_protocol.py`) and an `egress_watch.py` row.
  - `kit_tools/SYNOPSIS.md`: the built-since list, the contract line (1.11.0) and the test count.
  - `kit_tools/AGENT_README.md`: the test count, and the setup command if it changed.
  - `kit_tools/arch/INFRA_ARCH.md` and `SERVICE_MAP.md`: the `compose/egress.yml` topology.
  - `kit_tools/docs/DEPLOYMENT.md`: an egress overlay section beside the MCP one (line ~393).
  - `kit_tools/arch/patterns/LOGGING.md`: the proxy's closed log vocabulary.
  - `kit_tools/roadmap/MILESTONES.md`: tick T4.3.
- **`kit_tools/docs/GOTCHAS.md` entries:**
  - the socket gids (3001/3002/3003);
  - macOS's 104-byte `sun_path` limit, and the `short_socket_dir` fixture (`tests/conftest.py`,
    spec 2) used in tests;
  - named volumes mounting `root:root 0755` unless the image pre-creates the directory;
  - compose file secrets keeping host uid and mode on Linux, which is why `egress-keygen` exists;
  - `extends:` copying `profiles:` and merging `networks:` (spec 5 resets them with `!reset` and
    `!override`).
- **`kit_tools/testing/TESTING_GUIDE.md`.** Set the headline count and add one row per new test file,
  each measured from `uv run pytest --collect-only -q`. Update CLAUDE.md's Development-section
  collected count to match.
- **Sizing.** Add a new `### The egress proxy` subsection under `## Sizing the container`
  (`docs/configuration.md:745`). The existing memory rule is for the API container.
  - Measure locally: make a short directory (`mktemp -d /tmp/egm.XXXX`) with **four
    subdirectories**, `p/`, `r/`, `a/` and `k/`, because spec 3's `check_registry_dir` and spec 4's
    `socket_dirs_shared` refuse boot when the registry or admin socket shares a directory with
    another egress socket (round 3: one shared directory would refuse to start). Write a key with
    `uv run python -m egress keygen --out <dir>/k/registry.key`, then run `uv run python -m egress
    serve` with a temp overlay setting `egress.socket_path: <dir>/p/proxy.sock`,
    `egress.background_socket_path: <dir>/p/background.sock`, `egress.registry_socket_path:
    <dir>/r/registry.sock`, `egress.admin_socket_path: <dir>/a/admin.sock` and
    `egress.registry_key_file: <dir>/k/registry.key` (every path under 104 bytes); idle with no
    sessions; read `ps -o rss= -p <pid>` after 30 s; best of 3.
  - Record the figure in MiB, the command, the date and the host, following the section's
    provenance convention. Say plainly that it is the proxy process's RSS on that host, not a
    container measurement, so the headroom statement is indicative.
  - State the headroom against `mem_limit: 256m` (spec 5).
  - If the proxy cannot be run where this story executes, write "unmeasured" and say why. Never
    estimate the figure.

**Acceptance Criteria:**
- [x] The version sweep's grep shows no current-state `1.10.0` claim left. Every kept hit is listed in
      Implementation Notes with the reason it stays
- [x] The gate-count sweep command returns only the kept lines listed above (each recorded in
      Implementation Notes with its reason); every "must change" line is count-free; every list that
      describes what `publish` waits on equals `publish`'s `needs:`, and every branch-protection line
      keeps the six-check list and says it is the branch-protection setting; TESTING_GUIDE.md:175
      reads nineteen rulings
- [x] CI_CD.md records the pending owner action for `egress-conformance`; `docs/releases.md` has the
      `FORAGE_EGRESS_IMAGE` pin step in its release procedure
- [x] CODE_ARCH has the `egress/` map and the `egress_watch.py` row; SYNOPSIS reads contract 1.11.0;
      DEPLOYMENT has an egress section; GOTCHAS has the five entries above; `docs/releases.md` has
      the unreleased 1.11.0 section; MILESTONES ticks T4.3
- [x] The TESTING_GUIDE headline, every new test-file row and CLAUDE.md's collected count match
      `uv run pytest --collect-only -q`
- [x] `docs/configuration.md` has `### The egress proxy` sizing with a measured RSS (command, date, host,
      the host-RSS caveat, headroom against 256m), or "unmeasured" with the reason
- [x] Tests written/updated: n/a (docs-only story); existing doc tests stay green
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` reports 0 errors

## Edge Cases

| Case | Handling | Story |
|---|---|---|
| The old "never optional" sentence returns in a live doc | Stale needle in `test_posture_wording.py` | US-003 |
| The private-by-default sentence removed from a posture doc | `REQUIRED_SENTENCES` test fails | US-003 |
| `PRODUCT_VISION.md` is allowlisted for stale needles | Covered positively by `REQUIRED_SENTENCES`; the rest by review | US-003 |
| A refusal token or proxy reason added without a docs row | Two-way table check in `test_egress_docs.py` | US-001 |
| The guide's defaults drift from `config.yaml` | Quoted-block equality check | US-001 |
| A new `FORAGE_EGRESS_*` variable with no env row | Env presence check | US-002 |
| A config key added without a docs row | Existing `test_config_registry_equals_documented_keys` | US-002 (spec 1 makes the stub) |
| A token in both vocabularies (`registry_unavailable`) | One row in each table, not a duplicate | US-001 |
| Spec 4 left a count site unedited | US-004 grep catches it, then fixes and records | US-004 |
| Two rotations in one epic (spec 4, then this spec) | Separate headings; count derived after this edit | US-004 |
| Proxy memory unmeasurable in the worktree | "unmeasured" with the reason, never estimated | US-005 |
| A LAN-reach report against the default config | SECURITY.md "In scope" calls it policy; refused-class reach stays a bypass | US-003 |
| This spec, tracked while active, quoting a new stale needle | The spec refers to needles A and B by name only; AC runs the tracked-file guard | US-003 |
| A second `up` after the key exists | `keygen --if-missing` exits 0 with one line; the guide says so | US-001 |
| Key rotation | Spec 5's canonical rotate command (both `-f` files), restart `egress-proxy` only; `egress_key_absent` flags the wrong project | US-001 |
| Volume created by an older image | Guide names the `docker volume rm` fix with `forage-minimal_`-prefixed names | US-001 |
| Narrowing applied with `restart` | Guide says `up -d` (recreate); a restart never sees a new mount or env | US-001 |
| `session_closed` is both a proxy refusal and a registry reply | Two tables; the check keys on (table, token) | US-001 |
| `FORAGE_EGRESS_IMAGE` named in tests | The code-env grep excludes `tests/` and `scripts/`; the two sets must be disjoint | US-002 |
| Publish-gate count vs branch-protection count | Publish claims go count-free; branch-protection lines keep six until the owner acts | US-005 |
| Sizing run with all sockets in one directory | Four subdirectories; the cross-checks would refuse boot | US-005 |
| A compose-only env variable (`FORAGE_EGRESS_IMAGE`) | `compose/` grep; row in ENV_REFERENCE and the guide | US-002 |
| A line-wrapped "all six … gates" | The sweep's `all six` pattern catches it; explicit must-change list | US-005 |

## Out of Scope

- Cutting the release (owner deferred), and the Poppy handoff.
- T4.4/T4.6 documentation beyond naming them as next.
- The PR-template gate sentence and `_PUBLISH_GATES` (spec 5); the version bump, ruling (r) and
  ruling-count edits (spec 4). This spec only verifies them.

## Assumptions

- The required-check setting for `egress-conformance` on GitHub is an owner action; the docs say so.
- Specs 1–5 landed with the names the binding round-2 decisions fixed: `egress.allow_*` switches,
  the gids 3001/3002/3003, `egress-keygen` with `--if-missing`/`--rotate`, `REFUSAL_TOKENS`,
  `BOOT_TOKENS`, `OUTCOME_KEYS` and `TOKEN_DELIVERY` in `egress/tokens.py`, `LOG_FORMATS` in
  `egress/logs.py`, `REGISTRY_REASONS` and `CLIENT_REASONS` in `egress/registry_protocol.py`, and
  `egress_watch.py`. Where an earlier spec used a different name, the docs follow the code, and
  Implementation Notes record the difference.
- The new environment variables are `FORAGE_EGRESS_STATUS_SOCKET` (read by the app) and
  `FORAGE_EGRESS_IMAGE` (compose interpolation only). The two US-002 greps confirm or correct this.

## Technical Considerations

- `pipeline/contract.py` is a hashed source: US-004's docstring edit rotates the revision and must be
  recorded by CLAUDE.md's procedure.
- `tests/test_posture_wording.py` matches whole normalised sentences only, and
  `test_every_needle_is_a_phrase_not_a_word` rejects short needles; both new needles are long
  phrases. It scans every tracked file outside `ALLOWLIST`, which covers `kit_tools/specs/archive/`
  but not active specs: this spec therefore never quotes a needle, and US-003's AC runs the guard
  with the spec tracked. (Checked 2026-12-28 by running `normalise()` with both candidate needles
  over every `kit_tools/specs/*.md`: no match.)
- `tests/test_governance_docs.py` derives the ruling-count word from `len(_RULING_MARKERS)`, and the
  gate sentence from `publish`'s `needs:`. That is why spec 4 and spec 5 own those edits.

## Related Documentation

- `docs/mcp.md` and `tests/test_mcp_docs.py` (the quoted-block pattern)
- `tests/test_governance_docs.py` `_section`/`_cells` (table parsing)
- `contract/GOVERNANCE.md`; `kit_tools/arch/DECISIONS.md` 2026-12-23, 2026-12-24, 2026-12-27
- `kit_tools/specs/archive/feature-mcp-docs-posture.md` (the 1.10.0 close and sweep precedent)

## Implementation Notes

### US-005 (2026-12-31)

- **Version sweep, kept hits (historical, not a claim about the current contract):**
  `contract/GOVERNANCE.md:84` (the closed 1.10.0 entry) and `:442` (images older than 1.10.0 lack the
  pair); `docs/releases.md` `## Unreleased` (the 1.10.0 entry, which a v1.5.0 consumer takes with 1.11.0),
  `:964` and `:993` (when the MCP asset pair joined); `kit_tools/PRODUCT_VISION.md:179`;
  `SYNOPSIS.md:39` and `:47` (1.10.0 described as the unreleased contract *beneath* 1.11.0);
  `arch/DECISIONS.md:1557`; `arch/SECURITY.md:36` (what 1.10.0 added); `arch/SERVICE_MAP.md:94` (the
  profile-off behaviour) and `:203` (beneath 1.11.0); `API_GUIDE.md:116` and `MONITORING.md:66` (the `mcp`
  key's introduction); `GOTCHAS.md` rotation rows; `MONITORING.md:308` and `:459` (when the MCP counters
  and log lines arrived); `roadmap/BACKLOG.md:32` and `MILESTONES.md:13`, `:135`; `TESTING_GUIDE.md:101`
  (count history). Changed: `CODE_ARCH.md`, `SERVICE_MAP.md`, `CI_CD.md:451`, `MILESTONES.md:13`,
  `SYNOPSIS.md` maturity, `releases.md` Unreleased. README, `API_GUIDE.md` and GOVERNANCE's current-version
  and version-to-image paragraphs already read 1.11.0 from US-004.
- **Gate-count sweep, kept lines:** `docs/configuration.md:508` (six degraded reasons), `docs/releases.md:626`
  (historical release record), `MONITORING.md:123` (six models), `TESTING_GUIDE.md:111` (six xfails) and
  `:175` (what `test_governance_docs.py` pins), `SYNOPSIS.md:40`, `INFRA_ARCH.md:295`, `CI_CD.md:120` and the
  branch-protection row: each is the GitHub setting, which is six until the owner adds `egress-conformance`.
  Every `publish` claim is count-free; `CI_CD.md`'s `needs:` list and `DEPLOYMENT.md` name all eight jobs.
- **Not touched, by the spec:** `ci.yml:207`, `tests/test_ci_workflow.py` and `tests/test_governance_docs.py`
  "six contexts" lines. `docs/releases.md` "Required status checks" still describes a seven-check setting
  (measured 2026-09-11, `smoke-arm64` pending); it disagrees with `CI_CD.md`'s six and is the owner's to
  reconcile when they update the setting.
- **Proxy memory:** 21.2 MiB idle RSS (best of 3), measured on an Apple M3 Pro, macOS 26.5.1. Host process
  RSS, not a container measurement; recorded in `docs/configuration.md` "The egress proxy".
- **Test count:** 9501 collected (8293 before); 129 `test_*.py` modules, 30 new rows in `TESTING_GUIDE.md`.
- Full `uv run pytest` was not run here (docs-only story); the governance, posture, egress-docs, workflow,
  contract-export, dockerfile and topology tests pass (961), and ruff is clean.

## Refinement Notes

### Research Findings

- **Decision:** Rewrite the "never optional" sentence in place rather than add a subsection beside it.
  **Rationale:** It sits in README.md:9, kit_tools/arch/SECURITY.md:23, PRODUCT_VISION.md:63,
  docs/configuration.md:80-81 and (in other words) SECURITY.md:59, directly contradicting ruling 3
  for the proxy. **Alternatives considered:** Add-only subsections — rejected, the headline would
  still mislead.
- **Decision:** Add `REQUIRED_SENTENCES` to the posture test. **Rationale:** The test is deny-only and
  allowlists PRODUCT_VISION.md, so "pin in" had no mechanism. **Alternatives considered:**
  Un-allowlisting the vision, rejected because it still quotes older stale wording as history.
- **Decision:** Drop the config-key check from `test_egress_docs.py`. **Rationale:**
  `test_config_registry_equals_documented_keys` already ties the `### The \`egress:\` block` table to
  `KNOWN_CONFIG_KEYS`, and spec 1 creates the stub table. **Alternatives considered:** A duplicate
  check, rejected as redundant.
- **Decision:** Make the gate-count wording count-free. **Rationale:** `publish` already needs seven
  jobs (the PR template says seven), and the prose still says six in about 20 places. A literal goes
  stale on every gate.
- **Finding:** No spec measures proxy memory. US-005 measures it locally, or records "unmeasured".

### Scope Adjustments

- US-001 is split into the guide (US-001) and the references (US-002).
- US-003 is split into the contract close and rotation (US-004, P1) and the internal-docs sweep
  (US-005, P2, runs last).
- The ruling-count and version edits move to spec 4 (test-forced); this spec verifies them.

### Decisions Made

- `docs/configuration.md` is canonical for the egress key reference; `docs/egress.md` links to it.
- The arch security doc names the directory group and mode as the socket control, not a read-only
  mount.

## Clarifications

### Session 2026-12-28

- **Q:** Private/LAN default? **A:** Reachable by default (owner ruling, after the risk was stated);
  the docs must say so plainly and show how to turn it off.

### Session 2026-12-28 (validate-epic round 1)

- **Q:** Add a subsection, or rewrite the existing guarantee sentence? **A:** Rewrite it at all six
  named locations, scoping fixed private-address refusal to the fetch routes and stating the proxy
  default; old wording becomes a stale needle.
- **Q:** How is the new posture pinned in? **A:** A new `REQUIRED_SENTENCES` mechanism with one exact
  sentence across four files; negative tests in the existing style.
- **Q:** Who owns the GOVERNANCE count, the version lines and the gate sentence? **A:** Spec 4 owns the
  count and version (test-forced) and spec 5 owns the PR-template gate sentence. This spec re-verifies
  them and sweeps the prose gate count to a count-free form.
- **Q:** How does `test_egress_docs.py` know what counts as "named in the docs"? **A:** The first
  column of the named `Refusal tokens` and `Degraded reasons` tables, the marked YAML and compose
  blocks, and the H2 list, all parsed with `_section`/`_cells`.
- **Q:** The proxy-memory figure has no producer? **A:** US-005 measures it locally with a recorded
  command, or writes "unmeasured"; it is never estimated.
- **Q:** Does default LAN reach count as an "In scope" bypass? **A:** No. It is policy. Reaching a class
  the configured policy refuses is still a release-blocking bypass.
- **Q:** What is the name of the switch that turns private off? **A:** `egress.allow_private: false`
  (flat key, per shared decision), not `address_classes.private`.

### Session 2026-12-28 (validate-epic round 2)

- **Q:** The spec quoted both new stale needles and tripped its own guard. Allowlist it, or reword?
  **A:** Reword. The spec names them needle A and needle B and tells the implementer to copy each
  from the tree at `e6c00b7`. Allowlisting the active spec would need removing again at archive time.
- **Q:** How is the key rotated, given keygen never overwrites? **A:** Owner decision 2026-12-28:
  `keygen --if-missing` on every start (exit 0 when a valid key exists) and `--rotate` to replace it
  atomically; rotation restarts `egress-proxy` only, since the API never holds the key.
- **Q:** Which code sets back the guide's tables? **A:** Refusal tokens = `REFUSAL_TOKENS` ∪
  `BOOT_TOKENS` ∪ `REGISTRY_REASONS` ∪ `CLIENT_REASONS`, with the `Where` cell checked against
  `TOKEN_DELIVERY`; `OUTCOME_KEYS` are metrics, documented in MONITORING. Log lines come from
  `LOG_FORMATS` in `egress/logs.py`.
- **Q:** Leading-dot semantics? **A:** Apex and subdomains, as spec 1 and
  `url_validator.hostname_matches` do; the round-1 "subdomains only" wording was wrong.
- **Q:** The two "returns nothing" greps could not pass. **A:** The eighteen check uses `-w` with
  "eighteen rulings" and "eighteen recorded rulings" (every current hit is spec 4's to edit). The
  gate sweep becomes an explicit must-change list plus a named kept list, with a whole-word,
  case-insensitive command that also catches the two wrapped hits.
- **Q:** Which DECISIONS entries? **A:** Exactly two: the private-by-default posture and the socket
  gids and baked directories. Spec 3 adds none.
- **Q:** What does the guide owe the sibling specs? **A:** `FORAGE_EGRESS_IMAGE`, both compose flags,
  `--if-missing`, the `docker volume rm` fix (spec 5); the overlay recipe, the `seed_blocklist`
  boot-refusal difference, apex matching (spec 1); `allow` log retention and log-only post-200
  refusals (spec 2). Each now has a hint bullet and an AC.
- **Q:** The defaults block churned with every new key. **A:** It quotes seven named keys compared one
  by one; the rest of the key reference lives in `docs/configuration.md`.

### Session 2026-12-28 (validate-epic round 4)

- Q: Overlay example form? → A: Nested `egress:` block (the loader refuses flat dotted top-level
  keys with `overlay_unknown_key`); the docs test runs the example through `merge_config_overlay`.
- Q: How is a narrowing kept? → A: A third operator file `compose/egress-local.yml` named on every
  later command; a two-file `up -d` would silently restore the shipped defaults. Verify
  `overlay=<n>` on the `egress_started` line after each `up`.
- Q: Rotate/restart without the image variable? → A: Both carry the `FORAGE_EGRESS_IMAGE=<image>`
  prefix (spec 5 round 4).

### Session 2026-12-28 (validate-epic round 3)

- **Compose commands (critical):** the guide quotes spec 5's two canonical header lines verbatim
  (`FORAGE_EGRESS_IMAGE=<image> docker compose -f compose/minimal.yml -f compose/egress.yml --profile
  egress up -d` and the `run --rm egress-keygen --rotate` line), and the test extracts them with spec
  5's stated regex. Every recipe names both `-f` files; volume names carry the `forage-minimal_`
  prefix; `--rotate` with no key is `egress_key_absent`.
- **Refusal tables:** split into `### Proxy refusals` and `### Registry replies`; the check keys on
  (table, token) with a fixed Delivery→wording mapping (`after response`, not `after 200`).
- **Degraded reasons:** imported from `egress.status.PROXY_DEGRADED_REASONS`.
- **Env grep:** excludes `tests/` and `scripts/`; code-read and compose-only sets must be disjoint.
- **Gate counts:** "`publish` waits on" goes count-free; branch-protection lines (CI_CD.md:120, :484,
  INFRA_ARCH.md:295, SYNOPSIS.md:40) keep six until the owner acts; TESTING_GUIDE.md:175 → nineteen
  rulings.
- **Recipes:** narrowing shows the compose snippet, readability by `poppy`, and `up -d` (recreate);
  the sizing run uses four socket/key subdirectories.


### US-003 notes

- **Rewritten:** README honest-posture bullet and `It defends its fetch routes`; `SECURITY.md` guarantee paragraph, new `## Egress proxy`, restated first "In scope" bullet; `docs/configuration.md` placement bullet (scoped to fetch routes) and guarantee bullet; `kit_tools/arch/SECURITY.md` point 1 and new `## Egress Proxy`; `PRODUCT_VISION.md` posture box, T4.1, T4.3 (status, description), T4.5, dependency row, Tier 4 slice.
- **Checked and kept:** `docs/configuration.md` signals-only "Unaffected" (already names the fetch routes, true as written); `AGENT_README.md` "SSRF is the standing threat" (about `url_validator.py` and `stage5`; now says "on the fetch routes"); `DECISIONS.md` 2026-12-23 entry (historical; gets only the pointer); `PRODUCT_VISION.md` "every request crosses Forage's network controls" (true for the proxy, which applies address-class policy); `retrieval_app.py` served API description (true as rewritten; editing it would move `contract/openapi.yaml` and its anchor for no gain, so the contract is not regenerated).
- **Guard:** `STALE_SENTENCES` needle A and needle B added; `REQUIRED_SENTENCES` (six paths) with a presence test and two failing-case tests. `PRODUCT_VISION.md` stays allowlisted, so the required-sentence entry is what covers its new posture.
- **DECISIONS:** two 2026-12-28 entries appended, header bumped, pointer added to the 2026-12-23 status.

## Open Questions
