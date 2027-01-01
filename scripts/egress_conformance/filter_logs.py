"""An allowlist filter for the proxies' logs. Standard library only.

The ``egress-conformance`` job pipes ``docker compose logs --no-log-prefix
--no-color <proxy>`` through this on a red run::

    docker compose logs --no-log-prefix --no-color proxy-a \\
        | python3 -E -s -m scripts.egress_conformance.filter_logs

It prints only the lines that start with one of ``egress.logs.LOG_FORMATS``
(the closed vocabulary specs 2 and 3 proved free of keys, bodies and
credentials) and drops everything else. It is an allowlist, not a redaction:
a line that is not in the vocabulary is never inspected for what it might
contain. Without ``--no-log-prefix`` every line starts ``<service>-1  | ``,
matches no prefix and is dropped, which is why the flag is required.

It fails closed. Output is assembled in full first and printed once, so an
error mid-stream prints nothing rather than a partial. The key file is never
read. The exit code is always 0: the filter must never fail a diagnostics step
that exists to explain another failure.

``LOG_FORMATS`` is copied here as data because this module cannot import
``egress``; a suite test asserts the copy equals ``egress.logs.LOG_FORMATS``.
"""

from __future__ import annotations

import sys
from collections.abc import Iterable
from typing import Final

LOG_FORMATS: Final[tuple[str, ...]] = (
    "egress_started —",
    "egress_stopped",
    "egress_refused_boot reason=",
    "allow session=",
    "refuse reason=",
    "close reason=",
    "challenge",
    "session_reaped session=",
    "registry ok op=",
    "registry refuse reason=",
    "admin_refuse reason=",
    "internal_error type=",
    "foreign_log level=",
)

#: A vocabulary line is short; the cap bounds what a runaway line can print.
_MAX_LINE: Final = 400


def filter_lines(lines: Iterable[str]) -> list[str]:
    """The lines of *lines* that start with an allowed prefix, newline-stripped."""
    kept: list[str] = []
    for line in lines:
        text = line.rstrip("\r\n")
        if text.startswith(LOG_FORMATS):
            kept.append(text[:_MAX_LINE])
    return kept


def main() -> int:
    try:
        kept = filter_lines(sys.stdin)
        output = "".join(f"{line}\n" for line in kept)
    except Exception:
        return 0
    try:
        sys.stdout.write(output)
        sys.stdout.flush()
    except Exception:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
