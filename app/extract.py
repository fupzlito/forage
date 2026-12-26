"""Hybrid extraction: static HTTP first, browser fallback.

Top-level flow of ``extract_url`` (config-driven):

  1. Normalize the Reddit URL and resolve any domain override.
  2. Document path (PDF/DOCX/XLSX/PPTX/RTF) if not force-rendered.
  3. Reddit fast path: Tier 1 (official ``.json`` via curl_cffi
     impersonation) -> Tier 1b (old.reddit.com) -> Tier 1.5 (Arctic Shift)
     -> Tier 3 (browser fallback).
  4. Static fetch with markdown negotiation.
  5. Hybrid browser fallback when the static result is not enough:
     SPA markers, content density, empty ``<main>``, or text below the
     configured minimum.
  6. Challenge detection -> solver retry.
  7. Convert the result with ``_to_output``.
"""

from __future__ import annotations

import asyncio
import fnmatch
import logging
import re
import time
import ipaddress
import socket
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple, Union
from urllib.parse import urlparse

import httpx
import trafilatura
from markdownify import markdownify as _markdownify

from .browser import BrowserPool
from .config import ForageConfig
from .documents import extract_document_bytes, looks_like_document
from .solver import try_flaresolverr
from .reddit import (
    arctic_shift_to_reddit_json,
    clean_reddit_markdown,
    extract_post_id_from_url,
    make_reddit_status_result,
    normalize_reddit_url,
    parse_reddit_json,
    strip_reddit_ads_from_html,
)

logger = logging.getLogger(__name__)


def clamp_output(
    res: Dict[str, Any],
    max_chars: Optional[int] = None,
    max_links: Optional[int] = None,
) -> Dict[str, Any]:
    """Apply per-request ``max_chars`` truncation and ``max_links`` slicing.

    Pure operator: never mutates the input, and returns the original dict
    untouched when no clamp applies (safe to call on cached results).
    Limits apply independently: ``max_chars`` truncates ``content`` (and
    ``raw_content``), ``max_links`` slices ``res["links"]`` (0 omits the
    key). ``None`` means no limit for that dimension.
    """
    truncated: Optional[Dict[str, Any]] = None
    if max_chars and "content" in res:
        full_len = len(res["content"])
        if full_len > max_chars:
            if truncated is None:
                truncated = dict(res)
            truncated["content"] = (
                res["content"][:max_chars]
                + f"\n\n[TRUNCATED at {max_chars:,} of {full_len:,} chars]"
            )
            if "raw_content" in res:
                truncated["raw_content"] = res["raw_content"][:max_chars]
    if max_links is not None and "links" in res:
        links = res["links"]
        if max_links == 0 or len(links) > max_links:
            if truncated is None:
                truncated = dict(res)
            if max_links == 0:
                truncated.pop("links", None)
            else:
                truncated["links"] = links[:max_links]
    return truncated if truncated is not None else res


def _raw_content_redundant(raw: str, content: str) -> bool:
    """True when raw_content merely mirrors content (the token-doubling case).

    raw_content earns its tokens only when it carries different bytes (raw
    HTML via raw_content_markdown: false). Identical or near-identical
    mirrors -- length within 5% AND agreeing over the first 95% of the
    shorter string -- are collapsed so the same text is not billed twice.
    """
    if not raw or not content:
        return True
    if raw == content or raw.rstrip() == content.rstrip():
        return True
    if min(len(raw), len(content)) < 0.95 * max(len(raw), len(content)):
        return False
    cut = int(min(len(raw), len(content)) * 0.95)
    if cut == 0:
        return raw.rstrip() == content.rstrip()
    return raw[:cut] == content[:cut]


def _collapse_raw_content(res: Dict[str, Any]) -> Dict[str, Any]:
    """Drop result["raw_content"] when it mirrors result["content"].

    Mutates and returns res. raw_content survives only when it differs
    materially (raw HTML, or genuinely different markdown)."""
    raw = res.get("raw_content")
    if raw is None:
        return res
    content = res.get("content")
    if not isinstance(raw, str) or not content or _raw_content_redundant(raw, content):
        res.pop("raw_content", None)
    return res


# One short retry for transient server-side errors (rate limit / 5xx blips).
# Static-only: the hybrid flow already falls back to the browser on 403/429,
# so retrying here targets brief 429/5xx spikes, not persistent blocks.
RETRY_STATUS = {429, 500, 502, 503, 504}


async def _attempt_flaresolverr(
    config: ForageConfig,
    url: str,
    timeout: Optional[int],
    attempted: bool,
) -> Optional[str]:
    """Call the remote solver once, when configured. Returns None when
    Flaresolverr is disabled or this URL already had its one attempt."""
    if attempted or not (config.browser.flaresolverr_url or "").strip():
        return None
    return await try_flaresolverr(config, url, timeout)
