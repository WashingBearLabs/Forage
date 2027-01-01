"""Process-wide logging for the proxy: closed formats, nothing foreign, no text.

Browsing content and exception text must never reach stderr (invariant 6).
Three things carry that: a handler filter that rewrites every record it did
not write itself, logging's own error path made fixed, and the interpreter's
hooks made to name an exception's type and nothing else.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sys
import threading
from collections.abc import Callable
from types import TracebackType
from typing import Final, TextIO, cast

LOGGER: Final = "egress"

#: Every permitted format prefix. Later specs append theirs in place.
LOG_FORMATS: Final[tuple[str, ...]] = (
    "egress_started —",
    "egress_stopped",
    "egress_refused_boot reason=",
    "allow session=",
    "refuse reason=",
    "close reason=",
    "challenge",
    "session_reaped session=",
    "registry ok op=",
    "registry refuse reason=",
    "admin_refuse reason=",
    "internal_error type=",
    "foreign_log level=",
)

_LOG_ERROR_LINE: Final = "internal_error type=logging"

_log = logging.getLogger(LOGGER)


def _noop() -> None:
    return None


# The callback the hooks fire. Held here so a second configure_logging() can
# change it without installing the hooks twice.
_on_error: Callable[[], None] = _noop


def _error_type(error: BaseException) -> str:
    """The exception's type name only, never its message.

    A group of exactly one is unwrapped, so the name says what actually failed.
    """
    current = error
    while isinstance(current, BaseExceptionGroup):
        group = cast("BaseExceptionGroup[BaseException]", current)
        if len(group.exceptions) != 1:
            break
        current = group.exceptions[0]
    name: str = type(cast(BaseException, current)).__name__
    return name


def _in_egress_tree(name: str) -> bool:
    return name == LOGGER or name.startswith(LOGGER + ".")


class EgressLogFilter(logging.Filter):
    """Rewrite foreign records to a fixed line; strip tracebacks from our own."""

    def filter(self, record: logging.LogRecord) -> bool:
        if not _in_egress_tree(record.name):
            record.msg = f"foreign_log level={record.levelname} logger={record.name}"
            record.args = None
        record.exc_info = None
        record.exc_text = None
        record.stack_info = None
        return True


class EgressHandler(logging.StreamHandler[TextIO]):
    """A stream handler whose own failures print a fixed line, never the record."""

    def handleError(self, record: logging.LogRecord) -> None:  # noqa: N802
        with contextlib.suppress(Exception):
            self.stream.write(_LOG_ERROR_LINE + "\n")
            self.flush()


def _fire() -> None:
    with contextlib.suppress(Exception):
        _on_error()


def _log_error(error: BaseException | None) -> None:
    kind = "none" if error is None else _error_type(error)
    _log.error("internal_error type=%s", kind)
    _fire()


def install_loop_exception_handler(
    loop: asyncio.AbstractEventLoop, on_error: Callable[[], None]
) -> None:
    """Make the loop log only an exception's type and call ``on_error``."""

    def handler(_loop: asyncio.AbstractEventLoop, context: dict[str, object]) -> None:
        error = context.get("exception")
        kind = _error_type(error) if isinstance(error, BaseException) else "none"
        _log.error("internal_error type=%s", kind)
        with contextlib.suppress(Exception):
            on_error()

    loop.set_exception_handler(handler)


def _excepthook(
    exc_type: type[BaseException],
    exc_value: BaseException,
    exc_tb: TracebackType | None,
) -> None:
    _log_error(exc_value)


def _threading_excepthook(args: threading.ExceptHookArgs) -> None:
    if args.exc_type is SystemExit:
        return
    _log_error(args.exc_value)


def _unraisablehook(unraisable: sys.UnraisableHookArgs) -> None:
    _log_error(unraisable.exc_value)


def install_process_hooks(on_error: Callable[[], None]) -> None:
    """Replace the three interpreter hooks; each logs a type and calls ``on_error``.

    Calling it again changes the callback and installs nothing twice.
    """
    global _on_error
    _on_error = on_error
    sys.excepthook = _excepthook
    threading.excepthook = _threading_excepthook
    sys.unraisablehook = _unraisablehook


def configure_logging(on_error: Callable[[], None] | None = None) -> None:
    """Send every record to stderr through the filter, as the only root handler.

    Idempotent: a second call leaves one handler carrying one filter.
    """
    root = logging.getLogger()
    ours = [h for h in root.handlers if isinstance(h, EgressHandler)]
    for existing in list(root.handlers):
        if existing not in ours[:1]:
            root.removeHandler(existing)
    if ours:
        handler = ours[0]
    else:
        handler = EgressHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(message)s"))
        root.addHandler(handler)
    if not any(isinstance(f, EgressLogFilter) for f in handler.filters):
        handler.addFilter(EgressLogFilter())
    root.setLevel(logging.INFO)
    logging.raiseExceptions = False
    logging.captureWarnings(True)
    install_process_hooks(on_error if on_error is not None else _on_error)
