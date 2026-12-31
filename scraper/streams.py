"""Resolve playable stream URLs for each database video.

The result is saved under data/db/streams/<title id>.json. The addon builder
turns these records into static /stream/<type>/<video id>.json files, so Nuvio
plays the URL directly from the CDN. No proxy or Worker is used.
"""

from __future__ import annotations

import base64
import concurrent.futures
import json
import re
import threading
import time
import urllib.parse
from collections import deque
from datetime import datetime, timezone
from typing import Callable

from .common import (
    BASE_URL,
    INDEX_PATH,
    STREAMS_DIR,
    TITLES_DIR,
    USER_AGENT,
    fetch,
    fetch_full,
    fetch_site_full,
    inline_text,
    is_mirror_url,
    mirror_base,
    read_json,
    utc_now,
    write_json,
)

NEKOMUX_ORIGIN = "https://player.nekomux.com"
# Nekomux allows 30 requests per 60 seconds on /source (x-ratelimit-limit: 30).
# Stay below the limit and spread the work. A 429 response adds a cooldown.
NEKOMUX_LIMIT = 28
NEKOMUX_WINDOW_SECONDS = 60.0
NEKOMUX_MAX_CONCURRENT = 4


class _SlidingWindowGate:
    def __init__(self, limit: int, window: float, max_concurrent: int):
        self.limit = limit
        self.window = window
        self.max_concurrent = max_concurrent
        self._cond = threading.Condition()
        self._slots: deque[float] = deque()
        self._active = 0
        self._blocked_until = 0.0

    def acquire(self) -> None:
        with self._cond:
            while True:
                now = time.monotonic()
                while self._slots and self._slots[0] <= now - self.window:
                    self._slots.popleft()
                if now < self._blocked_until:
                    self._cond.wait(self._blocked_until - now)
                    continue
                if self._active >= self.max_concurrent:
                    self._cond.wait(0.25)
                    continue
                if len(self._slots) >= self.limit:
                    delay = self._slots[0] + self.window - now
                    self._cond.wait(max(0.05, delay))
                    continue
                self._active += 1
                self._slots.append(now)
                return

    def release(self) -> None:
        with self._cond:
            self._active = max(0, self._active - 1)
            self._cond.notify_all()

    def cooldown(self, seconds: float, reason: str = "") -> None:
        with self._cond:
            now = time.monotonic()
            target = now + max(1.0, min(float(seconds), 300.0))
            if target > self._blocked_until + 1.0:
                print(f"[streams] Nekomux 429: pausing {int(target - now)}s {reason}".rstrip())
            self._blocked_until = max(self._blocked_until, target)
            self._cond.notify_all()


_NEKO_SOURCE_GATE = _SlidingWindowGate(NEKOMUX_LIMIT, NEKOMUX_WINDOW_SECONDS, NEKOMUX_MAX_CONCURRENT)


def parse_master(text: str) -> dict:
    """Read heights and audio track names from an HLS master playlist."""
    heights: list[int] = []
    audio: list[str] = []
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if line.startswith("#EXT-X-MEDIA:"):
            if re.search(r"(?:^|[:,])TYPE=AUDIO(?:,|$)", line, re.I):
                match = re.search(r'(?:^|[:,])NAME="([^"]*)"', line, re.I)
                if match:
                    name = inline_text(match.group(1))
                    if name and name not in audio:
                        audio.append(name)
        elif line.startswith("#EXT-X-STREAM-INF:"):
            match = re.search(r"RESOLUTION=\d+x(\d+)", line, re.I) or re.search(
                r'NAME="(\d+)p"', line, re.I
            )
            if match:
                height = int(match.group(1))
                if height > 0 and height not in heights:
                    heights.append(height)
    heights.sort(reverse=True)
    return {"heights": heights, "audio": audio}


def quality_label(heights: list[int]) -> str:
    if not heights:
        return "Auto"
    height = heights[0]
    if height >= 2000:
        return "2160p"
    if height >= 1000:
        return "1080p"
    if height >= 700:
        return "720p"
    if height >= 400:
        return "480p"
    return f"{height}p"


def _decode_base64(value: str) -> str:
    try:
        padded = value + "=" * (-len(value) % 4)
        return base64.b64decode(padded).decode("utf-8", "ignore")
    except Exception:
        return ""


