"""Topology B: relay, netns check and compose pins (spike US-004).

Pure parts only; needs no Docker and opens no socket.

test_mapping:
  spikes/browser_egress/relay.py: tests/spike_browser_egress/test_topology_none.py
  spikes/browser_egress/netns_check.py:
    tests/spike_browser_egress/test_topology_none.py
  spikes/browser_egress/compose.none.yml:
    tests/spike_browser_egress/test_topology_none.py
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from spikes.browser_egress import browser_launch, netns_check, relay

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SPIKE = _REPO_ROOT / "spikes" / "browser_egress"
_COMPOSE = _SPIKE / "compose.none.yml"

_VOLUMES = {
    "proxy-sock": {"browser", "proxy"},
    "cdp-sock": {"browser", "attach_smoke", "canary", "controller"},
    "registry-sock": {"controller", "proxy"},
}
_GROUPS = {"proxy-sock": "3001", "cdp-sock": "3002", "registry-sock": "3003"}


# ---------------------------------------------------------------------------
# Relay
# ---------------------------------------------------------------------------


def test_parse_loopback_accepts_ipv4_loopback() -> None:
    assert relay.parse_loopback("127.0.0.1:9222") == ("127.0.0.1", 9222)


@pytest.mark.parametrize(
    "bad",
    ["0.0.0.0:3128", "172.30.10.2:3128", "localhost:3128", "[::1]:3128",
     "127.0.0.1", "127.0.0.1:0", "127.0.0.1:65536", "127.0.0.1:x"],
)  # fmt: skip
def test_parse_loopback_refuses_everything_else(bad: str) -> None:
    with pytest.raises(relay.RelayError):
        relay.parse_loopback(bad)


def test_client_args_default_to_the_cdp_socket_and_split_the_command() -> None:
    args = relay.parse_client_args(
        ["--listen", "127.0.0.1:9222", "--", "python3", "-m", "x"]
    )
    assert args == relay.ClientArgs(
        ("127.0.0.1", 9222), relay.CDP_SOCKET, ("python3", "-m", "x")
    )


@pytest.mark.parametrize(
    "argv",
    [[], ["--listen"], ["--socket", "/s"], ["--listen", "127.0.0.1:1", "--"],
     ["--listen", "127.0.0.1:1", "--socket", "rel.sock"], ["--bogus", "1"]],
)  # fmt: skip
def test_client_args_refuse_bad_input(argv: list[str]) -> None:
    with pytest.raises(relay.RelayError):
        relay.parse_client_args(argv)


def test_the_relay_constants_match_the_topology() -> None:
    assert relay.PROXY_LISTEN == ("127.0.0.1", 3128)
    assert relay.CDP_UPSTREAM == ("127.0.0.1", browser_launch.CDP_PORT)
    assert relay.PROXY_SOCKET == "/run/forage/proxy-sock/proxy.sock"
    assert relay.CDP_SOCKET == "/run/forage/cdp-sock/cdp.sock"
    assert relay.SOCKET_MODE == 0o660


class _MemWriter:
    def __init__(self, fail_after: int | None = None) -> None:
        self.data = bytearray()
        self.closed = False
        self._fail_after = fail_after

    def write(self, data: bytes) -> None:
        if self._fail_after is not None and len(self.data) >= self._fail_after:
            raise ConnectionResetError
        self.data += data

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True


def _reader(payload: bytes) -> asyncio.StreamReader:
    reader = asyncio.StreamReader()
    reader.feed_data(payload)
    reader.feed_eof()
    return reader


def test_splice_copies_both_directions_unchanged_and_closes() -> None:
    async def go() -> tuple[_MemWriter, _MemWriter]:
        client_w, up_w = _MemWriter(), _MemWriter()
        request = b"CONNECT example.com:443 HTTP/1.1\r\nHost: x\r\n\r\n" * 3000
        await relay.splice(
            _reader(request), client_w, _reader(b"HTTP/1.1 200 OK\r\n\r\n"), up_w
        )
        assert bytes(up_w.data) == request
        return client_w, up_w

    client_w, up_w = asyncio.run(go())
    assert bytes(client_w.data) == b"HTTP/1.1 200 OK\r\n\r\n"
    assert client_w.closed and up_w.closed


def test_pipe_stops_quietly_on_a_connection_error() -> None:
    async def go() -> _MemWriter:
        writer = _MemWriter(fail_after=1)
        reader = asyncio.StreamReader()
        reader.feed_data(b"a")
        reader.feed_data(b"b")
        reader.feed_eof()
        await relay.pipe(reader, writer)
        return writer

    writer = asyncio.run(go())
    assert writer.closed


def test_main_refuses_an_unknown_mode(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        relay.main(["sideways"])
    assert exc.value.code == 2
    assert capsys.readouterr().err.startswith("relay: usage")


def test_browser_launch_picks_the_helper_by_topology() -> None:
    assert browser_launch.helper_command("none") == [
        sys.executable, "-m", "spikes.browser_egress.relay", "browser",
    ]  # fmt: skip
    bridge = browser_launch.helper_command("bridge")
    assert bridge is not None
    assert bridge[-1] == "spikes.browser_egress.cdp_forwarder"
    with pytest.raises(browser_launch.LaunchError):
        browser_launch.helper_command("host")


# ---------------------------------------------------------------------------
# netns_check
# ---------------------------------------------------------------------------

_IF_INET6 = (
    "00000000000000000000000000000001 01 80 10 80       lo\n"
    "fe800000000000000000000000000001 05 40 20 80     eth0\n"
)


def test_parse_if_inet6_names_interfaces_with_addresses() -> None:
    assert netns_check.parse_if_inet6(_IF_INET6) == {"lo", "eth0"}
    assert netns_check.parse_if_inet6("") == set()


def _sys_net(tmp_path: Path, states: dict[str, str]) -> Path:
    root = tmp_path / "sys_class_net"
    root.mkdir()
    for name, state in states.items():
        (root / name).mkdir()
        (root / name / "operstate").write_text(state + "\n")
    (root / "bonding_masters").write_text("\n")  # a file, not an interface
    return root


def _check(tmp_path: Path, states: dict[str, str], inet6: str, v4: set[str]) -> str:
    proc = tmp_path / "if_inet6"
    proc.write_text(inet6)
    ifaces = netns_check.read_interfaces(
        _sys_net(tmp_path, states), proc, lambda n: "10.0.0.1" if n in v4 else None
    )
    return netns_check.evaluate(ifaces)


_KERNEL_DEVICES = {"lo": "unknown", "tunl0": "down", "gre0": "down", "sit0": "down"}


def test_only_lo_passes_with_down_addressless_kernel_devices(tmp_path: Path) -> None:
    inet6 = _IF_INET6.splitlines()[0] + "\n"
    assert _check(tmp_path, _KERNEL_DEVICES, inet6, {"lo"}) == "ok:only-lo"


def test_an_up_interface_fails(tmp_path: Path) -> None:
    states = {**_KERNEL_DEVICES, "eth0": "up"}
    assert _check(tmp_path, states, "", set()) == "fail:only-lo:eth0"


def test_a_down_interface_with_an_ipv6_address_fails(tmp_path: Path) -> None:
    states = {**_KERNEL_DEVICES, "eth0": "down"}
    assert _check(tmp_path, states, _IF_INET6, set()) == "fail:only-lo:eth0"


def test_a_down_interface_with_an_ipv4_address_fails(tmp_path: Path) -> None:
    assert _check(tmp_path, _KERNEL_DEVICES, "", {"gre0"}) == "fail:only-lo:gre0"


def test_a_missing_if_inet6_means_no_ipv6_addresses(tmp_path: Path) -> None:
    ifaces = netns_check.read_interfaces(
        _sys_net(tmp_path, _KERNEL_DEVICES), tmp_path / "absent", lambda _n: None
    )
    assert netns_check.evaluate(ifaces) == "ok:only-lo"


# ---------------------------------------------------------------------------
# compose.none.yml pins
# ---------------------------------------------------------------------------


def _compose() -> dict[str, Any]:
    return cast(dict[str, Any], yaml.safe_load(_COMPOSE.read_text()))


def _services() -> dict[str, dict[str, Any]]:
    return cast(dict[str, dict[str, Any]], _compose()["services"])


def test_the_services_are_exactly_the_six() -> None:
    assert set(_services()) == {
        "proxy",
        "browser",
        "attach_smoke",
        "canary",
        "controller",
        "observer",
    }


def test_the_browser_has_no_network_and_no_networks_key() -> None:
    browser = _services()["browser"]
    assert browser["network_mode"] == "none"
    assert "networks" not in browser
    assert "ports" not in browser


def test_only_the_proxy_has_a_network() -> None:
    for name, svc in _services().items():
        if name == "proxy":
            assert set(svc["networks"]) == {"outside"}
            assert "network_mode" not in svc
        else:
            expected = "service:browser" if name == "observer" else "none"
            assert svc["network_mode"] == expected
            assert "networks" not in svc
    assert set(_compose()["networks"]) == {"outside"}


def test_volume_membership_is_exact() -> None:
    members: dict[str, set[str]] = {vol: set() for vol in _VOLUMES}
    for name, svc in _services().items():
        for mount in cast(list[str], svc.get("volumes", [])):
            source = mount.split(":")[0]
            if source in members:
                members[source].add(name)
    assert members == _VOLUMES
    assert set(_compose()["volumes"]) == set(_VOLUMES)


def test_every_socket_user_holds_exactly_its_volumes_groups() -> None:
    for name, svc in _services().items():
        mounted = {
            m.split(":")[0]
            for m in cast(list[str], svc.get("volumes", []))
            if m.split(":")[0] in _VOLUMES
        }
        user, _, group = str(svc["user"]).partition(":")
        assert (user in ("0", "root")) == (name == "observer")  # US-006's exception
        groups = {group, *(str(g) for g in svc.get("group_add", []))}
        assert {_GROUPS[v] for v in mounted} <= groups
        assert groups & set(_GROUPS.values()) == {_GROUPS[v] for v in mounted}


@pytest.mark.parametrize("name", ["proxy", "browser", "attach_smoke", "controller"])
def test_every_service_carries_the_us003_limits_and_hardening(name: str) -> None:
    svc = _services()[name]
    assert svc["pids_limit"] == 512
    assert svc["mem_limit"] == "2g"
    assert svc["cpus"] == 2
    assert svc["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in svc["security_opt"]
    assert svc["read_only"] is True
    assert "privileged" not in svc


@pytest.mark.parametrize("name", ["browser", "attach_smoke"])
def test_chromium_services_use_the_derived_seccomp_profile(name: str) -> None:
    assert "seccomp=./chromium-seccomp.json" in _services()[name]["security_opt"]


def test_the_browser_runs_the_relay_and_proxies_through_loopback() -> None:
    env = _services()["browser"]["environment"]
    assert env["FORAGE_SPIKE_TOPOLOGY"] == "none"
    assert env["FORAGE_SPIKE_PROXY"] == "http://127.0.0.1:3128"
    assert "FORAGE_SPIKE_CDP_BIND" not in env


def test_the_proxy_serves_the_socket_and_no_tcp_listener() -> None:
    env = _services()["proxy"]["environment"]
    assert env["SPIKE_PROXY_SOCKET"] == relay.PROXY_SOCKET
    assert "SPIKE_PROXY_BIND" not in env


def test_the_cdp_client_starts_the_relay_in_client_mode() -> None:
    smoke = _services()["attach_smoke"]
    entry = cast(list[str], smoke["entrypoint"])
    assert entry[:4] == ["python3", "-m", "spikes.browser_egress.relay", "client"]
    split = entry.index("--")
    args = relay.parse_client_args(entry[4:])
    assert entry[split + 1 :] == ["python3", "-m", "spikes.browser_egress.attach_smoke"]
    assert smoke["environment"]["FORAGE_SPIKE_CDP_URL"] == (
        f"http://{args.listen[0]}:{args.listen[1]}"
    )


def test_the_images_bake_setgid_socket_directories() -> None:
    browser = (_SPIKE / "browser.Dockerfile").read_text()
    proxy = (_SPIKE / "proxy.Dockerfile").read_text()
    assert "install -d -o pwuser -g 3002 -m 2770 /run/forage/cdp-sock" in browser
    assert "install -d -o 10001 -g 3001 -m 2770 /run/forage/proxy-sock" in browser
    assert "install -d -o 10001 -g 3001 -m 2770 /run/forage/proxy-sock" in proxy
    assert "install -d -o 10001 -g 3003 -m 2770 /run/forage/registry-sock" in proxy
    for module in ("relay.py", "netns_check.py"):
        assert f"spikes/browser_egress/{module}" in browser
