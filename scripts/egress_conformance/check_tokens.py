"""The completeness rule: every registered case reports once, from its source.

Standard library only (it imports ``registry`` and nothing else), so the CI
runner runs it with ``python3 -E -s -m scripts.egress_conformance.check_tokens
<file>...`` and no ``uv sync``.

Each file is one source's token lines. The source is the file's name without its
extension and without an optional ``tokens-`` prefix (``tokens-standin.txt`` and
``standin.txt`` are both ``standin``), and must be one of ``registry.SOURCES``. The
CI job writes the prefixed form so one ``tokens-*.txt`` glob uploads all three.
Lines that are not ``ok:`` or ``fail:`` tokens are ignored. Exit 0 only when no
problem was found; every problem prints one ``fail:`` line. It fails closed on an
empty file list, an unreadable file and an unknown source.

Echoed text is restricted to a closed character set and a length cap, so a
hostile or confused file cannot put a body, credential or key into a CI log.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Sequence

from scripts.egress_conformance import registry

_SAFE = re.compile(r"[^A-Za-z0-9_:.\-]")
_MAX_ECHO = 64
_PREFIX = "tokens-"


def _safe(text: str) -> str:
    return _SAFE.sub("?", text)[:_MAX_ECHO]


def source_of(path: str) -> str:
    """The source a token file speaks for, from its name alone."""
    stem = os.path.splitext(os.path.basename(path))[0]
    return stem.removeprefix(_PREFIX)


def check(files: Sequence[str]) -> list[str]:
    """Every problem found across *files*; empty means complete."""
    if not files:
        return ["fail:registry:no_files"]
    problems: list[str] = []
    seen: dict[str, int] = {}
    for path in files:
        source = source_of(path)
        if source not in registry.SOURCES:
            problems.append(f"fail:registry:unknown_source:{_safe(source)}")
            continue
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                lines = handle.read().splitlines()
        except OSError:
            problems.append(f"fail:registry:unreadable:{_safe(source)}")
            continue
        for line in lines:
            line = line.strip()
            parts = line.split(":", 2)
            if parts[0] not in ("ok", "fail") or len(parts) < 2:
                continue
            case = parts[1]
            if case not in registry.CASE_SOURCES:
                problems.append(f"fail:registry:unregistered:{_safe(case)}")
                continue
            if registry.CASE_SOURCES[case] != source:
                problems.append(f"fail:registry:wrong_source:{case}")
                continue
            seen[case] = seen.get(case, 0) + 1
            if seen[case] == 2:
                problems.append(f"fail:registry:duplicate:{case}")
            if parts[0] == "fail" and seen[case] == 1:
                observed = parts[2] if len(parts) == 3 else ""
                problems.append(f"fail:{case}:{_safe(observed)}")
    problems.extend(
        f"fail:registry:missing:{name}"
        for name in registry.CASE_NAMES
        if name not in seen
    )
    return problems


def main(argv: Sequence[str] | None = None) -> int:
    files = list(sys.argv[1:] if argv is None else argv)
    problems = check(files)
    for problem in problems:
        print(problem)
    if problems:
        return 1
    print(f"ok:registry:{len(registry.CASE_NAMES)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
