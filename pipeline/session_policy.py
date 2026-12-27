"""Origins and read/act origin sets, compared one way everywhere.

A session's read set and act set (act ⊆ read, fixed at creation) are built from
:class:`Origin` values, so the controller, the proxy (T4.3) and the browser
layer (T4.5) cannot disagree about whether two spellings are the same origin.

Not a ``_REVISION_SOURCES`` member (``pipeline/sanitizer_revision.py``): it
holds no sanitization behaviour, and no route imports it yet.

The parser is deliberately not ``urllib.parse.urlsplit``, which accepts an empty
``?``, ``#`` or ``:`` and port 0 and silently strips tabs. The grammar is
``scheme "://" host [":" port] ["/"]`` and nothing else.

Refusals carry a closed token and never the input: an origin string can hold a
credential in its userinfo, path or query.
"""

from __future__ import annotations

import ipaddress
import unicodedata
from dataclasses import dataclass
from typing import Final, Literal

from url_validator import HostRejection, canonicalize_host

MAX_ORIGINS_PER_SET: Final = 64

Scheme = Literal["http", "https"]

SessionPolicyReason = Literal[
    "control_character",
    "whitespace",
    "backslash",
    "percent",
    "malformed",
    "unsupported_scheme",
    "query",
    "fragment",
    "userinfo",
    "path",
    "invalid_host",
    "trailing_dot",
    "ipv4_mapped",
    "non_canonical_host",
    "empty_port",
    "invalid_port",
    "port_out_of_range",
    "empty_read_set",
    "act_not_in_read",
    "too_many_origins",
]
"""Closed, content-free vocabulary for every refusal this module makes."""

_DEFAULT_PORTS: Final[dict[Scheme, int]] = {"http": 80, "https": 443}
_MAX_PORT: Final = 65535
_ASCII_DIGITS: Final = frozenset("0123456789")


class SessionPolicyError(ValueError):
    """A refused origin or origin set. The message is the token and only that."""

    def __init__(self, reason: SessionPolicyReason) -> None:
        super().__init__(reason)
        self.reason: SessionPolicyReason = reason


def _scheme(text: str) -> Scheme:
    if text == "http":
        return "http"
    if text == "https":
        return "https"
    raise SessionPolicyError("unsupported_scheme")


def _ipv6_host(literal: str) -> str:
    """The stored form of an unbracketed IPv6 literal: compressed, bracketed."""
    # A zone id parses as an `IPv6Address`, so it is refused before the parse.
    if "%" in literal:
        raise SessionPolicyError("percent")
    try:
        address = ipaddress.IPv6Address(literal)
    except ValueError:
        address = None
    if address is None:
        raise SessionPolicyError("invalid_host")
    if address.ipv4_mapped is not None:
        raise SessionPolicyError("ipv4_mapped")
    return f"[{address.compressed}]"


def _named_host(host: str) -> str:
    """The canonical A-label (or dotted quad) of a host that is not bracketed."""
    if host.endswith("."):
        raise SessionPolicyError("trailing_dot")
    canonical = canonicalize_host(host)
    if isinstance(canonical, HostRejection) or canonical.kind == "ipv6":
        raise SessionPolicyError("invalid_host")
    # `canonicalize_host` strips a trailing dot that only appears after UTS-46
    # mapping (`example.com。`). Appending a letter shows whether one was there,
    # without a second UTS-46 call site here.
    probe = canonicalize_host(host + "a")
    if not isinstance(probe, HostRejection) and probe.host.endswith(".a"):
        raise SessionPolicyError("trailing_dot")
    return canonical.host


def _host(host: str) -> str:
    if host.startswith("["):
        if not host.endswith("]"):
            raise SessionPolicyError("invalid_host")
        return _ipv6_host(host[1:-1])
    if ":" in host:
        raise SessionPolicyError("invalid_host")
    return _named_host(host)


def _port(text: str) -> int:
    if not text:
        raise SessionPolicyError("empty_port")
    if not _ASCII_DIGITS.issuperset(text):
        raise SessionPolicyError("invalid_port")
    # Bounded before `int`, which raises its own error on a very long string.
    if len(text.lstrip("0")) > len(str(_MAX_PORT)):
        raise SessionPolicyError("port_out_of_range")
    return int(text)


def _split_authority(authority: str) -> tuple[str, str | None]:
    """Split ``host[:port]``; the port is ``None`` when there is no colon."""
    if authority.startswith("["):
        host, bracket, rest = authority.partition("]")
        if not bracket or (rest and not rest.startswith(":")):
            raise SessionPolicyError("invalid_host")
        return host + bracket, rest[1:] if rest else None
    host, colon, port = authority.partition(":")
    return host, port if colon else None


def _refuse_forbidden_characters(text: str) -> None:
    for char in text:
        if unicodedata.category(char) == "Cc":
            raise SessionPolicyError("control_character")
        if char.isspace():
            raise SessionPolicyError("whitespace")
        if char == "\\":
            raise SessionPolicyError("backslash")
        if char == "%":
            raise SessionPolicyError("percent")


@dataclass(frozen=True, slots=True)
class Origin:
    """A ``(scheme, host, port)`` triple in its one canonical form.

    ``host`` is the A-label for a name, the dotted quad for IPv4, and the
    bracketed compressed form for IPv6. The constructor refuses anything else,
    so equality and hashing are plain field comparison; :meth:`parse` is the
    way in from a string a person or caller wrote.
    """

    scheme: Scheme
    host: str
    port: int

    def __post_init__(self) -> None:
        _scheme(self.scheme)
        _refuse_forbidden_characters(self.host)
        if _host(self.host) != self.host:
            raise SessionPolicyError("non_canonical_host")
        if type(self.port) is not int:
            raise SessionPolicyError("invalid_port")
        if not 1 <= self.port <= _MAX_PORT:
            raise SessionPolicyError("port_out_of_range")

    @property
    def bare_host(self) -> str:
        """``host`` without IPv6 brackets: the form host lists are matched in."""
        return self.host.removeprefix("[").removesuffix("]")

    @classmethod
    def parse(cls, text: str) -> Origin:
        """Parse *text* strictly, raising :class:`SessionPolicyError`."""
        _refuse_forbidden_characters(text)
        raw_scheme, separator, rest = text.partition("://")
        if not separator:
            raise SessionPolicyError("malformed")
        scheme = _scheme(raw_scheme.lower())
        if "?" in rest:
            raise SessionPolicyError("query")
        if "#" in rest:
            raise SessionPolicyError("fragment")
        authority, slash, path = rest.partition("/")
        if "@" in authority:
            raise SessionPolicyError("userinfo")
        if slash and path:
            raise SessionPolicyError("path")
        host, port = _split_authority(authority)
        return cls(
            scheme=scheme,
            host=_host(host),
            port=_DEFAULT_PORTS[scheme] if port is None else _port(port),
        )


@dataclass(frozen=True, slots=True)
class OriginSets:
    """What a session may read and what it may act on. ``act`` ⊆ ``read``."""

    read: frozenset[Origin]
    act: frozenset[Origin]

    def __post_init__(self) -> None:
        # Copied so a caller's mutable set cannot change the policy afterwards.
        object.__setattr__(self, "read", frozenset(self.read))
        object.__setattr__(self, "act", frozenset(self.act))
        if not self.read:
            raise SessionPolicyError("empty_read_set")
        if max(len(self.read), len(self.act)) > MAX_ORIGINS_PER_SET:
            raise SessionPolicyError("too_many_origins")
        if self.act - self.read:
            raise SessionPolicyError("act_not_in_read")
