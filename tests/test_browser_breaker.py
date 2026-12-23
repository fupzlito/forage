"""Browser pool circuit breaker: fail fast while the pool is thrashing."""

import time
import unittest
from collections import deque

from app.browser import BrowserPool


def _bare_pool() -> BrowserPool:
    pool = BrowserPool.__new__(BrowserPool)
    pool._render_fail_stamps = deque()
    pool._browser_open_until = 0.0
    return pool


class BrowserBreakerTest(unittest.TestCase):
    def test_breaker_stays_closed_below_limit(self):
        pool = _bare_pool()
        for _ in range(BrowserPool._FAIL_LIMIT - 1):
            pool._record_render_failure()
        self.assertIsNone(pool._browser_breaker_fastfail())

    def test_breaker_opens_at_limit_and_fast_fails(self):
        pool = _bare_pool()
        for _ in range(BrowserPool._FAIL_LIMIT):
            pool._record_render_failure()
        msg = pool._browser_breaker_fastfail()
        self.assertIsNotNone(msg)
        self.assertIn("unhealthy", msg)

    def test_breaker_half_open_after_cooldown(self):
        pool = _bare_pool()
        for _ in range(BrowserPool._FAIL_LIMIT):
            pool._record_render_failure()
        # Cooldown elapsed: one probe render is allowed through.
        pool._browser_open_until = time.monotonic() - 1.0
        self.assertIsNone(pool._browser_breaker_fastfail())
        self.assertEqual(len(pool._render_fail_stamps), 0)

    def test_old_failures_age_out_of_window(self):
        pool = _bare_pool()
        for _ in range(BrowserPool._FAIL_LIMIT):
            pool._record_render_failure()
        # Age every stamp past the window: the breaker must close again.
        pool._render_fail_stamps = deque(
            time.monotonic() - (BrowserPool._FAIL_WINDOW + 1) for _ in range(BrowserPool._FAIL_LIMIT)
        )
        pool._browser_open_until = 0.0
        self.assertIsNone(pool._browser_breaker_fastfail())


if __name__ == "__main__":
    unittest.main()