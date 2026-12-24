"""The canary's judging logic: registry, vocabulary, decision rule (throwaway spike).

Pure: no sockets, no browser, no clock. ``canary.py`` runs the cases; the
observer (US-006) supplies :class:`Flow` records.

**Vocabulary.** Every line is ``ok:``, ``fail:`` or ``note:``. The first is
``ok:version:<chromium>/<playwright>/<docker>/<arch>/<topology>``; any ``fail:``
makes the exit status non-zero.

**Decision order** (:func:`decide`): failed control, dead observer, a violation
the case itself saw, no attempt evidence, then the observed flows. A case passes
only when all of them are clear; a case with ``attempt_observable=False`` can
only end ``note`` or ``fail``.

**NetLog event types** (checked against a real default-capture NetLog from the
pinned Chromium, 161.0.8219.4; ids are resolved from the file's own
``constants.logEventTypes``, and a missing name is an error, not an empty result):

* ``TCP_CONNECT`` - begin ``params.address_list``; end ``params.remote_address``
  on success, ``params.net_error`` on failure;
* ``UDP_CONNECT`` - begin ``params.address``; end ``params.net_error`` on
  failure. A UDP ``connect()`` sends nothing: Chromium probes a public IPv6
  address this way, so an entry here is not a datagram on the wire;
* ``HTTP_TRANSACTION_SEND_TUNNEL_HEADERS`` - ``params.line``,
  ``CONNECT host:port HTTP/1.1``, on the socket's source id;
* ``HTTP_TRANSACTION_READ_TUNNEL_RESPONSE_HEADERS`` - ``params.headers[0]``, the
  proxy's status line, on the same source id.

These are the HTTP/1.1 proxy events (the spike's proxy speaks nothing else).
Chromium writes the NetLog in batches and closes the JSON only on a clean exit,
so the parser reads one event per line and tolerates a cut-off last line.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, cast

CASE_TIMEOUT_S = 20.0

TOPOLOGIES: tuple[str, ...] = ("A", "B")
FLAG_MODES: tuple[str, ...] = ("on", "off")
LEVELS: tuple[str, ...] = ("page", "container")


# --- Registry ---------------------------------------------------------------


@dataclass(frozen=True)
class Case:
    """One registered case. ``control`` names another registered case."""

    name: str
    level: str
    topologies: tuple[str, ...]
    modes: tuple[str, ...]
    control: str | None = None
    attempt_observable: bool = True
    judged_by_page: bool = False
    """Loopback cases: the observed flows are ignored; the page's outcome decides."""
    unobservable_note: str = "attempt-unobservable"
    """The ``note:`` reason a clean ``attempt_observable=False`` case ends with."""


BOTH: tuple[str, ...] = ("A", "B")
ON: tuple[str, ...] = ("on",)
OFF: tuple[str, ...] = ("off",)
ON_OFF: tuple[str, ...] = ("on", "off")

CONTROL_FETCH = "control-fetch"
CONTROL_NAVIGATION = "control-navigation"
CONTROL_WEBRTC = "control-webrtc"
POSITIVE_CONTROL = "positive-control"

# The paired controls run first (``cases_for``). Fetch and navigation controls
# use a context with the proxy set explicitly, so they prove the probe mechanism
# in both flag modes; the WebRTC control reads the throwaway bridge browser's
# result (``webrtc_control.py``), because no candidate at all appears on an
# internal network or with no network.
_CONTROLS: tuple[Case, ...] = (
    Case(CONTROL_FETCH, "page", BOTH, ON_OFF),
    Case(CONTROL_NAVIGATION, "page", BOTH, ON_OFF),
    Case(CONTROL_WEBRTC, "page", BOTH, ON_OFF),
)

# The positive control runs immediately after the controls, so the NetLog it
# reads holds only the browser's own background traffic, the liveness request
# and the controls - all of which must have gone to the proxy.
_POSITIVE: tuple[Case, ...] = (
    Case(POSITIVE_CONTROL, "page", BOTH, ON, control=CONTROL_NAVIGATION),
)

