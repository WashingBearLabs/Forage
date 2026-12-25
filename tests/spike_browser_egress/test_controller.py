"""Hermetic tests for the spec 2 US-001 controller and the CDP pipe bridge."""

from __future__ import annotations

import asyncio
import base64
import json
import struct
from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest

from spikes.browser_egress import browser_launch, cdp_pipe, controller
from spikes.browser_egress.controller import (
    MAX_CONTEXTS,
    ContextBound,
    ControllerError,
    RenderResult,
)

if TYPE_CHECKING:
    from playwright.sync_api import Browser

_REPO_ROOT = Path(__file__).resolve().parents[2]
_DOCKERFILE = _REPO_ROOT / "spikes" / "browser_egress" / "controller.Dockerfile"

# --- argument handling -----------------------------------------------------


def test_parse_args_defaults_and_values() -> None:
    assert controller.parse_args(["render"]) == controller.Options("render")
    opts = controller.parse_args(["hold", "--count=10", "--hold-seconds=5"])
    assert (opts.mode, opts.count, opts.hold_seconds) == ("hold", 10, 5.0)


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["serve"],
        ["render", "--count=0"],
        ["render", "--count=101"],
        ["render", "--count=x"],
        ["render", "--bogus"],
        ["hold", "--count=11"],
        ["hold", "--hold-seconds=-1"],
        ["hold", "--hold-seconds=nan-ish"],
    ],
)
def test_parse_args_refuses(argv: list[str]) -> None:
    with pytest.raises(ControllerError):
        controller.parse_args(argv)


@pytest.mark.parametrize(
    "url", ["http://172.30.20.10:9222", "ws://127.0.0.1:9222/devtools/browser"]
)
def test_cdp_url_accepts_ip_literals(url: str) -> None:
    assert controller.validate_cdp_url(url) == url


@pytest.mark.parametrize(
    "url",
    [None, "", "http://browser:9222", "https://172.30.20.10:9222", "http://10.0.0.1"],
)
def test_cdp_url_refuses_names_schemes_and_missing_ports(url: str | None) -> None:
    with pytest.raises(ControllerError):
        controller.validate_cdp_url(url)


def test_controller_error_never_echoes_the_value() -> None:
    with pytest.raises(ControllerError) as info:
        controller.validate_cdp_url("http://secret-host-name:9222")
    assert "secret-host-name" not in str(info.value)


# --- result shaping --------------------------------------------------------


def test_shape_render_keeps_length_and_timings_never_text() -> None:
    page_text = '- heading "Example Domain" [level=1]\n- paragraph: private words'
    result = controller.shape_render(200, page_text, 0.0123, 0.4567)
    assert result == RenderResult(200, len(page_text), 12.3, 456.7)
    line = controller.format_render(1, result)
    assert line == (
        f"render n=1 status=200 text_len={len(page_text)} "
        "ctx_create_ms=12.3 render_ms=456.7"
    )
    assert "Example" not in line and "private" not in line


def test_format_render_without_a_response() -> None:
    line = controller.format_render(2, RenderResult(None, 0, 1.0, 2.0))
    assert "status=none" in line


# --- timing aggregation ----------------------------------------------------


def test_summarize_takes_medians() -> None:
    results = [
        RenderResult(200, 1047, float(c), float(r))
        for c, r in [(10, 100), (30, 300), (20, 200), (40, 400)]
    ]
    assert controller.summarize(results) == (
        "render-summary count=4 text_len=1047 ctx_create_ms_median=25.0 "
        "render_ms_median=250.0 render_ms_max=400.0"
    )


def test_summarize_reports_distinct_lengths_and_empty() -> None:
    results = [RenderResult(200, 5, 1.0, 1.0), RenderResult(200, 3, 1.0, 1.0)]
    assert "text_len=3/5" in controller.summarize(results)
    assert controller.summarize([]) == "render-summary count=0"


# --- the context bound -----------------------------------------------------


def test_the_context_bound_is_ten() -> None:
    bound = ContextBound()
    for _ in range(MAX_CONTEXTS):
        bound.acquire()
    with pytest.raises(ControllerError):
        bound.acquire()
    bound.release()
    bound.acquire()
    assert bound.open == MAX_CONTEXTS


def test_release_without_acquire_raises() -> None:
    with pytest.raises(ControllerError):
        ContextBound().release()


class _FakeContext:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class _FakeBrowser:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail

    def new_context(self) -> _FakeContext:
        if self.fail:
            raise RuntimeError("boom")
        return _FakeContext()


def test_controller_enforces_the_bound_and_releases_on_failure() -> None:
    ctl = controller.Controller(cast("Browser", _FakeBrowser()), "https://example.com/")
    contexts = [ctl.new_context() for _ in range(MAX_CONTEXTS)]
    assert all(isinstance(c, _FakeContext) for c in contexts)
    with pytest.raises(ControllerError):
        ctl.new_context()
    ctl.close_context(contexts[0])
    assert ctl.bound.open == MAX_CONTEXTS - 1
    failing = controller.Controller(cast("Browser", _FakeBrowser(fail=True)), "x")
    with pytest.raises(RuntimeError):
        failing.new_context()
    assert failing.bound.open == 0


# --- listening sockets and footprint ---------------------------------------

_PROC_TCP = "\n".join(
    [
        "sl local rem st txq rxq tr tm retr uid timeout inode",
        "0: 0100007F:240E 00000000:0000 0A 0:0 00:0 0 1003 0 111 1",
        "1: 0B00007F:8723 00000000:0000 0A 0:0 00:0 0 0 0 222 1",
        "2: 0A14AC1E:C350 0A14AC1E:240E 01 0:0 00:0 0 1003 0 333 1",
    ]
)


