"""In-page content links: ranked article links found in the fetched HTML.

Document-wide lxml parse -> absolutize -> dedupe (keep longest anchor text)
-> courlan is_not_crawlable prefilter, check_url normalization (with a
salvage path for file URLs on courlan's extension blacklist),
is_navigation_page drop -> heuristic score (files rank below articles via
_file_penalty; release paths get a bonus) -> prefer score >= 3 (fall back
to the best available when nothing clears it), cap 15.

Measured (2026-12-26, live curl fetches): nypost.com -> 15 real articles
(score 9, /2026/12/25/ paths); arstechnica.com -> 15 (score 6-8);
theregister.com -> 15 (sponsored/partner-content penalised below real
articles); en.wikipedia.org -> 15 citation links (score 8).
Main-content scoping was tested and rejected: trafilatura's
bare_extraction().body yields 0 anchors on all six test pages.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List
from urllib.parse import urljoin, urlparse, urlunparse

from lxml import html as lxml_html

try:
    from courlan import check_url, is_navigation_page, is_not_crawlable
except Exception:  # noqa: BLE001
    check_url = is_navigation_page = is_not_crawlable = None  # type: ignore


# Article-like URL segments: date paths, /article/, /stories/, /YYYY/MM/,
# /p/<id>, or a 6+ digit numeric id in the path.
_DATE_SEG = re.compile(
    r"/\d{4}/\d{2}/\d{2}/|/\d{4}-\d{2}-\d{2}/|/article/|/stories/|/\d{4}/\d{2}/|/p/[0-9a-z]|/news/\d|\d{6,}"
)
# Navigation-ish segments.
_NAV_SEG = re.compile(
    r"/(category|categories|tag|tags|author|about|contact|privacy|terms|login|signup|sign-in|advertise|jobs|careers|newsletter|podcast|videos?|sitemap|feed|rss|topics?)(/|$)",
    re.IGNORECASE,
)
# Sponsored / partner content: penalise so real articles rank above ads.
_SPONSORED_SEG = re.compile(r"/(sponsored|partner-content|advertise)(/|$)", re.IGNORECASE)
# Download / file assets: payloads, not readable pages, so they rank below
# article/text/heading links (the NPR player case: a wall of episode .mp3
# links crowded out every real article). Tiered, because some files are
# exactly what a reader came for: documents and release artifacts only dip
# mildly, while media/images/fonts/data sink hard. Matched on the path so
# versioned dirs like /v1.2/ are untouched; markup extensions (.html/.php/
# .aspx) are deliberately absent -- those ARE readable pages.
# Heavily penalised: not readable as text by a model or a link reader.
_MEDIA_EXT = re.compile(
    r"\.(mp3|m4a|m4b|wav|ogg|oga|flac|aac|opus|aiff?a|m3u8?|pls|ram|asx"
    r"|mp4|webm|mkv|mov|avi|wmv|flv|mpg|mpeg|m4v|ogv"
    r"|png|jpe?g|gif|webp|avif|bmp|tiff?|ico|icns|heic|heif|raw|cr2|nef|psd|ai|eps|svgz?"
    r"|woff2?|ttf|otf|eot|css|js|mjs|json|jsonld|xml|ics|kml|kmz|gpx|sh|bat|py|plist"
    r")$",
    re.IGNORECASE,
)
# Mildly penalised: documents and release artifacts -- often the point of the
# page (PDF whitepapers, GitHub release tarballs/.zip/.dmg/.exe).
_DOC_EXT = re.compile(
    r"\.(?:pdf|epub|mobi|azw3|djvu|cbr|cbz|xps|fb2"
    r"|docx?|xlsx?|pptx?|csv|tsv|rtf|odt|ods|odp|key|pages|numbers"
    r"|zip|tar|gz|tgz|bz2|xz|zst|rar|7z|iso|img|dmg|pkg|apk|deb|rpm|exe|msi|jar)"
    r"(?:\.(?:zip|tar|gz|tgz|bz2|xz|zst))?$",
    re.IGNORECASE,
)
# Download-flavoured path segments: /download/, /files/, /stream/, /player/...
_DOWNLOAD_SEG = re.compile(
    r"/(downloads?|dl|files?|assets?|stream|streaming|player|listen)(/|$)",
    re.IGNORECASE,
)
# A release area is content people actually want (GitHub release pages host
# their assets under /releases/download/, which _DOWNLOAD_SEG would hit).
_RELEASE_SEG = re.compile(r"/releases?(/|$)", re.IGNORECASE)
# Short imperative anchors that name an action, not a story.
_DOWNLOAD_ANCHOR = re.compile(
    r"^(download|downloads?|listen|stream|play|watch|rss|feed|subscribe|transcript)\b",
    re.IGNORECASE,
)
# File type smuggled into the query string (e.g. ?mp3=... &format=pdf).
_FILE_QUERY = re.compile(r"[?&](mp3|ogg|download|attachment|file_name|format=(mp3|pdf|zip))\b", re.IGNORECASE)
_SENTENCE_ANCHOR = re.compile(r"[A-Z].*[a-z] \w+ [a-z]")


def _file_penalty(url: str, text: str) -> int:
    """Non-positive score adjustment for files vs. readable pages."""
    s = 0
    path = urlparse(url).path or ""
    if _MEDIA_EXT.search(path):
        s -= 6
    elif _DOC_EXT.search(path):
        s -= 1
    elif _FILE_QUERY.search(url):
        s -= 5
    if _RELEASE_SEG.search(path):
        # A release area is the content: assets, notes and all. No download
        # penalty, and "Download the DMG"-style asset labels are honest.
        s += 3
    else:
        if _DOWNLOAD_SEG.search(path):
            s -= 4
        t = text.strip()
        # Only short anchors: a real headline starting with "Watch" keeps its score.
        if len(t) < 40 and _DOWNLOAD_ANCHOR.match(t):
            s -= 4
    return s


def _score(url: str, text: str) -> int:
    s = 0
    t = text.strip()
    if len(t) >= 30:
        s += 3
    elif len(t) >= 18:
        s += 2
    elif len(t) >= 8:
        s += 1
    else:
        s -= 3
    if _DATE_SEG.search(url):
        s += 3
    # /tag/ is nav for news sites but a release-version segment on GitHub
    # (/releases/tag/v1.2.0), so skip the nav penalty for release paths.
    if _NAV_SEG.search(url) and not _RELEASE_SEG.search(urlparse(url).path or ""):
        s -= 4
    if _SPONSORED_SEG.search(url):
        s -= 4
    s += _file_penalty(url, text)
    if len([p for p in urlparse(url).path.split("/") if p]) >= 2:
        s += 1
    if t.endswith((".", "?", "!")):
        s += 1
    if _SENTENCE_ANCHOR.search(t):
        s += 1
    return s


def _is_file_like(url: str, text: str) -> bool:
    """True when a URL is a file or lives in a release/download area."""
    path = urlparse(url).path or ""
    return bool(
        _MEDIA_EXT.search(path)
        or _DOC_EXT.search(path)
        or _RELEASE_SEG.search(path)
        or _DOWNLOAD_SEG.search(path)
        or _FILE_QUERY.search(url)
    )


def _salvage_url(url: str) -> str:
    """Minimal normalisation for file URLs courlan's check_url() drops.

    check_url() keeps a hard extension blacklist (.pdf/.zip/.dmg -> None),
    but for link surfacing a file is not uncrawlable junk -- ranking is our
    job (see _file_penalty). Returns "" for anything implausible."""
    try:
        parts = urlparse(url)
        if parts.scheme.lower() not in ("http", "https"):
            return ""
        host = parts.netloc.lower()
        if "." not in host or "@" in host:
            return ""
        if any(ch in url for ch in " \t\r\n"):
            return ""
        return urlunparse((parts.scheme.lower(), host, parts.path or "/", "", parts.query, ""))
    except Exception:  # noqa: BLE001
        return ""


def extract_page_links(
    html: str, base_url: str, max_links: int = 15, min_score: int = 3
) -> List[Dict[str, str]]:
    """Return ranked in-page content links: [{"text": str, "url": str}].

    Any failure (bad HTML, missing courlan) returns [] -- never raises.
    """
    if not html or not base_url or check_url is None or is_not_crawlable is None:
        return []
    try:
        doc = lxml_html.fromstring(html)
    except Exception:  # noqa: BLE001
        return []

    seen: Dict[str, str] = {}
    for a in doc.iter("a"):
        href = (a.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:", "data:")):
            continue
        if href.startswith("//"):
            href = "https:" + href
        elif not re.match(r"https?://", href):
            href = urljoin(base_url, href)
        href = href.split("#")[0]
        if not href.startswith("http"):
            continue
        try:
            if is_not_crawlable(href):
                continue
        except Exception:  # noqa: BLE001
            pass
        ck = check_url(href)
        if ck:
            cu = ck[0]
        else:
            # courlan's extension blacklist must not gate file links.
            cu = _salvage_url(href)
            if not cu:
                continue
        if not cu.startswith("http"):
            continue
        try:
            if is_navigation_page(cu):
                continue
        except Exception:  # noqa: BLE001
            pass
        text = " ".join("".join(a.itertext()).split())
        key = cu.rstrip("/")
        prev = seen.get(key)
        if prev is None or len(text) > len(prev):
            seen[key] = text

    scored = sorted(
        ((_score(u, t), t, u) for u, t in seen.items()),
        key=lambda x: (-x[0], -len(x[1])),
    )
    # min_score is a preference, not a gate: on pages that are not
    # article-indexes at all (GitHub releases, docs, download pages) hiding
    # everything is worse than surfacing what's there. Keep only links that
    # clear the bar when any do; otherwise fall back to the best *file*
    # links available -- never to nav/marketing junk, which stays dropped.
    keep = [item for item in scored if item[0] >= min_score]
    if not keep:
        keep = [item for item in scored if _is_file_like(item[2], item[1])]
    return [{"text": t, "url": u} for _, t, u in keep[:max_links]]
