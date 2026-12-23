"""Tests for the Flaresolverr integration (app/solver.py)."""

import unittest
from unittest.mock import AsyncMock, Mock, patch

from app.solver import _endpoint, try_flaresolverr


def _config(url="", timeout=25):
    cfg = Mock()
    cfg.browser = Mock(flaresolverr_url=url, flaresolverr_timeout=timeout)
    return cfg


class _FakeResponse:
    def __init__(self, status_code=200, json_data=None):
        self.status_code = status_code
        self._json = json_data

    def json(self):
        if self._json is None:
            raise ValueError("no json")
        return self._json


class _FakeClient:
    """Async context manager standing in for httpx.AsyncClient."""

    def __init__(self, response=None, exc=None):
        self._response = response
        self._exc = exc
        self.posted = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, json=None):
        self.posted.append((url, json))
        if self._exc is not None:
            raise self._exc
        return self._response


class TestEndpointNormalization(unittest.TestCase):
    def test_appends_v1(self):
        self.assertEqual(_endpoint("http://flaresolverr:8191"), "http://flaresolverr:8191/v1")

    def test_does_not_double_v1(self):
        self.assertEqual(_endpoint("http://host:8191/v1"), "http://host:8191/v1")

    def test_strips_trailing_slash(self):
        self.assertEqual(_endpoint("http://host:8191/"), "http://host:8191/v1")


class TestTryFlaresolverr(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # The circuit-breaker state is module-global; keep tests independent.
        from app import solver
        solver.reset_breaker()

    async def test_disabled_returns_none_without_http(self):
        result = await try_flaresolverr(_config(url=""), "https://example.com")
        self.assertIsNone(result)

    async def test_solved_returns_html(self):
        client = _FakeClient(_FakeResponse(200, {
            "status": "ok",
            "solution": {"response": "<html>solved</html>", "status": 200},
        }))
        with patch("app.solver.httpx.AsyncClient", return_value=client):
            result = await try_flaresolverr(_config(url="http://flr:8191"), "https://example.com")
        self.assertEqual(result, "<html>solved</html>")
        # The request went to the /v1 endpoint with request.get.
        url, payload = client.posted[0]
        self.assertEqual(url, "http://flr:8191/v1")
        self.assertEqual(payload["cmd"], "request.get")
        self.assertEqual(payload["url"], "https://example.com")

    async def test_non_ok_status_returns_none(self):
        client = _FakeClient(_FakeResponse(200, {"status": "fail", "message": "unsupported"}))
        with patch("app.solver.httpx.AsyncClient", return_value=client):
            result = await try_flaresolverr(_config(url="http://flr:8191"), "https://example.com")
        self.assertIsNone(result)

    async def test_http_error_returns_none(self):
        import httpx
        client = _FakeClient(exc=httpx.ConnectError("refused"))
        with patch("app.solver.httpx.AsyncClient", return_value=client):
            result = await try_flaresolverr(_config(url="http://flr:8191"), "https://example.com")
        self.assertIsNone(result)

    async def test_non_200_returns_none(self):
        client = _FakeClient(_FakeResponse(500))
        with patch("app.solver.httpx.AsyncClient", return_value=client):
            result = await try_flaresolverr(_config(url="http://flr:8191"), "https://example.com")
        self.assertIsNone(result)

    async def test_breaker_skips_offers_after_repeated_failures(self):
        # A crashed Flaresolverr must stop collecting one solver timeout per
        # URL: after the threshold, offers are skipped until the cooldown.
        import httpx
        client = _FakeClient(exc=httpx.ConnectError("refused"))
        with patch("app.solver.httpx.AsyncClient", return_value=client):
            for _ in range(3):
                await try_flaresolverr(_config(url="http://flr:8191"), "https://example.com")
            result = await try_flaresolverr(_config(url="http://flr:8191"), "https://example.com")
        self.assertIsNone(result)
        self.assertEqual(len(client.posted), 3)

    async def test_max_timeout_scales_with_request_timeout(self):
        client = _FakeClient(_FakeResponse(200, {"status": "ok", "solution": {"response": "<html/>"}}))
        with patch("app.solver.httpx.AsyncClient", return_value=client):
            await try_flaresolverr(_config(url="http://flr:8191", timeout=25), "https://example.com", timeout=10)
        _, payload = client.posted[0]
        self.assertEqual(payload["maxTimeout"], 10000)


if __name__ == "__main__":
    unittest.main()