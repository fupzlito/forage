"""A challenged SERP is offered to Flaresolverr before the retry burn.

Prod logs (23/12/2026): every search paid Google's challenge retries
(~12s per attempt, up to 3) while a configured Flaresolverr sat idle;
the solver clears passive challenges in one HTTP call. The offer is
made once per engine URL, and a failed offer leaves the retry loop
exactly as before.
"""

import unittest
from unittest.mock import AsyncMock, patch

from app.serp import _fetch_engine

CHALLENGE_HTML = (
    "<html><head><title>x - Pesquisa Google</title></head>"
    "<body>Our systems have detected unusual traffic from your computer "
    "network.</body></html>"
)

SOLVED_HTML = (
    "<html><head><title>rust async - Pesquisa Google</title></head><body>"
    '<div class="MjjYud"><a href="/goto?url=CAES1"><h3>Async in depth | Tokio</h3></a>'
    "<cite>tokio.rs</cite><div class=\"VwiC3b\">snippet one</div></div>"
    '<div class="MjjYud"><a href="https://doc.rust-lang.org/book/ch17-00-async-await.html">'
    "<h3>Async and Await | The Rust Book</h3></a>"
    '<div class="VwiC3b">snippet two</div></div>'
    "<p>" + ("x" * 3000) + "</p>"
    "</body></html>"
)


class _Search:
    default_lang = "en"
    engines = ["google"]
    serp_timeout = 20
    resolve_urls = False


class _BrowserSearch:
    retries = 2
    retry_backoff = 0.0


class _BrowserCfg:
    search = _BrowserSearch()
    flaresolverr_url = "http://flr:8191"
    flaresolverr_timeout = 25


class _BrowserCfgNoSolver(_BrowserCfg):
    flaresolverr_url = ""


class _Config:
    search = _Search()
    browser = _BrowserCfg()


class _ConfigNoSolver:
    search = _Search()
    browser = _BrowserCfgNoSolver()


class _ChallengedBrowser:
    """Every render comes back as an anti-bot page."""

    mode = "local"
    engine = "playwright"

    def __init__(self):
        self.renders = 0

    async def render(self, *args, **kwargs):
        self.renders += 1
        return CHALLENGE_HTML


class SerpSolverTest(unittest.IsolatedAsyncioTestCase):
    async def test_challenge_is_offered_to_solver_and_results_returned(self):
        browser = _ChallengedBrowser()
        fsr = AsyncMock(return_value=SOLVED_HTML)
        with patch("app.serp.try_flaresolverr", fsr):
            out = await _fetch_engine(
                _Config(), browser, [None], "google", "rust async", 5, "en"
            )
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out.get("solver"), "flaresolverr")
        self.assertEqual(len(out["results"]), 2)
        # One challenged render, then the solver: no retry burn.
        self.assertEqual(browser.renders, 1)
        fsr.assert_awaited_once()
        # The solver budget is capped by the SERP timeout, not the solver's.
        self.assertEqual(fsr.await_args.kwargs.get("timeout"), 20)

    async def test_solver_failure_leaves_the_retry_loop_intact(self):
        browser = _ChallengedBrowser()
        fsr = AsyncMock(return_value=None)
        with patch("app.serp.try_flaresolverr", fsr):
            out = await _fetch_engine(
                _Config(), browser, [None], "google", "rust async", 5, "en"
            )
        self.assertEqual(out["status"], "error")
        # Offered once (not per retry), then the usual retries ran.
        fsr.assert_awaited_once()
        self.assertEqual(browser.renders, 3)  # 1 + retries(2)

    async def test_without_solver_configured_retries_as_before(self):
        browser = _ChallengedBrowser()
        fsr = AsyncMock()
        with patch("app.serp.try_flaresolverr", fsr):
            out = await _fetch_engine(
                _ConfigNoSolver(), browser, [None], "google", "rust async", 5, "en"
            )
        self.assertEqual(out["status"], "error")
        fsr.assert_not_awaited()
        self.assertEqual(browser.renders, 3)

    async def test_solver_page_still_challenged_falls_through(self):
        # The solver "solved" but returned another challenge page: no
        # results, retry loop continues.
        browser = _ChallengedBrowser()
        fsr = AsyncMock(return_value=CHALLENGE_HTML)
        with patch("app.serp.try_flaresolverr", fsr):
            out = await _fetch_engine(
                _Config(), browser, [None], "google", "rust async", 5, "en"
            )
        self.assertEqual(out["status"], "error")
        fsr.assert_awaited_once()
        self.assertEqual(browser.renders, 3)


if __name__ == "__main__":
    unittest.main()