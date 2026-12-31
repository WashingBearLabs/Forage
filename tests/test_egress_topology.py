"""The conformance compose topology and the fake targets (hermetic).

``compose.yml`` is checked three ways: as written (a tag-aware YAML loader, so
``!reset`` and ``!override`` are visible), as merged (``check_topology`` on a
committed ``config --format json`` fixture; the real render runs in ``lint``),
and by what it implies for the two overlay files.

test_mapping:
  scripts/egress_conformance/compose.yml: tests/test_egress_topology.py
  scripts/egress_conformance/check_topology.py: tests/test_egress_topology.py
  scripts/egress_conformance/targets.py: tests/test_egress_topology.py
  scripts/egress_conformance/proxy-a.yaml: tests/test_egress_topology.py
  scripts/egress_conformance/proxy-b.yaml: tests/test_egress_topology.py
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from egress.config import load_proxy_config
from egress.types import INVALID
from pipeline.config_load import CONFIG_OVERLAY_ENV_VAR
from scripts.egress_conformance import check_topology, registry, targets

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = ROOT / "scripts" / "egress_conformance"
COMPOSE = PACKAGE / "compose.yml"
FIXTURE = ROOT / "tests" / "fixtures" / "egress_conformance" / "topology_merged.json"


@dataclass(frozen=True)
class Reset:
    value: Any


@dataclass(frozen=True)
class Override:
    value: Any


class _TagLoader(yaml.SafeLoader):
    """``yaml.safe_load`` rejects Compose's merge tags; this keeps them visible."""


def _tagged(kind: type[Reset] | type[Override]) -> Any:
    def construct(loader: yaml.SafeLoader, node: yaml.Node) -> Any:
        if isinstance(node, yaml.SequenceNode):
            return kind(loader.construct_sequence(node, deep=True))
        raise yaml.constructor.ConstructorError(None, None, "expected a sequence")

    return construct


_TagLoader.add_constructor("!reset", _tagged(Reset))
_TagLoader.add_constructor("!override", _tagged(Override))


def _load() -> dict[str, Any]:
    return cast(dict[str, Any], yaml.load(COMPOSE.read_text(), Loader=_TagLoader))


@pytest.fixture(scope="module")
def compose() -> dict[str, Any]:
    return _load()


