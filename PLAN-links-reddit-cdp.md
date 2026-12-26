# Forage plan: in-page links, Reddit recovery, remote CDP

Evidence gathered 2026-12-26 from the same residential egress IP as the
production browser (Verizon Fios 173.62.64.101), using a live logged-in
Reddit session. Every claim below is a measured result, not a hypothesis.

Do not "improve" beyond this scope. No new tiers, no new tools, no crawlers.

---

## A. Reddit: fix the existing tiers. Highest value, smallest diff.

### A1. A1 = TLS fingerprint, not cookies (verified)

`fetch_static()` uses `httpx.AsyncClient` with
`User-Agent: ForageBot/0.1`. Reddit edge-fingerprints TLS. Identical cookies,
identical IP:

| request | httpx / curl | `curl_cffi` `impersonate=chrome131` |
|---|---|---|
| `www.reddit.com/r/selfhosted/top.json?limit=5&raw_json=1` +cookies | 403 (189906B block page) | **200, kind=Listing n=5** |
| `<permalink>.json?limit=100&depth=20&raw_json=1` +cookies | 403 | **200, 13 top-level / 32 total comments** |
| `api/v1/me.json` +cookies | 403 | **200** |
| any `.json` logged-out | 403 | 403 |

`chrome124` and `safari17_0` behave identically to `chrome131` — no single
impersonation target is required.

`curl_cffi==0.16.3` is ALREADY pinned in `requirements.txt` (transitive via
`scrapling[fetchers]`) and is imported NOWHERE in `app/`. Verified:
`grep -rn "curl_cffi\|impersonate" app/` returns one docstring hit only.

**Change:** route Reddit Tier 1 through `curl_cffi` with browser impersonation.
Do NOT switch the generic `fetch_static()` for all domains — the bot UA is
fine and desirable elsewhere, and httpx streaming/`Content-Length` preflight
would have to be reimplemented. Scope the change to the Reddit fast path.

Implementation: in `_try_reddit_extract()` (`app/extract.py:716`), replace the
httpx Tier-1 call with a `curl_cffi.requests.Session(impersonate="chrome131")`
call. curl_cffi is sync: run it via `asyncio.to_thread` and keep the existing
`await _throttle_reddit_request()` and `_set_reddit_json_cooldown()` wrappers
exactly as they are. Keep `asyncio.wait_for(...)` guard.

Headers to send (mirroring what succeeded): browser `Accept`,
`Accept-Language: en-US,en;q=0.9`, and the `Cookie` header built from the
existing `FORAGE_REDDIT_SESSION` / `FORAGE_REDDIT_TOKEN_V2` /
`FORAGE_REDDIT_COOKIES` config. Do not send `Referer` — it was not needed.

Add a config key `extract.reddit_impersonate: chrome131` so the target can be
changed without a code edit. Fall back to plain httpx only if curl_cffi raises
ImportError.

### A2. Route allowlist (verified, this is the actual cause of "hit or miss")

With valid cookies and browser-grade headers, on BOTH `www` and `old.reddit`:

BLOCKED, 403 "blocked by network security", for every client including a real
logged-in browser — these routes are dead for everyone:

- `/r/<sub>/hot.json`  (also `/r/popular/hot.json`, `/hot/.json`)
- `search.json` (global) and `/r/<sub>/search.json`
- `/api/hot.json` → 404 (does not exist)

WORKING, 200, with cookies:

- `/r/<sub>/top.json`, `/new.json`, `/rising.json`
- `/r/<sub>.json` (bare subreddit, verified n=25 on `r/popular`)
- `/r/<sub>/about.json`
- `https://www.reddit.com<r.permalink>.json?limit=100&depth=20&raw_json=1` → full nested comment tree
- `https://www.reddit.com<r.permalink>` HTML (1.68 MB, comments present in DOM)
- `https://www.reddit.com/r/<sub>/` HTML → 200, 32 posts (685 KB)
- `https://www.reddit.com/` HTML → 200, 32 posts
- `old.reddit.com/r/<sub>/top.json` → **200** (old.reddit JSON still works with cookies)
- `old.reddit.com<r.permalink>.json` → 200, identical payload to www

Logged-out www HTML is NOT an 8 KB shell in all cases: with curl_cffi it is
166,961 B titled "Reddit - Prove your humanity". With curl it is 8,414 B.
Treat logged-out as unreachable regardless of size.

**Changes:**

1. In `normalize_reddit_url()` (`app/reddit.py`), rewrite `hot` → `top`
   on `.json` fetch attempts only. Keep the user-facing URL unchanged.
   `/r/<sub>/hot/` HTML is fine with cookies (verified 200) — rewrite only
   for the JSON attempt.
