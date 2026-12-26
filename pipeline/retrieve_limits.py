"""Pinned resource limits for the ``/retrieve`` fetch route.

Modelled on ``pipeline/extraction_limits.py``, which does the same job for
``/extract``. The two blocks stay separate because the routes take untrusted
input from different places — ``/extract`` from an authenticated upload,
``/retrieve`` from whatever the fetched origin returns — and an operator
raising one ceiling is not asking to raise the other.

This module is deliberately *not* a ``_REVISION_SOURCES`` member
(``pipeline/sanitizer_revision.py``): it holds no sanitization behaviour, only
the bounds an operator configures, and those already reach the cache key
through ``cache_policy_fingerprint``'s inputs where they change what is
served.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, cast

from pipeline import fetch_transport as transport_module
from pipeline.config_bounds import bounded_bool, bounded_float, bounded_int
from pipeline.extraction_limits import max_extracted_characters
from pipeline.fetch_transport import CURL_CFFI_FLOOR, HTTPX, IMPERSONATE
from pipeline.stage5_url_audit import DEFAULT_MAX_CONTENT_BYTES

# The default is 64 chunks (owner ruling 2026-10-07, measured; closed in 1.4.0,
# ``contract/GOVERNANCE.md`` ruling (g)), so one large fetched page cannot hold
# the classification permit past the wait other requests are given. ``0`` is the
# explicit opt-out: "no pre-check, and no ``max_chunks`` passed to the
# classifier" — the behaviour that shipped before this key existed.
RETRIEVE_MAX_PROMPTGUARD_CHUNKS = 64
_MAX_RETRIEVE_PROMPTGUARD_CHUNKS = 1024

# Pinned at exactly one, the way ``extraction.extraction_concurrency`` is: a
# fetched PDF spawns the same worker ``/extract`` does under the same
# ``child_address_space_bytes`` rlimit, so N fetch slots would put N x 384 MiB
# of worker address space in a 1 GiB container. The constraint is worker
# address space, not fetched-body size.
FETCH_CONCURRENCY = 1

RETRIEVE_ADMISSION_QUEUE_DEPTH = 4
_MAX_RETRIEVE_ADMISSION_QUEUE_DEPTH = 16

# Three fetched bodies at the 10 MB fetch cap. Deliberately *not*
# ``admission_queue_depth x DEFAULT_MAX_CONTENT_BYTES``: at the shipped
# defaults the byte bound binds before the depth bound, so both bounds are
# exercisable rather than one being dead configuration.
MAX_QUEUED_FETCH_BYTES = 3 * DEFAULT_MAX_CONTENT_BYTES
_MIN_QUEUED_FETCH_BYTES = DEFAULT_MAX_CONTENT_BYTES
_MAX_QUEUED_FETCH_BYTES = 16 * DEFAULT_MAX_CONTENT_BYTES

# The fetched-body size above which an HTML page parses in the bounded worker
# instead of the request thread. Calibrated on two axes (docs/configuration.md,
# "HTML worker threshold"): the largest power-of-two KiB at which the worst
# pinned stage-1 shape parses in-thread in <= 2 s AND the parent's peak-RSS
# delta stays <= 25% of the 1536 MiB Compose default. The maximum is twice the
# default: raising the key weakens the bound, and `0` sends every body to the
# worker. Not a cache-fingerprint or revision input: the output is
# byte-identical either way.
RETRIEVE_HTML_WORKER_THRESHOLD_BYTES = 512 * 1024
_MAX_RETRIEVE_HTML_WORKER_THRESHOLD_BYTES = 2 * RETRIEVE_HTML_WORKER_THRESHOLD_BYTES

PROMPTGUARD_FAIL_CLOSED_FLOOR = False
PROMPTGUARD_THRESHOLD_CEILING = 1.0

# A float, not an int: ``sanitize_and_structure`` takes
# ``classification_wait_seconds: float | None`` and the tests that exercise the
# timeout need sub-second values inside the range.
# 90 s, not 30: measured on a native x86 server (docs/configuration.md, "Measured
# per-window cost"), the 86M holds the permit ~55-70 s for a 64-chunk page even at 8+
# CPUs, so a 30 s wait would time concurrent requests out into unavailable_allowed.
PROMPTGUARD_WAIT_SECONDS = 90.0
_MIN_PROMPTGUARD_WAIT_SECONDS = 0.05
_MAX_PROMPTGUARD_WAIT_SECONDS = 300.0


# The fetch transport (``retrieve.fetch_transport``). ``httpx`` ships as the
# default until the transport-rollout spec's real-curl smoke proves the
# impersonating transport against the built image; that spec flips this.
DEFAULT_FETCH_TRANSPORT = HTTPX
FETCH_TRANSPORTS: frozenset[str] = frozenset({HTTPX, IMPERSONATE})

# The environment override for ``retrieve.fetch_transport``, the
# ``FORAGE_EXTRACT_ROUTE_ENABLED`` pattern: exactly a transport name after
# stripping whitespace; empty or unset defers to ``config.yaml``, then to the
# default. Any other value refuses boot, never echoing the value.
FETCH_TRANSPORT_ENV_VAR = "FORAGE_FETCH_TRANSPORT"
FetchTransportSource = Literal["env", "config", "default"]

# ``curl_cffi.__version__`` must look like a version before it is parsed:
# ``fullmatch``, so a trailing newline fails too.
_CURL_CFFI_VERSION_SHAPE = re.compile(r"[0-9][0-9A-Za-z.+-]{0,31}")
_LEADING_DIGITS = re.compile(r"[0-9]+")


class RetrieveConfigurationError(ValueError):
    """Raised when ``/retrieve`` resource configuration exceeds safe bounds."""


class FetchTransportConfigurationError(RetrieveConfigurationError):
    """Raised when the selected fetch transport cannot load; boot refuses.

    There is no fallback to httpx: an operator who selected ``impersonate``
    must never be served by a different transport without knowing it.
    """


@dataclass(frozen=True, slots=True)
class FetchTransportState:
    """The one transport this process runs, where it was chosen, and the
    probed ``curl_cffi`` version (``None`` for httpx)."""

    transport: str
    source: FetchTransportSource
    version: str | None


@dataclass(frozen=True, slots=True)
class RetrieveSettings:
    """Validated limits for one fetched page.

    At most one fetched body is held, from fetch through stage 1; none while
    waiting on classification. The PDF branch spawns the bounded pypdf worker
    ``/extract`` uses, which is why ``fetch_concurrency`` is pinned at one. The
    HTML branch spawns the same kind of worker for a body above
    ``html_worker_threshold_bytes`` and parses smaller ones in the request
    thread; both run inside the one admission slot, so an HTML-only deployment
    is throttled to single flight by a bound sized for PDFs. That is accepted
    and stated here so a later reader does not re-derive it.
    """

    max_promptguard_chunks: int = RETRIEVE_MAX_PROMPTGUARD_CHUNKS
    fetch_concurrency: int = FETCH_CONCURRENCY
    admission_queue_depth: int = RETRIEVE_ADMISSION_QUEUE_DEPTH
    max_queued_fetch_bytes: int = MAX_QUEUED_FETCH_BYTES
    promptguard_fail_closed_floor: bool = PROMPTGUARD_FAIL_CLOSED_FLOOR
    promptguard_threshold_ceiling: float = PROMPTGUARD_THRESHOLD_CEILING
    promptguard_wait_seconds: float = PROMPTGUARD_WAIT_SECONDS
    html_worker_threshold_bytes: int = RETRIEVE_HTML_WORKER_THRESHOLD_BYTES
    fetch_transport: str = DEFAULT_FETCH_TRANSPORT
    fetch_transport_source: FetchTransportSource = "default"

    @property
    def max_extracted_characters(self) -> int | None:
        """Return the character ceiling, or ``None`` when there is no budget.

        Mirrors ``ExtractionSettings.max_extracted_characters`` so the
        pre-check call site reads the same way on both routes, except that this
        one is nullable: ``max_promptguard_chunks: 0`` means no pre-check at
        all rather than a ceiling of zero characters.
        """
        if self.max_promptguard_chunks == 0:
            return None
        return max_extracted_characters(self.max_promptguard_chunks)


def resolve_fetch_transport(
    config: Mapping[str, Any], environ: Mapping[str, str]
) -> tuple[str, FetchTransportSource]:
    """Resolve the fetch transport and say where the value came from.

    Precedence is ``FORAGE_FETCH_TRANSPORT``, then ``retrieve.fetch_transport``,
    then :data:`DEFAULT_FETCH_TRANSPORT`. The config key is validated even when
    the environment overrides it (``resolve_extract_route``'s rule), so a
    malformed file never boots on the strength of an override that may later
    be removed. Neither refusal echoes the offending value.
    """
    raw_retrieve_config = config.get("retrieve", {})
    if not isinstance(raw_retrieve_config, dict):
        raise RetrieveConfigurationError("retrieve must be a mapping")
    retrieve_config = cast(dict[str, Any], raw_retrieve_config)
    present = "fetch_transport" in retrieve_config
    configured: object = retrieve_config.get("fetch_transport", DEFAULT_FETCH_TRANSPORT)
    if not isinstance(configured, str) or configured not in FETCH_TRANSPORTS:
        raise RetrieveConfigurationError(
            "retrieve.fetch_transport must be 'httpx' or 'impersonate'"
        )
    raw = environ.get(FETCH_TRANSPORT_ENV_VAR, "").strip()
    if raw in FETCH_TRANSPORTS:
        return raw, "env"
    if raw:
        raise RetrieveConfigurationError(
            f"{FETCH_TRANSPORT_ENV_VAR} must be 'httpx' or 'impersonate'"
        )
    return configured, "config" if present else "default"


def _leading_version(version: str) -> tuple[int, ...]:
    """The leading integers of a dotted version: ``0.18.0b1`` is ``(0, 18, 0)``.

    Reads each dot-separated part's leading digits and stops at the first part
    that has a non-digit suffix or no digits, so a pre-release compares as its
    release. The shape is checked first by ``_CURL_CFFI_VERSION_SHAPE``.
    """
    parts: list[int] = []
    for part in version.split("."):
        match = _LEADING_DIGITS.match(part)
        if match is None:
            break
        parts.append(int(match.group()))
        if match.end() != len(part):
            break
    return tuple(parts)


def _at_least(got: tuple[int, ...], floor: tuple[int, ...]) -> bool:
    width = max(len(got), len(floor))
    return got + (0,) * (width - len(got)) >= floor + (0,) * (width - len(floor))


async def probe_fetch_transport(transport: str) -> str | None:
    """Prove the selected transport loads; return the curl_cffi version.

    For ``httpx`` there is nothing to prove and the result is ``None``. For
    ``impersonate``: the real ``import curl_cffi`` (which loads the native
    library, where package metadata alone would not), a shape check and a
    floor check on ``curl_cffi.__version__``, then a session built through
    ``fetch_transport.new_curl_session`` (looked up at call time, so the
    suite's guard applies) and closed, with no request made.

    Limitation: constructing a session with an unknown profile succeeds and
    fails only at the first request, so this cannot prove the ``chrome`` alias
    exists. The transport-rollout spec's in-image smoke proves it.

    Every failure raises :class:`FetchTransportConfigurationError` with a fixed
    message and no cause attached, so no library text or value reaches a log.
    """
    if transport != IMPERSONATE:
        return None
    try:
        import curl_cffi

        # Read from the imported module, not package metadata: the import is
        # what proves the native library loads.
        version: object = getattr(curl_cffi, "__version__", None)
    except Exception:
        raise FetchTransportConfigurationError(
            "fetch_transport impersonate: curl_cffi failed to load"
        ) from None
    if not isinstance(version, str) or not _CURL_CFFI_VERSION_SHAPE.fullmatch(version):
        raise FetchTransportConfigurationError(
            "fetch_transport impersonate: curl_cffi version unreadable"
        )
    if not _at_least(_leading_version(version), CURL_CFFI_FLOOR):
        raise FetchTransportConfigurationError(
            "fetch_transport impersonate: curl_cffi is below the version floor"
        )
    try:
        session = transport_module.new_curl_session(impersonate="chrome")
        await session.close()
    except Exception:
        raise FetchTransportConfigurationError(
            "fetch_transport impersonate: curl_cffi session construction failed"
        ) from None
    return version


def retrieve_settings_from_config(
    config: dict[str, Any],
    *,
    fetch_transport: tuple[str, FetchTransportSource] | None = None,
) -> RetrieveSettings:
    """Build bounded ``/retrieve`` settings from the sidecar configuration.

    Reads the ``retrieve:`` block and the three top-level PromptGuard policy
    keys, because this function owns the boot-validated fetch-route policy: an
    out-of-range value refuses boot here rather than surfacing as a strange
    refusal on the first request.

    ``fetch_transport`` is the lifespan's :func:`resolve_fetch_transport`
    result. Omitted (the module-level fallback), the config key is validated
    and the environment is not read.
    """
    raw_retrieve_config = config.get("retrieve", {})
    if not isinstance(raw_retrieve_config, dict):
        raise RetrieveConfigurationError("retrieve must be a mapping")
    retrieve_config = cast(dict[str, Any], raw_retrieve_config)
    transport, transport_source = (
        fetch_transport
        if fetch_transport is not None
        else resolve_fetch_transport(config, {})
    )

    return RetrieveSettings(
        max_promptguard_chunks=bounded_int(
            retrieve_config,
            "max_promptguard_chunks",
            RETRIEVE_MAX_PROMPTGUARD_CHUNKS,
            minimum=0,
            maximum=_MAX_RETRIEVE_PROMPTGUARD_CHUNKS,
            error=RetrieveConfigurationError,
        ),
        fetch_concurrency=bounded_int(
            retrieve_config,
            "fetch_concurrency",
            FETCH_CONCURRENCY,
            minimum=1,
            maximum=FETCH_CONCURRENCY,
            error=RetrieveConfigurationError,
        ),
        admission_queue_depth=bounded_int(
            retrieve_config,
            "admission_queue_depth",
            RETRIEVE_ADMISSION_QUEUE_DEPTH,
            minimum=0,
            maximum=_MAX_RETRIEVE_ADMISSION_QUEUE_DEPTH,
            error=RetrieveConfigurationError,
        ),
        max_queued_fetch_bytes=bounded_int(
            retrieve_config,
            "max_queued_fetch_bytes",
            MAX_QUEUED_FETCH_BYTES,
            minimum=_MIN_QUEUED_FETCH_BYTES,
            maximum=_MAX_QUEUED_FETCH_BYTES,
            error=RetrieveConfigurationError,
        ),
        promptguard_fail_closed_floor=bounded_bool(
            config,
            "promptguard_fail_closed_floor",
            PROMPTGUARD_FAIL_CLOSED_FLOOR,
            error=RetrieveConfigurationError,
        ),
        promptguard_threshold_ceiling=bounded_float(
            config,
            "promptguard_threshold_ceiling",
            PROMPTGUARD_THRESHOLD_CEILING,
            minimum=0.0,
            maximum=1.0,
            error=RetrieveConfigurationError,
        ),
        promptguard_wait_seconds=bounded_float(
            config,
            "promptguard_wait_seconds",
            PROMPTGUARD_WAIT_SECONDS,
            minimum=_MIN_PROMPTGUARD_WAIT_SECONDS,
            maximum=_MAX_PROMPTGUARD_WAIT_SECONDS,
            error=RetrieveConfigurationError,
        ),
        html_worker_threshold_bytes=bounded_int(
            retrieve_config,
            "html_worker_threshold_bytes",
            RETRIEVE_HTML_WORKER_THRESHOLD_BYTES,
            minimum=0,
            maximum=_MAX_RETRIEVE_HTML_WORKER_THRESHOLD_BYTES,
            error=RetrieveConfigurationError,
        ),
        fetch_transport=transport,
        fetch_transport_source=transport_source,
    )
