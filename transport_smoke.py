"""Real-libcurl smoke for the impersonating transport, run inside a built image.

CI mounts this file into the candidate image and runs it with the image's own
interpreter under ``--network none``. It drives
:class:`~pipeline.fetch_transport.ImpersonateTransport` at the seam with
:class:`~pipeline.fetch_transport.PinnedRequest` objects pointing at loopback
servers it starts itself. It never calls ``fetch_url``: ``validate_url``
correctly refuses loopback.

Output is one closed token per line, ``ok:version:<curl_cffi version>`` first,
then ``ok:<check>`` or ``fail:<check>`` for every name in :data:`CHECK_NAMES`.
Any failure exits non-zero.

Not part of the image, and not a pytest module (real sockets stay out of the
suite). ``--tls-dir`` holds a throwaway ``cert.pem`` / ``key.pem`` for
``pinned.invalid``.

test_mapping:
  transport_smoke.py: tests/test_transport_smoke.py
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import importlib.metadata
import os
import socket
import ssl
import sys
import threading
import time
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Generator,
    Mapping,
    Sequence,
)
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

import brotli
import zstandard

from pipeline.bounded_body import (
    IMPERSONATE_ENCODINGS,
    RAW_BODY_CAP_FACTOR,
    BodyTooLarge,
    read_bounded_stream,
)
from pipeline.fetch_transport import (
    CurlHopResponse,
    FetchTransportError,
    ImpersonateTransport,
    PinnedRequest,
)
from url_validator import CanonicalHost, canonicalize_host

ENCODINGS = ("gzip", "br", "zstd")

CHECK_NAMES: tuple[str, ...] = (
    *(f"undecoded-{e}" for e in ENCODINGS),
    *(f"bomb-refused-{e}" for e in ENCODINGS),
    "pin-applied",
    "pin-canonical",
    "pin-not-dns",
    "proxy-env-ignored",
    "redirect-abort",
    "raw-cap-abort",
    "tls-verify-refuses",
    "tls-http11-fallback",
    "profile-headers",
    "plaintext-http11",
)

CHECK_TIMEOUT_SECONDS = 20.0
HOP_TIMEOUT_SECONDS = 15.0

MIB = 1024 * 1024
HOST = "pinned.invalid"  # resolves only through libcurl's RESOLVE table
FIXTURE = b"forage transport smoke fixture\n" * 512

BOMB_MAX_BYTES = 8 * MIB
ZSTD_BOMB_WINDOW_LOG = 21  # 2 MiB

REDIRECT_BODY_BYTES = 512 * MIB
REDIRECT_MAX_WRITTEN = 16 * MIB
REDIRECT_MAX_SECONDS = 2.0
REDIRECT_MAX_RSS_GROWTH = 64 * MIB

RAW_CAP_MAX_BYTES = 4 * MIB  # the transport's raw limit is RAW_BODY_CAP_FACTOR x this
RAW_CAP_RSS_HEADROOM = 64 * MIB
RAW_CAP_SERVER_LIMIT = 256 * MIB  # "endless", but a regression still ends

PROXY_VARIABLES = (
    "ALL_PROXY",
    "all_proxy",
    "HTTP_PROXY",
    "http_proxy",
    "HTTPS_PROXY",
    "https_proxy",
)

# (body to serve, its Content-Encoding) -> the raw bytes the transport yielded.
Fetcher = Callable[[bytes, str], Awaitable[bytes]]
Decoder = Callable[[bytes, str, int], Awaitable[bytes]]
Check = Callable[[], Awaitable[None]]


class CheckFailedError(Exception):
    """A smoke assertion did not hold."""


def require(condition: bool) -> None:
    if not condition:
        raise CheckFailedError


# ---------------------------------------------------------------------------
# Loopback servers
# ---------------------------------------------------------------------------


@dataclass
class Seen:
    """What a server observed."""

    connections: int = 0
    request: bytes = b""
    written: int = 0
    alpn: str | None = None


Handler = Callable[[socket.socket, Seen], None]


class Server:
    """A threaded loopback listener; one handler call per connection."""

    def __init__(
        self,
        handler: Handler,
        *,
        ip: str = "127.0.0.1",
        port: int = 0,
        tls: ssl.SSLContext | None = None,
    ) -> None:
        self.seen = Seen()
        self.done = threading.Event()
        self._handler = handler
        self._tls = tls
        self._socket = socket.create_server((ip, port))
        self.port: int = self._socket.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def __enter__(self) -> Server:
        return self

    def __exit__(self, *_: object) -> None:
        self._socket.close()

    def _accept(self) -> None:
        while True:
            try:
                conn, _ = self._socket.accept()
            except OSError:
                return
            self.seen.connections += 1
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        # The client hanging up mid-write is what several checks expect.
        try:
            with suppress(OSError):
                conn.settimeout(HOP_TIMEOUT_SECONDS)
                if self._tls is not None:
                    tls_conn = self._tls.wrap_socket(conn, server_side=True)
                    self.seen.alpn = tls_conn.selected_alpn_protocol()
                    conn = tls_conn
                data = b""
                while b"\r\n\r\n" not in data:
                    chunk = conn.recv(65536)
                    if not chunk:
                        return
                    data += chunk
                self.seen.request = data
                self._handler(conn, self.seen)
        finally:
            conn.close()
            self.done.set()


def respond(body: bytes, encoding: str | None = None) -> Handler:
    def handler(conn: socket.socket, seen: Seen) -> None:
        head = f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n"
        if encoding is not None:
            head += f"Content-Encoding: {encoding}\r\n"
        conn.sendall((head + "Connection: close\r\n\r\n").encode() + body)

    return handler


def stream_zeros(head: str, total: int) -> Handler:
    """Send *head*, then up to *total* zero bytes, counting what was accepted."""

    def handler(conn: socket.socket, seen: Seen) -> None:
        conn.sendall((head + "Connection: close\r\n\r\n").encode())
        block = bytes(65536)
        while seen.written < total:
            conn.sendall(block)
            seen.written += len(block)

    return handler


# ---------------------------------------------------------------------------
# Driving the transport
# ---------------------------------------------------------------------------


def pinned(
    port: int,
    *,
    scheme: str = "http",
    hostname: str = HOST,
    ip: str = "127.0.0.1",
) -> PinnedRequest:
    return PinnedRequest(scheme=scheme, hostname=hostname, ip=ip, port=port, target="/")


async def fetch(
    request: PinnedRequest, *, max_content_bytes: int = BOMB_MAX_BYTES
) -> tuple[int, bytes, str]:
    """One hop: status, raw body and the address libcurl connected to."""
    transport = ImpersonateTransport(max_content_bytes=max_content_bytes)
    async with (
        transport.open(timeout=HOP_TIMEOUT_SECONDS, user_agents=()) as opener,
        opener.hop(request) as response,
    ):
        if not isinstance(response, CurlHopResponse):
            raise CheckFailedError
        primary_ip = response.primary_ip
        raw = b"".join([chunk async for chunk in response.aiter_raw()])
        return response.status_code, raw, primary_ip


async def served_fetch(body: bytes, encoding: str) -> bytes:
    with Server(respond(body, encoding)) as server:
        _, raw, _ = await fetch(pinned(server.port))
    return raw


async def _one_chunk(data: bytes) -> AsyncIterator[bytes]:
    yield data


async def decode(raw: bytes, encoding: str, max_bytes: int) -> bytes:
    return await read_bounded_stream(
        _one_chunk(raw),
        content_encoding=encoding,
        content_length=str(len(raw)),
        max_bytes=max_bytes,
        accepted_encodings=IMPERSONATE_ENCODINGS,
    )


def compress(data: bytes, encoding: str) -> bytes:
    if encoding == "gzip":
        return gzip.compress(data)
    if encoding == "br":
        return brotli.compress(data, quality=5)
    # Streaming, so no content size is recorded and the window stays as set.
    params = zstandard.ZstdCompressionParameters(window_log=ZSTD_BOMB_WINDOW_LOG)
    stream = zstandard.ZstdCompressor(compression_params=params).compressobj()
    return stream.compress(data) + stream.flush()


def rss_bytes() -> int:
    """This process's VmRSS. Linux only; anywhere else the check fails."""
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1]) * 1024
    raise CheckFailedError


