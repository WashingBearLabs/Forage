"""Shared pytest configuration for the Forage suite.

Two jobs:

1. **Importability.** Forage keeps a flat module layout, so ``retrieval_app``,
   ``models``, ``cache``, ``url_validator``, ``pipeline`` and ``promptguard``
   live at the repo root. Putting that root on ``sys.path`` once here replaces
   the per-module ``sys.path.insert`` dance the suite carried while it lived
   inside Poppy (where the modules sat under ``services/retrieval/``).

2. **Hermeticity.** Every outbound call in this suite is mocked (DNS, httpx,
   transformers/torch). ``pytest-socket`` turns a regression that reaches the
   real network into a loud ``SocketBlockedError`` instead of a slow, flaky
   pass. Unix sockets stay allowed — asyncio's event-loop self-pipe is one.

3. **No inherited credentials.** The weight-acquisition environment variables
   and ``VALKEY_URL`` are cleared before every test. A developer who exports
   ``HF_TOKEN`` or ``FORAGE_MIRROR_TOKEN`` in their shell — the people most
   likely to, being the ones who vendor the weights — would otherwise run a
   *different* suite from CI's: paths that assert "this source is skipped"
   would quietly take the configured branch instead. The socket guard would
   catch a real fetch, but only after the branch had already diverged.

   ``VALKEY_URL`` joined them with `feature-forage-cache-fallback` US-002,
   which made an unset one *select a different storage backend*: a developer
   pointing one at their own Valkey would run every lifespan test against the
   Valkey path CI runs against memory, and the credential such a URL routinely
   carries would be in the process the suite's log-leak assertions read.
"""

from __future__ import annotations

import importlib
import shutil
import sys
import tempfile
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from pytest_socket import disable_socket

from pipeline import fetch_transport

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))


def pytest_sessionstart(session: pytest.Session) -> None:
    """Fail the session up front when no torch extra is installed.

    Torch lives in the ``cpu`` / ``cuda`` extras, so a bare ``uv sync`` (or
    ``--extra dev`` alone) builds an environment in which half the suite dies
    with an unrelated-looking ImportError.
    """
    require_torch()


def require_torch() -> None:
    try:
        importlib.import_module("torch")
    except ImportError:
        raise pytest.UsageError(
            "torch is not installed — install with `uv sync --extra dev --extra cpu`"
        ) from None


# Cleared for every test; a test that wants one sets it with `monkeypatch`,
# which runs after this fixture and is undone after the test.
_CLEARED_ENV_VARS = (
    "HF_TOKEN",
    "HF_HOME",
    "FORAGE_MODEL_ID",
    "FORAGE_MODEL_REVISION",
    "FORAGE_WEIGHTS_MIRROR",
    "FORAGE_MIRROR_TOKEN",
    "VALKEY_URL",
    "FORAGE_SEARCH_PROVIDERS",
    "FORAGE_BRAVE_API_KEY",
    "FORAGE_CACHE_HMAC_KEY",
    "FORAGE_API_TOKEN",
    "FORAGE_DEVICE",
    "FORAGE_DEVICE_FALLBACK",
    "FORAGE_EXTRACT_ROUTE_ENABLED",
    "FORAGE_MCP_ENABLED",
    "FORAGE_CONFIG_OVERLAY",
    "FORAGE_FETCH_TRANSPORT",
    "FORAGE_EGRESS_STATUS_SOCKET",
)


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--regenerate-search-pins",
        action="store_true",
        default=False,
        help="Rewrite the synthetic search wire, counter and exhaustion fixtures.",
    )


@pytest.fixture(autouse=True)
def forbid_network() -> None:
    """Block real network access for every test in the suite."""
    disable_socket(allow_unix_socket=True)


# Captured before any guard runs, so the one test of the real factory can reach it.
REAL_NEW_CURL_SESSION = fetch_transport.new_curl_session


class CurlSessionBlockedError(RuntimeError):
    """Raised by the suite's guard when a test builds a real curl session."""


_CURL_SESSION_BLOCKED = (
    "a real curl_cffi session was requested in a test; libcurl opens native "
    "sockets that pytest-socket cannot see. Inject a fake by patching "
    "pipeline.fetch_transport.new_curl_session."
)


def _blocked_curl_session(**_options: object) -> object:
    raise CurlSessionBlockedError(_CURL_SESSION_BLOCKED)


@pytest.fixture(autouse=True)
def forbid_real_curl_sessions(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make any un-injected curl session raise instead of touching the network.

    A test that wants a session patches ``new_curl_session`` with its own fake
    after this fixture runs (``monkeypatch`` stacks), which replaces the guard.
    """
    monkeypatch.setattr(fetch_transport, "new_curl_session", _blocked_curl_session)


@pytest.fixture(autouse=True)
def forbid_inherited_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run every test against an environment with no inherited configuration."""
    for name in _CLEARED_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def default_to_httpx_transport(
    forbid_inherited_credentials: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Select ``httpx`` for tests; the shipped default is ``impersonate``.

    App-level tests boot the shipped ``config.yaml`` and patch httpx. A test
    overrides this with its own ``setenv`` or ``delenv``.
    """
    monkeypatch.setenv("FORAGE_FETCH_TRANSPORT", "httpx")


@pytest.fixture(autouse=True)
def clear_manifest_entry_cache() -> None:
    """Each test owns the process-lifetime manifest memo it populates."""
    import model_fetcher

    model_fetcher._manifest_entry.cache_clear()


@contextmanager
def logging_restored() -> Generator[None]:
    """Snapshot process-wide logging and interpreter hooks; put them back on exit.

    ``egress.logs.configure_logging()`` replaces root handlers, the root level,
    ``logging.raiseExceptions``, three interpreter hooks and
    ``warnings.showwarning``.
    """
    import logging
    import threading
    import warnings

    from egress import logs

    root = logging.getLogger()
    handlers = list(root.handlers)
    level = root.level
    raise_exceptions = logging.raiseExceptions
    hooks = (sys.excepthook, threading.excepthook, sys.unraisablehook)
    showwarning = warnings.showwarning
    on_error = logs._on_error
    try:
        yield
    finally:
        logging.captureWarnings(False)
        warnings.showwarning = showwarning
        for handler in list(root.handlers):
            root.removeHandler(handler)
        for handler in handlers:
            root.addHandler(handler)
        root.setLevel(level)
        logging.raiseExceptions = raise_exceptions
        sys.excepthook, threading.excepthook, sys.unraisablehook = hooks
        logs._on_error = on_error


@pytest.fixture
def restore_logging() -> Iterator[None]:
    """Undo ``configure_logging()`` after a test that calls it."""
    with logging_restored():
        yield


@pytest.fixture
def short_socket_dir() -> Iterator[Path]:
    """A directory short enough for an AF_UNIX path (104 bytes on macOS).

    pytest's ``tmp_path`` measures 111+ bytes there, so it cannot hold a socket.
    """
    path = Path(tempfile.mkdtemp(prefix="egp", dir="/tmp"))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)
