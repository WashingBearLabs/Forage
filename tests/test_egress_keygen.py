"""``python -m egress keygen``: modes, permissions, failure cleanup, closed output."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from egress import keygen as keygen_module
from egress.__main__ import main
from egress.keygen import KEYGEN_TOKENS
from egress.registry_protocol import key_from_file


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


def _run(
    capsys: pytest.CaptureFixture[str], path: Path, *flags: str
) -> tuple[int, str, str]:
    code = main(["keygen", "--out", str(path), *flags])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


@pytest.mark.parametrize("mask", [0o022, 0o077])
@pytest.mark.parametrize(("flags", "mode"), [((), 0o440), (("--owner-only",), 0o400)])
def test_mode_is_umask_proof(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    mask: int,
    flags: tuple[str, ...],
    mode: int,
) -> None:
    old = os.umask(mask)
    try:
        code, out, err = _run(capsys, tmp_path / "key", *flags)
    finally:
        os.umask(old)
    assert (code, out, err) == (0, "egress_key_written\n", "")
    assert _mode(tmp_path / "key") == mode
    key_from_file(tmp_path / "key")


def test_existing_file_is_refused_untouched(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "key"
    target.write_bytes(b"keep")
    code, out, err = _run(capsys, target)
    assert (code, out, err) == (1, "", "egress_key_exists\n")
    assert target.read_bytes() == b"keep"


def test_dangling_symlink_is_exists(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "key"
    target.symlink_to(tmp_path / "nowhere")
    code, _, err = _run(capsys, target)
    assert (code, err) == (1, "egress_key_exists\n")
    assert not (tmp_path / "nowhere").exists()


def test_missing_parent(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, err = _run(capsys, tmp_path / "nodir" / "key")
    assert (code, out, err) == (1, "", "egress_key_dir_missing\n")


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory modes")
def test_unwritable_directory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = tmp_path / "ro"
    directory.mkdir()
    directory.chmod(0o500)
    try:
        code, out, err = _run(capsys, directory / "key")
    finally:
        directory.chmod(0o700)
    assert (code, out, err) == (1, "", "egress_key_write_failed\n")


def test_write_failure_unlinks(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(fd: int, data: object) -> int:
        raise OSError(28, "no space")

    monkeypatch.setattr(keygen_module.os, "write", boom)
    code, out, err = _run(capsys, tmp_path / "key")
    assert (code, out, err) == (1, "", "egress_key_write_failed\n")
    assert list(tmp_path.iterdir()) == []


def test_if_missing_creates_then_keeps(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "key"
    assert _run(capsys, target, "--if-missing") == (0, "egress_key_written\n", "")
    before = target.read_bytes()
    info = os.stat(target)
    assert _run(capsys, target, "--if-missing") == (0, "egress_key_present\n", "")
    after = os.stat(target)
    assert target.read_bytes() == before
    assert (info.st_ino, info.st_mtime_ns) == (after.st_ino, after.st_mtime_ns)


def test_if_missing_refuses_invalid(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "key"
    target.write_bytes(b"short\n")
    target.chmod(0o440)
    assert _run(capsys, target, "--if-missing") == (1, "", "egress_key_invalid\n")
    assert target.read_bytes() == b"short\n"
    writable = tmp_path / "writable"
    writable.write_bytes(b"a" * 64 + b"\n")
    writable.chmod(0o666)
    assert _run(capsys, writable, "--if-missing")[2] == "egress_key_invalid\n"
    link = tmp_path / "link"
    link.symlink_to(target)
    assert _run(capsys, link, "--if-missing")[2] == "egress_key_invalid\n"


@pytest.mark.parametrize(("flags", "mode"), [((), 0o440), (("--owner-only",), 0o400)])
def test_rotate_replaces(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    flags: tuple[str, ...],
    mode: int,
) -> None:
    target = tmp_path / "key"
    assert _run(capsys, target)[0] == 0
    old = key_from_file(target)
    assert _run(capsys, target, "--rotate", *flags) == (0, "egress_key_rotated\n", "")
    assert key_from_file(target) != old
    assert _mode(target) == mode
    assert [p.name for p in tmp_path.iterdir()] == ["key"]


def test_rotate_absent_creates_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(capsys, tmp_path / "key", "--rotate") == (1, "", "egress_key_absent\n")
    assert list(tmp_path.iterdir()) == []


def test_rotate_invalid_untouched(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "key"
    target.write_bytes(b"short\n")
    target.chmod(0o440)
    assert _run(capsys, target, "--rotate") == (1, "", "egress_key_invalid\n")
    assert target.read_bytes() == b"short\n"
    assert [p.name for p in tmp_path.iterdir()] == ["key"]


def test_rotate_failure_keeps_old_key_and_cleans_temp(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "key"
    _run(capsys, target)
    old = target.read_bytes()

    def boom(src: object, dst: object) -> None:
        raise OSError(5, "io")

    monkeypatch.setattr(keygen_module.os, "replace", boom)
    assert _run(capsys, target, "--rotate") == (1, "", "egress_key_write_failed\n")
    assert target.read_bytes() == old
    assert [p.name for p in tmp_path.iterdir()] == ["key"]


def test_both_modes_refused_before_touching_fs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "key"
    with pytest.raises(SystemExit) as exc:
        main(["keygen", "--out", str(target), "--if-missing", "--rotate"])
    assert exc.value.code != 0
    assert list(tmp_path.iterdir()) == []
    assert str(target) not in capsys.readouterr().err


def test_output_never_contains_key_or_path(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_dir = tmp_path / "very-secret-dir-name"
    secret_dir.mkdir()
    target = secret_dir / "key"
    outputs: list[tuple[int, str, str]] = []
    outputs.append(_run(capsys, target))
    outputs.append(_run(capsys, target))
    outputs.append(_run(capsys, target, "--if-missing"))
    key_text = target.read_text().strip()
    outputs.append(_run(capsys, target, "--rotate"))
    new_key = target.read_text().strip()
    outputs.append(_run(capsys, secret_dir / "gone" / "key"))
    outputs.append(_run(capsys, secret_dir / "absent", "--rotate"))
    target.chmod(0o666)
    outputs.append(_run(capsys, target, "--if-missing"))
    for _, out, err in outputs:
        for text in (out, err):
            assert text == "" or text.strip() in KEYGEN_TOKENS
            assert key_text not in text
            assert new_key not in text
            assert "very-secret-dir-name" not in text
