"""Host-side check of one sessions run against its fixture (throwaway).

Spec 2 US-002. Stdlib only. Reads the controller's output (``session name=<n>
id=<id>`` lines) and the proxy's log, and asserts the three things the fixture
fixes exactly: the set of allowed (session, host) pairs, each session's
``refuse`` count, and the run-wide ``challenge`` count. Only ``refuse`` lines
for ``not_allowlisted`` are counted: a revoke at teardown legitimately adds
``session_closed`` lines for tunnels the browser had not yet closed, and those
are reported separately rather than failing the run.

    python -m spikes.browser_egress.session_check <fixture.json> <scenario> \
        <controller.out> <proxy.log>
    python -m spikes.browser_egress.session_check <fixture.json> <scenario> \
        <controller.out> <proxy.log> --expect-challenge=0   # port per session
    python -m spikes.browser_egress.session_check conntype <controller.out> \
        <proxy.slice>
    python -m spikes.browser_egress.session_check crossport <controller.out> \
        <proxy.slice>
    python -m spikes.browser_egress.session_check sweep <needles-file> <artefact>...

Prints one ``ok:`` or ``fail:`` token per assertion, then exits 0 or 1.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from spikes.browser_egress import sessions

_SESSION_LINE = re.compile(r"^session name=(\w+) id=([0-9a-f]{16})$")
_ALLOW = re.compile(r"\ballow session=([0-9a-f]{16}) host=(\S+) ")
_REFUSE = re.compile(r"\brefuse reason=(\w+) session=([0-9a-f]{16})$")
_CHALLENGE = re.compile(r"\bchallenge$")


def session_ids(controller_lines: Iterable[str]) -> dict[str, str]:
    """``name -> id`` from the controller's output."""
    out: dict[str, str] = {}
    for line in controller_lines:
        match = _SESSION_LINE.match(line.strip())
        if match:
            out[match.group(1)] = match.group(2)
    return out


@dataclass(frozen=True)
class Observed:
    allowed: frozenset[tuple[str, str]]
    refused: dict[str, int]
    closed: dict[str, int]
    challenges: int
    unattributed_allows: int


def observe(ids: Mapping[str, str], proxy_lines: Iterable[str]) -> Observed:
    by_id = {sid: name for name, sid in ids.items()}
    allowed: set[tuple[str, str]] = set()
    refused = dict.fromkeys(ids, 0)
    closed = dict.fromkeys(ids, 0)
    challenges = 0
    unattributed = 0
    for line in proxy_lines:
        text = line.strip()
        if _CHALLENGE.search(text):
            challenges += 1
        allow = _ALLOW.search(text)
        if allow:
            name = by_id.get(allow.group(1))
            if name is None:
                unattributed += 1
            else:
                allowed.add((name, allow.group(2)))
        refuse = _REFUSE.search(text)
        if refuse and refuse.group(2) in by_id:
            name = by_id[refuse.group(2)]
            if refuse.group(1) == "not_allowlisted":
                refused[name] += 1
            elif refuse.group(1) == "session_closed":
                closed[name] += 1
    return Observed(frozenset(allowed), refused, closed, challenges, unattributed)


def check(
    scenario: sessions.Scenario,
    ids: Mapping[str, str],
    proxy_lines: Sequence[str],
    *,
    expect_challenge: int | None = None,
) -> list[str]:
    """``expect_challenge`` overrides the fixture's count (port mode expects 0)."""
    seen = observe(ids, proxy_lines)
    challenge = scenario.challenge if expect_challenge is None else expect_challenge
    tokens = [
        "ok:allowed-set"
        if seen.allowed == scenario.allowed
        else f"fail:allowed-set:{sorted(seen.allowed)}",
        "ok:refuse-counts"
        if seen.refused == scenario.refuse
        else f"fail:refuse-counts:{seen.refused}",
        "ok:challenge-total"
        if seen.challenges == challenge
        else f"fail:challenge-total:{seen.challenges}",
        "ok:no-unattributed-allow"
        if seen.unattributed_allows == 0
        else f"fail:unattributed-allow:{seen.unattributed_allows}",
    ]
    tokens.append(f"info:teardown-session_closed={seen.closed}")
    return tokens


def sweep(secrets: Iterable[str], files: Iterable[Path]) -> list[str]:
    """Names of the files that contain any of ``secrets``; never their contents.

    The sentinel sweep: every credential, its Basic form and the registry key
    are looked up as raw bytes in every kept artefact (logs, NetLog, stderr).
    """
    needles = [s.encode("utf-8") for s in secrets if s]
    hits: list[str] = []
    for path in files:
        try:
            data = path.read_bytes()
        except OSError:
            continue
        if any(needle in data for needle in needles):
            hits.append(path.name)
    return hits


_CONNTYPE = re.compile(r"^conntype type=(\w+) outcome=(.*?) revoke=(\w+)$")


