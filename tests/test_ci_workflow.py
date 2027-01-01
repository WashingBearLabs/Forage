"""Structural guards for ``.github/workflows/ci.yml``.

PYTEST_DONT_REWRITE: these modules name the corpus report command, so
``test_corpus_lint`` treats them as corpus test modules and requires assertion
rewriting off (a failing assert must not echo operands).

A trimmed port of Poppy's ``tests/deployment/test_ci_workflow.py``, kept
because ``actionlint`` and these tests answer two different questions:
actionlint checks that the workflow is *valid*, and nothing in it checks that
the workflow is *safe*. Everything asserted below is a supply-chain property
this repository needs to still hold on the day it goes public (US-008):

* every third-party action is pinned to a full 40-hex commit SHA, and carries a
  ``# vX.Y.Z`` comment so a human can read what that SHA is;
* the top-level ``GITHUB_TOKEN`` is read-only — a publish job has to raise its
  own job-scoped permissions rather than inherit write access;
* no checkout persists credentials into the runner's git config;
* ``pull_request_target`` never appears. On GitHub-hosted runners a fork PR
  runs these gates as an ordinary ``pull_request`` event with a read-only token
  and no repository secrets; ``pull_request_target`` would instead run the base
  ref's workflow with a writable token and secrets exposed;
* no repository secret other than ``GITHUB_TOKEN`` is referenced anywhere;
* the trigger set still carries *both* tag patterns — ``v*`` does not match
  ``searxng-v*``, so dropping the second one silently strands the companion
  image's publish lane (US-004);
* no ``needs:`` names a job that does not exist. Jobs land across several
  stories and an undefined ``needs:`` makes GitHub reject the entire file, not
  just the offending job.

Since US-003 it also guards the image handoff. ``needs:`` is an ordering edge,
not a shared Docker daemon: every job gets a fresh runner with an empty image
store, so a downstream job that simply names ``build-amd64`` and then runs
``docker history`` would be inspecting nothing, and one that rebuilds would be
inspecting a *different* image than the one that was built. The workflow
therefore saves the image to an artifact and asserts the loaded image ID
against the recorded one, and :class:`TestImageArtifactHandoff` checks that
every consumer of that contract still refers to the same artifact.

US-005 adds :class:`TestSmokeJob`, whose least obvious assertion is a
*negative* one: the smoke job must not enumerate the ``/health`` contract in
its own shell. The field expectations belong to ``contract_smoke.py``, which
validates against the same ``HealthResponse`` model the golden-schema test
pins and reads every wire value from ``pipeline/contract.py`` at run time. A
hand-written field list in bash would be a second copy of the contract, free
to keep passing after the real one moves — which is precisely the drift the
job exists to catch.

US-007 adds :class:`TestPublishJob`, and with it the only job in the file
allowed to write anything outside the run. Two of its guards are worth knowing
about before reading the rest:

* the tag policy and the job condition are **evaluated**, not substring-matched.
  ``_evaluate`` is a small recursive-descent interpreter for the subset of
  GitHub expressions this workflow uses, so a test can ask "for
  ``refs/tags/v0.9.0-rc``, which tags does this publish?" and get the
  workflow's own answer. An expression it cannot parse raises rather than
  reading as ``False``;
* ``publish`` is an image consumer that cannot push what it consumes. A buildx
  multi-arch push builds a manifest list across platforms and cannot ship an
  image ``docker load`` put in a daemon, so the amd64 leg is rebuilt from the
  cache ``build-amd64`` filled and the published layers are then compared back
  against the gated tarball's. Its tests assert that comparison exists and
  fails the run, because without it the artifact download would be ceremony.

``feature-forage-cache-fallback`` US-004 adds
:class:`TestComposeFragmentValidation`, whose least obvious assertion is about
*where* a check lives rather than what it does: the compose fragments are
validated by a step inside ``lint``, because the contexts registered as
required on ``main`` are exactly :data:`_PUBLISH_GATES` and a tidy-looking
``compose-validate`` job would be green, visible and not required. That
property is invisible in the workflow file, so it is asserted here.

Assertions run against the parsed YAML wherever possible, so reorganising the
file cannot silently void a check.

Since US-002 this module also guards the *hermeticity canary* the ``test`` lane
depends on (:class:`TestHermeticityCanaryIsEnforced`). That check lives here,
in a different module, on purpose: a canary can assert anything it likes about
the socket guard, but it cannot notice its own module being skipped.

test_mapping:
  .github/workflows/ci.yml: tests/test_ci_workflow.py
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

import contract_smoke
from pipeline.contract import CONTRACT_VERSION

_REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_DIR = _REPO_ROOT / ".github" / "workflows"
CI_WORKFLOW_PATH = WORKFLOW_DIR / "ci.yml"

# PyYAML (YAML 1.1) parses the bare `on:` key as the boolean True, so the
# trigger block is reached as workflow[True], never workflow["on"].
_ON_KEY = True

_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_PINNED_USES_RE = re.compile(r"uses:\s*(\S+)@([0-9a-f]{40})\s*#\s*v\d+\.\d+\.\d+")
_SECRET_REF_RE = re.compile(r"secrets\.([A-Za-z_][A-Za-z0-9_]*)")

# GITHUB_TOKEN is minted per run and is read-only for fork PRs by GitHub's own
# rules; any *other* secret reference is a repository secret and needs a
# deliberate decision, not a silent addition.
_ALLOWED_SECRETS = frozenset({"GITHUB_TOKEN"})


def _workflow_files() -> list[Path]:
    return sorted(
        p
        for p in WORKFLOW_DIR.iterdir()
        if p.is_file() and p.suffix in {".yml", ".yaml"}
    )


@pytest.fixture(scope="module")
def workflow() -> Any:
    """Parse ci.yml. Note the `on:` key parses as boolean True (YAML 1.1)."""
    return yaml.safe_load(CI_WORKFLOW_PATH.read_text())


@pytest.fixture(scope="module")
def jobs(workflow: Any) -> dict[str, Any]:
    return workflow["jobs"]


@pytest.fixture(scope="module")
def raw() -> str:
    return CI_WORKFLOW_PATH.read_text()


def _steps(jobs: dict[str, Any], job_name: str) -> list[dict[str, Any]]:
    return list(jobs[job_name].get("steps", []))


def _run_text(jobs: dict[str, Any], job_name: str) -> str:
    return "\n".join(str(step.get("run", "")) for step in _steps(jobs, job_name))


def _all_steps(jobs: dict[str, Any]) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    for job in jobs.values():
        collected.extend(job.get("steps", []))
    return collected


def _run_lines(jobs: dict[str, Any], job_name: str) -> list[str]:
    """Every non-empty `run:` line of a job, stripped."""
    return [
        line.strip() for line in _run_text(jobs, job_name).splitlines() if line.strip()
    ]


_ENV_EXPR_RE = re.compile(r"^\$\{\{\s*env\.([A-Za-z_][A-Za-z0-9_]*)\s*\}\}$")


def _resolve_env(workflow: Any, value: str) -> str:
    """Resolve a bare `${{ env.NAME }}` against the workflow-level env block.

    The image tag, artifact name and file names are single-sourced in `env:` so
    the producing and consuming jobs cannot drift apart. Resolving them here
    means these tests compare the *values*, not two copies of the same
    expression string.
    """
    match = _ENV_EXPR_RE.match(value.strip())
    if match is None:
        return value
    env_block: dict[str, Any] = workflow.get("env") or {}
    return str(env_block.get(match.group(1), value))


def _comment_prose(raw_text: str) -> str:
    """Every whole-line comment in the file, flowed into one lowercase string.

    The workflow's comments wrap at ~79 columns, so a sentence a human reads as
    one runs across several lines separated by `\\n        # `. Flowing them
    lets a test assert that something is *documented* without also asserting
    where the author happened to wrap it.
    """
    return " ".join(
        line.strip().lstrip("#").strip()
        for line in raw_text.splitlines()
        if line.strip().startswith("#")
    ).lower()


def _step_using(jobs: dict[str, Any], job_name: str, action: str) -> dict[str, Any]:
    """The first step of a job whose `uses:` names the given action."""
    for step in _steps(jobs, job_name):
        if action in str(step.get("uses", "")):
            return step
    raise AssertionError(f"Job {job_name!r} has no step using {action!r}")


class ExpressionError(AssertionError):
    """A GitHub expression the evaluator below refuses to guess at.

    Raised rather than swallowed on purpose. These tests decide what the
    publish lane does for a given ref by *evaluating* the workflow's own
    conditions, so an expression the evaluator cannot parse must fail loudly:
    a rewritten condition that quietly evaluated to ``False`` would report a
    green "``latest`` does not move" for a policy nobody checked.
    """


_EXPR_TOKEN_RE = re.compile(
    r"""\s*(?:
        (?P<lparen>\()
      | (?P<rparen>\))
      | (?P<comma>,)
      | (?P<and>&&)
      | (?P<or>\|\|)
      | (?P<eq>==)
      | (?P<neq>!=)
      | (?P<bang>!)
      | (?P<string>'[^']*')
      | (?P<ident>[A-Za-z_][A-Za-z0-9_.]*)
    )""",
    re.VERBOSE,
)

_EXPR_FUNCTIONS = frozenset({"startswith", "endswith", "contains"})


def _tokenize_expression(expression: str) -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    position = 0
    while position < len(expression):
        if expression[position].isspace():
            position += 1
            continue
        match = _EXPR_TOKEN_RE.match(expression, position)
        if match is None or match.lastgroup is None:
            raise ExpressionError(
                f"Cannot tokenise {expression!r} at offset {position}: "
                f"{expression[position : position + 20]!r}"
            )
        tokens.append((match.lastgroup, match.group().strip()))
        position = match.end()
    return tokens


class _ExpressionParser:
    """A recursive-descent evaluator for the subset of GitHub expressions ci.yml uses.

    Deliberately small and deliberately strict: `&&`, `||`, `!`, `==`, `!=`,
    parentheses, single-quoted strings, `github.*` context lookups and the
    three string predicates. Anything else raises, because the point of
    evaluating rather than substring-matching is that the answer is the
    workflow's answer.
    """

    def __init__(self, tokens: list[tuple[str, str]], context: dict[str, str]) -> None:
        self._tokens = tokens
        self._index = 0
        self._context = context

    def _peek(self) -> str | None:
        if self._index >= len(self._tokens):
            return None
        return self._tokens[self._index][0]

    def _next(self) -> tuple[str, str]:
        if self._index >= len(self._tokens):
            raise ExpressionError("Expression ended early")
        token = self._tokens[self._index]
        self._index += 1
        return token

    def _accept(self, kind: str) -> bool:
        if self._peek() == kind:
            self._index += 1
            return True
        return False

    def _expect(self, kind: str) -> None:
        if not self._accept(kind):
            raise ExpressionError(f"Expected {kind}, got {self._peek()!r}")

    def parse(self) -> bool:
        value = self._parse_or()
        if self._index != len(self._tokens):
            raise ExpressionError(f"Trailing tokens from index {self._index}")
        if not isinstance(value, bool):
            raise ExpressionError(f"Expression is not a boolean: {value!r}")
        return value

    def _parse_or(self) -> str | bool:
        value = self._parse_and()
        while self._accept("or"):
            right = self._parse_and()
            value = bool(value) or bool(right)
        return value

    def _parse_and(self) -> str | bool:
        value = self._parse_comparison()
        while self._accept("and"):
            right = self._parse_comparison()
            value = bool(value) and bool(right)
        return value

    def _parse_comparison(self) -> str | bool:
        left = self._parse_unary()
        if self._accept("eq"):
            return left == self._parse_unary()
        if self._accept("neq"):
            return left != self._parse_unary()
        return left

    def _parse_unary(self) -> str | bool:
        if self._accept("bang"):
            return not bool(self._parse_unary())
        return self._parse_primary()

    def _parse_primary(self) -> str | bool:
        kind, text = self._next()
        if kind == "lparen":
            value = self._parse_or()
            self._expect("rparen")
            return value
        if kind == "string":
            return text[1:-1]
        if kind != "ident":
            raise ExpressionError(f"Unexpected token {text!r}")
        if self._peek() == "lparen":
            return self._parse_call(text)
        if text in {"true", "false"}:
            return text == "true"
        if text not in self._context:
            raise ExpressionError(
                f"Unknown context value {text!r}; the evaluator only knows "
                f"{sorted(self._context)}"
            )
        return self._context[text]

    def _parse_call(self, name: str) -> bool:
        function = name.lower()
        if function not in _EXPR_FUNCTIONS:
            raise ExpressionError(f"Unsupported function {name!r}")
        self._expect("lparen")
        arguments: list[str | bool] = [self._parse_or()]
        while self._accept("comma"):
            arguments.append(self._parse_or())
        self._expect("rparen")
        if len(arguments) != 2 or not all(isinstance(a, str) for a in arguments):
            raise ExpressionError(f"{name}() needs two string arguments")
        haystack, needle = str(arguments[0]), str(arguments[1])
        if function == "startswith":
            return haystack.startswith(needle)
        if function == "endswith":
            return haystack.endswith(needle)
        return needle in haystack


def _evaluate(
    expression: str, ref: str, event_name: str, *, version: str | None = None
) -> bool:
    """Evaluate a workflow condition for a hypothetical ref and event.

    ``version`` supplies ``steps.version.outputs.version``, which the
    companion lane's tag policy is written against rather than against the ref.
    It has to be: every ref in that lane contains a hyphen — it is in the
    `searxng-v` prefix — so the service lane's `!contains(github.ref, '-')`
    pre-release test would read *every* companion tag as a pre-release. The
    version is derived by stripping the prefix, and the policy is stated on it.
    """
    stripped = expression.strip()
    if stripped.startswith("${{") and stripped.endswith("}}"):
        stripped = stripped[3:-2]
    context = {
        "github.ref": ref,
        "github.ref_name": ref.rsplit("/", 1)[-1],
        "github.event_name": event_name,
    }
    if version is not None:
        context["steps.version.outputs.version"] = version
    return _ExpressionParser(_tokenize_expression(stripped), context).parse()


def _if_block_body(script: str, *tokens: str) -> str | None:
    """The body of the first `if` whose condition mentions every token.

    Asserting that a *script* contains `exit 1` says nothing about which
    branch exits — a job can keep an unrelated `exit 1` while the check that
    matters degrades to a warning. This finds the specific conditional and
    hands back only what runs inside it. It assumes the block is not nested,
    which is true here and fails safe (a missing body reads as a failure, not
    as a pass).
    """
    lines = script.splitlines()
    for index, line in enumerate(lines):
        condition = line.strip()
        if not condition.startswith("if "):
            continue
        if not all(token in condition for token in tokens):
            continue
        body: list[str] = []
        for follow in lines[index + 1 :]:
            if follow.strip() in {"fi", "fi;"}:
                break
            body.append(follow)
        return "\n".join(body)
    return None


# ---------------------------------------------------------------------------
# Triggers
# ---------------------------------------------------------------------------


class TestTriggers:
    """The workflow fires on the right events, and on both tag patterns."""

    def test_workflow_file_exists(self) -> None:
        assert CI_WORKFLOW_PATH.exists(), (
            "Expected a single workflow at .github/workflows/ci.yml — "
            "`needs:` cannot span workflow files, so the gate chain lives in one"
        )

    def test_pull_request_trigger_exists(self, workflow: Any) -> None:
        assert "pull_request" in workflow[_ON_KEY]

    @pytest.mark.parametrize("event_type", ("opened", "synchronize", "reopened"))
    def test_pull_request_types(self, workflow: Any, event_type: str) -> None:
        types = workflow[_ON_KEY]["pull_request"]["types"]
        assert event_type in types, (
            f"pull_request must fire on {event_type!r}; got {types!r}"
        )

    def test_no_pull_request_paths_filter(self, workflow: Any) -> None:
        pr_config: dict[str, Any] = workflow[_ON_KEY].get("pull_request") or {}
        assert "paths" not in pr_config, (
            "on.pull_request.paths is forbidden — a workflow-level paths filter "
            "silently skips every gate for a non-matching PR, and a required "
            "status check that never reports blocks the PR forever"
        )

    def test_push_to_main(self, workflow: Any) -> None:
        assert "main" in workflow[_ON_KEY]["push"]["branches"]

    def test_push_tags_include_service_pattern(self, workflow: Any) -> None:
        assert "v*" in workflow[_ON_KEY]["push"]["tags"]

    def test_push_tags_include_searxng_pattern(self, workflow: Any) -> None:
        tags = workflow[_ON_KEY]["push"]["tags"]
        assert "searxng-v*" in tags, (
            "The `v*` glob does NOT match `searxng-v*`. Without its own pattern "
            "the companion image (US-004) has no reachable publish lane at all; "
            f"got {tags!r}"
        )


# ---------------------------------------------------------------------------
# Fork posture
# ---------------------------------------------------------------------------


class TestForkPosture:
    """Fork PRs run the gates; they never get a writable token or secrets."""

    def test_pull_request_target_absent_from_every_workflow(self) -> None:
        # Scan the *parsed* document, re-serialised: comments are dropped by the
        # parser, so the header comment explaining this ban does not trip it,
        # while a real `pull_request_target:` trigger — or the string buried in
        # a job condition — does.
        offenders = [
            path.name
            for path in _workflow_files()
            if "pull_request_target" in yaml.safe_dump(yaml.safe_load(path.read_text()))
        ]
        assert offenders == [], (
            f"pull_request_target found in {offenders}. It runs the base ref's "
            "workflow with a writable token and repository secrets available to "
            "fork-authored code. Fork PRs must use the plain `pull_request` "
            "event, which GitHub already restricts to a read-only token."
        )

    def test_no_repository_secrets_referenced(self, raw: str) -> None:
        referenced = set(_SECRET_REF_RE.findall(raw))
        unexpected = sorted(referenced - _ALLOWED_SECRETS)
        assert unexpected == [], (
            f"ci.yml references repository secrets {unexpected}. Only "
            "GITHUB_TOKEN is allowed: it is minted per run and is read-only on "
            "fork PRs. Any other secret must not be reachable from a "
            "fork-triggered run."
        )


# ---------------------------------------------------------------------------
# Permissions
# ---------------------------------------------------------------------------


class TestPermissions:
    """Least privilege at the top level; write access is job-scoped only."""

    def test_top_level_permissions_key_exists(self, workflow: Any) -> None:
        assert "permissions" in workflow, (
            "ci.yml must declare top-level permissions — the repository default "
            "would otherwise decide how much power GITHUB_TOKEN has"
        )

    def test_contents_read(self, workflow: Any) -> None:
        assert workflow["permissions"]["contents"] == "read"

    def test_no_top_level_write_permissions(self, workflow: Any) -> None:
        perms: dict[str, Any] = workflow["permissions"]
        writable = sorted(k for k, v in perms.items() if v == "write")
        assert writable == [], (
            f"Top-level write permissions on {writable}. The publish job "
            "declares `packages: write` / `contents: write` on itself; nothing "
            "else may inherit them."
        )

    def test_only_the_publish_lanes_raise_write_permissions(
        self, jobs: dict[str, Any]
    ) -> None:
        # The general form of the rule, rather than one guard per job. Until
        # US-007 the file's shape was simply "no job block declares
        # permissions", and `build-amd64` and `smoke` each asserted that about
        # themselves. That stopped being true when `publish` had to raise two
        # write scopes to do its job, so the invariant was restated as an exact
        # map rather than a prohibition — and it is restated again here, for
        # the same reason and in the same shape.
        #
        # US-004 adds a second publish lane, and the interesting part of this
        # map is now the asymmetry rather than the count: `searxng-publish`
        # gets `packages` and NOT `contents`. It creates no GitHub Release, so
        # it needs no write to the repository's contents, and a lane that
        # publishes someone else's software under a pinned digest is exactly
        # the lane that should not be able to write to this repository.
        #
        # An extra scope, or a third job, fails here even if that job did not
        # exist when this was written.
        raised: dict[str, list[str]] = {}
        for name, job in jobs.items():
            perms: dict[str, Any] = job.get("permissions") or {}
            writable = sorted(key for key, value in perms.items() if value == "write")
            if writable:
                raised[name] = writable
        assert raised == {
            "publish": ["contents", "packages"],
            "searxng-publish": ["packages"],
        }, (
            f"Jobs raising write permissions: {raised}. Exactly two may — "
            "`publish`, with `contents: write` for the Release and "
            "`packages: write` for the registry push; and `searxng-publish`, "
            "with `packages: write` alone."
        )

    def test_a_job_that_scopes_permissions_and_checks_out_keeps_contents(
        self, jobs: dict[str, Any]
    ) -> None:
        # A job-level `permissions:` block REPLACES the top-level grant — it
        # does not merge with it. Learned the expensive way while gathering
        # US-007's evidence: a throwaway job declared `permissions: {packages:
        # read}` to pull the published image, silently lost the `contents: read`
        # it had been inheriting, and `actions/checkout` failed with
        # `fatal: repository 'https://github.com/WashingBearLabs/Forage/' not
        # found` — a 404 for a private repository, which reads like a typo in
        # the repo name rather than like a permissions bug. `publish` is fine
        # today only because `contents: write` happens to imply read.
        #
        # US-004 adds the searxng lane and will write the next permissions
        # block, so this is worth guarding rather than remembering.
        for name, job in jobs.items():
            perms: dict[str, Any] = job.get("permissions") or {}
            if not perms:
                continue
            checks_out = any(
                "checkout" in str(step.get("uses", "")) for step in job.get("steps", [])
            )
            if not checks_out:
                continue
            assert perms.get("contents") in {"read", "write"}, (
                f"Job {name!r} scopes its own permissions to {perms} and also "
                "checks the repository out. A job-level block replaces the "
                "top-level `contents: read` rather than adding to it, so this "
                "job cannot clone a private repository — and the failure is a "
                "404 on the repo URL, which looks like anything but a "
                "permissions problem."
            )


# ---------------------------------------------------------------------------
# Action pinning
# ---------------------------------------------------------------------------


class TestActionPinning:
    """Third-party actions are pinned to immutable SHAs, readably."""

    def _uses_refs(self, jobs: dict[str, Any]) -> list[str]:
        return [str(step["uses"]) for step in _all_steps(jobs) if step.get("uses")]

    def test_at_least_one_uses_ref(self, jobs: dict[str, Any]) -> None:
        assert self._uses_refs(jobs), "Expected at least one `uses:` step"

    def test_all_uses_refs_are_sha_pinned(self, jobs: dict[str, Any]) -> None:
        for ref in self._uses_refs(jobs):
            sha_part = ref.split("@", 1)[-1] if "@" in ref else ""
            assert _SHA_RE.match(sha_part), (
                f"uses: {ref!r} is not pinned to a full 40-hex commit SHA. A "
                "movable tag lets an upstream compromise reach this repository "
                "on the next run."
            )

    def test_every_pinned_uses_carries_a_version_comment(
        self, jobs: dict[str, Any], raw: str
    ) -> None:
        annotated = {match.group(1) for match in _PINNED_USES_RE.finditer(raw)}
        for ref in self._uses_refs(jobs):
            action = ref.split("@", 1)[0]
            assert action in annotated, (
                f"uses: {ref!r} has no `# vX.Y.Z` comment. The SHA is the "
                "security control; the comment is what makes it maintainable."
            )

    def test_checkout_action_is_used(self, jobs: dict[str, Any]) -> None:
        assert any("checkout" in ref for ref in self._uses_refs(jobs))


class TestCheckout:
    """Checkout must not leave a usable token in the runner's git config."""

    def test_every_checkout_sets_persist_credentials_false(
        self, jobs: dict[str, Any]
    ) -> None:
        checkouts = [
            step for step in _all_steps(jobs) if "checkout" in str(step.get("uses", ""))
        ]
        assert checkouts, "Expected at least one actions/checkout step"
        for step in checkouts:
            with_block: dict[str, Any] = step.get("with") or {}
            assert with_block.get("persist-credentials") is False, (
                "Every checkout must set `persist-credentials: false` — "
                "otherwise the token stays in .git/config for every later step, "
                "including anything a PR author can influence."
            )


# ---------------------------------------------------------------------------
# The lint job
# ---------------------------------------------------------------------------


