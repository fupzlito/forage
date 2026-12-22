"""Tests for the browserless Reddit provider (app/reddit.py).

Two groups:
- Pure helpers (parse/format/clean/normalize/adapter): no I/O.
- Tier orchestration (try_reddit_extract): the httpx client is injected, so
  every tier is exercised against canned responses without network access.
"""

import asyncio
import unittest
from unittest.mock import Mock

from app.reddit import (
    RedditTarget,
    arctic_shift_to_reddit_json,
    clean_reddit_markdown,
    extract_post_id_from_url,
    normalize_reddit_url,
    parse_reddit_json,
    parse_reddit_url,
    reset_reddit_state,
    try_reddit_extract,
)


def _config(**overrides):
    """A minimal config object exposing the attributes the provider reads."""
    reddit = {
        "enabled": True,
        "arctic_shift": True,
        "json_api": True,
        "mirror": None,
    }
    reddit.update(overrides.pop("reddit", {}))
    cfg = Mock()
    cfg.reddit = Mock(**reddit)
    cfg.extract = Mock(timeout=30, max_content_chars=100000, raw_content_markdown=True)
    for key, value in overrides.items():
        setattr(cfg, key, value)
    return cfg


class _Response:
    """Canned httpx response stand-in."""

    def __init__(self, status_code=200, json_data=None, text=None, url="https://www.reddit.com/"):
        self.status_code = status_code
        self._json = json_data
        self.text = text if text is not None else ("" if json_data is None else str(json_data))
        self.url = url

    def json(self):
        if self._json is None:
            raise ValueError("no json")
        return self._json


class _FakeClient:
    """httpx.AsyncClient stand-in that replays queued responses per URL.

    ``routes`` maps a substring of the request URL to a response (or list of
    responses consumed in order). Unmatched requests get a 404.
    """

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    async def get(self, url, **kwargs):
        self.calls.append(url)
        for needle, responses in self.routes.items():
            if needle in url:
                if isinstance(responses, list):
                    return responses.pop(0) if responses else _Response(404)
                return responses
        return _Response(404)

    async def aclose(self):
        pass


class TestParseRedditUrl(unittest.TestCase):
    def test_non_reddit_host_returns_none(self):
        self.assertIsNone(parse_reddit_url("https://example.com/r/x/comments/abc123/"))
        self.assertIsNone(parse_reddit_url("https://notreddit.com/"))

    def test_thread_permalink(self):
        t = parse_reddit_url("https://www.reddit.com/r/AskReddit/comments/1y9o2ei/what_is/")
        self.assertEqual(t.kind, "thread")
        self.assertEqual(t.post_id, "1y9o2ei")

    def test_subreddit_listing(self):
        t = parse_reddit_url("https://old.reddit.com/r/golang/")
        self.assertEqual(t.kind, "listing")
        self.assertEqual(t.subreddit, "golang")

    def test_user_listing(self):
        t = parse_reddit_url("https://www.reddit.com/user/spez/")
        self.assertEqual(t.kind, "listing")
        self.assertEqual(t.author, "spez")

    def test_search_listing(self):
        t = parse_reddit_url("https://www.reddit.com/search?q=golang&type=link")
        self.assertEqual(t.kind, "listing")
        self.assertEqual(t.query, "golang")

    def test_front_page_listing(self):
        t = parse_reddit_url("https://www.reddit.com/hot")
        self.assertEqual(t.kind, "listing")

    def test_other_reddit_url(self):
        # A wiki page or gallery is neither thread nor listing.
        t = parse_reddit_url("https://www.reddit.com/wiki/about/")
        self.assertEqual(t.kind, "other")


