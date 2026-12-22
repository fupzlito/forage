# Reddit configuration (`reddit.*`)

Reddit blocks logged-out access from datacenter IPs (challenge pages,
403/429), so the generic static/browser pipeline rarely produces content for
`reddit.com` URLs. The Reddit provider (`app/reddit.py`) serves them from
public data sources instead, before the generic flow runs.

The provider is **opt-out, not opt-in**: it is on by default. Set
`reddit.enabled: false` to skip it entirely and let Reddit URLs go through
the normal extract flow.

## Tiers

Each tier is tried in order; the first one that serves the page wins. When
every enabled tier declines, the URL falls through to the regular hybrid
extract flow (browser included). A tier that fails never breaks extraction:
it degrades to "declined" and the next tier runs.

| Tier | Source | What it is |
|---|---|---|
| 1 | Arctic Shift archive API | A public, no-auth archive of Reddit data. Browserless and reliable, but it is an **archive**: very recent posts may not be captured yet, and score/comment counts settle roughly 36 h after posting (placeholders until then). |
| 2 | Official Reddit `.json` endpoint | Live data, but heavily blocked from datacenter IPs. Throttled, and it enters a cooldown after any block signal so it is never hammered. |
| 3 | A redlib/libredb mirror | Optional, off by default. Set `reddit.mirror` to a mirror instance. |

Tier 1 covers threads (`/r/x/comments/<id>/...`) and listings
(`/r/<sub>`, `/user/<name>`, `/search?q=...`). Front-page listings
(`/hot`, `/new`, `/top` with no subreddit) have no archive scope and skip to
tier 2.

## Keys

| Key | Built-in default | Description |
|---|---|---|
| `enabled` | `true` | Master switch. `false` skips the provider; Reddit URLs use the generic flow. |
| `arctic_shift` | `true` | Enable the Arctic Shift archive tier (threads and listings). |
| `json_api` | `true` | Enable the official `.json` tier. Live, but usually blocked from datacenter IPs. |
| `mirror` | `null` | Optional redlib/libredb mirror base URL, e.g. `https://redlib.example.org`. `null` disables the tier. Must be an `http(s)` URL when set. |

## Result methods

When a tier serves a page, the extraction `method` records which one:

- `reddit+arctic` - served by the Arctic Shift archive
- `reddit+json` - served by the official `.json` endpoint
- `reddit+mirror` - served by the configured mirror
- `reddit+forbidden` / `reddit+not_found` - a clean status notice (private,
  banned, or nonexistent community) rather than a bare error

## Politeness

The official `.json` tier spaces requests at least 0.75 s apart (process-wide)
and pauses for 30 s after any 403/429 or challenge-page response. This keeps
Forage from turning a burst of Reddit URLs into a burst of requests against
Reddit. The Arctic Shift service is a free community resource; it is queried
only when a Reddit URL is actually requested, and server errors are retried
at most once.