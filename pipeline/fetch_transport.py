"""The seam between ``fetch_url``'s rules and the HTTP client that carries them.

``fetch_url`` owns the rules: the redirect loop, ``validate_url`` on every hop,
the redirect bound, the ``Content-Length`` precheck, bounded reading and the
challenge-header booleans. A transport does one pinned request per hop and
nothing else, so a second transport inherits the rules instead of copying them.

This module must import without any optional native client library: a second
transport imports its own dependencies lazily, so a broken wheel cannot break
the httpx path or ``/health``, which import the name constants below.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import math
import random
import re
import ssl
from collections.abc import AsyncIterator, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, cast

import httpx

from pipeline.bounded_body import (
    HTTPX_ENCODINGS,
    IMPERSONATE_ENCODINGS,
    RAW_BODY_CAP_FACTOR,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from curl_cffi.requests import AsyncSession, Response

logger = logging.getLogger(__name__)

# Wire values for ``retrieve.fetch_transport`` and ``/health``. Shared so no
# consumer restates them as literals.
HTTPX = "httpx"
IMPERSONATE = "impersonate"

# What the httpx transport advertises, pinned independent of what is installed.
# httpx's own default grows ``br`` / ``zstd`` whenever those packages are
# importable, which would make the header follow the lockfile; the httpx
# transport's reader accepts only identity, gzip and deflate.
HTTPX_ACCEPT_ENCODING = "gzip, deflate"

# The oldest curl_cffi Forage accepts. 0.17.0 (curl-impersonate 2.3.1) fixes a
# bundled-Brotli memory-corruption bug; 0.15.0 fixed a redirect SSRF. The wheel
# bundles its own libcurl, BoringSSL, zlib, Brotli, zstd and nghttp2, so the
# floor is the only lever an operator has on that native stack.
CURL_CFFI_FLOOR = (0, 17, 0)


_LEADING_DIGITS = re.compile(r"[0-9]+")


def parse_version(version: str) -> tuple[tuple[int, ...], bool]:
    """Split a version into its release integers and a pre-release flag.

    The single version policy for the curl_cffi floor, used by the boot probe
    and by ``contract_smoke``. ``packaging`` is only a transitive dependency,
    so this is a small PEP 440 subset:

    - a ``+local`` label is dropped (``0.17.0+local`` is ``0.17.0``);
    - the release is the leading run of dot-separated integers;
    - a part with a non-digit suffix (``0b1``, ``0rc1``) or a trailing part
      with no leading digits (``.dev0``) ends the release and marks a
      pre-release, except a ``post`` suffix, which follows its release;
    - no leading integer at all (``""``, ``a.b``, ``-1.0``) raises
      ``ValueError``.

    ``0.18.0b1`` is ``((0, 18, 0), True)``.
    """
    public = version.strip().split("+", 1)[0]
    release: list[int] = []
    pre = False
    for part in public.split("."):
        match = _LEADING_DIGITS.match(part)
        if match is None:
            pre = bool(release) and not part.startswith("post")
            break
        release.append(int(match.group()))
        suffix = part[match.end() :]
        if suffix:
            pre = not suffix.lstrip("-_").startswith("post")
            break
    if not release:
        raise ValueError(f"no release number in version: {version!r}")
    return tuple(release), pre


def version_at_least(version: str, floor: tuple[int, ...]) -> bool:
    """``True`` when *version* is at or above *floor* (zero-padded compare).

    A pre-release counts as below its own release, so ``0.17.0rc1`` fails a
    ``(0, 17, 0)`` floor while ``0.18.0b1`` passes it. Raises ``ValueError``
    for a version with no release number (see :func:`parse_version`).
    """
    got, pre = parse_version(version)
    width = max(len(got), len(floor))
    padded = got + (0,) * (width - len(got))
    padded_floor = floor + (0,) * (width - len(floor))
    if padded == padded_floor:
        return not pre
    return padded > padded_floor


def new_curl_session(**options: Any) -> AsyncSession[Response]:
    """Build a ``curl_cffi`` ``AsyncSession``; the one seam tests replace.

    curl_cffi is imported here, lazily, so a broken native wheel cannot break
    the httpx path or ``/health``. libcurl opens native sockets that
    ``pytest-socket`` cannot see, so the suite's autouse guard in
    ``tests/conftest.py`` swaps this name for one that raises.
    """
    from curl_cffi.requests import AsyncSession

    return AsyncSession(**options)


_DEFAULT_PORTS = {"http": 80, "https": 443}


def default_port(scheme: str) -> int:
    """The port a URL of *scheme* uses when it names none."""
    return _DEFAULT_PORTS.get(scheme.lower(), 443)


@dataclass(frozen=True, slots=True)
class PinnedRequest:
    """One hop's request, assembled only from validated parts."""

    scheme: str
    hostname: str  # the canonical host validate_url returned
    ip: str  # the validated IP to connect to
    port: int  # always explicit
    target: str  # path, params and query; no fragment, no userinfo

    def url(self, *, by_name: bool = False) -> str:
        """The request URL, built from these parts only.

        By default the IP is the host (httpx connects to it and names the
        host in ``Host``/SNI). ``by_name=True`` puts the canonical hostname in
        the URL instead, for a client that pins through a resolve table: the
        URL host and the table's key are then the same string by
        construction, so a spelling the table does not cover (a trailing dot,
        a Unicode IDN, an uppercase host) cannot reach live DNS.
        """
        host = self.resolve_host(by_name=by_name)
        return f"{self.scheme}://{host}:{self.port}{self.target}"

    def resolve_host(self, *, by_name: bool = True) -> str:
        """The URL host: the bracketed-if-IPv6 hostname, or the IP."""
        host = self.hostname if by_name else self.ip
        return f"[{host}]" if ":" in host else host


