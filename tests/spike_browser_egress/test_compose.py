"""Topology A compose, browser image and seccomp profile (spike US-003).

Parses the files; needs no Docker.

test_mapping:
  spikes/browser_egress/compose.yml: tests/spike_browser_egress/test_compose.py
  spikes/browser_egress/browser.Dockerfile: tests/spike_browser_egress/test_compose.py
  spikes/browser_egress/browser.requirements.txt:
    tests/spike_browser_egress/test_compose.py
  spikes/browser_egress/chromium-seccomp.json:
    tests/spike_browser_egress/test_compose.py
"""

from __future__ import annotations

import ipaddress
import json
import re
import tomllib
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SPIKE = _REPO_ROOT / "spikes" / "browser_egress"
_COMPOSE = _SPIKE / "compose.yml"
_DOCKERFILE = _SPIKE / "browser.Dockerfile"
_REQUIREMENTS = _SPIKE / "browser.requirements.txt"
_SECCOMP = _SPIKE / "chromium-seccomp.json"
_SECCOMP_SOURCE = _SPIKE / "moby-seccomp-default.v0.1.0.json"

_SERVICES = (
    "proxy",
    "browser",
    "attach_smoke",
    "canary",
    "controller",
    "observer",
    "webrtc_control",
)
_NETWORKED = (
    "proxy",
    "browser",
    "attach_smoke",
    "canary",
    "controller",
    "webrtc_control",
)
_MEMBERSHIP = {
    "egress": {"browser", "proxy"},
    "control": {"browser", "attach_smoke", "canary", "controller"},
    "outside": {"proxy"},
    "webrtc": {"webrtc_control"},
}
_SUBNETS = {
    "egress": "172.30.10.0/24",
    "control": "172.30.20.0/24",
    "outside": "172.30.30.0/24",
    "webrtc": "172.30.40.0/24",
}
_ADDED_SYSCALLS = {"unshare", "setns", "clone", "clone3", "chroot"}


def _compose() -> dict[str, Any]:
    return cast(dict[str, Any], yaml.safe_load(_COMPOSE.read_text()))


def _service(name: str) -> dict[str, Any]:
    return cast(dict[str, Any], _compose()["services"][name])


def _playwright_pin() -> str:
    data = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text())
    (requirement,) = data["dependency-groups"]["spike"]
    return cast(str, requirement).removeprefix("playwright==")


def test_the_project_name_is_forage_spike() -> None:
    assert _compose()["name"] == "forage-spike"


def test_the_services_are_exactly_proxy_browser_clients_and_observer() -> None:
    assert set(_compose()["services"]) == set(_SERVICES)


def test_network_membership_is_exact() -> None:
    members: dict[str, set[str]] = {net: set() for net in _MEMBERSHIP}
    for name in _NETWORKED:
        for net in cast(dict[str, Any], _service(name)["networks"]):
            members[net].add(name)
    assert members == _MEMBERSHIP


def test_egress_and_control_are_internal_and_outside_is_not() -> None:
    networks = cast(dict[str, Any], _compose()["networks"])
    assert networks["egress"]["internal"] is True
    assert networks["control"]["internal"] is True
    assert not networks["outside"].get("internal", False)


def test_every_network_has_its_fixed_subnet() -> None:
    networks = cast(dict[str, Any], _compose()["networks"])
    assert set(networks) == set(_SUBNETS)
    for net, subnet in _SUBNETS.items():
        assert networks[net]["ipam"]["config"] == [{"subnet": subnet}]


def test_fixed_addresses_sit_inside_their_subnets() -> None:
    for name in _NETWORKED:
        for net, spec in cast(dict[str, Any], _service(name)["networks"]).items():
            if spec and "ipv4_address" in spec:
                addr = ipaddress.ip_address(spec["ipv4_address"])
                assert addr in ipaddress.ip_network(_SUBNETS[net])


