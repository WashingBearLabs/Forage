"""The one pure place a request is resolved against operator policy.

Precedence is operator, then request, then session: the operator sets policy
and a caller may only *narrow* it. :func:`resolve` is pure — no I/O, no
globals, no FastAPI — so the rules are testable by calling it with values and
the routes (wired in later stories) cannot each re-derive them.

Not a ``_REVISION_SOURCES`` member (``pipeline/sanitizer_revision.py``): it
holds no sanitization behaviour, only the precedence of operator settings over
caller input. The resolved values already reach the cache key through
``cache_policy_fingerprint``'s inputs.

Entries in every list are *canonical* strings, already normalised by
``url_validator.normalize_domain_entries``; the handler owns normalisation and
the byte budget, this module only compares and merges.

The ``ignored`` tokens are a closed vocabulary, emitted deduplicated in the
fixed order of :data:`IGNORED_TOKENS`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Final, Literal

from url_validator import hostname_matches

IGNORED_FAIL_CLOSED_FLOOR: Final = "fail_closed_floor"
IGNORED_THRESHOLD_CEILING: Final = "threshold_ceiling"
IGNORED_TRUSTED_NOT_GRANTED: Final = "trusted_not_granted"
IGNORED_VERIFIED_NOT_GRANTED: Final = "verified_not_granted"

Route = Literal["retrieve", "search", "extract"]
Enforcement = Literal["enforce", "signals_only"]

ROUTES: Final[tuple[Route, ...]] = ("retrieve", "search", "extract")
ENFORCEMENT_MODES: Final[tuple[Enforcement, ...]] = ("enforce", "signals_only")


def _all_enforce() -> Mapping[Route, Enforcement]:
    return MappingProxyType(dict.fromkeys(ROUTES, "enforce"))


# The documented, fixed emission order of ``EffectivePolicy.ignored``.
IGNORED_TOKENS: Final[tuple[str, ...]] = (
    IGNORED_FAIL_CLOSED_FLOOR,
    IGNORED_THRESHOLD_CEILING,
    IGNORED_TRUSTED_NOT_GRANTED,
    IGNORED_VERIFIED_NOT_GRANTED,
)


@dataclass(frozen=True, slots=True)
class OperatorPolicy:
    """What the operator configured, resolved once at boot.

    ``threshold_ceiling`` is the explicit ``promptguard_threshold_ceiling`` or,
    when absent, the resolved ``threshold``.
    """

    trusted_domains: tuple[str, ...] = ()
    verified_domains: tuple[str, ...] = ()
    fail_closed_floor: bool = False
    threshold: float = 0.85
    threshold_ceiling: float = 1.0
    seed_blocklist: tuple[str, ...] = ()
    # Operator-only: a route absent from the mapping is ``enforce``.
    route_enforcement: Mapping[Route, Enforcement] = field(default_factory=_all_enforce)


@dataclass(frozen=True, slots=True)
class RequestPolicyInputs:
    """The policy-bearing values a caller sent; ``None`` / empty means absent.

    ``/extract`` sends none of them, so the default instance is its input.
    """

    fail_closed: bool | None = None
    threshold: float | None = None
    trusted_domains: Sequence[str] = ()
    verified_domains: Sequence[str] = ()
    blocked_domains: Sequence[str] = ()
    # Can only tighten: ``True`` forces ``enforce``; ``False`` changes nothing.
    require_enforcement: bool = False


@dataclass(frozen=True, slots=True)
class EffectivePolicy:
    """The policy a request runs under."""

    fail_closed: bool
    threshold: float
    trusted_domains: tuple[str, ...]
    verified_domains: tuple[str, ...]
    blocked_domains: tuple[str, ...]
    ignored: tuple[str, ...] = ()
    enforcement: Enforcement = "enforce"


def _granted(entry: str, operator_entries: Sequence[str]) -> bool:
    """True when some operator entry covers everything ``entry`` covers.

    Directional: an operator ``.example.com`` grants a caller ``a.example.com``
    or ``.a.example.com``, but an operator ``example.com`` (exact) never grants
    a caller wildcard ``.example.com``, which is wider.
    """
    name = entry.removeprefix(".")
    caller_wildcard = entry.startswith(".")
    for operator_entry in operator_entries:
        operator_wildcard = operator_entry.startswith(".")
        if caller_wildcard and not operator_wildcard:
            continue
        if hostname_matches(name, operator_entry, allow_suffix=operator_wildcard):
            return True
    return False


def resolve(
    operator: OperatorPolicy,
    inputs: RequestPolicyInputs,
    *,
    route: Route,
) -> EffectivePolicy:
    """Resolve one request against the operator's policy; never loosen it.

    ``enforcement`` is ``signals_only`` only when the operator set it for
    ``route`` and the request did not set ``require_enforcement``.
    """
    ignored: set[str] = set()

    requested_fail_closed = True if inputs.fail_closed is None else inputs.fail_closed
    fail_closed = requested_fail_closed or operator.fail_closed_floor
    if not requested_fail_closed and operator.fail_closed_floor:
        ignored.add(IGNORED_FAIL_CLOSED_FLOOR)

    requested_threshold = (
        operator.threshold if inputs.threshold is None else inputs.threshold
    )
    threshold = min(requested_threshold, operator.threshold_ceiling)
    if requested_threshold > operator.threshold_ceiling:
        ignored.add(IGNORED_THRESHOLD_CEILING)

    if any(not _granted(e, operator.trusted_domains) for e in inputs.trusted_domains):
        ignored.add(IGNORED_TRUSTED_NOT_GRANTED)
    if any(not _granted(e, operator.verified_domains) for e in inputs.verified_domains):
        ignored.add(IGNORED_VERIFIED_NOT_GRANTED)

    enforcement: Enforcement = (
        "signals_only"
        if operator.route_enforcement.get(route, "enforce") == "signals_only"
        and not inputs.require_enforcement
        else "enforce"
    )

    return EffectivePolicy(
        fail_closed=fail_closed,
        threshold=threshold,
        trusted_domains=operator.trusted_domains,
        verified_domains=operator.verified_domains,
        blocked_domains=tuple(
            dict.fromkeys([*operator.seed_blocklist, *inputs.blocked_domains])
        ),
        ignored=tuple(token for token in IGNORED_TOKENS if token in ignored),
        enforcement=enforcement,
    )
