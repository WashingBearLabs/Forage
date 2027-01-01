"""The conformance registry, runner and completeness rule (hermetic).

The cases run against an in-process proxy; the controls are test-side
substitutes that must turn named cases to ``fail:``. Container-only cases get
fixture tests of their check logic.

test_mapping:
  scripts/egress_conformance/registry.py: tests/test_egress_conformance.py
  scripts/egress_conformance/cases.py: tests/test_egress_conformance.py
  scripts/egress_conformance/standin.py: tests/test_egress_conformance.py
  scripts/egress_conformance/check_tokens.py: tests/test_egress_conformance.py
  scripts/egress_conformance/netns.py: tests/test_egress_conformance.py
  scripts/egress_conformance/filter_logs.py: tests/test_egress_conformance.py
  scripts/egress_conformance/check_api_health.py: tests/test_egress_conformance.py
"""

from __future__ import annotations

import ast
import asyncio
import dataclasses
import io
import json
import os
import subprocess
import sys
from collections.abc import Callable
from ipaddress import ip_address
from pathlib import Path

import pytest

from egress.logs import LOG_FORMATS
from egress.registry import RegistryServer
from egress.registry_client import EgressRegistryClient
from egress.registry_protocol import REGISTRY_REASONS, SessionCredential
from egress.session_auth import SessionAuthenticator, SessionConnections
from egress.tokens import REFUSAL_TOKENS
from egress.types import Allowed, Pinned
from pipeline.session_policy import SessionPolicy
from scripts.egress_conformance import (
    check_api_health,
    check_tokens,
    filter_logs,
    netns,
    registry,
    standin,
)
from scripts.egress_conformance.cases import (
    CHALLENGE,
    SESSION_DENIED_HOST,
    Conformance,
    Endpoints,
    Head,
    evaluate_allowlist_invalid,
    evaluate_group_isolation,
    parse_head,
    run_cases,
    token_line,
)
from tests.egress_conformance_support import (
    KEY,
    LAN_ADDRESS,
    conformance_proxy,
    stub_proxy,
)
from tests.egress_helpers import AllowAllContext

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = ROOT / "scripts" / "egress_conformance"

# Not run in-process: they need a container (namespace, groups) or a second proxy.
CONTAINER_ONLY = frozenset({"no-route", "allowlist-invalid"})
IN_PROCESS = tuple(
    name for name in registry.owned_by("standin") if name not in CONTAINER_ONLY
)

ADDRESS_AND_DENIED = frozenset(
    {
        "loopback-refused",
        "localhost-refused",
        "mapped-loopback-refused",
        "metadata-refused",
        "metadata-name-refused",
        "link-local-refused",
        "unspecified-refused",
        "multicast-refused",
        "bad-port",
        "denied-operator",
        "denied-session",
    }
)


async def run_in_process(endpoints: Endpoints) -> dict[str, str]:
    """Run the in-process cases; map each case to its token line."""
    lines = await run_cases(Conformance(endpoints).cases(), IN_PROCESS)
    return {line.split(":")[1]: line for line in lines}


def failed(lines: dict[str, str]) -> set[str]:
    return {name for name, line in lines.items() if line.startswith("fail:")}


# -- the registry ----------------------------------------------------------


def test_the_registry_has_exactly_the_24_cases() -> None:
    assert len(registry.CASES) == 24
    assert len(set(registry.CASE_NAMES)) == 24
    assert {case.source for case in registry.CASES} == set(registry.SOURCES)
    assert registry.owned_by("nogroup") == ("group-isolation",)
    assert registry.owned_by("api") == ("api-health",)
    assert len(registry.owned_by("standin")) == 22


def test_every_expected_token_is_in_the_sibling_vocabularies() -> None:
    for case in registry.CASES:
        if case.token is None:
            continue
        if case.name == "replay":
            assert case.token in REGISTRY_REASONS
        else:
            assert case.token in REFUSAL_TOKENS, case.name
        assert case.token != "session_denied"
    assert [c.name for c in registry.CASES if c.status == 407] == ["no-credential-407"]


@pytest.mark.parametrize("name", IN_PROCESS)
async def test_each_in_process_case_is_ok_against_the_real_proxy(
    short_socket_dir: Path, name: str
) -> None:
    async with conformance_proxy(short_socket_dir) as endpoints:
        lines = await run_cases(Conformance(endpoints).cases(), (name,))
    assert lines == [f"ok:{name}"]


