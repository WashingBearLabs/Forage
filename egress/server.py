"""The proxy's server shell: listeners, the catch-all, extension points, shutdown.

Every accepted connection runs under one wrapper that turns an unexpected
``Exception`` into ``internal_error`` (type name only, never its text) and
treats ``CancelledError`` caused by ``ConnectionHandle.abort`` as a normal close.
Nothing here logs a host, a path, a header or exception text.

An allowed ``CONNECT`` is served by ``egress.tunnel`` and an allowed plain
request by ``egress.plain`` (``_serve_allowed`` is the seam).
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import inspect
import logging
import os
import re
import signal
import socket
import threading
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal

from egress.auth import Authenticator, ConnectionHandle, Refusal, SessionContext
from egress.bounds import Bounds, ListenerConfig
from egress.decide import decide
from egress.logs import install_loop_exception_handler, install_process_hooks
from egress.metrics import EgressMetrics
from egress.plain import serve_plain
from egress.request import (
    NoRequest,
    ProxyRequest,
    RequestRefusal,
    read_request,
    reader_limit,
)
from egress.resolve import Resolver
from egress.responses import refusal_response
from egress.sockets import bind_unix_socket, unlink_socket
from egress.tokens import TOKEN_STATUSES
from egress.tunnel import serve_connect
from egress.types import Allowed, EgressConfig, Pinned, Refused

_log = logging.getLogger("egress")

SHUTDOWN_BUDGET: Final = 3.0
BACKSTOP_SECONDS: Final = 4.5
CLOSE_GRACE_SECONDS: Final = 1.0
_DISCARD_CHUNK: Final = 4096

_FIELD_KEY: Final = re.compile(r"[a-z_]{1,32}")
_FIELD_VALUE: Final = re.compile(r"[a-z0-9_.-]{1,32}")

Handler = Callable[
    [asyncio.StreamReader, asyncio.StreamWriter, ConnectionHandle], Awaitable[None]
]
OpenUpstream = Callable[
    ..., Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]
]
Role = Literal["proxy", "background", "extension"]


async def _connect_scoped(sockaddr: tuple[Any, ...]) -> socket.socket:
    """Connect a non-blocking IPv6 socket to a 4-tuple, keeping its scope id.

    ``loop.sock_connect`` re-resolves the host and drops the scope, so the
    connect is done here.
    """
    loop = asyncio.get_running_loop()
    sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    try:
        sock.setblocking(False)
        err = sock.connect_ex(sockaddr)
        if err not in (0, errno.EINPROGRESS):
            raise OSError(err, os.strerror(err))
        if err != 0:
            done: asyncio.Future[None] = loop.create_future()

            def ready() -> None:
                if not done.done():
                    done.set_result(None)

            loop.add_writer(sock.fileno(), ready)
            try:
                await done
            finally:
                loop.remove_writer(sock.fileno())
            err = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
            if err:
                raise OSError(err, os.strerror(err))
    except BaseException:
        sock.close()
        raise
    return sock


def scoped_sockaddr(pin: Pinned) -> tuple[Any, ...]:
    """The numeric 4-tuple for an IPv6 pin with a scope id; never touches DNS."""
    infos = socket.getaddrinfo(
        f"{pin.ip}%{pin.scope_id}",
        pin.port,
        family=socket.AF_INET6,
        type=socket.SOCK_STREAM,
        flags=socket.AI_NUMERICHOST,
    )
    return tuple(infos[0][4])


async def default_open_upstream(
    pin: Pinned, *, timeout: float
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Connect to exactly the pinned numeric address.

    Raises ``TimeoutError`` or ``OSError``. Nothing is resolved by name, and the
    loop's default executor is never used.
    """
    async with asyncio.timeout(timeout):
        if pin.ip.version == 6 and pin.scope_id:
            sock = await _connect_scoped(scoped_sockaddr(pin))
            return await asyncio.open_connection(sock=sock)
        return await asyncio.open_connection(str(pin.ip), pin.port)


@dataclass(slots=True)
class _Conn:
    """Per-connection state the catch-all needs."""

    role: Role
    response_sent: bool = False
    ctx: SessionContext | None = None
    pending_held: bool = False
    open_held: bool = False


