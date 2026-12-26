"""In-page content links: ranked article links found in the fetched HTML.

Document-wide lxml parse -> absolutize -> dedupe (keep longest anchor text)
-> courlan is_not_crawlable prefilter, check_url normalization,
is_navigation_page drop -> heuristic score -> keep score >= 3, cap 15.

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
from urllib.parse import urljoin, urlparse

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
_SENTENCE_ANCHOR = re.compile(r"[A-Z].*[a-z] \w+ [a-z]")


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
    if _NAV_SEG.search(url):
        s -= 4
    if _SPONSORED_SEG.search(url):
        s -= 4
    if len([p for p in urlparse(url).path.split("/") if p]) >= 2:
        s += 1
    if t.endswith((".", "?", "!")):
        s += 1
    if _SENTENCE_ANCHOR.search(t):
        s += 1
    return s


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
        if not ck:
            continue
        cu = ck[0]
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

    scored = []
    for url, text in seen.items():
        sc = _score(url, text)
        if sc >= min_score:
            scored.append((sc, text, url))
    scored.sort(key=lambda x: (-x[0], -len(x[1])))
    return [{"text": t, "url": u} for _, t, u in scored[:max_links]]