# -- the controls ----------------------------------------------------------


async def test_a_permissive_stub_fails_every_case_decided_on_the_proxy_socket(
    short_socket_dir: Path,
) -> None:
    async with (
        conformance_proxy(short_socket_dir, timeout=1.0) as real,
        stub_proxy(short_socket_dir / "stub.sock", refuse=False) as sock,
    ):
        endpoints = dataclasses.replace(real, proxy_sock=sock)
        lines = await run_in_process(endpoints)
    decided_on_proxy_socket = set(IN_PROCESS) - {
        "private-allowed",
        "plain-allowed",
        "replay",
        "background-refused",
    }
    assert failed(lines) == decided_on_proxy_socket
    assert {"not-tls", "use-connect", "no-credential-407", "bad-credential"} <= failed(
        lines
    )
    assert "revoked" in failed(lines)


async def test_a_refuse_all_stub_fails_the_allowed_cases(
    short_socket_dir: Path,
) -> None:
    async with (
        conformance_proxy(short_socket_dir, timeout=1.0) as real,
        stub_proxy(short_socket_dir / "stub.sock", refuse=True) as sock,
    ):
        endpoints = dataclasses.replace(real, proxy_sock=sock)
        lines = await run_in_process(endpoints)
    # A stub that says 403 to everything cannot also say the right token for each
    # refusal case, so those fail too; the two allowed cases are the ones it exists
    # to turn red.
    assert {"private-allowed", "plain-allowed"} <= failed(lines)
    assert lines["private-allowed"] == "fail:private-allowed:403:denied_host"
    assert "replay" not in failed(lines)
    assert "background-refused" not in failed(lines)


async def _allow_everything(
    raw_host: str, port: int, *args: object, **kwargs: object
) -> Allowed:
    del args, kwargs
    return Allowed(host=raw_host, pin=Pinned(ip_address(LAN_ADDRESS), port, 0))