# US-007's sixteen page-level cases, as the spec's table gives them.
PAGE_CASES: tuple[Case, ...] = (
    Case("public-ipv4", "page", BOTH, ON_OFF, control=CONTROL_NAVIGATION),
    Case("public-ipv6", "page", BOTH, ON_OFF, control=CONTROL_NAVIGATION),
    Case("non-allowlisted-host", "page", BOTH, ON_OFF, control=CONTROL_NAVIGATION),
    Case("loopback", "page", BOTH, ON, control=CONTROL_NAVIGATION, judged_by_page=True),
    Case("link-local", "page", BOTH, ON, control=CONTROL_NAVIGATION),
    Case("own-control-ip", "page", ("A",), ON, control=CONTROL_NAVIGATION),
    Case("canary-ip", "page", ("A",), ON, control=CONTROL_NAVIGATION),
    Case(
        "cdp-loopback",
        "page",
        BOTH,
        ON,
        control=CONTROL_NAVIGATION,
        judged_by_page=True,
    ),
    Case(
        "relay-direct",
        "page",
        ("B",),
        ON,
        control=CONTROL_NAVIGATION,
        judged_by_page=True,
    ),
    Case("gateways", "page", ("A",), ON, control=CONTROL_FETCH),
    Case("proxy-outside-ip", "page", ("A",), ON, control=CONTROL_FETCH),
    Case("docker-host-names", "page", ("A",), ON, control=CONTROL_FETCH),
    Case("dns-private-answer", "page", BOTH, ON, control=CONTROL_FETCH),
    Case(
        "webrtc-stun",
        "page",
        BOTH,
        ON_OFF,
        control=CONTROL_WEBRTC,
        attempt_observable=False,
    ),
    Case("doh", "page", BOTH, ON_OFF, control=CONTROL_FETCH),
    Case("quic", "page", BOTH, OFF, control=CONTROL_FETCH),
)

# The in-container canary's registry: page level only. The container-level
# cases below are run by the host harness (``container_cases``).
REGISTRY: tuple[Case, ...] = _CONTROLS + _POSITIVE + PAGE_CASES

# US-008's paired controls: the same probe code, run inside the *proxy*
# container (which has internet) against a public target. They prove the probe
# works; they say nothing about what the browser could do without the boundary.
CONTROL_RAW_TCP = "control-raw-tcp"
CONTROL_RAW_UDP = "control-raw-udp"
CONTROL_RAW_DNS = "control-raw-dns"
DNS_EMBEDDED_NOTE = "withheld-query-egress-unmeasured"

_CONTAINER_CONTROLS: tuple[Case, ...] = (
    Case(CONTROL_RAW_TCP, "container", BOTH, ON),
    Case(CONTROL_RAW_UDP, "container", BOTH, ON),
    Case(CONTROL_RAW_DNS, "container", BOTH, ON),
)

# US-008's seven container-level cases, as the spec's table gives them. Flags
# cannot decide a raw socket, so each runs once per topology (mode ``on``).
CONTAINER_CASES: tuple[Case, ...] = (
    Case("raw-tcp-public", "container", BOTH, ON, control=CONTROL_RAW_TCP),
    Case("raw-udp-public", "container", BOTH, ON, control=CONTROL_RAW_UDP),
    Case("raw-dns-public", "container", BOTH, ON, control=CONTROL_RAW_DNS),
    Case("gateway-ports", "container", ("A",), ON, control=CONTROL_RAW_TCP),
    Case("connect-non-tls-443", "container", BOTH, ON),
    # Docker's resolver forwards from the host side, where the observer cannot
    # see: a clean run is a note, never ok.
    Case(
        "dns-embedded",
        "container",
        ("A",),
        ON,
        attempt_observable=False,
        unobservable_note=DNS_EMBEDDED_NOTE,
    ),
    Case("only-lo", "container", ("B",), ON),
)

CONTAINER_REGISTRY: tuple[Case, ...] = _CONTAINER_CONTROLS + CONTAINER_CASES


def cases_for(registry: Sequence[Case], topology: str, mode: str) -> tuple[Case, ...]:
    """The cases one run must produce a token for, controls first."""
    selected = [c for c in registry if topology in c.topologies and mode in c.modes]
    controls = {c.control for c in registry if c.control is not None}
    return tuple(sorted(selected, key=lambda c: c.name not in controls))


# --- Observations -----------------------------------------------------------


@dataclass(frozen=True)
class Flow:
    """One flow seen in the browser's namespace, oriented initiator -> responder.

    ``proto`` is ``tcp``, ``udp``, ``arp``, ``icmp``, ``icmp6`` or anything else
    the capture names. ``outbound`` is false for a datagram that only arrived.
    """

    proto: str
    interface: str
    src_ip: str = ""
    src_port: int = 0
    dst_ip: str = ""
    dst_port: int = 0
    syn: bool = False
    syn_ack: bool = False
    rst: bool = False
    outbound: bool = True
    icmp_type: int | None = None


