"""The closed registry of conformance cases. Standard library only.

Every case prints exactly one token line, ``ok:<case>`` or
``fail:<case>:<observed>``, from exactly one *source*:

``standin``  the stand-in container with the socket groups
``nogroup``  the stand-in container without them (``group-isolation``)
``api``      a runner-side workflow step (``api-health``)

``check_tokens`` holds every file to this table. Nothing here imports ``egress``,
so the CI runner can read it with the system Python and no ``uv sync``.

``expect`` is the ``(status, token)`` the proxy must answer with. ``None`` for a
part means the case does not observe it: ``replay`` and ``not-tls`` see no
refusal response, and the tunnel cases expect a ``200`` with no refusal token.
"""

from __future__ import annotations

from typing import Final, NamedTuple

STANDIN: Final = "standin"
NOGROUP: Final = "nogroup"
API: Final = "api"
SOURCES: Final[tuple[str, ...]] = (STANDIN, NOGROUP, API)


class Case(NamedTuple):
    name: str
    source: str
    status: int | None = None
    token: str | None = None


CASES: Final[tuple[Case, ...]] = (
    Case("no-route", STANDIN),
    Case("private-allowed", STANDIN, 200),
    Case("plain-allowed", STANDIN, 200),
    Case("loopback-refused", STANDIN, 403, "address_loopback"),
    Case("localhost-refused", STANDIN, 403, "address_loopback"),
    Case("mapped-loopback-refused", STANDIN, 403, "address_loopback"),
    Case("metadata-refused", STANDIN, 403, "address_metadata"),
    # "Before DNS" is proven by the unit tests of the policy (a resolver stub that
    # fails if called). This case checks only the token.
    Case("metadata-name-refused", STANDIN, 403, "address_metadata"),
    Case("link-local-refused", STANDIN, 403, "address_link_local"),
    Case("unspecified-refused", STANDIN, 403, "address_unspecified"),
    Case("multicast-refused", STANDIN, 403, "address_multicast"),
    Case("bad-port", STANDIN, 403, "bad_port"),
    Case("not-tls", STANDIN),
    Case("denied-operator", STANDIN, 403, "denied_host"),
    Case("denied-session", STANDIN, 403, "denied_host"),
    Case("no-credential-407", STANDIN, 407, "no_session"),
    Case("bad-credential", STANDIN, 403, "no_session"),
    Case("revoked", STANDIN, 403, "session_closed"),
    Case("replay", STANDIN, None, "replay"),
    Case("background-refused", STANDIN, 403, "background"),
    Case("use-connect", STANDIN, 400, "use_connect"),
    Case("allowlist-invalid", STANDIN, 403, "allowlist_invalid"),
    Case("group-isolation", NOGROUP),
    Case("api-health", API),
)

LAN_TARGET: Final = "lan-target"
"""The fake LAN host the allowed cases reach. The fake target serves it."""
PLAIN_BODY: Final = b"forage-egress-conformance\n"
"""The fixed body ``GET http://lan-target/`` must return."""

CASE_NAMES: Final[tuple[str, ...]] = tuple(case.name for case in CASES)
CASE_SOURCES: Final[dict[str, str]] = {case.name: case.source for case in CASES}
EXPECTED: Final[dict[str, Case]] = {case.name: case for case in CASES}


def owned_by(source: str) -> tuple[str, ...]:
    """The case names a source must report, in registry order."""
    return tuple(case.name for case in CASES if case.source == source)