TOKENS = frozenset(
    {
        "connect_failed",
        "dns_failed",
        "tls_failed",
        "protocol_error",
        "pin_mismatch",
        "other",
    }
)


class FetchTransportError(Exception):
    """A transport failed a hop; ``token`` comes from the closed set ``TOKENS``.

    ``str()`` is the token and nothing else, so no client-library text (host,
    IP, port, URL) can reach a response or a log through it. It is always
    raised ``from None``, so the library's own exception is not kept either.
    """

    def __init__(self, token: str) -> None:
        if token not in TOKENS:
            token = "other"
        super().__init__(token)
        self.token = token


# libcurl's CURLcode -> token. Anything unlisted is "other".
_CURL_CODE_TOKENS: dict[int, str] = {
    5: "dns_failed",  # COULDNT_RESOLVE_PROXY
    6: "dns_failed",  # COULDNT_RESOLVE_HOST
    7: "connect_failed",  # COULDNT_CONNECT
    1: "protocol_error",  # UNSUPPORTED_PROTOCOL
    8: "protocol_error",  # WEIRD_SERVER_REPLY
    16: "protocol_error",  # HTTP2
    18: "protocol_error",  # PARTIAL_FILE
    52: "protocol_error",  # GOT_NOTHING
    55: "protocol_error",  # SEND_ERROR
    56: "protocol_error",  # RECV_ERROR
    61: "protocol_error",  # BAD_CONTENT_ENCODING
    92: "protocol_error",  # HTTP2_STREAM
    35: "tls_failed",  # SSL_CONNECT_ERROR
    51: "tls_failed",  # PEER_FAILED_VERIFICATION (legacy)
    58: "tls_failed",  # SSL_CERTPROBLEM
    59: "tls_failed",  # SSL_CIPHER
    60: "tls_failed",  # PEER_FAILED_VERIFICATION
    64: "tls_failed",  # USE_SSL_FAILED
    66: "tls_failed",  # SSL_ENGINE_INITFAILED
    77: "tls_failed",  # SSL_CACERT_BADFILE
    80: "tls_failed",  # SSL_SHUTDOWN_FAILED
    82: "tls_failed",  # SSL_CRL_BADFILE
    83: "tls_failed",  # SSL_ISSUER_ERROR
}
_CURL_TIMEOUT_CODE = 28


def _curl_code(exc: BaseException) -> int | None:
    code = getattr(exc, "code", None)
    return code if isinstance(code, int) and not isinstance(code, bool) else None


def _is_curl_timeout(exc: BaseException) -> bool:
    if _curl_code(exc) == _CURL_TIMEOUT_CODE:
        return True
    try:
        from curl_cffi.requests.exceptions import Timeout
    except Exception:  # curl_cffi unavailable: only the code can say
        return False
    return isinstance(exc, Timeout)


