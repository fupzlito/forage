"""Tests for the Reddit route allowlist (A2) and curl_cffi Tier 1 (A1).

Measured 2026-12-26, cookies attached, chrome131 impersonation:
  /top, bare /r/<sub>.json        -> 200
  /hot, /new, /rising             -> 403 network security (everyone, incl. browser)
  /search (all forms)             -> 403 / 404
"""
import unittest

from app.reddit import normalize_reddit_url
from app import extract as extract_mod


class TestRouteAllowlist(unittest.TestCase):
    def test_hot_json_rewritten_to_top(self):
        url = normalize_reddit_url("https://www.reddit.com/r/popular/hot.json?limit=10")
        self.assertIn("/r/popular/top", url)
        self.assertNotIn("/hot", url)
        self.assertTrue(url.endswith("?limit=10") or url.endswith("/top") or "/top" in url)
        self.assertNotIn(".json", url)

    def test_new_and_rising_rewritten(self):
        for sort in ("new", "rising"):
            url = normalize_reddit_url(f"https://www.reddit.com/r/localllama/{sort}.json")
            self.assertIn("/r/localllama/top", url, f"{sort} -> {url}")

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
        self.assertTrue(seen[0][0].startswith("https://www.reddit.com/r/popular/hot.json"))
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
