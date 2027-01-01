# The egress proxy

The egress proxy reaches private and LAN addresses by default; set `egress.allow_private: false` to refuse them. Set it for any deployment that does not need LAN access: the shipped defaults let the proxy reach any host on ports 80 and 443, including everything on the networks it joins.

This page is the operator's reference. It is tied to the code by `tests/test_egress_docs.py`: the token tables, the degraded reasons, the quoted defaults and the two compose commands are checked against the source, so a change to any of them is red until this page agrees.

## What it is

Forage's own HTTP forward proxy, run from the same image (`python -m egress serve`) in its own container behind the `egress` compose profile. It is the browser tier's only route out, and a building block for later tool traffic.

- It listens on a unix socket. A client with `network_mode: none` (no network interfaces at all) reaches it through a shared volume (topology B): the proxy is the only service on the outbound `egress-out` bridge.
- It carries traffic only for **sessions**. A client registers a session over a separate, authenticated registration socket (HMAC over a shared key file) and presents the session credential on every request; a request without a live session is refused `no_session`.
- Every connection is checked before any byte leaves: the host allowlist, the port list, the address class of every resolved address, and the denylists. DNS is resolved inside the proxy and the connection goes to the one pinned address.

## What it guarantees and what it doesn't

It governs *where* a connection may go, not *what* is sent there.

- HTTPS passes through uninspected (`CONNECT`). The proxy cannot see a URL path, a header or a body inside the tunnel.
- The `not_tls` check is a first-byte filter: it refuses a tunnel whose first byte is not a TLS handshake record. It does not prove the rest of the stream is TLS.
- An allowed host receives whatever is sent to it.
- Refusals that happen **before** the CONNECT `200` are sent to the client with an `X-Egress-Refused` header carrying the closed token. Refusals **after** it (`not_tls`, the byte caps, idle and lifetime limits) cannot be sent, because the response is already on the wire; they are log and counter only.
- The `allow` log line keeps the host and the pinned IP as operator audit data. **The proxy's logs are therefore browsing history.** They are kept for as long as the operator's log driver keeps them, and that retention is the operator's choice: set it deliberately, and treat the log as sensitive.

## Defaults

The shipped `egress:` block in `config.yaml`, for the keys an operator narrows:

<!-- egress-defaults -->
```yaml
egress:
  allowed_hosts: ["*"]
  allowed_ports: [80, 443]
  allow_private: true
  allow_loopback: false
  allow_link_local: false
  allow_metadata: false
  denied_hosts: []
```

