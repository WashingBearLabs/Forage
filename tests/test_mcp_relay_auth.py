"""The relay's token handling and failure reporting (stdio relay, US-002).

Nothing here opens a socket: the upstream is the real app behind
``httpx2.ASGITransport``, wrapped by a transport that can be scripted to answer
with any status, raise any transport error, or cut a response mid-stream. The
one real refusal (``ConnectionRefusedError``) is a subprocess, which the socket
guard does not govern.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import sys
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Generator,
)
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
from mcp import Client
from mcp.shared.exceptions import MCPError

import mcp_relay
import model_fetcher
import retrieval_app
from mcp_relay import (
    MSG_TOKEN_MALFORMED,
    MSG_TOKEN_TOO_SHORT,
    TEXT_CONNECTION_LOST,
    TEXT_FORAGE_ERROR,
    TEXT_HOST_REFUSED,
    TEXT_MCP_DISABLED,
    TEXT_ORIGIN_REFUSED,
    TEXT_TOO_LARGE,
    TEXT_UNAUTHORIZED,
    TEXT_UPSTREAM_ERROR,
    TokenError,
    Upstream,
    build_http_client,
    build_parser,
    build_relay_server,
    is_loopback_host,
    open_upstream,
    resolve_token,
    warn_if_token_in_clear,
)
from models import RetrievedContent, Stage2Verdict, Stage3Verdict, TrustTier
from retrieval_app import app, lifespan
from tests.test_app import (
    _acquisition_that_never_loads,
    _LifespanCache,
    _park_the_retry,
)

_URL = "http://127.0.0.1:8020/mcp"
_REPO_ROOT = Path(__file__).resolve().parents[1]
_SENTINEL = "SENTINEL-7c41d9-DO-NOT-ECHO"
#: A valid token (32+ printable ASCII) that also serves as a leak sentinel.
_TOKEN = "TOKEN-SENTINEL-5d2e8a-0123456789-ABCDEF"
_ARGS: dict[str, Any] = {"url": "https://example.com/a"}


def _empty_config() -> dict[str, Any]:
    return {}


@pytest.fixture(autouse=True)
def restore_app_state() -> Generator[None]:
    saved = dict(app.state._state)
    yield
    app.state._state.clear()
    app.state._state.update(saved)


@pytest.fixture(autouse=True)
def quiet_boot(monkeypatch: pytest.MonkeyPatch) -> None:
    _park_the_retry(monkeypatch)
    monkeypatch.setattr(
        model_fetcher, "acquire_and_load", _acquisition_that_never_loads
    )
    monkeypatch.delenv("FORAGE_API_TOKEN", raising=False)
    monkeypatch.setenv("FORAGE_MCP_ENABLED", "1")
    monkeypatch.setattr(retrieval_app, "_load_config", _empty_config)


@pytest.fixture
def relay_logging() -> Generator[Callable[[], None]]:
    """Yield an installer for the relay's real stderr handler; undo it afterwards.

    Installed from inside the test, so the handler binds the stderr ``capsys``
    holds for the call phase rather than the setup phase's closed one.
    """
    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level

    def install() -> None:
        mcp_relay.configure_logging()
        root.setLevel(logging.DEBUG)

    yield install
    for handler in list(root.handlers):
        root.removeHandler(handler)
    for handler in saved_handlers:
        root.addHandler(handler)
    root.setLevel(saved_level)


def _retrieved() -> RetrievedContent:
    return RetrievedContent(
        request_id="req-fixed",
        source_url="https://example.com/a",
        final_url="https://example.com/a",
        cache_hit=False,
        title="Example",
        body="Hello",
        word_count=1,
        content_type="html",
        trust_score=0.7,
        trust_tier=TrustTier.STANDARD,
        stage2_verdict=Stage2Verdict.CLEAN,
        stage3_verdict=Stage3Verdict.SAFE,
        promptguard_state="scanned",
        domain="example.com",
    )


# -- a scriptable upstream ------------------------------------------------------

_Script = Callable[[httpx2.Request], Awaitable[httpx2.Response]]


class _Cut(httpx2.AsyncByteStream):
    """An SSE body that dies after a few bytes, like a dropped connection."""

    def __init__(self, error: Exception) -> None:
        self.error = error

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b"event: message\ndata: {"
        raise self.error


class _Scripted(httpx2.AsyncBaseTransport):
    """Delegates to the ASGI transport unless a script is set."""

    def __init__(self, inner: httpx2.AsyncBaseTransport) -> None:
        self.inner = inner
        self.script: _Script | None = None
        self.seen: list[httpx2.Request] = []

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        self.seen.append(request)
        if self.script is not None:
            return await self.script(request)
        return await self.inner.handle_async_request(request)


def _status(code: int, *, body: bytes = b"", echo: str = "") -> _Script:
    async def script(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            code,
            content=body,
            headers={"x-leak": echo or _SENTINEL, "location": f"/{_SENTINEL}"},
            request=request,
        )

    return script


def _raises(make: Callable[[httpx2.Request], Exception]) -> _Script:
    async def script(request: httpx2.Request) -> httpx2.Response:
        raise make(request)

    return script


def _cut(make: Callable[[httpx2.Request], Exception]) -> _Script:
    async def script(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_Cut(make(request)),
            request=request,
        )

    return script


async def _malformed_script(request: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(
        200,
        content=f"<html>{_SENTINEL} not json</html>".encode(),
        headers={"content-type": "application/json", "x-leak": _SENTINEL},
        request=request,
    )


@asynccontextmanager
async def _upstream() -> AsyncGenerator[_Scripted]:
    with patch("retrieval_app.ContentCache") as factory:
        factory.return_value = _LifespanCache(connected=True)
        async with lifespan(app):
            yield _Scripted(httpx2.ASGITransport(app=app))


@asynccontextmanager
async def _relay(
    transport: httpx2.AsyncBaseTransport,
    *,
    token: str | None = None,
    url: str = _URL,
) -> AsyncGenerator[Client]:
    upstream = Upstream(url)
    async with (
        open_upstream(url, transport, token=token, upstream=upstream) as session,
        Client(build_relay_server(session, upstream), mode="legacy") as client,
    ):
        yield client


async def _call_message(client: Client) -> str:
    with pytest.raises(MCPError) as info:
        await client.call_tool("retrieve", _ARGS)
    return info.value.message


async def _list_message(client: Client) -> str:
    with pytest.raises(MCPError) as info:
        await client.list_tools()
    return info.value.message


# -- the token: environment only, and the server's whole rule -----------------


def test_the_parser_has_no_token_argument() -> None:
    options = [o for a in build_parser()._actions for o in a.option_strings]
    assert "--url" in options
    assert not [o for o in options if "token" in o.lower()]


_PADDED = "  " + "a" * 32 + "\n"
_TABLE: list[tuple[str, str | None]] = [
    ("unset", None),
    ("empty", ""),
    ("blank", " \t\n "),
    ("short", "a" * 31),
    ("exactly 32", "a" * 32),
    ("padded valid", _PADDED),
    ("interior newline", "a" * 20 + "\n" + "b" * 20),
    ("interior nul", "a" * 20 + "\x00" + "b" * 20),
    ("interior space", "a" * 20 + " " + "b" * 20),
    ("interior tab", "a" * 20 + "\t" + "b" * 20),
    ("trailing cr", "a" * 32 + "\r"),
    ("non-ascii", "é" * 40),
    ("non-ascii among ascii", "a" * 40 + "é"),
    ("del", "a" * 40 + "\x7f"),
    ("long valid", "Zz9!~" * 20),
]


def _server_verdict(monkeypatch: pytest.MonkeyPatch, raw: str | None) -> str | bytes:
    # A plain dict stands in for ``os.environ``, which cannot hold a NUL byte.
    environ = {} if raw is None else {"FORAGE_API_TOKEN": raw}
    monkeypatch.setattr(os, "environ", environ)
    try:
        digest = retrieval_app._resolve_api_token_digest()
    except retrieval_app.ApiTokenConfigurationError:
        return "refused"
    return digest if digest is not None else "absent"


def _relay_verdict(raw: str | None) -> str | bytes:
    try:
        token = resolve_token({} if raw is None else {"FORAGE_API_TOKEN": raw})
    except TokenError:
        return "refused"
    return hashlib.sha256(token.encode()).digest() if token is not None else "absent"


@pytest.mark.parametrize(("label", "raw"), _TABLE, ids=[label for label, _ in _TABLE])
def test_the_relays_token_rule_matches_the_servers(
    monkeypatch: pytest.MonkeyPatch, label: str, raw: str | None
) -> None:
    assert _relay_verdict(raw) == _server_verdict(monkeypatch, raw), label


def test_the_table_covers_every_kind_of_verdict() -> None:
    verdicts = {_relay_verdict(raw) for _, raw in _TABLE}
    assert {"absent", "refused"} < verdicts
    assert any(isinstance(v, bytes) for v in verdicts)


def test_a_refusal_names_the_cause_not_the_value() -> None:
    with pytest.raises(TokenError) as short:
        resolve_token({"FORAGE_API_TOKEN": "a" * 31})
    assert str(short.value) == MSG_TOKEN_TOO_SHORT
    with pytest.raises(TokenError) as bad:
        resolve_token({"FORAGE_API_TOKEN": _SENTINEL + "\n" + _SENTINEL})
    assert str(bad.value) == MSG_TOKEN_MALFORMED
    assert _SENTINEL not in str(bad.value)


def _run_relay(
    *args: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    environment = {k: v for k, v in os.environ.items() if k != "FORAGE_API_TOKEN"}
    environment.update(env or {})
    return subprocess.run(
        [sys.executable, "-m", "mcp_relay", *args],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        stdin=subprocess.DEVNULL,
        env=environment,
        check=False,
    )


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (_SENTINEL, MSG_TOKEN_TOO_SHORT),
        (_SENTINEL + "\n" + _SENTINEL, MSG_TOKEN_MALFORMED),
        ("é" + _SENTINEL * 2, MSG_TOKEN_MALFORMED),
    ],
)
def test_a_malformed_token_exits_2_before_any_request(raw: str, message: str) -> None:
    # Port 1 is closed: had the relay made a request, stderr would name the
    # upstream failure instead of the token.
    done = _run_relay("--url", "http://127.0.0.1:1/mcp", env={"FORAGE_API_TOKEN": raw})
    assert done.returncode == 2
    assert done.stdout == ""
    assert done.stderr.strip() == message
    assert _SENTINEL not in done.stderr


def test_an_unknown_token_argument_exits_2_without_printing_it() -> None:
    for args in (
        ["--url", _URL, "--token", _SENTINEL],
        ["--url", _URL, f"--token={_SENTINEL}"],
    ):
        done = _run_relay(*args, env={"FORAGE_API_TOKEN": _TOKEN})
        assert done.returncode == 2
        assert _SENTINEL not in done.stderr
        assert _SENTINEL not in done.stdout
        assert _TOKEN not in done.stderr


# -- sending the token -----------------------------------------------------------


async def test_a_valid_token_rides_every_upstream_request() -> None:
    async with _upstream() as transport, _relay(transport, token=_TOKEN):
        pass
    assert transport.seen
    assert {r.headers.get("authorization") for r in transport.seen} == {
        f"Bearer {_TOKEN}"
    }


@pytest.mark.parametrize("raw", [None, "", " \t\n"])
async def test_no_token_means_no_authorization_header(raw: str | None) -> None:
    token = resolve_token({} if raw is None else {"FORAGE_API_TOKEN": raw})
    assert token is None
    async with _upstream() as transport, _relay(transport, token=token):
        pass
    assert transport.seen
    assert all("authorization" not in r.headers for r in transport.seen)


async def test_the_real_server_accepts_the_right_token_and_names_a_missing_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FORAGE_API_TOKEN", _TOKEN)
    async with _upstream() as transport:
        with patch(
            "retrieval_app.run_retrieve_pipeline", AsyncMock(return_value=_retrieved())
        ):
            async with _relay(transport, token=_TOKEN) as client:
                assert (await client.call_tool("retrieve", _ARGS)).is_error is False
        upstream = Upstream(_URL)
        with pytest.raises(Exception) as info:
            async with open_upstream(_URL, transport, upstream=upstream):
                pytest.fail("the probe must be refused")
        assert upstream.describe(info.value) == TEXT_UNAUTHORIZED
        upstream = Upstream(_URL)
        with pytest.raises(Exception) as wrong:
            async with open_upstream(
                _URL, transport, token="x" * 40, upstream=upstream
            ):
                pytest.fail("the probe must be refused")
        assert upstream.describe(wrong.value) == TEXT_UNAUTHORIZED


async def test_a_host_outside_allowed_hosts_is_a_421() -> None:
    url = "http://forage.invalid:8020/mcp"
    async with _upstream() as transport:
        upstream = Upstream(url)
        with pytest.raises(Exception) as info:
            async with open_upstream(url, transport, upstream=upstream):
                pytest.fail("the probe must be refused")
    assert upstream.status.code == 421
    assert upstream.describe(info.value) == TEXT_HOST_REFUSED
    assert "mcp.allowed_hosts" in TEXT_HOST_REFUSED


async def test_a_disabled_mcp_is_a_404(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORAGE_MCP_ENABLED", "0")
    async with _upstream() as transport:
        upstream = Upstream(_URL)
        with pytest.raises(Exception) as info:
            async with open_upstream(_URL, transport, upstream=upstream):
                pytest.fail("the probe must be refused")
    assert upstream.describe(info.value) == TEXT_MCP_DISABLED
    assert "FORAGE_MCP_ENABLED=1" in TEXT_MCP_DISABLED


# -- every upstream outcome has one fixed message -------------------------------

_STATUSES: list[tuple[int, str]] = [
    (401, TEXT_UNAUTHORIZED),
    (403, TEXT_ORIGIN_REFUSED),
    (404, TEXT_MCP_DISABLED),
    (413, TEXT_TOO_LARGE),
    (421, TEXT_HOST_REFUSED),
    (500, TEXT_FORAGE_ERROR),
    (502, TEXT_FORAGE_ERROR),
    (503, TEXT_FORAGE_ERROR),
    (429, "unexpected upstream status 429"),
    (400, "unexpected upstream status 400"),
    (405, "unexpected upstream status 405"),
    (406, "unexpected upstream status 406"),
]


@pytest.mark.parametrize(("code", "message"), _STATUSES)
async def test_a_status_during_a_call_has_its_fixed_message(
    code: int, message: str
) -> None:
    async with _upstream() as transport, _relay(transport, token=_TOKEN) as client:
        transport.script = _status(code, body=f"<html>{_SENTINEL}</html>".encode())
        assert await _call_message(client) == message
        assert await _list_message(client) == message
        transport.script = None
        assert len((await client.list_tools()).tools) == 2


@pytest.mark.parametrize(("code", "message"), _STATUSES)
async def test_a_status_at_startup_has_its_fixed_message(
    capsys: pytest.CaptureFixture[str], code: int, message: str
) -> None:
    async with _upstream() as transport:
        transport.script = _status(code)
        status = await mcp_relay._serve(_URL, _TOKEN, transport, None, None, None)
    assert status == 2
    err = capsys.readouterr().err
    assert err.strip() == f"{mcp_relay.MSG_STARTUP_FAILED}: {message}"
    assert _SENTINEL not in err
    assert _TOKEN not in err


async def test_a_redirect_is_reported_by_its_integer_status_only() -> None:
    async with _upstream() as transport, _relay(transport) as client:
        transport.script = _status(307)
        message = await _call_message(client)
    assert message == "unexpected upstream status 307"
    assert _SENTINEL not in message


def _connect_error(request: httpx2.Request) -> Exception:
    return httpx2.ConnectError(f"refused {_SENTINEL}", request=request)


@pytest.mark.parametrize("earlier", [500, 401])
async def test_a_refusal_after_an_earlier_status_is_still_not_reachable(
    earlier: int,
) -> None:
    async with _upstream() as transport, _relay(transport) as client:
        transport.script = _status(earlier)
        await _call_message(client)
        transport.script = _raises(_connect_error)
        message = await _call_message(client)
        assert message == "Forage not reachable at http://127.0.0.1:8020"
        transport.script = _status(earlier)
        await _call_message(client)
        transport.script = _raises(_connect_error)
        assert await _list_message(client) == message


async def test_a_connect_timeout_is_not_reachable() -> None:
    async with _upstream() as transport, _relay(transport) as client:
        transport.script = _raises(
            lambda request: httpx2.ConnectTimeout(_SENTINEL, request=request)
        )
        assert (await _call_message(client)).startswith("Forage not reachable at ")


async def test_a_stale_status_never_labels_a_later_non_status_failure() -> None:
    async with _upstream() as transport, _relay(transport) as client:
        transport.script = _status(500)
        assert await _call_message(client) == TEXT_FORAGE_ERROR
        transport.script = _malformed_script
        assert await _call_message(client) == TEXT_UPSTREAM_ERROR


def _read_timeout(request: httpx2.Request) -> Exception:
    return httpx2.ReadTimeout(_SENTINEL, request=request)


def _protocol_error(request: httpx2.Request) -> Exception:
    return httpx2.RemoteProtocolError(_SENTINEL, request=request)


def _read_error(request: httpx2.Request) -> Exception:
    return httpx2.ReadError(_SENTINEL, request=request)


def _pool_timeout(request: httpx2.Request) -> Exception:
    return httpx2.PoolTimeout(_SENTINEL, request=request)


@pytest.mark.parametrize(
    "make",
    [_read_timeout, _protocol_error, _read_error, _pool_timeout],
    ids=["read-timeout", "protocol-error", "read-error", "pool-timeout"],
)
async def test_a_transport_failure_is_lost_or_timed_out(
    make: Callable[[httpx2.Request], Exception],
) -> None:
    async with _upstream() as transport, _relay(transport) as client:
        transport.script = _raises(make)
        assert await _call_message(client) == TEXT_CONNECTION_LOST
        transport.script = None
        assert len((await client.list_tools()).tools) == 2


async def test_a_mid_response_disconnect_is_lost_or_timed_out() -> None:
    async with _upstream() as transport, _relay(transport) as client:
        transport.script = _cut(
            lambda r: httpx2.RemoteProtocolError(_SENTINEL, request=r)
        )
        assert await _call_message(client) == TEXT_CONNECTION_LOST
        transport.script = _cut(lambda r: httpx2.ReadError(_SENTINEL, request=r))
        assert await _list_message(client) == TEXT_CONNECTION_LOST


async def test_a_malformed_200_body_is_a_generic_upstream_error() -> None:
    async with _upstream() as transport, _relay(transport) as client:
        transport.script = _malformed_script
        assert await _call_message(client) == TEXT_UPSTREAM_ERROR
        assert await _list_message(client) == TEXT_UPSTREAM_ERROR


def test_a_real_connection_refusal_exits_2_naming_only_scheme_host_and_port() -> None:
    done = _run_relay(
        "--url", "http://127.0.0.1:1/mcp/private-path", env={"FORAGE_API_TOKEN": _TOKEN}
    )
    assert done.returncode == 2
    assert done.stdout == ""
    assert done.stderr.strip() == (
        f"{mcp_relay.MSG_STARTUP_FAILED}: Forage not reachable at http://127.0.0.1:1"
    )
    assert "private-path" not in done.stderr
    assert _TOKEN not in done.stderr
    assert "Traceback" not in done.stderr


def test_an_ipv6_endpoint_is_named_with_brackets() -> None:
    assert mcp_relay._endpoint_label("http://[::1]:8020/mcp") == "http://[::1]:8020"
    assert mcp_relay._endpoint_label("https://forage.example/mcp") == (
        "https://forage.example"
    )


# -- nothing upstream or caller-supplied reaches a log or a client -------------


async def test_a_sentinel_body_raising_mcp_error_leaks_nowhere(
    capsys: pytest.CaptureFixture[str], relay_logging: Callable[[], None]
) -> None:
    relay_logging()
    sdk_logger = logging.getLogger("mcp.client.streamable_http")
    async with _upstream() as transport, _relay(transport, token=_TOKEN) as client:
        transport.script = _malformed_script
        seen = [await _call_message(client), await _list_message(client)]
        try:
            raise ValueError(f"upstream said {_SENTINEL}")
        except ValueError:
            sdk_logger.exception("failed: %s", _SENTINEL)
        logging.getLogger("httpcore2.http11").debug("headers %s", _SENTINEL)
        logging.getLogger("httpx2").info("request %s", _SENTINEL)
    err = capsys.readouterr().err
    assert _SENTINEL not in err
    assert "Traceback" not in err
    assert any(_SENTINEL not in text and text == TEXT_UPSTREAM_ERROR for text in seen)
    assert "upstream_library_log level=ERROR logger=mcp.client.streamable_http" in err


@pytest.mark.parametrize(
    "script",
    [
        _malformed_script,
        _status(500, body=f"<html>{_SENTINEL}</html>".encode(), echo=_TOKEN),
        _status(401, echo=_TOKEN),
        _raises(_connect_error),
        _cut(lambda r: httpx2.ReadError(f"{_SENTINEL}{_TOKEN}", request=r)),
        _raises(lambda r: httpx2.ReadTimeout(_TOKEN, request=r)),
    ],
    ids=["malformed", "5xx", "401-echo", "refused", "cut", "timeout"],
)
async def test_no_failure_leaks_the_token_or_upstream_bytes(
    capsys: pytest.CaptureFixture[str],
    relay_logging: Callable[[], None],
    script: _Script,
) -> None:
    relay_logging()
    async with _upstream() as transport, _relay(transport, token=_TOKEN) as client:
        transport.script = script
        texts = [await _call_message(client), await _list_message(client)]
    err = capsys.readouterr().err
    for text in [*texts, err]:
        assert _TOKEN not in text
        assert _SENTINEL not in text
    # A bounded, fixed vocabulary — never raw SDK text.
    assert all("input_value" not in t and "<html>" not in t for t in texts)


async def _malformed_notification_script(request: httpx2.Request) -> httpx2.Response:
    """A valid SSE reply preceded by a notification the SDK's session rejects."""
    call = json.loads(await request.aread())
    messages: list[dict[str, Any]] = [
        {
            "jsonrpc": "2.0",
            "method": "notifications/progress",
            "params": {"progressToken": 1, "progress": f"{_SENTINEL}{_TOKEN}"},
        },
        {"jsonrpc": "2.0", "id": call["id"], "result": {"tools": []}},
    ]
    return httpx2.Response(
        200,
        headers={"content-type": "text/event-stream"},
        content="".join(
            f"event: message\ndata: {json.dumps(message)}\n\n" for message in messages
        ).encode(),
        request=request,
    )