2. Never attempt Reddit search `.json`. Drop it from Tier 1 and return the
   existing `make_reddit_status_result()` hint that points the model at
   `web_search` with `site:reddit.com` (that hint already exists in
   `extract.py` ~line 1240 for the block-page path; reuse the same text).
3. Add `old.reddit.com` as the Tier-1 fallback host on the listing/thread
   paths. Verified equivalent payloads, and it may sit behind a different
   edge rule.
4. Keep the 403/429 → 30 s cooldown. It is now meaningful (real rate limits).

### A3. The browser tier bug — root cause found (verified)

`config.example.yaml:132-138`:

```yaml
reddit.com:
  engine: readability
  timeout: 30
```

No `scroll: true`. `_scroll_steps_for()` (`app/extract.py:603`) returns 0 when
`scroll` is falsy, and Reddit comments mount via IntersectionObserver on
scroll. Every Tier-3 render scraped a page whose comments had not mounted.
YouTube and youtu.be already set `scroll: true` (lines 92, 98); Reddit never did.

**Change:** add `scroll: true` and `force_render: true` to the `reddit.com`
override in `config.example.yaml`, `docs/CONFIG.md`, and the shipped
`/etc/forage/config.yaml` defaults. Note in the README that this requires an
operator restart (config is read at boot; there is no hot reload).

Also: with A1 landed, the browser tier should almost never be reached for
Reddit. Add `extract.reddit_browser_fallback: true` so it can be turned off
entirely once A1 is proven in your logs.

### A4. Tier ladder, final shape

```
Reddit URL
  └─ Tier 1   curl_cffi + impersonation + cookies   (top/new/rising/about/thread)
              hot → top rewrite, no search endpoint
  └─ Tier 1b  same, on old.reddit.com
  └─ Tier 2   Arctic Shift  (comments-only fallback; keep as-is)
  └─ Tier 3   browser + readability, scroll: true   (only if reddit_browser_fallback)
```

Delete the Redlib/mirror tier. `extract.reddit_mirror`, `_reddit_mirror()`,
all three Tier-2 call sites in `extract.py` (~lines 643, 907-928, and the
`strip_reddit_ads_from_html` mirror_host checks at ~1218/1338), the
`FORAGE_REDDIT_MIRROR` env var (`config.py:510`), the README env-var row, the
`reddit_mirror: null` config line, and the Tier-2 tests in `tests/test_reddit.py`.

Justification, measured: `redlib.perennialte.ch` → HTTP **410 Gone**;
`redlib.privacyredirect.com` → 403 "Gandalf – You shall not pass!";
`redlib.catsarch.com` and `rl.bloat.cat` → connection failure. A self-hosted
instance is not a fallback, it is a second Reddit client you must keep alive
against the same walls Forage already gets past directly with A1.

Do NOT add RSS. Reddit ended anonymous RSS feeds 2026-11-13 and stated there
is no replacement for feeds outside a community you moderate.

### A5. Make cookie expiry observable

You currently discover a dead `reddit_session` by latency. `GET /health`
already probes SearXNG with latency tracking (`app/main.py`, `test_health.py`).
Add a `reddit` section: only when cookies are configured, one cheap cached
`me.json` (or `/r/<sub>/top.json?limit=1`) per ~10 min, reporting
`ok | blocked | not_configured` plus last latency. Do NOT probe per request.

---

## B. In-page links. One function, one envelope key, one prompt line.

### B1. What already exists (verified)

`grep -rn '"links"\|courlan\|extract_links' app/ tests/ docs/ prompts.example.yaml`
→ **zero matches.** There is no link extraction in Forage today. What you
remember is `reddit.py` emitting a single `**Link**: [url](url)` for link
posts, and the per-result `citation` field. Neither is related.

`courlan` is already installed transitively (via trafilatura). Verified
versions in this env: `trafilatura 2.0.0`, `courlan 1.5.0`, and
`from courlan import extract_links, filter_links, check_url, clean_url,
is_external, is_navigation_page, is_not_crawlable` all import.

### B2. Approaches measured and REJECTED — do not retry these

- **`courlan.filter_links(html, url)` alone.** It returns two lists
  (content, navigation) and sounds like the answer. It does not rank. Measured:
  nypost → 261 "content" links whose top entries are `US News`, `Metro`,
  `Long Island`, `#content`, a newsletter signup; theregister → 435;
  github repo → 102 marketing links. Useless without scoring.
