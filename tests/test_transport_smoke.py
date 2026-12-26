"""Hermetic tests for ``transport_smoke.py``: no sockets, no libcurl.

The real run happens in CI against the built image. Here the fetch and decode
seams are replaced to show that each failure mode turns into a ``fail:`` token.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

import transport_smoke as smoke


async def _faithful(body: bytes, encoding: str) -> bytes:
    return body


async def _decoding(body: bytes, encoding: str) -> bytes:
    """A transport that decoded the body itself."""
    return smoke.FIXTURE


async def _never_refuses(raw: bytes, encoding: str, max_bytes: int) -> bytes:
    return b""


def _run(checks: dict[str, smoke.Check], **kwargs: float) -> tuple[int, list[str]]:
    tokens: list[str] = []
    status = asyncio.run(
        smoke.run_checks(checks, version="9.9.9", emit=tokens.append, **kwargs)
    )
    return status, tokens


async def _passes() -> None:
    return None


async def _fails() -> None:
    smoke.require(False)


async def _errors() -> None:
    raise OSError("boom")


async def _hangs() -> None:
    await asyncio.sleep(60)


def test_the_check_vocabulary_is_closed_and_ordered() -> None:
    assert smoke.CHECK_NAMES == (
        "undecoded-gzip",
        "undecoded-br",
        "undecoded-zstd",
        "bomb-refused-gzip",
        "bomb-refused-br",
        "bomb-refused-zstd",
        "pin-applied",
        "pin-canonical",
        "pin-not-dns",
        "proxy-env-ignored",
        "redirect-abort",
        "raw-cap-abort",
        "tls-verify-refuses",
        "tls-http11-fallback",
        "profile-headers",
        "plaintext-http11",
    )
    assert tuple(smoke.build_checks(Path("tls"))) == smoke.CHECK_NAMES


def test_all_passing_exits_zero_with_the_version_first() -> None:
    status, tokens = _run({"a": _passes, "b": _passes})
    assert status == 0
    assert tokens == ["ok:version:9.9.9", "ok:a", "ok:b"]


@pytest.mark.parametrize("failing", [_fails, _errors])
def test_a_failure_exits_non_zero_and_the_rest_still_run(failing: smoke.Check) -> None:
    status, tokens = _run({"a": failing, "b": _passes})
    assert status == 1
    assert tokens == ["ok:version:9.9.9", "fail:a", "ok:b"]


def test_a_timeout_maps_to_a_fail_token() -> None:
    assert smoke.CHECK_TIMEOUT_SECONDS == 20.0
    status, tokens = _run({"slow": _hangs}, timeout=0.01)
    assert status == 1
    assert tokens[-1] == "fail:slow"


@pytest.mark.parametrize("encoding", smoke.ENCODINGS)
def test_faithful_bytes_pass_both_checks(encoding: str) -> None:
    status, _ = _run(
        {
            "u": lambda: smoke.check_undecoded(encoding, fetcher=_faithful),
            "b": lambda: smoke.check_bomb_refused(encoding, fetcher=_faithful),
        }
    )
    assert status == 0


@pytest.mark.parametrize("encoding", smoke.ENCODINGS)
def test_a_decoded_body_fails_undecoded(encoding: str) -> None:
    name = f"undecoded-{encoding}"
    status, tokens = _run(
        {name: lambda: smoke.check_undecoded(encoding, fetcher=_decoding)}
    )
    assert status == 1
    assert tokens[-1] == f"fail:{name}"


@pytest.mark.parametrize("encoding", smoke.ENCODINGS)
def test_a_decoder_that_never_refuses_fails_the_bomb_check(encoding: str) -> None:
    name = f"bomb-refused-{encoding}"
    status, tokens = _run(
        {
            name: lambda: smoke.check_bomb_refused(
                encoding, fetcher=_faithful, decoder=_never_refuses
            )
        }
    )
    assert status == 1
    assert tokens[-1] == f"fail:{name}"


def _request(*headers: str, version: str = "HTTP/1.1") -> bytes:
    return "\r\n".join([f"GET / {version}", *headers, "", ""]).encode()


def test_profile_headers_are_matched_case_insensitively() -> None:
    smoke.check_profile(
        _request(
            "user-agent: Mozilla/5.0 Chrome/1.0",
            "Accept-Encoding: gzip, deflate, br, zstd",
        )
    )


@pytest.mark.parametrize(
    "headers",
    [
        ("user-agent: curl/8", "accept-encoding: br, zstd"),
        ("user-agent: Chrome/1", "accept-encoding: gzip"),
    ],
)
def test_a_non_chrome_profile_fails(headers: tuple[str, ...]) -> None:
    with pytest.raises(smoke.CheckFailedError):
        smoke.check_profile(_request(*headers))


@pytest.mark.parametrize("header", ["Upgrade: h2c", "HTTP2-Settings: AAMAAABk"])
def test_an_h2c_upgrade_fails_the_plaintext_check(header: str) -> None:
    smoke.check_plaintext(_request("host: pinned.invalid"))
    with pytest.raises(smoke.CheckFailedError):
        smoke.check_plaintext(_request(header))
