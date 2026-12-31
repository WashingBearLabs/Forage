"""The one builder of a refusal response: a status line, one header, no body."""

from __future__ import annotations

from typing import Final

from egress.tokens import REFUSAL_TOKENS, TOKEN_STATUSES

_PHRASES: Final[dict[int, str]] = {
    400: "Bad Request",
    403: "Forbidden",
    407: "Proxy Authentication Required",
    408: "Request Timeout",
    414: "URI Too Long",
    431: "Request Header Fields Too Large",
    500: "Internal Server Error",
    502: "Bad Gateway",
    503: "Service Unavailable",
    504: "Gateway Timeout",
}


def refusal_response(token: str, status: int, *, challenge: bool = False) -> bytes:
    """Build the bytes of a refusal: no body, and nothing of the request echoed.

    Raises ``ValueError`` for a token outside the registry or a status that
    token is not allowed to carry.
    """
    if token not in REFUSAL_TOKENS:
        raise ValueError("unknown refusal token")
    if status not in TOKEN_STATUSES.get(token, frozenset()):
        raise ValueError("status not allowed for token")
    lines = [
        f"HTTP/1.1 {status} {_PHRASES[status]}",
        f"X-Egress-Refused: {token}",
    ]
    if challenge:
        lines.append('Proxy-Authenticate: Basic realm="forage-egress"')
    lines += ["Content-Length: 0", "Connection: close", "", ""]
    return "\r\n".join(lines).encode("ascii")