- **`trafilatura.extract(..., include_links=True)`.** Keeps almost nothing on
  index pages: nypost 96 links in a 14.8 KB body, **theregister 4**,
  **arstechnica 2**, github 3. Not a link source.
- **Scoping to trafilatura's main-content tree.** This was the promising idea
  and it is dead. `bare_extraction(html, url=...).body` yielded **0 anchors on
  all six test pages** (nypost, theregister, arstechnica, github, wikipedia,
  old.reddit). Trafilatura strips `<a>` targets from the article body.
  Any attempt to "extract links from main content only" will find nothing.
  Extraction must be document-wide with scoring as the filter.

### B3. The approach measured and accepted

`lxml.html.fromstring` → iterate `<a>` → normalize/absolutize → dedupe by
URL keeping the longest anchor text → courlan `is_not_crawlable()` prefilter
and `check_url()` normalization → `is_navigation_page()` drop → heuristic
score → keep `score >= 3`, sort, cap at 15.

Measured yields, ranked-first:

| page | top results |
|---|---|
| nypost.com | 15/15 real articles, correct headlines, `/2026-12-25/us-news/...` paths, score 9 |
| arstechnica.com | 15/15 real articles, score 6-8 |
| theregister.com | 15 real articles, but top 5 are `sponsored`/`partner-content` — needs the penalty in B4 |
| en.wikipedia.org/wiki/Web_scraping | 15 real citation links, score 8 (correct for an article page) |
| github.com repo page | marketing nav leaks through (no date segment, score 5) — acceptable, it is not a link index |

Scoring function (validated as written, adjust only the penalties):

```
anchor length   >=30 → +3 ; >=18 → +2 ; >=8 → +1 ; else −3
URL looks article-ish (YYYY/MM/DD, YYYY-MM-DD, /article/, /stories/,
                    /YYYY/MM/, /p/<id>, 6+ digit id)  → +3
URL nav-ish (/category|tag|tags|author|about|contact|privacy|terms|
             login|signup|sign-in|advertise|jobs|careers|newsletter|
             podcast|video|sitemap|feed|rss|topics/) → −4
path depth >= 2                                        → +1
anchor ends with . ! ?                                 → +1
anchor looks like a sentence (Capital word word word)  → +1
```

Add `−4` for `/sponsored|partner-content|advertise/` in the path (fixes
theregister) and drop any URL whose host is not the page's registrable host
unless it appears in `<article>` — this is what pushes GitHub marketing nav
below the cutoff.

**Required courlan API notes for the implementer — both are live traps:**

- `check_url(u)` returns `tuple[str, str] | None` → use `ck[0]`.
  `clean_url(u)` returns `str`. Passing a tuple into `is_navigation_page()`
  raises `TypeError: expected string or bytes-like object, got 'tuple'`
  (this was hit for real in `courlan/filters.py:285`).
- Strip the fragment before dedupe, and skip `#`, `javascript:`, `mailto:`,
  `tel:`, `data:` hrefs. Absolutize with `urljoin` for relative and `//`-rooted.

### B4. Where to put it

New module `app/links.py`, one public function:

```python
def extract_page_links(html: str, base_url: str,
                       max_links: int = 15, min_score: int = 3) -> list[dict]:
    """Ranked in-page content links: [{"text": str, "url": str}]"""
```

Wrap the whole body in `try/except Exception` returning `[]` — a malformed
page must never fail an extract. lxml is already a direct dependency.

Call it once in `extract_url()` immediately before building the final
`result` dict (`app/extract.py:~1381`), and add to the result:

```python
if links:
    result["links"] = links
```

Also add it to the `native_markdown` early-return envelope (`~line 1142`) —
no: skip. Native markdown has no HTML to parse. Leave that path alone.

Surface it in the model-facing text in `app/mcp.py` — there are three nearly
identical extract formatters; all must change or the model sees links on one
transport and not another:

- `app/mcp.py:~561-575` (the `[idx] domain | method / URL / TITLE / CITE AS`
  block)
- `app/mcp.py:~440` and `:646` (`CITE AS:` blocks)
- `app/mcp.py:~1177` (the streaming SSE formatter)

Insert after `CITE AS:`, before the content body:

```
LINKS (fetch the specific article URL, not this page):
- [Headline text](https://...)
- [Headline text](https://...)
```

`clamp_output()` (`app/extract.py:51`) truncates `content` and `raw_content`
only. Leave `links` un-truncated but hard-capped at `max_links`; it is small
and must survive truncation, which is the entire point (it sits above the
`[TRUNCATED at X of Y chars]` marker).