class TestPureHelpers(unittest.TestCase):
    def test_extract_post_id_from_url(self):
        self.assertEqual(extract_post_id_from_url("https://www.reddit.com/r/AskReddit/comments/1y9o2ei/what_is_one_thing/"), "1y9o2ei")
        self.assertEqual(extract_post_id_from_url("https://old.reddit.com/r/x/comments/abc123/title/"), "abc123")
        self.assertEqual(extract_post_id_from_url("https://www.reddit.com/comments/1tq9vxo/"), "1tq9vxo")
        self.assertEqual(extract_post_id_from_url("https://www.reddit.com/r/x/"), "")
        self.assertEqual(extract_post_id_from_url("https://www.reddit.com/search?q=x"), "")
        self.assertEqual(extract_post_id_from_url(""), "")

    def test_normalize_reddit_url(self):
        self.assertEqual(
            normalize_reddit_url("https://old.reddit.com/r/x/comments/abc/t/?x=1"),
            "https://www.reddit.com/r/x/comments/abc/t/?x=1",
        )
        self.assertEqual(
            normalize_reddit_url("https://sh.reddit.com/r/x/.json"),
            "https://www.reddit.com/r/x/",
        )
        # Non-reddit URLs pass through untouched.
        self.assertEqual(normalize_reddit_url("https://example.com/"), "https://example.com/")

    def test_parse_listing(self):
        listing = {
            "kind": "Listing",
            "data": {"children": [
                {"kind": "t3", "data": {
                    "title": "SpaceX Starship Launch Update",
                    "subreddit_name_prefixed": "r/SpaceX",
                    "author": "elon_fan", "score": 1500, "num_comments": 350,
                    "created_utc": 1723048291.0,
                    "selftext": "Flight 5 summary.",
                    "permalink": "/r/SpaceX/comments/abc/starship/",
                }},
            ]},
        }
        markdown, title = parse_reddit_json(listing)
        self.assertEqual(title, "r/SpaceX - Reddit Posts")
        self.assertIn("### [SpaceX Starship Launch Update](https://www.reddit.com/r/SpaceX/comments/abc/starship/)", markdown)
        self.assertIn("u/elon_fan", markdown)
        self.assertIn("**Score**: 1500", markdown)

    def test_parse_thread_with_comments(self):
        raw = [
            {"kind": "Listing", "data": {"children": [
                {"kind": "t3", "data": {
                    "title": "Test Reddit Post", "subreddit_name_prefixed": "r/testsub",
                    "author": "test_author", "score": 99, "num_comments": 2,
                    "created_utc": 1723048291.0,
                    "selftext": "This is a test post body content.",
                    "url": "https://www.reddit.com/r/testsub/comments/123/test/",
                }},
            ]}},
            {"kind": "Listing", "data": {"children": [
                {"kind": "t1", "data": {
                    "author": "commenter_one", "body": "Great post!", "score": 15,
                    "created_utc": 1723049500.0,
                    "replies": {"kind": "Listing", "data": {"children": [
                        {"kind": "t1", "data": {"author": "reply_user", "body": "I agree.", "score": 5, "created_utc": 1723050000.0}},
                    ]}},
                }},
            ]}},
        ]
        markdown, title = parse_reddit_json(raw)
        self.assertEqual(title, "Test Reddit Post")
        self.assertIn("u/commenter_one", markdown)
        self.assertIn("Great post!", markdown)
        self.assertIn("u/reply_user", markdown)
        self.assertIn("## Comments", markdown)

    def test_empty_list_raises(self):
        with self.assertRaises(ValueError):
            parse_reddit_json([])

    def test_clean_reddit_markdown(self):
        raw = (
            "# r/Baking\n\n"
            "Skip to main content Open menu Advertise on Reddit Open chat Create post Open sort options\n\n"
            "Change post view\n\nCard Compact Community highlights 15 votes \u2022 27 comments\n\n"
            "[Cake](https://reddit.com/r/Baking/comments/123/cake/)\n\n"
            "[![](https://styles.redditmedia.com/t5_2qx1h/styles/communityIcon_123.png)\nr/Baking](https://www.reddit.com/r/Baking/)\n\n"
            "[Cake](https://reddit.com/r/Baking/comments/123/cake/)\n"
        )
        cleaned = clean_reddit_markdown(raw)
        self.assertNotIn("Skip to main content", cleaned)
        self.assertNotIn("Open menu", cleaned)
        self.assertNotIn("Change post view", cleaned)
        self.assertNotIn("communityIcon_", cleaned)
        self.assertIn("[Cake](https://reddit.com/r/Baking/comments/123/cake/)", cleaned)

    def test_arctic_shift_to_reddit_json_shape(self):
        post = {
            "id": "1y9o2ei", "title": "Test thread",
            "subreddit_name_prefixed": "r/testsub", "author": "alice",
            "score": 10, "num_comments": 2, "created_utc": 1796083195,
            "selftext": "body text",
            "permalink": "/r/testsub/comments/1y9o2ei/test_thread/",
            "url": "https://www.reddit.com/r/testsub/comments/1y9o2ei/test_thread/",
        }
        tree = [
            {"kind": "t1", "data": {
                "id": "c1", "author": "bob", "body": "first comment", "score": 5,
                "created_utc": 1796083200,
                "replies": {"kind": "Listing", "data": {"children": [
                    {"kind": "t1", "data": {"id": "c2", "author": "carol", "body": "reply", "score": 1, "created_utc": 1796083300}},
                ]}},
            }},
            {"kind": "t1", "data": {"id": "c3", "author": "dave", "body": "second", "score": 2, "created_utc": 1796083400}},
        ]
        raw = arctic_shift_to_reddit_json(post, tree)
        self.assertIsInstance(raw, list)
        self.assertEqual(len(raw), 2)
        self.assertEqual(raw[0]["kind"], "Listing")
        self.assertEqual(raw[0]["data"]["children"][0]["kind"], "t3")
        self.assertEqual(raw[1]["data"]["children"][0]["kind"], "t1")
        content, title = parse_reddit_json(raw)
        self.assertEqual(title, "Test thread")
        self.assertIn("first comment", content)
        self.assertIn("reply", content)
        self.assertIn("second", content)


