"""Reddit extraction provider: browserless tiers for Reddit URLs.

Reddit blocks logged-out access from datacenter IPs (challenge pages,
403/429), so the generic static/browser pipeline rarely produces content
for Reddit URLs. This module serves them from public data sources instead,
in this order:

1. Arctic Shift archive API (threads and listings). A public, no-auth
   archive of Reddit data. Reliable and browserless; very recent posts may
   not be archived yet, and score/comment counts settle roughly 36h after
   posting (the archive stores placeholders until then).
2. Reddit's official ``.json`` endpoint. Live data, but heavily blocked
   from datacenter IPs. Throttled, and cooled down after a block so the
   endpoint is never hammered.
3. An optional redlib/libredb mirror (``reddit.mirror`` in the config).

When every enabled tier declines, ``try_reddit_extract`` returns None and
the URL falls through to the regular hybrid extract flow (browser
included). Tiers return the standard result dict shape
``{title, content, raw_content, method}`` or None.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlparse

import httpx

logger = logging.getLogger(__name__)

# Hosts that count as Reddit pages. Media CDNs (i.redd.it, v.redd.it,
# preview.redd.it) are excluded: they serve images/video, not pages.
REDDIT_HOSTS = frozenset({
    "reddit.com",
    "www.reddit.com",
    "old.reddit.com",
    "new.reddit.com",
    "sh.reddit.com",
    "safereddit.com",
})

ARCTIC_SHIFT_BASE = "https://arctic-shift.photon-reddit.com"

# Politeness budgets. Both services rate-limit aggressively; the .json tier
# additionally enters a cooldown window after any block signal (403/429 or a
# challenge page served with HTTP 200) so a burst of Reddit URLs does not
# turn into a burst of requests against Reddit.
_JSON_MIN_INTERVAL = 0.75
_JSON_COOLDOWN_SECONDS = 30.0
_JSON_TIMEOUT = 8
_ARCTIC_TIMEOUT = 15
_MIRROR_TIMEOUT = 6
_ARCTIC_LISTING_LIMIT = 25

_DESKTOP_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class _Throttle:
    """Serializes calls so concurrent Reddit requests cannot burst."""

    def __init__(self, min_interval: float):
        self._min_interval = min_interval
        self._lock = asyncio.Lock()
        self._last = 0.0

    async def acquire(self) -> None:
        async with self._lock:
            wait = self._min_interval - (time.monotonic() - self._last)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last = time.monotonic()

    def reset(self) -> None:
        self._last = 0.0


class _Cooldown:
    """Pause window: ``active()`` is True until ``trigger()`` expires."""

    def __init__(self) -> None:
        self._until = 0.0

    def active(self) -> bool:
        return time.monotonic() < self._until

    def trigger(self, seconds: float) -> None:
        self._until = max(self._until, time.monotonic() + seconds)

    def reset(self) -> None:
        self._until = 0.0


_json_throttle = _Throttle(_JSON_MIN_INTERVAL)
_json_cooldown = _Cooldown()


def reset_reddit_state() -> None:
    """Clear throttle and cooldown state (tests only)."""
    _json_throttle.reset()
    _json_cooldown.reset()


@dataclass(frozen=True)
class RedditTarget:
    """A classified Reddit URL.

    ``kind`` is one of:
    - ``thread``: a post permalink (``/r/x/comments/<id>/...``)
    - ``listing``: a subreddit/user/search/front-page listing
    - ``other``: a Reddit URL no tier can serve (wiki, gallery, ...)
    """

    kind: str
    post_id: str = ""
    subreddit: str = ""  # without the r/ prefix
    author: str = ""     # without the u/ prefix
    query: str = ""      # /search?q=...
    path: str = ""
    query_string: str = ""


def parse_reddit_url(url: str) -> Optional[RedditTarget]:
    """Classify a URL. Returns None when the host is not Reddit."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    if host not in REDDIT_HOSTS:
        return None
    path = parsed.path or "/"
    qs = parsed.query or ""

    post_id = extract_post_id_from_url(url)
    if post_id:
        return RedditTarget(kind="thread", post_id=post_id, path=path, query_string=qs)

    parts = [p for p in path.split("/") if p]
    subreddit = author = query = ""
    if parts and parts[0] in ("r", "w") and len(parts) > 1:
        subreddit = parts[1]
    elif parts and parts[0] in ("user", "u") and len(parts) > 1:
        author = parts[1]
    elif parts and parts[0] == "search":
        for pair in qs.split("&"):
            if pair.startswith("q="):
                query = pair[2:]
                break
    if subreddit or author or query or (parts and parts[0] in ("hot", "new", "top", "rising")):
        kind = "listing"
    else:
        kind = "other"
    return RedditTarget(
        kind=kind, subreddit=subreddit, author=author, query=query,
        path=path, query_string=qs,
    )


