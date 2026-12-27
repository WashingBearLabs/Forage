"""Origin sets and the per-session policy snapshot, compared one way everywhere.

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

:class:`SessionPolicy` is what a session carries to the controller and the proxy.
:func:`derive` builds it from the resolved policy by narrowing only,
:func:`is_within` checks it against a live policy, and :func:`serialise` /
:func:`parse` are its wire form. It is an internal interface, not part of
``contract/openapi.yaml``. It has no enforcement mode (a browser session is not a
content route), no trust tier (sessions are untrusted) and no credentials, tokens
or session handles.

The serialised form is ASCII JSON with sorted keys and no whitespace::

    {"denied_hosts": [host, ...],
     "fail_closed": bool,
     "ignored": [token, ...],
     "origin_sets": {"act": [origin, ...], "read": [origin, ...]},
     "schema_version": 1,
     "threshold": number}

where ``origin`` is ``{"host": str, "port": int, "scheme": str}`` in the
canonical form :class:`Origin` stores, and host and origin arrays are sorted.
"""

from __future__ import annotations

import ipaddress
import json
import unicodedata
from collections.abc import Collection
from dataclasses import dataclass
from typing import Final, Literal, NoReturn, cast

from pipeline.policy_core import EffectivePolicy
from url_validator import (
    HostRejection,
    canonicalize_host,
    hostname_matches,
    is_blocklisted_hostname,
    normalize_domain_entries,
    private_address_class,
)

MAX_ORIGINS_PER_SET: Final = 64
MAX_SESSION_DENIED: Final = 256
"""Most extra denied hosts one session may add, counted before deduplication."""
MAX_SNAPSHOT_BYTES: Final = 1024 * 1024
"""Largest serialised snapshot. A fixed cap: the seed blocklist has no byte budget."""
SCHEMA_VERSION: Final = 1

IGNORED_THRESHOLD_NOT_LOWERED: Final = "threshold_not_lowered"
IGNORED_SESSION_TOKENS: Final[tuple[str, ...]] = (IGNORED_THRESHOLD_NOT_LOWERED,)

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
    "too_many_denied_hosts",
    "invalid_denied_host",
    "denied_origin",
    "private_origin",
    "invalid_threshold",
    "invalid_fail_closed",
    "invalid_ignored",
    "snapshot_oversize",
    "invalid_encoding",
    "invalid_json",
    "duplicate_key",
    "non_finite_number",
    "invalid_shape",
    "missing_key",
    "unknown_key",
    "missing_schema_version",
    "invalid_schema_version",
    "unknown_schema_version",
]
"""Closed, content-free vocabulary for every refusal this module makes."""

_DEFAULT_PORTS: Final[dict[Scheme, int]] = {"http": 80, "https": 443}
_MAX_PORT: Final = 65535
_ASCII_DIGITS: Final = frozenset("0123456789")


class SessionPolicyError(ValueError):
    """A refused origin, set or snapshot. The message is the token and only that."""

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


def _threshold(value: object) -> float:
    """*value* if it is a finite, non-negative number; never a boolean."""
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not 0 <= value < float("inf")
    ):
        raise SessionPolicyError("invalid_threshold")
    return value


def _denylist(entries: Collection[str]) -> list[str] | None:
    """*entries* in denylist form, or ``None`` if any of them has none."""
    normalized, dropped = normalize_domain_entries(
        list(entries), denylist=True, budget_bytes=None
    )
    # A dropped entry would be a host silently no longer denied.
    if dropped or not all(entry.isascii() for entry in normalized):
        return None
    return normalized


def _is_private(host: str) -> bool:
    """Whether *host* is private by its spelling alone; no DNS is consulted."""
    if is_blocklisted_hostname(host):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return private_address_class(address) is not None


@dataclass(frozen=True, slots=True)
class SessionNarrowing:
    """What a session asks for on top of the resolved policy. It can only tighten."""

    denied_hosts: tuple[str, ...] = ()
    threshold: float | None = None
    # ``False`` is not expressible: a session cannot turn fail-closed off.
    fail_closed: Literal[True] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "denied_hosts", tuple(self.denied_hosts))
        if len(self.denied_hosts) > MAX_SESSION_DENIED:
            raise SessionPolicyError("too_many_denied_hosts")
        if self.threshold is not None:
            _threshold(self.threshold)
        if self.fail_closed is not None and self.fail_closed is not True:
            raise SessionPolicyError("invalid_fail_closed")


