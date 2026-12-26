"""Unit tests for app/links.py: document-wide + scoring link extraction.

Offline fixtures only: no network. The scoring function is validated
against the live pages probed 2026-12-26 (nypost -> 15 real articles,
score 9; arstechnica -> 15, score 6-8; github repo -> marketing nav,
score 5, acceptable for a non-index page).
"""
import unittest

from app.links import extract_page_links

FIXTURE = """<!DOCTYPE html>
<html><head><title>Example News</title></head><body>
<nav><a href="/category/news/">US News</a> <a href="/category/tech/">Tech</a></nav>
<main>
  <a href="/2026/12/25/us-news/bryan-kohberger-was-creepy">Bryan Kohberger creeped out detectives grilling him about the murders he committed</a>
  <a href="/2026/12/25/lifestyle/why-fed-up-moms-are-quiet-quitting-christmas">Mrs. Claus has left the building, and so have thousands of mothers who fed up with Christmas</a>
  <a href="/sponsored-why-longer-lifecycles-not-bigger-budgets">Why longer lifecycles, not bigger budgets, are the answer to runaway costs</a>
  <a href="/article/1234567-real-story">A detailed story about a real event that happened in the city</a>
  <a href="https://example.com/about/">About us</a>
  <a href="#content">Skip to content</a>
  <a href="javascript:void(0)">JS link</a>
  <a href="/2026/12/25/us-news/bryan-kohberger-was-creepy">Short</a>
</main>
</body></html>"""


class TestExtractPageLinks(unittest.TestCase):
    def test_returns_ranked_date_links_first(self):
        res = extract_page_links(FIXTURE, "https://example.com/")
        self.assertTrue(res)
        urls = [r["url"] for r in res]
        self.assertIn("https://example.com/2026/12/25/us-news/bryan-kohberger-was-creepy", urls)
        # A dated, long anchor should rank first (sponsored/nav below it).
        self.assertIn("2026/12/25", urls[0])

    def test_dedup_keeps_longest_anchor(self):
        res = extract_page_links(FIXTURE, "https://example.com/")
        matches = [r for r in res if "bryan-kohberger" in r["url"]]
        self.assertEqual(len(matches), 1)
        self.assertTrue(len(matches[0]["text"]) > 20)

    def test_nav_and_anchor_fragment_dropped(self):
        res = extract_page_links(FIXTURE, "https://example.com/")
        urls = [r["url"] for r in res]
        self.assertFalse(any("/category/" in u for u in urls))
        self.assertFalse(any("javascript" in u for u in urls))
        self.assertFalse(any(u.endswith("#content") for u in urls))

    def test_cap_respected(self):
        html = "".join(
            f'<a href="/2026/12/25/us-news/story-{i}-with-a-very-long-detailed-title">{i} story about a real event that happened in the city</a>'
            for i in range(30)
        )
        res = extract_page_links(f"<html>{html}</html>", "https://example.com/")
        self.assertLessEqual(len(res), 15)

    def test_bad_html_never_raises(self):
        self.assertEqual(extract_page_links("", "https://example.com/"), [])
        self.assertEqual(extract_page_links("<html><body", "https://example.com/"), [])
        self.assertEqual(extract_page_links("<html></html>", "https://example.com/"), [])


if __name__ == "__main__":
    unittest.main()
