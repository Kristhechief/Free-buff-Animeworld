"""Build the static Stremio/Nuvio addon from the local AnimeWorld database.

Output layout (served directly by raw.githubusercontent.com):
  addon/manifest.json
  addon/catalog/<type>/<catalog id>.json
  addon/meta/<type>/<title id>.json
  addon/stream/<type>/<video id>.json

No server-side code is needed. Every stream file contains only a direct,
playable URL that Nuvio can open in its own player.
"""

from __future__ import annotations

import os
import re
import shutil
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Callable

from .common import (
    ADDON_DIR,
    BASE_URL,
    DATA_DIR,
    INDEX_PATH,
    ROOT,
    SITE_NAME,
    SITE_TAG,
    STREAMS_DIR,
    TITLES_DIR,
    read_json,
    slugify,
    write_json,
)
from .streams import video_id, video_key

MANIFEST_ID = "org.freebuff.animeworld"
ADDON_VERSION = "1.2.0"
TOP_SERIES_GENRES = 12
TOP_MOVIE_GENRES = 8
DESCRIPTION_LIMIT = 420
CATALOG_PAGE_SIZE = 60
POSTER_CDN = "https://i0.wp.com/"


def _poster_url(value) -> str:
    """Serve site-hosted images through the public WordPress CDN to avoid hotlink blocks."""
    url = str(value or "").strip()
    if url.startswith(BASE_URL + "/wp-content/"):
        return POSTER_CDN + url.split("://", 1)[1]
    return url


def _text(value, limit: int = 0) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if limit and len(text) > limit:
        return text[: limit - 1].rstrip() + "…"
    return text


def _genre_names(title: dict) -> list[str]:
    names: list[str] = []
    for genre in title.get("genres") or []:
        name = _text(genre.get("name") if isinstance(genre, dict) else genre)
        if name and name not in names:
            names.append(name)
    return names


def _meta_preview(title: dict) -> dict:
    item = {
        "id": title["id"],
        "type": title["type"],
        "name": title.get("name") or title["id"],
        "poster": _poster_url(title.get("poster")),
        "posterShape": "poster",
    }
    if title.get("description"):
        item["description"] = _text(title["description"], DESCRIPTION_LIMIT)
    if title.get("year"):
        item["releaseInfo"] = str(title["year"])
    genres = _genre_names(title)
    if genres:
        item["genres"] = genres
    if title.get("latest"):
        item["released"] = title["latest"] + "T00:00:00.000Z"
    return item


def _episode_label(video: dict) -> str:
    season = int(video.get("season") or 1)
    episode = int(video.get("episode") or 1)
    title = _text(video.get("title"))
    if title and title.lower() not in (f"episode {episode}", str(episode)):
        return f"{season}x{episode} - {title}"
    return f"{season}x{episode}"


def _episode_video_id(title: dict, key: str) -> str:
    return video_id(title["id"], title, key)


def _meta_object(title: dict) -> dict:
    name = title.get("name") or title["id"]
    description_parts: list[str] = []
    if title.get("description"):
        description_parts.append(_text(title["description"]))
    info_lines: list[str] = []
    if title.get("studio"):
        info_lines.append(f"Studio: {title['studio']}")
    if title.get("network"):
        info_lines.append(f"Network: {title['network']}")
    if title.get("status"):
        info_lines.append(f"Status: {title['status']}")
    if title.get("runtime"):
        info_lines.append(f"Duration: {title['runtime']}")
    if info_lines:
        description_parts.append("\n".join(info_lines))
    meta = {
        "id": title["id"],
        "type": title["type"],
        "name": name,
        "poster": _poster_url(title.get("poster")),
        "posterShape": "poster",
    }
    if title.get("background"):
        meta["background"] = _poster_url(title["background"])
    if description_parts:
        meta["description"] = "\n\n".join(description_parts)
    genres = _genre_names(title)
    if genres:
        meta["genres"] = genres
    if title.get("year"):
        meta["releaseInfo"] = str(title["year"])
    if title.get("released"):
        meta["released"] = title["released"] + "T00:00:00.000Z"
    if title.get("runtime"):
        meta["runtime"] = _text(title["runtime"])
    meta["website"] = title.get("url") or BASE_URL + "/"

    if title.get("type") == "series":
        videos: list[dict] = []
        for video in sorted(
            title.get("videos") or [],
            key=lambda value: (int(value.get("season") or 1), int(value.get("episode") or 1)),
        ):
            key = video_key(title, video)
            entry = {
                "id": _episode_video_id(title, key),
                "title": _episode_label(video),
                "season": int(video.get("season") or 1),
                "episode": int(video.get("episode") or 1),
            }
            if video.get("title"):
                entry["overview"] = _text(video["title"])
            if video.get("released"):
                entry["released"] = video["released"] + "T00:00:00.000Z"
            if title.get("poster"):
                entry["thumbnail"] = _poster_url(title["poster"])
            videos.append(entry)
        meta["videos"] = videos
    return meta


