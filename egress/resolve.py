"""Name resolution on a bounded pool of daemon threads, and address pinning.

Neither ``Resolver`` nor ``resolve_and_pin`` logs anything: no host, no
address and no exception text. The caller logs the returned token.

Admission is bounded too: at most ``max_pending`` lookups may be queued or
running at once. A stalled upstream DNS server can wedge every worker inside
``getaddrinfo``; without the bound each new request would add one more queued
job for as long as the stall lasts. A request over the bound is refused at once
as ``dns_timeout`` (the lookup could not finish in time) rather than queued.

Known limit: the connection goes to one pinned address. There is no fallback
to the next answer.
"""

from __future__ import annotations

import asyncio
import queue
import socket
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import Future
from ipaddress import IPv4Address, IPv6Address, ip_address
from typing import Final

from egress.addresses import classify, permitted
from egress.types import (
    AddressClass,
    AddressClassSwitches,
    Pinned,
    Refused,
    RefuseReason,
    ResolvedAddress,
)
from url_validator import CanonicalHost

LookupFn = Callable[[str, int], Sequence[tuple[str, int]]]

_STOP: Final = object()

_REFUSAL_RANK: Final[tuple[tuple[AddressClass, RefuseReason], ...]] = (
    ("metadata", "address_metadata"),
    ("unspecified", "address_unspecified"),
    ("multicast", "address_multicast"),
    ("reserved", "address_reserved"),
    ("loopback", "address_loopback"),
    ("link_local", "address_link_local"),
    ("private", "address_private"),
)


def default_lookup(host: str, port: int) -> Sequence[tuple[str, int]]:
    """Resolve *host* with ``getaddrinfo``; blocking."""
    infos = socket.getaddrinfo(
        host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP
    )
    answers: list[tuple[str, int]] = []
    for family, _type, _proto, _canon, sockaddr in infos:
        fields: tuple[object, ...] = tuple(sockaddr)
        text = str(fields[0]).split("%", 1)[0]
        scope = 0
        if family == socket.AF_INET6 and len(fields) > 3:
            scope = int(str(fields[3]))
        answers.append((text, scope))
    return answers


class ResolverBusyError(Exception):
    """Every admission slot is taken; the lookup was not queued."""


class _Job:
    __slots__ = ("args", "fn", "future")

    def __init__(
        self,
        fn: LookupFn,
        args: tuple[str, int],
        future: Future[Sequence[tuple[str, int]]],
    ) -> None:
        self.fn = fn
        self.args = args
        self.future = future


class Resolver:
    """A pool of ``max_concurrency`` daemon threads running blocking lookups.

    At most ``max_pending`` lookups (default four per worker) are admitted at
    once, counting both queued and running ones. Create one per process and
    ``close()`` it on shutdown.
    """

    def __init__(
        self,
        lookup: LookupFn = default_lookup,
        *,
        max_concurrency: int = 16,
        max_pending: int | None = None,
    ) -> None:
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be at least 1")
        pending = 4 * max_concurrency if max_pending is None else max_pending
        if pending < max_concurrency:
            raise ValueError("max_pending must be at least max_concurrency")
        self._max_pending = pending
        self._pending = 0
        self._lookup = lookup
        self._queue: queue.SimpleQueue[_Job | object] = queue.SimpleQueue()
        self._lock = threading.Lock()
        self._closed = False
        self._workers = [
            threading.Thread(target=self._work, name="egress-resolver", daemon=True)
            for _ in range(max_concurrency)
        ]
        for worker in self._workers:
            worker.start()

    def _work(self) -> None:
        while True:
            job = self._queue.get()
            if job is _STOP:
                return
            if not isinstance(job, _Job):
                continue
            try:
                if not job.future.set_running_or_notify_cancel():
                    continue
                try:
                    result = job.fn(*job.args)
                except BaseException as exc:
                    job.future.set_exception(exc)
                else:
                    job.future.set_result(result)
            finally:
                with self._lock:
                    self._pending -= 1

    @property
    def pending(self) -> int:
        """Lookups admitted and not yet finished (queued plus running)."""
        with self._lock:
            return self._pending

    def close(self) -> None:
        """Stop accepting work and release every idle worker. Idempotent."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for _ in self._workers:
                self._queue.put(_STOP)

    async def _run(
        self, host: str, port: int, remaining: float
    ) -> list[tuple[str, int]]:
        future: Future[Sequence[tuple[str, int]]] = Future()
        with self._lock:
            if self._closed:
                raise RuntimeError("resolver is closed")
            if self._pending >= self._max_pending:
                raise ResolverBusyError
            self._pending += 1
            self._queue.put(_Job(self._lookup, (host, port), future))
        try:
            answers = await asyncio.wait_for(
                asyncio.wrap_future(future), max(remaining, 0.0)
            )
        except BaseException:
            future.cancel()
            raise
        return list(answers)

    async def resolve_and_pin(
        self,
        host: CanonicalHost,
        port: int,
        switches: AddressClassSwitches,
        *,
        timeout: float,
    ) -> tuple[list[ResolvedAddress], Pinned] | Refused:
        """Resolve *host*, classify every answer, and pin one address."""
        deadline = time.monotonic() + timeout
        addresses: list[ResolvedAddress]
        if host.kind in ("ipv4", "ipv6"):
            literal = host.address
            if literal is None:
                return Refused("dns_failure")
            addresses = [ResolvedAddress(literal, 0)]
        else:
            try:
                answers = await self._run(host.host, port, deadline - time.monotonic())
            except (TimeoutError, ResolverBusyError):
                return Refused("dns_timeout")
            except (OSError, UnicodeError):
                return Refused("dns_failure")
            parsed: list[ResolvedAddress] = []
            for text, scope in answers:
                try:
                    ip = ip_address(text)
                except ValueError:
                    return Refused("dns_failure")
                parsed.append(ResolvedAddress(ip, scope))
            if not parsed:
                return Refused("dns_failure")
            addresses = parsed

        # Deduplicate, keeping resolver order.
        unique = list(dict.fromkeys(addresses, None))
        classes: set[AddressClass] = {classify(a.ip) for a in unique}
        for cls, token in _REFUSAL_RANK:
            if cls in classes and not permitted(cls, switches):
                return Refused(token)
        # A class outside the table that is still not permitted fails closed.
        if not all(permitted(cls, switches) for cls in classes):
            return Refused("address_reserved")

        v4 = [a for a in unique if isinstance(a.ip, IPv4Address)]
        v6 = [a for a in unique if isinstance(a.ip, IPv6Address)]
        chosen = (v4 or v6)[0]
        return unique, Pinned(chosen.ip, port, chosen.scope_id)
