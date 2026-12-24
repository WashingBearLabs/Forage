# Browser-egress spike (throwaway)

Phase 6.5 spike for the epic `forage-browser-egress-spike`. It checks whether a
sandboxed Chromium can be given exactly one way out — a Forage egress proxy —
under two topologies (internal bridge networks; no network at all), and what
control, isolation and session-identity design the T4.x epics should use.

**This code is throwaway.** The T4.4 epic deletes it, together with
`tests/spike_browser_egress/` and the `spike` dependency group in
`pyproject.toml`. Findings are recorded in `docs/spikes/browser-egress.md`.

## Running

```bash
uv sync --extra dev --extra cpu --group spike   # Playwright lives only in the `spike` group
uv run pytest tests/spike_browser_egress        # hermetic tests; no browser, no network
```

`uv sync` is exact: omit `--group spike` and Playwright is uninstalled. Live
runs also need `uv run playwright install chromium` (CI never does this) and
Docker; scratch output goes to `spikes/browser_egress/out/` (gitignored).

## Never ship this

Do **not** copy anything from `spikes/` into the Forage image. The root
`Dockerfile`'s `COPY` list is filename-enumerated, and
`tests/test_dockerfile.py` fails if any `COPY` line names `spikes/`. The
spike's own Dockerfiles build from the repo root (they copy `url_validator.py`),
so `spikes/` is deliberately **not** in the root `.dockerignore`.