Also add `links` to the `sources` list built at `app/mcp.py:~534` only if it
costs one line — otherwise skip, do not restructure that envelope.

### B5. The one prompt line

Output shape alone loses to the model's prior of citing the fetched page. In
`prompts.example.yaml`, extend the extract tool description (and mirror it in
`DEFAULT_CITATION_GUIDELINES` in `app/prompts.py`) with:

> When a result includes LINKS, cite the specific article URL from LINKS.
> Never cite the homepage or index page you fetched. To read an article,
> call web_extract again with that LINKS url.

### B6. Explicitly NOT building

- No `depth` / `follow` / recursive fan-out. No `max_hops`. This is the pet
  feature. The `links` array already fixes the citation bug; the model
  already has `web_extract` and will fetch a link when it wants one. Adding
  server-side crawling re-introduces the browser semaphore, the render breaker,
  and the timeout ladder for no measured gain.
- No Scrapling spider layer. It is a long-lived crawl loop (scheduler, priority
  queue, `crawldir` checkpoints) and is structurally incompatible with a
  request/response tool and your per-URL timeout guards.
- No `include_links="reference"` trafilatura mode. See B2.
- No change to `looks_like_challenge`, `needs_browser_render`, or
  `min_content_chars`.

---

## C. Remote persistent browser via CDP. Small diff, mostly config.

### C1. Almost none of it needs writing

Already present and verified in the tree:

- `app/config.py:80` (DEFAULTS) and `:232` (`BrowserConfig.cdp_url`)
- `app/config.py:485` → `FORAGE_BROWSER_CDP_URL` env override, already wired
- `app/config.py:359` → validation that `cdp_url` is set
- `app/browser.py` `_cdp_render()` — full `connect_over_cdp` path with
  `_reconnect_cdp()`, cookie injection, networkidle ladder, scroll, readability
  eval. Behaviourally equivalent to the Playwright path.

`engine: obscura` is a misnomer for a generic CDP client. Rename it to `cdp`
and keep `obscura` as a backwards-compatible alias in one place:

```python
# browser.py, wherever engine is dispatched
if self.engine in ("cdp", "obscura"):
    return await self._cdp_render(...)
```

Accept both in `config.py` engine validation and the README engine table. That
is the whole change. Update `Dockerfile`'s comment block, which currently says
the playwright package is retained "for engine=obscura (remote CDP)".

### C2. Browser choice and container

Recommended: `lscr.io/linuxserver/chromium`. Active (last updated 2026-12-23),
1M+ pulls, persistent profile in the `/config` volume, and a `CHROME_CLI`
env var documented as "passed to the application in full" — which is how you
get CDP out of it.

**It is not a CDP browser by default.** It is a Selkies/KasmVNC streaming
desktop on ports 3000 (HTTP) / 3001 (HTTPS, self-signed). You must add the
debug flags yourself:

```yaml
  chromium:
    image: lscr.io/linuxserver/chromium:latest
    shm_size: "1gb"
    volumes:
      - ./chromium-config:/config          # persistent profile → cookies survive
    environment:
      - PUID=1000
      - PGID=1000
      - TZ=America/New_York
      - CUSTOM_USER=you
      - PASSWORD=<strong>            # 3001 GUI has a passwordless-sudo terminal
      - CHROME_CLI=--remote-debugging-port=9222 --remote-debugging-address=0.0.0.0 --remote-allow-origins=*
    # NO `ports:` mapping to the host except when you are logging in interactively.
    # 9222 must be reachable only on the shared docker network.
    networks: [searxng_default]
```

Then `FORAGE_BROWSER_CDP_URL=http://chromium:9222`, `FORAGE_BROWSER_ENGINE=cdp`.

`--remote-allow-origins=*` is required; without it Chromium rejects the CDP
websocket upgrade and Playwright's `connect_over_cdp` fails.

**Verify before committing to this:** `lsof -i :9222` inside the container,
then from the forage container
`curl -s http://chromium:9222/json/version` — you need a
`webSocketDebuggerUrl` back. If `connect_over_cdp` still rejects the endpoint,
the fallback that definitely works is `browserless/chrome`, which exposes
`ws://browser:3000/devtools/browser` purpose-built for Playwright. Same
`cdp_url` config, different image. Try linuxserver first because you also want
the interactive desktop for login.

Interactive login flow: expose 3001 to the host loopback only
(`127.0.0.1:3001:3001`), open `https://localhost:3001`, log into Reddit etc.
by hand, cookies persist in `/config`, then remove the port mapping. Never
expose 3000/3001 beyond localhost — upstream docs are explicit that the web
interface includes a terminal with passwordless sudo.

