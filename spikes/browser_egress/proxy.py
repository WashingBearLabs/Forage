"""Minimal egress proxy for the browser-egress spike (throwaway).

A forward proxy for ``CONNECT host:port`` and absolute-form ``http://`` requests
whose every destination decision is made by Forage's own ``url_validator``, so
the spike exercises the control path T4.3 would actually reuse.

The decision order, cheapest and least informative first:

1. no valid allowlist -> ``allowlist_invalid`` (fail closed, before reading anything)
2. parse the request line and headers within their bounds -> ``bad_request`` /
   ``request_too_large``
3. port 80 / 443 only -> ``bad_port``
4. canonicalise the host, then match the allowlist **exactly** ->
   ``not_allowlisted``. This runs *before* any DNS lookup, so a name the proxy
   will not serve is never resolved (no DNS side channel for refused hosts).
5. ``url_validator.validate_url`` on a **path-free** URL: blocklist, denylist,
   resolution off the loop, and refusal if *any* resolved address is private.
   The proxy connects to the single IP it returns and never resolves again.

Refusal tokens are chosen by exception *type*, never by message, and nothing
the client sent (URL, headers, credentials) or any exception text is ever
logged or returned. The log vocabulary is closed: ``allow host= ip= port=`` and
``refuse reason=<token>`` where the token is a member of ``REFUSE_REASONS`` (the
background listener adds ``host=``). A tunnel ended by a bound logs its
``refuse`` line after its ``allow`` line.

**Sessions (spec 2 US-002).** With a registry socket configured, the main listener
requires a per-session ``Proxy-Authorization: Basic`` credential and applies that
session's allowlist (a subset of the global one) on top of every check above:

* no credential -> ``407`` with ``Proxy-Authenticate``, logged ``challenge``
  (no session is known yet, so the line carries none);
* an unknown credential -> ``403`` without the header, ``refuse reason=no_session``;
* a revoked or lapsed one -> ``403`` without the header, ``reason=session_closed``.

A ``407`` *with* the header makes Chromium retry once and double-log, so only the
missing-credential case carries it. ``allow`` and ``refuse`` lines for a known
session carry ``session=<id>``; the id is not secret, the secret, the registry
key and the header are never logged. Revoke or lease lapse closes the session's
open tunnels, and an ``allow`` is only logged after a synchronous liveness check,
so none follows an acknowledged revoke. Without a registry socket the proxy is
exactly the session-less proxy of spec 1.

**Port per session (spec 2 US-003).** With ``SPIKE_SESSION_PORT_RANGE`` (topology
A, TCP on ``SPIKE_SESSION_PORT_HOST``) or ``SPIKE_SESSION_SOCKET_DIR`` (topology B,
``sess-N.sock`` for the relay's pool) a ``register`` carries no secret: the proxy
opens a listener bound to that session and replies with its ``port`` / ``slot``.
Requests on it need no credential (no ``challenge`` round) and are attributed to
the listener's session. Revoke or lapse closes the listener as well as the
tunnels; the same bounds and the same synchronous liveness check apply.

Runs as a script inside the proxy image (``python /app/proxy.py``), where
``url_validator.py`` sits beside it, and imports as
``spikes.browser_egress.proxy`` in the hermetic tests.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import functools
import ipaddress
import logging
import os
import re
import socket
import stat
import sys
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import url_validator
from spikes.browser_egress import sessions

logger = logging.getLogger("egress_proxy")
_LOG_FORMAT = "%(asctime)s %(message)s"

REFUSE_REASONS: frozenset[str] = frozenset(
    {
        "allowlist_invalid",
        "background",
        "bad_port",
        "bad_request",
        "blocklisted",
        "busy",
        "byte_cap",
        "client_gone",
        "connect_failed",
        "connect_timeout",
        "dns_failure",
        "idle_timeout",
        "internal_error",
        "lifetime_exceeded",
        "not_allowlisted",
        "not_tls",
        "private_ip",
        "registration_widens",
        "request_too_large",
        "session_closed",
        "session_exists",
        "no_session",
    }
)
"""The closed set of ``refuse reason=`` tokens (spec 2 extends this one constant).