@pytest.mark.parametrize("name", _NETWORKED)
def test_every_service_carries_the_limits_and_hardening(name: str) -> None:
    svc = _service(name)
    assert svc["pids_limit"] == 512
    assert svc["mem_limit"] == "2g"
    assert svc["cpus"] == 2
    assert svc["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in svc["security_opt"]
    assert svc["read_only"] is True
    user = str(svc["user"])
    assert user.split(":")[0] not in ("0", "root")
    assert "privileged" not in svc
    assert "network_mode" not in svc
    assert "ports" not in svc


@pytest.mark.parametrize(
    "name", ["browser", "attach_smoke", "canary", "webrtc_control"]
)
def test_chromium_services_use_the_derived_seccomp_profile(name: str) -> None:
    svc = _service(name)
    assert "seccomp=./chromium-seccomp.json" in svc["security_opt"]
    tmpfs = cast(list[str], svc["tmpfs"])
    assert {entry.split(":")[0] for entry in tmpfs} == {"/tmp", "/home/pwuser"}
    assert svc["environment"]["HOME"] == "/home/pwuser"


def test_the_forwarder_binds_the_browser_control_address() -> None:
    browser = _service("browser")
    control_ip = browser["networks"]["control"]["ipv4_address"]
    assert browser["environment"]["FORAGE_SPIKE_CDP_BIND"] == f"{control_ip}:9222"
    smoke = _service("attach_smoke")
    assert smoke["environment"]["FORAGE_SPIKE_CDP_URL"] == f"http://{control_ip}:9222"


def test_the_browser_proxy_is_the_proxy_egress_address() -> None:
    proxy_ip = _service("proxy")["networks"]["egress"]["ipv4_address"]
    env = _service("browser")["environment"]
    assert env["FORAGE_SPIKE_PROXY"] == f"http://{proxy_ip}:3128"
    assert _service("proxy")["environment"]["SPIKE_PROXY_BIND"] == f"{proxy_ip}:3128"


@pytest.mark.parametrize("compose", ["compose.yml", "compose.none.yml"])
def test_each_producer_writes_its_own_run_scoped_directory(compose: str) -> None:
    services = yaml.safe_load((_SPIKE / compose).read_text())["services"]
    run = "./out/${FORAGE_SPIKE_RUN:-current}"
    assert f"{run}/proxy:/out" in services["proxy"]["volumes"]
    assert f"{run}/browser:/out" in services["browser"]["volumes"]
    assert services["proxy"]["environment"]["SPIKE_PROXY_LOG"] == "/out/proxy.log"


def test_the_canary_reads_the_run_artefacts_and_cannot_write_them() -> None:
    canary = _service("canary")
    run = "./out/${FORAGE_SPIKE_RUN:-current}"
    assert canary["volumes"] == [
        f"{run}/browser:/run-out/browser:ro",
        f"{run}/proxy:/run-out/proxy:ro",
        f"{run}/observer:/run-out/observer:ro",
        f"{run}/webrtc-control:/run-out/webrtc-control:ro",
    ]
    assert canary["user"] == _service("browser")["user"]
    env = canary["environment"]
    assert (
        env["FORAGE_SPIKE_PROXY"]
        == _service("browser")["environment"]["FORAGE_SPIKE_PROXY"]
    )


def test_no_forage_api_container_anywhere() -> None:
    yaml_text = "\n".join(
        line for line in _COMPOSE.read_text().splitlines() if not line.startswith("#")
    )
    assert "8020" not in yaml_text
    for name in _SERVICES:
        build = _service(name)["build"]
        assert build["dockerfile"].startswith("spikes/browser_egress/")


def test_the_base_image_tag_matches_the_playwright_pin_and_is_by_digest() -> None:
    (from_line,) = [
        line for line in _DOCKERFILE.read_text().splitlines() if line.startswith("FROM")
    ]
    match = re.fullmatch(
        r"FROM mcr\.microsoft\.com/playwright/python:v(?P<tag>[0-9.]+)-noble"
        r"@sha256:[0-9a-f]{64}",
        from_line,
    )
    assert match is not None
    assert match["tag"] == _playwright_pin()


def test_the_browser_dockerfile_takes_no_arguments_and_runs_unprivileged() -> None:
    lines = _DOCKERFILE.read_text().splitlines()
    assert not any(line.strip().upper().startswith("ARG") for line in lines)
    assert "USER pwuser" in lines


def test_the_browser_requirements_match_the_lock() -> None:
    lock = tomllib.loads((_REPO_ROOT / "uv.lock").read_text())
    packages = {p["name"]: p for p in lock["package"]}
    blocks = re.findall(
        r"^([a-z]+)==([0-9.]+)((?:\s*\\\n\s*--hash=sha256:[0-9a-f]{64})+)",
        _REQUIREMENTS.read_text(),
        re.M,
    )
    assert {name for name, _, _ in blocks} == {"playwright", "greenlet"}
    for name, version, hash_text in blocks:
        assert packages[name]["version"] == version
        lock_hashes = {w["hash"] for w in packages[name]["wheels"]}
        hashes = set(re.findall(r"sha256:[0-9a-f]{64}", hash_text))
        assert len(hashes) == 2
        assert hashes <= lock_hashes


def test_the_seccomp_profile_is_its_source_plus_exactly_five_syscalls() -> None:
    source = cast(dict[str, Any], json.loads(_SECCOMP_SOURCE.read_text()))
    derived = cast(dict[str, Any], json.loads(_SECCOMP.read_text()))
    assert {k: v for k, v in derived.items() if k != "syscalls"} == {
        k: v for k, v in source.items() if k != "syscalls"
    }
    src_rules = cast(list[Any], source["syscalls"])
    rules = cast(list[Any], derived["syscalls"])
    assert rules[: len(src_rules)] == src_rules
    (added,) = rules[len(src_rules) :]
    assert set(added) == {"names", "action"}
    assert added["action"] == "SCMP_ACT_ALLOW"
    assert set(added["names"]) == _ADDED_SYSCALLS
    assert len(added["names"]) == len(_ADDED_SYSCALLS)
