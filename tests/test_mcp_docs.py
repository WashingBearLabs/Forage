"""Guards on ``docs/mcp.md``: defaults match config, no token on a command line."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, cast

import yaml

_ROOT = Path(__file__).resolve().parent.parent
_DOC = (_ROOT / "docs" / "mcp.md").read_text(encoding="utf-8")
_FENCE = re.compile(r"```[^\n]*\n(.*?)```", re.DOTALL)


def _blocks() -> list[str]:
    return _FENCE.findall(_DOC)


def _quoted_mcp_block() -> dict[str, Any]:
    for block in _blocks():
        if "enabled: false" in block and "allowed_origins" in block:
            loaded = cast("dict[str, Any]", yaml.safe_load(block))
            return cast("dict[str, Any]", loaded["mcp"])
    raise AssertionError("docs/mcp.md quotes no mcp: block with the defaults")


def test_quoted_defaults_equal_config_yaml() -> None:
    config = cast(
        "dict[str, Any]",
        yaml.safe_load((_ROOT / "config.yaml").read_text(encoding="utf-8")),
    )
    quoted = _quoted_mcp_block()
    assert quoted["allowed_hosts"] == config["mcp"]["allowed_hosts"]
    assert quoted["allowed_origins"] == config["mcp"]["allowed_origins"]
    assert quoted["enabled"] == config["mcp"]["enabled"]


def test_no_command_line_token_form_in_code_blocks() -> None:
    for block in _blocks():
        for line in block.splitlines():
            lowered = line.lower()
            assert not ("--header" in lowered and "authorization" in lowered), line
            assert not re.search(r"--(?:api-)?token\b", lowered), line


def test_no_token_shaped_literal_next_to_bearer() -> None:
    literal = re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]{32,}")
    assert not literal.search(_DOC)
    for block in _blocks():
        assert not literal.search(block)


def test_the_relay_path_leads_with_docker_exec() -> None:
    command = "docker exec -i <forage-container> python -m mcp_relay --url"
    assert command in _DOC
    assert _DOC.index(command) < _DOC.index("uv run python -m mcp_relay")
