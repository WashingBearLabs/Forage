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

Runs as a script inside the proxy image (``python /app/proxy.py``), where
``url_validator.py`` sits beside it, and imports as
``spikes.browser_egress.proxy`` in the hermetic tests.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import os
import re
import socket
import stat
import sys
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Protocol

import url_validator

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
        "request_too_large",
    }
)
"""The closed set of ``refuse reason=`` tokens (spec 2 extends this one constant)."""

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

    def __init__(self, reason: str, *, respond: bool = True, host: str | None = None):
        super().__init__(reason)
        self.reason = reason if reason in REFUSE_REASONS else "internal_error"
        self.respond = respond
        self.host = host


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

    def any(self) -> bool:
        return any((self.tcp, self.unix, self.background_tcp, self.background_unix))


def _optional(env: Mapping[str, str], name: str) -> str | None:
    value = env.get(name, "").strip()
    return value or None


def listeners_from_env(env: Mapping[str, str]) -> Listeners:
    bind = _optional(env, "SPIKE_PROXY_BIND")
    background_bind = _optional(env, "SPIKE_PROXY_BACKGROUND_BIND")
    return Listeners(
        tcp=parse_bind(bind) if bind else None,
        unix=_optional(env, "SPIKE_PROXY_SOCKET"),
        background_tcp=parse_bind(background_bind) if background_bind else None,
        background_unix=_optional(env, "SPIKE_PROXY_BACKGROUND_SOCKET"),
    )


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


def _log_refusal(reason: str, host: str | None = None) -> None:
    if host is None:
        logger.info("refuse reason=%s", reason)
    else:
        logger.info("refuse reason=%s host=%s", reason, host)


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

    def __init__(self, config: ProxyConfig, connect: Connector = open_upstream) -> None:
        self._config = config
        self._bounds = config.bounds
        self._connect = connect
        self._active = 0

    @property
    def active_connections(self) -> int:
        return self._active

    async def handle(self, reader: asyncio.StreamReader, writer: Writer) -> None:
        await self._serve(reader, writer, background=False)

    async def handle_background(
        self, reader: asyncio.StreamReader, writer: Writer
    ) -> None:
        await self._serve(reader, writer, background=True)

    async def _serve(
        self, reader: asyncio.StreamReader, writer: Writer, *, background: bool
    ) -> None:
        if self._active >= self._bounds.max_connections:
            _log_refusal("busy")
            await self._respond(writer, "busy")
            await _close(writer)
            return
        self._active += 1
        try:
            await self._run(reader, writer, background=background)
        except Refusal as refusal:
            _log_refusal(refusal.reason, refusal.host)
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

    async def _authorize(self, host: str, port: int) -> tuple[str, str]:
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
        self, reader: asyncio.StreamReader, writer: Writer, *, background: bool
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
        if method == "CONNECT":
            await self._connect_tunnel(reader, writer, target)
        else:
            await self._forward_plain(reader, writer, method, target, headers)

    async def _connect_tunnel(
        self, reader: asyncio.StreamReader, writer: Writer, target: str
    ) -> None:
        host, port = split_authority(target, default_port=None)
        ip, name = await self._authorize(host, port)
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
            writer.write(_ESTABLISHED)
            await writer.drain()
        try:
            logger.info("allow host=%s ip=%s port=%d", name, ip, port)
            if first:
                uwriter.write(first)
                await uwriter.drain()
            await self._finish_tunnel(reader, writer, ureader, uwriter, sent=len(first))
        finally:
            await _close(uwriter)

    async def _forward_plain(
        self,
        reader: asyncio.StreamReader,
        writer: Writer,
        method: str,
        target: str,
        headers: list[tuple[str, str]],
    ) -> None:
        host, port, path = parse_absolute_form(target)
        if port != 80:  # plaintext HTTP: 443 is for CONNECT, and TLS-first-byte checked
            raise Refusal("bad_port")
        ip, name = await self._authorize(host, port)
        ureader, uwriter = await self._open(ip, port, respond=True)
        try:
            logger.info("allow host=%s ip=%s port=%d", name, ip, port)
            head = [f"{method} {path} HTTP/1.1", f"Host: {_bracket(name)}"]
            head += [
                f"{key}: {value}"
                for key, value in headers
                if key.lower() not in _DROPPED_FORWARD_HEADERS
            ]
            head.append("Connection: close")
            uwriter.write(("\r\n".join(head) + "\r\n\r\n").encode("latin-1", "replace"))
            await uwriter.drain()
            await self._finish_tunnel(reader, writer, ureader, uwriter, sent=0)
        finally:
            await _close(uwriter)

    async def _finish_tunnel(
        self,
        reader: asyncio.StreamReader,
        writer: Writer,
        ureader: asyncio.StreamReader,
        uwriter: Writer,
        *,
        sent: int,
    ) -> None:
        reason = await self._tunnel(reader, writer, ureader, uwriter, sent=sent)
        if reason is not None:
            _log_refusal(reason)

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
    servers = await start_listeners(EgressProxy(config), listeners)
    await asyncio.gather(*(server.serve_forever() for server in servers))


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
