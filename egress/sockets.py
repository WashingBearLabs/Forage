"""Hardened binding of the proxy-side unix sockets (proxy, registry, admin).

One helper, so every socket gets the same guarantees: a path that fits
``sun_path``, no stealing of a live socket, no unlinking of anything that is not
a stale socket, and a mode that is never wider than intended at any instant.
Problems surface as closed boot tokens; nothing here interpolates the path.
"""

from __future__ import annotations

import contextlib
import os
import socket
import stat
from pathlib import Path
from typing import ClassVar

from egress.config import SocketPathTooLong

# macOS's sun_path is 104 bytes including the NUL; Linux's is 108. Use the stricter.
MAX_SOCKET_PATH_BYTES = 104


class SocketPathOccupiedError(ValueError):
    """A boot refusal; ``str()`` is the closed token, whatever was passed.

    Not an ``EgressConfigError``: that family is the config-reader's, and a
    test pins it to ``PROXY_CONFIG_TOKENS``. This token is listener-owned.
    """

    token: ClassVar[str] = "socket_path_occupied"

    def __str__(self) -> str:
        return self.token


def _is_live(path: Path) -> bool:
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.settimeout(1.0)
        probe.connect(os.fspath(path))
    except (ConnectionRefusedError, FileNotFoundError):
        return False
    except OSError:
        # Anything else (timeout, permission): we cannot prove it stale.
        return True
    finally:
        probe.close()
    return True


def _clear_stale(path: Path) -> None:
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(mode):
        raise SocketPathOccupiedError
    if _is_live(path):
        raise SocketPathOccupiedError
    unlink_socket(path)


def bind_unix_socket(path: Path, mode: int = 0o660) -> socket.socket:
    """Return a bound, listening, non-blocking unix socket at ``path``."""
    if len(os.fsencode(path)) >= MAX_SOCKET_PATH_BYTES:
        raise SocketPathTooLong
    _clear_stale(path)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        previous = os.umask(0o777 & ~mode)
        try:
            sock.bind(os.fspath(path))
        finally:
            os.umask(previous)
        os.chmod(path, mode)
        sock.listen(socket.SOMAXCONN)
        sock.setblocking(False)
    except OSError:
        sock.close()
        raise
    except BaseException:
        sock.close()
        raise
    return sock


def unlink_socket(path: Path) -> None:
    """Remove the socket file; a missing path is not an error."""
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
