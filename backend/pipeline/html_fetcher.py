import concurrent.futures
import ipaddress
import os
import re
import shutil
import subprocess
import threading
import time
import socket
import zlib
import requests
import charset_normalizer
import hashlib
import logging
from collections import OrderedDict
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser
from backend.crawler_identity import BOT_NAME, with_bot_token
from backend.database import execute_query, fetch_all, fetch_one
from backend.database.researchers import record_url_fetch_failure, record_url_fetch_success
from bs4 import BeautifulSoup
import urllib3.util.connection as _urllib3_cn

_DNS_RESOLVE_TIMEOUT = 10  # seconds; socket.getaddrinfo has no built-in timeout


class ResponseTooLarge(Exception):
    """Raised when a response exceeds FETCH_MAX_BYTES, or is still larger than
    CONTENT_MAX_BYTES after heavy non-content markup has been stripped."""
    pass


class LoginRequired(Exception):
    """Raised when a page redirects to a sign-in page instead of serving content.

    Classic Google Sites (sites.google.com/site/...) that Google retired, and
    private new Sites, 302 to accounts.google.com. That sign-in page is 1.25 MB,
    so these URLs used to fail as response_too_large; once compaction let it
    fit, it would have been stored as the researcher's page.
    """
    pass


# Sign-in hosts a redirect can land on. Public pages never redirect there, so
# the hop is not followed and the URL is recorded as login_required.
_LOGIN_HOSTS = frozenset({'accounts.google.com'})


def is_login_redirect(url: str) -> bool:
    """True if url is a sign-in page (see LoginRequired)."""
    host = (urlparse(url).hostname or '').lower()
    return host in _LOGIN_HOSTS


# Serialises access to the urllib3 create_connection monkey-patch so
# concurrent threads (e.g. parse-fast via ThreadPoolExecutor) don't race.
# Per-hostname locking allows concurrent fetches to different hosts.
_pin_dns_lock = threading.Lock()
_pin_dns_pins: dict[str, str] = {}  # hostname -> resolved_ip
# hostname -> number of active pins. Parallel fetch workers can pin the same
# host at once (one fetches it, another is redirected to it); the pin must
# outlive both, or the second request would connect unpinned.
_pin_dns_host_refs: dict[str, int] = {}
_pin_dns_refcount = 0
_original_create_connection = None


@contextmanager
def _pin_dns(hostname: str, resolved_ip: str):
    """Pin DNS resolution for a hostname to a specific IP.

    Prevents DNS rebinding between SSRF validation and the actual HTTP request
    by monkey-patching urllib3's connection creation to use the pre-resolved IP.
    Thread-safe: uses a pin registry so multiple hostnames can be pinned
    concurrently without serialising all fetches.
    """
    global _pin_dns_refcount, _original_create_connection

    with _pin_dns_lock:
        _pin_dns_pins[hostname] = resolved_ip
        _pin_dns_host_refs[hostname] = _pin_dns_host_refs.get(hostname, 0) + 1
        _pin_dns_refcount += 1
        if _pin_dns_refcount == 1:
            _original_create_connection = _urllib3_cn.create_connection

            def _pinned_create_connection(address, *args, **kwargs):
                host, port = address
                pinned_ip = _pin_dns_pins.get(host)
                if pinned_ip:
                    return _original_create_connection((pinned_ip, port), *args, **kwargs)
                return _original_create_connection(address, *args, **kwargs)

            _urllib3_cn.create_connection = _pinned_create_connection
    try:
        yield
    finally:
        with _pin_dns_lock:
            refs = _pin_dns_host_refs.get(hostname, 1) - 1
            if refs <= 0:
                _pin_dns_host_refs.pop(hostname, None)
                _pin_dns_pins.pop(hostname, None)
            else:
                _pin_dns_host_refs[hostname] = refs
            _pin_dns_refcount -= 1
            if _pin_dns_refcount == 0:
                _urllib3_cn.create_connection = _original_create_connection
                _original_create_connection = None


RATE_LIMIT_SECONDS = float(os.environ.get('SCRAPE_RATE_LIMIT_SECONDS', '2'))
RATE_LIMIT_FAST_SECONDS = float(os.environ.get('SCRAPE_RATE_LIMIT_FAST_SECONDS', '0.5'))
# A URL fetched within this share of SCRAPE_INTERVAL_HOURS is not fetched again
# (see HTMLFetcher._was_fetched_recently).
RECENT_FETCH_SHARE_OF_INTERVAL = 0.5
CONTENT_MAX_CHARS = int(os.environ.get('CONTENT_MAX_CHARS'))
# Stored-HTML limit. Pages above it are compacted (compact_html) before the
# check; only pages that are still larger are rejected as response_too_large.
CONTENT_MAX_BYTES = 1_000_000
# Download limit. Bodies are streamed and abandoned once they pass this, so a
# page never costs more than this much memory before compaction. Site builders
# (Squarespace, Wix, Google Sites, Webflow) inflate pages with inline CSS, SVG
# path data and JSON attributes; 1-2 MB raw pages compact to well under 1 MB.
FETCH_MAX_BYTES = int(os.environ.get('FETCH_MAX_BYTES', '10000000'))
_STREAM_CHUNK_BYTES = 64 * 1024
_CURL_FILESIZE_EXCEEDED = 63  # curl exit code for --max-filesize
# Browser-compatible base so sites keep serving normal HTML, followed by a bot
# token that names us and links the contact/removal page. Empty counts as
# unset: compose passes ${SCRAPER_USER_AGENT:-} through.
SCRAPER_USER_AGENT = with_bot_token(os.environ.get('SCRAPER_USER_AGENT') or (
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36'
))
# curl prints the response's status code after the body (--write-out).
_CURL_STATUS_MARK = b"\n__econ_newsfeed_http_status__="
_CURL_STATUS_SUFFIX = _CURL_STATUS_MARK.decode() + "%{http_code}"


def _split_curl_status(stdout: bytes) -> tuple[bytes, int | None]:
    """Body and HTTP status from curl output ending in _CURL_STATUS_SUFFIX."""
    body, mark, status = stdout.rpartition(_CURL_STATUS_MARK)
    if not mark:
        return stdout, None
    try:
        return body, int(status.strip())
    except ValueError:
        return body, None


