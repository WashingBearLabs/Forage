---
feature: egress-policy
status: completed
session_ready: true
depends_on: []
vision_ref: "T4.3 — Egress proxy: destination policy, DNS resolution and pinning inside Forage"
type: epic-child
size: L
epic: forage-egress-proxy
epic_seq: 1
epic_final: false
created: 2026-12-28
updated: 2026-12-31
completed: 2026-12-31
---

# Feature Spec: Egress Policy — Config, Address Classes, Resolution and the Decision

## Overview

The proxy's whole security decision for one destination, as pure, hermetic code in a new `egress/`
package. Given a host, a port and (later) a session's denylist, it returns either
`Allowed(host, pin)` (the canonical host plus the pinned address to dial) or a closed refusal token. No sockets are opened here except DNS, which runs through an
injectable blocking lookup function on the resolver's own bounded thread pool. Spec 2 wraps this in a
listener; spec 3 supplies the session.

**The decision order.** This is the only numbering of the order; US-005 implements it and its tests
refer to these step numbers. Each step returns at its first refusal, with a closed token.

1. Config valid: `config.hosts` or `config.ports` is `Invalid` → `allowlist_invalid` / `ports_invalid`.
2. Port allowed → `bad_port`.
3. Host canonical (`egress.hostnames.canonical_host`, which wraps `url_validator.canonicalize_host`
   and also accepts ASCII names with `_`; a `%` scope id is refused) → `bad_host`.
4. Refused by spelling: a metadata name → `address_metadata`; `localhost`, `*.localhost` or `*.local`
   → `address_loopback`. Each applies only while its switch is off.
5. Host not denied by spelling (operator denylist ∪ session denylist) → `denied_host`.
6. Host allowed (`*`, or an allowlist entry matches) → `not_allowlisted`.
7. Resolve: a literal host is not looked up; a name is resolved, bounded in time → `dns_timeout` /
   `dns_failure`.
8. Every resolved address in a permitted class → `address_<class>`.
9. No resolved address equals an IP-literal denylist entry, comparing both sides expanded with their
   embedded IPv4 (`embedded_ipv4`) → `denied_host`.
10. Pin one address and return `Allowed(host=<canonical host>, pin=<Pinned>)`.

Steps 1–6 happen **before any DNS lookup**. A spelling refusal (step 4) outranks the denylist (step
5): a host on both reports `address_loopback` or `address_metadata`.

## Goals

- One pure function decides every destination, so spec 2 never re-implements a check.
- Owner rulings 2–4 hold by default:
  - any host, on ports 80 and 443;
  - private addresses are allowed;
  - loopback, link-local and cloud metadata are refused;
  - unspecified, multicast and reserved are always refused.
- An empty, missing or unparsable `egress.allowed_hosts` or `egress.allowed_ports` refuses every
  destination. `EgressConfig.degraded_reasons()` reports that state, and spec 4 surfaces it.
- A name that resolves to *any* refused address is refused, so a mixed DNS answer cannot smuggle
  loopback or metadata past the check.
- `url_validator.py` is not edited, so the sanitizer revision does not rotate in this spec.

## User Stories

### US-001: Extract the config-key registry and the file loader into a light module

**Priority:** P1

**Description:** As the proxy process, I need to read `config.yaml` plus `FORAGE_CONFIG_OVERLAY` with
the same known-key set as the API, without importing `retrieval_app` (torch, app construction).

**Independent Test:** Can be fully tested by running the existing config tests unchanged, plus a
subprocess test showing that `pipeline.config_load` imports neither `retrieval_app` nor `torch`.
Delivers a shared loader with no behaviour change to the API.

**Implementation Hints:**
- **New module `pipeline/config_load.py`.** It is not a hashed source, so do not add it to
  `_REVISION_SOURCES`. Move into it:
  - **`KNOWN_CONFIG_KEYS`.** Move the frozenset itself (`retrieval_app.py:532`). `retrieval_app`
    imports it back under the same name, so `retrieval_app.KNOWN_CONFIG_KEYS` stays a module global.
    `tests/test_app.py:~2685` monkeypatches that global, and `_warn_unknown_config_keys` must keep
    reading it.
  - **`load_config_file(path: Path) -> dict[str, Any] | None`.** The body of `_load_config` with
    the path passed in; `None` when the file does not exist. It **logs nothing**.
  - **`CONFIG_OVERLAY_ENV_VAR`** and **`apply_config_overlay(base, known_keys, environ) ->
    tuple[dict[str, Any], tuple[str, ...]]`.** The body of `_apply_config_overlay`, returning the
    merged mapping and the set keys. It **logs nothing**; `ConfigOverlayError` still propagates.
    `retrieval_app` imports the constant back under the same name.
  - **`policy_domain_entries_max_bytes_from_config(config) -> tuple[int, bool]`.** The
    `bounded_int(..., minimum=4096, maximum=1048576)` read at `retrieval_app.py:~2457–2468`, with
    `_DEFAULT_POLICY_DOMAIN_ENTRIES_MAX_BYTES` and the fallback. It returns `(value, fell_back)` and
    **logs nothing**; lifespan logs the existing `config_invalid_value` warning when `fell_back`.
    The proxy needs the same budget, and it cannot import the constant from `retrieval_app`.
  - **Nothing in `pipeline/config_load.py` logs.** The proxy (spec 2) keeps a closed log vocabulary,
    so every log line stays in the `retrieval_app` wrappers, which keep today's messages exactly.
- **`retrieval_app` keeps `_load_config`, `_apply_config_overlay` and `_warn_unknown_config_keys` as
  module-level functions.**
  - Lifespan calls them by global name (`retrieval_app.py:2415`), and about 25 tests monkeypatch
    `retrieval_app._load_config`.
  - `_load_config` keeps `Path(__file__).parent / "config.yaml"`, calls `load_config_file(that_path)`
    and on `None` logs today's `config.yaml not found` warning and returns `{}`. Do not move the path
    computation: from `pipeline/` it would resolve to `pipeline/config.yaml`.
  - `_apply_config_overlay` passes `retrieval_app`'s own `KNOWN_CONFIG_KEYS` global and `os.environ`,
    and logs today's `config_overlay_applied — keys=… count=…` line itself.
- **The bounded-reader guard moves with the read.** `test_config_registry_covers_every_reader`
  (`tests/test_contract_metrics.py:~1388`) asserts `("retrieval_app.py", "lifespan")` is a bounded
  reader, and the `policy_domain_entries_max_bytes` call at `retrieval_app.py:~2458` is lifespan's
  only `bounded_*` call. Replace that tuple entry with `("pipeline/config_load.py",
  "policy_domain_entries_max_bytes_from_config")` in this story. `_VARIABLE_KEY_READS` does not
  change (the read stays a literal key).
- Add `pipeline/config_load.py` to `_CONFIG_READER_MODULES` (`tests/test_contract_metrics.py:91`). It
  now reads `policy_domain_entries_max_bytes` by literal key, which the reader sweep must see.
- Pattern: `pipeline/config_bounds.py` (`bounded_int`) and `pipeline/config_overlay.py`
  (`read_overlay_file`, `merge_config_overlay`) are already light; import only from `pipeline.*`.

**Acceptance Criteria:**
- [x] `KNOWN_CONFIG_KEYS`, `load_config_file`, `apply_config_overlay` and
      `policy_domain_entries_max_bytes_from_config` live in `pipeline/config_load.py`, and
      `retrieval_app.KNOWN_CONFIG_KEYS is pipeline.config_load.KNOWN_CONFIG_KEYS`
- [x] `retrieval_app._load_config()` still returns the shipped `config.yaml` content. A test asserts it
      contains `seed_blocklist`, and `tests/test_corpus_harness.py`'s `_shipped_config() ==
      retrieval_app._load_config()` passes unchanged.
- [x] `tests/test_app.py`'s unknown-key test, which monkeypatches `retrieval_app.KNOWN_CONFIG_KEYS`,
      passes unchanged
- [x] `policy_domain_entries_max_bytes_from_config` returns `(65536, False)` for `{}`, `(4096, False)`
      and `(1048576, False)` at the bounds, and `(65536, True)` for 4095, 1048577, `True` and `"x"`.
      Lifespan still logs exactly one `config_invalid_value` warning for each fallback case, and
      `app.state.policy_domain_entries_max_bytes` is unchanged.
- [x] Importing and calling every `pipeline/config_load.py` function (including a missing file and an
      applied overlay) emits no log record (caplog at DEBUG); `retrieval_app`'s wrappers still emit
      today's `config.yaml not found` and `config_overlay_applied` lines
- [x] `test_config_registry_covers_every_reader` names `("pipeline/config_load.py",
      "policy_domain_entries_max_bytes_from_config")` in place of `("retrieval_app.py", "lifespan")`
      and passes
- [x] A subprocess test shows that `import pipeline.config_load` loads neither `retrieval_app` nor
      `torch` (`sys.modules` check)
- [x] `pipeline/config_load.py` is in `_CONFIG_READER_MODULES`, and no `_REVISION_SOURCES` entry changed
      (the sanitizer revision is unchanged)
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` reports 0 errors

---

### US-002: Create the `egress/` package and parse the operator's `egress:` config

**Priority:** P1