``registration_widens`` and ``session_exists`` are logged on ``registry`` lines;
the other registry tokens live in ``sessions.REGISTRY_REASONS``.
"""

CHALLENGE_LINE = "challenge"
"""The one non-``allow``/``refuse`` line: a missing credential, before any session."""
REALM = "forage-spike"

ALLOWED_PORTS: frozenset[int] = frozenset({80, 443})
TLS_HANDSHAKE_BYTE = 0x16
"""First byte of a TLS record carrying a handshake. A cheap filter, not proof of TLS."""

_STREAM_LIMIT = 64 * 1024
_CHUNK = 16 * 1024
_ESTABLISHED = b"HTTP/1.1 200 Connection Established\r\n\r\n"
_PORT_RE = re.compile(r"[0-9]{1,5}")
_METHOD_RE = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_STATUS: dict[str, int] = {
    "bad_request": 400,
    "idle_timeout": 408,
    "request_too_large": 431,
    "internal_error": 500,
    "dns_failure": 502,
    "connect_failed": 502,
    "busy": 503,
    "connect_timeout": 504,
}
_PHRASES: dict[int, str] = {
    400: "Bad Request",
    403: "Forbidden",
    407: "Proxy Authentication Required",
    408: "Request Timeout",
    431: "Request Header Fields Too Large",
    500: "Internal Server Error",
    502: "Bad Gateway",
    503: "Service Unavailable",
    504: "Gateway Timeout",
}
_DROPPED_FORWARD_HEADERS = frozenset(
    {
        "host",
        "proxy-authorization",
        "proxy-connection",
        "proxy-authenticate",
        "connection",
        "keep-alive",
        "te",
        "trailer",
        "upgrade",
    }
)


@dataclass(frozen=True, slots=True)
class Bounds:
    """Spike defaults, recorded for T4.3 (tests shrink them)."""

    max_request_line: int = 8 * 1024
    max_header_bytes: int = 32 * 1024
    max_header_lines: int = 100
    connect_timeout: float = 10.0
    idle_timeout: float = 60.0
    max_lifetime: float = 600.0
    max_tunnel_bytes: int = 64 * 1024 * 1024
    max_connections: int = 256


@dataclass(frozen=True, slots=True)
class ProxyConfig:
    """``allowlist`` is ``None`` when it was empty or unparsable: refuse everything."""

    allowlist: tuple[str, ...] | None
    blocked_domains: tuple[str, ...] = ()
    bounds: Bounds = Bounds()


class ConfigError(Exception):
    """Invalid listener or denylist configuration. Carries no environment text."""


class Refusal(Exception):  # noqa: N818 - a control-flow signal, not an error
    """A request refused with a closed token, never built from exception text."""

    def __init__(
        self,
        reason: str,
        *,
        respond: bool = True,
        host: str | None = None,
        session: str | None = None,
    ):
        super().__init__(reason)
        self.reason = reason if reason in REFUSE_REASONS else "internal_error"
        self.respond = respond
        self.host = host
        self.session = session


class Challenge(Exception):  # noqa: N818 - a control-flow signal, not an error
    """No credential on a session listener: answer ``407``, log ``challenge``."""


class Writer(Protocol):
    """The part of ``asyncio.StreamWriter`` the proxy uses (so tests can fake it)."""

    def write(self, data: bytes, /) -> None: ...
    async def drain(self) -> None: ...
    def close(self) -> None: ...
    async def wait_closed(self) -> None: ...
    def can_write_eof(self) -> bool: ...
    def write_eof(self) -> None: ...


Connector = Callable[[str, int], Awaitable[tuple[asyncio.StreamReader, Writer]]]


async def open_upstream(ip: str, port: int) -> tuple[asyncio.StreamReader, Writer]:
    """Dial a literal address from ``validate_url``; nothing resolves here."""
    return await asyncio.open_connection(ip, port)


# ---------------------------------------------------------------------------
# Configuration parsing
# ---------------------------------------------------------------------------


def _canonical_entry(raw: str) -> str | None:
    entry = raw.strip()
    if not entry or entry.startswith(".") or "*" in entry:
        return None
    return url_validator.canonical_host(entry)


def parse_allowlist(raw: str | None) -> tuple[str, ...] | None:
    """Comma-separated hostnames, exact-match. ``None`` means "invalid: refuse all".

    Empty, whitespace-only, an empty entry (``a,,b``), a wildcard or leading-dot
    entry (suffix semantics are a T4.1 policy question) or any entry that does
    not canonicalise invalidates the whole list; a partly-read allowlist is how
    a proxy fails open.
    """
    if raw is None or not raw.strip():
        return None
    entries: list[str] = []
    for part in raw.split(","):
        canonical = _canonical_entry(part)
        if canonical is None:
            return None
        entries.append(canonical)
    return tuple(entries)


def parse_blocked_domains(raw: str | None) -> tuple[str, ...]:
    """Optional denylist; an unparsable entry is a startup error, not a dropped one."""
    if raw is None or not raw.strip():
        return ()
    entries: list[str] = []
    for part in raw.split(","):
        canonical = _canonical_entry(part)
        if canonical is None:
            raise ConfigError("blocked domains")
        entries.append(canonical)
    return tuple(entries)


def parse_bind(raw: str) -> tuple[str, int]:
    """``ip:port`` (``[v6]:port``) for one interface address, never a wildcard."""
    host, sep, port_text = raw.strip().rpartition(":")
    host = host.removeprefix("[").removesuffix("]")
    if not sep or not _PORT_RE.fullmatch(port_text):
        raise ConfigError("bind address")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        raise ConfigError("bind address") from None
    port = int(port_text)
    if address.is_unspecified or port > 65535:
        raise ConfigError("bind address")
    return str(address), port


@dataclass(frozen=True, slots=True)
class Listeners:
    tcp: tuple[str, int] | None = None
    unix: str | None = None
    background_tcp: tuple[str, int] | None = None
    background_unix: str | None = None
    registry_unix: str | None = None

    def any(self) -> bool:
        return any((self.tcp, self.unix, self.background_tcp, self.background_unix))

    def sessions_enabled(self) -> bool:
        return self.registry_unix is not None


def _optional(env: Mapping[str, str], name: str) -> str | None:
    value = env.get(name, "").strip()
    return value or None


def listeners_from_env(env: Mapping[str, str]) -> Listeners:
    bind = _optional(env, "SPIKE_PROXY_BIND")
    background_bind = _optional(env, "SPIKE_PROXY_BACKGROUND_BIND")
    return Listeners(
        tcp=parse_bind(bind) if bind else None,
        unix=_optional(env, "SPIKE_PROXY_SOCKET"),
        registry_unix=_optional(env, "SPIKE_REGISTRY_SOCKET"),
        background_tcp=parse_bind(background_bind) if background_bind else None,
        background_unix=_optional(env, "SPIKE_PROXY_BACKGROUND_SOCKET"),
    )


@dataclass(frozen=True, slots=True)
class SessionPorts:
    """Port per session: TCP ports on ``host`` (A), pool slots in ``socket_dir`` (B)."""

    host: str | None = None
    ports: range | None = None
    socket_dir: str | None = None
    slots: int = sessions.PORT_POOL_SIZE

    def allocator(self) -> sessions.PortAllocator:
        if self.ports is not None:
            return sessions.PortAllocator(self.ports, reuse=False)
        return sessions.PortAllocator(range(self.slots), reuse=True)

    def slot_path(self, slot: int) -> str:
        return os.path.join(self.socket_dir or "", f"sess-{slot}.sock")


def session_ports_from_env(env: Mapping[str, str]) -> SessionPorts | None:
    """Port mode from the environment, or ``None`` (credential mode)."""
    port_range = _optional(env, "SPIKE_SESSION_PORT_RANGE")
    socket_dir = _optional(env, "SPIKE_SESSION_SOCKET_DIR")
    if port_range is not None and socket_dir is not None:
        raise ConfigError("session ports")
    if socket_dir is not None:
        return SessionPorts(socket_dir=socket_dir)
    if port_range is None:
        return None
    host, _ = parse_bind(f"{_optional(env, 'SPIKE_SESSION_PORT_HOST') or ''}:1")
    try:
        ports = sessions.parse_port_range(port_range)
    except ValueError:
        raise ConfigError("session ports") from None
    return SessionPorts(host=host, ports=ports)


def config_from_env(env: Mapping[str, str]) -> ProxyConfig:
    return ProxyConfig(
        allowlist=parse_allowlist(env.get("SPIKE_ALLOWLIST")),
        blocked_domains=parse_blocked_domains(env.get("SPIKE_BLOCKED_DOMAINS")),
    )


# ---------------------------------------------------------------------------
# Request parsing (pure)
# ---------------------------------------------------------------------------


def split_authority(authority: str, *, default_port: int | None) -> tuple[str, int]:
    """Split ``host[:port]`` / ``[v6][:port]``; userinfo and path characters refused."""
    if (
        not authority
        or any(c in authority for c in "@/?#\\ \t")
        or not authority.isprintable()
    ):
        raise Refusal("bad_request")
    if authority.startswith("["):
        host, bracket, rest = authority[1:].partition("]")
        if not bracket or ":" not in host or (rest and not rest.startswith(":")):
            raise Refusal("bad_request")
        port_text = rest[1:] if rest else ""
    else:
        if authority.count(":") > 1:
            raise Refusal("bad_request")
        host, sep, port_text = authority.partition(":")
        if not sep:
            port_text = ""
    if not host:
        raise Refusal("bad_request")
    if port_text:
        if not _PORT_RE.fullmatch(port_text):
            raise Refusal("bad_request")
        return host, int(port_text)
    if default_port is None:
        raise Refusal("bad_request")
    return host, default_port


def parse_absolute_form(target: str) -> tuple[str, int, str]:
    """``http://host[:port]/path?query`` -> ``(host, port, origin-form path)``."""
    if target[:7].lower() != "http://":
        raise Refusal("bad_request")
    rest = target[7:]
    end = next((i for i, c in enumerate(rest) if c in "/?#"), len(rest))
    host, port = split_authority(rest[:end], default_port=80)
    path = rest[end:].partition("#")[0]
    if not path.startswith("/"):
        path = "/" + path
    return host, port, path