def is_bot_challenge(headers) -> bool:
    """True for a CDN's bot challenge rather than an ordinary 403.

    Cloudflare marks challenge responses with ``cf-mitigated: challenge``
    (Dec 2026: every Elsevier Pure portal, robots.txt included). Passing one
    takes a browser running the challenge script, which we don't do, so
    neither a retry nor the curl fallback can help.
    """
    return (headers.get('cf-mitigated') or '').strip().lower() == 'challenge'


_curl_path: str | None | bool = False  # False: not looked up yet


def curl_available() -> bool:
    """Whether the curl binary exists (the API/scraper image has none)."""
    global _curl_path
    if _curl_path is False:
        _curl_path = shutil.which("curl")
        if _curl_path is None:
            logging.warning("curl is not installed: the 403 fallback is unavailable")
    return _curl_path is not None


# robots.txt groups that apply to us: our bot name, plus the legacy token.
ROBOTS_AGENTS = (BOT_NAME, 'HTMLFetcher/1.0')
_ROBOTS_CACHE_MAX = 500


# Large CDN/hosting platforms that can handle higher request rates.
# Matched by suffix so subdomains work (e.g. user.github.io matches github.io).
FAST_DOMAINS = (
    'sites.google.com',
    'github.io',
    'github.com',
    'scholar.google.com',
    'academia.edu',
    'researchgate.net',
    'ssrn.com',
)


def _is_fast_domain(hostname: str) -> bool:
    """Check if hostname matches a FAST_DOMAINS entry (exact or subdomain)."""
    for domain in FAST_DOMAINS:
        if hostname == domain or hostname.endswith('.' + domain):
            return True
    return False


# Heavy markup that carries no page text for extract_text_content(), removed
# only from pages over CONTENT_MAX_BYTES (see compact_html). Blocks are cut
# with a linear find() scan, not lazy regexes: an unterminated <!-- or <style
# made each regex attempt rescan to the end of the page (32k of them in a
# 1 MB page took 96 s). Like browsers, an unterminated block runs to the end
# of the page, and <script>/<style> end at their first closing tag.
_STYLE_BLOCKS = (('<style', '</style'), ('<svg', '</svg'))
_COMMENT_BLOCK = ('<!--', '-->')
# Scripts are dropped only if the steps above are not enough: new Google Sites
# embed page content as JSON in scripts, which the feed-event guard
# (_title_in_previous_snapshot) can match against archived snapshots.
_SCRIPT_BLOCKS = (('<script', '</script'), ('<noscript', '</noscript'))
_RE_DATA_URI = re.compile(r'data:[\w.+-]+/[\w.+-]+(?:;[\w=.+-]+)*;base64,[A-Za-z0-9+/=]+', re.I)
# Attribute values stop at a quote or a tag bracket, so a stray unterminated
# quote costs a scan to the next tag, not to the end of the page.
_RE_STYLE_ATTR = re.compile(r'\sstyle\s*=\s*(?:"[^"<>]*"|\'[^\'<>]*\')', re.I)
# Attribute values over 1 KB are builder state (Squarespace data-current-styles
# was 85% of one 1 MB page), not text. href is kept for link extraction.
_RE_HUGE_ATTR = re.compile(r'\s(?!href\b)[\w:.-]+\s*=\s*(?:"[^"<>]{1000,}"|\'[^\'<>]{1000,}\')', re.I)
_TAG_NAME_END = frozenset(' \t\r\n\f/>')


def _strip_blocks(html: str, blocks: tuple[tuple[str, str], ...]) -> str:
    """Remove <tag ...>...</tag> blocks (case-insensitive) in one linear pass.

    An opener counts only when followed by whitespace, '/' or '>' (so <svg
    does not match <svgfoo); '<!--' needs no such check. A block without a
    closer is cut to the end of the page.
    """
    lower = html.lower()
    out: list[str] = []
    pos = 0
    # Next opener position per block type, recomputed only once passed, so
    # the whole scan stays linear however the openers interleave.
    upcoming: dict[str, int] = {}

    def next_opener(opener: str) -> int:
        start = upcoming.get(opener, pos)
        if start != -1 and start < pos:
            start = pos
        if start == -1:
            return -1
        start = lower.find(opener, start)
        while start != -1 and opener[1] != '!' and (
                start + len(opener) < len(lower)
                and lower[start + len(opener)] not in _TAG_NAME_END):
            start = lower.find(opener, start + 1)
        upcoming[opener] = start
        return start

    while True:
        best = None  # (start, opener, closer)
        for opener, closer in blocks:
            cached = upcoming.get(opener)
            start = cached if cached is not None and (cached == -1 or cached >= pos) else next_opener(opener)
            if start != -1 and (best is None or start < best[0]):
                best = (start, opener, closer)
        if best is None:
            out.append(html[pos:])
            break
        start, opener, closer = best
        out.append(html[pos:start])
        close = lower.find(closer, start + len(opener))
        if close == -1:
            break
        end = close + len(closer)
        if closer.startswith('</'):
            gt = lower.find('>', end)
            end = len(lower) if gt == -1 else gt + 1
        pos = end
    return ''.join(out)


def _utf8_len(text: str) -> int:
    return len(text.encode('utf-8', errors='replace'))


def compact_html(html: str, max_bytes: int | None = None) -> str:
    """Strip heavy non-text markup from a page larger than max_bytes.

    Pages within the limit are returned unchanged, so stored HTML, hashes and
    snapshots of ordinary pages are byte-for-byte what they were. Larger pages
    lose, in order and only until they fit: inline CSS, SVG, comments, data:
    URIs and >1 KB attribute values (none of which reach extracted text, except
    SVG labels such as icon titles); then <script> and <noscript>.
    The result may still exceed max_bytes; callers decide what to do then.
    """
    limit = CONTENT_MAX_BYTES if max_bytes is None else max_bytes
    if _utf8_len(html) <= limit:
        return html
    html = _strip_blocks(html, _STYLE_BLOCKS + (_COMMENT_BLOCK,))
    html = _RE_DATA_URI.sub('data:,', html)
    html = _RE_STYLE_ATTR.sub('', html)
    html = _RE_HUGE_ATTR.sub('', html)
    if _utf8_len(html) <= limit:
        return html
    return _strip_blocks(html, _SCRIPT_BLOCKS)