class RssPeak:
    """Sample VmRSS in the background and report the peak growth."""

    def __enter__(self) -> RssPeak:
        self._start = self._peak = rss_bytes()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._sample, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._stop.set()
        self._thread.join()
        self._peak = max(self._peak, rss_bytes())

    def _sample(self) -> None:
        while not self._stop.wait(0.005):
            self._peak = max(self._peak, rss_bytes())

    @property
    def growth(self) -> int:
        return self._peak - self._start


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------


async def check_undecoded(
    encoding: str, *, fetcher: Fetcher = served_fetch, decoder: Decoder = decode
) -> None:
    body = compress(FIXTURE, encoding)
    raw = await fetcher(body, encoding)
    require(raw == body)
    require(await decoder(raw, encoding, BOMB_MAX_BYTES) == FIXTURE)


async def check_bomb_refused(
    encoding: str, *, fetcher: Fetcher = served_fetch, decoder: Decoder = decode
) -> None:
    body = compress(bytes(BOMB_MAX_BYTES + 1), encoding)
    # The bomb must fit under the transport's raw cap, or MAXFILESIZE (not the
    # decoder) would be what refuses it.
    require(len(body) <= RAW_BODY_CAP_FACTOR * BOMB_MAX_BYTES)
    raw = await fetcher(body, encoding)
    require(raw == body)
    try:
        await decoder(raw, encoding, BOMB_MAX_BYTES)
    except BodyTooLarge:
        return
    raise CheckFailedError