**Description:** As an operator, I want one `egress:` block in `config.yaml` (and the overlay) that
sets what the proxy may reach. I want safe defaults, a fail-closed reading of a broken allowlist and
loud boot refusals for anything else that is malformed.

**Independent Test:** Can be fully tested by calling `egress.config.egress_settings_from_config(config)`
on shipped, overridden, partial, empty and malformed inputs. Delivers the typed config every later
story reads, registered so that the existing config-registry tests stay green.

**Implementation Hints:**
- **Package.**
  - Create `egress/__init__.py` (docstring only), `egress/types.py` and `egress/config.py`.
  - Add `COPY egress/ ./egress/` to the `Dockerfile` beside `COPY pipeline/` (line ~184).
  - Add `egress` to the hatch wheel `include` list in `pyproject.toml` and to the copied-paths
    parametrize in `tests/test_dockerfile.py` (~:625).
  - No `egress/` file joins `_REVISION_SOURCES`: these files decide destinations, not sanitization.
- **`egress/types.py` holds every shared egress type**, so `resolve` and `decide` never import each
  other. Specs 2–4 import from here.
  - This story adds `AnyHost`, `Invalid` (singletons), `AddressClassSwitches` (frozen: `private`,
    `loopback`, `link_local`, `metadata`) and `EgressConfig`.
  - US-003 adds `AddressClass`; US-004 adds `ResolvedAddress`, `Pinned`, `Refused`, `RefuseReason`
    and `REFUSE_REASONS`; US-005 adds `Allowed`.
- **`egress/hostnames.py`** (this story; used by the normaliser here and by `decide` step 3):
  `canonical_host(raw: str) -> CanonicalHost | HostRejection`. It calls
  `url_validator.canonicalize_host`; if that rejects with reason `idna` **and** the raw host is ASCII
  and contains `_`, it accepts the name when every label is 1–63 characters of `[a-z0-9_-]`
  (lower-cased, trailing dot removed, no leading or trailing `-`, at most 253 characters in total)
  and returns `CanonicalHost(host, kind="name")`. Docker DNS resolves compose service names such as
  `my_db`, and `canonicalize_host` rejects them (measured: `HostRejection(reason='idna')`). Matching
  uses `hostname_matches`/`matched_entry`, which compare canonical strings, so `_` names match
  normally. Any `%`, `[` or `]` → reject.
- **Config shape.** Add the block to `config.yaml` after the `mcp:` block, with a comment pointing to
  `docs/egress.md`. The keys are flat, so `FORAGE_CONFIG_OVERLAY` merges them one leaf at a time
  (`merge_config_overlay` replaces a nested mapping whole).
  ```yaml
  egress:
    allowed_hosts: ["*"]      # "*" alone = any host; else exact names, IP literals or ".suffix" entries
    allowed_ports: [80, 443]
    allow_private: true       # RFC 1918, CGNAT 100.64/10, 198.18/15, IPv6 ULA fc00::/7, site-local fec0::/10
    allow_loopback: false     # 127/8, ::1
    allow_link_local: false   # 169.254/16, fe80::/10
    allow_metadata: false     # the fixed cloud-metadata addresses and names (US-003)
    denied_hosts: []
    dns_timeout_seconds: 5
  ```
  "Named explicitly" in owner ruling 3 means the operator sets `allow_link_local` or `allow_metadata`
  to `true`. Specs 2–4 add socket paths, bounds and session limits to the same block, **always as
  direct scalar leaves of `egress:`** (never a nested mapping, which `merge_config_overlay` replaces
  whole). Each owning story adds its keys to `KNOWN_CONFIG_KEYS`, the security classification and
  this docs table, its own reader over the loaded mapping (US-006), and its own error tokens.
