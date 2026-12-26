"""Per-call link and text limits across cache hits and streaming responses."""
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import main, mcp
from app.config import ForageConfig
from app.extract import clamp_output
from app.links import extract_page_links


class TestExtractLimits(unittest.TestCase):
    def setUp(self):
        self.url = "https://example.org/"
        config = ForageConfig.from_dict({"cache": {"enabled": True, "extract": {"enabled": True, "ttl": 60}}}, "test")
        self.enterContext(patch.object(main, "config", config))
        self.enterContext(patch.object(main, "extract_cache", main.TTLCache(max_entries=5)))
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)
        self.full = {
            "url": self.url, "title": "Index", "content": "x" * 2000,
            "links": [{"text": f"Headline-{i:02}", "url": self.url + str(i)} for i in range(30)],
        }
        self.fetch = self.enterContext(patch.object(mcp, "extract_url", return_value=self.full))

    def test_cache_keeps_full_result_after_small_request(self):
        first = self.client.post("/extract", json={"urls": [self.url], "max_chars": 500, "max_links": 0})
        self.assertEqual(first.headers["X-Forage-Cache"], "miss")
        small = first.json()["data"][0]
        self.assertNotIn("links", small)
        self.assertIn("TRUNCATED", small["content"])
        second = self.client.post("/extract", json={"urls": [self.url], "max_chars": 3000, "max_links": 30})
        self.assertEqual(second.headers["X-Forage-Cache"], "hit")
        self.assertEqual(second.json()["data"][0], self.full)
        self.assertEqual(len(second.json()["data"][0]["links"]), 30)
        self.assertEqual(len(second.json()["data"][0]["content"]), 2000)
        self.fetch.assert_awaited_once()

    def test_defaults_and_validation(self):
        res = self.client.post("/extract", json={"urls": [self.url]})
        self.assertEqual(len(res.json()["data"][0]["links"]), 10)
        for value in (-1, 31, True, 2.5):
            res = self.client.post("/extract", json={"urls": [self.url], "max_links": value})
            self.assertEqual(res.status_code, 422)

    def test_streams_and_tool_responses(self):
        for count in (0, 2):
            args = {"urls": [self.url], "max_links": count}
            chat = {"model": "web_extract", "messages": [{"role": "user", "content": self.url}], "max_links": count}
            for endpoint, body in (
                ("/extract", args),
                ("/v1/tools/call", {"name": "web_extract", "arguments": args}),
                ("/v1/chat/completions", chat),
            ):
                for stream in (False, True):
                    with self.subTest(endpoint=endpoint, stream=stream, count=count):
                        res = self.client.post(endpoint, json={**body, "stream": stream})
                        self.assertEqual(res.status_code, 200)
                        self.assertIn("xxx", res.text)
                        self.assertEqual("Headline-01" in res.text, count == 2)
                        self.assertNotIn("Headline-02", res.text)

    def test_raw_independent_of_short_content(self):
        original = {"content": "abc", "raw_content": "y" * 2000}
        self.assertEqual(len(clamp_output(original, 500)["raw_content"]), 500)
        self.assertEqual(len(original["raw_content"]), 2000)

    def test_anchor_length(self):
        links = extract_page_links(f'<a href="/article/123456">{"a" * 400}</a>', self.url)
        self.assertEqual(len(links[0]["text"]), 200)
