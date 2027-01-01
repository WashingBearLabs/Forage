"""The API's background view of the egress proxy's status.

``EgressWatch`` polls the proxy's admin socket (``GET /status``) on an interval
and keeps the last good ``StatusView``. Nothing in a request path ever waits on
the proxy: readers take ``snapshot()``, which is a plain in-memory read.

The client is hand-rolled over ``asyncio.open_unix_connection``. The whole
exchange (connect, write, read) sits inside one ``asyncio.timeout``, so a
slow-drip reply cannot escape it, and every read is bounded: a 4 KiB head and a
64 KiB declared body. Each attempt ends in exactly one ``PollCause``.

Logging is one fixed-format line per change of freshness (or of cause while not
fresh) on the ``egress_watch`` logger. It never carries the socket path or any
exception text, only the exception's type name.

Not a hashed sanitizer source: it never touches content.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal, NoReturn

from pydantic import ValidationError

from egress.status import StatusView

__all__ = [
    "EgressStatusConfigurationError",
    "EgressWatch",
    "PollCause",
    "WatchSnapshot",
    "validate_socket_setting",
]

logger = logging.getLogger("egress_watch")

PollCause = Literal["ok", "unreachable", "timeout", "oversize", "malformed", "schema"]

SOCKET_SETTING_INVALID: Final = "egress_status_socket_invalid"
_EXCHANGE_TIMEOUT_SECONDS: Final = 1.0
_HEAD_LIMIT: Final = 4 * 1024
_BODY_LIMIT: Final = 64 * 1024
_REQUEST: Final = b"GET /status HTTP/1.1\r\nHost: egress\r\nConnection: close\r\n\r\n"
_HEAD_END: Final = b"\r\n\r\n"


class EgressStatusConfigurationError(ValueError):
    """Raised at boot for an unusable ``FORAGE_EGRESS_STATUS_SOCKET``."""


def validate_socket_setting(raw: str | None) -> Path | None:
    """The configured admin socket path, or ``None`` when not configured.

    ``None`` and blank mean "not configured". Anything else must be an absolute
    path with no control character; otherwise the message is the fixed token and
    never the value.
    """
    if raw is None or not raw.strip():
        return None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        raise EgressStatusConfigurationError(SOCKET_SETTING_INVALID)
    path = Path(raw)
    if not path.is_absolute():
        raise EgressStatusConfigurationError(SOCKET_SETTING_INVALID)
    return path


@dataclass(frozen=True)
class WatchSnapshot:
    """A point-in-time read of the watch. ``view`` is set only while fresh."""

    configured: bool
    fresh: bool
    view: StatusView | None
    polls_ok: int
    polls_failed: int
    last_cause: PollCause | None


class _PollFailureError(Exception):
    def __init__(self, cause: PollCause, type_name: str = "-") -> None:
        super().__init__(cause)
        self.cause: PollCause = cause
        self.type_name = type_name


def _fail(cause: PollCause, exc: BaseException | None = None) -> NoReturn:
    raise _PollFailureError(cause, type(exc).__name__ if exc is not None else "-")


def _parse_head(head: bytes) -> int:
    """The declared body length of a ``200`` head, or a ``_PollFailureError``."""
    lines = head.split(b"\r\n")
    status = lines[0]
    if status != b"HTTP/1.1 200" and not status.startswith(b"HTTP/1.1 200 "):
        _fail("malformed")
    length: int | None = None
    for line in lines[1:]:
        if not line:
            continue
        name, sep, value = line.partition(b":")
        if not sep or not name or name != name.strip():
            _fail("malformed")
        if name.strip().lower() == b"content-length":
            digits = value.strip()
            if length is not None or not digits.isascii() or not digits.isdigit():
                _fail("malformed")
            length = int(digits)
    if length is None:
        _fail("malformed")
    if length > _BODY_LIMIT:
        _fail("oversize")
    return length


async def _exchange(socket_path: Path) -> bytes:
    """One request and its bounded reply body. Raises ``_PollFailureError``."""
    try:
        reader, writer = await asyncio.open_unix_connection(str(socket_path))
    except TimeoutError:
        raise
    except OSError as exc:
        _fail("unreachable", exc)
    try:
        try:
            writer.write(_REQUEST)
            await writer.drain()
            buf = b""
            while _HEAD_END not in buf:
                if len(buf) > _HEAD_LIMIT:
                    _fail("oversize")
                chunk = await reader.read(_HEAD_LIMIT + 1)
                if not chunk:
                    _fail("malformed")
                buf += chunk
            end = buf.index(_HEAD_END)
            if end + len(_HEAD_END) > _HEAD_LIMIT:
                _fail("oversize")
            length = _parse_head(buf[:end])
            body = buf[end + len(_HEAD_END) :]
            while len(body) < length:
                chunk = await reader.read(length - len(body))
                if not chunk:
                    _fail("malformed")
                body += chunk
            return body[:length]
        except OSError as exc:
            if isinstance(exc, TimeoutError):
                raise
            _fail("malformed", exc)
    finally:
        with contextlib.suppress(Exception):
            writer.close()


def _decode(body: bytes) -> StatusView:
    try:
        document = json.loads(body)
    except (ValueError, RecursionError) as exc:
        _fail("malformed", exc)
    try:
        return StatusView.model_validate(document)
    except ValidationError as exc:
        _fail("schema", exc)


class EgressWatch:
    """Keeps a fresh, bounded view of the proxy's status; never blocks a request."""

    def __init__(
        self,
        socket_path: Path | None,
        *,
        interval: float,
        stale_after: float,
        clock: Callable[[], float],
    ) -> None:
        self._socket_path = socket_path
        self._interval = interval
        self._stale_after = stale_after
        self._clock = clock
        self._last_good: tuple[float, StatusView] | None = None
        self._polls_ok = 0
        self._polls_failed = 0
        self._last_cause: PollCause | None = None
        self._logged: tuple[bool, PollCause | None] | None = None

    @classmethod
    def unconfigured(cls) -> EgressWatch:
        return cls(None, interval=10.0, stale_after=30.0, clock=time.monotonic)

    @classmethod
    def configured(
        cls,
        socket_path: Path | str,
        *,
        interval: float = 10.0,
        stale_after: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> EgressWatch:
        return cls(
            Path(socket_path), interval=interval, stale_after=stale_after, clock=clock
        )

    def _is_fresh(self) -> bool:
        if self._last_good is None:
            return False
        return self._clock() - self._last_good[0] < self._stale_after

    def snapshot(self) -> WatchSnapshot:
        fresh = self._is_fresh()
        return WatchSnapshot(
            configured=self._socket_path is not None,
            fresh=fresh,
            view=self._last_good[1] if fresh and self._last_good else None,
            polls_ok=self._polls_ok,
            polls_failed=self._polls_failed,
            last_cause=self._last_cause,
        )

    async def poll_once(self) -> PollCause:
        """One bounded attempt; records exactly one cause."""
        if self._socket_path is None:
            return "unreachable"
        type_name = "-"
        view: StatusView | None = None
        try:
            async with asyncio.timeout(_EXCHANGE_TIMEOUT_SECONDS):
                body = await _exchange(self._socket_path)
            view = _decode(body)
            cause: PollCause = "ok"
        except _PollFailureError as failure:
            cause = failure.cause
            type_name = failure.type_name
        except TimeoutError as exc:
            cause = "timeout"
            type_name = type(exc).__name__
        if view is not None:
            self._last_good = (self._clock(), view)
            self._polls_ok += 1
        else:
            self._polls_failed += 1
        self._last_cause = cause
        self._log_change(cause, type_name)
        return cause

    def _log_change(self, cause: PollCause, type_name: str) -> None:
        fresh = self._is_fresh()
        key = (fresh, None if fresh else cause)
        if key == self._logged:
            return
        self._logged = key
        logger.info(
            "egress_watch fresh=%s cause=%s type=%s",
            "true" if fresh else "false",
            cause,
            type_name,
        )

    async def run(self) -> None:
        """The poll loop: first poll now, then every ``interval``."""
        if self._socket_path is None:
            return
        while True:
            await self.poll_once()
            await asyncio.sleep(self._interval)
