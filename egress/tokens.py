"""The closed vocabulary of the egress proxy: every token, and where it is seen.

This is the single registry. Later specs extend it in place: add the token to
``RefusalToken`` and ``_LISTENER_TOKENS`` (or ``_BOOT_ONLY_TOKENS``), then give
it a row in ``TOKEN_DELIVERY`` and, if a client can see it, ``TOKEN_STATUSES``.
The counters in ``egress/metrics.py`` derive their keys from here.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final, Literal, get_args

from egress.config import PROXY_CONFIG_TOKENS
from egress.types import REFUSE_REASONS, RefuseReason

# The listener's own refusal tokens. Spec 1's decision tokens are not repeated.
ListenerToken = Literal[
    "bad_request",
    "use_connect",
    "request_too_large",
    "header_timeout",
    "busy",
    "background",
    "no_session",
    "session_closed",
    "session_busy",
    "connect_timeout",
    "connect_failed",
    "not_tls",
    "byte_cap",
    "idle_timeout",
    "lifetime_exceeded",
    "slow_reader",
]
RefusalToken = RefuseReason | ListenerToken

LISTENER_TOKENS: Final[tuple[str, ...]] = get_args(ListenerToken)
REFUSAL_TOKENS: Final[tuple[str, ...]] = (
    *sorted(REFUSE_REASONS),
    *LISTENER_TOKENS,
)

OUTCOME_KEYS: Final[tuple[str, ...]] = ("client_gone", "upstream_gone")

# The four listener config tokens are in PROXY_CONFIG_TOKENS already (US-002).
BOOT_TOKENS: Final[tuple[str, ...]] = (
    "socket_path_occupied",
    *PROXY_CONFIG_TOKENS,
)

Delivery = Literal["pre_response", "post_response", "outcome", "boot"]

_PRE: Final[frozenset[Delivery]] = frozenset({"pre_response"})
_POST: Final[frozenset[Delivery]] = frozenset({"post_response"})
_BOTH: Final[frozenset[Delivery]] = frozenset({"pre_response", "post_response"})
_OUTCOME: Final[frozenset[Delivery]] = frozenset({"outcome"})
_BOOT: Final[frozenset[Delivery]] = frozenset({"boot"})

# Tokens seen after the status line has gone, or only after it.
_POST_ONLY: Final[tuple[str, ...]] = (
    "not_tls",
    "byte_cap",
    "idle_timeout",
    "lifetime_exceeded",
    "slow_reader",
)
_BOTH_DELIVERIES: Final[tuple[str, ...]] = (
    "bad_request",
    "internal_error",
    "session_closed",
)


def _delivery() -> dict[str, frozenset[Delivery]]:
    table: dict[str, frozenset[Delivery]] = {}
    for token in REFUSAL_TOKENS:
        if token in _BOTH_DELIVERIES:
            table[token] = _BOTH
        elif token in _POST_ONLY:
            table[token] = _POST
        else:
            table[token] = _PRE
    for key in OUTCOME_KEYS:
        table[key] = _OUTCOME
    for token in BOOT_TOKENS:
        table[token] = table.get(token, frozenset()) | _BOOT
    return table


TOKEN_DELIVERY: Final[Mapping[str, frozenset[Delivery]]] = _delivery()

_STATUS_OVERRIDES: Final[dict[str, frozenset[int]]] = {
    "bad_request": frozenset({400}),
    "use_connect": frozenset({400}),
    "request_too_large": frozenset({414, 431}),
    "header_timeout": frozenset({408}),
    "busy": frozenset({503}),
    "background": frozenset({403}),
    "no_session": frozenset({403, 407}),
    "session_closed": frozenset({403}),
    "session_busy": frozenset({503}),
    "connect_timeout": frozenset({504}),
    "connect_failed": frozenset({502}),
    "dns_timeout": frozenset({504}),
    "internal_error": frozenset({500}),
}


def _statuses() -> dict[str, frozenset[int]]:
    table: dict[str, frozenset[int]] = {}
    for token, delivery in TOKEN_DELIVERY.items():
        if "pre_response" in delivery:
            table[token] = _STATUS_OVERRIDES.get(token, frozenset({403}))
    return table


TOKEN_STATUSES: Final[Mapping[str, frozenset[int]]] = _statuses()