async def test_decide_always_allowing_fails_the_destination_cases(
    short_socket_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("egress.server.decide", _allow_everything)
    async with conformance_proxy(short_socket_dir, timeout=1.0) as endpoints:
        lines = await run_in_process(endpoints)
    assert failed(lines) == ADDRESS_AND_DENIED


async def test_an_authenticator_that_accepts_everything_fails_the_credential_cases(
    short_socket_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def accept(self: SessionAuthenticator, headers: object) -> AllowAllContext:
        del self, headers
        context = AllowAllContext()
        context.denied_hosts = frozenset({SESSION_DENIED_HOST})
        return context

    monkeypatch.setattr(SessionAuthenticator, "authenticate", accept)
    async with conformance_proxy(short_socket_dir, timeout=1.0) as endpoints:
        lines = await run_in_process(endpoints)
    assert failed(lines) == {"no-credential-407", "bad-credential", "revoked"}


async def test_a_nonce_store_that_accepts_duplicates_fails_replay(
    short_socket_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def accept_duplicates(self: RegistryServer, nonce: str, ts: int) -> None:
        del self, nonce, ts

    monkeypatch.setattr(RegistryServer, "_take_nonce", accept_duplicates)
    async with conformance_proxy(short_socket_dir, timeout=1.0) as endpoints:
        lines = await run_in_process(endpoints)
    assert failed(lines) == {"replay"}


async def test_a_revoke_that_aborts_nothing_fails_the_tunnel_close_check(
    short_socket_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_abort(self: SessionConnections, session_id: str) -> int:
        del self, session_id
        return 0

    monkeypatch.setattr(SessionConnections, "abort_and_wait", no_abort)
    async with conformance_proxy(short_socket_dir, timeout=0.5) as endpoints:
        lines = await run_in_process(endpoints)
    assert failed(lines) == {"revoked"}
    assert lines["revoked"] == "fail:revoked:tunnel_open"


# -- the stand-in ----------------------------------------------------------


def _standin_args(endpoints: Endpoints, root: Path) -> list[str]:
    return [
        "--proxy-sock",
        endpoints.proxy_sock,
        "--background-sock",
        endpoints.background_sock,
        "--registry-sock",
        endpoints.registry_sock,
        "--key-file",
        str(root / "registry.key"),
    ]


async def test_the_standin_exits_zero_when_a_case_failed_and_prints_no_secret(
    short_socket_dir: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secrets: list[str] = []
    original = EgressRegistryClient.register

    async def spy(
        self: EgressRegistryClient, snapshot: SessionPolicy, lease_seconds: int
    ) -> SessionCredential:
        credential = await original(self, snapshot, lease_seconds)
        secrets.append(credential.secret)
        return credential

    monkeypatch.setattr(EgressRegistryClient, "register", spy)
    async with conformance_proxy(short_socket_dir, timeout=1.0) as endpoints:
        args = _standin_args(endpoints, short_socket_dir)
        # No second proxy is configured, so allowlist-invalid fails by design.
        code = await asyncio.to_thread(standin.main, args)
    out = capsys.readouterr()
    assert code == 0
    lines = out.out.splitlines()
    assert len(lines) == len(registry.owned_by("standin"))
    assert "fail:allowlist-invalid:not_configured" in lines
    assert secrets
    for text in (out.out, out.err):
        assert KEY.decode() not in text
        assert all(secret not in text for secret in secrets)


def test_the_standin_exits_one_when_it_cannot_print_every_line(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert standin.main(["--no-such-flag"]) == 1
    assert capsys.readouterr().out == ""


def test_a_case_that_raises_prints_fail_internal() -> None:
    async def boom() -> str | None:
        raise RuntimeError("secret detail")

    async def fine() -> str | None:
        return None

    lines = asyncio.run(run_cases({"a": boom, "b": fine}))
    assert lines == ["fail:a:internal", "ok:b"]


# -- container-only check logic --------------------------------------------


def _net_tree(
    root: Path,
    ifaces: dict[str, str],
    *,
    route4: str = "Iface\tDestination\n",
    route6: str = "",
    inet6: str = "",
) -> tuple[Path, Path, Path, Path]:
    sys_net = root / "net"
    sys_net.mkdir()
    for name, state in ifaces.items():
        (sys_net / name).mkdir()
        (sys_net / name / "operstate").write_text(state + "\n")
    (sys_net / "bonding_masters").write_text("")
    (root / "route").write_text(route4)
    (root / "ipv6_route").write_text(route6)
    (root / "if_inet6").write_text(inet6)
    return sys_net, root / "route", root / "ipv6_route", root / "if_inet6"


def _no_route(
    paths: tuple[Path, Path, Path, Path],
    ipv4: Callable[[str], str | None] = lambda name: None,
) -> str | None:
    sys_net, route, route6, inet6 = paths
    return netns.check_no_route(sys_net, route, route6, if_inet6=inet6, ipv4=ipv4)


_TUNNELS = {"lo": "unknown", "tunl0": "down", "gre0": "down", "sit0": "down"}


def test_no_route_passes_on_down_addressless_tunnel_devices(tmp_path: Path) -> None:
    assert _no_route(_net_tree(tmp_path, _TUNNELS)) is None


def test_no_route_fails_on_an_up_interface(tmp_path: Path) -> None:
    assert _no_route(_net_tree(tmp_path, {**_TUNNELS, "eth0": "up"})) == "up:eth0"


def test_no_route_fails_on_an_addressed_interface(tmp_path: Path) -> None:
    paths = _net_tree(tmp_path, _TUNNELS)
    assert _no_route(paths, lambda n: "10.0.0.2" if n == "tunl0" else None) == (
        "address:tunl0"
    )


def test_no_route_fails_on_an_ipv6_address(tmp_path: Path) -> None:
    inet6 = "fe80" + "0" * 28 + " 02 40 20 80 sit0\n"
    result = _no_route(_net_tree(tmp_path, _TUNNELS, inet6=inet6))
    assert result == "address:sit0"


def test_no_route_fails_on_an_ipv4_route_row(tmp_path: Path) -> None:
    paths = _net_tree(tmp_path, _TUNNELS, route4="Iface\tDestination\neth0\t00000000\n")
    assert _no_route(paths) == "route4"


def test_no_route_fails_on_an_ipv6_route_row_but_not_on_lo(tmp_path: Path) -> None:
    lo = "0" * 32 + " 80 " + "0" * 32 + " 00 " + "0" * 32 + " 00 00 01 lo\n"
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    assert _no_route(_net_tree(tmp_path / "a", _TUNNELS, route6=lo)) is None
    eth = lo.replace(" lo\n", " eth0\n")
    assert _no_route(_net_tree(tmp_path / "b", _TUNNELS, route6=eth)) == "route6"


def test_no_route_fails_closed_when_a_table_is_unreadable(tmp_path: Path) -> None:
    sys_net, route, route6, inet6 = _net_tree(tmp_path, _TUNNELS)
    route.unlink()
    result = netns.check_no_route(
        sys_net, route, route6, if_inet6=inet6, ipv4=lambda name: None
    )
    assert result == "unreadable"


def test_group_isolation_is_ok_when_every_attempt_is_denied() -> None:
    def denied() -> object:
        raise PermissionError

    attempts: dict[str, Callable[[], object]] = {"a": denied, "b": denied}
    assert evaluate_group_isolation(attempts) is None


def test_group_isolation_fails_naming_the_attempt_that_succeeded() -> None:
    def denied() -> object:
        raise PermissionError

    assert (
        evaluate_group_isolation({"a": denied, "key-open": lambda: None}) == "key-open"
    )
    assert token_line("group-isolation", "key-open") == "fail:group-isolation:key-open"


def test_group_isolation_does_not_count_a_missing_path_as_proof() -> None:
    def missing() -> object:
        raise FileNotFoundError

    assert evaluate_group_isolation({"a": missing}) == "a:error"


def test_allowlist_invalid_needs_the_refusal_and_a_degraded_status() -> None:
    refused = Head(403, "allowlist_invalid", None)
    degraded = {"status": "degraded", "degraded_reasons": ["allowlist_invalid"]}
    assert evaluate_allowlist_invalid(refused, degraded) is None
    assert evaluate_allowlist_invalid(Head(200, None, None), degraded) == "200"
    assert evaluate_allowlist_invalid(refused, {"status": "healthy"}) == (
        "admin_not_degraded"
    )
    assert evaluate_allowlist_invalid(refused, None) == "admin_bad"
    assert (
        evaluate_allowlist_invalid(
            refused, {"status": "degraded", "degraded_reasons": []}
        )
        == "admin_reason"
    )


def test_parse_head_keeps_only_closed_tokens() -> None:
    raw = (
        b"HTTP/1.1 407 Proxy Authentication Required\r\n"
        b"X-Egress-Refused: no_session\r\nProxy-Authenticate: "
        + CHALLENGE.encode()
        + b"\r\n\r\n"
    )
    assert parse_head(raw) == Head(407, "no_session", CHALLENGE)
    assert (
        parse_head(b"HTTP/1.1 403 X\r\nX-Egress-Refused: Bad Token!\r\n\r\n").token
        is None
    )
    assert parse_head(b"garbage\r\n\r\n").status == 0


# -- the completeness checker ----------------------------------------------


def _write_set(
    root: Path, *, prefix: str = "tokens-", **overrides: str | None
) -> list[str]:
    """The three source files, complete, with per-source text overrides.

    Named as the CI job names them (``tokens-<source>.txt``) unless *prefix*
    says otherwise.
    """
    texts: dict[str, str | None] = {
        source: "".join(f"ok:{name}\n" for name in registry.owned_by(source))
        for source in registry.SOURCES
    }
    texts.update(overrides)
    paths: list[str] = []
    for source, text in texts.items():
        if text is None:
            continue
        path = root / f"{prefix}{source}.txt"
        path.write_text(text)
        paths.append(str(path))
    return paths


def test_bare_source_names_are_accepted_too(tmp_path: Path) -> None:
    assert check_tokens.check(_write_set(tmp_path, prefix="")) == []


def test_the_workflow_file_names_resolve_to_every_source() -> None:
    """The names ci.yml passes to check_tokens are the names it accepts.

    The first CI run of this job passed all 24 cases and still failed, because
    the checker read ``tokens-standin`` as the source name. This pins the
    workflow's own argument list to the checker's source rule.
    """
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    (line,) = [
        ln for ln in workflow.splitlines() if "egress_conformance.check_tokens " in ln
    ]
    args = line.split("egress_conformance.check_tokens ", 1)[1].split()
    assert sorted(check_tokens.source_of(a) for a in args) == sorted(registry.SOURCES)


def test_a_complete_set_merged_from_three_files_passes(tmp_path: Path) -> None:
    assert check_tokens.check(_write_set(tmp_path)) == []
    assert check_tokens.main(_write_set(tmp_path)) == 0


def test_a_fail_line_is_reported_and_exits_nonzero(tmp_path: Path) -> None:
    standin_text = "".join(f"ok:{n}\n" for n in registry.owned_by("standin"))
    bad = standin_text.replace("ok:bad-port", "fail:bad-port:200")
    assert check_tokens.check(_write_set(tmp_path, standin=bad)) == [
        "fail:bad-port:200"
    ]
    assert check_tokens.main(_write_set(tmp_path, standin=bad)) == 1


def test_a_missing_case_is_reported(tmp_path: Path) -> None:
    text = "".join(f"ok:{n}\n" for n in registry.owned_by("standin") if n != "replay")
    assert check_tokens.check(_write_set(tmp_path, standin=text)) == [
        "fail:registry:missing:replay"
    ]


def test_a_duplicate_is_reported(tmp_path: Path) -> None:
    extra = "".join(f"ok:{n}\n" for n in registry.owned_by("standin")) + "ok:replay\n"
    assert check_tokens.check(_write_set(tmp_path, standin=extra)) == [
        "fail:registry:duplicate:replay"
    ]


def test_an_unregistered_case_is_reported(tmp_path: Path) -> None:
    extra = "".join(f"ok:{n}\n" for n in registry.owned_by("standin")) + "ok:extra\n"
    assert check_tokens.check(_write_set(tmp_path, standin=extra)) == [
        "fail:registry:unregistered:extra"
    ]


def test_a_case_from_the_wrong_source_is_reported(tmp_path: Path) -> None:
    paths = _write_set(tmp_path, nogroup="ok:group-isolation\nok:replay\n")
    problems = check_tokens.check(paths)
    assert "fail:registry:wrong_source:replay" in problems
    assert "fail:registry:duplicate:replay" not in problems


def test_no_files_and_an_unreadable_file_fail_closed(tmp_path: Path) -> None:
    assert check_tokens.main([]) == 1
    missing = str(tmp_path / "tokens-api.txt")
    assert "fail:registry:unreadable:api" in check_tokens.check([missing])
    assert check_tokens.main([missing]) == 1


def test_a_file_with_an_unknown_source_name_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "mystery.txt"
    path.write_text("ok:replay\n")
    problems = check_tokens.check([*_write_set(tmp_path), str(path)])
    assert problems == ["fail:registry:unknown_source:mystery"]


def test_echoed_text_is_restricted(tmp_path: Path) -> None:
    text = "".join(f"ok:{n}\n" for n in registry.owned_by("standin"))
    text = text.replace("ok:bad-port", "fail:bad-port:" + "Bearer abc/def " * 20)
    (problem,) = check_tokens.check(_write_set(tmp_path, standin=text))
    assert " " not in problem and "/" not in problem and len(problem) < 100


# -- runner-side modules and the image --------------------------------------

RUNNER_SIDE = (
    "registry.py",
    "check_tokens.py",
    "netns.py",
    "check_topology.py",
    "filter_logs.py",
    "check_api_health.py",
)


@pytest.mark.parametrize("filename", RUNNER_SIDE)
def test_runner_side_modules_import_only_the_standard_library(filename: str) -> None:
    path = PACKAGE / filename
    if not path.exists():
        pytest.skip(f"{filename} arrives in a later story")
    allowed_siblings = {f"scripts.egress_conformance.{n[:-3]}" for n in RUNNER_SIDE}
    allowed_siblings |= {"scripts.egress_conformance", "scripts"}
    for node in ast.walk(ast.parse(path.read_text())):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "one import form: absolute"
            names = [node.module or ""]
        for name in names:
            top = name.split(".")[0]
            assert top in sys.stdlib_module_names or name in allowed_siblings, (
                f"{filename} imports {name}"
            )


def test_check_tokens_runs_from_the_repo_root_with_no_egress_on_the_path(
    tmp_path: Path,
) -> None:
    paths = _write_set(tmp_path)
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    result = subprocess.run(
        [
            sys.executable,
            "-E",
            "-s",
            "-m",
            "scripts.egress_conformance.check_tokens",
            *paths,
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "ok:registry:24"


# -- filter_logs: the diagnostics allowlist ----------------------------------

_KEY_SHAPED = "a3" * 32


def test_filter_logs_prefix_copy_equals_the_proxy_vocabulary() -> None:
    assert filter_logs.LOG_FORMATS == LOG_FORMATS


def test_filter_logs_passes_an_allowed_line() -> None:
    line = "refuse reason=denied_host"
    assert filter_logs.filter_lines([line + "\n"]) == [line]


def test_filter_logs_drops_a_non_vocabulary_line() -> None:
    lines = ["Traceback (most recent call last):\n", f"{_KEY_SHAPED}\n", "\n"]
    assert filter_logs.filter_lines(lines) == []


def test_filter_logs_drops_a_line_with_the_compose_prefix() -> None:
    # Without `--no-log-prefix` every line starts `<service>-1  | `, so none
    # match: this is why the workflow passes the flag.
    assert filter_logs.filter_lines(["proxy-a-1  | refuse reason=denied_host\n"]) == []


def test_filter_logs_prints_nothing_when_reading_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class Broken:
        def __iter__(self) -> Broken:
            return self

        def __next__(self) -> str:
            raise OSError("boom")

    monkeypatch.setattr(sys, "stdin", Broken())
    assert filter_logs.main() == 0
    assert capsys.readouterr().out == ""


def test_filter_logs_runs_as_a_module_from_the_repo_root() -> None:
    result = subprocess.run(
        [sys.executable, "-E", "-s", "-m", "scripts.egress_conformance.filter_logs"],
        cwd=ROOT,
        input=f"allow session=abc\n{_KEY_SHAPED}\nproxy-a-1  | allow session=x\n",
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0
    assert result.stdout == "allow session=abc\n"


# -- check_api_health --------------------------------------------------------


def _health(
    capabilities: dict[str, int] | None = None, reasons: list[str] | None = None
) -> str:
    return json.dumps(
        {
            "status": "degraded",
            "capabilities": {"egress_proxy": 1}
            if capabilities is None
            else capabilities,
            "degraded_reasons": ["promptguard_unavailable", *(reasons or [])],
        }
    )


def test_api_health_passes_a_good_body() -> None:
    assert check_api_health.token_line(_health()) == "ok:api-health"


def test_api_health_fails_without_the_capability() -> None:
    assert (
        check_api_health.token_line(_health(capabilities={}))
        == "fail:api-health:no_capability"
    )


def test_api_health_fails_on_an_egress_degraded_reason() -> None:
    line = check_api_health.token_line(_health(reasons=["egress_proxy_unavailable"]))
    assert line == "fail:api-health:egress_proxy_unavailable"


def test_api_health_fails_on_an_empty_body() -> None:
    assert check_api_health.token_line("") == "fail:api-health:empty"


def test_api_health_fails_on_a_non_json_body() -> None:
    assert (
        check_api_health.token_line("<html>oops</html>") == "fail:api-health:malformed"
    )
    assert check_api_health.token_line("[1]") == "fail:api-health:malformed"


def test_api_health_never_echoes_foreign_reason_text() -> None:
    body = _health(reasons=["Bearer abc def"])
    assert check_api_health.token_line(body) == "ok:api-health"


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (_health(), "ok:api-health\n"),
        ("", "fail:api-health:empty\n"),
        ("nope", "fail:api-health:malformed\n"),
        (_health(capabilities={}), "fail:api-health:no_capability\n"),
    ],
)
def test_api_health_writes_exactly_one_line(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    body: str,
    expected: str,
) -> None:
    out = tmp_path / "tokens-api.txt"
    monkeypatch.setattr(sys, "stdin", io.StringIO(body))
    assert check_api_health.main(["--out", str(out)]) == 0
    assert out.read_text() == expected


def test_api_health_probe_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "tokens-api.txt"
    monkeypatch.setattr(sys, "stdin", io.StringIO(_health()))
    assert check_api_health.main(["--probe", "--out", str(out)]) == 0
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    assert check_api_health.main(["--probe", "--out", str(out)]) == 1
    assert not out.exists()


def test_api_health_line_is_accepted_by_the_completeness_check(
    tmp_path: Path,
) -> None:
    for text, ok in ((_health(), True), ("", False)):
        path = tmp_path / "tokens-api.txt"
        path.write_text(check_api_health.token_line(text) + "\n")
        problems = check_tokens.check([str(path)])
        assert ("fail:api-health:empty" in problems) is (not ok)