- **Registry and guards** (`tests/test_contract_metrics.py`), all in this story so that the suite
  stays green:
  - Add `egress` and the eight `egress.*` leaves to `KNOWN_CONFIG_KEYS`.
  - Add an `egress` row to the `### Top-level keys` table (`| Key | Type | Code default | Shipped |
    Purpose |`, e.g. `` `egress` | mapping | `{}` (refuse all) | proxy defaults | The egress proxy —
    see [the `egress:` block](#the-egress-block). ``). The documented-keys guard requires every block
    prefix to be documented (`blocks <= documented`).
  - Add a `### The \`egress:\` block` section to `docs/configuration.md`'s `## \`config.yaml\``
    section (after the `mcp:` block), with exactly one `| Key | Default | Allowed range | Purpose |`
    table. Spec 6 adds prose; it does not rebuild the table.
  - Classify the keys:
    - `egress` goes in `_NOT_SECURITY_RELEVANT_CONFIG_KEYS`, as `mcp` does.
    - `egress.dns_timeout_seconds` goes there too (it is an availability bound).
    - The allowlists, the four `allow_*` switches and `denied_hosts` go in
      `SECURITY_RELEVANT_CONFIG_KEYS`.
  - Extend `test_shipped_security_relevant_config_equals_code_defaults`:
    - The egress defaults come from `egress_settings_from_config({})`, not from the API lifespan. The
      API never builds an `EgressConfig`.
    - **Carve-out**, after the `promptguard_threshold_ceiling` precedent (~:1218): assert that the
      shipped `allowed_hosts == ["*"]` and `allowed_ports == [80, 443]`, and that
      `egress_settings_from_config({})` returns `Invalid` for both. Then compare those two keys
      against their shipped literals. The comment says why: the fail-closed allowlists deliberately
      have no permissive code default.
  - Add `egress/config.py` to `_CONFIG_READER_MODULES`. The reader sweep has rules this module must
    follow, or the guard goes red:
    - every key is read with a literal string (`config.get("egress")`, `block.get("allowed_hosts")`);
    - the reader's mapping parameter is named `config`, as in the other `*_from_config` readers;
    - no `.get(variable)` / `[variable]` on a config alias: `_VARIABLE_KEY_READS` is compared by set
      equality. The unknown-leaf check iterates the block's own keys and tests membership in the
      derived `egress.*` set, which is not a variable-key read. If a variable read is unavoidable,
      add it to `_VARIABLE_KEY_READS` in this story.
- **Reader** (`egress_settings_from_config(config) -> EgressConfig`). Follow
  `pipeline/retrieve_limits.py`'s `retrieve_settings_from_config` and its per-block
  `RetrieveConfigurationError`.
  - `EgressConfigError(ValueError)` has a class attribute `token` and `__str__` returning it. Each
    token in `EGRESS_CONFIG_TOKENS` has its own subclass (`EgressSwitchNotBool`, …), so
    `str(exc) == token` whatever message the raiser passes. Never put a value in it.
  - Use `pipeline/config_bounds.py`'s `bounded_bool` and `bounded_float` with `error=` set to the
    per-token subclass. The helpers build a message such as `f"{key} must be a boolean"` (key only,
    never the value); the subclass's `__str__` discards it, so the token is all that surfaces.
  - `EgressConfig` is frozen. Its fields:
    - `hosts: AnyHost | tuple[str, ...] | Invalid`
    - `ports: frozenset[int] | Invalid`
    - `switches: AddressClassSwitches`
    - `denied: tuple[str, ...]` (normalised, deduplicated, order kept)
    - `dns_timeout: float`
  - `EgressConfig.degraded_reasons() -> tuple[Literal["allowlist_invalid", "ports_invalid"], ...]`,
    in that order, empty when healthy.
  - `EgressConfig.invalid_detail() -> tuple[str, ...]`: one closed code per invalid allowlist, so an
    operator is told **why** without any value being echoed. Codes: `allowed_hosts_missing`,
    `allowed_hosts_not_list`, `allowed_hosts_empty`, `allowed_hosts_star_mixed`,
    `allowed_hosts_over_budget`, `allowed_hosts_bad_entry:<index>` (zero-based index, never the
    entry), and the same set for `allowed_ports_*` (no budget code). Empty when healthy. Spec 2 logs
    it on its startup line and spec 4 may expose it; `degraded_reasons()` keeps its two fixed
    tokens.
  - `EgressConfig.hosts_label() -> Literal["any", "listed", "invalid"]`. Spec 2's startup line and
    spec 4's health body use these two methods; they do not re-derive the state.
- **Soft-closed: only the two allowlists.** The proxy boots, refuses every destination and reports
  the state. They are the vision's named fail-closed test, and refusing to start would hide the state
  from `/health`.
  - **`allowed_hosts`.**
    - Exactly `["*"]` → `AnyHost`.
    - A missing key, a non-list, an empty list, a non-string entry, `*` mixed with other entries, or
      any entry the egress normaliser rejects → `Invalid`. A list is never partially applied.
    - The list's `url_validator.domain_list_bytes` must be within
      `policy_domain_entries_max_bytes_from_config(config)`.
  - **Egress host-list normaliser** (its own, in `egress/config.py`, used for `allowed_hosts`,
    `denied_hosts` **and** `seed_blocklist`). It does **not** use `normalize_domain_entries`, which
    drops single-label names such as `nas` and rejects `_`; LAN reach is owner ruling 3's purpose.
    - A bare entry goes through `egress.hostnames.canonical_host`. A name needs non-empty labels and
      at most 253 characters; a single label is allowed (`nas`, `my_db`). An IPv4 or IPv6 literal is
      allowed. A `%` scope id, a bracketed literal, a scheme, a port or a path → reject.
    - A `.suffix` entry needs a **name** of at least two labels (`.home.arpa`, `.example.com`).
      `.lan` would silently match nothing, and `.10.0.0.5` is an IP, which `hostname_matches` never
      suffix-matches; reject both so the operator is told.
    - Denylist mode: entries are stored without the leading dot and match the apex and its subdomains
      (`hostname_matches(..., allow_suffix=True)`). A single-label deny entry such as `nas` matches
      only `nas` exactly (`hostname_matches` never suffix-matches a dotless name); record that in
      Technical Considerations.
    - Output: canonical strings, with allowlist suffix entries keeping their leading `.`.
  - **`allowed_ports`.** Integers 1–65535; `bool` is not an int. A missing key, an empty list, a
    non-list or any bad entry → `Invalid`.
- **Loud: everything else raises `EgressConfigError`**, so the proxy refuses to boot. A missing leaf
  takes its shipped default.

  | Input | Token |
  |---|---|
  | `egress` present but not a mapping | `egress_not_mapping` |
  | A leaf not in `KNOWN_CONFIG_KEYS`' `egress.*` set (derive the set; never keep a second list) | `egress_unknown_key` |
  | An `allow_*` value that is not a bool | `egress_switch_not_bool` |
  | `dns_timeout_seconds` not satisfying `0.5 <= v <= 30`, or a bool, NaN, inf or string (implement as `not (0.5 <= v <= 30)` so NaN fails) | `egress_timeout_out_of_range` |
  | `denied_hosts` that is not a list of strings, or any entry the normaliser rejects (including a scoped `fe80::1%eth0`, which would otherwise be accepted and never match) | `egress_denied_host_invalid` |
  | A top-level `seed_blocklist` that is not a list of strings, or any entry the normaliser rejects | `seed_blocklist_invalid` |

  A missing `egress` block is not an error: both allowlists are missing, so the proxy refuses
  everything and reports it.
- **The denylist.** The effective egress denylist is `seed_blocklist` ∪ `egress.denied_hosts`, each
  normalised in denylist mode, deduplicated and computed once at boot. The shipped `seed_blocklist`
  must normalise with no rejection (AC).
  - The API drops a bad `seed_blocklist` entry with a warning (`retrieval_app.py:2418–2447`). The
    proxy refuses boot instead: for a proxy that allows `*`, a silently dropped deny entry is a host
    that is silently reachable.
  - Record the difference in Technical Considerations. Spec 6 documents it.
- **DECISIONS.** Append two entries:
  - "2026-12-28: The egress proxy is a package, `egress/`": it is a separate process with its own
    entrypoint, and the existing flat modules don't move, which is what invariant 3 protects.
  - "2026-12-28: The egress allowlists have no permissive code default": a missing allowlist refuses
    everything.

**Acceptance Criteria:**
- [x] `egress/` exists, is copied into the image, and is in the `pyproject.toml` include and the
      `tests/test_dockerfile.py` copied-paths guard. No `egress/` file is in `_REVISION_SOURCES`.
- [x] The shipped `config.yaml` parses to: `AnyHost`; ports {80, 443}; `private` on and `loopback`,
      `link_local` and `metadata` off; an empty extra denylist; a DNS timeout of 5.0; and
      `degraded_reasons() == ()`
- [x] Each of these yields `Invalid` (one parametrized case each):
  - for hosts: an empty list, a missing key, a non-list value, `["*", "example.com"]`, `[3]`,
    `["http://x"]`, `["fe80::1%eth0"]`, `["[::1]"]`, `[".lan"]`, and a list over the byte budget;
  - for ports: port 0, port 65536, `"443"`, `True` and an empty list.
- [x] `{}` and a config with no `egress` block both yield `degraded_reasons() == ("allowlist_invalid",
      "ports_invalid")`, `hosts_label() == "invalid"` and `invalid_detail() == ("allowed_hosts_missing",
      "allowed_ports_missing")`; `["ok.example", "http://x"]` yields `allowed_hosts_bad_entry:1`, and
      no `invalid_detail()` code contains any entry text
- [x] These are accepted and keep their canonical form: `["nas"]`, `["my_db"]`, `["db_1.lan"]`,
      `["printer.lan", ".home.arpa"]`, `["10.0.0.5", "::1"]`, `["Example.COM."]` → `example.com`;
      `[".10.0.0.5"]` and `["-bad_"]` yield `Invalid`
- [x] The shipped `seed_blocklist` normalises with no rejection, and `denied_hosts: ["my_db",
      "fe80::1"]` is accepted while `denied_hosts: ["fe80::1%eth0"]` raises
      `egress_denied_host_invalid`
- [x] Each row of the loud-error table raises `EgressConfigError` with exactly that token. The tests
      cover `dns_timeout_seconds` cases 0.49, 0.5, 30, 30.01, `True`, `nan`, `inf` and `"5"`, of
      which only 0.5 and 30 are accepted. Each test passes a sentinel value and asserts the sentinel
      is not in `str(exc)`.
- [x] Partial config: a config with only `allowed_hosts` and `allowed_ports` gets the shipped
      switches, `[]` and 5.0. `FORAGE_CONFIG_OVERLAY` setting only `egress.allow_loopback: true` over
      the shipped file yields loopback on and private still on.
- [x] `EgressConfig.denied` is the union of `seed_blocklist` and `denied_hosts`: an entry from each
      appears, and a duplicate appears once
- [x] The registry guards pass with the new keys: documented keys (the `egress` Top-level row and
      the `### The \`egress:\` block` table), security classification, shipped equals code defaults
      (with the allowlist carve-out asserting `Invalid` for `{}`), and reader coverage
      (`egress/config.py` is in `_CONFIG_READER_MODULES`; `_VARIABLE_KEY_READS` unchanged or extended
      in this story)
- [x] A subprocess test shows that importing `egress.config` loads neither `retrieval_app` nor `torch`
- [x] Both DECISIONS entries exist
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` reports 0 errors

---

### US-003: Classify every address with explicit network tables

**Priority:** P1

**Description:** As the proxy, I need to know which class a resolved address belongs to, so I can
apply the operator's switches and always refuse the classes no one may open.

**Independent Test:** Can be fully tested by calling `egress.addresses.classify(ip)` on a table of
IPv4, IPv6 and embedded-IPv4 literals. Delivers the classification the decision function uses.

**Implementation Hints:**
- New module `egress/addresses.py`, pure: no DNS and no sockets. Add `AddressClass` to
  `egress/types.py`.
- **Never use `ipaddress`'s `is_private`, `is_reserved`, `is_global` or `is_loopback`** to decide a
  class. They were measured wrong for this use:
  - `::1`, `::` and all of `::/8` are `is_reserved`, so `::1` would land in the always-refused class
    and the loopback switch could never open it.
  - `64:ff9b::/96` and `fec0::/10` are `is_global`.
  - `192.0.2.0/24` and `2001:db8::/32` are `is_private`.
  - `100.64.0.0/10` is neither.

  Every class is an explicit, reviewed tuple of networks in this module.
- **Precedence** (closed `Literal`; the class ranked first wins, i.e. the lowest index):
  1. `metadata`
  2. `unspecified`
  3. `multicast`
  4. `reserved`
  5. `loopback`
  6. `link_local`
  7. `private`
  8. `public`
- **The tables.**
  - **Equality first:** `::` → `unspecified` and `::1` → `loopback`, checked before any table.
  - **`metadata`.** Exact addresses: `169.254.169.254`, `169.254.170.2` (ECS), `169.254.170.23`,
    `fd00:ec2::254` (AWS IPv6), `fd20:ce::254` (GCE IPv6, inside ULA `fc00::/7`, so private and
    allowed by default without this entry), `100.100.100.200` (Alibaba), `192.0.0.192` (Oracle
    legacy) and `168.63.129.16` (Azure WireServer, a public-range address that no switch would
    otherwise stop).
  - **Metadata names**, compared by equality with the canonical host in US-005 step 4:
    `metadata.google.internal`, `metadata.goog`, `metadata` and `metadata.tencentyun.com`.
  - **`unspecified`.** `0.0.0.0/8` (all of it: `0.1.2.3` is "this network").
  - **`multicast`.** `224.0.0.0/4` and `ff00::/8`.
  - **`reserved`.**
    - IPv4: `240.0.0.0/4` (includes `255.255.255.255`), `192.0.0.0/24`, `192.0.2.0/24`,
      `198.51.100.0/24`, `203.0.113.0/24` and `192.88.99.0/24`.
    - IPv6: `::/96` (IPv4-compatible, deprecated; `::` and `::1` are already taken by equality),
      `100::/64`, `2001:db8::/32`, `3fff::/20`, `2001:2::/48`, `2001:10::/28`, `2001:20::/28`, and
      the rest of `::/8` except the embedded-only prefixes below.
  - **`loopback`.** `127.0.0.0/8`.
  - **`link_local`.** `169.254.0.0/16` and `fe80::/10`.
  - **`private`.** `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `100.64.0.0/10`,
    `198.18.0.0/15`, `fc00::/7` and `fec0::/10`. Deprecated site-local was IPv6's RFC 1918, so it
    is private.
  - **`public`.** Everything else.
- **Embedded IPv4.** These forms are also classified by the IPv4 address they carry. The result is
  the highest-ranked class (lowest index) among the outer class (if any) and every embedded class.
- **`embedded_ipv4(ip) -> tuple[IPv4Address, ...]`** is public: every IPv4 address an address
  carries under the forms below (empty for plain IPv4 and for IPv6 with none). `classify` uses it,
  and US-005 step 9 uses it on both sides of the denylist comparison.
  - **Embedded only**, with no outer class of their own:
    - IPv4-mapped `::ffff:0:0/96` and IPv4-translated `::ffff:0:0:0/96` (the low 32 bits);
    - NAT64 `64:ff9b::/96` and local-use `64:ff9b:1::/48` (the low 32 bits, the RFC 6052 /96
      layout; record the other prefix lengths as a known limit);
    - 6to4 `2002::/16` (`addr.sixtofour`);
    - Teredo `2001::/32`, using the de-obfuscated client, `addr.teredo[1]`. This follows
      `url_validator.private_address_class`: the client is the address the host can be made to reach.
  - **Outer class plus embedded:** IPv4-compatible `::a.b.c.d`. Its outer class is `reserved`, so it
    is always refused.
  - This closes the NAT64 hole: on a DNS64 network a name with an A record of `169.254.169.254`
    resolves to `64:ff9b::a9fe:a9fe`.
- **`permitted(cls, switches) -> bool`.**
  - `public` is always permitted.
  - `private`, `loopback`, `link_local` and `metadata` are permitted per switch.
  - `unspecified`, `multicast` and `reserved` are never permitted.
- **Drift guard against the API's classifier.** Every network in `url_validator._PRIVATE_NETWORKS_V4`
  and `_PRIVATE_NETWORKS_V6` must classify as non-`public` here, tested on its first and last
  address. This stops the proxy's tables from losing a range the API refuses.

**Acceptance Criteria:**
- [x] A parametrized table asserts **every one** of these `address → class` pairs. The expected
      classes were computed with a prototype of the tables above.
  - `public`:
    - `8.8.8.8` → public
    - `2606:4700::1111` → public
    - `::ffff:8.8.8.8` → public
    - `2002:0808:0808::1` → public
    - `64:ff9b::808:808` → public
  - `private`:
    - `10.0.0.1` → private
    - `172.16.0.1` → private
    - `192.168.1.1` → private
    - `100.64.0.1` → private
    - `198.18.0.1` → private
    - `fd12:3456::1` → private
    - `fec0::1` → private
    - `::ffff:10.0.0.1` → private
  - `loopback`:
    - `127.0.0.1` → loopback
    - `127.1.2.3` → loopback
    - `::1` → loopback
    - `::ffff:127.0.0.1` → loopback
    - `::ffff:0:7f00:1` → loopback
    - `2002:7f00:0001::1` → loopback
    - `64:ff9b::7f00:1` → loopback
    - `2001:0:4136:e378:8000:63bf:80ff:fffe` (Teredo, client 127.0.0.1) → loopback
  - `link_local`:
    - `169.254.1.1` → link_local
    - `fe80::1` → link_local
  - `metadata`:
    - `169.254.169.254` → metadata
    - `169.254.170.2` → metadata
    - `192.0.0.192` → metadata
    - `168.63.129.16` → metadata
    - `fd00:ec2::254` → metadata
    - `fd20:ce::254` → metadata
    - `100.100.100.200` → metadata
    - `::ffff:169.254.169.254` → metadata
    - `2002:a9fe:a9fe::1` → metadata
    - `64:ff9b::a9fe:a9fe` → metadata
    - `64:ff9b:1::a9fe:a9fe` → metadata
  - `unspecified`:
    - `0.0.0.0` → unspecified
    - `0.1.2.3` → unspecified
    - `::` → unspecified
    - `::ffff:0.0.0.0` → unspecified
  - `multicast`:
    - `224.0.0.1` → multicast
    - `ff02::1` → multicast
  - `reserved`:
    - `240.0.0.1` → reserved
    - `255.255.255.255` → reserved
    - `192.0.2.1` → reserved
    - `2001:db8::1` → reserved
    - `100::1` → reserved
    - `::127.0.0.1` → reserved
- [x] A source scan of `egress/addresses.py` finds none of `.is_private`, `.is_reserved`, `.is_global`
      and `.is_loopback`
- [x] `embedded_ipv4` returns `(IPv4Address("192.168.1.1"),)` for `::ffff:192.168.1.1`,
      `64:ff9b::c0a8:101` and `2002:c0a8:0101::1`, and `()` for `192.168.1.1` and `2606:4700::1111`
- [x] `permitted` refuses `unspecified`, `multicast` and `reserved` under every switch combination
      (exhaustive over the 16 combinations). With the shipped switches, `public` and `private` are
      permitted and `loopback`, `link_local` and `metadata` are not.
- [x] The drift guard passes: the first and last address of every `url_validator._PRIVATE_NETWORKS_V4`
      and `_V6` network classify as non-`public`
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` reports 0 errors

---

### US-004: Resolve a host on a bounded pool and pin one permitted address

**Priority:** P1

**Description:** As the proxy, I want name resolution to happen inside Forage, bounded in time and in
threads, with every answer checked, so the connection goes to exactly the address that was checked
and a slow resolver cannot starve other lookups.

**Independent Test:** Can be fully tested by constructing `egress.resolve.Resolver` with an injected
blocking lookup function that returns fixed answers, raises or hangs. Delivers `resolve_and_pin()`
for the decision function.

**Implementation Hints:**
- Add these to `egress/types.py`:
  - `ResolvedAddress(ip: IPv4Address | IPv6Address, scope_id: int)`;
  - `Pinned(ip, port, scope_id)`. It has **no hostname field**, so the connect step cannot resolve
    again. The family is `ip.version`. The canonical host travels beside it in US-005's `Allowed`.
  - `Refused(reason: RefuseReason, exc_type: str | None = None)`, with no host. `exc_type` is set
    only with `internal_error` (the exception's class name, never its message) so spec 2 can log
    `internal_error type=<exc_type>`;
  - `RefuseReason`, a closed `Literal`;
  - `REFUSE_REASONS`, a frozenset over that `Literal`.

  Spec 2's `egress/tokens.py` imports `REFUSE_REASONS` from here and adds its own transport tokens.
- **The lookup seam.** `LookupFn = Callable[[str, int], Sequence[tuple[str, int]]]` is a **blocking**
  function returning `(ip_string, scope_id)` pairs in resolver order.
  - The default wraps `socket.getaddrinfo(host, port, type=SOCK_STREAM, proto=IPPROTO_TCP)`. It takes
    `sockaddr[0]` with any `%scope` suffix stripped, and `sockaddr[3]` for IPv6 (0 for IPv4).
  - Tests inject a blocking `LookupFn`, so they exercise the real thread path.
- **`class Resolver`** — `Resolver(lookup: LookupFn = default, *, max_concurrency: int = 16)`, created
  once per process by `serve` (spec 2) and closed on shutdown. Never module-level.
  - It owns a dedicated pool of `max_concurrency` **daemon** worker threads (a `queue.SimpleQueue`
    plus threads), not the loop's default executor and not `ThreadPoolExecutor`. Both were measured:
    - The default executor is `min(32, cpu+4)` wide and shared with every other `run_in_executor`.
    - `ThreadPoolExecutor` workers are joined at interpreter exit, so one hung lookup held a test
      process's exit for 3.1 s, while daemon threads exited in 0.04 s. Spec 2's 5 s SIGTERM target
      depends on this.
  - Each lookup is a `concurrent.futures.Future` placed on the queue and awaited with
    `asyncio.wait_for(asyncio.wrap_future(fut), remaining)`. The deadline starts when
    `resolve_and_pin` is called, so **queue wait counts against `dns_timeout`**.
  - On timeout, `fut.cancel()` stops a lookup that has not started yet. A worker skips cancelled
    futures, and a running lookup finishes on its own thread and is discarded.
  - Threads are bounded **by construction**: at most `max_concurrency` lookups are ever running,
    whatever times out. This replaces the semaphore design, which measured 16 live threads against a
    limit of 4 because `wait_for` released the slot while the thread kept running.
  - `close()` stops accepting work and puts one stop sentinel per worker on the queue, so every idle
    worker exits; a worker busy in a hung lookup exits when the lookup returns. `close()` is
    idempotent. Measured: without sentinels, 200 closed resolvers left 3200 live threads, near this
    Mac's 4096-per-process limit. A `resolver` pytest fixture (in the egress test module or
    `tests/conftest.py`) closes every `Resolver` a test builds.
- **`async def resolve_and_pin(self, host: CanonicalHost, port, switches, *, timeout) -> tuple[list[
  ResolvedAddress], Pinned] | Refused`.** `decide` needs the full address list for step 9, so it is
  returned too.
  - **Literal hosts** (`CanonicalHost.kind` is `ipv4` or `ipv6`): skip the lookup and use the
    literal, with scope 0.
  - **Named hosts:**
    - A timeout → `dns_timeout`.
    - `socket.gaierror`, `OSError` or `UnicodeError` from the lookup → `dns_failure`.
    - An empty answer, or an unparsable IP string → `dns_failure`.
    - Any other exception propagates to `decide`'s `internal_error`.
  - **Every** address is classified (US-003). If any is not permitted, refuse with the token of the
    highest-ranked (lowest index) refused class: `address_metadata`, `address_unspecified`, `address_multicast`,
    `address_reserved`, `address_loopback`, `address_link_local` or `address_private`. A DNS answer
    that mixes a public address with `127.0.0.1` cannot pass because the public one came first.
  - **Pin.**
    - Deduplicate the answers, keeping resolver order.
    - Pin the first IPv4 address if there is one, else the first IPv6 address. Docker's default
      bridge is IPv4-only, so trusting an AAAA-first answer would fail every dual-stack site there.
    - Carry the scope id, so a link-local IPv6 pin (allowed only when the operator switches
      link-local on) can be dialled.
    - There is no fallback to the next address in this epic; record it as a known limit.
- **Logging.** Neither `Resolver` nor `resolve_and_pin` logs anything: no host, no address and no
  exception text. Spec 2 logs and counts the returned token.

**Acceptance Criteria:**
- [x] A literal host never reaches the lookup function (a recording `LookupFn` sees no call)
- [x] A lookup that blocks past the timeout yields `dns_timeout` within timeout + 0.5 s
- [x] **Thread bound:** with `max_concurrency=4` and 20 concurrent lookups that each block for 2 s
      against a 0.2 s timeout:
  - all 20 return `dns_timeout` within 0.7 s;
  - an instrumented `LookupFn` never sees more than 4 calls in flight (peak counter);
  - `asyncio.to_thread` work issued meanwhile completes promptly;
  - after the blocked calls drain, a fast lookup succeeds.
- [x] Queue wait counts: with `max_concurrency=1` held by a hung lookup, a second lookup with a 0.3 s
      timeout returns `dns_timeout` within 0.8 s, and its lookup function is never called (it was
      cancelled while queued)
- [x] The same `Resolver` test passes when run under two successive event loops (no loop-bound
      primitive at module level)
- [x] After `close()` on an idle `Resolver(max_concurrency=8)`, all 8 worker threads have exited
      within 1 s (`threading.enumerate()`), and building and closing 200 resolvers leaves the live
      thread count where it started (± the one hung-lookup case, which exits when its lookup returns)
- [x] `gaierror`, `OSError`, an empty answer and an unparsable IP string each yield `dns_failure`
- [x] Mixed answers:
  - `[public, 127.0.0.1]` is refused `address_loopback` under the shipped switches, and passes with
    loopback on;
  - an answer containing `169.254.169.254` is refused `address_metadata` even with link-local on;
  - `[64:ff9b::a9fe:a9fe]` is refused `address_metadata`;
  - `[127.0.0.1, 224.0.0.1]` is refused `address_multicast` (the higher-ranked of two refused
    classes), and `[169.254.1.1, 127.0.0.1]` with both switches off is refused `address_loopback`.
- [x] Pinning:
  - `[2606:4700::1111, 8.8.8.8]` pins `8.8.8.8`;
  - `[2606:4700::1111]` pins the IPv6 address;
  - `[a, b, a]`, all IPv4, pins `a`;
  - `Pinned` has no hostname attribute;
  - a link-local answer with scope 3, with link-local on, pins scope 3.
- [x] A lookup that raises an exception whose message is a sentinel string, for a sentinel host,
      produces no log record (caplog at DEBUG, all loggers) containing either sentinel
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` reports 0 errors

---

### US-005: One decision function for every destination

**Priority:** P1

**Description:** As the listener (spec 2), I want to call one function with a host, a port and an
optional session denylist, and get back the canonical host and the address to dial, or a closed
refusal, so no check is skipped or reordered anywhere.

**Independent Test:** Can be fully tested by calling `egress.decide.decide(...)` with a `Resolver`
built on an injected lookup function, over a table of hosts, ports, configs and session denylists.
Delivers the proxy's whole destination policy.

**Implementation Hints:**
- New module `egress/decide.py`:
  `async def decide(raw_host: str, port: int, config: EgressConfig, resolver: Resolver, *,
  session_denied: frozenset[str] = frozenset()) -> Allowed | Refused`.
- **`Allowed(host: str, pin: Pinned)`** (frozen, in `egress/types.py`). `host` is the canonical
  hostname, or the canonical IP text for a literal host (`canonical_host(...).host`). Spec 2 uses
  `allowed.host` for the `Host:` header, the `allow` log line and `denied_hosts` matching, and
  `allowed.pin` for the dial; its `open_upstream(pin: Pinned, timeout)` carries `pin.scope_id`.
  The dial seam takes a `Pinned`, never a host string, so the connect step cannot resolve again.
- **`raw_host` is unbracketed.** Spec 2 strips the `[...]` from a CONNECT authority or a `Host`
  header. `canonicalize_host("[::1]")` is unparseable, so a bracketed host refuses `bad_host`.
- **`Allowed.host` is unbracketed too** (round 3): for an IPv6 literal it is the bare canonical text
  (`2001:4860::8888`). Re-adding brackets where a wire format needs them (`Host: [<host>]:<port>`)
  is spec 2 US-008's job, not this type's.
- **Implement the Overview's ten steps exactly, in order.** Details per step:
  - **Step 3.** `egress.hostnames.canonical_host` (US-002). A `HostRejection` → `bad_host`, and so
    does any host containing `%`. A scope id would
    otherwise bypass a denylist entry written without it (`hostname_matches('fe80::1%eth0',
    'fe80::1', ...)` is false) and reach the pin.
  - **Step 4.** Compare the canonical host by equality with US-003's metadata names. Use
    `url_validator.is_blocklisted_hostname` (`localhost`, `.localhost`, `.local`) for loopback.
    `.local` is mDNS, which the proxy cannot resolve anyway.
  - **Step 5.** Any entry of `config.denied` or `session_denied` with
    `url_validator.hostname_matches(host, entry, allow_suffix=True)`. Denylist entries are
    normalised without the leading dot and match the apex and its subdomains, as the policy lists do.
  - **Step 6.** `config.hosts` is `AnyHost`, or `url_validator.matched_entry(host, config.hosts)` is
    not `None`:
    - a bare entry is exact;
    - a `.suffix` entry matches the apex and its subdomains;
    - an IPv6 literal compares by value;
    - a literal host matches only a literal entry.
  - **Step 9.** Build two sets of `ipaddress` values: every resolved address plus its
    `embedded_ipv4`, and every IP-literal entry in `config.denied` ∪ `session_denied` plus its
    `embedded_ipv4`. Refuse if they intersect. Expanding **both** sides makes the comparison
    symmetric: a deny entry written `::ffff:192.168.1.1` or `64:ff9b::c0a8:101` also stops a plain
    resolved `192.168.1.1`. This is what makes a denylisted LAN host (the router, a NAS)
    unreachable through a DNS name or another spelling.
- **`session_denied`** is the T4.1 snapshot's `denied_hosts`, which spec 3 passes. It can only add
  refusals: no session input loosens anything, so registration is narrow-only by construction.
- **Unexpected exceptions.** Any `Exception` inside `decide` → `Refused("internal_error",
  exc_type=type(exc).__name__)`. `asyncio.CancelledError` (a `BaseException`) always propagates:
  spec 2's shutdown and revoke cancel tasks parked in `decide`. **`decide` logs nothing at all**;
  spec 2 logs the refusal (`internal_error type=<exc_type>`) in its closed vocabulary. Spec 1 runs
  before spec 2's `egress/logs.py` exists, so it adds no log format of its own.
- **The closed set.** `REFUSE_REASONS` is exactly:
  - `allowlist_invalid`, `ports_invalid`, `bad_port`, `bad_host`, `denied_host`, `not_allowlisted`;
  - `dns_timeout`, `dns_failure`;
  - the seven `address_*` tokens;
  - `internal_error`.

**Acceptance Criteria:**
- [x] Each refusal token is produced by a dedicated test, and the set of tokens those tests produce
      equals `REFUSE_REASONS`
- [x] With `allowed_hosts` invalid or `allowed_ports` invalid, every input (including a valid public
      host on 443) is refused, and the lookup function is never called
- [x] A host refused at steps 2–6 never reaches the lookup function (a recording `LookupFn` sees no
      call)
- [x] Spelling refusals before DNS:
  - `metadata.google.internal` is refused `address_metadata` under the shipped config;
  - `localhost` and `printer.local` are refused `address_loopback`;
  - `localhost` that is also in `seed_blocklist` reports `address_loopback`, per the step 4 before
    step 5 precedence.
- [x] `fe80::1%eth0` and `[::1]` are refused `bad_host`
- [x] Allowlist matching:
  - `["example.com"]` allows `example.com`, and refuses `a.example.com`, `notexample.com` and
    `example.com.evil.com` with `not_allowlisted`;
  - `[".example.com"]` allows `example.com` and `a.example.com`;
  - `["10.0.0.5"]` allows the literal `10.0.0.5` and refuses `10.0.0.6`;
  - `["nas"]` allows `nas`, and `["my_db"]` allows `my_db` (resolved through the injected lookup);
  - `["2606:4700::1111"]` admits `2606:4700:0:0::1111` (by value).
- [x] Denylist matching:
  - a session denylist entry `example.com` refuses `a.example.com` and `example.com`;
  - an operator `denied_hosts: ["192.168.1.1"]` refuses the literal `::ffff:192.168.1.1` and a name
    that resolves to `192.168.1.1`, both with `denied_host`;
  - an operator `denied_hosts: ["::ffff:192.168.1.1"]` refuses a name resolving to `192.168.1.1`, and
    `denied_hosts: ["64:ff9b::c0a8:101"]` refuses the literal `192.168.1.1` (symmetric comparison).
- [x] Narrow-only, as a seeded property test: for 200 cases generated with `random.Random(0)`, each a
      config, host, port, DNS answer and session denylist drawn from fixed pools:
  - if `decide(..., session_denied=frozenset())` is `Refused`, then `decide` with the drawn denylist
    is `Refused`;
  - an allowed result either stays allowed with the same `Allowed` (host and pin), or becomes
    `Refused` with `denied_host`.

  The test builds its `Resolver` through the closing fixture (US-004).

  This is a stdlib-only test with no new dependency.
- [x] Under the shipped config, a public name resolving to a public address and a LAN name resolving to
      `192.168.1.10`, both on port 443, return `Allowed` whose `host` is the canonical name and whose
      `pin.ip` is the resolved address; a raw host `Example.COM.` yields
      `host == "example.com"`, and a literal `::1` (loopback on) yields `host == "::1"`
- [x] Exceptions and logging:
  - an exception injected inside `decide` yields `Refused("internal_error", exc_type="<ClassName>")`
    and **no** log record (caplog at DEBUG, all loggers);
  - a task cancelled while parked in `decide` (hung lookup) raises `CancelledError`, not a
    `Refused`;
  - a sentinel host refused at every step produces no log record containing the sentinel.
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` reports 0 errors

---

### US-006: Load the proxy's effective config from the shipped file and the overlay

**Priority:** P1

**Description:** As `python -m egress serve` (spec 2), I need one call that finds the shipped
`config.yaml`, applies `FORAGE_CONFIG_OVERLAY` exactly as the API does, parses the `egress:` block
and turns every failure into a closed boot token, without logging anything itself.

**Independent Test:** Can be fully tested by calling `egress.config.load_proxy_config(config_path=...,
environ={...})` against temp files (shipped, missing, unparsable, with a valid overlay, with each
overlay refusal). Delivers the proxy's boot-time config with no `retrieval_app` import.

**Implementation Hints:**
- **`load_proxy_config(*, config_path: Path = SHIPPED_CONFIG_PATH, environ: Mapping[str, str] =
  os.environ) -> ProxyConfig`** in `egress/config.py`. This is the single config seam for the whole
  proxy (R2 decision A, adopted literally in round 3): every sibling's key parser runs **inside** it,
  and `serve` (spec 2 US-002/US-005) receives one typed object. Siblings cite this story, spec 1
  US-006.
  - `SHIPPED_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config.yaml"`. From
    `egress/config.py` that is the repo root (and `/app/config.yaml` in the image: `Dockerfile:180`
    copies `config.yaml` into `WORKDIR /app`, beside `egress/`). Computing it from `pipeline/` or
    with a single `.parent` silently returns the wrong file, the trap US-001 records.
  - **Steps, in order:**
    1. `load_config_file(config_path)` (US-001): `None` raises `ConfigMissing`; a YAML error or a
       non-mapping top level raises `ConfigUnreadable`.
    2. Overlay: if `environ.get(CONFIG_OVERLAY_ENV_VAR, "").strip()` is empty, `overlay_keys = None`
       (unset) and the base is used unchanged. Otherwise `apply_config_overlay(base,
       KNOWN_CONFIG_KEYS, environ)` returns `(merged, set_keys)` and `overlay_keys = set_keys` (a
       tuple, possibly empty: a comments-only overlay is "applied with zero keys", distinguishable
       from unset, the same distinction `tests/test_app.py:6850-6867` pins for the API). A
       `ConfigOverlayError` re-raises as the `EgressConfigError` subclass for its token (below),
       `from None`, so neither its message nor its key reaches a traceback.
    3. `egress_settings_from_config(merged)` (US-002) → `EgressConfig`.
    4. **Sibling parsers**, a fixed sequence in `_parse_sections(merged)`, each imported lazily inside
       that function (so `egress/config.py` has no import-time dependency on `egress.listener_config`
       and friends, and no cycle forms):
       - spec 2 US-002: `parse_listener_config(merged) -> tuple[ListenerConfig, Bounds]` → fields
         `listener`, `bounds`;
       - spec 3 US-002: `sessions_settings_from_config(merged) -> SessionsConfig` → field `sessions`;
       - spec 4 US-001: `admin_socket_path_from_config(merged) -> str` → field `admin_socket_path`.
       Each sibling story adds its call here and its field to `ProxyConfig`, in the same commit.
       Every sibling parser takes the whole merged mapping (its parameter named `config`, the
       `*_from_config` convention the reader sweep expects) and raises only `EgressConfigError`
       subclasses.
    5. **Cross-checks**: `_CROSS_CHECKS: tuple[Callable[[ProxyConfig], None], ...]`, run in order on
       the assembled object. Spec 1 ships it empty; spec 3 US-002 appends `check_registry_dir`
       (`registry_path_invalid`: the registry socket beside the proxy or background socket), then
       spec 4 US-001 appends `check_socket_dirs`, the four-socket `socket_dirs_shared` check. These
       socket-placement checks are the only cross-key checks that refuse boot; value ranges across
       keys clamp (R2 decision A). A check raises an `EgressConfigError` subclass.
  - **`ProxyConfig`** (frozen dataclass, `egress/config.py`): `egress: EgressConfig`,
    `overlay_keys: tuple[str, ...] | None`, plus one typed field per sibling section as listed
    above. Each sibling field has a default equal to that section parsed from an empty mapping (its
    shipped defaults), so spec 1's tests and any later test can build `ProxyConfig(egress=...)`
    without the other sections. No `raw` mapping is exposed: a sibling that needs a key adds a
    parser here, never reads the merged dict at `serve` time.
  - **Errors: one hierarchy.** Every failure is an `EgressConfigError` subclass (US-002's class:
    class attribute `token`, `__str__` returns it, never a path, key or value). This story adds
    `ConfigMissing` (`config_missing`), `ConfigUnreadable` (`config_unreadable`) and one subclass per
    `ConfigOverlayToken` member (`OverlayMissing` for `overlay_missing`, and so on), built from the
    `ConfigOverlayToken` Literal's members so a new overlay token cannot be missed (test). There is
    no separate `ProxyConfigRefusal` class.
  - `PROXY_CONFIG_TOKENS: tuple[str, ...]` = `("config_missing", "config_unreadable")` ∪ the overlay
    tokens ∪ `EGRESS_CONFIG_TOKENS` (which already includes every sibling's config tokens, appended in
    place by spec 2 US-002, spec 3 US-002 and spec 4 US-001). Spec 2's `BOOT_TOKENS` includes
    `PROXY_CONFIG_TOKENS` (spec 2 US-001); a test asserts every concrete `EgressConfigError` subclass's
    token is in `PROXY_CONFIG_TOKENS`.
  - **No logging (decided in round 3).** `load_proxy_config` emits no log record, and the proxy has
    **no** separate `config_overlay_applied` line. Spec 2's single `egress_started —` line carries
    `overlay=<unset|n>` from `overlay_keys` (`unset` when `None`, otherwise the key count, `0` for a
    comments-only overlay), so unset and applied-with-zero stay distinguishable in the proxy's log
    without a new `LOG_FORMATS` prefix. The API's own `config_overlay_applied — keys=… count=…` line
    in `retrieval_app._apply_config_overlay` is untouched (US-001), and
    `tests/test_app.py:6850-6867` passes unchanged.

**Acceptance Criteria:**
- [x] `SHIPPED_CONFIG_PATH` equals the repository's `config.yaml` (`Path(__file__)` of the test's repo
      root), and `load_proxy_config()` with no overlay returns the shipped `egress` defaults
      (`AnyHost`, ports {80, 443}) with `overlay_keys is None`
- [x] A missing file raises `ConfigMissing` (`str(exc) == "config_missing"`); a file holding `[1, 2]`
      or invalid YAML raises `ConfigUnreadable`
- [x] An overlay setting `egress.allow_loopback: true` yields loopback on with every other switch at
      its shipped value, and `overlay_keys == ("egress.allow_loopback",)`; a comments-only overlay
      yields `overlay_keys == ()`; an overlay with an unknown key raises the `EgressConfigError`
      subclass whose token is the existing `overlay_unknown_key`, with `__cause__` and
      `__context__` both `None`
- [x] An `egress` block with `allow_private: "yes"` raises `EgressSwitchNotBool`
      (`str(exc) == "egress_switch_not_bool"`)
- [x] Every `ConfigOverlayToken` member has exactly one `EgressConfigError` subclass, and every
      concrete `EgressConfigError` subclass's token is in `PROXY_CONFIG_TOKENS` (introspection test
      over `EgressConfigError.__subclasses__()`, recursively)