class TestTierOrchestration(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        reset_reddit_state()

    def tearDown(self):
        reset_reddit_state()

    async def test_disabled_provider_returns_none(self):
        cfg = _config(reddit={"enabled": False})
        result = await try_reddit_extract(cfg, "https://www.reddit.com/r/x/comments/1y9o2ei/t/", client=_FakeClient({}))
        self.assertIsNone(result)

    async def test_non_reddit_url_returns_none(self):
        cfg = _config()
        result = await try_reddit_extract(cfg, "https://example.com/", client=_FakeClient({}))
        self.assertIsNone(result)

    async def test_arctic_thread_served(self):
        cfg = _config()
        post = {"id": "1y9o2ei", "title": "Archived thread", "subreddit": "x",
                "author": "alice", "score": 5, "num_comments": 1,
                "created_utc": 1796083195, "selftext": "body",
                "permalink": "/r/x/comments/1y9o2ei/t/"}
        client = _FakeClient({
            "/api/posts/ids": _Response(200, {"data": [post]}),
            "/api/comments/tree": _Response(200, {"data": [
                {"kind": "t1", "data": {"author": "bob", "body": "hi", "score": 1, "created_utc": 1796083200}},
            ]}),
        })
        result = await try_reddit_extract(cfg, "https://www.reddit.com/r/x/comments/1y9o2ei/t/", client=client)
        self.assertIsNotNone(result)
        self.assertEqual(result["method"], "reddit+arctic")
        self.assertIn("Archived thread", result["title"])
        self.assertIn("hi", result["content"])

    async def test_arctic_disabled_falls_through(self):
        cfg = _config(reddit={"arctic_shift": False, "json_api": False})
        client = _FakeClient({})
        result = await try_reddit_extract(cfg, "https://www.reddit.com/r/x/comments/1y9o2ei/t/", client=client)
        self.assertIsNone(result)
        self.assertEqual(client.calls, [])

    async def test_arctic_listing_served(self):
        cfg = _config()
        rows = [{"id": "abc123", "title": "Post one", "subreddit": "golang",
                 "author": "dev", "score": 3, "num_comments": 0,
                 "created_utc": 1796083195, "selftext": "", "permalink": "/r/golang/comments/abc123/post_one/"}]
        client = _FakeClient({"/api/posts/search": _Response(200, {"data": rows})})
        result = await try_reddit_extract(cfg, "https://old.reddit.com/r/golang/", client=client)
        self.assertIsNotNone(result)
        self.assertEqual(result["method"], "reddit+arctic")
        self.assertIn("Post one", result["content"])

    async def test_json_tier_private_subreddit(self):
        cfg = _config(reddit={"arctic_shift": False})
        client = _FakeClient({
            "www.reddit.com": _Response(200, {"reason": "private", "message": "Forbidden", "error": 403}),
        })
        result = await try_reddit_extract(cfg, "https://www.reddit.com/r/locallama/top/?t=week", client=client)
        self.assertIsNotNone(result)
        self.assertEqual(result["method"], "reddit+forbidden")
        self.assertIn("Private Community", result["title"])

    async def test_json_tier_403_triggers_cooldown(self):
        cfg = _config(reddit={"arctic_shift": False})
        # First call: 403 -> cooldown. Second call: skipped (cooldown active).
        client = _FakeClient({"www.reddit.com": _Response(403, {"error": 403})})
        first = await try_reddit_extract(cfg, "https://www.reddit.com/r/x/comments/1y9o2ei/t/", client=client)
        self.assertIsNone(first)
        calls_after_first = len(client.calls)
        second = await try_reddit_extract(cfg, "https://www.reddit.com/r/y/comments/1y9o2ei/t/", client=client)
        self.assertIsNone(second)
        self.assertEqual(len(client.calls), calls_after_first)  # cooldown short-circuits

    async def test_all_tiers_decline_returns_none(self):
        cfg = _config(reddit={"arctic_shift": False, "json_api": False, "mirror": None})
        client = _FakeClient({})
        result = await try_reddit_extract(cfg, "https://www.reddit.com/r/x/", client=client)
        self.assertIsNone(result)


if __name__ == "__main__":
    unittest.main()