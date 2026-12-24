"""CDP forwarder for the browser container (throwaway spike).

Chromium binds its DevTools port to ``127.0.0.1`` whatever
``--remote-debugging-address`` says, so CDP clients on the ``control`` network
need a forwarder. It listens on the browser's **control-interface address
only** (``FORAGE_SPIKE_CDP_BIND``, never an unspecified or loopback address)
and pipes bytes to ``127.0.0.1:9222`` unchanged: the ``Host`` header is never
rewritten. Clients connect by IP literal, which Chromium's Host check accepts,
and Chromium then builds ``webSocketDebuggerUrl`` from that same Host.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import os
import sys

UPSTREAM = ("127.0.0.1", 9222)
_CHUNK = 65536


class BindError(Exception):
    """The configured bind address is not a specific, non-loopback IP."""


def validate_bind(raw: str | None) -> tuple[str, int]:
    """``ip:port`` -> ``(ip, port)``; refuses ``0.0.0.0``, ``::``, loopback, names."""
    if not raw:
        raise BindError("FORAGE_SPIKE_CDP_BIND is required")
    host, sep, port_text = raw.strip().rpartition(":")
    if not sep or not port_text.isdigit() or not 0 < int(port_text) < 65536:
        raise BindError("bad port")
    try:
        addr = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        raise BindError("not an IP literal") from None
    if addr.is_unspecified or addr.is_loopback:
        raise BindError("bind must be the control-interface address")
    return str(addr), int(port_text)


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(_CHUNK):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, OSError):
        pass
    finally:
        with contextlib.suppress(Exception):
            writer.close()


async def _handle(
    client_r: asyncio.StreamReader, client_w: asyncio.StreamWriter
) -> None:
    try:
        up_r, up_w = await asyncio.open_connection(*UPSTREAM)
    except OSError:
        client_w.close()
        return
    await asyncio.gather(_pipe(client_r, up_w), _pipe(up_r, client_w))


async def serve(host: str, port: int) -> None:
    server = await asyncio.start_server(_handle, host, port)
    async with server:
        await server.serve_forever()


def main() -> None:
    try:
        host, port = validate_bind(os.environ.get("FORAGE_SPIKE_CDP_BIND"))
    except BindError as exc:
        print(f"cdp_forwarder: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    asyncio.run(serve(host, port))


if __name__ == "__main__":
    main()