- [x] With a stub cross-check appended to `_CROSS_CHECKS` (monkeypatched) that raises an
      `EgressConfigError` subclass, `load_proxy_config()` raises it after every parser ran; with the
      tuple empty it returns
- [x] `ProxyConfig` is frozen, and `ProxyConfig(egress=<EgressConfig>)` constructs with every
      sibling field at its default
- [x] Every case above emits no log record (caplog at DEBUG, all loggers), and no `str(exc)` contains
      the temp path, a key or a sentinel value
- [x] A subprocess test shows that calling `load_proxy_config()` loads neither `retrieval_app` nor
      `torch`
- [x] Tests written/updated for new functionality
- [x] Full test suite passes (`uv run pytest`)
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass
- [x] `uv run pyright` reports 0 errors

## Edge Cases

| Case | Handling | Story |
|---|---|---|
| `allowed_hosts: []`, missing, `["*", "x"]` or any rejected entry | `Invalid` → every destination `allowlist_invalid`; `degraded_reasons()` reports it | US-002, US-005 |
| No `egress` block at all | Both allowlists `Invalid`; the proxy boots refusing everything, reported | US-002 |
| Single-label LAN name (`nas`, a compose service) in `allowed_hosts` | Accepted by the egress normaliser; matched exactly | US-002, US-005 |
| Compose name with `_` (`my_db`) as host or list entry | `canonical_host` accepts ASCII LDH+`_` labels where `canonicalize_host` rejects (`idna`) | US-002, US-005 |
| Suffix entry that is an IP (`.10.0.0.5`) | `Invalid` | US-002 |
| One bad allowlist entry among many | `Invalid`, with `invalid_detail()` naming the index, never the value | US-002 |
| Scoped deny entry (`fe80::1%eth0`) | Boot refused `egress_denied_host_invalid` (would otherwise never match) | US-002 |
| Deny entry spelled `::ffff:x` or NAT64, host resolves to plain `x` | Both sides expanded with `embedded_ipv4` → `denied_host` | US-005 |
| `Resolver` closed, or many built in tests | Stop sentinels end idle workers; a fixture closes every resolver | US-004 |
| Task cancelled inside `decide` | `CancelledError` propagates | US-005 |
| Proxy config file missing, unreadable or overlay invalid | An `EgressConfigError` subclass with a closed token; nothing logged by spec 1 | US-006 |
| A sibling's key is malformed, or two egress sockets share a directory | The sibling parser or the `_CROSS_CHECKS` hook raises its `EgressConfigError` subclass inside `load_proxy_config` | US-006 |
| Overlay variable unset vs a comments-only overlay | `overlay_keys` is `None` vs `()`; spec 2 logs `overlay=unset` vs `overlay=0` | US-006 |
| Single-label suffix (`.lan`) in `allowed_hosts` | `Invalid`: `hostname_matches` would never match it | US-002 |
| Overlay sets one switch | Flat keys merge per leaf; the other switches keep their values | US-002 |
| A missing switch, `denied_hosts` or `dns_timeout_seconds` | Takes the shipped default | US-002 |
| A malformed `seed_blocklist` or `denied_hosts` entry | `EgressConfigError`, so boot is refused; never silently dropped | US-002 |
| DNS answer mixes public and loopback | Refused with the refused class | US-004 |
| IPv4-mapped, translated, compatible, 6to4, Teredo or NAT64 spelling of a refused IPv4 | Classified by the embedded address too | US-003 |
| Metadata reachable through a private, CGNAT, link-local or public (Azure) address | `metadata` class wins | US-003 |
| `::1` and `::/8` | `::1` by equality → loopback; the rest of `::/8` is reserved except embedded-only forms | US-003 |
| Resolver hangs, or many lookups hang | `dns_timeout`; the daemon pool caps threads; queued lookups are cancelled | US-004 |
| Dual-stack name on an IPv4-only network | Pin prefers IPv4 | US-004 |
| Host is an IP literal | No DNS; the literal is classified and checked against IP denylist entries | US-004, US-005 |
| Host with a `%` scope id or in brackets | `bad_host` | US-005 |
| `.local` / `localhost` names | Refused `address_loopback` by spelling unless loopback is on; outranks the denylist | US-005 |
| Denied LAN IP reached via a name or a `::ffff:` spelling | `denied_host` at step 9 | US-005 |
| Unexpected exception inside `decide` | `Refused("internal_error", exc_type=…)`; spec 1 logs nothing, spec 2 logs the type name | US-005 |

