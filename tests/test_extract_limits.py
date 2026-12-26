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

    def test_cached_full_response_can_recover_links_after_truncation(self):
        self.full["content"] = "[First](/0/#intro)\n" + "x" * 600 + "\n[Second](/1)"
        self.full["links"] = self.full["links"][:2]
        args = {"urls": [self.url], "max_links": 1}
        full = self.client.post("/extract", json=args)
        self.assertNotIn("links", full.json()["data"][0])
        short = self.client.post("/extract", json={**args, "max_chars": 500})
        self.assertEqual(short.headers["X-Forage-Cache"], "hit")
        self.assertEqual(short.json()["data"][0]["links"], self.full["links"][1:])
        self.fetch.assert_awaited_once()
        self.assertEqual(len(self.full["links"]), 2)

    def test_visible_targets_and_distinct_queries(self):
        paths = ["article?id=1", "article?id=2", "story", "story-long", "file_(v1)", "other"]
        links = [{"text": path, "url": self.url + path} for path in paths]
        text = ("[One](/article/?id=1#top) <https://example.org/story-long/> "
                "[File](https://example.org/file_(v1)) https://example.org/other")
        result = clamp_output({"url": self.url, "content": text, "links": links}, None)
        self.assertEqual([link["text"] for link in result["links"]], ["article?id=2", "story"])
        cut = "[Title](https://example.org/story"
        self.assertEqual(clamp_output({"content": cut, "links": links}, None)["links"], links)

    def test_supplement_after_body_across_endpoints(self):
        self.full["content"] = "Visible story [Read](/0)"
        args = {"urls": [self.url], "max_links": 1}
        rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "web_extract", "arguments": args}}
        response = self.client.post("/mcp", json=rpc).json()["result"]["content"][0]["text"]
        self.assertLess(response.index("Visible story"), response.index("LINKS:"))
        self.assertIn("Headline-01", response)
        self.assertNotIn("Headline-00", response)
        self.assertNotIn("Headline-02", response)
        for endpoint, body in (("/extract", args), ("/v1/tools/call", rpc["params"]),
                               ("/v1/chat/completions", {"model": "web_extract", "max_links": 1,
                                                        "messages": [{"role": "user", "content": self.url}]})):
            res = self.client.post(endpoint, json={**body, "stream": True})
            self.assertIn("Headline-01", res.text)
            self.assertNotIn("Headline-00", res.text)
            self.assertNotIn("Headline-02", res.text)
