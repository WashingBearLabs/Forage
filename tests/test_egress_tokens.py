"""The token registry, refusal responses, counters and process logging."""

from __future__ import annotations

import asyncio
import io
import logging
import subprocess
import sys
import textwrap
import threading
import warnings
from pathlib import Path
from typing import get_args

import pytest

from egress import logs
from egress.config import PROXY_CONFIG_TOKENS
from egress.logs import LOG_FORMATS, configure_logging
from egress.metrics import CONNECTION_KINDS, EgressMetrics
from egress.responses import refusal_response
from egress.tokens import (
    BOOT_TOKENS,
    OUTCOME_KEYS,
    REFUSAL_TOKENS,
    TOKEN_DELIVERY,
    TOKEN_STATUSES,
    RefusalToken,
)
from egress.types import REFUSE_REASONS
from tests.conftest import logging_restored

_ROOT = Path(__file__).resolve().parents[1]
SENTINEL = "sentinel-7f3a91"


# -- registry ------------------------------------------------------------------


def test_refusal_tokens_cover_decision_reasons() -> None:
    assert set(REFUSAL_TOKENS) >= set(REFUSE_REASONS)
    assert len(set(REFUSAL_TOKENS)) == len(REFUSAL_TOKENS)
    flat = {t for part in get_args(RefusalToken) for t in get_args(part)}
    assert flat == set(REFUSAL_TOKENS)


def test_boot_tokens_include_proxy_config_tokens() -> None:
    assert set(PROXY_CONFIG_TOKENS) <= set(BOOT_TOKENS)


def test_every_token_has_a_delivery_and_pre_response_ones_a_status() -> None:
    for token in {*REFUSAL_TOKENS, *OUTCOME_KEYS, *BOOT_TOKENS}:
        assert TOKEN_DELIVERY[token], token
    for token, delivery in TOKEN_DELIVERY.items():
        if "pre_response" in delivery:
            assert TOKEN_STATUSES[token], token
        else:
            assert token not in TOKEN_STATUSES
    assert TOKEN_DELIVERY["internal_error"] >= {"pre_response", "post_response"}


def test_status_table_matches_the_spec() -> None:
    assert TOKEN_STATUSES["request_too_large"] == {414, 431}
    assert TOKEN_STATUSES["no_session"] == {403, 407}
    assert TOKEN_STATUSES["dns_timeout"] == {504}
    assert TOKEN_STATUSES["internal_error"] == {500}
    assert TOKEN_STATUSES["denied_host"] == {403}


# -- refusal responses ---------------------------------------------------------


def _pairs() -> list[tuple[str, int]]:
    return [(t, s) for t, statuses in TOKEN_STATUSES.items() for s in statuses]


@pytest.mark.parametrize(("token", "status"), _pairs())
def test_refusal_response_shape(token: str, status: int) -> None:
    raw = refusal_response(token, status)
    head, sep, body = raw.partition(b"\r\n\r\n")
    assert sep and body == b""
    lines = head.decode("ascii").split("\r\n")
    assert lines[0].startswith(f"HTTP/1.1 {status} ")
    assert lines.count(f"X-Egress-Refused: {token}") == 1
    assert sum(line.startswith("X-Egress-Refused") for line in lines) == 1
    assert "Connection: close" in lines
    assert "Content-Length: 0" in lines
    assert not any(line.startswith("Proxy-Authenticate") for line in lines)


def test_challenge_adds_proxy_authenticate_only_when_asked() -> None:
    raw = refusal_response("no_session", 407, challenge=True).decode("ascii")
    assert 'Proxy-Authenticate: Basic realm="forage-egress"\r\n' in raw


@pytest.mark.parametrize(
    ("token", "status"),
    [("nope", 403), ("no_session", 500), ("not_tls", 403), ("busy", 403)],
)
def test_refusal_response_rejects_unknown_pairs(token: str, status: int) -> None:
    with pytest.raises(ValueError):
        refusal_response(token, status)


# -- metrics -------------------------------------------------------------------


def test_metrics_key_sets_and_unknown_keys() -> None:
    m = EgressMetrics()
    snap = m.snapshot()
    assert set(snap["connections"]) == set(CONNECTION_KINDS)
    assert set(snap["refusals"]) == set(REFUSAL_TOKENS)
    assert set(snap["outcomes"]) == set(OUTCOME_KEYS)
    assert set(snap["bytes"]) == {"upstream", "downstream"}
    assert set(snap["active"]) == {"open", "pending"}
    m.record_connection("bogus")
    m.record_refusal("bogus")
    m.record_outcome("bogus")
    m.record_bytes("sideways", 5)
    m.adjust_active("bogus", 1)
    after = m.snapshot()
    assert after["refusals"]["internal_error"] == 5
    after["refusals"]["internal_error"] = 0
    assert after == snap


def test_metrics_record_known_keys() -> None:
    m = EgressMetrics()
    m.record_connection("connect")
    m.record_refusal("busy")
    m.record_outcome("client_gone")
    m.record_bytes("upstream", 7)
    m.adjust_active("open", 2)
    m.adjust_active("open", -5)
    snap = m.snapshot()
    assert snap["connections"]["connect"] == 1
    assert snap["refusals"]["busy"] == 1
    assert snap["outcomes"]["client_gone"] == 1
    assert snap["bytes"]["upstream"] == 7
    assert snap["active"]["open"] == 0
    assert snap["refusals"]["internal_error"] == 0