## Out of Scope

- The listener, request parsing and tunnelling (spec 2); sessions and credentials (spec 3).
- Address fallback when the pinned address fails to connect.
- NAT64 prefixes other than the RFC 6052 /96 layout of `64:ff9b::/96` and `64:ff9b:1::/48`.
- Changing `/retrieve`'s or `/search`'s private-address refusal (owner ruling 3 applies to the proxy
  only), and changing the API's soft handling of a bad `seed_blocklist`.
- CIDR entries in `allowed_hosts` or `denied_hosts`. Class switches cover ranges; named hosts and IP
  literals cover the rest.
- A configurable DNS concurrency: `max_concurrency` is a constructor argument (default 16), not a
  config key, in this epic.

## Assumptions

- `seed_blocklist` (top level) is the operator's existing denylist and applies to egress too.
- `policy_domain_entries_max_bytes` is an adequate budget for `egress.allowed_hosts`.
- The metadata address and name lists are a fixed, reviewed set. Adding one is a code change with a
  test. Deliberately omitted:
  - AWS's DNS resolver (`169.254.169.253`, `fd00:ec2::23`) is not a metadata service. The IPv4
    address is link-local, and ports 80/443 do not carry DNS.
  - AWS time sync (`169.254.169.123`) is link-local.
- Docker's default networks are IPv4-only, which motivates the IPv4-first pin.

