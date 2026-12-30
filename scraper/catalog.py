"""Crawl the AnimeWorld A-Z index and save one database record per title.

The site does not use TMDB ids. Every title gets a stable local id (aw-0001,
aw-0002, ...). The id is kept for as long as the site URL is known, even when
the title leaves the catalog for a while.
"""

from __future__ import annotations

import concurrent.futures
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
    fetch_text,
    inline_text,
    normalize_site_url,
    parse_show_date,
    read_json,
    slugify,
    utc_now,
    write_json,
)

AZ_LETTERS = ["."] + ["0-9"] + [chr(code) for code in range(ord("A"), ord("Z") + 1)]
MAX_AZ_PAGES_PER_LETTER = 8
MAX_LATEST_PAGES = 10


def parse_home_links(html_text: str) -> list[str]:
    """Return episode URLs from homepage cards, in site order."""
    urls: list[str] = []
    for article in re.findall(r"<article\b[\s\S]*?</article>", html_text or ""):
        match = re.search(r'<a\b[^>]*href="([^"]+)"[^>]*itemprop="url"', article) or re.search(
            r'<a\b[^>]*itemprop="url"[^>]*href="([^"]+)"', article
        )
        if match:
            urls.append(normalize_site_url(absolute_url(match.group(1))))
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

    def fetch_page(page: int) -> list[str]:
        url = BASE_URL + ("/" if page == 1 else f"/page/{page}/")
        html_text = fetch_text(url, retries=retries)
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
    """Parse title cards from an A-Z list page."""
    out: list[dict] = []
    for article in re.findall(r"<article\b[\s\S]*?</article>", html_text or ""):
        url_match = re.search(r'<a\b[^>]*href="([^"]+)"[^>]*itemprop="url"', article) or re.search(
            r'<a\b[^>]*itemprop="url"[^>]*href="([^"]+)"', article
        )
        if not url_match:
            continue
        url = normalize_site_url(absolute_url(url_match.group(1)))
        if not url.startswith(BASE_URL + "/"):
            continue
        title_match = re.search(r'itemprop="headline"[^>]*>([\s\S]*?)</h2>', article, re.I)
        title_match = title_match or re.search(r'<h2\b[^>]*>([\s\S]*?)</h2>', article, re.I)
        name = inline_text(title_match.group(1) if title_match else "")
        if not name:
            alt_match = re.search(r'<img\b[^>]*alt="([^"]*)"', article, re.I)
            name = inline_text(alt_match.group(1) if alt_match else "")
        if not name:
            continue
        type_match = re.search(r'class="typez[^"]*"[^>]*>([\s\S]*?)</div>', article, re.I)
        site_type = inline_text(type_match.group(1) if type_match else "")
        poster_match = re.search(r'<img\b[^>]*src="([^"]+)"', article, re.I)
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


def _fetch_letter(letter: str, retries: int) -> list[dict]:
    items: list[dict] = []
    for page in range(1, MAX_AZ_PAGES_PER_LETTER + 1):
        if page == 1:
            url = f"{BASE_URL}/a-z-list/?show={urllib.parse.quote(letter, safe='')}"
        else:
            url = f"{BASE_URL}/a-z-list/page/{page}/?show={urllib.parse.quote(letter, safe='')}"
        html_text = fetch_text(url, retries=retries)
        if not html_text:
            break
        page_items = parse_listing_html(html_text)
        if not page_items:
            break
        items.extend(page_items)
        if f"a-z-list/page/{page + 1}/" not in html_text:
            break
    return items


def discover_titles(workers: int = 8, retries: int = 2, log: Callable[[str], None] = print) -> list[dict]:
    """Read every A-Z page and return unique title cards in site order."""
    found: "OrderedDict[str, dict]" = OrderedDict()
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {pool.submit(_fetch_letter, letter, retries): letter for letter in AZ_LETTERS}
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
        r'href="https?://(?:www\.)?watchanimeworld\.ro/' + re.escape(section) + r'/([^"/?#]+)/?"[^>]*>([\s\S]*?)</a>',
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


def parse_title_html(html_text: str, listing: dict) -> dict:
    """Parse one series or movie page into the database shape."""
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
    kind = "movie" if site_type.strip().lower() == "movie" or listing.get("site_type", "").lower() == "movie" else "series"
    released = _info_value(info_block, "Released")
    released_iso = parse_show_date(released) or released[:10]
    status = _info_value(info_block, "Status") or listing.get("status", "")
    runtime = _info_value(info_block, "Duration")
    studio = _info_value(info_block, "Studio")
    network = _info_value(info_block, "Network")
    total_episodes = _info_value(info_block, "Episodes")

    episodes = parse_episodes(html_text, url, kind == "movie")
    if kind == "movie" and not episodes:
        # A few movie pages keep the player on the title page itself.
        if "/video/" in html_text or "player-embed" in html_text or "wp-json/zpp/v1/play" in html_text:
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
    html_text = fetch_text(listing["url"], retries=retries)
    if not html_text or len(html_text) < 2000:
        return {"error": "empty title page"}
    try:
        record = parse_title_html(html_text, listing)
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
