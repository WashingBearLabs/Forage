"""Assert the *merged* conformance topology. Standard library only.

``compose.yml`` is read as written by the structure test; Compose's own merge of
``extends:`` is what actually runs, and it is where the surprises are (a copied
``egress`` profile, a merged network list). So ``lint`` pipes the rendered
project here::

    docker compose -f scripts/egress_conformance/compose.yml --profile standin \\
        config --format json \\
        | python3 -E -s -m scripts.egress_conformance.check_topology

Exit 0 only when no problem was found. Every problem prints one ``fail:topology:``
line from a closed vocabulary (service and volume names are ours, never input
text). Empty or non-JSON input fails closed.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Mapping
from typing import Any, Final, cast

# service -> (network names, or None for "no networks: key and network_mode none")
NETWORKS: Final[dict[str, frozenset[str] | None]] = {
    "egress-keygen": None,
    "proxy-a": frozenset({"egress-out", "conformance-lan"}),
    "proxy-b": frozenset({"conformance-lan"}),
    "targets": frozenset({"conformance-lan"}),
    "api": frozenset({"default"}),
    "standin": None,
    "standin-nogroup": None,
}

# The stand-ins' mount points: volume -> (target, read_only). The one table that
# the compose file, this check and the case runner's flags are held to.
SOCK_A: Final = "/mnt/proxy-a/egress"
REGISTRY_A: Final = "/mnt/proxy-a/egress-registry"
SOCK_B: Final = "/mnt/proxy-b/egress"
REGISTRY_B: Final = "/mnt/proxy-b/egress-registry"
ADMIN_B: Final = "/mnt/proxy-b/egress-admin"
KEY_DIR: Final = "/run/forage/egress-key"
SCRIPTS: Final = "/conformance/scripts"

# service -> {volume source or "scripts": (target, read_only)}
VOLUMES: Final[dict[str, dict[str, tuple[str, bool]]]] = {
    "egress-keygen": {"key": (KEY_DIR, False)},
    "proxy-a": {
        "sock-a": ("/run/forage/egress", False),
        "registry-a": ("/run/forage/egress-registry", False),
        "admin-a": ("/run/forage/egress-admin", False),
        "key": (KEY_DIR, True),
        "proxy-a.yaml": ("/app/egress-overlay.yaml", True),
    },
    "proxy-b": {
        "sock-b": ("/run/forage/egress", False),
        "registry-b": ("/run/forage/egress-registry", False),
        "admin-b": ("/run/forage/egress-admin", False),
        "key": (KEY_DIR, True),
        "proxy-b.yaml": ("/app/egress-overlay.yaml", True),
    },
    "targets": {"scripts": (SCRIPTS, True)},
    "api": {"admin-a": ("/run/forage/egress-admin", True)},
    "standin": {
        "sock-a": (SOCK_A, True),
        "registry-a": (REGISTRY_A, True),
        "sock-b": (SOCK_B, True),
        "registry-b": (REGISTRY_B, True),
        "admin-b": (ADMIN_B, True),
        "key": (KEY_DIR, True),
        "scripts": (SCRIPTS, True),
    },
    "standin-nogroup": {
        "sock-a": (SOCK_A, True),
        "registry-a": (REGISTRY_A, True),
        "key": (KEY_DIR, True),
        "scripts": (SCRIPTS, True),
    },
}

STANDINS: Final = ("standin", "standin-nogroup")
PROXIES: Final = ("proxy-a", "proxy-b")
GROUP_ADD: Final[dict[str, list[str]]] = {
    "standin": ["3001", "3002", "3003"],
    "standin-nogroup": [],
}
STANDIN_USER: Final = "4000:4000"
_SAFE = re.compile(r"[^A-Za-z0-9_.\-]")


def _volume_key(volume: Mapping[str, Any]) -> str:
    """A named volume is its name; a bind is its source's last path part,
    except the repo's ``scripts/`` directory, which is ``scripts``."""
    source = str(volume.get("source", ""))
    if volume.get("type") == "bind":
        return source.rstrip("/").rsplit("/", 1)[-1]
    return source


def _mapping(value: object) -> Mapping[str, Any]:
    return cast("Mapping[str, Any]", value) if isinstance(value, dict) else {}


def _items(value: object) -> list[Any]:
    return cast("list[Any]", value) if isinstance(value, list) else []


def check(document: object) -> list[str]:
    """Every problem found in a ``config --format json`` document."""
    services = _mapping(_mapping(document).get("services"))
    if not services:
        return ["fail:topology:no_services"]
    problems: list[str] = []
    for name in sorted(set(NETWORKS) - set(services)):
        problems.append(f"fail:topology:missing_service:{name}")
    for name in sorted(set(services) - set(NETWORKS)):
        problems.append(
            f"fail:topology:unexpected_service:{_SAFE.sub('?', str(name))[:40]}"
        )
    for name in NETWORKS:
        service = _mapping(services.get(name))
        if not service:
            continue
        problems.extend(_check_service(name, service))
    return problems


def _check_service(name: str, service: Mapping[str, Any]) -> list[str]:
    problems: list[str] = []

    def fail(what: str) -> None:
        problems.append(f"fail:topology:{what}:{name}")

    if "egress" in _items(service.get("profiles")):
        fail("egress_profile")
    standin = name in STANDINS
    profiles = _items(service.get("profiles"))
    if standin and profiles != ["standin"]:
        fail("standin_profile")
    if not standin and profiles:
        fail("unexpected_profile")
    if service.get("pull_policy") != "never":
        fail("pull_policy")

    expected_networks = NETWORKS[name]
    networks = _mapping(service.get("networks"))
    if expected_networks is None:
        if service.get("network_mode") != "none" or networks:
            fail("networks")
    elif frozenset(networks) != expected_networks or service.get("network_mode"):
        fail("networks")
    if name == "targets" and "lan-target" not in (
        _items(_mapping(networks.get("conformance-lan")).get("aliases"))
    ):
        fail("alias")

    if standin:
        if service.get("user") != STANDIN_USER:
            fail("user")
        if sorted(map(str, _items(service.get("group_add")))) != GROUP_ADD[name]:
            fail("group_add")
    elif service.get("user") not in (None, "", "poppy"):
        fail("user")

    if name in PROXIES:
        depends = _mapping(_mapping(service.get("depends_on")).get("egress-keygen"))
        if depends.get("condition") != "service_completed_successfully":
            fail("depends_on")
    if name == "api" and [str(g) for g in _items(service.get("group_add"))] != ["3003"]:
        fail("group_add")

    seen: dict[str, tuple[str, bool]] = {}
    for raw in _items(service.get("volumes")):
        volume = _mapping(raw)
        seen[_volume_key(volume)] = (
            str(volume.get("target", "")),
            bool(volume.get("read_only", False)),
        )
    if seen != VOLUMES[name]:
        fail("volumes")
    return problems


def main(stdin: str | None = None) -> int:
    text = sys.stdin.read() if stdin is None else stdin
    try:
        document: object = json.loads(text) if text.strip() else None
    except ValueError:
        document = None
    problems = check(document) if document is not None else ["fail:topology:no_input"]
    for problem in problems:
        print(problem)
    if not problems:
        print("ok:topology")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