## Technical Considerations

- `url_validator.validate_url` refuses every private address, so it cannot be the proxy's resolver.
  `egress/` reuses only the pure helpers (`canonicalize_host`, `hostname_matches`, `matched_entry`,
  `normalize_domain_entries` for denylists, `domain_list_bytes`, `is_blocklisted_hostname`). That
  keeps `url_validator.py` unedited: it is a hashed source, and an edit would rotate the sanitizer
  revision.
- The proxy and the API read the same `seed_blocklist` differently. The API drops bad entries with a
  warning; the proxy refuses boot. This is deliberate (see US-002), and spec 6 documents it.
- `pipeline/config_load.py` and every `egress/` module in this spec log nothing; the API's existing
  log lines stay in the `retrieval_app` wrappers. Spec 2 owns the proxy's closed log vocabulary
  (`egress/logs.py`, `LOG_FORMATS`) and logs everything the proxy says.
- A single-label denylist entry (`nas`, `com`) matches only that exact name: `hostname_matches`
  never suffix-matches a dotless name. Spec 6 documents it.
- Leading-dot allowlist entries match the apex **and** its subdomains (`matched_entry`), not
  subdomains only. Spec 6 documents it that way.
- The spike's allowlist was exact-match host only (`proxy.py` `_authorize`). Production uses
  `matched_entry`, the policy lists' allowlist convention: exact for bare entries, apex plus
  subdomains for `.suffix` entries.