Socket paths, bounds and session limits are in [`configuration.md`](configuration.md#the-egress-block).

In words:

- **Hosts:** any host (`["*"]`). **Ports:** 80 and 443.
- **Private addresses are reachable:** RFC 1918, CGNAT `100.64.0.0/10`, `198.18.0.0/15`, IPv6 ULA `fc00::/7` and site-local `fec0::/10`.
- **Loopback is refused** (`127.0.0.0/8`, `::1`). Open it with `egress.allow_loopback: true`.
- **Link-local is refused** (`169.254.0.0/16`, `fe80::/10`) unless the operator sets `egress.allow_link_local` to `true`.
- **Cloud metadata is refused** unless the operator sets `egress.allow_metadata` to `true`. "Metadata" means the fixed addresses `169.254.169.254`, `169.254.170.2`, `169.254.170.23`, `fd00:ec2::254`, `fd20:ce::254`, `100.100.100.200`, `192.0.0.192` and `168.63.129.16`, and the fixed provider names.
- **Unspecified, multicast and reserved addresses are always refused**; no switch opens them.
- An IPv6 address under the well-known NAT64 prefix `64:ff9b::/96` is classified by the **embedded IPv4** address (the low 32 bits), so `64:ff9b::a9fe:a9fe` is metadata, not public. The local-use NAT64 prefix `64:ff9b:1::/48` is **reserved** and always refused: a translator there may place the IPv4 address in any of RFC 6052's layouts, so the address alone cannot say what it reaches. Network-specific NAT64 prefixes are a residual (see [Residuals](#residuals)).

## Narrowing

What to set, in order of how much it narrows:

- **Named hosts** (`egress.allowed_hosts`). A bare entry is the exact host (`example.com`). A leading-dot entry (`.example.com`) matches the apex **and** every subdomain, the same rule as `url_validator.hostname_matches`. `*` alone is any host. Single-label LAN names (`nas`) and underscores (`my_db`) are valid in the proxy's lists. IP literals are allowed.
- **Ports** (`egress.allowed_ports`): a non-empty list of integers.
- **`egress.allow_private: false`** refuses every private address class.
- **Denylists:** the top-level `seed_blocklist` together with `egress.denied_hosts`. A session may add its own.

### Applying a narrowing in the container

The overlay is the way; the image bakes `config.yaml`. Use a nested `egress:` block. A flat dotted key (`egress.allowed_hosts:`) is refused with `overlay_unknown_key`.

1. Write `compose/egress-overlay.yaml`:

   ```yaml
   egress:
     allowed_hosts: [".example.com", "nas"]
     allow_private: false
   ```

2. Make it readable by the image's `poppy` user (`chmod 0644`, or group-readable by poppy's gid). The proxy runs as `poppy`; an unreadable overlay refuses boot with `overlay_unreadable`.
3. Add a third compose file, `compose/egress-local.yml`. It is operator-owned and never edited in the repository:

   ```yaml
   services:
     egress-proxy:
       volumes: ["./egress-overlay.yaml:/app/egress-overlay.yaml:ro"]
       environment: {FORAGE_CONFIG_OVERLAY: /app/egress-overlay.yaml}
   ```

4. Apply it with the canonical `up -d` command plus the third file:

   ```bash
   docker compose -f compose/minimal.yml -f compose/egress.yml -f compose/egress-local.yml --profile egress up -d
   ```

   This **recreates** `egress-proxy`, because its definition changed. Do not use `docker compose restart` for this step: a restart reuses the old container, so a new mount or environment variable is never seen.

**Every later command for that deployment must name the third file too** (`up`, `run`, `restart`). A plain two-file `up -d` recreates the proxy on the shipped defaults (any host, private reachable) and silently drops the narrowing.

**Verify after every `up`:** the `egress_started` log line must show `overlay=<n>`, not `overlay=unset`.

Topology: keep the proxy alone on the `egress-out` network, as `compose/egress.yml` ships it. Do not attach it to a network you do not want reachable.

## Fail-closed behaviour

- An empty, missing or broken `allowed_hosts` or `allowed_ports` refuses **everything**. The proxy stays up, soft-closed, and reports `degraded` with `allowlist_invalid` or `ports_invalid`.
- The proxy **refuses to boot** on a bad `seed_blocklist` or `egress.denied_hosts` entry (`seed_blocklist_invalid`, `egress_denied_host_invalid`), while the API only drops a bad `seed_blocklist` entry with a warning. The two differ on purpose: a dropped denylist entry on the proxy would fail open.

## Running it

Run every command from the repository root. Every overlay service takes its image from `${FORAGE_EGRESS_IMAGE:-ghcr.io/washingbearlabs/forage:1.6.0}`: by default the same release the compose fragments pin, the first that includes the egress proxy (contract 1.11.0; `1.6.0` is NOT YET PUBLISHED, and until the v1.6.0 tag publishes the pull fails with `manifest unknown`). Set `FORAGE_EGRESS_IMAGE` only to run another image, at or after that release, and then set it on every command, because Compose interpolates every service before it applies profiles.

<!-- egress-compose -->
```bash
docker compose -f compose/minimal.yml -f compose/egress.yml --profile egress up -d
```

