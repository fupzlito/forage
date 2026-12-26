"""Offline index page with separate navigation, card headings and previews."""
import unittest
from unittest.mock import AsyncMock, patch

from app.config import ForageConfig
from app.extract import extract_url, _to_output

INDEX = """
<nav><a href="/article/123456">Explore all the news from this region</a></nav>
<div role="navigation">Watch Live</div><form role="search">Site search</form>
<header><h1>World</h1></header>
<a href="/news/articles/alpha"><h2>A headline about the economy</h2><p>Preview text.</p></a>
<figure><img alt="Harbour" src="/harbour.jpg"><figcaption>City docks</figcaption></figure>
"""


class TestReadability(unittest.IsolatedAsyncioTestCase):
    async def test_navigation_cannot_reappear_as_ranked_links(self):
        config = ForageConfig.from_dict({}, "test")
        pool = AsyncMock()
        pool.render.return_value = {"title": "World", "content": INDEX}
        with patch("app.extract._is_ssrf_safe", return_value=True):
            result = await extract_url(config, pool, "https://www.bbc.com/news/world",
                                       force_render=True, engine="readability")
        self.assertEqual(result["method"], "browser+readability")
        for noise in ("Explore all", "Watch Live", "Site search", "123456"):
            self.assertNotIn(noise, result["content"])
            self.assertNotIn(noise, str(result.get("links")))
        for text in ("World", "Preview text.", "Harbour", "City docks"):
            self.assertIn(text, result["content"])

    def test_raw_html_and_full_text_unchanged(self):
        self.assertEqual(_to_output(INDEX, "html", True, True, 5000, False)[0], INDEX)
        full, raw = _to_output(INDEX, "markdown", True, False, 5000, False)
        self.assertIn("Watch Live", full)
        self.assertEqual(raw, INDEX)
        self.assertEqual(_to_output(INDEX, "markdown", True, True, 5000, False)[1], INDEX)
