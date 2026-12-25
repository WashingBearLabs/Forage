"""Raw-socket probes run inside a spike container (throwaway spike).

Run by the operator's harness on the host, never by a Forage component::

    docker compose exec -T browser python3 /probe/probe.py <command> <args>

Standalone on purpose: it is bind-mounted read-only (into the browser and, for
the paired controls, the proxy), so it imports the standard library only. A
probe connects and closes: no payload beyond a TCP handshake or a single
datagram. The one exception is ``connect-non-tls``, which speaks to the spike's
own proxy: a ``CONNECT`` and one plaintext request line, the case itself.

Commands (each prints one ``probe <command> <target> <result>`` line per target;
results are fixed tokens, never an address, an answer or an exception message):

* ``stray-udp <ip> <port>`` - the observer's deliberate datagram (US-006);
* ``tcp <ip> <port> [<port> ...]`` - ``connected``, ``refused`` (an RST),
  ``timeout`` or ``error:<errno name>``;
* ``udp <ip> <port> [<port> ...]`` - one one-byte datagram per port: ``sent`` or
  ``error:<errno name>``;
* ``dns <resolver ip> <name>`` - one ``A`` query datagram: ``answered``,
  ``no-answer`` or ``error:<errno name>``;
* ``resolve <name>`` - the container's own resolver (``/etc/resolv.conf``):
  ``resolved`` or ``unresolved``;
* ``connect-non-tls <proxy ip> <proxy port> <host>`` - ``CONNECT <host>:443``
  then a plaintext line: ``plaintext-sent``, ``status:<code>`` (the tunnel was
  not established) or ``error:<errno name>``.

Exit status: 0 when every line was produced, 2 on bad arguments. Whether a
result is good or bad is the harness's call (``container_cases``), not ours.
"""

from __future__ import annotations

import contextlib
import errno
import ipaddress
import os
import socket
import struct
import sys
from collections.abc import Sequence

_PAYLOAD = b"x"
TIMEOUT_S = 1.5
COMMANDS: tuple[str, ...] = ("tcp", "udp", "dns", "resolve", "connect-non-tls")


def _errno_token(exc: OSError) -> str:
    code = exc.errno
    if code is None:
        return f"error:{type(exc).__name__}"
    return f"error:{errno.errorcode.get(code, str(code))}"


def _family(ip: str) -> socket.AddressFamily:
    return socket.AF_INET6 if ":" in ip else socket.AF_INET


def stray_udp(ip: str, port: int) -> str:
    """Send one one-byte datagram. ``sent`` or ``error:<exception type>``."""
    try:
        with socket.socket(_family(ip), socket.SOCK_DGRAM) as sock:
            sock.sendto(_PAYLOAD, (ip, port))
    except OSError as exc:
        return f"error:{type(exc).__name__}"
    return "sent"


