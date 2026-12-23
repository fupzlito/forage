"""Integration tests for the extract.py hooks: the Reddit provider and the
Flaresolverr challenge path. The network-touching helpers (ensure_allowed,
_extract_document, fetch_static, try_reddit_extract, try_flaresolverr) are
patched at their app.extract binding; the browser pool is a Mock."""

import unittest
from dataclasses import replace
from unittest.mock import AsyncMock, Mock, patch

from app.config import load_config
from app.extract import extract_url

MISSING_CONFIG = "/nonexistent/forage-test-config.yaml"

LONG_TEXT = "The quick brown fox jumps over the lazy dog. " * 12  # > 200 chars

CLEAN_HTML = (
    "<html><head><title>Real Page</title></head><body><main>"
    + LONG_TEXT
    + "</main></body></html>"
)
CHALLENGE_HTML = (
    "<html><head><title>Whoops</title></head>"
    "<body class='cf-challenge'>Verifying...</body></html>"
)


def _pool(render_result=CLEAN_HTML):
    pool = Mock()
    pool.render = AsyncMock(return_value=render_result)
    pool.render_with_solver = AsyncMock(return_value=None)
    return pool


class ExtractHookTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.config = load_config(MISSING_CONFIG)
        # No DNS, no document probing, no reddit HTTP in these tests.
        patcher = patch("app.extract.ensure_allowed", new=AsyncMock())
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch("app.extract._extract_document", new=AsyncMock(return_value=None))
        patcher.start()
        self.addCleanup(patcher.stop)

    def _config_with_solver(self, url="http://flr:8191"):
        """Config copy with the remote solver enabled (dataclasses are frozen)."""
        return replace(
            self.config,
            browser=replace(self.config.browser, flaresolverr_url=url),
        )

    async def test_reddit_provider_result_short_circuits(self):
        reddit_result = {
            "title": "Archived", "content": "C", "raw_content": "C",
            "method": "reddit+arctic",
        }
        with patch("app.extract.try_reddit_extract", new=AsyncMock(return_value=reddit_result)) as reddit, \
             patch("app.extract.fetch_static", new=AsyncMock()) as fetch:
            url = "https://www.reddit.com/r/x/comments/1abc23d/t/"
            result = await extract_url(self.config, _pool(), url)
        self.assertEqual(result["method"], "reddit+arctic")
        self.assertEqual(result["url"], url)
        reddit.assert_awaited_once()
        fetch.assert_not_awaited()

    async def test_reddit_provider_decline_falls_through(self):
        with patch("app.extract.try_reddit_extract", new=AsyncMock(return_value=None)), \
             patch("app.extract.fetch_static", new=AsyncMock(return_value=(CLEAN_HTML, 200, "https://example.test/", "text/html"))) as fetch:
            url = "https://www.reddit.com/r/golang/"
            await extract_url(self.config, _pool(), url)
        fetch.assert_awaited_once()

    async def test_flaresolverr_clears_static_challenge(self):
        config = self._config_with_solver()
        with patch("app.extract.try_reddit_extract", new=AsyncMock(return_value=None)), \
             patch("app.extract.fetch_static", new=AsyncMock(return_value=(CHALLENGE_HTML, 200, "https://example.test/", "text/html"))), \
             patch("app.extract.try_flaresolverr", new=AsyncMock(return_value=CLEAN_HTML)) as fsr:
            pool = _pool()
            result = await extract_url(config, pool, "https://example.test/protected")
        self.assertEqual(result["method"], "flaresolverr")
        self.assertIn("Real Page", result["title"])
        fsr.assert_awaited_once()
        pool.render.assert_not_awaited()

    async def test_flaresolverr_disabled_goes_straight_to_browser(self):
        # Default config: flaresolverr_url is empty, so the solver is never
        # called and a static challenge page falls back to the browser.
        with patch("app.extract.try_reddit_extract", new=AsyncMock(return_value=None)), \
             patch("app.extract.fetch_static", new=AsyncMock(return_value=(CHALLENGE_HTML, 200, "https://example.test/", "text/html"))), \
             patch("app.extract.try_flaresolverr", new=AsyncMock()) as fsr:
            pool = _pool()
            result = await extract_url(self.config, pool, "https://example.test/protected")
        self.assertEqual(result["method"], "browser")
        fsr.assert_not_awaited()
        pool.render.assert_awaited_once()

    async def test_flaresolverr_after_browser_still_challenged(self):
        # Browser render returns a challenge page; the solver (configured)
        # clears it in the final block.
        config = self._config_with_solver()
        with patch("app.extract.try_reddit_extract", new=AsyncMock(return_value=None)), \
             patch("app.extract.try_flaresolverr", new=AsyncMock(return_value=CLEAN_HTML)) as fsr:
            pool = _pool(render_result=CHALLENGE_HTML)
            result = await extract_url(config, pool, "https://example.test/protected", force_render=True)
        self.assertEqual(result["method"], "flaresolverr")
        fsr.assert_awaited_once()

    async def test_flaresolverr_clears_http_403_before_browser(self):
        # 403/429: the solver gets the cheap offer first. A solved page
        # skips the local browser entirely (prod logs: the browser burned
        # 50s+ of goto timeouts before the solver finally cleared the page).
        config = self._config_with_solver()
        denied = (
            "<html><head><title>Denied</title></head><body>Access denied</body></html>",
            403,
            "https://example.test/",
            "text/html",
        )
        with patch("app.extract.try_reddit_extract", new=AsyncMock(return_value=None)), \
             patch("app.extract.fetch_static", new=AsyncMock(return_value=denied)), \
             patch("app.extract.try_flaresolverr", new=AsyncMock(return_value=CLEAN_HTML)) as fsr:
            pool = _pool()
            result = await extract_url(config, pool, "https://example.test/protected")
        self.assertEqual(result["method"], "flaresolverr")
        self.assertIn("Real Page", result["title"])
        fsr.assert_awaited_once()
        pool.render.assert_not_awaited()

    async def test_http_403_solver_failure_falls_back_to_browser(self):
        config = self._config_with_solver()
        denied = ("<html>denied</html>", 403, "https://example.test/", "text/html")
        with patch("app.extract.try_reddit_extract", new=AsyncMock(return_value=None)), \
             patch("app.extract.fetch_static", new=AsyncMock(return_value=denied)), \
             patch("app.extract.try_flaresolverr", new=AsyncMock(return_value=None)) as fsr:
            pool = _pool()
            result = await extract_url(config, pool, "https://example.test/protected")
        fsr.assert_awaited_once()
        pool.render.assert_awaited_once()
        self.assertEqual(result["method"], "browser")

    async def test_http_403_without_solver_goes_straight_to_browser(self):
        denied = ("<html>denied</html>", 403, "https://example.test/", "text/html")
        with patch("app.extract.try_reddit_extract", new=AsyncMock(return_value=None)), \
             patch("app.extract.fetch_static", new=AsyncMock(return_value=denied)), \
             patch("app.extract.try_flaresolverr", new=AsyncMock()) as fsr:
            pool = _pool()
            result = await extract_url(self.config, pool, "https://example.test/protected")
        fsr.assert_not_awaited()
        pool.render.assert_awaited_once()
        self.assertEqual(result["method"], "browser")

    async def test_flaresolverr_result_skips_density_browser_fallback(self):
        # The solver's page is final even when its text density looks thin:
        # the hybrid browser fallback must not re-render what the solver just
        # cleared (prod: 63s of browser burn after a 5.6s solve).
        config = self._config_with_solver()
        thin = (
            "<html><head><title>Index</title></head><body><main>"
            + LONG_TEXT
            + ("<!--pad-->" * 10_000)  # ~90 KB: the density check fires
            + "</main></body></html>"
        )
        with patch("app.extract.try_reddit_extract", new=AsyncMock(return_value=None)), \
             patch("app.extract.fetch_static", new=AsyncMock(return_value=(CHALLENGE_HTML, 200, "https://example.test/", "text/html"))), \
             patch("app.extract.try_flaresolverr", new=AsyncMock(return_value=thin)) as fsr:
            pool = _pool()
            result = await extract_url(config, pool, "https://example.test/index")
        self.assertEqual(result["method"], "flaresolverr")
        self.assertIsNone(result.get("error"))
        fsr.assert_awaited_once()
        pool.render.assert_not_awaited()
        self.assertIn("quick brown fox", result["content"])

    async def test_flaresolverr_tried_at_most_once(self):
        # Static challenge -> solver called once; if the browser path also
        # ends challenged, the solver is not called a second time.
        config = self._config_with_solver()
        with patch("app.extract.try_reddit_extract", new=AsyncMock(return_value=None)), \
             patch("app.extract.fetch_static", new=AsyncMock(return_value=(CHALLENGE_HTML, 200, "https://example.test/", "text/html"))), \
             patch("app.extract.try_flaresolverr", new=AsyncMock(return_value=None)) as fsr:
            pool = _pool(render_result=CHALLENGE_HTML)
            result = await extract_url(config, pool, "https://example.test/protected")
        fsr.assert_awaited_once()
        self.assertEqual(result.get("error"), "Blocked by anti-bot challenge (Cloudflare or similar)")


if __name__ == "__main__":
    unittest.main()