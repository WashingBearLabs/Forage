"""The posture-wording guard: no tracked file may say what Forage no longer says.

Forage's posture moved from "not a trust boundary, no authentication, the consumer
owns every trust decision" to a guarantee/detection split with an operator-owned
policy and one optional bearer token (``forage-policy-core``). This guard keeps the
old sentences from creeping back into live docs, comments and served text.

It lists **whole sentences**, never single words. ``unauthenticated`` in particular is
live vocabulary (the ``cache_unauthenticated`` reason code), and a true conditional
("no authentication unless the token is set") must stay writable.

Matching is on normalised text: leading comment markers (``#``, ``//``, ``>``) are
stripped from every line, emphasis and code marks are dropped, whitespace is
collapsed and case is folded, so a re-wrapped or commented sentence is still caught.

It scans **tracked files only** (``git ls-files``) so gitignored review output is
never read. Historical records keep their wording and are allowlisted.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Iterable, Mapping
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent

# Whole stale sentences, as recorded by posture-rewrite US-001 and US-002, those this
# story removed from the internal docs, and wording feature-api-token already removed.
STALE_SENTENCES: tuple[str, ...] = (
    # US-001: README, SECURITY.md, docs/configuration.md, docs/corpus.md, config files
    "Forage is not a trust boundary. It does not decide "
    "what your agent is allowed to read, remember, or act on.",
    "Authentication is off by default. Setting FORAGE_API_TOKEN requires",
    "Authentication is off by default, so that binding is your first control",
    "The corpus lists, in public, what gets through; Forage is not a trust boundary.",
    "and it ships with no authentication",
    "No authentication, private network only,",
    "the unauthenticated /docs, /redoc and /openapi.json",
    "No authentication on any endpoint, including /docs, /redoc, /openapi.json",
    "Anyone who can reach an unauthenticated Forage",
    "an unauthenticated service on a private network",
    "Forage is not a trust boundary. It emits injection signals and honest health.",
    "ships no authentication by design",
    "Forage ships no authentication, so once the gate is open",
    # US-002: served description, compose comments, smoke, pipeline comments
    "and its consumer owns every trust decision.",
    "Forage is not a trust boundary. A healthy Forage is "
    "not a promise that the content it returned is safe.",
    "Forage has no authentication unless you set FORAGE_API_TOKEN in compose/.env",
    "Forage has no authentication unless you set FORAGE_API_TOKEN;",
    "(UNAUTHENTICATED without FORAGE_API_TOKEN)",
    "an unauthenticated, SSRF-capable service that "
    "can spend the operator's Brave credit",
    "from an authenticated upload",
    "/extract is the authenticated route and keeps waiting",
    "on an unauthenticated, undeadlined route",
    "a 500 on an unauthenticated route",
    "cannot reach a 422 body on an unauthenticated route",
    # feature-api-token: wording it removed from compose, config and docs
    "ships no authentication; its one published port is bound to 127.0.0.1",
    "DEPLOYMENT POSTURE — Forage ships no authentication.",
    "opens an UNAUTHENTICATED upload route",
    # US-003: the internal docs
    "It is not a trust boundary — the "
    "calling agent's own security layer owns every trust decision",
    "Forage ships no authentication on any of its five "
    "endpoints and must run on a private network only.",
    "There is no authentication on any route.",
    "There is none, by design",
    "Forage ships no authentication on any route",
    "Network placement is the only access control",
    "No authentication, by design.",
    "No authentication exists, by design.",
    "Forage has no authentication on any endpoint",
    "no auth exists on any Forage route",
    "no auth exists on any endpoint",
    "private network only — no auth exists",
    "loopback only -- no auth exists",
    "loopback only -- Forage has no auth",
    "Forage has no auth, so anything that can reach :8020 can drive",
    "is the authenticated route and would rather wait than serve unscanned",
    "(no authentication, by design)",
    "Forage ships no authentication by design",
    "Forage reports evidence; the consumer owns every trust decision.",
    # egress-docs-posture US-003: the unqualified network guarantee. Private-address
    # refusal is fixed on the fetch routes only; on the egress proxy it is policy.
    "Network controls are guarantees, and are never optional.",
    "domain policy govern where traffic may go and are never optional",
)

# Sentences a live posture document must carry. Compared after ``normalise()``.
_EGRESS_DEFAULT_SENTENCE = (
    "The egress proxy reaches private and LAN addresses by default; "
    "set `egress.allow_private: false` to refuse them."
)
REQUIRED_SENTENCES: dict[str, str] = {
    "docs/egress.md": _EGRESS_DEFAULT_SENTENCE,
    "README.md": _EGRESS_DEFAULT_SENTENCE,
    "SECURITY.md": _EGRESS_DEFAULT_SENTENCE,
    "kit_tools/PRODUCT_VISION.md": _EGRESS_DEFAULT_SENTENCE,
    "kit_tools/arch/SECURITY.md": _EGRESS_DEFAULT_SENTENCE,
    "docs/configuration.md": _EGRESS_DEFAULT_SENTENCE,
}

# Historical records keep their wording. Directory entries end in "/".
ALLOWLIST: tuple[str, ...] = (
    "docs/bootstrap-notes.md",
    "kit_tools/SESSION_LOG.md",
    "kit_tools/arch/DECISIONS.md",
    "kit_tools/specs/archive/",
    # quotes the old wording as what is replaced
    "kit_tools/PRODUCT_VISION.md",
    # this epic's wrapper records the sentences it removes
    # (its feature specs are archived, and covered by the directory above)
    "kit_tools/specs/epic-forage-policy-core.md",
    # an earlier epic wrapper, quoted as it was written
    "kit_tools/specs/epic-forage-injection-corpus.md",
    # the guard itself
    "tests/test_posture_wording.py",
)

_COMMENT_MARKERS = re.compile(r"^\s*(?:(?:#|//|>)\s*)+")
_DROPPED = re.compile(r"[*`]")
_WHITESPACE = re.compile(r"\s+")


def normalise(text: str) -> str:
    """Strip leading comment markers per line, drop emphasis, collapse, case-fold."""
    lines = (_COMMENT_MARKERS.sub("", line) for line in text.splitlines())
    joined = _DROPPED.sub("", " ".join(lines))
    return _WHITESPACE.sub(" ", joined).strip().casefold()


_NEEDLES: tuple[tuple[str, str], ...] = tuple(
    (sentence, normalise(sentence)) for sentence in STALE_SENTENCES
)


def is_allowlisted(path: str) -> bool:
    return any(
        path == entry or (entry.endswith("/") and path.startswith(entry))
        for entry in ALLOWLIST
    )


def tracked_files(root: Path = _REPO_ROOT) -> list[str]:
    """Repo-relative paths git tracks, so gitignored output is never scanned."""
    out = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=root,
        check=True,
        capture_output=True,
    ).stdout
    return [name for name in out.decode("utf-8").split("\0") if name]


def stale_hits(contents: Mapping[str, str]) -> list[tuple[str, str]]:
    """``(path, sentence)`` for every non-allowlisted file holding a stale sentence."""
    hits: list[tuple[str, str]] = []
    for path, text in contents.items():
        if is_allowlisted(path):
            continue
        flat = normalise(text)
        hits.extend((path, raw) for raw, needle in _NEEDLES if needle in flat)
    return hits


def read_tracked(root: Path = _REPO_ROOT) -> dict[str, str]:
    contents: dict[str, str] = {}
    for rel in tracked_files(root):
        path = root / rel
        if not path.is_file():
            continue
        try:
            contents[rel] = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue  # a binary asset holds no prose
    return contents


def _git_repo(root: Path, files: Mapping[str, str], *, track: Iterable[str]) -> None:
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    for name, text in files.items():
        (root / name).write_text(text, encoding="utf-8")
    subprocess.run(["git", "add", "--", *track], cwd=root, check=True)


def served_text() -> dict[str, str]:
    """Text Forage serves at runtime, keyed by a pseudo-path.

    Source files are scanned as written, where a description split across
    string literals keeps its quote marks; this scans the joined values. The
    MCP tool descriptions are read from ``mcp_surface`` (which imports no SDK).
    """
    from mcp_surface import TOOL_DESCRIPTIONS

    return {f"served/mcp-tool/{name}": text for name, text in TOOL_DESCRIPTIONS.items()}


def test_no_served_text_carries_a_stale_posture_sentence() -> None:
    served = served_text()
    assert served, "the served-text scan read nothing"
    hits = stale_hits(served)
    assert not hits, "stale posture wording in served text: " + "; ".join(
        f"{path}: {sentence!r}" for path, sentence in hits
    )


def test_no_tracked_file_carries_a_stale_posture_sentence() -> None:
    hits = stale_hits(read_tracked())
    assert not hits, (
        "stale posture wording in tracked files (rewrite it, or allowlist a "
        "historical record): "
        + "; ".join(f"{path}: {sentence!r}" for path, sentence in hits)
    )


def test_the_scan_reaches_real_files() -> None:
    contents = read_tracked()
    assert "README.md" in contents
    assert "kit_tools/arch/SECURITY.md" in contents
    assert len(contents) > 100


@pytest.mark.parametrize("path", ALLOWLIST)
def test_every_allowlist_entry_names_something_tracked(path: str) -> None:
    tracked = tracked_files()
    if path.endswith("/"):
        assert any(name.startswith(path) for name in tracked), path
    else:
        assert path in tracked, path


def test_every_needle_is_a_phrase_not_a_word() -> None:
    for raw, needle in _NEEDLES:
        assert len(needle.split()) >= 3, f"{raw!r} is not a whole sentence"


def test_unauthenticated_alone_is_not_banned() -> None:
    text = (
        "degraded_reasons: cache_unauthenticated; "
        "no authentication unless FORAGE_API_TOKEN is set"
    )
    assert stale_hits({"docs/example.md": text}) == []


@pytest.mark.parametrize(
    ("template", "label"),
    [
        ("# {first}\n# {second}\n", "hash comments"),
        ("// {first}\n// {second}\n", "slash comments"),
        ("> {first}\n> {second}\n", "block quote"),
        ("    {first}\n    {second}\n", "plain wrapped prose"),
        ("**{first}\n{second}**\n", "emphasis"),
    ],
)
def test_a_sentence_wrapped_across_two_lines_is_still_caught(
    template: str, label: str
) -> None:
    sentence = (
        "Forage is not a trust boundary. It emits injection signals and honest health."
    )
    words = sentence.split(" ")
    half = len(words) // 2
    wrapped = template.format(
        first=" ".join(words[:half]), second=" ".join(words[half:])
    )
    assert stale_hits({"docs/example.md": wrapped}), label


def test_an_allowlisted_path_may_quote_the_old_wording() -> None:
    sentence = (
        "Forage is not a trust boundary. It emits injection signals and honest health."
    )
    assert stale_hits({"kit_tools/arch/DECISIONS.md": sentence}) == []
    assert stale_hits({"kit_tools/specs/archive/feature-x.md": sentence}) == []
    assert stale_hits({"docs/other.md": sentence})


def test_a_stale_sentence_inserted_into_a_tracked_file_fails_the_guard(
    tmp_path: Path,
) -> None:
    first = "# Forage ships no authentication on any route"
    second = "# and nothing else guards it."
    _git_repo(
        tmp_path,
        {"notes.md": f"fine\n{first}\n{second}\n"},
        track=["notes.md"],
    )
    hits = stale_hits(read_tracked(tmp_path))
    assert [path for path, _ in hits] == ["notes.md"]


def test_untracked_files_are_never_scanned(tmp_path: Path) -> None:
    stale = "Forage ships no authentication on any route\n"
    _git_repo(
        tmp_path,
        {"kept.md": "clean\n", "ignored_review_output.md": stale},
        track=["kept.md"],
    )
    contents = read_tracked(tmp_path)
    assert set(contents) == {"kept.md"}
    assert stale_hits(contents) == []


def missing_required(contents: Mapping[str, str]) -> list[str]:
    """Paths whose text lacks their required sentence (or that are absent)."""
    return [
        path
        for path, sentence in REQUIRED_SENTENCES.items()
        if path not in contents or normalise(sentence) not in normalise(contents[path])
    ]


def test_every_required_sentence_is_present() -> None:
    assert len(REQUIRED_SENTENCES) == 6
    assert missing_required(read_tracked()) == []


def test_the_old_never_optional_sentence_inserted_into_a_tracked_file_fails(
    tmp_path: Path,
) -> None:
    first = "# Network controls are guarantees, and are"
    second = "# never optional."
    _git_repo(
        tmp_path,
        {"notes.md": f"fine\n{first}\n{second}\n"},
        track=["notes.md"],
    )
    hits = stale_hits(read_tracked(tmp_path))
    assert [path for path, _ in hits] == ["notes.md"]


def test_a_required_sentence_removed_from_a_copy_fails_the_guard() -> None:
    contents = {
        path: text
        for path, text in read_tracked().items()
        if path in REQUIRED_SENTENCES
    }
    assert missing_required(contents) == []
    contents["README.md"] = normalise(contents["README.md"]).replace(
        normalise(_EGRESS_DEFAULT_SENTENCE), ""
    )
    assert missing_required(contents) == ["README.md"]