- **Prototypes** (scratch, not committed):
  - The semaphore design failed: 16 live threads against a limit of 4, and a "bound to a different
    event loop" error.
  - `ThreadPoolExecutor` joins its workers at exit (3.13 s) where daemon threads don't (0.04 s).
  - The class tables above produce the US-003 AC table.

## Related Documentation

- `docs/spikes/browser-egress.md` §4 "T4.3 — proxy"; `spikes/browser_egress/proxy.py` `_authorize`
  (:638), `parse_allowlist` (:243)
- `url_validator.py`: `canonicalize_host` :136, `private_address_class` :222 (embedded-IPv4 unwrap
  chain), `normalize_domain_entries` :325, `hostname_matches` :362, `matched_entry` :379
- `pipeline/config_bounds.py`, `pipeline/config_overlay.py`, `pipeline/retrieve_limits.py`
  (the settings-reader pattern)
- `tests/test_contract_metrics.py`: the config-registry guards (:91, :1031, :1087, :1153, :1163,
  :1361, and the bounded-reader tuple at :~1388)
- `pipeline/session_policy.py` (`SessionPolicy.denied_hosts`)

## Implementation Notes

## Refinement Notes

### Research Findings

**Decision:** A new resolver in `egress/resolve.py`, not `url_validator.validate_url`.
**Rationale:** `validate_url` refuses every private address, which owner ruling 3 now allows, and it
has no DNS timeout. Editing it would rotate the sanitizer revision and change `/retrieve`.
**Alternatives considered:** A flag on `validate_url`. Rejected: it is a hashed source, and it mixes
two policies in one function.

**Decision:** Move only `KNOWN_CONFIG_KEYS`, the file read, the overlay merge and the entries-budget
reader to `pipeline/config_load.py`. `retrieval_app` keeps `_load_config`, `_apply_config_overlay`
and `_warn_unknown_config_keys` as wrappers.
**Rationale:** The proxy must load the same config without importing `retrieval_app`. The tests
monkeypatch the `retrieval_app` names, and `_load_config`'s `__file__`-relative path breaks if it
moves into `pipeline/`.
**Alternatives considered:** A second loader in `egress/`. Rejected: the known-key sets would drift.