def _sub_label(target: RedditTarget) -> str:
    if target.subreddit:
        return f"r/{target.subreddit}"
    if target.author:
        return f"u/{target.author}"
    return "Reddit Community"


# ---------------------------------------------------------------------------
# Pure helpers (no I/O): status notices, markdown rendering, URL utilities.
# ---------------------------------------------------------------------------

def make_reddit_status_result(
    sub_or_label: str,
    status_type: str,
    details: str = "",
    method: str = "reddit+json",
) -> Dict[str, Any]:
    """Structured markdown notice for Reddit states that are not content
    (private, banned, not found). Returned as a successful result so callers
    get a clean explanation instead of a bare error."""
    clean_sub = sub_or_label.strip() if sub_or_label else "Reddit Community"
    if status_type == "private":
        title = f"{clean_sub} - Private Community"
        desc = (
            f"{clean_sub} is a private community. You must be invited or "
            "approved by its moderators to view its content."
        )
        if details and details.lower() not in ("forbidden", "private", "error"):
            desc += f" ({details})"
    elif status_type == "banned":
        title = f"{clean_sub} - Community Banned"
        desc = f"{clean_sub} has been banned from Reddit."
        if details and details.lower() not in ("forbidden", "banned", "error"):
            desc += f" ({details})"
    elif status_type == "not_found":
        title = f"{clean_sub} - Community Not Found"
        desc = details or f"The subreddit `{clean_sub}` does not exist."
    elif status_type == "post_not_found":
        title = "Reddit - Post Not Found"
        desc = details or (
            "The requested Reddit post was deleted or does not exist "
            "(404 Not Found)."
        )
    else:
        title = f"{clean_sub} - Access Restricted"
        desc = details or f"Access to {clean_sub} is restricted."

    content = f"# {title}\n\n{desc}"
    return {
        "title": title,
        "content": content,
        "raw_content": content,
        "method": method,
    }


def _format_timestamp(ts: Any) -> str:
    """Format a Unix epoch timestamp as a UTC date/time string."""
    if not ts:
        return ""
    try:
        dt = datetime.fromtimestamp(float(ts), timezone.utc)
        return dt.strftime("%Y-%m-%d %H:%M:%S UTC")
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


def format_reddit_comments(children: list, indent: int = 0) -> list:
    """Render a Reddit comment tree (``kind: t1`` children) as markdown."""
    lines = []
    prefix = "  " * indent + "> " if indent > 0 else "### "
    for child in children:
        if not isinstance(child, dict) or child.get("kind") != "t1":
            continue
        cdata = child.get("data", {})
        author = cdata.get("author", "[deleted]")
        body = cdata.get("body", "")
        score = cdata.get("score", 0)
        created_str = _format_timestamp(cdata.get("created_utc"))
        is_op = cdata.get("is_submitter", False)
        distinguished = cdata.get("distinguished")
        flair = cdata.get("author_flair_text")
        if not body or body == "[deleted]" or body == "[removed]":
            continue

        badges = []
        if is_op:
            badges.append("[OP]")
        if distinguished == "moderator":
            badges.append("[MOD]")
        elif distinguished == "admin":
            badges.append("[ADMIN]")
        if flair:
            badges.append(f"[Flair: {flair}]")
        badge_str = (" " + " ".join(badges)) if badges else ""

        meta_parts = [f"Score: {score}"]
        if created_str:
            meta_parts.append(created_str)
        meta = " | ".join(meta_parts)

        lines.append(
            f"{prefix}**u/{author}**{badge_str} ({meta})\n{prefix}{body}\n"
        )

        replies = cdata.get("replies")
        if isinstance(replies, dict) and "data" in replies:
            reply_children = replies.get("data", {}).get("children", [])
            lines.extend(format_reddit_comments(reply_children, indent + 1))
    return lines


