# MCP surface

Forage can serve its two retrieval tools to MCP clients (agent hosts, IDE assistants) at
`/mcp`. It is **off by default** and needs the `mcp` extra, which the published image
carries. This page is the operator's guide: turn it on safely, then connect a client.

## What is served

| Tool | Mirrors | Policy |
|------|---------|--------|
| `search` | `POST /search` | The same operator policy, sanitizer, admission and metrics rules as HTTP |
| `retrieve` | `POST /retrieve` | The same operator policy, sanitizer, admission and metrics rules as HTTP |

Both tools call the very function the HTTP route calls, so a policy that narrows a request
over HTTP narrows it identically here. The tool schemas are part of the versioned contract
(`contract/mcp-tools.json`).

**Not served:** `/extract` (the document-upload route) and any browse tool. `/health` and
`/metrics` stay plain HTTP; `/health` reports `capabilities.mcp` and `/metrics` carries an
`mcp` section.

## Enabling

Set `FORAGE_MCP_ENABLED=1` in the container environment (`0` closes it again). The value is
exactly `1` or `0`; anything else refuses boot. The environment wins over `config.yaml`'s
`mcp.enabled`. Closed, `/mcp` is the ordinary unknown-route 404.

Enabling MCP **without** `FORAGE_API_TOKEN` is allowed, and boot logs one
`mcp_enabled_without_token` WARNING. Treat that warning as a to-do: set a token (below) unless
the network already limits who can reach the port.

## The `mcp:` block

Host and Origin checks are always on. The shipped defaults in `config.yaml`:

```yaml
mcp:
  enabled: false
  allowed_hosts:
    - 127.0.0.1
    - 127.0.0.1:*
    - localhost
    - localhost:*
    - "[::1]"
    - "[::1]:*"
  allowed_origins: []
```

- `allowed_hosts` is the list of `Host` header values Forage accepts. Each entry is exactly
  `host`, `host:port` or `host:*`. Wildcards such as `*` or `*.example` and schemes such as
  `http://` are **refused at boot**. Keep the bare `host` form too: a client that sends no
  port matches only that.
- `allowed_origins` is empty by default. A request with no `Origin` header (every non-browser
  client) passes; a request carrying one is refused unless listed.

To let one compose service reach Forage by name, add **one named entry** through
`FORAGE_CONFIG_OVERLAY` (see [`configuration.md`](configuration.md)). A list in an overlay
*replaces* the base list, so repeat the loopback entries you still want:

```yaml
# overlay.yaml, mounted read-only and named by FORAGE_CONFIG_OVERLAY
mcp:
  allowed_hosts:
    - 127.0.0.1
    - 127.0.0.1:*
    - localhost
    - localhost:*
    - "[::1]"
    - "[::1]:*"
    - forage
    - forage:*
```

`forage:8020` works instead of `forage:*` if you want to pin the port.

> **This list is the DNS-rebinding defence.** A hostile web page can make a victim's browser
> send requests to a name the attacker controls that resolves to your private address; the
> `Host` check is what refuses them. Add only the names your own clients use. Never add a broad
> or public name. The list protects `/mcp` only: the HTTP routes (`/search`, `/retrieve`) have
> no Host check, so set `FORAGE_API_TOKEN` or keep Forage on a private network to protect them.

## Token and HTTP clients

When `FORAGE_API_TOKEN` is set, `/mcp` needs `Authorization: Bearer <token>` like every route
but `/health`. Put the token in the client's **config file** and let the client expand it from
its own environment, for clients that support `${VAR}` expansion. For example a `.mcp.json`:

```json
{
  "mcpServers": {
    "forage": {
      "type": "http",
      "url": "http://127.0.0.1:8020/mcp",
      "headers": {
        "Authorization": "Bearer ${FORAGE_API_TOKEN}"
      }
    }
  }
}
```

Export `FORAGE_API_TOKEN` in the environment that launches the client, from your secret
store, and never paste its value into the file.

**Do not** pass the header on a command line (a client's `--header` or `--token` style
flag): the expanded value then sits in the process argument list and your shell history, where
other users and tools can read it.

If a client cannot expand variables in a config file, use the stdio relay below instead.

## stdio relay (primary path)

Some clients launch servers only as stdio subprocesses. The relay is a small process that
speaks MCP on stdin/stdout to the client and Streamable HTTP to the running Forage. It loads no
model and holds no policy: every call is answered by the service.

Run it **inside the running Forage container**:

```bash
docker exec -i <forage-container> python -m mcp_relay --url http://127.0.0.1:8020/mcp
```

This works on every platform. The exec'd process inherits the container's environment, so the
service's own `FORAGE_API_TOKEN` is used and nothing secret crosses the command line, and
loopback is in the default `allowed_hosts`. Register that command as the client's stdio server
(`command: docker`, `args: ["exec", "-i", "<forage-container>", "python", "-m", "mcp_relay", "--url", "http://127.0.0.1:8020/mcp"]`).

### From a checkout

With the `mcp` extra installed (`uv sync --extra mcp`):

```bash
uv run python -m mcp_relay --url http://127.0.0.1:8020/mcp
```

`FORAGE_API_TOKEN` must be in the **launching environment**. Use the client's environment
pass-through (inherit or reference the variable by name), never a literal value in a JSON
`env` block. The relay prints protocol messages on stdout only; diagnostics go to stderr and
never include the token.

### `docker run --network host`

Linux only, and not recommended: it hands the relay the host's whole network namespace. Prefer
`docker exec -i` above.

## Troubleshooting

| Status | Meaning | Fix |
|--------|---------|-----|
| 401 | Missing or wrong bearer token | Export `FORAGE_API_TOKEN` to the client; it must equal the service's |
| 421 | The `Host` header is not in `mcp.allowed_hosts` | Add the exact name your client uses (`host`, `host:port` or `host:*`) via the overlay |
| 403 | The `Origin` header is not in `mcp.allowed_origins` | Non-browser clients send none; add the origin only if a browser client is intended |
| 404 | Gate closed (`FORAGE_MCP_ENABLED` is not `1`), or a wrong path | Check `/health`'s `capabilities.mcp` and use `/mcp` |
| 413 | Request body too large | Send a smaller call |
| 3xx | `/mcp` never redirects | A proxy in front is rewriting; point the client at Forage directly |

Also: 400, 405 and 406 mean a malformed request, a wrong method (use `POST`) and a missing
`Accept` header respectively; `/metrics` `mcp.refusals` counts each.

The relay reports a fixed message on stderr when Forage is not reachable or refuses it; it
never echoes the token.

## Treat results as untrusted

Tool results are third-party web content. Forage's content verdicts are detection, not a
guarantee, so the client and its model must still treat every result as untrusted input. See
[`SECURITY.md`](../SECURITY.md).