def _bracket(host: str) -> str:
    return f"[{host}]" if ":" in host else host


def _background_host(method: str, target: str) -> str | None:
    """The canonical host of a refused background request, or ``None``."""
    try:
        if method == "CONNECT":
            host, _ = split_authority(target, default_port=None)
        else:
            host, _, _ = parse_absolute_form(target)
    except Refusal:
        return None
    return url_validator.canonical_host(host)


def _log_refusal(
    reason: str, host: str | None = None, session: str | None = None
) -> None:
    if session is not None:
        logger.info("refuse reason=%s session=%s", reason, session)
    elif host is None:
        logger.info("refuse reason=%s", reason)
    else:
        logger.info("refuse reason=%s host=%s", reason, host)


def _challenge_response() -> bytes:
    return (
        "HTTP/1.1 407 Proxy Authentication Required\r\n"
        f'Proxy-Authenticate: Basic realm="{REALM}"\r\n'
        "Content-Length: 0\r\nConnection: close\r\n\r\n"
    ).encode("ascii")


def parse_basic_credential(headers: list[tuple[str, str]]) -> tuple[str, str] | None:
    """``(id, secret)`` from the first ``Proxy-Authorization``, else ``None``.

    Raises ``Challenge`` when the header is absent. Any other shape (a different
    scheme, bad base64, no colon) is an unknown credential: ``None``.
    """
    value = next((v for k, v in headers if k.lower() == "proxy-authorization"), None)
    if value is None:
        raise Challenge
    scheme, _, token = value.partition(" ")
    if scheme.lower() != "basic":
        return None
    try:
        decoded = base64.b64decode(token.strip(), validate=True).decode("utf-8")
    except (binascii.Error, ValueError):
        return None
    session_id, sep, secret = decoded.partition(":")
    if not sep or not session_id or not secret:
        return None
    return session_id, secret