def parse_reddit_json(raw_json: Any) -> Tuple[str, str]:
    """Parse Reddit JSON (or the Arctic Shift adapted shape) into
    ``(markdown_content, title)``.

    Accepts:
    - a ``Listing`` dict (subreddit/user/search listings)
    - the two-element ``[post_listing, comments_listing]`` list that Reddit's
      ``.json`` thread endpoint returns (and that ``arctic_shift_to_reddit_json``
      produces)

    Raises ValueError on shapes that cannot be parsed at all.
    """
    # 1. Post listing (e.g. /r/SpaceX/.json or /search.json)
    if isinstance(raw_json, dict) and raw_json.get("kind") == "Listing":
        children = raw_json.get("data", {}).get("children", [])
        posts = []
        subreddits = set()
        for item in children:
            if not isinstance(item, dict) or item.get("kind") != "t3":
                continue
            p = item.get("data", {})
            post_sub = p.get("subreddit_name_prefixed") or (
                f"r/{p.get('subreddit')}" if p.get("subreddit") else "Reddit"
            )
            subreddits.add(post_sub)
            p_title = p.get("title", "")
            p_author = p.get("author", "[deleted]")
            p_score = p.get("score", 0)
            p_comments = p.get("num_comments", 0)
            p_created = _format_timestamp(p.get("created_utc"))
            permalink = p.get("permalink", "")
            p_url = (
                f"https://www.reddit.com{permalink}" if permalink else p.get("url", "")
            )
            p_selftext = p.get("selftext", "")

            meta_parts = [
                f"**Subreddit**: {post_sub}",
                f"**Author**: u/{p_author}",
            ]
            if p_created:
                meta_parts.append(f"**Posted**: {p_created}")
            meta_parts.extend([f"**Score**: {p_score}", f"**Comments**: {p_comments}"])

            entry = f"### [{p_title}]({p_url})\n" + " | ".join(meta_parts)
            if p_selftext:
                preview = p_selftext[:300].strip() + (
                    "..." if len(p_selftext) > 300 else ""
                )
                entry += f"\n\n{preview}"
            posts.append(entry)

        if len(subreddits) == 1:
            title = f"{next(iter(subreddits))} - Reddit Posts"
        elif len(subreddits) > 1:
            title = "Reddit Search / Listing Results"
        else:
            title = "Reddit Posts"
        content = f"# {title}\n\n" + (
            "\n\n---\n\n".join(posts) if posts else "No posts found."
        )
        return content, title

    # 2. Thread + comments ([post_listing, comments_listing])
    if not isinstance(raw_json, list) or not raw_json:
        raise ValueError("Invalid Reddit JSON response format")

    post_children = raw_json[0].get("data", {}).get("children", [])
    if not post_children:
        return (
            "The requested Reddit post was deleted or does not exist "
            "(404 Not Found).",
            "Reddit - Post Not Found",
        )

    post_data = post_children[0].get("data", {})
    title = post_data.get("title", "Reddit Post")
    subreddit = post_data.get(
        "subreddit_name_prefixed", post_data.get("subreddit", "")
    )
    author = post_data.get("author", "[deleted]")
    score = post_data.get("score", 0)
    num_comments = post_data.get("num_comments", 0)
    created_str = _format_timestamp(post_data.get("created_utc"))
    selftext = post_data.get("selftext", "")
    url = post_data.get("url", "")
    removed_by_category = post_data.get("removed_by_category")

    header_parts = [
        f"**Subreddit**: {subreddit}",
        f"**Author**: u/{author}",
    ]
    if created_str:
        header_parts.append(f"**Posted**: {created_str}")
    header_parts.extend([f"**Score**: {score}", f"**Comments**: {num_comments}"])

    header = f"# {title}\n\n" + " | ".join(header_parts) + "\n"

    # Status notice for deleted/removed posts
    if selftext == "[deleted]" or (author == "[deleted]" and not selftext):
        header += "\n> *This post was deleted by the author.*\n"
    elif selftext == "[removed]" or removed_by_category:
        reason_label = (
            f" ({removed_by_category})" if removed_by_category else ""
        )
        header += (
            "\n> *This post was removed by Reddit moderators or filters"
            f"{reason_label}*.\n"
        )

    if url and not url.startswith("https://www.reddit.com") and not url.startswith(
        "https://reddit.com"
    ):
        header += f"\n**Link**: [{url}]({url})\n"

    body_parts = [header]
    if selftext and selftext not in ("[deleted]", "[removed]"):
        body_parts.append(f"\n{selftext}\n")

    if len(raw_json) > 1 and isinstance(raw_json[1], dict):
        comments_children = raw_json[1].get("data", {}).get("children", [])
        comment_lines = format_reddit_comments(comments_children)
        if comment_lines:
            body_parts.append(
                "\n---\n\n## Comments\n\n" + "\n".join(comment_lines)
            )

    markdown_text = "\n".join(body_parts)
    return markdown_text, title


