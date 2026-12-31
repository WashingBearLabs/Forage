"""``egress.sockets``: the hardened unix-socket binder."""

from __future__ import annotations

import os
import socket
import stat
from collections.abc import Iterator
from pathlib import Path

import pytest

from egress.config import SocketPathTooLong
from egress.sockets import SocketPathOccupiedError, bind_unix_socket, unlink_socket


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


@pytest.fixture
def umask_zero() -> Iterator[None]:
    previous = os.umask(0)
    yield None
    os.umask(previous)


@pytest.mark.parametrize("mode", [0o660, 0o600])
def test_the_socket_has_the_requested_mode(
    short_socket_dir: Path, umask_zero: None, mode: int
) -> None:
    path = short_socket_dir / "p.sock"
    sock = bind_unix_socket(path, mode)
    try:
        assert _mode(path) == mode
        assert not sock.getblocking()
    finally:
        sock.close()


def test_the_umask_guard_narrows_the_bind_and_is_restored(
    short_socket_dir: Path, umask_zero: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = os.umask
    calls: list[int] = []

    def recording(mask: int) -> int:
        calls.append(mask)
        return real(mask)

    monkeypatch.setattr(os, "umask", recording)
    seen: list[int] = []
    real_bind = socket.socket.bind

    def watching(self: socket.socket, address: str) -> None:
        real_bind(self, address)
        seen.append(_mode(Path(address)))

    monkeypatch.setattr(socket.socket, "bind", watching)
    path = short_socket_dir / "p.sock"
    sock = bind_unix_socket(path)
    sock.close()
    assert calls[0] == 0o117
    assert calls[-1] == 0  # the original umask, restored
    assert seen and all(m & ~0o660 == 0 for m in seen)


def test_a_stale_socket_is_replaced(short_socket_dir: Path) -> None:
    path = short_socket_dir / "s.sock"
    stale = socket.socket(socket.AF_UNIX)
    stale.bind(str(path))
    stale.close()  # file stays, nothing listens
    assert path.exists()
    bind_unix_socket(path).close()


def test_a_live_listener_is_never_stolen(short_socket_dir: Path) -> None:
    path = short_socket_dir / "l.sock"
    live = bind_unix_socket(path)
    try:
        inode = os.lstat(path).st_ino
        with pytest.raises(SocketPathOccupiedError) as caught:
            bind_unix_socket(path)
        assert str(caught.value) == "socket_path_occupied"
        assert os.lstat(path).st_ino == inode
    finally:
        live.close()


def test_other_file_kinds_are_left_untouched(short_socket_dir: Path) -> None:
    regular = short_socket_dir / "f"
    regular.write_text("keep")
    directory = short_socket_dir / "d"
    directory.mkdir()
    target = short_socket_dir / "t"
    target.write_text("t")
    link = short_socket_dir / "link"
    link.symlink_to(target)
    for occupied in (regular, directory, link):
        with pytest.raises(SocketPathOccupiedError):
            bind_unix_socket(occupied)
    assert regular.read_text() == "keep"
    assert directory.is_dir()
    assert link.is_symlink() and target.read_text() == "t"


def test_a_104_byte_path_is_too_long() -> None:
    path = Path("/tmp/" + "a" * (104 - len("/tmp/")))
    assert len(os.fsencode(path)) == 104
    with pytest.raises(SocketPathTooLong) as caught:
        bind_unix_socket(path)
    assert str(caught.value) == "socket_path_too_long"


def test_unlink_socket_on_a_missing_path_is_a_no_op(short_socket_dir: Path) -> None:
    unlink_socket(short_socket_dir / "none.sock")


_SEEN: list[Path] = []


def test_short_socket_dir_is_short(short_socket_dir: Path) -> None:
    assert len(os.fsencode(short_socket_dir / "p.sock")) < 104
    assert short_socket_dir.is_dir()
    _SEEN.append(short_socket_dir)


def test_short_socket_dir_is_removed_afterwards() -> None:
    """Runs right after the test above (file order); its directory is gone."""
    assert _SEEN, "depends on test_short_socket_dir_is_short running first"
    assert not _SEEN[0].exists()
