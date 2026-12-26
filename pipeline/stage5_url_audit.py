"""Stage 5 -- URL audit, RFC1918 validation, and HTTP fetch.

Performs outbound URL fetching with:
- RFC1918 / private-IP rejection before any HTTP request
- DNS rebinding protection via manual redirect following
- Domain blocklist enforcement
- User-Agent rotation
- Redirect chain tracking with domain-change detection

This stage runs BEFORE Stages 1-4 in the pipeline — it is the stage
that actually retrieves content from the internet.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlparse, urlunparse

from pipeline.bounded_body import BodyTooLarge, read_bounded_stream
from pipeline.contract import ChallengeSignal
from pipeline.fetch_transport import (
    FetchTransport,
    HttpxTransport,
    PinnedRequest,
    default_port,
)
from url_validator import validate_url

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 30.0
DEFAULT_MAX_REDIRECTS = 5
DEFAULT_MAX_CONTENT_BYTES = 10 * 1024 * 1024  # 10 MB

# httpx's own ``is_redirect``: exactly these statuses, and only with a Location.
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


class ContentTooLargeError(Exception):
    """Raised when the response body exceeds the maximum size."""


DEFAULT_USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:128.0) Gecko/20100101 Firefox/128.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:128.0) "
    "Gecko/20100101 Firefox/128.0",
]


# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FetchResult:
    """Result of the Stage 5 URL fetch and audit."""

    final_url: str
    redirect_chain: list[str] = field(default_factory=list[str])
    domain_changed_on_redirect: bool = False
    response_body: bytes = b""
    content_type: str = ""
    status_code: int = 0
    # Final-hop challenge header evidence. Booleans only: the raw header
    # values are never stored or logged.
    cf_challenge: bool = False
    waf_challenge: bool = False


_CHALLENGE_MARKER_WINDOW = 65536
# Each entry is an all-of group: every part must appear inside the window.
_CHALLENGE_MARKERS: tuple[tuple[bytes, ...], ...] = (
    (b"window._cf_chl_opt",),  # Cloudflare challenge page
    (b'id="anubis_version"',),  # Anubis
    (b'id="sec-if-cpt-container"',),  # Akamai
    (b'id="sec-if-container"',),  # Akamai, newer variant
    (b'id="sec-cpt-if"',),  # Akamai, newer variant
    (b"/__challenge_", b"/challenge.js"),  # AWS WAF challenge script
)
_WAF_CHALLENGE_ACTIONS = frozenset({"challenge", "captcha"})


def detect_challenge(
    *, cf_challenge: bool, waf_challenge: bool, body: bytes
) -> tuple[ChallengeSignal, ...]:
    """Name precise evidence that a fetched page is a bot challenge.

    Pure. Feeds only a response field and the cache skip, never sanitization.
    Signals come back in fixed order, deduplicated.
    """
    signals: list[ChallengeSignal] = []
    if cf_challenge or waf_challenge:
        signals.append("challenge_header")
    window = body[:_CHALLENGE_MARKER_WINDOW]
    if any(
        all(window.find(part) != -1 for part in group) for group in _CHALLENGE_MARKERS
    ):
        signals.append("challenge_marker")
    return tuple(signals)


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class TooManyRedirectsError(Exception):
    """Raised when the redirect chain exceeds the maximum length."""


# ---------------------------------------------------------------------------
# Fetch implementation
# ---------------------------------------------------------------------------


async def fetch_url(
    url: str,
    *,
    blocked_domains: list[str] | None = None,
    user_agents: list[str] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    max_redirects: int = DEFAULT_MAX_REDIRECTS,
    max_content_bytes: int = DEFAULT_MAX_CONTENT_BYTES,
    transport: FetchTransport | None = None,
) -> FetchResult:
    """Fetch a URL with RFC1918 validation, DNS pinning, and redirect tracking.

    Parameters
    ----------
    url:
        The URL to fetch.
    blocked_domains:
        Domains to reject outright (no HTTP request made).
    user_agents:
        Pool of User-Agent strings to rotate through.  If ``None``,
        uses :data:`DEFAULT_USER_AGENTS`.
    timeout:
        Per-request timeout in seconds (default 30).
    transport:
        The HTTP client carrying each pinned hop (default: httpx).
    max_redirects:
        Maximum number of redirects to follow (default 5).

    Returns
    -------
    FetchResult with the final URL, redirect chain, response body, etc.

    Raises
    ------
    PrivateIPError
        If any URL (initial or redirect) resolves to a private IP.
    BlockedDomainError
        If any URL's domain is on the blocklist.
    TooManyRedirectsError
        If the redirect chain exceeds *max_redirects*.
    httpx.TimeoutException or TimeoutError
        If any individual request exceeds *timeout* (the httpx transport
        raises the former, the impersonate transport the latter).
    """
    ua_pool = user_agents if user_agents is not None else DEFAULT_USER_AGENTS
    redirect_chain: list[str] = []
    current_url = url
    active_transport: FetchTransport = (
        transport if transport is not None else HttpxTransport()
    )

    async with active_transport.open(timeout=timeout, user_agents=ua_pool) as opener:
        while True:
            # Validate the current URL against RFC1918 + blocklist
            # and capture the resolved IP for DNS pinning
            resolved_ip, hostname = await validate_url(current_url, blocked_domains)

            # DNS pinning: the transport connects to the validated IP and
            # sends the original hostname as Host / SNI. This prevents DNS
            # rebinding, where a second resolution returns a private IP.
            parsed = urlparse(current_url)
            pinned = PinnedRequest(
                scheme=parsed.scheme,
                hostname=hostname,
                ip=resolved_ip,
                port=parsed.port or default_port(parsed.scheme),
                target=urlunparse(
                    ("", "", parsed.path or "/", parsed.params, parsed.query, "")
                ),
            )

            async with opener.hop(pinned) as response:
                location = response.header("location") or ""
                if response.status_code in _REDIRECT_STATUSES and location:
                    # Bound check BEFORE the append and before ``current_url``
                    # is reassigned: the over-limit Location is never passed
                    # to validate_url, resolved or connected to.
                    if len(redirect_chain) >= max_redirects:
                        raise TooManyRedirectsError(
                            f"Exceeded {max_redirects} redirects for URL: {url}"
                        )
                    redirect_chain.append(current_url)
                    # Resolve relative redirects
                    current_url = urljoin(current_url, location)
                    # Leaving the hop without reading the body closes the
                    # connection, discarding anything the server is sending.
                    continue
                # A 3xx without Location is final at any hop (its URL is not
                # appended to the chain).

                # Final response (non-redirect, or redirect with no Location).
                # Fast-reject on Content-Length before reading any body bytes.
                cl = response.header("content-length")
                if cl and cl.isdigit() and int(cl) > max_content_bytes:
                    raise ContentTooLargeError(
                        f"Content-Length {cl} exceeds "
                        f"{max_content_bytes} bytes for URL: {url}"
                    )

                # Stream the raw body through Forage's own decoder, which
                # bounds every decompress call's *output* as well as the
                # accumulated total. An encoding outside the transport's set,
                # or a body that is not exactly one complete stream, raises
                # UnsupportedEncoding / MalformedBody, which surface as
                # fetch_error.
                try:
                    response_body = await read_bounded_stream(
                        response.aiter_raw(),
                        content_encoding=response.header("content-encoding"),
                        content_length=cl,
                        max_bytes=max_content_bytes,
                        accepted_encodings=active_transport.accepted_encodings,
                    )
                except BodyTooLarge:
                    raise ContentTooLargeError(
                        f"Response body exceeds "
                        f"{max_content_bytes} bytes for URL: {url}"
                    ) from None
                source_domain = urlparse(url).netloc
                final_domain = urlparse(current_url).netloc
                return FetchResult(
                    final_url=current_url,
                    redirect_chain=redirect_chain,
                    domain_changed_on_redirect=(
                        bool(redirect_chain) and source_domain != final_domain
                    ),
                    response_body=response_body,
                    content_type=response.header("content-type") or "",
                    status_code=response.status_code,
                    cf_challenge=any(
                        v.strip().lower() == "challenge"
                        for v in response.header_values("cf-mitigated")
                    ),
                    waf_challenge=any(
                        v.strip().lower() in _WAF_CHALLENGE_ACTIONS
                        for v in response.header_values("x-amzn-waf-action")
                    ),
                )
