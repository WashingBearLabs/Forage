"""Tests for Stage 5 -- URL audit, fetch, redirect tracking (US-009/US-003).

All tests mock DNS resolution and HTTP responses — no real network calls.
"""

from __future__ import annotations

import gzip
import socket
import zlib
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from pipeline.bounded_body import MalformedBody, UnsupportedEncoding
from pipeline.stage5_url_audit import (
    DEFAULT_TIMEOUT,
    DEFAULT_USER_AGENTS,
    ContentTooLargeError,
    FetchResult,
    TooManyRedirectsError,
    detect_challenge,
    fetch_url,
)
from tests.fakes import (
    ChunkStream,
    assert_frozen,
    make_response,
    make_stream_cm,
    record_decompressors,
)
from url_validator import BlockedDomainError, PrivateIPError, validate_url

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


# ``socket.getaddrinfo`` returns 5-tuples; the fakes below build the one shape
# these tests care about — a single IPv4/IPv6 address with no scope fields.
AddrInfo = tuple[socket.AddressFamily, socket.SocketKind, int, str, tuple[str, int]]


def _fake_addrinfo(ip: str = "93.184.216.34") -> list[AddrInfo]:
    """Build a minimal getaddrinfo result returning a single public IP."""
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    return [(family, socket.SOCK_STREAM, 0, "", (ip, 0))]


