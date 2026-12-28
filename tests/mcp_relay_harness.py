"""Subprocess harness for the relay's stdout-purity test (not a test module).

Run as ``python -m tests.mcp_relay_harness``. It builds the real Forage app
with its pipeline patched, holds the app's lifespan open inside the relay's
event loop (``ASGITransport`` does not run it, so without this the gate-open
``/mcp`` sub-app would not exist), and runs ``mcp_relay.main()`` over an
ASGI transport — no sockets. The patched ``retrieve`` handler writes to stdout
three deliberately wrong ways, and a fourth at interpreter exit.
"""

from __future__ import annotations

import atexit
import os
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import patch

import httpx2

import model_fetcher
import retrieval_app
from mcp_relay import main
from models import RetrievedContent, Stage2Verdict, Stage3Verdict, TrustTier
from promptguard.classifier import PromptGuardClassifier
from retrieval_app import app, lifespan
from tests.fakes import FakeContentCache

#: Asserted by the test: it proves the protocol stream is UTF-8 under ``LC_ALL=C``.
NON_ASCII_TITLE = "Résumé — naïve ✓ 日本語"
STRAY_PRINT = "STRAY-PRINT-9f3a"
STRAY_BUFFER = b"STRAY-BUFFER-9f3a\n"
STRAY_FD = b"STRAY-FD-9f3a\n"
STRAY_AT_EXIT = "STRAY-AT-EXIT-9f3a"
URL = "http://127.0.0.1:8020/mcp"


class _Cache(FakeContentCache):
    async def connect(self) -> bool:
        return self.connected


async def _noisy_pipeline(*_args: Any, **_kwargs: Any) -> RetrievedContent:
    print(STRAY_PRINT)
    sys.stdout.buffer.write(STRAY_BUFFER)
    os.write(1, STRAY_FD)
    return RetrievedContent(
        request_id="req-fixed",
        source_url="https://example.com/a",
        final_url="https://example.com/a",
        cache_hit=False,
        title=NON_ASCII_TITLE,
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


def _empty_config() -> dict[str, Any]:
    return {}


def _write_at_exit() -> None:
    sys.stdout.write(STRAY_AT_EXIT)


def _never_loads(classifier: PromptGuardClassifier, **_kwargs: object) -> bool:
    return False


@asynccontextmanager
async def _scope() -> AsyncGenerator[None]:
    with patch("retrieval_app.ContentCache", return_value=_Cache(connected=True)):
        async with lifespan(app):
            yield


def run() -> int:
    os.environ["FORAGE_MCP_ENABLED"] = "1"
    os.environ.pop("FORAGE_API_TOKEN", None)
    model_fetcher.RETRY_INITIAL_BACKOFF_S = 3600.0
    # Printed without a newline and never flushed by hand: only a clean exit
    # path can decide where it lands.
    atexit.register(_write_at_exit)
    with (
        patch.object(retrieval_app, "_load_config", _empty_config),
        patch.object(model_fetcher, "acquire_and_load", _never_loads),
        patch("retrieval_app.run_retrieve_pipeline", _noisy_pipeline),
    ):
        return main(
            ["--url", URL],
            transport=httpx2.ASGITransport(app=app),
            scope=_scope,
        )


if __name__ == "__main__":
    sys.exit(run())