class TestLintJob:
    """The gate this story adds: ruff check, ruff format --check, actionlint."""

    def test_lint_job_exists(self, jobs: dict[str, Any]) -> None:
        assert "lint" in jobs, "Expected a 'lint' job in ci.yml"

    def test_lint_runs_on_github_hosted_ubuntu(self, jobs: dict[str, Any]) -> None:
        runs_on = jobs["lint"]["runs-on"]
        assert runs_on == "ubuntu-latest", (
            "Forage has no GPU or database needs and must not depend on Poppy's "
            f"self-hosted runner; got {runs_on!r}"
        )

    def test_lint_has_timeout_minutes(self, jobs: dict[str, Any]) -> None:
        timeout = jobs["lint"].get("timeout-minutes")
        assert isinstance(timeout, int) and timeout > 0, (
            f"lint needs a timeout-minutes backstop; got {timeout!r}"
        )

    def test_lint_runs_ruff_check(self, jobs: dict[str, Any]) -> None:
        assert "uv run ruff check ." in _run_text(jobs, "lint")

    def test_lint_runs_ruff_format_check(self, jobs: dict[str, Any]) -> None:
        assert "uv run ruff format --check ." in _run_text(jobs, "lint"), (
            "`ruff format --check` is the gate this story adds — the 6-file "
            "backlog was burned to zero so it could become blocking"
        )

    def test_lint_syncs_against_the_committed_lock(self, jobs: dict[str, Any]) -> None:
        assert "--extra cpu --locked" in _run_text(jobs, "lint"), (
            "uv sync must run with --locked so a dependency edit that skipped "
            "re-locking fails CI instead of resolving something else"
        )

    def test_lint_asserts_the_synced_environment_has_no_cuda_wheels(
        self, jobs: dict[str, Any]
    ) -> None:
        run_text = _run_text(jobs, "lint")
        assert "^(nvidia-|cuda-|triton\\b)" in run_text, (
            "lint must grep the installed-package listing for CUDA wheels — "
            "a warm uv cache makes job-log inspection alone vacuous"
        )
        assert "grep -q 'nvidia-' uv.lock" not in run_text, (
            "the lock now carries the cuda extra's wheels by design; only the "
            "synced cpu environment is asserted CUDA-free"
        )

    def test_lint_runs_the_cuda_scope_checker(self, jobs: dict[str, Any]) -> None:
        assert "uv run python -m scripts.check_lock_cuda_scope" in _run_text(
            jobs, "lint"
        ), (
            "lint must run the behavioural lock checker — the installed-package "
            "grep cannot see the cuda extra or the arm64 torch variant"
        )

    def test_uv_setup_enables_caching(self, jobs: dict[str, Any]) -> None:
        setup = next(
            (
                step
                for step in _steps(jobs, "lint")
                if "setup-uv" in str(step.get("uses", ""))
            ),
            None,
        )
        assert setup is not None, "lint must install uv via astral-sh/setup-uv"
        with_block: dict[str, Any] = setup.get("with") or {}
        assert with_block.get("enable-cache") is True, (
            "setup-uv must enable caching — this repo is on the free Actions "
            "tier and a cold torch download every run is not affordable"
        )

    def test_lint_runs_actionlint(self, jobs: dict[str, Any]) -> None:
        assert "actionlint" in _run_text(jobs, "lint"), (
            "actionlint must run in CI so workflow validity is machine-checked "
            "on every PR rather than verified once by hand"
        )

    def test_actionlint_is_pinned_and_checksum_verified(
        self, workflow: Any, raw: str
    ) -> None:
        env: dict[str, Any] = workflow.get("env") or {}
        version = str(env.get("ACTIONLINT_VERSION", ""))
        digest = str(env.get("ACTIONLINT_SHA256", ""))
        assert re.fullmatch(r"\d+\.\d+\.\d+", version), (
            f"ACTIONLINT_VERSION must be an exact version; got {version!r}"
        )
        assert re.fullmatch(r"[0-9a-f]{64}", digest), (
            f"ACTIONLINT_SHA256 must be a sha256 digest; got {digest!r}"
        )
        assert "sha256sum -c" in raw, (
            "The pinned actionlint download must be checksum-verified — a "
            "version pin over an unverified download is not a pin"
        )


# ---------------------------------------------------------------------------
# The compose-fragment validation step (feature-forage-cache-fallback US-004)
# ---------------------------------------------------------------------------

_COMPOSE_FRAGMENTS = ("compose/minimal.yml", "compose/full.yml")
_COMPOSE_VALIDATE_JOB = "lint"
# The overlay is validated on top of each fragment, with the profile on.
_COMPOSE_EGRESS_FRAGMENTS = ("compose/minimal.yml", "compose/full.yml")
_COMPOSE_EGRESS_STEP = "Validate the egress overlay on both fragments"
# `${NAME:?message}` — Compose's required-or-fail interpolation. A fragment
# that declares one cannot be `config`-validated without a value for it.
_REQUIRED_COMPOSE_VAR_RE = re.compile(r"\$\{([A-Z_][A-Z0-9_]*):\?")


def _compose_validate_step(jobs: dict[str, Any]) -> dict[str, Any]:
    for step in _steps(jobs, _COMPOSE_VALIDATE_JOB):
        if "docker compose" in str(step.get("run", "")):
            return step
    raise AssertionError(
        f"No step in the {_COMPOSE_VALIDATE_JOB!r} job runs `docker compose`"
    )


def _compose_egress_step(jobs: dict[str, Any]) -> dict[str, Any]:
    for step in _steps(jobs, _COMPOSE_VALIDATE_JOB):
        if step.get("name") == _COMPOSE_EGRESS_STEP:
            return step
    raise AssertionError(
        f"No step in {_COMPOSE_VALIDATE_JOB!r} named {_COMPOSE_EGRESS_STEP!r}"
    )


_COMPOSE_CONFORMANCE_STEP = "Validate the egress conformance topology"


def _compose_step_named(jobs: dict[str, Any], name: str) -> dict[str, Any]:
    for step in _steps(jobs, _COMPOSE_VALIDATE_JOB):
        if step.get("name") == name:
            return step
    raise AssertionError(f"No step in {_COMPOSE_VALIDATE_JOB!r} named {name!r}")


def _compose_envelope_step(jobs: dict[str, Any]) -> dict[str, Any]:
    name = "Validate the compose fragments with the resource envelope set"
    for step in _steps(jobs, _COMPOSE_VALIDATE_JOB):
        if step.get("name") == name:
            return step
    raise AssertionError(f"No step in {_COMPOSE_VALIDATE_JOB!r} named {name!r}")


class TestComposeFragmentValidation:
    """`compose/*.yml` must be machine-checked on every commit.

    ``compose/minimal.yml`` is the extraction epic's completion-criterion
    artifact — "a third party can ``docker compose up`` with only
    ``HF_TOKEN``" — and the live proof of that is a manual smoke transcript,
    which is true once and then rots silently. ``docker compose config -q`` is
    the half a machine can re-check: the fragments parse, they interpolate,
    and Compose accepts the services they describe.

    The placement guard below is the one worth reading. The contexts
    registered as required on ``main`` are exactly :data:`_PUBLISH_GATES`, so
    a ``compose-validate`` *job* would be green, visible and **not required** —
    a gate nobody has to pass. Living inside an already-required job is what
    makes this one blocking, and that property is invisible in the workflow
    file itself.
    """

    def test_both_fragments_are_committed(self) -> None:
        for fragment in _COMPOSE_FRAGMENTS:
            assert (_REPO_ROOT / fragment).exists(), (
                f"{fragment} must exist — CI validates it on every run and "
                "the epic's completion criterion is demonstrated with it"
            )

    def test_a_step_validates_the_fragments(self, jobs: dict[str, Any]) -> None:
        script = str(_compose_validate_step(jobs).get("run", ""))
        for fragment in _COMPOSE_FRAGMENTS:
            assert f"-f {fragment} config -q" in script, (
                f"CI must run `docker compose -f {fragment} config -q`. "
                "`config` is pure local parsing: it pulls nothing, starts "
                "nothing, and costs seconds."
            )

    def test_a_second_step_validates_the_resource_envelope(
        self, jobs: dict[str, Any]
    ) -> None:
        default = _compose_validate_step(jobs)
        envelope = _compose_envelope_step(jobs)
        steps = _steps(jobs, _COMPOSE_VALIDATE_JOB)
        assert steps.index(envelope) == steps.index(default) + 1
        assert default["env"] == {
            "SEARXNG_SECRET": "compose-config-validation-placeholder",
        }
        assert envelope["env"] == {
            "SEARXNG_SECRET": "compose-config-validation-placeholder",
            "FORAGE_CPUS": "2",
            "FORAGE_MEM_LIMIT": "2048m",
        }
        script = str(envelope.get("run", ""))
        for fragment in _COMPOSE_FRAGMENTS:
            assert f"-f {fragment} config -q" in script
        assert "set -euo pipefail" in script
        assert envelope.get("continue-on-error") is not True
        assert envelope.get("if") is None

    def test_a_step_validates_the_egress_overlay_with_the_profile_on(
        self, jobs: dict[str, Any]
    ) -> None:
        step = _compose_egress_step(jobs)
        # No FORAGE_EGRESS_IMAGE: the step validates the overlay's shipped
        # default (the release pin), not a placeholder.
        assert step["env"] == {
            "SEARXNG_SECRET": "compose-config-validation-placeholder",
        }
        script = str(step.get("run", ""))
        for fragment in _COMPOSE_EGRESS_FRAGMENTS:
            assert (
                f"docker compose -f {fragment} -f compose/egress.yml "
                "--profile egress config -q"
            ) in script, (
                "Without `--profile egress`, `config` renders the overlay's "
                "profiled services as absent and passes on nothing"
            )
        assert "set -euo pipefail" in script
        assert step.get("continue-on-error") is not True
        assert step.get("if") is None

    def test_a_step_validates_the_conformance_topology(
        self, jobs: dict[str, Any]
    ) -> None:
        step = _compose_step_named(jobs, _COMPOSE_CONFORMANCE_STEP)
        assert step["env"] == {"FORAGE_EGRESS_IMAGE": "forage:lint-placeholder"}
        script = str(step.get("run", ""))
        compose = "docker compose -f scripts/egress_conformance/compose.yml"
        assert f"{compose} --profile standin config -q" in script
        rendered = f"{compose} --profile standin config --format json | "
        assert (
            f"{rendered}python3 -E -s -m scripts.egress_conformance.check_topology"
            in script
        ), (
            "`config -q` passes on an empty project (extends: copies the "
            "`egress` profile), so the merged JSON must be checked too"
        )
        assert "set -euo pipefail" in script
        assert step.get("continue-on-error") is not True
        assert step.get("if") is None

    def test_the_overlays_required_variables_are_supplied(
        self, jobs: dict[str, Any]
    ) -> None:
        text = (_REPO_ROOT / "compose/egress.yml").read_text()
        declared = set(_REQUIRED_COMPOSE_VAR_RE.findall(text))
        # Since the v1.6.0 release prep FORAGE_EGRESS_IMAGE has a default, so
        # the overlay declares no required variable. One added later must be
        # supplied by the validating step.
        assert declared == set()
        supplied = set(_compose_egress_step(jobs).get("env") or {})
        assert declared <= supplied

    def test_the_validation_runs_in_a_required_job(self, jobs: dict[str, Any]) -> None:
        assert _COMPOSE_VALIDATE_JOB in _PUBLISH_GATES, (
            f"The compose check lives in {_COMPOSE_VALIDATE_JOB!r}, which is "
            f"not one of the required contexts {_PUBLISH_GATES}. A job outside "
            "that set is advisory no matter how red it goes."
        )
        _compose_validate_step(jobs)

    def test_the_hosting_job_runs_on_every_event(self, jobs: dict[str, Any]) -> None:
        condition = jobs[_COMPOSE_VALIDATE_JOB].get("if")
        assert condition is None, (
            f"The {_COMPOSE_VALIDATE_JOB!r} job grew an `if:` ({condition!r}). "
            "Both tag lanes ship something a reader may compose up, so this "
            "check must not be skippable by ref shape."
        )

    def test_the_step_fails_the_job_on_a_bad_fragment(
        self, jobs: dict[str, Any]
    ) -> None:
        step = _compose_validate_step(jobs)
        assert step.get("continue-on-error") is not True, (
            "The compose check is blocking. An advisory one would let a "
            "fragment that no longer parses reach a third party."
        )
        assert "set -euo pipefail" in str(step.get("run", "")), (
            "Without `set -e` the second `config -q` masks the first one's "
            "exit status and the step reports the last command only"
        )

    def test_every_required_variable_is_supplied_to_the_check(
        self, jobs: dict[str, Any]
    ) -> None:
        # Interpolation is part of what `config` validates, so a fragment's
        # `${NAME:?…}` variables have to be present or the step would be
        # exercising the error path. Asserting the two sets agree turns
        # "someone added a required variable and forgot CI" into a suite
        # failure naming the variable, rather than a red job on push.
        declared: set[str] = set()
        for fragment in _COMPOSE_FRAGMENTS:
            text = (_REPO_ROOT / fragment).read_text()
            declared.update(_REQUIRED_COMPOSE_VAR_RE.findall(text))
        env_block: dict[str, Any] = _compose_validate_step(jobs).get("env") or {}
        supplied = set(env_block)
        missing = sorted(declared - supplied)
        assert missing == [], (
            f"The compose fragments require {missing} but the CI step supplies "
            f"{sorted(supplied)}. Add a placeholder value — nothing is "
            "started, so the value is irrelevant; its presence is not."
        )

    def test_the_placeholder_is_not_a_plausible_real_secret(
        self, jobs: dict[str, Any]
    ) -> None:
        # A repository that is about to go public should not carry anything
        # secret-shaped in a workflow file, even a fake one: `secret-grep` and
        # `gitleaks` both read for shapes, and a plausible-looking literal
        # costs someone an investigation.
        size_shapes = {
            "FORAGE_CPUS": r"^\d+(\.\d+)?$",
            "FORAGE_MEM_LIMIT": r"^\d+[kKmMgG]?[bB]?$",
        }
        for step in (_compose_validate_step(jobs), _compose_envelope_step(jobs)):
            env_block: dict[str, Any] = step.get("env") or {}
            for name, value in env_block.items():
                if name in size_shapes:
                    assert re.fullmatch(size_shapes[name], str(value)), (
                        f"The compose step's {name} must be a size; got {value!r}"
                    )
                else:
                    assert "placeholder" in str(value).lower(), (
                        f"The compose step's {name} value should say it is a "
                        f"placeholder; got {value!r}"
                    )

    def test_the_placement_reasoning_is_recorded_in_the_job(self, raw: str) -> None:
        prose = _comment_prose(raw)
        assert "compose" in prose and "required" in prose, (
            "The workflow must record why the compose check is a step in an "
            "existing job rather than a job of its own. The next person to "
            "tidy it into a `compose-validate` job would silently make it "
            "advisory."
        )


# ---------------------------------------------------------------------------
# The typecheck job
# ---------------------------------------------------------------------------


class TestTypecheckJob:
    """The gate US-006 adds: pyright strict, against the committed lock."""

    def test_typecheck_job_exists(self, jobs: dict[str, Any]) -> None:
        assert "typecheck" in jobs, "Expected a 'typecheck' job in ci.yml"

    def test_typecheck_runs_on_github_hosted_ubuntu(self, jobs: dict[str, Any]) -> None:
        runs_on = jobs["typecheck"]["runs-on"]
        assert runs_on == "ubuntu-latest", (
            f"typecheck must run on a GitHub-hosted runner; got {runs_on!r}"
        )

    def test_typecheck_has_timeout_minutes(self, jobs: dict[str, Any]) -> None:
        timeout = jobs["typecheck"].get("timeout-minutes")
        assert isinstance(timeout, int) and timeout > 0, (
            f"typecheck needs a timeout-minutes backstop; got {timeout!r}"
        )

    def test_typecheck_runs_pyright(self, jobs: dict[str, Any]) -> None:
        assert "uv run pyright" in _run_text(jobs, "typecheck"), (
            "typecheck must run pyright — the whole point of the job"
        )

    def test_typecheck_does_not_narrow_pyright_scope(
        self, jobs: dict[str, Any]
    ) -> None:
        # `uv run pyright <path>` would check only that path and let the rest
        # of the repo rot. Pyright's own config decides the scope.
        for line in _run_text(jobs, "typecheck").splitlines():
            stripped = line.strip()
            if stripped.startswith("uv run pyright"):
                assert stripped == "uv run pyright", (
                    "pyright must run over the whole project; arguments would "
                    f"narrow it to a subset. Got: {stripped!r}"
                )

    def test_typecheck_syncs_against_the_committed_lock(
        self, jobs: dict[str, Any]
    ) -> None:
        assert "--extra cpu --extra mcp --locked" in _run_text(jobs, "typecheck"), (
            "pyright's answers depend on the exact dependency versions it "
            "sees, so the sync must come from the committed lock"
        )

    def test_typecheck_syncs_the_spike_group(self, jobs: dict[str, Any]) -> None:
        assert "--locked --group spike" in _run_text(jobs, "typecheck"), (
            "uv sync is exact: without the spike group pyright cannot resolve "
            "Playwright for spikes/browser_egress/"
        )

    def test_typecheck_uv_setup_enables_caching(self, jobs: dict[str, Any]) -> None:
        setup = next(
            (
                step
                for step in _steps(jobs, "typecheck")
                if "setup-uv" in str(step.get("uses", ""))
            ),
            None,
        )
        assert setup is not None, "typecheck must install uv via astral-sh/setup-uv"
        with_block: dict[str, Any] = setup.get("with") or {}
        assert with_block.get("enable-cache") is True, (
            "setup-uv must enable caching in every job on the free tier"
        )


# ---------------------------------------------------------------------------
# The test job
# ---------------------------------------------------------------------------

# Flags that would turn "the suite ran" into "some of the suite ran". A green
# `test` job is the evidence every other guard in this repo rests on, so the
# one thing it must never do is quietly check a subset.
_SUITE_NARROWING_FLAGS = frozenset(
    {
        "-k",
        "-m",
        "-x",
        "--exitfirst",
        "--maxfail",
        "--ignore",
        "--ignore-glob",
        "--deselect",
        "--lf",
        "--last-failed",
        "--sw",
        "--stepwise",
    }
)

_SANITIZER_STEP_RUN = "uv run pytest -q tests/test_sanitizer_revision.py"
_FULL_SUITE_RUN = "uv run pytest -q"
_CORPUS_SUMMARY_RUN = "uv run python -m scripts.corpus.report --markdown"


class TestTestJob:
    """The gate US-002 adds: the whole suite, on GitHub-hosted runners.

    This is the job that makes every other guard in the repo real. Before it
    existed, `test_ci_workflow.py`, `test_pyright_policy.py`,
    `test_dependency_lock.py` and the hermeticity canary all bit only on a
    developer's machine — nothing in CI ran pytest at all.
    """

    def test_test_job_exists(self, jobs: dict[str, Any]) -> None:
        assert "test" in jobs, (
            "Expected a 'test' job in ci.yml — without it the suite, and every "
            "guard inside it, is enforced only at review"
        )

    def test_test_job_runs_on_github_hosted_ubuntu(self, jobs: dict[str, Any]) -> None:
        runs_on = jobs["test"]["runs-on"]
        assert runs_on == "ubuntu-latest", (
            "The suite is hermetic and CPU-only; it must not depend on Poppy's "
            f"self-hosted runner. Got {runs_on!r}"
        )

    def test_test_job_has_timeout_minutes(self, jobs: dict[str, Any]) -> None:
        timeout = jobs["test"].get("timeout-minutes")
        assert isinstance(timeout, int) and timeout > 0, (
            f"test needs a timeout-minutes backstop; got {timeout!r}"
        )

    def test_test_job_runs_the_whole_suite(self, jobs: dict[str, Any]) -> None:
        assert _FULL_SUITE_RUN in _run_lines(jobs, "test"), (
            f"test must run {_FULL_SUITE_RUN!r} as a bare command. A path "
            "argument would silently reduce the gate to whatever subset the "
            "author last cared about."
        )

    def test_test_job_applies_no_selection_filters(self, jobs: dict[str, Any]) -> None:
        for line in _run_lines(jobs, "test"):
            if not line.startswith("uv run pytest"):
                continue
            flags = {token.split("=", 1)[0] for token in line.split()}
            offenders = sorted(flags & _SUITE_NARROWING_FLAGS)
            assert offenders == [], (
                f"pytest invocation {line!r} carries selection/short-circuit "
                f"flags {offenders}. A filtered run reports green for tests it "
                "never executed."
            )

    def test_sanitizer_revision_step_exists_and_is_named(
        self, jobs: dict[str, Any]
    ) -> None:
        step = next(
            (
                candidate
                for candidate in _steps(jobs, "test")
                if str(candidate.get("run", "")).strip() == _SANITIZER_STEP_RUN
            ),
            None,
        )
        assert step is not None, (
            f"Expected a step running {_SANITIZER_STEP_RUN!r} (mirrors Poppy's "
            "ci.yml). The full suite covers it too; the point of the separate "
            "step is a distinct red line for the file-recall cache contract."
        )
        name = str(step.get("name", ""))
        assert "sanitizer revision" in name.lower(), (
            "The sanitizer-revision step must be *named* — an unnamed step "
            f"renders as its shell command and defeats the purpose. Got {name!r}"
        )

    def test_sanitizer_revision_step_runs_before_the_full_suite(
        self, jobs: dict[str, Any]
    ) -> None:
        runs = [str(step.get("run", "")).strip() for step in _steps(jobs, "test")]
        assert _SANITIZER_STEP_RUN in runs and _FULL_SUITE_RUN in runs
        assert runs.index(_SANITIZER_STEP_RUN) < runs.index(_FULL_SUITE_RUN), (
            "The targeted sanitizer-revision step must run before the full "
            "suite; after it, an unrelated failure anywhere in 607 tests would "
            "stop the contract guard from reporting at all"
        )

    def test_corpus_summary_step_follows_the_full_suite_and_always_runs(
        self, jobs: dict[str, Any]
    ) -> None:
        steps = _steps(jobs, "test")
        runs = [str(step.get("run", "")).strip() for step in steps]
        index = next(
            (i for i, run in enumerate(runs) if _CORPUS_SUMMARY_RUN in run), None
        )
        assert index is not None, (
            f"Expected a test-job step running {_CORPUS_SUMMARY_RUN!r} that appends "
            "to GITHUB_STEP_SUMMARY"
        )
        assert "${GITHUB_STEP_SUMMARY}" in runs[index]
        assert index > runs.index(_FULL_SUITE_RUN), (
            "The corpus table must be published after the step named `pytest`"
        )
        assert str(steps[index].get("if", "")).strip() == "always()", (
            "The corpus step must carry `if: always()` so a drift failure still "
            "publishes the table"
        )

    def test_test_job_syncs_against_the_committed_lock(
        self, jobs: dict[str, Any]
    ) -> None:
        assert "--extra cpu --extra mcp --locked" in _run_text(jobs, "test"), (
            "The suite must run against the versions the lock pins, or a green "
            "run says nothing about what a consumer installs"
        )

    def test_test_job_syncs_the_spike_group(self, jobs: dict[str, Any]) -> None:
        assert "--locked --group spike" in _run_text(jobs, "test"), (
            "uv sync is exact: without the spike group the spike's tests lose "
            "Playwright"
        )

    def test_test_job_uv_setup_enables_caching(self, jobs: dict[str, Any]) -> None:
        setup = next(
            (
                step
                for step in _steps(jobs, "test")
                if "setup-uv" in str(step.get("uses", ""))
            ),
            None,
        )
        assert setup is not None, "test must install uv via astral-sh/setup-uv"
        with_block: dict[str, Any] = setup.get("with") or {}
        assert with_block.get("enable-cache") is True, (
            "setup-uv must enable caching in every job on the free tier"
        )


# ---------------------------------------------------------------------------
# The image build and the secret-grep gate
# ---------------------------------------------------------------------------

_BUILD_ACTION = "docker/build-push-action"
_UPLOAD_ACTION = "actions/upload-artifact"
_DOWNLOAD_ACTION = "actions/download-artifact"

# The pattern set `secret-grep` applies to the built image's layer history.
# `HF_TOKEN` is the variable name the deleted build-arg path used; the second
# is the shape of a Hugging Face token itself, so a differently-named carrier
# is caught too. tests/test_dockerfile.py applies those two to the source.
# `FORAGE_BRAVE_API_KEY` is the paid search provider's credential (ruling 20d):
# the name only — no bare `BRAVE_API_KEY`, no key-shape regex.
# `FORAGE_CACHE_HMAC_KEY` is also name-only: no fixed token format.
# Both copies in the workflow (secret-grep's heredoc and publish's config grep)
# iterate this.
_REQUIRED_GREP_PATTERNS = (
    "HF_TOKEN",
    "hf_[A-Za-z0-9]{20,}",
    "FORAGE_BRAVE_API_KEY",
    "FORAGE_CACHE_HMAC_KEY",
)