def translate_curl_error(exc: Exception) -> Exception:
    """Map a curl_cffi failure to a closed-vocabulary error, dropping its text.

    A curl timeout becomes the builtin ``TimeoutError`` (the orchestrator maps
    that to ``fetch_timeout``); anything else becomes a
    :class:`FetchTransportError`. Only the numeric code and the token are ever
    logged, at DEBUG. Callers must ``raise translate_curl_error(exc) from None``.
    """
    if isinstance(exc, FetchTransportError | TimeoutError):
        return exc
    code = _curl_code(exc)
    if _is_curl_timeout(exc):
        logger.debug("fetch_transport_curl_error code=%s token=timeout", code)
        return TimeoutError("fetch_transport_timeout")
    token = _CURL_CODE_TOKENS.get(code, "other") if code is not None else "other"
    logger.debug("fetch_transport_curl_error code=%s token=%s", code, token)
    return FetchTransportError(token)


class HopResponse(Protocol):
    """One hop's response head plus its raw, undecoded body."""

    @property
    def status_code(self) -> int: ...

    def header(self, name: str) -> str | None:
        """The header's value as received (repeats joined), or ``None``."""
        ...

    def header_values(self, name: str) -> list[str]:
        """Every value of the header, one entry per occurrence."""
        ...

    def aiter_raw(self) -> AsyncIterator[bytes]:
        """The body as it came off the wire, still compressed."""
        ...


class HopOpener(Protocol):
    """Cross-hop state for one ``fetch_url`` call."""

    def hop(self, request: PinnedRequest) -> AbstractAsyncContextManager[HopResponse]:
        """Handle one hop; per-hop cleanup lives in the context's exit."""
        ...


class FetchTransport(Protocol):
    """A way of carrying ``fetch_url``'s pinned requests."""

    @property
    def accepted_encodings(self) -> frozenset[str]:
        """The ``Content-Encoding`` values this transport's reader decodes."""
        ...

    def open(
        self, *, timeout: float, user_agents: Sequence[str]
    ) -> AbstractAsyncContextManager[HopOpener]:
        """Entered once per ``fetch_url`` call."""
        ...


class _HttpxHopResponse:
    """:class:`HopResponse` over an ``httpx.Response``."""

    def __init__(self, response: httpx.Response) -> None:
        self._response = response

    @property
    def status_code(self) -> int:
        return self._response.status_code

    def header(self, name: str) -> str | None:
        return self._response.headers.get(name)

    def header_values(self, name: str) -> list[str]:
        return self._response.headers.get_list(name)

    def aiter_raw(self) -> AsyncIterator[bytes]:
        return self._response.aiter_raw()


class _HttpxOpener:
    def __init__(self, client: httpx.AsyncClient, user_agent: str) -> None:
        self._client = client
        self._user_agent = user_agent

    @asynccontextmanager
    async def hop(self, request: PinnedRequest) -> AsyncGenerator[HopResponse]:
        headers: dict[str, str] = {
            "Host": request.hostname,
            "Accept-Encoding": HTTPX_ACCEPT_ENCODING,
        }
        if self._user_agent:
            headers["User-Agent"] = self._user_agent
        # TLS verification stays enabled. The SNI extension names the host for
        # certificate selection despite the IP-as-host URL; the Host header
        # routes the virtual host. Streaming: headers are read immediately and
        # the body only on demand, so a hostile server cannot OOM the sidecar
        # before a size check runs.
        async with self._client.stream(
            "GET",
            request.url(),
            headers=headers,
            extensions={"sni_hostname": request.hostname},
        ) as response:
            yield _HttpxHopResponse(response)


class HttpxTransport:
    """The default transport: one ``httpx.AsyncClient`` per ``fetch_url`` call."""

    accepted_encodings = HTTPX_ENCODINGS

    @asynccontextmanager
    async def open(
        self, *, timeout: float, user_agents: Sequence[str]
    ) -> AsyncGenerator[HopOpener]:
        # One User-Agent per top-level call.
        selected_ua = random.choice(user_agents) if user_agents else ""
        # Stdlib SSL context: httpx's default builder doesn't always find system
        # CA certs on every OpenSSL/Debian combination.
        ssl_context = ssl.create_default_context()
        async with httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=False,
            verify=ssl_context,
        ) as client:
            yield _HttpxOpener(client, selected_ua)