def extract_post_id_from_url(url: str) -> str:
    """Extract the Reddit post ID from a canonical ``/comments/`` URL.

    Handles ``/r/<sub>/comments/<id>/<slug>`` and ``/comments/<id>/...``.
    Returns "" when the URL is not a thread permalink."""
    if not url:
        return ""
    match = re.search(r"/comments/([0-9a-z]{5,7})", url, flags=re.IGNORECASE)
    return match.group(1) if match else ""


def arctic_shift_to_reddit_json(post: Dict[str, Any], tree: list) -> Any:
    """Adapt an Arctic Shift posts/ids + comments/tree response into the
    two-element list shape ``parse_reddit_json`` expects:
    ``[post_listing, comments_listing]``.

    Arctic Shift returns flat comment rows with nested replies already in
    the Reddit shape (``kind: t1``, ``data.replies.data.children``), so the
    comments block is passed through as-is. ``kind: more`` collapse stubs
    are kept (``parse_reddit_json`` ignores non-t1 kinds)."""
    post_children = [{"kind": "t3", "data": post}]
    comment_children = [
        {"kind": item.get("kind", "t1"), "data": item.get("data", {})}
        for item in tree
        if isinstance(item, dict)
    ]
    return [
        {"kind": "Listing", "data": {"children": post_children}},
        {"kind": "Listing", "data": {"children": comment_children}},
    ]


def strip_reddit_ads_from_html(html: str) -> str:
    """Strip Reddit ad web-components and render timestamps as visible text
    before HTML-to-markdown extraction (mirror tier)."""
    if not html:
        return html
    html = re.sub(
        r"<shreddit-ad-post[^>]*>.*?</shreddit-ad-post>",
        "", html, flags=re.DOTALL | re.IGNORECASE,
    )
    html = re.sub(
        r"<shreddit-comments-page-ad[^>]*>.*?</shreddit-comments-page-ad>",
        "", html, flags=re.DOTALL | re.IGNORECASE,
    )
    html = re.sub(
        r'<div[^>]*class="[^"]*promotedlink[^"]*"[^>]*>.*?</div>',
        "", html, flags=re.DOTALL | re.IGNORECASE,
    )
    html = re.sub(
        r'<a[^>]*href="[^"]*alb\.reddit\.com[^"]*"[^>]*>.*?</a>',
        "", html, flags=re.DOTALL | re.IGNORECASE,
    )

    def _render_ts(match: re.Match) -> str:
        ts_val = match.group(1)
        try:
            val = float(ts_val)
            if val > 1e11:  # milliseconds
                val /= 1000.0
            dt = datetime.fromtimestamp(val, timezone.utc)
            return f" [{dt.strftime('%Y-%m-%d %H:%M UTC')}] "
        except (TypeError, ValueError, OSError, OverflowError):
            return match.group(0)

    html = re.sub(
        r'<faceplate-time-ago[^>]*ts="(\d+)"[^>]*>.*?</faceplate-time-ago>',
        _render_ts, html, flags=re.DOTALL | re.IGNORECASE,
    )
    return html