class TestBuildAmd64Job:
    """US-003's build: one amd64 image, loaded, saved, and never pushed."""

    def test_build_job_exists(self, jobs: dict[str, Any]) -> None:
        assert "build-amd64" in jobs, "Expected a 'build-amd64' job in ci.yml"

    def test_build_job_runs_on_github_hosted_ubuntu(self, jobs: dict[str, Any]) -> None:
        runs_on = jobs["build-amd64"]["runs-on"]
        assert runs_on == "ubuntu-latest", (
            f"build-amd64 must run on a GitHub-hosted runner; got {runs_on!r}"
        )

    def test_build_job_has_timeout_minutes(self, jobs: dict[str, Any]) -> None:
        timeout = jobs["build-amd64"].get("timeout-minutes")
        assert isinstance(timeout, int) and timeout > 0, (
            f"build-amd64 needs a timeout-minutes backstop; got {timeout!r}"
        )

    def test_build_targets_linux_amd64(self, jobs: dict[str, Any]) -> None:
        with_block: dict[str, Any] = (
            _step_using(jobs, "build-amd64", _BUILD_ACTION).get("with") or {}
        )
        assert with_block.get("platforms") == "linux/amd64", (
            "The build must name linux/amd64 explicitly. It is the platform the "
            "smoke job runs and the platform Poppy deploys; inheriting the "
            f"runner's would make that implicit. Got {with_block.get('platforms')!r}"
        )

    def test_build_loads_the_image_into_the_daemon(self, jobs: dict[str, Any]) -> None:
        # Written as `outputs: type=docker` since US-004 rather than as
        # `load: true`: the two are the same exporter, and only the longhand can
        # carry the `rewrite-timestamp` attribute that makes a cold rebuild
        # reproducible. The claim under test is unchanged — the image has to
        # land in this runner's daemon to be saved and handed on.
        with_block: dict[str, Any] = (
            _step_using(jobs, "build-amd64", _BUILD_ACTION).get("with") or {}
        )
        assert "type=docker" in str(with_block.get("outputs", "")), (
            "The build must export to the local daemon (`load: true`, or "
            "`outputs: type=docker` with no `dest`); without it the build "
            f"produces nothing any later job can inspect. with: was {with_block}"
        )

    def test_build_never_pushes(self, jobs: dict[str, Any]) -> None:
        with_block: dict[str, Any] = (
            _step_using(jobs, "build-amd64", _BUILD_ACTION).get("with") or {}
        )
        assert with_block.get("push") is False, (
            "build-amd64 must set `push: false`. Publishing is US-007's job, "
            "behind the full gate chain — a push from here would ship an image "
            "that `secret-grep` and `smoke` have not seen yet."
        )

    def test_build_job_has_no_registry_login(self, jobs: dict[str, Any]) -> None:
        logins = [
            str(step.get("uses"))
            for step in _steps(jobs, "build-amd64")
            if "login-action" in str(step.get("uses", ""))
        ]
        assert logins == [], (
            f"build-amd64 authenticates to a registry ({logins}). It has no "
            "reason to: it neither pulls a private base nor pushes."
        )

    def test_build_job_grants_itself_no_write_permissions(
        self, jobs: dict[str, Any]
    ) -> None:
        perms: dict[str, Any] = jobs["build-amd64"].get("permissions") or {}
        writable = sorted(k for k, v in perms.items() if v == "write")
        assert writable == [], (
            f"build-amd64 raises write permissions on {writable}. Only the "
            "publish job (US-007) may, and only for the publish."
        )

    def test_build_uses_the_actions_cache(self, jobs: dict[str, Any]) -> None:
        with_block: dict[str, Any] = (
            _step_using(jobs, "build-amd64", _BUILD_ACTION).get("with") or {}
        )
        cache_from = str(with_block.get("cache-from", ""))
        cache_to = str(with_block.get("cache-to", ""))
        assert "type=gha" in cache_from and "type=gha" in cache_to, (
            "The build must read and write the GitHub Actions cache — a cold "
            "torch download on every run is not affordable on the free tier. "
            f"Got cache-from={cache_from!r} cache-to={cache_to!r}"
        )

    def test_build_records_the_image_id(self, jobs: dict[str, Any]) -> None:
        run_text = _run_text(jobs, "build-amd64")
        assert "docker image inspect" in run_text, (
            "build-amd64 must read the built image's ID back from the daemon — "
            "that is the value a `docker load` on another runner reproduces, so "
            "it is the only value the downstream equality check can be made of"
        )
        assert "IMAGE_ID_FILE" in run_text, (
            "The recorded image ID must be written to the file the artifact "
            "carries, or nothing downstream can compare against it"
        )

    def test_build_saves_the_image(self, jobs: dict[str, Any]) -> None:
        assert "docker save" in _run_text(jobs, "build-amd64"), (
            "build-amd64 must `docker save` the image: `needs:` gives the next "
            "job ordering, not the image"
        )

    def test_build_uploads_the_image_and_its_id(
        self, jobs: dict[str, Any], workflow: Any
    ) -> None:
        with_block: dict[str, Any] = (
            _step_using(jobs, "build-amd64", _UPLOAD_ACTION).get("with") or {}
        )
        paths = str(with_block.get("path", ""))
        resolved = {
            _resolve_env(workflow, line.strip())
            for line in paths.splitlines()
            if line.strip()
        }
        env_block: dict[str, Any] = workflow.get("env") or {}
        for key in ("IMAGE_TARBALL", "IMAGE_ID_FILE"):
            expected = str(env_block[key])
            assert expected in resolved, (
                f"The uploaded artifact must carry {expected!r} — the image and "
                "the ID that proves which image it is travel together, or the "
                f"assertion downstream has nothing to check. Got {resolved!r}"
            )

    def test_upload_fails_when_there_is_nothing_to_upload(
        self, jobs: dict[str, Any]
    ) -> None:
        with_block: dict[str, Any] = (
            _step_using(jobs, "build-amd64", _UPLOAD_ACTION).get("with") or {}
        )
        assert with_block.get("if-no-files-found") == "error", (
            "upload-artifact defaults to a warning when it finds no files, "
            "which would turn a broken save into a green build job and a "
            "confusing failure two jobs later"
        )

    def test_upload_sets_a_short_retention(self, jobs: dict[str, Any]) -> None:
        with_block: dict[str, Any] = (
            _step_using(jobs, "build-amd64", _UPLOAD_ACTION).get("with") or {}
        )
        retention = with_block.get("retention-days")
        assert isinstance(retention, int) and 0 < retention <= 7, (
            "The image tarball is several hundred MB against a 500 MB "
            "free-tier storage quota and is consumed minutes later in the same "
            f"run. Keep the retention short; got {retention!r}"
        )


class TestSecretGrepJob:
    """US-003's gate: the built image's layer history, mechanically checked."""

    def test_secret_grep_job_exists(self, jobs: dict[str, Any]) -> None:
        assert "secret-grep" in jobs, "Expected a 'secret-grep' job in ci.yml"

    def test_secret_grep_needs_the_build(self, jobs: dict[str, Any]) -> None:
        needs = jobs["secret-grep"].get("needs", [])
        needs_list = [needs] if isinstance(needs, str) else list(needs)
        assert "build-amd64" in needs_list, (
            f"secret-grep must run after build-amd64; got needs={needs_list!r}"
        )

    def test_secret_grep_runs_on_github_hosted_ubuntu(
        self, jobs: dict[str, Any]
    ) -> None:
        runs_on = jobs["secret-grep"]["runs-on"]
        assert runs_on == "ubuntu-latest", (
            f"secret-grep must run on a GitHub-hosted runner; got {runs_on!r}"
        )

    def test_secret_grep_has_timeout_minutes(self, jobs: dict[str, Any]) -> None:
        timeout = jobs["secret-grep"].get("timeout-minutes")
        assert isinstance(timeout, int) and timeout > 0, (
            f"secret-grep needs a timeout-minutes backstop; got {timeout!r}"
        )

    def test_secret_grep_downloads_and_loads_the_image(
        self, jobs: dict[str, Any]
    ) -> None:
        _step_using(jobs, "secret-grep", _DOWNLOAD_ACTION)  # raises if absent
        assert "docker load" in _run_text(jobs, "secret-grep"), (
            "secret-grep must `docker load` the downloaded tarball — it runs on "
            "a fresh runner whose image store is empty"
        )

    def test_secret_grep_never_rebuilds_the_image(self, jobs: dict[str, Any]) -> None:
        builders = [
            str(step.get("uses"))
            for step in _steps(jobs, "secret-grep")
            if _BUILD_ACTION in str(step.get("uses", ""))
        ]
        assert builders == [], (
            f"secret-grep builds its own image ({builders}). Two builds of the "
            "same Dockerfile are not the same image, and the one this job "
            "cleared would not be the one that gets published."
        )
        assert "docker build" not in _run_text(jobs, "secret-grep"), (
            "secret-grep must inspect the artifact build-amd64 produced, never "
            "a rebuild"
        )

    def test_secret_grep_asserts_the_loaded_image_is_the_built_one(
        self, jobs: dict[str, Any]
    ) -> None:
        run_text = _run_text(jobs, "secret-grep")
        assert "IMAGE_ID_FILE" in run_text and "docker image inspect" in run_text, (
            "secret-grep must read the recorded image ID and inspect what it "
            "actually loaded — otherwise 'the same image' is an assumption "
            "about a tag, and a tag is not an identity"
        )

    def test_an_identity_mismatch_fails_the_job(self, jobs: dict[str, Any]) -> None:
        # Deliberately narrower than "the script contains `exit 1` somewhere":
        # the job has another `exit 1` for an empty ID file, so a coarse check
        # stays green while the check that matters is downgraded to a warning.
        # That mutation was run, escaped the coarse form, and is why this test
        # looks inside the conditional instead.
        body = _if_block_body(
            _run_text(jobs, "secret-grep"), "loaded", "recorded", "!="
        )
        assert body is not None, (
            "secret-grep must compare the loaded image ID against the recorded "
            "one in an `if` — without the comparison, the artifact handoff is "
            "trust in a tag name"
        )
        assert "exit 1" in body, (
            "The image-identity mismatch branch must exit non-zero. A mismatch "
            "that only warns is worse than no check at all: the job reports "
            "green having cleared an image that is not the one built, and not "
            "the one US-007 would publish. Branch body was:\n" + body
        )

    def test_secret_grep_reads_the_layer_history(self, jobs: dict[str, Any]) -> None:
        assert "docker history --no-trunc" in _run_text(jobs, "secret-grep"), (
            "The gate is over `docker history --no-trunc`: a build argument is "
            "recorded there verbatim, which is the leak shape that kept this "
            "repository private"
        )

    @pytest.mark.parametrize("pattern", _REQUIRED_GREP_PATTERNS)
    def test_secret_grep_pattern_set_is_defined_in_the_workflow(
        self, jobs: dict[str, Any], pattern: str
    ) -> None:
        patterns = re.search(
            r"done <<'PATTERNS'\n(.*?)\nPATTERNS",
            _run_text(jobs, "secret-grep"),
            re.DOTALL,
        )
        assert patterns is not None
        assert pattern in patterns.group(1).splitlines(), (
            f"The pattern {pattern!r} is missing from secret-grep. The set is "
            "deliberately short and lives in the workflow rather than in a "
            "checked-out script, so weakening it is a visible workflow edit."
        )

    def test_comment_documents_four_patterns_and_the_cache_key(self, raw: str) -> None:
        prose = _comment_prose(raw)
        assert "`forage_cache_hmac_key` is the cache-signing credential" in prose
        assert "name-only" in prose
        assert "the same four patterns" in prose
        assert "three patterns" not in raw

    def test_secret_grep_does_not_check_out_the_repository(
        self, jobs: dict[str, Any]
    ) -> None:
        checkouts = [
            str(step.get("uses"))
            for step in _steps(jobs, "secret-grep")
            if "checkout" in str(step.get("uses", ""))
        ]
        assert checkouts == [], (
            f"secret-grep checks out the repository ({checkouts}). It needs "
            "nothing from it: the image arrives as an artifact and the pattern "
            "set is in the workflow. Keeping the working directory empty is "
            "what stops the gate being weakened by editing a script it runs."
        )

    def test_metadata_scope_caveat_is_documented_in_the_job(self, raw: str) -> None:
        # An explicit AC: a green tick here must not be read as "no secrets in
        # the image". `docker history` sees layer metadata, not file contents.
        assert "does not read file contents" in _comment_prose(raw), (
            "The secret-grep job must carry a comment stating what the gate "
            "does NOT cover — `docker history` reports the instruction that "
            "created each layer, not the bytes inside it. Without that written "
            "down beside the job, a green tick reads as a filesystem scan."
        )


# ---------------------------------------------------------------------------
# The published-image contract smoke
# ---------------------------------------------------------------------------

_SMOKE_MODULE_PATH = _REPO_ROOT / "contract_smoke.py"
_SMOKE_SCRIPT_RUN = "uv run python contract_smoke.py"

# Wire values the smoke job must NOT restate in its own shell. Every one of
# them is imported by contract_smoke.py from pipeline/contract.py or
# retrieval_app.py at run time; a copy in bash would be a second contract, and
# a second contract keeps passing after the first one moves.
_CONTRACT_VALUES_THAT_MUST_NOT_BE_IN_BASH = (
    "promptguard_unavailable",
    "search_sanitization",
    "degraded_reasons",
    "contract_version",
    "sanitizer_revision",
)


class TestSmokeJob:
    """US-005's gate: the candidate image really serves the degraded contract.

    ``build-amd64`` proves an image builds and ``secret-grep`` proves it
    carries no baked token. Neither runs it. This job does — with no Hugging
    Face token, which is the only state an image built from this repository can
    be in until the runtime weights fetch lands — and asserts that what comes
    back is honest degradation rather than a crash or a false ``healthy``.
    """

    def test_smoke_job_exists(self, jobs: dict[str, Any]) -> None:
        assert "smoke" in jobs, (
            "Expected a 'smoke' job in ci.yml — without it, nothing in CI ever "
            "runs the image it builds, and the Epic 1 /health handshake is "
            "guarded only by unit tests against an in-process app"
        )

    def test_smoke_needs_the_build(self, jobs: dict[str, Any]) -> None:
        needs = jobs["smoke"].get("needs", [])
        needs_list = [needs] if isinstance(needs, str) else list(needs)
        assert "build-amd64" in needs_list, (
            f"smoke must run after build-amd64; got needs={needs_list!r}"
        )

    def test_smoke_runs_on_github_hosted_ubuntu(self, jobs: dict[str, Any]) -> None:
        runs_on = jobs["smoke"]["runs-on"]
        assert runs_on == "ubuntu-latest", (
            f"smoke must run on a GitHub-hosted runner; got {runs_on!r}"
        )

    def test_smoke_has_timeout_minutes(self, jobs: dict[str, Any]) -> None:
        timeout = jobs["smoke"].get("timeout-minutes")
        assert isinstance(timeout, int) and timeout > 0, (
            f"smoke needs a timeout-minutes backstop; got {timeout!r}"
        )

    def test_smoke_downloads_and_loads_the_image(self, jobs: dict[str, Any]) -> None:
        _step_using(jobs, "smoke", _DOWNLOAD_ACTION)  # raises if absent
        assert "docker load" in _run_text(jobs, "smoke"), (
            "smoke must `docker load` the downloaded tarball — it runs on a "
            "fresh runner whose image store is empty, so `needs: build-amd64` "
            "alone leaves it with nothing to run"
        )

    def test_smoke_downloads_into_a_subdirectory(
        self, jobs: dict[str, Any], workflow: Any
    ) -> None:
        # Unlike secret-grep, this job checks the repository out. Unpacking a
        # ~375 MB tarball over the working tree would leave the smoke's own
        # source next to build artefacts and make `path:` drift silent.
        with_block: dict[str, Any] = (
            _step_using(jobs, "smoke", _DOWNLOAD_ACTION).get("with") or {}
        )
        path = _resolve_env(workflow, str(with_block.get("path", "")))
        assert path and path != ".", (
            "smoke checks the repository out, so the image artifact must be "
            f"downloaded into its own directory; got path={path!r}"
        )

    def test_smoke_never_rebuilds_the_image(self, jobs: dict[str, Any]) -> None:
        builders = [
            str(step.get("uses"))
            for step in _steps(jobs, "smoke")
            if _BUILD_ACTION in str(step.get("uses", ""))
        ]
        assert builders == [], (
            f"smoke builds its own image ({builders}). Two builds of the same "
            "Dockerfile are not the same image, and the one this job cleared "
            "would not be the one US-007 publishes."
        )
        assert "docker build" not in _run_text(jobs, "smoke")

    def test_smoke_asserts_the_loaded_image_is_the_built_one(
        self, jobs: dict[str, Any]
    ) -> None:
        run_text = _run_text(jobs, "smoke")
        assert "IMAGE_ID_FILE" in run_text and "docker image inspect" in run_text, (
            "smoke must read the recorded image ID and inspect what it actually "
            "loaded — otherwise 'the image we built' is an assumption about a "
            "tag, and a tag is not an identity"
        )

    def test_an_identity_mismatch_fails_the_job(self, jobs: dict[str, Any]) -> None:
        # Narrow on purpose, for the reason recorded on secret-grep's twin:
        # the job has another `exit 1` (the empty-ID guard), so a check for
        # `exit 1` anywhere in the script stays green while the assertion the
        # whole handoff rests on is downgraded to a warning.
        body = _if_block_body(_run_text(jobs, "smoke"), "loaded", "recorded", "!=")
        assert body is not None, (
            "smoke must compare the loaded image ID against the recorded one "
            "in an `if` — without it the handoff is trust in a tag name"
        )
        assert "exit 1" in body, (
            "The image-identity mismatch branch must exit non-zero. A mismatch "
            "that only warns reports a green contract for an image nobody "
            "built. Branch body was:\n" + body
        )

    def test_smoke_runs_the_image_detached_on_the_service_port(
        self, jobs: dict[str, Any]
    ) -> None:
        run_lines = _run_lines(jobs, "smoke")
        run_command = next(
            (line for line in run_lines if line.startswith("docker run")), None
        )
        assert run_command is not None, "smoke must `docker run` the loaded image"
        assert " -d " in f" {run_command} ", (
            f"smoke must run the container detached; got {run_command!r}"
        )
        assert "-p 8020:8020" in run_command, (
            "The container must publish 8020 — the port the Dockerfile EXPOSEs "
            f"and the one the contract script probes. Got {run_command!r}"
        )

    def test_smoke_passes_no_environment_to_the_container(
        self, jobs: dict[str, Any]
    ) -> None:
        run_lines = _run_lines(jobs, "smoke")
        run_command = next(
            (line for line in run_lines if line.startswith("docker run")), None
        )
        assert run_command is not None
        tokens = run_command.split()
        offenders = [
            token
            for token in tokens
            if token in {"-e", "--env"} or token.startswith("--env")
        ]
        assert offenders == [], (
            f"smoke passes environment into the container ({offenders}). The "
            "whole point is the no-token state every image built here is in: a "
            "token, or a flag that fakes readiness, would test a configuration "
            "this repository cannot produce."
        )

    def test_smoke_runs_the_committed_contract_script(
        self, jobs: dict[str, Any]
    ) -> None:
        assert _SMOKE_MODULE_PATH.exists(), (
            "contract_smoke.py must be committed — the smoke job's assertions "
            "live there so they can share the golden schema's field source"
        )
        assert _SMOKE_SCRIPT_RUN in _run_text(jobs, "smoke"), (
            f"smoke must invoke {_SMOKE_SCRIPT_RUN!r}; anything else is a "
            "second implementation of the contract"
        )

    @pytest.mark.parametrize("wire_value", _CONTRACT_VALUES_THAT_MUST_NOT_BE_IN_BASH)
    def test_smoke_does_not_enumerate_the_contract_in_bash(
        self, jobs: dict[str, Any], wire_value: str
    ) -> None:
        assert wire_value not in _run_text(jobs, "smoke"), (
            f"The smoke job's shell mentions {wire_value!r}. Field expectations "
            "must come from contract_smoke.py, which imports them from "
            "pipeline/contract.py and validates against the same HealthResponse "
            "model tests/test_contract_schema.py pins. A copy here is a second "
            "contract that can drift from the first — an AC of US-005."
        )

    def test_smoke_reads_the_contract_out_of_the_candidate_image(
        self, jobs: dict[str, Any]
    ) -> None:
        """US-004: the in-image contract is checked, and against *this* image.

        Without the flag the script runs its endpoint checks and skips the
        image entirely — a green smoke that says nothing about the contract the
        image ships. The reference has to be `IMAGE_REF`, the tag this job
        loaded and started, so the document and the service being compared come
        from one artifact.
        """
        run_text = _run_text(jobs, "smoke")
        assert "--image" in run_text and "IMAGE_REF" in run_text, (
            'The smoke must pass `--image "${IMAGE_REF}"` to contract_smoke.py '
            "— `--image` is opt-in, and without it the in-image contract, its "
            f"anchor and its version go unchecked. Script was:\n{run_text}"
        )

    def test_the_in_image_contract_path_is_not_restated_in_bash(
        self, jobs: dict[str, Any]
    ) -> None:
        # Same rule as the `/health` vocabulary above: the path lives in
        # contract_smoke.py, which tests/test_contract_smoke.py ties to the
        # Dockerfile's COPY destination. A copy here would be a second source
        # for one path, free to keep passing after the first one moves.
        assert "/app/contract" not in _run_text(jobs, "smoke")

    def test_smoke_budget_matches_the_scripts_default(self, workflow: Any) -> None:
        env_block: dict[str, Any] = workflow.get("env") or {}
        budget = float(str(env_block.get("SMOKE_TIMEOUT_SECONDS", "0")))
        assert budget == contract_smoke.DEFAULT_TIMEOUT_SECONDS, (
            f"ci.yml budgets {budget:g}s for /health but contract_smoke.py "
            f"defaults to {contract_smoke.DEFAULT_TIMEOUT_SECONDS:g}s. One "
            "number, two places: keep them tied, and keep it at 120 — 30 s "
            "spans a cold torch import too tightly (round-2 finding)."
        )

    def test_smoke_passes_the_budget_to_the_script(self, jobs: dict[str, Any]) -> None:
        run_text = _run_text(jobs, "smoke")
        assert (
            "--timeout-seconds" in run_text and "SMOKE_TIMEOUT_SECONDS" in run_text
        ), (
            "The smoke must hand the workflow's budget to the script, or the "
            "number in ci.yml is decoration and the real budget is whatever the "
            "script defaults to"
        )

    def test_smoke_dumps_the_container_log_on_failure(
        self, jobs: dict[str, Any]
    ) -> None:
        dumps = [
            step
            for step in _steps(jobs, "smoke")
            if "docker logs" in str(step.get("run", ""))
        ]
        assert dumps, (
            "smoke must dump `docker logs` when it fails — an AC. Without it a "
            "red smoke says only that the contract was violated, with no way to "
            "tell a crashed import from a wrong field, and the container is "
            "gone by the time anyone looks."
        )
        conditions = [str(step.get("if", "")).replace(" ", "") for step in dumps]
        assert any("failure()" in condition for condition in conditions), (
            f"The log dump must be conditioned on failure(); got {conditions!r}. "
            "A dump that only runs on success is the one case nobody needs."
        )

    def test_smoke_removes_the_container_afterwards(self, jobs: dict[str, Any]) -> None:
        cleanups = [
            step
            for step in _steps(jobs, "smoke")
            if "docker rm" in str(step.get("run", ""))
        ]
        assert cleanups, "smoke must remove the container it started"
        conditions = [str(step.get("if", "")).replace(" ", "") for step in cleanups]
        assert any("always()" in condition for condition in conditions), (
            f"Cleanup must run on always(); got {conditions!r} — a cleanup that "
            "is skipped on failure is skipped exactly when it matters"
        )

    def test_smoke_uploads_no_artifacts_of_its_own(self, jobs: dict[str, Any]) -> None:
        # Deliberate, and a cost decision as much as a shape one: one run of
        # this workflow already parks ~375 MiB of image tarball against a
        # 500 MB free-tier storage quota. The smoke consumes that artifact and
        # adds nothing to it.
        uploads = [
            str(step.get("uses"))
            for step in _steps(jobs, "smoke")
            if _UPLOAD_ACTION in str(step.get("uses", ""))
        ]
        assert uploads == [], (
            f"smoke uploads artifacts ({uploads}). It has nothing to hand on: "
            "its output is a pass/fail and a job log."
        )

    def test_smoke_grants_itself_no_write_permissions(
        self, jobs: dict[str, Any]
    ) -> None:
        perms: dict[str, Any] = jobs["smoke"].get("permissions") or {}
        writable = sorted(k for k, v in perms.items() if v == "write")
        assert writable == [], (
            f"smoke raises write permissions on {writable}. It runs a container "
            "and reads two endpoints; only the publish job (US-007) may write."
        )

    @pytest.mark.parametrize("lane", ["typecheck", "test", "smoke"])
    def test_every_lane_that_runs_pyright_pytest_or_the_export_carries_the_mcp_extra(
        self, jobs: dict[str, Any], lane: str
    ) -> None:
        """`mcp` is optional, so a lane without it cannot import the SDK.

        `lint` (ruff only) and `searxng-smoke` (the SearXNG driver) run none of
        pyright, pytest, `contract_smoke.py` or `scripts.export_contract`, so
        they keep the plain sync.
        """
        assert "--extra cpu --extra mcp --locked" in _run_text(jobs, lane)

    def test_dependency_audit_exports_the_mcp_extra(self) -> None:
        audit = (_REPO_ROOT / ".github/workflows/dependency-audit.yml").read_text()
        assert "--extra dev --extra mcp --extra" in audit

    def test_smoke_syncs_against_the_committed_lock(self, jobs: dict[str, Any]) -> None:
        assert "--extra cpu --extra mcp --locked" in _run_text(jobs, "smoke"), (
            "The smoke's expectations are Python objects imported from this "
            "tree, so they must resolve against the versions the lock pins"
        )

    def test_smoke_uv_setup_enables_caching(self, jobs: dict[str, Any]) -> None:
        setup = next(
            (
                step
                for step in _steps(jobs, "smoke")
                if "setup-uv" in str(step.get("uses", ""))
            ),
            None,
        )
        assert setup is not None, "smoke must install uv via astral-sh/setup-uv"
        with_block: dict[str, Any] = setup.get("with") or {}
        assert with_block.get("enable-cache") is True, (
            "setup-uv must enable caching in every job on the free tier"
        )