# ---------------------------------------------------------------------------
# curl_cffi, impersonating Chrome
# ---------------------------------------------------------------------------

_IMPERSONATE_PROFILE = "chrome"

# Upper bound on one session close. curl_cffi issue #908 (open) can lose a
# cancellation raised during ``close()``, and a stuck close would hold the
# admission slot. The worst-case hold is the orchestrator's 30 s deadline plus
# this bound.
CLOSE_BOUND_SECONDS = 5

# Close tasks abandoned at the bound (or by a cancellation). The event loop
# keeps only weak references to tasks, so an abandoned close is held here until
# it finishes.
_abandoned_closes: set[asyncio.Task[None]] = set()


def _forget_abandoned(task: asyncio.Task[None]) -> None:
    _abandoned_closes.discard(task)
    if not task.cancelled():
        task.exception()  # retrieved, so it is never logged as unretrieved


def _abandon(task: asyncio.Task[None]) -> None:
    _abandoned_closes.add(task)
    task.add_done_callback(_forget_abandoned)


async def _abort_and_close(session: AsyncSession[Response], response: object) -> None:
    """End a hop by closing its session, bounded and shielded.

    Never drains: in curl_cffi, ``Response.aclose()`` and leaving a
    ``stream()`` context wait for the whole body, so a redirect that carries
    300 MiB would be downloaded. Closing the session aborts the transfer.
    ``quit_now`` is set first, synchronously, so a close that is later
    abandoned cannot keep filling the response's queue. A client without that
    attribute (0.17.1 buffers a bounded 64 chunks) needs nothing there.

    A ``CancelledError`` raised while waiting propagates after the close task
    has been kept referenced; any other close failure is logged by a fixed
    token and swallowed, so it cannot mask the exception already in flight.
    """
    quit_now = cast("Any", getattr(response, "quit_now", None))
    if quit_now is not None:
        quit_now.set()
    task = asyncio.ensure_future(session.close())
    try:
        await asyncio.wait_for(asyncio.shield(task), CLOSE_BOUND_SECONDS)
    except TimeoutError:
        _abandon(task)
        logger.warning("fetch_transport_close_timeout")
    except asyncio.CancelledError:
        _abandon(task)
        raise
    except Exception:
        logger.warning("fetch_transport_close_failed")


def _same_address(seen: str, validated: str) -> bool:
    """``True`` when two textual IPs are the same address (normalised)."""
    try:
        return ipaddress.ip_address(seen) == ipaddress.ip_address(validated)
    except ValueError:
        return False


class _CurlHeaders(Protocol):
    def get(self, key: str, default: object = None) -> object: ...

    def get_list(self, key: str) -> list[str | None]: ...


class _CurlStream(Protocol):
    """The slice of ``curl_cffi``'s ``Response`` this module reads.

    ``Response.aiter_content`` is only partially typed upstream, so the
    response is viewed through this narrow, fully typed surface instead.
    """

    @property
    def status_code(self) -> int: ...

    @property
    def headers(self) -> _CurlHeaders: ...

    @property
    def primary_ip(self) -> str: ...

    def aiter_content(self) -> AsyncIterator[bytes]: ...