- **Both `-f` files are named on purpose.** `minimal.yml` sets the project name `forage-minimal`; a command naming only `egress.yml` lands in another project with empty volumes. `full.yml` users substitute it for the first file.
- **`--profile egress` is required.** Without it nothing starts, and `/health` reports `egress_proxy_unavailable`, loudly and as intended.
- **`FORAGE_EGRESS_STATUS_SOCKET`** is set by `compose/egress.yml` on the API service to the admin socket path (`/run/forage/egress-admin/admin.sock`), so `/health` and `/metrics` can read the proxy's status. Unset, nothing is polled and the API reports no egress proxy. The key reference is in [`docs/configuration.md`](configuration.md).
- **`egress-keygen`** is a one-shot service that runs `keygen --if-missing`. The first `up` writes the key; every later `up` exits 0 with one fixed line saying a valid key already exists. The proxy waits on it with `condition: service_completed_successfully`.

### Socket directories and groups

Three socket directories, each owned by its own group at mode 2770:

| Directory | Group (gid) | Who joins |
|---|---|---|
| `/run/forage/egress` | 3001 | the proxy, and the client that uses the proxy |
| `/run/forage/egress-registry` | 3002 | the proxy, and the client that registers sessions |
| `/run/forage/egress-admin` | 3003 | the proxy, and the Forage API (`group_add: ["3003"]`) |

The key volume is at `/run/forage/egress-key`, gid 3002. The API mounts only the admin volume, and never holds the key.

The control is the socket directory's group and mode 2770, **not** a read-only mount: a read-only mount does not stop `connect()` to a unix socket.

### Volumes created by an older image

Docker copies the image's directory owner and mode into a named volume only when the volume is empty. If a volume was created before the image carried these directories, it keeps the old ownership. Stop the stack, remove the volume with `docker volume rm`, then `up` again. The volumes are named with the project prefix:

- `forage-minimal_egress-proxy-sock`
- `forage-minimal_egress-registry`
- `forage-minimal_egress-admin`
- `forage-minimal_egress-key`

(`forage-full_…` for `full.yml`.) Removing `…_egress-key` also replaces the key, so registered clients re-register.

## Health

- **`python -m egress status`** prints the proxy's status document (read from the admin socket) and exits non-zero when it cannot. The compose healthcheck runs it.
- **The API's `/health`** carries an `egress_proxy` capability when a configured proxy answered its last poll, and two degraded reasons, `egress_proxy_unavailable` and `egress_proxy_degraded` (see below). `/health` always returns 200; the truth is in the body.
- **`/metrics.egress`** holds `configured`, `polls` and a `proxy` block. It is an in-memory read of the last poll, and it is zeroed (`status: unknown`) when the status is more than **30 seconds** stale, so a dead proxy never shows old numbers as current.

## Refusal tokens

### Proxy refusals

`Where` says when the client can see the token: before the response line, after it (log and counter only), or at boot. `client_gone` and `upstream_gone` are outcomes, not refusals, and are documented in [`MONITORING.md`](../kit_tools/docs/MONITORING.md).