class TestSmokeFailoverRuns:
    """US-006: runs 2 and 3 prove both failover policies without a GPU."""

    @staticmethod
    def _step(jobs: dict[str, Any], marker: str) -> str:
        for step in _steps(jobs, "smoke"):
            if marker in str(step.get("name", "")):
                return str(step.get("run", ""))
        raise AssertionError(f"no smoke step named like {marker!r}")

    def test_run_2_asserts_the_requested_device_a_null_device_and_the_token(
        self, jobs: dict[str, Any]
    ) -> None:
        run = self._step(jobs, "Failover run 2")
        assert "-e FORAGE_DEVICE=cuda" in run
        assert "FORAGE_DEVICE_FALLBACK" not in run, "run 2 uses the default policy"
        assert "--expect-requested-device cuda" in run
        assert "--expect-device null" in run
        assert "promptguard_device_probe result=unavailable" in run
        assert "--timeout-seconds" in run and "SMOKE_TIMEOUT_SECONDS" in run

    def test_run_2_does_not_collide_with_run_1(self, jobs: dict[str, Any]) -> None:
        run = self._step(jobs, "Failover run 2")
        assert "-p 8021:8020" in run
        assert '--name "${SMOKE_CONTAINER}-cuda-cpu"' in run

    def test_the_default_run_expects_the_shipped_transport(
        self, jobs: dict[str, Any]
    ) -> None:
        run = self._step(jobs, "Assert the degraded /health contract")
        assert "--expect-transport impersonate" in run
        assert "FORAGE_FETCH_TRANSPORT" not in run

    def test_the_transport_run_boots_the_httpx_opt_out_on_its_own_port(
        self, jobs: dict[str, Any]
    ) -> None:
        run = self._step(jobs, "Transport run")
        assert "-e FORAGE_FETCH_TRANSPORT=httpx" in run
        assert "--expect-transport httpx" in run
        assert "-p 8022:8020" in run
        assert '--name "${SMOKE_CONTAINER}-httpx"' in run
        assert "--timeout-seconds" in run and "SMOKE_TIMEOUT_SECONDS" in run

    def test_the_token_run_enforces_a_generated_token(
        self, jobs: dict[str, Any]
    ) -> None:
        run = self._step(jobs, "Token run")
        assert 'FORAGE_API_TOKEN="$(head -c 32 /dev/urandom | base64)"' in run
        assert "export FORAGE_API_TOKEN" in run
        assert "--expect-auth" in run
        assert "-p 8023:8020" in run
        assert '--name "${SMOKE_CONTAINER}-token"' in run
        assert "--timeout-seconds" in run and "SMOKE_TIMEOUT_SECONDS" in run

    def test_the_token_is_never_on_an_argv_or_printed(
        self, jobs: dict[str, Any]
    ) -> None:
        run = self._step(jobs, "Token run")
        assert '-e FORAGE_API_TOKEN "${IMAGE_REF}"' in run
        assert "${FORAGE_API_TOKEN" not in run, "an expansion lands on argv"
        assert "$FORAGE_API_TOKEN" not in run
        for printer in ("echo", "printf", "set -x", "xtrace", "printenv"):
            assert printer not in run, printer

    def test_the_default_run_proves_mcp_closed_and_only_the_default_run(
        self, jobs: dict[str, Any]
    ) -> None:
        run = self._step(jobs, "Assert the degraded /health contract")
        assert "--expect-mcp-closed" in run
        for step in _steps(jobs, "smoke"):
            if "Assert the degraded /health contract" in str(step.get("name", "")):
                continue
            assert "--expect-mcp-closed" not in str(step.get("run", ""))

    def test_the_mcp_run_serves_the_anchored_tools_behind_a_bare_name_token(
        self, jobs: dict[str, Any]
    ) -> None:
        run = self._step(jobs, "MCP run")
        assert 'FORAGE_API_TOKEN="$(head -c 32 /dev/urandom | base64)"' in run
        assert "export FORAGE_API_TOKEN" in run
        assert "-e FORAGE_MCP_ENABLED=1" in run
        assert '-e FORAGE_API_TOKEN "${IMAGE_REF}"' in run
        assert "--expect-mcp" in run and "--expect-mcp-closed" not in run
        assert "-p 8024:8020" in run
        assert '--name "${SMOKE_CONTAINER}-mcp"' in run
        assert '--base-url "http://127.0.0.1:8024"' in run
        assert "${FORAGE_API_TOKEN" not in run and "$FORAGE_API_TOKEN" not in run
        assert "--token" not in run
        for printer in ("echo", "printf", "set -x", "xtrace", "printenv"):
            assert printer not in run, printer

    def test_the_relay_is_exec_d_in_the_mcp_container_and_its_output_checked(
        self, jobs: dict[str, Any]
    ) -> None:
        run = self._step(jobs, "MCP relay")
        assert (
            'docker exec -i "${SMOKE_CONTAINER}-mcp" \\\n'
            "  python -m mcp_relay --url http://127.0.0.1:8020/mcp"
        ) in run
        assert '"method":"initialize"' in run and '"method":"tools/list"' in run
        assert '--expect-relay-output "${relay_out}"' in run
        assert "FORAGE_API_TOKEN" not in run, "the container's own token is inherited"

    def test_the_mcp_container_is_in_the_dump_and_cleanup_loops(
        self, jobs: dict[str, Any]
    ) -> None:
        for marker in ("docker logs", "docker rm"):
            text = "\n".join(
                str(step.get("run", ""))
                for step in _steps(jobs, "smoke")
                if marker in str(step.get("run", ""))
                and ("failure()" in str(step.get("if", "")) or marker == "docker rm")
            )
            assert '"${SMOKE_CONTAINER}-mcp"' in text, marker

    def test_smoke_arm64_stays_out_of_the_mcp_checks(
        self, jobs: dict[str, Any]
    ) -> None:
        assert "--expect-mcp" not in _run_text(jobs, "smoke-arm64")

    def test_run_3_requires_a_nonzero_exit_within_the_budget(
        self, jobs: dict[str, Any]
    ) -> None:
        run = self._step(jobs, "Failover run 3")
        assert "-e FORAGE_DEVICE=cuda" in run
        assert "-e FORAGE_DEVICE_FALLBACK=refuse" in run
        assert 'timeout "${SMOKE_TIMEOUT_SECONDS}" docker wait' in run
        assert '"${code}" = "0"' in run, "a zero exit must fail the step"

    def test_run_3_greps_the_fixed_error_message(self, jobs: dict[str, Any]) -> None:
        run = self._step(jobs, "Failover run 3")
        assert (
            "DeviceConfigurationError: FORAGE_DEVICE=cuda with "
            "FORAGE_DEVICE_FALLBACK=refuse requires a usable GPU" in run
        )

    def test_the_grepped_message_is_the_one_the_service_raises(self) -> None:
        source = (_REPO_ROOT / "retrieval_app.py").read_text(encoding="utf-8")
        assert '"FORAGE_DEVICE=cuda with FORAGE_DEVICE_FALLBACK=refuse "' in source
        assert '"requires a usable GPU"' in source

    def test_every_smoke_container_is_dumped_and_removed(
        self, jobs: dict[str, Any]
    ) -> None:
        for marker in ("docker logs", "docker rm"):
            text = "\n".join(
                str(step.get("run", ""))
                for step in _steps(jobs, "smoke")
                if marker in str(step.get("run", ""))
                and ("failure()" in str(step.get("if", "")) or marker == "docker rm")
            )
            assert "-cuda-cpu" in text and "-cuda-refuse" in text, marker
            assert "-httpx" in text and "-token" in text, marker


# ---------------------------------------------------------------------------
# The real-curl transport smoke, on both architectures
# ---------------------------------------------------------------------------

_TRANSPORT_STEP = "Real-curl transport smoke"
_TRANSPORT_JOBS = ("smoke", "smoke-arm64")
_TRANSPORT_COMMAND = (
    "docker run --rm --network none --memory 1g -e PYTHONPATH=/app "
    '-v "${PWD}/transport_smoke.py:/smoke/transport_smoke.py:ro" '
    '-v "${tls_dir}:/smoke/tls:ro" '
    '--entrypoint /app/.venv/bin/python "${IMAGE_REF}" /smoke/transport_smoke.py'
)


def _transport_step(jobs: dict[str, Any], job: str) -> dict[str, Any]:
    (step,) = [s for s in _steps(jobs, job) if s.get("name") == _TRANSPORT_STEP]
    return step


class TestTransportSmokeStep:
    @pytest.mark.parametrize("job", _TRANSPORT_JOBS)
    def test_the_command_is_pinned(self, jobs: dict[str, Any], job: str) -> None:
        run = str(_transport_step(jobs, job)["run"])
        joined = " ".join(run.replace("\\\n", " ").split())
        assert joined.endswith(_TRANSPORT_COMMAND)
        assert "set -euo pipefail" in run
        assert "openssl req -x509" in run

    @pytest.mark.parametrize("job", _TRANSPORT_JOBS)
    def test_the_step_blocks_and_is_bounded(
        self, jobs: dict[str, Any], job: str
    ) -> None:
        step = _transport_step(jobs, job)
        assert "continue-on-error" not in step
        assert "continue-on-error" not in jobs[job]
        assert "if" not in step
        assert step["timeout-minutes"] == 10

    def test_both_architectures_run_the_same_step(self, jobs: dict[str, Any]) -> None:
        assert _transport_step(jobs, "smoke") == _transport_step(jobs, "smoke-arm64")

    def test_arm64_runs_natively_without_qemu(self, jobs: dict[str, Any]) -> None:
        job = jobs["smoke-arm64"]
        assert job["runs-on"] == "ubuntu-24.04-arm"
        assert job["timeout-minutes"] == 90
        build: dict[str, Any] = (
            _step_using(jobs, "smoke-arm64", _BUILD_ACTION).get("with") or {}
        )
        assert build["platforms"] == "linux/arm64"
        assert build["push"] is False
        assert not any(
            _QEMU_ACTION in str(s.get("uses", "")) for s in _steps(jobs, "smoke-arm64")
        )

    def test_publish_waits_for_arm64(self, jobs: dict[str, Any]) -> None:
        assert "smoke-arm64" in jobs["publish"]["needs"]


# ---------------------------------------------------------------------------
# The publish lane
# ---------------------------------------------------------------------------

_METADATA_ACTION = "docker/metadata-action"
_LOGIN_ACTION = "docker/login-action"
_QEMU_ACTION = "docker/setup-qemu-action"

# Every gate `publish` must wait on. Spelled out rather than derived from the
# job list: the point of the assertion is that adding a gate and
# forgetting to hang the publish off it is a test failure, and a derived list
# would quietly absorb exactly that mistake.
_PUBLISH_GATES = [
    "lint",
    "typecheck",
    "test",
    "build-amd64",
    "secret-grep",
    "smoke",
    "smoke-arm64",
    "egress-conformance",
]

# The files that speak about the gate set, the phrases that mark a line as
# speaking about it, and the shape of a count written next to it. See
# `test_text_naming_the_gate_set_states_no_gate_count`.
_GATE_TEXT_FILES = [
    ".github/workflows/ci.yml",
    ".github/pull_request_template.md",
    "kit_tools/docs/CI_CD.md",
    "tests/test_ci_workflow.py",
    "tests/test_governance_docs.py",
]
_GATE_SET_MARKERS = (
    "egress-conformance",
    "_PUBLISH_GATES",
    "required on `main`",
    "required on ``main``",
    "hangs off",
    "every gate",
)
_GATE_COUNT = re.compile(
    r"\b(?:two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"seventh|eighth|ninth|\d+)\s+(?:[\w-]+\s+){0,2}(?:gates?|checks?|contexts?)\b",
    re.IGNORECASE,
)

# The refs the tag policy is evaluated against below. The last two are the ones
# that matter: a companion-image tag must not reach the service lane, and a
# pre-release must not move `latest`.
_MAIN_REF = "refs/heads/main"
_RELEASE_REF = "refs/tags/v1.0.0"
_PRERELEASE_REF = "refs/tags/v0.9.0-rc"
_SEARXNG_REF = "refs/tags/searxng-v0.1.0"
_PR_REF = "refs/pull/3/merge"


def _job_block(raw_text: str, job_name: str) -> str:
    """The raw lines of one job, comments included, up to the next job key."""
    lines = raw_text.splitlines()
    starts = [index for index, line in enumerate(lines) if line == f"  {job_name}:"]
    assert len(starts) == 1, f"Expected exactly one `{job_name}:` job key"
    start = starts[0]
    for index in range(start + 1, len(lines)):
        line = lines[index]
        if (
            line.startswith("  ")
            and not line.startswith("   ")
            and line.rstrip().endswith(":")
        ):
            return "\n".join(lines[start:index])
    return "\n".join(lines[start:])


def _publish_tag_rules(jobs: dict[str, Any]) -> list[str]:
    """Each non-empty line of the metadata-action `tags:` policy."""
    with_block: dict[str, Any] = (
        _step_using(jobs, "publish", _METADATA_ACTION).get("with") or {}
    )
    return [
        line.strip()
        for line in str(with_block.get("tags", "")).splitlines()
        if line.strip()
    ]


def _rule_named(rules: list[str], marker: str) -> str:
    matches = [rule for rule in rules if marker in rule]
    assert len(matches) == 1, (
        f"Expected exactly one tag rule containing {marker!r}; got {matches}"
    )
    return matches[0]


def _enabled_tag_rules(
    jobs: dict[str, Any], ref: str, event_name: str = "push"
) -> list[str]:
    """The tag rules whose `enable=` condition holds for a given ref.

    A rule with no `enable=` is unconditional and always listed. An `enable=`
    the evaluator cannot parse raises rather than being treated as false — see
    :class:`ExpressionError`.
    """
    enabled: list[str] = []
    for rule in _publish_tag_rules(jobs):
        match = re.search(r"enable=(.*)$", rule)
        if match is None or _evaluate(match.group(1), ref, event_name):
            enabled.append(rule)
    return enabled


