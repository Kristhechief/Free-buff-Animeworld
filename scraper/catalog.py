"""Crawl the AnimeWorld A-Z index and save one database record per title.

The site does not use TMDB ids. Every title gets a stable local id (aw-0001,
aw-0002, ...). The id is kept for as long as the site URL is known, even when
the title leaves the catalog for a while.
"""

from __future__ import annotations

import concurrent.futures
import json
import re
import urllib.parse
from collections import OrderedDict
from typing import Callable

from .common import (
    BASE_URL,
    INDEX_PATH,
    TITLES_DIR,
    absolute_url,
    clean_text,
    fetch_full,
    fetch_site_full,
    fetch_site_text,
    fetch_text,
    inline_text,
    is_mirror_url,
    mirror_base,
    normalize_site_url,
    origin_of,
    parse_show_date,
    read_json,
    site_theme,
    slugify,
    utc_now,
    write_json,
)

AZ_LETTERS = ["."] + ["0-9"] + [chr(code) for code in range(ord("A"), ord("Z") + 1)]
MAX_AZ_PAGES_PER_LETTER = 8
MAX_LATEST_PAGES = 10


def parse_home_links(html_text: str) -> list[str]:
    """Return episode URLs from homepage cards, in site order (both themes)."""
    urls: list[str] = []
    for article in re.findall(r"<article\b[\s\S]*?</article>", html_text or ""):
        match = (
            re.search(r'<a\b[^>]*href="([^"]+)"[^>]*itemprop="url"', article)
            or re.search(r'<a\b[^>]*itemprop="url"[^>]*href="([^"]+)"', article)
            or re.search(r'<a\b[^>]*href="([^"]+)"[^>]*class="[^"]*\blnk-blk\b', article)
            or re.search(r'<a\b[^>]*class="[^"]*\blnk-blk\b[^"]*"[^>]*href="([^"]+)"', article)
        )
        if match:
            url = normalize_site_url(absolute_url(match.group(1)))
            if is_mirror_url(url):
                urls.append(url)
    return urls