def _refusal_response(reason: str) -> bytes:
    status = _STATUS.get(reason, 403)
    return (
        f"HTTP/1.1 {status} {_PHRASES[status]}\r\n"
        f"X-Egress-Refused: {reason}\r\n"
        "Content-Length: 0\r\nConnection: close\r\n\r\n"
    ).encode("ascii")


async def _close(writer: Writer) -> None:
    with contextlib.suppress(Exception):
        writer.close()
        await writer.wait_closed()


# ---------------------------------------------------------------------------
# The proxy
# ---------------------------------------------------------------------------


class _TunnelState:
    def __init__(self, sent: int, now: float) -> None:
        self.bytes = sent
        self.last = now


class EgressProxy:
    """One handler for every listener; ``background`` selects the refuse-all one."""

    def __init__(
        self,
        config: ProxyConfig,
        connect: Connector = open_upstream,
        *,
        table: sessions.SessionTable | None = None,
        registry_key: bytes | None = None,
        session_ports: SessionPorts | None = None,
    ) -> None:
        self._config = config
        self._bounds = config.bounds
        self._connect = connect
        self._active = 0
        self._table = table
        self._registry_key = registry_key
        self._tunnels: dict[str, set[tuple[Writer, Writer]]] = {}
        self._session_ports = session_ports
        self._allocator = None if session_ports is None else session_ports.allocator()
        self._listeners: dict[str, tuple[asyncio.Server, int]] = {}

    @property
    def session_listeners(self) -> dict[str, int]:
        """Live session id -> its port (A) or slot (B)."""
        return {sid: value for sid, (_, value) in self._listeners.items()}

    @property
    def active_connections(self) -> int:
        return self._active

    async def handle(self, reader: asyncio.StreamReader, writer: Writer) -> None:
        await self._serve(reader, writer, background=False)

    async def handle_background(
        self, reader: asyncio.StreamReader, writer: Writer
    ) -> None:
        await self._serve(reader, writer, background=True)

    async def handle_bound(
        self, session_id: str, reader: asyncio.StreamReader, writer: Writer
    ) -> None:
        """A session's own listener (port mode): the listener is the identity."""
        await self._serve(reader, writer, background=False, bound=session_id)

    async def _serve(
        self,
        reader: asyncio.StreamReader,
        writer: Writer,
        *,
        background: bool,
        bound: str | None = None,
    ) -> None:
        if self._active >= self._bounds.max_connections:
            _log_refusal("busy")
            await self._respond(writer, "busy")
            await _close(writer)
            return
        self._active += 1
        try:
            await self._run(reader, writer, background=background, bound=bound)
        except Challenge:
            logger.info(CHALLENGE_LINE)
            with contextlib.suppress(Exception):
                writer.write(_challenge_response())
                await writer.drain()
        except Refusal as refusal:
            _log_refusal(refusal.reason, refusal.host, refusal.session)
            if refusal.respond:
                await self._respond(writer, refusal.reason)
        except (ConnectionError, asyncio.IncompleteReadError):
            _log_refusal("client_gone")
        except Exception:
            # Only the closed token leaves this handler: not the type, not the text.
            _log_refusal("internal_error")
            await self._respond(writer, "internal_error")
        finally:
            self._active -= 1
            await _close(writer)

    @staticmethod
    async def _respond(writer: Writer, reason: str) -> None:
        with contextlib.suppress(Exception):
            writer.write(_refusal_response(reason))
            await writer.drain()

    async def _read_line(self, reader: asyncio.StreamReader) -> bytes:
        try:
            return await asyncio.wait_for(reader.readline(), self._bounds.idle_timeout)
        except TimeoutError:
            raise Refusal("idle_timeout") from None
        except ValueError:  # the stream limit: a line longer than any bound
            raise Refusal("request_too_large") from None

    async def _read_request_line(self, reader: asyncio.StreamReader) -> tuple[str, str]:
        line = await self._read_line(reader)
        if len(line) > self._bounds.max_request_line:
            raise Refusal("request_too_large")
        if not line.endswith(b"\n"):
            raise Refusal("bad_request")
        try:
            text = line.decode("utf-8").rstrip("\r\n")
        except UnicodeDecodeError:
            raise Refusal("bad_request") from None
        parts = text.split(" ")
        if len(parts) != 3 or parts[2] not in ("HTTP/1.0", "HTTP/1.1"):
            raise Refusal("bad_request")
        method, target, _ = parts
        if not _METHOD_RE.fullmatch(method) or not target or not target.isprintable():
            raise Refusal("bad_request")
        return method, target

    async def _read_headers(
        self, reader: asyncio.StreamReader
    ) -> list[tuple[str, str]]:
        headers: list[tuple[str, str]] = []
        total = 0
        while True:
            line = await self._read_line(reader)
            total += len(line)
            if total > self._bounds.max_header_bytes:
                raise Refusal("request_too_large")
            if not line.endswith(b"\n"):
                raise Refusal("bad_request")
            text = line.decode("latin-1").rstrip("\r\n")
            if not text:
                return headers
            if len(headers) >= self._bounds.max_header_lines:
                raise Refusal("request_too_large")
            name, sep, value = text.partition(":")
            if (
                not sep
                or not name
                or name != name.strip()
                or "\x00" in text
                or "\r" in text
            ):
                raise Refusal("bad_request")
            headers.append((name, value.strip()))

    async def _authorize(
        self, host: str, port: int, session: sessions.Session | None = None
    ) -> tuple[str, str]:
        """Return ``(pinned_ip, canonical_host)`` or raise the matching ``Refusal``."""
        allowlist = self._config.allowlist
        if allowlist is None:
            raise Refusal("allowlist_invalid")
        if port not in ALLOWED_PORTS:
            raise Refusal("bad_port")
        canonical = url_validator.canonicalize_host(host)
        if isinstance(canonical, url_validator.HostRejection):
            raise Refusal("bad_request")
        if not any(
            url_validator.hostname_matches(canonical.host, entry, allow_suffix=False)
            for entry in allowlist
        ):
            raise Refusal("not_allowlisted")
        if session is not None and canonical.host not in session.hosts:
            raise Refusal("not_allowlisted")
        # Path-free by construction: no request path or query ever reaches validate_url.
        scheme = "https" if port == 443 else "http"
        url = f"{scheme}://{_bracket(canonical.host)}:{port}/"
        try:
            ip, name = await url_validator.validate_url(
                url, blocked_domains=list(self._config.blocked_domains)
            )
        except url_validator.PrivateIPError:
            raise Refusal("private_ip") from None
        except url_validator.BlockedDomainError:
            raise Refusal("blocklisted") from None
        except ValueError as exc:
            if isinstance(exc.__cause__, socket.gaierror):
                raise Refusal("dns_failure") from None
            raise Refusal("bad_request") from None
        except Exception:
            raise Refusal("internal_error") from None
        return ip, name

    async def _open(
        self, ip: str, port: int, *, respond: bool
    ) -> tuple[asyncio.StreamReader, Writer]:
        try:
            return await asyncio.wait_for(
                self._connect(ip, port), self._bounds.connect_timeout
            )
        except TimeoutError:
            raise Refusal("connect_timeout", respond=respond) from None
        except OSError:
            raise Refusal("connect_failed", respond=respond) from None

    async def _run(
        self,
        reader: asyncio.StreamReader,
        writer: Writer,
        *,
        background: bool,
        bound: str | None = None,
    ) -> None:
        if not background and self._config.allowlist is None:
            raise Refusal("allowlist_invalid")
        if background:
            # Everything is refused as `background`, however malformed: the token
            # says which listener it was, not what was wrong with the request.
            try:
                method, target = await self._read_request_line(reader)
            except Refusal:
                raise Refusal("background") from None
            raise Refusal("background", host=_background_host(method, target))
        method, target = await self._read_request_line(reader)
        headers = await self._read_headers(reader)
        if bound is not None:
            session = None if self._table is None else self._table.live(bound)
            if session is None:
                raise Refusal("session_closed", session=bound)
        else:
            session = self._authenticate(headers)
        try:
            if method == "CONNECT":
                await self._connect_tunnel(reader, writer, target, session)
            else:
                await self._forward_plain(
                    reader, writer, method, target, headers, session
                )
        except Refusal as refusal:
            if session is not None and refusal.session is None:
                refusal.session = session.session_id
            raise

    def _authenticate(self, headers: list[tuple[str, str]]) -> sessions.Session | None:
        """The caller's session on a session listener, else ``None`` (no sessions)."""
        if self._table is None:
            return None
        credential = parse_basic_credential(headers)  # raises Challenge if absent
        if credential is None:
            raise Refusal("no_session")
        result = self._table.authenticate(*credential)
        if result.kind == "ok" and result.session is not None:
            return result.session
        raise Refusal("session_closed" if result.kind == "closed" else "no_session")

    # -- session bookkeeping ------------------------------------------------

    def _admit(
        self,
        session: sessions.Session | None,
        pair: tuple[Writer, Writer],
        *,
        respond: bool,
    ) -> None:
        """Log ``allow`` and register the tunnel, with no ``await`` in between.

        The liveness check and the registration are one synchronous step, so a
        revoke that was acknowledged before this runs is seen here, and one that
        runs later finds the tunnel registered and closes it.
        """
        if session is None or self._table is None:
            return
        if not self._table.is_live(session.session_id):
            raise Refusal("session_closed", respond=respond, session=session.session_id)
        self._tunnels.setdefault(session.session_id, set()).add(pair)

    def _forget(
        self, session: sessions.Session | None, pair: tuple[Writer, Writer]
    ) -> None:
        if session is None:
            return
        bucket = self._tunnels.get(session.session_id)
        if bucket is not None:
            bucket.discard(pair)
            if not bucket:
                del self._tunnels[session.session_id]

    @staticmethod
    def _log_allow(
        session: sessions.Session | None, name: str, ip: str, port: int
    ) -> None:
        if session is None:
            logger.info("allow host=%s ip=%s port=%d", name, ip, port)
        else:
            logger.info(
                "allow session=%s host=%s ip=%s port=%d",
                session.session_id,
                name,
                ip,
                port,
            )

    def close_session(self, session_id: str) -> int:
        """Close a session's listener (port mode) and every open tunnel of it.

        Returns how many tunnels there were. The listener closes first, so no
        new connection is accepted on it; one accepted earlier but not yet
        admitted meets ``_admit``'s liveness check.
        """
        self._close_listener(session_id)
        pairs = self._tunnels.pop(session_id, set())
        for cwriter, uwriter in pairs:
            _log_refusal("session_closed", session=session_id)
            with contextlib.suppress(Exception):
                cwriter.close()
            with contextlib.suppress(Exception):
                uwriter.close()
        return len(pairs)

    # -- port per session (spec 2 US-003) -----------------------------------

    async def _open_listener(self, session_id: str) -> dict[str, int]:
        """Open the session's own listener; the reply's ``port`` or ``slot``."""
        ports = self._session_ports
        allocator = self._allocator
        if ports is None or allocator is None:
            raise sessions.RegistryError("malformed", session_id)
        handler = functools.partial(self.handle_bound, session_id)
        for _ in range(8):  # a port taken by something else is burnt, not retried
            value = allocator.allocate()
            try:
                if ports.ports is not None:
                    server = await asyncio.start_server(
                        handler, host=ports.host, port=value, limit=_STREAM_LIMIT
                    )
                else:
                    server = await _start_unix(handler, ports.slot_path(value))
            except (OSError, ConfigError):
                allocator.release(value)
                continue
            self._listeners[session_id] = (server, value)
            return {"port": value} if ports.ports is not None else {"slot": value}
        raise sessions.RegistryError("no_port", session_id)

    def _close_listener(self, session_id: str) -> None:
        entry = self._listeners.pop(session_id, None)
        if entry is None:
            return
        server, value = entry
        server.close()
        if self._session_ports is not None and self._session_ports.ports is None:
            with contextlib.suppress(OSError):
                os.unlink(self._session_ports.slot_path(value))
        if self._allocator is not None:
            self._allocator.release(value)

    def expire_sessions(self) -> list[str]:
        """Lapse overdue leases and close their tunnels (the reaper's one step)."""
        if self._table is None:
            return []
        lapsed = self._table.expire()
        for session_id in lapsed:
            self.close_session(session_id)
        return lapsed

    # -- registration channel -----------------------------------------------

    async def handle_registry(
        self, reader: asyncio.StreamReader, writer: Writer
    ) -> None:
        """One signed JSON message per connection; one JSON line back."""
        error: sessions.RegistryError | None = None
        extra: dict[str, int] | None = None
        try:
            try:
                line = await asyncio.wait_for(reader.readline(), 5.0)
            except ValueError:  # longer than the stream limit
                raise sessions.RegistryError("oversize") from None
            except TimeoutError:
                return
            if self._table is None or self._registry_key is None:
                raise sessions.RegistryError("bad_mac")
            port_mode = self._session_ports is not None
            applied = sessions.apply_message(
                self._table,
                self._registry_key,
                line.rstrip(b"\r\n"),
                _canonical_entry,
                port_mode=port_mode,
            )
            if applied.op == "revoke":
                self.close_session(applied.session_id)  # before the ack is sent
            elif applied.op == "register" and port_mode:
                try:
                    extra = await self._open_listener(applied.session_id)
                except sessions.RegistryError:
                    self._table.revoke(applied.session_id)
                    raise
                if not self._table.is_live(applied.session_id):
                    # revoked while the listener was opening: close it again
                    self.close_session(applied.session_id)
                    raise sessions.RegistryError("unknown_session", applied.session_id)
            logger.info("registry ok op=%s session=%s", applied.op, applied.session_id)
        except sessions.RegistryError as exc:
            error = exc
            if exc.session_id is None:
                logger.info("registry refuse reason=%s", exc.reason)
            else:
                logger.info(
                    "registry refuse reason=%s session=%s", exc.reason, exc.session_id
                )
        except Exception:
            error = sessions.RegistryError("malformed")
            logger.info("registry refuse reason=%s", error.reason)
        finally:
            with contextlib.suppress(Exception):
                writer.write(sessions.reply(error, None if error else extra))
                await writer.drain()
            await _close(writer)

    async def _connect_tunnel(
        self,
        reader: asyncio.StreamReader,
        writer: Writer,
        target: str,
        session: sessions.Session | None = None,
    ) -> None:
        host, port = split_authority(target, default_port=None)
        ip, name = await self._authorize(host, port, session)
        first = b""
        if port == 443:
            # Reply first, read the client's first byte, and only then open the
            # upstream: plaintext on 443 is refused before any connection exists.
            writer.write(_ESTABLISHED)
            await writer.drain()
            try:
                first = await asyncio.wait_for(
                    reader.readexactly(1), self._bounds.idle_timeout
                )
            except TimeoutError:
                raise Refusal("idle_timeout", respond=False) from None
            except asyncio.IncompleteReadError:
                raise Refusal("bad_request", respond=False) from None
            if first[0] != TLS_HANDSHAKE_BYTE:
                raise Refusal("not_tls", respond=False)
            ureader, uwriter = await self._open(ip, port, respond=False)
        else:
            ureader, uwriter = await self._open(ip, port, respond=True)
        pair = (writer, uwriter)
        try:
            self._admit(session, pair, respond=port != 443)
            self._log_allow(session, name, ip, port)
            if port != 443:
                writer.write(_ESTABLISHED)
                await writer.drain()
            if first:
                uwriter.write(first)
                await uwriter.drain()
            await self._finish_tunnel(
                reader, writer, ureader, uwriter, sent=len(first), session=session
            )
        finally:
            self._forget(session, pair)
            await _close(uwriter)

    async def _forward_plain(
        self,
        reader: asyncio.StreamReader,
        writer: Writer,
        method: str,
        target: str,
        headers: list[tuple[str, str]],
        session: sessions.Session | None = None,
    ) -> None:
        host, port, path = parse_absolute_form(target)
        if port != 80:  # plaintext HTTP: 443 is for CONNECT, and TLS-first-byte checked
            raise Refusal("bad_port")
        ip, name = await self._authorize(host, port, session)
        ureader, uwriter = await self._open(ip, port, respond=True)
        pair = (writer, uwriter)
        try:
            self._admit(session, pair, respond=True)
            self._log_allow(session, name, ip, port)
            head = [f"{method} {path} HTTP/1.1", f"Host: {_bracket(name)}"]
            head += [
                f"{key}: {value}"
                for key, value in headers
                if key.lower() not in _DROPPED_FORWARD_HEADERS
            ]
            head.append("Connection: close")
            uwriter.write(("\r\n".join(head) + "\r\n\r\n").encode("latin-1", "replace"))
            await uwriter.drain()
            await self._finish_tunnel(
                reader, writer, ureader, uwriter, sent=0, session=session
            )
        finally:
            self._forget(session, pair)
            await _close(uwriter)

    async def _finish_tunnel(
        self,
        reader: asyncio.StreamReader,
        writer: Writer,
        ureader: asyncio.StreamReader,
        uwriter: Writer,
        *,
        sent: int,
        session: sessions.Session | None = None,
    ) -> None:
        reason = await self._tunnel(reader, writer, ureader, uwriter, sent=sent)
        if reason is not None:
            _log_refusal(
                reason, session=None if session is None else session.session_id
            )

    async def _tunnel(
        self,
        creader: asyncio.StreamReader,
        cwriter: Writer,
        ureader: asyncio.StreamReader,
        uwriter: Writer,
        *,
        sent: int,
    ) -> str | None:
        """Pump both directions; return the bound that ended it, or ``None``."""
        bounds = self._bounds
        loop = asyncio.get_running_loop()
        state = _TunnelState(sent, loop.time())

        async def pump(src: asyncio.StreamReader, dst: Writer) -> str | None:
            try:
                while True:
                    try:
                        data = await asyncio.wait_for(
                            src.read(_CHUNK), bounds.idle_timeout
                        )
                    except TimeoutError:
                        if loop.time() - state.last >= bounds.idle_timeout:
                            return "idle_timeout"
                        continue
                    if not data:
                        return None
                    state.last = loop.time()
                    state.bytes += len(data)
                    if state.bytes > bounds.max_tunnel_bytes:
                        return "byte_cap"
                    dst.write(data)
                    try:
                        await asyncio.wait_for(dst.drain(), bounds.idle_timeout)
                    except TimeoutError:
                        return "idle_timeout"
                    state.last = loop.time()
            except (ConnectionError, asyncio.IncompleteReadError):
                return None

        upstream_bound = asyncio.create_task(pump(creader, uwriter))
        downstream = asyncio.create_task(pump(ureader, cwriter))
        reason: str | None = None
        try:
            async with asyncio.timeout(bounds.max_lifetime):
                pending: set[asyncio.Task[str | None]] = {upstream_bound, downstream}
                while pending:
                    done, pending = await asyncio.wait(
                        pending, return_when=asyncio.FIRST_COMPLETED
                    )
                    for task in done:
                        outcome = task.result()
                        if outcome is not None:
                            reason = outcome
                        if outcome is not None or task is downstream:
                            pending = set()  # a bound hit, or the response is complete
                        elif uwriter.can_write_eof():
                            uwriter.write_eof()  # client finished sending; keep reading
        except TimeoutError:
            reason = "lifetime_exceeded"
        finally:
            for task in (upstream_bound, downstream):
                task.cancel()
            await asyncio.gather(upstream_bound, downstream, return_exceptions=True)
        return reason