def test_parse_proc_net_keeps_listeners_only() -> None:
    assert controller.parse_proc_net(_PROC_TCP, "tcp") == [
        ("tcp", "127.0.0.1:9230", "111"),
        ("tcp", "127.0.0.11:34595", "222"),
    ]


def test_parse_proc_net_ipv6() -> None:
    text = "header\n   0: 00000000000000000000000001000000:0050 0 0A 0 0 0 0 0 999 1\n"
    assert controller.parse_proc_net(text, "tcp6") == [("tcp", "[::1]:80", "999")]


def test_socket_lines_separate_the_controller_from_others() -> None:
    sockets = controller.parse_proc_net(_PROC_TCP, "tcp")
    owners = {"111": (7, "python3"), "222": (1, "x")}
    assert controller.socket_lines(sockets, owners, own_pid=99) == [
        "sockets controller=none",
        "sockets other=tcp:127.0.0.1:9230 owner=python3",
        "sockets other=tcp:127.0.0.11:34595 owner=docker-embedded-dns",
    ]
    assert controller.socket_lines(sockets, owners, own_pid=7)[0] == (
        "sockets controller=tcp:127.0.0.1:9230"
    )


def test_rss_kib() -> None:
    assert controller.rss_kib("Name:\tpython3\nVmRSS:\t  14324 kB\n") == 14324
    assert controller.rss_kib("Name:\tpython3\n") is None


def test_the_controller_image_takes_no_arguments_and_copies_the_module() -> None:
    text = _DOCKERFILE.read_text()
    assert not any(
        line.lstrip().upper().startswith("ARG") for line in text.splitlines()
    )
    assert "spikes/browser_egress/controller.py" in text
    assert "EXPOSE" not in text


# --- the CDP pipe bridge ---------------------------------------------------


def test_accept_key_matches_rfc6455_example() -> None:
    assert (
        cdp_pipe.accept_key("dGhlIHNhbXBsZSBub25jZQ==")
        == "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="
    )


def test_split_messages_on_nul() -> None:
    assert cdp_pipe.split_messages(b'{"a":1}\0{"b"') == ([b'{"a":1}'], b'{"b"')
    assert cdp_pipe.split_messages(b"x\0\0") == ([b"x", b""], b"")


def test_version_body_builds_the_ws_url_from_host() -> None:
    body = json.loads(cdp_pipe.version_body("172.30.20.10:9222"))
    assert body["webSocketDebuggerUrl"] == "ws://172.30.20.10:9222/devtools/browser"


def test_parse_request() -> None:
    method, path, headers = cdp_pipe.parse_request(
        b"GET /json/version HTTP/1.1\r\nHost: 1.2.3.4:9222\r\nUpgrade: WebSocket"
    )
    assert (method, path, headers["host"], headers["upgrade"]) == (
        "GET",
        "/json/version",
        "1.2.3.4:9222",
        "WebSocket",
    )
    with pytest.raises(cdp_pipe.FrameError):
        cdp_pipe.parse_request(b"garbage")


@pytest.mark.parametrize("size", [5, 300, 70000])
def test_frames_round_trip(size: int) -> None:
    payload = b"x" * size
    mask = b"\x01\x02\x03\x04"
    masked = bytes(c ^ mask[i % 4] for i, c in enumerate(payload))
    server_frame = cdp_pipe.encode_frame(payload)
    # Re-shape the server frame as a masked client frame.
    head_len = 2 if size < 126 else (4 if size < 65536 else 10)
    head = bytearray(server_frame[:head_len])
    head[1] |= 0x80
    client_frame = bytes(head) + mask + masked

    async def go() -> tuple[bool, int, bytes]:
        reader = asyncio.StreamReader()
        reader.feed_data(client_frame)
        reader.feed_eof()
        return await cdp_pipe.read_frame(reader)

    assert asyncio.run(go()) == (True, 1, payload)


def test_encode_frame_lengths() -> None:
    assert cdp_pipe.encode_frame(b"ab")[:2] == b"\x81\x02"
    assert cdp_pipe.encode_frame(b"a" * 200)[:4] == b"\x81\x7e" + struct.pack("!H", 200)
    assert cdp_pipe.encode_frame(b"", 8) == b"\x88\x00"


def test_accept_key_is_base64_of_twenty_bytes() -> None:
    assert len(base64.b64decode(cdp_pipe.accept_key("abc"))) == 20


# --- browser_launch --cdp-pipe ---------------------------------------------


def test_cdp_pipe_mode_replaces_the_debugging_port() -> None:
    opts = browser_launch.parse_args(
        ["--cdp-pipe"], {"FORAGE_SPIKE_PROXY": "http://p:1"}
    )
    flags = browser_launch.build_flags(opts)
    assert "--remote-debugging-pipe" in flags
    assert not any(f.startswith("--remote-debugging-port") for f in flags)
    assert not any(f.startswith("--remote-allow-origins") for f in flags)
    default = browser_launch.build_flags(
        browser_launch.parse_args([], {"FORAGE_SPIKE_PROXY": "http://p:1"})
    )
    assert "--remote-debugging-port=9222" in default


def test_cdp_pipe_helpers() -> None:
    assert browser_launch.helper_command("bridge", cdp_pipe=True) is None
    piped = browser_launch.helper_command("none", cdp_pipe=True)
    plain = browser_launch.helper_command("none")
    assert piped is not None and piped[-1] == "--no-cdp"
    assert plain is not None and plain[-1] == "browser"
