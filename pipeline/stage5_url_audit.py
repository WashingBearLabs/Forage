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
import random
import ssl
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlparse, urlunparse

import httpx

from pipeline.bounded_body import BodyTooLarge, read_bounded_body
from pipeline.contract import ChallengeSignal
from url_validator import validate_url

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 30.0
DEFAULT_MAX_REDIRECTS = 5
DEFAULT_MAX_CONTENT_BYTES = 10 * 1024 * 1024  # 10 MB

# What this caller advertises, pinned per caller and independent of what is
# installed. httpx's own default grows ``br`` / ``zstd`` whenever those packages
# are importable -- and they now always are -- so leaving it to httpx would make
# the header follow the lockfile. ``read_bounded_body`` hands this caller only
# identity, gzip and deflate; a server that answered in ``br`` or ``zstd`` would
# be refused as an unsupported encoding. The impersonating transport pins its
# own, larger set.
_ACCEPT_ENCODING = "gzip, deflate"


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
_CHALLENGE_MARKERS = (
    b"window._cf_chl_opt",  # Cloudflare challenge page
    b'id="anubis_version"',  # Anubis
    b'id="sec-if-cpt-container"',  # Akamai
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
    if any(window.find(marker) != -1 for marker in _CHALLENGE_MARKERS):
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
    httpx.TimeoutException
        If any individual request exceeds *timeout*.
    """
    ua_pool = user_agents if user_agents is not None else DEFAULT_USER_AGENTS
    redirect_chain: list[str] = []
    current_url = url

    # Select a User-Agent for this fetch (one per top-level call)
    selected_ua = random.choice(ua_pool) if ua_pool else ""

    # Use stdlib SSL context — httpx's default context builder doesn't
    # always find system CA certs on all OpenSSL/Debian combinations.
    ssl_context = ssl.create_default_context()

    async with httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=False,
        verify=ssl_context,
    ) as client:
        while True:
            # Validate the current URL against RFC1918 + blocklist
            # and capture the resolved IP for DNS pinning
            resolved_ip, hostname = await validate_url(current_url, blocked_domains)

            # DNS pinning: rewrite URL to connect to the validated IP
            # and set Host header to the original hostname. This prevents
            # DNS rebinding attacks where a second resolution returns a
            # different (private) IP.
            parsed = urlparse(current_url)
            # For IPv6, wrap in brackets
            ip_host = f"[{resolved_ip}]" if ":" in resolved_ip else resolved_ip
            pinned_url = urlunparse(
                (
                    parsed.scheme,
                    f"{ip_host}:{parsed.port}" if parsed.port else ip_host,
                    parsed.path,
                    parsed.params,
                    parsed.query,
                    parsed.fragment,
                )
            )

            headers: dict[str, str] = {
                "Host": hostname,
                "Accept-Encoding": _ACCEPT_ENCODING,
            }
            if selected_ua:
                headers["User-Agent"] = selected_ua

            # TLS verification remains enabled. The SNI hostname extension
            # tells the server which certificate to present, resolving the
            # hostname/IP mismatch caused by DNS pinning. The Host header
            # ensures correct virtual-host routing.
            #
            # Streaming mode: headers are read immediately; body is only
            # read on demand via read_bounded_body(). This prevents a malicious
            # server from OOM-ing the sidecar by sending a multi-GB body
            # on any hop (redirect or final) before any size check runs.
            async with client.stream(
                "GET",
                pinned_url,
                headers=headers,
                extensions={"sni_hostname": hostname},
            ) as response:
                location = response.headers.get("location", "")
                if response.is_redirect and location:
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
                    # Exit streaming context without reading body.
                    # Closes the connection, discarding any body the
                    # server is sending — no bytes are buffered.
                    continue
                # A 3xx without Location is final at any hop (its URL is not
                # appended to the chain).

                # Final response (non-redirect, or redirect with no Location).
                # Fast-reject on Content-Length before reading any body bytes.
                cl = response.headers.get("content-length")
                if cl and cl.isdigit() and int(cl) > max_content_bytes:
                    raise ContentTooLargeError(
                        f"Content-Length {cl} exceeds "
                        f"{max_content_bytes} bytes for URL: {url}"
                    )

                # Stream the raw body through Forage's own decoder, which
                # bounds every decompress call's *output* as well as the
                # accumulated total. httpx's aiter_bytes() decoder has no
                # max_length, so a small gzip stream could allocate tens of
                # MB in one chunk before a running count ever saw it. An
                # encoding outside gzip/deflate, or a body that is not exactly
                # one complete stream, raises UnsupportedEncoding /
                # MalformedBody, which surface as fetch_error.
                try:
                    response_body = await read_bounded_body(
                        response, max_bytes=max_content_bytes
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
                    content_type=response.headers.get("content-type", ""),
                    status_code=response.status_code,
                    cf_challenge=any(
                        v.strip().lower() == "challenge"
                        for v in response.headers.get_list("cf-mitigated")
                    ),
                    waf_challenge=any(
                        v.strip().lower() in _WAF_CHALLENGE_ACTIONS
                        for v in response.headers.get_list("x-amzn-waf-action")
                    ),
                )