**Decision:** A `metadata` class that outranks every other class.
**Rationale:** With private allowed by default, AWS's IPv6 metadata (`fd00:ec2::254`, ULA) and
Alibaba's (`100.100.100.200`, CGNAT) would otherwise be reachable by default, against owner ruling 3.
Azure's `168.63.129.16` is public-range.

**Decision:** Explicit network tables, never `ipaddress.is_*`.
**Rationale:** These were measured wrong for this use: `::1`, `::/8` and NAT64 are `is_reserved`,
`fec0::/10` and NAT64 are `is_global`, and the documentation ranges are `is_private`.

**Decision:** A dedicated daemon-thread pool owned by a `Resolver` instance.
**Rationale:** It bounds threads by construction, its queue wait counts against the timeout, and it
doesn't hold up process exit.
**Alternatives considered:**
- A semaphore around `wait_for`: measured to leak threads.
- `ThreadPoolExecutor`: measured to hold up exit.
- The default executor: shared and narrow.

### Scope Adjustments

- validate-epic round 1 split the old US-001 into US-001 (loader extraction) and US-002 (package and
  config). Old US-002–US-004 became US-003–US-005.
- validate-epic round 2 added US-006 (the proxy's config load), appended last so the US-001–US-005
  numbers other specs cite do not move.

### Decisions Made

- Flat `allow_*` switches replace the nested `address_classes` block.
- The egress allowlist normaliser accepts single-label names and IP literals.
- The pin prefers IPv4.
- Step 9 compares resolved addresses with IP-literal denylist entries, both sides expanded with
  `embedded_ipv4`.
- `decide` returns `Allowed(host, pin)`; `Pinned` stays hostless.
- Nothing in spec 1 logs; spec 2 owns every proxy log line.

## Clarifications

### Session 2026-12-28

- **Q:** How does the proxy decide which public hosts are reachable? **A:** `allowed_hosts: ["*"]` by
  default, meaning any host. An operator may narrow it; empty or broken refuses everything.
- **Q:** Private/LAN addresses? **A:** Allowed by default (owner ruling, after the risk was stated).
  Loopback is refused by default and the operator can open it. Cloud metadata and link-local are
  refused unless named.
- **Q:** Ports? **A:** 80 and 443 by default, operator-configurable.
- **Q:** Code layout? **A:** A new `egress/` package.

### Session 2026-12-28 (validate-epic round 1)

The owner chose to fix the specs and re-run. The fixes follow the shared round-1 decisions.

- **US-001 can't pass the suite as scoped.** Split into the loader extraction (US-001) and the
  package and config (US-002). US-002 adds the `docs/configuration.md` key table and the key
  classification, carves out the allowlists in shipped-equals-default (the `promptguard_threshold_ceiling`
  precedent), and adds `egress/config.py` to `_CONFIG_READER_MODULES`. `_load_config` stays in
  `retrieval_app`.
- **The DNS semaphore doesn't bound threads** (measured). Replaced by a per-instance daemon-thread
  pool, with queue wait inside the timeout and queued lookups cancelled on timeout.
- **"Named explicitly" for link-local and metadata** means the operator sets `allow_link_local` /
  `allow_metadata` to `true`. The keys are flat, so the overlay merges them per leaf. A missing
  switch takes its shipped default.
- **Address classes are explicit tables.** Added NAT64 (`64:ff9b::/96`, `64:ff9b:1::/48`), Azure
  `168.63.129.16`, `fec0::/10` (private), all of `0.0.0.0/8` (unspecified), IPv4-translated, and
  the Teredo client rule. "More restrictive" means the lowest precedence index.
- **Single-label allowlist entries are valid**, through an egress normaliser. `.suffix` entries need
  two labels.
- **Allowlist matching is `matched_entry`.** Denylist matching is suffix. A `%` scope id or a
  bracketed host is `bad_host`.
- **A bad `seed_blocklist` or `denied_hosts` entry refuses boot** (named tokens). It is never dropped
  silently.
- **Step 9 compares resolved addresses with IP-literal denylist entries.** The pin prefers IPv4,
  carries the scope id, and has no hostname.
- **Logging.** `decide` and the resolver log nothing except `egress_decide_internal_error —
  type=<ClassName>` (superseded in round 2: `decide` logs nothing at all).
- **Shared types live in `egress/types.py`.** `EgressConfig.degraded_reasons()` and `hosts_label()`
  are the reportable state.
- **The property test uses seeded stdlib `random`.** There is no `hypothesis` dependency.
- **Not taken:**
  - A `dns_busy` token or a pending-queue cap. The queue is bounded by spec 2's connection cap, and
    each queued lookup is bounded by the timeout.
  - A per-session DNS cap. Spec 3 can add one later.
  - Re-ranking stories to P2. All five are the MVP core that spec 2 cannot ship without.

### Session 2026-12-28 (validate-epic round 2)

The owner chose to fix and re-run again (and `keygen --if-missing`, which is spec 5's). These fixes
follow the binding round-2 interface decisions shared by all six specs.

- **`Pinned.host` seam with spec 2 (critical).** `decide` now returns `Allowed(host, pin)`: `host`
  is the canonical host for the `Host:` header, the `allow` log and denylist matching; `pin` is the
  hostless `Pinned(ip, port, scope_id)` the dial step receives. Spec 2 passes `resolver` and cites
  US-005.
- **No story composed the proxy's config load.** New US-006: `load_proxy_config()` finds
  `config.yaml` beside the package's parent, applies the overlay, parses `egress:` and maps every
  failure to a closed boot token. Siblings read their keys from `loaded.raw` (superseded in round 3: sibling parsers run inside the loader).
- **Nested blocks.** All egress keys are direct leaves of `egress:`; specs 2–4 follow the same rule
  (their nested `bounds:` / `sessions:` blocks are flattened in their own specs).
- **US-001 broke the bounded-reader guard.** The guard's `("retrieval_app.py", "lifespan")` entry
  moves to `pipeline/config_load.py` in US-001. The moved functions no longer log; the
  `retrieval_app` wrappers keep today's lines.
- **US-002 gaps.** The `egress` Top-level keys row; per-token exception subclasses so
  `str(exc) == token` despite the helpers' messages; the reader-sweep rules; `invalid_detail()`
  closed codes (with the entry index, never its text) so an operator learns why the allowlist is
  invalid.
- **Underscores.** `egress.hostnames.canonical_host` accepts ASCII names with `_` (compose service
  names), used by the host-list normaliser and by `decide` step 3.
- **Step 9 symmetry.** Both sides expanded with the now-public `embedded_ipv4`.
- **GCE IPv6 metadata** `fd20:ce::254` joins the metadata class.
- **`Resolver.close()`** posts stop sentinels; a fixture closes every test resolver.
- **Logging.** `decide` logs nothing; `Refused` carries `exc_type` for `internal_error` and spec 2
  logs it. `CancelledError` propagates.
- **Smaller fixes.** The `2001:db8::1` allowlist AC (a reserved address) is replaced with a public
  one; a scoped deny entry refuses boot; `.10.0.0.5` suffix entries are rejected; "lowest
  precedence" is reworded as "highest-ranked (lowest index)"; a two-refused-classes resolver case
  is added.
- **Deviation from the round-2 decision text:** the invalid-allowlist reason lives in
  `invalid_detail()`, not in `degraded_reasons()`, because `degraded_reasons()`'s two fixed tokens
  are what spec 4 maps to `/health` and must stay a closed pair.

### Session 2026-12-28 (validate-epic round 3)

- **Config seam adopted literally (R2 decision A).** US-006's `load_proxy_config()` now returns a
  typed `ProxyConfig` and runs every sibling parser inside itself: spec 2 US-002 (`listener`,
  `bounds`), spec 3 US-002 (`sessions`), spec 4 US-001 (`admin_socket_path`), imported lazily in a
  fixed sequence. One post-parse hook, `_CROSS_CHECKS`, hosts spec 3's `check_registry_dir` and spec
  4's `check_socket_dirs` (`socket_dirs_shared`), in that order.
  The `raw` mapping is gone: no sibling reads the merged dict outside a parser.
- **One error hierarchy.** `ProxyConfigRefusal` is dropped; `ConfigMissing`, `ConfigUnreadable` and
  one subclass per overlay token join the per-token `EgressConfigError` subclasses.
  `PROXY_CONFIG_TOKENS` ⊆ spec 2's `BOOT_TOKENS`.
- **Overlay log line: dropped from the proxy.** `overlay_keys` is `None` (unset) or a tuple (possibly
  empty), and spec 2's `egress_started` line carries `overlay=<unset|n>`. The API's line and
  `tests/test_app.py:6850-6867` are untouched.
- **`Allowed.host` stays unbracketed**; spec 2 brackets IPv6 literals in `Host:`.
- US-003: `egress.addresses.classify` compares exact metadata addresses by integer value, so an IPv6
  zone id (`fd00:ec2::254%1`) cannot miss the match. Known limit: under `64:ff9b::/96` and
  `64:ff9b:1::/48` only the RFC 6052 `/96` layout is read, not the other prefix lengths.

## Open Questions

- [ ] T4.5: `pipeline/session_policy.py` refuses private origins in a session's read set
      (`private_origin`). With the proxy allowing private by default, T4.5 must decide whether a
      session may *navigate* to a LAN origin. Not this epic's concern: the proxy enforces only
      `denied_hosts`. Non-blocking.
