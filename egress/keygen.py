"""``python -m egress keygen``: create or rotate the registry key file safely.

Output is a closed vocabulary: each result is one fixed token on its own line,
never the key, the path or an errno string. The key bytes come from
``registry_protocol.generate_key`` and are judged by ``key_from_file``.
"""

from __future__ import annotations

import contextlib
import os
import secrets
import sys

from egress.registry_protocol import ProtocolError, generate_key, key_from_file

KEY_WRITTEN = "egress_key_written"
KEY_PRESENT = "egress_key_present"
KEY_ROTATED = "egress_key_rotated"
KEY_INVALID = "egress_key_invalid"
KEY_ABSENT = "egress_key_absent"
KEY_EXISTS = "egress_key_exists"
KEY_DIR_MISSING = "egress_key_dir_missing"
KEY_WRITE_FAILED = "egress_key_write_failed"

KEYGEN_TOKENS = (
    KEY_WRITTEN,
    KEY_PRESENT,
    KEY_ROTATED,
    KEY_INVALID,
    KEY_ABSENT,
    KEY_EXISTS,
    KEY_DIR_MISSING,
    KEY_WRITE_FAILED,
)

MODE_GROUP_READABLE = 0o440
MODE_OWNER_ONLY = 0o400

_CREATE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC


class _RefusedError(Exception):
    """A keygen outcome that is a refusal; carries only a closed token."""

    def __init__(self, token: str) -> None:
        super().__init__(token)
        self.token = token


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


def _create_new(path: str, mode: int) -> None:
    """Create *path* exclusively at *mode*, umask-proof; unlink it on failure."""
    fd = os.open(path, _CREATE_FLAGS, 0o400)
    try:
        try:
            os.fchmod(fd, mode)
            _write_all(fd, generate_key())
            os.fsync(fd)
        finally:
            os.close(fd)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(path)
        raise


def _fsync_dir(directory: str) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _replace_with_new(path: str, mode: int) -> None:
    """Write a new key beside *path*, then atomically replace *path* with it."""
    directory, name = os.path.split(path)
    directory = directory or "."
    temp = os.path.join(directory, f".{name}.{secrets.token_hex(8)}.tmp")
    try:
        _create_new(temp, mode)
        os.replace(temp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise
    _fsync_dir(directory)


def _holds_valid_key(path: str) -> bool:
    try:
        key_from_file(path)
    except ProtocolError:
        return False
    return True


def _exists(path: str) -> bool:
    """Whether anything, a dangling symlink included, is at *path*."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    return True


def _run(path: str, mode: int, if_missing: bool, rotate: bool) -> str:
    if rotate:
        if not _exists(path):
            raise _RefusedError(KEY_ABSENT)
        if not _holds_valid_key(path):
            raise _RefusedError(KEY_INVALID)
        _replace_with_new(path, mode)
        return KEY_ROTATED
    if if_missing and _exists(path):
        if _holds_valid_key(path):
            return KEY_PRESENT
        raise _RefusedError(KEY_INVALID)
    _create_new(path, mode)
    return KEY_WRITTEN


def keygen(path: str, *, owner_only: bool, if_missing: bool, rotate: bool) -> int:
    """Run one keygen mode and print exactly one closed token."""
    mode = MODE_OWNER_ONLY if owner_only else MODE_GROUP_READABLE
    try:
        token = _run(path, mode, if_missing, rotate)
    except _RefusedError as refusal:
        print(refusal.token, file=sys.stderr)
        return 1
    except FileExistsError:
        print(KEY_EXISTS, file=sys.stderr)
        return 1
    except FileNotFoundError:
        print(KEY_DIR_MISSING, file=sys.stderr)
        return 1
    except OSError:
        print(KEY_WRITE_FAILED, file=sys.stderr)
        return 1
    print(token)
    return 0
