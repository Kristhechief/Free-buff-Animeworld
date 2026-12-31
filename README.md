# Free-buff-Animeworld

Static Nuvio/Stremio addon for **AnimeWorld** (`https://watchanimeworld.ro`). GitHub serves fixed JSON files. There is **no Worker, no proxy server, and no TMDB key**. Nuvio opens the playable HLS URL directly in its own player.

### Mirrors

The scraper uses the same mirror list and fallback as the Scrapper Nuvio plugin. It opens each homepage in order and uses the first real site page:

1. `https://watchanimeworld.one` (main mirror, old theme)
2. `https://watchanimeworld.ro` (current theme)
3. `https://watchanimeworld.top` (redirects to `.one`)
4. `https://watchanimeworld.net` (Cloudflare check)

A redirect is followed, so `.top` lands on `.one` when `.one` is up. Title, episode and player pages also retry on the other mirrors. Stored URLs and IDs always use the `.ro` host, so they stay the same when the active mirror changes.

Both site themes are read:

- **New theme (`.ro`)**: A-Z list, `/slug/` pages, `eplister` episode list, Nekomux/ZPP players.
- **Old theme (`.one`)**: WordPress sitemap or `/series/` and `/movies/` archives, season tabs (`data-season`/`data-post`) with `action_select_season` on `admin-ajax.php`, `lnk-blk` episode cards, iframe player tabs.

Use `--mirror https://watchanimeworld.one` to try one mirror first.

## Install in Nuvio

Add this manifest URL:

```
https://raw.githubusercontent.com/Kristhechief/Free-buff-Animeworld/main/addon/manifest.json
```

The addon provides these catalogs:

- Latest Series (ordered by the AnimeWorld homepage feed)
- All Series
- Movies
- Series and movie genre catalogs

Search is not included. Raw GitHub can only serve fixed files, so it cannot answer dynamic search requests.

## How it works

1. `scraper/catalog.py` picks a working AnimeWorld mirror, then reads the A-Z index (new theme) or the sitemap and archives (old theme), then every title page.
2. Every title gets a stable site-owned ID: `aw-0001`, `aw-0002`, and so on. Episodes use `aw-0001-s01e001`. IDs do not come from TMDB or IMDb.
3. `scraper/streams.py` reads each episode page and resolves the player URL to a playable CDN stream.
4. `scraper/build_addon.py` writes the static addon under `addon/`.

The scraper uses a persistent JSON database in `data/db/`. Existing IDs stay the same across scrapes. A title that leaves the A-Z list is marked inactive instead of deleted, so old meta and stream links keep working.

### Stream URLs

- **Nekomux** is the main source. Its `/source` endpoint returns a public, unsigned master URL such as `https://cdn.nekomux.com/hls/<id>/master.m3u8`. The master and segments play without cookies or special headers.
- Nekomux limits `/source` to 30 requests per minute (`x-ratelimit-limit: 30`). The scraper paces requests at 28 per 60 seconds and waits when a `429` response asks it to.
- **ZPP** is a fallback when it returns a valid HLS playlist. Those streams include request headers in `behaviorHints.proxyHeaders`.
- Other players are skipped. The addon only stores streams that were checked for a playable playlist.

## Static endpoints

| Path | Purpose |
| --- | --- |
| `addon/manifest.json` | Addon manifest |
| `addon/catalog/<type>/<catalog id>.json` | Catalog items |
| `addon/meta/<type>/<title id>.json` | Title metadata and episode list |
| `addon/stream/series/<episode id>.json` | Streams for one episode |
| `addon/stream/movie/<title id>.json` | Streams for one movie |

Raw URL pattern:

```
https://raw.githubusercontent.com/Kristhechief/Free-buff-Animeworld/main/addon/meta/series/aw-0001.json
```

## Database layout

```
data/db/index.json            # stable IDs, URLs, active flags, latest rank
data/db/titles/aw-0001.json   # metadata and video list for one title
data/db/streams/aw-0001.json  # resolved stream records for one title
data/stats.json               # current counts
```

Example index entry:

```json
{
  "aw-0001": {
    "url": "https://watchanimeworld.ro/365-days-to-the-wedding/",
    "type": "series",
    "name": "365 Days to the Wedding",
    "active": true,
    "latest": "2026-08-09",
    "latest_rank": 130,
    "poster": "https://i1.wp.com/watchanimeworld.ro/wp-content/uploads/2026/08/example.jpg"
  }
}
```

Example stream record:

```json
{
  "checked": "2026-12-30T18:00:00Z",
  "streams": [
    {
      "url": "https://cdn.nekomux.com/hls/01M5DCX465KQPHA9GXJC0HQXG2/master.m3u8",
      "player": "nekomux",
      "type": "hls",
      "quality": "720p",
      "audio": ["Hindi", "Tamil", "Telugu"],
      "stable": true
    }
  ]
}
```

## GitHub Actions

`.github/workflows/scrape.yml` runs every hour and on manual dispatch:

1. Refresh the A-Z catalog and title pages.
2. Resolve up to 300 pending videos.
3. Rebuild the static addon.
4. Commit and push `data/` and `addon/`.

The job sorts pending work so every title gets its **newest episode first**, then older episodes one layer at a time. The Nekomux rate limit means a full initial fill of about 8,650 videos takes roughly 5 hours. Scheduled hourly runs fill the library progressively. New episodes are handled before old episodes.

Manual dispatch inputs:

- `streams_limit`: pending videos to resolve in that run. Default `300`; use `0` for all pending (needs several hours).
- `refresh_streams`: also re-check streams that already work.

A working stream is re-checked after 7 days. A video with no stream is retried after 6 hours.

No repository secret is needed. The workflow uses the built-in `GITHUB_TOKEN` with `contents: write` to push the generated files.

## Run locally

Python 3.9+ with the standard library is enough.

```bash
# Full pipeline: catalog, up to 300 pending streams, build
python3 scraper/scrape.py --streams-limit 300

# Catalog only
python3 scraper/scrape.py --catalog-only

# Rebuild addon from existing database
python3 scraper/scrape.py --build-only

# Unit tests (offline)
python3 -m unittest discover -s tests -v
```

Useful flags: `--stream-workers`, `--catalog-workers`, `--retries`, `--refresh-streams`, `--refresh-days`, `--retry-hours`, `--quiet`.

## Current limits

- Four listed series had an empty episode list on the site when scraped: Inside Job, Skeleton Knight in Another World, Transformers: Robots In Disguise, and TRIGUN STAMPEDE. They stay in the database but are hidden from catalogs until episodes appear.
- Some older episodes stay empty until the scheduled runs resolve them.
- Nekomux rate limiting controls how many streams can be added per minute.
- ZPP may return `No playable source`; those episodes fall back to no stream instead of a broken link.