def _player_links(text: str) -> list[str]:
    """Read iframe and embed player URLs from page HTML or decoded player JSON."""
    links: list[str] = []
    for raw in re.findall(
        r'<(?:iframe|embed)\b[^>]*(?:data-src|src)\s*=\s*["\']([^"\']+)["\']', text or "", re.I
    ):
        url = raw.strip().replace("&amp;", "&")
        if url.startswith("//"):
            url = "https:" + url
        elif url.startswith("/"):
            url = BASE_URL + url
        if url.startswith(("http://", "https://")) and url not in links:
            links.append(url)
    return links


def extract_player_candidates(html_text: str) -> dict:
    """Find Nekomux, Zephyrix (zpp), direct HLS and iframe players in an episode page."""
    blobs = [html_text or ""]
    for encoded in re.findall(r'<option\b[^>]*value="([A-Za-z0-9+/=]{20,})"', html_text or "", re.I)[:12]:
        decoded = _decode_base64(encoded)
        if decoded:
            blobs.append(decoded)

    players: list[str] = []

    def add_player(url: str) -> None:
        url = str(url or "").strip().replace("&amp;", "&")
        if url.startswith("//"):
            url = "https:" + url
        elif url.startswith("/"):
            url = BASE_URL + url
        if url.startswith(("http://", "https://")) and url not in players:
            players.append(url)

    def scan_blob(blob: str) -> None:
        for link in _player_links(blob):
            add_player(link)
        try:
            items = json.loads(blob)
        except ValueError:
            items = None
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict):
                    add_player(item.get("link") or item.get("url") or "")
        elif isinstance(items, dict):
            for value in items.values():
                if isinstance(value, dict):
                    add_player(value.get("link") or value.get("url") or "")
                elif isinstance(value, str) and value.startswith(("http", "/")):
                    add_player(value)
        for raw_data in re.findall(r"[?&]data=([^&\s\"'<>]+)", blob):
            decoded = _decode_base64(urllib.parse.unquote(raw_data))
            if decoded:
                blobs.append(decoded)
                scan_blob(decoded)

    for blob in list(blobs):
        scan_blob(blob)

    joined = "\n".join(blobs).replace("\\/", "/").replace("\\u0026", "&")
    nekomux: list[str] = []
    for match in re.findall(r"player\.nekomux\.com/episode/(\d+)", joined, re.I):
        if match not in nekomux:
            nekomux.append(match)
    zpp: list[str] = []
    for match in re.findall(r"wp-json/zpp/v1/play\?id=([A-Za-z0-9]+)", joined, re.I):
        if match not in zpp:
            zpp.append(match)
    direct: list[str] = []
    for match in re.findall(r'https?://[^\s"\'<>]+\.(?:m3u8|mp4)(?:\?[^\s"\'<>]*)?', joined, re.I):
        url = match.replace("&amp;", "&")
        if url not in direct:
            direct.append(url)
    return {"nekomux": nekomux, "zpp": zpp, "direct": direct, "players": players}


def _nekomux_source(episode_id: str) -> tuple[dict | None, str]:
    source_url = f"{NEKOMUX_ORIGIN}/episode/{episode_id}/source"
    headers = {
        "Accept": "application/json,text/plain,*/*",
        "Referer": f"{NEKOMUX_ORIGIN}/episode/{episode_id}",
        "Origin": NEKOMUX_ORIGIN,
    }
    last_error = "source request failed"
    for attempt in range(4):
        _NEKO_SOURCE_GATE.acquire()
        try:
            result = fetch_full(source_url, headers, retries=0, timeout=20)
        finally:
            _NEKO_SOURCE_GATE.release()
        if not result:
            last_error = "source network error"
            time.sleep(min(4.0, 1.0 + attempt))
            continue
        status, body, _final_url, response_headers = result
        if status == 429:
            retry_after = 30
            try:
                retry_after = int(float(response_headers.get("retry-after", retry_after)))
            except (TypeError, ValueError):
                pass
            _NEKO_SOURCE_GATE.cooldown(retry_after, f"(episode {episode_id})")
            continue
        try:
            data = json.loads(body)
        except ValueError:
            data = None
        if status == 200 and isinstance(data, dict) and data.get("ok") is not False and data.get("url"):
            return data, ""
        if status in (400, 404, 410):
            return None, f"nekomux {episode_id}: source unavailable ({status})"
        last_error = f"source HTTP {status}" if status != 200 else "source response was not usable"
        time.sleep(min(4.0, 1.0 + attempt))
    return None, f"nekomux {episode_id}: {last_error}"


