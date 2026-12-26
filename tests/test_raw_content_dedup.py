"""raw_content dedup: never bill the same text twice (extract.py)."""

import unittest

from app.extract import _collapse_raw_content, _raw_content_redundant, clamp_output


class TestRawContentRedundant(unittest.TestCase):
    def test_identical_is_redundant(self):
        text = "# Title\n\n" + "body text. " * 50
        self.assertTrue(_raw_content_redundant(text, text))

    def test_trailing_whitespace_is_redundant(self):
        self.assertTrue(_raw_content_redundant("# T\n\nbody\n\n", "# T\n\nbody"))

    def test_few_chars_difference_is_redundant(self):
        content = "paragraph. " * 200
        self.assertTrue(_raw_content_redundant(content + " tail", content))

    def test_raw_html_is_not_redundant(self):
        content = "# Title\n\nBody text."
        raw = "<html><head><title>Title</title></head><body><h1>Title</h1></body></html>" + "x" * 100
        self.assertFalse(_raw_content_redundant(raw, content))

    def test_different_length_far_apart_is_not_redundant(self):
        self.assertFalse(_raw_content_redundant("a" * 100 + "b" * 900, "a" * 1000))

    def test_same_length_different_early_is_not_redundant(self):
        self.assertFalse(_raw_content_redundant("y" + "x" * 499, "x" * 500))

    def test_empty_sides_are_redundant(self):
        self.assertTrue(_raw_content_redundant("", "content"))
        self.assertTrue(_raw_content_redundant("raw", ""))


class TestCollapseRawContent(unittest.TestCase):
    def test_mirror_dropped(self):
        res = _collapse_raw_content({"content": "same", "raw_content": "same"})
        self.assertNotIn("raw_content", res)

    def test_near_mirror_dropped(self):
        res = _collapse_raw_content({"content": "same", "raw_content": "same\n"})
        self.assertNotIn("raw_content", res)

    def test_materially_different_kept(self):
        res = _collapse_raw_content({
            "content": "# Article\n\nBody.",
            "raw_content": "<!DOCTYPE html><html><body>" + "d" * 200 + "</body></html>",
        })
        self.assertIn("raw_content", res)

    def test_empty_raw_dropped(self):
        res = _collapse_raw_content({"content": "body", "raw_content": ""})
        self.assertNotIn("raw_content", res)

    def test_missing_raw_left_alone(self):
        res = _collapse_raw_content({"content": "body"})
        self.assertNotIn("raw_content", res)


class TestClampOutput(unittest.TestCase):
    def test_truncation_marker_uses_content_total(self):
        res = clamp_output({"content": "x" * 7038}, 7000)
        self.assertIn("[TRUNCATED at 7,000 of 7,038 chars]", res["content"])

    def test_content_under_budget_untouched(self):
        res = {"content": "x" * 100}
        self.assertIs(clamp_output(res, 7000), res)

    def test_raw_content_clamped_too(self):
        res = {"content": "c" * 7038, "raw_content": "<p>" + "r" * 9000 + "</p>"}
        out = clamp_output(res, 7000)
        self.assertIn("[TRUNCATED at 7,000 of 7,038 chars]", out["content"])
        self.assertEqual(len(out["raw_content"]), 7000)

    def test_pure_no_mutation(self):
        res = {"content": "x" * 7038}
        clamp_output(res, 7000)
        self.assertEqual(len(res["content"]), 7038)

    def test_mirror_never_reaches_clamp(self):
        # The envelope collapses mirrors before clamp_output ever sees them;
        # clamping a collapsed result must not resurrect raw_content.
        res = _collapse_raw_content({"content": "x" * 7038, "raw_content": "x" * 7038})
        out = clamp_output(res, 7000)
        self.assertNotIn("raw_content", out)


if __name__ == "__main__":
    unittest.main()


class TestClampOutputMaxLinks(unittest.TestCase):
    def test_max_links_slices(self):
        res = {"content": "body", "links": [{"text": "a", "url": "https://e.com/a"}, {"text": "b", "url": "https://e.com/b"}, {"text": "c", "url": "https://e.com/c"}]}
        out = clamp_output(res, max_links=1)
        self.assertEqual(len(out["links"]), 1)
        self.assertEqual(out["links"][0]["url"], "https://e.com/a")

    def test_max_links_zero_omits(self):
        res = {"content": "body", "links": [{"text": "a", "url": "https://e.com/a"}]}
        out = clamp_output(res, max_links=0)
        self.assertNotIn("links", out)

    def test_max_links_none_untouched(self):
        res = {"content": "body", "links": [{"text": "a", "url": "https://e.com/a"}]}
        out = clamp_output(res, max_links=None)
        self.assertIn("links", out)
        self.assertIs(out, res)

    def test_max_chars_and_links_independent(self):
        res = {"content": "x" * 9000, "links": [{"text": "a", "url": "https://e.com/a"}, {"text": "b", "url": "https://e.com/b"}]}
        out = clamp_output(res, max_chars=100, max_links=1)
        self.assertIn("[TRUNCATED at 100 of 9,000 chars]", out["content"])
        self.assertEqual(len(out["links"]), 1)

    def test_pure_no_mutation(self):
        res = {"content": "body", "links": [{"text": "a", "url": "https://e.com/a"}]}
        clamp_output(res, max_links=0)
        self.assertIn("links", res)


class TestExtractCacheBug(unittest.TestCase):
    """Small-limit then large-limit: the cache must hold full content."""

    def test_small_then_large(self):
        # Simulate the REST handler: _extract_one_full fetches full content
        # (max_chars=None), caches it, and clamps per-request afterwards.
        full = {"content": "x" * 20000, "links": [{"text": str(i), "url": f"https://e.com/{i}"} for i in range(25)]}
        # First request: max_chars=2000, max_links=5 -> cached full, limited output
        small = clamp_output(full, max_chars=2000, max_links=5)
        self.assertEqual(len(small["content"]), 2000 + len("\n\n[TRUNCATED at 2,000 of 20,000 chars]"))
        self.assertEqual(len(small["links"]), 5)
        # Second request (cache hit): max_chars=20000, max_links=30 -> full
        large = clamp_output(full, max_chars=20000, max_links=30)
        self.assertEqual(large["content"], "x" * 20000)
        self.assertEqual(len(large["links"]), 25)
        # Original full dict untouched by either clamp
        self.assertEqual(full["content"], "x" * 20000)
        self.assertEqual(len(full["links"]), 25)