async def check_pin_applied() -> None:
    with Server(respond(FIXTURE)) as server:
        status, raw, primary_ip = await fetch(pinned(server.port))
    require(status == 200 and raw == FIXTURE and primary_ip == "127.0.0.1")


async def check_pin_canonical() -> None:
    canonical = canonicalize_host("Pinned.INVALID.")
    if not isinstance(canonical, CanonicalHost):
        raise CheckFailedError
    with Server(respond(FIXTURE)) as server:
        status, raw, primary_ip = await fetch(
            pinned(server.port, hostname=canonical.host)
        )
    require(status == 200 and raw == FIXTURE and primary_ip == "127.0.0.1")


async def check_pin_not_dns() -> None:
    with (
        Server(respond(FIXTURE), ip="127.0.0.2") as server,
        Server(respond(b"decoy"), ip="127.0.0.1", port=server.port) as decoy,
    ):
        _, raw, primary_ip = await fetch(
            pinned(server.port, hostname="localhost", ip="127.0.0.2")
        )
    require(raw == FIXTURE and primary_ip == "127.0.0.2")
    require(server.seen.connections >= 1 and decoy.seen.connections == 0)


@contextmanager
def temp_environ(
    set_vars: Mapping[str, str] | None = None, unset: Sequence[str] = ()
) -> Generator[None]:
    """Set and unset environment variables, restoring every touched name.

    The checks run in one process, so a missed restore would leak into the
    checks after it; this is the only place that mutates ``os.environ``.
    """
    to_set = dict(set_vars or {})
    names = {*to_set, *unset}
    saved = {name: os.environ.get(name) for name in names}
    try:
        for name in unset:
            os.environ.pop(name, None)
        os.environ.update(to_set)
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


async def check_proxy_env_ignored() -> None:
    with Server(respond(FIXTURE)) as server, Server(respond(b"proxy")) as proxy:
        proxy_url = f"http://127.0.0.1:{proxy.port}"
        with temp_environ(dict.fromkeys(PROXY_VARIABLES, proxy_url)):
            _, raw, _ = await fetch(pinned(server.port))
    require(raw == FIXTURE and proxy.seen.connections == 0)


async def check_redirect_abort() -> None:
    head = (
        "HTTP/1.1 302 Found\r\nLocation: /next\r\n"
        f"Content-Length: {REDIRECT_BODY_BYTES}\r\n"
    )
    # A cap far above the announced length, so MAXFILESIZE cannot be what
    # ends this hop.
    transport = ImpersonateTransport(max_content_bytes=REDIRECT_BODY_BYTES)
    with Server(stream_zeros(head, REDIRECT_BODY_BYTES)) as server:
        with RssPeak() as rss:
            started = time.monotonic()
            async with (
                transport.open(timeout=HOP_TIMEOUT_SECONDS, user_agents=()) as opener,
                opener.hop(pinned(server.port)) as response,
            ):
                require(response.status_code == 302)
            elapsed = time.monotonic() - started
        finished = await asyncio.to_thread(server.done.wait, 5.0)
    require(finished and server.seen.written < REDIRECT_MAX_WRITTEN)
    require(elapsed < REDIRECT_MAX_SECONDS)
    require(rss.growth < REDIRECT_MAX_RSS_GROWTH)


async def check_raw_cap_abort() -> None:
    raw_limit = RAW_BODY_CAP_FACTOR * RAW_CAP_MAX_BYTES
    transport = ImpersonateTransport(max_content_bytes=RAW_CAP_MAX_BYTES)
    consumed = 0
    aborted = False
    head = "HTTP/1.1 200 OK\r\n"
    with Server(stream_zeros(head, RAW_CAP_SERVER_LIMIT)) as server, RssPeak() as rss:
        try:
            async with (
                transport.open(timeout=HOP_TIMEOUT_SECONDS, user_agents=()) as opener,
                opener.hop(pinned(server.port)) as response,
            ):
                async for chunk in response.aiter_raw():
                    consumed += len(chunk)
                    require(consumed <= raw_limit + MIB)
                    await asyncio.sleep(0.001)  # deliberately slow
        except FetchTransportError:
            aborted = True
    require(aborted and rss.growth < raw_limit + RAW_CAP_RSS_HEADROOM)