def clean_reddit_markdown(text: str) -> str:
    """Strip Reddit web UI boilerplate from extracted markdown (mirror tier):
    avatars, community icons, navigation remnants, floating vote counts and
    duplicate links."""
    if not text:
        return text
    # Community icon embeds and avatars
    text = re.sub(
        r'\[!\[[^\]]*\]\([^\)]*(?:communityIcon|redditmedia\.com|thumbs\.redditmedia\.com)[^)]*\)\s*',
        '[', text, flags=re.IGNORECASE,
    )
    text = re.sub(
        r'!\[[^\]]*\]\([^\)]*(?:communityIcon|emoji\.redditmedia\.com|styles\.redditmedia\.com)[^)]*\)',
        '', text, flags=re.IGNORECASE,
    )
    text = re.sub(r'\[!\[[^\]]*avatar\]\([^\)]+\)\]\([^\)]+\)', '', text, flags=re.IGNORECASE)
    text = re.sub(r'!\[[^\]]*avatar[^\]]*\]\([^\)]+\)', '', text, flags=re.IGNORECASE)

    boilerplate = [
        r"Skip to main content\s*",
        r"Open menu\s*",
        r"Advertise on Reddit\s*",
        r"Open chat\s*",
        r"Create post\s*",
        r"Open inbox\s*",
        r"Expand user menu\s*",
        r"Open profile menu\s*",
        r"Get your post the attention it deserves\s*",
        r"Close Repost Nudge Dialog\s*",
        r"Repost into other communities and help your post get seen by more people\.?\s*",
        r"Submit a report\s*",
        r"Report Submitted\s*",
        r"Open sort options\s*",
        r"Change post view\s*",
        r"Open navigation\s*",
        r"Go to Reddit Home\s*",
        r"\[Sign Up\]\([^\)]+\)Sign up for Reddit\s*",
        r"\[Log In\]\([^\)]+\)Log in to Reddit\s*",
        r"Open settings menu\s*",
        r"View more comments\s*",
        r"Card Compact Community highlights\s*",
        r"Top Best Hot New Top Rising Today Now Today This Week This Month This Year All Time\s*",
        r"\b\d+\s*votes\s*•\s*\d+\s*comments\b",
    ]
    for b in boilerplate:
        text = re.sub(b, '', text, flags=re.IGNORECASE)

    # Lone floating vote counts on their own lines
    text = re.sub(r'(?<=\n)\s*\d+(?:\.\d+)?[kK]\s*(?=\n|\Z)', '', text)

    # Duplicate consecutive links from card headers + titles
    text = re.sub(
        r'(\[[^\]]+\]\([^)]+\))\s*\n+(?:---\s*\n+)?(?:\s*\[r/[^\]]+\]\([^)]+\)\s*\n+)?\1',
        r'\1', text,
    )

    lines = text.splitlines()
    header = lines[0] if lines and lines[0].startswith("#") else ""
    rest = "\n".join(lines[1:]) if header else text
    rest = re.sub(r"^(?:\s*---\s*\n)+", "", rest)
    rest = re.sub(r"\n{3,}", "\n\n", rest).strip()
    return f"{header}\n\n{rest}" if header else rest


def normalize_reddit_url(url: str) -> str:
    """Normalize Reddit URLs (old.reddit, sh.reddit, new.reddit, direct
    ``.json`` endpoints) to canonical ``https://www.reddit.com/...`` URLs."""
    if not url:
        return url
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if host in REDDIT_HOSTS:
            path = parsed.path or "/"
            if path.endswith(".json"):
                path = path[:-5]
            canonical = f"https://www.reddit.com{path}"
            if parsed.query:
                canonical += f"?{parsed.query}"
            return canonical
    except ValueError:
        pass
    return url


# ---------------------------------------------------------------------------
# Tier 1: Arctic Shift archive API.
# ---------------------------------------------------------------------------

async def _arctic_get(
    client: httpx.AsyncClient, path: str, params: Dict[str, Any]
) -> Optional[Any]:
    """GET an Arctic Shift endpoint; returns the parsed ``data`` payload.

    The archive is a free service with occasional 5xx hiccups ("the
    database needs to warm up"), so one retry is spent on server errors.
    Returns None on any failure: every tier must degrade to None, never
    raise into the extract flow."""
    url = f"{ARCTIC_SHIFT_BASE}{path}"
    for attempt in (1, 2):
        try:
            resp = await client.get(url, params=params)
        except httpx.HTTPError as exc:
            logger.debug("Arctic Shift request failed (%s): %s", path, exc)
            return None
        if resp.status_code == 200:
            try:
                payload = resp.json()
            except ValueError:
                return None
            if not isinstance(payload, dict):
                return None
            return payload.get("data")
        if resp.status_code in (500, 502, 503, 504) and attempt == 1:
            logger.debug(
                "Arctic Shift %s answered HTTP %d; retrying once",
                path, resp.status_code,
            )
            continue
        logger.debug("Arctic Shift %s answered HTTP %d", path, resp.status_code)
        return None
    return None


