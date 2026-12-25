"""The thelab run script's safety properties (US-010), pinned as text."""

from __future__ import annotations

from pathlib import Path

SPIKE = Path(__file__).resolve().parents[2] / "spikes" / "browser_egress"
SCRIPT = (SPIKE / "thelab_run.sh").read_text()


def test_the_script_traps_every_exit_and_tears_the_projects_down() -> None:
    assert "trap cleanup EXIT INT TERM" in SCRIPT
    assert "-p forage-spike " in SCRIPT and "-p forage-spike-none " in SCRIPT
    assert "down -v" in SCRIPT


def test_each_topology_runs_under_a_30_minute_timeout() -> None:
    assert 'timeout 30m $SPIKE/run_full.sh "$T"' in SCRIPT


def test_the_script_never_changes_host_settings_or_reaches_out() -> None:
    code = "\n".join(x for x in SCRIPT.splitlines() if not x.lstrip().startswith("#"))
    for forbidden in ("sysctl -w", "iptables -A", "iptables -I", "ssh ", "sudo"):
        assert forbidden not in code
    assert "prune" not in code
    assert "iptables-save" in code and "not compared" in code


def test_an_unreadable_iptables_is_never_a_match() -> None:
    assert 'say "snapshot iptables: not compared"' in SCRIPT


def test_the_readme_documents_the_one_line_abort_and_the_approval_rule() -> None:
    readme = (SPIKE / "README.md").read_text()
    assert "docker compose -p forage-spike down -v" in readme
    assert "go-ahead" in readme


def test_the_five_subnets_the_script_checks_are_the_composes_subnets() -> None:
    compose = (SPIKE / "compose.yml").read_text() + (
        SPIKE / "compose.none.yml"
    ).read_text()
    line = next(x for x in SCRIPT.splitlines() if x.startswith("SPIKE_SUBNETS="))
    for subnet in line.split('"')[1].split():
        assert f"subnet: {subnet}" in compose


def test_the_build_uses_a_dedicated_builder_that_cleanup_removes() -> None:
    assert "BUILDER=forage-spike" in SCRIPT
    assert "export BUILDX_BUILDER=$BUILDER" in SCRIPT
    assert 'docker buildx rm "$BUILDER"' in SCRIPT
    cleanup = SCRIPT.split("cleanup() {", 1)[1].split("\n}\n", 1)[0]
    assert "remove_builder" in cleanup
