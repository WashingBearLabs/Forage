"""Read and validate one proxy request head, within fixed bounds.

``read_request`` consumes a request line and header block from an
``asyncio.StreamReader`` and returns one of three things: a ``ProxyRequest``,
``NoRequest`` (the peer closed before sending any byte), or a
``RequestRefusal`` carrying a closed token and status. It never raises for
anything the peer sent: oversized input, malformed input and a slow peer are all
refusals, so a ``LimitOverrunError`` cannot escape as ``internal_error``.

The parser returns the **raw** host (IPv6 brackets stripped, nothing else
changed). ``decide()`` is the only canonicaliser. No refusal carries any part of
the request, so a userinfo value or a header value can never reach a log.

Sizes: the request-line cap counts the line without its CRLF. The header-block
cap counts every header line with its CRLF plus the blank line that ends the
block. Both are checked by the parser itself as well as by the reader limit, so
the caller should create the reader with ``reader_limit(bounds)``.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import Final, Literal

from egress.bounds import Bounds

_TOKEN_RE: Final = re.compile(rb"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
_PORT_RE: Final = re.compile(rb"[0-9]{1,5}")
_LENGTH_RE: Final = re.compile(rb"[0-9]{1,19}")
# RFC 9110 field-content: HTAB, SP, VCHAR and obs-text. Nothing else.
_VALUE_RE: Final = re.compile(rb"[\t\x20-\x7e\x80-\xff]*")
_TARGET_RE: Final = re.compile(rb"[\x21-\x7e]+")
_AUTHORITY_BANNED: Final = frozenset(b"@/?#\\% \t[]")
_FRAMING_NAMED: Final = frozenset({"content-length", "transfer-encoding", "host"})
_OWS: Final = b" \t"


@dataclass(frozen=True, slots=True)
class NoBody:
    """No request body follows the head."""


@dataclass(frozen=True, slots=True)
class Length:
    """A body of exactly ``n`` bytes follows."""

    n: int


@dataclass(frozen=True, slots=True)
class Chunked:
    """A chunked body follows."""


Framing = NoBody | Length | Chunked


@dataclass(frozen=True, slots=True)
class ProxyRequest:
    """A well-formed request head.

    ``host`` is raw: IPv6 brackets stripped, otherwise exactly as sent. ``path``
    is the origin-form path of an absolute-form target ("" for ``CONNECT``).
    Header values are latin-1 decoded and stripped of surrounding SP/HTAB.
    """

    method: str
    host: str
    port: int
    form: Literal["authority", "absolute"]
    path: str
    version: Literal["HTTP/1.0", "HTTP/1.1"]
    headers: tuple[tuple[str, str], ...]
    framing: Framing


@dataclass(frozen=True, slots=True)
class NoRequest:
    """The peer closed the connection before sending a single byte."""


@dataclass(frozen=True, slots=True)
class RequestRefusal:
    """A closed refusal: the token and the status it is sent with."""

    token: Literal["bad_request", "use_connect", "request_too_large", "header_timeout"]
    status: int


class _RefuseError(Exception):
    def __init__(self, refusal: RequestRefusal) -> None:
        super().__init__()
        self.refusal = refusal


_BAD: Final = RequestRefusal("bad_request", 400)
_USE_CONNECT: Final = RequestRefusal("use_connect", 400)
_LINE_TOO_LARGE: Final = RequestRefusal("request_too_large", 414)
_HEAD_TOO_LARGE: Final = RequestRefusal("request_too_large", 431)
_TIMEOUT: Final = RequestRefusal("header_timeout", 408)


def reader_limit(bounds: Bounds) -> int:
    """The ``StreamReader`` limit every client reader must be created with."""
    return max(bounds.max_request_line, bounds.max_header_bytes) + 2


def split_authority(authority: bytes, *, default_port: int | None) -> tuple[str, int]:
    """Split ``host[:port]`` or ``[v6][:port]`` into a raw host and a port.

    Userinfo, path characters, percent-encoding, zone ids and stray brackets
    are refused. A missing port takes ``default_port``; with no default it is
    refused. An empty port (``host:``) is always refused.
    """
    if not authority or not _TARGET_RE.fullmatch(authority):
        raise _RefuseError(_BAD)
    if authority.startswith(b"["):
        close = authority.find(b"]")
        if close < 0:
            raise _RefuseError(_BAD)
        host = authority[1:close]
        rest = authority[close + 1 :]
        if b":" not in host or any(c in _AUTHORITY_BANNED for c in host):
            raise _RefuseError(_BAD)
        if rest and not rest.startswith(b":"):
            raise _RefuseError(_BAD)
        port_text = rest[1:] if rest else None
    else:
        if any(c in _AUTHORITY_BANNED for c in authority):
            raise _RefuseError(_BAD)
        host, sep, tail = authority.partition(b":")
        if b":" in tail:
            raise _RefuseError(_BAD)
        port_text = tail if sep else None
    if not host:
        raise _RefuseError(_BAD)
    if port_text is None:
        if default_port is None:
            raise _RefuseError(_BAD)
        return host.decode("ascii"), default_port
    if not _PORT_RE.fullmatch(port_text):
        raise _RefuseError(_BAD)
    port = int(port_text)
    if not 1 <= port <= 65535:
        raise _RefuseError(_BAD)
    return host.decode("ascii"), port


def parse_absolute_form(target: bytes) -> tuple[str, int, str]:
    """``http://host[:port]/path?query`` -> ``(raw host, port, origin-form path)``.

    An ``https://`` target is refused with ``use_connect``; anything else that
    is not ``http://`` is ``bad_request``.
    """
    lowered = target[:8].lower()
    if lowered.startswith(b"https://"):
        raise _RefuseError(_USE_CONNECT)
    if not lowered.startswith(b"http://"):
        raise _RefuseError(_BAD)
    rest = target[7:]
    end = next((i for i, c in enumerate(rest) if c in b"/?#"), len(rest))
    host, port = split_authority(rest[:end], default_port=80)
    path = rest[end:].partition(b"#")[0]
    if not path.startswith(b"/"):
        path = b"/" + path
    return host, port, path.decode("ascii")


async def _read_line(reader: asyncio.StreamReader, *, request_line: bool) -> bytes:
    """One CRLF-terminated line, terminator removed. Raises ``_RefuseError``."""
    too_large = _LINE_TOO_LARGE if request_line else _HEAD_TOO_LARGE
    try:
        line = await reader.readuntil(b"\n")
    except (asyncio.LimitOverrunError, ValueError):
        raise _RefuseError(too_large) from None
    except asyncio.IncompleteReadError as exc:
        if request_line and not exc.partial:
            raise _EndOfInputError from None
        raise _RefuseError(_BAD) from None
    if not line.endswith(b"\r\n"):
        raise _RefuseError(_BAD)  # a bare LF
    content = line[:-2]
    if b"\r" in content or b"\n" in content:
        raise _RefuseError(_BAD)  # a bare CR (or a stray LF)
    return content


class _EndOfInputError(Exception):
    pass


def _parse_request_line(
    line: bytes, bounds: Bounds
) -> tuple[str, str, int, Literal["authority", "absolute"], str, str]:
    if len(line) > bounds.max_request_line:
        raise _RefuseError(_LINE_TOO_LARGE)
    parts = line.split(b" ")
    if len(parts) != 3:
        raise _RefuseError(_BAD)
    method, target, version = parts
    if version not in (b"HTTP/1.0", b"HTTP/1.1"):
        raise _RefuseError(_BAD)
    if not _TOKEN_RE.fullmatch(method) or not _TARGET_RE.fullmatch(target):
        raise _RefuseError(_BAD)
    if method == b"CONNECT":
        host, port = split_authority(target, default_port=None)
        return method.decode("ascii"), host, port, "authority", "", version.decode()
    host, port, path = parse_absolute_form(target)
    return method.decode("ascii"), host, port, "absolute", path, version.decode()


def _parse_header_line(line: bytes) -> tuple[str, str]:
    name, sep, value = line.partition(b":")
    if not sep or not _TOKEN_RE.fullmatch(name):
        raise _RefuseError(_BAD)  # also catches obs-fold and space before the colon
    if not _VALUE_RE.fullmatch(value):
        raise _RefuseError(_BAD)
    return name.decode("ascii"), value.strip(_OWS).decode("latin-1")


def _classify(
    method: str, headers: tuple[tuple[str, str], ...], bounds: Bounds
) -> Framing:
    named = [(n.lower(), v) for n, v in headers]
    for name, value in named:
        if name == "connection":
            tokens = {t.strip().lower() for t in value.split(",")}
            if tokens & _FRAMING_NAMED:
                raise _RefuseError(_BAD)
    for singleton in ("host", "proxy-authorization"):
        if sum(1 for name, _ in named if name == singleton) > 1:
            raise _RefuseError(_BAD)
    lengths = [v for n, v in named if n == "content-length"]
    encodings = [v for n, v in named if n == "transfer-encoding"]
    if method == "CONNECT":
        if lengths or encodings:
            raise _RefuseError(_BAD)
        return NoBody()
    if lengths and encodings:
        raise _RefuseError(_BAD)
    if encodings:
        if len(encodings) != 1 or encodings[0].lower() != "chunked":
            raise _RefuseError(_BAD)
        return Chunked()
    if lengths:
        if len(lengths) != 1:
            raise _RefuseError(_BAD)
        raw = lengths[0].encode("latin-1")
        if not _LENGTH_RE.fullmatch(raw):
            raise _RefuseError(_BAD)
        n = int(raw)
        if n > bounds.max_tunnel_bytes:
            raise _RefuseError(_BAD)
        return Length(n)
    return NoBody()


async def _read_head(reader: asyncio.StreamReader, bounds: Bounds) -> ProxyRequest:
    line = await _read_line(reader, request_line=True)
    method, host, port, form, path, version = _parse_request_line(line, bounds)
    headers: list[tuple[str, str]] = []
    total = 0
    while True:
        line = await _read_line(reader, request_line=False)
        total += len(line) + 2
        if total > bounds.max_header_bytes:
            raise _RefuseError(_HEAD_TOO_LARGE)
        if not line:
            break
        if len(headers) >= bounds.max_header_lines:
            raise _RefuseError(_HEAD_TOO_LARGE)
        headers.append(_parse_header_line(line))
    frozen = tuple(headers)
    framing = _classify(method, frozen, bounds)
    return ProxyRequest(
        method=method,
        host=host,
        port=port,
        form=form,
        path=path,
        version="HTTP/1.0" if version == "HTTP/1.0" else "HTTP/1.1",
        headers=frozen,
        framing=framing,
    )


async def read_request(
    reader: asyncio.StreamReader, bounds: Bounds
) -> ProxyRequest | NoRequest | RequestRefusal:
    """Read one request head under ``bounds.header_timeout``."""
    try:
        async with asyncio.timeout(bounds.header_timeout):
            return await _read_head(reader, bounds)
    except _RefuseError as exc:
        return exc.refusal
    except _EndOfInputError:
        return NoRequest()
    except TimeoutError:
        return _TIMEOUT