@dataclass(frozen=True, slots=True)
class _ListenerSpec:
    path: Path
    role: Role
    handler: Handler | None
    mode: int
    limit: int | None


class EgressServer:
    """The proxy shell. Build it, register extensions, then ``start()``."""

    def __init__(
        self,
        config: EgressConfig,
        listener_config: ListenerConfig,
        bounds: Bounds,
        *,
        authenticator: Authenticator,
        open_upstream: OpenUpstream,
        resolver: Resolver,
        metrics: EgressMetrics,
        overlay_keys: tuple[str, ...] | None = None,
    ) -> None:
        self._config = config
        self._listener_config = listener_config
        self._bounds = bounds
        self._authenticator = authenticator
        self._open_upstream = open_upstream
        self._resolver = resolver
        self._metrics = metrics
        self._overlay_keys = overlay_keys
        # Two caps, never queued: unauthenticated slots (and background
        # connections), then authenticated connections.
        self._pending = asyncio.Semaphore(bounds.max_pending)
        self._open = asyncio.Semaphore(bounds.max_connections)
        self._specs: list[_ListenerSpec] = [
            _ListenerSpec(
                Path(listener_config.socket_path), "proxy", None, 0o660, None
            ),
            _ListenerSpec(
                Path(listener_config.background_socket_path),
                "background",
                None,
                0o660,
                None,
            ),
        ]
        self._shutdown_callbacks: list[Callable[[], Awaitable[None] | None]] = []
        self._background_factories: list[Callable[[], Coroutine[Any, Any, None]]] = []
        self._field_providers: list[Callable[[], Mapping[str, str]]] = []
        self._tracked: set[ConnectionHandle] = set()
        self._servers: list[asyncio.Server] = []
        self._background_tasks: list[asyncio.Task[None]] = []
        self._bound_paths: list[Path] = []
        self._started = False
        self._stopping = False
        self._stopped = False
        self._backstop: threading.Timer | None = None

    # -- read-only views ---------------------------------------------------

    @property
    def listener_config(self) -> ListenerConfig:
        return self._listener_config

    @property
    def metrics(self) -> EgressMetrics:
        return self._metrics

    def tracked_handles(self) -> list[ConnectionHandle]:
        """A snapshot of every accepted connection's handle, for tests."""
        return list(self._tracked)

    # -- extension points --------------------------------------------------

    def _require_not_started(self) -> None:
        if self._started:
            raise RuntimeError("the server has already started")

    def add_listener(
        self,
        path: Path,
        handler: Handler,
        *,
        mode: int = 0o660,
        limit: int | None = None,
    ) -> None:
        self._require_not_started()
        self._specs.append(_ListenerSpec(path, "extension", handler, mode, limit))

    def on_shutdown(self, callback: Callable[[], Awaitable[None] | None]) -> None:
        self._require_not_started()
        self._shutdown_callbacks.append(callback)

    def add_background_task(
        self, factory: Callable[[], Coroutine[Any, Any, None]]
    ) -> None:
        self._require_not_started()
        self._background_factories.append(factory)

    def add_started_fields(self, provider: Callable[[], Mapping[str, str]]) -> None:
        self._require_not_started()
        self._field_providers.append(provider)

    # -- the startup line --------------------------------------------------

    def _started_line(self) -> str:
        cfg = self._config
        ports = "invalid" if not isinstance(cfg.ports, frozenset) else len(cfg.ports)
        overlay = "unset" if self._overlay_keys is None else len(self._overlay_keys)

        def onoff(value: bool) -> str:
            return "on" if value else "off"

        sw = cfg.switches
        fields = [
            f"hosts={cfg.hosts_label()}",
            f"ports={ports}",
            f"private={onoff(sw.private)}",
            f"loopback={onoff(sw.loopback)}",
            f"link_local={onoff(sw.link_local)}",
            f"metadata={onoff(sw.metadata)}",
            f"overlay={overlay}",
        ]
        for provider in self._field_providers:
            for key, value in provider().items():
                if not _FIELD_KEY.fullmatch(key) or not _FIELD_VALUE.fullmatch(value):
                    raise ValueError("started field outside the closed shape")
                fields.append(f"{key}={value}")
        return " ".join(fields)

    # -- lifecycle ---------------------------------------------------------

    async def start(self) -> None:
        """Bind every socket, start serving, then log the one startup line."""
        self._require_not_started()
        self._started = True
        socks: list[tuple[_ListenerSpec, socket.socket]] = []
        try:
            for spec in self._specs:
                socks.append((spec, bind_unix_socket(spec.path, spec.mode)))
                self._bound_paths.append(spec.path)
            line = self._started_line()
            for spec, sock in socks:
                self._servers.append(await self._serve_on(spec, sock))
            for factory in self._background_factories:
                self._background_tasks.append(
                    asyncio.get_running_loop().create_task(
                        self._run_background(factory)
                    )
                )
        except BaseException:
            await self._abandon(socks)
            raise
        _log.info("egress_started — %s", line)

    async def _abandon(self, socks: list[tuple[_ListenerSpec, socket.socket]]) -> None:
        for server in self._servers:
            server.close()
        for _, sock in socks:
            with contextlib.suppress(OSError):
                sock.close()
        for task in self._background_tasks:
            task.cancel()
        for path in self._bound_paths:
            unlink_socket(path)
        self._resolver.close()

    async def _serve_on(
        self, spec: _ListenerSpec, sock: socket.socket
    ) -> asyncio.Server:
        limit = spec.limit if spec.limit is not None else reader_limit(self._bounds)

        async def on_connect(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            await self._connection(reader, writer, spec)

        return await asyncio.start_unix_server(on_connect, sock=sock, limit=limit)

    async def _run_background(
        self, factory: Callable[[], Coroutine[Any, Any, None]]
    ) -> None:
        try:
            await factory()
        except Exception as exc:
            _log.error("internal_error type=%s", type(exc).__name__)
            self._metrics.record_refusal("internal_error")

    def spawn(
        self, handle: ConnectionHandle, coro: Coroutine[Any, Any, None]
    ) -> asyncio.Task[None]:
        """Run a task for a connection; an unexpected error aborts that connection."""

        async def guarded() -> None:
            try:
                await coro
            except Exception as exc:
                _log.error("internal_error type=%s", type(exc).__name__)
                handle.abort("internal_error")

        return asyncio.get_running_loop().create_task(guarded())

    # -- one connection ----------------------------------------------------

    async def _connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        spec: _ListenerSpec,
    ) -> None:
        handle = ConnectionHandle(writer.transport)
        task = asyncio.current_task()
        if task is not None:
            handle.bind_task(task)
        self._tracked.add(handle)
        conn = _Conn(role=spec.role)
        if self._stopping:
            handle.abort()
        try:
            try:
                await self._dispatch(reader, writer, handle, conn, spec)
            except Exception as exc:
                await self._internal_error(exc, reader, writer, handle, conn)
        except asyncio.CancelledError:
            if not handle.aborted:
                raise
        finally:
            self._finish(handle, conn, writer)

    async def _dispatch(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        handle: ConnectionHandle,
        conn: _Conn,
        spec: _ListenerSpec,
    ) -> None:
        if spec.role in ("proxy", "background"):
            if self._pending.locked():
                # Refused without reading the head: no slot, no queue.
                await self._refuse(reader, writer, handle, conn, "busy", 503)
                return
            await self._pending.acquire()  # unlocked, so it never suspends
            conn.pending_held = True
            self._metrics.adjust_active("pending", 1)
        if spec.role == "proxy":
            await self._proxy_connection(reader, writer, handle, conn)
        elif spec.role == "background":
            await self._background_connection(reader, writer, handle, conn)
        elif spec.handler is not None:
            await spec.handler(reader, writer, handle)

    def _finish(
        self, handle: ConnectionHandle, conn: _Conn, writer: asyncio.StreamWriter
    ) -> None:
        """Synchronous on purpose: nothing here can be cancelled halfway."""
        reason = handle.abort_reason
        if reason is not None:
            self._metrics.record_refusal(reason)
            _log.info(
                "close reason=%s session=%s kind=%s",
                reason,
                handle.session_id or "-",
                handle.kind or "-",
            )
        self._release_slots(conn)
        ctx = conn.ctx
        if ctx is not None:
            try:
                ctx.release(handle)
            except Exception as exc:
                _log.error("internal_error type=%s", type(exc).__name__)
                self._metrics.record_refusal("internal_error")
        self._tracked.discard(handle)
        with contextlib.suppress(Exception):
            writer.close()

    def _release_pending(self, conn: _Conn) -> None:
        if conn.pending_held:
            conn.pending_held = False
            self._pending.release()
            self._metrics.adjust_active("pending", -1)

    def _release_slots(self, conn: _Conn) -> None:
        self._release_pending(conn)
        if conn.open_held:
            conn.open_held = False
            self._open.release()
            self._metrics.adjust_active("open", -1)

    async def _internal_error(
        self,
        exc: Exception,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        handle: ConnectionHandle,
        conn: _Conn,
    ) -> None:
        _log.error("internal_error type=%s", type(exc).__name__)
        self._metrics.record_refusal("internal_error")
        if conn.role == "extension":
            return
        if conn.response_sent:
            _log.info(
                "close reason=internal_error session=%s kind=%s",
                handle.session_id or "-",
                handle.kind or "-",
            )
            return
        with contextlib.suppress(Exception):
            await self._write_refusal(reader, writer, conn, "internal_error", 500)

    # -- refusals ----------------------------------------------------------

    async def _write_refusal(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        conn: _Conn,
        token: str,
        status: int,
        *,
        challenge: bool = False,
    ) -> None:
        """Send the response, drain, then discard input so the peer reads it all.

        Closing an AF_UNIX socket that holds unread data resets the peer, which
        would lose the response.
        """
        conn.response_sent = True
        writer.write(refusal_response(token, status, challenge=challenge))
        with contextlib.suppress(TimeoutError, OSError):
            async with asyncio.timeout(CLOSE_GRACE_SECONDS):
                await writer.drain()
                remaining = self._bounds.max_request_line
                while remaining > 0:
                    chunk = await reader.read(min(remaining, _DISCARD_CHUNK))
                    if not chunk:
                        break
                    remaining -= len(chunk)

    async def _refuse(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        handle: ConnectionHandle,
        conn: _Conn,
        token: str,
        status: int,
        *,
        challenge: bool = False,
        exc_type: str | None = None,
    ) -> None:
        if token == "internal_error":
            _log.error("internal_error type=%s", exc_type or "none")
        elif challenge:
            _log.info("challenge reason=%s", token)
        elif handle.session_id is not None:
            _log.info("refuse reason=%s session=%s", token, handle.session_id)
        else:
            _log.info("refuse reason=%s", token)
        self._metrics.record_refusal(token)
        await self._write_refusal(
            reader, writer, conn, token, status, challenge=challenge
        )

    async def _background_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        handle: ConnectionHandle,
        conn: _Conn,
    ) -> None:
        self._metrics.record_connection("background")
        await self._refuse(reader, writer, handle, conn, "background", 403)

    # -- the proxy listener ------------------------------------------------

    async def _proxy_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        handle: ConnectionHandle,
        conn: _Conn,
    ) -> None:
        request = await read_request(reader, self._bounds)
        if isinstance(request, NoRequest):
            self._metrics.record_outcome("client_gone")
            return
        if isinstance(request, RequestRefusal):
            await self._refuse(
                reader, writer, handle, conn, request.token, request.status
            )
            return
        handle.kind = "connect" if request.method == "CONNECT" else "plain"
        self._metrics.record_connection(handle.kind)
        outcome = self._authenticator.authenticate(request.headers)
        if isinstance(outcome, Refusal):
            await self._refuse(
                reader,
                writer,
                handle,
                conn,
                outcome.token,
                outcome.status,
                challenge=outcome.challenge,
            )
            return
        conn.ctx = outcome
        handle.session_id = outcome.session_id
        self._release_pending(conn)
        if self._open.locked():
            await self._refuse(reader, writer, handle, conn, "busy", 503)
            return
        await self._open.acquire()  # unlocked, so it never suspends
        conn.open_held = True
        self._metrics.adjust_active("open", 1)
        decision = await decide(
            request.host,
            request.port,
            self._config,
            self._resolver,
            session_denied=outcome.denied_hosts,
        )
        if isinstance(decision, Refused):
            status = min(TOKEN_STATUSES[decision.reason])
            await self._refuse(
                reader,
                writer,
                handle,
                conn,
                decision.reason,
                status,
                exc_type=decision.exc_type,
            )
            return
        await self._serve_allowed(reader, writer, handle, conn, request, decision)

    async def _serve_allowed(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        handle: ConnectionHandle,
        conn: _Conn,
        request: ProxyRequest,
        allowed: Allowed,
    ) -> None:
        """CONNECT tunnels (US-007) and one plain request (US-008)."""
        ctx = conn.ctx
        if ctx is None:
            await self._refuse(reader, writer, handle, conn, "connect_failed", 502)
            return

        async def refuse(token: str, status: int, challenge: bool) -> None:
            await self._refuse(
                reader, writer, handle, conn, token, status, challenge=challenge
            )

        def response_sent() -> None:
            conn.response_sent = True

        try:
            if request.method == "CONNECT":
                await serve_connect(
                    reader,
                    writer,
                    handle,
                    ctx,
                    allowed,
                    bounds=self._bounds,
                    metrics=self._metrics,
                    open_upstream=self._open_upstream,
                    refuse=refuse,
                    on_response_sent=response_sent,
                )
            else:
                await serve_plain(
                    reader,
                    writer,
                    handle,
                    ctx,
                    request,
                    allowed,
                    bounds=self._bounds,
                    metrics=self._metrics,
                    open_upstream=self._open_upstream,
                    refuse=refuse,
                    on_response_sent=response_sent,
                )
        finally:
            conn.ctx = None  # the serving function released it

    # -- shutdown ----------------------------------------------------------

    async def shutdown(self) -> None:
        """Stop within the budget: close, callbacks, abort, cancel, wait."""
        if self._stopped:
            return
        self._stopped = True
        self._stopping = True
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(SHUTDOWN_BUDGET):
                for server in self._servers:
                    server.close()
                for callback in self._shutdown_callbacks:
                    try:
                        result = callback()
                        if inspect.isawaitable(result):
                            await result
                    except Exception as exc:
                        _log.error("internal_error type=%s", type(exc).__name__)
                handles = list(self._tracked)
                for handle in handles:
                    handle.abort()
                for task in self._background_tasks:
                    task.cancel()
                tasks: list[asyncio.Future[Any]] = [
                    *self._background_tasks,
                    *(h.task for h in handles if h.task is not None),
                ]
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
                for server in self._servers:
                    await server.wait_closed()
        self._resolver.close()
        for path in self._bound_paths:
            unlink_socket(path)
        _log.info("egress_stopped")

    def _force_exit(self) -> None:
        """The backstop: runs on a thread, so it fires even if the loop is wedged."""
        for path in self._bound_paths:
            with contextlib.suppress(Exception):
                unlink_socket(path)
        _log.warning("egress_stopped forced")
        logging.shutdown()
        os._exit(1)

    def _arm_backstop(self) -> None:
        timer = threading.Timer(BACKSTOP_SECONDS, self._force_exit)
        timer.daemon = True
        self._backstop = timer
        timer.start()

    async def run_until_signal(self, on_ready: Callable[[], None] | None = None) -> int:
        """Serve until SIGTERM or SIGINT, then shut down. Returns the exit code."""
        loop = asyncio.get_running_loop()
        stop = asyncio.Event()

        def on_signal() -> None:
            self._arm_backstop()
            stop.set()

        def on_error() -> None:
            self._metrics.record_refusal("internal_error")

        install_loop_exception_handler(loop, on_error)
        install_process_hooks(on_error)
        signals = (signal.SIGTERM, signal.SIGINT)
        for sig in signals:
            loop.add_signal_handler(sig, on_signal)
        try:
            await self.start()
            if on_ready is not None:
                on_ready()
            await stop.wait()
            await self.shutdown()
        finally:
            for sig in signals:
                loop.remove_signal_handler(sig)
            if self._backstop is not None:
                self._backstop.cancel()
        return 0