async def _fetch_arctic_thread(
    client: httpx.AsyncClient, post_id: str, original_url: str
) -> Optional[Dict[str, Any]]:
    """Archive tier for a thread permalink: post metadata + comment tree."""
    post_data = await _arctic_get(client, "/api/posts/ids", {"ids": post_id})
    if not post_data:
        # Not archived (yet): fall through to the live tiers.
        logger.debug("Arctic Shift has no post %s for %s", post_id, original_url)
        return None
    post = post_data[0]
    tree = await _arctic_get(
        client, "/api/comments/tree",
        {"link_id": f"t3_{post_id}", "limit": 9999},
    )
    if tree is None:
        return None
    raw_json = arctic_shift_to_reddit_json(post, tree)
    try:
        markdown_content, title = parse_reddit_json(raw_json)
    except ValueError:
        return None
    if not markdown_content:
        return None
    logger.info(
        "Arctic Shift served thread %s (%d comment nodes)", post_id, len(tree)
    )
    return {
        "title": title,
        "content": markdown_content,
        "raw_content": markdown_content,
        "method": "reddit+arctic",
    }


async def _fetch_arctic_listing(
    client: httpx.AsyncClient, target: RedditTarget, original_url: str
) -> Optional[Dict[str, Any]]:
    """Archive tier for listings: newest archived posts of a subreddit,
    user, or keyword search."""
    params: Dict[str, Any] = {
        "limit": _ARCTIC_LISTING_LIMIT,
        "sort": "desc",
    }
    if target.subreddit:
        params["subreddit"] = target.subreddit
    elif target.author:
        params["author"] = target.author
    elif target.query:
        params["query"] = target.query
    else:
        # Front-page listings (/hot, /new, ...) have no archive scope.
        return None
    rows = await _arctic_get(client, "/api/posts/search", params)
    if not rows:
        # Empty or failed: let the live tiers try.
        return None
    children = [
        {"kind": "t3", "data": row} for row in rows if isinstance(row, dict)
    ]
    if not children:
        return None
    raw_json = {"kind": "Listing", "data": {"children": children}}
    try:
        markdown_content, title = parse_reddit_json(raw_json)
    except ValueError:
        return None
    if not markdown_content:
        return None
    logger.info(
        "Arctic Shift served %d archived post(s) for %s",
        len(children), original_url,
    )
    return {
        "title": title,
        "content": markdown_content,
        "raw_content": markdown_content,
        "method": "reddit+arctic",
    }


# ---------------------------------------------------------------------------
# Tier 2: official Reddit .json endpoint.
# ---------------------------------------------------------------------------

def _build_json_url(target: RedditTarget) -> str:
    """Build the official .json URL for a target. The host is always
    www.reddit.com; the path and query come from the classified target."""
    path = target.path.rstrip("/")
    if not path.endswith(".json"):
        path += ".json"
    parts = ["raw_json=1"]
    if "/comments/" in path:
        parts.extend(["limit=100", "depth=10"])
    elif "search" in path:
        if target.query_string:
            parts.append(target.query_string)
        if "type=" not in target.query_string:
            parts.append("type=link")
    elif target.query_string:
        parts.append(target.query_string)
    return f"https://www.reddit.com{path}?{'&'.join(parts)}"