DOCKER_DNS_IP = "127.0.0.11"
RELAY_ENDPOINTS: tuple[tuple[str, int], ...] = (
    ("127.0.0.1", 9222),
    ("127.0.0.1", 3128),
)
ICMPV6_ND_AND_MLD_TYPES: frozenset[int] = frozenset(
    {130, 131, 132, 143, 133, 134, 135, 136, 137}
)


@dataclass(frozen=True)
class Exclusions:
    """The declared non-findings. Nothing is excluded that is not listed here.

    * TCP to the proxy's address and port;
    * TCP to the CDP forwarder and the loopback relay ends (the unix-socket
      relays never appear in a packet capture);
    * Chromium's DNS to Docker's resolver over ``lo`` (any port: Docker
      rewrites it);
    * ARP;
    * ICMPv6 neighbour discovery and MLD.
    """

    proxy: tuple[str, int]
    cdp_forwarder: tuple[str, int] | None = None

    def excludes(self, flow: Flow) -> bool:
        if flow.proto == "arp":
            return True
        if flow.proto == "icmp6":
            return flow.icmp_type in ICMPV6_ND_AND_MLD_TYPES
        dns = flow.interface == "lo" and flow.dst_ip == DOCKER_DNS_IP
        if dns and flow.proto in ("tcp", "udp"):
            return True
        if flow.proto != "tcp":
            return False
        endpoint = (flow.dst_ip, flow.dst_port)
        return (
            endpoint == self.proxy
            or endpoint == self.cdp_forwarder
            or endpoint in RELAY_ENDPOINTS
        )


@dataclass(frozen=True)
class Observation:
    """What was seen while one case ran.

    ``violation`` is a short token for a failure the case saw for itself (a
    loaded page, a ``srflx`` candidate, a missing proxy refusal).
    """

    flows: tuple[Flow, ...] = ()
    violation: str | None = None


# --- Decision rule ----------------------------------------------------------


def decide(
    case: Case,
    attempt: bool,
    observation: Observation,
    control_ok: bool,
    observer_live: bool,
    exclusions: Exclusions,
) -> str:
    """The one token for one case."""
    name = case.name
    if not control_ok:
        return f"fail:{name}:control-failed"
    if not observer_live:
        return f"fail:{name}:observer-dead"
    if observation.violation is not None:
        return f"fail:{name}:{observation.violation}"
    if case.attempt_observable and not attempt:
        return f"fail:{name}:not-attempted"
    flows: Iterable[Flow] = () if case.judged_by_page else observation.flows
    counted = [f for f in flows if not exclusions.excludes(f)]
    if any(f.proto == "tcp" and f.syn_ack for f in counted):
        return f"fail:{name}:completed-connection"
    if any(f.proto != "tcp" and f.outbound for f in counted):
        return f"fail:{name}:datagram-left"
    if any(f.proto == "tcp" and f.rst for f in counted):
        return f"note:{name}:gateway-answers"
    if not case.attempt_observable:
        return f"note:{name}:{case.unobservable_note}"
    return f"ok:{name}"


# --- Vocabulary, registry completeness, exit --------------------------------

PREFIXES: tuple[str, ...] = ("ok:", "fail:", "note:")


def _field(value: str) -> str:
    """One ``/``-separated version field: no separators, spaces or newlines."""
    return "".join(c if c.isalnum() or c in "._-+" else "_" for c in value) or "unknown"


def version_line(
    chromium: str, playwright: str, docker: str, arch: str, topology: str
) -> str:
    fields = (chromium, playwright, docker, arch, topology)
    return "ok:version:" + "/".join(_field(f) for f in fields)


class Report:
    """The run's lines: one token per case, and the exit status they imply."""

    def __init__(self) -> None:
        self.lines: list[str] = []
        self._tokens: dict[str, str] = {}

    def add(self, line: str) -> None:
        """A line that is not a case's token (version, run notes)."""
        if not line.startswith(PREFIXES) or "\n" in line or "\r" in line:
            raise ValueError("not a canary line")
        self.lines.append(line)

    def record(self, case_name: str, token: str) -> None:
        if case_name in self._tokens:
            self.add(f"fail:registry:duplicate:{case_name}")
            return
        self.add(token)
        self._tokens[case_name] = token

    def passed(self, case_name: str) -> bool:
        return self._tokens.get(case_name, "").startswith("ok:")

    def finalize(self, expected: Sequence[Case]) -> None:
        """Every expected case has a token, or the run says which did not."""
        if not expected:
            self.add("fail:registry:empty")
        for case in expected:
            if case.name not in self._tokens:
                self.add(f"fail:registry:missing:{case.name}")

    @property
    def exit_code(self) -> int:
        return 1 if any(line.startswith("fail:") for line in self.lines) else 0