# Boilerplate substrings to strip before hashing (case-insensitive).
# Keep this list short and conservative — only patterns confirmed as noise.
_BOILERPLATE_NOISE = [
    "search this site",
    "embedded files",
    "skip to main content",
    "skip to navigation",
    "report abuse",
    "page details",
    "page updated",
    "this site uses cookies from google to deliver its services and to analyze traffic",
    "learn more got it",
    "accept all cookies",
    "reject all cookies",
]

# Unicode quote characters to normalize to ASCII equivalents
_QUOTE_MAP = str.maketrans({
    '\u201c': '"',   # left double curly quote
    '\u201d': '"',   # right double curly quote
    '\u2018': "'",   # left single curly quote
    '\u2019': "'",   # right single curly quote
})

# Pre-compiled regex patterns used by normalize_text()
_RE_WHITESPACE = re.compile(r'[\s\u00a0]+')
_RE_CLOSING_PUNCT = re.compile(r' +([)\],;])')
_RE_DIGIT_SPLIT = re.compile(r'(\d) (\d)')


def page_cut_before_chunking(raw_html: str | None, stored_text: str | None,
                             raw_text: str | None = None) -> bool:
    """Whether extractions before chunking (#283) saw only part of this page.

    They read the raw extracted text cut at CONTENT_MAX_CHARS and normalized
    it after the cut, so the raw text's length decides, not the stored
    (normalized, shorter) text's. Without stored HTML, extraction reads the
    stored text, so its length decides. Shared by extraction
    (tail_never_extracted) and the queue's long-page re-reads
    (backend.database.extraction_queue), so both agree on every page.
    raw_text: extract_text_content(raw_html), if the caller already has it.
    """
    if raw_html:
        if raw_text is None:
            raw_text = HTMLFetcher.extract_text_content(raw_html)
        return len(raw_text) > CONTENT_MAX_CHARS
    return len(stored_text or '') > CONTENT_MAX_CHARS