def _nekomux_stream(episode_id: str, page_url: str, retries: int) -> tuple[dict | None, str]:
    data, source_error = _nekomux_source(episode_id)
    if not data:
        return None, source_error or f"nekomux {episode_id}: source request failed"
    url = str(data.get("url") or "").replace("\\/", "/").strip()
    if not url.startswith("https://"):
        return None, f"nekomux {episode_id}: no source URL"
    parsed = urllib.parse.urlsplit(url)
    if parsed.query or parsed.netloc.lower() != "cdn.nekomux.com":
        return None, f"nekomux {episode_id}: source URL is signed or not on cdn.nekomux.com"
    kind = str(data.get("type") or ("hls" if ".m3u8" in parsed.path.lower() else "mp4")).lower()
    if kind not in ("hls", "mp4"):
        return None, f"nekomux {episode_id}: unsupported type {kind}"
    quality = ""
    audio: list[str] = []
    if kind == "hls":
        result = fetch(url, {"Referer": NEKOMUX_ORIGIN + "/"}, retries=max(retries, 3), timeout=20, backoff=1.3)
        if not result or result[0] != 200 or not result[1].lstrip().startswith("#EXTM3U"):
            return None, f"nekomux {episode_id}: master playlist is not playable"
        info = parse_master(result[1])
        quality = quality_label(info["heights"])
        audio = info["audio"]
    return {
        "url": url,
        "player": "nekomux",
        "type": kind,
        "quality": quality or "Auto",
        "audio": audio,
        "stable": True,
    }, ""


def _zpp_stream(play_id: str, page_url: str, retries: int) -> tuple[dict | None, str]:
    url = f"{BASE_URL}/wp-json/zpp/v1/hls?id={urllib.parse.quote(play_id, safe='')}"
    headers = {"Referer": page_url or BASE_URL + "/", "Origin": BASE_URL}
    result = fetch(url, headers, retries=min(max(retries, 1), 2), timeout=25)
    if not result or result[0] != 200 or not result[1].lstrip().startswith("#EXTM3U"):
        return None, f"zpp {play_id}: no playlist"
    info = parse_master(result[1])
    return {
        "url": url,
        "player": "zpp",
        "type": "hls",
        "quality": quality_label(info["heights"]),
        "audio": info["audio"],
        "stable": True,
        "headers": {
            "Referer": BASE_URL + "/",
            "Origin": BASE_URL,
            "User-Agent": USER_AGENT,
        },
    }, ""


def _direct_stream(url: str, retries: int) -> tuple[dict | None, str]:
    parsed = urllib.parse.urlsplit(url)
    if parsed.query:
        return None, "direct URL is signed"
    kind = "hls" if ".m3u8" in parsed.path.lower() else "mp4"
    quality = "Auto"
    audio: list[str] = []
    if kind == "hls":
        result = fetch(url, retries=retries, timeout=20)
        if not result or result[0] != 200 or not result[1].lstrip().startswith("#EXTM3U"):
            return None, "direct playlist is not playable"
        info = parse_master(result[1])
        quality = quality_label(info["heights"])
        audio = info["audio"]
    return {
        "url": url,
        "player": parsed.netloc.lower(),
        "type": kind,
        "quality": quality,
        "audio": audio,
        "stable": True,
    }, ""