def _make_response(
    status_code: int = 200,
    content: bytes = b"<html>OK</html>",
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    return make_response(
        status_code,
        content,
        headers,
        url="https://example.com",
        content_type="text/html; charset=utf-8",
    )


def _make_redirect(location: str, status_code: int = 301) -> httpx.Response:
    """Build a redirect response with a Location header."""
    return _make_response(
        status_code=status_code,
        content=b"",
        headers={"location": location},
    )


def _make_stream_cm(response: httpx.Response) -> MagicMock:
    return make_stream_cm(response)


def _stream_side_effect(*responses: httpx.Response) -> Callable[..., Any]:
    """side_effect for AsyncClient.stream — yields responses in call order."""
    it = iter(responses)

    def _effect(*_args: Any, **_kwargs: Any) -> MagicMock:
        return _make_stream_cm(next(it))

    return _effect


# ---------------------------------------------------------------------------
# Basic fetch — no redirects
# ---------------------------------------------------------------------------


class TestBasicFetch:
    """Simple URL fetch with no redirects."""

    @pytest.mark.asyncio
    async def test_successful_fetch(self) -> None:
        with (
            patch(
                "url_validator.socket.getaddrinfo",
                return_value=_fake_addrinfo(),
            ),
            patch(
                "httpx.AsyncClient.stream",
                return_value=_make_stream_cm(
                    _make_response(
                        content=b"Hello World",
                        headers={"content-type": "text/plain"},
                    )
                ),
            ),
        ):
            result = await fetch_url("https://example.com/page")

        assert result.final_url == "https://example.com/page"
        assert result.redirect_chain == []
        assert result.domain_changed_on_redirect is False
        assert result.response_body == b"Hello World"
        assert result.content_type == "text/plain"
        assert result.status_code == 200

    @pytest.mark.asyncio
    async def test_result_is_frozen(self) -> None:
        with (
            patch(
                "url_validator.socket.getaddrinfo",
                return_value=_fake_addrinfo(),
            ),
            patch(
                "httpx.AsyncClient.stream",
                return_value=_make_stream_cm(_make_response()),
            ),
        ):
            result = await fetch_url("https://example.com/")

        assert_frozen(result, "final_url", "https://other.com")


# ---------------------------------------------------------------------------
# RFC1918 rejection during fetch
# ---------------------------------------------------------------------------


class TestRFC1918DuringFetch:
    """Private IPs must be rejected before any HTTP request."""

    @pytest.mark.asyncio
    async def test_private_ip_rejected(self) -> None:
        with (
            patch(
                "url_validator.socket.getaddrinfo",
                return_value=_fake_addrinfo("10.0.0.1"),
            ),
            pytest.raises(PrivateIPError),
        ):
            await fetch_url("https://internal.example.com/")

    @pytest.mark.asyncio
    async def test_localhost_rejected(self) -> None:
        with pytest.raises(PrivateIPError, match="localhost"):
            await fetch_url("https://localhost/secret")

    @pytest.mark.asyncio
    async def test_local_domain_rejected(self) -> None:
        with pytest.raises(PrivateIPError, match=r"\.local"):
            await fetch_url("https://myserver.local/admin")


# ---------------------------------------------------------------------------
# Domain blocklist
# ---------------------------------------------------------------------------


class TestBlocklistDuringFetch:
    """Blocked domains must be rejected without HTTP requests."""

    @pytest.mark.parametrize(
        ("target", "error"),
        [
            ("https://www.blocked.example/", BlockedDomainError),
            ("https://xn--/", ValueError),
        ],
    )
    async def test_redirect_hop_refused_before_dns_or_http(
        self, target: str, error: type[Exception]
    ) -> None:
        with (
            patch(
                "url_validator.socket.getaddrinfo", return_value=_fake_addrinfo()
            ) as dns,
            patch(
                "httpx.AsyncClient.stream",
                return_value=_make_stream_cm(_make_redirect(target)),
            ) as stream,
        ):
            with pytest.raises(error):
                await fetch_url(
                    "https://safe.example/", blocked_domains=["blocked.example"]
                )
            assert dns.call_count == 1
            assert stream.call_count == 1

    @pytest.mark.asyncio
    async def test_blocked_domain_rejected(self) -> None:
        with pytest.raises(BlockedDomainError):
            await fetch_url(
                "https://malware.example.com/payload",
                blocked_domains=["malware.example.com"],
            )

    @pytest.mark.asyncio
    async def test_unblocked_domain_succeeds(self) -> None:
        with (
            patch(
                "url_validator.socket.getaddrinfo",
                return_value=_fake_addrinfo(),
            ),
            patch(
                "httpx.AsyncClient.stream",
                return_value=_make_stream_cm(_make_response()),
            ),
        ):
            result = await fetch_url(
                "https://safe.example.com/",
                blocked_domains=["malware.example.com"],
            )
        assert result.status_code == 200


# ---------------------------------------------------------------------------
# Redirect tracking
# ---------------------------------------------------------------------------


class TestRedirectTracking:
    """Redirect chains must be tracked and each hop validated."""

    @pytest.mark.asyncio
    async def test_single_redirect(self) -> None:
        responses = [
            _make_redirect("https://example.com/final"),
            _make_response(content=b"Final page"),
        ]
        with (
            patch(
                "url_validator.socket.getaddrinfo",
                return_value=_fake_addrinfo(),
            ),
            patch(
                "httpx.AsyncClient.stream",
                side_effect=_stream_side_effect(*responses),
            ),
        ):
            result = await fetch_url("https://example.com/start")

        assert result.redirect_chain == ["https://example.com/start"]
        assert result.final_url == "https://example.com/final"
        assert result.response_body == b"Final page"
        assert result.domain_changed_on_redirect is False

    @pytest.mark.asyncio
    async def test_multiple_redirects(self) -> None:
        responses = [
            _make_redirect("https://example.com/hop2"),
            _make_redirect("https://example.com/hop3"),
            _make_response(content=b"Done"),
        ]
        with (
            patch(
                "url_validator.socket.getaddrinfo",
                return_value=_fake_addrinfo(),
            ),
            patch(
                "httpx.AsyncClient.stream",
                side_effect=_stream_side_effect(*responses),
            ),
        ):
            result = await fetch_url("https://example.com/hop1")

        assert result.redirect_chain == [
            "https://example.com/hop1",
            "https://example.com/hop2",
        ]
        assert result.final_url == "https://example.com/hop3"

    @pytest.mark.asyncio
    async def test_too_many_redirects(self) -> None:
        """More redirects than max_redirects should raise."""
        responses = [_make_redirect(f"https://example.com/hop{i}") for i in range(10)]
        with (
            patch(
                "url_validator.socket.getaddrinfo",
                return_value=_fake_addrinfo(),
            ),
            patch(
                "httpx.AsyncClient.stream",
                side_effect=_stream_side_effect(*responses),
            ),
            pytest.raises(TooManyRedirectsError),
        ):
            await fetch_url(
                "https://example.com/start",
                max_redirects=3,
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("max_redirects", "redirects", "ok"),
        [
            (5, 5, True),
            (5, 6, False),
            (1, 1, True),
            (1, 2, False),
            (0, 0, True),
            (0, 1, False),
        ],
    )
    async def test_redirect_bound_is_exact(
        self, max_redirects: int, redirects: int, ok: bool
    ) -> None:
        responses = [
            _make_redirect(f"https://example.com/hop{i + 1}") for i in range(redirects)
        ]
        responses.append(_make_response(content=b"Final"))
        validated: list[str] = []
        real_validate = validate_url

        async def _spy(url: str, blocked: Any = None) -> tuple[str, str]:
            validated.append(url)
            return await real_validate(url, blocked)

        with (
            patch(
                "url_validator.socket.getaddrinfo",
                return_value=_fake_addrinfo(),
            ),
            patch(
                "httpx.AsyncClient.stream",
                side_effect=_stream_side_effect(*responses),
            ),
            patch("pipeline.stage5_url_audit.validate_url", side_effect=_spy),
        ):
            if not ok:
                with pytest.raises(TooManyRedirectsError):
                    await fetch_url(
                        "https://example.com/hop0", max_redirects=max_redirects
                    )
                # The over-limit Location is never validated.
                assert validated == [
                    f"https://example.com/hop{i}" for i in range(max_redirects + 1)
                ]
                return
            result = await fetch_url(
                "https://example.com/hop0", max_redirects=max_redirects
            )
        assert result.status_code == 200
        assert result.response_body == b"Final"
        assert result.final_url == f"https://example.com/hop{redirects}"
        assert result.redirect_chain == [
            f"https://example.com/hop{i}" for i in range(redirects)
        ]
        assert validated == [
            f"https://example.com/hop{i}" for i in range(redirects + 1)
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("max_redirects", [0, 1, 5])
    async def test_redirect_without_location_is_final(self, max_redirects: int) -> None:
        """A 3xx with no Location is final at any hop; status is reported."""
        hops = [
            _make_redirect(f"https://example.com/h{i + 1}")
            for i in range(max_redirects)
        ]
        hops.append(_make_response(status_code=302, content=b"gone", headers={}))
        with (
            patch(
                "url_validator.socket.getaddrinfo",
                return_value=_fake_addrinfo(),
            ),
            patch(
                "httpx.AsyncClient.stream",
                side_effect=_stream_side_effect(*hops),
            ),
        ):
            result = await fetch_url(
                "https://example.com/h0", max_redirects=max_redirects
            )
        assert result.status_code == 302
        assert result.status_code != 0
        assert result.final_url == f"https://example.com/h{max_redirects}"
        assert len(result.redirect_chain) == max_redirects

    @pytest.mark.asyncio
    async def test_redirect_to_private_ip_rejected(self) -> None:
        """Redirect destination resolving to private IP must be rejected."""
        call_count = 0

        def _varying_addrinfo(host: str, port: int) -> list[AddrInfo]:
            nonlocal call_count
            call_count += 1
            if call_count <= 1:
                # First call (original URL) — public
                return _fake_addrinfo("93.184.216.34")
            # Second call (redirect destination) — private
            return _fake_addrinfo("10.0.0.1")

        responses = [
            _make_redirect("https://evil.internal/admin"),
        ]
        with (
            patch(
                "url_validator.socket.getaddrinfo",
                side_effect=_varying_addrinfo,
            ),
            patch(
                "httpx.AsyncClient.stream",
                side_effect=_stream_side_effect(*responses),
            ),
            pytest.raises(PrivateIPError),
        ):
            await fetch_url("https://legit.example.com/")

    @pytest.mark.asyncio
    async def test_relative_redirect_resolved(self) -> None:
        """Relative Location headers must be resolved against current URL."""
        responses = [
            _make_redirect("/new-path"),
            _make_response(content=b"Resolved"),
        ]
        with (
            patch(
                "url_validator.socket.getaddrinfo",
                return_value=_fake_addrinfo(),
            ),
            patch(
                "httpx.AsyncClient.stream",
                side_effect=_stream_side_effect(*responses),
            ),
        ):
            result = await fetch_url("https://example.com/old-path")

        assert result.final_url == "https://example.com/new-path"
        assert result.redirect_chain == ["https://example.com/old-path"]


# ---------------------------------------------------------------------------
# Domain change detection
# ---------------------------------------------------------------------------


class TestDomainChangeDetection:
    """Domain changes on redirect must be flagged."""

    @pytest.mark.asyncio
    async def test_domain_change_flagged(self) -> None:
        responses = [
            _make_redirect("https://other-domain.com/page"),
            _make_response(content=b"New domain"),
        ]
        with (
            patch(
                "url_validator.socket.getaddrinfo",
                return_value=_fake_addrinfo(),
            ),
            patch(
                "httpx.AsyncClient.stream",
                side_effect=_stream_side_effect(*responses),
            ),
        ):
            result = await fetch_url("https://example.com/start")

        assert result.domain_changed_on_redirect is True
        assert result.final_url == "https://other-domain.com/page"

    @pytest.mark.asyncio
    async def test_same_domain_not_flagged(self) -> None:
        responses = [
            _make_redirect("https://example.com/other-page"),
            _make_response(content=b"Same domain"),
        ]
        with (
            patch(
                "url_validator.socket.getaddrinfo",
                return_value=_fake_addrinfo(),
            ),
            patch(
                "httpx.AsyncClient.stream",
                side_effect=_stream_side_effect(*responses),
            ),
        ):
            result = await fetch_url("https://example.com/start")

        assert result.domain_changed_on_redirect is False

    @pytest.mark.asyncio
    async def test_no_redirect_no_domain_change(self) -> None:
        with (
            patch(
                "url_validator.socket.getaddrinfo",
                return_value=_fake_addrinfo(),
            ),
            patch(
                "httpx.AsyncClient.stream",
                return_value=_make_stream_cm(_make_response()),
            ),
        ):
            result = await fetch_url("https://example.com/")

        assert result.domain_changed_on_redirect is False


# ---------------------------------------------------------------------------
# User-Agent rotation
# ---------------------------------------------------------------------------


class TestUserAgentRotation:
    """User-Agent must be selected from the configured pool."""

    @pytest.mark.asyncio
    async def test_custom_ua_used(self) -> None:
        mock_stream = MagicMock(return_value=_make_stream_cm(_make_response()))
        with (
            patch(
                "url_validator.socket.getaddrinfo",
                return_value=_fake_addrinfo(),
            ),
            patch("httpx.AsyncClient.stream", mock_stream),
        ):
            await fetch_url(
                "https://example.com/",
                user_agents=["TestBot/1.0"],
            )

        call_args = mock_stream.call_args
        assert call_args.kwargs.get("headers", {}).get("User-Agent") == "TestBot/1.0"

    @pytest.mark.asyncio
    async def test_default_ua_from_pool(self) -> None:
        mock_stream = MagicMock(return_value=_make_stream_cm(_make_response()))
        with (
            patch(
                "url_validator.socket.getaddrinfo",
                return_value=_fake_addrinfo(),
            ),
            patch("httpx.AsyncClient.stream", mock_stream),
        ):
            await fetch_url("https://example.com/")

        call_args = mock_stream.call_args
        ua = call_args.kwargs.get("headers", {}).get("User-Agent", "")
        assert ua in DEFAULT_USER_AGENTS

    @pytest.mark.asyncio
    async def test_ua_rotation_randomness(self) -> None:
        """Multiple calls should eventually select different UAs."""
        seen_uas: set[str] = set()
        for _ in range(50):
            mock_stream = MagicMock(return_value=_make_stream_cm(_make_response()))
            with (
                patch(
                    "url_validator.socket.getaddrinfo",
                    return_value=_fake_addrinfo(),
                ),
                patch("httpx.AsyncClient.stream", mock_stream),
            ):
                await fetch_url("https://example.com/")
            call_args = mock_stream.call_args
            ua = call_args.kwargs.get("headers", {}).get("User-Agent", "")
            seen_uas.add(ua)

        # With 5 default UAs and 50 calls, we should see at least 2
        assert len(seen_uas) >= 2


# ---------------------------------------------------------------------------
# Timeout enforcement
# ---------------------------------------------------------------------------


class TestTimeoutEnforcement:
    """Per-request timeout must be enforced."""

    @pytest.mark.asyncio
    async def test_timeout_propagated(self) -> None:
        """httpx.AsyncClient should be created with the specified timeout."""
        with (
            patch(
                "url_validator.socket.getaddrinfo",
                return_value=_fake_addrinfo(),
            ),
            patch(
                "pipeline.stage5_url_audit.httpx.AsyncClient",
            ) as mock_client_cls,
        ):
            mock_client = MagicMock()
            mock_client.stream.return_value = _make_stream_cm(_make_response())
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_client_cls.return_value = mock_client

            await fetch_url("https://example.com/", timeout=15.0)

            call_kwargs = mock_client_cls.call_args
            assert call_kwargs.kwargs["timeout"] == 15.0
            assert call_kwargs.kwargs["follow_redirects"] is False
            assert "verify" in call_kwargs.kwargs  # SSL context

    @pytest.mark.asyncio
    async def test_default_timeout_is_30(self) -> None:
        assert DEFAULT_TIMEOUT == 30.0

    @pytest.mark.asyncio
    async def test_timeout_exception_propagates(self) -> None:
        """httpx.TimeoutException should propagate to caller."""
        timeout_cm = MagicMock()
        timeout_cm.__aenter__ = AsyncMock(
            side_effect=httpx.TimeoutException("timed out")
        )
        timeout_cm.__aexit__ = AsyncMock(return_value=False)
        with (
            patch(
                "url_validator.socket.getaddrinfo",
                return_value=_fake_addrinfo(),
            ),
            patch(
                "httpx.AsyncClient.stream",
                return_value=timeout_cm,
            ),
            pytest.raises(httpx.TimeoutException),
        ):
            await fetch_url("https://slow.example.com/")


# ---------------------------------------------------------------------------
# Streaming byte-cap (US-003)
# ---------------------------------------------------------------------------


class TestStreamingByteCap:
    """Incremental byte cap must abort oversized responses mid-stream."""

    @pytest.mark.asyncio
    async def test_body_exceeds_cap_raises(self) -> None:
        """Response body exceeding max_content_bytes raises ContentTooLargeError."""
        large_body = b"X" * 200
        with (
            patch("url_validator.socket.getaddrinfo", return_value=_fake_addrinfo()),
            patch(
                "httpx.AsyncClient.stream",
                return_value=_make_stream_cm(_make_response(content=large_body)),
            ),
            pytest.raises(ContentTooLargeError),
        ):
            await fetch_url("https://example.com/", max_content_bytes=100)

    @pytest.mark.asyncio
    async def test_body_exactly_at_limit_succeeds(self) -> None:
        """Body exactly at max_content_bytes must succeed (cap is exclusive)."""
        body = b"A" * 100
        with (
            patch("url_validator.socket.getaddrinfo", return_value=_fake_addrinfo()),
            patch(
                "httpx.AsyncClient.stream",
                return_value=_make_stream_cm(_make_response(content=body)),
            ),
        ):
            result = await fetch_url("https://example.com/", max_content_bytes=100)
        assert result.response_body == body

    @pytest.mark.asyncio
    async def test_content_length_fast_reject(self) -> None:
        """Honest Content-Length over cap is rejected before streaming starts."""
        with (
            patch("url_validator.socket.getaddrinfo", return_value=_fake_addrinfo()),
            patch(
                "httpx.AsyncClient.stream",
                return_value=_make_stream_cm(
                    _make_response(
                        content=b"body",
                        headers={"content-length": "9999999"},
                    )
                ),
            ),
            pytest.raises(ContentTooLargeError, match="Content-Length"),
        ):
            await fetch_url("https://example.com/", max_content_bytes=100)

    @pytest.mark.asyncio
    async def test_redirect_hop_large_body_not_buffered(self) -> None:
        """Redirect hop body is never read — a large redirect body does not OOM.

        The redirect response is exited without reading its body; only
        the Location header is consumed. Setting max_content_bytes very small
        confirms the 1 MB redirect body does not trigger ContentTooLargeError.
        """
        redirect_resp = httpx.Response(
            status_code=301,
            content=b"R" * 1_000_000,  # 1 MB — would fail if buffered
            headers={
                "location": "https://example.com/final",
                "content-type": "text/html",
            },
            request=httpx.Request("GET", "https://example.com/start"),
        )
        final_resp = _make_response(content=b"Final")

        with (
            patch("url_validator.socket.getaddrinfo", return_value=_fake_addrinfo()),
            patch(
                "httpx.AsyncClient.stream",
                side_effect=_stream_side_effect(redirect_resp, final_resp),
            ),
        ):
            result = await fetch_url(
                "https://example.com/start",
                max_content_bytes=50,  # 1 MB redirect would exceed this
            )

        assert result.response_body == b"Final"
        assert result.redirect_chain == ["https://example.com/start"]
        assert result.final_url == "https://example.com/final"

    @pytest.mark.asyncio
    async def test_small_body_within_cap_succeeds(self) -> None:
        """Normal small response is returned correctly."""
        with (
            patch("url_validator.socket.getaddrinfo", return_value=_fake_addrinfo()),
            patch(
                "httpx.AsyncClient.stream",
                return_value=_make_stream_cm(_make_response(content=b"hello")),
            ),
        ):
            result = await fetch_url("https://example.com/", max_content_bytes=1024)
        assert result.response_body == b"hello"
        assert result.status_code == 200


class TestBoundedDecoding:
    """The body is decoded by Forage's bounded reader, never httpx's decoder."""

    @pytest.mark.asyncio
    async def test_compressed_bomb_is_bounded_per_decompress_call(self) -> None:
        """A small gzip stream that inflates past the cap is refused, and no
        single decompress call returns more than the cap plus one byte."""
        compressed = gzip.compress(b"\0" * 4_000_000)
        assert len(compressed) < 100_000  # under the cap on the wire
        response = _make_response(
            content=compressed, headers={"content-encoding": "gzip"}
        )
        with (
            patch("url_validator.socket.getaddrinfo", return_value=_fake_addrinfo()),
            patch("httpx.AsyncClient.stream", return_value=_make_stream_cm(response)),
            record_decompressors() as recording,
            pytest.raises(ContentTooLargeError, match="Response body exceeds"),
        ):
            await fetch_url("https://example.com/", max_content_bytes=100_000)
        assert recording.calls > 0
        assert recording.largest_output <= 100_000 + 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("encoding", ["gzip", "deflate", "raw"])
    async def test_supported_compression_is_decoded(self, encoding: str) -> None:
        body = b"<html>compressed page</html>"
        encoded = (
            gzip.compress(body)
            if encoding == "gzip"
            else zlib.compress(
                body, wbits=-zlib.MAX_WBITS if encoding == "raw" else zlib.MAX_WBITS
            )
        )
        response = _make_response(
            content=encoded,
            headers={"content-encoding": "deflate" if encoding == "raw" else encoding},
        )
        with (
            patch("url_validator.socket.getaddrinfo", return_value=_fake_addrinfo()),
            patch("httpx.AsyncClient.stream", return_value=_make_stream_cm(response)),
        ):
            result = await fetch_url("https://example.com/")
        assert result.response_body == body

    @pytest.mark.asyncio
    async def test_unsupported_encoding_is_refused(self) -> None:
        """An encoding the bounded reader cannot decode is refused, not passed
        through as raw bytes into extraction."""
        response = _make_response(
            content=b"\x1b\x00\x00", headers={"content-encoding": "br"}
        )
        with (
            patch("url_validator.socket.getaddrinfo", return_value=_fake_addrinfo()),
            patch("httpx.AsyncClient.stream", return_value=_make_stream_cm(response)),
            pytest.raises(UnsupportedEncoding),
        ):
            await fetch_url("https://example.com/")

    @pytest.mark.asyncio
    async def test_truncated_stream_is_malformed(self) -> None:
        response = _make_response(
            content=gzip.compress(b"<html>page</html>")[:-8],
            headers={"content-encoding": "gzip"},
        )
        with (
            patch("url_validator.socket.getaddrinfo", return_value=_fake_addrinfo()),
            patch("httpx.AsyncClient.stream", return_value=_make_stream_cm(response)),
            pytest.raises(MalformedBody),
        ):
            await fetch_url("https://example.com/")

    @pytest.mark.asyncio
    async def test_accept_encoding_is_pinned_to_advertised_set(self) -> None:
        with (
            patch("url_validator.socket.getaddrinfo", return_value=_fake_addrinfo()),
            patch(
                "httpx.AsyncClient.stream",
                return_value=_make_stream_cm(_make_response()),
            ) as mock_stream,
        ):
            await fetch_url("https://example.com/")
        headers = mock_stream.call_args.kwargs["headers"]
        assert headers["Accept-Encoding"] == "gzip, deflate"


# ---------------------------------------------------------------------------
# FetchResult dataclass structure
# ---------------------------------------------------------------------------


class TestFetchResultStructure:
    """Verify FetchResult dataclass shape and defaults."""

    def test_frozen(self) -> None:
        result = FetchResult(final_url="https://example.com")
        assert_frozen(result, "final_url", "other")

    def test_defaults(self) -> None:
        result = FetchResult(final_url="https://example.com")
        assert result.redirect_chain == []
        assert result.domain_changed_on_redirect is False
        assert result.response_body == b""
        assert result.content_type == ""
        assert result.status_code == 0


# ---------------------------------------------------------------------------
# Challenge detection (fetch-outcome US-002)
# ---------------------------------------------------------------------------

_CF_BODY = b"<html><script>window._cf_chl_opt = {cvId: '3'};</script></html>"
_ANUBIS_BODY = b'<html><script id="anubis_version" type="application/json">"1"</script>'
_AKAMAI_BODY = b'<html><div id="sec-if-cpt-container"></div></html>'


async def _fetch_with(response: httpx.Response) -> FetchResult:
    with (
        patch("url_validator.socket.getaddrinfo", return_value=_fake_addrinfo()),
        patch("httpx.AsyncClient.stream", return_value=_make_stream_cm(response)),
    ):
        return await fetch_url("https://example.com/")


class TestChallengeHeaderCapture:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("headers", "cf", "waf"),
        [
            ({"cf-mitigated": "challenge"}, True, False),
            ({"CF-Mitigated": "  Challenge "}, True, False),
            ({"cf-mitigated": "challenged"}, False, False),
            ({"cf-mitigated": "xchallenge"}, False, False),
            ({"x-amzn-waf-action": "captcha"}, False, True),
            ({"X-Amzn-WAF-Action": " CHALLENGE"}, False, True),
            ({"x-amzn-waf-action": "block"}, False, False),
            ({}, False, False),
        ],
    )
    async def test_flags(self, headers: dict[str, str], cf: bool, waf: bool) -> None:
        result = await _fetch_with(_make_response(headers=headers))
        assert (result.cf_challenge, result.waf_challenge) == (cf, waf)

    @pytest.mark.asyncio
    async def test_repeated_header_any_value_counts(self) -> None:
        response = httpx.Response(
            200,
            headers=[
                ("content-type", "text/html"),
                ("cf-mitigated", "other"),
                ("cf-mitigated", "challenge"),
            ],
            stream=ChunkStream([b"x"]),
            request=httpx.Request("GET", "https://example.com"),
        )
        result = await _fetch_with(response)
        assert result.cf_challenge is True

    def test_defaults_false(self) -> None:
        r = FetchResult(final_url="https://example.com")
        assert (r.cf_challenge, r.waf_challenge) == (False, False)


class TestDetectChallenge:
    @pytest.mark.parametrize(
        ("cf", "waf", "body", "expected"),
        [
            (True, False, _CF_BODY, ("challenge_header", "challenge_marker")),
            (True, False, b"", ("challenge_header",)),
            (False, True, b"", ("challenge_header",)),
            (True, True, b"", ("challenge_header",)),
            (False, False, _ANUBIS_BODY, ("challenge_marker",)),
            (False, False, _AKAMAI_BODY, ("challenge_marker",)),
            (False, False, b"", ()),
        ],
    )
    def test_expected_tuples(
        self, cf: bool, waf: bool, body: bytes, expected: tuple[str, ...]
    ) -> None:
        assert detect_challenge(cf_challenge=cf, waf_challenge=waf, body=body) == (
            expected
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("value", ["challenged", "xchallenge"])
    async def test_near_miss_cf_header_is_empty(self, value: str) -> None:
        result = await _fetch_with(_make_response(headers={"cf-mitigated": value}))
        assert (
            detect_challenge(
                cf_challenge=result.cf_challenge,
                waf_challenge=result.waf_challenge,
                body=result.response_body,
            )
            == ()
        )

    def test_marker_ending_at_byte_65536_counts(self) -> None:
        m = b"window._cf_chl_opt"
        body = b"a" * (65536 - len(m)) + m
        assert len(body) == 65536
        assert detect_challenge(cf_challenge=False, waf_challenge=False, body=body) == (
            "challenge_marker",
        )

    def test_marker_straddling_byte_65536_does_not_count(self) -> None:
        m = b"window._cf_chl_opt"
        body = b"a" * (65536 - len(m) + 1) + m
        assert (
            detect_challenge(cf_challenge=False, waf_challenge=False, body=body) == ()
        )

    def test_marker_beyond_window_does_not_count(self) -> None:
        body = b"a" * 70000 + b"_cf_chl_opt window._cf_chl_opt"
        assert (
            detect_challenge(cf_challenge=False, waf_challenge=False, body=body) == ()
        )


def _page(body: str, head: str = "") -> bytes:
    return (
        f"<!doctype html><html><head><title>t</title>{head}</head>"
        f"<body>{body}</body></html>"
    ).encode()


_PROSE = "Lorem ipsum dolor sit amet, consectetur adipiscing elit. " * 12
_BENIGN_PAGES: list[bytes] = [
    _page(
        f"<article><h1>Post</h1><p>{_PROSE[:600]}</p>"
        + "".join(f'<a href="/l{i}">l{i}</a>' for i in range(5))
        + "</article>",
        '<script async src="https://www.googletagmanager.com/gtag/js?id=G-1"></script>'
        '<script type="application/ld+json">{"@type":"BlogPosting"}</script>',
    ),
    _page(
        "".join(
            f'<div class="result"><a href="https://e{i}.com">R{i}</a>'
            f"<p>snippet {i}</p></div>"
            for i in range(10)
        )
    ),
    _page(
        '<div id="__next"></div><script id="__NEXT_DATA__" type="application/json">'
        '{"props":{}}</script><script src="/_next/static/chunks/main.js"></script>'
    ),
    _page("<p>" + "x" * 150 + "</p>"),
    _page(
        "<p>Hello</p>",
        '<script src="/cdn-cgi/challenge-platform/scripts/jsd/main.js"></script>',
    ),
    _page(
        "<script>(function(){var s=document.createElement('script');"
        "s.src='/cdn-cgi/challenge-platform/h/b/scripts/jsd/x/main.js';})();</script>"
    ),
    _page(f"<p>{_PROSE}</p>").ljust(70000, b" ")
    + b"<p>quoting _cf_chl_opt window._cf_chl_opt</p>",
    _page("<h1>403 Forbidden</h1><p>You do not have access.</p>"),
    _page("<h1>429 Too Many Requests</h1>"),
    _page("<h1>503 Service Unavailable</h1><p>Try again later.</p>"),
    _page("<h1>Just a moment...</h1><p>Please wait.</p>"),
    _page("<p>Checking your browser before accessing the site.</p>"),
    _page("<p>Anubis is a proof-of-work tool; the anubis_version field.</p>"),
    _page("<p>The sec-if-cpt-container element is documented here.</p>"),
    _page("<code>_cf_chl_opt</code>"),
    _page("<form><input name=q></form><p>Search the docs</p>"),
    b"",
    b"plain text, no markup at all",
    b'{"status":"ok","data":[1,2,3]}',
    _page("<noscript>Enable JavaScript</noscript><div id=root></div>"),
    _page("<table>" + "<tr><td>1</td></tr>" * 50 + "</table>"),
    _page('<iframe src="https://www.google.com/recaptcha/api2/anchor"></iframe>'),
]


class TestBenignPages:
    def test_at_least_twenty_fixtures(self) -> None:
        assert len(_BENIGN_PAGES) >= 20

    @pytest.mark.parametrize("index", range(len(_BENIGN_PAGES)))
    def test_benign_yields_empty(self, index: int) -> None:
        assert (
            detect_challenge(
                cf_challenge=False, waf_challenge=False, body=_BENIGN_PAGES[index]
            )
            == ()
        )


# Synthetic pages: the AWS src is absolute and its path segment is a placeholder.
_AWS_SCRIPT = '<script src="https://example.com/__challenge_x/y/challenge.js"></script>'
_NEW_CHALLENGE_PAGES: list[bytes] = [
    _page("", _AWS_SCRIPT),
    _page('<div id="sec-if-container"></div>'),
    _page('<iframe id="sec-cpt-if"></iframe>'),
]
_NEW_NEAR_MISS_PAGES: list[bytes] = [
    _page("<p>Paths under /__challenge_ are reserved.</p>"),
    _page('<script src="/static/challenge.js"></script>'),
    _page("<p>Please verify you're not a robot.</p>"),
    _page("<p>This site is served by Akamai.</p>"),
    _page('<div id="challenge-container"></div>'),
]


class TestNewChallengeMarkers:
    @pytest.mark.parametrize("body", _NEW_CHALLENGE_PAGES)
    def test_flagged(self, body: bytes) -> None:
        assert detect_challenge(cf_challenge=False, waf_challenge=False, body=body) == (
            "challenge_marker",
        )

    @pytest.mark.parametrize("body", _NEW_NEAR_MISS_PAGES)
    def test_near_miss_is_empty(self, body: bytes) -> None:
        assert (
            detect_challenge(cf_challenge=False, waf_challenge=False, body=body) == ()
        )

    @pytest.mark.parametrize("body", _NEW_CHALLENGE_PAGES)
    def test_beyond_window_does_not_count(self, body: bytes) -> None:
        padded = b" " * 65536 + body
        assert (
            detect_challenge(cf_challenge=False, waf_challenge=False, body=padded) == ()
        )

    def test_all_of_group_split_by_window_does_not_count(self) -> None:
        body = b"/__challenge_".ljust(65536, b" ") + b"/challenge.js"
        assert (
            detect_challenge(cf_challenge=False, waf_challenge=False, body=body) == ()
        )
