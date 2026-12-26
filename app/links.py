"""In-page content links: ranked article links found in the fetched HTML.

Document-wide lxml parse -> absolutize -> dedupe (prefer headings)
-> courlan is_not_crawlable prefilter, check_url normalization (with a
salvage path for file URLs on courlan's extension blacklist),
is_navigation_page drop -> heuristic score (one _classify call covers
segments/files/releases) -> prefer score >= 3 (fall back to the best
file-like links when nothing clears it), cap at max_links.

Measured (2026-12-26, live curl fetches): nypost.com -> 15 real articles
(score 9, /2026/12/25/ paths); arstechnica.com -> 15 (score 6-8);
theregister.com -> 15 (sponsored/partner-content penalised below real
articles); en.wikipedia.org -> 15 citation links (score 8).
Main-content scoping was tested and rejected: trafilatura's
bare_extraction().body yields 0 anchors on all six test pages.
"""
from __future__ import annotations

import re
from typing import Dict, List, Tuple
from urllib.parse import urljoin, urlparse, urlunparse

from lxml import html as lxml_html

try:
    from courlan import check_url, is_navigation_page, is_not_crawlable, normalize_url
except Exception:  # noqa: BLE001
    check_url = is_navigation_page = is_not_crawlable = normalize_url = None  # type: ignore


# --- Segment / extension vocab (one table, not seven ad-hoc regexes) -----
# Article-like URL segments: date paths, /article/, /stories/, /YYYY/MM/,
# /p/<id>, or a 6+ digit numeric id in the path.
_DATE_SEG = re.compile(
    r"/\d{4}/\d{2}/\d{2}/|/\d{4}-\d{2}-\d{2}/|/article/|/stories/|/\d{4}/\d{2}/|/p/[0-9a-z]|/news/\d|\d{6,}"
)
# Navigation-ish segments (nav for news, but /tag/ is a release-version
# segment on GitHub -- handled via the release exemption in _classify).
_NAV_SEG = re.compile(
    r"/(category|categories|tag|tags|author|about|contact|privacy|terms|login|signup|sign-in|advertise|jobs|careers|newsletter|podcast|videos?|sitemap|feed|rss|topics?)(/|$)",
    re.IGNORECASE,
)
# Sponsored / partner content: penalise so real articles rank above ads.
_SPONSORED_SEG = re.compile(r"/(sponsored|partner-content|advertise)(/|$)", re.IGNORECASE)
# Download-flavoured path segments: /download/, /files/, /stream/, /player/...
_DOWNLOAD_SEG = re.compile(
    r"/(downloads?|dl|files?|assets?|stream|streaming|player|listen)(/|$)",
    re.IGNORECASE,
)
# Release areas are content people actually want (GitHub hosts assets under
# /releases/download/, which _DOWNLOAD_SEG would hit).
_RELEASE_SEG = re.compile(r"/releases?(/|$)", re.IGNORECASE)
# Short imperative anchors that name an action, not a story.
_DOWNLOAD_ANCHOR = re.compile(
    r"^(download|downloads?|listen|stream|play|watch|rss|feed|subscribe|transcript)\b",
    re.IGNORECASE,
)
# File type smuggled into the query string (e.g. ?mp3=... &format=pdf).
_FILE_QUERY = re.compile(r"[?&](mp3|ogg|download|attachment|file_name|format=(mp3|pdf|zip))\b", re.IGNORECASE)
_SENTENCE_ANCHOR = re.compile(r"[A-Z].*[a-z] \w+ [a-z]")

# File-extension tiers, matched on the path. Tiered because some files are
# exactly what a reader came for: documents and release artifacts only dip
# mildly, while media/images/fonts/data sink hard. Markup extensions
# (.html/.php/.aspx) are deliberately absent -- those ARE readable pages.
_DOCUMENT_OR_ARCHIVE = re.compile(
    r"\.(?:pdf|epub|mobi|azw3|djvu|cbr|cbz|xps|fb2"
    r"|docx?|xlsx?|pptx?|csv|tsv|rtf|odt|ods|odp|key|pages|numbers"
    r"|zip|tar|gz|tgz|bz2|xz|zst|rar|7z|iso|img|dmg|pkg|apk|deb|rpm|exe|msi|jar)"
    r"(?:\.(?:zip|tar|gz|tgz|bz2|xz|zst))?$", re.IGNORECASE,
)
_FILE_TIERS: Tuple[Tuple[re.Pattern, int], ...] = (
    # Heavily penalised: not readable as text by a model or a link reader.
    (re.compile(
        r"\.(mp3|m4a|m4b|wav|ogg|oga|flac|aac|opus|aiff?a|m3u8?|pls|ram|asx"
        r"|mp4|webm|mkv|mov|avi|wmv|flv|mpg|mpeg|m4v|ogv"
        r"|png|jpe?g|gif|webp|avif|bmp|tiff?|ico|icns|heic|heif|raw|cr2|nef|psd|ai|eps|svgz?"
        r"|woff2?|ttf|otf|eot|css|js|mjs|json|jsonld|xml|ics|kml|kmz|gpx|sh|bat|py|plist)"
        r"$", re.IGNORECASE,
    ), -6),
    # Mildly penalised: documents and release artifacts.
    (_DOCUMENT_OR_ARCHIVE, -1),
)