| Token | Meaning | Where |
|---|---|---|
| `address_link_local` | A resolved address is link-local and `egress.allow_link_local` is off. | before response |
| `address_loopback` | A resolved address (or a loopback name) is loopback and `egress.allow_loopback` is off. | before response |
| `address_metadata` | A resolved address or name is cloud metadata and `egress.allow_metadata` is off. | before response |
| `address_multicast` | A resolved address is multicast. Always refused. | before response |
| `address_private` | A resolved address is private and `egress.allow_private` is false. | before response |
| `address_reserved` | A resolved address is in a reserved range. Always refused. | before response |
| `address_unspecified` | A resolved address is unspecified (`0.0.0.0/8`, `::`). Always refused. | before response |
| `allowlist_invalid` | `allowed_hosts` is missing, empty or broken: everything is refused. | before response |
| `bad_host` | The destination host is not a valid host name or address. | before response |
| `bad_port` | The destination port is not in `allowed_ports`. | before response |
| `denied_host` | The host, or an address it resolved to, is on a denylist. | before response |
| `dns_failure` | The name did not resolve to any usable address. | before response |
| `dns_timeout` | The lookup did not finish within `dns_timeout_seconds`, or the resolver already holds its limit of queued and running lookups (64: four per each of its 16 workers), so this one was refused without queueing. | before response |
| `internal_error` | The proxy hit a fault of its own and closed the connection. | before response, after response |
| `not_allowlisted` | The host is not in `allowed_hosts`. | before response |
| `ports_invalid` | `allowed_ports` is missing, empty or broken: everything is refused. | before response |
| `bad_request` | The request line or headers could not be parsed. | before response, after response |
| `use_connect` | An `https://` URL was sent as a plain request; HTTPS must use `CONNECT`. | before response |
| `request_too_large` | The request line or head exceeded its bound. | before response |
| `header_timeout` | The request head was not read within `header_timeout`. | before response |
| `busy` | The proxy is at `max_connections` or `max_pending`. | before response |
| `background` | The connection arrived on the background socket. | before response |
| `no_session` | No session credential, or one the proxy does not know. | before response |
| `session_closed` | The session was revoked or expired. | before response, after response |
| `session_busy` | The session is at `max_connections_per_session`. | before response |
| `connect_timeout` | The upstream did not accept within `connect_timeout`. | before response |
| `connect_failed` | The upstream refused or failed the connection. The proxy tries only the pinned address. | before response |
| `not_tls` | The first byte of a tunnel was not a TLS record. | after response |
| `byte_cap` | A tunnel reached `max_tunnel_bytes` in one direction. | after response |
| `idle_timeout` | A tunnel carried no byte for `idle_timeout`. | after response |
| `lifetime_exceeded` | A tunnel outlived `max_lifetime`. | after response |
| `slow_reader` | The client did not drain the tunnel fast enough. | after response |
| `socket_path_occupied` | Another live process holds the socket path. | boot |
| `config_missing` | The base `config.yaml` is missing. | boot |
| `config_unreadable` | The base `config.yaml` could not be read or parsed. | boot |
| `overlay_missing` | `FORAGE_CONFIG_OVERLAY` names a path that is not a regular file. | boot |
| `overlay_unreadable` | The overlay could not be read (permissions, size, encoding, YAML). | boot |
| `overlay_not_mapping` | The overlay is not a mapping. | boot |
| `overlay_unknown_key` | The overlay holds a key the proxy does not know (for example a flat dotted key). | boot |
| `overlay_null_value` | The overlay holds a null value. | boot |
| `overlay_shape_mismatch` | The overlay gives a mapping where a leaf is expected, or the reverse. | boot |
| `egress_not_mapping` | `egress:` is not a mapping. | boot |
| `egress_unknown_key` | `egress:` holds a key the proxy does not know. | boot |
| `egress_switch_not_bool` | An `allow_*` switch is not a boolean. | boot |
| `egress_timeout_out_of_range` | `dns_timeout_seconds` is outside its range. | boot |
| `egress_denied_host_invalid` | An `egress.denied_hosts` entry is invalid. Boot is refused so the denylist never fails open. | boot |
| `seed_blocklist_invalid` | A `seed_blocklist` entry is invalid. Boot is refused. | boot |
| `bounds_out_of_range` | A listener bound is outside its range. | boot |
| `socket_path_not_absolute` | A socket path is not absolute. | boot |
| `socket_path_too_long` | A socket path is too long for a unix socket. | boot |
| `socket_paths_equal` | Two socket paths are equal. | boot |
| `sessions_invalid` | A session limit is invalid. | boot |
| `registry_path_invalid` | The registry socket or key path is invalid. | boot |
| `admin_socket_path_invalid` | The admin socket path is invalid. | boot |
| `socket_dirs_shared` | Two sockets that must be separate share a directory. | boot |

### Registry replies

