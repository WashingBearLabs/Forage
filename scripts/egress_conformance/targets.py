"""The fake LAN targets: plain HTTP on 80, a TLS-shaped echo on 443, a listener on 22.

``python -m scripts.egress_conformance.targets`` serves all three on ``0.0.0.0``
inside the ``targets`` container, which is the only thing on ``conformance-lan``
besides the proxies. Standard library only.

* **80** answers any request head with ``200`` and the fixed ``PLAIN_BODY``.
* **443** echoes, but only once the first byte is ``0x16`` (a TLS record). Anything
  else is closed without a reply, so a tunnel that carries a non-TLS first byte
  shows no echo.
* **22** accepts and closes. It exists so ``bad-port`` has a real listener behind
  the refusal: if the proxy let the connection through, it would succeed.

The handlers take a reader and a writer so a test can drive them with in-memory
streams. Nothing here logs a request, a header or a body.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
from typing import Final

from scripts.egress_conformance.registry import PLAIN_BODY

HTTP_PORT: Final = 80
TLS_PORT: Final = 443
SSH_PORT: Final = 22
TLS_RECORD_BYTE: Final = 0x16
_HEAD_END: Final = b"\r\n\r\n"
_HEAD_MAX: Final = 8192
_CHUNK: Final = 4096

PLAIN_REPLY: Final = (
    b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n"
    b"Content-Length: %d\r\nConnection: close\r\n\r\n%s" % (len(PLAIN_BODY), PLAIN_BODY)
)


async def _close(writer: asyncio.StreamWriter) -> None:
    writer.close()
    with contextlib.suppress(OSError, asyncio.CancelledError):
        await writer.wait_closed()


async def handle_http(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    """Read one request head, answer it with the fixed body, close."""
    try:
        head = b""
        while _HEAD_END not in head and len(head) < _HEAD_MAX:
            chunk = await reader.read(_CHUNK)
            if not chunk:
                return
            head += chunk
        writer.write(PLAIN_REPLY)
        await writer.drain()
    except OSError:
        pass
    finally:
        await _close(writer)


async def handle_tls(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    """Echo everything, provided the first byte is a TLS record type."""
    try:
        data = await reader.read(_CHUNK)
        if not data or data[0] != TLS_RECORD_BYTE:
            return
        while data:
            writer.write(data)
            await writer.drain()
            data = await reader.read(_CHUNK)
    except OSError:
        pass
    finally:
        await _close(writer)


async def handle_listener(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    """Accept and close: a listener, nothing more."""
    del reader
    await _close(writer)


async def serve(host: str = "0.0.0.0") -> None:
    servers = [
        await asyncio.start_server(handler, host, port)
        for port, handler in (
            (HTTP_PORT, handle_http),
            (TLS_PORT, handle_tls),
            (SSH_PORT, handle_listener),
        )
    ]
    async with contextlib.AsyncExitStack() as stack:
        for server in servers:
            await stack.enter_async_context(server)
        await asyncio.gather(*(server.serve_forever() for server in servers))


def main() -> int:
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(serve())
    return 0


if __name__ == "__main__":
    sys.exit(main())