@pytest.fixture(scope="module")
def services(compose: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return cast(dict[str, dict[str, Any]], compose["services"])


def _plain(value: Any) -> Any:
    return value.value if isinstance(value, (Reset, Override)) else value


EXTENDING = {
    "egress-keygen": "egress-keygen",
    "proxy-a": "egress-proxy",
    "proxy-b": "egress-proxy",
}
STANDINS = ("standin", "standin-nogroup")

# service -> (volumes as written)
VOLUMES = {
    "egress-keygen": ["key:/run/forage/egress-key"],
    "proxy-a": [
        "sock-a:/run/forage/egress",
        "registry-a:/run/forage/egress-registry",
        "admin-a:/run/forage/egress-admin",
        "key:/run/forage/egress-key:ro",
        "./proxy-a.yaml:/app/egress-overlay.yaml:ro",
    ],
    "proxy-b": [
        "sock-b:/run/forage/egress",
        "registry-b:/run/forage/egress-registry",
        "admin-b:/run/forage/egress-admin",
        "key:/run/forage/egress-key:ro",
        "./proxy-b.yaml:/app/egress-overlay.yaml:ro",
    ],
    "targets": ["../:/conformance/scripts:ro"],
    "api": ["admin-a:/run/forage/egress-admin:ro"],
    "standin": [
        "sock-a:/mnt/proxy-a/egress:ro",
        "registry-a:/mnt/proxy-a/egress-registry:ro",
        "sock-b:/mnt/proxy-b/egress:ro",
        "registry-b:/mnt/proxy-b/egress-registry:ro",
        "admin-b:/mnt/proxy-b/egress-admin:ro",
        "key:/run/forage/egress-key:ro",
        "../:/conformance/scripts:ro",
    ],
    "standin-nogroup": [
        "sock-a:/mnt/proxy-a/egress:ro",
        "registry-a:/mnt/proxy-a/egress-registry:ro",
        "key:/run/forage/egress-key:ro",
        "../:/conformance/scripts:ro",
    ],
}


# -- compose.yml as written ---------------------------------------------------


def test_the_service_set_is_exactly_the_table(
    services: dict[str, dict[str, Any]],
) -> None:
    assert set(services) == set(VOLUMES)


@pytest.mark.parametrize(("name", "base"), sorted(EXTENDING.items()))
def test_extending_services_reset_profiles_and_override_the_lists(
    services: dict[str, dict[str, Any]], name: str, base: str
) -> None:
    service = services[name]
    assert service["extends"] == {"file": "../../compose/egress.yml", "service": base}
    assert service["profiles"] == Reset([])
    assert isinstance(service["volumes"], Override)
    assert service["volumes"].value == VOLUMES[name]
    if name == "egress-keygen":
        assert "networks" not in service
    else:
        assert isinstance(service["networks"], Override)
    # depends_on is inherited from the overlay, never restated or reset.
    assert "depends_on" not in service


def test_proxy_networks(services: dict[str, dict[str, Any]]) -> None:
    assert services["proxy-a"]["networks"].value == ["egress-out", "conformance-lan"]
    assert services["proxy-b"]["networks"].value == ["conformance-lan"]
    assert services["targets"]["networks"] == {
        "conformance-lan": {"aliases": ["lan-target"]}
    }
    assert "networks" not in services["api"]


@pytest.mark.parametrize("name", ["proxy-a", "proxy-b"])
def test_each_proxy_names_its_overlay(
    services: dict[str, dict[str, Any]], name: str
) -> None:
    assert services[name]["environment"] == [
        f"{CONFIG_OVERLAY_ENV_VAR}=/app/egress-overlay.yaml"
    ]


@pytest.mark.parametrize("name", sorted(VOLUMES))
def test_volumes_and_read_only_marks_match_the_table(
    services: dict[str, dict[str, Any]], name: str
) -> None:
    assert _plain(services[name]["volumes"]) == VOLUMES[name]


@pytest.mark.parametrize("name", STANDINS)
def test_standins_are_networkless_unprivileged_and_profiled(
    services: dict[str, dict[str, Any]], name: str
) -> None:
    service = services[name]
    assert service["network_mode"] == "none"
    assert "networks" not in service
    assert service["profiles"] == ["standin"]
    assert service["user"] == "4000:4000"
    assert service["working_dir"] == "/conformance"
    assert service["environment"] == ["PYTHONPATH=/conformance:/app"]
    assert service["command"][:3] == [
        "python",
        "-m",
        "scripts.egress_conformance.standin",
    ]


def test_group_add_is_the_difference_between_the_standins(
    services: dict[str, dict[str, Any]],
) -> None:
    assert services["standin"]["group_add"] == ["3001", "3002", "3003"]
    assert "group_add" not in services["standin-nogroup"]
    assert "--nogroup" in services["standin-nogroup"]["command"]
    assert "--nogroup" not in services["standin"]["command"]
    assert services["api"]["group_add"] == ["3003"]


def test_the_targets_and_api_do_not_set_a_user(
    services: dict[str, dict[str, Any]],
) -> None:
    for name in ("egress-keygen", "proxy-a", "proxy-b", "targets", "api"):
        assert "user" not in services[name]
    assert services["targets"]["command"] == [
        "python",
        "-m",
        "scripts.egress_conformance.targets",
    ]


def test_the_api_has_its_own_healthcheck(services: dict[str, dict[str, Any]]) -> None:
    check = services["api"]["healthcheck"]
    assert check["test"] == [
        "CMD",
        "curl",
        "-fsS",
        "-o",
        "/dev/null",
        "http://127.0.0.1:8020/health",
    ]
    assert check["start_period"] == "120s"
    assert services["api"]["environment"] == [
        "FORAGE_EGRESS_STATUS_SOCKET=/run/forage/egress-admin/admin.sock"
    ]
    assert not any("HF_TOKEN" in e for e in services["api"]["environment"])


def test_every_service_uses_the_candidate_image_and_never_pulls(
    services: dict[str, dict[str, Any]],
) -> None:
    for name, service in services.items():
        assert str(service["image"]).startswith("${FORAGE_EGRESS_IMAGE:?"), name
        assert service["pull_policy"] == "never", name
        assert "build" not in service, name


def test_the_compose_text_names_no_other_image() -> None:
    text = COMPOSE.read_text()
    assert text.count("image:") == len(VOLUMES)
    assert "ghcr.io" not in text and "docker.io" not in text


def test_the_proxies_share_no_socket_registry_or_admin_volume() -> None:
    def sources(name: str) -> set[str]:
        return {entry.split(":")[0] for entry in VOLUMES[name]}

    private = {"sock", "registry", "admin"}
    only_a = {v for v in sources("proxy-a") if v.split("-")[0] in private}
    only_b = {v for v in sources("proxy-b") if v.split("-")[0] in private}
    assert only_a and only_b and not only_a & only_b
    assert sources("proxy-a") & sources("proxy-b") == {"key"} | set()


def test_declared_networks_and_volumes_cover_every_use(compose: dict[str, Any]) -> None:
    declared_volumes = set(compose["volumes"])
    used = {
        entry.split(":")[0]
        for entries in VOLUMES.values()
        for entry in entries
        if not entry.startswith(".")
    }
    assert used == declared_volumes
    assert set(compose["networks"]) == {"egress-out", "conformance-lan"}


def test_the_standin_command_flags_match_the_mount_table(
    services: dict[str, dict[str, Any]],
) -> None:
    flags = dict(
        arg.split("=", 1)
        for arg in services["standin"]["command"]
        if arg.startswith("--") and "=" in arg
    )
    assert flags == {
        "--proxy-sock": f"{check_topology.SOCK_A}/proxy.sock",
        "--background-sock": f"{check_topology.SOCK_A}/background.sock",
        "--registry-sock": f"{check_topology.REGISTRY_A}/registry.sock",
        "--key-file": f"{check_topology.KEY_DIR}/registry.key",
        "--proxy-b-sock": f"{check_topology.SOCK_B}/proxy.sock",
        "--registry-b-sock": f"{check_topology.REGISTRY_B}/registry.sock",
        "--admin-b-sock": f"{check_topology.ADMIN_B}/admin.sock",
    }


def test_the_admin_b_exception_is_commented() -> None:
    text = COMPOSE.read_text()
    assert "test-harness exception" in text


def test_the_gid_references_are_the_images() -> None:
    # The cross-file gid test in test_dockerfile.py covers this file too; this
    # pins that the stand-in gids are the image's three.
    assert _load()["services"]["standin"]["group_add"] == ["3001", "3002", "3003"]


# -- the two operator overlays ------------------------------------------------


def test_proxy_a_overlay_only_adds_the_operator_denylist() -> None:
    proxy = load_proxy_config(
        environ={CONFIG_OVERLAY_ENV_VAR: str(PACKAGE / "proxy-a.yaml")}
    )
    assert proxy.overlay_keys == ("egress.denied_hosts",)
    assert "denied.test" in proxy.egress.denied
    assert proxy.egress.degraded_reasons() == ()


def test_proxy_b_overlay_degrades_the_proxy_without_refusing_boot() -> None:
    proxy = load_proxy_config(
        environ={CONFIG_OVERLAY_ENV_VAR: str(PACKAGE / "proxy-b.yaml")}
    )
    assert proxy.egress.hosts is INVALID
    assert proxy.egress.degraded_reasons() == ("allowlist_invalid",)


# -- check_topology -----------------------------------------------------------


def _fixture() -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(FIXTURE.read_text()))