@dataclass(frozen=True, slots=True)
class SessionPolicy:
    """The policy one session runs under, valid by construction.

    Every origin is outside ``denied_hosts`` and is not private, reserved or
    localhost by its spelling. A name that only *resolves* to a private address
    is refused by the proxy at connect time.
    """

    schema_version: int
    origin_sets: OriginSets
    denied_hosts: frozenset[str]
    fail_closed: bool
    threshold: float
    ignored: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if type(self.schema_version) is not int:
            raise SessionPolicyError("invalid_schema_version")
        if self.schema_version != SCHEMA_VERSION:
            raise SessionPolicyError("unknown_schema_version")
        if type(self.fail_closed) is not bool:
            raise SessionPolicyError("invalid_fail_closed")
        threshold = _threshold(self.threshold)
        if threshold > 1:
            raise SessionPolicyError("invalid_threshold")
        # Adding 0.0 folds -0.0, so equal snapshots serialise to equal bytes.
        object.__setattr__(self, "threshold", float(threshold) + 0.0)
        object.__setattr__(self, "ignored", tuple(self.ignored))
        if len(set(self.ignored)) != len(self.ignored) or any(
            token not in IGNORED_SESSION_TOKENS for token in self.ignored
        ):
            raise SessionPolicyError("invalid_ignored")
        denied = frozenset(self.denied_hosts)
        if any(type(entry) is not str for entry in denied):
            raise SessionPolicyError("invalid_denied_host")
        object.__setattr__(self, "denied_hosts", denied)
        # Before the per-entry work below, which grows with the list.
        if len(serialise(self)) > MAX_SNAPSHOT_BYTES:
            raise SessionPolicyError("snapshot_oversize")
        normalized = _denylist(denied)
        if normalized is None or frozenset(normalized) != denied:
            raise SessionPolicyError("invalid_denied_host")
        # ``act`` is within ``read``, so ``read`` is every origin.
        for origin in self.origin_sets.read:
            host = origin.bare_host
            if _is_private(host):
                raise SessionPolicyError("private_origin")
            if any(
                hostname_matches(host, entry, allow_suffix=True) for entry in denied
            ):
                raise SessionPolicyError("denied_origin")


def derive(
    effective: EffectivePolicy, sets: OriginSets, narrowing: SessionNarrowing
) -> SessionPolicy:
    """The snapshot for a session: *effective*, tightened by *narrowing*."""
    denied = _denylist([*effective.blocked_domains, *narrowing.denied_hosts])
    if denied is None:
        raise SessionPolicyError("invalid_denied_host")
    threshold = effective.threshold
    ignored: tuple[str, ...] = ()
    if narrowing.threshold is not None:
        if narrowing.threshold > effective.threshold:
            ignored = (IGNORED_THRESHOLD_NOT_LOWERED,)
        else:
            threshold = narrowing.threshold
    return SessionPolicy(
        schema_version=SCHEMA_VERSION,
        origin_sets=sets,
        denied_hosts=frozenset(denied),
        fail_closed=effective.fail_closed or narrowing.fail_closed is True,
        threshold=threshold,
        ignored=ignored,
    )


def is_within(snapshot: SessionPolicy, effective: EffectivePolicy) -> bool:
    """Whether *snapshot* is at least as strict as *effective*.

    :func:`parse` cannot know the operator's policy, so whoever accepts a
    snapshot calls this against the live one.
    """
    required = _denylist(effective.blocked_domains)
    return (
        required is not None
        and snapshot.threshold <= effective.threshold
        and snapshot.fail_closed >= effective.fail_closed
        and snapshot.denied_hosts.issuperset(required)
    )


def _origin_documents(origins: frozenset[Origin]) -> list[dict[str, str | int]]:
    ordered = sorted(origins, key=lambda o: (o.scheme, o.host, o.port))
    return [{"scheme": o.scheme, "host": o.host, "port": o.port} for o in ordered]