async def test_a_malformed_notification_leaks_nothing_through_the_client_logger(
    capsys: pytest.CaptureFixture[str], relay_logging: Callable[[], None]
) -> None:
    """The SDK's client session logs as ``client``, outside the ``mcp`` tree."""
    relay_logging()
    async with _upstream() as transport, _relay(transport, token=_TOKEN) as client:
        transport.script = _malformed_notification_script
        await client.list_tools()
    err = capsys.readouterr().err
    assert "upstream_library_log level=WARNING logger=client" in err
    assert _SENTINEL not in err
    assert _TOKEN not in err
    assert "Traceback" not in err


async def test_the_startup_probe_leaks_nothing_either(
    capsys: pytest.CaptureFixture[str], relay_logging: Callable[[], None]
) -> None:
    relay_logging()
    async with _upstream() as transport:
        transport.script = _malformed_script
        status = await mcp_relay._serve(_URL, _TOKEN, transport, None, None, None)
    err = capsys.readouterr().err
    assert status == 2
    assert _SENTINEL not in err
    assert _TOKEN not in err
    assert "Traceback" not in err
    assert TEXT_UPSTREAM_ERROR in err


async def test_the_http_client_hooks_store_only_an_integer() -> None:
    upstream = Upstream(_URL)

    async def respond(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            503, content=_SENTINEL.encode(), headers={"x": _SENTINEL}, request=request
        )

    async with build_http_client(
        httpx2.MockTransport(respond), token=_TOKEN, status=upstream.status
    ) as client:
        await client.post(_URL, content=b"{}")
        assert upstream.status.code == 503
        assert vars(upstream.status) == {"code": 503}
        # The request hook fires before the next hop and clears the slot.
        await upstream.status.on_request(httpx2.Request("POST", _URL))
        assert upstream.status.code is None