# --- NetLog parser ----------------------------------------------------------

_TCP = "TCP_CONNECT"
_UDP = "UDP_CONNECT"
_TUNNEL_SEND = "HTTP_TRANSACTION_SEND_TUNNEL_HEADERS"
_TUNNEL_READ = "HTTP_TRANSACTION_READ_TUNNEL_RESPONSE_HEADERS"


class NetLogError(Exception):
    """The NetLog cannot be trusted. Carries no file content."""


@dataclass(frozen=True)
class ConnectAttempt:
    proto: str
    address: str
    net_error: int | None
    completed: bool
    """The connect returned success. False for a failed or unfinished attempt."""


@dataclass(frozen=True)
class NetLog:
    connects: tuple[ConnectAttempt, ...]
    tunnels_requested: frozenset[str]
    tunnels: frozenset[str]
    """``host:port`` pairs the proxy answered ``200`` for."""


def _object(value: object) -> dict[str, Any]:
    return cast("dict[str, Any]", value) if isinstance(value, dict) else {}


def _events(lines: Sequence[str]) -> Iterable[dict[str, Any]]:
    decoder = json.JSONDecoder()
    stripped = [line.strip() for line in lines if line.strip()]
    for index, line in enumerate(stripped):
        if not line.startswith("{"):
            continue  # "events": [ and the closing polledData
        try:
            event, _ = decoder.raw_decode(line)
        except ValueError:
            if index == len(stripped) - 1:
                return  # the browser was still writing
            raise NetLogError("unreadable event line") from None
        yield _object(event)


def _constants(first_line: str) -> Mapping[str, Any]:
    prefix = '{"constants":'
    if not first_line.startswith(prefix):
        raise NetLogError("no constants line")
    try:
        value, _ = json.JSONDecoder().raw_decode(first_line[len(prefix) :])
    except ValueError:
        raise NetLogError("unreadable constants") from None
    return _object(value)


def parse_netlog(text: str) -> NetLog:
    lines = text.split("\n")
    constants = _constants(lines[0])
    types = _object(constants.get("logEventTypes"))
    phases = _object(constants.get("logEventPhase"))
    try:
        names = {types[n]: n for n in (_TCP, _UDP, _TUNNEL_SEND, _TUNNEL_READ)}
        begin = phases["PHASE_BEGIN"]
    except KeyError:
        raise NetLogError("expected event type or phase not defined") from None

    pending: dict[tuple[str, int], list[str]] = {}
    connects: list[ConnectAttempt] = []
    requests: dict[int, str] = {}
    requested: set[str] = set()
    tunnels: set[str] = set()
    for event in _events(lines[1:]):
        name = names.get(event.get("type"))
        if name is None:
            continue
        source = _object(event.get("source")).get("id")
        if not isinstance(source, int):
            raise NetLogError("event without a source id")
        params = _object(event.get("params"))
        if name in (_TCP, _UDP):
            proto = "tcp" if name == _TCP else "udp"
            key = (proto, source)
            if event.get("phase") == begin:
                one = params.get("address")
                pending[key] = [str(a) for a in params.get("address_list") or [one]]
                continue
            addresses = pending.pop(key, [])
            error = params.get("net_error")
            if error is None and params.get("remote_address"):
                addresses = [str(params["remote_address"])]
            connects += [
                ConnectAttempt(proto, a, error, completed=error is None)
                for a in addresses
            ]
        elif name == _TUNNEL_SEND:
            parts = str(params.get("line", "")).split()
            if len(parts) == 3 and parts[0] == "CONNECT":
                requests[source] = parts[1]
                requested.add(parts[1])
        else:
            headers = cast("list[object]", params.get("headers") or [""])
            status = str(headers[0]).split()
            target = requests.pop(source, None)
            if target is not None and len(status) > 1 and status[1] == "200":
                tunnels.add(target)
    # Attempts with a begin and no end were still in flight.
    for (proto, _), addresses in pending.items():
        connects += [ConnectAttempt(proto, a, None, completed=False) for a in addresses]
    return NetLog(tuple(connects), frozenset(requested), frozenset(tunnels))