def _classify(url: str, text: str) -> Tuple[int, bool]:
    """One pass over URL segments + extensions.

    Returns (penalty, is_file_like): the penalty is folded into _score,
    is_file_like drives the file-only fallback when nothing clears the
    threshold. A single function, so the extension tiers, release
    exemption and nav/download segments can't drift apart."""
    path = urlparse(url).path or ""
    penalty = 0
    release = bool(_RELEASE_SEG.search(path))
    download = bool(_DOWNLOAD_SEG.search(path))
    for pattern, delta in _FILE_TIERS:
        if pattern.search(path):
            penalty = delta
            break
    else:
        if _FILE_QUERY.search(url):
            penalty = -5
    file_like = download or release or penalty != 0
    if release:
        penalty += 3
    else:
        if download:
            penalty -= 4
        t = text.strip()
        # Only short anchors: a real headline starting with "Watch" keeps its score.
        if len(t) < 40 and _DOWNLOAD_ANCHOR.match(t):
            penalty -= 4
    if _NAV_SEG.search(path) and not release:
        penalty -= 4
    if _SPONSORED_SEG.search(path):
        penalty -= 4
    return penalty, file_like


def _score(url: str, text: str) -> Tuple[int, bool]:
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
    penalty, file_like = _classify(url, t)
    s += penalty
    if len([p for p in urlparse(url).path.split("/") if p]) >= 2:
        s += 1
    if t.endswith((".", "?", "!")):
        s += 1
    if _SENTENCE_ANCHOR.search(t):
        s += 1
    return s, file_like


def _salvage_url(url: str) -> str:
    """Minimal normalisation for file URLs courlan's check_url() drops.

    check_url() keeps a hard extension blacklist (.pdf/.zip/.dmg -> None),
    but for link surfacing a file is not uncrawlable junk -- ranking is our
    job (see _classify). Returns "" for anything implausible."""
    try:
        parts = urlparse(url)
        # Only bypass rejection for the document/archive tier or a release
        # download. A release page, /files/ route or ?download flag is not a file.
        if not _DOCUMENT_OR_ARCHIVE.search(parts.path) and not re.search(
            r"/releases/download/[^/]+/[^/]+$", parts.path, re.IGNORECASE
        ):
            return ""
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


def is_navigation(tag: str, role: str) -> bool:
    """Only explicit navigation/search containers, not article headers or sidebars."""
    return tag == "nav" or (role or "").strip().lower() in ("navigation", "search")


def _anchor_text(anchor) -> tuple[int, str]:
    """Prefer a card headline over longer captions for the same URL."""
    def text(node):
        return " ".join(" ".join(node.itertext()).split())

    for heading in anchor.iter("h1", "h2", "h3", "h4", "h5", "h6"):
        if label := text(heading):
            return 3, label
    if label := " ".join(anchor.get("aria-label", "").split()):
        return 2, label
    if label := text(anchor):
        return 1, label
    return 0, " ".join(" ".join(img.get("alt", "") for img in anchor.iter("img")).split())


def _short_label(label: str) -> str:
    if len(label) <= 200 or label[200].isspace():
        return label[:200]
    return label[:200].rpartition(" ")[0] or label[:200]


# Match destinations, not link labels. A cut-off Markdown link is not usable.
_DESTINATION = re.compile(
    r'\]\(<?((?:[^\s()<>]|\([^()\s]*\))+)>?(?:\s+"[^"]*")?\)'
    r'|<((?:https?:)?//[^\s<>]+)>'
    r'|(?<![<(\w])(https?://[^\s<>"\']+)', re.I
)


def _link_key(url: str) -> str:
    # Apply the same normalization as discovery (query order, tracking keys).
    url = url.split("#", 1)[0]
    if normalize_url:
        url = normalize_url(url)
    path, sep, query = url.partition("?")
    return path.rstrip("/") + sep + query


def supplementary_links(links: list[dict], content: str, base_url: str, limit: int) -> list[dict]:
    """Keep ranked destinations missing from the visible part of this page."""
    if not limit:
        return []
    seen = set()
    for match in _DESTINATION.finditer(content):
        target = match[1] or match[2] or match[3].rstrip(".,;!")
        try:
            seen.add(_link_key(urljoin(base_url, target)))
        except ValueError:
            continue  # Malformed links in page text cannot break extraction.
    extra = []
    for link in links:
        key = _link_key(link["url"])
        if key not in seen:
            extra.append(link)
            seen.add(key)
            if len(extra) == limit:
                break
    return extra


def extract_page_links(
    html: str, base_url: str, max_links: int = 10, min_score: int = 3, *, exclude_navigation: bool = False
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

    seen: Dict[str, tuple[int, str]] = {}
    for a in doc.iter("a"):
        if exclude_navigation and any(is_navigation(n.tag, n.get("role")) for n in a.iterancestors()):
            continue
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
        # Courlan treats /tag/ as navigation. Let it validate release tags
        # normally, including the host and scheme, without salvaging HTML.
        ck = check_url(href, with_nav="/releases/tag/" in href.lower())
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
            if is_navigation_page(cu) and not _RELEASE_SEG.search(urlparse(cu).path):
                continue
        except Exception:  # noqa: BLE001
            pass
        priority, text = _anchor_text(a)
        key = cu.rstrip("/") if "?" not in cu else cu
        prev = seen.get(key)
        if prev is None or (priority, len(text)) > (prev[0], len(prev[1])):
            seen[key] = priority, text

    scored = sorted(
        ((*_score(u, t), t, u) for u, (_, t) in seen.items()),
        key=lambda x: (-x[0], -len(x[2])),
    )
    # min_score is a preference, not a gate: on pages that are not
    # article-indexes at all (GitHub releases, docs, download pages) hiding
    # everything is worse than surfacing what's there. Keep only links that
    # clear the bar when any do; otherwise fall back to the best *file*
    # links available -- never to nav/marketing junk, which stays dropped.
    keep = [item for item in scored if item[0] >= min_score]
    if not keep:
        keep = [item for item in scored if item[1]]
    return [{"text": _short_label(t), "url": u} for _, _, t, u in keep[:max_links]]