def discover_latest_ranks(
    episode_to_title: dict[str, str],
    *,
    pages: int = MAX_LATEST_PAGES,
    workers: int = 4,
    retries: int = 2,
    log: Callable[[str], None] = print,
) -> dict[str, int]:
    """Rank titles by where their newest episode appears on the homepage feed."""
    if not episode_to_title or pages <= 0:
        return {}

    base = mirror_base(log=None)

    def fetch_page(page: int) -> list[str]:
        url = base + ("/" if page == 1 else f"/page/{page}/")
        html_text = fetch_site_text(url, retries=retries)
        return parse_home_links(html_text or "")

    by_page: dict[int, list[str]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        future_map = {pool.submit(fetch_page, page): page for page in range(1, pages + 1)}
        for future in concurrent.futures.as_completed(future_map):
            page = future_map[future]
            try:
                by_page[page] = future.result()
            except Exception as exc:
                log(f"[catalog] homepage page {page} failed: {exc}")
                by_page[page] = []

    ranks: dict[str, int] = {}
    position = 0
    for page in range(1, pages + 1):
        links = by_page.get(page) or []
        for url in links:
            title_id = episode_to_title.get(url)
            if title_id and title_id not in ranks:
                ranks[title_id] = position
            position += 1
        if not links:
            break
    if ranks:
        log(f"[catalog] homepage feed ranked {len(ranks)} title(s) over {pages} page(s)")
    return ranks


def parse_listing_html(html_text: str) -> list[dict]:
    """Parse title cards from a listing page (new A-Z cards and old theme cards)."""
    out: list[dict] = []
    for article in re.findall(r"<article\b[\s\S]*?</article>", html_text or ""):
        url_match = (
            re.search(r'<a\b[^>]*href="([^"]+)"[^>]*itemprop="url"', article)
            or re.search(r'<a\b[^>]*itemprop="url"[^>]*href="([^"]+)"', article)
            or re.search(r'<a\b[^>]*href="([^"]+)"[^>]*class="[^"]*\blnk-blk\b', article, re.I)
            or re.search(r'<a\b[^>]*class="[^"]*\blnk-blk\b[^"]*"[^>]*href="([^"]+)"', article, re.I)
            or re.search(r'<a\b[^>]*href="([^"]*\/(?:series|movies)\/[^"]+)"', article, re.I)
        )
        if not url_match:
            continue
        url = normalize_site_url(absolute_url(url_match.group(1)))
        if not is_mirror_url(url):
            continue
        title_match = (
            re.search(r'itemprop="headline"[^>]*>([\s\S]*?)</h2>', article, re.I)
            or re.search(r'<h2\b[^>]*>([\s\S]*?)</h2>', article, re.I)
            or re.search(r'<h3\b[^>]*>([\s\S]*?)</h3>', article, re.I)
        )
        name = inline_text(title_match.group(1) if title_match else "")
        if not name:
            name = inline_text(re.search(r'<a\b[^>]*title="([^"]+)"', article, re.I).group(1)) if re.search(
                r'<a\b[^>]*title="([^"]+)"', article, re.I
            ) else ""
        if not name:
            alt_match = re.search(r'<img\b[^>]*alt="([^"]*)"', article, re.I)
            name = inline_text(alt_match.group(1) if alt_match else "")
        name = re.sub(r"^Image\s+", "", name, flags=re.I)
        if not name:
            continue
        type_match = re.search(r'class="typez[^"]*"[^>]*>([\s\S]*?)</div>', article, re.I)
        site_type = inline_text(type_match.group(1) if type_match else "")
        if not site_type and "/movies/" in url:
            site_type = "Movie"
        poster_match = re.search(r'<img\b[^>]*src="([^"]+)"', article, re.I) or re.search(
            r'<img\b[^>]*data-src="([^"]+)"', article, re.I
        )
        poster = absolute_url(poster_match.group(1)) if poster_match else ""
        status_match = re.search(r'class="epx"[^>]*>([\s\S]*?)</span>', article, re.I)
        out.append(
            {
                "url": url,
                "name": name,
                "site_type": site_type,
                "poster": poster,
                "status": inline_text(status_match.group(1) if status_match else ""),
            }
        )
    return out


def _fetch_letter(letter: str, retries: int, base: str = "") -> list[dict]:
    base = (base or mirror_base(log=None)).rstrip("/")
    items: list[dict] = []
    for page in range(1, MAX_AZ_PAGES_PER_LETTER + 1):
        if page == 1:
            url = f"{base}/a-z-list/?show={urllib.parse.quote(letter, safe='')}"
        else:
            url = f"{base}/a-z-list/page/{page}/?show={urllib.parse.quote(letter, safe='')}"
        html_text = fetch_site_text(url, retries=retries)
        if not html_text:
            break
        page_items = parse_listing_html(html_text)
        if not page_items:
            break
        items.extend(page_items)
        if f"a-z-list/page/{page + 1}/" not in html_text:
            break
    return items


def _sitemap_title_listing(url: str) -> dict | None:
    """Return a title card for a sitemap URL, or None for an episode or a taxonomy page."""
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    path = parsed.path.strip("/")
    if not path or parsed.query:
        return None
    parts = [part for part in path.split("/") if part]
    section = parts[0].lower()
    if section in {
        "genres", "genre", "language", "languages", "category", "categories", "tag", "tags",
        "a-z-list", "anime", "wp-content", "wp-json", "wp-admin", "page", "author", "type", "status",
    }:
        return None
    if re.search(r"-episode-\d+", path, re.I) or "/episode/" in path.lower():
        return None
    if section in {"series", "movies"}:
        if len(parts) != 2:
            return None
        site_type = "Movie" if section == "movies" else ""
    elif len(parts) == 1:
        site_type = ""
    else:
        return None
    slug = parts[-1]
    name = re.sub(r"[-_]+", " ", slug).strip().title()
    if not name:
        return None
    return {
        "url": normalize_site_url(url),
        "name": name,
        "site_type": site_type,
        "poster": "",
        "status": "",
    }


def _discover_from_sitemaps(base: str, retries: int, log: Callable[[str], None]) -> list[dict]:
    """Read the WordPress sitemap for title URLs. Works for both site themes."""
    base = base.rstrip("/")
    index_xml = ""
    for name in ("sitemap_index.xml", "sitemap.xml", "wp-sitemap.xml"):
        index_xml = fetch_site_text(f"{base}/{name}", retries=retries) or ""
        if "<loc>" in index_xml:
            break
    if "<loc>" not in index_xml:
        return []
    locs = re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", index_xml, re.I)
    sub_maps = [loc for loc in locs if loc.lower().endswith(".xml")]
    page_urls: list[str] = []
    if sub_maps:
        wanted = [
            loc for loc in sub_maps
            if re.search(r"anime|series|movie|post|episode", loc, re.I)
            and not re.search(r"category|language|page-sitemap", loc, re.I)
        ]
        if not wanted:
            wanted = [loc for loc in sub_maps if not re.search(r"category|language|page-sitemap", loc, re.I)]
        for sub_map in wanted[:25]:
            xml = fetch_site_text(sub_map, retries=retries) or ""
            page_urls.extend(re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", xml, re.I))
    else:
        page_urls = locs
    found: "OrderedDict[str, dict]" = OrderedDict()
    for page_url in page_urls:
        item = _sitemap_title_listing(page_url)
        if item and item["url"] not in found:
            found[item["url"]] = item
    if found:
        log(f"[catalog] sitemap listed {len(found)} title(s)")
    return list(found.values())


def _discover_from_archives(base: str, retries: int, log: Callable[[str], None]) -> list[dict]:
    """Read old-theme /series/ and /movies/ archive pages."""
    base = base.rstrip("/")
    found: "OrderedDict[str, dict]" = OrderedDict()
    for section in ("series", "movies"):
        for page in range(1, 51):
            url = f"{base}/{section}/" if page == 1 else f"{base}/{section}/page/{page}/"
            html_text = fetch_site_text(url, retries=retries)
            if not html_text:
                break
            page_items = parse_listing_html(html_text)
            if not page_items:
                break
            added = 0
            for item in page_items:
                if section == "movies" and not item.get("site_type"):
                    item["site_type"] = "Movie"
                if item["url"] not in found:
                    found[item["url"]] = item
                    added += 1
            if not added:
                break
            if f"/{section}/page/{page + 1}/" not in html_text:
                break
        if found:
            log(f"[catalog] {section} archive listed {len(found)} title(s)")
    return list(found.values())


def discover_titles(workers: int = 8, retries: int = 2, log: Callable[[str], None] = print) -> list[dict]:
    """Find title cards on the active mirror (A-Z list, else sitemap, else archives)."""
    base = mirror_base(log=log)
    theme = "new"
    home = fetch_site_text(base + "/", retries=retries) or ""
    if home:
        theme = site_theme(home)
    log(f"[catalog] mirror {base} ({theme} theme)")

    found: "OrderedDict[str, dict]" = OrderedDict()
    if theme == "new":
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            futures = {pool.submit(_fetch_letter, letter, retries, base): letter for letter in AZ_LETTERS}
            for future in concurrent.futures.as_completed(futures):
                letter = futures[future]
                try:
                    page_items = future.result()
                except Exception as exc:
                    log(f"[catalog] A-Z letter {letter} failed: {exc}")
                    page_items = []
                if not page_items:
                    continue
                log(f"[catalog] A-Z {letter}: {len(page_items)} title(s)")
                for item in page_items:
                    if item["url"] not in found:
                        found[item["url"]] = item
    if not found:
        for item in _discover_from_sitemaps(base, retries, log):
            found.setdefault(item["url"], item)
    if not found:
        for item in _discover_from_archives(base, retries, log):
            found.setdefault(item["url"], item)
    if not found:
        # The picked theme may be wrong for this mirror; try the other method.
        for item in _discover_from_sitemaps(base, retries, log):
            found.setdefault(item["url"], item)
        if not found:
            for item in _discover_from_archives(base, retries, log):
                found.setdefault(item["url"], item)
    return list(found.values())


def _info_value(info_block: str, label: str) -> str:
    match = re.search(
        r"<b>\s*" + re.escape(label) + r"\s*:\s*</b>([\s\S]*?)(?:</span>|</div>|<b>|$)",
        info_block or "",
        re.I,
    )
    return inline_text(match.group(1) if match else "")


def _taxonomy_links(block: str, section: str) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    pattern = re.compile(
        r'href="https?://(?:www\.)?watchanimeworld\.(?:ro|one|top|net)/' + re.escape(section) + r'/([^"/?#]+)/?"[^>]*>([\s\S]*?)</a>',
        re.I,
    )
    for slug, label in pattern.findall(block or ""):
        slug = slug.strip().lower()
        name = inline_text(label)
        if not slug or not name or slug in seen:
            continue
        seen.add(slug)
        out.append({"slug": slug, "name": name})
    return out


def parse_episodes(html_text: str, title_url: str, is_movie: bool) -> list[dict]:
    """Read the eplister block on a title page."""
    block_match = re.search(r'<div class="eplister"[\s\S]*?<ul>([\s\S]*?)</ul>', html_text or "", re.I)
    if not block_match:
        return []
    episodes: list[dict] = []
    seen: set[str] = set()
    for li in re.findall(r"<li\b[^>]*>([\s\S]*?)</li>", block_match.group(1), re.I):
        href_match = re.search(r'<a\b[^>]*href="([^"]+)"', li, re.I)
        if not href_match:
            continue
        url = normalize_site_url(absolute_url(href_match.group(1), title_url))
        if "/episode/" not in url and not re.search(r"-episode-\d+", url):
            continue
        if url in seen:
            continue
        num_match = re.search(r'<div class="epl-num">([\s\S]*?)</div>', li, re.I)
        num = inline_text(num_match.group(1) if num_match else "")
        title_match = re.search(r'<div class="epl-title">([\s\S]*?)</div>', li, re.I)
        ep_title = inline_text(title_match.group(1) if title_match else "")
        date_match = re.search(r'<div class="epl-date">([\s\S]*?)</div>', li, re.I)
        released = parse_show_date(date_match.group(1) if date_match else "")
        sub_match = re.search(r'<div class="epl-sub">([\s\S]*?)</div>', li, re.I)
        sub = inline_text(sub_match.group(1) if sub_match else "")

        season = 0
        episode = 0
        pair = re.search(r"(\d+)\s*x\s*(\d+)", num)
        if pair:
            season, episode = int(pair.group(1)), int(pair.group(2))
        else:
            url_pair = re.search(r"-season-(\d+)-episode-(\d+)", url, re.I)
            if url_pair:
                season, episode = int(url_pair.group(1)), int(url_pair.group(2))
            else:
                only_ep = re.search(r"-episode-(\d+)", url, re.I)
                digits = re.search(r"\d+", num)
                if only_ep:
                    season, episode = 1, int(only_ep.group(1))
                elif digits:
                    season, episode = 1, int(digits.group(0))
        if is_movie:
            season, episode = 0, 1
        if episode <= 0:
            continue
        if not ep_title:
            ep_title = f"Episode {episode}" if not is_movie else ""
        seen.add(url)
        episodes.append(
            {
                "season": season,
                "episode": episode,
                "title": ep_title,
                "released": released,
                "url": url,
                "status": sub,
            }
        )
    episodes.sort(key=lambda ep: (ep["season"], ep["episode"], ep["url"]))
    if is_movie:
        return episodes[:1]
    # Remove duplicate season/episode numbers (keep the newest/first URL by sort order).
    deduped: list[dict] = []
    used: set[tuple[int, int]] = set()
    for ep in episodes:
        key = (ep["season"], ep["episode"])
        if key in used:
            continue
        used.add(key)
        deduped.append(ep)
    return deduped


def parse_old_seasons(html_text: str) -> list[dict]:
    """Read season tabs (data-season / data-post) from an old-theme series page."""
    seasons: list[dict] = []
    seen: set[int] = set()
    for attrs in re.findall(r"<a\b([^>]*)>", html_text or "", re.I):
        if "data-season" not in attrs.lower():
            continue
        match = re.search(r'data-season\s*=\s*["\'](\d+)["\']', attrs, re.I)
        if not match:
            continue
        season = int(match.group(1))
        if season in seen:
            continue
        seen.add(season)
        post = re.search(r'data-post\s*=\s*["\'](\d+)["\']', attrs, re.I)
        seasons.append({"season": season, "post": post.group(1) if post else ""})
    seasons.sort(key=lambda entry: entry["season"])
    return seasons


def parse_old_episodes(html_text: str) -> list[dict]:
    """Read episode cards (<article class="...episodes...">) from the old theme."""
    episodes: list[dict] = []
    seen: set[str] = set()
    for chunk in re.findall(
        r'<article\b[^>]*class="[^"]*episodes[^"]*"[^>]*>([\s\S]*?)</article>', html_text or "", re.I
    ):
        href = re.search(r'<a\b[^>]*href="([^"]+)"[^>]*class="[^"]*lnk-blk', chunk, re.I) or re.search(
            r'<a\b[^>]*class="[^"]*lnk-blk[^"]*"[^>]*href="([^"]+)"', chunk, re.I
        )
        if not href:
            continue
        url = normalize_site_url(absolute_url(href.group(1)))
        if not is_mirror_url(url) or url in seen:
            continue
        num = re.search(r'class="[^"]*num-epi[^"]*"[^>]*>([\s\S]*?)</', chunk, re.I)
        num_text = inline_text(num.group(1) if num else "")
        pair = re.search(r"(\d+)\s*x\s*(\d+)", num_text)
        if pair:
            season, episode = int(pair.group(1)), int(pair.group(2))
        else:
            url_pair = re.search(r"-season-(\d+)-episode-(\d+)", url, re.I)
            only_ep = re.search(r"-episode-(\d+)", url, re.I)
            if url_pair:
                season, episode = int(url_pair.group(1)), int(url_pair.group(2))
            elif only_ep:
                season, episode = 1, int(only_ep.group(1))
            else:
                digits = re.search(r"\d+", num_text)
                season, episode = (1, int(digits.group(0))) if digits else (0, 0)
        if episode <= 0:
            continue
        seen.add(url)
        title_match = re.search(r'<h2\b[^>]*entry-title[^>]*>([\s\S]*?)</h2>', chunk, re.I) or re.search(
            r"<h2\b[^>]*>([\s\S]*?)</h2>", chunk, re.I
        )
        date_match = re.search(r'class="[^"]*date[^"]*"[^>]*>([\s\S]*?)</', chunk, re.I)
        episodes.append(
            {
                "season": season,
                "episode": episode,
                "title": inline_text(title_match.group(1) if title_match else "") or f"Episode {episode}",
                "released": parse_show_date(date_match.group(1) if date_match else ""),
                "url": url,
                "status": "",
            }
        )
    episodes.sort(key=lambda entry: (entry["season"], entry["episode"], entry["url"]))
    return episodes


def fetch_old_season_episodes(
    base: str, series_url: str, season: int, post: str, retries: int = 2
) -> list[dict]:
    """Ask the old theme for one season's episode list (admin-ajax action_select_season)."""
    if not post:
        return []
    origin = base.rstrip("/")
    body = urllib.parse.urlencode(
        {"action": "action_select_season", "post": post, "season": season}
    ).encode("utf-8")
    headers = {
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "X-Requested-With": "XMLHttpRequest",
        "Referer": series_url,
        "Origin": origin,
    }
    result = fetch_full(origin + "/wp-admin/admin-ajax.php", headers, data=body, retries=retries, timeout=25)
    if not result or result[0] != 200 or not result[1]:
        return []
    html_text = result[1]
    try:
        payload = json.loads(html_text)
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        inner = payload.get("data") or payload.get("html") or payload.get("episodes")
        html_text = inner if isinstance(inner, str) else ""
    return parse_old_episodes(html_text)


def _old_theme_episodes(
    html_text: str, title_url: str, base: str, fetch_seasons: bool, retries: int
) -> list[dict]:
    episodes = parse_old_episodes(html_text)
    seasons = parse_old_seasons(html_text)
    if fetch_seasons and seasons:
        base = (base or mirror_base(log=None)).rstrip("/")
        for entry in seasons[:12]:
            episodes.extend(
                fetch_old_season_episodes(base, title_url, entry["season"], entry["post"], retries)
            )
    deduped: list[dict] = []
    used: set[tuple[int, int]] = set()
    for entry in sorted(episodes, key=lambda ep: (ep["season"], ep["episode"], ep["url"])):
        key = (entry["season"], entry["episode"])
        if key in used:
            continue
        used.add(key)
        deduped.append(entry)
    return deduped


def parse_title_html(
    html_text: str,
    listing: dict,
    *,
    base: str = "",
    fetch_seasons: bool = True,
    retries: int = 2,
) -> dict:
    """Parse one series or movie page into the database shape (both site themes)."""
    url = listing["url"]
    name = listing.get("name", "")
    h1 = re.search(r'<h1\b[^>]*class="[^"]*entry-title[^"]*"[^>]*>([\s\S]*?)</h1>', html_text, re.I)
    if not h1:
        h1 = re.search(r"<h1\b[^>]*>([\s\S]*?)</h1>", html_text, re.I)
    if h1 and inline_text(h1.group(1)):
        name = inline_text(h1.group(1))

    og_image = re.search(r'<meta\b[^>]*property="og:image"[^>]*content="([^"]+)"', html_text, re.I)
    if not og_image:
        og_image = re.search(r'<meta\b[^>]*content="([^"]+)"[^>]*property="og:image"', html_text, re.I)
    poster = absolute_url(og_image.group(1)) if og_image else listing.get("poster", "")
    if not poster:
        thumb = re.search(
            r'<div\b[^>]*class="[^"]*\bthumb\b[^"]*"[^>]*>[\s\S]{0,800}?<img\b[^>]*src="([^"]+)"',
            html_text,
            re.I,
        )
        if thumb:
            poster = absolute_url(thumb.group(1))
    poster = poster.split("?")[0] if poster else ""

    desc_match = re.search(
        r'<div\b[^>]*class="[^"]*entry-content[^"]*"[^>]*>([\s\S]*?)</div>', html_text, re.I
    )
    description = clean_text(desc_match.group(1) if desc_match else "")
    alt_match = re.search(r'<span\b[^>]*class="[^"]*alter[^"]*"[^>]*>([\s\S]*?)</span>', html_text, re.I)
    alt_name = inline_text(alt_match.group(1) if alt_match else "")

    info_match = re.search(
        r'<div\b[^>]*class="[^"]*info-content[^"]*"[^>]*>([\s\S]*?)</div>\s*<div\b[^>]*class="[^"]*genxed',
        html_text,
        re.I,
    )
    if not info_match:
        info_match = re.search(
            r'<div\b[^>]*class="[^"]*info-content[^"]*"[^>]*>([\s\S]*?)</div>', html_text, re.I
        )
    info_block = info_match.group(1) if info_match else ""
    genre_match = re.search(r'<div\b[^>]*class="[^"]*genxed[^"]*"[^>]*>([\s\S]*?)</div>', html_text, re.I)
    genres = _taxonomy_links(genre_match.group(1) if genre_match else "", "genres")

    site_type = _info_value(info_block, "Type") or listing.get("site_type", "")
    kind = (
        "movie"
        if site_type.strip().lower() == "movie"
        or listing.get("site_type", "").lower() == "movie"
        or "/movies/" in url
        else "series"
    )
    released = _info_value(info_block, "Released")
    released_iso = parse_show_date(released) or released[:10]
    status = _info_value(info_block, "Status") or listing.get("status", "")
    runtime = _info_value(info_block, "Duration")
    studio = _info_value(info_block, "Studio")
    network = _info_value(info_block, "Network")
    total_episodes = _info_value(info_block, "Episodes")

    episodes = parse_episodes(html_text, url, kind == "movie")
    if site_theme(html_text) == "old" or (not episodes and "lnk-blk" in html_text and "episodes" in html_text):
        old_episodes = _old_theme_episodes(html_text, url, base, fetch_seasons, retries)
        if kind == "movie":
            old_episodes = old_episodes[:1]
        if old_episodes:
            episodes = old_episodes
    if kind == "movie" and not episodes:
        # A few movie pages keep the player on the title page itself.
        if (
            "/video/" in html_text
            or "player-embed" in html_text
            or "wp-json/zpp/v1/play" in html_text
            or "id=\"options-" in html_text
            or "zephyr" in html_text.lower()
            or "abyssplayer" in html_text.lower()
        ):
            episodes = [
                {
                    "season": 0,
                    "episode": 1,
                    "title": name,
                    "released": released_iso,
                    "url": url,
                    "status": "Movie",
                }
            ]

    latest = ""
    for ep in episodes:
        if ep.get("released") and ep["released"] > latest:
            latest = ep["released"]

    return {
        "type": kind,
        "name": name,
        "alt_name": alt_name,
        "url": url,
        "poster": poster,
        "background": poster,
        "description": description,
        "site_type": site_type,
        "status": status,
        "released": released_iso,
        "year": released_iso[:4] if released_iso else "",
        "runtime": runtime,
        "studio": studio,
        "network": network,
        "total_episodes": total_episodes,
        "genres": genres,
        "videos": episodes,
        "latest": latest,
    }


def _load_title_page(listing: dict, retries: int) -> dict:
    result = fetch_site_full(
        listing["url"], {"Referer": mirror_base(log=None) + "/"}, retries=retries
    )
    if not result or result[0] != 200 or not result[1] or len(result[1]) < 2000:
        return {"error": "empty title page"}
    html_text = result[1]
    base = origin_of(result[2]) or mirror_base(log=None)
    try:
        record = parse_title_html(html_text, listing, base=base, retries=retries)
        if not record.get("videos") and record.get("type") == "series":
            record["warning"] = "no episodes found on title page"
        return record
    except Exception as exc:
        return {"error": f"parse failed: {exc}"}


def _next_id(index: dict) -> int:
    next_id = int(index.get("next_id") or 1)
    for item_id in index.get("items", {}):
        match = re.fullmatch(r"aw-(\d+)", item_id)
        if match:
            next_id = max(next_id, int(match.group(1)) + 1)
    return next_id


def refresh_catalog(
    *,
    workers: int = 8,
    retries: int = 2,
    max_titles: int = 0,
    latest_pages: int = MAX_LATEST_PAGES,
    log: Callable[[str], None] = print,
) -> dict:
    """Refresh data/db/index.json and data/db/titles/*.json."""
    INDEX_PATH.parent.mkdir(parents=True, exist_ok=True)
    index = read_json(INDEX_PATH, None) or {"version": 1, "site": BASE_URL, "next_id": 1, "items": {}}
    items: dict = index.setdefault("items", {})
    existing_by_url = {entry.get("url"): item_id for item_id, entry in items.items() if entry.get("url")}

    listings = discover_titles(workers=workers, retries=retries, log=log)
    if max_titles > 0:
        listings = listings[:max_titles]
    if not listings:
        raise RuntimeError("A-Z list returned no titles; refusing to mark the catalog empty")

    # Give new URLs deterministic ids, sorted by title.
    new_listings = sorted(
        [item for item in listings if item["url"] not in existing_by_url],
        key=lambda item: (item.get("name", "").lower(), item["url"]),
    )
    next_id = _next_id(index)
    for item in new_listings:
        item_id = f"aw-{next_id:04d}"
        next_id += 1
        existing_by_url[item["url"]] = item_id
        items[item_id] = {
            "url": item["url"],
            "type": "movie" if item.get("site_type", "").lower() == "movie" else "series",
            "name": item.get("name", ""),
            "active": False,
            "latest": "",
        }
    index["next_id"] = next_id
    index["site"] = BASE_URL

    active_urls = {item["url"] for item in listings}
    by_url = {item["url"]: item for item in listings}

    log(f"[catalog] fetching {len(listings)} title page(s) with {workers} worker(s)")
    results: dict[str, dict] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        future_map = {
            pool.submit(_load_title_page, by_url[url], retries): (url, existing_by_url[url])
            for url in by_url
        }
        for future in concurrent.futures.as_completed(future_map):
            url, item_id = future_map[future]
            try:
                results[item_id] = future.result()
            except Exception as exc:
                results[item_id] = {"error": str(exc)}

    changed = 0
    failed = 0
    episode_to_title: dict[str, str] = {}
    for item_id, listing in ((existing_by_url[item["url"]], item) for item in listings):
        old_record = read_json(TITLES_DIR / f"{item_id}.json", {}) or {}
        parsed = results.get(item_id, {})
        if parsed.get("error"):
            failed += 1
            # Keep the last good record; only mark it active.
            record = dict(old_record) if old_record else {
                "type": "movie" if listing.get("site_type", "").lower() == "movie" else "series",
                "name": listing.get("name", ""),
                "url": listing["url"],
                "poster": listing.get("poster", ""),
                "background": listing.get("poster", ""),
                "description": "",
                "genres": [],
                "videos": [],
                "latest": "",
            }
            record["parse_error"] = parsed["error"]
        else:
            record = dict(old_record)
            record.update(parsed)
            record.pop("parse_error", None)
            if not record.get("name"):
                record["name"] = listing.get("name", "")
            if not record.get("poster"):
                record["poster"] = listing.get("poster", "")
                record["background"] = listing.get("poster", "")
            if not record.get("description") and old_record.get("description"):
                record["description"] = old_record["description"]
        record["id"] = item_id
        record["url"] = listing["url"]
        record["active"] = True
        record["site_type"] = record.get("site_type") or listing.get("site_type", "")

        if write_json(TITLES_DIR / f"{item_id}.json", record):
            changed += 1
        for video in record.get("videos") or []:
            if video.get("url"):
                episode_to_title.setdefault(normalize_site_url(video["url"]), item_id)
        items[item_id] = {
            "url": listing["url"],
            "type": record.get("type", "series"),
            "name": record.get("name", listing.get("name", "")),
            "active": True,
            "latest": record.get("latest", ""),
            "poster": record.get("poster", ""),
        }

    latest_ranks = discover_latest_ranks(
        episode_to_title, pages=latest_pages, workers=min(4, max(1, workers)), retries=retries, log=log
    )
    if latest_ranks:
        for item_id, rank in latest_ranks.items():
            if item_id in items and items[item_id].get("active"):
                items[item_id]["latest_rank"] = rank
        for item_id, entry in items.items():
            if entry.get("active") and item_id not in latest_ranks and "latest_rank" in entry:
                entry.pop("latest_rank", None)

    for item_id, entry in items.items():
        if entry.get("url") not in active_urls:
            entry.pop("latest_rank", None)
            if entry.get("active"):
                entry["active"] = False
                changed += 1

    index["items"] = {key: items[key] for key in sorted(items)}
    write_json(INDEX_PATH, index)

    active_count = sum(1 for entry in items.values() if entry.get("active"))
    total_videos = 0
    for item_id, entry in items.items():
        if entry.get("active"):
            record = read_json(TITLES_DIR / f"{item_id}.json", {}) or {}
            total_videos += len(record.get("videos") or [])
    log(
        f"[catalog] {active_count} active title(s), {len(items)} id(s) kept, "
        f"{changed} title file(s) changed, {failed} fetch failure(s), {total_videos} video(s)"
    )
    return {"active": active_count, "total": len(items), "videos": total_videos, "failed": failed}
