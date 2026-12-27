"""Bearer-token verification for the optional ``FORAGE_API_TOKEN``.

One function, so the HTTP API (and later the MCP HTTP transport) share the
header rules. It never logs: a header value is a credential.

test_mapping:
  pipeline/auth.py: tests/test_auth.py
"""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Sequence


def verify_bearer(
    headers: Sequence[tuple[bytes, bytes]], expected_digest: bytes
) -> bool:
    """Return whether ``headers`` carry the token whose SHA-256 is expected.

    Exactly one ``Authorization`` header, the ``Bearer`` scheme (any case),
    one space, then the token. It takes the full header list so a duplicated
    header is refused rather than resolved by whichever copy a lookup picks.
    The presented token is hashed before comparison, so both sides of
    :func:`hmac.compare_digest` have equal length and its length does not leak.
    """
    values = [value for name, value in headers if name.lower() == b"authorization"]
    if len(values) != 1:
        return False
    scheme, _, token = values[0].partition(b" ")
    if scheme.lower() != b"bearer" or not token:
        return False
    return hmac.compare_digest(hashlib.sha256(token).digest(), expected_digest)
