"""Scaffold checks for the throwaway browser-egress spike.

test_mapping:
  spikes/browser_egress/__init__.py: tests/spike_browser_egress/test_scaffold.py
"""

from __future__ import annotations

import socket
import tomllib
from pathlib import Path

import pytest
from pytest_socket import SocketBlockedError

_REPO_ROOT = Path(__file__).resolve().parents[2]


def test_the_package_imports_from_the_repo_root() -> None:
    from spikes import browser_egress

    assert browser_egress.__doc__


def test_opening_a_socket_here_is_refused_by_the_autouse_guard() -> None:
    with pytest.raises(SocketBlockedError):
        socket.socket(socket.AF_INET, socket.SOCK_STREAM).connect(("127.0.0.1", 9))


def test_the_spike_group_is_pinned_and_not_a_default_group() -> None:
    data = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text())
    (requirement,) = data["dependency-groups"]["spike"]
    assert requirement.startswith("playwright==")
    assert "default-groups" not in data.get("tool", {}).get("uv", {})


def test_the_scratch_output_directory_is_gitignored() -> None:
    lines = (_REPO_ROOT / ".gitignore").read_text().splitlines()
    assert "spikes/browser_egress/out/" in lines