async def test_a_two_hundred_leaves_the_slot_unset() -> None:
    status = Upstream(_URL).status
    response = httpx2.Response(202, request=httpx2.Request("POST", _URL))
    await status.on_response(response)
    assert status.code is None


# -- the token over plain http ------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://forage:8020/mcp",
        "http://10.0.0.5:8020/mcp",
        "http://forage.example.com/mcp",
    ],
)
def test_plain_http_to_a_non_loopback_host_warns_once(
    caplog: pytest.LogCaptureFixture, url: str
) -> None:
    with caplog.at_level(logging.WARNING, logger="mcp_relay"):
        assert warn_if_token_in_clear(url, _TOKEN) is True
    records = [r for r in caplog.records if r.name == "mcp_relay"]
    assert [r.getMessage() for r in records] == [mcp_relay.LOG_TOKEN_IN_CLEAR]
    assert _TOKEN not in caplog.text
    assert url not in caplog.text


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8020/mcp",
        "http://127.5.6.7:8020/mcp",
        "http://localhost:8020/mcp",
        "http://[::1]:8020/mcp",
        "https://forage.example.com/mcp",
    ],
)
def test_loopback_and_https_do_not_warn(
    caplog: pytest.LogCaptureFixture, url: str
) -> None:
    with caplog.at_level(logging.WARNING, logger="mcp_relay"):
        assert warn_if_token_in_clear(url, _TOKEN) is False
    assert caplog.records == []


def test_without_a_token_there_is_nothing_to_warn_about(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="mcp_relay"):
        assert warn_if_token_in_clear("http://forage:8020/mcp", None) is False
    assert caplog.records == []


def test_the_process_warns_once_and_does_not_refuse() -> None:
    done = _run_relay("--url", "http://127.0.0.1.invalid:1/mcp")
    assert "token_over_plain_http" not in done.stderr
    done = _run_relay(
        "--url",
        "http://forage-unresolvable.invalid:1/mcp",
        env={"FORAGE_API_TOKEN": _TOKEN},
    )
    assert done.stderr.count("token_over_plain_http") == 1
    assert done.returncode == 2
    assert _TOKEN not in done.stderr


def test_loopback_means_localhost_127_8_and_ipv6_loopback() -> None:
    assert is_loopback_host("localhost")
    assert is_loopback_host("LOCALHOST")
    assert is_loopback_host("127.0.0.1")
    assert is_loopback_host("127.255.255.254")
    assert is_loopback_host("::1")
    assert not is_loopback_host("128.0.0.1")
    assert not is_loopback_host("0.0.0.0")
    assert not is_loopback_host("forage")
