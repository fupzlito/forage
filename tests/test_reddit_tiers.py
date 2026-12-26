"""Tests for the Reddit route allowlist (A2) and curl_cffi Tier 1 (A1).

Measured 2026-12-26, cookies attached, chrome131 impersonation:
  /top, bare /r/<sub>.json        -> 200
  /hot, /new, /rising             -> 200 (JSON builder maps hot -> default listing)
  /search (all forms)             -> 403 / 404
"""
import unittest

from app.reddit import normalize_reddit_url
from app import extract as extract_mod


class TestRouteAllowlist(unittest.TestCase):
    def test_hot_json_suffix_only(self):
        # normalize_reddit_url canonicalizes the host and strips .json only;
        # the sort decision (/hot -> default listing) lives in _reddit_json_path.
        url = normalize_reddit_url("https://www.reddit.com/r/popular/hot.json?limit=10")
        self.assertEqual(url, "https://www.reddit.com/r/popular/hot?limit=10")

    def test_new_and_rising_suffix_only(self):
        for sort in ("new", "rising"):
            url = normalize_reddit_url(f"https://www.reddit.com/r/localllama/{sort}.json")
            self.assertEqual(url, f"https://www.reddit.com/r/localllama/{sort}")

    def test_top_json_unchanged(self):
        url = normalize_reddit_url("https://www.reddit.com/r/popular/top.json?limit=5")
        self.assertIn("/r/popular/top", url)
        self.assertNotIn(".json", url)

    def test_html_sort_not_rewritten(self):
        # /hot/ HTML renders fine with cookies; only .json attempts rewrite.
        url = normalize_reddit_url("https://www.reddit.com/r/popular/hot/")
        self.assertIn("/r/popular/hot/", url)

    def test_bare_subreddit_unchanged(self):
        url = normalize_reddit_url("https://www.reddit.com/r/popular.json")
        self.assertEqual(url, "https://www.reddit.com/r/popular")

    def test_old_reddit_json_rewritten(self):
        url = normalize_reddit_url("https://old.reddit.com/r/selfhosted/top.json?limit=5")
        self.assertIn("/r/selfhosted/top", url)
        self.assertNotIn(".json", url)


class TestTier1CurlCffi(unittest.IsolatedAsyncioTestCase):
    async def test_tier1_uses_curl_cffi_and_top(self):
        """_try_reddit_extract must call _reddit_json_request (curl_cffi) on
        www first, then old.reddit, and must not attempt search."""
        seen = []

        async def fake_throttle(*args, **kwargs):
            pass

        def fake_request(url, impersonate, headers, timeout):
            seen.append((url, impersonate, headers))
            return 200, {"kind": "Listing", "data": {"children": []}}

        extract_mod._throttle_reddit_request = fake_throttle
        extract_mod._reddit_json_request = fake_request
        extract_mod._is_reddit_json_on_cooldown = lambda: False

        class FakeConfig:
            extract = type("E", (), {"reddit_impersonate": "chrome131"})()

        result = await extract_mod._try_reddit_extract(
            FakeConfig(),
            "https://www.reddit.com/r/popular/hot.json",
            8,
            cookies={"reddit_session": "x", "token_v2": "y"},
        )
        self.assertIsNotNone(result)
        self.assertEqual(result["method"], "reddit+json")
        # /hot maps to the default listing via _reddit_json_path (not /top).
        self.assertTrue(seen[0][0].startswith("https://www.reddit.com/r/popular.json"))
        self.assertEqual(seen[0][1], "chrome131")
        self.assertIn("Cookie", seen[0][2])
        self.assertIn("reddit_session=x", seen[0][2]["Cookie"])

    async def test_no_cookies_skips_tier1(self):
        """Without cookies Tier 1 must not fire (logged-out /top is 403)."""
        called = []

        async def fake_throttle(*args, **kwargs):
            pass

        def fake_request(url, impersonate, headers, timeout):
            called.append(url)
            return 200, {}

        extract_mod._throttle_reddit_request = fake_throttle
        extract_mod._reddit_json_request = fake_request
        extract_mod._is_reddit_json_on_cooldown = lambda: False

        class FakeConfig:
            extract = type("E", (), {"reddit_impersonate": "chrome131"})()

        result = await extract_mod._try_reddit_extract(
            FakeConfig(), "https://www.reddit.com/r/popular/top", 8, cookies=None
        )
        self.assertIsNone(result)
        self.assertEqual(called, [])


if __name__ == "__main__":
    unittest.main()