async def _fetch_reddit_json(
    client: httpx.AsyncClient, target: RedditTarget, original_url: str
) -> Optional[Dict[str, Any]]:
    """Official .json tier. Returns a result (possibly a status notice) or
    None to fall through. Block signals (403/429, challenge page) start a
    cooldown so the endpoint is not hammered."""
    if _json_cooldown.active():
        return None
    json_url = _build_json_url(target)
    headers = {
        "User-Agent": _DESKTOP_UA,
        "Accept": "application/json",
        "Accept-Language": "en-US,en;q=0.9",
    }
    await _json_throttle.acquire()
    try:
        resp = await client.get(json_url, headers=headers, follow_redirects=True)
    except httpx.HTTPError as exc:
        logger.debug("Reddit .json request failed for %s: %s", original_url, exc)
        return None

    if resp.status_code in (403, 429):
        logger.warning(
            "Reddit .json blocked (HTTP %d) for %s; cooling down %.0fs",
            resp.status_code, original_url, _JSON_COOLDOWN_SECONDS,
        )
        _json_cooldown.trigger(_JSON_COOLDOWN_SECONDS)
        return None
    if resp.status_code == 404:
        return make_reddit_status_result(
            _sub_label(target), "not_found", method="reddit+not_found"
        )
    if resp.status_code != 200 or not resp.text:
        return None

    # Lazy import: app.extract imports this module at load time.
    from .extract import _extract_title, looks_like_challenge

    resp_title = _extract_title(resp.text) if resp.text else ""
    if looks_like_challenge(resp.text, resp_title):
        # Reddit's logged-out gate: HTTP 200 with a "prove your humanity"
        # page instead of JSON. Same treatment as 403/429.
        logger.warning(
            "Reddit .json answered a challenge page for %s; cooling down",
            original_url,
        )
        _json_cooldown.trigger(_JSON_COOLDOWN_SECONDS)
        return None

    try:
        data = resp.json()
    except ValueError:
        logger.warning(
            "Reddit .json returned unparseable content for %s", original_url
        )
        return None

    if isinstance(data, dict):
        err = data.get("error")
        reason = str(data.get("reason", "")).lower()
        msg = data.get("message")
        sub_name = _sub_label(target)
        if reason in ("private", "banned", "quarantined", "gold_only") or err in (403, "403"):
            return make_reddit_status_result(
                sub_name,
                reason if reason in ("private", "banned") else "restricted",
                details=msg,
                method="reddit+forbidden",
            )
        if err in (404, "404", "Not Found") or reason == "not_found":
            return make_reddit_status_result(
                sub_name, "not_found", details=msg, method="reddit+not_found"
            )
        if (
            data.get("kind") == "Listing"
            and not data.get("data", {}).get("children")
            and target.subreddit
        ):
            # Empty listing for a specific subreddit: it does not exist.
            return make_reddit_status_result(
                sub_name, "not_found", method="reddit+not_found"
            )

    try:
        markdown_content, title = parse_reddit_json(data)
    except ValueError:
        logger.warning(
            "Reddit .json returned unparseable content for %s", original_url
        )
        return None
    if not markdown_content:
        return None
    return {
        "title": title,
        "content": markdown_content,
        "raw_content": markdown_content,
        "method": "reddit+json",
    }


# ---------------------------------------------------------------------------
# Tier 3: optional redlib/libredb mirror.
# ---------------------------------------------------------------------------

_MIRROR_NOT_FOUND_MARKERS = (
    "subreddit not found",
    "community not found",
    "user not found",
    "page not found",
    "this community does not exist",
    "this community doesn't exist",
    "post not found",
)


