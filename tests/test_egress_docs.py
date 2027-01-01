"""Guards on ``docs/egress.md``: tested against the code, not generated from it."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any, cast, get_args

import pytest
import yaml

from egress import logs as egress_logs
from egress import status as egress_status
from egress import tokens as egress_tokens
from egress.registry_protocol import CLIENT_REASONS, REGISTRY_REASONS
from pipeline.config_load import KNOWN_CONFIG_KEYS
from pipeline.config_overlay import merge_config_overlay
from pipeline.contract import DegradedReason
from tests.test_governance_docs import _cells, _section
from tests.test_posture_wording import normalise

_ROOT = Path(__file__).resolve().parent.parent
_DOC = (_ROOT / "docs" / "egress.md").read_text(encoding="utf-8")
_CONFIG = cast(
    "dict[str, Any]",
    yaml.safe_load((_ROOT / "config.yaml").read_text(encoding="utf-8")),
)

_H2S = [
    "What it is",
    "What it guarantees and what it doesn't",
    "Defaults",
    "Narrowing",
    "Fail-closed behaviour",
    "Running it",
    "Health",
    "Refusal tokens",
    "Degraded reasons",
    "Key rotation",
    "Residuals",
]
_WORDING = {
    "pre_response": "before response",
    "post_response": "after response",
    "boot": "boot",
}
_DEFAULT_KEYS = (
    "allowed_hosts",
    "allowed_ports",
    "allow_private",
    "allow_loopback",
    "allow_link_local",
    "allow_metadata",
    "denied_hosts",
)
_PRIVATE_SENTENCE = (
    "The egress proxy reaches private and LAN addresses by default; "
    "set `egress.allow_private: false` to refuse them."
)
_FENCE = re.compile(r"```[^\n]*\n(.*?)```", re.DOTALL)


def _h2_headings(text: str) -> list[str]:
    fenced = False
    found: list[str] = []
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
        elif not fenced and line.startswith("## "):
            found.append(line[3:].strip())
    return found


def _rows(section: str) -> list[list[str]]:
    """Body rows of the first table in ``section``, cells stripped of backticks."""
    rows: list[list[str]] = []
    for line in section.splitlines():
        if not line.startswith("|"):
            if rows:
                break
            continue
        cells = [cell.replace("`", "") for cell in _cells(line)]
        if cells[0] in {"Token", "Reason"} or set(cells[0]) <= {"-", ":", " "}:
            continue
        rows.append(cells)
    return rows


def _marked_block(marker: str) -> str:
    start = _DOC.index(f"<!-- {marker} -->")
    match = _FENCE.search(_DOC, start)
    assert match is not None, marker
    return match.group(1)


def _proxy_code_side() -> set[str]:
    return set(egress_tokens.REFUSAL_TOKENS) | set(egress_tokens.BOOT_TOKENS)


def _proxy_doc_rows() -> dict[str, str]:
    section = _section(_DOC, "### Proxy refusals")
    return {row[0]: row[2] for row in _rows(section)}


def _missing_from_docs(code_side: set[str]) -> set[str]:
    return code_side - set(_proxy_doc_rows())


def test_the_h2_headings_are_exactly_the_agreed_list() -> None:
    assert _h2_headings(_DOC) == _H2S


def test_proxy_refusal_tokens_match_the_code_both_ways() -> None:
    assert set(_proxy_doc_rows()) == _proxy_code_side()
    assert len(_proxy_doc_rows()) == len(_rows(_section(_DOC, "### Proxy refusals")))


def test_each_proxy_refusal_says_where_it_is_seen() -> None:
    for token, where in _proxy_doc_rows().items():
        expected = {_WORDING[d] for d in egress_tokens.TOKEN_DELIVERY[token]}
        assert {part.strip() for part in where.split(",")} == expected, token


def test_outcome_keys_are_not_documented_as_refusals() -> None:
    assert not set(egress_tokens.OUTCOME_KEYS) & set(_proxy_doc_rows())


def test_registry_reply_tokens_match_the_code_both_ways() -> None:
    rows = _rows(_section(_DOC, "### Registry replies"))
    assert len({row[0] for row in rows}) == len(rows)
    assert {row[0] for row in rows} == set(REGISTRY_REASONS) | set(CLIENT_REASONS)
    for token, _meaning, where in rows:
        expected = "registry reply" if token in REGISTRY_REASONS else "client"
        assert where == expected, token


def test_a_token_in_both_tables_is_checked_once_per_table() -> None:
    proxy = set(_proxy_doc_rows())
    registry = {row[0] for row in _rows(_section(_DOC, "### Registry replies"))}
    assert "session_closed" in proxy & registry
    assert _proxy_doc_rows()["session_closed"] == "before response, after response"


def test_degraded_reasons_match_the_code_both_ways() -> None:
    rows = _rows(_section(_DOC, "## Degraded reasons"))
    documented = [row[0] for row in rows]
    code_side = set(egress_status.PROXY_DEGRADED_REASONS) | {
        reason for reason in get_args(DegradedReason) if reason.startswith("egress_")
    }
    assert len(documented) == len(set(documented))
    assert set(documented) == code_side


def test_quoted_defaults_equal_config_yaml_key_by_key() -> None:
    loaded = cast("dict[str, Any]", yaml.safe_load(_marked_block("egress-defaults")))
    quoted = cast("dict[str, Any]", loaded["egress"])
    assert set(quoted) == set(_DEFAULT_KEYS)
    for key in _DEFAULT_KEYS:
        assert quoted[key] == _CONFIG["egress"][key], key


def _header_commands() -> list[str]:
    pattern = re.compile(r"^#   (FORAGE_EGRESS_IMAGE=\S+ )?docker compose ")
    lines = (_ROOT / "compose" / "egress.yml").read_text(encoding="utf-8").splitlines()
    return [line[len("#   ") :] for line in lines if pattern.match(line)]


def _single_line(marker: str) -> str:
    lines = [ln for ln in _marked_block(marker).splitlines() if ln.strip()]
    assert len(lines) == 1, marker
    return lines[0]


def test_the_compose_block_is_the_canonical_up_command() -> None:
    commands = _header_commands()
    assert len(commands) == 2
    (expected,) = [c for c in commands if c.endswith(" up -d")]
    line = _single_line("egress-compose")
    assert line == expected
    assert line.startswith("FORAGE_EGRESS_IMAGE=")
    assert "-f compose/minimal.yml -f compose/egress.yml" in line
    assert "--profile egress" in line


def test_the_rotate_block_is_the_canonical_rotate_command() -> None:
    (expected,) = [c for c in _header_commands() if c.endswith(" --rotate")]
    line = _single_line("egress-rotate")
    assert line == expected
    assert "-f compose/minimal.yml -f compose/egress.yml" in line
    assert "--profile egress" in line


def test_the_first_screen_carries_the_private_by_default_sentence() -> None:
    head = "\n".join(_DOC.splitlines()[:40])
    assert normalise(_PRIVATE_SENTENCE) in normalise(head)
    assert "egress.allow_private: false" in head


def test_the_worked_overlay_merges_into_the_shipped_config() -> None:
    match = re.search(
        r"compose/egress-overlay\.yaml`:\s*```yaml\n(.*?)```", _DOC, re.DOTALL
    )
    assert match is not None
    overlay = cast("dict[str, Any]", yaml.safe_load(match.group(1)))
    merged, keys = merge_config_overlay(_CONFIG, overlay, KNOWN_CONFIG_KEYS)
    assert merged["egress"]["allowed_hosts"] == overlay["egress"]["allowed_hosts"]
    assert merged["egress"]["allow_private"] is False
    assert merged["egress"]["allowed_ports"] == _CONFIG["egress"]["allowed_ports"]
    assert set(keys) == {"egress.allowed_hosts", "egress.allow_private"}


def test_the_narrowing_recipe_names_the_third_file_and_the_check() -> None:
    narrowing = _section(_DOC, "## Narrowing")
    assert "compose/egress-local.yml" in narrowing
    assert "FORAGE_CONFIG_OVERLAY: /app/egress-overlay.yaml" in narrowing
    assert "-f compose/egress-local.yml --profile egress up -d" in narrowing
    assert "overlay=unset" in narrowing


def test_a_token_with_no_docs_row_fails_the_token_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert not _missing_from_docs(_proxy_code_side())
    monkeypatch.setattr(
        egress_tokens, "REFUSAL_TOKENS", (*egress_tokens.REFUSAL_TOKENS, "new_token")
    )
    assert _missing_from_docs(_proxy_code_side()) == {"new_token"}
    with pytest.raises(AssertionError):
        assert set(_proxy_doc_rows()) == _proxy_code_side()


# --- Reference pages: config table, env names, monitoring ------------------

_CONFIG_DOC = (_ROOT / "docs" / "configuration.md").read_text(encoding="utf-8")
_ENV_REF = (_ROOT / "kit_tools" / "docs" / "ENV_REFERENCE.md").read_text(
    encoding="utf-8"
)
_MONITORING = (_ROOT / "kit_tools" / "docs" / "MONITORING.md").read_text(
    encoding="utf-8"
)
_ENV_NAME = re.compile(r"FORAGE_EGRESS_[A-Z_]+")


def _git_grep_names(*pathspec: str) -> set[str]:
    done = subprocess.run(
        ["git", "grep", "-hoE", _ENV_NAME.pattern, "--", *pathspec],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    return set(done.stdout.split())


def _code_env_names() -> set[str]:
    return _git_grep_names("*.py", ":!tests/", ":!scripts/")


def _compose_env_names() -> set[str]:
    return _git_grep_names("compose/")


def test_every_egress_config_row_has_default_range_and_purpose() -> None:
    rows = _rows(_section(_CONFIG_DOC, "### The `egress:` block"))
    assert rows
    for row in rows:
        assert len(row) == 4, row
        assert all(cell.strip() for cell in row), row


def test_the_egress_block_links_to_the_operator_guide() -> None:
    assert "docs/egress.md" in _section(_CONFIG_DOC, "### The `egress:` block")


def test_every_env_name_the_code_reads_is_in_both_references() -> None:
    names = _code_env_names()
    assert "FORAGE_EGRESS_STATUS_SOCKET" in names
    env_table = _section(_CONFIG_DOC, "### Runtime")
    for name in names:
        assert f"`{name}`" in env_table, name
        assert f"`{name}`" in _ENV_REF, name


def test_every_compose_env_name_is_in_env_reference_and_the_guide() -> None:
    names = _compose_env_names()
    assert "FORAGE_EGRESS_IMAGE" in names
    for name in names:
        assert f"`{name}`" in _ENV_REF, name
        assert name in _DOC, name


def test_a_compose_only_name_is_never_read_by_code_or_in_the_env_table() -> None:
    compose_only = _compose_env_names() - _code_env_names()
    assert "FORAGE_EGRESS_IMAGE" in compose_only
    env_table = _section(_CONFIG_DOC, "### Runtime")
    for name in compose_only:
        assert name not in env_table, name
    assert "not read by the app" in _ENV_REF


def test_every_proxy_log_prefix_is_in_the_closed_vocabularies() -> None:
    vocab = _section(_MONITORING, "### Closed vocabularies")
    for prefix in egress_logs.LOG_FORMATS:
        assert prefix in vocab, prefix


def test_every_outcome_key_is_in_the_egress_metrics_subsection() -> None:
    section = _section(_MONITORING, "### `egress`")
    for key in egress_tokens.OUTCOME_KEYS:
        assert key in section, key


def test_monitoring_names_the_capability_and_both_api_reasons() -> None:
    assert "egress_proxy" in _MONITORING
    reasons = [r for r in get_args(DegradedReason) if r.startswith("egress_")]
    assert len(reasons) == 2
    for reason in reasons:
        assert reason in _MONITORING, reason
