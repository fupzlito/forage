import asyncio
import unittest

from app import main as main_mod


class TestRedditHealth(unittest.TestCase):
    def test_not_configured_without_cookies(self):
        # Default load has no reddit cookies -> not_configured, no network.
        main_mod._reddit_probe_cache.clear()
        info = asyncio.run(main_mod._reddit_health())
        self.assertEqual(info["status"], "not_configured")
        self.assertIsNone(info["latency_ms"])


if __name__ == "__main__":
    unittest.main()