### C3. RAM: your instinct is correct, with one caveat

An uninstalled browser binary is disk, never RAM. Nothing launches unless
`pool.render()` is called. Today Forage already keeps no browser resident
except the scrapling session warmed at `start()` when `engine: scrapling` —
which is why `min_idle` matters.

With `engine: cdp`:
- the forage container launches **zero** local browsers;
- delete `patchright install --with-deps chromium` from the Dockerfile → the
  ~676 MB Patchright build you are still shipping becomes unnecessary;
- `requirements.txt` can stop pinning `playwright`/`scrapling` browser extras
  (keep `scrapling` itself only if you keep the solver — see below);
- the shared browser runs once for Forage **and** your normal browsing, with
  cookies already present, and no cold start per render.

Caveat: `config.py` validation and `BrowserPool.start()` still launch a local
browser for engines `scrapling`/`playwright`/`patchright`. Switching the default
to `cdp` means a missing CDP endpoint is a startup error, not a degraded
static-only service. Keep `engine: scrapling` as the shipped default and treat
CDP as an opt-in operator choice; the static path must keep working with no
browser at all, which it already does.

### C4. Keep the local browser for now — the solver is why

Two of your anti-bot layers are in-process and are NOT provided by a CDP
attach:

- `browser.solve_cloudflare` / `fallback_solver` →
  `_get_solver_session()` / `render_with_solver()`, which are
  `AsyncStealthySession(solve_cloudflare=True)`. That is Scrapling, local.
- `browser.flaresolverr_url` → external container, unaffected by any of this.
  Keep it; you already run Flaresolverr for Prowlarr so it is free.

So: CDP for logged-in/cookie-bearing domains (Reddit, X, Instagram), local
scrapling session as the anonymous Cloudflare path. Both engines in one
Forage install is legitimate here and is not "two Chromiums" — it is one
browser you own plus one headless session that exists only when a challenge
fires. Do not delete the local path in the same change that adds `engine: cdp`.

---

## D. Ordering, effort, and how to verify

| # | Change | Files | Verify |
|---|---|---|---|
| 1 | A2 route rewrite (`hot`→`top`, kill search `.json`) | `app/reddit.py`, `app/extract.py` | new tests in `tests/test_reddit.py`: `hot` URL produces a `top.json` fetch; `search.json` never fetched |
| 2 | A1 curl_cffi Tier 1 + `extract.reddit_impersonate` | `app/extract.py`, `app/config.py`, `config.example.yaml`, `docs/CONFIG.md` | unit test stubs the session; live check: log shows `reddit+json` instead of falling through |
| 3 | A3 `scroll: true` on reddit override | `config.example.yaml`, shipped config | Tier-3 markdown now contains a `## Comments` section |
| 4 | A4 delete Redlib tier | `app/extract.py`, `app/config.py`, `config.example.yaml`, `README.md`, `docs/CONFIG.md`, `tests/test_reddit.py` | full suite green, `grep -rn redlib\|reddit_mirror` → 0 |
| 5 | B links: `app/links.py` + envelope + 3 formatters + prompt line | `app/links.py`, `app/extract.py`, `app/mcp.py`, `app/prompts.py`, `prompts.example.yaml` | new `tests/test_links.py` against the 3 saved HTML fixtures listed in B2 (nypost/arstechnica/github); assert top link contains a date segment and that `#content`/`US News` never rank first |
| 6 | C1 `engine: cdp` alias | `app/browser.py`, `app/config.py`, `Dockerfile` comment | `FORAGE_BROWSER_ENGINE=cdp` + fake `cdp_url` → clean startup error, not a crash |
| 7 | A5 reddit status in `/health` | `app/main.py` (+ reuse solver breaker pattern in `app/solver.py`) | `GET /health` shows `reddit: not_configured` with no cookies |

Ship 1-4 together (one Reddit PR). Ship 5 alone (touches three formatters).
6-7 last, independent.

Deferred, do not start without a new measurement:
`engine: camoucat` (CamouBrowser). Camoucat is a Playwright-compatible
patched-Firefox engine with 96-100% measured Cloudflare/Turnstile pass vs
Patchright's 52%, which could eventually subsume both `solve_cloudflare` and
the local solver session. But the measured production failures here were
starvation and a missing `scroll: true`, not fingerprints; the benchmark is
self-reported from one connection; Camoucat's own captcha solving is
pre-release; and it would add a Firefox binary plus a virtual display.
Re-evaluate only after steps 1-5 are in and you have pass-rate logs.