def _tls_context(tls_dir: Path) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(tls_dir / "cert.pem", tls_dir / "key.pem")
    context.set_alpn_protocols(["http/1.1"])
    return context


async def check_tls_verify_refuses(tls_dir: Path) -> None:
    with (
        temp_environ(unset=("CURL_CA_BUNDLE",)),
        Server(respond(FIXTURE), tls=_tls_context(tls_dir)) as server,
    ):
        try:
            await fetch(pinned(server.port, scheme="https"))
        except FetchTransportError as exc:
            require(exc.token == "tls_failed" and server.seen.connections >= 1)
            return
    raise CheckFailedError


async def check_tls_http11_fallback(tls_dir: Path) -> None:
    with (
        temp_environ({"CURL_CA_BUNDLE": str(tls_dir / "cert.pem")}),
        Server(respond(FIXTURE), tls=_tls_context(tls_dir)) as server,
    ):
        status, raw, _ = await fetch(pinned(server.port, scheme="https"))
    require(status == 200 and raw == FIXTURE and server.seen.alpn == "http/1.1")


def parse_request(request: bytes) -> tuple[str, dict[str, str]]:
    """The request line and the headers, names lower-cased."""
    lines = request.split(b"\r\n\r\n", 1)[0].decode("latin-1").split("\r\n")
    headers: dict[str, str] = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    return lines[0], headers


def check_profile(request: bytes) -> None:
    _, headers = parse_request(request)
    require("Chrome/" in headers.get("user-agent", ""))
    offered = {t.strip() for t in headers.get("accept-encoding", "").split(",")}
    require({"br", "zstd"} <= offered)


def check_plaintext(request: bytes) -> None:
    line, headers = parse_request(request)
    require(line.endswith(" HTTP/1.1"))
    # The transport pins an http_version that suppresses the h2c upgrade.
    require("h2c" not in headers.get("upgrade", "").lower())
    require("http2-settings" not in headers)


async def check_profile_headers() -> None:
    with Server(respond(FIXTURE)) as server:
        await fetch(pinned(server.port))
    check_profile(server.seen.request)


async def check_plaintext_http11() -> None:
    with Server(respond(FIXTURE)) as server:
        status, raw, _ = await fetch(pinned(server.port))
    require(status == 200 and raw == FIXTURE)
    check_plaintext(server.seen.request)


def build_checks(tls_dir: Path) -> dict[str, Check]:
    """Every check by name, in the order of :data:`CHECK_NAMES`."""
    checks: dict[str, Check] = {}
    for encoding in ENCODINGS:
        checks[f"undecoded-{encoding}"] = lambda e=encoding: check_undecoded(e)
    for encoding in ENCODINGS:
        checks[f"bomb-refused-{encoding}"] = lambda e=encoding: check_bomb_refused(e)
    checks["pin-applied"] = check_pin_applied
    checks["pin-canonical"] = check_pin_canonical
    checks["pin-not-dns"] = check_pin_not_dns
    checks["proxy-env-ignored"] = check_proxy_env_ignored
    checks["redirect-abort"] = check_redirect_abort
    checks["raw-cap-abort"] = check_raw_cap_abort
    checks["tls-verify-refuses"] = lambda: check_tls_verify_refuses(tls_dir)
    checks["tls-http11-fallback"] = lambda: check_tls_http11_fallback(tls_dir)
    checks["profile-headers"] = check_profile_headers
    checks["plaintext-http11"] = check_plaintext_http11
    return checks


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


def _emit(token: str) -> None:
    print(token, flush=True)


async def run_checks(
    checks: dict[str, Check],
    *,
    version: str,
    emit: Callable[[str], None] = _emit,
    timeout: float = CHECK_TIMEOUT_SECONDS,
) -> int:
    """Run every check, emit one token each, and return the exit status."""
    emit(f"ok:version:{version}")
    status = 0
    for name, check in checks.items():
        try:
            await asyncio.wait_for(check(), timeout)
        except Exception as exc:
            status = 1
            # The type only, on stderr, to diagnose a red run.
            print(f"{name}: {type(exc).__name__}", file=sys.stderr, flush=True)
            emit(f"fail:{name}")
        else:
            emit(f"ok:{name}")
    return status


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Smoke the impersonating transport.")
    parser.add_argument("--tls-dir", type=Path, default=Path("/smoke/tls"))
    args = parser.parse_args(argv)

    version = importlib.metadata.version("curl_cffi")

    return asyncio.run(run_checks(build_checks(args.tls_dir), version=version))


if __name__ == "__main__":
    sys.exit(main())
