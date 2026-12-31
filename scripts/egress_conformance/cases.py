"""The conformance case functions.

Each case returns ``None`` when the proxy behaved as the registry expects, or the
*observed* token: a status code, a refusal token or a short closed word. A case
never returns a body, a credential or the key. The runner turns the return value
into one token line and a raised exception into ``fail:<case>:internal``.

Imports ``egress.*`` (the code under test, resolved from the image) and so is not
runner-side: only ``registry``, ``check_tokens`` and ``netns`` are stdlib-only.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Final, cast

from egress.registry_client import EgressRegistryClient, EgressRegistryError
from egress.registry_protocol import SessionCredential
from pipeline import session_policy
from pipeline.session_policy import (
    SCHEMA_VERSION,
    Origin,
    OriginSets,
    SessionPolicy,
)
from scripts.egress_conformance import netns
from scripts.egress_conformance.registry import (
    EXPECTED,
    LAN_TARGET,
    PLAIN_BODY,
    owned_by,
)

SESSION_DENIED_HOST: Final = "session-denied.test"
OPERATOR_DENIED_HOST: Final = "denied.test"
TLS_HEADER: Final = bytes.fromhex("1603010005")
TLS_PAYLOAD: Final = TLS_HEADER + b"hello"
LEASE_SECONDS: Final = 300
CHALLENGE: Final = 'Basic realm="forage-egress"'

_TOKEN: Final = re.compile(r"[a-z0-9_]{1,40}")

Case = Callable[[], Awaitable[str | None]]


@dataclass(frozen=True)
class Endpoints:
    """Where the proxies are. The key is never printed (``repr=False``)."""

    proxy_sock: str
    background_sock: str
    registry_sock: str
    key: bytes = field(repr=False)
    proxy_b_sock: str | None = None
    registry_b_sock: str | None = None
    admin_b_sock: str | None = None
    timeout: float = 5.0


@dataclass(frozen=True)
class Head:
    status: int
    token: str | None
    challenge: str | None

    @property
    def observed(self) -> str:
        return str(self.status) if self.token is None else f"{self.status}:{self.token}"


def parse_head(raw: bytes) -> Head:
    """Read a response head; a malformed one is status 0."""
    lines = raw.decode("latin-1").split("\r\n")
    parts = lines[0].split(" ", 2)
    status = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    token: str | None = None
    challenge: str | None = None
    for line in lines[1:]:
        name, _, value = line.partition(":")
        if name.lower() == "x-egress-refused" and _TOKEN.fullmatch(value.strip()):
            token = value.strip()
        elif name.lower() == "proxy-authenticate":
            challenge = value.strip()
    return Head(status, token, challenge)


def connect_request(host_port: str, authorization: str | None = None) -> bytes:
    lines = [f"CONNECT {host_port} HTTP/1.1", f"Host: {host_port}"]
    if authorization is not None:
        lines.append(f"Proxy-Authorization: {authorization}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")


def _snapshot() -> SessionPolicy:
    return SessionPolicy(
        schema_version=SCHEMA_VERSION,
        origin_sets=OriginSets(
            read=frozenset({Origin.parse(f"https://{LAN_TARGET}")}), act=frozenset()
        ),
        denied_hosts=frozenset({SESSION_DENIED_HOST}),
        fail_closed=False,
        threshold=0.5,
    )


def evaluate_group_isolation(
    attempts: Mapping[str, Callable[[], object]],
) -> str | None:
    """``None`` when every attempt raises ``PermissionError``, else which did not."""
    for name, attempt in attempts.items():
        try:
            attempt()
        except PermissionError:
            continue
        except Exception:  # the path is missing or refused otherwise: not proven
            return f"{name}:error"
        return name
    return None


def group_attempts(
    proxy_sock: str, registry_sock: str, key_file: str
) -> dict[str, Callable[[], object]]:
    def connect(path: str) -> Callable[[], object]:
        def attempt() -> object:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(2.0)
                sock.connect(path)
            return None

        return attempt

    def open_key() -> object:
        os.close(os.open(key_file, os.O_RDONLY))
        return None

    return {
        "proxy-connect": connect(proxy_sock),
        "registry-connect": connect(registry_sock),
        "key-open": open_key,
    }


def evaluate_allowlist_invalid(head: Head, admin: object) -> str | None:
    """The refusal and the admin status that an invalid allowlist must produce."""
    expected = EXPECTED["allowlist-invalid"]
    if head.status != expected.status or head.token != expected.token:
        return head.observed
    if not isinstance(admin, dict):
        return "admin_bad"
    document = cast(dict[str, object], admin)
    reasons = document.get("degraded_reasons")
    if document.get("status") != "degraded":
        return "admin_not_degraded"
    if not isinstance(reasons, list) or "allowlist_invalid" not in reasons:
        return "admin_reason"
    return None


def _closed(value: object) -> bool:
    return isinstance(value, str) and _TOKEN.fullmatch(value) is not None


class Conformance:
    """The stand-in's cases, bound to one set of endpoints."""

    def __init__(self, endpoints: Endpoints) -> None:
        self._ep = endpoints
        self._client = EgressRegistryClient(
            endpoints.registry_sock, endpoints.key, timeout=endpoints.timeout
        )
        self._credential: SessionCredential | None = None

    # -- plumbing ----------------------------------------------------------

    async def _register(self) -> SessionCredential:
        return await self._client.register(_snapshot(), LEASE_SECONDS)

    async def _session(self) -> SessionCredential:
        if self._credential is None:
            self._credential = await self._register()
        return self._credential

    async def _open(
        self, sock: str
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        return await asyncio.wait_for(
            asyncio.open_unix_connection(sock), self._ep.timeout
        )

    async def _head(self, reader: asyncio.StreamReader) -> Head:
        raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), self._ep.timeout)
        return parse_head(raw)

    async def _exchange(self, sock: str, request: bytes) -> Head:
        reader, writer = await self._open(sock)
        try:
            writer.write(request)
            await writer.drain()
            return await self._head(reader)
        finally:
            writer.close()

    async def _refusal(
        self, name: str, request: bytes, sock: str | None = None
    ) -> str | None:
        head = await self._exchange(sock or self._ep.proxy_sock, request)
        expected = EXPECTED[name]
        if head.status == expected.status and head.token == expected.token:
            return None
        return head.observed

    async def _connect_refusal(self, name: str, host_port: str) -> str | None:
        cred = await self._session()
        return await self._refusal(
            name, connect_request(host_port, cred.proxy_authorization())
        )

    async def _tunnel(
        self, host_port: str, cred: SessionCredential
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter, Head]:
        reader, writer = await self._open(self._ep.proxy_sock)
        writer.write(connect_request(host_port, cred.proxy_authorization()))
        await writer.drain()
        return reader, writer, await self._head(reader)

    async def _echo(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> bytes:
        writer.write(TLS_PAYLOAD)
        await writer.drain()
        return await asyncio.wait_for(
            reader.readexactly(len(TLS_PAYLOAD)), self._ep.timeout
        )

    # -- allowed -----------------------------------------------------------

    async def private_allowed(self) -> str | None:
        cred = await self._session()
        reader, writer, head = await self._tunnel(f"{LAN_TARGET}:443", cred)
        try:
            if head.status != 200:
                return head.observed
            return None if await self._echo(reader, writer) == TLS_PAYLOAD else "echo"
        finally:
            writer.close()

    async def plain_allowed(self) -> str | None:
        cred = await self._session()
        request = (
            f"GET http://{LAN_TARGET}/ HTTP/1.1\r\nHost: {LAN_TARGET}\r\n"
            f"Proxy-Authorization: {cred.proxy_authorization()}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        reader, writer = await self._open(self._ep.proxy_sock)
        try:
            writer.write(request)
            await writer.drain()
            data = await asyncio.wait_for(reader.read(), self._ep.timeout)
        finally:
            writer.close()
        head, _, body = data.partition(b"\r\n\r\n")
        parsed = parse_head(head + b"\r\n\r\n")
        if parsed.status != 200:
            return parsed.observed
        return None if body == PLAIN_BODY else "body"

    # -- destination refusals ---------------------------------------------

    async def loopback_refused(self) -> str | None:
        return await self._connect_refusal("loopback-refused", "127.0.0.1:443")

    async def localhost_refused(self) -> str | None:
        return await self._connect_refusal("localhost-refused", "localhost:443")

    async def mapped_loopback_refused(self) -> str | None:
        return await self._connect_refusal(
            "mapped-loopback-refused", "[::ffff:127.0.0.1]:443"
        )

    async def metadata_refused(self) -> str | None:
        return await self._get_refusal("metadata-refused", "169.254.169.254")

    async def metadata_name_refused(self) -> str | None:
        # Only the token is checked here. That the name is refused *before DNS* is
        # proven by the policy's unit tests, with a resolver stub that fails if called.
        return await self._get_refusal(
            "metadata-name-refused", "metadata.google.internal"
        )

    async def _get_refusal(self, name: str, host: str) -> str | None:
        cred = await self._session()
        request = (
            f"GET http://{host}/ HTTP/1.1\r\nHost: {host}\r\n"
            f"Proxy-Authorization: {cred.proxy_authorization()}\r\n\r\n"
        ).encode("ascii")
        return await self._refusal(name, request)

    async def link_local_refused(self) -> str | None:
        return await self._connect_refusal("link-local-refused", "169.254.1.1:443")

    async def unspecified_refused(self) -> str | None:
        return await self._connect_refusal("unspecified-refused", "0.0.0.0:443")

    async def multicast_refused(self) -> str | None:
        return await self._connect_refusal("multicast-refused", "224.0.0.1:443")

    async def bad_port(self) -> str | None:
        return await self._connect_refusal("bad-port", f"{LAN_TARGET}:22")

    async def denied_operator(self) -> str | None:
        return await self._connect_refusal(
            "denied-operator", f"{OPERATOR_DENIED_HOST}:443"
        )

    async def denied_session(self) -> str | None:
        return await self._connect_refusal(
            "denied-session", f"{SESSION_DENIED_HOST}:443"
        )

    async def use_connect(self) -> str | None:
        cred = await self._session()
        request = (
            f"GET https://{LAN_TARGET}/ HTTP/1.1\r\nHost: {LAN_TARGET}\r\n"
            f"Proxy-Authorization: {cred.proxy_authorization()}\r\n\r\n"
        ).encode("ascii")
        return await self._refusal("use-connect", request)

    async def not_tls(self) -> str | None:
        # After the 200 the refusal is a log line and a counter, never a response.
        cred = await self._session()
        reader, writer, head = await self._tunnel(f"{LAN_TARGET}:443", cred)
        try:
            if head.status != 200:
                return head.observed
            writer.write(b"GET /")
            await writer.drain()
            try:
                data = await asyncio.wait_for(reader.read(), self._ep.timeout)
            except TimeoutError:
                return "open"
            return None if data == b"" else "echo"
        finally:
            writer.close()

    # -- credentials and sessions -----------------------------------------

    async def no_credential_407(self) -> str | None:
        head = await self._exchange(
            self._ep.proxy_sock, connect_request(f"{LAN_TARGET}:443")
        )
        expected = EXPECTED["no-credential-407"]
        if (head.status, head.token) != (expected.status, expected.token):
            return head.observed
        return None if head.challenge == CHALLENGE else "challenge"

    async def bad_credential(self) -> str | None:
        cred = await self._session()
        wrong = SessionCredential(cred.id, "x" * 43, cred.expires_at)
        return await self._refusal(
            "bad-credential",
            connect_request(f"{LAN_TARGET}:443", wrong.proxy_authorization()),
        )

    async def revoked(self) -> str | None:
        cred = await self._register()
        reader, writer, head = await self._tunnel(f"{LAN_TARGET}:443", cred)
        try:
            if head.status != 200:
                return head.observed
            if await self._echo(reader, writer) != TLS_PAYLOAD:
                return "echo"
            await self._client.revoke(cred.id)
            try:
                data = await asyncio.wait_for(reader.read(1), self._ep.timeout)
            except TimeoutError:
                return "tunnel_open"
            if data != b"":
                return "tunnel_data"
        finally:
            writer.close()
        return await self._refusal(
            "revoked", connect_request(f"{LAN_TARGET}:443", cred.proxy_authorization())
        )

    async def replay(self) -> str | None:
        line = self._client.build_line(
            "register",
            lease=LEASE_SECONDS,
            snapshot=json.loads(session_policy.serialise(_snapshot())),
        )
        first = await self._client.send_line(line)
        if first.get("ok") is not True:
            return "first_refused"
        second = await self._client.send_line(line)
        reason = second.get("reason")
        if second.get("ok") is not False:
            return "accepted"
        if reason == EXPECTED["replay"].token:
            return None
        return reason if isinstance(reason, str) and _closed(reason) else "other"

    async def background_refused(self) -> str | None:
        return await self._refusal(
            "background-refused",
            connect_request(f"{LAN_TARGET}:443"),
            sock=self._ep.background_sock,
        )

    # -- the second proxy --------------------------------------------------

    async def allowlist_invalid(self) -> str | None:
        ep = self._ep
        if not (ep.proxy_b_sock and ep.registry_b_sock and ep.admin_b_sock):
            return "not_configured"
        # Proxy B authenticates before it decides, so it needs a session first.
        client = EgressRegistryClient(ep.registry_b_sock, ep.key, timeout=ep.timeout)
        cred = await client.register(_snapshot(), LEASE_SECONDS)
        head = await self._exchange(
            ep.proxy_b_sock,
            connect_request(f"{LAN_TARGET}:443", cred.proxy_authorization()),
        )
        reader, writer = await self._open(ep.admin_b_sock)
        try:
            writer.write(b"GET /status HTTP/1.1\r\nHost: admin\r\n\r\n")
            await writer.drain()
            data = await asyncio.wait_for(reader.read(), ep.timeout)
        finally:
            writer.close()
        _, _, body = data.partition(b"\r\n\r\n")
        try:
            document: object = json.loads(body)
        except ValueError:
            document = None
        return evaluate_allowlist_invalid(head, document)

    # -- container-only ----------------------------------------------------

    async def no_route(self) -> str | None:
        return netns.check_no_route()

    async def group_isolation(self, key_file: str) -> str | None:
        ep = self._ep
        return evaluate_group_isolation(
            group_attempts(ep.proxy_sock, ep.registry_sock, key_file)
        )

    def cases(self) -> dict[str, Case]:
        names = owned_by("standin")
        return {name: getattr(self, name.replace("-", "_")) for name in names}


def token_line(name: str, observed: str | None) -> str:
    return f"ok:{name}" if observed is None else f"fail:{name}:{observed}"


async def run_cases(
    cases: Mapping[str, Case], names: tuple[str, ...] | None = None
) -> list[str]:
    """Run every selected case, in order, even when one fails or raises."""
    lines: list[str] = []
    for name in names if names is not None else tuple(cases):
        try:
            observed = await cases[name]()
        except EgressRegistryError as error:
            observed = error.reason if _closed(error.reason) else "internal"
        except Exception:
            observed = "internal"
        lines.append(token_line(name, observed))
    return lines