class HTMLFetcher:
    _thread_local = threading.local()

    @staticmethod
    def _get_session() -> requests.Session:
        """Get or create a thread-local requests.Session."""
        if not hasattr(HTMLFetcher._thread_local, 'session'):
            s = requests.Session()
            s.headers.update({'User-Agent': SCRAPER_USER_AGENT})
            HTMLFetcher._thread_local.session = s
        return HTMLFetcher._thread_local.session

    # Per-domain rate limiting: domain -> last request timestamp
    _domain_last_request = {}
    # Protects creation of per-domain locks
    _domain_locks_global = threading.Lock()
    # Per-domain locks to make the rate-limit check-and-update atomic
    _domain_locks: dict = {}

    # Cache parsed robots.txt per origin (scheme://netloc).
    # Value is a RobotFileParser or None (fetch failed / non-200).
    # Capped at _ROBOTS_CACHE_MAX entries via LRU eviction (OrderedDict).
    # Guarded by _robots_lock: the scrape fetches from parallel workers.
    _robots_cache: OrderedDict = OrderedDict()
    _robots_lock = threading.Lock()

    @staticmethod
    def clear_robots_cache() -> None:
        with HTMLFetcher._robots_lock:
            HTMLFetcher._robots_cache.clear()

    @staticmethod
    def _set_robots_cache(origin: str, value):
        """Store a robots parser (or None) and evict the oldest entry if over capacity."""
        with HTMLFetcher._robots_lock:
            HTMLFetcher._robots_cache[origin] = value
            if len(HTMLFetcher._robots_cache) > _ROBOTS_CACHE_MAX:
                HTMLFetcher._robots_cache.popitem(last=False)

    @staticmethod
    def _get_robots_parser(url: str) -> "RobotFileParser | None":
        """Get or fetch the RobotFileParser for a URL's domain. Cached per origin."""
        parsed = urlparse(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        with HTMLFetcher._robots_lock:
            if origin in HTMLFetcher._robots_cache:
                HTMLFetcher._robots_cache.move_to_end(origin)
                return HTMLFetcher._robots_cache[origin]
        try:
            robots_url = f"{origin}/robots.txt"
            resp = requests.get(robots_url, timeout=10, headers={
                'User-Agent': SCRAPER_USER_AGENT,
            })
            if resp.status_code != 200:
                HTMLFetcher._set_robots_cache(origin, None)
                return None
            rp = RobotFileParser()
            rp.parse(resp.text.splitlines())
            HTMLFetcher._set_robots_cache(origin, rp)
            return rp
        except Exception:
            HTMLFetcher._set_robots_cache(origin, None)
            return None

    @staticmethod
    def is_allowed_by_robots(url: str) -> bool:
        """Check if the URL is allowed by the site's robots.txt. Cached per domain."""
        rp = HTMLFetcher._get_robots_parser(url)
        if rp is None:
            return True
        allowed = all(rp.can_fetch(agent, url) for agent in ROBOTS_AGENTS)
        if not allowed:
            logging.info(f"URL disallowed by robots.txt: {url}")
        return allowed

    @staticmethod
    def _resolve_hostname(hostname: str, timeout: float = _DNS_RESOLVE_TIMEOUT) -> str | None:
        """Resolve hostname to IP with a timeout guard.

        socket.getaddrinfo has no timeout parameter and can hang indefinitely
        on unresponsive DNS servers, which kills the scrape thread while the
        advisory lock connection survives.
        """
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(socket.getaddrinfo, hostname, None)
            try:
                result = future.result(timeout=timeout)
                return result[0][4][0]
            except concurrent.futures.TimeoutError:
                logging.warning("DNS resolution timed out after %ds for %s", timeout, hostname)
                return None
            except socket.gaierror:
                return None

    @staticmethod
    def validate_url(url: str) -> bool:
        """Validate a URL for SSRF protection. Returns True if safe."""
        safe, _ = HTMLFetcher.validate_url_with_pin(url)
        return safe

    @staticmethod
    def validate_url_with_pin(url: str) -> tuple[bool, str | None]:
        """Validate URL for SSRF and return (is_safe, resolved_ip).
        The resolved IP should be used for the actual HTTP request to prevent DNS rebinding."""
        try:
            parsed = urlparse(url)
        except Exception:
            return False, None

        if parsed.scheme not in ('http', 'https'):
            return False, None

        hostname = parsed.hostname
        if not hostname:
            return False, None

        if hostname in ('169.254.169.254', 'metadata.google.internal'):
            return False, None

        try:
            resolved_ip = HTMLFetcher._resolve_hostname(hostname)
            if resolved_ip is None:
                logging.warning("DNS resolution failed or timed out for: %s", url)
                return False, None
            ip = ipaddress.ip_address(resolved_ip)
            if HTMLFetcher._is_blocked_ip(ip):
                logging.warning("Rejected URL resolving to private/reserved IP: %s -> [redacted]", url)
                return False, None
        except (socket.gaierror, ValueError):
            logging.warning(f"Could not resolve hostname for URL: {url}")
            return False, None

        return True, resolved_ip

    @staticmethod
    def _is_blocked_ip(ip: "ipaddress.IPv4Address | ipaddress.IPv6Address") -> bool:
        """Return True if the resolved IP must not be fetched (SSRF guard).

        IPv4-mapped IPv6 (``::ffff:a.b.c.d``) is unwrapped to its IPv4 form
        first, so a mapped private/loopback IPv4 cannot slip past IPv6-only
        classification (whose results are Python-version dependent). In
        addition to the private/reserved/loopback/link-local set this blocks
        the unspecified range (``0.0.0.0`` / ``0.0.0.0/8`` / ``::``), which on
        Linux reaches localhost, and multicast (``224.0.0.0/4``)."""
        mapped = getattr(ip, "ipv4_mapped", None)
        if mapped is not None:
            ip = mapped
        return (
            ip.is_private
            or ip.is_reserved
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_unspecified
        )

    @staticmethod
    def _rate_limit(url: str) -> None:
        """Enforce per-domain rate limiting (thread-safe)."""
        domain = urlparse(url).hostname
        limit = RATE_LIMIT_FAST_SECONDS if _is_fast_domain(domain) else RATE_LIMIT_SECONDS
        with HTMLFetcher._domain_locks_global:
            if domain not in HTMLFetcher._domain_locks:
                HTMLFetcher._domain_locks[domain] = threading.Lock()
            domain_lock = HTMLFetcher._domain_locks[domain]
        with domain_lock:
            if domain in HTMLFetcher._domain_last_request:
                elapsed = time.time() - HTMLFetcher._domain_last_request[domain]
                if elapsed < limit:
                    wait = limit - elapsed
                    logging.info(f"Rate limiting: waiting {wait:.1f}s for {domain}")
                    time.sleep(wait)
            HTMLFetcher._domain_last_request[domain] = time.time()

    @staticmethod
    def fetch_html(url: str, timeout: int = 10, max_retries: int = 3, max_redirects: int = 5, resolved_ip: str | None = None) -> str | None:
        """
        Fetch HTML content from a given URL with exponential backoff.
        Retries on timeouts and 5xx server errors.
        Follows redirects manually with SSRF validation on each hop.

        Returns the HTML content as a string, or None on failure.
        """
        session = HTMLFetcher._get_session()
        redirects_remaining = max_redirects
        current_url = url

        # DNS pinning: force urllib3 to connect to the validated IP,
        # preserving the original hostname for TLS SNI and cert verification.
        # Pin registry supports multiple hostnames for redirect chains.
        if resolved_ip:
            pin_ctx = _pin_dns(urlparse(url).hostname, resolved_ip)
        else:
            pin_ctx = nullcontext()

        # Track extra pin contexts from redirect hops so we can clean them up.
        redirect_pin_ctxs = []

        with pin_ctx:
          try:
            while True:
                HTMLFetcher._rate_limit(current_url)
                for attempt in range(max_retries):
                    try:
                        response = session.get(current_url, timeout=timeout, allow_redirects=False, stream=True)
                        # stream=True: the body is read (and size-capped) only on
                        # success; closing releases the connection on every path.
                        try:
                            if response.status_code >= 500:
                                backoff = 2 ** attempt
                                logging.warning(f"Server error {response.status_code} for {current_url}. Retrying in {backoff}s (attempt {attempt + 1}/{max_retries})")
                                time.sleep(backoff)
                                continue
                            if response.status_code == 403:
                                if is_bot_challenge(response.headers):
                                    # A JavaScript challenge only a browser can
                                    # pass; we don't solve them, and curl gets
                                    # the same page.
                                    logging.warning("403 bot challenge (%s) for %s, not retried",
                                                    response.headers.get('Server', 'unknown'), current_url)
                                    return None
                                if not curl_available():
                                    logging.warning("403 from requests for %s; curl fallback unavailable "
                                                    "(curl not installed)", current_url)
                                    return None
                                logging.info("403 from requests for %s, falling back to curl", current_url)
                                # Re-validate to get a fresh resolved IP for curl
                                safe, curl_ip = HTMLFetcher.validate_url_with_pin(current_url)
                                if not safe:
                                    logging.warning("curl fallback blocked: URL failed SSRF check: %s", current_url)
                                    return None
                                return HTMLFetcher._fetch_with_curl(current_url, timeout, resolved_ip=curl_ip)
                            if response.status_code in (301, 302, 303, 307, 308):
                                if redirects_remaining <= 0:
                                    logging.warning(f"Redirect limit exceeded for {current_url}")
                                    return None
                                location = response.headers.get('Location')
                                if not location:
                                    logging.warning("Redirect with no Location header from %s", current_url)
                                    return None
                                redirect_url = urljoin(current_url, location)
                                if is_login_redirect(redirect_url):
                                    logging.warning("Redirect to sign-in page from %s: %s", current_url, redirect_url)
                                    raise LoginRequired(redirect_url)
                                safe, redirect_ip = HTMLFetcher.validate_url_with_pin(redirect_url)
                                if not safe:
                                    logging.warning(f"Blocked redirect to unsafe URL from {current_url}: {redirect_url}")
                                    return None
                                # Pin DNS for the redirect target hostname too
                                if redirect_ip:
                                    redir_ctx = _pin_dns(urlparse(redirect_url).hostname, redirect_ip)
                                    redir_ctx.__enter__()
                                    redirect_pin_ctxs.append(redir_ctx)
                                redirects_remaining -= 1
                                current_url = redirect_url
                                break
                            response.raise_for_status()
                            body = HTMLFetcher._read_body(response, current_url)
                            # Hand the capped body back to requests so .text keeps
                            # its usual charset detection and decoding.
                            response._content = body
                            response.encoding = response.apparent_encoding
                            html = HTMLFetcher._fit_html(response.text, current_url)
                            logging.info(f"Successfully fetched HTML content from {current_url}")
                            return html
                        finally:
                            response.close()
                    except requests.exceptions.Timeout:
                        backoff = 2 ** attempt
                        logging.warning(f"Timeout for {current_url}. Retrying in {backoff}s (attempt {attempt + 1}/{max_retries})")
                        time.sleep(backoff)
                    except requests.exceptions.RequestException as e:
                        logging.error("Request exception for %s: %s", current_url, type(e).__name__)
                        logging.error(f"Failed to fetch HTML content from {current_url} after {max_retries} attempts")
                        return None  # Non-retryable error
                else:
                    logging.error(f"Failed to fetch HTML content from {current_url} after {max_retries} attempts")
                    return None
          finally:
            for ctx in reversed(redirect_pin_ctxs):
                ctx.__exit__(None, None, None)

    @staticmethod
    def _read_body(response, url: str) -> bytes:
        """Read a streamed response body, raising ResponseTooLarge past FETCH_MAX_BYTES."""
        try:
            declared = int(response.headers.get('Content-Length') or 0)
        except (TypeError, ValueError):
            declared = 0
        if declared > FETCH_MAX_BYTES:
            logging.warning("Response too large (declared %d bytes) for %s, rejecting", declared, url)
            raise ResponseTooLarge(f"{declared} bytes declared")
        body = bytearray()
        for chunk in response.iter_content(_STREAM_CHUNK_BYTES):
            body += chunk
            if len(body) > FETCH_MAX_BYTES:
                logging.warning("Response too large (> %d bytes) for %s, rejecting", FETCH_MAX_BYTES, url)
                raise ResponseTooLarge(f"> {FETCH_MAX_BYTES} bytes")
        return bytes(body)

    @staticmethod
    def _fit_html(html: str, url: str) -> str:
        """Compact an oversized page; raise ResponseTooLarge if it still does not fit."""
        original = _utf8_len(html)
        if original <= CONTENT_MAX_BYTES:
            return html
        compacted = compact_html(html)
        size = _utf8_len(compacted)
        logging.info("Compacted %s from %d to %d bytes", url, original, size)
        if size > CONTENT_MAX_BYTES:
            logging.warning("Response too large after compaction (%d bytes) for %s, rejecting", size, url)
            raise ResponseTooLarge(f"{size} bytes after compaction")
        return compacted

    @staticmethod
    def _fetch_with_curl(url: str, timeout: int = 10, resolved_ip: str | None = None) -> str | None:
        """Fallback fetcher for a 403 from requests, using a curl subprocess.

        Logs the outcome with curl's HTTP status. Only a 2xx body is returned:
        without that check an error page curl received (403, 404, a redirect)
        would be stored as the researcher's page.
        """
        if not url.startswith(("http://", "https://")):
            logging.warning("curl fallback rejected non-HTTP URL: %s", url)
            return None
        try:
            cmd = ["curl", "-sS", "--max-time", str(timeout),
                   "--max-filesize", str(FETCH_MAX_BYTES),
                   "--user-agent", SCRAPER_USER_AGENT,
                   "--write-out", _CURL_STATUS_SUFFIX]
            # Pin DNS in curl to prevent rebinding between validation and fetch
            if resolved_ip:
                parsed = urlparse(url)
                port = parsed.port or (443 if parsed.scheme == "https" else 80)
                cmd.extend(["--resolve", f"{parsed.hostname}:{port}:{resolved_ip}"])
            cmd.extend(["--", url])
            # Capture bytes (no text=True): a non-UTF-8 or binary body (e.g. a PDF)
            # would otherwise make subprocess's strict decoder raise UnicodeDecodeError,
            # which is not an OSError and would abort the whole fetch run. We decode
            # the bytes ourselves below, mirroring the requests path's charset detection.
            result = subprocess.run(
                cmd,
                capture_output=True, timeout=timeout + 5,
            )
            if result.returncode == _CURL_FILESIZE_EXCEEDED:
                logging.warning("Response too large (> %d bytes) for %s via curl, rejecting", FETCH_MAX_BYTES, url)
                raise ResponseTooLarge(f"> {FETCH_MAX_BYTES} bytes")
            if result.returncode != 0:
                stderr = result.stderr.decode("utf-8", errors="replace").strip()
                logging.error("curl fallback failed for %s (exit %d): %s", url, result.returncode, stderr)
                return None
            body, status = _split_curl_status(result.stdout)
            if status is None or not 200 <= status < 300:
                logging.warning("curl fallback failed for %s: HTTP %s", url, status or "unknown")
                return None
            logging.info("curl fallback fetched %s: HTTP %d", url, status)
            return HTMLFetcher._fit_html(HTMLFetcher._decode_bytes(body), url)
        except (subprocess.TimeoutExpired, OSError) as e:
            logging.error("curl fallback error for %s: %s", url, e)
            return None

    @staticmethod
    def _decode_bytes(raw: bytes) -> str:
        """Decode fetched bytes to text, detecting the charset the way requests'
        apparent_encoding does, with a UTF-8/replace fallback so non-UTF-8 or
        binary bodies never raise UnicodeDecodeError."""
        if not raw:
            return ""
        match = charset_normalizer.from_bytes(raw).best()
        if match is not None:
            return str(match)
        return raw.decode("utf-8", errors="replace")

    @staticmethod
    def extract_text_content(html_content: str, *, include_links: bool = False) -> str:
        """Extract page content without site-wide navigation and recommendations."""
        soup = HTMLFetcher.content_soup(html_content, include_links=include_links)
        return soup.get_text(separator='\n', strip=True)

    @staticmethod
    def content_soup(html_content: str, *, include_links: bool = False) -> BeautifulSoup:
        """Parse a page and drop site chrome (scripts, nav, header, footer, cookie banners).

        Shared by extract_text_content and the extraction chunker, so chunks
        contain exactly the text a single extraction call would see.
        """
        soup = BeautifulSoup(html_content, 'html.parser')
        for element in soup.select(
            'script, style, noscript, nav, header, footer, aside, '
            '[role="navigation"], [role="contentinfo"], '
            '#footer, .footer, .site-footer, .region-footer, '
            '.cookie-banner, .cookie-consent'
        ):
            if element.name == 'header' and element.find_parent(['article', 'main']):
                continue
            element.decompose()
        if include_links:
            for anchor in soup.find_all('a', href=True):
                href = anchor['href']
                if href.startswith(('http://', 'https://')):
                    label = anchor.get_text(' ', strip=True)
                    anchor.replace_with(f"{label} ({href})" if label else href)
        return soup

    @staticmethod
    def hash_text_content(text_content: str) -> str:
        """
        Hash the text content using SHA-256.
        """
        return hashlib.sha256(text_content.encode('utf-8')).hexdigest()

    @staticmethod
    def normalize_text(text: str) -> str:
        """Normalize extracted text to reduce false-positive change detection.

        Applied transformations (in order):
        1. Curly/smart quotes → straight quotes
        2. All whitespace runs → single space
        3. Strip spaces before closing punctuation (e.g. "word )" → "word)")
        4. Remove spaces between digits to collapse Google Sites digit-split rendering
           (e.g. "202 6" → "2026")
        5. Known boilerplate substrings removed
        6. Final trim
        """
        text = text.translate(_QUOTE_MAP)
        text = _RE_WHITESPACE.sub(' ', text)
        text = _RE_CLOSING_PUNCT.sub(r'\1', text)
        text = _RE_DIGIT_SPLIT.sub(r'\1\2', text)
        for phrase in _BOILERPLATE_NOISE:
            text = re.sub(re.escape(phrase), '', text, flags=re.IGNORECASE)
        text = _RE_WHITESPACE.sub(' ', text).strip()
        return text

    @staticmethod
    def archive_snapshot(url_id: int) -> None:
        """Archive the current version of a URL into html_snapshots before it is overwritten.

        Called before save_text() upserts new content, whether or not the page
        was extracted, so a page waiting in the extraction queue keeps a record
        of every version (backend.pipeline.page_history). The normalized page
        text is stored zlib-compressed in text_compressed (about 3 KB a
        version, an eighth of the compressed raw HTML that older rows hold in
        raw_html_compressed, which is b'' here), with when the version was
        first fetched (content_changed_at) and last seen (timestamp).
        raw_html_hash is the SHA-256 of the stored text. Failures are logged,
        not raised.
        """
        try:
            row = fetch_one(
                "SELECT content, content_hash, timestamp, content_changed_at"
                " FROM html_content WHERE url_id = %s",
                (url_id,),
            )
            if not row:
                return
            text = row["content"]
            if not text:
                # Legacy rows kept only raw_html; derive the text it stands for.
                raw = HTMLFetcher.get_raw_html(url_id)
                if not raw:
                    logging.warning("Skipping snapshot archive for URL ID %s: no stored content", url_id)
                    return
                text = HTMLFetcher.normalize_text(HTMLFetcher.extract_text_content(raw))
            data = text.encode("utf-8")
            execute_query(
                """INSERT IGNORE INTO html_snapshots
                   (url_id, text_content_hash, raw_html_hash, raw_html_compressed,
                    text_compressed, snapshot_at, first_seen_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                (url_id, row["content_hash"], hashlib.sha256(data).hexdigest(), b"",
                 zlib.compress(data), row["timestamp"], row.get("content_changed_at")),
            )
            logging.info("Archived snapshot for URL ID %s (hash: %s)", url_id, row["content_hash"])
        except Exception as e:
            logging.warning("Failed to archive snapshot for URL ID %s: %s", url_id, e)

    @staticmethod
    def snapshot_text(text_compressed: bytes | None, raw_html_compressed: bytes | None) -> str | None:
        """Normalized page text of an html_snapshots row, in either storage format.

        Rows written since page history keep the text (text_compressed); older
        rows keep the raw HTML, which is cleaned the way the fetcher cleans a
        page so the two compare. None for an empty or unreadable row.
        """
        if text_compressed:
            return HTMLFetcher.normalize_text(zlib.decompress(text_compressed).decode("utf-8", errors="replace"))
        if raw_html_compressed:
            raw_html = zlib.decompress(raw_html_compressed).decode("utf-8", errors="replace")
            return HTMLFetcher.normalize_text(HTMLFetcher.extract_text_content(raw_html))
        return None

    @staticmethod
    def get_snapshot(url_id: int, snapshot_id: int) -> str | None:
        """Retrieve and decompress a historical snapshot.

        Returns the raw HTML of an older row, or the normalized text of a row
        written since page history (see archive_snapshot); None if not found.
        Raises ValueError if integrity check fails.
        """
        row = fetch_one(
            "SELECT raw_html_compressed, text_compressed, raw_html_hash FROM html_snapshots"
            " WHERE id = %s AND url_id = %s",
            (snapshot_id, url_id),
        )
        if not row:
            return None

        raw_bytes = zlib.decompress(row.get("text_compressed") or row["raw_html_compressed"])
        actual_hash = hashlib.sha256(raw_bytes).hexdigest()
        if actual_hash != row["raw_html_hash"]:
            raise ValueError(
                f"Integrity check failed for snapshot {snapshot_id}: "
                f"expected {row['raw_html_hash']}, got {actual_hash}"
            )
        return raw_bytes.decode("utf-8")

    @staticmethod
    def list_snapshots(url_id: int) -> list[dict]:
        """List all snapshots for a URL, ordered by most recent first."""
        return fetch_all(
            "SELECT id, text_content_hash, raw_html_hash, snapshot_at "
            "FROM html_snapshots WHERE url_id = %s ORDER BY snapshot_at DESC",
            (url_id,),
        )

    @staticmethod
    def save_text(url_id: int, text_content: str, text_hash: str, researcher_id: int, raw_html=None) -> None:
        """
        Save pre-extracted text content and hash to the database using upsert.
        Also stores raw_html if provided. Archives the old version before overwriting.
        """
        try:
            HTMLFetcher.archive_snapshot(url_id)
        except Exception as e:
            logging.warning("Unexpected error in archive_snapshot for URL ID %s: %s", url_id, e)

        query = """
            INSERT INTO html_content (url_id, content, content_hash, timestamp, researcher_id,
                                      content_changed_at, raw_html)
            VALUES (%s, %s, %s, %s, %s, %s, %s) AS new_row
            ON DUPLICATE KEY UPDATE
                -- Before content_hash: MySQL applies assignments left to right.
                -- Table-qualified: with the new_row alias, bare names are
                -- ambiguous (ERROR 1052) and the whole upsert fails.
                content_changed_at = IF(html_content.content_hash <=> new_row.content_hash,
                                        html_content.content_changed_at,
                                        new_row.content_changed_at),
                content = new_row.content,
                content_hash = new_row.content_hash,
                timestamp = new_row.timestamp,
                raw_html = new_row.raw_html
        """
        try:
            now = datetime.now(timezone.utc)
            execute_query(query, (url_id, text_content, text_hash, now, researcher_id, now, raw_html))
            logging.info(f"Text content saved for URL ID: {url_id} (Researcher ID: {researcher_id})")
        except Exception as e:
            logging.error("Error saving text content for URL ID %s: %s", url_id, type(e).__name__)

    @staticmethod
    def has_text_changed(url_id: int, new_text_hash: str) -> bool:
        """
        Compare the hash of the new text content to the stored hash to check for changes.
        """
        query = """
            SELECT content_hash
            FROM html_content
            WHERE url_id = %s
        """
        result = fetch_one(query, (url_id,))

        if result:
            return result['content_hash'] != new_text_hash
        return True  # No previous record — treat as changed

    @staticmethod
    def _was_fetched_recently(url_id: int) -> bool:
        """Return True if this URL was fetched within the last half scrape interval.

        Passes start SCRAPE_INTERVAL_HOURS apart and visit URLs in about the
        same order, so a URL is normally about one interval old when the next
        pass reaches it, give or take how much earlier or later in the pass it
        comes. A window of a whole interval skipped every URL the next pass
        reached sooner than the previous one had (most of them: a pass that
        skips runs fast), so pages were fetched every other pass. Half an
        interval still stops back-to-back passes (a manual /api/scrape right
        after a scheduled one) from fetching everything twice.
        """
        hours = int(os.environ.get('SCRAPE_INTERVAL_HOURS', '24'))
        ts = HTMLFetcher.get_fetch_timestamp(url_id)
        if not ts:
            return False
        age = datetime.now(timezone.utc) - ts
        return age.total_seconds() < hours * 3600 * RECENT_FETCH_SHARE_OF_INTERVAL

    @staticmethod
    def fetch_and_save_if_changed(url_id: int, url: str, researcher_id: int) -> bool:
        """
        Fetch HTML content from the given URL and save its text content if it has changed.
        Skips fetching if the URL was fetched within the last half scrape interval.
        Returns True if content changed, False otherwise.
        """
        if HTMLFetcher._was_fetched_recently(url_id):
            logging.info(f"Skipping URL ID {url_id} (fetched recently): {url}")
            return False

        is_safe, resolved_ip = HTMLFetcher.validate_url_with_pin(url)
        if not is_safe:
            logging.warning(f"URL failed SSRF validation, skipping: {url}")
            record_url_fetch_failure(url_id, "ssrf_blocked")
            return False

        if not HTMLFetcher.is_allowed_by_robots(url):
            record_url_fetch_failure(url_id, "robots_blocked")
            return False

        logging.info(f"Fetching URL ID {url_id}: {url}")
        try:
            raw_html = HTMLFetcher.fetch_html(url, resolved_ip=resolved_ip)
        except ResponseTooLarge:
            record_url_fetch_failure(url_id, "response_too_large")
            return False
        except LoginRequired:
            record_url_fetch_failure(url_id, "login_required")
            return False
        if not raw_html:
            logging.warning(f"Failed to fetch HTML content for URL ID: {url_id}, URL: {url}")
            record_url_fetch_failure(url_id, "fetch_failed")
            return False

        record_url_fetch_success(url_id)

        # Parse HTML once, reuse for both comparison and storage
        # The full text is stored and hashed: a change after the first
        # CONTENT_MAX_CHARS characters must still queue the page; extraction splits
        # long pages into chunks rather than truncating them.
        text_content = HTMLFetcher.normalize_text(HTMLFetcher.extract_text_content(raw_html))
        text_hash = HTMLFetcher.hash_text_content(text_content)

        if HTMLFetcher.has_text_changed(url_id, text_hash):
            HTMLFetcher.save_text(url_id, text_content, text_hash, researcher_id, raw_html=raw_html)
            logging.info(f"New version of text content saved for URL ID: {url_id}, URL: {url}")
            return True

        HTMLFetcher._touch_unchanged(url_id, raw_html, text_content)

        logging.info(f"No text changes detected for URL ID: {url_id}, URL: {url}")
        return False

    @staticmethod
    def _touch_unchanged(url_id: int, raw_html: str | None, text_content: str) -> None:
        """Update the cooldown timestamp and backfill missing bodies when the hash is unchanged.

        Rows restored from a metadata-only dump carry content_hash but NULL
        content; the matching hash means the save path never runs, so without
        this backfill the body stays missing forever and extraction loops on
        no_content (4,536 prod rows were stuck this way on 2026-06-11).
        """
        execute_query(
            """UPDATE html_content
               SET timestamp = %s,
                   raw_html = COALESCE(raw_html, %s),
                   content = IF(content IS NULL OR content = '', %s, content)
               WHERE url_id = %s""",
            (datetime.now(timezone.utc), raw_html, text_content, url_id),
        )

    @staticmethod
    def extract_description(text_content: str, url: str, scrape_log_id=None) -> str | None:
        """Extract a clean researcher bio (up to 200 words) from page text.

        Returns None when nothing usable came back; see
        `backend.pipeline.description` for the validation (issue #258).
        """
        from backend.pipeline.description import extract_description

        return extract_description(
            text_content[:CONTENT_MAX_CHARS], url, scrape_log_id=scrape_log_id,
        )

    @staticmethod
    def validate_draft_url(url: str, max_redirects: int = 5) -> str:
        """Validate a draft URL via HTTP HEAD with SSRF protection.

        Follows up to max_redirects hops manually to prevent SSRF via redirect chains.
        Returns 'valid', 'invalid', or 'timeout'.
        """
        if not HTMLFetcher.validate_url(url):
            return 'invalid'

        try:
            # Disable auto-redirects to prevent SSRF via redirect to internal IPs
            response = HTMLFetcher._get_session().head(url, timeout=10, allow_redirects=False)
            # Check the destination before treating a redirect as a valid draft.
            if response.status_code in (301, 302, 303, 307, 308):
                if max_redirects <= 0:
                    logging.warning(f"Redirect limit reached for URL: {url}")
                    return 'invalid'
                redirect_url = urljoin(url, response.headers.get('Location', ''))
                if redirect_url and HTMLFetcher.validate_url(redirect_url):
                    return HTMLFetcher.validate_draft_url(redirect_url, max_redirects=max_redirects - 1)
                return 'invalid'
            if response.status_code < 400:
                return 'valid'
            return 'invalid'
        except requests.exceptions.Timeout:
            return 'timeout'
        except requests.exceptions.RequestException:
            return 'invalid'

    @staticmethod
    def get_fetch_timestamp(url_id: int) -> datetime | None:
        """Return the timestamp of the last HTML fetch for a URL ID."""
        result = fetch_one(
            "SELECT timestamp FROM html_content WHERE url_id = %s", (url_id,)
        )
        if not result or not result['timestamp']:
            return None
        ts = result['timestamp']
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return ts

    @staticmethod
    def get_previous_text(url_id: int, extracted_hash: str | None = None) -> str | None:
        """Normalized text of the version the last extraction read.

        That is the snapshot whose hash is extracted_hash. A page that changed
        twice while it waited in the queue is then compared with what was
        extracted, not with the version fetched in between, whose additions
        would otherwise never be read. Without a match (no extracted_hash, or
        an older row lost), the most recent snapshot. Returns None if no
        snapshot exists (first extraction).
        """
        row = fetch_one(
            "SELECT raw_html_compressed, text_compressed FROM html_snapshots "
            "WHERE url_id = %s ORDER BY (text_content_hash <=> %s) DESC, snapshot_at DESC, id DESC LIMIT 1",
            (url_id, extracted_hash),
        )
        if not row:
            return None
        try:
            return HTMLFetcher.snapshot_text(row.get("text_compressed"), row.get("raw_html_compressed"))
        except Exception as e:
            logging.warning("Failed to reconstruct previous text for url_id %s: %s", url_id, e)
            return None

    @staticmethod
    def get_latest_text(url_id: int) -> str | None:
        """Retrieve the latest text content for a given URL ID."""
        query = """
            SELECT content
            FROM html_content
            WHERE url_id = %s
        """
        result = fetch_one(query, (url_id,))
        return result['content'] if result else None

    @staticmethod
    def get_raw_html(url_id: int) -> str | None:
        """Fetch raw_html for a URL. Used as fallback when content is NULL."""
        row = fetch_one(
            "SELECT raw_html FROM html_content WHERE url_id = %s", (url_id,),
        )
        return row['raw_html'] if row and row['raw_html'] else None

    @staticmethod
    def get_extraction_payload(url_id: int) -> dict | None:
        """Read raw HTML and its queue hash atomically, including legacy text."""
        return fetch_one(
            "SELECT content, raw_html, content_hash, timestamp, extracted_at, extracted_hash,"
            " extracted_untruncated, extraction_failures, extraction_failed_hash, content_changed_at"
            " FROM html_content WHERE url_id = %s",
            (url_id,),
        )

    @staticmethod
    def needs_extraction(url_id: int) -> bool:
        """
        Return True if LLM extraction is needed for this URL.
        Extraction is needed when content_hash differs from extracted_hash
        (content changed since last extraction, or never extracted).
        Returns False if no HTML has been downloaded yet.
        """
        result = fetch_one(
            "SELECT content_hash, extracted_hash FROM html_content WHERE url_id = %s",
            (url_id,),
        )
        if not result:
            return False
        return result['content_hash'] != result['extracted_hash']

    @staticmethod
    def is_first_extraction(url_id: int) -> bool:
        """Return True if this URL has never been extracted before.

        Uses extracted_at IS NULL as the signal — mark_extracted() has
        never been called for this URL.
        """
        result = fetch_one(
            "SELECT extracted_at FROM html_content WHERE url_id = %s",
            (url_id,),
        )
        return result is not None and result['extracted_at'] is None

    @staticmethod
    def mark_extracted(url_id: int, extracted_hash: str | None = None) -> None:
        """Record that extraction has run.

        Pass the content_hash that was read at extraction *start* so a fetch
        landing mid-extraction is not silently marked as extracted (the URL
        stays in the needs-extraction queue). When extracted_hash is None,
        falls back to copying the current content_hash (legacy callers where
        fetch and extraction cannot overlap).
        """
        now = datetime.now(timezone.utc)
        # A successful extraction also clears the persisted failure state
        # (record_extraction_failure).
        # extracted_untruncated: this extraction saw the whole page (chunked),
        # unlike those before chunking, which saw CONTENT_MAX_CHARS at most.
        reset = ("extraction_failures = 0, extraction_failed_hash = NULL, "
                 "extraction_retry_at = NULL, extracted_untruncated = TRUE")
        if extracted_hash is None:
            execute_query(
                f"UPDATE html_content SET extracted_at = %s, extracted_hash = content_hash, {reset} WHERE url_id = %s",
                (now, url_id),
            )
        else:
            execute_query(
                f"UPDATE html_content SET extracted_at = %s, extracted_hash = %s, {reset} WHERE url_id = %s",
                (now, extracted_hash, url_id),
            )