def conntype_report(controller_lines: Sequence[str], proxy_lines: Sequence[str]) -> str:
    """One line: was this connection type's credential carried, by the proxy's log.

    Carried means an ``allow session=<id>`` for the host the type's request
    targeted (the priming navigation is to a different host). ``challenges`` is
    the number of ``challenge`` lines in this run's slice: a type whose first
    connection is challenged and never retried (WebSocket first) shows a
    challenge and no allow.
    """
    ids = session_ids(controller_lines)
    session_id = ids.get("conntype", "")
    kind, outcome = "unknown", "unknown"
    for line in controller_lines:
        match = _CONNTYPE.match(line.strip())
        if match:
            kind, outcome = match.group(1), match.group(2)
    targets = {"redirect": {"iana.org", "www.iana.org"}}.get(kind, {"example.org"})
    allows = [
        m.group(2)
        for line in proxy_lines
        if (m := _ALLOW.search(line)) and m.group(1) == session_id
    ]
    carried = any(host in targets for host in allows)
    challenges = sum(1 for line in proxy_lines if _CHALLENGE.search(line.strip()))
    refused = sum(
        1
        for line in proxy_lines
        if f"session={session_id}" in line and "refuse" in line
    )
    return (
        f"conntype type={kind} carried={'yes' if carried else 'no'} "
        f"challenges={challenges} allowed_hosts={sorted(set(allows))} "
        f"refused={refused} page_outcome={outcome}"
    )


_ANY_REFUSE = re.compile(r"\brefuse reason=(\w+)(?: session=([0-9a-f]{16}))?")


def crossport_report(
    controller_lines: Sequence[str], proxy_lines: Sequence[str]
) -> list[str]:
    """Spec 2 US-003: what A's cross-port and sweep requests did, by the proxy log.

    ``beta`` never opens a page, so any ``allow`` or ``refuse`` line carrying its
    id (its own ``registry`` lines aside) means a page in ``alpha`` reached beta's listener. ``alpha``'s refusals
    are counted by reason; session-less refusals (a listener with no session,
    the background listener) are counted apart.
    """
    ids = session_ids(controller_lines)
    alpha, beta = ids.get("alpha", "-"), ids.get("beta", "-")
    reasons: dict[str, int] = {}
    unattributed: dict[str, int] = {}
    beta_lines = 0
    for line in proxy_lines:
        if f"session={beta}" in line and " registry " not in f" {line}":
            beta_lines += 1  # beta's own registration lines are not traffic
        match = _ANY_REFUSE.search(line)
        if match is None:
            continue
        if match.group(2) == alpha:
            reasons[match.group(1)] = reasons.get(match.group(1), 0) + 1
        elif match.group(2) is None:
            unattributed[match.group(1)] = unattributed.get(match.group(1), 0) + 1
    return [
        f"crossport proxy alpha_refusals={dict(sorted(reasons.items()))} "
        f"sessionless_refusals={dict(sorted(unattributed.items()))} "
        f"beta_lines={beta_lines}",
        "ok:crossport-beta-unreached"
        if beta_lines == 0
        else f"fail:crossport-beta-reached:{beta_lines}",
    ]


def main(argv: Sequence[str]) -> int:
    if argv[:1] == ["conntype"] and len(argv) == 3:
        print(
            conntype_report(
                Path(argv[1]).read_text().splitlines(),
                Path(argv[2]).read_text().splitlines(),
            )
        )
        return 0
    if argv[:1] == ["crossport"] and len(argv) == 3:
        tokens = crossport_report(
            Path(argv[1]).read_text().splitlines(),
            Path(argv[2]).read_text().splitlines(),
        )
        print("\n".join(tokens))
        return 1 if any(t.startswith("fail:") for t in tokens) else 0
    if argv[:1] == ["sweep"] and len(argv) >= 3:
        needles = Path(argv[1]).read_text().split()
        hits = sweep(needles, [Path(p) for p in argv[2:]])
        print(
            "ok:sentinel-sweep" if not hits else f"fail:sentinel-sweep:{sorted(hits)}"
        )
        return 1 if hits else 0
    expect: int | None = None
    if len(argv) == 5 and argv[4].startswith("--expect-challenge="):
        value = argv[4].partition("=")[2]
        expect = int(value) if value.isdigit() else None
        argv = argv[:4]
    if len(argv) != 4 or argv[1] not in sessions.SCENARIOS:
        print(
            "usage: session_check <fixture.json> <scenario> "
            "<controller.out> <proxy.log>"
        )
        return 2
    fixture = sessions.parse_fixture(json.loads(Path(argv[0]).read_text()))
    ids = session_ids(Path(argv[2]).read_text().splitlines())
    lines = Path(argv[3]).read_text().splitlines()
    tokens = check(fixture.scenarios[argv[1]], ids, lines, expect_challenge=expect)
    print("\n".join(tokens))
    return 1 if any(t.startswith("fail:") for t in tokens) else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