# ---------------------------------------------------------------------------
# Listeners and entrypoint
# ---------------------------------------------------------------------------


def _prepare_unix_path(path: str) -> None:
    """Remove a stale socket; refuse to unlink anything that is not one."""
    try:
        mode = os.stat(path).st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(mode):
        raise ConfigError("socket path")
    os.unlink(path)


async def _start_unix(
    handler: Callable[[asyncio.StreamReader, Writer], Awaitable[None]], path: str
) -> asyncio.Server:
    _prepare_unix_path(path)
    server = await asyncio.start_unix_server(handler, path=path, limit=_STREAM_LIMIT)
    os.chmod(path, 0o660)
    return server


async def start_listeners(
    proxy: EgressProxy, listeners: Listeners
) -> list[asyncio.Server]:
    """Start exactly the configured listeners; TCP binds only the address given."""
    servers: list[asyncio.Server] = []
    if listeners.tcp:
        host, port = listeners.tcp
        servers.append(
            await asyncio.start_server(
                proxy.handle, host=host, port=port, limit=_STREAM_LIMIT
            )
        )
    if listeners.unix:
        servers.append(await _start_unix(proxy.handle, listeners.unix))
    if listeners.registry_unix:
        servers.append(
            await _start_unix(proxy.handle_registry, listeners.registry_unix)
        )
    if listeners.background_tcp:
        host, port = listeners.background_tcp
        servers.append(
            await asyncio.start_server(
                proxy.handle_background, host=host, port=port, limit=_STREAM_LIMIT
            )
        )
    if listeners.background_unix:
        servers.append(
            await _start_unix(proxy.handle_background, listeners.background_unix)
        )
    return servers


