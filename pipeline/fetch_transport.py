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

import random
import ssl
from collections.abc import AsyncIterator, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

import httpx

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from curl_cffi.requests import AsyncSession, Response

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


def parse_version(version: str) -> tuple[int, ...]:
    """Parse a dotted release version (``"0.17.1"``) into an integer tuple.

    ``packaging`` is only a transitive dependency, so this compares plain
    tuples. Anything that is not dot-separated decimal integers (a ``rc1`` or
    ``.dev0`` tag, an empty string) raises ``ValueError``: a floor check on a
    pre-release must fail loudly, not pass as its final release.
    """
    parts = version.strip().split(".")
    if not parts or not all(p.isascii() and p.isdecimal() for p in parts):
        raise ValueError(f"not a plain dotted release version: {version!r}")
    return tuple(int(p) for p in parts)


def version_at_least(version: str, floor: tuple[int, ...]) -> bool:
    """``True`` when *version* is at or above *floor* (zero-padded compare)."""
    got = parse_version(version)
    width = max(len(got), len(floor))
    pad = (0,) * width
    return (got + pad[len(got) :]) >= (floor + pad[len(floor) :])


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

    def url(self) -> str:
        """The request URL, built from these parts only (IP as host)."""
        ip_host = f"[{self.ip}]" if ":" in self.ip else self.ip
        return f"{self.scheme}://{ip_host}:{self.port}{self.target}"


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
