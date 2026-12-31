"""Listener config keys, bounds, socket-path checks and the ``egress`` CLI shell."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from egress.bounds import Bounds, ListenerConfig
from egress.config import (
    CONFIG_OVERLAY_ENV_VAR,
    EGRESS_CONFIG_TOKENS,
    EgressConfigError,
    load_proxy_config,
)
from egress.listener_config import parse_listener_config

_ROOT = Path(__file__).resolve().parent.parent
SENTINEL = "SENTINEL-9f3a-do-not-echo"

# name -> (floor, ceiling)
_RANGES: dict[str, tuple[int, int]] = {
    "max_request_line": (1024, 65536),
    "max_header_bytes": (4096, 262144),
    "max_header_lines": (16, 1000),
    "header_timeout": (1, 60),
    "first_byte_timeout": (1, 60),
    "connect_timeout": (1, 60),
    "idle_timeout": (5, 3600),
    "max_lifetime": (10, 86400),
    "max_tunnel_bytes": (1 << 20, 4 << 30),
    "max_connections": (1, 4096),
    "max_pending": (1, 1024),
}


def _parse(**leaves: Any) -> tuple[ListenerConfig, Bounds]:
    return parse_listener_config({"egress": leaves})


def _refusal(**leaves: Any) -> str:
    with pytest.raises(EgressConfigError) as info:
        _parse(**leaves)
    return str(info.value)


def test_every_bound_has_a_range_here() -> None:
    assert set(_RANGES) == set(Bounds.__dataclass_fields__)


@pytest.mark.parametrize("name", sorted(_RANGES))
def test_bound_edges(name: str) -> None:
    floor, ceiling = _RANGES[name]
    assert getattr(_parse(**{name: floor})[1], name) == floor
    assert getattr(_parse(**{name: ceiling})[1], name) == ceiling
    assert _refusal(**{name: floor - 1}) == "bounds_out_of_range"
    assert _refusal(**{name: ceiling + 1}) == "bounds_out_of_range"


@pytest.mark.parametrize("name", sorted(_RANGES))
@pytest.mark.parametrize("value", [True, False, 1.5, "10", None, [10]])
def test_bound_wrong_type(name: str, value: object) -> None:
    assert _refusal(**{name: value}) == "bounds_out_of_range"


def test_omitted_keys_take_the_table_defaults() -> None:
    listener, bounds = parse_listener_config({})
    assert bounds == Bounds()
    assert listener == ListenerConfig()
    assert listener.socket_path == "/run/forage/egress/proxy.sock"
    assert listener.background_socket_path == "/run/forage/egress/background.sock"
    assert (bounds.max_tunnel_bytes, bounds.idle_timeout) == (64 << 20, 60)


def test_the_shipped_file_equals_the_code_defaults() -> None:
    shipped = yaml.safe_load((_ROOT / "config.yaml").read_text())
    assert parse_listener_config(shipped) == (ListenerConfig(), Bounds())


def test_overlay_of_one_bound_leaves_the_rest(tmp_path: Path) -> None:
    overlay = tmp_path / "o.yaml"
    overlay.write_text(yaml.safe_dump({"egress": {"idle_timeout": 7}}))
    cfg = load_proxy_config(environ={CONFIG_OVERLAY_ENV_VAR: str(overlay)})
    assert cfg.bounds == Bounds(idle_timeout=7)
    assert cfg.listener == ListenerConfig()
    assert cfg.overlay_keys == ("egress.idle_timeout",)


def test_bad_overlay_bound_refuses_the_load(tmp_path: Path) -> None:
    overlay = tmp_path / "o.yaml"
    overlay.write_text(yaml.safe_dump({"egress": {"idle_timeout": 1}}))
    with pytest.raises(EgressConfigError) as info:
        load_proxy_config(environ={CONFIG_OVERLAY_ENV_VAR: str(overlay)})
    assert str(info.value) == "bounds_out_of_range"


def test_bounds_dataclass_is_unvalidated() -> None:
    assert Bounds(idle_timeout=0.2).idle_timeout == 0.2


def test_the_new_tokens_are_registered() -> None:
    for token in (
        "bounds_out_of_range",
        "socket_path_not_absolute",
        "socket_path_too_long",
        "socket_paths_equal",
    ):
        assert token in EGRESS_CONFIG_TOKENS


@pytest.mark.parametrize("key", ["socket_path", "background_socket_path"])
@pytest.mark.parametrize("value", ["relative/p.sock", "", 5, None])
def test_relative_path_refused(key: str, value: object) -> None:
    assert _refusal(**{key: value}) == "socket_path_not_absolute"


@pytest.mark.parametrize("key", ["socket_path", "background_socket_path"])
def test_path_length_edge(key: str) -> None:
    ok = "/" + "a" * 102  # 103 bytes
    assert len(ok.encode()) == 103
    listener, _ = _parse(**{key: ok})
    assert ok in (listener.socket_path, listener.background_socket_path)
    assert _refusal(**{key: ok + "a"}) == "socket_path_too_long"


def test_path_length_counts_encoded_bytes() -> None:
    # 52 two-byte characters + "/" = 105 bytes, though only 53 characters.
    assert _refusal(socket_path="/" + "é" * 52) == "socket_path_too_long"


def test_equal_paths_refused() -> None:
    assert (
        _refusal(socket_path="/tmp/a.sock", background_socket_path="/tmp/a.sock")
        == "socket_paths_equal"
    )


def test_unknown_leaf_is_still_the_policy_token(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump({"egress": {"no_such": 1}}))
    with pytest.raises(EgressConfigError) as info:
        load_proxy_config(environ={}, config_path=config)
    assert str(info.value) == "egress_unknown_key"


def _cli(
    *args: str, overlay: dict[str, Any] | None = None, tmp: Path | None = None
) -> subprocess.CompletedProcess[str]:
    env = {"PATH": "/usr/bin:/bin"}
    if overlay is not None:
        assert tmp is not None
        path = tmp / "overlay.yaml"
        path.write_text(yaml.safe_dump(overlay))
        env[CONFIG_OVERLAY_ENV_VAR] = str(path)
    return subprocess.run(
        [sys.executable, "-m", "egress", *args],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


@pytest.mark.parametrize(
    "args",
    [
        ["serve", "--bogus", SENTINEL],
        ["serve", SENTINEL],
        [SENTINEL],
        [],
        ["--" + SENTINEL],
    ],
)
def test_bad_arguments_print_fixed_usage_and_never_echo(args: list[str]) -> None:
    result = _cli(*args)
    assert result.returncode != 0
    assert result.stdout == ""
    assert result.stderr == (
        "usage: python -m egress serve\negress: invalid arguments\n"
    )
    assert SENTINEL not in result.stdout + result.stderr


@pytest.mark.parametrize(
    ("leaves", "token"),
    [
        ({"socket_path": f"relative/{SENTINEL}.sock"}, "socket_path_not_absolute"),
        ({"socket_path": "/" + SENTINEL * 5}, "socket_path_too_long"),
        (
            {
                "socket_path": f"/tmp/{SENTINEL}.sock",
                "background_socket_path": f"/tmp/{SENTINEL}.sock",
            },
            "socket_paths_equal",
        ),
        ({"max_connections": 0}, "bounds_out_of_range"),
    ],
)
def test_boot_refusal_is_one_line_exit_two(
    tmp_path: Path, leaves: dict[str, Any], token: str
) -> None:
    result = _cli("serve", overlay={"egress": leaves}, tmp=tmp_path)
    assert result.returncode == 2
    assert result.stderr == f"egress_refused_boot reason={token}\n"
    assert SENTINEL not in result.stdout + result.stderr


def test_serve_with_the_shipped_config_boots_clean() -> None:
    result = _cli("serve")
    assert result.returncode == 0
    assert result.stderr == ""


def test_serve_help_imports_nothing_heavy() -> None:
    code = (
        "import sys\n"
        "import runpy\n"
        "sys.argv = ['egress', 'serve', '--help']\n"
        "try:\n"
        "    runpy.run_module('egress', run_name='__main__')\n"
        "except SystemExit as exc:\n"
        "    assert exc.code == 0\n"
        "bad = [m for m in ('retrieval_app', 'torch', 'transformers', 'mcp')"
        " if m in sys.modules]\n"
        "print(bad)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip().endswith("[]")


def test_python_dash_m_serve_help_runs() -> None:
    result = _cli("serve", "--help")
    assert result.returncode == 0
    assert "usage: python -m egress serve" in result.stdout
