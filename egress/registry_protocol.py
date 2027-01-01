"""The registry wire format, shared by the registry server and its client.

One module owns the message format, the MAC, the field rules, the closed token
tuples, the credential type and the key-file format, so the two sides cannot
drift. It imports only the standard library, and nothing from the server, the
session table, the config or any listener module. It logs nothing.

Line size. ``MAX_LINE_BYTES`` is 256 KiB, excluding the terminating newline.
``session_policy``'s count caps (64 origins per set, 256 session-denied hosts)
hold the largest *valid* snapshot to about 105 KB in canonical form, far below
``MAX_SNAPSHOT_BYTES`` (1 MiB). 256 KiB covers that plus the envelope (under 300
bytes) with more than twice the headroom, and bounds the pre-MAC decode and HMAC
cost of one hostile line to a quarter of what a 1 MiB cap allowed (25-39 ms per
1 MB line was measured on the event loop the data plane shares). The snapshot
travels as a JSON object, not an escaped string: escaping grew a valid snapshot
by 10-12% and broke the cap.
"""

from __future__ import annotations

import base64
import errno
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Literal, NoReturn, cast, get_args

MAX_LINE_BYTES: Final = 262144
"""Most content bytes in one registry line, excluding the newline."""

MIN_KEY_BYTES: Final = 32

RegistryReason = Literal[
    "bad_mac",
    "malformed",
    "oversize",
    "stale",
    "replay",
    "registry_busy",
    "registry_unavailable",
    "bad_snapshot",
    "bad_lease",
    "too_many_sessions",
    "unknown_session",
    "session_closed",
]
REGISTRY_REASONS: Final[tuple[str, ...]] = get_args(RegistryReason)
"""Reasons the server replies with."""

ClientReason = Literal[
    "registry_unreachable",
    "registry_timeout",
    "registry_bad_reply",
]
CLIENT_REASONS: Final[tuple[str, ...]] = get_args(ClientReason)
"""Reasons only the client raises; the server never sends them."""

KeyReason = Literal["key_unavailable", "key_invalid", "key_unsafe"]
KEY_REASONS: Final[tuple[str, ...]] = get_args(KeyReason)

REGISTRY_COUNTER_KEYS: Final[tuple[str, ...]] = ("ok", *REGISTRY_REASONS)

ProtocolReason = Literal["malformed", "key_unavailable", "key_invalid", "key_unsafe"]

OPS: Final[tuple[str, ...]] = ("register", "renew", "revoke")

_OP_FIELDS: Final[Mapping[str, frozenset[str]]] = {
    "register": frozenset({"op", "nonce", "ts", "lease", "snapshot"}),
    "renew": frozenset({"op", "nonce", "ts", "id", "lease"}),
    "revoke": frozenset({"op", "nonce", "ts", "id"}),
}

_HEX32: Final = re.compile(r"[0-9a-f]{32}")
_MAC: Final = re.compile(r"[0-9a-f]{64}")


class ProtocolError(ValueError):
    """A wire or key failure. Carries only a closed token, never input."""

    def __init__(self, reason: ProtocolReason) -> None:
        super().__init__(reason)
        self.reason: ProtocolReason = reason


@dataclass(frozen=True, slots=True)
class SessionCredential:
    """What a registered session presents to the proxy. The secret is redacted."""

    id: str
    secret: str
    expires_at: int

    def __repr__(self) -> str:
        return (
            f"SessionCredential(id={self.id!r}, secret='***', "
            f"expires_at={self.expires_at!r})"
        )

    __str__ = __repr__

    def proxy_authorization(self) -> str:
        """The ``Proxy-Authorization`` header value for this credential."""
        raw = f"{self.id}:{self.secret}".encode()
        return "Basic " + base64.b64encode(raw).decode("ascii")


