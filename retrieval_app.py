"""Poppy Retrieval sidecar -- FastAPI service for web content retrieval.

Isolated container that fetches, sanitizes, and caches web content.
No direct database access. Communicates with core via internal API only.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import tempfile
import time
import uuid
from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Annotated, Any, Literal, cast, get_args

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.datastructures import State
from starlette.types import ASGIApp, Message, Receive, Scope, Send

import egress_watch
import mcp_surface
import model_fetcher
from cache import (
    CacheConfigurationError,
    CacheMetrics,
    CacheSettings,
    CacheStorage,
    ContentCache,
    InMemoryStorage,
    ValkeyStorage,
    cache_settings_from_config,
)
from model_fetcher import ModelMetrics
from models import (
    ExtractedContent,
    RetrievedContent,
    RetrieveRequest,
    SearchRequest,
    SearchResponse,
)
from pipeline import contract
from pipeline.auth import verify_bearer
from pipeline.config_bounds import bounded_float
from pipeline.config_load import (
    CONFIG_OVERLAY_ENV_VAR as CONFIG_OVERLAY_ENV_VAR,
)
from pipeline.config_load import (
    KNOWN_CONFIG_KEYS,
    apply_config_overlay,
    load_config_file,
    policy_domain_entries_max_bytes_from_config,
)
from pipeline.contract import (
    CONTRACT_VERSION,
    DEGRADED_CACHE_UNAUTHENTICATED,
    DEGRADED_CACHE_UNAVAILABLE,
    DEGRADED_EGRESS_PROXY_DEGRADED,
    DEGRADED_EGRESS_PROXY_UNAVAILABLE,
    DEGRADED_PROMPTGUARD_DEVICE_FAILOVER,
    DEGRADED_PROMPTGUARD_DEVICE_OOM,
    DEGRADED_PROMPTGUARD_UNAVAILABLE,
    POLICY_DOMAIN_LIST_TOO_LARGE,
    POLICY_EXCLUDED_ALL_PROVIDERS,
    ROUTE_DISABLED_REASON,
    UNAUTHORIZED_REASON,
    Admission413ErrorCode,
    Auth401ErrorCode,
    DegradedReason,
    Extract422ErrorCode,
    Pipeline422ErrorCode,
    PromptGuardState,
    RateLimit429ErrorCode,
    RouteDisabled404ErrorCode,
)
from pipeline.extraction_limits import (
    CLASSIFIER_RESIDENT_DELTA_BYTES_BY_MODEL,
    EXTRACT_ROUTE_ENV_VAR,
    MAX_EXTRACTION_WALL_SECONDS,
    MAX_INPUT_BYTES,
    PARENT_RESERVATION_BYTES,
    PROVISIONAL_CLASSIFIER_WORKING_SET_BYTES,
    ExtractionSettings,
    extraction_settings_from_config,
    resolve_extract_route,
)
from pipeline.fetch_transport import IMPERSONATE
from pipeline.orchestrator import (
    DOCUMENT_FAILURE_REASONS,
    AdmissionMetrics,
    PipelineError,
    UnsupportedFormatError,
    document_failure,
    run_extract_pipeline_from_file,
    run_retrieve_pipeline,
    run_search_pipeline,
)
from pipeline.pdf_subprocess import SpoolDirectoryError, spool_dir
from pipeline.policy_config import operator_policy_from_config
from pipeline.policy_core import (
    IGNORED_TOKENS,
    ROUTES,
    OperatorPolicy,
    RequestPolicyInputs,
    resolve,
)
from pipeline.retrieve_limits import (
    FetchTransportState,
    RetrieveConfigurationError,
    RetrieveSettings,
    probe_fetch_transport,
    resolve_fetch_transport,
    retrieve_settings_from_config,
)
from pipeline.sanitizer_revision import derive_sanitizer_revision
from pipeline.search_providers import (
    DEFAULT_PROVIDER_NAME,
    SEARCH_PROVIDERS_ENV_VAR,
    build_provider_chain,
    parse_provider_names,
)
from pipeline.search_providers.base import SearchProvider
from pipeline.search_providers.brave import (
    BRAVE_API_KEY_ENV_VAR,
    brave_settings_from_config,
    usable_brave_key,
)
from pipeline.search_providers.policy import apply_request_policy
from pipeline.search_providers.searxng import (
    DEFAULT_SEARXNG_URL,
    SearxngProvider,
    searxng_settings_from_config,
)
from pipeline.search_targets import SearchTargets, search_targets_from_config
from pipeline.stage3_promptguard import (
    PromptGuardSettings,
    promptguard_settings_from_config,
)
from pipeline.stage5_url_audit import DEFAULT_MAX_CONTENT_BYTES
from pipeline.worker_launch import make_process_non_dumpable, sweep_stale_spool
from promptguard import device as promptguard_device
from promptguard.classifier import (
    DEFAULT_MODEL_ID,
    PromptGuardClassifier,
    promptguard_cuda_batch_size_from_config,
    promptguard_threads_from_config,
)
from promptguard.classifier import (
    device_snapshot as _device_snapshot,
)
from url_validator import domain_list_bytes, normalize_domain_entries

logger = logging.getLogger(__name__)

# Runtime configuration is 12-factor: every setting arrives as an environment
# variable at container start (see ``docs/configuration.md``). There is no
# vault client and no secret-bearing config API — ``VALKEY_URL`` arrives
# ready-made, credentials and all, from the operator's env or secret store.
SEARXNG_URL = os.environ.get("SEARXNG_URL", DEFAULT_SEARXNG_URL)

# Which storage the content cache runs over, named once: the selection below
# returns it, the startup log says it, and ``HealthResponse.cache_backend``
# carries it on the wire (contract 1.1.0). Two literals, one source — a third
# name cannot appear in one place and not the others.
CacheBackend = Literal["valkey", "memory"]
CACHE_HMAC_KEY_ENV_VAR = "FORAGE_CACHE_HMAC_KEY"
API_TOKEN_ENV_VAR = "FORAGE_API_TOKEN"
_API_TOKEN_MIN_BYTES = 32

# Break-glass capability override. ``FORAGE_BREAK_GLASS_ADVERTISE_SANITIZATION``
# is the current name — deliberately self-describing, so nobody arms it thinking
# it is a compatibility shim (it was ``FORAGE_LEGACY_CAPABILITY`` until the
# 2026-09-08 pre-public-flip rename; that never-deployed name is retired, not
# aliased). ``POPPY_RETRIEVAL_LEGACY_CAPABILITY`` is the pre-extraction alias,
# kept so a deployment that already carries it keeps working. Order matters only
# for which name the warning reports when both are armed.
_BREAK_GLASS_ENV_VAR = "FORAGE_BREAK_GLASS_ADVERTISE_SANITIZATION"
_DEPRECATED_BREAK_GLASS_ENV_VAR = "POPPY_RETRIEVAL_LEGACY_CAPABILITY"
_BREAK_GLASS_ENV_VARS = (
    _BREAK_GLASS_ENV_VAR,
    _DEPRECATED_BREAK_GLASS_ENV_VAR,
)


def _break_glass_arming_env_var() -> str | None:
    """Return the name of the env var arming the capability override, if any.

    Break-glass switch (see ``docs/configuration.md``) so an operator can
    reopen a consuming agent's web-search capability gate if this contract
    reaches production before that consumer does. Exact-match ``== "1"``
    semantics on both names — no truthiness, so ``true``/``yes``/``0`` do not
    arm it. Only ``capabilities['search_sanitization']`` lies under this
    flag; ``status``, ``degraded_reasons``, ``promptguard_loaded``, and
    ``capabilities['brave_api_key']`` stay honest.
    """
    for name in _BREAK_GLASS_ENV_VARS:
        if os.environ.get(name) == "1":
            return name
    return None


def _break_glass_advertisement_enabled() -> bool:
    """Return whether the deploy-transition capability override is active."""
    return _break_glass_arming_env_var() is not None


def _warn_if_break_glass_advertisement_enabled() -> bool:
    """Log a loud per-boot warning when the override is active; return its state."""
    armed_by = _break_glass_arming_env_var()
    if armed_by is not None:
        logger.warning(
            "break_glass_advertisement_active — %s=1 is forcing /health "
            "to advertise search_sanitization regardless of classifier state; "
            "unset once the consuming agent's own capability gate is deployed",
            armed_by,
        )
    return armed_by is not None


def _configured_valkey_url() -> str | None:
    """Return the operator's ``VALKEY_URL``, or ``None`` when it is fully unset.

    A callable rather than an import-time constant, on
    :func:`_break_glass_arming_env_var`'s pattern: the value is read once per
    *start* either way, but a function can be exercised per start, and the four
    starts this distinction exists for are exactly what the tests drive.

    **Only a fully unset variable means "no Valkey".** An empty value is
    configured-and-invalid, not absent: ``VALKEY_URL=${VALKEY_URL}`` rendered
    against nothing is a realistic deployment accident, and reading it as
    "unset" would answer a broken configuration by quietly running an
    unshared, non-persistent cache in production. It goes down the Valkey path
    instead, where it fails loudly as ``degraded: cache_unavailable``.
    """
    return os.environ.get("VALKEY_URL")


def _configured_provider_names() -> list[str]:
    """Return the search-provider chain names this start was configured with.

    The **one** read site for ``FORAGE_SEARCH_PROVIDERS``, on
    :func:`_configured_valkey_url`'s pattern: read once per start, in the
    lifespan, and never again while the process runs.

    A variable that is *set* but names no provider at all gets a WARNING
    before the default applies. Silence there would be the same silent
    substitution the refuse-boot rule exists to prevent — the operator asked
    for something and got the default instead, so the log says so.
    """
    raw = os.environ.get(SEARCH_PROVIDERS_ENV_VAR)
    if raw is not None and not any(token.strip() for token in raw.split(",")):
        logger.warning(
            "search_providers_blank — %s is set but names no provider; "
            "the default chain (%s) applies",
            SEARCH_PROVIDERS_ENV_VAR,
            DEFAULT_PROVIDER_NAME,
        )
    return parse_provider_names(raw)


def _resolve_brave_key() -> str | None:
    """Return the operator's Brave API key for this start, or ``None``.

    The **one** read site for ``FORAGE_BRAVE_API_KEY``, on
    :func:`_configured_provider_names`'s pattern: read once, in the
    lifespan, and never again while the process runs.

    A present-but-unusable value (see :func:`brave_key_present` for exactly
    what "unusable" means) is treated the same as an absent one, after a
    WARNING naming the variable — never the value — on the
    ``model_fetcher.py`` ``model_revision_invalid`` / ``weights_mirror_invalid``
    precedent (~898, ~1003). A value that is blank after a plain strip (the
    ``FORAGE_BRAVE_API_KEY=`` compose-renders-unset shape) is silently
    absent, exactly as a missing variable is: nothing was configured, so
    there is nothing to warn about.
    """
    raw = os.environ.get(BRAVE_API_KEY_ENV_VAR)
    if raw is None:
        return None
    key = usable_brave_key(raw)
    if key is not None:
        return key
    if raw.strip():
        logger.warning(
            "brave_key_invalid — %s is set but is not usable as an API key "
            "(must be ASCII, printable, and free of interior whitespace or "
            "control characters)",
            BRAVE_API_KEY_ENV_VAR,
        )
    return None


def _resolve_cache_hmac_key() -> bytes | None:
    """Resolve the cache signing key once at boot, refusing unusable credentials.

    Strip only space, tab and newline; a blank value is silently absent.
    Printable ASCII without interior whitespace is a shape rule borrowed from
    Brave's header-transport constraint, not an HMAC transport requirement.
    Carriage returns, other controls and non-ASCII characters are refused.

    The 32 UTF-8 byte floor checks length, not entropy: a same-length passphrase
    is not an acceptable substitute for the CSPRNG recipe
    ``head -c 32 /dev/urandom | base64`` in ``docs/configuration.md``.
    Warnings precede refusal so operators can read the module logger's stderr
    output in ``docker logs`` even when the container exits during startup.
    Neither diagnostic includes the value.
    """
    raw = os.environ.get(CACHE_HMAC_KEY_ENV_VAR)
    if raw is None:
        return None
    key = raw.strip(" \t\n")
    if not key:
        return None
    if any(not "!" <= char <= "~" for char in key):
        logger.warning(
            "cache_hmac_key_invalid — %s must be printable ASCII without "
            "interior whitespace or control characters",
            CACHE_HMAC_KEY_ENV_VAR,
        )
        raise CacheConfigurationError(f"{CACHE_HMAC_KEY_ENV_VAR} is malformed")
    encoded = key.encode("utf-8")
    if len(encoded) < 32:
        logger.warning(
            "cache_hmac_key_too_short — %s must contain at least 32 UTF-8 bytes",
            CACHE_HMAC_KEY_ENV_VAR,
        )
        raise CacheConfigurationError(f"{CACHE_HMAC_KEY_ENV_VAR} is too short")
    return encoded


class ApiTokenConfigurationError(ValueError):
    """Raised when ``FORAGE_API_TOKEN`` is set to a value that cannot be a token."""


def _resolve_api_token_digest() -> bytes | None:
    """Resolve the optional runtime bearer token once at boot.

    Returns the SHA-256 digest of the token, or ``None`` when auth is off. The
    raw token is never returned and never kept: the lifespan stores only the
    digest. Same shape rules as :func:`_resolve_cache_hmac_key` — strip only
    space, tab and newline; a blank value is absent; printable ASCII without
    interior whitespace or control characters; at least 32 UTF-8 bytes (a
    length floor, not an entropy check). A refusal logs a closed token naming
    the variable and raises; neither the log line nor the exception carries
    the value.
    """
    raw = os.environ.get(API_TOKEN_ENV_VAR)
    if raw is None:
        return None
    token = raw.strip(" \t\n")
    if not token:
        return None
    if any(not "!" <= char <= "~" for char in token):
        logger.warning(
            "api_token_invalid — %s must be printable ASCII without "
            "interior whitespace or control characters",
            API_TOKEN_ENV_VAR,
        )
        raise ApiTokenConfigurationError(f"{API_TOKEN_ENV_VAR} is malformed")
    encoded = token.encode("ascii")
    if len(encoded) < _API_TOKEN_MIN_BYTES:
        logger.warning(
            "api_token_too_short — %s must contain at least %d bytes",
            API_TOKEN_ENV_VAR,
            _API_TOKEN_MIN_BYTES,
        )
        raise ApiTokenConfigurationError(f"{API_TOKEN_ENV_VAR} is too short")
    return hashlib.sha256(encoded).digest()


def _resolved_auth_required(state: State) -> bool:
    """Read the boot verdict, defaulting to auth off without a lifespan."""
    required: bool = getattr(state, "auth_required", False)
    return required


def _configured_cache_backend() -> CacheBackend:
    """Name the backend this start selects, without building it.

    :func:`_select_cache_storage` is the one that constructs the storage, and
    it answers the same question the same way; this exists for the one caller
    that needs the name with no storage to hand — ``/health`` before (or
    without) a lifespan. ``tests/test_app.py`` asserts the two agree for both
    environments rather than trusting that they were written to.
    """
    return "memory" if _configured_valkey_url() is None else "valkey"


def _select_cache_storage(
    *,
    settings: CacheSettings,
    metrics: CacheMetrics,
) -> tuple[CacheStorage, CacheBackend]:
    """Choose the content cache's storage for this start, with its name.

    Unset means the single-container deployment: a bounded in-memory cache,
    operational from the first request, reporting healthy. Anything else means
    the operator asked for Valkey, and asking for a Valkey that cannot be
    reached — or for one whose URL does not parse — is a configuration failure
    the service reports rather than papers over. Neither the unreachable nor
    the unparseable case falls back to memory: a silent fallback would turn a
    typo into a cache that never shares anything with the rest of the
    deployment, which is precisely the failure ``cache_unavailable`` exists to
    surface.

    The URL is handed straight to :class:`~cache.ValkeyStorage`, which parses
    it inside its own guarded connect and maps every failure to the closed log
    vocabulary. Nothing here inspects, splits or logs it — the value may carry
    a password, and a parse attempt at this layer would be a second place for
    one to escape into a log line.
    The query-key safety check lives in ``cache.py`` beside the guarded connect.
    """
    url = _configured_valkey_url()
    if url is None:
        return InMemoryStorage(settings=settings, metrics=metrics), "memory"
    return ValkeyStorage(
        url, metrics=metrics, max_value_bytes=settings.max_value_bytes
    ), "valkey"


def _resolved_cache_backend(state: State) -> CacheBackend:
    """Return the backend this app selected at start, or the one it would pick.

    The lifespan publishes ``cache_backend`` once, and every request reads that
    — a process does not change backend while it runs. The fallback is
    defensive and production-unreachable (any transport that skipped lifespan
    events would 500 on the bare ``app.state.classifier`` read first, and the
    lifespan publishes this field before that one) — the same property
    ``sanitizer_revision``'s fallback has. It re-derives from the environment
    because the field is *required* on the wire: with nothing published the
    handler must still emit a literal, and re-deriving is the honest option.
    The drift test plus matrix case 4 pin it to the lifespan's rule.
    """
    backend: CacheBackend | None = getattr(state, "cache_backend", None)
    return backend if backend is not None else _configured_cache_backend()


def _resolved_cache_signing_active(state: State) -> bool:
    """Read the boot verdict, never the environment, defaulting to unsigned.

    Without a lifespan, the backend fallback re-reads ``VALKEY_URL`` but this
    verdict stays false: no cache was constructed to sign anything. Such a
    Valkey-backed ``/health`` honestly reports ``cache_unauthenticated``.
    """
    active: bool = getattr(state, "cache_signing_active", False)
    return active


def _resolved_sanitizer_revision(state: State) -> str:
    """Return the revision derived at start, deriving one if there is none."""
    revision: str | None = getattr(state, "sanitizer_revision", None)
    if revision is not None:
        return revision
    config: dict[str, Any] | None = getattr(state, "config", None)
    return derive_sanitizer_revision(config) if config is not None else "unknown"


def _resolved_fetch_transport(state: State) -> tuple[str, str | None]:
    """Read the boot-resolved fetch transport and its probed library version.

    The lifespan publishes ``fetch_transport_state`` once; nothing re-resolves
    per request. A lifespan-free app (``httpx.ASGITransport``) carries the
    module-level fallback state built from the default settings, with a null
    version because no boot probe ran. A missing or malformed state falls back
    the same way, so this is total.
    """
    published: object = getattr(state, "fetch_transport_state", None)
    if isinstance(published, FetchTransportState):
        return published.transport, published.version
    settings: object = getattr(state, "retrieve_settings", None)
    transport = getattr(settings, "fetch_transport", None)
    if isinstance(transport, str) and transport:
        return transport, None
    return retrieve_settings_from_config({}).fetch_transport, None


def _resolved_promptguard_model(state: State) -> str:
    """Read the boot selection; lifespan-free transports use the default id."""
    model_id: str = getattr(state, "promptguard_model", DEFAULT_MODEL_ID)
    return model_id


def _resolved_requested_device(state: State) -> Literal["cpu", "cuda"]:
    """Read the boot-resolved requested device; lifespan-free apps read the env.

    ``"invalid"`` cannot reach a serving process (the lifespan refuses it), so
    it maps to ``cpu`` here rather than leaking into the response.
    """
    requested: str | None = getattr(state, "promptguard_requested_device", None)
    if requested is None:
        requested = promptguard_device.requested_device_token(os.environ)
    return "cuda" if requested == "cuda" else "cpu"


def _resolved_search_providers(state: State) -> list[SearchProvider]:
    """Return the chain this app resolved at start, or the default chain.

    The lifespan publishes ``search_providers`` once — the chain **objects**,
    in chain order, never their names (any name list is derived with
    ``[p.name for p in chain]``). The fallback is defensive and
    production-unreachable, the same property :func:`_resolved_cache_backend`'s
    has: any transport that skipped lifespan events would 500 on the bare
    ``app.state.classifier`` read first.

    It is also **total** — it constructs the default provider directly rather
    than resolving a name, so it cannot raise. A configuration error can only
    ever surface at boot; the refuse-boot rule belongs to the lifespan alone.
    """
    chain: list[SearchProvider] | None = getattr(state, "search_providers", None)
    return chain if chain is not None else [SearxngProvider(DEFAULT_SEARXNG_URL)]


def _resolved_search_key_capabilities(state: State) -> tuple[str, ...]:
    """Return the key-presence capability tuple published at start, or none.

    Modelled on :func:`_resolved_cache_backend` / :func:`_resolved_sanitizer_revision`:
    the lifespan publishes this once, from its single ``brave_key_present()``
    verdict, and every request reads that. The fallback is defensive and
    production-unreachable, the same property those two have, and it never
    reads the environment — a transport that skipped lifespan events has no
    key to report on.
    """
    capabilities: tuple[str, ...] | None = getattr(
        state, "search_key_capabilities", None
    )
    return capabilities if capabilities is not None else ()


def _warn_unknown_config_keys(config: object) -> list[str]:
    """Warn on names only; leave malformed values to the settings readers."""
    if not isinstance(config, dict):
        return []
    top_level = {key for key in KNOWN_CONFIG_KEYS if "." not in key}
    blocks = {key.split(".", 1)[0] for key in KNOWN_CONFIG_KEYS if "." in key}
    unknown: list[str] = []
    for key, value in cast(dict[object, object], config).items():
        if key not in top_level:
            unknown.append(str(key))
        elif key in blocks and isinstance(value, Mapping):
            for leaf in cast(Mapping[object, object], value):
                dotted = f"{key}.{leaf}"
                if dotted not in KNOWN_CONFIG_KEYS:
                    unknown.append(dotted)
    for dotted in unknown:
        logger.warning("config_unknown_key — key=%s", dotted)
    return unknown


def _load_config() -> dict[str, Any]:
    """Load sidecar configuration from ``config.yaml``."""
    config_path = Path(__file__).parent / "config.yaml"
    config = load_config_file(config_path)
    if config is None:
        logger.warning("config.yaml not found at %s", config_path)
        return {}
    return config


def _apply_config_overlay(base: dict[str, Any]) -> dict[str, Any]:
    """Merge the operator's overlay file over ``base``, or return ``base``.

    ``ConfigOverlayError`` propagates so the boot refuses rather than
    half-applies. The one log line names validated dotted keys only: never the
    path, a value or operator text.
    """
    merged, set_keys = apply_config_overlay(base, KNOWN_CONFIG_KEYS, os.environ)
    if merged is not base:
        logger.warning(
            "config_overlay_applied — keys=%s count=%d",
            ",".join(set_keys),
            len(set_keys),
        )
    return merged


# -- Response models --

# The four capability keys ``/health`` can advertise, named once so the CI
# contract smoke (``contract_smoke.py``) can import the sanitization one
# instead of restating the wire string. The literals are still pinned by
# ``tests/test_app.py``, which spells them out: the constants single-source
# the *symbol*, those tests pin the *value*, and renaming a value without
# meaning to fails them. The four are computed independently (see
# ``HealthResponse.capabilities``): ``search_sanitization`` is a runtime
# claim the break-glass override can force, ``brave_api_key`` an environment
# fact no override touches, and ``cache_hmac_key`` the boot verdict that a
# usable key is signing the Valkey backend, also untouched by the override,
# and ``extract_route`` the boot-resolved ``/extract`` release gate.
CAPABILITY_SEARCH_SANITIZATION = "search_sanitization"
CAPABILITY_BRAVE_API_KEY = "brave_api_key"
CAPABILITY_CACHE_HMAC_KEY = "cache_hmac_key"
# Contract 1.6.0: a consumer reads it once instead of probing POST /extract.
CAPABILITY_EXTRACT_ROUTE = "extract_route"
# Contract 1.10.0: present only while the `/mcp` gate is open.
CAPABILITY_MCP = "mcp"
# Contract 1.11.0: present while a configured egress proxy's status is fresh.
CAPABILITY_EGRESS_PROXY = "egress_proxy"


class HealthResponse(BaseModel):
    """Response body for ``GET /health``.

    HTTP status is always 200, even when ``status == "degraded"`` (family
    decision 11). The compose healthcheck's ``curl -fsS -o /dev/null`` inspects
    only the HTTP status and discards the body: liveness, not health. Consumers
    must read ``status`` and ``degraded_reasons`` in the body; a Docker-healthy
    container may still have its classifier unloaded.
    """

    status: Literal["healthy", "degraded"]
    promptguard_loaded: bool
    promptguard_model: str = Field(
        description=(
            "The model id selected at startup, whether loaded or not; "
            "promptguard_loaded reports whether it serves. The identity is "
            "contract-relevant and inferable from behaviour; contiguity settings "
            "are tuning an attacker would otherwise have to guess and are not "
            "published here."
        )
    )
    promptguard_device: Literal["cpu", "cuda"] | None = Field(
        description=(
            "The device the classifier is running on right now: 'cpu' or "
            "'cuda'. Null until the classifier is loaded, and null when a "
            "loaded classifier reports no device state. After a failover this "
            "is 'cpu' while promptguard_requested_device is 'cuda'. Added in "
            "contract 1.5.0."
        )
    )
    promptguard_requested_device: Literal["cpu", "cuda"] = Field(
        description=(
            "The device this start resolved from FORAGE_DEVICE, always "
            "present, whether or not the classifier is loaded or got that "
            "device. Added in contract 1.5.0."
        )
    )
    cache_connected: bool = Field(
        description=(
            "Whether the selected cache backend is operational. In Valkey mode "
            "this is a live ping, subject to reconnect backoff. In memory mode "
            "it is always true: the backend is in this process and there is no "
            "connection to lose. It is not a statement that Valkey is present "
            "— read cache_backend for that."
        )
    )
    capabilities: dict[str, int] = Field(
        description=(
            "Capabilities this deployment advertises, as a presence map: a "
            "key is present with the value 1 when the capability is "
            "available and absent otherwise. Six keys are defined as of "
            "contract 1.11.0. 'search_sanitization' (contract 1.1.0) is a "
            "runtime claim, present when PromptGuard is loaded — or when "
            "the break-glass override is armed; see docs/configuration.md, "
            "which only ever forces this key. 'brave_api_key' (contract "
            "1.2.0) is an environment fact, present when this start "
            "resolved a usable FORAGE_BRAVE_API_KEY, independently of "
            "whether 'brave' actually appears in search_providers and "
            "untouched by the break-glass override. 'cache_hmac_key' (contract "
            "1.3.0) is present only when this start resolved a usable "
            "FORAGE_CACHE_HMAC_KEY and selected the Valkey backend, independently "
            "of cache connectivity and untouched by the break-glass override. "
            "Memory mode does not sign and never advertises it. 'extract_route' "
            "(contract 1.6.0) is present when this start resolved POST "
            "/extract's release gate open — FORAGE_EXTRACT_ROUTE_ENABLED, else "
            "config.yaml's extract_route_enabled — and absent when the route "
            "answers 404 'route_disabled'; untouched by the break-glass "
            "override. 'mcp' (contract 1.10.0) is present when this start "
            "resolved the MCP surface's release gate open — FORAGE_MCP_ENABLED, "
            "else config.yaml's mcp.enabled — and absent when '/mcp' is not "
            "served; untouched by the break-glass override. 'egress_proxy' "
            "(contract 1.11.0) is present when a configured egress proxy "
            "answered its last status poll within the freshness window, and "
            "absent when no proxy is configured or its status is stale. "
            "Deliberately a dict "
            "rather than an enum: a consumer reads the keys it knows and "
            "ignores the rest, so a future capability is an additive-safe "
            "MINOR change."
        )
    )
    sanitizer_revision: str
    contract_version: str
    fetch_transport: str = Field(
        description=(
            "The fetch transport this start resolved and loaded, always "
            "present: 'impersonate' or 'httpx' today. An open vocabulary: a "
            "consumer reads the values it knows and tolerates the rest, so a "
            "future transport is an additive MINOR change. Added in contract "
            "1.8.0."
        )
    )
    fetch_impersonation_version: str | None = Field(
        description=(
            "The curl_cffi version read at boot by the transport probe, when "
            "fetch_transport is 'impersonate'; it identifies the bundled "
            "native stack (libcurl, BoringSSL, Brotli, zstd, nghttp2) for "
            "update tracking. Null when the transport is 'httpx', and null in "
            "a lifespan-free app that never ran the boot probe; under a real "
            "boot it is non-null exactly when the transport is "
            "'impersonate'. Version only, never paths or build flags. "
            "Publishing it is a deliberate disclosure, following "
            "promptguard_model and sanitizer_revision: /health is "
            "unauthenticated, but the impersonated fingerprint is already "
            "visible to every site Forage fetches through its TLS and HTTP/2 "
            "handshake, so the version adds little, and operability outweighs "
            "the marginal help to an attacker who can already reach this "
            "service. Added in contract 1.8.0."
        )
    )
    cache_backend: CacheBackend = Field(
        description=(
            "Which storage the content cache selected at start: 'valkey' when "
            "VALKEY_URL was set, 'memory' when it was fully unset. Added in "
            "contract 1.1.0."
        )
    )
    search_providers: list[str] = Field(
        description=(
            "The resolved search-provider chain's names, in traversal "
            "order — the FORAGE_SEARCH_PROVIDERS entries this start "
            "resolved after key-gated skips (a 'brave' entry with no "
            "usable key is absent here, not just unusable). Configuration "
            "echo fixed for the life of the process, not a liveness probe: "
            "it says what this start resolved, never whether a provider is "
            "reachable right now. Added in contract 1.2.0."
        )
    )
    degraded_reasons: list[DegradedReason] = Field(
        default=[],
        description=(
            "Why status is 'degraded', as closed-vocabulary reason codes. "
            "Empty exactly when status is 'healthy'. The members are derived "
            "from contract.DegradedReason, which is also what this field is "
            "validated against on the way out — so a reason added to the "
            "handler without being added to the alias fails response "
            "validation loudly instead of reaching a consumer unannounced. "
            "'egress_proxy_unavailable' (contract 1.11.0) means a configured "
            "egress proxy has no fresh status, including before its first "
            "poll completes; 'egress_proxy_degraded' means its fresh status "
            "says degraded (see the proxy's status command for why)."
        ),
    )
    signals_only_routes: list[Literal["retrieve", "search", "extract"]] = Field(
        default=[],
        description=(
            "Routes the operator has set to `signals_only` enforcement, in "
            "`retrieve`, `search`, `extract` order; empty by default. An "
            "operator choice made visible, not a fault: it is never a "
            "`degraded_reasons` entry and does not move `status`. A request's "
            "`require_enforcement: true` narrows a listed route back to "
            "`enforce`. Added in contract 1.9.0."
        ),
    )
    auth_required: bool = Field(
        default=False,
        description=(
            "Whether this start resolved a runtime bearer token from "
            "FORAGE_API_TOKEN, so that every route except /health requires "
            "it. False when the variable was unset or blank. Decided once at "
            "boot; the token itself is never published. Added in contract "
            "1.9.0."
        ),
    )


class ExtractionMetricsResponse(BaseModel):
    """The ``extraction`` section of ``GET /metrics``.

    The three cgroup/OOM fields are **flat members of this section, not a
    nested object**: the handler splats ``_cgroup_memory_snapshot()`` in, and
    has since the fields existed. The model mirrors that flattening rather
    than tidying it — nesting them would be a wire change, and
    ``tests/test_app.py``'s ``oom_proximity_ratio in extraction`` assertion is
    the fossil guard that says so.
    """

    model_config = ConfigDict(extra="forbid")

    requests: int = Field(
        description="Extraction attempts that reached the handler, successes included."
    )
    busy_rejections: int = Field(
        description=(
            "Requests refused with 429 because the bounded admission queue was "
            "full or its byte reservation would have been exceeded."
        )
    )
    semaphore_saturation: int = Field(
        description=(
            "Requests that found every extraction slot busy. Counts queueing as "
            "well as rejection, so it is always >= busy_rejections."
        )
    )
    active: int = Field(description="Extraction slots in use right now.")
    queued: int = Field(description="Requests waiting for a slot right now.")
    queued_bytes: int = Field(
        description=(
            "Upload bytes conservatively reserved for the queued requests — the "
            "per-request maximum, not a measured size."
        )
    )
    verdicts: dict[str, int] = Field(
        description=(
            "Content-free outcomes by key: 'success', 'injection_detected', or "
            "the error code of a document failure. Additive-safe, like "
            "HealthResponse.capabilities — read the keys you know."
        )
    )
    cgroup_memory_current_bytes: int | None = Field(
        description=(
            "cgroup v2 memory.current for this container, or null where no "
            "cgroup v2 memory controller is readable (a plain host, macOS)."
        )
    )
    cgroup_memory_max_bytes: int | None = Field(
        description=(
            "cgroup v2 memory.max, or null when unreadable or literally 'max' "
            "(no limit set)."
        )
    )
    oom_proximity_ratio: float | None = Field(
        description=(
            "current/max as a fraction, or null when either side is null or "
            "max is zero. The concrete OOM-proximity signal an operator reads."
        )
    )
    promptguard_contiguity_detections: int = Field(
        description=(
            "Uploads blocked by the contiguity rule, including both-rule verdicts."
        )
    )


class SearchMetricsResponse(BaseModel):
    """The ``search`` section of ``GET /metrics``."""

    model_config = ConfigDict(extra="forbid")

    requests: int = Field(description="Search requests that reached the handler.")
    errors: dict[str, int] = Field(
        description=(
            "Refusals keyed by the /search error code (searxng_error, "
            "searxng_unavailable, search_unavailable)."
        )
    )
    omitted_by_reason: dict[str, int] = Field(
        description=(
            "Results withheld, keyed by the closed omission vocabulary; anything "
            "outside it is folded into contract.METRICS_OTHER_BUCKET rather than "
            "growing this map without bound."
        )
    )
    unscanned_results: int = Field(
        description="Results returned without an ML injection scan (degraded mode)."
    )
    fallback_fired: int = Field(
        description=(
            "Per-process count of the per-response `fallback_fired` bool — how "
            "many `/search` requests had their provider chain advance past the "
            "first provider, including ones that ended in a 422. Moves only "
            "when the configured chain has more than one provider; a "
            "`searxng`-only deployment's first-party signal is the "
            "`search_provider_failed` WARNING instead."
        )
    )
    paid_calls: int = Field(
        description=(
            "Count of calls made to a `paid=True` provider, incremented before "
            "the call so a call that times out is still counted — whether or "
            "not it went on to serve the response. Zero on a chain with no "
            "paid provider configured."
        )
    )
    policy_unknown_provider: int = Field(
        description=(
            "Per-request `providers` entries ignored — beyond the first eight, "
            "or matching no configured provider — never the offending name "
            "itself. Compare against `/health` `search_providers` to tell a "
            "bad name from a missing key."
        )
    )
    policy_invalid_domain_entry: int = Field(
        description=(
            "Dropped invalid denylist entries, one increment per entry, never "
            "the offending value. Request entries are normalised once; "
            "an over-budget denylist is refused, never truncated or counted."
        )
    )
    policy_suffix_trusted_skip: int = Field(
        description=(
            "Reserved for parity with /retrieve; always zero because /search "
            "has no trusted or verified tiers."
        )
    )
    classification_wait_timeouts: int = Field(
        description=(
            "`/search` requests whose per-request PromptGuard wait budget "
            "expired — at most one per request, however many results were "
            "left unscanned afterwards. The classifier was loaded and busy, "
            "not absent: compare against `/health` `promptguard_loaded` and "
            "the `retrieve` counter of the same name."
        )
    )
    provider_compressed_body: int = Field(
        description=(
            "Non-identity Content-Encoding responses seen from any provider, "
            "whatever the outcome: served, refused as body_too_large or "
            "unsupported_encoding, malformed, non-2xx, or failed after headers. "
            "A zero count means no compression."
        )
    )
    provider_timeouts: int = Field(
        description=(
            "Provider calls that ended as timeout: the per-operation httpx timeout "
            "or the whole-interaction budget. A rise after upgrading on a previously "
            "working slow SearXNG is the budget tightening; raise "
            "search_searxng_timeout_seconds."
        )
    )
    promptguard_latency_target_exceeded: int = Field(
        description=(
            "Search requests whose duration strictly exceeds "
            "search_promptguard_latency_target_ms, counted once per request. "
            "Measures the per-result sanitization loop: structural scan, "
            "PromptGuard and any semaphore wait. The loop runs once per served "
            "result, so the duration scales with num_results (1-20); compare "
            "readings only at the same num_results."
        )
    )
    sanitization_latency_max_ms: int = Field(
        description=(
            "Per-process high-water mark in milliseconds, truncated from the "
            "rounded duration of the per-result sanitization loop: structural "
            "scan, PromptGuard and any semaphore wait. Updated even below "
            "search_promptguard_latency_target_ms, including served-empty searches, "
            "but not pre-loop refusals. The loop runs once per served result, "
            "so the duration scales with num_results (1-20); compare readings "
            "only at the same num_results. Never resets; restarting the container "
            "is the only way to clear it. Only meaningful read together with "
            "search.promptguard_latency_target_exceeded and search.requests."
        )
    )
    promptguard_contiguity_detections: int = Field(
        description=(
            "Results omitted by the contiguity rule, including both-rule verdicts."
        )
    )


class RetrieveMetricsResponse(BaseModel):
    """The ``retrieve`` section of ``GET /metrics``."""

    model_config = ConfigDict(extra="forbid")

    requests: int = Field(description="Retrieve requests that reached the handler.")
    errors: dict[str, int] = Field(
        description="Refusals keyed by the /retrieve error code."
    )
    cache_hits: int = Field(
        description=(
            "Requests served from the content cache. A *request* outcome — see "
            "the cache section for the storage-operation counters underneath."
        )
    )
    cache_misses: int = Field(description="Requests that had to fetch.")
    blocked_by_reason: dict[str, int] = Field(
        description=(
            "Injection blocks keyed by the leading diagnostic, bucketed into "
            "contract.METRICS_OTHER_BUCKET outside the closed vocabulary."
        )
    )
    promptguard_state: dict[str, int] = Field(
        description=(
            "Retrievals by classifier state (scanned / skipped / unavailable), "
            "bucketed the same way."
        )
    )
    policy_invalid_domain_entry: int = Field(
        description=(
            "Dropped request domain entries, one increment per entry: invalid "
            "entries in any list or the over-budget remainder of an allowlist. "
            "The two allowlist drop causes both narrow privilege; an over-budget "
            "denylist is refused, never truncated or counted. Offending entries "
            "are not stored."
        )
    )
    policy_suffix_trusted_skip: int = Field(
        description=(
            "Uncached retrievals resolving to trusted or verified through a "
            "leading-dot entry of the operator's own `policy` lists; a "
            "request's entries are never granted and are counted on "
            "`policy.ignored.trusted_not_granted` / `verified_not_granted` "
            "instead. Covers both the trusted classifier skip and the "
            "verified exemption when classification is unavailable, even if "
            "classification is available on this request. Exact matches "
            "through bare entries do not increment it."
        )
    )
    classification_wait_timeouts: int = Field(
        description=(
            "`/retrieve` requests that waited `promptguard_wait_seconds` for "
            "the classification permit and gave up, taking the "
            "classifier-unavailable outcome under the request's own "
            "`promptguard_fail_closed`. Rising with `promptguard_loaded: true` "
            "on `/health` means permit contention, not a missing model."
        )
    )
    semaphore_saturation: int = Field(
        description=(
            "`/retrieve` requests that found every fetch slot of the admission "
            "gate busy (`retrieve.fetch_concurrency`) — not the classification "
            "permit, which is `classification_wait_timeouts`. Counts queueing "
            "as well as refusal, so it is always >= busy_rejections."
        )
    )
    busy_rejections: int = Field(
        description=(
            "`/retrieve` requests refused 422 `busy` (reason "
            "`admission_queue_full`) because the admission queue was at "
            "`retrieve.admission_queue_depth` or its byte reservation would "
            "have exceeded `retrieve.max_queued_fetch_bytes`."
        )
    )
    promptguard_contiguity_detections: int = Field(
        description=(
            "Retrievals blocked by the contiguity rule, including both-rule verdicts."
        )
    )
    html_worker_spawns: int = Field(
        description=(
            "Fetched HTML bodies above `retrieve.html_worker_threshold_bytes` "
            "handed to the rlimited extraction worker. A spool fault counts a "
            "spawn."
        )
    )
    html_worker_refusals: int = Field(
        description=(
            "Worker spawns that produced no result and were refused 422 "
            "`extraction_failed` / `html_extraction_error`. A spool fault is "
            "not counted."
        )
    )
    promptguard_budget_refusals: int = Field(
        description=(
            "`/retrieve` requests refused 422 `content_too_large` / "
            "`promptguard_budget` because the extracted text exceeded the "
            "`retrieve.max_promptguard_chunks` budget. Zero when the budget "
            "is 0 (no limit)."
        )
    )
    upstream_non_2xx: int = Field(
        description=(
            "Served `/retrieve` responses built from a fetch whose final "
            "upstream status was not 2xx. Never counted for a cache hit; a "
            "fetch that ends in a coded 422 is not counted."
        )
    )
    challenge_flagged: int = Field(
        description=(
            "Served `/retrieve` responses built from a fetch that carried at "
            "least one `challenge_signals` entry. Never counted for a cache "
            "hit; a fetch that ends in a coded 422 is not counted."
        )
    )


class CacheMetricsResponse(BaseModel):
    """The ``cache`` section of ``GET /metrics``.

    Two layers share this response and are not duplicates of each other.
    ``retrieve.cache_hits``/``cache_misses`` count *request* outcomes; the
    ``storage_*`` counters here count *storage operations* underneath the
    cache's policy layer, so a zero-TTL purge or a policy-stale entry moves
    one and not the other. Only the in-memory storage can move
    ``storage_evictions``; ``storage_oversize_skips`` counts Forage's own
    write-side refusals on both backends.
    """

    model_config = ConfigDict(extra="forbid")

    reconnect_attempts: int = Field(description="Reconnects attempted to the backend.")
    reconnect_successes: int = Field(
        description="Reconnects that restored the backend."
    )
    reconnect_failures: int = Field(description="Reconnects that failed.")
    operation_failures: int = Field(
        description="Cache operations that failed against the backend."
    )
    storage_hits: int = Field(description="Key lookups that found live bytes.")
    storage_misses: int = Field(
        description="Key lookups that found nothing, an aged-out entry included."
    )
    storage_evictions: int = Field(
        description=(
            "Entries the in-memory storage dropped to stay inside its bounds. "
            "Always 0 on Valkey."
        )
    )
    storage_oversize_skips: int = Field(
        description=(
            "Values Forage refused to store over cache.max_value_bytes on either "
            "backend, or over the memory backend's cache.max_bytes bound."
        )
    )
    corrupt_entries: int = Field(
        description=(
            "Stored values that failed RetrievedContent JSON or schema validation "
            "and were treated as misses, with deletion attempted. Counts parse "
            "failures, not tampering; parse success does not prove authenticity."
        )
    )
    integrity_rejects: int = Field(
        description=(
            "Stored values rejected before parsing for an invalid or unexpected "
            "signature envelope, an oversized value, or a wrong Valkey type. "
            "Deletion is attempted and the read becomes a miss. Key changes and "
            "lowered byte bounds can also move this counter; inspect the closed "
            "reason token and cache-key digest in cache_integrity_reject logs."
        )
    )


class ModelMetricsResponse(BaseModel):
    """The ``model`` section of ``GET /metrics`` — weight acquisition.

    ``fetch_in_progress`` is what distinguishes "downloading ~270 MiB" from
    "wedged" while ``/health`` reports ``degraded`` for both, and
    ``retries_scheduled`` separates both of those from "waiting out a backoff".
    On a container whose logs drop INFO (``kit_tools/docs/GOTCHAS.md``) this
    section is the only place a fetch in flight is visible.
    """

    model_config = ConfigDict(extra="forbid")

    fetch_failures: int = Field(description="Acquisition attempts that failed.")
    verify_failures: int = Field(
        description="Weight sets refused by manifest verification."
    )
    quarantines: int = Field(
        description="Weight sets moved out of the loader's scan tree."
    )
    fetch_in_progress: bool = Field(
        description="Whether an acquisition is running right now."
    )
    retries_scheduled: int = Field(
        description=(
            "Retries armed after a failed acquisition. Non-zero with "
            "fetch_in_progress false is the 'waiting to try again' state."
        )
    )
    device_failovers: int = Field(
        description="Times the classifier moved from the GPU to the CPU."
    )
    oom_batch_reductions: int = Field(
        description="Times a GPU out-of-memory error halved the batch size."
    )
    oom_refusals: int = Field(
        description="Classifications refused after GPU out-of-memory."
    )
    effective_batch_size: int | None = Field(
        description=(
            "Windows per GPU forward pass right now; null on the CPU or "
            "when no classifier snapshot exists."
        )
    )


class PolicyIgnoredMetricsResponse(BaseModel):
    """``policy.ignored``: one counter per ``ignored_policy_inputs`` token."""

    model_config = ConfigDict(extra="forbid")

    fail_closed_floor: int = Field(
        description=(
            "Requests (`/retrieve` fresh and cache hit, `/search`) whose "
            "`promptguard_fail_closed: false` was ignored because the operator "
            "floor is on. One increment per request."
        )
    )
    threshold_ceiling: int = Field(
        description=(
            "Requests (`/retrieve` fresh and cache hit, `/search`) whose "
            "`promptguard_threshold` was clamped to the operator ceiling. One "
            "increment per request."
        )
    )
    trusted_not_granted: int = Field(
        description=(
            "`/retrieve` requests (fresh and cache hit) whose `trusted_domains` "
            "matched no operator grant. One increment per request, not per "
            "entry. `/search` and `/extract` never move it."
        )
    )
    verified_not_granted: int = Field(
        description=(
            "`/retrieve` requests (fresh and cache hit) whose `verified_domains` "
            "matched no operator grant. One increment per request, not per "
            "entry. `/search` and `/extract` never move it."
        )
    )


class PolicyServedFlaggedMetricsResponse(BaseModel):
    """``policy.served_flagged``: flagged results served under signals-only."""

    model_config = ConfigDict(extra="forbid")

    retrieve: int = Field(
        description=(
            "`/retrieve` responses served with `quarantine_waived: true` — one "
            "per request. Cache hits never move it: a waived body is never cached."
        )
    )
    search: int = Field(
        description=(
            "`/search` results kept and marked with `blocked_reason` — the sum "
            "of each served response's `flagged_results`."
        )
    )
    extract: int = Field(
        description="`/extract` responses served with `quarantine_waived: true`."
    )


class PolicyMetricsResponse(BaseModel):
    """The ``policy`` section: ignored widening attempts, served-flagged counts."""

    model_config = ConfigDict(extra="forbid")

    ignored: PolicyIgnoredMetricsResponse = Field(
        description=(
            "Per-token counts of request values the resolved policy ignored; "
            "the tokens are those of `ignored_policy_inputs`. Counted on served "
            "200s only, beside the stamped field."
        )
    )
    served_flagged: PolicyServedFlaggedMetricsResponse = Field(
        description=(
            "Flagged results served instead of withheld under a signals-only "
            "route, one counter per route. Always 0 while every route enforces. "
            "Added in contract 1.9.0."
        )
    )


class McpCallsMetricsResponse(BaseModel):
    """``mcp.calls``: calls to a known tool, counted at dispatch."""

    model_config = ConfigDict(extra="forbid")

    search: int = Field(
        description="`search` tool calls, whether they ended in success or `isError`."
    )
    retrieve: int = Field(
        description="`retrieve` tool calls, whether they ended in success or `isError`."
    )


class McpToolErrorsMetricsResponse(BaseModel):
    """``mcp.tool_errors``: tool calls that ended `isError`, by closed kind."""

    model_config = ConfigDict(extra="forbid")

    invalid_arguments: int = Field(
        description="Arguments that failed the mirrored route's request model."
    )
    unknown_tool: int = Field(description="A call naming no served tool.")
    internal: int = Field(
        description=(
            "An unexpected failure inside a tool, or a pipeline error code "
            "this section does not list."
        )
    )
    blocked_domain: int = Field(description="Pipeline error `blocked_domain`.")
    busy: int = Field(description="Pipeline error `busy`.")
    content_too_large: int = Field(description="Pipeline error `content_too_large`.")
    extraction_failed: int = Field(description="Pipeline error `extraction_failed`.")
    fetch_error: int = Field(description="Pipeline error `fetch_error`.")
    fetch_timeout: int = Field(description="Pipeline error `fetch_timeout`.")
    invalid_url: int = Field(description="Pipeline error `invalid_url`.")
    private_ip: int = Field(description="Pipeline error `private_ip`.")
    search_unavailable: int = Field(description="Pipeline error `search_unavailable`.")
    searxng_error: int = Field(description="Pipeline error `searxng_error`.")
    searxng_unavailable: int = Field(
        description="Pipeline error `searxng_unavailable`."
    )


class McpRefusalsMetricsResponse(BaseModel):
    """``mcp.refusals``: requests under `/mcp` refused before a tool ran."""

    model_config = ConfigDict(extra="forbid")

    auth: int = Field(description="401 from the bearer token, with the gate open.")
    too_large: int = Field(description="413: body over the size cap.")
    bad_request: int = Field(description="400: malformed request.")
    host: int = Field(description="421: `Host` not in the allowlist.")
    origin: int = Field(description="403: `Origin` not in the allowlist.")
    method_not_allowed: int = Field(description="405: method not served.")
    not_acceptable: int = Field(description="406: `Accept` not satisfiable.")
    not_found: int = Field(description="404: unknown method or unknown path.")


class McpMetricsResponse(BaseModel):
    """The ``mcp`` section: MCP calls, tool errors and refusals.

    Every key is fixed; none is derived from anything a caller sends. All zero
    while the `/mcp` gate is closed. Added in contract 1.10.0.
    """

    model_config = ConfigDict(extra="forbid")

    calls: McpCallsMetricsResponse = Field(
        description="Calls to a known tool, counted at dispatch, one per tool."
    )
    tool_errors: McpToolErrorsMetricsResponse = Field(
        description=(
            "Tool calls that ended `isError`, one counter per member of a "
            "fixed set. An unrecognised pipeline error code counts as `internal`."
        )
    )
    refusals: McpRefusalsMetricsResponse = Field(
        description=(
            "Requests under `/mcp` refused before a tool ran, one counter per "
            "kind, each request under the first check that refused it."
        )
    )


class EgressPollsMetricsResponse(BaseModel):
    """The API's own count of status polls of the egress proxy."""

    model_config = ConfigDict(extra="forbid")

    ok: int = Field(description="Polls that returned a valid status document.")
    failed: int = Field(description="Polls that failed, whatever the cause.")