def _stream_object(title: dict, video: dict | None, stream: dict) -> dict:
    title_name = title.get("name") or title["id"]
    quality = _text(stream.get("quality") or "Auto")
    audio = [a for a in (_text(value) for value in stream.get("audio") or []) if a]
    kind = _text(stream.get("type") or "hls").lower()
    player = _text(stream.get("player") or "")

    if title.get("type") == "series" and video:
        season = int(video.get("season") or 1)
        episode = int(video.get("episode") or 1)
        episode_name = f"{title_name} {season}x{episode:02d}"
        base_name = f"{title_name}.S{season:02d}E{episode:03d}"
    else:
        episode_name = title_name
        base_name = title_name

    multi = len(audio) > 1
    if kind == "mp4":
        name = f"{SITE_NAME} {quality}" + (" • Multi Audio" if multi else "")
    else:
        name = f"{SITE_NAME} {quality}" + (" • Multi Audio" if multi else "")
        if not multi and len(audio) == 1:
            name += f" • {audio[0]}"

    title_lines = [episode_name + " - " + ("Multi Audio" if multi else (audio[0] if audio else "HLS"))]
    if audio:
        title_lines.append("Audio: " + ", ".join(audio))
    title_lines.append(f"Direct {kind.upper()} • {player or 'AnimeWorld'}")

    safe_base = re.sub(r'[\\/:*?"<>|]+', " ", base_name)
    safe_base = re.sub(r"\s+", ".", safe_base).strip(".")
    audio_tag = "-".join(slugify(value) for value in audio[:4]) if audio else "original"
    extension = "m3u8" if kind == "hls" else kind
    filename = f"{safe_base}.{quality}.{audio_tag}.{extension}"[:160]

    stream_object = {
        "name": name,
        "title": "\n".join(title_lines),
        "description": f"Playable {kind.upper()} stream from {SITE_NAME}. Nuvio plays it directly.",
        "url": stream["url"],
        "behaviorHints": {
            "filename": filename,
            "bingeGroup": f"{SITE_TAG}-{slugify(quality)}-{audio_tag}"[:64],
        },
    }
    headers = stream.get("headers") or {}
    if headers:
        stream_object["behaviorHints"]["proxyHeaders"] = {"request": headers}
    return stream_object


def _load_records(index: dict, titles_dir: Path = TITLES_DIR) -> list[dict]:
    """Load every known title, including inactive ones, so old links still resolve."""
    records: list[dict] = []
    for title_id in sorted(index.get("items", {})):
        entry = index["items"][title_id]
        title = read_json(titles_dir / f"{title_id}.json", None)
        if not title:
            continue
        title["id"] = title_id
        title["active"] = bool(entry.get("active"))
        title["type"] = title.get("type") or entry.get("type") or "series"
        if not title.get("name"):
            title["name"] = entry.get("name") or title_id
        if not title.get("poster"):
            title["poster"] = entry.get("poster") or ""
        if entry.get("latest_rank") is not None:
            title["latest_rank"] = entry["latest_rank"]
        records.append(title)
    return records


def _sort_key_name(title: dict):
    return ((title.get("name") or "").lower(), title["id"])


def _latest_sort_key(title: dict):
    name = (title.get("name") or "").lower()
    if title.get("latest_rank") is not None:
        return (0, int(title["latest_rank"]), name, title["id"])
    date_text = title.get("latest") or title.get("released") or ""
    try:
        ordinal = datetime.strptime(date_text, "%Y-%m-%d").toordinal()
    except ValueError:
        ordinal = 0
    return (1, -ordinal, name, title["id"])


def _catalog_records(records: list[dict]) -> list[dict]:
    """Catalog only active titles. Hide titles with no episodes, but keep their meta files and ids."""
    return [
        title
        for title in records
        if title.get("active", True) and (title["type"] == "movie" or title.get("videos"))
    ]


