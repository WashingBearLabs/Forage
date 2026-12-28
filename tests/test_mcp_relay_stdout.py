"""Stdout carries protocol messages only, at the file-descriptor level (US-001).

An in-process test cannot show this: pytest replaces ``sys.stdout`` and an
explicit stream skips the SDK's own diversion. So the relay runs as a real
subprocess (``tests/mcp_relay_harness.py``) whose upstream handler writes to
stdout three ways, and the test drives it *interactively* — one request, its
response, the next request — because batch-feeding stdin and closing it can pass
every purity check without anything having been forwarded.

The subprocess runs under ``LC_ALL=C`` with ``PYTHONIOENCODING`` unset and a
non-ASCII result, to prove the protocol stream is UTF-8 regardless of locale.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
from pathlib import Path
from typing import IO, Any

from tests import mcp_relay_harness as harness

_REPO_ROOT = Path(__file__).resolve().parents[1]
_TIMEOUT = 60.0


def _environment() -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"PYTHONIOENCODING", "PYTHONUTF8", "LANG", "LC_ALL"}
    }
    env["LC_ALL"] = "C"
    return env


class _Peer:
    """A line-oriented, timeout-guarded view of the relay's stdout."""

    def __init__(self, stream: IO[bytes]) -> None:
        self.lines: queue.Queue[bytes] = queue.Queue()
        self.seen: list[bytes] = []
        threading.Thread(target=self._pump, args=(stream,), daemon=True).start()

    def _pump(self, stream: IO[bytes]) -> None:
        for line in stream:
            self.lines.put(line)
        self.lines.put(b"")

    def next(self) -> dict[str, Any]:
        line = self.lines.get(timeout=_TIMEOUT)
        assert line != b"", "the relay closed stdout before answering"
        self.seen.append(line)
        message: dict[str, Any] = json.loads(line.decode("utf-8"))
        return message

    def drain(self) -> None:
        while True:
            line = self.lines.get(timeout=_TIMEOUT)
            if line == b"":
                return
            self.seen.append(line)


def _collect(stream: IO[bytes], into: list[bytes]) -> None:
    into.append(stream.read())


def _send(process: subprocess.Popen[bytes], message: dict[str, Any]) -> None:
    assert process.stdin is not None
    process.stdin.write(json.dumps(message).encode("utf-8") + b"\n")
    process.stdin.flush()


def test_stdout_is_protocol_only_through_a_full_session() -> None:
    process = subprocess.Popen(
        [sys.executable, "-m", "tests.mcp_relay_harness"],
        cwd=_REPO_ROOT,
        env=_environment(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert process.stdout is not None
    assert process.stdin is not None
    assert process.stderr is not None
    stderr_chunks: list[bytes] = []
    stderr_thread = threading.Thread(
        target=_collect, args=(process.stderr, stderr_chunks), daemon=True
    )
    stderr_thread.start()
    peer = _Peer(process.stdout)
    try:
        _send(
            process,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "harness", "version": "0"},
                },
            },
        )
        init = peer.next()
        assert init["id"] == 1
        assert init["result"]["capabilities"].get("tools") is not None
        assert set(init["result"]["capabilities"]) == {"tools"}
        _send(process, {"jsonrpc": "2.0", "method": "notifications/initialized"})

        _send(process, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        listed = peer.next()
        assert listed["id"] == 2
        assert [t["name"] for t in listed["result"]["tools"]] == [
            "search",
            "retrieve",
        ]

        _send(
            process,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "retrieve",
                    "arguments": {"url": "https://example.com/a"},
                },
            },
        )
        called = peer.next()
        assert called["id"] == 3
        result = called["result"]
        assert result["isError"] is False
        assert result["structuredContent"]["title"] == harness.NON_ASCII_TITLE
        assert result["structuredContent"]["body"] == "Hello"
        assert result["structuredContent"]["request_id"] == "req-fixed"

        process.stdin.close()
        peer.drain()
        returncode = process.wait(timeout=_TIMEOUT)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    stderr_thread.join(timeout=_TIMEOUT)
    stderr = b"".join(stderr_chunks).decode("utf-8", errors="replace")

    assert returncode == 0, stderr
    # Every stdout line — including anything written at exit — is JSON-RPC.
    assert len(peer.seen) == 3
    for line in peer.seen:
        message = json.loads(line.decode("utf-8"))
        assert message["jsonrpc"] == "2.0"
        assert harness.STRAY_PRINT not in line.decode("utf-8")
        assert b"STRAY" not in line
    # The stray writes landed on stderr instead.
    assert harness.STRAY_PRINT in stderr
    assert harness.STRAY_BUFFER.decode().strip() in stderr
    assert harness.STRAY_FD.decode().strip() in stderr
    assert harness.STRAY_AT_EXIT in stderr