class EgressBytesMetricsResponse(BaseModel):
    """Bytes the egress proxy has relayed, by direction."""

    model_config = ConfigDict(extra="forbid")

    upstream: int = Field(description="Bytes relayed toward the target.")
    downstream: int = Field(description="Bytes relayed back to the client.")


class EgressActiveMetricsResponse(BaseModel):
    """Connections the egress proxy holds right now."""

    model_config = ConfigDict(extra="forbid")

    open: int = Field(description="Connections open.")
    pending: int = Field(description="Connections accepted, not yet decided.")


class EgressProxyMetricsResponse(BaseModel):
    """The proxy's own totals, from its last status while that is fresh."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["healthy", "degraded", "unknown"] = Field(
        description=(
            "The proxy's reported status; `unknown` when no egress proxy is "
            "configured, none has answered, or its last answer is stale. "
            "While `unknown` every number in this object is 0."
        )
    )
    connections_total: int = Field(description="All connections, every kind.")
    refusals_total: int = Field(description="All refusals, every token.")
    bytes: EgressBytesMetricsResponse = Field(
        description="Bytes relayed, by direction."
    )
    sessions_live: int = Field(description="Sessions registered and unexpired.")
    active: EgressActiveMetricsResponse = Field(
        description="Connections open and pending right now."
    )


class EgressMetricsResponse(BaseModel):
    """The ``egress`` section: the proxy's totals and the API's poll counters.

    Every key is fixed; none is derived from a token, a host or a session.
    Added in contract 1.11.0.
    """

    model_config = ConfigDict(extra="forbid")

    configured: bool = Field(
        description="Whether an egress proxy status socket is configured."
    )
    polls: EgressPollsMetricsResponse = Field(
        description="This API's own poll counts; staleness never resets them."
    )
    proxy: EgressProxyMetricsResponse = Field(
        description="The proxy's totals while its status is fresh, else zeroed."
    )


# ``extra="forbid"`` on all eight metrics models is a choice about failure mode,
# not tidiness, and the class docstrings stay consumer-facing because they are
# what the generated contract publishes. The rule, for whoever adds a counter:
# FastAPI validates a handler's return against its response model, and a
# permissive model would *silently filter* a counter the model does not carry —
# added, reviewed, deployed, and never on the wire. Forbidding extras makes that
# a loud 500 instead. So a new counter goes in the handler and in its section
# model, in the same commit and in the same position (the parity test compares
# serialized bytes, so order is contract). ``tests/test_contract_metrics.py``
# drives both halves, including the permissive counterfactual.


class MetricsResponse(BaseModel):
    """Response body for ``GET /metrics``.

    Guarded by the optional bearer token (off by default), like every route but
    ``/health`` (``docs/configuration.md``, "Deployment posture"). The counters
    are content-free by construction — no URL, query, filename or document text
    reaches any of them — but they do describe traffic volume and failure rates,
    so they are part of what network placement protects.
    """

    model_config = ConfigDict(extra="forbid")

    contract_version: str = Field(
        description=(
            "The wire contract this process implements — the same value "
            "/health and the OpenAPI document's info.version carry."
        )
    )
    extraction: ExtractionMetricsResponse
    search: SearchMetricsResponse
    retrieve: RetrieveMetricsResponse
    cache: CacheMetricsResponse
    model: ModelMetricsResponse
    policy: PolicyMetricsResponse
    mcp: McpMetricsResponse
    egress: EgressMetricsResponse


# The error bodies below are **mirrors**, not emitters. Every one of them
# documents a shape some site in this module already puts on the wire, and not
# one emission site was changed to route through them: ``responses=``
# declarations make them visible in ``app.openapi()``, and
# ``tests/test_contract_errors.py`` drives each site through the real routes
# and asserts the model reproduces the emitted body byte-for-byte. That pairing
# is the whole design — documentation follows the wire, and the parity test is
# what stops it drifting. ``extra="forbid"`` is part of the leash: a field
# appearing on the wire that the mirror does not carry fails the parity test at
# validation rather than passing unnoticed.


class Extract422ErrorResponse(BaseModel):
    """``POST /extract`` document failure — the 422 ``PipelineError`` shape.

    Emitted by :func:`pipeline_error_handler`, which appends
    ``sanitizer_revision`` on ``/extract`` paths only. That fourth field is a
    hard requirement of Poppy's client, which rejects a 422 without it as a
    protocol failure (``poppy/core/retrieval/client.py``), so it is documented
    here as required rather than left to be discovered from a rejection.
    """

    model_config = ConfigDict(extra="forbid")

    error: Extract422ErrorCode = Field(
        description="Stable machine-readable failure code."
    )
    reason: str = Field(description="Fixed, content-free user message for this code.")
    request_id: str = Field(
        description="Sidecar-generated id for correlating logs with this failure."
    )
    sanitizer_revision: str = Field(
        description=(
            "The pipeline revision that refused this document. Present on "
            "every /extract 422 and on no other error body."
        )
    )


class Pipeline422ErrorResponse(BaseModel):
    """``POST /retrieve`` and ``POST /search`` refusal — the 422 shape.

    The same handler as :class:`Extract422ErrorResponse`, minus the
    ``sanitizer_revision`` it adds only on ``/extract`` paths.
    """

    model_config = ConfigDict(extra="forbid")

    error: Pipeline422ErrorCode = Field(
        description=(
            "Stable machine-readable refusal code. The fetch and URL-validation "
            "codes arrive on /retrieve, the searxng_* codes and "
            "search_unavailable on /search. busy arrives on /retrieve only, "
            "at 422, as the admission refusal (reason admission_queue_full); "
            "the same literal is /extract's 429. extraction_failed arrives on "
            "/retrieve only, as a fetched PDF the worker could not parse or "
            "spool (reason pdf_encrypted, pdf_no_text, pdf_extraction_error "
            "or pdf_spool_error) or a large fetched HTML body the worker could "
            "not parse (reason html_extraction_error)."
        )
    )
    reason: str = Field(
        description=(
            "Human-readable detail. Unlike the /extract reasons this is not "
            "content-free: a /retrieve refusal echoes the requested URL, and "
            "private_ip echoes the resolved address. Deployments exposing "
            "Forage beyond a private network should treat it accordingly."
        )
    )
    request_id: str = Field(
        description="Sidecar-generated id for correlating logs with this refusal."
    )


class Unauthorized401Response(BaseModel):
    """The 401 refusal of a request without the configured bearer token.

    :class:`BearerAuthMiddleware` refuses before any body is read or handler
    runs, so there is no ``request_id``. Carries ``WWW-Authenticate: Bearer``.
    """

    model_config = ConfigDict(extra="forbid")

    error: Auth401ErrorCode = Field(description="Always 'unauthorized' at this status.")
    reason: str = Field(
        description="Fixed, content-free message; never echoes what was presented."
    )


class Admission413Response(BaseModel):
    """``POST /extract`` streaming size refusal — the 413 shape.

    :class:`DocumentSizeLimitMiddleware` rejects the request while its ASGI
    body is still streaming, before any handler or request id exists. That is
    why this body carries **no** ``request_id`` where every other coded error
    does — the difference is real, not an oversight to be tidied away.
    """

    model_config = ConfigDict(extra="forbid")

    error: Admission413ErrorCode = Field(
        description="Always 'content_too_large' at this status."
    )
    reason: str = Field(
        description="Fixed, content-free user message for the size limit."
    )


class RateLimit429Response(BaseModel):
    """``POST /extract`` admission refusal — the 429 shape.

    Emitted by :class:`ExtractionAdmissionMiddleware` when the bounded queue is
    full. Four fields: the middleware mints a request id and reads the process
    revision itself, so this body matches the /extract 422 shape even though it
    never passes through the error handler.
    """

    model_config = ConfigDict(extra="forbid")

    error: RateLimit429ErrorCode = Field(description="Always 'busy' at this status.")
    reason: str = Field(
        description="Fixed, content-free user message for the busy refusal."
    )
    request_id: str = Field(
        description="Middleware-generated id for correlating logs with this refusal."
    )
    sanitizer_revision: str = Field(
        description=(
            "The pipeline revision of the process that refused admission. "
            "Empty string if the request arrived before the lifespan "
            "published one."
        )
    )


class DetailResponse(BaseModel):
    """The bare ``{\"detail\": ...}`` body, as FastAPI's ``HTTPException`` emits it.

    Used by ``/extract`` for the two admission 503s, which carry no ``error``
    code at all — they are pre-pipeline conditions rather than document
    failures. The release-gate 404 used this shape until contract 1.6.0 gave it
    an ``error`` code (:class:`RouteDisabled404Response`).
    """

    model_config = ConfigDict(extra="forbid")

    detail: str = Field(description="Short reason phrase: 'Unavailable' (503).")


class RouteDisabled404Response(BaseModel):
    """``POST /extract`` release-gate refusal — the 404 shape (contract 1.6.0).

    ``detail`` keeps the exact bytes the gate answered before 1.6.0, so a
    consumer that read only it is unaffected; ``error`` and ``reason`` make the
    refusal self-describing. No ``request_id``: the middleware refuses before
    the body is read, as the 413 does.
    """

    model_config = ConfigDict(extra="forbid")

    detail: Literal["Not Found"] = Field(
        description="Always 'Not Found', unchanged from contract 1.5.0."
    )
    error: RouteDisabled404ErrorCode = Field(
        description=(
            "Always 'route_disabled': the deployment's extract_route_enabled "
            "(or FORAGE_EXTRACT_ROUTE_ENABLED) resolved false at start. Not "
            "retryable; /health capabilities omits 'extract_route'."
        )
    )
    reason: str = Field(description="Fixed, content-free operator-facing message.")


def _route_disabled_response() -> JSONResponse:
    """Build the one release-gate 404 body both emission sites send."""
    return JSONResponse(
        status_code=404,
        content=RouteDisabled404Response(
            # A literal, not a constant: the raise-site sweep in
            # tests/test_contract_errors.py reads codes off string literals.
            detail="Not Found",
            error="route_disabled",
            reason=ROUTE_DISABLED_REASON,
        ).model_dump(),
    )


class ValidationErrorDetail(BaseModel):
    """One entry of the service's redacted request-validation error list.

    The handler emits exactly the declared trio ``loc``, ``msg``, ``type``,
    capped at ``_MAX_VALIDATION_ERRORS`` entries. ``input``, ``ctx`` and ``url``
    were present with the fixed value ``"[redacted]"`` in contract 1.3.0 and
    are gone from 1.4.0 (GOVERNANCE ruling (l)).
    """

    loc: list[str | int] = Field(
        description="Path to the offending field within the request."
    )
    msg: str = Field(description="Human-readable validation message.")
    type: str = Field(description="Pydantic error type, e.g. 'missing'.")


class HTTPValidationError(BaseModel):
    """The service's redacted 422 body for a malformed request.

    Mirrored here because declaring a 422 response stops FastAPI auto-adding
    its own — verified against the locked FastAPI in
    ``tests/test_contract_errors.py``. The request-validation handler emits
    this body before any pipeline code runs. Every declared 422 is therefore
    a union of the route's pipeline shape and this one.
    """

    detail: list[ValidationErrorDetail] = Field(
        default=[],
        description=(
            "One entry per failed field, at most _MAX_VALIDATION_ERRORS (100) "
            "entries (GOVERNANCE ruling (l))."
        ),
    )


_MAX_FILENAME_LENGTH = 255
_MAX_MIME_HINT_LENGTH = 255
_MAX_REQUEST_ID_LENGTH = 128
_MAX_DOCUMENT_BYTES = MAX_INPUT_BYTES
_MAX_VALIDATION_ERRORS = 100
_ROUTE_LOC_ALLOWLIST: dict[str, frozenset[str]] = {
    "/search": frozenset(SearchRequest.model_fields),
    "/retrieve": frozenset(RetrieveRequest.model_fields),
    "/extract": frozenset(
        {
            "file",
            "filename",
            "mime_hint",
            "extract_mode",
            "request_id",
            "timeout_s",
            "require_enforcement",
        }
    ),
}
_FRAMEWORK_LOC_SEGMENTS = frozenset({"body", "query", "path", "header"})
_UPLOAD_READ_CHUNK_SIZE = 1024 * 1024
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


class _RequestBodyTooLargeError(Exception):
    """Raised internally when an ASGI request body crosses its byte limit."""


@dataclass(frozen=True, slots=True)
class _SpoolResult:
    """A sidecar-owned file and its accepted upload-byte count."""

    path: Path
    size: int


class ExtractionMetrics:
    """In-process counters exported by the internal ``/metrics`` endpoint."""

    def __init__(self) -> None:
        self.requests = 0
        self.busy_rejections = 0
        self.semaphore_saturation = 0
        self.verdicts: dict[str, int] = {}
        self.promptguard_contiguity_detections = 0

    def record_verdict(self, verdict: str) -> None:
        """Record one content-free extraction outcome."""
        self.requests += 1
        self.verdicts[verdict] = self.verdicts.get(verdict, 0) + 1


_PROMPTGUARD_STATES = frozenset(get_args(PromptGuardState))


class SearchMetrics:
    """In-process measurements exported by the internal ``/metrics`` endpoint."""

    def __init__(self) -> None:
        self.requests = 0
        self.errors: dict[str, int] = {}
        self.omitted_by_reason: dict[str, int] = {}
        self.unscanned_results = 0
        self.fallback_fired = 0
        self.paid_calls = 0
        self.policy_unknown_provider = 0
        self.policy_invalid_domain_entry = 0
        self.policy_suffix_trusted_skip = 0
        # Moved at most once per request by the classification wait budget.
        self.classification_wait_timeouts = 0
        self.provider_compressed_body = 0
        self.provider_timeouts = 0
        self.promptguard_latency_target_exceeded = 0
        self.sanitization_latency_max_ms = 0
        self.promptguard_contiguity_detections = 0

    def record_error(self, error: str) -> None:
        """Record one content-free search error, keyed by ``PipelineError.error``."""
        self.errors[error] = self.errors.get(error, 0) + 1

    def record_response(self, response: SearchResponse) -> None:
        """Fold one content-free search response's omission and scan counts in."""
        for reason, count in response.omitted_by_reason.items():
            key = (
                reason
                if reason in contract.OMISSION_REASONS
                else contract.METRICS_OTHER_BUCKET
            )
            self.omitted_by_reason[key] = self.omitted_by_reason.get(key, 0) + count
        self.unscanned_results += response.unscanned_results


class RetrieveMetrics:
    """In-process counters exported by the internal ``/metrics`` endpoint."""

    def __init__(self) -> None:
        self.requests = 0
        self.errors: dict[str, int] = {}
        self.cache_hits = 0
        self.cache_misses = 0
        self.blocked_by_reason: dict[str, int] = {}
        self.promptguard_state: dict[str, int] = {}
        self.policy_invalid_domain_entry = 0
        self.policy_suffix_trusted_skip = 0
        # The capacity counters `pipeline.orchestrator.RetrieveMetricsSink`
        # declares. The first two are the `/retrieve` admission controller's
        # (`app.state.retrieve_admission` increments them by attribute, the
        # way `/extract`'s controller increments `ExtractionMetrics`); the
        # third is the classification-permit wait timeout.
        self.semaphore_saturation = 0
        self.busy_rejections = 0
        self.classification_wait_timeouts = 0
        self.promptguard_contiguity_detections = 0
        # Large HTML bodies handed to the worker, and the worker's refusals.
        self.html_worker_spawns = 0
        self.html_worker_refusals = 0
        # `/retrieve` 422s refused on the classification budget, counted at the
        # handler from `PipelineError.reason`.
        self.promptguard_budget_refusals = 0
        # Served fetched responses that were non-2xx / challenge-flagged.
        self.upstream_non_2xx = 0
        self.challenge_flagged = 0

    def record_error(self, error: str) -> None:
        """Record one content-free retrieve error, keyed by ``PipelineError.error``."""
        self.errors[error] = self.errors.get(error, 0) + 1

    def record_content(self, content: RetrievedContent) -> None:
        """Fold one content-free retrieved-content's cache/block/state counts in."""
        if content.cache_hit:
            self.cache_hits += 1
        else:
            self.cache_misses += 1
            status = content.upstream_status
            if status is not None and not 200 <= status < 300:
                self.upstream_non_2xx += 1
            if content.challenge_signals:
                self.challenge_flagged += 1
        if content.injection_detected and content.injection_spans:
            diagnostic = content.injection_spans[0]
            key = (
                diagnostic
                if diagnostic in contract.DIAGNOSTICS
                else contract.METRICS_OTHER_BUCKET
            )
            self.blocked_by_reason[key] = self.blocked_by_reason.get(key, 0) + 1
        state = content.promptguard_state
        state_key = (
            state if state in _PROMPTGUARD_STATES else contract.METRICS_OTHER_BUCKET
        )
        self.promptguard_state[state_key] = self.promptguard_state.get(state_key, 0) + 1


class PolicyMetrics:
    """``policy.ignored`` counters, one per :data:`IGNORED_TOKENS` entry, and
    ``policy.served_flagged``, one per route.

    :meth:`record_ignored` moves at the point a route stamps
    ``ignored_policy_inputs`` on a 200, so the counts and the field agree;
    :meth:`record_served_flagged` moves where a waived response or kept result
    is served.
    """

    def __init__(self) -> None:
        self.ignored: dict[str, int] = dict.fromkeys(IGNORED_TOKENS, 0)
        self.served_flagged: dict[str, int] = dict.fromkeys(ROUTES, 0)

    def record_served_flagged(self, route: str, count: int = 1) -> None:
        """Count flagged results a signals-only ``route`` served, never below 0."""
        if route in self.served_flagged and count > 0:
            self.served_flagged[route] += count

    def record_ignored(self, tokens: Sequence[str]) -> None:
        """Count one request: each distinct token once, unknown tokens never."""
        for token in set(tokens):
            if token in self.ignored:
                self.ignored[token] += 1


class McpMetrics:
    """``mcp`` counters over closed key sets; nothing a caller sends is a key.

    Each recorder drops a key outside its set (a tool error code outside the
    set lands in ``internal``), so cardinality cannot grow.
    """

    def __init__(self) -> None:
        self.calls: dict[str, int] = dict.fromkeys(mcp_surface.METRIC_CALL_KEYS, 0)
        self.tool_errors: dict[str, int] = dict.fromkeys(
            mcp_surface.METRIC_TOOL_ERROR_KEYS, 0
        )
        self.refusals: dict[str, int] = dict.fromkeys(
            mcp_surface.METRIC_REFUSAL_KEYS, 0
        )

    def record_call(self, tool: str) -> None:
        """Count one call to a known tool; an unknown name is never counted."""
        if tool in self.calls:
            self.calls[tool] += 1

    def record_tool_error(self, kind: str) -> None:
        """Count one tool error; an unrecognised kind lands in ``internal``."""
        self.tool_errors[kind if kind in self.tool_errors else "internal"] += 1

    def record_refusal(self, kind: str) -> None:
        """Count one refused request; an unknown kind is never counted."""
        if kind in self.refusals:
            self.refusals[kind] += 1


class ExtractionAdmissionController:
    """Bound active extraction work and pre-multipart waiting requests."""

    def __init__(
        self,
        settings: ExtractionSettings,
        metrics: AdmissionMetrics,
    ) -> None:
        self._limit = settings.extraction_concurrency
        self._queue_depth = settings.admission_queue_depth
        self._max_queued_bytes = settings.max_queued_upload_bytes
        self._reservation_bytes = settings.max_input_bytes
        self._metrics = metrics
        self._active = 0
        self._queued_bytes = 0
        self._waiters: list[asyncio.Future[None]] = []
        self._lock = asyncio.Lock()

    @classmethod
    def from_retrieve_settings(
        cls,
        settings: RetrieveSettings,
        metrics: AdmissionMetrics,
    ) -> ExtractionAdmissionController:
        """Build ``/retrieve``'s admission controller from ``retrieve:`` limits.

        The controller reads exactly four fields off an ``ExtractionSettings``,
        so this builds an ``ExtractionSettings``-shaped view carrying
        ``/retrieve``'s values in them: ``fetch_concurrency`` as the slot
        count, ``admission_queue_depth`` as the queue depth,
        ``max_queued_fetch_bytes`` as the queued-byte bound and the 10 MB fetch
        cap (``DEFAULT_MAX_CONTENT_BYTES``) as each queued request's
        reservation.

        The view is a **field carrier, not a validated ``extraction:``
        configuration**. ``ExtractionSettings`` has no ``__post_init__`` — its
        bounds live in ``extraction_settings_from_config``'s reader, which
        ``dataclasses.replace`` bypasses — so the view may legitimately hold an
        ``admission_queue_depth`` up to 16 and a queued-byte bound up to
        160 MB, above the ``extraction:`` maxima. ``retrieve_settings_from_config``
        is the gate that already bounded those values; nothing here re-checks
        them against the ``extraction:`` ranges, and nothing else reads the
        view.
        """
        view = replace(
            extraction_settings_from_config({}),
            extraction_concurrency=settings.fetch_concurrency,
            admission_queue_depth=settings.admission_queue_depth,
            max_queued_upload_bytes=settings.max_queued_fetch_bytes,
            max_input_bytes=DEFAULT_MAX_CONTENT_BYTES,
        )
        return cls(view, metrics)

    @property
    def active(self) -> int:
        """Return active extraction slots."""
        return self._active

    @property
    def queued(self) -> int:
        """Return waiting extraction requests."""
        return len(self._waiters)

    @property
    def queued_bytes(self) -> int:
        """Return conservatively reserved queued upload bytes."""
        return self._queued_bytes

    async def acquire(self) -> bool:
        """Reserve an active slot or bounded queue slot before multipart parsing."""
        async with self._lock:
            if self._active < self._limit:
                self._active += 1
                return True
            self._metrics.semaphore_saturation += 1
            if (
                len(self._waiters) >= self._queue_depth
                or self._queued_bytes + self._reservation_bytes > self._max_queued_bytes
            ):
                self._metrics.busy_rejections += 1
                return False
            waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            self._waiters.append(waiter)
            self._queued_bytes += self._reservation_bytes
        try:
            await waiter
            return True
        except BaseException:
            async with self._lock:
                if waiter in self._waiters:
                    self._waiters.remove(waiter)
                    self._queued_bytes -= self._reservation_bytes
            raise

    async def release(self) -> None:
        """Release an active slot and promote exactly one bounded waiter."""
        async with self._lock:
            if self._waiters:
                waiter = self._waiters.pop(0)
                self._queued_bytes -= self._reservation_bytes
                if not waiter.done():
                    waiter.set_result(None)
                return
            self._active -= 1


def _cgroup_memory_snapshot() -> dict[str, int | float | None]:
    """Read cgroup v2 memory usage for a concrete OOM-proximity signal."""
    memory_current = Path("/sys/fs/cgroup/memory.current")
    memory_max = Path("/sys/fs/cgroup/memory.max")
    try:
        current = int(memory_current.read_text().strip())
        max_value = memory_max.read_text().strip()
        maximum = None if max_value == "max" else int(max_value)
    except (OSError, ValueError):
        return {
            "cgroup_memory_current_bytes": None,
            "cgroup_memory_max_bytes": None,
            "oom_proximity_ratio": None,
        }
    ratio: float | None = None if maximum is None or maximum == 0 else current / maximum
    return {
        "cgroup_memory_current_bytes": current,
        "cgroup_memory_max_bytes": maximum,
        "oom_proximity_ratio": ratio,
    }


def _warn_if_envelope_memory_rule_unmet(
    settings: ExtractionSettings,
    cache_settings: CacheSettings,
    backend: CacheBackend,
    *,
    fetch_concurrency: int,
    model_id: str,
    memory_max: int | float | None,
) -> None:
    """Advise once at boot; missing cgroups and deliberate oversubscription work.

    Workers are counted per route that can spawn one: ``/retrieve``'s fetched
    PDFs and large HTML bodies always (``retrieve.fetch_concurrency``), and
    ``/extract``'s uploads only while its release gate is open
    (``extraction.extraction_concurrency``). Both run under the same
    ``child_address_space_bytes`` rlimit, so they can be resident together.
    """
    worker_count = fetch_concurrency + (
        settings.extraction_concurrency if settings.route_enabled else 0
    )
    parent_bytes = (
        PARENT_RESERVATION_BYTES + CLASSIFIER_RESIDENT_DELTA_BYTES_BY_MODEL[model_id]
    )
    cache_term_bytes = (
        cache_settings.max_bytes
        if backend == "memory"
        else cache_settings.max_value_bytes
    )
    required = (
        parent_bytes
        + settings.classification_concurrency * PROVISIONAL_CLASSIFIER_WORKING_SET_BYTES
        + worker_count * settings.child_address_space_bytes
        + cache_term_bytes
    )
    if memory_max is not None and memory_max < required:
        logger.warning(
            "envelope_memory_rule_unmet — memory_max=%d required=%d "
            "classification_concurrency=%d worker_count=%d "
            "extract_route_enabled=%d child_address_space_bytes=%d "
            "model_id=%s parent_bytes=%d cache_backend=%s cache_term_bytes=%d",
            memory_max,
            required,
            settings.classification_concurrency,
            worker_count,
            int(settings.route_enabled),
            settings.child_address_space_bytes,
            model_id,
            parent_bytes,
            backend,
            cache_term_bytes,
        )


def _route_path(scope: Scope) -> str:
    """Return the request path with ``root_path`` stripped, as routing sees it."""
    path: str = scope["path"]
    root_path: str = scope.get("root_path", "")
    if not root_path or not path.startswith(root_path):
        return path
    if path == root_path:
        return ""
    if path[len(root_path)] == "/":
        return path[len(root_path) :]
    return path


MCP_PREFIX = "/mcp"


def _is_mcp_path(scope: Scope) -> bool:
    """Whether the request is under ``/mcp``, as routing (not the proxy) sees it.

    The one predicate both the dispatcher and the auth-refusal accounting read,
    so they cannot disagree behind a prefixing proxy.
    """
    path = _route_path(scope)
    return path == MCP_PREFIX or path.startswith(MCP_PREFIX + "/")


class McpDispatchMiddleware:
    """Claim every ``/mcp`` request before routing and serve it exactly.

    Never ``app.mount``: Starlette would 307 ``POST /mcp`` to ``/mcp/`` with a
    ``Location`` built from the caller's ``Host``, ahead of the SDK's own Host
    check. A claimed request never reaches the router, so ``redirect_slashes``
    cannot fire. ``/mcp`` and ``/mcp/`` go to the sub-app on ``app.state``; every
    other path under the prefix, and every path while no sub-app is installed,
    gets the unknown-route 404. Runs inside ``BearerAuthMiddleware``.
    """

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Forward, refuse or pass on."""
        if scope["type"] != "http" or not _is_mcp_path(scope):
            await self._app(scope, receive, send)
            return
        state: State | None = getattr(scope.get("app"), "state", None)
        sub_app: ASGIApp | None = getattr(state, "mcp_app", None)
        if sub_app is None or _route_path(scope) not in (MCP_PREFIX, MCP_PREFIX + "/"):
            await JSONResponse(
                status_code=404,
                content={"detail": "Not Found"},
            )(scope, receive, _counting_send(send, state))
            return
        forwarded = dict(scope)
        forwarded["path"] = mcp_surface.MCP_STREAMABLE_PATH
        forwarded["raw_path"] = mcp_surface.MCP_STREAMABLE_PATH.encode()
        forwarded["root_path"] = ""
        await sub_app(
            cast(Scope, forwarded),
            receive,
            _scrubbing_send(_counting_send(send, state)),
        )


def _mcp_gate_open(state: State | None) -> bool:
    """Whether this start resolved the ``/mcp`` gate open (false with no verdict)."""
    settings: mcp_surface.McpSettings | None = getattr(state, "mcp_settings", None)
    return settings is not None and settings.enabled


def _resolved_egress_watch(state: State | None) -> egress_watch.EgressWatch:
    """This start's egress watch (not configured when no lifespan set one)."""
    watch: egress_watch.EgressWatch | None = getattr(state, "egress_watch", None)
    return watch if watch is not None else egress_watch.EgressWatch.unconfigured()


def _count_mcp_refusal(state: State | None, kind: str) -> None:
    """Count one refused ``/mcp`` request, only while the gate is open."""
    metrics: McpMetrics | None = getattr(state, "mcp_metrics", None)
    if metrics is not None and _mcp_gate_open(state):
        metrics.record_refusal(kind)


def _counting_send(send: Send, state: State | None) -> Send:
    """Count the refusal kind of the response's status, once per response."""

    async def wrapper(message: Message) -> None:
        if message["type"] == "http.response.start":
            kind = mcp_surface.REFUSAL_STATUS_KEYS.get(message["status"])
            if kind is not None:
                _count_mcp_refusal(state, kind)
        await send(message)

    return wrapper


def _scrubbing_send(send: Send) -> Send:
    """Buffer the sub-app's response and rebuild its JSON-RPC errors.

    The sub-app runs with ``json_response=True``, so a response is one complete
    body. A body-less 202/204 passes. Anything else must be ``application/json``
    holding valid JSON, or it is replaced by the fixed ``-32603`` error with the
    status kept. ``Content-Length`` is fixed after any rewrite.
    """
    start: Message | None = None
    chunks: list[bytes] = []

    async def wrapper(message: Message) -> None:
        nonlocal start
        if message["type"] == "http.response.start":
            start = message
            return
        if message["type"] != "http.response.body" or start is None:
            await send(message)
            return
        chunks.append(message.get("body", b""))
        if message.get("more_body", False):
            return
        headers, out = mcp_surface.scrubbed_response(
            start["status"], start["headers"], b"".join(chunks)
        )
        await send({**start, "headers": headers})
        await send({"type": "http.response.body", "body": out})

    return wrapper


class BearerAuthMiddleware:
    """Require the bearer token on everything but ``/health``, when one is set.

    Added last, so it runs first: an unauthenticated upload is refused before
    it is read, size-checked or admitted.
    """

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Pass an authorized (or unguarded) request on; refuse the rest."""
        if scope["type"] == "lifespan":
            await self._app(scope, receive, send)
            return
        # Without an app there is no boot verdict to read, so refuse.
        state: State | None = getattr(scope.get("app"), "state", None)
        if state is not None and not _resolved_auth_required(state):
            await self._app(scope, receive, send)
            return
        if scope["type"] != "http":
            await send({"type": "websocket.close", "code": 1008})
            return
        digest: bytes | None = getattr(state, "api_token_digest", None)
        if _route_path(scope) == "/health" or (
            digest is not None and verify_bearer(scope["headers"], digest)
        ):
            await self._app(scope, receive, send)
            return
        if _is_mcp_path(scope):
            _count_mcp_refusal(state, "auth")
        response = JSONResponse(
            status_code=401,
            content=Unauthorized401Response(
                # A literal for the raise-site sweep, as in the 404 above.
                error="unauthorized",
                reason=UNAUTHORIZED_REASON,
            ).model_dump(),
            headers={"WWW-Authenticate": "Bearer"},
        )
        await response(scope, receive, send)


class DocumentSizeLimitMiddleware:
    """Reject oversized extract requests while their ASGI body is still streaming."""

    def __init__(self, app: ASGIApp, *, max_bytes: int | None = None) -> None:
        self._app = app
        self._max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Count received bytes without trusting Content-Length."""
        if scope["type"] != "http" or scope["path"] != "/extract":
            await self._app(scope, receive, send)
            return

        app = scope.get("app")
        settings = getattr(getattr(app, "state", None), "extraction_settings", None)
        max_bytes = (
            self._max_bytes
            if self._max_bytes is not None
            else (
                settings.max_input_bytes
                if isinstance(settings, ExtractionSettings)
                else _MAX_DOCUMENT_BYTES
            )
        )
        received_bytes = 0

        async def receive_limited() -> Message:
            nonlocal received_bytes
            message = await receive()
            if message["type"] == "http.request":
                received_bytes += len(message.get("body", b""))
                if received_bytes > max_bytes:
                    raise _RequestBodyTooLargeError
            return message

        try:
            await self._app(scope, receive_limited, send)
        except _RequestBodyTooLargeError:
            response = JSONResponse(
                status_code=413,
                content={
                    "error": "content_too_large",
                    "reason": DOCUMENT_FAILURE_REASONS["content_too_large"],
                },
            )
            await response(scope, receive, send)


class ExtractionAdmissionMiddleware:
    """Reject disabled or over-capacity requests before FastAPI parses multipart."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Apply the release gate and bounded admission queue to ``/extract``."""
        if scope["type"] != "http" or scope["path"] != "/extract":
            await self._app(scope, receive, send)
            return
        app = scope.get("app")
        settings = getattr(getattr(app, "state", None), "extraction_settings", None)
        if not isinstance(settings, ExtractionSettings) or not settings.route_enabled:
            await _route_disabled_response()(scope, receive, send)
            return
        if app is None:
            await JSONResponse(status_code=503, content={"detail": "Unavailable"})(
                scope, receive, send
            )
            return
        controller = getattr(app.state, "extraction_admission", None)
        if not isinstance(controller, ExtractionAdmissionController):
            await JSONResponse(status_code=503, content={"detail": "Unavailable"})(
                scope, receive, send
            )
            return
        if not await controller.acquire():
            revision = getattr(app.state, "sanitizer_revision", "")
            await JSONResponse(
                status_code=429,
                content={
                    "error": "busy",
                    "reason": DOCUMENT_FAILURE_REASONS["busy"],
                    "request_id": uuid.uuid4().hex,
                    "sanitizer_revision": revision,
                },
            )(scope, receive, send)
            return
        try:
            await self._app(scope, receive, send)
        finally:
            await controller.release()


async def _spool_upload(
    file: UploadFile,
    *,
    max_bytes: int,
    chunk_size: int = _UPLOAD_READ_CHUNK_SIZE,
) -> _SpoolResult:
    """Spool a bounded upload to a 0600 sidecar-owned file for the parser child.

    Into :func:`spool_dir`, the process-private 0700 directory ``/retrieve``'s
    fetched PDFs share; created on first use, so a lifespan-free caller works.
    """
    path: Path | None = None
    received_bytes = 0
    try:
        with tempfile.NamedTemporaryFile(
            prefix="forage-extract-",
            suffix=".upload",
            dir=spool_dir(),
            delete=False,
        ) as temporary:
            path = Path(temporary.name)
            while chunk := await file.read(chunk_size):
                received_bytes += len(chunk)
                if received_bytes > max_bytes:
                    raise document_failure("content_too_large", uuid.uuid4().hex)
                temporary.write(chunk)
        return _SpoolResult(path=path, size=received_bytes)
    except BaseException:
        if path is not None:
            path.unlink(missing_ok=True)
        raise


def _sanitize_upload_metadata(
    *,
    filename: str,
    mime_hint: str | None,
    request_id: str | None,
) -> tuple[str, str | None, str]:
    """Bound and sanitize untrusted upload metadata before logging or response use."""
    safe_request_id = uuid.uuid4().hex
    if len(filename) > _MAX_FILENAME_LENGTH:
        raise PipelineError(
            "invalid_filename",
            f"filename exceeds {_MAX_FILENAME_LENGTH} characters",
            safe_request_id,
        )
    cleaned_filename = _CONTROL_CHARS_RE.sub("", filename).replace("\\", "/")
    cleaned_filename = cleaned_filename.rsplit("/", maxsplit=1)[-1].strip()
    if cleaned_filename in {"", ".", ".."}:
        raise PipelineError(
            "invalid_filename",
            "filename must contain a basename",
            safe_request_id,
        )

    cleaned_mime_hint: str | None = None
    if mime_hint is not None:
        if len(mime_hint) > _MAX_MIME_HINT_LENGTH:
            raise PipelineError(
                "invalid_mime_hint",
                f"mime_hint exceeds {_MAX_MIME_HINT_LENGTH} characters",
                safe_request_id,
            )
        cleaned_mime_hint = _CONTROL_CHARS_RE.sub("", mime_hint).strip() or None

    if request_id is None:
        return cleaned_filename, cleaned_mime_hint, safe_request_id
    if len(request_id) > _MAX_REQUEST_ID_LENGTH:
        raise PipelineError(
            "invalid_request_id",
            f"request_id exceeds {_MAX_REQUEST_ID_LENGTH} characters",
            safe_request_id,
        )
    cleaned_request_id = _CONTROL_CHARS_RE.sub("", request_id)
    if not _REQUEST_ID_RE.fullmatch(cleaned_request_id):
        raise PipelineError(
            "invalid_request_id",
            "request_id contains disallowed characters",
            safe_request_id,
        )
    return cleaned_filename, cleaned_mime_hint, cleaned_request_id


# -- Lifespan --


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Startup/shutdown lifecycle."""
    if not make_process_non_dumpable():
        logger.info("process_non_dumpable_not_set")
    model_id, model_allowed = model_fetcher.resolve_model_id()
    if not model_allowed:
        raise model_fetcher.ModelConfigurationError("model_id_not_allowed")
    # Read once, validated before anything starts; the value is never logged.
    egress_status_socket = egress_watch.validate_socket_setting(
        os.environ.get("FORAGE_EGRESS_STATUS_SOCKET")
    )
    app.state.promptguard_model = model_id
    # Device selection is resolved, and the GPU probed, before the classifier
    # exists or any weight acquisition starts: a bad setting, or no GPU under
    # `refuse`, stops the service here rather than serving degraded. With `cpu`
    # the probe is never called and torch is not imported early.
    device_settings = promptguard_device.resolve_device_settings(os.environ)
    app.state.device_settings = device_settings
    app.state.promptguard_requested_device = device_settings.device
    app.state.boot_probe_failed = False
    if device_settings.device == "cuda":
        probe = await asyncio.to_thread(promptguard_device.probe_cuda)
        if probe != "ok":
            if device_settings.fallback == "refuse":
                raise promptguard_device.DeviceConfigurationError(
                    "FORAGE_DEVICE=cuda with FORAGE_DEVICE_FALLBACK=refuse "
                    "requires a usable GPU"
                )
            app.state.boot_probe_failed = True
    elif os.environ.get(promptguard_device.DEVICE_FALLBACK_ENV_VAR, "").strip():
        logger.info("device_fallback_ignored_on_cpu")
    # Load config
    config = _apply_config_overlay(_load_config())
    _warn_unknown_config_keys(config)
    published_config = config.copy()
    for key, denylist in (("seed_blocklist", True), ("news_domains", False)):
        raw_entries: object = config.get(key, [])
        entries: list[object] = []
        normalized: list[str] = []
        dropped: list[str] = []
        if isinstance(raw_entries, list):
            entries = cast(list[object], raw_entries)
        else:
            # Do not iterate a scalar/mapping or echo arbitrary YAML values.
            dropped.append("[invalid-container]")
        for entry in entries:
            if not isinstance(entry, str):
                dropped.append("[non-string]")
                continue
            values, count = normalize_domain_entries(
                [entry], denylist=denylist, budget_bytes=None
            )
            normalized.extend(values)
            if count:
                # A misplaced URL/credential is not safe to echo as a domain.
                dropped.append(
                    "[redacted]" if any(char in entry for char in ":/@") else entry
                )
        published_config[key] = normalized
        if dropped:
            logger.warning(
                "config_invalid_value — key=%s dropped=%d entries=%s",
                key,
                len(dropped),
                ",".join(dropped),
            )
    app.state.config = published_config
    app.state.promptguard_threshold_default = promptguard_threshold_from_config(config)
    app.state.promptguard_threshold_valid = promptguard_threshold_is_valid(config)
    app.state.promptguard_settings = promptguard_settings_from_config(config)
    logger.info(
        "promptguard_threshold_resolved — value=%s",
        app.state.promptguard_threshold_default,
    )
    policy_domain_entries_max_bytes, fell_back = (
        policy_domain_entries_max_bytes_from_config(config)
    )
    if fell_back:
        logger.warning("config_invalid_value — key=policy_domain_entries_max_bytes")
    app.state.policy_domain_entries_max_bytes = policy_domain_entries_max_bytes
    route_enabled, route_source = resolve_extract_route(config, os.environ)
    settings = extraction_settings_from_config(config, route_enabled=route_enabled)
    app.state.extraction_settings = settings
    # Opening an unauthenticated upload route must be visible in `docker logs`
    # (root logger at WARNING); the closed default stays in the INFO narrative.
    logger.log(
        logging.WARNING if route_enabled else logging.INFO,
        "extract_route_resolved — enabled=%d source=%s env_var=%s",
        int(route_enabled),
        route_source,
        EXTRACT_ROUTE_ENV_VAR,
    )
    fetch_transport, fetch_transport_source = resolve_fetch_transport(
        config, os.environ
    )
    logger.info(
        "fetch_transport_resolved — transport=%s source=%s",
        fetch_transport,
        fetch_transport_source,
    )
    retrieve_settings = retrieve_settings_from_config(
        config, fetch_transport=(fetch_transport, fetch_transport_source)
    )
    # Refuses boot (FetchTransportConfigurationError) if `impersonate` cannot
    # load; never falls back to httpx. The version is kept for `/health`.
    app.state.fetch_transport_state = FetchTransportState(
        transport=fetch_transport,
        source=fetch_transport_source,
        version=await probe_fetch_transport(fetch_transport),
    )
    user_agents: object = config.get("user_agents")
    if fetch_transport == IMPERSONATE and isinstance(user_agents, list) and user_agents:
        # Count only: the profile sends its own User-Agent.
        logger.info(
            "fetch_transport_user_agents_ignored — count=%d",
            len(cast(list[object], user_agents)),
        )
    app.state.retrieve_settings = retrieve_settings
    # The operator's policy is worked out once, here; the routes read it through
    # `resolve`. Refuses boot on a bad
    # `policy:` block or a ceiling below the threshold.
    app.state.operator_policy = operator_policy_from_config(
        config,
        threshold=app.state.promptguard_threshold_default,
        fail_closed_floor=retrieve_settings.promptguard_fail_closed_floor,
        explicit_ceiling=(
            retrieve_settings.promptguard_threshold_ceiling
            if "promptguard_threshold_ceiling" in config
            else None
        ),
        seed_blocklist=published_config["seed_blocklist"],
        max_bytes=policy_domain_entries_max_bytes,
    )
    app.state.search_targets = search_targets_from_config(config)
    # The spool directory is checked once here so a planted symlink, a foreign
    # owner or a group/other bit refuses the boot, under the same closed
    # vocabulary as every other `retrieve:` refusal — the token, never the
    # path. Each spool re-runs the same check, because a directory verified now
    # can be removed and re-created by another local user later.
    try:
        spool_directory = spool_dir()
    except SpoolDirectoryError as exc:
        raise RetrieveConfigurationError(str(exc)) from exc
    # Orphans of a killed process are removed here. The age gate is the
    # *maximum permitted* wall clock, not `settings.wall_clock_seconds`, so a
    # sibling process with a longer config sharing this per-euid directory
    # never has a live spool swept. A count only — never a name or path.
    swept = sweep_stale_spool(
        spool_directory, max_wall_clock_seconds=MAX_EXTRACTION_WALL_SECONDS
    )
    logger.info("spool_sweep removed=%d", swept)
    app.state.extraction_metrics = ExtractionMetrics()
    app.state.extraction_admission = ExtractionAdmissionController(
        settings,
        app.state.extraction_metrics,
    )
    app.state.search_metrics = SearchMetrics()
    app.state.retrieve_metrics = RetrieveMetrics()
    app.state.policy_metrics = PolicyMetrics()
    app.state.mcp_metrics = McpMetrics()
    app.state.retrieve_admission = ExtractionAdmissionController.from_retrieve_settings(
        retrieve_settings,
        app.state.retrieve_metrics,
    )
    app.state.model_metrics = ModelMetrics()
    app.state.classification_semaphore = asyncio.Semaphore(
        settings.classification_concurrency
    )
    app.state.sanitizer_revision = derive_sanitizer_revision(config)
    logger.info(
        "Sidecar config loaded (%d keys); contract_version=%s",
        len(config),
        CONTRACT_VERSION,
    )
    _warn_if_break_glass_advertisement_enabled()

    # The runtime bearer token is read here, once. Only its SHA-256 digest is
    # kept; the middleware and `/health` both read these two attributes, so
    # they cannot disagree about whether auth is on.
    api_token_digest = _resolve_api_token_digest()
    app.state.api_token_digest = api_token_digest
    app.state.auth_required = api_token_digest is not None

    # The MCP gate and transport allowlists are resolved once, here, after the
    # token so the no-token warning reads the same flag the middleware does.
    # A closed gate never imports the SDK.
    mcp_settings = mcp_surface.resolve_mcp_settings(config, os.environ)
    app.state.mcp_settings = mcp_settings
    logger.info(
        "mcp_resolved — enabled=%d source=%s",
        int(mcp_settings.enabled),
        mcp_settings.source,
    )
    if mcp_settings.enabled:
        mcp_surface.require_sdk()
        if not app.state.auth_required:
            logger.warning(
                "mcp_enabled_without_token — /mcp is open to anything that can "
                "reach this port; set FORAGE_API_TOKEN or keep the network private"
            )

    # Resolved unconditionally, on the same posture as
    # `cache_settings_from_config` below: whether or not "brave" is in the
    # resolved chain, a wrong-typed or out-of-range value refuses boot
    # rather than shipping dead (`feature-brave-provider` US-002). Read
    # ahead of the chain build below because `build_provider_chain` needs
    # the resolved settings to hand a registered `BraveApiProvider`.
    app.state.brave_settings = brave_settings_from_config(config)
    app.state.searxng_settings = searxng_settings_from_config(config)

    # Resolve the ordered search-provider chain from the environment, once.
    # An unknown name raises `SearchProviderConfigurationError` straight out
    # of the lifespan — the `extraction_settings_from_config` /
    # `cache_settings_from_config` precedent: a typo fails the boot loudly
    # rather than quietly running a chain the operator did not ask for. A
    # `"brave"` entry with no usable key is skipped (WARNING), never a boot
    # refusal — the key-less deployment is the supported floor.
    # Evaluated exactly once — this single verdict feeds both the chain
    # build below and `search_key_capabilities`, so the two can never
    # disagree about whether the key is usable (US-002's "one evaluation"
    # rule). `brave_key is not None` is that verdict: `_resolve_brave_key`
    # already returns `None` for absent, blank, or `brave_key_invalid`
    # values.
    brave_key = _resolve_brave_key()
    search_providers = build_provider_chain(
        _configured_provider_names(),
        searxng_url=SEARXNG_URL,
        brave_api_key=brave_key,
        brave_settings=app.state.brave_settings,
        searxng_settings=app.state.searxng_settings,
    )
    app.state.search_providers = search_providers
    app.state.search_key_capabilities = (
        (CAPABILITY_BRAVE_API_KEY,) if brave_key is not None else ()
    )
    # Names only — never the configured endpoint or any other environment
    # value.
    logger.info(
        "Search providers resolved: %s",
        ", ".join(provider.name for provider in search_providers),
    )

    # Connect content cache. The `cache:` bounds are validated here whichever
    # storage ends up selected — a typo fails the boot loudly, exactly as the
    # `extraction:` block does, rather than silently widening a memory bound.
    #
    # The storage is chosen here, from `VALKEY_URL`, and injected: the service
    # never relies on `ContentCache`'s own Valkey default, which survives only
    # as the test-facing constructor convenience it always was.
    app.state.cache_settings = cache_settings_from_config(config)
    app.state.cache_metrics = CacheMetrics()
    cache_hmac_key = _resolve_cache_hmac_key()
    storage, backend = _select_cache_storage(
        settings=app.state.cache_settings,
        metrics=app.state.cache_metrics,
    )
    _warn_if_envelope_memory_rule_unmet(
        settings,
        app.state.cache_settings,
        backend,
        fetch_concurrency=retrieve_settings.fetch_concurrency,
        model_id=model_id,
        memory_max=_cgroup_memory_snapshot()["cgroup_memory_max_bytes"],
    )
    if backend == "memory" and cache_hmac_key is not None:
        logger.warning(
            "cache_hmac_key_unused — %s is set but the in-memory backend "
            "is process-private; signing is not applicable",
            CACHE_HMAC_KEY_ENV_VAR,
        )
    elif backend == "valkey" and cache_hmac_key is None:
        logger.warning(
            "cache_hmac_key_missing — %s is unset; cached content is served "
            "unsigned (/health reports cache_unauthenticated)",
            CACHE_HMAC_KEY_ENV_VAR,
        )
    cache = ContentCache(
        storage=storage,
        metrics=app.state.cache_metrics,
        max_value_bytes=app.state.cache_settings.max_value_bytes,
        hmac_key=cache_hmac_key if backend == "valkey" else None,
    )
    cache_ok = await cache.connect()
    app.state.cache = cache
    # Published for `/health` on the `sanitizer_revision` precedent above:
    # decided once per start, read per request, never recomputed from the
    # environment while the process runs.
    app.state.cache_backend = backend
    app.state.cache_signing_active = cache_hmac_key is not None and backend == "valkey"
    if cache_ok:
        # `backend` is one of two literals, never the URL.
        logger.info("Content cache connected (%s)", backend)
    else:
        logger.warning("Content cache not available at startup")

    # Acquire and load the PromptGuard 2 weights (fetch → verify → load).
    #
    # A task around a thread, never an `await` — and the difference is the
    # whole point. `snapshot_download` + `from_pretrained` is minutes of
    # blocking network and torch work for a ~270 MiB weight set; uvicorn
    # serves nothing until lifespan startup returns. Our compose liveness
    # probe (`curl -fsS -o /dev/null`, 30 s interval, 5 s timeout, 3 retries,
    # 30 s `start_period`) would report unhealthy during a blocking download;
    # plain Compose does not restart on that status. So startup yields immediately,
    # `/health` answers honestly `degraded` with `promptguard_unavailable`
    # throughout, and `promptguard_loaded` flips to true in place when the
    # load finishes — no restart, no second request path.
    #
    # The handle lives on `app.state` so shutdown can cancel it.
    #
    # US-005 made the task a *loop*: `WeightAcquisition.run()` retries on a
    # bounded, jittered backoff until the classifier loads, so a sidecar that
    # started during a Hugging Face outage — or before its gated-repo approval
    # came through — converges without anyone restarting it. It holds the
    # single-flight lock, which is why the object is on `app.state` too: any
    # future caller that wants an acquisition has to go through the same lock
    # rather than starting a second ~270 MiB download alongside this one.
    classifier = PromptGuardClassifier()
    classifier.configure_threads(promptguard_threads_from_config(config))
    classifier.configure_batch_size(promptguard_cuda_batch_size_from_config(config))
    classifier.configure_device(device_settings, app.state.boot_probe_failed)
    app.state.classifier = classifier
    acquisition = model_fetcher.WeightAcquisition(
        classifier,
        model_id=model_id,
        metrics=app.state.model_metrics,
    )
    app.state.model_acquisition = acquisition
    app.state.model_task = asyncio.create_task(acquisition.run())

    # The MCP sub-app is built per lifespan entry: a session manager's `run()`
    # is single-use. The stack closes it on every exit, including a failure
    # between here and the yield.
    mcp_stack = AsyncExitStack()
    app.state.mcp_app = None
    app.state.egress_watch = (
        egress_watch.EgressWatch.unconfigured()
        if egress_status_socket is None
        else egress_watch.EgressWatch.configured(egress_status_socket)
    )
    watch_task: asyncio.Task[None] | None = None
    try:
        if egress_status_socket is not None:
            watch_task = asyncio.create_task(_resolved_egress_watch(app.state).run())
            app.state.egress_watch_task = watch_task
        if mcp_settings.enabled:
            app.state.mcp_app = await mcp_surface.start_mcp_surface(
                app.state, mcp_stack, mcp_settings
            )
        yield
    finally:
        app.state.mcp_app = None
        if watch_task is not None:
            watch_task.cancel()
            with suppress(asyncio.CancelledError):
                await watch_task
            app.state.egress_watch_task = None
        await mcp_stack.aclose()

    # Shutdown. The acquisition loop has no ending of its own short of a loaded
    # classifier, so cancelling it is not tidiness — it is the only thing that
    # stops it. A task nobody cancels outlives the lifespan, and under pytest
    # that is a hang rather than a warning.
    model_task: asyncio.Task[bool] | None = getattr(app.state, "model_task", None)
    if model_task is not None and not model_task.done():
        model_task.cancel()
        with suppress(asyncio.CancelledError):
            await model_task
    await app.state.cache.close()


# -- App --

# The served description. Whatever reads the contract — Swagger UI, a codegen
# run, a consumer opening `contract/openapi.yaml` — meets the deployment
# posture before it meets a route, because the optional token is the only
# authentication layer further in to discover. `docs/configuration.md` is the long form.
_APP_DESCRIPTION = (
    "Forage fetches, sanitizes and caches web content for an AI agent: it "
    "reports what it found and how confident it is. The operator sets "
    "policy and a caller may only narrow it.\n\n"
    "**Authentication is an optional bearer token (off by default).** When "
    "`FORAGE_API_TOKEN` is set, every endpoint below except `/health` — and "
    "`/docs`, `/redoc` and `/openapi.json` with them — answers 401 unless the "
    "HTTP `authorization` header is `Bearer <token>`. There is no allowlist and "
    "no rate limit, "
    "so **network placement is the primary access control**: run Forage only "
    "on a private network and never publish its port to an untrusted segment. "
    "Without a token, anyone who can reach it can make it fetch arbitrary URLs "
    "on your behalf and can read every counter `/metrics` exposes.\n\n"
    "Network controls (SSRF, DNS-rebinding and domain policy) are guarantees; "
    "content controls are detection. Injection screening quarantines or omits "
    "what it flags by default, but it is known to miss, and a `healthy` "
    "Forage is not a promise that the content it returned is safe. See "
    '`docs/configuration.md`, "Deployment posture".'
)

# `version` is the wire contract's version, not the package's: consumers
# negotiate on `contract_version`, and a document whose `info.version` said
# anything else would be a second, disagreeing answer to the same question.
# `pyproject.toml`'s version is packaging metadata and stays independent
# (docs/releases.md).
app = FastAPI(
    title="Forage",
    version=CONTRACT_VERSION,
    description=_APP_DESCRIPTION,
    lifespan=lifespan,
)
_initial_extraction_settings = extraction_settings_from_config({})
app.state.extraction_settings = _initial_extraction_settings
# The file route's module-level fallback shape, for a transport that never
# fires lifespan events. Deliberately silent: boot logging belongs to the
# lifespan, so a lifespan-free test does not emit a record nobody configured.
app.state.retrieve_settings = retrieve_settings_from_config({})
app.state.fetch_transport_state = FetchTransportState(
    transport=app.state.retrieve_settings.fetch_transport,
    source=app.state.retrieve_settings.fetch_transport_source,
    version=None,
)
# The search handler also supports transports that never fire lifespan events.
app.state.search_targets = SearchTargets()
app.state.promptguard_threshold_default = 0.85
app.state.promptguard_threshold_valid = True
# The lifespan-free fallback enforces too: the floor and ceiling come from the
# same settings the config-free boot uses, not from `OperatorPolicy`'s bare
# dataclass defaults.
app.state.operator_policy = OperatorPolicy(
    fail_closed_floor=app.state.retrieve_settings.promptguard_fail_closed_floor,
    threshold=app.state.promptguard_threshold_default,
    threshold_ceiling=app.state.promptguard_threshold_default,
)
app.state.promptguard_settings = PromptGuardSettings()
app.state.policy_domain_entries_max_bytes = policy_domain_entries_max_bytes_from_config(
    {}
)[0]
app.state.extraction_metrics = ExtractionMetrics()
app.state.extraction_admission = ExtractionAdmissionController(
    _initial_extraction_settings,
    app.state.extraction_metrics,
)
app.state.search_metrics = SearchMetrics()
app.state.retrieve_metrics = RetrieveMetrics()
app.state.policy_metrics = PolicyMetrics()
app.state.mcp_metrics = McpMetrics()
# Lifespan-free default: not configured, so no poller and no egress view.
app.state.egress_watch = egress_watch.EgressWatch.unconfigured()
# One process-wide instance for every lifespan-free transport, exactly like
# `extraction_admission` above: a test that saturates it must build its own or
# reset this attribute, or it leaks held slots into the next test.
app.state.retrieve_admission = ExtractionAdmissionController.from_retrieve_settings(
    app.state.retrieve_settings,
    app.state.retrieve_metrics,
)
app.state.model_metrics = ModelMetrics()
# Declared here as well as in the lifespan so the attributes exist for a
# transport that never fires lifespan events (`httpx.ASGITransport`, which the
# suite's `client` fixture uses) — `None` means "no acquisition was started".
app.state.model_task = None
app.state.model_acquisition = None
# `None` means "no lifespan resolved a chain"; `_resolved_search_providers`
# reads it and falls back to the default one-element SearXNG chain.
app.state.search_providers = None
# `None` means "no lifespan evaluated brave_key_present()";
# `_resolved_search_key_capabilities` reads it and falls back to `()`.
app.state.search_key_capabilities = None
app.state.classification_semaphore = asyncio.Semaphore(
    _initial_extraction_settings.classification_concurrency
)
app.state.cache_metrics = CacheMetrics()
app.state.cache_signing_active = False
# `None` means "no sub-app installed": `/mcp` answers the unknown-route 404.
app.state.mcp_app = None
# Lifespan-free fallbacks: auth off, no digest.
app.state.api_token_digest = None
app.state.auth_required = False
# Innermost: runs after auth and claims `/mcp` before the router sees it.
app.add_middleware(McpDispatchMiddleware)
app.add_middleware(DocumentSizeLimitMiddleware)
app.add_middleware(ExtractionAdmissionMiddleware)
# Last added is outermost: authentication runs before the two above.
app.add_middleware(BearerAuthMiddleware)


# -- Error handler --


def redact_validation_errors(
    errors: Sequence[object], route: str
) -> list[dict[str, object]]:
    """Reduce validation errors to ``loc``/``msg``/``type`` with allowlisted locs.

    Shared by the HTTP 422 handler and non-HTTP callers (the MCP surface).
    ``route`` must be a key of ``_ROUTE_LOC_ALLOWLIST`` or ``"other"``; any
    other value returns ``[]`` and logs a fixed line, never the value. Owns the
    100-entry cap, both log lines and the fail-closed fallback: it never
    raises, and a malformed entry yields ``[]`` with only the exception type
    logged, so no caller bytes can be chained into an exception.
    """
    if route != "other" and route not in _ROUTE_LOC_ALLOWLIST:
        logger.warning("validation_errors_unknown_route")
        return []
    try:
        allowed = _FRAMEWORK_LOC_SEGMENTS | _ROUTE_LOC_ALLOWLIST.get(route, frozenset())
        items: list[dict[str, object]] = []
        dropped = 0
        for error in errors[:_MAX_VALIDATION_ERRORS]:
            if not isinstance(error, Mapping):
                raise TypeError("malformed validation entry")
            entry = cast(Mapping[str, Any], error)
            loc: list[str | int] = []
            for segment in entry.get("loc", ()):
                if isinstance(segment, int) or (
                    isinstance(segment, str) and segment in allowed
                ):
                    loc.append(segment)
                else:
                    dropped += 1
            items.append(
                {
                    "loc": loc,
                    "msg": str(entry.get("msg", "")),
                    "type": str(entry.get("type", "")),
                }
            )
        if len(errors) > _MAX_VALIDATION_ERRORS:
            logger.warning(
                "validation_422_truncated — count=%d route=%s", len(errors), route
            )
        if dropped:
            logger.warning(
                "validation_422_loc_dropped — dropped=%d route=%s", dropped, route
            )
        return items
    except Exception as exc:
        # Log the type only: the message may carry caller bytes.
        logger.warning("validation_errors_redaction_failed — %s", type(exc).__name__)
        return []


@app.exception_handler(RequestValidationError)
async def request_validation_error_handler(
    request: Request,
    exc: RequestValidationError,
) -> JSONResponse:
    """Never let validation input escape through a body or chained traceback.

    Request validators must keep messages and error codes content-free.
    Locations are guarded by :func:`redact_validation_errors` against the
    owned models and route signature.
    The description-admitted window keys and constants retire at the next
    MINOR (GOVERNANCE ruling (l)).
    """
    try:
        path = getattr(request.scope.get("route"), "path", None)
        route = (
            path if isinstance(path, str) and path in _ROUTE_LOC_ALLOWLIST else "other"
        )
        items = redact_validation_errors(exc.errors(), route)
        return JSONResponse(status_code=422, content={"detail": items})
    except Exception:
        # Raising here chains exc, whose string/repr and body carry caller bytes.
        return JSONResponse(status_code=422, content={"detail": []})


@app.exception_handler(PipelineError)
async def pipeline_error_handler(
    request: Request,
    exc: PipelineError,
) -> JSONResponse:
    """Return structured JSON for pipeline errors.

    The status is chosen by route and code together, never by code alone:
    ``busy`` is 429 on ``/extract`` and 422 everywhere else, because
    ``/retrieve``'s admission refusal carries the same literal and a new
    status on a route would be a MAJOR contract change.
    """
    content = exc.to_dict()
    if request.url.path == "/extract":
        content["sanitizer_revision"] = getattr(
            request.app.state,
            "sanitizer_revision",
            derive_sanitizer_revision(request.app.state.config),
        )
    return JSONResponse(
        status_code=(
            429 if exc.error == "busy" and request.url.path == "/extract" else 422
        ),
        content=content,
    )


# -- Routes --
#
# The ``responses=`` declarations below name exactly the route/status pairs
# that emit an error body, and no others. ``/health`` gets none: it only ever
# answers 200, reporting degradation in its body by design (see
# :class:`HealthResponse`). The 401 sits on every other route, and is emitted
# only when ``FORAGE_API_TOKEN`` is set (GOVERNANCE ruling (p)); it is
# ``/metrics``'s only error. The 404/413/429/503 declarations sit on
# ``/extract`` alone because those two middlewares gate on ``path == "/extract"``.

_AUTH_401_RESPONSE: dict[str, Any] = {
    "model": Unauthorized401Response,
    "description": (
        "FORAGE_API_TOKEN is set and the request did not carry it as 'Bearer "
        "<token>' in a single HTTP authorization header. Never returned when no "
        "token is configured; /health auth_required says which."
    ),
}

_PIPELINE_422_DESCRIPTION = (
    "Pipeline refusal (coded body) or request validation failure "
    "(redacted entries of exactly loc/msg/type, at most "
    "_MAX_VALIDATION_ERRORS (100))."
)


@app.get("/health", response_model=HealthResponse)
async def health(request: Request) -> HealthResponse:
    """Return service health status.

    Always responds 200, even when degraded. The compose healthcheck's
    ``curl -fsS -o /dev/null`` inspects only the HTTP status and discards the
    body: liveness, not health. Plain Compose reports unhealthy probes but
    does not restart on them. Callers must check ``status``/``degraded_reasons``
    in the body; Docker-healthy does not imply that the classifier is loaded.
    """
    # Ping (subject to backoff) so a zero-traffic window still detects recovery
    cache = getattr(request.app.state, "cache", None)
    cache_connected = cache is not None and await cache.ping_if_due()
    cache_backend = _resolved_cache_backend(request.app.state)
    cache_signing_active = _resolved_cache_signing_active(request.app.state)
    sanitizer_revision = _resolved_sanitizer_revision(request.app.state)

    classifier_loaded = request.app.state.classifier.loaded
    device_snapshot = _device_snapshot(request.app.state.classifier)
    active_device: Literal["cpu", "cuda"] | None = (
        None
        if device_snapshot is None
        else ("cuda" if device_snapshot.device == "cuda" else "cpu")
    )
    degraded_reasons: list[DegradedReason] = []
    if not classifier_loaded:
        degraded_reasons.append(DEGRADED_PROMPTGUARD_UNAVAILABLE)
    if not cache_connected:
        degraded_reasons.append(DEGRADED_CACHE_UNAVAILABLE)
    if cache_backend == "valkey" and not cache_signing_active:
        degraded_reasons.append(DEGRADED_CACHE_UNAUTHENTICATED)
    if device_snapshot is not None and classifier_loaded:
        if device_snapshot.failed_over and active_device == "cpu":
            degraded_reasons.append(DEGRADED_PROMPTGUARD_DEVICE_FAILOVER)
        # oom_refused only latches under `refuse` with active cuda; it is
        # ignored with active cpu.
        if device_snapshot.oom_refused and active_device == "cuda":
            degraded_reasons.append(DEGRADED_PROMPTGUARD_DEVICE_OOM)
    capabilities = (
        {CAPABILITY_SEARCH_SANITIZATION: 1}
        if classifier_loaded or _break_glass_advertisement_enabled()
        else {}
    )
    # Computed independently of the sanitization entry above — from the
    # lifespan's single `brave_key_present()` verdict, never re-read from
    # the environment here.
    for key in _resolved_search_key_capabilities(request.app.state):
        capabilities[key] = 1
    if cache_signing_active:
        capabilities[CAPABILITY_CACHE_HMAC_KEY] = 1
    extraction_settings = getattr(request.app.state, "extraction_settings", None)
    if isinstance(extraction_settings, ExtractionSettings) and (
        extraction_settings.route_enabled
    ):
        capabilities[CAPABILITY_EXTRACT_ROUTE] = 1
    if _mcp_gate_open(request.app.state):
        capabilities[CAPABILITY_MCP] = 1
    # A plain in-memory read: /health never awaits the proxy's socket.
    egress = _resolved_egress_watch(request.app.state).snapshot()
    if egress.configured:
        if not egress.fresh:
            degraded_reasons.append(DEGRADED_EGRESS_PROXY_UNAVAILABLE)
        else:
            capabilities[CAPABILITY_EGRESS_PROXY] = 1
            if egress.view is not None and egress.view.status == "degraded":
                degraded_reasons.append(DEGRADED_EGRESS_PROXY_DEGRADED)

    fetch_transport, fetch_impersonation_version = _resolved_fetch_transport(
        request.app.state
    )
    operator_policy: OperatorPolicy = request.app.state.operator_policy
    return HealthResponse(
        status="degraded" if degraded_reasons else "healthy",
        promptguard_loaded=classifier_loaded,
        promptguard_model=_resolved_promptguard_model(request.app.state),
        promptguard_device=active_device,
        promptguard_requested_device=_resolved_requested_device(request.app.state),
        cache_connected=cache_connected,
        capabilities=capabilities,
        sanitizer_revision=sanitizer_revision,
        contract_version=CONTRACT_VERSION,
        fetch_transport=fetch_transport,
        fetch_impersonation_version=fetch_impersonation_version,
        cache_backend=cache_backend,
        search_providers=[
            provider.name for provider in _resolved_search_providers(request.app.state)
        ],
        degraded_reasons=degraded_reasons,
        auth_required=_resolved_auth_required(request.app.state),
        signals_only_routes=[
            route
            for route in ROUTES
            if operator_policy.route_enforcement.get(route) == "signals_only"
        ],
    )


@app.get(
    "/metrics",
    response_model=MetricsResponse,
    responses={401: _AUTH_401_RESPONSE},
)
async def metrics(request: Request) -> dict[str, Any]:
    """Expose internal extraction, search, retrieve, cache, model and policy counters.

    The handler still builds the body as a dict and lets
    :class:`MetricsResponse` validate it on the way out — that ordering is the
    point. A counter added here and not to the model fails response validation
    loudly rather than being filtered out of the wire in silence.
    """
    controller: ExtractionAdmissionController = request.app.state.extraction_admission
    extraction_metrics: ExtractionMetrics = request.app.state.extraction_metrics
    search_metrics: SearchMetrics = request.app.state.search_metrics
    retrieve_metrics: RetrieveMetrics = request.app.state.retrieve_metrics
    cache_metrics: CacheMetrics = request.app.state.cache_metrics
    model_metrics: ModelMetrics = request.app.state.model_metrics
    policy_metrics: PolicyMetrics = request.app.state.policy_metrics
    mcp_metrics: McpMetrics = request.app.state.mcp_metrics
    device = _device_snapshot(getattr(request.app.state, "classifier", None))
    return {
        "contract_version": CONTRACT_VERSION,
        "extraction": {
            "requests": extraction_metrics.requests,
            "busy_rejections": extraction_metrics.busy_rejections,
            "semaphore_saturation": extraction_metrics.semaphore_saturation,
            "active": controller.active,
            "queued": controller.queued,
            "queued_bytes": controller.queued_bytes,
            "verdicts": extraction_metrics.verdicts,
            **_cgroup_memory_snapshot(),
            "promptguard_contiguity_detections": (
                extraction_metrics.promptguard_contiguity_detections
            ),
        },
        "search": {
            "requests": search_metrics.requests,
            "errors": search_metrics.errors,
            "omitted_by_reason": search_metrics.omitted_by_reason,
            "unscanned_results": search_metrics.unscanned_results,
            "fallback_fired": search_metrics.fallback_fired,
            "paid_calls": search_metrics.paid_calls,
            "policy_unknown_provider": search_metrics.policy_unknown_provider,
            "policy_invalid_domain_entry": search_metrics.policy_invalid_domain_entry,
            "policy_suffix_trusted_skip": search_metrics.policy_suffix_trusted_skip,
            "classification_wait_timeouts": (
                search_metrics.classification_wait_timeouts
            ),
            "provider_compressed_body": search_metrics.provider_compressed_body,
            "provider_timeouts": search_metrics.provider_timeouts,
            "promptguard_latency_target_exceeded": (
                search_metrics.promptguard_latency_target_exceeded
            ),
            "sanitization_latency_max_ms": search_metrics.sanitization_latency_max_ms,
            "promptguard_contiguity_detections": (
                search_metrics.promptguard_contiguity_detections
            ),
        },
        "retrieve": {
            "requests": retrieve_metrics.requests,
            "errors": retrieve_metrics.errors,
            "cache_hits": retrieve_metrics.cache_hits,
            "cache_misses": retrieve_metrics.cache_misses,
            "blocked_by_reason": retrieve_metrics.blocked_by_reason,
            "promptguard_state": retrieve_metrics.promptguard_state,
            "policy_invalid_domain_entry": retrieve_metrics.policy_invalid_domain_entry,
            "policy_suffix_trusted_skip": retrieve_metrics.policy_suffix_trusted_skip,
            "classification_wait_timeouts": (
                retrieve_metrics.classification_wait_timeouts
            ),
            "semaphore_saturation": retrieve_metrics.semaphore_saturation,
            "busy_rejections": retrieve_metrics.busy_rejections,
            "promptguard_contiguity_detections": (
                retrieve_metrics.promptguard_contiguity_detections
            ),
            "html_worker_spawns": retrieve_metrics.html_worker_spawns,
            "html_worker_refusals": retrieve_metrics.html_worker_refusals,
            "promptguard_budget_refusals": (
                retrieve_metrics.promptguard_budget_refusals
            ),
            "upstream_non_2xx": retrieve_metrics.upstream_non_2xx,
            "challenge_flagged": retrieve_metrics.challenge_flagged,
        },
        # A different layer from `retrieve.cache_hits`/`cache_misses` above,
        # not a duplicate of it — :class:`CacheMetricsResponse` says why, and
        # says it where a consumer reading the contract will find it.
        "cache": {
            "reconnect_attempts": cache_metrics.reconnect_attempts,
            "reconnect_successes": cache_metrics.reconnect_successes,
            "reconnect_failures": cache_metrics.reconnect_failures,
            "operation_failures": cache_metrics.operation_failures,
            "storage_hits": cache_metrics.storage_hits,
            "storage_misses": cache_metrics.storage_misses,
            "storage_evictions": cache_metrics.storage_evictions,
            "storage_oversize_skips": cache_metrics.storage_oversize_skips,
            "corrupt_entries": cache_metrics.corrupt_entries,
            "integrity_rejects": cache_metrics.integrity_rejects,
        },
        # Weight acquisition (feature-forage-model-bootstrap); the states these
        # five counters separate are documented on
        # :class:`ModelMetricsResponse`. `/metrics` was outside the frozen
        # response-model surface when this section was added additively — it is
        # inside it now, so a sixth counter is a contract change to classify,
        # not a free addition.
        "model": {
            "fetch_failures": model_metrics.fetch_failures,
            "verify_failures": model_metrics.verify_failures,
            "quarantines": model_metrics.quarantines,
            "fetch_in_progress": model_metrics.fetch_in_progress,
            "retries_scheduled": model_metrics.retries_scheduled,
            # Device state, not acquisition: read from the classifier's
            # snapshot, zeros and null when there is none.
            "device_failovers": device.device_failovers if device else 0,
            "oom_batch_reductions": device.oom_batch_reductions if device else 0,
            "oom_refusals": device.oom_refusals if device else 0,
            "effective_batch_size": (
                device.effective_batch_size
                if device and device.device != "cpu"
                else None
            ),
        },
        # Widening attempts the resolver ignored, one counter per
        # `ignored_policy_inputs` token (contract 1.9.0).
        "policy": {
            "ignored": dict(policy_metrics.ignored),
            "served_flagged": dict(policy_metrics.served_flagged),
        },
        # Closed key sets; all zero while the `/mcp` gate is closed
        # (contract 1.10.0).
        "mcp": {
            "calls": dict(mcp_metrics.calls),
            "tool_errors": dict(mcp_metrics.tool_errors),
            "refusals": dict(mcp_metrics.refusals),
        },
        # The proxy's totals only while its status is fresh; the poll counts
        # are this process's own and never reset (contract 1.11.0).
        "egress": _egress_metrics(_resolved_egress_watch(request.app.state)),
    }


def _egress_metrics(watch: egress_watch.EgressWatch) -> dict[str, Any]:
    """The ``/metrics`` ``egress`` block: an in-memory read, zeroed unless fresh."""
    snap = watch.snapshot()
    view = snap.view if snap.configured and snap.fresh else None
    proxy: dict[str, Any] = {
        "status": "unknown",
        "connections_total": 0,
        "refusals_total": 0,
        "bytes": {"upstream": 0, "downstream": 0},
        "sessions_live": 0,
        "active": {"open": 0, "pending": 0},
    }
    if view is not None:
        proxy = {
            "status": "degraded" if view.status == "degraded" else "healthy",
            "connections_total": sum(view.connections.values()),
            "refusals_total": sum(view.refusals.values()),
            "bytes": {
                "upstream": view.bytes.get("upstream", 0),
                "downstream": view.bytes.get("downstream", 0),
            },
            "sessions_live": view.sessions.live,
            "active": {"open": view.active.open, "pending": view.active.pending},
        }
    return {
        "configured": snap.configured,
        "polls": {"ok": snap.polls_ok, "failed": snap.polls_failed},
        "proxy": proxy,
    }


def promptguard_threshold_from_config(config: dict[str, Any]) -> float:
    """Validate the fetch routes' default without changing the raw config."""
    value = config.get("promptguard_threshold", 0.85)
    try:
        if isinstance(value, str):
            value = float(value)
        return bounded_float(
            {"promptguard_threshold": value},
            "promptguard_threshold",
            0.85,
            minimum=0.0,
            maximum=1.0,
            error=ValueError,
        )
    except ValueError:
        logger.warning(
            "config_invalid_value — key=promptguard_threshold. "
            "/extract reads the raw value through its own guard"
        )
        return 0.85


def promptguard_threshold_is_valid(config: dict[str, Any]) -> bool:
    """Whether the raw configured threshold is a number in ``[0, 1]``.

    Computed once at boot. `/extract` refuses per request when it is false
    rather than running at the 0.85 the fetch routes fall back to.
    """
    try:
        threshold = float(config.get("promptguard_threshold", 0.85))
    except (TypeError, ValueError, OverflowError):
        return False
    return 0.0 <= threshold <= 1.0


async def perform_retrieve(state: State, body: RetrieveRequest) -> RetrievedContent:
    """Run one retrieve call: the single path for every surface that serves it.

    Owns domain normalization, policy resolution, metrics and the
    effective-policy stamp. A ``PipelineError`` is counted here and
    propagates; mapping it to a status belongs to the caller.
    """
    retrieve_metrics: RetrieveMetrics = state.retrieve_metrics
    retrieve_metrics.requests += 1
    try:
        retrieve_settings: RetrieveSettings = state.retrieve_settings
        budget: int = state.policy_domain_entries_max_bytes
        # Refuse the entire denylist before canonicalising any caller entry.
        if domain_list_bytes(body.blocked_domains) > budget:
            raise PipelineError(
                error="content_too_large",
                reason=POLICY_DOMAIN_LIST_TOO_LARGE,
                request_id=uuid.uuid4().hex,
            )
        requested_trusted, trusted_dropped = normalize_domain_entries(
            body.trusted_domains, denylist=False, budget_bytes=budget
        )
        requested_verified, verified_dropped = normalize_domain_entries(
            body.verified_domains, denylist=False, budget_bytes=budget
        )
        blocked_domains, blocked_dropped = normalize_domain_entries(
            body.blocked_domains, denylist=True, budget_bytes=None
        )
        retrieve_metrics.policy_invalid_domain_entry += (
            trusted_dropped + verified_dropped + blocked_dropped
        )
        policy = resolve(
            state.operator_policy,
            RequestPolicyInputs(
                fail_closed=body.promptguard_fail_closed,
                threshold=body.promptguard_threshold,
                trusted_domains=requested_trusted,
                verified_domains=requested_verified,
                blocked_domains=blocked_domains,
                require_enforcement=body.require_enforcement,
            ),
            route="retrieve",
        )
        content = await run_retrieve_pipeline(
            body,
            cache=state.cache,
            classifier=state.classifier,
            config=state.config,
            sanitizer_revision=_resolved_sanitizer_revision(state),
            policy=policy,
            promptguard_settings=state.promptguard_settings,
            settings=retrieve_settings,
            retrieve_metrics=retrieve_metrics,
            classification_semaphore=state.classification_semaphore,
            extraction_settings=state.extraction_settings,
            admission=state.retrieve_admission,
        )
    except PipelineError as exc:
        retrieve_metrics.record_error(exc.error)
        if exc.reason == contract.PROMPTGUARD_BUDGET:
            retrieve_metrics.promptguard_budget_refusals += 1
        raise
    retrieve_metrics.record_content(content)
    policy_metrics: PolicyMetrics = state.policy_metrics
    policy_metrics.record_ignored(policy.ignored)
    if content.quarantine_waived:
        policy_metrics.record_served_flagged("retrieve")
    return content.model_copy(
        update={
            "effective_promptguard_fail_closed": policy.fail_closed,
            "effective_promptguard_threshold": policy.threshold,
            "ignored_policy_inputs": list(policy.ignored),
            "enforcement": policy.enforcement,
        }
    )


@app.post(
    "/retrieve",
    response_model=RetrievedContent,
    responses={
        401: _AUTH_401_RESPONSE,
        422: {
            "model": Pipeline422ErrorResponse | HTTPValidationError,
            "description": _PIPELINE_422_DESCRIPTION,
        },
    },
)
async def retrieve(request: Request, body: RetrieveRequest) -> RetrievedContent:
    """Fetch and sanitize one caller-named URL through the full pipeline.

    `/retrieve` fetches and sanitizes one caller-named URL through the full
    pipeline, cached by `sanitizer_revision`; `/search` finds and returns
    provider-extracted content for a query across sources — snippets or
    chunks, per result `content_kind` — from the configured provider chain,
    every result sanitized, never cached.

    Only `/retrieve` honours `cache_ttl_hours` and `extract_mode`, and accepts
    `trusted_domains` and `verified_domains` only to compare them with operator
    policy (they never grant trust); only `/search` honours `allow_paid_fallback`,
    `num_results` and `providers` and scans every result at trust tier `standard`.
    Shared by both routes: `blocked_domains`, `promptguard_threshold`,
    `promptguard_fail_closed` and `require_enforcement`. On both routes, an
    omitted or null threshold uses the validated `config.yaml` default
    (shipped as 0.85), then
    `promptguard_threshold_ceiling` bounds the requested or default value.
    """
    return await perform_retrieve(request.app.state, body)


@app.post(
    "/extract",
    response_model=ExtractedContent,
    responses={
        401: _AUTH_401_RESPONSE,
        400: {
            "model": DetailResponse,
            "description": (
                "The request body could not be parsed as multipart form data. "
                "FastAPI's own body-parsing guard produces this, with the "
                "fixed detail 'There was an error parsing the body' — and it "
                "is also what an over-sized upload actually receives today: "
                "the guard catches the streaming size refusal below before it "
                "can become a 413. Measured on the pinned FastAPI; see "
                "kit_tools/docs/GOTCHAS.md."
            ),
        },
        404: {
            "model": RouteDisabled404Response,
            "description": (
                "The extract route is disabled for this deployment: "
                "FORAGE_EXTRACT_ROUTE_ENABLED, else config.yaml's "
                "extract_route_enabled, resolved false at start. The body "
                "carries error 'route_disabled' beside the unchanged detail "
                "(contract 1.6.0)."
            ),
        },
        413: {
            "model": Admission413Response,
            "description": (
                "The request body crossed the byte limit while streaming; "
                "refused before multipart parsing, so no request_id exists. "
                "Documented because DocumentSizeLimitMiddleware emits exactly "
                "this shape, but currently shadowed on this route: see the "
                "400 above."
            ),
        },
        422: {
            "model": Extract422ErrorResponse | HTTPValidationError,
            "description": (
                "Document failure (coded body, carrying sanitizer_revision) or "
                "request validation failure (redacted entries of exactly "
                "loc/msg/type, at most _MAX_VALIDATION_ERRORS (100))."
            ),
        },
        429: {
            "model": RateLimit429Response,
            "description": "Extraction is at capacity and the admission queue is full.",
        },
        503: {
            "model": DetailResponse,
            "description": (
                "The extraction admission controller is not wired up — a "
                "process that is starting, or one served by a transport that "
                "never ran the lifespan."
            ),
        },
    },
)
async def extract(
    request: Request,
    file: Annotated[UploadFile, File()],
    filename: Annotated[str, Form()],
    mime_hint: Annotated[str | None, Form()] = None,
    extract_mode: Annotated[Literal["summary", "full"], Form()] = "full",
    request_id: Annotated[str | None, Form()] = None,
    timeout_s: Annotated[float | None, Form(gt=0)] = None,
    require_enforcement: Annotated[bool, Form()] = False,
) -> ExtractedContent | JSONResponse:
    """Extract an internal-network upload with fixed untrusted fail-closed policy.

    This endpoint is guarded only by the optional bearer token (off by default),
    so network placement is its primary access control: keep the service on a
    private network and never publish port 8020 to an untrusted one (see
    ``docs/configuration.md``, "Deployment posture"). Filename and MIME hint
    are display-only metadata; downstream consumers must never use them as
    filesystem paths.

    Document failures use these stable ``error`` tokens: ``content_too_large``,
    ``content_too_large_to_classify``, ``pdf_encrypted``, ``pdf_no_text``,
    ``unsupported_format``, ``extraction_failed``, and ``busy``. ``reason`` is
    always a fixed, content-free user message.
    """
    del timeout_s
    settings: ExtractionSettings = request.app.state.extraction_settings
    if not settings.route_enabled:
        # Backstop only: the admission middleware refuses first.
        return _route_disabled_response()

    started_at = time.monotonic()
    safe_request_id = uuid.uuid4().hex
    size = 0
    content_type = "unknown"
    spool: _SpoolResult | None = None
    try:
        safe_filename, safe_mime_hint, safe_request_id = _sanitize_upload_metadata(
            filename=filename,
            mime_hint=mime_hint,
            request_id=request_id,
        )
        if not request.app.state.promptguard_threshold_valid:
            raise UnsupportedFormatError(
                "Sidecar promptguard_threshold configuration is invalid",
                safe_request_id,
            )
        # An upload sends no policy inputs, so this is the operator's own
        # threshold. UNTRUSTED and fail-closed are fixed in the pipeline.
        extract_policy = resolve(
            request.app.state.operator_policy,
            RequestPolicyInputs(require_enforcement=require_enforcement),
            route="extract",
        )
        threshold = extract_policy.threshold
        spool = await _spool_upload(file, max_bytes=settings.max_input_bytes)
        size = spool.size
        result = await run_extract_pipeline_from_file(
            spool.path,
            filename=safe_filename,
            mime_hint=safe_mime_hint,
            extract_mode=extract_mode,
            request_id=safe_request_id,
            classifier=request.app.state.classifier,
            promptguard_threshold=threshold,
            promptguard_settings=request.app.state.promptguard_settings,
            extraction_metrics=request.app.state.extraction_metrics,
            sanitizer_revision=getattr(
                request.app.state,
                "sanitizer_revision",
                derive_sanitizer_revision(request.app.state.config),
            ),
            settings=settings,
            classification_semaphore=request.app.state.classification_semaphore,
            enforcement=extract_policy.enforcement,
        )
        content_type = result.content_type
        verdict = "injection_detected" if result.injection_detected else "success"
        request.app.state.extraction_metrics.record_verdict(verdict)
        logger.info(
            "document extraction completed",
            extra={
                "request_id": safe_request_id,
                "size": size,
                "content_type": content_type,
                "verdict": verdict,
                "reason": verdict,
                "duration": round(time.monotonic() - started_at, 3),
            },
        )
        if result.quarantine_waived:
            request.app.state.policy_metrics.record_served_flagged("extract")
        return result.model_copy(update={"enforcement": extract_policy.enforcement})
    except PipelineError as exc:
        request.app.state.extraction_metrics.record_verdict(exc.error)
        logger.info(
            "document extraction completed",
            extra={
                "request_id": safe_request_id,
                "size": size,
                "content_type": content_type,
                "verdict": "failure",
                "reason": exc.error,
                "duration": round(time.monotonic() - started_at, 3),
            },
        )
        raise
    finally:
        if spool is not None:
            spool.path.unlink(missing_ok=True)


async def perform_search(state: State, body: SearchRequest) -> SearchResponse:
    """Run one search call: the single path for every surface that serves it.

    Owns provider-chain request policy, domain normalization, policy
    resolution, metrics and the effective-policy stamp. A ``PipelineError``
    is counted here and propagates; mapping it to a status belongs to the
    caller.
    """
    search_metrics: SearchMetrics = state.search_metrics
    search_metrics.requests += 1
    search_targets: SearchTargets = state.search_targets
    configured_chain = _resolved_search_providers(state)
    effective_chain, ignored_count = apply_request_policy(configured_chain, body)
    search_metrics.policy_unknown_provider += ignored_count
    try:
        budget: int = state.policy_domain_entries_max_bytes
        if domain_list_bytes(body.blocked_domains) > budget:
            raise PipelineError(
                error="search_unavailable",
                reason=POLICY_DOMAIN_LIST_TOO_LARGE,
                request_id=uuid.uuid4().hex,
            )
        blocked_domains, blocked_dropped = normalize_domain_entries(
            body.blocked_domains, denylist=True, budget_bytes=None
        )
        search_metrics.policy_invalid_domain_entry += blocked_dropped
        # `/search` has no trust lists; the operator's do not apply to it.
        policy = resolve(
            state.operator_policy,
            RequestPolicyInputs(
                fail_closed=body.promptguard_fail_closed,
                threshold=body.promptguard_threshold,
                blocked_domains=blocked_domains,
                require_enforcement=body.require_enforcement,
            ),
            route="search",
        )
        # The policy 422 is raised inside the same `try` as the pipeline's
        # own, so one `except` records every `search_unavailable` from the
        # exception's typed `error` — there is no second, string-literal
        # recording path to drift from `ErrorCode`.
        if not effective_chain:
            raise PipelineError(
                error="search_unavailable",
                reason=POLICY_EXCLUDED_ALL_PROVIDERS,
                request_id=uuid.uuid4().hex,
            )
        response = await run_search_pipeline(
            body,
            providers=effective_chain,
            configured_chain=configured_chain,
            blocked_domains=blocked_domains,
            config=state.config,
            classifier=state.classifier,
            policy=policy,
            promptguard_settings=state.promptguard_settings,
            search_metrics=search_metrics,
            classification_semaphore=state.classification_semaphore,
            classification_wait_seconds=(
                state.retrieve_settings.promptguard_wait_seconds
            ),
            promptguard_latency_target_ms=search_targets.promptguard_latency_target_ms,
            first_token_target_ms=search_targets.first_token_target_ms,
        )
    except PipelineError as exc:
        search_metrics.record_error(exc.error)
        raise
    search_metrics.record_response(response)
    policy_metrics: PolicyMetrics = state.policy_metrics
    policy_metrics.record_ignored(policy.ignored)
    policy_metrics.record_served_flagged("search", response.flagged_results)
    return response.model_copy(
        update={
            "effective_promptguard_fail_closed": policy.fail_closed,
            "effective_promptguard_threshold": policy.threshold,
            "ignored_policy_inputs": list(policy.ignored),
            "enforcement": policy.enforcement,
        }
    )


@app.post(
    "/search",
    response_model=SearchResponse,
    responses={
        401: _AUTH_401_RESPONSE,
        422: {
            "model": Pipeline422ErrorResponse | HTTPValidationError,
            "description": _PIPELINE_422_DESCRIPTION,
        },
    },
)
async def search(request: Request, body: SearchRequest) -> SearchResponse:
    """Find and return provider-extracted content for a query, across sources.

    `/search` finds and returns provider-extracted content for a query
    across sources — snippets or chunks, per result `content_kind` — from
    the configured provider chain, every result sanitized, never cached;
    `/retrieve` fetches and sanitizes one caller-named URL through the full
    pipeline, cached by `sanitizer_revision`.

    Only `/search` honours `allow_paid_fallback`, `num_results` and `providers`
    and scans every result at trust tier `standard`; only `/retrieve` honours
    `cache_ttl_hours` and `extract_mode`, and accepts `trusted_domains` and
    `verified_domains` only to compare them with operator policy (they never
    grant trust).
    Shared by both routes: `blocked_domains`, `promptguard_threshold`,
    `promptguard_fail_closed` and `require_enforcement`. On both routes, an
    omitted or null threshold uses the validated `config.yaml` default
    (shipped as 0.85), then
    `promptguard_threshold_ceiling` bounds the requested or default value.
    """
    return await perform_search(request.app.state, body)