def serialise(snapshot: SessionPolicy) -> bytes:
    """The deterministic wire form of *snapshot* (see the module docstring)."""
    document: dict[str, object] = {
        "schema_version": snapshot.schema_version,
        "origin_sets": {
            "read": _origin_documents(snapshot.origin_sets.read),
            "act": _origin_documents(snapshot.origin_sets.act),
        },
        "denied_hosts": sorted(snapshot.denied_hosts),
        "fail_closed": snapshot.fail_closed,
        "threshold": snapshot.threshold,
        "ignored": list(snapshot.ignored),
    }
    text = json.dumps(document, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return text.encode("ascii")


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    document = dict(pairs)
    if len(document) != len(pairs):
        raise SessionPolicyError("duplicate_key")
    return document


def _refuse_constant(_: str) -> NoReturn:
    raise SessionPolicyError("non_finite_number")


def _load(data: bytes) -> object:
    """Decode and load *data* strictly."""
    reason: SessionPolicyReason
    # Raised after the handlers: a decoder's exception holds the whole input,
    # and would be chained into any traceback.
    try:
        return json.loads(
            data.decode("utf-8"),
            object_pairs_hook=_unique_keys,
            parse_constant=_refuse_constant,
        )
    except SessionPolicyError as error:
        reason = error.reason
    except UnicodeDecodeError:
        reason = "invalid_encoding"
    except (ValueError, RecursionError):
        reason = "invalid_json"
    raise SessionPolicyError(reason)


def _object(value: object, keys: frozenset[str]) -> dict[str, object]:
    """*value* as a JSON object holding exactly *keys*."""
    if not isinstance(value, dict):
        raise SessionPolicyError("invalid_shape")
    document = cast(dict[str, object], value)
    if document.keys() - keys:
        raise SessionPolicyError("unknown_key")
    if keys - document.keys():
        raise SessionPolicyError("missing_key")
    return document


def _array(value: object) -> list[object]:
    if not isinstance(value, list):
        raise SessionPolicyError("invalid_shape")
    return cast(list[object], value)


def _strings(value: object) -> list[str]:
    """*value* as a JSON array of distinct strings."""
    items = _array(value)
    if not all(isinstance(item, str) for item in items):
        raise SessionPolicyError("invalid_shape")
    strings = cast(list[str], items)
    if len(set(strings)) != len(strings):
        raise SessionPolicyError("invalid_shape")
    return strings


def _parsed_origin(value: object) -> Origin:
    document = _object(value, _ORIGIN_KEYS)
    scheme, host, port = document["scheme"], document["host"], document["port"]
    if not isinstance(scheme, str) or not isinstance(host, str):
        raise SessionPolicyError("invalid_shape")
    if type(port) is not int:
        raise SessionPolicyError("invalid_port")
    # The constructor, not `Origin.parse`: it refuses a second spelling.
    return Origin(_scheme(scheme), host, port)


def _parsed_origins(value: object) -> frozenset[Origin]:
    items = _array(value)
    origins = frozenset(_parsed_origin(item) for item in items)
    if len(origins) != len(items):
        raise SessionPolicyError("invalid_shape")
    return origins


_SNAPSHOT_KEYS: Final = frozenset(
    {
        "schema_version",
        "origin_sets",
        "denied_hosts",
        "fail_closed",
        "threshold",
        "ignored",
    }
)
_ORIGIN_SET_KEYS: Final = frozenset({"read", "act"})
_ORIGIN_KEYS: Final = frozenset({"scheme", "host", "port"})


def parse(data: bytes) -> SessionPolicy:
    """Read a serialised snapshot, raising :class:`SessionPolicyError`."""
    if len(data) > MAX_SNAPSHOT_BYTES:
        raise SessionPolicyError("snapshot_oversize")
    loaded = _load(data)
    if not isinstance(loaded, dict):
        raise SessionPolicyError("invalid_shape")
    # The version first: a newer schema is never partially read.
    versioned = cast(dict[str, object], loaded)
    if "schema_version" not in versioned:
        raise SessionPolicyError("missing_schema_version")
    version = versioned["schema_version"]
    if type(version) is not int:
        raise SessionPolicyError("invalid_schema_version")
    if version != SCHEMA_VERSION:
        raise SessionPolicyError("unknown_schema_version")
    document = _object(versioned, _SNAPSHOT_KEYS)
    sets = _object(document["origin_sets"], _ORIGIN_SET_KEYS)
    fail_closed = document["fail_closed"]
    if not isinstance(fail_closed, bool):
        raise SessionPolicyError("invalid_fail_closed")
    return SessionPolicy(
        schema_version=version,
        origin_sets=OriginSets(
            read=_parsed_origins(sets["read"]), act=_parsed_origins(sets["act"])
        ),
        denied_hosts=frozenset(_strings(document["denied_hosts"])),
        fail_closed=fail_closed,
        threshold=_threshold(document["threshold"]),
        ignored=tuple(_strings(document["ignored"])),
    )