# -- logging -------------------------------------------------------------------


@pytest.fixture
def stderr(monkeypatch: pytest.MonkeyPatch, restore_logging: None) -> io.StringIO:
    buffer = io.StringIO()
    monkeypatch.setattr(sys, "stderr", buffer)
    configure_logging()
    return buffer


def test_foreign_record_is_rewritten(stderr: io.StringIO) -> None:
    try:
        raise ValueError(SENTINEL)
    except ValueError as exc:
        logging.getLogger("asyncio").error(
            "boom %s", SENTINEL, exc_info=exc, stack_info=True
        )
    out = stderr.getvalue()
    assert out == "foreign_log level=ERROR logger=asyncio\n"


def test_egress_record_loses_its_traceback(stderr: io.StringIO) -> None:
    try:
        raise ValueError(SENTINEL)
    except ValueError:
        logging.getLogger("egress.test").exception("allow session=%s", "abc")
    out = stderr.getvalue()
    assert out == "allow session=abc\n"
    assert SENTINEL not in out and "Traceback" not in out


def test_formatting_failure_prints_a_fixed_line(stderr: io.StringIO) -> None:
    logging.getLogger("egress.test").info("allow session=%s", "a", f"extra-{SENTINEL}")
    assert stderr.getvalue() == "internal_error type=logging\n"
    assert logging.raiseExceptions is False


def test_configure_logging_is_idempotent(
    stderr: io.StringIO, restore_logging: None
) -> None:
    configure_logging()
    configure_logging()
    root = logging.getLogger()
    assert len(root.handlers) == 1
    assert len(root.handlers[0].filters) == 1
    assert root.level == logging.INFO


def test_restore_logging_returns_state() -> None:
    root = logging.getLogger()
    before = (list(root.handlers), root.level, logging.raiseExceptions)
    hooks = (
        sys.excepthook,
        threading.excepthook,
        sys.unraisablehook,
        warnings.showwarning,
    )
    with logging_restored():
        configure_logging()
        assert sys.excepthook is not hooks[0]
        assert root.level == logging.INFO
    assert (list(root.handlers), root.level, logging.raiseExceptions) == before
    assert (
        sys.excepthook,
        threading.excepthook,
        sys.unraisablehook,
        warnings.showwarning,
    ) == hooks


def test_log_formats_closed() -> None:
    assert not any(f.startswith("egress_decide_internal_error") for f in LOG_FORMATS)
    assert "internal_error type=" in LOG_FORMATS
    assert "foreign_log level=" in LOG_FORMATS


def test_loop_exception_handler_logs_type_only(stderr: io.StringIO) -> None:
    calls: list[int] = []
    loop = asyncio.new_event_loop()
    try:
        logs.install_loop_exception_handler(loop, lambda: calls.append(1))
        handler = loop.get_exception_handler()
        assert handler is not None
        handler(loop, {"message": SENTINEL, "exception": ValueError(SENTINEL)})
    finally:
        loop.close()
    assert stderr.getvalue() == "internal_error type=ValueError\n"
    assert calls == [1]


def test_loop_exception_handler_without_exception(stderr: io.StringIO) -> None:
    loop = asyncio.new_event_loop()
    try:
        logs.install_loop_exception_handler(loop, lambda: None)
        handler = loop.get_exception_handler()
        assert handler is not None
        handler(loop, {"message": SENTINEL})
    finally:
        loop.close()
    assert stderr.getvalue() == "internal_error type=none\n"


def test_error_type_unwraps_single_groups() -> None:
    inner = ValueError(SENTINEL)
    assert logs._error_type(ExceptionGroup("g", [inner])) == "ValueError"
    assert (
        logs._error_type(ExceptionGroup("g", [inner, KeyError()])) == "ExceptionGroup"
    )


_HOOK_SCRIPT = textwrap.dedent(
    """
    import sys, threading
    from egress.logs import configure_logging
    configure_logging()
    mode = sys.argv[1]
    S = "sentinel-7f3a91"
    if mode == "excepthook":
        raise ValueError(S)
    if mode == "thread":
        def run():
            raise KeyError(S)
        t = threading.Thread(target=run)
        t.start()
        t.join()
    if mode == "unraisable":
        class Bad:
            def __del__(self):
                raise RuntimeError(S)
        Bad()
    """
)


@pytest.mark.parametrize(
    ("mode", "exc"),
    [
        ("excepthook", "ValueError"),
        ("thread", "KeyError"),
        ("unraisable", "RuntimeError"),
    ],
)
def test_interpreter_hooks_log_type_only(mode: str, exc: str) -> None:
    result = subprocess.run(
        [sys.executable, "-c", _HOOK_SCRIPT, mode],
        capture_output=True,
        text=True,
        check=False,
        cwd=_ROOT,
    )
    assert result.stderr == f"internal_error type={exc}\n"
    assert SENTINEL not in result.stdout + result.stderr