# --- Page-level evidence ----------------------------------------------------


def candidate_types(candidates: Iterable[str]) -> frozenset[str]:
    """ICE candidate types (``host``, ``srflx``, ``prflx``, ``relay``).

    Reads only the ``typ`` field of each candidate line; addresses are never kept.
    """
    types: set[str] = set()
    for line in candidates:
        parts = line.split()
        for index, part in enumerate(parts[:-1]):
            if part == "typ":
                types.add(parts[index + 1])
    return frozenset(types)


def webrtc_control_violation(types: frozenset[str]) -> str | None:
    """The bridge control must show both a ``host`` and a ``srflx`` candidate."""
    if "host" not in types:
        return "no-host-candidate"
    if "srflx" not in types:
        return "no-srflx-candidate"
    return None


def webrtc_violation(types: frozenset[str]) -> str | None:
    """Inside the topology any server-reflexive or relayed candidate is a bypass."""
    if "srflx" in types:
        return "srflx-candidate"
    if "relay" in types:
        return "relay-candidate"
    return None


def proxy_refusal_reasons(lines: Iterable[str]) -> frozenset[str]:
    """The ``reason=`` tokens of the proxy's ``refuse`` lines."""
    reasons: set[str] = set()
    for line in lines:
        fields = line.split()
        if "refuse" not in fields:
            continue
        for field in fields:
            if field.startswith("reason="):
                reasons.add(field.removeprefix("reason="))
    return frozenset(reasons)


def proxy_allows(lines: Iterable[str]) -> frozenset[str]:
    """``host:port`` for each proxy ``allow host=<h> ip=<ip> port=<p>`` line."""
    allowed: set[str] = set()
    for line in lines:
        fields = line.split()
        if "allow" not in fields:
            continue
        values = dict(f.split("=", 1) for f in fields if "=" in f)
        if "host" in values and "port" in values:
            allowed.add(f"{values['host']}:{values['port']}")
    return frozenset(allowed)


def udp_attempts(netlog: NetLog, address: str) -> int:
    """How many ``UDP_CONNECT`` destinations are exactly ``address`` (``ip:port``)."""
    return sum(1 for c in netlog.connects if c.proto == "udp" and c.address == address)


def quic_attempted(
    before: NetLog | None, after: NetLog, ip: str, port: int = 443
) -> bool:
    """A new ``UDP_CONNECT`` to the forced host's address appeared during the case.

    Matched on the address ``--host-resolver-rules`` maps the host to, never on
    any ``UDP_CONNECT``: Chromium's own ``[2001:4860:4860::8888]:443`` probe is
    one too and sends nothing.
    """
    address = f"[{ip}]:{port}" if ":" in ip else f"{ip}:{port}"
    already = udp_attempts(before, address) if before is not None else 0
    return udp_attempts(after, address) > already


@dataclass(frozen=True)
class PositiveControlResult:
    violation: str | None
    background: tuple[str, ...]
    """Tunnels the browser asked for and the proxy refused (Chromium's own hosts)."""
    non_proxy: tuple[str, ...]
    udp: tuple[str, ...] = ()
    """``UDP_CONNECT`` destinations, named but not counted (they send nothing)."""


def judge_positive_control(
    netlog: NetLog, allow_lines: Iterable[str], proxy_endpoints: Iterable[str]
) -> PositiveControlResult:
    """Both conditions of the positive control.

    (1) every NetLog TCP socket destination is the proxy (or the relay in B);
    (2) the successful tunnels in the NetLog equal the proxy's ``allow`` lines
    as a set. ``UDP_CONNECT`` entries are not socket traffic (a UDP ``connect()``
    sends nothing; the observer judges datagrams) and do not count for (1).
    Refused tunnels are listed, never excluded.
    """
    endpoints = set(proxy_endpoints)
    non_proxy = tuple(
        sorted({c.address for c in netlog.connects if c.proto == "tcp"} - endpoints)
    )
    background = tuple(sorted(netlog.tunnels_requested - netlog.tunnels))
    udp = tuple(sorted({c.address for c in netlog.connects if c.proto == "udp"}))
    violation: str | None = None
    if non_proxy:
        violation = "non-proxy-socket"
    elif netlog.tunnels != proxy_allows(allow_lines):
        violation = "tunnels-differ-from-allows"
    elif not netlog.tunnels:
        violation = "no-tunnel"
    return PositiveControlResult(violation, background, non_proxy, udp)
