"""Unit tests for app/links.py: document-wide + scoring link extraction.

Offline fixtures only: no network. The scoring function is validated
against the live pages probed 2026-12-26 (nypost -> 15 real articles,
score 9; arstechnica -> 15, score 6-8; github repo -> marketing nav,
score 5, acceptable for a non-index page).
"""
import unittest
from unittest.mock import patch

from app.links import _score, extract_page_links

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

    def test_card_uses_heading_over_preview_and_duplicate_image(self):
        html = """<a href="/article/123456"><img alt="A much longer description of the scene"></a>
        <a href="/article/123456" aria-label="Wrong label"><span>12 hrs ago</span>
        <h2>Economic <em>outlook</em></h2><p>Preview goes here</p></a>"""
        self.assertEqual(extract_page_links(html, "https://example.org/")[0]["text"], "Economic outlook")

    def test_label_fallbacks(self):
        for attrs, children, expected in (
            ('aria-label="Accessible title"', "Text", "Accessible title"),
            ("", "<span>First</span><span>Second</span>", "First Second"),
            ("", '<img alt="Image description">', "Image description"),
            ("", "A" * 195 + " anotherword", "A" * 195),
        ):
            html = f'<a href="/article/123456" {attrs}>{children}</a>'
            self.assertEqual(extract_page_links(html, "https://example.org/")[0]["text"], expected)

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
        self.assertEqual(len(res), 10)

    def test_bad_html_never_raises(self):
        self.assertEqual(extract_page_links("", "https://example.com/"), [])
        self.assertEqual(extract_page_links("<html><body", "https://example.com/"), [])
        self.assertEqual(extract_page_links("<html></html>", "https://example.com/"), [])


class TestFileLinkScoring(unittest.TestCase):
    """Files rank below articles, but never vanish when nothing else does
    (the NPR player case vs. the GitHub release-page case)."""

    NPR_HTML = (
        '<html><body>'
        '<a href="/2026/12/25/1234567/news/story-one">Real headline number one about something that happened</a>'
        '<a href="/2026/12/25/1234568/news/story-two">Real headline number two about something that happened</a>'
        '<a href="/podstreams/1089908/mp3/ep1.mp3">Download Episode One</a>'
        '<a href="/podstreams/1089908/mp3/ep2.mp3">Download Episode Two</a>'
        '<a href="/images/logo.png">Logo</a>'
        '</body></html>'
    )

    RELEASE_HTML = (
        '<html><body>'
        '<a href="/f/o/releases/download/v1.2.0/app.dmg">Download the DMG</a>'
        '<a href="/f/o/releases/download/v1.2.0/app.zip">Download the ZIP</a>'
        '<a href="/f/o/releases/download/v1.2.0/app.tar.gz">Source code (tar.gz)</a>'
        '</body></html>'
    )

    def test_articles_outrank_media_files(self):
        res = extract_page_links(self.NPR_HTML, "https://www.npr.org")
        urls = [r["url"] for r in res]
        self.assertTrue(urls)
        self.assertFalse(any(u.endswith((".mp3", ".png")) for u in urls),
                         "media files must not crowd out articles")
        self.assertEqual(len(urls), 2)

    def test_release_tag_survives_navigation_filter(self):
        url = "https://github.com/fupzlito/forage/releases/tag/v1.0.0"
        html = f'<a href="{url}">Forage release version 1.0.0</a><a href="/tag/python">Python</a>'
        self.assertEqual([link["url"] for link in extract_page_links(html, url)], [url])

    def test_release_assets_survive_without_article_peers(self):
        res = extract_page_links(self.RELEASE_HTML, "https://github.com/")
        names = sorted(r["url"].rsplit("/", 1)[-1] for r in res)
        self.assertEqual(names, ["app.dmg", "app.tar.gz", "app.zip"])

    @patch("app.links.check_url", return_value=None)
    def test_courlan_rejection_only_salvages_documents_and_release_assets(self, _check):
        rejected = ["/article/123456", "/files/index.html", "/releases/tag/v1", "/foo?download=1", "/logo.png"]
        accepted = ["/report.PDF", "/bundle.tar.gz", "/org/repo/releases/download/v1/linux-arm64"]
        for path in rejected + accepted:
            with self.subTest(path=path):
                html = f'<a href="{path}">A long descriptive label for a candidate link</a>'
                results = extract_page_links(html, "https://example.org/", min_score=-100)
                self.assertEqual(bool(results), path in accepted)

    def test_document_pages_keep_their_pdf(self):
        html = ('<html><body><a href="/wp-content/uploads/report.pdf"'
                '>Quarterly report (PDF)</a></body></html>')
        res = extract_page_links(html, "https://example.com/")
        self.assertEqual([r["url"] for r in res],
                         ["https://example.com/wp-content/uploads/report.pdf"])

    def test_nav_only_page_stays_empty(self):
        # Fallback is file-only: nav/marketing junk is still not surfaced.
        html = ('<html><body><a href="/category/news/">US News</a>'
                '<a href="/about/">About us</a>'
                '<a href="/newsletter/">Sign up for our newsletter</a>'
                '</body></html>')
        self.assertEqual(extract_page_links(html, "https://example.com/"), [])

    def test_release_scores_above_plain_download(self):
        release = "https://github.com/f/o/releases/download/v1/app.tar.gz"
        plain = "https://files.example.com/assets/app.tar.gz"
        self.assertGreater(_score(release, "Source code (tar.gz)")[0],
                           _score(plain, "Source code (tar.gz)")[0])

    def test_media_ext_scores_worse_than_document(self):
        self.assertLess(
            _score("https://e.com/p/x.mp3", "Download Episode One")[0],
            _score("https://e.com/whitepaper.pdf", "Whitepaper: the state of self-hosting")[0],
        )


if __name__ == "__main__":
    unittest.main()
