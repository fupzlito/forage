"""Flaresolverr integration: remote anti-bot challenge solving.

When ``browser.flaresolverr_url`` is set, challenge pages can be handed to a
Flaresolverr instance (https://github.com/FlareSolverr/FlareSolverr) instead
of spending a local browser or giving up. Flaresolverr runs its own browser
on a host of your choice and returns the solved page HTML, which Forage then
converts through the regular markdown pipeline.

This is the passive-challenge path: it resolves interstitials (Cloudflare
managed challenge, "verify you are human" pages) but does not solve
interactive CAPTCHAs.

API (v1):
    POST {url}/v1  {"cmd": "request.get", "url": ..., "maxTimeout": ms}
    -> {"status": "ok", "solution": {"response": "<html>", "status": 200}}

Any failure (service down, unsupported page, timeout) returns None so the
caller can fall back to the local browser path.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Optional

import httpx

logger = logging.getLogger(__name__)

_DEFAULT_TIMEOUT = 25

# Circuit breaker: when Flaresolverr keeps failing (e.g. its Chrome died),
# stop offering solves for a cooldown so every extract does not burn a full
# solver timeout per URL (prod 23/12/2026: tab-crashed Chrome, 20s wasted
# per 403 URL on every call).
_BREAKER_THRESHOLD = 3
_BREAKER_COOLDOWN = 120.0
_consecutive_failures = 0
_breaker_open_until = 0.0


def reset_breaker() -> None:
    """Clear breaker state (test helper)."""
    global _consecutive_failures, _breaker_open_until
    _consecutive_failures = 0
    _breaker_open_until = 0.0


def _record_failure() -> None:
    global _consecutive_failures, _breaker_open_until
    _consecutive_failures += 1
    if _consecutive_failures >= _BREAKER_THRESHOLD:
        _breaker_open_until = time.monotonic() + _BREAKER_COOLDOWN
        logger.warning(
            "Flaresolverr failed %d times in a row; pausing solver offers for %.0fs",
            _consecutive_failures,
            _BREAKER_COOLDOWN,
        )


def _record_success() -> None:
    global _consecutive_failures
    _consecutive_failures = 0


def _endpoint(base: str) -> str:
    """Normalize the configured URL to the Flaresolverr v1 endpoint."""
    base = base.strip().rstrip("/")
    if not base.endswith("/v1"):
        base += "/v1"
    return base


async def try_flaresolverr(
    config: Any, url: str, timeout: Optional[int] = None
) -> Optional[str]:
    """Fetch ``url`` through Flaresolverr; returns the solved HTML or None.

    Returns None when the solver is not configured, unreachable, answers
    with a non-ok status, or produces no HTML. Never raises: a broken
    solver must not break extraction."""
    base = getattr(config.browser, "flaresolverr_url", "") or ""
    if not base:
        return None

    if time.monotonic() < _breaker_open_until:
        logger.debug("Flaresolverr breaker open; skipping offer for %s", url)
        return None

    solver_timeout = int(
        getattr(config.browser, "flaresolverr_timeout", _DEFAULT_TIMEOUT)
        or _DEFAULT_TIMEOUT
    )
    # Never wait longer than the configured solver timeout, even when the
    # caller passes a bigger request timeout (prod 22/12/2026: a 30s request
    # timeout stretched the solver offer to ~36s of silent hang per URL).
    request_timeout = min(int(timeout or solver_timeout), solver_timeout)
    logger.info(
        "Flaresolverr offer for %s (timeout %ss)", url, request_timeout
    )
    payload = {
        "cmd": "request.get",
        "url": url,
        "maxTimeout": request_timeout * 1000,
    }
    try:
        # Cap the wait at the configured solver timeout plus a small epsilon
        # for connect/response overhead. The old +5s slack stretched every
        # offer to timeout+5 (prod 23/12/2026: 20s waits on a 15s config),
        # and on a hung solver that slack is pure waste.
        async with httpx.AsyncClient(timeout=request_timeout + 2) as client:
            resp = await client.post(_endpoint(base), json=payload)
    except (httpx.HTTPError, ValueError) as exc:
        # Warning, not debug: an unreachable or hung solver is exactly the
        # failure mode that needs to show up in normal info-level logs.
        logger.warning("Flaresolverr request failed for %s: %s", url, exc)
        _record_failure()
        return None

    if resp.status_code != 200:
        logger.warning(
            "Flaresolverr answered HTTP %d for %s", resp.status_code, url
        )
        _record_failure()
        return None

    try:
        data = resp.json()
    except ValueError:
        logger.warning("Flaresolverr returned a non-JSON body for %s", url)
        _record_failure()
        return None

    if not isinstance(data, dict) or data.get("status") != "ok":
        logger.warning(
            "Flaresolverr did not solve %s: status=%r message=%r",
            url, data.get("status") if isinstance(data, dict) else None,
            data.get("message") if isinstance(data, dict) else None,
        )
        _record_failure()
        return None

    solution = data.get("solution") or {}
    html = solution.get("response") if isinstance(solution, dict) else None
    if not html:
        logger.debug("Flaresolverr solved %s but returned no HTML", url)
        _record_failure()
        return None

    _record_success()
    logger.info("Flaresolverr solved %s", url)
    return html