def _genre_catalog_defs(records: list[dict], kind: str, limit: int) -> list[dict]:
    counts: Counter[str] = Counter()
    names: dict[str, str] = {}
    by_slug: dict[str, list[dict]] = {}
    for title in records:
        if title["type"] != kind:
            continue
        seen: set[str] = set()
        for genre in title.get("genres") or []:
            slug = slugify(genre.get("slug") or genre.get("name") or "")
            name = _text(genre.get("name")) or slug.title()
            if not slug or slug in seen:
                continue
            seen.add(slug)
            counts[slug] += 1
            names.setdefault(slug, name)
            by_slug.setdefault(slug, []).append(title)
    ranked = sorted(counts, key=lambda slug: (-counts[slug], names[slug].lower()))[:limit]
    catalogs: list[dict] = []
    for slug in ranked:
        items = sorted(by_slug[slug], key=_sort_key_name)
        catalogs.append(
            {
                "type": kind,
                "id": f"{SITE_TAG}-{'series' if kind == 'series' else 'movie'}-{slug}",
                "name": names[slug],
                "titles": items,
            }
        )
    return catalogs


def catalog_definitions(records: list[dict]) -> list[dict]:
    listed = _catalog_records(records)
    latest = sorted([title for title in listed if title["type"] == "series"], key=_latest_sort_key)
    all_series = sorted([title for title in listed if title["type"] == "series"], key=_sort_key_name)
    movies = sorted([title for title in listed if title["type"] == "movie"], key=_sort_key_name)
    catalogs = [
        {"type": "series", "id": f"{SITE_TAG}-latest", "name": "Latest", "titles": latest},
        {"type": "series", "id": f"{SITE_TAG}-series", "name": "All", "titles": all_series},
        {"type": "movie", "id": f"{SITE_TAG}-movies", "name": "Movies", "titles": movies},
    ]
    catalogs.extend(_genre_catalog_defs(listed, "series", TOP_SERIES_GENRES))
    catalogs.extend(_genre_catalog_defs(listed, "movie", TOP_MOVIE_GENRES))
    return catalogs


def _catalog_genres(titles: list[dict]) -> list[str]:
    names: list[str] = []
    for title in titles:
        for name in _genre_names(title):
            if name not in names:
                names.append(name)
    return sorted(names, key=str.lower)


def _is_paged(catalog: dict) -> bool:
    return len(catalog["titles"]) > CATALOG_PAGE_SIZE


def manifest_object(catalogs: list[dict]) -> dict:
    entries: list[dict] = []
    for cat in catalogs:
        entry: dict = {"type": cat["type"], "id": cat["id"], "name": cat["name"]}
        extra: list[dict] = []
        genres = _catalog_genres(cat["titles"])
        if genres:
            extra.append({"name": "genre", "options": genres})
        if _is_paged(cat):
            extra.append({"name": "skip"})
            entry["pageSize"] = CATALOG_PAGE_SIZE
        if extra:
            entry["extra"] = extra
        entries.append(entry)
    return {
        "id": MANIFEST_ID,
        "version": ADDON_VERSION,
        "name": SITE_NAME,
        "description": (
            "Anime World catalog and streams. Catalogs come from the Anime World mirrors "
            "with fallback. Titles use stable site-owned IDs. "
            "Playable HLS links are resolved by GitHub Actions and served as static files."
        ),
        "types": ["series", "movie"],
        "resources": ["catalog", "meta", "stream"],
        "idPrefixes": ["aw-"],
        "catalogs": entries,
        "behaviorHints": {"configurable": False},
    }


def _write_catalog(tmp_dir: Path, catalog: dict) -> int:
    """Write one catalog as static pages, genre filters and genre+page files.

    Files match the Nuvio/Stremio extra path segment:
      <id>.json
      <id>/genre=<Name>.json
      <id>/skip=<n>.json
      <id>/genre=<Name>&skip=<n>.json
    """
    base = tmp_dir / "catalog" / catalog["type"]
    cid = catalog["id"]
    titles = catalog["titles"]
    paged = _is_paged(catalog)
    extra_dir = base / cid

    def write(path: Path, items: list[dict]) -> int:
        write_json(path, {"metas": [_meta_preview(title) for title in items]})
        return len(items)

    count = write(base / f"{cid}.json", titles[:CATALOG_PAGE_SIZE] if paged else titles)
    if paged:
        for skip in range(CATALOG_PAGE_SIZE, len(titles), CATALOG_PAGE_SIZE):
            write(extra_dir / f"skip={skip}.json", titles[skip : skip + CATALOG_PAGE_SIZE])
        write(extra_dir / f"skip={len(titles)}.json", [])

    for genre in _catalog_genres(titles):
        # Nuvio URL-encodes the genre value (space -> %20); raw GitHub decodes it
        # back, so the file name must use the plain genre name.
        subset = [title for title in titles if genre in _genre_names(title)]
        write(extra_dir / f"genre={genre}.json", subset[:CATALOG_PAGE_SIZE] if paged else subset)
        if paged:
            for skip in range(CATALOG_PAGE_SIZE, len(subset), CATALOG_PAGE_SIZE):
                write(extra_dir / f"genre={genre}&skip={skip}.json", subset[skip : skip + CATALOG_PAGE_SIZE])
            write(extra_dir / f"genre={genre}&skip={len(subset)}.json", [])
    return count


