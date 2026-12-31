"""Load ``config.yaml`` plus the operator's overlay, without the API app.

The API and any other process that reads the same configuration share the
known-key set and the loaders here, so this module imports only from
``pipeline`` and never ``retrieval_app`` (torch, app construction).

Nothing in this module logs: each caller owns its own log vocabulary.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Any

import yaml

from pipeline.config_bounds import bounded_int
from pipeline.config_overlay import merge_config_overlay, read_overlay_file

CONFIG_OVERLAY_ENV_VAR = "FORAGE_CONFIG_OVERLAY"

_DEFAULT_POLICY_DOMAIN_ENTRIES_MAX_BYTES = 65536

# Later hardening specs append search_searxng_*,
# resource-envelope and contiguity keys here alongside their readers and docs.
KNOWN_CONFIG_KEYS: frozenset[str] = frozenset(
    {
        "user_agents",
        "news_domains",
        "seed_blocklist",
        "promptguard_threshold",
        "promptguard_contiguity_windows",
        "promptguard_contiguity_threshold",
        "promptguard_threads",
        "promptguard_cuda_batch_size",
        "promptguard_fail_closed_floor",
        "promptguard_threshold_ceiling",
        "promptguard_wait_seconds",
        "policy_domain_entries_max_bytes",
        "search_promptguard_latency_target_ms",
        "search_first_token_target_ms",
        "search_brave_timeout_seconds",
        "search_searxng_timeout_seconds",
        "search_searxng_query_max_chars",
        "search_brave_chunk_max_chars",
        "search_brave_query_max_chars",
        "extract_route_enabled",
        "mcp",
        "mcp.enabled",
        "mcp.allowed_hosts",
        "mcp.allowed_origins",
        "egress",
        "egress.allowed_hosts",
        "egress.allowed_ports",
        "egress.allow_private",
        "egress.allow_loopback",
        "egress.allow_link_local",
        "egress.allow_metadata",
        "egress.denied_hosts",
        "egress.dns_timeout_seconds",
        "egress.socket_path",
        "egress.background_socket_path",
        "egress.max_request_line",
        "egress.max_header_bytes",
        "egress.max_header_lines",
        "egress.header_timeout",
        "egress.first_byte_timeout",
        "egress.connect_timeout",
        "egress.idle_timeout",
        "egress.max_lifetime",
        "egress.max_tunnel_bytes",
        "egress.max_connections",
        "egress.max_pending",
        "egress.max_sessions",
        "egress.max_lease_seconds",
        "egress.max_connections_per_session",
        "egress.registry_socket_path",
        "egress.registry_key_file",
        "egress.admin_socket_path",
        "cache",
        "cache.max_entries",
        "cache.max_bytes",
        "cache.max_value_bytes",
        "extraction",
        "extraction.max_input_bytes",
        "extraction.max_pages",
        "extraction.child_cpu_seconds",
        "extraction.child_address_space_bytes",
        "extraction.wall_clock_seconds",
        "extraction.max_promptguard_chunks",
        "extraction.extraction_concurrency",
        "extraction.classification_concurrency",
        "extraction.admission_queue_depth",
        "extraction.max_queued_upload_bytes",
        "retrieve",
        "retrieve.max_promptguard_chunks",
        "retrieve.fetch_concurrency",
        "retrieve.admission_queue_depth",
        "retrieve.max_queued_fetch_bytes",
        "retrieve.html_worker_threshold_bytes",
        "retrieve.fetch_transport",
        "policy",
        "policy.trusted_domains",
        "policy.verified_domains",
        "policy.routes",
        "policy.routes.retrieve",
        "policy.routes.retrieve.enforcement",
        "policy.routes.search",
        "policy.routes.search.enforcement",
        "policy.routes.extract",
        "policy.routes.extract.enforcement",
    }
)


def load_config_file(path: Path) -> dict[str, Any] | None:
    """Return the YAML mapping at ``path``, or ``None`` if there is no file."""
    if not path.exists():
        return None
    with open(path) as f:
        return yaml.safe_load(f) or {}


def apply_config_overlay(
    base: dict[str, Any],
    known_keys: Collection[str],
    environ: Mapping[str, str],
) -> tuple[dict[str, Any], tuple[str, ...]]:
    """Merge the operator's overlay file over ``base``; also return the keys set.

    With no overlay named, the first item is ``base`` itself (the same object);
    an applied overlay always yields a new mapping. ``ConfigOverlayError``
    propagates so a boot refuses rather than half-applies.
    """
    path = environ.get(CONFIG_OVERLAY_ENV_VAR, "").strip()
    if not path:
        return base, ()
    return merge_config_overlay(base, read_overlay_file(path), known_keys)


def policy_domain_entries_max_bytes_from_config(
    config: dict[str, Any],
) -> tuple[int, bool]:
    """Return the domain-list byte budget and whether the default replaced it.

    The flag is true only for a present, invalid value.
    """
    try:
        value = bounded_int(
            config,
            "policy_domain_entries_max_bytes",
            _DEFAULT_POLICY_DOMAIN_ENTRIES_MAX_BYTES,
            minimum=4096,
            maximum=1048576,
            error=ValueError,
        )
    except ValueError:
        return _DEFAULT_POLICY_DOMAIN_ENTRIES_MAX_BYTES, True
    return value, False