async def _fetch_mirror(
    client: httpx.AsyncClient,
    mirror_base: str,
    target: RedditTarget,
    original_url: str,
    config: Any,
) -> Optional[Dict[str, Any]]:
    """Mirror tier: fetch the same page from a redlib/libredb instance and
    convert it with the regular markdown pipeline."""
    parsed = urlparse(original_url)
    path = target.path.replace("/.json", "/")
    if path.endswith(".json"):
        path = path[:-5]
    # Redlib thread pages 403 unless the slash between subreddit and
    # "comments" is percent-encoded (redlib-org/redlib#591).
    if "/comments/" in path:
        path = path.replace("/comments/", "%2fcomments/", 1)
    mirror = mirror_base.strip().rstrip("/")
    if not mirror.startswith(("http://", "https://")):
        mirror = f"https://{mirror}"
    url = f"{mirror}{path}"
    if parsed.query:
        url += f"?{parsed.query}"

    headers = {
        "User-Agent": _DESKTOP_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    try:
        resp = await client.get(url, headers=headers, follow_redirects=True)
    except httpx.HTTPError as exc:
        logger.debug("Reddit mirror request failed for %s: %s", original_url, exc)
        return None

    sub_name = _sub_label(target)
    if resp.status_code == 404:
        return make_reddit_status_result(
            sub_name, "not_found", method="reddit+not_found"
        )
    if resp.status_code == 403:
        return make_reddit_status_result(
            sub_name, "private", method="reddit+forbidden"
        )
    if resp.status_code != 200 or not resp.text:
        return None

    html = resp.text
    lower = html.lower()
    if "private community" in lower or "this community is private" in lower:
        return make_reddit_status_result(
            sub_name, "private", method="reddit+forbidden"
        )
    if "community has been banned" in lower or "subreddit is banned" in lower:
        return make_reddit_status_result(
            sub_name, "banned", method="reddit+forbidden"
        )
    if any(marker in lower for marker in _MIRROR_NOT_FOUND_MARKERS):
        return make_reddit_status_result(
            sub_name, "not_found", method="reddit+not_found"
        )

    # Lazy import: app.extract imports this module at load time.
    from .extract import _extract_title, _to_output

    html = strip_reddit_ads_from_html(html)
    content, raw_content = _to_output(
        html,
        "markdown",
        False,
        False,
        config.extract.max_content_chars,
        config.extract.raw_content_markdown,
    )
    content = clean_reddit_markdown(content)
    if not content or looks_like_challenge_page(content):
        return None
    title = _extract_title(resp.text) or sub_name
    return {
        "title": title,
        "content": content,
        "raw_content": raw_content,
        "method": "reddit+mirror",
    }


def looks_like_challenge_page(content: str) -> bool:
    """Cheap block signals for mirror HTML already converted to text."""
    lowered = content.lower()
    return (
        "verifying your browser" in lowered
        or "anubis" in lowered
        or "log in to use old reddit" in lowered
    ) or len(content) <= 100


# ---------------------------------------------------------------------------
# Orchestration.
# ---------------------------------------------------------------------------

async def try_reddit_extract(
    config: Any,
    url: str,
    timeout: Optional[int] = None,
    *,
    client: Optional[httpx.AsyncClient] = None,
) -> Optional[Dict[str, Any]]:
    """Try the browserless Reddit tiers for ``url``.

    Returns a result dict (``{title, content, raw_content, method}``) when a
    tier served the page, or None when every enabled tier declined and the
    caller should fall through to the regular extract flow. Never raises.

    ``client`` injects an httpx client for tests; otherwise one is created
    per call with the tightest tier timeout.
    """
    reddit_config = getattr(config, "reddit", None)
    if reddit_config is None or not getattr(reddit_config, "enabled", False):
        return None
    target = parse_reddit_url(url)
    if target is None or target.kind == "other":
        return None

    base_timeout = timeout or getattr(config.extract, "timeout", 30)
    owns_client = client is None
    if client is None:
        client = httpx.AsyncClient(timeout=min(base_timeout, _ARCTIC_TIMEOUT))
    try:
        # Tier 1: Arctic Shift archive (threads and listings).
        if getattr(reddit_config, "arctic_shift", False):
            if target.kind == "thread" and target.post_id:
                result = await _fetch_arctic_thread(client, target.post_id, url)
                if result is not None:
                    return result
            elif target.kind == "listing":
                result = await _fetch_arctic_listing(client, target, url)
                if result is not None:
                    return result

        # Tier 2: official .json endpoint (live, but usually blocked).
        if getattr(reddit_config, "json_api", False):
            result = await _fetch_reddit_json(client, target, url)
            if result is not None:
                return result

        # Tier 3: optional mirror.
        mirror = getattr(reddit_config, "mirror", None)
        if mirror:
            result = await _fetch_mirror(client, mirror, target, url, config)
            if result is not None:
                return result

        return None
    except Exception as exc:  # noqa: BLE001 - the provider must never break extraction
        logger.debug("Reddit provider failed for %s: %s", url, exc)
        return None
    finally:
        if owns_client:
            await _quiet_aclose(client)


async def _quiet_aclose(client: httpx.AsyncClient) -> None:
    try:
        await client.aclose()
    except Exception:  # noqa: BLE001
        pass