RETRY_DELAY = 0.5
RETRY_ATTEMPTS = 2  # total attempts: 1 initial + 1 retry
async def _is_ssrf_safe(url: str) -> bool:
    """Reject URLs whose hostname resolves to a private, loopback, link-local,
    or reserved IP address (SSRF guard)."""
    host = (urlparse(url).hostname or "").lower()
    if not host:
        return False
    try:
        ip = ipaddress.ip_address(host)
        return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_unspecified)
    except ValueError:
        pass
    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, host, None)
        for addr in infos:
            ip = ipaddress.ip_address(addr[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_unspecified:
                return False
        return True
    except socket.gaierror:
        return False

SPA_MARKERS = [
    'id="root"',
    'id="app"',
    'id="__next"',
    'id="app-root"',
    'id="nuxt"',
    'id="svelte"',
    "data-reactroot",
    "ng-app=",          # attribute form only; bare "ng-app" matches "shopping-app" in prose
    "ng-version",       # Angular runtime
    "__NEXT_DATA__",
    "__NUXT__",
    "__INITIAL_STATE__",
    "__APOLLO_STATE__",
    "data-svelte",      # Svelte compiler marker
    'id="__gatsby"',    # Gatsby
    "ytInitialData",  # YouTube (present in the static HTML shell)
    "ytcfg",          # YouTube config blob
]

# A page whose <main> exists but is (nearly) empty in the static HTML is
# almost certainly rendered by JS: the container is a placeholder and the
# real content only mounts client-side. Only fires when <main> is present,
# so pages that never use <main> are untouched.
EMPTY_MAIN_CHARS = 100


def looks_like_spa(html: str) -> bool:
    low = html.lower()
    return any(marker in low for marker in SPA_MARKERS)


def _main_text_chars(html: str) -> Optional[int]:
    """Return the visible text length inside <main>...</main>, or None when
    the page has no <main> element."""
    match = re.search(r"<main[^>]*>(.*?)</main>", html, flags=re.S | re.I)
    if not match:
        return None
    inner = match.group(1)
    inner = re.sub(r"<script[^>]*>.*?</script>", " ", inner, flags=re.S | re.I)
    inner = re.sub(r"<style[^>]*>.*?</style>", " ", inner, flags=re.S | re.I)
    inner = re.sub(r"<[^>]+>", " ", inner)
    return len(re.sub(r"\s+", " ", inner).strip())


def needs_browser_render(
    html: str,
    text: str,
    min_content_chars: int,
) -> Tuple[bool, str]:
    """Decide whether a statically-fetched page needs browser rendering.

    Multiple independent checks; if ANY of them fires, the page goes to the
    browser:
      1. Framework markers in the static HTML (React/Next/Vue/Angular/Svelte/
         Gatsby/YouTube shells).
      2. Content density: a large HTML document (>= 50 KB) whose extracted
         text is tiny relative to its size (<= max(500, 1% of HTML)). Static
         pages have a much higher text/HTML ratio; a big shell with almost no
         text means the content is mounted by JS.
      3. Empty <main> container: <main> exists in the static HTML but holds
         virtually no text (<= 100 chars), so it is a placeholder awaiting
         client-side rendering.
      4. Extracted text below the configured absolute minimum.

    Returns (needs_render, reason) where reason describes which check fired.
    """
    if looks_like_spa(html):
        return True, "SPA markers in static HTML"
    html_len = len(html)
    if html_len >= 50_000 and len(text) <= max(500, html_len // 100):
        return True, (
            f"content density too low ({len(text)} chars of text "
            f"in {html_len} chars of HTML)"
        )
    main_chars = _main_text_chars(html)
    if main_chars is not None and main_chars <= EMPTY_MAIN_CHARS:
        return True, f"<main> container empty in static HTML ({main_chars} chars)"
    if len(text) < min_content_chars:
        return True, f"low content ({len(text)} chars < min {min_content_chars})"
    return False, ""


def _domain(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def _host_and_path(url: str) -> Tuple[str, str]:
    """Return (www-normalized host, path) for a URL."""
    host = _domain(url)
    if host.startswith("www."):
        host = host[4:]
    path = urlparse(url).path or "/"
    return host, path


def _host_suffixes(host: str) -> Tuple[str, ...]:
    """All suffix labels of a host, e.g. a.b.example.com ->
    (a.b.example.com, b.example.com, example.com, com)."""
    parts = host.split(".")
    return tuple(".".join(parts[i:]) for i in range(len(parts)))


def _pattern_matches(url: str, pattern: str) -> bool:
    """Match a URL against a domain override pattern.

    Pattern syntax (www-insensitive, case-insensitive):
      - ``x.com``            -> host or any subdomain (endswith match)
      - ``.x.com``           -> same, leading dot is explicit convention
      - ``amazon.*``         -> wildcard on a host label (fnmatch); matches
                                the host itself and any subdomain suffix
      - ``reddit.com/r/``    -> exact host + path prefix (path matching)
    A pattern with a path requires an exact host match, so
    ``reddit.com/r/`` does NOT match ``old.reddit.com/r/``.
    """
    pattern = (pattern or "").lower().strip()
    if not pattern:
        return False
    if pattern.startswith("www."):
        pattern = pattern[4:]
    # Leading dot is an explicit "base domain + subdomains" convention.
    if pattern.startswith("."):
        pattern = pattern[1:]
    if "/" in pattern:
        host_pat, _, path_pat = pattern.partition("/")
        path_pat = "/" + path_pat
        host, path = _host_and_path(url)
        if host != host_pat:
            return False
        return path.startswith(path_pat.rstrip("/"))
    host, _ = _host_and_path(url)
    return any(fnmatch.fnmatch(s, pattern) for s in _host_suffixes(host))


def _find_override(url: str, overrides: Tuple[Any, ...]) -> Optional[Any]:
    """Return the most specific domain override matching a URL, or None.

    Specificity: pattern length (a ``reddit.com/r/`` pattern beats
    ``reddit.com``), then declaration order. Patterns are matched on the
    original URL BEFORE any rewrite is applied."""
    best = None
    best_len = -1
    for override in overrides:
        if not _pattern_matches(url, override.pattern):
            continue
        if len(override.pattern) > best_len:
            best = override
            best_len = len(override.pattern)
    return best


def rewrite_url(url: str, override: Optional[Any]) -> str:
    """Apply a domain override's url_rewrite to a URL.

    The override pattern is the match (host[/path-prefix], www-insensitive)
    and ``override.url_rewrite`` is the replacement. Scheme, the remaining
    path, query and fragment are preserved.

    Example: pattern="reddit.com/r/", url_rewrite="old.reddit.com/r/" turns
    https://www.reddit.com/r/selfhosted/comments/xyz into
    https://old.reddit.com/r/selfhosted/comments/xyz.
    """
    if override is None or not override.url_rewrite:
        return url
    match = (override.pattern or "").lower()
    if match.startswith("www."):
        match = match[4:]
    if match.startswith("."):
        match = match[1:]
    m_host, _, m_path = match.partition("/")
    m_path = "/" + m_path if m_path else ""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    path = parsed.path or "/"
    if host != m_host or not path.startswith(m_path):
        return url
    replace = (override.url_rewrite or "").lower()
    if replace.startswith("www."):
        replace = replace[4:]
    r_host, _, r_path = replace.partition("/")
    r_path = "/" + r_path if r_path else ""
    rest = path[len(m_path):]
    if r_path:
        new_path = r_path.rstrip("/") + "/" + rest.lstrip("/") if rest else r_path.rstrip("/") + "/"
    else:
        new_path = "/" + rest.lstrip("/") if rest else "/"
    new_url = f"{parsed.scheme}://{r_host}{new_path}"
    if parsed.query:
        new_url += "?" + parsed.query
    if parsed.fragment:
        new_url += "#" + parsed.fragment
    return new_url


CHALLENGE_TITLES = [
    "attention required",
    "just a moment",
    "checking your browser",
    "verifying your browser",
    "verify you are human",
    "security check",
    "robot or human",
    "access denied",
    "ddos-guard",
    "sucuri",
    "website is using a security service",
    # Reddit's logged-out gate (since May 2026): HTTP 200 + this title instead
    # of the requested page. Without it a challenge page is treated as content.
    "prove your humanity",
]
# NOTE: "challenge-platform" is deliberately NOT a marker. Cloudflare injects
# /cdn-cgi/challenge-platform/scripts/jsd/main.js into EVERY page it serves
# (JS detections), even with no active challenge - the substring would false
# positive on any Cloudflare-backed site.
CHALLENGE_MARKERS = [
    "cf-challenge",
    "cf-browser-verification",
    "cf-error-details",
    "protected by anubis",
    "anubis uses a proof-of-work",
    # Reddit's logged-out network-security block (since May 2026). Two page
    # variants: the static 403 ("whoa there, pardner" / network policy) and
    # the JS-rendered browser block ("blocked by network security"). Without
    # these the block page is returned as if it were content.
    "whoa there, pardner",
    "blocked by network security",
]


def looks_like_challenge(html: str, title: str) -> bool:
    """Detect anti-bot challenge pages (Cloudflare, DDoS-Guard, etc.).

    Title match is the primary signal; marker match is secondary. The
    generic word "captcha" is deliberately NOT a marker; MediaWiki and
    other sites embed it in edit/config scripts (false positive).
    """
    low_title = title.lower()
    if any(marker in low_title for marker in CHALLENGE_TITLES):
        return True
    low_html = html.lower()
    return any(marker in low_html for marker in CHALLENGE_MARKERS)


def _extract_title(html: str) -> str:
    match = re.search(r"<title[^>]*>(.*?)</title>", html, flags=re.S | re.I)
    if match:
        return re.sub(r"\s+", " ", match.group(1)).strip()
    return ""


def _title_from_url(url: str) -> str:
    """Derive a human-readable title fallback from a URL path."""
    parsed = urlparse(url)
    slug = parsed.path.rstrip("/").split("/")[-1]
    if slug:
        slug = re.sub(r"[-_]+", " ", slug).strip().capitalize()
        return slug
    return parsed.netloc or url


def _markdown_title(markdown: str, url: str) -> str:
    """Derive a title from markdown: the first ``#`` heading, else the URL
    path slug, else the host. Used for native ``text/markdown`` responses
    (which have no HTML <title> to scrape)."""
    for line in markdown.splitlines():
        m = re.match(r"^\s*#\s+(.+)$", line)
        if m:
            return re.sub(r"\s+", " ", m.group(1)).strip()
    slug = urlparse(url).path.rstrip("/").split("/")[-1]
    if slug:
        # Title-case each word (not .capitalize(), which lowercases the rest).
        return re.sub(r"[-_]+", " ", slug).strip().title()
    host = urlparse(url).netloc
    if host:
        # Strip a leading "www." (case-insensitive) then title-case the rest.
        host = re.sub(r"^\*?www\.", "", host, flags=re.I).strip()
        return host.capitalize()
    return url


async def _check_robots(client: httpx.AsyncClient, config: ForageConfig, url: str) -> Optional[str]:
    """Return an error string when robots.txt disallows the URL, else None."""
    if not config.extract.respect_robots:
        return None
    parsed = urlparse(url)
    robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
    try:
        resp = await client.get(robots_url, timeout=5)
        if resp.status_code != 200:
            return None
        path = parsed.path or "/"
        disallowed = False
        user_agent = "*"
        for raw in resp.text.splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if ":" not in line:
                continue
            key, _, value = line.partition(":")
            key, value = key.strip().lower(), value.strip()
            if key == "user-agent":
                user_agent = value
            elif key == "disallow" and user_agent == "*":
                if value == "":
                    disallowed = False
                elif value == "/" or path.startswith(value):
                    disallowed = True
        if disallowed:
            return f"Blocked by robots.txt ({robots_url})"
    except httpx.RequestError:
        pass
    return None


async def _extract_document(
    config: ForageConfig,
    url: str,
    timeout: int,
) -> Optional[Dict[str, Any]]:
    """Download and extract a document (pdf/docx/xlsx/pptx/rtf).

    Returns the Hermes envelope entry when the URL yields a parseable
    document; None when it is not a document or parsing fails, so the
    caller falls through to the normal hybrid flow."""
    headers = {
        "User-Agent": config.extract.user_agent,
        "Accept": "*/*",
    }
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
            async with client.stream("GET", url, headers=headers) as resp:
                if resp.status_code != 200:
                    logger.info("%s -> HTTP %d, falling back to hybrid", url, resp.status_code)
                    return None
                content_type = resp.headers.get("content-type", "")
                if not looks_like_document(url, content_type):
                    return None
                # Check Content-Length before reading the body.
                cl = resp.headers.get("content-length")
                try:
                    cl_val = int(cl)
                except (ValueError, TypeError):
                    cl_val = None
                if cl_val and cl_val > config.extract.max_document_bytes:
                    logger.info("%s -> document too large (%s bytes > %d), skipping", url, cl, config.extract.max_document_bytes)
                    return None
                data = await resp.aread()
    except httpx.RequestError as exc:
        logger.warning("Document download failed for %s: %s", url, exc)
        return None
    if len(data) > config.extract.max_document_bytes:
        logger.info("%s -> document too large (%d bytes > %d), skipping", url, len(data), config.extract.max_document_bytes)
        return None
    try:
        text, title, method_label = extract_document_bytes(
            data,
            url,
            content_type=content_type,
            max_chars=config.extract.max_content_chars,
        )
    except ValueError as exc:
        logger.info("%s -> document parse failed (%s), falling back to hybrid", url, exc)
        return None
    if config.extract.raw_content_markdown:
        raw_content = text
    else:
        raw_content = ""
    return _collapse_raw_content({
        "url": url,
        "title": title,
        "content": text,
        "raw_content": raw_content,
        "method": method_label,
    })


async def fetch_static(
    config: ForageConfig,
    url: str,
    extra_headers: Optional[Dict[str, str]] = None,
    cookies: Optional[Dict[str, str]] = None,
) -> Tuple[Optional[str], int, str, str]:
    """Fetch URL with plain HTTP. Returns (html, status, final_url, content_type).

    When ``config.extract.prefer_markdown`` is true, the request negotiates
    ``Accept: text/markdown`` first. A server that implements markdown
    negotiation (e.g. via .htaccess / Vary: Accept) answers with
    ``text/markdown``; the caller then uses the body directly as markdown
    without running trafilatura. Servers without negotiation ignore the
    Accept and return ``text/html``, so the normal hybrid flow continues."""
    accept = (
        "text/markdown,text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
        if config.extract.prefer_markdown
        else "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
    )
    headers = {
        "User-Agent": config.extract.user_agent,
        "Accept": accept,
    }
    if extra_headers:
        headers.update(extra_headers)

    client_kwargs: Dict[str, Any] = {
        "follow_redirects": True,
        "timeout": config.extract.timeout,
    }
    if cookies:
        client_kwargs["cookies"] = cookies

    async with httpx.AsyncClient(**client_kwargs) as client:
        robots_error = await _check_robots(client, config, url)
        if robots_error:
            return None, 0, url, ""  # caller treats 0 as blocked-by-robots
        for attempt in range(RETRY_ATTEMPTS):
            try:
                async with client.stream("GET", url, headers=headers) as resp:
                    if resp.status_code in RETRY_STATUS:
                        if attempt < RETRY_ATTEMPTS - 1:
                            logger.info(
                                "%s -> HTTP %d (transient), retrying in %.1fs",
                                url, resp.status_code, RETRY_DELAY,
                            )
                            await asyncio.sleep(RETRY_DELAY)
                            continue
                        logger.info("%s -> HTTP %d (persistent), giving up", url, resp.status_code)
                        return None, resp.status_code, str(resp.url), ""
                    content_type = resp.headers.get("content-type", "").split(";")[0].strip().lower()
                    # Reject oversized responses before reading the body into memory.
                    cl = resp.headers.get("content-length")
                    try:
                        cl_val = int(cl)
                    except (ValueError, TypeError):
                        cl_val = None
                    if cl_val and cl_val > config.extract.max_response_bytes:
                        logger.info("%s -> response too large (%s bytes), skipping", url, cl)
                        return None, resp.status_code, str(resp.url), content_type
                    text = (await resp.aread()).decode("utf-8", errors="replace")
                    return text, resp.status_code, str(resp.url), content_type
            except httpx.RequestError as exc:
                if attempt < RETRY_ATTEMPTS - 1:
                    logger.info("%s -> request error, retrying in %.1fs: %s", url, RETRY_DELAY, exc)
                    await asyncio.sleep(RETRY_DELAY)
                    continue
                logger.warning("Static fetch failed for %s: %s", url, exc)
                return None, 0, url, ""
        return None, 0, url, ""


def _plain_text(html: str) -> str:
    html = re.sub(r"<script[^>]*>.*?</script>", " ", html, flags=re.S | re.I)
    html = re.sub(r"<style[^>]*>.*?</style>", " ", html, flags=re.S | re.I)
    html = re.sub(r"<[^>]+>", " ", html)
    return re.sub(r"\s+", " ", html).strip()


def _extract_text(html: str, only_main_content: bool, max_chars: int) -> str:
    if only_main_content:
        text = trafilatura.extract(
            html,
            output_format="markdown",  # structured markdown (headings, bold, lists)
            include_comments=False,
            include_tables=True,
            favor_precision=False,
        )
        text = text or ""
    else:
        text = _plain_text(html)
    return text[:max_chars]

def _to_output(
    html: str,
    fmt: str,
    readability: bool,
    main: bool,
    max_chars: int,
    raw_md: bool,
) -> tuple[str, str]:
    """Convert the final HTML to the requested output pair (content, raw_content).

    - fmt == "html": raw HTML in both (raw truncated at max_chars).
    - readability engine: the article HTML (already main-content filtered by
      Readability.js in the browser) is converted to markdown with markdownify.
    - default engine: trafilatura markdown (only_main_content) or plain text
      (full_text override)."""
    if fmt == "html":
        return html, html[:max_chars]
    if readability:
        content = _markdownify(html, heading_style="ATX")
        return content, (content if raw_md else html[:max_chars])
    content = _extract_text(html, main, max_chars)
    return content, (content if raw_md else html[:max_chars])


def _scroll_steps_for(config: ForageConfig, scroll: bool) -> int:
    """Effective scroll rounds for a render call.

    The domain override ``scroll: true`` forces at least one round even when
    the global ``browser.scroll_steps`` is 0 (the default), so lazy content
    (Reddit/YouTube comments) gets a chance to mount."""
    if not scroll:
        return 0
    return max(config.browser.scroll_steps, 1)



_reddit_req_lock = asyncio.Lock()
_reddit_last_req_time = 0.0
_reddit_json_cooldown_until = 0.0


async def _throttle_reddit_request(min_interval: float = 0.75) -> None:
    """Stagger concurrent Reddit HTTP requests to prevent burst rate-limiting."""
    global _reddit_last_req_time
    async with _reddit_req_lock:
        now = time.monotonic()
        elapsed = now - _reddit_last_req_time
        if elapsed < min_interval:
            await asyncio.sleep(min_interval - elapsed)
        _reddit_last_req_time = time.monotonic()


def _is_reddit_json_on_cooldown() -> bool:
    """Check if Reddit .json API is currently in a rate-limit cooldown window."""
    return time.monotonic() < _reddit_json_cooldown_until


def _set_reddit_json_cooldown(cooldown_seconds: float = 30.0) -> None:
    """Trigger a cooldown window after receiving a 403 or 429 from Reddit .json."""
    global _reddit_json_cooldown_until
    _reddit_json_cooldown_until = max(_reddit_json_cooldown_until, time.monotonic() + cooldown_seconds)
    logger.info("Reddit .json API rate-limited (403/429); entering %.1fs cooldown", cooldown_seconds)


_ARCTIC_SHIFT_BASE = "https://arctic-shift.photon-reddit.com"


async def _try_arctic_shift_extract(
    config: ForageConfig,
    url: str,
    timeout: int,
) -> Optional[Dict[str, Any]]:
    """Tier 1.5: Arctic Shift archive API for thread comments.

    Runs only for /comments/ threads when Tier 1 (.json) is unavailable
    (rate-limited, challenge-blocked, or no cookies). Arctic Shift keeps a
    near-real-time archive of Reddit posts and comment trees with no auth
    and no rate limits that block logged-out access.

    Returns a result dict with method "reddit+arctic" or None to fall
    through to the next tier (old.reddit / browser)."""
    if not config.extract.reddit_arctic_shift:
        return None

    post_id = extract_post_id_from_url(url)
    if not post_id:
        return None

    try:
        async with httpx.AsyncClient(timeout=min(timeout, 15)) as client:
            # 1. Fetch the post metadata.
            post_resp = await client.get(
                f"{_ARCTIC_SHIFT_BASE}/api/posts/ids",
                params={"ids": post_id},
            )
            if post_resp.status_code != 200:
                logger.debug("Arctic Shift post lookup failed (HTTP %d) for %s", post_resp.status_code, url)
                return None
            post_data = post_resp.json().get("data", [])
            if not post_data:
                logger.debug("Arctic Shift has no post %s for %s", post_id, url)
                return None
            post = post_data[0]

            # 2. Fetch the full comment tree.
            tree_resp = await client.get(
                f"{_ARCTIC_SHIFT_BASE}/api/comments/tree",
                params={"link_id": f"t3_{post_id}", "limit": 9999},
            )
            if tree_resp.status_code != 200:
                logger.debug("Arctic Shift tree fetch failed (HTTP %d) for %s", tree_resp.status_code, url)
                return None
            tree = tree_resp.json().get("data", [])

            # 3. Adapt to the Reddit .json shape and parse.
            raw_json = arctic_shift_to_reddit_json(post, tree)
            markdown_content, title = parse_reddit_json(raw_json)
            if not markdown_content:
                return None

            logger.info("Arctic Shift served thread %s (%d comments)", post_id, len(tree))
            return {
                "title": title,
                "content": markdown_content,
                "method": "reddit+arctic",
            }
    except Exception as exc:  # noqa: BLE001
        logger.debug("Arctic Shift tier failed for %s: %s", url, exc)
        return None


def _reddit_json_path(parsed) -> Optional[str]:
    """Decide the .json endpoint to attempt for a Reddit URL.

    Complete path-structure matching (not substring substitution), so
    `/r/new/`, `/r/hot/`, usernames and thread slugs are unambiguous:

    - ``/r/<sub>``            -> ``/r/<sub>.json`` (default listing)
    - ``/r/<sub>/hot``        -> ``/r/<sub>.json`` (default listing is closer
      than /top; hot itself was measured dead)
    - ``/r/<sub>/new``        -> ``/r/<sub>/new.json``
    - ``/r/<sub>/rising``     -> ``/r/<sub>/rising.json``
    - ``/r/<sub>/top``        -> ``/r/<sub>/top.json`` (preserve ?t=week etc.)
    - ``/r/<sub>/search``     -> ``None`` (skip JSON; use web_search site:reddit.com)
    - ``/search``             -> ``None``
    - ``/top`` (global)       -> ``/top.json`` (preserve sort; HTML fallback)
    - ``/r/<sub>/comments/<id>`` -> unchanged (raw_json params added by caller)
    - ``/user/<name>``, ``/u/<name>`` -> unchanged

    Returns the path + query string to request, or None to skip JSON.
    """
    raw = (parsed.path or "").rstrip("/")
    if raw.endswith(".json"):
        raw = raw[:-5]
    segs = [s for s in raw.split("/") if s]
    if not segs:
        return None
    # Thread permalinks: /r/<sub>/comments/<id> or /comments/<id> -- unchanged.
    if "comments" in segs:
        return raw + ".json"
    if segs[0] == "r" and len(segs) >= 2:
        sub = segs[1]
        rest = segs[2:]
        if not rest:
            return f"/r/{sub}.json"
        sort = rest[0].lower()
        if sort == "hot":
            return f"/r/{sub}.json"
        if sort in ("new", "rising", "top"):
            return f"/r/{sub}/{sort}.json"
        if sort == "search":
            return None
        # /r/<sub>/comments/... handled above; unknown suffix -> default listing.
        return f"/r/{sub}.json"
    if segs[0] == "search":
        return None
    if segs[0] == "top":
        return "/top.json"
    if segs[0] in ("user", "u"):
        return raw + ".json"
    return None


async def _try_reddit_extract(
    config: ForageConfig,
    url: str,
    timeout: int,
    extra_headers: Optional[Dict[str, str]] = None,
    cookies: Optional[Dict[str, str]] = None,
) -> Optional[Dict[str, Any]]:
    """Reddit fast path: Tier 1 (.json via curl_cffi impersonation, www) ->
    Tier 1b (.json via curl_cffi, old.reddit.com) -> None (caller: Tier 1.5
    Arctic Shift, then Tier 3 browser).

    Route semantics are decided by _reddit_json_path(): /hot maps to the
    default listing (closer than /top), /new and /rising keep their sort,
    /top preserves ?t=..., and search URLs are never attempted here -- use
    web_search site:reddit.com. The browser fallback receives the original
    intended destination because normalization only canonicalizes the host.
    """
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host not in ("reddit.com", "www.reddit.com", "old.reddit.com"):
        return None
    path = parsed.path or ""
    # Support subreddit listings (/r/...), comments threads, user pages (/user/)
    if not (
        path.startswith("/r/")
        or path.startswith("/user/")
        or path.startswith("/u/")
        or "/comments/" in path
    ):
        return None

    # --- Tier 1 / Tier 1b: Official Reddit .json via curl_cffi impersonation ---
    # TLS fingerprinting, not cookies: httpx + ForageBot UA returns 403 for
    # every .json route; the same cookies/IP with curl_cffi chrome131
    # impersonation returns 200 with the full comment tree. cookies=None
    # still 403s on /top, so Tier 1 requires cookies; with no cookies the
    # browser tier (Tier 3) is the better path anyway.
    json_base = _reddit_json_path(parsed)
    if json_base is not None and not _is_reddit_json_on_cooldown() and cookies:
        if "/comments/" in json_base:
            json_path = f"{json_base}?raw_json=1&limit=100&depth=20"
        elif parsed.query:
            json_path = f"{json_base}?{parsed.query}&raw_json=1"
        else:
            json_path = f"{json_base}?raw_json=1"

        # Prefer www; old.reddit serves the same payload and may sit behind
        # a different edge rule. Fall through to the other host only when
        # the first returns a block page / non-JSON.
        hosts = ["https://www.reddit.com", "https://old.reddit.com"]
        headers = {
            "Accept": "application/json",
            "Accept-Language": "en-US,en;q=0.9",
        }
        cookie_header = "; ".join(f"{k}={v}" for k, v in cookies.items())
        if extra_headers:
            headers.update(extra_headers)
        headers["Cookie"] = cookie_header

        impersonate = getattr(config.extract, "reddit_impersonate", "chrome131") or "chrome131"

        for host_base in hosts:
            try:
                await _throttle_reddit_request()
                # curl_cffi is sync: run in a thread so the event loop is not blocked.
                resp = await asyncio.wait_for(
                    asyncio.to_thread(
                        _reddit_json_request,
                        f"{host_base}{json_path}",
                        impersonate,
                        headers,
                        min(timeout, 8),
                    ),
                    timeout=min(timeout, 8) + 2.0,
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("Reddit Tier 1 (.json) failed for %s: %s", url, exc)
                continue

            status, payload = resp
            if status == 200 and isinstance(payload, str) and payload:
                # Text fallback (block page / HTML shell): not JSON.
                title = _extract_title(payload)
                if looks_like_challenge(payload, title):
                    logger.warning(
                        "Reddit Tier 1 (.json) blocked by challenge page (%s) for %s; "
                        "entering cooldown and falling back to the next tier",
                        title or "unknown", url,
                    )
                    _set_reddit_json_cooldown(30.0)
                    continue
                # 200 but not JSON: try the other host.
                continue
            if status == 200 and isinstance(payload, dict):
                err = payload.get("error")
                reason = str(payload.get("reason", "")).lower()
                if reason in ("private", "banned", "quarantined", "gold_only") or err in (403, "403"):
                    sub_name = (
                        f"r/{path.split('/')[2]}"
                        if path.startswith("/r/") and len(path.split("/")) > 2
                        else "Reddit Community"
                    )
                    return make_reddit_status_result(
                        sub_name, reason if reason in ("private", "banned") else "restricted",
                        details=str(payload.get("message", "")), method="reddit+forbidden",
                    )
                if err in (404, "404", "Not Found") or reason == "not_found":
                    sub_name = (
                        f"r/{path.split('/')[2]}"
                        if path.startswith("/r/") and len(path.split("/")) > 2
                        else "Reddit Community"
                    )
                    return make_reddit_status_result(sub_name, "not_found", details=str(payload.get("message", "")), method="reddit+not_found")
            if status == 200 and isinstance(payload, (dict, list)):
                try:
                    markdown_content, title = parse_reddit_json(payload)
                    if markdown_content:
                        return {
                            "title": title,
                            "content": markdown_content,
                            "method": "reddit+json",
                        }
                except Exception as parse_err:  # noqa: BLE001
                    logger.warning(
                        "Reddit Tier 1 (.json) returned unparseable content for %s: %s",
                        url, parse_err,
                    )
                continue
            if status in (403, 429):
                logger.warning(
                    "Reddit Tier 1 (.json) rate-limited/blocked (HTTP %d) for %s; entering 30s cooldown",
                    status, url,
                )
                _set_reddit_json_cooldown(30.0)
                continue
            if status == 404:
                sub_name = (
                    f"r/{path.split('/')[2]}"
                    if path.startswith("/r/") and len(path.split("/")) > 2
                    else "Reddit Community"
                )
                return make_reddit_status_result(sub_name, "not_found", method="reddit+not_found")
    # --- Tier 3: None (caller falls back to Arctic Shift, then browser render) ---
    return None


def _reddit_json_request(url: str, impersonate: str, headers: Dict[str, str], timeout: int):
    """Sync curl_cffi GET returning (status, parsed_json_or_text).

    Runs in a worker thread. Returns (status, dict|list) when the body parses
    as JSON, (status, raw text) otherwise. Never raises.
    """
    try:
        from curl_cffi import requests as _cr  # noqa: PLC0415

        resp = _cr.get(url, impersonate=impersonate, headers=headers, timeout=timeout)
        try:
            return resp.status_code, resp.json()
        except Exception:  # noqa: BLE001
            return resp.status_code, resp.text
    except Exception:  # noqa: BLE001
        return 0, ""

async def extract_url(
    config: ForageConfig,
    pool: BrowserPool,
    url: str,
    *,
    position: int = 1,
    force_render: bool = False,
    wait_for: Optional[str] = None,
    output_format: str = "markdown",
    only_main_content: bool = True,
    timeout: Optional[int] = None,
    engine: Optional[str] = None,
) -> Dict[str, Any]:
    """Extract a single URL using the hybrid strategy. Hermes-envelope entry.

    See the module docstring for the full config-driven flow. Domain overrides
    (``extract.domain_overrides``) are resolved on the original URL and may
    rewrite the URL, force the browser, force the whole-page text path, set a
    default wait_for selector, or enable scrolling. Request-level parameters
    are absolute: when the caller passes ``force_render`` or ``wait_for``
    explicitly, they override the domain override."""
    method = "static"

    original_url = url
    # Schemeless URLs ("reuters.com/world", which models often send) parse
    # with an empty hostname and would trip the SSRF guard below as a false
    # "private or reserved address"; assume https:// when no scheme is given.
    if not urlparse(url).scheme:
        url = "https://" + url
    url = normalize_reddit_url(url)

    # Resolve the domain override on the ORIGINAL URL (before any rewrite).
    override = _find_override(url, config.extract.domain_overrides)
    if override is not None:
        logger.debug("%s -> domain override %r applied", url, override.pattern)

    # Request-level params are absolute: they win over the domain override.
    effective_force_render = force_render or bool(override and override.force_render)
    effective_wait_for = wait_for if wait_for is not None else (
        override.wait_for if override is not None else None
    )
    effective_main = only_main_content and not bool(override and override.full_text)
    effective_scroll = bool(override and override.scroll)
    # Extract engine: request-level is absolute; then the domain override;
    # then Reddit default ("readability", required for custom <shreddit-comment> components);
    # then the global default ("trafilatura").
    is_reddit = (urlparse(url).hostname or "").lower() in (
        "reddit.com", "www.reddit.com", "old.reddit.com", "new.reddit.com",
        "sh.reddit.com", "safereddit.com",
    )
    effective_engine = (
        engine
        or (override.engine if override is not None else None)
        or ("readability" if is_reddit else None)
        or config.extract.engine
    )
    effective_readability = effective_engine == "readability"
    effective_timeout = (
        timeout
        or (override.timeout if override is not None else None)
        or config.extract.timeout
    )
    effective_idle = (
        override.network_idle_timeout if override is not None else None
    )
    effective_challenge = (
        override.challenge_timeout if override is not None else None
    )

    rewritten = rewrite_url(url, override)
    if rewritten != url:
        logger.info("%s -> URL rewritten to %s", url, rewritten)
        url = rewritten
    if not config.extract.allow_private_ips and not await _is_ssrf_safe(url):
        return {"url": original_url, "error": "Blocked: URL resolves to a private or reserved address"}

    override_headers = override.headers if override else {}
    override_cookies = override.cookies if override else {}

    # Documents (pdf/docx/xlsx/pptx/rtf) are extracted from raw bytes -
    # never through the browser (Chromium renders PDFs poorly). Falls back
    # to the hybrid flow when the URL is not actually a document.
    if not effective_force_render:
        doc_result = await _extract_document(config, url, effective_timeout)
        if doc_result is not None:
            doc_result["url"] = original_url
            return doc_result

    # Reddit fast path: Tier 1 (.json via curl_cffi) -> Tier 1b (old.reddit) -> Tier 1.5 (Arctic Shift) -> Tier 3 (browser fallback).
    # Always attempt the lightweight Reddit pipeline before launching a heavy browser session.
    reddit_result = await _try_reddit_extract(
        config,
        url,
        effective_timeout,
        extra_headers=override_headers,
        cookies=override_cookies,
    )
    if reddit_result is not None:
        reddit_result["url"] = original_url
        reddit_result["citation"] = f"[Source: {reddit_result['title']}]({original_url})"
        return _collapse_raw_content(reddit_result)

    # Tier 1.5: Arctic Shift archive for thread comments. Only reached when
    # Tier 1/1b did not serve the thread (Reddit .json is logged-out-blocked
    # since May 2026). Skipped for non-thread URLs (feeds, user pages).
    arctic_result = await _try_arctic_shift_extract(config, url, effective_timeout)
    if arctic_result is not None:
        arctic_result["url"] = original_url
        arctic_result["citation"] = f"[Source: {arctic_result['title']}]({original_url})"
        return _collapse_raw_content(arctic_result)

    # The extract engine (trafilatura vs readability) applies ONLY to browser
    # renders. It must NOT force the browser: pages that extract fine with
    # plain HTTP + trafilatura stay on the static path. The browser is only
    # used when an override/request demands it or the hybrid check needs it.
    if is_reddit and not config.extract.reddit_browser_fallback:
        # Tier 1/1.5 missed and the operator does not want a browser render
        # for this Reddit URL. Simple contract: JSON + Arctic Shift only --
        # no static fallback, no solver, no browser.
        return {
            "url": original_url,
            "error": "Reddit extraction failed and browser fallback is disabled.",
        }
    want_browser = effective_force_render or bool(effective_wait_for)

    html: Optional[Union[str, Dict[str, str]]] = None
    status = 0
    content_type = ""
    native_markdown = False
    readability_title: Optional[str] = None
    readability_rendered = False
    solver_attempted = False  # Flaresolverr is tried at most once per URL

    if not want_browser:
        html, status, _, content_type = await fetch_static(
            config,
            url,
            extra_headers=override_headers,
            cookies=override_cookies,
        )
        if status == 0:
            # network error or robots-blocked; browser rarely helps, fail clean
            return {"url": original_url, "error": "Failed to fetch URL (network error or robots.txt)"}
        if status in (403, 429):
            # Many 403/429 answers are anti-bot interstitials that a real
            # browser passes. The remote solver is one cheap HTTP call and
            # usually clears passive challenges in seconds, while the local
            # browser would burn its whole render budget (goto timeout +
            # retries + hard cap) before the solver gets a say (prod
            # 23/12/2026: 50s+ burned before the solver cleared the page).
            # Solver first, browser as fallback.
            solved = await _attempt_flaresolverr(
                config, url, effective_timeout, solver_attempted
            )
            solver_attempted = True
            if solved is not None and not looks_like_challenge(solved, _extract_title(solved)):
                html = solved
                method = "flaresolverr"
                logger.info(
                    "%s -> HTTP %d cleared by Flaresolverr (static path)", url, status
                )
            else:
                logger.info("%s -> HTTP %d, falling back to browser", url, status)
                want_browser = True
        elif status == 401:
            logger.info("%s -> HTTP %d, falling back to browser", url, status)
            want_browser = True
        elif status >= 500:
            # Persistent 5xx: the server is failing, not serving a block page.
            return {"url": original_url, "error": f"Server error (HTTP {status})"}
        elif html is not None and looks_like_challenge(html, _extract_title(html)):
            # Some anti-bot setups (e.g. Cloudflare managed challenge) answer
            # 200 with a challenge page. Try the remote solver first (cheap,
            # no local browser), then the browser as fallback.
            solved = await _attempt_flaresolverr(
                config, url, effective_timeout, solver_attempted
            )
            solver_attempted = True
            if solved is not None and not looks_like_challenge(solved, _extract_title(solved)):
                html = solved
                method = "flaresolverr"
                logger.info("%s -> challenge cleared by Flaresolverr (static path)", url)
            else:
                logger.info("%s -> static anti-bot challenge page, falling back to browser", url)
                want_browser = True
        elif content_type == "text/markdown":
            # The server implements markdown negotiation and served native
            # markdown. Use it directly, skipping trafilatura conversion.
            native_markdown = True
            logger.info("%s -> native markdown served (text/markdown)", url)

    if native_markdown:
        # The body is already markdown, not HTML: trafilatura, title
        # extraction and the challenge check (all HTML-based) do not apply.
        # Truncate to the configured cap and mirror raw_content per the
        # raw_content_markdown contract (Hermes reads raw_content first).
        md = html if isinstance(html, str) else ""
        content = md[: config.extract.max_content_chars]
        raw_content = content if config.extract.raw_content_markdown else ""
        if not content:
            return {"url": original_url, "error": "No content extracted"}
        from .searxng import extract_domain, format_citation
        domain = extract_domain(original_url)
        title = _markdown_title(md, original_url)
        # Native markdown has no <title> to scrape, so use a source citation
        # style ("[Source: <name>](url)"). If the title is empty, fall back to
        # the domain so the citation is never an empty link.
        label = title if title else domain
        citation = f"[Source: {label}]({original_url})"
        if url != original_url:
            citation += f" ({url})"
        result: Dict[str, Any] = {
            "position": position,
            "domain": domain,
            "url": original_url,
            "title": title,
            "content": content,
            "method": "markdown",
            "citation": citation,
            "extracted_at": datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z"),
        }
        if raw_content and not _raw_content_redundant(raw_content, content):
            result["raw_content"] = raw_content
        if url != original_url:
            result["rewritten_url"] = url
        return result

    if want_browser:
        try:
            html = await pool.render(
                url,
                wait_for=effective_wait_for,
                timeout=effective_timeout,
                scroll_steps=_scroll_steps_for(config, effective_scroll),
                network_idle_timeout=effective_idle,
                challenge_timeout=effective_challenge,
                readability=effective_readability,
                extra_headers=override_headers,
                cookies=override_cookies,
            )
            method = "browser"
            if effective_readability and isinstance(html, dict):
                readability_rendered = True
                readability_title = html.get("title") or ""
                html = html.get("content") or ""
            else:
                readability_title = None
        except Exception as exc:  # noqa: BLE001
            logger.warning("Browser render failed for %s: %s", url, exc)
            if html is None or status in (401, 403, 429):
                return {"url": original_url, "error": f"Browser render failed: {exc}"}
            # static html (if any) is still better than nothing

    if html is None:
        return {"url": original_url, "error": "No content extracted"}

    # Hybrid analysis on the static HTML (only relevant when not forced to
    # browser). A page the remote solver already cleared is final: its text
    # density is what the page served, and re-rendering locally means facing
    # the same anti-bot wall the solver just passed (prod 23/12/2026: a
    # 716-char solver result tripped the density check and burned 63s in a
    # browser render that crashed and changed nothing).
    if not want_browser and method != "flaresolverr":
        text = _extract_text(html, effective_main, config.extract.max_content_chars)
        needs_render, render_reason = needs_browser_render(
            html, text, config.extract.min_content_chars
        )
        if needs_render:
            logger.info("%s -> %s, falling back to browser", url, render_reason)
            try:
                html = await pool.render(
                    url,
                    wait_for=effective_wait_for,
                    timeout=effective_timeout,
                    scroll_steps=_scroll_steps_for(config, effective_scroll),
                    network_idle_timeout=effective_idle,
                    challenge_timeout=effective_challenge,
                    readability=effective_readability,
                    extra_headers=override_headers,
                    cookies=override_cookies,
                )
                method = "browser"
                if effective_readability and isinstance(html, dict):
                    readability_rendered = True
                    readability_title = html.get("title") or ""
                    html = html.get("content") or ""
            except Exception as exc:  # noqa: BLE001
                logger.warning("Browser render failed for %s: %s", url, exc)

    if isinstance(html, str) and ("reddit.com" in original_url.lower() or "old.reddit.com" in original_url.lower()):
        html = strip_reddit_ads_from_html(html)

    content, raw_content = _to_output(
        html,
        output_format,
        readability_rendered,
        effective_main,
        config.extract.max_content_chars,
        config.extract.raw_content_markdown,
    )

    if not content:
        return {"url": original_url, "error": "No content extracted"}

    title = readability_title or _extract_title(html)

    # Reddit's logged-out network-security block (since May 2026): Reddit
    # serves a block page instead of the requested content. Detect it before
    # the generic challenge/solver path so we return a clear message instead
    # of the block page text (and skip the wasteful solver retry, which also
    # cannot get past a hard network block).
    if "reddit.com" in original_url.lower():
        low_content = content.lower()
        if "blocked by network security" in low_content or "whoa there, pardner" in low_content:
            logger.warning("%s -> Reddit network-security block page detected", url)
            is_search = "/search" in (urlparse(original_url).path or "")
            hint = (
                "Reddit search is blocked for logged-out requests. Use the web_search tool with site:reddit.com to find posts, then extract individual thread URLs."
                if is_search
                else "Reddit is blocking logged-out requests from this server. Configure a Reddit session (FORAGE_REDDIT_SESSION / FORAGE_REDDIT_TOKEN_V2) to restore access."
            )
            return {
                "url": original_url,
                "title": title,
                "method": method,
                "error": f"Blocked by Reddit network security. {hint}",
            }

    if looks_like_challenge(html, title):
        # Remote solver first when configured: one HTTP call, no local
        # browser session. The local scrapling solver below stays the
        # last resort for interactive challenges.
        solved = await _attempt_flaresolverr(
            config, url, effective_timeout, solver_attempted
        )
        solver_attempted = True
        if solved is not None and not looks_like_challenge(solved, _extract_title(solved)):
            html = strip_reddit_ads_from_html(solved) if "reddit.com" in original_url.lower() else solved
            title = _extract_title(html)
            method = "flaresolverr"
            # Solver returns raw full-page DOM; reset the stale readability
            # flag so _to_output uses the trafilatura path.
            readability_rendered = False
            content, raw_content = _to_output(
                html,
                output_format,
                readability_rendered,
                effective_main,
                config.extract.max_content_chars,
                config.extract.raw_content_markdown,
            )
            if not content:
                return {"url": original_url, "error": "No content extracted"}
        if config.browser.fallback_solver and looks_like_challenge(html, title):
            # Last-resort retry: the scrapling built-in solver handles
            # challenges (including interactive ones) that the page_action
            # poll cannot. Only pays the ~5s/page solver cost on failure.
            logger.info("%s -> anti-bot challenge, retrying with scrapling solver", url)
            try:
                solver_html = await pool.render_with_solver(
                    url,
                    wait_for=effective_wait_for,
                    timeout=effective_timeout,
                    scroll_steps=_scroll_steps_for(config, effective_scroll),
                    network_idle_timeout=effective_idle,
                    extra_headers=override_headers,
                    cookies=override_cookies,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Solver retry failed for %s: %s", url, exc)
                solver_html = None
            if solver_html:
                # Solver returns raw full-page DOM (not the Readability article DOM);
                # the earlier readability_rendered flag is now stale. Reset it so
                # _to_output falls through to the trafilatura path instead of
                # markdownifying the entire page shell.
                readability_rendered = False
                html = strip_reddit_ads_from_html(solver_html) if "reddit.com" in original_url.lower() else solver_html
                method = "browser+solver"
                title = _extract_title(html)
                content, raw_content = _to_output(
                    html,
                    output_format,
                    readability_rendered,
                    effective_main,
                    config.extract.max_content_chars,
                    config.extract.raw_content_markdown,
                )
                if not content:
                    return {"url": original_url, "error": "No content extracted"}
        if looks_like_challenge(html, title):
            logger.warning("%s -> anti-bot challenge page detected%s", url, " (after solver retry)" if method == "browser+solver" else "")
            return {
                "url": original_url,
                "title": title,
                "method": method,
                "error": "Blocked by anti-bot challenge (Cloudflare or similar)",
            }

    if readability_rendered and method == "browser":
        method = "browser+readability"

    if "reddit.com" in original_url.lower():
        parsed_orig = urlparse(original_url)
        path_orig = parsed_orig.path or ""
        sub_name = f"r/{path_orig.split('/')[2]}" if path_orig.startswith("/r/") and len(path_orig.split("/")) > 2 else "Reddit Community"
        lower_content = content.lower()
        lower_title = title.lower()

        if "this community is private" in lower_content or "private community" in lower_content:
            res = make_reddit_status_result(sub_name, "private", method=method)
            content, raw_content = res["content"], res["raw_content"]
            title = res["title"]
        elif "this community has been banned" in lower_content or "community has been banned" in lower_content:
            res = make_reddit_status_result(sub_name, "banned", method=method)
            content, raw_content = res["content"], res["raw_content"]
            title = res["title"]
        elif (
            "this community does not exist" in lower_content
            or "community not found" in lower_content
            or "page not found" in lower_content
            or "page not found" in lower_title
            or "the heart of the internet" in lower_title and len(content.strip()) < 150
        ):
            res = make_reddit_status_result(sub_name, "not_found", method=method)
            content, raw_content = res["content"], res["raw_content"]
            title = res["title"]
        else:
            if title and not content.startswith("# "):
                content = f"# {title}\n\n" + content
                raw_content = f"# {title}\n\n" + raw_content
            content = clean_reddit_markdown(content)
            raw_content = clean_reddit_markdown(raw_content)

    # In-page content links: ranked article links found in the fetched HTML.
    # Document-wide + scoring (see app/links.py); never raises.
    try:
        from .links import extract_page_links

        page_links = extract_page_links(html, original_url, max_links=30) if isinstance(html, str) else []
    except Exception:  # noqa: BLE001
        page_links = []

    from .searxng import extract_domain, get_favicon_url, format_citation

    domain = extract_domain(original_url)
    include_fav = config.extract.include_favicon if getattr(config.extract, "include_favicon", None) is not None else getattr(config.tools, "include_favicon", False)
    favicon = get_favicon_url(domain) if include_fav else None
    extracted_at = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    cit_style = getattr(config.extract, "citation_style", "site_name")
    citation_markdown = format_citation(title, domain, original_url, position=position, style=cit_style)

    result: Dict[str, Any] = {
        "position": position,
        "domain": domain,
        "url": original_url,
        "title": title,
        "content": content,
        "citation": citation_markdown,
        "method": method,
        "extracted_at": extracted_at,
    }
    if page_links:
        result["links"] = page_links
    if include_fav and favicon:
        result["favicon"] = favicon
    if raw_content and not _raw_content_redundant(raw_content, content):
        result["raw_content"] = raw_content
    if url != original_url:
        result["rewritten_url"] = url
    return result