class TestPublishJob:
    """US-007's publish: gated by everything, and stingy about what it moves."""

    def test_publish_job_exists(self, jobs: dict[str, Any]) -> None:
        assert "publish" in jobs, (
            "Expected a `publish` job — the whole reason this workflow is one "
            "file is so it can `needs:` every gate in it"
        )

    def test_publish_needs_every_gate(self, jobs: dict[str, Any]) -> None:
        needs: Any = jobs["publish"].get("needs", [])
        needs_list = [needs] if isinstance(needs, str) else list(needs)
        assert sorted(needs_list) == sorted(_PUBLISH_GATES), (
            f"publish needs {sorted(needs_list)}, expected "
            f"{sorted(_PUBLISH_GATES)}. A missing edge is a lane that ships an "
            "image over a gate nobody waited for."
        )

    @pytest.mark.parametrize("relative", _GATE_TEXT_FILES)
    def test_text_naming_the_gate_set_states_no_gate_count(self, relative: str) -> None:
        # `forage-egress-proxy` US-007: every number word written next to the
        # gate set has gone stale the next time a gate was added ("six
        # contexts" survived the seventh). Text that names the gate set says
        # which gates, never how many. Scoped to the lines that speak about
        # the set — the older stale wording elsewhere is a later spec's fix.
        lines = (_REPO_ROOT / relative).read_text().splitlines()
        scoped = [
            (number, line)
            for number, line in enumerate(lines, start=1)
            if any(marker in line for marker in _GATE_SET_MARKERS)
        ]
        assert scoped, f"{relative} no longer mentions the gate set at all"
        counted = [
            f"{relative}:{number}: {line.strip()}"
            for number, line in scoped
            if _GATE_COUNT.search(line)
        ]
        assert not counted, (
            "Text naming the publish gate set must not state a gate count:\n"
            + "\n".join(counted)
        )

    def test_publish_runs_on_github_hosted_ubuntu(self, jobs: dict[str, Any]) -> None:
        assert jobs["publish"]["runs-on"] == "ubuntu-latest"

    def test_publish_has_timeout_minutes(self, jobs: dict[str, Any]) -> None:
        assert isinstance(jobs["publish"].get("timeout-minutes"), int), (
            "publish must carry a timeout — the emulated arm64 leg is the one "
            "job in this file that could plausibly hang for an hour"
        )

    @pytest.mark.parametrize(
        ("ref", "event_name", "expected"),
        [
            (_MAIN_REF, "push", True),
            (_RELEASE_REF, "push", True),
            (_PRERELEASE_REF, "push", True),
            # The cross-fire guard the spec's edge-case list asks for: a
            # companion-image tag runs the gates but must never reach the
            # service publish lane.
            (_SEARXNG_REF, "push", False),
            # A pull request head is not a release candidate, and a fork PR
            # must not reach the registry at all.
            (_PR_REF, "pull_request", False),
            (_MAIN_REF, "pull_request", False),
        ],
    )
    def test_which_refs_reach_the_publish_lane(
        self, jobs: dict[str, Any], ref: str, event_name: str, expected: bool
    ) -> None:
        # Evaluated, not substring-matched. US-003's escaped mutation taught
        # this repo that checking a script's vocabulary is not checking its
        # control flow; the same is true of a job condition. This runs the
        # workflow's own expression against a ref and asserts the answer.
        condition = str(jobs["publish"]["if"])
        assert _evaluate(condition, ref, event_name) is expected, (
            f"publish `if:` evaluates to {not expected} for ref {ref!r} on a "
            f"{event_name} event. Condition was:\n{condition}"
        )

    def test_publish_permissions_are_exactly_the_two_writes_it_needs(
        self, jobs: dict[str, Any]
    ) -> None:
        perms: dict[str, Any] = jobs["publish"].get("permissions") or {}
        assert perms == {"contents": "write", "packages": "write"}, (
            f"publish permissions are {perms}. `packages: write` pushes the "
            "image and `contents: write` creates the Release (which 403s under "
            "the top-level read-only default). Nothing else, and job-scoped so "
            "no other job inherits either."
        )

    def test_publish_targets_the_ghcr_service_repository(
        self, jobs: dict[str, Any], workflow: Any
    ) -> None:
        with_block: dict[str, Any] = (
            _step_using(jobs, "publish", _METADATA_ACTION).get("with") or {}
        )
        images = _resolve_env(workflow, str(with_block.get("images", "")))
        assert images == "ghcr.io/washingbearlabs/forage", (
            f"publish targets {images!r}. GHCR rejects an upper-case path "
            "component, so the name is spelled out lower-case rather than "
            "derived from `github.repository_owner` (`WashingBearLabs`)."
        )
        assert images == images.lower()

    def test_publish_actually_pushes(self, jobs: dict[str, Any]) -> None:
        # `outputs: type=image,push=true` since US-004 — the longhand of
        # `push: true`, which is the only form that can also carry
        # `rewrite-timestamp`. Same claim: this is the one job in the workflow
        # that reaches the registry, and it must actually do so.
        with_block: dict[str, Any] = (
            _step_using(jobs, "publish", _BUILD_ACTION).get("with") or {}
        )
        outputs = str(with_block.get("outputs", ""))
        assert with_block.get("push") is True or "push=true" in outputs, (
            "publish must push — it is the only job in this workflow permitted "
            f"to, and the only one that should. with: was {with_block}"
        )

    def test_publish_builds_the_declared_platform_list(
        self, jobs: dict[str, Any], workflow: Any
    ) -> None:
        with_block: dict[str, Any] = (
            _step_using(jobs, "publish", _BUILD_ACTION).get("with") or {}
        )
        declared = str(with_block.get("platforms", "")).strip()
        # The *expression*, not its value. Comparing `_resolve_env(...)` against
        # the env block would compare a string to itself: a hardcoded
        # `linux/amd64,linux/arm64` resolves to exactly the env value and sails
        # through, and the mutation run proved it does. `_resolve_env` is for
        # comparing two single-sourced references to each other; using it on one
        # side and a literal on the other tests equality of values, never
        # single-sourcing. That distinction matters here because
        # docs/releases.md tells the next maintainer that `PUBLISH_PLATFORMS` is
        # the one lever for the amd64-only fallback — a copy of the string
        # elsewhere makes that documentation false without failing anything.
        assert declared == "${{ env.PUBLISH_PLATFORMS }}", (
            f"publish declares `platforms: {declared}`. It must read "
            "`${{ env.PUBLISH_PLATFORMS }}` — docs/releases.md documents that "
            "variable as the single place a platform trim happens."
        )
        env_block: dict[str, Any] = workflow.get("env") or {}
        platforms = str(env_block.get("PUBLISH_PLATFORMS", ""))
        assert "linux/amd64" in platforms, (
            f"publish builds {platforms!r}. amd64 is the only architecture this "
            "workflow gates, so it can never be the one that gets trimmed."
        )

    def test_emulation_is_set_up_exactly_when_it_is_needed(
        self, jobs: dict[str, Any], workflow: Any
    ) -> None:
        env_block: dict[str, Any] = workflow.get("env") or {}
        platforms = str(env_block.get("PUBLISH_PLATFORMS", ""))
        qemu_steps = [
            step
            for step in _steps(jobs, "publish")
            if _QEMU_ACTION in str(step.get("uses", ""))
        ]
        if "arm64" in platforms:
            assert qemu_steps, (
                "publish builds an arm64 leg but sets up no emulator; buildx "
                "would fail on the first RUN instruction"
            )
        else:
            assert not qemu_steps, (
                "publish sets up qemu for a platform list that needs none — a "
                "step that silently does nothing outlives the reason for it"
            )

    # -- tag policy ---------------------------------------------------------

    def test_the_actions_own_latest_handling_is_turned_off(
        self, jobs: dict[str, Any]
    ) -> None:
        with_block: dict[str, Any] = (
            _step_using(jobs, "publish", _METADATA_ACTION).get("with") or {}
        )
        flavor = str(with_block.get("flavor", ""))
        assert "latest=false" in flavor.replace(" ", ""), (
            "metadata-action must be told `latest=false`. Its `latest=auto` "
            "does roughly the right thing, and `latest` is the one tag whose "
            "accidental movement is a production incident — the rule is "
            "written out below instead."
        )

    def test_the_tag_policy_is_the_four_rules_the_spec_asks_for(
        self, jobs: dict[str, Any]
    ) -> None:
        rules = _publish_tag_rules(jobs)
        assert len(rules) == 4, f"Expected four tag rules, got {rules}"
        assert "type=semver,pattern={{version}}" in _rule_named(rules, "{{version}}")
        assert "{{major}}.{{minor}}" in _rule_named(rules, "{{major}}")
        assert "prefix=sha-" in _rule_named(rules, "type=sha")
        assert "value=latest" in _rule_named(rules, "latest")

    @pytest.mark.parametrize(
        ("ref", "expected_markers"),
        [
            # A push to main gets one moving tag and nothing else: no semver
            # value exists for it, and it must not touch `latest`.
            (_MAIN_REF, {"type=sha"}),
            # A pre-release publishes its exact version and nothing that any
            # consumer follows — no `X.Y` alias, and above all no `latest`.
            (_PRERELEASE_REF, {"{{version}}"}),
            # A real release moves everything.
            (_RELEASE_REF, {"{{version}}", "{{major}}", "latest"}),
        ],
    )
    def test_which_tags_a_ref_publishes(
        self, jobs: dict[str, Any], ref: str, expected_markers: set[str]
    ) -> None:
        enabled = _enabled_tag_rules(jobs, ref)
        markers = {
            marker
            for marker in ("{{version}}", "{{major}}", "type=sha", "latest")
            if any(marker in rule for rule in enabled)
        }
        assert markers == expected_markers, (
            f"For ref {ref!r} the enabled tag rules are {enabled}, which is "
            f"{sorted(markers)} rather than {sorted(expected_markers)}"
        )

    def test_latest_never_moves_for_a_prerelease(self, jobs: dict[str, Any]) -> None:
        # The single most dangerous property in this file, asserted on its own
        # so its failure message says what broke rather than "a set differs".
        latest_rule = _rule_named(_publish_tag_rules(jobs), "value=latest")
        condition = re.search(r"enable=(.*)$", latest_rule)
        assert condition is not None, (
            f"The `latest` rule carries no `enable=`: {latest_rule!r}. An "
            "unconditional `latest` moves on every publish, release candidates "
            "included."
        )
        expression = condition.group(1)
        assert _evaluate(expression, _RELEASE_REF, "push") is True
        assert _evaluate(expression, _PRERELEASE_REF, "push") is False, (
            "A `-rc` tag would move `latest`. This spec's Assumptions put the "
            "first `latest` at v1.0.0; every pre-release before it must leave "
            f"the tag alone. Condition was {expression!r}"
        )
        assert _evaluate(expression, _MAIN_REF, "push") is False
        assert _evaluate(expression, _SEARXNG_REF, "push") is False

    # -- the identity chain -------------------------------------------------

    def test_publish_downloads_and_loads_the_gated_image(
        self, jobs: dict[str, Any]
    ) -> None:
        uses = [str(step.get("uses", "")) for step in _steps(jobs, "publish")]
        assert any(_DOWNLOAD_ACTION in ref for ref in uses), (
            "publish must download build-amd64's artifact. It is the last "
            "consumer, and the only job placed to check that what reaches the "
            "registry is what passed the gates."
        )
        assert "docker load" in _run_text(jobs, "publish")

    def test_publish_asserts_the_loaded_image_is_the_built_one(
        self, jobs: dict[str, Any]
    ) -> None:
        run_text = _run_text(jobs, "publish")
        assert "IMAGE_ID_FILE" in run_text and "docker image inspect" in run_text

    def test_an_identity_mismatch_fails_the_job(self, jobs: dict[str, Any]) -> None:
        # Narrow for the reason US-003 recorded: the job has other `exit 1`s,
        # so a substring check over the whole script would stay green while
        # this branch degraded to a warning.
        body = _if_block_body(_run_text(jobs, "publish"), "loaded", "recorded", "!=")
        assert body is not None, (
            "publish must compare the loaded image ID against the recorded one"
        )
        assert "exit 1" in body, (
            "The image-identity mismatch branch must exit non-zero. Branch "
            "body was:\n" + body
        )

    def test_publish_verifies_the_published_layers_against_the_gated_ones(
        self, jobs: dict[str, Any]
    ) -> None:
        run_text = _run_text(jobs, "publish")
        assert "RootFS.Layers" in run_text, (
            "publish must record the gated image's diff IDs — the sha256 of "
            "each layer's uncompressed tar, which is the filesystem itself and "
            "survives re-compression by a registry"
        )
        assert "rootfs.diff_ids" in run_text and "imagetools inspect" in run_text, (
            "publish must read the *published* image's diff IDs back out of "
            "the registry. A multi-arch push cannot ship the loaded tarball, "
            "so the amd64 leg is rebuilt from the cache build-amd64 wrote — "
            "and 'rebuilt from the same cache' is a claim that has to be "
            "checked, not asserted in a comment."
        )

    def test_a_layer_mismatch_fails_the_job(self, jobs: dict[str, Any]) -> None:
        body = _if_block_body(
            _run_text(jobs, "publish"), "published_layers", "gated_layers", "!="
        )
        assert body is not None, (
            "publish must compare the published diff IDs against the gated "
            "ones inside an `if` — the comparison is the whole linkage between "
            "the smoke-tested image and the registry"
        )
        assert "exit 1" in body, (
            "A published image that is not the gated filesystem must fail the "
            "run, which is also what stops the Release from being created. "
            "Branch body was:\n" + body
        )

    def test_the_layer_comparison_cannot_pass_vacuously(
        self, jobs: dict[str, Any]
    ) -> None:
        body = _if_block_body(_run_text(jobs, "publish"), "gated_count", "-eq 0")
        assert body is not None, (
            "publish must floor the gated layer list before comparing: two "
            "jq misses both yield the string 'null', and 'null' != 'null' is "
            "false — a comparison of nothing against nothing would pass"
        )
        assert "exit 1" in body, (
            "An empty gated layer list must fail the run, not merely skip the "
            "comparison. Branch body was:\n" + body
        )

    def test_publish_greps_the_published_config_for_secrets(
        self, jobs: dict[str, Any]
    ) -> None:
        run_text = _run_text(jobs, "publish")
        body = _if_block_body(run_text, "image_json", "grep", "HF_TOKEN")
        assert body is not None, (
            "publish must grep the published image config for the secret "
            "pattern set. The rootfs parity proves the filesystem; a "
            "build-arg/ENV leak lives in the config with an *empty* layer — "
            "identical diff_ids, leaked history — and secret-grep only ever "
            "reads the local tarball, never the registry copy"
        )
        assert "exit 1" in body, (
            "A forbidden pattern in the published config must fail the run. "
            "Branch body was:\n" + body
        )
        condition = next(
            line
            for line in run_text.splitlines()
            if line.strip().startswith("if ")
            and "image_json" in line
            and "grep" in line
            and "HF_TOKEN" in line
        )
        for pattern in _REQUIRED_GREP_PATTERNS:
            assert pattern in condition, (
                f"The published-config grep is missing {pattern!r}. It must use "
                "the same pattern set secret-grep defines — one vocabulary, two "
                "vantage points"
            )
        assert "grep -Eiq" in condition, (
            "The published-config grep must be case-insensitive like "
            "secret-grep's (`grep -Eiq`): the two gates share one vocabulary, so "
            "a lower- or mixed-case carrier that the first gate catches must not "
            f"pass the second. Condition was:\n{condition}"
        )

    def test_publish_verifies_before_it_releases(self, jobs: dict[str, Any]) -> None:
        names = [str(step.get("name", "")) for step in _steps(jobs, "publish")]
        push_index = next(i for i, name in enumerate(names) if "Build and push" in name)
        verify_index = next(i for i, name in enumerate(names) if "Verify" in name)
        release_index = next(i for i, name in enumerate(names) if "Release" in name)
        assert push_index < verify_index < release_index, (
            f"Step order is {names}. The Release must come after the push and "
            "after the verification: a Release is the artifact humans and "
            "downstream specs read as 'this version shipped', so it may only "
            "exist once a gated image is pullable. Reversing this makes a "
            "Release a promise the registry has not kept."
        )

    def test_the_release_is_created_only_on_a_version_tag(
        self, jobs: dict[str, Any]
    ) -> None:
        release_step = next(
            step
            for step in _steps(jobs, "publish")
            if "Release" in str(step.get("name", ""))
        )
        condition = str(release_step.get("if", ""))
        assert condition, "The Release step must carry its own `if:`"
        assert _evaluate(condition, _RELEASE_REF, "push") is True
        assert _evaluate(condition, _PRERELEASE_REF, "push") is True
        assert _evaluate(condition, _MAIN_REF, "push") is False, (
            "A push to main publishes a `sha-` image and no Release. Minting a "
            "Release per commit would make the word meaningless."
        )
        assert _evaluate(condition, _SEARXNG_REF, "push") is False

    def test_the_release_marks_prereleases_as_such(self, jobs: dict[str, Any]) -> None:
        run_text = _run_text(jobs, "publish")
        assert "--prerelease" in run_text, (
            "A `-rc` tag must produce a Release flagged pre-release, or "
            "GitHub's own 'latest release' pointer moves onto it — the same "
            "mistake as moving the `latest` image tag, in a different registry"
        )

    def test_the_release_uses_the_preinstalled_cli(self, jobs: dict[str, Any]) -> None:
        assert "gh release create" in _run_text(jobs, "publish"), (
            "The Release is created with the preinstalled `gh`, not a "
            "fourth-party action. One fewer pinned dependency for a two-line "
            "API call is the right trade on a repository about to go public."
        )

    # -- posture ------------------------------------------------------------

    def test_publish_logs_in_with_only_the_workflow_token(
        self, jobs: dict[str, Any]
    ) -> None:
        login = _step_using(jobs, "publish", _LOGIN_ACTION)
        with_block: dict[str, Any] = login.get("with") or {}
        assert str(with_block.get("registry")) == "ghcr.io"
        password = str(with_block.get("password", ""))
        assert "secrets.GITHUB_TOKEN" in password, (
            f"The registry login uses {password!r}. GITHUB_TOKEN is minted per "
            "run and dies with it; a stored PAT would be a long-lived registry "
            "credential sitting in a repository that is about to go public."
        )

    def test_publish_ships_no_attestations(self, jobs: dict[str, Any]) -> None:
        with_block: dict[str, Any] = (
            _step_using(jobs, "publish", _BUILD_ACTION).get("with") or {}
        )
        assert with_block.get("provenance") is False, (
            "Image signing and provenance are this spec's declared Out of "
            "Scope. Emitting attestations without the verifying half is "
            "decoration, and it changes the shape of the pushed artifact the "
            "verification step reads."
        )
        assert with_block.get("sbom") is False

    def test_publish_uses_a_separate_cache_scope_for_the_emulated_layers(
        self, jobs: dict[str, Any]
    ) -> None:
        with_block: dict[str, Any] = (
            _step_using(jobs, "publish", _BUILD_ACTION).get("with") or {}
        )
        cache_from = str(with_block.get("cache-from", ""))
        cache_to = str(with_block.get("cache-to", ""))
        assert "type=gha" in cache_from and "scope=publish" in cache_from, (
            "publish must read both the default scope (build-amd64's amd64 "
            f"layers) and its own; got cache-from={cache_from!r}"
        )
        assert "scope=publish" in cache_to and "mode=max" in cache_to, (
            "The arm64 layers must be written to their own scope. Sharing "
            "build-amd64's would evict them on its next amd64-only run and pay "
            f"the cold qemu cost forever; got cache-to={cache_to!r}"
        )

    def test_publish_uploads_no_artifacts_of_its_own(
        self, jobs: dict[str, Any]
    ) -> None:
        uploads = [
            str(step.get("uses"))
            for step in _steps(jobs, "publish")
            if _UPLOAD_ACTION in str(step.get("uses", ""))
        ]
        assert uploads == [], (
            f"publish uploads artifacts ({uploads}). Its output is a registry "
            "push and a Release; there is nothing to hand on."
        )

    def test_publish_documents_its_failure_modes(self, raw: str) -> None:
        prose = _comment_prose(_job_block(raw, "publish"))
        for phrase in (
            "a red publish is not a release",
            "re-running a failed publish is safe",
            "a published release implies a pullable, gated image",
        ):
            assert phrase in prose, (
                f"The publish job must state {phrase!r} beside the step it "
                "describes. These are the questions someone asks at 2am with a "
                "half-finished push, and the answer belongs in the file."
            )

    def test_the_arm64_leg_is_documented_as_ungated(self, raw: str) -> None:
        prose = _comment_prose(_job_block(raw, "publish"))
        assert "there is no arm64 gate" in prose, (
            "The identity chain covers amd64 only — nothing in this workflow "
            "has ever executed the emulated leg. A verification step that does "
            "not say what it excludes reads as covering everything."
        )


# ---------------------------------------------------------------------------
# The image ↔ contract mapping (feature-forage-contract US-003)
# ---------------------------------------------------------------------------

# Forage publishes two independent semvers — the image tag and
# `CONTRACT_VERSION` — and until US-003 the only thing claiming which contract
# an image serves would have been a sentence a human typed into a release note.
# Three steps replace that claim with a measurement, and they only work as a
# set: one *reads* the version out of the tagged tree, the Release body is
# written from it, and the third reads the published body back and asserts the
# two agree. Emit and assert in one job, off one value.
#
# The tests below guard the set. The one that matters most is the negative:
# no version literal may appear in the job's shell, because a copy in bash is a
# second contract and a second contract keeps passing after the first moves —
# the same rule `TestSmokeJob` applies to the `/health` vocabulary.
_CONTRACT_READ_STEP = "Read the contract version from the tagged tree"
_RELEASE_STEP = "Create the GitHub Release"
_CONTRACT_ASSERT_STEP = (
    "Assert the Release body advertises the tagged tree's contract version"
)
_CONTRACT_STEPS = (_CONTRACT_READ_STEP, _RELEASE_STEP, _CONTRACT_ASSERT_STEP)

# Where the read step gets its value. Spelled out because "the tagged tree's
# CONTRACT_VERSION" is the whole of the claim: reading it from anywhere else —
# an env var, a previously published release, the checked-out default branch —
# would answer a different question than the one the Release body asks.
_CONTRACT_SOURCE_FILE = "pipeline/contract.py"


def _step_named(jobs: dict[str, Any], job_name: str, name: str) -> dict[str, Any]:
    for step in _steps(jobs, job_name):
        if str(step.get("name", "")) == name:
            return step
    raise AssertionError(
        f"Job {job_name!r} has no step named {name!r}; step names are "
        f"{[str(step.get('name', '')) for step in _steps(jobs, job_name)]}"
    )


# The per-version entry the read step extracts (search-release US-004). Named by
# this literal in every step that touches it — no step-level `env:` alias — so
# the workflow text and these tests agree on one path.
_ENTRY_FILE_LITERAL = '"${RUNNER_TEMP}/contract-entry.md"'
_AWK_PROGRAM_OPENER = """awk -v v="${version}" '"""


def _entry_awk_program(jobs: dict[str, Any]) -> str:
    """The single-quoted awk program the read step runs, as text."""
    run = str(_step_named(jobs, "publish", _CONTRACT_READ_STEP).get("run", ""))
    start = run.find(_AWK_PROGRAM_OPENER)
    assert start != -1, (
        f"The read step has no `{_AWK_PROGRAM_OPENER}…'` program. Script was:\n{run}"
    )
    start += len(_AWK_PROGRAM_OPENER)
    end = run.find("'", start)
    assert end != -1, f"The awk program is not closed. Script was:\n{run}"
    return run[start:end]


