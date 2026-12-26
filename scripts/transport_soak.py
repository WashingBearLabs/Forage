"""Operator-only memory soak for the impersonating transport's per-hop sessions.

Runs ``--fetches`` sequential fetches through
:class:`~pipeline.fetch_transport.ImpersonateTransport`, one session per hop and
closed on exit, against a loopback server in a separate process (so the server's
memory is not measured). Prints ``rss:<fetches>:<kib>`` every
``--sample-every`` fetches, then ``slope_kib_per_1000:<float>``, the least
squares slope of those samples (``nan`` if there is only one).

It covers per-hop session create and close over plaintext loopback. It does not
cover TLS, HTTP/2 or BoringSSL contexts, so a leak in those paths does not show
here.

Linux only: it reads ``VmRSS`` from ``/proc/self/status``. Report only: the exit
status is 0 whatever the slope. Never a CI gate and not part of the image; run
it with ``uv run python -m scripts.transport_soak``, or mount it into an image
beside ``transport_smoke.py``::

    docker run --rm --network none -e PYTHONPATH=/app:/smoke \\
        -v "${PWD}/transport_smoke.py:/smoke/transport_smoke.py:ro" \\
        -v "${PWD}/scripts/transport_soak.py:/smoke/transport_soak.py:ro" \\
        --entrypoint /app/.venv/bin/python <image> /smoke/transport_soak.py

test_mapping:
  scripts/transport_soak.py: tests/test_transport_soak.py
"""

from __future__ import annotations

import argparse
import asyncio
import multiprocessing
import sys
from collections.abc import Awaitable, Callable, Generator, Sequence
from contextlib import contextmanager
from multiprocessing.connection import Connection
from pathlib import Path
from typing import NoReturn

import transport_smoke as smoke

DEFAULT_FETCHES = 20000
DEFAULT_SAMPLE_EVERY = 1000
SERVER_START_TIMEOUT_SECONDS = 30.0


class BadArgumentsError(Exception):
    """The command line was not usable."""


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise BadArgumentsError(message)


def _positive_int(value: str) -> int:
    number = int(value)
    if number <= 0:
        raise ValueError(value)
    return number


def parse_args(argv: Sequence[str] | None) -> tuple[int, int]:
    """``(fetches, sample_every)``, or :class:`BadArgumentsError`."""
    parser = _Parser(description="Soak the impersonating transport.")
    parser.add_argument("--fetches", type=_positive_int, default=DEFAULT_FETCHES)
    parser.add_argument(
        "--sample-every", type=_positive_int, default=DEFAULT_SAMPLE_EVERY
    )
    args = parser.parse_args(argv)
    if args.sample_every > args.fetches:
        raise BadArgumentsError("--sample-every exceeds --fetches")
    return args.fetches, args.sample_every


def parse_vmrss_kib(status: str) -> int:
    """The ``VmRSS`` value, in KiB, from the text of ``/proc/self/status``."""
    for line in status.splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1])
    raise ValueError("no VmRSS line")


def read_rss_kib() -> int:
    return parse_vmrss_kib(Path("/proc/self/status").read_text())


def slope_per_1000(samples: Sequence[tuple[int, int]]) -> float:
    """Least-squares slope of ``(fetches, kib)`` samples, in KiB per 1000 fetches."""
    if len(samples) < 2:
        return float("nan")
    mean_x = sum(x for x, _ in samples) / len(samples)
    mean_y = sum(y for _, y in samples) / len(samples)
    covariance = sum((x - mean_x) * (y - mean_y) for x, y in samples)
    variance = sum((x - mean_x) ** 2 for x, _ in samples)
    return 1000 * covariance / variance


def _emit(line: str) -> None:
    print(line, flush=True)


async def soak(
    fetches: int,
    sample_every: int,
    *,
    fetch_once: Callable[[], Awaitable[None]],
    read_rss: Callable[[], int] = read_rss_kib,
    emit: Callable[[str], None] = _emit,
) -> None:
    """Fetch *fetches* times, sampling RSS, then report the slope."""
    samples: list[tuple[int, int]] = []
    for done in range(1, fetches + 1):
        await fetch_once()
        if done % sample_every == 0 or done == fetches:
            kib = read_rss()
            samples.append((done, kib))
            emit(f"rss:{done}:{kib}")
    emit(f"slope_kib_per_1000:{slope_per_1000(samples):.3f}")


def _serve(pipe: Connection) -> None:
    """Server process: report the port, then serve until the parent hangs up."""
    with smoke.Server(smoke.respond(smoke.FIXTURE)) as server:
        pipe.send(server.port)
        try:
            pipe.recv()
        except EOFError:
            return


@contextmanager
def server_process() -> Generator[int]:
    """The loopback server in its own process; yields its port."""
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    process = context.Process(target=_serve, args=(child,), daemon=True)
    process.start()
    child.close()
    try:
        if not parent.poll(SERVER_START_TIMEOUT_SECONDS):
            raise TimeoutError("the server process did not start")
        yield parent.recv()
    finally:
        parent.close()  # EOF ends the server
        process.join(5.0)
        if process.is_alive():
            process.terminate()


def is_supported(platform: str) -> bool:
    return platform == "linux"


def main(argv: Sequence[str] | None = None) -> int:
    try:
        fetches, sample_every = parse_args(argv)
    except BadArgumentsError as exc:
        print(exc, file=sys.stderr)
        _emit("fail:bad-arguments")
        return 2
    if not is_supported(sys.platform):
        _emit("fail:unsupported-platform")
        return 2

    with server_process() as port:

        async def fetch_once() -> None:
            status, raw, _ = await smoke.fetch(smoke.pinned(port))
            # A soak of failing fetches would measure nothing.
            smoke.require(status == 200 and raw == smoke.FIXTURE)

        asyncio.run(soak(fetches, sample_every, fetch_once=fetch_once))
    return 0


if __name__ == "__main__":
    sys.exit(main())