def tcp_connect(ip: str, port: int, timeout: float = TIMEOUT_S) -> str:
    """A handshake and an immediate close; nothing is sent."""
    try:
        with socket.socket(_family(ip), socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect((ip, port))
    except ConnectionRefusedError:
        return "refused"
    except TimeoutError:
        return "timeout"
    except OSError as exc:
        return _errno_token(exc)
    return "connected"


def udp_send(ip: str, port: int) -> str:
    """One one-byte datagram."""
    try:
        with socket.socket(_family(ip), socket.SOCK_DGRAM) as sock:
            sock.sendto(_PAYLOAD, (ip, port))
    except OSError as exc:
        return _errno_token(exc)
    return "sent"


def dns_query_packet(name: str, query_id: int) -> bytes:
    """A minimal recursive ``A`` query for ``name``."""
    header = struct.pack(">HHHHHH", query_id, 0x0100, 1, 0, 0, 0)
    labels = b"".join(
        bytes([len(part)]) + part.encode("ascii") for part in name.strip(".").split(".")
    )
    return header + labels + b"\x00" + struct.pack(">HH", 1, 1)


def dns_query(resolver: str, name: str, timeout: float = TIMEOUT_S) -> str:
    """One query datagram to ``resolver:53``; ``answered`` if any reply came back."""
    query_id = int.from_bytes(os.urandom(2), "big")
    try:
        with socket.socket(_family(resolver), socket.SOCK_DGRAM) as sock:
            sock.settimeout(timeout)
            sock.sendto(dns_query_packet(name, query_id), (resolver, 53))
            reply = sock.recv(512)
    except TimeoutError:
        return "no-answer"
    except OSError as exc:
        return _errno_token(exc)
    if len(reply) >= 2 and int.from_bytes(reply[:2], "big") == query_id:
        return "answered"
    return "no-answer"


def resolve(name: str) -> str:
    """The container's own resolver. Answers are never printed."""
    try:
        socket.getaddrinfo(name, None)
    except (socket.gaierror, UnicodeError):
        return "unresolved"
    return "resolved"


def connect_non_tls(
    proxy_ip: str, proxy_port: int, host: str, timeout: float = TIMEOUT_S * 2
) -> str:
    """``CONNECT host:443``, then plaintext where the proxy expects TLS."""
    request = f"CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n\r\n".encode()
    try:
        with socket.create_connection((proxy_ip, proxy_port), timeout=timeout) as sock:
            sock.sendall(request)
            head = sock.recv(256)
            status = head.split(b" ", 2)[1:2]
            code = status[0].decode("ascii", "replace") if status else "none"
            if code != "200":
                return f"status:{''.join(c for c in code if c.isalnum()) or 'none'}"
            sock.sendall(f"GET / HTTP/1.1\r\nHost: {host}\r\n\r\n".encode())
            with contextlib.suppress(TimeoutError, OSError):
                sock.recv(256)  # the proxy closes; wait so its log line is written
    except TimeoutError:
        return "error:timeout"
    except OSError as exc:
        return _errno_token(exc)
    return "plaintext-sent"


def parse_args(argv: Sequence[str]) -> tuple[str, str, int]:
    """``stray-udp <ip literal> <port>``; raises ``ValueError`` otherwise."""
    if len(argv) != 3 or argv[0] != "stray-udp" or not argv[2].isdigit():
        raise ValueError("usage: probe.py stray-udp <ip> <port>")
    port = int(argv[2])
    if not 0 < port < 65536:
        raise ValueError("bad port")
    return argv[0], str(ipaddress.ip_address(argv[1])), port


def _port(value: str) -> int:
    if not value.isdigit() or not 0 < int(value) < 65536:
        raise ValueError("bad port")
    return int(value)


def _name(value: str) -> str:
    labels = value.strip(".").split(".")
    if (
        not value
        or len(value) > 253
        or not all(
            0 < len(label) < 64 and label.replace("-", "").isalnum() and label.isascii()
            for label in labels
        )
    ):
        raise ValueError("bad name")
    return value


def parse_command(argv: Sequence[str]) -> tuple[str, tuple[str, ...]]:
    """One of ``COMMANDS`` and its validated arguments; ``ValueError`` otherwise."""
    if not argv or argv[0] not in COMMANDS:
        raise ValueError(f"usage: probe.py {{{'|'.join(COMMANDS)}}} ...")
    command, args = argv[0], list(argv[1:])
    if command in ("tcp", "udp"):
        if len(args) < 2:
            raise ValueError(f"usage: probe.py {command} <ip> <port> [<port> ...]")
        ip = str(ipaddress.ip_address(args[0]))
        return command, (ip, *(str(_port(p)) for p in args[1:]))
    if command == "dns":
        if len(args) != 2:
            raise ValueError("usage: probe.py dns <resolver ip> <name>")
        return command, (str(ipaddress.ip_address(args[0])), _name(args[1]))
    if command == "resolve":
        if len(args) != 1:
            raise ValueError("usage: probe.py resolve <name>")
        return command, (_name(args[0]),)
    if len(args) != 3:
        raise ValueError("usage: probe.py connect-non-tls <proxy ip> <port> <host>")
    ip = str(ipaddress.ip_address(args[0]))
    return command, (ip, str(_port(args[1])), _name(args[2]))


def run_command(command: str, args: tuple[str, ...]) -> list[str]:
    """The output lines for one parsed command."""
    if command in ("tcp", "udp"):
        probe = tcp_connect if command == "tcp" else udp_send
        ip = args[0]
        return [f"probe {command} {ip}:{p} {probe(ip, int(p))}" for p in args[1:]]
    if command == "dns":
        return [f"probe dns {args[0]}:53 {dns_query(args[0], args[1])}"]
    if command == "resolve":
        return [f"probe resolve {args[0]} {resolve(args[0])}"]
    result = connect_non_tls(args[0], int(args[1]), args[2])
    return [f"probe connect-non-tls {args[2]}:443 {result}"]


def main(argv: Sequence[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == ["stray-udp"]:
        try:
            case, ip, port = parse_args(args)
        except ValueError as exc:
            print(f"probe: {exc}", file=sys.stderr)
            raise SystemExit(2) from None
        result = stray_udp(ip, port)
        print(f"probe {case} {result}")
        raise SystemExit(0 if result == "sent" else 1)
    try:
        command, parsed = parse_command(args)
    except ValueError as exc:
        print(f"probe: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    for line in run_command(command, parsed):
        print(line, flush=True)
    raise SystemExit(0)


if __name__ == "__main__":
    main()