def _services(doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return cast(dict[str, dict[str, Any]], doc["services"])


def test_check_topology_passes_the_merged_fixture() -> None:
    assert check_topology.check(_fixture()) == []
    assert check_topology.main(FIXTURE.read_text()) == 0


def _proxy_keeps_egress_profile(doc: dict[str, Any]) -> None:
    _services(doc)["proxy-a"]["profiles"] = ["egress"]


def _proxy_b_on_egress_out(doc: dict[str, Any]) -> None:
    _services(doc)["proxy-b"]["networks"]["egress-out"] = None


def _standin_runs_as_poppy(doc: dict[str, Any]) -> None:
    _services(doc)["standin"]["user"] = "poppy"


def _nogroup_has_group(doc: dict[str, Any]) -> None:
    _services(doc)["standin-nogroup"]["group_add"] = ["3002"]


def _mount_target_differs(doc: dict[str, Any]) -> None:
    for volume in _services(doc)["standin"]["volumes"]:
        if volume["source"] == "sock-a":
            volume["target"] = "/mnt/elsewhere"


def _standin_has_networks(doc: dict[str, Any]) -> None:
    _services(doc)["standin"]["networks"] = {"default": None}


def _keygen_dependency_lost(doc: dict[str, Any]) -> None:
    _services(doc)["proxy-b"]["depends_on"] = {
        "egress-keygen": {"condition": "service_started"}
    }


def _service_missing(doc: dict[str, Any]) -> None:
    del _services(doc)["targets"]


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (_proxy_keeps_egress_profile, "fail:topology:egress_profile:proxy-a"),
        (_proxy_b_on_egress_out, "fail:topology:networks:proxy-b"),
        (_standin_runs_as_poppy, "fail:topology:user:standin"),
        (_nogroup_has_group, "fail:topology:group_add:standin-nogroup"),
        (_mount_target_differs, "fail:topology:volumes:standin"),
        (_standin_has_networks, "fail:topology:networks:standin"),
        (_keygen_dependency_lost, "fail:topology:depends_on:proxy-b"),
        (_service_missing, "fail:topology:missing_service:targets"),
    ],
)
def test_check_topology_fails_each_broken_fixture(mutate: Any, expected: str) -> None:
    doc = copy.deepcopy(_fixture())
    mutate(doc)
    assert expected in check_topology.check(doc)
    assert check_topology.main(json.dumps(doc)) == 1


