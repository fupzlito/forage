"""Exercise normalization and the JSON request together, without network access."""
import unittest
from unittest.mock import AsyncMock, patch

from app import extract
from app.config import ForageConfig
from app.reddit import normalize_reddit_url


class TestRedditRouting(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.config = ForageConfig.from_dict({"extract": {
            "reddit_browser_fallback": False,
            "domain_overrides": {"reddit.com": {"force_render": True}},
        }}, "test")
        self.enterContext(patch.object(extract, "_throttle_reddit_request", AsyncMock()))
        self.enterContext(patch.object(extract, "_is_reddit_json_on_cooldown", return_value=False))
        self.request = self.enterContext(patch.object(
            extract, "_reddit_json_request", return_value=(200, {"kind": "Listing", "data": {"children": []}})
        ))

    async def fetch(self, path, cookies=None):
        return await extract._try_reddit_extract(
            self.config, normalize_reddit_url("https://old.reddit.com" + path), 8, cookies=cookies
        )

    async def test_json_destinations(self):
        for path, expected in (
            ("/r/python/hot.json?limit=10", "/r/python.json?limit=10&raw_json=1"),
            ("/r/python/hot/", "/r/python.json?raw_json=1"),
            ("/r/python.json", "/r/python.json?raw_json=1"),
            ("/r/python/new.json", "/r/python/new.json?raw_json=1"),
            ("/r/python/rising/", "/r/python/rising.json?raw_json=1"),
            ("/r/python/top/?t=week", "/r/python/top.json?t=week&raw_json=1"),
            ("/top/", "/top.json?raw_json=1"),
            ("/r/new/comments/abc/hot.json", "/r/new/comments/abc/hot.json?raw_json=1&limit=100&depth=20"),
            ("/user/hot/", "/user/hot.json?raw_json=1"),
        ):
            with self.subTest(path=path):
                self.request.reset_mock()
                result = await self.fetch(path, {"reddit_session": "x"})
                self.assertEqual(result["method"], "reddit+json")
                self.request.assert_called_once()
                url, agent, headers, _ = self.request.call_args.args
                self.assertEqual(url, "https://www.reddit.com" + expected)
                self.assertEqual(agent, "chrome131")
                self.assertEqual(headers["Cookie"], "reddit_session=x")

    def test_browser_keeps_hot_sort(self):
        self.assertEqual(normalize_reddit_url("https://old.reddit.com/r/python/hot.json?limit=5"),
                         "https://www.reddit.com/r/python/hot?limit=5")

    async def test_skip_search_and_logged_out_json(self):
        for path in ("/search?q=test", "/r/python/search.json?q=test", "/r/python/search/"):
            self.assertIsNone(await self.fetch(path, {"reddit_session": "x"}))
        self.assertIsNone(await self.fetch("/r/python/new"))
        self.request.assert_not_called()

    async def test_disabled_fallback_stops_before_static_or_browser(self):
        pool = AsyncMock()
        with patch.object(extract, "_is_ssrf_safe", return_value=True), \
             patch.object(extract, "fetch_static", return_value=("blocked", 403, {}, "text/html")) as static:
            result = await extract.extract_url(self.config, pool, "https://www.reddit.com/r/python/")
        self.assertIn("disabled", result["error"])
        static.assert_not_awaited()
        pool.render.assert_not_awaited()

    async def test_unrelated_hostname_still_uses_static(self):
        with patch.object(extract, "_is_ssrf_safe", return_value=True), \
             patch.object(extract, "_try_arctic_shift_extract", return_value=None) as archive, \
             patch.object(extract, "_extract_document", return_value=None), \
             patch.object(extract, "fetch_static", return_value=("body", 200, {}, "text/markdown")) as static:
            await extract.extract_url(self.config, AsyncMock(), "https://example.org/comments/abc123/?site=reddit.com")
        archive.assert_not_awaited()
        static.assert_awaited_once()