def resolve_video(page_url: str, retries: int = 2) -> tuple[list[dict], str]:
    """Return (stream records, error text) for one episode or movie page."""
    page = fetch_site_full(
        page_url, {"Referer": mirror_base(log=None) + "/"}, retries=retries, timeout=25
    )
    if not page or page[0] != 200 or not page[1]:
        status = page[0] if page else "network error"
        return [], f"episode page failed ({status})"
    candidates = extract_player_candidates(page[1])
    errors: list[str] = []

    def try_candidates(found: dict) -> dict | None:
        for episode_id in found.get("nekomux", [])[:2]:
            stream, error = _nekomux_stream(episode_id, page_url, retries)
            if stream:
                return stream
            if error:
                errors.append(error)
        for play_id in found.get("zpp", [])[:2]:
            stream, error = _zpp_stream(play_id, page_url, retries)
            if stream:
                return stream
            if error:
                errors.append(error)
        for direct_url in found.get("direct", [])[:2]:
            stream, error = _direct_stream(direct_url, retries)
            if stream:
                return stream
            if error:
                errors.append(error)
        return None

    stream = try_candidates(candidates)
    if stream:
        return [stream], ""

    # Old-theme pages keep their players in iframe tabs. Read the iframes too.
    for player_url in candidates.get("players", [])[:4]:
        zpp_match = re.search(r"wp-json/zpp/v1/play\?id=([A-Za-z0-9]+)", player_url, re.I)
        if zpp_match:
            stream, error = _zpp_stream(zpp_match.group(1), page_url, retries)
            if stream:
                return [stream], ""
            if error:
                errors.append(error)
            continue
        kwargs = {"retries": min(max(retries, 1), 2), "timeout": 20}
        player_page = (
            fetch_site_full(player_url, {"Referer": page_url}, **kwargs)
            if is_mirror_url(player_url)
            else fetch_full(player_url, {"Referer": page_url}, **kwargs)
        )
        if not player_page or player_page[0] != 200 or not player_page[1]:
            continue
        stream = try_candidates(extract_player_candidates(player_page[1]))
        if stream:
            return [stream], ""

    if not errors:
        errors.append("no supported player in episode page")
    return [], "; ".join(errors)


def video_key(title: dict, video: dict | None) -> str:
    if title.get("type") == "movie":
        return "movie"
    video = video or {}
    return f"s{int(video.get('season') or 1):02d}e{int(video.get('episode') or 1):03d}"


def video_id(title_id: str, title: dict, key: str) -> str:
    return title_id if title.get("type") == "movie" else f"{title_id}-{key}"


def _job_page_url(title: dict, video: dict | None) -> str:
    if video and video.get("url"):
        return video["url"]
    return title.get("url", "")


def build_jobs(index: dict, log: Callable[[str], None] = print) -> list[dict]:
    jobs: list[dict] = []
    for title_id in sorted(index.get("items", {})):
        entry = index["items"][title_id]
        if not entry.get("active"):
            continue
        title = read_json(TITLES_DIR / f"{title_id}.json", None)
        if not title:
            continue
        book = read_json(STREAMS_DIR / f"{title_id}.json", {}) or {}
        old_videos = book.get("videos") or {}
        rank = entry.get("latest_rank")
        rank_value = int(rank) if rank is not None else 10**9
        if title.get("type") == "movie":
            video = (title.get("videos") or [None])[0]
            key = "movie"
            jobs.append(
                {
                    "title_id": title_id,
                    "title": title,
                    "key": key,
                    "video_id": video_id(title_id, title, key),
                    "video": video,
                    "page_url": _job_page_url(title, video),
                    "old": old_videos.get(key),
                    "depth": 0,
                    "rank": rank_value,
                }
            )
            continue
        series_videos = sorted(
            title.get("videos") or [],
            key=lambda value: (int(value.get("season") or 1), int(value.get("episode") or 1)),
        )
        total = len(series_videos)
        for position, video in enumerate(series_videos):
            key = video_key(title, video)
            jobs.append(
                {
                    "title_id": title_id,
                    "title": title,
                    "key": key,
                    "video_id": video_id(title_id, title, key),
                    "video": video,
                    "page_url": _job_page_url(title, video),
                    "old": old_videos.get(key),
                    # 0 = newest episode of this title, 1 = previous episode, ...
                    "depth": total - 1 - position,
                    "rank": rank_value,
                }
            )
    return jobs


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _age_hours(value: str | None) -> float:
    then = _parse_iso(value)
    if not then:
        return 1e9
    return max(0.0, (datetime.now(timezone.utc) - then).total_seconds() / 3600.0)


def _needs_resolution(job: dict, refresh_days: float, retry_hours: float, refresh_all: bool) -> bool:
    old = job.get("old")
    if refresh_all or not old:
        return True
    age = _age_hours(old.get("checked"))
    if old.get("streams"):
        return age >= refresh_days * 24.0
    return age >= retry_hours