def canonical(fields: Mapping[str, object]) -> bytes:
    """The deterministic bytes of *fields*, nested objects included."""
    return json.dumps(
        fields,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("ascii")


def snapshot_bytes(obj: Mapping[str, object]) -> bytes:
    """The snapshot object as the bytes ``session_policy.parse`` reads."""
    return canonical(obj)


def sign(key: bytes, fields: Mapping[str, object]) -> str:
    """HMAC-SHA256 hex over the canonical form of *fields* (without ``mac``)."""
    return hmac.new(key, canonical(fields), hashlib.sha256).hexdigest()


def verify(key: bytes, fields: Mapping[str, object], mac: object) -> bool:
    """True when *mac* is the valid MAC of *fields*; never raises on bad *mac*."""
    if not isinstance(mac, str) or _MAC.fullmatch(mac) is None:
        return False
    try:
        expected = sign(key, fields)
    except (TypeError, ValueError, RecursionError):
        return False
    return hmac.compare_digest(expected, mac)


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    document = dict(pairs)
    if len(document) != len(pairs):
        raise ProtocolError("malformed")
    return document


def _refuse_constant(_: str) -> NoReturn:
    raise ProtocolError("malformed")


def decode_line(line: bytes) -> dict[str, object]:
    """Strictly decode one line to a JSON object, or raise ``malformed``."""
    # Raised after the handlers: a decoder's exception holds the whole input,
    # and would be chained into any traceback.
    loaded: object = None
    failed = False
    try:
        loaded = json.loads(
            line.decode("utf-8"),
            object_pairs_hook=_unique_keys,
            parse_constant=_refuse_constant,
        )
    except (ProtocolError, ValueError, RecursionError, TypeError):
        failed = True
    if failed or not isinstance(loaded, dict):
        raise ProtocolError("malformed")
    return cast(dict[str, object], loaded)


def _is_hex32(value: object) -> bool:
    return isinstance(value, str) and _HEX32.fullmatch(value) is not None


def validate_fields(message: Mapping[str, object]) -> dict[str, object]:
    """Check the field types of a verified message, or raise ``malformed``.

    ``mac`` is expected to be present and is checked for shape; the MAC itself
    is ``verify``'s business and is called first.
    """
    op = message.get("op")
    if not isinstance(op, str) or op not in _OP_FIELDS:
        raise ProtocolError("malformed")
    if frozenset(message) != _OP_FIELDS[op] | {"mac"}:
        raise ProtocolError("malformed")
    mac = message["mac"]
    if not isinstance(mac, str) or _MAC.fullmatch(mac) is None:
        raise ProtocolError("malformed")
    if not _is_hex32(message["nonce"]):
        raise ProtocolError("malformed")
    ts = message["ts"]
    if type(ts) is not int or ts <= 0:
        raise ProtocolError("malformed")
    if "lease" in message and type(message["lease"]) is not int:
        raise ProtocolError("malformed")
    if "id" in message and not _is_hex32(message["id"]):
        raise ProtocolError("malformed")
    if "snapshot" in message and not isinstance(message["snapshot"], dict):
        raise ProtocolError("malformed")
    return dict(message)


# Group write plus every bit for other users.
_KEY_EXPOSED_BITS: Final = stat.S_IWGRP | stat.S_IRWXO


def parse_key(data: bytes) -> bytes:
    """The HMAC key in *data*: minus one trailing newline, at least 32 bytes."""
    key = data[:-1] if data.endswith(b"\n") else data
    if len(key) < MIN_KEY_BYTES:
        raise ProtocolError("key_invalid")
    return key


def generate_key() -> bytes:
    """The file contents a new key is written as: 64 hex characters, newline."""
    return secrets.token_hex(32).encode("ascii") + b"\n"


def key_from_file(path: str | os.PathLike[str]) -> bytes:
    """Load the key at *path*, refusing a link, a non-file or an exposed file.

    Exposed means any permission bit for other users, or group write. The key
    is shared by group (the shipped mode is 0440), so group read is allowed;
    0644 or 0444 would let every account on the host forge registrations.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as error:
        # ELOOP is a symlink: the file exists but is not one we will read.
        unsafe = error.errno == errno.ELOOP
        reason: ProtocolReason = "key_unsafe" if unsafe else "key_unavailable"
        raise ProtocolError(reason) from None
    data = b""
    unsafe_file = False
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_mode & _KEY_EXPOSED_BITS:
            unsafe_file = True
        else:
            data = _read_all(fd)
    except OSError:
        raise ProtocolError("key_unavailable") from None
    finally:
        os.close(fd)
    if unsafe_file:
        raise ProtocolError("key_unsafe")
    return parse_key(data)


def _read_all(fd: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = os.read(fd, 4096)
        if not chunk:
            return b"".join(chunks)
        total += len(chunk)
        if total > 1024 * 1024:
            raise ProtocolError("key_invalid")
        chunks.append(chunk)
