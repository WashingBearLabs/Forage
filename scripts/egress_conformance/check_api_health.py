"""The ``api-health`` case: does the API's ``/health`` show the egress proxy?

Standard library only. The ``egress-conformance`` job pipes the API's own
``/health`` body into it::

    docker compose exec -T api curl -fsS http://127.0.0.1:8020/health \\
        | python3 -E -s -m scripts.egress_conformance.check_api_health

It reads stdin and writes exactly one line to ``tokens-api.txt`` (or ``--out``),
and prints it:

``ok:api-health``                       ``capabilities.egress_proxy`` present, and
                                        no ``egress_proxy_*`` degraded reason
``fail:api-health:empty``               nothing on stdin
``fail:api-health:malformed``           not a JSON object
``fail:api-health:<reasons>``           an ``egress_proxy_*`` reason is present
                                        (several joined by ``.``)
``fail:api-health:no_capability``       the capability is missing

``--probe`` is the wait loop's form: exit 0 when the capability is present and 1
otherwise, writing nothing.

The observed part is a status word or a reason name matching
``egress_proxy_[a-z_]+``, never body text. Exit 0 once the line is written (the
token file, checked by ``check_tokens``, carries the verdict); 1 only if it
could not be written.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Sequence
from typing import Any, Final, cast

CAPABILITY: Final = "egress_proxy"
_REASON: Final = re.compile(r"egress_proxy_[a-z_]{1,40}")
DEFAULT_OUT: Final = "tokens-api.txt"


def _parse(text: str) -> dict[str, Any] | None:
    try:
        body: object = json.loads(text)
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    return cast("dict[str, Any]", body)


def _has_capability(body: dict[str, Any]) -> bool:
    capabilities: object = body.get("capabilities")
    return isinstance(capabilities, dict) and CAPABILITY in capabilities


def _egress_reasons(body: dict[str, Any]) -> list[str]:
    reasons: object = body.get("degraded_reasons")
    if not isinstance(reasons, list):
        return []
    found: list[str] = []
    for reason in cast("list[object]", reasons):
        if isinstance(reason, str) and _REASON.fullmatch(reason):
            found.append(reason)
    return found


def token_line(text: str) -> str:
    """The one token line for a ``/health`` body."""
    if not text.strip():
        return "fail:api-health:empty"
    body = _parse(text)
    if body is None:
        return "fail:api-health:malformed"
    reasons = _egress_reasons(body)
    if reasons:
        return "fail:api-health:" + ".".join(reasons)
    if not _has_capability(body):
        return "fail:api-health:no_capability"
    return "ok:api-health"


def probe(text: str) -> bool:
    """True when the body parses and carries the capability."""
    body = _parse(text)
    return body is not None and _has_capability(body)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="check_api_health")
    parser.add_argument("--out", default=DEFAULT_OUT)
    parser.add_argument("--probe", action="store_true")
    args = parser.parse_args(argv)
    try:
        text = sys.stdin.read()
    except (OSError, ValueError):
        text = ""
    if args.probe:
        return 0 if probe(text) else 1
    line = token_line(text)
    try:
        with open(str(args.out), "w", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        print("fail:api-health:unwritable")
        return 1
    print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