def _pending_sort_key(job: dict) -> tuple:
    """Newest episode of every title first, then go back one episode at a time."""
    old = job.get("old")
    checked = (old or {}).get("checked") or ""
    if not old or not old.get("streams"):
        return (0, job.get("depth", 0), job.get("rank", 10**9), checked, job["title_id"], job["key"])
    return (1, checked, job.get("depth", 0), job.get("rank", 10**9), job["title_id"], job["key"])


def refresh_streams(
    *,
    workers: int = 8,
    retries: int = 3,
    limit: int = 0,
    refresh_days: float = 7.0,
    retry_hours: float = 6.0,
    refresh_all: bool = False,
    log: Callable[[str], None] = print,
) -> dict:
    """Resolve missing or stale streams and save them under data/db/streams/."""
    index = read_json(INDEX_PATH, None)
    if not index:
        raise RuntimeError("Missing data/db/index.json. Run the catalog step first.")
    STREAMS_DIR.mkdir(parents=True, exist_ok=True)

    jobs = build_jobs(index, log)
    pending = [job for job in jobs if _needs_resolution(job, refresh_days, retry_hours, refresh_all)]
    pending.sort(key=_pending_sort_key)
    if limit and limit > 0:
        pending = pending[:limit]
    log(f"[streams] {len(jobs)} video(s) in database, {len(pending)} need resolution")
    if pending:
        log(
            f"[streams] Nekomux /source allows 30 requests/minute; pacing at "
            f"{NEKOMUX_LIMIT} per {int(NEKOMUX_WINDOW_SECONDS)}s"
        )

    # Load each title's stream book once and keep it in memory during this run.
    books: dict[str, dict] = {}
    lock = threading.Lock()
    dirty: set[str] = set()
    stats = {"resolved": 0, "empty": 0, "changed_titles": 0}

    def get_book(title_id: str) -> dict:
        book = books.get(title_id)
        if book is None:
            book = read_json(STREAMS_DIR / f"{title_id}.json", None) or {
                "id": title_id,
                "videos": {},
            }
            book.setdefault("videos", {})
            books[title_id] = book
        return book

    def flush(force: bool = False) -> None:
        with lock:
            ids = sorted(dirty)
            dirty.clear()
        for title_id in ids:
            if write_json(STREAMS_DIR / f"{title_id}.json", books[title_id]):
                stats["changed_titles"] += 1

    stop = threading.Event()
    finished = 0

    def work(job: dict) -> None:
        nonlocal finished
        if stop.is_set():
            return
        streams: list[dict] = []
        error = ""
        if job["page_url"]:
            try:
                streams, error = resolve_video(job["page_url"], retries=retries)
            except Exception as exc:
                error = f"resolver error: {exc}"
        else:
            error = "no episode page URL"

        with lock:
            book = get_book(job["title_id"])
            old = book["videos"].get(job["key"]) or {}
            if streams:
                record = {"checked": utc_now(), "streams": streams}
                if error:
                    record["warning"] = error
                book["videos"][job["key"]] = record
                stats["resolved"] += 1
            else:
                stats["empty"] += 1
                if old.get("streams"):
                    # Keep a previously working URL; only record the failed refresh.
                    old = dict(old)
                    old["last_error"] = error or "no supported player"
                    old["last_error_at"] = utc_now()
                    book["videos"][job["key"]] = old
                else:
                    book["videos"][job["key"]] = {"checked": utc_now(), "streams": [], "error": error}
            dirty.add(job["title_id"])
            finished += 1
            if finished % 100 == 0:
                log(
                    f"[streams] {finished}/{len(pending)} done "
                    f"({stats['resolved']} resolved, {stats['empty']} empty)"
                )
        if finished % 100 == 0:
            flush()

    started = time.time()
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            futures = [pool.submit(work, job) for job in pending]
            for future in concurrent.futures.as_completed(futures):
                try:
                    future.result()
                except Exception as exc:
                    log(f"[streams] worker failed: {exc}")
    finally:
        stop.set()
        flush(force=True)

    elapsed = time.time() - started
    log(
        f"[streams] done in {elapsed:.1f}s: {stats['resolved']} resolved, "
        f"{stats['empty']} empty, {stats['changed_titles']} title file(s) changed"
    )
    return stats


def any_streams(index: dict, title_id: str) -> int:
    book = read_json(STREAMS_DIR / f"{title_id}.json", {}) or {}
    return sum(1 for value in (book.get("videos") or {}).values() if value.get("streams"))