async def _serve_forever(env: Mapping[str, str]) -> None:
    config = config_from_env(env)
    listeners = listeners_from_env(env)
    if not listeners.any():
        raise ConfigError("no listener")
    if config.allowlist is None:
        logger.warning("startup allowlist_invalid: every request will be refused")
    if not listeners.sessions_enabled():
        if session_ports_from_env(env) is not None:
            raise ConfigError("session ports need the registry socket")
        servers = await start_listeners(EgressProxy(config), listeners)
        await asyncio.gather(*(server.serve_forever() for server in servers))
        return
    key = read_registry_key(_optional(env, "SPIKE_REGISTRY_KEY_FILE"))
    table = sessions.SessionTable(config.allowlist or ())
    proxy = EgressProxy(
        config,
        table=table,
        registry_key=key,
        session_ports=session_ports_from_env(env),
    )
    servers = await start_listeners(proxy, listeners)
    await asyncio.gather(
        _reap_forever(proxy), *(server.serve_forever() for server in servers)
    )


REAP_INTERVAL = 1.0


async def _reap_forever(proxy: EgressProxy) -> None:
    while True:
        await asyncio.sleep(REAP_INTERVAL)
        proxy.expire_sessions()


def read_registry_key(path: str | None) -> bytes:
    """The per-run registry key. Missing, unreadable or short: refuse to start."""
    if path is None:
        raise ConfigError("registry key")
    try:
        key = Path(path).read_bytes().strip()
    except OSError:
        raise ConfigError("registry key") from None
    if len(key) < sessions.MIN_KEY_BYTES:
        raise ConfigError("registry key")
    return key


def add_log_file(path: str) -> None:
    """Also write the proxy's own lines (the closed vocabulary only) to ``path``.

    Attached to this module's logger, not the root, so no other library's record
    can reach the file the canary reads.
    """
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setFormatter(logging.Formatter(_LOG_FORMAT))
    logger.addHandler(handler)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format=_LOG_FORMAT)
    # url_validator logs the URL at DEBUG; INFO keeps that line out of the output.
    logging.getLogger("url_validator").setLevel(logging.INFO)
    log_file = _optional(os.environ, "SPIKE_PROXY_LOG")
    if log_file is not None:
        add_log_file(log_file)
    try:
        asyncio.run(_serve_forever(os.environ))
    except ConfigError:
        sys.exit("egress proxy: invalid configuration")  # fixed text: no env values


if __name__ == "__main__":
    main()
