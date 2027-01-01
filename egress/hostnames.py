"""Host canonicalisation for the egress proxy.

``url_validator.canonicalize_host`` rejects ``_``, but Docker DNS resolves
compose service names such as ``my_db``, so those are accepted here.
"""

from __future__ import annotations

import re

from url_validator import CanonicalHost, HostRejection, canonicalize_host

_UNDERSCORE_LABEL_RE = re.compile(r"(?!-)[a-z0-9_-]{1,63}(?<!-)")
_MAX_NAME_LENGTH = 253


def canonical_host(raw: str) -> CanonicalHost | HostRejection:
    """Canonicalise an unbracketed host. Never raises, never resolves DNS.

    A ``%`` scope id or a bracket is always rejected: a scoped spelling would
    slip past a denylist entry written without the scope.
    """
    if any(character in raw for character in "%[]"):
        return HostRejection(reason="unparseable")
    result = canonicalize_host(raw)
    if (
        isinstance(result, HostRejection)
        and result.reason == "idna"
        # ASCII is checked before lower-casing, which maps U+212A to "k".
        and raw.isascii()
        and "_" in raw
    ):
        name = raw.removesuffix(".").lower()
        if len(name) <= _MAX_NAME_LENGTH and all(
            _UNDERSCORE_LABEL_RE.fullmatch(label) for label in name.split(".")
        ):
            return CanonicalHost(host=name, kind="name", address=None)
    return result
