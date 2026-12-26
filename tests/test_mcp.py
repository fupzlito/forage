"""Unit tests for MCP protocol and OpenAI API tools endpoints."""

import dataclasses
import json
import unittest
import asyncio
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app.config import ForageConfig
from app.main import app, config


class TestMCPAndOpenAIEndpoints(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    def test_mcp_initialize(self):
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {},
        }
        response = self.client.post("/mcp", json=payload)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["id"], 1)
        self.assertIn("serverInfo", data["result"])
        self.assertEqual(data["result"]["serverInfo"]["name"], "forage")

    def test_mcp_tools_list(self):
        # youtube_search is registered only when an API key is configured.
        config_with_key = dataclasses.replace(
            config, youtube=dataclasses.replace(config.youtube, api_key="TEST_KEY")
        )
        with patch.object(app.state, "config", config_with_key):
            payload = {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/list",
                "params": {},
            }
            response = self.client.post("/mcp", json=payload)
            self.assertEqual(response.status_code, 200)
            data = response.json()
            tools = data["result"]["tools"]
            tool_names = [t["name"] for t in tools]
            self.assertIn("web_search", tool_names)
            self.assertIn("web_extract", tool_names)
            self.assertIn("youtube_search", tool_names)

        # Ensure POST /mcp/sse also works seamlessly
        response_sse_post = self.client.post("/mcp/sse", json=payload)
        self.assertEqual(response_sse_post.status_code, 200)
        self.assertEqual(response_sse_post.json()["id"], 2)

    def test_mcp_sse_queue_routing(self):
        from starlette.requests import Request
        from app.mcp import mcp_sse, _sse_sessions

        async def flow():
            req = Request({"type": "http", "scheme": "http", "server": ("testserver", 80),
                           "headers": [(b"accept", b"text/event-stream")], "path": "/mcp/sse",
                           "root_path": "/proxy", "query_string": b"api_key=example"})
            resp = await mcp_sse(req)
            self.assertEqual(resp.media_type, "text/event-stream")
            stream = resp.body_iterator
            first = await anext(stream)
            self.assertTrue(first.startswith("event: endpoint\ndata: /proxy/mcp/messages?"))
            self.assertIn("api_key=example", first)
            sid = first.split("session_id=")[1].strip()
            self.assertIn(sid, _sse_sessions)
            from httpx import ASGITransport, AsyncClient
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
                for i, path in enumerate(("/mcp/messages", "/mcp", "/mcp/sse")):
                    payload = {"jsonrpc": "2.0", "id": i, "method": "ping"}
                    ack = await client.post(path, params={"session_id": sid}, json=payload)
                    self.assertEqual((ack.status_code, ack.content), (202, b""))
                    event = await asyncio.wait_for(anext(stream), 2)
                    self.assertTrue(event.startswith("event: message"))
                    self.assertEqual(json.loads(event.split("data: ")[1])["id"], i)
                await stream.aclose()
                self.assertNotIn(sid, _sse_sessions)
                stale = await client.post("/mcp/messages", params={"session_id": sid}, json=payload)
                self.assertEqual(stale.status_code, 404)

        asyncio.run(flow())

    def test_streamable_handshake(self):
        for version in ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25", "future"):
            result = self.client.post("/mcp", json={
                "jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": version}
            })
            self.assertEqual(result.json()["result"]["protocolVersion"],
                             version if version != "future" else "2025-11-25")
            self.assertNotIn("mcp-session-id", result.headers)
        versioned = {"MCP-Protocol-Version": "2025-11-25", "Accept": "text/event-stream"}
        self.assertEqual(self.client.get("/mcp", headers=versioned).status_code, 405)
        self.assertEqual(self.client.post("/mcp", headers={"MCP-Protocol-Version": "2026-07-28"},
                         json={"jsonrpc": "2.0", "id": 1, "method": "server/discover"}).status_code, 400)

    @patch("app.mcp.execute_tool_call")
    def test_notifications_never_reply_or_invoke_tools(self, execute):
        for method in ("notifications/initialized", "notifications/cancelled", "notifications/custom", "tools/call"):
            ack = self.client.post("/mcp", json={"jsonrpc": "2.0", "method": method})
            self.assertEqual((ack.status_code, ack.content), (202, b""))
        execute.assert_not_called()

    def test_mcp_bad_inputs_and_origins(self):
        import os
        ping = {"jsonrpc": "2.0", "method": "ping", "id": "one"}
        with patch.dict(os.environ, {"FORAGE_MCP_ALLOWED_ORIGINS": "https://ui.example.org"}):
            for path in ("/mcp", "/mcp/sse", "/mcp/messages"):
                rejected = self.client.post(path, json=ping, headers={"Origin": "https://other.example.org"})
                self.assertEqual(rejected.status_code, 403)
            self.assertEqual(self.client.post("/mcp", json=ping, headers={"Origin": "https://ui.example.org"}).status_code, 200)
        self.assertEqual(self.client.post("/mcp", content=b"{").json()["error"]["code"], -32700)
        for body in ([], 1, {}, {"method": "ping", "id": 1}):
            self.assertEqual(self.client.post("/mcp", json=body).json()["error"]["code"], -32600)
        bad = self.client.post("/mcp", json={**ping, "params": []})
        self.assertEqual(bad.json()["error"]["code"], -32602)

    @patch("app.mcp.extract_url", new_callable=AsyncMock)
    def test_reddit_markdown_cites_thread_once(self, fetch):
        from app.reddit import parse_reddit_json
        thread = "https://www.reddit.com/r/LocalLLaMA/comments/abc123/story/"
        target = "https://example.org/model"
        post = {"title": target, "url": target, "subreddit_name_prefixed": "r/LocalLLaMA",
                "author": "example", "selftext": "Original body.", "num_comments": 1}
        content, title = parse_reddit_json([{"data": {"children": [{"data": post}]}}])
        fetch.return_value = {"method": "reddit+json", "url": thread, "title": title,
                              "content": content, "citation": f"[Source: {target}]({thread})"}
        rpc = {"jsonrpc": "2.0", "method": "tools/call", "id": 1,
               "params": {"name": "web_extract", "arguments": {"urls": [thread]}}}
        result = self.client.post("/mcp", json=rpc).json()["result"]
        text = result["content"][0]["text"]
        self.assertIn("[1] reddit.com | reddit+json", text)
        self.assertIn(f"CITE AS: [r/LocalLLaMA]({thread})", text)
        self.assertEqual(text.count(thread), 1)
        self.assertEqual(text.count(target), 1)
        self.assertNotIn("---", text)
        self.assertIn("Original body.", text)
        self.assertEqual(fetch.return_value["content"], content)
        self.assertIn("**Link**:", content)

    def test_preserve_distinct_link_and_body(self):
        from app.mcp import _format_extract_block
        body = "Body with **Link**: [example](https://example.org)\n\n---\n\n## Comments"
        link = "https://example.org/model"
        item = {"url": "https://reddit.com/r/test/comments/123456/", "title": "Model",
                "method": "reddit+arctic", "content": f"# Model\n\n**Subreddit**: r/test\n\n**Link**: [{link}]({link})\n\n{body}"}
        text = _format_extract_block(item, 1, config)
        self.assertEqual(text.count(link), 1)
        self.assertTrue(text.endswith(body))
        self.assertNotIn("TITLE:", text)

    @patch("app.mcp.search_searxng")
    def test_mcp_tools_call_search(self, mock_search):
        mock_search.return_value = {
            "success": True,
            "results": [
                {
                    "title": "Search Title",
                    "domain": "example.com",
                    "url": "https://example.com",
                    "snippet": "Example snippet",
                    "citation": "[Example](https://example.com)",
                    "position": 1,
                }
            ],
            "searched_at": "2026-08-25 00:00:00 UTC",
        }
        payload = {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "web_search", "arguments": {"query": "test query"}},
        }
        response = self.client.post("/mcp", json=payload)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertFalse(data["result"]["isError"])
        text = data["result"]["content"][0]["text"]
        self.assertIn("Search Title", text)
        mock_search.assert_called_once()
        _, kwargs = mock_search.call_args
        self.assertEqual(kwargs.get("limit"), config.search.default_limit)

    def test_v1_tools_list(self):
        # youtube_search is registered only when an API key is configured.
        config_with_key = dataclasses.replace(
            config, youtube=dataclasses.replace(config.youtube, api_key="TEST_KEY")
        )
        with patch.object(app.state, "config", config_with_key):
            response = self.client.get("/v1/tools")
            self.assertEqual(response.status_code, 200)
            data = response.json()
            self.assertIn("tools", data)
            names = [t["function"]["name"] for t in data["tools"]]
            self.assertIn("web_search", names)
            self.assertIn("web_extract", names)
            self.assertIn("youtube_search", names)

    def test_openapi_schema(self):
        response = self.client.get("/openapi.json")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        search_op = data["paths"]["/search"]["post"]
        extract_op = data["paths"]["/extract"]["post"]
        youtube_op = data["paths"]["/v1/youtube/search"]["post"]
        self.assertEqual(search_op["operationId"], "web_search")
        self.assertEqual(extract_op["operationId"], "web_extract")
        self.assertEqual(youtube_op["operationId"], "youtube_search")
        self.assertEqual(youtube_op["summary"], "YouTube Search")
        self.assertIn("Search the web via SearXNG", search_op["description"])
        self.assertIn("CITATION RULES", search_op["description"])
        self.assertIn("Fetch and extract clean markdown", extract_op["description"])
        self.assertIn("Search YouTube videos", youtube_op["description"])
        self.assertIn("CITATION RULES", extract_op["description"])


    def test_extract_schema_max_tracks_config(self):
        body = self.client.get("/openapi.json").json()
        # The field is Optional, so the schema is {anyOf: [{type, maximum, minimum}, null]}.
        any_of = body["components"]["schemas"]["ExtractRequest"]["properties"]["max_chars"]["anyOf"]
        opts = [opt for opt in any_of if "maximum" in opt]
        self.assertEqual(len(opts), 1)
        self.assertEqual(opts[0]["maximum"], config.extract.max_content_chars)
    def test_youtube_dispatch_gates_on_key(self):
        import app.mcp as mc
        # Load config as-is. If no yt key is set by the environment we expect the guard to fire.
        if config.youtube.enabled:
            self.skipTest("youtube key is configured; guard would not fire")
        pool = None  # guard path returns before touching the pool
        result = asyncio.run(mc.execute_tool_call("youtube_search", {"query": "x"}, config, pool))
        self.assertEqual(result, {"error": "youtube_search requires an API key"})

    @patch("app.mcp.extract_url", new_callable=AsyncMock)
    def test_mcp_tools_call_extract_require_max_chars(self, mock_extract):
        mock_extract.return_value = {
            "position": 1,
            "domain": "example.com",
            "url": "https://example.com",
            "title": "Example",
            "content": "A" * 5000,
            "citation": "[Example](https://example.com)",
            "method": "static",
            "extracted_at": "2026-08-25 03:00:00 UTC",
        }

        # 1. require_max_chars is True, but max_chars omitted -> error
        cfg_req = ForageConfig.from_dict({"extract": {"require_max_chars": True}}, source_path="test")
        with patch("app.mcp._get_config_and_pool", return_value=(cfg_req, None)):
            payload = {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "web_extract", "arguments": {"urls": ["https://example.com"]}},
            }
            resp = self.client.post("/mcp", json=payload)
            data = resp.json()
            self.assertTrue(data["result"]["isError"])
            self.assertIn("Missing required parameter 'max_chars'", data["result"]["content"][0]["text"])

        # 2. require_max_chars is True, max_chars supplied -> succeeds and truncates
        with patch("app.mcp._get_config_and_pool", return_value=(cfg_req, None)):
            payload = {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "web_extract", "arguments": {"urls": ["https://example.com"], "max_chars": 1000}},
            }
            resp = self.client.post("/mcp", json=payload)
            data = resp.json()
            self.assertFalse(data["result"]["isError"])
            text = data["result"]["content"][0]["text"]
            self.assertIn("[TRUNCATED at 1,000 of 5,000 chars]", text)

    @patch("app.mcp.extract_url", new_callable=AsyncMock)
    def test_v1_chat_completions_streaming(self, mock_extract):
        mock_extract.return_value = {
            "position": 1,
            "domain": "example.com",
            "url": "https://example.com",
            "title": "Example",
            "content": "Example page content here.",
            "citation": "[Example](https://example.com)",
            "method": "static",
        }

        # 1. Non-streaming request
        payload = {
            "model": "web_extract",
            "messages": [{"role": "user", "content": "https://example.com"}],
            "stream": False,
        }
        resp = self.client.post("/v1/chat/completions", json=payload)
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["object"], "chat.completion")
        self.assertIn("Example page content here.", data["choices"][0]["message"]["content"])

        # 2. Streaming request
        payload["stream"] = True
        resp = self.client.post("/v1/chat/completions", json=payload)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/event-stream", resp.headers["content-type"])
        body = resp.text
        self.assertIn("chat.completion.chunk", body)
        self.assertIn("Example page content here.", body)
        self.assertIn("data: [DONE]", body)

    @patch("app.mcp.extract_url", new_callable=AsyncMock)
    def test_v1_tools_call_streaming(self, mock_extract):
        mock_extract.return_value = {
            "position": 1,
            "domain": "example.com",
            "url": "https://example.com",
            "title": "Example",
            "content": "Example page content here.",
            "citation": "[Example](https://example.com)",
            "method": "static",
        }
        payload = {
            "name": "web_extract",
            "arguments": {"urls": ["https://example.com"]},
            "stream": True,
        }
        resp = self.client.post("/v1/tools/call", json=payload)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/event-stream", resp.headers["content-type"])
        self.assertIn("Example page content here.", resp.text)
        self.assertIn("data: [DONE]", resp.text)

    def test_mcp_auth_enforcement(self):
        """Verify MCP & OpenAI endpoints enforce authentication when auth.enabled is True."""
        from dataclasses import replace
        auth_config = replace(config, auth=replace(config.auth, enabled=True))

        with patch("app.mcp.load_api_keys", return_value=["test-secret-key"]), \
             patch("app.main.api_keys", ["test-secret-key"]), \
             patch("app.main.load_api_keys", return_value=["test-secret-key"]):
            app.state.config = auth_config

            # 1. Unauthenticated -> 401
            resp = self.client.get("/v1/tools")
            self.assertEqual(resp.status_code, 401)

            resp = self.client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            self.assertEqual(resp.status_code, 401)

            # 2. Bearer token auth -> 200
            resp = self.client.get("/v1/tools", headers={"Authorization": "Bearer test-secret-key"})
            self.assertEqual(resp.status_code, 200)

            # 3. X-API-Key header -> 200
            resp = self.client.get("/v1/tools", headers={"X-API-Key": "test-secret-key"})
            self.assertEqual(resp.status_code, 200)

            # 4. Query param token -> 200
            resp = self.client.get("/v1/tools?api_key=test-secret-key")
            self.assertEqual(resp.status_code, 200)

            # Reset config back to unauthenticated
            app.state.config = config


if __name__ == "__main__":
    unittest.main()