def build_addon(
    *,
    index_path: Path = INDEX_PATH,
    titles_dir: Path = TITLES_DIR,
    streams_dir: Path = STREAMS_DIR,
    addon_dir: Path = ADDON_DIR,
    stats_path: Path | None = None,
    log: Callable[[str], None] = print,
) -> dict:
    """Generate all static addon files. Returns summary counts."""
    index = read_json(index_path, None)
    if not index:
        raise RuntimeError("Missing data/db/index.json. Run the catalog step first.")
    records = _load_records(index, titles_dir)

    tmp_dir = addon_dir.parent / (addon_dir.name + ".tmp")
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir)
    (tmp_dir / "catalog").mkdir(parents=True, exist_ok=True)
    (tmp_dir / "meta").mkdir(parents=True, exist_ok=True)
    (tmp_dir / "stream").mkdir(parents=True, exist_ok=True)

    catalogs = catalog_definitions(records)
    write_json(tmp_dir / "manifest.json", manifest_object(catalogs), compact=False)

    catalog_counts: dict[str, int] = {}
    for catalog in catalogs:
        catalog_counts[catalog["id"]] = _write_catalog(tmp_dir, catalog)

    meta_count = 0
    video_count = 0
    stream_count = 0
    empty_stream_count = 0

    for title in records:
        title_type = title["type"]
        meta_path = tmp_dir / "meta" / title_type / f"{title['id']}.json"
        write_json(meta_path, _meta_object(title))
        meta_count += 1

        book = read_json(streams_dir / f"{title['id']}.json", {}) or {}
        stream_videos = book.get("videos") or {}

        if title_type == "movie":
            video = (title.get("videos") or [None])[0]
            key = "movie"
            target_id = video_id(title["id"], title, key)
            record = stream_videos.get(key) or {}
            streams = [
                _stream_object(title, video, stream)
                for stream in record.get("streams") or []
                if stream.get("url")
            ]
            write_json(tmp_dir / "stream" / title_type / f"{target_id}.json", {"streams": streams})
            video_count += 1
            stream_count += len(streams)
            if not streams:
                empty_stream_count += 1
            continue

        videos = sorted(
            title.get("videos") or [],
            key=lambda value: (int(value.get("season") or 1), int(value.get("episode") or 1)),
        )
        for video in videos:
            key = video_key(title, video)
            target_id = video_id(title["id"], title, key)
            record = stream_videos.get(key) or {}
            streams = [
                _stream_object(title, video, stream)
                for stream in record.get("streams") or []
                if stream.get("url")
            ]
            write_json(tmp_dir / "stream" / title_type / f"{target_id}.json", {"streams": streams})
            video_count += 1
            stream_count += len(streams)
            if not streams:
                empty_stream_count += 1

    if addon_dir.exists():
        shutil.rmtree(addon_dir)
    os.replace(tmp_dir, addon_dir)

    active_records = [title for title in records if title.get("active", True)]
    active_series = sum(1 for title in active_records if title["type"] == "series")
    active_movies = sum(1 for title in active_records if title["type"] == "movie")
    summary = {
        "site": BASE_URL,
        "titles_active": len(active_records),
        "titles_total": len(index.get("items", {})),
        "series": active_series,
        "movies": active_movies,
        "episodes": sum(
            1 for title in active_records if title["type"] == "series" for _ in title.get("videos") or []
        ),
        "videos": video_count,
        "streams_available": stream_count,
        "streams_empty": empty_stream_count,
        "catalogs": len(catalogs),
        "meta_files": meta_count,
    }
    if stats_path:
        write_json(stats_path, summary)
    log(
        f"[build] {len(records)} title(s), {video_count} video(s), "
        f"{stream_count} playable stream(s), {len(catalogs)} catalog(s)"
    )
    return summary


def main() -> int:
    build_addon(stats_path=DATA_DIR / "stats.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