@pytest.mark.parametrize("text", ["", "  \n", "not json", "{}", "[]", "null"])
def test_check_topology_fails_closed_on_empty_or_bad_input(text: str) -> None:
    assert check_topology.main(text) == 1


def test_check_topology_runs_from_the_repo_root_on_stdin() -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    run = [
        sys.executable,
        "-E",
        "-s",
        "-m",
        "scripts.egress_conformance.check_topology",
    ]
    good = subprocess.run(
        run,
        cwd=ROOT,
        env=env,
        input=FIXTURE.read_text(),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert good.returncode == 0, good.stdout
    empty = subprocess.run(
        run, cwd=ROOT, env=env, input="", capture_output=True, text=True, timeout=30
    )
    assert empty.returncode == 1


# -- targets.py ---------------------------------------------------------------


class _Writer:
    """Just enough of ``StreamWriter`` for the handlers."""

    def __init__(self) -> None:
        self.data = bytearray()
        self.closed = False

    def write(self, data: bytes) -> None:
        self.data += data

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        return None


async def _drive(handler: Any, payload: bytes) -> _Writer:
    reader = asyncio.StreamReader()
    reader.feed_data(payload)
    reader.feed_eof()
    writer = _Writer()
    await asyncio.wait_for(handler(reader, writer), timeout=5)
    return writer


def test_port_80_serves_the_fixed_body() -> None:
    writer = asyncio.run(
        _drive(targets.handle_http, b"GET / HTTP/1.1\r\nHost: lan-target\r\n\r\n")
    )
    assert writer.data.startswith(b"HTTP/1.1 200 OK\r\n")
    assert writer.data.endswith(registry.PLAIN_BODY)
    assert f"Content-Length: {len(registry.PLAIN_BODY)}".encode() in writer.data
    assert writer.closed


def test_port_80_sends_nothing_for_an_empty_request() -> None:
    assert asyncio.run(_drive(targets.handle_http, b"")).data == b""


def test_port_443_echoes_after_a_tls_record_byte() -> None:
    payload = bytes([0x16, 0x03, 0x01, 0x00, 0x05]) + b"hello"
    writer = asyncio.run(_drive(targets.handle_tls, payload))
    assert bytes(writer.data) == payload
    assert writer.closed


def test_port_443_closes_without_echo_on_other_bytes() -> None:
    writer = asyncio.run(_drive(targets.handle_tls, b"GET / "))
    assert writer.data == b"" and writer.closed


def test_port_22_accepts_and_closes() -> None:
    writer = asyncio.run(_drive(targets.handle_listener, b""))
    assert writer.data == b"" and writer.closed


def test_the_target_ports_are_the_three_the_cases_use() -> None:
    assert (targets.HTTP_PORT, targets.TLS_PORT, targets.SSH_PORT) == (80, 443, 22)