def _run_entry_extractor(jobs: dict[str, Any], version: str, path: Path) -> str:
    """Run the workflow's own awk program over ``path`` for ``version``."""
    result = subprocess.run(
        ["awk", "-v", f"v={version}", _entry_awk_program(jobs), str(path)],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


def _slice_entry(text: str, version: str) -> str:
    """The entry for ``version`` as the docstring carries it, sliced in Python.

    Same prefix rule as the awk program, but the slice steps over blank lines
    and ends only at the first non-blank line not indented two spaces — so a
    blank line inside an entry makes the two disagree instead of quietly
    truncating the announcement.
    """
    prefix = f"* ``{version}`` "
    lines = text.splitlines(keepends=True)
    for index, line in enumerate(lines):
        if not line.startswith(prefix):
            continue
        entry = [line]
        for follow in lines[index + 1 :]:
            if follow.strip() and not follow.startswith("  "):
                break
            entry.append(follow)
        while entry and not entry[-1].strip():
            entry.pop()
        return "".join(entry)
    return ""


class TestReleaseContractMapping:
    """US-003: the Release says which contract it serves, and the job proves it."""

    def test_docstring_entry_tense_has_no_publication_state(self) -> None:
        source = (_REPO_ROOT / _CONTRACT_SOURCE_FILE).read_text(encoding="utf-8")
        bullets = list(re.finditer(r"^\* ``(\d+\.\d+\.\d+)`` ", source, re.M))
        assert bullets
        for bullet in bullets:
            entry = _slice_entry(source[bullet.start() :], bullet.group(1))
            assert not (
                re.search(r"\bheld\b.*\b(until|pending)\b", entry, re.S)
                or re.search(r"\buntil\b.*\bpublish(es|ed)\b", entry, re.S)
                or "published by" in entry
            ), (
                "docstring entries carry no publication state — it lives in "
                "docs/releases.md and GOVERNANCE § Two semvers; rephrase, "
                f"do not delete the guard:\n{entry}"
            )

    def test_each_version_has_one_complete_docstring_entry(
        self, jobs: dict[str, Any]
    ) -> None:
        source = _REPO_ROOT / _CONTRACT_SOURCE_FILE
        text = source.read_text(encoding="utf-8")
        versions = re.findall(r"^\* ``(\d+\.\d+\.\d+)`` ", text, re.M)
        assert versions
        assert len(versions) == len(set(versions)), "one bullet per contract version"
        for version in versions:
            entry = _slice_entry(text, version)
            assert entry.startswith(f"* ``{version}`` —")
            assert all(
                line.startswith("  ") and line.strip()
                for line in entry.splitlines()[1:]
            )
            assert _run_entry_extractor(jobs, version, source) == entry

    @pytest.mark.parametrize(
        "clause",
        [
            "This version is **held**: ``tests/golden/contract_1_2_0.json`` is\n"
            "  regenerated in place across ``search-provider-abstraction``"
            " specs 2-4 and\n"
            "  every ``search-fallback``/``search-policy-and-health``"
            " story that moved\n"
            "  this shape, until the ``v1.1.0`` image publishes it.",
            "held in contract_1_3_0.json pending the cut",
            "until v1.2.0 publishes the contract",
            "until v1.2.0 published the contract",
            "published by v1.2.0",
        ],
    )
    def test_docstring_entry_tense_guard_rejects_publication_clauses(
        self, clause: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source = tmp_path / _CONTRACT_SOURCE_FILE
        source.parent.mkdir()
        source.write_text(f"* ``1.2.0`` — {clause}\n", encoding="utf-8")
        monkeypatch.setattr("tests.test_ci_workflow._REPO_ROOT", tmp_path)
        with pytest.raises(AssertionError, match="carry no publication state"):
            self.test_docstring_entry_tense_has_no_publication_state()

    @pytest.mark.parametrize("name", _CONTRACT_STEPS)
    def test_the_step_exists(self, jobs: dict[str, Any], name: str) -> None:
        _step_named(jobs, "publish", name)  # raises with the step list if absent

    def test_the_version_is_read_from_the_tagged_tree(
        self, jobs: dict[str, Any]
    ) -> None:
        step = _step_named(jobs, "publish", _CONTRACT_READ_STEP)
        assert step.get("id") == "contract", (
            "The read step needs an `id:` — the Release body and the assertion "
            f"both consume its output; got id={step.get('id')!r}"
        )
        run = str(step.get("run", ""))
        assert _CONTRACT_SOURCE_FILE in run and "CONTRACT_VERSION" in run, (
            f"The read step must parse CONTRACT_VERSION out of "
            f"{_CONTRACT_SOURCE_FILE} at the tagged commit. Reading it from "
            "anywhere else answers a different question than the Release body "
            f"asks. Script was:\n{run}"
        )
        assert "GITHUB_OUTPUT" in run, (
            "The read step must publish the version as a step output; nothing "
            "else in the job can reach a shell variable it set."
        )

    def test_an_unreadable_version_fails_the_step(self, jobs: dict[str, Any]) -> None:
        # `|| true` on the parse means a miss reaches this branch instead of
        # killing the step under `set -e` with no message — so the branch has
        # to be the thing that exits, or a garbled contract.py would publish a
        # Release advertising `contract: `.
        body = _if_block_body(_run_text(jobs, "publish"), "version", "grep -qE")
        assert body is not None, (
            "The read step must validate what it parsed against a semver "
            "pattern before publishing it as an output"
        )
        assert "exit 1" in body, (
            "A CONTRACT_VERSION the read step could not parse must fail the "
            f"run. Branch body was:\n{body}"
        )

    def test_no_version_literal_appears_in_the_publish_shell(
        self, jobs: dict[str, Any]
    ) -> None:
        run_text = _run_text(jobs, "publish")
        assert CONTRACT_VERSION not in run_text, (
            f"The publish job's shell mentions {CONTRACT_VERSION!r}. The "
            "version must come from the tagged tree at run time; a literal in "
            "bash is a second contract, and it keeps passing after the first "
            "one moves. Same rule as the smoke job's `/health` vocabulary."
        )

    def test_the_release_body_emits_the_contract_line(
        self, jobs: dict[str, Any]
    ) -> None:
        release = _step_named(jobs, "publish", _RELEASE_STEP)
        run = str(release.get("run", ""))
        assert re.search(r"^contract: \$\{CONTRACT_VERSION\}$", run, re.MULTILINE), (
            "The Release notes must carry a `contract: <version>` line on its "
            f"own line, interpolated from the read step. Script was:\n{run}"
        )
        env_block: dict[str, Any] = release.get("env") or {}
        assert "steps.contract.outputs.version" in str(
            env_block.get("CONTRACT_VERSION", "")
        ), (
            "The Release step must take its version from the read step's "
            f"output; its env is {env_block}"
        )

    def test_the_published_body_is_read_back_and_checked(
        self, jobs: dict[str, Any]
    ) -> None:
        step = _step_named(jobs, "publish", _CONTRACT_ASSERT_STEP)
        run = str(step.get("run", ""))
        assert "gh release view" in run and "--json body" in run, (
            "The assertion must read the *published* Release body back out of "
            "the API. Checking the local `notes` variable would restate the "
            "heredoc rather than verify what consumers see, which is the "
            f"unmechanized claim this step replaced. Script was:\n{run}"
        )
        assert "tr -d '\\r'" in run, (
            "Strip carriage returns before matching: the API hands bodies back "
            "with CRLF line endings and `$` will not match with the `\\r` "
            "still attached — a green-looking check that is red in production."
        )
        env_block: dict[str, Any] = step.get("env") or {}
        assert "steps.contract.outputs.version" in str(
            env_block.get("CONTRACT_VERSION", "")
        ), (
            "The assertion must compare against the same read-step output the "
            f"body was written from; its env is {env_block}"
        )

    def test_a_body_without_the_contract_line_fails_the_run(
        self, jobs: dict[str, Any]
    ) -> None:
        body = _if_block_body(_run_text(jobs, "publish"), "body", "grep", "contract:")
        assert body is not None, (
            "The assertion must grep the release body inside an `if` — the "
            "comparison is the entire mechanization"
        )
        assert "exit 1" in body, (
            "A Release whose body does not advertise the tagged tree's "
            "contract must fail the run, not warn. Branch body was:\n" + body
        )

    def test_the_pattern_is_anchored_and_the_version_is_escaped(
        self, jobs: dict[str, Any]
    ) -> None:
        run = str(_step_named(jobs, "publish", _CONTRACT_ASSERT_STEP).get("run", ""))
        assert r'escaped="${CONTRACT_VERSION//./\\.}"' in run, (
            "The version's dots must be escaped before they go into a regex: "
            "unescaped, `X.Y.Z` also matches `XaYaZ`, and a check that accepts "
            f"a near-miss is not a check. Script was:\n{run}"
        )
        assert 'grep -qE "^contract: ${escaped}$"' in run, (
            "The pattern must be anchored at both ends. Without `^` the line "
            "matches inside another word; without `$` the version matches the "
            f"prefix of a longer one (`X.Y.Z-draft`). Script was:\n{run}"
        )

    def test_the_emitted_line_and_the_asserted_pattern_use_one_token(
        self, jobs: dict[str, Any]
    ) -> None:
        # The failure this catches is the quiet one: someone tidies the Release
        # body to `Contract: 1.1.0` and the assertion, still grepping for
        # `^contract: `, goes red on a publish rather than at review — or worse,
        # someone tidies both halves apart in opposite directions.
        emitted = re.search(
            r"^(\S+: )\$\{CONTRACT_VERSION\}$",
            str(_step_named(jobs, "publish", _RELEASE_STEP).get("run", "")),
            re.MULTILINE,
        )
        asserted = re.search(
            r'grep -qE "\^(.+?)\$\{escaped\}\$"',
            str(_step_named(jobs, "publish", _CONTRACT_ASSERT_STEP).get("run", "")),
        )
        assert emitted is not None and asserted is not None, (
            f"Could not read both halves: emitted={emitted}, asserted={asserted}"
        )
        assert emitted.group(1) == asserted.group(1), (
            f"The Release body emits {emitted.group(1)!r} and the assertion "
            f"greps for {asserted.group(1)!r}. One token, two places: they are "
            "the same claim and must be spelled the same way."
        )

    @pytest.mark.parametrize("name", _CONTRACT_STEPS)
    @pytest.mark.parametrize(
        ("ref", "expected"),
        [
            (_RELEASE_REF, True),
            (_PRERELEASE_REF, True),
            # A push to main publishes a `sha-` image and creates no Release,
            # so there is no body to assert on.
            (_MAIN_REF, False),
            # Cross-fire: the companion image's tag never reaches this job at
            # all (the job `if:`), and each step says so on its own as well.
            (_SEARXNG_REF, False),
        ],
    )
    def test_the_contract_steps_run_on_the_service_release_lane_only(
        self, jobs: dict[str, Any], name: str, ref: str, expected: bool
    ) -> None:
        condition = str(_step_named(jobs, "publish", name).get("if", ""))
        assert condition, f"Step {name!r} must carry its own `if:`"
        assert _evaluate(condition, ref, "push") is expected, (
            f"Step {name!r} evaluates to {not expected} for ref {ref!r}. "
            f"Condition was:\n{condition}"
        )

    def test_the_assertion_runs_after_the_release_is_created(
        self, jobs: dict[str, Any]
    ) -> None:
        names = [str(step.get("name", "")) for step in _steps(jobs, "publish")]
        assert (
            names.index(_CONTRACT_READ_STEP)
            < names.index(_RELEASE_STEP)
            < names.index(_CONTRACT_ASSERT_STEP)
        ), (
            f"Step order is {names}. The version is read before the body is "
            "written from it, and the body is read back only once it exists."
        )

    def test_the_job_can_create_and_read_the_release_it_asserts_on(
        self, jobs: dict[str, Any]
    ) -> None:
        # US-003's AC asks that the step's job carry `contents: write` *named*.
        # It already does — for `gh release create` — and `gh release view`
        # needs nothing more, so this verifies rather than grants. A future
        # tidy-up that scopes the block down to `packages: write` would break
        # the Release and this assertion together.
        perms: dict[str, Any] = jobs["publish"].get("permissions") or {}
        assert perms.get("contents") == "write", (
            f"publish's permissions are {perms}. `contents: write` is what "
            "creates the Release and reads it back; the assertion step adds no "
            "new scope and must not need one."
        )

    def test_the_companion_lane_carries_no_contract_mapping(
        self, jobs: dict[str, Any]
    ) -> None:
        # `forage-searxng` is upstream's software at a pinned digest; it has no
        # wire contract of this repository's and creates no Release. A contract
        # line copy-pasted into that lane would be a claim about a version that
        # does not describe it.
        searxng_run = _run_text(jobs, "searxng-publish")
        assert "CONTRACT_VERSION" not in searxng_run and "contract:" not in searxng_run

    # -- The per-version entry (search-release US-004, ruling 31a) ------------
    #
    # The four tests below *execute* the awk program the read step carries —
    # the first executing tests in this module, on purpose: a program embedded
    # in a workflow can be proven no other way. It reads a local file and
    # touches no network, so the socket guard is untouched.

    def test_the_current_contract_version_has_a_docstring_entry(
        self, jobs: dict[str, Any]
    ) -> None:
        source = _REPO_ROOT / _CONTRACT_SOURCE_FILE
        extracted = _run_entry_extractor(jobs, CONTRACT_VERSION, source)
        expected = _slice_entry(source.read_text(encoding="utf-8"), CONTRACT_VERSION)
        assert extracted.startswith(f"* ``{CONTRACT_VERSION}`` "), (
            f"{_CONTRACT_SOURCE_FILE} has no per-version entry for contract "
            f"{CONTRACT_VERSION}. The `publish` job appends that entry to the "
            "Release body and fails the tag without it. Add a bullet "
            f"`* ``{CONTRACT_VERSION}`` — …` at column 0 of the CONTRACT_VERSION "
            "docstring, continuation lines indented two spaces, no blank line "
            "inside (contract/GOVERNANCE.md, 'Bumping the contract', step 7). "
            f"The extractor returned:\n{extracted!r}"
        )
        assert extracted == expected, (
            f"The extractor read a different entry for {CONTRACT_VERSION} than "
            "the docstring carries — most likely a blank line or an unindented "
            "line inside the entry, which ends the read and would truncate the "
            "published announcement. Keep the entry one bullet with every "
            f"continuation line indented two spaces.\nextracted:\n{extracted}\n"
            f"docstring:\n{expected}"
        )

    def test_the_extractor_is_exact_against_a_hostile_module(
        self, jobs: dict[str, Any], tmp_path: Path
    ) -> None:
        entry = [
            "* ``9.9.9`` — a `single-backtick span` and $(id) in prose,",
            "  a mid-line * that is not a bullet,",
            "  * ``9.9.8`` — an indented bullet look-alike that stays,",
            "  EOF",
            "  version=forged",
            '  a mid-line """ that is not the terminator',
        ]
        module = "\n".join(
            [
                '"""Hostile module."""',
                "",
                'CONTRACT_VERSION = "9.9.9"',
                '"""Docstring.',
                "",
                *entry,
                "* ``9.9.8`` — the sibling bullet, not part of the entry.",
                "  its continuation.",
                '"""',
                "",
            ]
        )
        path = tmp_path / "contract.py"
        path.write_text(module, encoding="utf-8")
        assert _run_entry_extractor(jobs, "9.9.9", path) == "\n".join(entry) + "\n"

    def test_the_extractor_matches_the_whole_version(
        self, jobs: dict[str, Any], tmp_path: Path
    ) -> None:
        path = tmp_path / "contract.py"
        path.write_text(
            "\n".join(
                [
                    '"""Docstring.',
                    "",
                    "* ``9.9.10`` — the longer version.",
                    "  its continuation.",
                    "* ``9.9.1`` — the asked-for version.",
                    "  its continuation.",
                    '"""',
                    "",
                ]
            ),
            encoding="utf-8",
        )
        assert _run_entry_extractor(jobs, "9.9.1", path) == (
            "* ``9.9.1`` — the asked-for version.\n  its continuation.\n"
        )

    def test_the_extractor_returns_nothing_for_an_unannounced_version(
        self, jobs: dict[str, Any], tmp_path: Path
    ) -> None:
        path = tmp_path / "contract.py"
        path.write_text(
            '"""Docstring.\n\n* ``9.9.1`` — announced.\n  more.\n"""\n',
            encoding="utf-8",
        )
        assert _run_entry_extractor(jobs, "9.9.2", path) == ""

    def test_the_read_step_extracts_the_entry_with_posix_awk(
        self, jobs: dict[str, Any]
    ) -> None:
        run = str(_step_named(jobs, "publish", _CONTRACT_READ_STEP).get("run", ""))
        assert "awk" in run, f"The read step must extract the entry with awk:\n{run}"
        for forbidden in ("python3", "scripts/"):
            assert forbidden not in run, (
                f"The read step mentions {forbidden!r}. publish holds write "
                "scopes and a token and executes nothing from the tagged tree; "
                f"it only reads files. Script was:\n{run}"
            )
        assert not re.search(r"\buv\b", run), (
            f"The read step runs `uv` — no toolchain in publish. Script was:\n{run}"
        )
        assert _ENTRY_FILE_LITERAL in run, (
            f"The entry must be written to {_ENTRY_FILE_LITERAL}, the literal "
            f"every step that touches it names. Script was:\n{run}"
        )
        body = _if_block_body(run, "-s", "CONTRACT_ENTRY_FILE")
        assert body is not None, (
            "An empty entry file must be checked with `[ -s … ]` — a release "
            "with an unannounced contract is the failure this exists to catch"
        )
        assert "::error::" in body and "exit 1" in body, (
            f"A missing entry must fail the step loudly. Branch body was:\n{body}"
        )
        outputs = [line for line in run.splitlines() if "GITHUB_OUTPUT" in line]
        assert len(outputs) == 1 and 'echo "version=' in outputs[0], (
            "The read step's only $GITHUB_OUTPUT write must be the single-line "
            "`version=`. A multi-line entry through the output file needs a "
            "delimiter, and a delimiter line inside tagged-tree prose would "
            f"forge a `version=`. GITHUB_OUTPUT lines: {outputs}"
        )

    def test_the_release_step_appends_the_entry_from_a_notes_file(
        self, jobs: dict[str, Any]
    ) -> None:
        run = str(_step_named(jobs, "publish", _RELEASE_STEP).get("run", ""))
        assert "--notes-file" in run, (
            f"The Release body must be passed as a notes file. Script was:\n{run}"
        )
        assert _ENTRY_FILE_LITERAL in run and 'cat "${CONTRACT_ENTRY_FILE}"' in run, (
            "The entry must be copied into the notes file with `cat` — byte for "
            f"byte, never interpolated into the heredoc. Script was:\n{run}"
        )
        publish_run = _run_text(jobs, "publish")
        assert '--notes "${notes}"' not in publish_run, (
            "publish still passes the body as a string argument"
        )
        assert not re.search(r"\beval\b", publish_run), (
            "publish's shell must never `eval` — the body carries tagged-tree prose"
        )

    def test_the_read_back_checks_the_entry_with_a_fixed_string_grep(
        self, jobs: dict[str, Any]
    ) -> None:
        run = str(_step_named(jobs, "publish", _CONTRACT_ASSERT_STEP).get("run", ""))
        extended = run.find("grep -qE")
        fixed = run.find("grep -qF", extended + 1)
        assert extended != -1 and fixed != -1, (
            "The read-back must keep its `grep -qE` contract-line check first and "
            "then check the entry with `grep -qF` — `-F` because the entry's first "
            f"line starts with `*`, an invalid ERE. Script was:\n{run}"
        )
        assert _ENTRY_FILE_LITERAL in run[extended:], (
            "The fixed-string grep must read its lines from the entry file. "
            f"Script was:\n{run}"
        )
        body = _if_block_body(run, "grep -qF")
        assert body is not None, (
            "The per-line `grep -qF` must be the condition of an `if` whose "
            f"body fails the step. Script was:\n{run}"
        )
        assert "::error::" in body and "exit 1" in body, (
            "A missing entry line must fail the read-back, not merely warn: "
            "without the `exit 1` in this branch the announcement gate degrades "
            f"to a log line. Branch body was:\n{body}"
        )


# ---------------------------------------------------------------------------
# The contract ships as a Release asset (US-004)
# ---------------------------------------------------------------------------

_ASSET_ASSERT_STEP = "Assert the Release assets verify against the committed anchor"

# The two files the Release carries, as repository paths. `openapi.yaml` is the
# document consumers vendor; the `.sha256` beside it is the committed anchor
# that makes the mutable asset trustworthy. Uploading one without the other
# would publish a document with nothing to check it against.
_RELEASE_ASSETS = (
    "contract/openapi.yaml",
    "contract/openapi.yaml.sha256",
    "contract/mcp-tools.json",
    "contract/mcp-tools.json.sha256",
)


class TestReleaseContractAssets:
    """US-004: the frozen contract is attached to the Release, and verified.

    The Release asset is one of the three routes `contract/GOVERNANCE.md`
    offers a consumer, and the only one that is *mutable* — anyone with write
    access can replace an asset afterwards and nothing on the Release records
    it. That is why the anchor is committed at the tag and why the assertion
    step compares the downloaded anchor against the committed one before
    running the checksum: a tampered pair verifies perfectly against itself.
    """

    @pytest.mark.parametrize("asset", _RELEASE_ASSETS)
    def test_the_release_step_uploads_the_asset(
        self, jobs: dict[str, Any], asset: str
    ) -> None:
        run = str(_step_named(jobs, "publish", _RELEASE_STEP).get("run", ""))
        assert asset in run, (
            f"`gh release create` does not attach {asset!r}. Both files are "
            "uploaded by the create call itself rather than by a later upload "
            "step, so a Release that exists without them is a failed step "
            f"instead of a quietly incomplete Release. Script was:\n{run}"
        )

    @pytest.mark.parametrize("asset", _RELEASE_ASSETS)
    def test_the_uploaded_asset_is_a_committed_file(self, asset: str) -> None:
        assert (_REPO_ROOT / asset).exists(), (
            f"{asset} is not in the repository, so the publish job would fail "
            "at `gh release create` — after the image push, leaving a pushed "
            "image with no Release"
        )

    def test_the_assets_are_verified_against_the_committed_anchor(
        self, jobs: dict[str, Any]
    ) -> None:
        run = str(_step_named(jobs, "publish", _ASSET_ASSERT_STEP).get("run", ""))
        assert "gh release download" in run, (
            "The assertion must read the *published* assets back, not re-check "
            f"the files it just uploaded. Script was:\n{run}"
        )
        assert "contract/openapi.yaml.sha256" in run and "cmp -s" in run, (
            "It must compare the downloaded anchor against the anchor committed "
            "at this tag. Without that comparison a tampered document/anchor "
            f"pair passes its own checksum. Script was:\n{run}"
        )
        assert "sha256sum -c" in run, (
            "It must then run the same `sha256sum -c openapi.yaml.sha256` that "
            "contract/GOVERNANCE.md tells consumers to run — the gate and the "
            f"documented procedure are one operation. Script was:\n{run}"
        )

    @pytest.mark.parametrize("name", ("openapi.yaml", "mcp-tools.json"))
    def test_each_document_is_checked_against_its_anchor(
        self, jobs: dict[str, Any], name: str
    ) -> None:
        run = str(_step_named(jobs, "publish", _ASSET_ASSERT_STEP).get("run", ""))
        assert f'cmp -s "${{assets}}/{name}.sha256" contract/{name}.sha256' in run, (
            f"No `cmp -s` of the downloaded {name}.sha256 against the committed "
            f"anchor. Script was:\n{run}"
        )
        assert f"sha256sum -c {name}.sha256" in run, (
            f"No `sha256sum -c {name}.sha256`. Script was:\n{run}"
        )
        assert f"--pattern '{name}'" in run and f"--pattern '{name}.sha256'" in run

    def test_a_missing_asset_fails_the_step(self, jobs: dict[str, Any]) -> None:
        run = str(_step_named(jobs, "publish", _ASSET_ASSERT_STEP).get("run", ""))
        download = run.index("gh release download")
        check = run.index("test -f", download)
        first_cmp = run.index("cmp -s", download)
        assert check < first_cmp, (
            "The existence check must run right after the download, before any "
            f"comparison. Script was:\n{run}"
        )
        for name in (
            "openapi.yaml",
            "openapi.yaml.sha256",
            "mcp-tools.json",
            "mcp-tools.json.sha256",
        ):
            assert name in run[download:first_cmp], f"{name} not existence-checked"
        loop = run[check : run.index("done", check)]
        assert "exit 1" in loop, (
            f"A missing asset must exit 1, not warn. Script was:\n{run}"
        )

    def test_the_assets_are_downloaded_outside_the_checkout(
        self, jobs: dict[str, Any]
    ) -> None:
        run = str(_step_named(jobs, "publish", _ASSET_ASSERT_STEP).get("run", ""))
        assert "mktemp -d" in run and "--dir" in run, (
            "The download must land in a scratch directory. Downloading over "
            "the checkout would replace `contract/` with what the API just "
            "handed back, and the comparison would then be a copy of itself. "
            f"Script was:\n{run}"
        )

    @pytest.mark.parametrize("marker", ("cmp -s", "sha256sum -c"))
    def test_a_failed_verification_fails_the_run(
        self, jobs: dict[str, Any], marker: str
    ) -> None:
        body = _if_block_body(
            str(_step_named(jobs, "publish", _ASSET_ASSERT_STEP).get("run", "")),
            marker,
        )
        assert body is not None, (
            f"The {marker!r} check must sit in an `if` that can fail the run"
        )
        assert "exit 1" in body, (
            f"A failed {marker!r} must exit non-zero, not warn: the Release "
            "would otherwise advertise a contract nobody can verify. Branch "
            "body was:\n" + body
        )

    @pytest.mark.parametrize(
        ("ref", "expected"),
        [
            (_RELEASE_REF, True),
            (_PRERELEASE_REF, True),
            (_MAIN_REF, False),
            (_SEARXNG_REF, False),
        ],
    )
    def test_the_assertion_runs_on_the_service_release_lane_only(
        self, jobs: dict[str, Any], ref: str, expected: bool
    ) -> None:
        condition = str(_step_named(jobs, "publish", _ASSET_ASSERT_STEP).get("if", ""))
        assert condition, "The asset assertion must carry its own `if:`"
        assert _evaluate(condition, ref, "push") is expected, (
            f"The asset assertion evaluates to {not expected} for ref {ref!r}. "
            f"Condition was:\n{condition}"
        )

    def test_the_assertion_runs_after_the_release_carrying_the_assets(
        self, jobs: dict[str, Any]
    ) -> None:
        names = [str(step.get("name", "")) for step in _steps(jobs, "publish")]
        assert names.index(_RELEASE_STEP) < names.index(_ASSET_ASSERT_STEP), (
            f"Step order is {names}; there is nothing to download until the "
            "Release exists."
        )

    def test_the_companion_lane_publishes_no_contract_assets(
        self, jobs: dict[str, Any]
    ) -> None:
        # `forage-searxng` is upstream's software at a pinned digest. It has no
        # wire contract of this repository's, creates no Release, and must not
        # start attaching this one's.
        assert "openapi.yaml" not in _run_text(jobs, "searxng-publish")


# ---------------------------------------------------------------------------
# Reproducible exports — the cold-cache publish fix (US-004)
# ---------------------------------------------------------------------------

_EPOCH_STEP = "Pin the build timestamp to the commit"

# Every job that builds an image. All four normalize timestamps the same way,
# and they have to: each lane's publish rebuilds its amd64 leg and asserts the
# result equals the layers its build job produced, so two jobs normalizing
# differently would fail that gate for a reason that has nothing to do with
# what the gate is for.
_BUILDING_JOBS = (
    "build-amd64",
    "smoke-arm64",
    "publish",
    "searxng-build",
    "searxng-publish",
)

# The jobs whose exporter loads into the local daemon, and the ones that push.
_LOADING_JOBS = ("build-amd64", "searxng-build")
_PUSHING_JOBS = ("publish", "searxng-publish")


class TestReproducibleExports:
    """The durable fix for "a cold-cache publish fails its own parity gate".

    Measured at US-004 on the real image (two `--no-cache` builds from two
    checkouts with different file mtimes, layers compared one by one):

    * with neither half, the apt layer, the uv-sync layer and every COPY layer
      drifted;
    * with `SOURCE_DATE_EPOCH` + `rewrite-timestamp=true` alone, 16 of 18
      layers matched — the survivors being apt's log files and the `.pyc` the
      build-time import check wrote, both of which carry a timestamp *inside*
      the file where no exporter can rewrite it;
    * with the Dockerfile's two normalizations as well, all 19 layers matched.

    So this is one fix in two files, and these tests hold the workflow half.
    `tests/test_dockerfile.py::TestReproducibleImageContents` holds the other.
    """

    @pytest.mark.parametrize("job", _BUILDING_JOBS)
    def test_the_job_pins_a_build_timestamp(
        self, jobs: dict[str, Any], job: str
    ) -> None:
        step = _step_named(jobs, job, _EPOCH_STEP)
        assert step.get("id") == "epoch", (
            f"{job}'s timestamp step needs `id: epoch` — the build step reads "
            f"its output; got id={step.get('id')!r}"
        )

    def test_every_building_job_computes_the_epoch_identically(
        self, jobs: dict[str, Any]
    ) -> None:
        scripts = {
            job: str(_step_named(jobs, job, _EPOCH_STEP).get("run", ""))
            for job in _BUILDING_JOBS
        }
        assert len(set(scripts.values())) == 1, (
            "The four building jobs compute SOURCE_DATE_EPOCH with different "
            "scripts. They must agree to the second, because the value is what "
            "makes two builds of one commit produce identical layers; a "
            "divergence here surfaces as a layer-identity failure at publish "
            f"time, which reads as a supply-chain problem. Scripts:\n{scripts}"
        )

    def test_the_epoch_comes_from_the_commit_not_from_the_clock(
        self, jobs: dict[str, Any]
    ) -> None:
        run = str(_step_named(jobs, "build-amd64", _EPOCH_STEP).get("run", ""))
        assert "git log -1 --format=%ct" in run and "GITHUB_SHA" in run, (
            "The epoch must be the tagged commit's own committer date. Any "
            "wall-clock source — `date +%s`, the run's start time — differs "
            "between two jobs of the same run, which is exactly the drift this "
            f"is fixing. Script was:\n{run}"
        )
        assert "date +%s" not in run
        assert "GITHUB_OUTPUT" in run, (
            "The epoch must be published as a step output; the build step "
            "cannot see a shell variable this step set."
        )

    def test_an_unreadable_epoch_fails_the_step(self, jobs: dict[str, Any]) -> None:
        body = _if_block_body(
            str(_step_named(jobs, "build-amd64", _EPOCH_STEP).get("run", "")),
            "epoch",
            "grep -qE",
        )
        assert body is not None, (
            "The epoch must be validated before it is published as an output"
        )
        assert "exit 1" in body, (
            "An empty SOURCE_DATE_EPOCH must fail the build rather than "
            "silently disable the normalization — buildx ignores an unset "
            "value, and the publish would then fail its parity gate weeks "
            "later with no clue why. Branch body was:\n" + body
        )

    @pytest.mark.parametrize("job", _BUILDING_JOBS)
    def test_the_build_step_receives_the_epoch(
        self, jobs: dict[str, Any], job: str
    ) -> None:
        step = _step_using(jobs, job, _BUILD_ACTION)
        env_block: dict[str, Any] = step.get("env") or {}
        assert "steps.epoch.outputs.value" in str(
            env_block.get("SOURCE_DATE_EPOCH", "")
        ), (
            f"{job}'s build step must take SOURCE_DATE_EPOCH from its own epoch "
            f"step; its env is {env_block}. buildx reads the variable from the "
            "environment, and an unset one silently means 'do not normalize'."
        )

    @pytest.mark.parametrize("job", _BUILDING_JOBS)
    def test_the_exporter_rewrites_timestamps(
        self, jobs: dict[str, Any], job: str
    ) -> None:
        with_block: dict[str, Any] = (
            _step_using(jobs, job, _BUILD_ACTION).get("with") or {}
        )
        outputs = str(with_block.get("outputs", ""))
        assert "rewrite-timestamp=true" in outputs, (
            f"{job}'s exporter does not carry `rewrite-timestamp=true`; "
            f"outputs={outputs!r}. SOURCE_DATE_EPOCH alone sets the image's "
            "created date and leaves every layer's file timestamps as they "
            "were — which is the drift itself."
        )

    @pytest.mark.parametrize("job", _LOADING_JOBS)
    def test_a_loading_job_exports_to_the_daemon_longhand(
        self, jobs: dict[str, Any], job: str
    ) -> None:
        with_block: dict[str, Any] = (
            _step_using(jobs, job, _BUILD_ACTION).get("with") or {}
        )
        assert "type=docker" in str(with_block.get("outputs", "")), (
            f"{job} must export `type=docker` so the image lands in the "
            "runner's daemon and can be saved for the downstream jobs"
        )
        assert "load" not in with_block, (
            f"{job} sets `load:` as well as `outputs:`. The shorthand has "
            "nowhere to carry the `rewrite-timestamp` attribute, and two "
            "exporters would produce two exports of the same build."
        )

    @pytest.mark.parametrize("job", _PUSHING_JOBS)
    def test_a_pushing_job_pushes_through_its_exporter(
        self, jobs: dict[str, Any], job: str
    ) -> None:
        with_block: dict[str, Any] = (
            _step_using(jobs, job, _BUILD_ACTION).get("with") or {}
        )
        outputs = str(with_block.get("outputs", ""))
        assert "type=image" in outputs and "push=true" in outputs, (
            f"{job} must push through its own exporter entry; outputs={outputs!r}"
        )
        assert with_block.get("push") is not True, (
            f"{job} sets `push: true` as well as `outputs:`. That is a second "
            "exporter for the same build — the longhand is what carries the "
            "timestamp rewrite, so the shorthand has to go, not sit beside it."
        )

    def test_the_incident_and_the_fix_are_documented_in_the_workflow(
        self, raw: str
    ) -> None:
        # The next person to meet `outputs: type=docker,rewrite-timestamp=true`
        # will wonder why a plain `load: true` is not enough, and the answer is
        # an incident, not a preference.
        prose = _comment_prose(raw)
        assert "rewrite-timestamp" in prose and "cold cache" in prose


# ---------------------------------------------------------------------------
# The image artifact handoff, across every consumer
# ---------------------------------------------------------------------------

# Every job that receives the built image. All three read the same artifact and
# assert the same identity against `build-amd64`'s recorded image ID; a fourth
# consumer belongs here too, because the handoff is only sound if none of them
# quietly rebuilds or invents a second copy.
#
# `publish` is a consumer with a twist worth knowing before reading its tests:
# it downloads the tarball but cannot *push* it — a buildx multi-arch push
# builds a manifest list across platforms and cannot ship an image `docker
# load` put in a daemon. What it does with the artifact is compare it: the
# published amd64 layers must equal the gated ones, diff ID for diff ID. So it
# is a consumer of the image's *identity*, not of its bytes-on-the-wire, and
# that is exactly the distinction its own tests assert.
_EGRESS_TOKENS_ARTIFACT = "egress-conformance-tokens"
_IMAGE_CONSUMERS = ("secret-grep", "smoke", "egress-conformance", "publish")


class TestImageArtifactHandoff:
    """The producer and every consumer must name the same artifact."""

    @pytest.mark.parametrize("consumer", _IMAGE_CONSUMERS)
    def test_upload_and_download_agree_on_the_artifact_name(
        self, jobs: dict[str, Any], workflow: Any, consumer: str
    ) -> None:
        upload: dict[str, Any] = (
            _step_using(jobs, "build-amd64", _UPLOAD_ACTION).get("with") or {}
        )
        download: dict[str, Any] = (
            _step_using(jobs, consumer, _DOWNLOAD_ACTION).get("with") or {}
        )
        uploaded = _resolve_env(workflow, str(upload.get("name", "")))
        downloaded = _resolve_env(workflow, str(download.get("name", "")))
        assert uploaded and uploaded == downloaded, (
            f"build-amd64 uploads {uploaded!r} but {consumer} downloads "
            f"{downloaded!r}. A name mismatch fails at download time with a "
            "message about a missing artifact rather than about the handoff."
        )

    @pytest.mark.parametrize("consumer", _IMAGE_CONSUMERS)
    def test_the_consumer_reads_the_files_the_producer_uploads(
        self, jobs: dict[str, Any], workflow: Any, consumer: str
    ) -> None:
        env_block: dict[str, Any] = workflow.get("env") or {}
        consumer_script = _run_text(jobs, consumer)
        for key in ("IMAGE_TARBALL", "IMAGE_ID_FILE"):
            assert key in consumer_script, (
                f"{consumer} never reads ${{{{ env.{key} }}}} "
                f"({env_block.get(key)!r}); both halves of the handoff have to "
                "come from the same single-sourced names or they can drift"
            )

    def test_there_is_exactly_one_artifact_per_image(
        self, jobs: dict[str, Any], workflow: Any
    ) -> None:
        # One artifact per image, provably the same bytes, never a rebuild —
        # and never a second copy of the *same* image: the service tarball is
        # ~375 MiB against a 500 MB free-tier quota, so a per-consumer artifact
        # would triple the bill for no added guarantee.
        #
        # This used to read `len(uploads) == 1`, which was the right rule while
        # there was one image. US-004 publishes a second, genuinely different
        # one (~90 MiB), and its three-job lane needs the same
        # build→smoke→publish identity chain for the same reason. So the rule
        # is restated as what it always meant: an exact set, named. A third
        # entry fails here — including a redundant copy of either image, which
        # is the mistake the original was written to catch.
        expected = {
            _resolve_env(workflow, "${{ env.IMAGE_ARTIFACT }}"),
            _resolve_env(workflow, "${{ env.SEARXNG_IMAGE_ARTIFACT }}"),
        }
        uploads: set[str] = set()
        for step in _all_steps(jobs):
            if _UPLOAD_ACTION not in str(step.get("uses", "")):
                continue
            with_block: dict[str, Any] = step.get("with") or {}
            uploads.add(_resolve_env(workflow, str(with_block.get("name", ""))))
        # `egress-conformance` uploads its token files, which are not an image;
        # `TestEgressConformanceJob` pins that artifact's paths.
        uploads.discard(_EGRESS_TOKENS_ARTIFACT)
        assert uploads == expected, (
            f"The workflow uploads {sorted(uploads)}, expected "
            f"{sorted(expected)} — one artifact per published image, and no "
            "second copy of either."
        )


# ---------------------------------------------------------------------------
# The companion image's lane (US-004)
# ---------------------------------------------------------------------------

# A companion pre-release, needed alongside `_SEARXNG_REF` because this lane's
# pre-release test cannot be the service lane's. Every ref here contains a
# hyphen — it is in the `searxng-v` prefix — so `!contains(github.ref, '-')`
# would read every companion tag as a pre-release and `latest` would never
# move. The policy is written against the version, after the prefix comes off.
_SEARXNG_PRERELEASE_REF = "refs/tags/searxng-v0.2.0-rc"

_SEARXNG_JOBS = ("searxng-build", "searxng-smoke", "searxng-publish")
_SERVICE_IMAGE_JOBS = (
    "build-amd64",
    "secret-grep",
    "smoke",
    "smoke-arm64",
    "publish",
)

_SEARXNG_SMOKE_RUN = "uv run python searxng_smoke.py"
_SEARXNG_SMOKE_MODULE_PATH = _REPO_ROOT / "searxng_smoke.py"

# The searxng lane's own handoff: producer, and every job that must download
# and prove the identity of what it consumes.
_SEARXNG_IMAGE_CONSUMERS = ("searxng-smoke", "searxng-publish")


def _searxng_tag_rules(jobs: dict[str, Any]) -> list[str]:
    with_block: dict[str, Any] = (
        _step_using(jobs, "searxng-publish", _METADATA_ACTION).get("with") or {}
    )
    return [
        line.strip()
        for line in str(with_block.get("tags", "")).splitlines()
        if line.strip()
    ]


def _searxng_enabled_tag_rules(jobs: dict[str, Any], version: str) -> list[str]:
    """The companion tag rules whose `enable=` holds for a given version."""
    enabled: list[str] = []
    for rule in _searxng_tag_rules(jobs):
        match = re.search(r"enable=(.*)$", rule)
        if match is None or _evaluate(
            match.group(1), _SEARXNG_REF, "push", version=version
        ):
            enabled.append(rule)
    return enabled


class TestLaneCrossFire:
    """The two publish lanes are mutually exclusive, and it is machine-checked.

    The spec's edge-case list asks that a `searxng-v*` tag never trigger the
    service publish lane *and vice versa*. Both directions are asserted the
    same way US-007 established: by evaluating each job's own condition against
    each tag shape, rather than by asserting a substring is present somewhere.
    A rewritten condition that happened to keep the same words would pass a
    substring check and fail this one.
    """

    @pytest.mark.parametrize("job_name", _SERVICE_IMAGE_JOBS)
    def test_no_service_image_job_runs_on_a_companion_tag(
        self, jobs: dict[str, Any], job_name: str
    ) -> None:
        condition = jobs[job_name].get("if")
        assert condition is not None, (
            f"{job_name} has no `if:`. Every job that builds, inspects or "
            "publishes the *service* image must exclude `searxng-v*`: a "
            "companion tag ships the companion image and nothing else, so five "
            "minutes and 375 MiB of artifact storage would go on an image no "
            "job in that lane reads."
        )
        assert _evaluate(str(condition), _SEARXNG_REF, "push") is False, (
            f"{job_name} runs on {_SEARXNG_REF}. Condition was:\n{condition}"
        )

    @pytest.mark.parametrize("job_name", _SEARXNG_JOBS)
    def test_no_companion_job_runs_on_a_service_release_tag(
        self, jobs: dict[str, Any], job_name: str
    ) -> None:
        condition = jobs[job_name].get("if")
        assert condition is not None, f"{job_name} has no `if:`"
        for ref in (_RELEASE_REF, _PRERELEASE_REF):
            assert _evaluate(str(condition), ref, "push") is False, (
                f"{job_name} runs on {ref}. Condition was:\n{condition}"
            )

    @pytest.mark.parametrize("job_name", _SERVICE_IMAGE_JOBS)
    def test_service_image_jobs_still_run_on_the_events_that_matter(
        self, jobs: dict[str, Any], job_name: str
    ) -> None:
        # The cross-fire guard must not have narrowed the service lane past
        # `searxng-v*`. `publish` is excluded from the pull-request case by
        # design (a PR head is not a release candidate); the other three run.
        condition = str(jobs[job_name]["if"])
        assert _evaluate(condition, _RELEASE_REF, "push") is True
        assert _evaluate(condition, _MAIN_REF, "push") is True
        if job_name != "publish":
            assert _evaluate(condition, _PR_REF, "pull_request") is True

    @pytest.mark.parametrize("job_name", ("searxng-build", "searxng-smoke"))
    def test_the_companion_build_and_smoke_run_wherever_the_config_can_change(
        self, jobs: dict[str, Any], job_name: str
    ) -> None:
        condition = str(jobs[job_name]["if"])
        assert _evaluate(condition, _PR_REF, "pull_request") is True, (
            f"{job_name} does not run on pull requests. A PR that edits "
            "searxng/config/ must be smoked before it reaches main — that is "
            "the event where the baked config is most likely to change."
        )
        assert _evaluate(condition, _MAIN_REF, "push") is True
        assert _evaluate(condition, _SEARXNG_REF, "push") is True

    def test_the_companion_publish_fires_only_on_its_own_tags(
        self, jobs: dict[str, Any]
    ) -> None:
        condition = str(jobs["searxng-publish"]["if"])
        assert _evaluate(condition, _SEARXNG_REF, "push") is True
        assert _evaluate(condition, _SEARXNG_PRERELEASE_REF, "push") is True
        # No `main`-push publish: unlike the service image, this one changes
        # only when the pinned digest or the baked config does, so a `sha-` tag
        # per commit would be a registry full of identical images.
        assert _evaluate(condition, _MAIN_REF, "push") is False
        assert _evaluate(condition, _PR_REF, "pull_request") is False


class TestSearxngBuildJob:
    """The companion build: pinned context, no push, one asserted artifact."""

    def test_the_job_exists(self, jobs: dict[str, Any]) -> None:
        assert "searxng-build" in jobs

    def test_it_builds_the_searxng_directory_as_its_own_context(
        self, jobs: dict[str, Any]
    ) -> None:
        with_block: dict[str, Any] = (
            _step_using(jobs, "searxng-build", _BUILD_ACTION).get("with") or {}
        )
        assert str(with_block.get("context")) == "searxng", (
            f"searxng-build's context is {with_block.get('context')!r}. It must "
            "be `searxng`, not the repo root: a narrower context is what stops "
            "`COPY config/` from ever reaching anything else in the repository."
        )

    def test_it_never_pushes(self, jobs: dict[str, Any]) -> None:
        with_block: dict[str, Any] = (
            _step_using(jobs, "searxng-build", _BUILD_ACTION).get("with") or {}
        )
        assert with_block.get("push") is False, (
            "searxng-build must not push. Publishing is searxng-publish's, "
            "behind the smoke and the test lane and its own job-scoped "
            "`packages: write`."
        )
        # `outputs: type=docker` since US-004 — the longhand of `load: true`,
        # which is what can carry `rewrite-timestamp`. See the service lane.
        assert "type=docker" in str(with_block.get("outputs", "")), (
            "searxng-build must export to the local daemon — the image has to "
            "reach this runner's daemon to be saved and handed on"
        )

    def test_it_builds_only_amd64(self, jobs: dict[str, Any]) -> None:
        with_block: dict[str, Any] = (
            _step_using(jobs, "searxng-build", _BUILD_ACTION).get("with") or {}
        )
        assert str(with_block.get("platforms")) == "linux/amd64", (
            "The gated build is amd64: `load: true` cannot put a manifest list "
            "in a daemon, and the smoke runs on the runner's own architecture."
        )

    def test_it_uses_its_own_cache_scope(self, jobs: dict[str, Any]) -> None:
        with_block: dict[str, Any] = (
            _step_using(jobs, "searxng-build", _BUILD_ACTION).get("with") or {}
        )
        cache_from = str(with_block.get("cache-from", ""))
        cache_to = str(with_block.get("cache-to", ""))
        assert "scope=searxng" in cache_from and "scope=searxng" in cache_to, (
            f"searxng-build's cache is {cache_from!r} / {cache_to!r}. It cannot "
            "share `build-amd64`'s default scope: that job writes an amd64 "
            "service manifest on every run, so a shared scope would have the "
            "two images evicting each other forever (US-007's arm64 finding, "
            "in the other direction)."
        )

    def test_it_records_the_image_id_as_a_hard_failure(
        self, jobs: dict[str, Any]
    ) -> None:
        script = _run_text(jobs, "searxng-build")
        body = _if_block_body(script, "-z", "inspected")
        assert body is not None and "exit 1" in body, (
            "searxng-build must fail — not warn — when the daemon holds no "
            "image to record. There would be nothing to hand on, and every "
            "downstream identity assertion would be comparing against an empty "
            "string. (US-003's escaped mutation: a substring check over the "
            "whole script tests its vocabulary, not its control flow.)"
        )


class TestSearxngSmokeJob:
    """The blocking half gates; the advisory half reports and cannot fail it."""

    def test_the_job_exists_and_needs_the_build(self, jobs: dict[str, Any]) -> None:
        needs = jobs["searxng-smoke"].get("needs")
        needs_list = [needs] if isinstance(needs, str) else list(needs or [])
        assert needs_list == ["searxng-build"]

    def test_the_smoke_module_is_committed(self) -> None:
        assert _SEARXNG_SMOKE_MODULE_PATH.exists(), (
            "searxng_smoke.py must exist at the repo root — the job runs the "
            "committed script, not a heredoc"
        )

    def test_the_blocking_step_runs_the_committed_script(
        self, jobs: dict[str, Any]
    ) -> None:
        steps = _steps(jobs, "searxng-smoke")
        blocking = [
            step
            for step in steps
            if _SEARXNG_SMOKE_RUN in str(step.get("run", ""))
            and "--live" not in str(step.get("run", ""))
        ]
        assert len(blocking) == 1, (
            f"Expected exactly one blocking smoke step; found {len(blocking)}"
        )
        assert not blocking[0].get("continue-on-error"), (
            "The hermetic smoke is the gate. `continue-on-error` on it would "
            "leave the lane with no blocking assertion at all while still "
            "showing a green tick."
        )

    def test_the_live_probe_is_advisory(self, jobs: dict[str, Any]) -> None:
        steps = _steps(jobs, "searxng-smoke")
        live = [step for step in steps if "--live" in str(step.get("run", ""))]
        assert len(live) == 1, "Expected exactly one --live step"
        assert live[0].get("continue-on-error") is True, (
            "The live-engine probe must be non-blocking. A live third-party "
            "query inside a publish `needs:` chain reproduces the "
            "every-engine-throttled outage kit_tools/docs/GOTCHAS.md records, "
            "with a publish gate as the victim and no break-glass — round 3's "
            "critical, and the whole reason the smoke is split in two."
        )
        assert live[0].get("id") == "live", (
            "The advisory step needs an `id` so its outcome can be reported; "
            "an orange step nobody records is an orange step nobody reads."
        )

    def test_the_advisory_outcome_is_recorded(self, jobs: dict[str, Any]) -> None:
        steps = _steps(jobs, "searxng-smoke")
        reporters = [
            step
            for step in steps
            if "steps.live.outcome"
            in str(step.get("env", "")) + str(step.get("run", ""))
        ]
        assert reporters, (
            "Nothing reads `steps.live.outcome`. The advisory half only earns "
            "its place if its verdict is written down where the next pin bump "
            "will see it."
        )
        assert any(
            str(step.get("if", "")).strip() == "always()" for step in reporters
        ), (
            "The outcome report must run with `if: always()` — the case worth "
            "recording is the one where the probe failed."
        )

    def test_the_smoke_checks_out_the_repository(self, jobs: dict[str, Any]) -> None:
        # Unlike `secret-grep`, and for the same reason `smoke` does: the
        # assertions and the advisory engine list come from *this commit*.
        assert any(
            "checkout" in str(step.get("uses", ""))
            for step in _steps(jobs, "searxng-smoke")
        )

    def test_the_smoke_syncs_with_locked(self, jobs: dict[str, Any]) -> None:
        assert "uv sync --extra dev --extra cpu --locked" in _run_text(
            jobs, "searxng-smoke"
        ), (
            "Reuse the same `--locked` sync as every other lane: the smoke "
            "imports from this tree and must resolve against the pinned "
            "dependency versions"
        )

    def test_the_smoke_does_not_enumerate_its_assertions_in_bash(
        self, jobs: dict[str, Any]
    ) -> None:
        # The parallel of `test_smoke_does_not_enumerate_the_contract_in_bash`.
        # Every judgement belongs in searxng_smoke.py, where
        # tests/test_searxng_smoke.py can drive its failure branches; a copy
        # here would be a second one that nothing exercises.
        #
        # The check is on the *tools*, not on a word list. A first attempt
        # grepped the shell for "results", "429" and "limiter" and failed on
        # the advisory step's own prose ("the engines ... returned results") —
        # which is the vocabulary-versus-behaviour mistake US-003 recorded,
        # committed by the guard rather than by the thing guarded. These three
        # are what you reach for to restate an assertion in bash, and none has
        # any business in this job.
        script = _run_text(jobs, "searxng-smoke")
        for tool in ("grep", "jq", "curl"):
            assert not re.search(rf"(?:^|[\s|(]){tool}\b", script), (
                f"The searxng-smoke job's shell invokes {tool!r}. Its "
                "assertions live in searxng_smoke.py, which is covered by "
                "tests/test_searxng_smoke.py; an HTTP probe or a JSON check "
                "here would be an untested second copy of the contract."
            )

    def test_the_smoke_raises_no_permissions(self, jobs: dict[str, Any]) -> None:
        assert not jobs["searxng-smoke"].get("permissions"), (
            "searxng-smoke needs nothing beyond the top-level read-only grant"
        )


class TestSearxngPublishJob:
    """The companion publish: gated three ways, and stingy about `latest`."""

    def test_it_needs_its_build_its_smoke_and_the_test_lane(
        self, jobs: dict[str, Any]
    ) -> None:
        needs = sorted(jobs["searxng-publish"].get("needs") or [])
        assert needs == ["searxng-build", "searxng-smoke", "test"], (
            f"searxng-publish needs {needs}. `test` is the edge that matters "
            "most: the guards that stop a relaxation reaching a published "
            "companion image — no wildcard pass list, no baked secret, no "
            "header trust, engine parity with the code that queries it — are "
            "pytest tests, not workflow steps. Publishing over a red suite "
            "would publish exactly the config they exist to refuse."
        )

    def test_its_permissions_are_packages_write_and_contents_read(
        self, jobs: dict[str, Any]
    ) -> None:
        perms: dict[str, Any] = jobs["searxng-publish"].get("permissions") or {}
        assert perms == {"contents": "read", "packages": "write"}, (
            f"searxng-publish permissions are {perms}. `packages: write` to "
            "push; `contents: read` written out rather than inherited, because "
            "a job-level block REPLACES the top-level grant and checkout would "
            "otherwise 404 on a private repository. No `contents: write`: this "
            "lane creates no Release."
        )

    def test_it_creates_no_github_release(self, jobs: dict[str, Any]) -> None:
        script = _run_text(jobs, "searxng-publish")
        assert "gh release" not in script, (
            "The companion lane must not create a Release. Its changelog is "
            "upstream's, and a Release here would be an empty page asserting "
            "authorship of someone else's work. The registry tag is the "
            "artifact — and a Release would need `contents: write`, which is "
            "the permission this lane deliberately does not have."
        )

    def test_it_targets_the_companion_ghcr_repository(
        self, jobs: dict[str, Any], workflow: Any
    ) -> None:
        with_block: dict[str, Any] = (
            _step_using(jobs, "searxng-publish", _METADATA_ACTION).get("with") or {}
        )
        images = _resolve_env(workflow, str(with_block.get("images", "")))
        assert images == "ghcr.io/washingbearlabs/forage-searxng"
        assert images == images.lower(), "GHCR rejects an upper-case path component"

    def test_metadata_actions_own_latest_handling_is_off(
        self, jobs: dict[str, Any]
    ) -> None:
        with_block: dict[str, Any] = (
            _step_using(jobs, "searxng-publish", _METADATA_ACTION).get("with") or {}
        )
        assert "latest=false" in str(with_block.get("flavor", "")), (
            "`latest=auto` does roughly the right thing, and roughly is not a "
            "standard to hold the one tag whose accidental movement is a "
            "production incident to. Every rule is stated instead."
        )

    def test_a_release_version_publishes_the_alias_and_latest(
        self, jobs: dict[str, Any]
    ) -> None:
        enabled = _searxng_enabled_tag_rules(jobs, "0.1.0")
        rendered = " ".join(enabled)
        assert "{{version}}" in rendered
        assert "{{major}}.{{minor}}" in rendered
        assert "value=latest" in rendered

    def test_a_prerelease_version_moves_neither_alias_nor_latest(
        self, jobs: dict[str, Any]
    ) -> None:
        # THE trap this lane's policy exists to avoid, in both directions. The
        # service lane tests `!contains(github.ref, '-')`; copied here that is
        # *always false*, because `searxng-v` itself contains a hyphen — so
        # `latest` would never move for any release. The test is on the
        # version, and both halves are checked: a pre-release moves nothing
        # extra, and a release does move both.
        enabled = " ".join(_searxng_enabled_tag_rules(jobs, "0.2.0-rc"))
        assert "{{version}}" in enabled, "the exact version is always published"
        assert "{{major}}.{{minor}}" not in enabled, (
            "A pre-release moved the X.Y alias. Both it and `latest` are "
            "pointers consumers follow, and a release candidate is by "
            "definition something no consumer should be followed into."
        )
        assert "value=latest" not in enabled, "A pre-release moved `latest`"

    def test_the_version_is_derived_by_stripping_the_tag_prefix(
        self, jobs: dict[str, Any]
    ) -> None:
        script = _run_text(jobs, "searxng-publish")
        assert "GITHUB_REF_NAME#searxng-v" in script, (
            "`searxng-v0.1.0` is not a semver string, so metadata-action "
            "cannot parse the ref: the prefix has to come off and be handed to "
            "every tag rule as an explicit `value=`."
        )
        body = _if_block_body(script, "version", "GITHUB_REF_NAME")
        assert body is not None and "exit 1" in body, (
            "A ref that did not carry the prefix must fail the job rather than "
            "publish an image tagged with the whole ref name."
        )

    def test_it_verifies_the_published_layers_against_the_gated_ones(
        self, jobs: dict[str, Any]
    ) -> None:
        script = _run_text(jobs, "searxng-publish")
        assert "diff_ids" in script and "RootFS.Layers" in script, (
            "The amd64 leg is rebuilt from cache at publish time — a buildx "
            "multi-arch push cannot ship a `docker load`ed image — so "
            "something has to tie what reached the registry back to what the "
            "smoke executed. Diff IDs are that something: the sha256 of each "
            "layer's uncompressed tar, unaffected by a registry re-compressing "
            "blobs or a different exporter writing the config."
        )
        body = _if_block_body(script, "published_layers", "gated_layers")
        assert body is not None and "exit 1" in body, (
            "A layer mismatch must fail the job, not warn. A warning here "
            "means the tags exist, point at an ungated image, and the run is "
            "green."
        )

    def test_a_vacuous_layer_comparison_is_refused(self, jobs: dict[str, Any]) -> None:
        script = _run_text(jobs, "searxng-publish")
        body = _if_block_body(script, "gated_count", "-eq 0")
        assert body is not None and "exit 1" in body, (
            "If both sides degraded to an empty list, string equality would "
            "pass a comparison of nothing against nothing. The floor is what "
            "makes the comparison mean something."
        )

    def test_it_uses_a_separate_publish_cache_scope(self, jobs: dict[str, Any]) -> None:
        with_block: dict[str, Any] = (
            _step_using(jobs, "searxng-publish", _BUILD_ACTION).get("with") or {}
        )
        cache_to = str(with_block.get("cache-to", ""))
        cache_from = str(with_block.get("cache-from", ""))
        assert "scope=searxng-publish" in cache_to
        assert (
            "scope=searxng" in cache_from and "scope=searxng-publish" in cache_from
        ), (
            "The multi-arch publish reads both scopes and writes only its own: "
            "the gated amd64 layers come from searxng-build's scope, and the "
            "emulated arm64 layers must not evict them (US-007's finding)."
        )

    def test_attestations_are_off(self, jobs: dict[str, Any]) -> None:
        with_block: dict[str, Any] = (
            _step_using(jobs, "searxng-publish", _BUILD_ACTION).get("with") or {}
        )
        assert with_block.get("provenance") is False
        assert with_block.get("sbom") is False

    def test_the_platform_list_is_read_from_env_not_hardcoded(
        self, jobs: dict[str, Any]
    ) -> None:
        # US-007's escaped mutation, not repeated: `_resolve_env` returns a
        # non-expression unchanged, so comparing a hardcoded copy of the same
        # string to the env value passes while single-sourcing is gone. Assert
        # the expression itself.
        with_block: dict[str, Any] = (
            _step_using(jobs, "searxng-publish", _BUILD_ACTION).get("with") or {}
        )
        platforms = str(with_block.get("platforms", "")).strip()
        assert platforms == "${{ env.SEARXNG_PUBLISH_PLATFORMS }}", (
            f"searxng-publish's platforms are {platforms!r}. docs/searxng.md "
            "tells the next maintainer that the env key is the one lever for "
            "an amd64-only fallback; a second copy of the string makes that "
            "documentation false while everything stays green."
        )

    def test_the_qemu_step_follows_the_platform_list(
        self, jobs: dict[str, Any]
    ) -> None:
        qemu = _step_using(jobs, "searxng-publish", _QEMU_ACTION)
        assert "SEARXNG_PUBLISH_PLATFORMS" in str(qemu.get("if", "")), (
            "Trimming the platform list must drop the emulator with it, rather "
            "than leaving a step that silently does nothing"
        )

    def test_the_registry_login_uses_the_workflow_token(
        self, jobs: dict[str, Any]
    ) -> None:
        with_block: dict[str, Any] = (
            _step_using(jobs, "searxng-publish", _LOGIN_ACTION).get("with") or {}
        )
        assert "secrets.GITHUB_TOKEN" in str(with_block.get("password", "")), (
            "The push authenticates with the run's own scoped token. A stored "
            "PAT would be a long-lived credential in a repository about to go "
            "public, and it is not needed."
        )


class TestSearxngImageArtifactHandoff:
    """The companion lane's own producer/consumer contract, asserted."""

    @pytest.mark.parametrize("consumer", _SEARXNG_IMAGE_CONSUMERS)
    def test_upload_and_download_agree_on_the_artifact_name(
        self, jobs: dict[str, Any], workflow: Any, consumer: str
    ) -> None:
        upload: dict[str, Any] = (
            _step_using(jobs, "searxng-build", _UPLOAD_ACTION).get("with") or {}
        )
        download: dict[str, Any] = (
            _step_using(jobs, consumer, _DOWNLOAD_ACTION).get("with") or {}
        )
        uploaded = _resolve_env(workflow, str(upload.get("name", "")))
        downloaded = _resolve_env(workflow, str(download.get("name", "")))
        assert uploaded and uploaded == downloaded, (
            f"searxng-build uploads {uploaded!r} but {consumer} downloads "
            f"{downloaded!r}"
        )

    @pytest.mark.parametrize("consumer", _SEARXNG_IMAGE_CONSUMERS)
    def test_the_consumer_asserts_the_loaded_identity(
        self, jobs: dict[str, Any], consumer: str
    ) -> None:
        script = _run_text(jobs, consumer)
        assert "docker load" in script, (
            f"{consumer} must load the artifact rather than rebuild. `needs:` "
            "is an ordering edge, not a shared Docker daemon: a rebuild would "
            "be a different image with the same Dockerfile."
        )
        body = _if_block_body(script, "loaded", "recorded")
        assert body is not None and "exit 1" in body, (
            f"{consumer} must FAIL on an identity mismatch, not warn. A "
            "warning leaves it acting on an image nothing gated."
        )

    @pytest.mark.parametrize("consumer", _SEARXNG_IMAGE_CONSUMERS)
    def test_the_consumer_reads_the_files_the_producer_uploads(
        self, jobs: dict[str, Any], consumer: str
    ) -> None:
        script = _run_text(jobs, consumer)
        for key in ("SEARXNG_IMAGE_TARBALL", "SEARXNG_IMAGE_ID_FILE"):
            assert key in script, (
                f"{consumer} never reads ${{{{ env.{key} }}}}; both halves of "
                "the handoff must come from the same single-sourced names"
            )

    def test_the_two_lanes_do_not_share_an_artifact(
        self, jobs: dict[str, Any], workflow: Any
    ) -> None:
        env_block: dict[str, Any] = workflow.get("env") or {}
        assert env_block["IMAGE_ARTIFACT"] != env_block["SEARXNG_IMAGE_ARTIFACT"]
        assert env_block["IMAGE_REF"] != env_block["SEARXNG_IMAGE_REF"]
        assert env_block["IMAGE_NAME"] != env_block["SEARXNG_IMAGE_NAME"]

    def test_the_companion_lane_never_touches_the_service_artifact(
        self, jobs: dict[str, Any]
    ) -> None:
        # The failure this prevents is quiet: a copy-paste from `smoke` that
        # leaves `IMAGE_ARTIFACT` in place downloads the *service* image, and
        # the identity assert then compares it against a file that is not
        # there. Better to fail here than to debug that at 375 MiB a run.
        for job_name in _SEARXNG_JOBS:
            script = _run_text(jobs, job_name)
            for step in _steps(jobs, job_name):
                with_block: dict[str, Any] = step.get("with") or {}
                script += str(with_block.get("name", ""))
            assert "env.IMAGE_ARTIFACT" not in script, (
                f"{job_name} references the service image artifact"
            )
            assert "${IMAGE_REF}" not in script, (
                f"{job_name} references the service image ref"
            )


# ---------------------------------------------------------------------------
# The hermeticity canary the test lane depends on
# ---------------------------------------------------------------------------

_CANARY_PATH = _REPO_ROOT / "tests" / "test_hermeticity.py"
_CONFTEST_PATH = _REPO_ROOT / "tests" / "conftest.py"
_SKIP_MARK_RE = re.compile(r"pytest\.mark\.(skip|skipif|xfail)\b")
_DISABLE_SOCKET_RE = re.compile(r"disable_socket\(\s*allow_unix_socket\s*=\s*True\s*\)")


class TestHermeticityCanaryIsEnforced:
    """The canary must be committed, executing, and backed by a live guard.

    These assertions deliberately live in *this* module rather than in
    ``tests/test_hermeticity.py``: a canary can assert anything it likes about
    the socket guard, but it cannot notice its own module being skipped. Run
    from here, a `pytestmark = pytest.mark.skip` on the canary still turns the
    suite red.
    """

    def test_canary_module_is_committed(self) -> None:
        assert _CANARY_PATH.exists(), (
            "tests/test_hermeticity.py must exist — the suite's hermeticity is "
            "enforced by an autouse fixture, and deleting that fixture produces "
            "no failure unless something asserts on it"
        )

    def test_canary_asserts_the_block_is_active(self) -> None:
        source = _CANARY_PATH.read_text()
        assert "SocketBlockedError" in source and "pytest.raises" in source, (
            "The canary must assert that a socket attempt raises "
            "SocketBlockedError; anything weaker is documentation"
        )

    def test_canary_is_not_skipped(self) -> None:
        source = _CANARY_PATH.read_text()
        marks = sorted(set(_SKIP_MARK_RE.findall(source)))
        assert marks == [], (
            f"The canary carries {marks} markers. A skipped canary is worse "
            "than no canary: the suite stays green while the hermeticity "
            "invariant is unguarded."
        )

    def test_conftest_still_installs_the_autouse_socket_guard(self) -> None:
        source = _CONFTEST_PATH.read_text()
        assert "autouse=True" in source, (
            "The socket guard must stay autouse — an opt-in guard protects only "
            "the tests that remember to ask for it"
        )
        assert _DISABLE_SOCKET_RE.search(source), (
            "tests/conftest.py must call disable_socket(allow_unix_socket=True): "
            "blocked network, Unix sockets kept for asyncio's self-pipe"
        )


# ---------------------------------------------------------------------------
# Job graph
# ---------------------------------------------------------------------------


class TestJobGraph:
    """`needs:` edges must be real — an undefined one invalidates the file."""

    def test_no_needs_references_an_undefined_job(self, jobs: dict[str, Any]) -> None:
        defined = set(jobs)
        for name, job in jobs.items():
            needs = job.get("needs", [])
            needs_list = [needs] if isinstance(needs, str) else list(needs)
            missing = sorted(set(needs_list) - defined)
            assert missing == [], (
                f"Job {name!r} needs undefined job(s) {missing}. Jobs arrive "
                "across several stories; a forward reference makes GitHub "
                "reject the whole workflow, not just that job."
            )


_MAIN_ONLY_CACHE_TO = re.compile(
    r"^\$\{\{\s*(?P<cond>.+?)\s*&&\s*'(?P<value>[^']+)'\s*\|\|\s*''\s*\}\}$"
)
_EVERY_BUILD_JOB = ("build-amd64", "publish", "searxng-build", "searxng-publish")


class TestActionsStorageFootprint:
    """The workflow's share of the org's Actions storage stays small.

    Measured 2026-09-28: 334 caches / 7.1 GB, almost all 268 MB buildkit blobs
    duplicated across refs/heads/main and every refs/pull/N/merge, because
    GitHub isolates caches per ref and every PR run wrote its own copy. A PR
    can already read main's entries, so the per-run build jobs write only from
    a push to main.
    """

    @pytest.mark.parametrize("job", ["build-amd64", "searxng-build"])
    def test_the_per_run_builds_write_cache_from_main_pushes_only(
        self, jobs: dict[str, Any], job: str
    ) -> None:
        with_block: dict[str, Any] = (
            _step_using(jobs, job, _BUILD_ACTION).get("with") or {}
        )
        cache_to = str(with_block.get("cache-to", "")).strip()
        match = _MAIN_ONLY_CACHE_TO.match(cache_to)
        assert match, (
            f"{job} cache-to must be `<condition> && '<cache>' || ''`; got {cache_to!r}"
        )
        condition, value = match["cond"], match["value"]
        assert _evaluate(condition, "refs/heads/main", "push")
        for ref, event in (
            ("refs/pull/7/merge", "pull_request"),
            ("refs/tags/v9.9.9", "push"),
            ("refs/heads/feature", "push"),
        ):
            assert not _evaluate(condition, ref, event), (
                f"{job} would write cache on {event} {ref}: GitHub isolates caches "
                "per ref, so that write duplicates main's blobs instead of sharing "
                "them."
            )
        assert "type=gha" in value and "mode=min" in value, (
            f"{job} writes {value!r}. The Dockerfiles are single-stage, so mode=max "
            "adds no layers worth keeping and mode=min is the smaller footprint."
        )
        assert "type=gha" in str(with_block.get("cache-from", "")), (
            f"{job} must still read the cache: PR runs reuse main's layers."
        )

    @pytest.mark.parametrize("job", _EVERY_BUILD_JOB)
    def test_no_build_record_artifact_is_uploaded(
        self, jobs: dict[str, Any], job: str
    ) -> None:
        env: dict[str, Any] = _step_using(jobs, job, _BUILD_ACTION).get("env") or {}
        assert str(env.get("DOCKER_BUILD_RECORD_UPLOAD", "")).lower() == "false", (
            f"{job}'s build-push step uploads a `.dockerbuild` record artifact "
            "(90-day default retention). DOCKER_BUILD_RECORD_UPLOAD=false turns it off."
        )

    @pytest.mark.parametrize(
        ("job", "tarball_var"),
        [("build-amd64", "IMAGE_TARBALL"), ("searxng-build", "SEARXNG_IMAGE_TARBALL")],
    )
    def test_the_image_tarball_is_zstd_and_uploaded_once(
        self, workflow: Any, jobs: dict[str, Any], job: str, tarball_var: str
    ) -> None:
        tarball = str(workflow["env"][tarball_var])
        assert tarball.endswith(".tar.zst"), f"{tarball_var} is {tarball!r}"
        assert "zstd -T0" in _run_text(jobs, job)
        upload_withs: list[dict[str, Any]] = []
        for step in _steps(jobs, job):
            if _UPLOAD_ACTION not in str(step.get("uses", "")):
                continue
            with_block: dict[str, Any] = step.get("with") or {}
            if f"env.{tarball_var}" in str(with_block.get("path", "")):
                upload_withs.append(with_block)
        assert len(upload_withs) == 1, (
            f"{job} uploads the tarball {len(upload_withs)} times"
        )
        assert upload_withs[0].get("retention-days") == 1

    def test_no_consumer_still_gunzips(self, jobs: dict[str, Any]) -> None:
        offenders = [name for name in jobs if "gunzip" in _run_text(jobs, name)]
        assert offenders == [], f"{offenders} still gunzip a tarball that is now zstd"


_SETUP_UV = "astral-sh/setup-uv"

# `forage-inference-backends` US-005: budgets for the ~3 GB amd64 dependency layer.
_IMAGE_JOBS = ["build-amd64", "secret-grep", "smoke", "egress-conformance", "publish"]
# Initial values, set before the larger image existed. After the PR's first
# green run each is re-pinned to ceil(1.5 x measured) (CI_CD.md, "Timeout and
# cache budgets"); change the number here and in ci.yml together.
_TIMEOUT_MINUTES = {
    "build-amd64": 90,
    "secret-grep": 45,
    "smoke": 45,
    "egress-conformance": 45,
    "publish": 90,
}
_MIN_FREE_KB = 20 * 1024 * 1024


class TestImageJobBudgets:
    """Disk, timeout and cache budgets for the larger image (US-005)."""

    @pytest.mark.parametrize("job", _IMAGE_JOBS)
    def test_every_image_job_frees_and_asserts_20_gib(
        self, jobs: dict[str, Any], job: str
    ) -> None:
        steps = [
            step
            for step in _steps(jobs, job)
            if step.get("name") == "Free runner disk space"
        ]
        assert len(steps) == 1, f"{job} needs exactly one disk-free step"
        run = str(steps[0]["run"])
        assert "rm -rf /usr/share/dotnet" in run
        assert "df --output=avail" in run
        assert str(_MIN_FREE_KB) in run, f"{job} must assert >= 20 GiB free"
        assert "exit 1" in run
        names = [step.get("name") for step in _steps(jobs, job)]
        consumers = [n for n in names if n and ("Load the image" in n or "Build" in n)]
        assert names.index("Free runner disk space") < names.index(consumers[0]), (
            f"{job} must free disk before it loads or builds"
        )

    @pytest.mark.parametrize("job", _IMAGE_JOBS)
    def test_timeouts_are_pinned(self, jobs: dict[str, Any], job: str) -> None:
        assert jobs[job]["timeout-minutes"] == _TIMEOUT_MINUTES[job]

    def test_publish_timeout_covers_a_two_architecture_rebuild(
        self, jobs: dict[str, Any]
    ) -> None:
        assert jobs["publish"]["timeout-minutes"] >= 90

    def test_the_cache_decision_covers_both_scopes(self, jobs: dict[str, Any]) -> None:
        """Decision (CI_CD.md): both scopes are kept unchanged.

        Projected: build-amd64 mode=min ~3.2 GB + publish mode=max (amd64 ~3.2 GB
        + arm64 ~0.4 GB) ~3.6 GB = ~6.8 GB, under 80% (8 GB) of the 10 GB GHA
        limit. The Dockerfile is single-stage, so mode=max adds no layers over
        mode=min. Re-decide from the measured figure after the first main run.
        """
        build: dict[str, Any] = (
            _step_using(jobs, "build-amd64", _BUILD_ACTION).get("with") or {}
        )
        assert "mode=min" in str(build.get("cache-to"))
        publish: dict[str, Any] = (
            _step_using(jobs, "publish", _BUILD_ACTION).get("with") or {}
        )
        assert str(publish.get("cache-to")).strip() == "type=gha,mode=max,scope=publish"


class TestUvCacheIsSavedFromMainOnly:
    """setup-uv restores its cache on every run but saves it only from main.

    Measured on PR #35: with the buildkit cache confined to main, the one entry a
    PR run still wrote was setup-uv's ~245 MB cache on its own refs/pull/N/merge
    ref, which no other ref can read.
    """

    def test_every_setup_uv_step_saves_from_main_pushes_only(
        self, jobs: dict[str, Any]
    ) -> None:
        seen = 0
        for name in jobs:
            for step in _steps(jobs, name):
                if _SETUP_UV not in str(step.get("uses", "")):
                    continue
                seen += 1
                with_block: dict[str, Any] = step.get("with") or {}
                save = str(with_block.get("save-cache", ""))
                assert save, f"{name}: setup-uv has no save-cache condition"
                assert _evaluate(save, "refs/heads/main", "push"), name
                for ref, event in (
                    ("refs/pull/7/merge", "pull_request"),
                    ("refs/tags/v9.9.9", "push"),
                ):
                    assert not _evaluate(save, ref, event), (
                        f"{name}: setup-uv would save cache on {event} {ref}"
                    )
        assert seen >= 5, f"expected every setup-uv step to be checked; saw {seen}"


# ---------------------------------------------------------------------------
# The egress-conformance job (forage-egress-packaging US-006)
# ---------------------------------------------------------------------------

_EGRESS_JOB = "egress-conformance"
_STANDIN_MODULE = "python3 -E -s -m scripts.egress_conformance."

# The step order. Each entry is a substring of exactly one step's `run:` or
# `uses:`, in the order the steps must appear.
_EGRESS_STEP_ORDER = (
    "df --output=avail",
    "actions/checkout@",
    "actions/download-artifact@",
    "docker image inspect",
    "stat -c",
    "up -d --wait",  # the first boot
    "up -d --wait",  # the idempotent second boot
    "check_api_health --probe",
    "run --rm -T standin >",
    "check_api_health",
    "check_tokens",
    "actions/upload-artifact@",
    "filter_logs",
    "down -v",
)


def _egress_step_index(steps: list[dict[str, Any]], marker: str, start: int) -> int:
    for index in range(start, len(steps)):
        if marker in f"{steps[index].get('run', '')}{steps[index].get('uses', '')}":
            return index
    raise AssertionError(f"no step at or after #{start} contains {marker!r}")


class TestEgressConformanceJob:
    """The job that boots the conformance topology from the candidate image."""

    def test_job_exists_and_follows_the_build(self, jobs: dict[str, Any]) -> None:
        assert _EGRESS_JOB in jobs
        needs = jobs[_EGRESS_JOB].get("needs", [])
        needs_list = [needs] if isinstance(needs, str) else list(needs)
        assert "build-amd64" in needs_list

    def test_job_carries_smokes_cross_fire_guard(self, jobs: dict[str, Any]) -> None:
        assert jobs[_EGRESS_JOB]["if"] == jobs["smoke"]["if"]

    def test_job_pins_actions_scopes_permissions_and_times_out(
        self, jobs: dict[str, Any]
    ) -> None:
        job = jobs[_EGRESS_JOB]
        assert job["timeout-minutes"] == 45
        assert job["permissions"] == {"contents": "read"}
        assert job["runs-on"] == "ubuntu-latest"
        for step in _steps(jobs, _EGRESS_JOB):
            if "uses" in step:
                assert _PINNED_USES_RE.search(f"uses: {step['uses']}  # v1.0.0") or (
                    _SHA_RE.match(str(step["uses"]).split("@")[-1])
                ), f"unpinned action {step['uses']!r}"
        assert _SECRET_REF_RE.search(str(job)) is None

    def test_job_reuses_smokes_setup_steps(self, jobs: dict[str, Any]) -> None:
        for name in (
            "Free runner disk space",
            "Checkout",
            "Download the image artifact",
            "Load the image and assert it is the one build-amd64 built",
        ):
            assert any(s.get("name") == name for s in _steps(jobs, _EGRESS_JOB)), name
        checkout = _step_using(jobs, _EGRESS_JOB, "actions/checkout")
        assert checkout["with"]["persist-credentials"] is False
        free = _step_named(jobs, _EGRESS_JOB, "Free runner disk space")
        assert str(_MIN_FREE_KB) in str(free["run"])
        load = _step_named(
            jobs,
            _EGRESS_JOB,
            "Load the image and assert it is the one build-amd64 built",
        )
        for token in ("IMAGE_ID_FILE", "docker load", "docker image inspect"):
            assert token in str(load["run"])
        assert _step_using(jobs, _EGRESS_JOB, _DOWNLOAD_ACTION)

    def test_job_never_builds_an_image(self, jobs: dict[str, Any]) -> None:
        assert _BUILD_ACTION not in str(jobs[_EGRESS_JOB])
        assert "docker build" not in _run_text(jobs, _EGRESS_JOB)

    def test_job_env_names_the_compose_project(self, jobs: dict[str, Any]) -> None:
        env: dict[str, Any] = jobs[_EGRESS_JOB]["env"]
        assert env["COMPOSE_FILE"] == "scripts/egress_conformance/compose.yml"
        assert env["COMPOSE_PROJECT_NAME"] == "egress-conformance"
        assert env["FORAGE_EGRESS_IMAGE"] == "forage:ci"

    def test_no_step_repeats_the_compose_file_or_the_image_variable(
        self, jobs: dict[str, Any]
    ) -> None:
        for line in _run_lines(jobs, _EGRESS_JOB):
            assert not re.search(r"docker compose\b.*\s-f\s", line), line
            assert "FORAGE_EGRESS_IMAGE=" not in line, line
        for step in _steps(jobs, _EGRESS_JOB):
            assert "FORAGE_EGRESS_IMAGE" not in (step.get("env") or {})

    def test_every_multi_command_run_sets_pipefail(self, jobs: dict[str, Any]) -> None:
        for step in _steps(jobs, _EGRESS_JOB):
            run = str(step.get("run", ""))
            commands = [ln for ln in run.splitlines() if ln.strip()]
            if len(commands) > 1:
                assert "set -euo pipefail" in run, step.get("name")

    def test_steps_run_in_the_specified_order(self, jobs: dict[str, Any]) -> None:
        steps = _steps(jobs, _EGRESS_JOB)
        cursor = 0
        for marker in _EGRESS_STEP_ORDER:
            cursor = _egress_step_index(steps, marker, cursor) + 1

    def test_image_directory_check_uses_explicit_paths(
        self, jobs: dict[str, Any]
    ) -> None:
        step = _step_named(jobs, _EGRESS_JOB, "Image directories and the non-owner uid")
        run = str(step["run"])
        assert "*" not in run
        assert "--entrypoint sh" in run
        assert 'stat -c "%U %g %a %n"' in run
        for path in (
            "/run/forage/egress",
            "/run/forage/egress-registry",
            "/run/forage/egress-admin",
            "/run/forage/egress-key",
        ):
            assert f" {path}" in run
        assert "--user 4000:4000" in run
        assert "import egress.registry_client" in run

    def test_the_topology_boots_twice_and_the_stand_ins_stay_off(
        self, jobs: dict[str, Any]
    ) -> None:
        boots = [
            s
            for s in _steps(jobs, _EGRESS_JOB)
            if str(s.get("run", "")).startswith("docker compose up -d --wait")
        ]
        assert len(boots) == 2
        assert boots[0]["run"] == boots[1]["run"]
        assert "--profile" not in str(boots[0]["run"])

    def test_both_stand_ins_run_under_their_profile(self, jobs: dict[str, Any]) -> None:
        run = str(_step_named(jobs, _EGRESS_JOB, "Run the stand-ins")["run"])
        assert (
            "docker compose --profile standin run --rm -T standin > tokens-standin.txt"
            in run
        )
        assert (
            "docker compose --profile standin run --rm -T standin-nogroup"
            " > tokens-nogroup.txt" in run
        )

    def test_api_health_pipes_the_apis_own_health_body(
        self, jobs: dict[str, Any]
    ) -> None:
        run = str(_step_named(jobs, _EGRESS_JOB, "api-health")["run"])
        assert (
            "docker compose exec -T api curl -fsS http://127.0.0.1:8020/health"
            f" | {_STANDIN_MODULE}check_api_health" in run
        )

    def test_the_completeness_check_covers_all_three_files(
        self, jobs: dict[str, Any]
    ) -> None:
        run = str(
            _step_named(
                jobs, _EGRESS_JOB, "Check every case reported once, from its source"
            )["run"]
        )
        assert run == (
            f"{_STANDIN_MODULE}check_tokens tokens-standin.txt tokens-nogroup.txt"
            " tokens-api.txt"
        )
        assert _SETUP_UV not in str(jobs[_EGRESS_JOB])

    def test_every_runner_side_python_uses_e_s_and_never_i(
        self, jobs: dict[str, Any]
    ) -> None:
        for line in _run_lines(jobs, _EGRESS_JOB):
            if "python3" in line and "scripts.egress_conformance" in line:
                assert "python3 -E -s -m scripts.egress_conformance." in line, line
                assert " -I" not in line

    def test_upload_is_always_and_tokens_only(self, jobs: dict[str, Any]) -> None:
        uploads = [
            s
            for s in _steps(jobs, _EGRESS_JOB)
            if _UPLOAD_ACTION in str(s.get("uses", ""))
        ]
        assert len(uploads) == 1
        assert uploads[0]["if"] == "always()"
        paths = [
            p.strip() for p in str(uploads[0]["with"]["path"]).splitlines() if p.strip()
        ]
        assert paths == ["tokens-*.txt"]
        assert uploads[0]["with"]["name"] == _EGRESS_TOKENS_ARTIFACT

    def test_diagnostics_run_on_failure_and_only_print_the_vocabulary(
        self, jobs: dict[str, Any]
    ) -> None:
        step = _step_named(jobs, _EGRESS_JOB, "Diagnostics on failure")
        assert step["if"] == "failure()"
        run = str(step["run"])
        assert "docker compose ps -a" in run
        assert run.count("--no-log-prefix --no-color") == 2
        assert run.count(f"{_STANDIN_MODULE}filter_logs") == 2
        for proxy in ("proxy-a", "proxy-b"):
            assert f"--no-color {proxy} |" in run
        for forbidden in ("registry.key", "egress-key", "cat ", "exec ", "docker cp"):
            assert forbidden not in run, forbidden

    def test_teardown_is_always_and_removes_volumes(self, jobs: dict[str, Any]) -> None:
        step = _step_named(jobs, _EGRESS_JOB, "Tear the topology down")
        assert step["if"] == "always()"
        assert step["run"] == "docker compose down -v"
        assert _steps(jobs, _EGRESS_JOB)[-1] is step

    def test_the_arm64_gap_is_stated_beside_smoke_arm64(self, raw: str) -> None:
        prose = _comment_prose(raw)
        assert "arm64 conformance is a known gap" in prose