| Token | Meaning | Where |
|---|---|---|
| `bad_mac` | The request's HMAC did not verify against the key. | registry reply |
| `malformed` | The request was not a well-formed registry message. | registry reply |
| `oversize` | The request exceeded the registry's size limit. | registry reply |
| `stale` | The request's timestamp is outside the accepted window. | registry reply |
| `replay` | The request's nonce was already used. | registry reply |
| `registry_busy` | The registry is serving too many requests. | registry reply |
| `registry_unavailable` | The registry has no usable key. | registry reply |
| `bad_snapshot` | The session's policy snapshot is invalid. | registry reply |
| `bad_lease` | The requested lease is outside its bounds. | registry reply |
| `too_many_sessions` | The proxy is at `max_sessions`. | registry reply |
| `unknown_session` | The session id is not one the proxy issued. | registry reply |
| `session_closed` | The session is already closed. | registry reply |
| `registry_unreachable` | The client could not connect to the registry socket. | client |
| `registry_timeout` | The registry did not answer in time. | client |
| `registry_bad_reply` | The registry's reply was not understood. | client |

A token in both vocabularies (`session_closed`) appears once in each table; that is not a duplicate.

## Degraded reasons

The proxy's own reasons appear in its status document. The API's two appear in `/health` `degraded_reasons`.

| Reason | Meaning |
|---|---|
| `allowlist_invalid` | `allowed_hosts` is missing, empty or broken. The proxy refuses everything. |
| `ports_invalid` | `allowed_ports` is missing, empty or broken. The proxy refuses everything. |
| `reaper_stalled` | The session reaper has not run for more than ten seconds; expired sessions are not being cleared. |
| `registry_clock_regressed` | The wall clock moved backwards; the registry cannot trust timestamps. |
| `registry_unavailable` | The registry key is missing or unusable; no session can register. Usually a keygen that never ran. |
| `egress_proxy_unavailable` | The API has a proxy configured but no fresh status (unreachable, or no poll has completed yet). |
| `egress_proxy_degraded` | The API has a fresh status and it says `degraded`; run `python -m egress status` for the proxy's own reasons. |

A reason in both vocabularies (for example `registry_unavailable`, also a registry reply) appears once in each table.

## Key rotation

<!-- egress-rotate -->
```bash
docker compose -f compose/minimal.yml -f compose/egress.yml --profile egress run --rm egress-keygen --rotate
```

`egress-keygen`'s entrypoint carries `keygen --out <key path>`, so the trailing `--rotate` replaces the default `--if-missing`. The key is replaced atomically at mode 0440. With no key present it refuses with `egress_key_absent`, which usually means the wrong `-f` files and so the wrong project.

Then restart `egress-proxy`. Here a restart is right, because only the key file changed:

```bash
docker compose -f compose/minimal.yml -f compose/egress.yml --profile egress restart egress-proxy
```

(Name `-f compose/egress-local.yml` as well if you narrowed it.) Sessions are dropped on the proxy restart and clients re-register. The API never holds the key, so it is not restarted. Once the browser tier's controller ships, it reads the key too and must also be restarted.

## Residuals

These are known and accepted. Read them before you expose anything through the proxy.

- **Every address on any network the proxy joins is reachable under the default**, including the Docker bridge gateway and host ports published on `0.0.0.0`. Narrow with `egress.allow_private: false` and named hosts.
- **The Forage API itself**, if it is reachable from the proxy's networks: with `FORAGE_API_TOKEN` unset, page JavaScript can drive it as a confused deputy. If you keep private addresses on, set `FORAGE_API_TOKEN` and bind published ports narrowly (for example `127.0.0.1:8020:8020`).
- **DNS rebinding to private addresses is allowed by design** under the default; the address is classified once and pinned, and private is a permitted class.
- **No address fallback:** if the pinned address fails, the connection fails (`connect_failed`); the proxy does not try another.
- **IPv6 is unproven in conformance.**
- **arm64 conformance is not run.**
- **Network-specific NAT64 prefixes are not recognised.** An address under an operator's own NAT64 prefix looks like a plain IPv6 address and is classified as one, so on a network whose translator uses such a prefix a metadata or loopback destination can pass as public. (The well-known `64:ff9b::/96` is read; the local-use `64:ff9b:1::/48` is refused outright.) Narrow with named hosts, or do not attach the proxy to a network with such a translator.
