"""Optional interoperability check. Install mcp==2.3.0 in the test environment."""
from importlib.metadata import PackageNotFoundError, version
import unittest
from unittest.mock import patch

from app.main import app


try:
    SDK_VERSION = version("mcp")
except PackageNotFoundError:
    SDK_VERSION = None


@unittest.skipUnless(SDK_VERSION == "2.3.0", "optional mcp==2.3.0 not installed")
class TestMCPClient(unittest.IsolatedAsyncioTestCase):
    async def test_open_webui_client(self):
        import httpx2
        from mcp import Client
        from mcp.client.streamable_http import streamable_http_client

        transport = httpx2.ASGITransport(app=app)
        with patch("app.searxng.get_live_available_engines", return_value=[]), \
             patch("app.mcp.extract_url", return_value={"url": "https://example.org/", "content": "Hello"}):
            async with httpx2.AsyncClient(transport=transport) as http:
                endpoint = streamable_http_client("http://testserver/mcp", http_client=http)
                async with Client(endpoint) as client:
                    tools = await client.list_tools()
                    self.assertIn("web_extract", [tool.name for tool in tools.tools])
                    result = await client.call_tool("web_extract", {"urls": ["https://example.org/"]})
                    self.assertIn("Hello", result.content[0].text)