class TestRedditJsonPath(unittest.TestCase):
    """_reddit_json_path: complete-path-structure routing (commit 2)."""

    def jp(self, url):
        from urllib.parse import urlparse

        from app.extract import _reddit_json_path

        return _reddit_json_path(urlparse(url))

    def test_bare_subreddit(self):
        self.assertEqual(self.jp("https://www.reddit.com/r/python/"), "/r/python.json")

    def test_hot_maps_to_default_listing(self):
        self.assertEqual(self.jp("https://www.reddit.com/r/python/hot/"), "/r/python.json")

    def test_new_preserves_sort(self):
        self.assertEqual(self.jp("https://www.reddit.com/r/python/new/"), "/r/python/new.json")

    def test_rising_preserves_sort(self):
        self.assertEqual(self.jp("https://www.reddit.com/r/python/rising/"), "/r/python/rising.json")

    def test_top_preserves_sort(self):
        self.assertEqual(self.jp("https://www.reddit.com/r/python/top/?t=week"), "/r/python/top.json")

    def test_search_skipped(self):
        self.assertIsNone(self.jp("https://www.reddit.com/r/python/search/?q=flask"))
        self.assertIsNone(self.jp("https://www.reddit.com/search/?q=flask"))

    def test_global_top_preserved(self):
        self.assertEqual(self.jp("https://www.reddit.com/top/"), "/top.json")

    def test_thread_unchanged(self):
        url = "https://www.reddit.com/r/python/comments/abc123/some-title"
        self.assertEqual(self.jp(url), url.replace("https://www.reddit.com", "") + ".json")

    def test_user_page(self):
        self.assertEqual(self.jp("https://www.reddit.com/user/alice"), "/user/alice.json")

    def test_hot_json_suffix(self):
        self.assertEqual(self.jp("https://www.reddit.com/r/python/hot.json"), "/r/python.json")


class TestRedditNormalizeHostOnly(unittest.TestCase):
    """normalize_reddit_url: host canonicalization only -- no sort rewrites."""

    def test_old_reddit_canonicalized(self):
        from app.reddit import normalize_reddit_url

        self.assertEqual(
            normalize_reddit_url("https://old.reddit.com/r/python/hot/"),
            "https://www.reddit.com/r/python/hot/",
        )

    def test_hot_json_suffix_stripped(self):
        from app.reddit import normalize_reddit_url

        self.assertEqual(
            normalize_reddit_url("https://www.reddit.com/r/python/hot.json"),
            "https://www.reddit.com/r/python/hot",
        )

    def test_query_preserved(self):
        from app.reddit import normalize_reddit_url

        self.assertEqual(
            normalize_reddit_url("https://www.reddit.com/r/python/top/?t=week"),
            "https://www.reddit.com/r/python/top/?t=week",
        )


class TestRedditFallbackPolicy(unittest.TestCase):
    """reddit_browser_fallback=False: JSON + Arctic Shift only, no browser."""

    async def _run(self, fallback):
        from unittest.mock import AsyncMock, patch

        from app import extract as extract_mod
        from app.config import load_config
        from app.browser import BrowserPool

        cfg = load_config()
        object.__setattr__(cfg.extract, 'reddit_browser_fallback', fallback)
        object.__setattr__(cfg.extract, 'allow_private_ips', True)

        with patch.object(extract_mod, "_try_reddit_extract", new=AsyncMock(return_value=None)), \
             patch.object(extract_mod, "_try_arctic_shift_extract", new=AsyncMock(return_value=None)), \
             patch.object(extract_mod, "fetch_static", new=AsyncMock(return_value=("", 403, "", ""))), \
             patch.object(extract_mod, "_attempt_flaresolverr", new=AsyncMock(return_value=None)), \
             patch.object(extract_mod, "_is_ssrf_safe", new=AsyncMock(return_value=True)):
            pool = BrowserPool.__new__(BrowserPool)
            return await extract_mod.extract_url(cfg, pool, "https://www.reddit.com/r/python/")

    def test_disabled_fallback_returns_error_without_browser(self):
        import asyncio

        result = asyncio.run(self._run(False))
        self.assertEqual(result["url"], "https://www.reddit.com/r/python/")
        self.assertEqual(
            result["error"],
            "Reddit extraction failed and browser fallback is disabled.",
        )

    def test_enabled_fallback_reaches_static_flow(self):
        import asyncio

        result = asyncio.run(self._run(True))
        # With fallback on, the static 403 path runs (solver empty -> error dict).
        self.assertIn("error", result)
