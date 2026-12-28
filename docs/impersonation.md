# The impersonating fetch transport: update runbook

How to update, verify, roll back or turn off the `impersonate` transport. The settings
themselves (precedence, boot probe, CA store) are in
[`configuration.md` § Fetch transport](configuration.md#fetch-transport).

## What it does and does not do

Under `impersonate`, `/retrieve` fetches pages with `curl_cffi` and its `chrome` profile.
That reproduces Chrome's **passive TLS and HTTP/2 fingerprint**, with the profile's headers
and User-Agent. It does nothing else:

- it runs no JavaScript, so a JavaScript challenge is still not solved;
- it does not change the IP address the site sees;
- it keeps no cookies across fetches (cookies are carried only across the redirect hops of
  one fetch).

The SSRF rules, DNS pinning, the redirect bound and the decoding limits are the same as
under `httpx`.

## Default and opt-out

`config.yaml` ships `retrieve.fetch_transport: impersonate`, so impersonation is on
unless you opt out. `FORAGE_FETCH_TRANSPORT` overrides the file:

```bash
FORAGE_FETCH_TRANSPORT=impersonate   # the default
FORAGE_FETCH_TRANSPORT=httpx         # emergency switch: turn it off
```

The switch needs a container restart, not a rebuild. `GET /health` reports the loaded
transport in `fetch_transport`, and curl_cffi's version in `fetch_impersonation_version`.

## Bundled stack

The curl_cffi wheel bundles its own native code: libcurl, BoringSSL, zlib, Brotli, zstd and
nghttp2, among others. **Debian updates never reach it, and image scanners that read the
Debian package database do not see it.** The only way to patch it is to upgrade curl_cffi.

To list what an image actually carries:

```bash
docker run --rm --network none --entrypoint /app/.venv/bin/python <image> \
  -c 'import curl_cffi; print(curl_cffi.__version__); print(curl_cffi.__curl_version__)'
```

## Advisory watch

The repo owner checks GitHub security advisories and releases for both upstreams:

- [`lexiforest/curl_cffi`](https://github.com/lexiforest/curl_cffi)
- [`lexiforest/curl-impersonate`](https://github.com/lexiforest/curl-impersonate)

They are checked at each Forage release, and within 7 days of a published advisory.

**No CI job audits dependencies.** Advisory watching is manual.

## Tier 1: security bump

Use this for an advisory against the bundled stack, with no profile change. The transport
asks for the `chrome` alias, so read the release notes: if the upgrade moves what `chrome`
means, follow Tier 2.

Before you start, run the [soak](#soak-baseline) against an image of the current `main`, so
step 4 has a slope to compare with.

1. **Upgrade the lock.** If the advisory makes older versions unsafe, raise the floor in
   **both** places first: `curl_cffi>=` in `pyproject.toml` and `CURL_CFFI_FLOOR` in
   `pipeline/fetch_transport.py`. A raised floor also means updating the expected value in
   `tests/test_fetch_transport.py` (`test_curl_cffi_floor_value`) and the floor quoted in
   `configuration.md`. Then:

   ```bash
   uv lock --upgrade-package curl_cffi
   git diff uv.lock   # check the new curl-cffi version and its wheel hashes
   uv sync --extra dev --extra cpu --extra mcp --group spike
   ```

2. **Run the suite.** It includes the version-floor guard and the guard in
   `tests/conftest.py` against unfaked curl sessions.

   ```bash
   uv run pytest
   ```

3. **Build a candidate and run the transport smoke** against it, from the repository root.
   Every line must be `ok:` and the command must exit 0.

   ```bash
   docker build -t forage:candidate .

   tls_dir="$(mktemp -d)"
   openssl req -x509 -newkey rsa:2048 -nodes -days 1 \
     -subj /CN=pinned.invalid -addext subjectAltName=DNS:pinned.invalid \
     -keyout "${tls_dir}/key.pem" -out "${tls_dir}/cert.pem"
   # The image runs as a non-root user; the throwaway pair must be readable.
   chmod 755 "${tls_dir}"
   chmod 644 "${tls_dir}/key.pem" "${tls_dir}/cert.pem"
   docker run --rm --network none --memory 1g -e PYTHONPATH=/app \
     -v "${PWD}/transport_smoke.py:/smoke/transport_smoke.py:ro" \
     -v "${tls_dir}:/smoke/tls:ro" \
     --entrypoint /app/.venv/bin/python forage:candidate /smoke/transport_smoke.py
   rm -rf "${tls_dir}"
   ```

4. **Run the soak** on a Linux host against `forage:candidate` and compare the slope with the
   one from the current `main` image on the same host. See [Soak baseline](#soak-baseline).
5. **Merge.**

## Tier 2: profile change or rising refusals

Use this when the upgrade changes the Chrome profile, or when sites refuse Forage more often
than before. Do all of Tier 1, then run the scorecard A/B on thelab before merging, using the
procedure in [`scorecard.md` § Re-running](scorecard.md#re-running). Record the result in
`scorecard.md`.

## Rollback

Either of these:

- **Turn impersonation off:** set `FORAGE_FETCH_TRANSPORT=httpx` and restart. This is the
  fast path. It needs no rebuild.
- **Revert the upgrade:** revert the whole bump commit (`uv.lock`, and the floor if you
  raised it) and ship the rebuilt image. A lock below the floor makes boot refuse
  `impersonate`, so never revert one without the other. This also restores whatever the
  advisory described.

## arm64

CI's `smoke-arm64` job builds an arm64 candidate on a native runner and runs the same
transport smoke, and `publish` depends on it. A bump that breaks the aarch64 wheel therefore
fails CI rather than shipping. `publish` rebuilds the arm64 leg itself, and those layers are
not compared with the smoked candidate.

## Soak baseline

**Baseline slope: 0.000 KiB per 1000 fetches** (2026-12-26, the owner's lab host, image built
from `epic/forage-tls-impersonation` at `4350219`, curl_cffi 0.17). RSS held at 47,452 KiB for all
20,000 fetches. Compare an upgrade's slope with this one on the same host.

The soak makes many one-session-per-hop fetches and prints `rss:<fetches>:<kib>` samples and
a final `slope_kib_per_1000:<float>`. Run it from the repository root on a Linux host:

```bash
docker run --rm --network none -e PYTHONPATH=/app:/smoke \
  -v "${PWD}/transport_smoke.py:/smoke/transport_smoke.py:ro" \
  -v "${PWD}/scripts/transport_soak.py:/smoke/transport_soak.py:ro" \
  --entrypoint /app/.venv/bin/python <image> /smoke/transport_soak.py
```

It exits 0 whatever the slope: you judge it, by comparing it with the old image's. It covers
session create and close over plaintext loopback, not TLS, HTTP/2 or BoringSSL contexts.

## Upstream issues to recheck on upgrade

- [curl_cffi #908](https://github.com/lexiforest/curl_cffi/issues/908): a cancellation can be
  lost while a response is closing.
- [curl_cffi #677](https://github.com/lexiforest/curl_cffi/issues/677): session memory growth
  when `RESOLVE` is used, which every pinned hop does.