class CurlHopResponse:
    """:class:`HopResponse` over a streaming ``curl_cffi`` response."""

    def __init__(self, response: _CurlStream) -> None:
        self._response = response

    @property
    def status_code(self) -> int:
        return self._response.status_code

    @property
    def primary_ip(self) -> str:
        """The address libcurl actually connected to (the pin check's input)."""
        return str(self._response.primary_ip)

    def header(self, name: str) -> str | None:
        value = self._response.headers.get(name)
        return None if value is None else str(value)

    def header_values(self, name: str) -> list[str]:
        return [v for v in self._response.headers.get_list(name) if v is not None]

    def aiter_raw(self) -> AsyncIterator[bytes]:
        # Raw because libcurl's content decoding is off for every hop.
        return self._guarded(self._response.aiter_content())

    @staticmethod
    async def _guarded(chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
        # A mid-body failure (IncompleteRead, with curl text) surfaces here.
        try:
            async for chunk in chunks:
                yield chunk
        except Exception as exc:
            raise translate_curl_error(exc) from None


class _ImpersonateOpener:
    def __init__(self, *, timeout: float, max_content_bytes: int) -> None:
        self._timeout = timeout
        self._max_content_bytes = max_content_bytes
        # The cookie jar of the previous hop, carried within this one
        # ``fetch_url`` call only: the opener is created per call.
        self._jar: object | None = None

    def _session_options(self, request: PinnedRequest) -> dict[str, Any]:
        from curl_cffi import CurlHttpVersion, CurlOpt

        host = request.resolve_host(by_name=True)
        return {
            # The profile owns the User-Agent, header order and
            # Accept-Encoding; none is set here or on the request.
            "impersonate": _IMPERSONATE_PROFILE,
            # The only setting that stops ALL_PROXY / http_proxy routing.
            "trust_env": False,
            # fetch_url owns redirects.
            "allow_redirects": False,
            "verify": True,
            # No ``Upgrade: h2c`` on plain http; TLS and HTTP/2 fingerprints
            # are unchanged (measured, see the spec's Decisions).
            "http_version": CurlHttpVersion.V2TLS,
            "curl_options": {
                CurlOpt.RESOLVE: [
                    f"{host}:{request.port}:{request.resolve_host(by_name=False)}"
                ],
                CurlOpt.HTTP_CONTENT_DECODING: 0,
                CurlOpt.PROTOCOLS_STR: "http,https",
                CurlOpt.REDIR_PROTOCOLS_STR: "http,https",
                CurlOpt.NETRC: 0,
                # Raw bytes (decoding is off): aborts the transfer at the raw
                # cap however slowly Forage reads. curl_cffi's stream queue is
                # otherwise unbounded.
                CurlOpt.MAXFILESIZE_LARGE: RAW_BODY_CAP_FACTOR
                * self._max_content_bytes,
                # Whole-second option: rounded up, never 0 (which means 300 s).
                CurlOpt.CONNECTTIMEOUT: max(1, math.ceil(self._timeout)),
                # A total bound for any caller, not only the orchestrator's
                # deadline. curl_cffi sets no TIMEOUT in stream mode; these
                # options are applied after its own, so this one holds.
                CurlOpt.TIMEOUT_MS: max(1, math.ceil(self._timeout * 1000)),
                # Defense in depth beside trust_env=False: an empty PROXY and a
                # "*" NOPROXY stop libcurl using any proxy, env or otherwise.
                CurlOpt.PROXY: "",
                CurlOpt.NOPROXY: "*",
            },
        }

    @asynccontextmanager
    async def hop(self, request: PinnedRequest) -> AsyncGenerator[HopResponse]:
        # curl_cffi's ``request`` takes no per-call ``curl_options``, so the
        # per-hop resolve entry means a per-hop session.
        try:
            options = self._session_options(request)
            if self._jar is not None:
                options["cookies"] = self._jar
            session = new_curl_session(**options)
        except Exception as exc:
            raise translate_curl_error(exc) from None
        response: object = None
        try:
            # A streaming request returns at the first body byte, not at the
            # headers: the pin check and the precheck below see a response
            # whose body is already queued.
            try:
                response = cast(
                    "_CurlStream",
                    await session.request(
                        "GET", request.url(by_name=True), stream=True
                    ),
                )
            except Exception as exc:
                raise translate_curl_error(exc) from None
            # Detective backstop: RESOLVE is the preventive control. A
            # connection to anything but the validated IP reads no body.
            if not _same_address(response.primary_ip, request.ip):
                raise FetchTransportError("pin_mismatch")
            yield CurlHopResponse(response)
        finally:
            # A Set-Cookie on a 302 reaches the next hop, as httpx's single
            # client would carry it.
            try:
                self._jar = session.cookies
            except Exception:
                self._jar = None
            await _abort_and_close(session, response)


class ImpersonateTransport:
    """Chrome's TLS and HTTP/2 fingerprint through ``curl_cffi``.

    One session per hop, pinned to the validated IP through libcurl's resolve
    table. ``user_agents`` is ignored: a User-Agent that disagrees with the
    handshake is itself a bot signal.
    """

    accepted_encodings = IMPERSONATE_ENCODINGS

    def __init__(self, *, max_content_bytes: int) -> None:
        self._max_content_bytes = max_content_bytes

    @asynccontextmanager
    async def open(
        self, *, timeout: float, user_agents: Sequence[str]
    ) -> AsyncGenerator[HopOpener]:
        yield _ImpersonateOpener(
            timeout=timeout, max_content_bytes=self._max_content_bytes
        )
