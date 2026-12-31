#!/usr/bin/env python3
"""Command line entry point for the AnimeWorld static addon pipeline."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scraper.build_addon import build_addon
from scraper.catalog import refresh_catalog
from scraper.common import DATA_DIR, INDEX_PATH, pick_mirror, read_json, set_preferred_mirror
from scraper.streams import refresh_streams


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Scrape AnimeWorld and build the static Nuvio addon.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--catalog-only", action="store_true", help="Only refresh the title catalog and database IDs.")
    mode.add_argument("--streams-only", action="store_true", help="Only resolve stream URLs; do not build addon files.")
    mode.add_argument("--build-only", action="store_true", help="Only rebuild the static addon from existing data.")
    parser.add_argument("--skip-catalog", action="store_true", help="Skip the catalog refresh step.")
    parser.add_argument("--skip-streams", action="store_true", help="Skip stream resolution.")
    parser.add_argument("--skip-build", action="store_true", help="Skip the addon build step.")
    parser.add_argument(
        "--mirror",
        default="",
        help="Try this mirror first, e.g. https://watchanimeworld.one (default: built-in mirror list).",
    )
    parser.add_argument("--catalog-workers", type=int, default=8, help="Concurrent title page fetches (default 8).")
    parser.add_argument("--stream-workers", type=int, default=8, help="Concurrent stream resolutions (default 8).")
    parser.add_argument("--retries", type=int, default=3, help="Network retries per request (default 3).")
    parser.add_argument("--max-titles", type=int, default=0, help="Limit title pages for a test run (0 = all).")
    parser.add_argument("--latest-pages", type=int, default=10, help="Homepage pages used to rank Latest Series (default 10).")
    parser.add_argument(
        "--streams-limit",
        type=int,
        default=0,
        help="Resolve at most this many missing/stale videos per run (0 = no limit).",
    )
    parser.add_argument(
        "--refresh-days",
        type=float,
        default=7.0,
        help="Re-check a working stream after this many days (default 7).",
    )
    parser.add_argument(
        "--retry-hours",
        type=float,
        default=6.0,
        help="Retry a video with no stream after this many hours (default 6).",
    )
    parser.add_argument("--refresh-streams", action="store_true", help="Re-resolve every video, including working ones.")
    parser.add_argument("--quiet", action="store_true", help="Only print the final summary.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    log = (lambda *_a, **_k: None) if args.quiet else print

    do_catalog = not (args.skip_catalog or args.streams_only or args.build_only)
    do_streams = not (args.skip_streams or args.catalog_only or args.build_only)
    do_build = not (args.skip_build or args.catalog_only or args.streams_only)
    # Explicit mode flags override the defaults above.
    if args.catalog_only:
        do_catalog, do_streams, do_build = True, False, False
    elif args.streams_only:
        do_catalog, do_streams, do_build = False, True, False
    elif args.build_only:
        do_catalog, do_streams, do_build = False, False, True

    if not (do_catalog or do_streams or do_build):
        print("Nothing to do: every step was skipped.")
        return 0

    if args.mirror:
        set_preferred_mirror(args.mirror)
    if do_catalog or do_streams:
        pick_mirror(log=log)

    summary: dict = {}
    if do_catalog:
        summary["catalog"] = refresh_catalog(
            workers=args.catalog_workers,
            retries=args.retries,
            max_titles=args.max_titles,
            latest_pages=args.latest_pages,
            log=log,
        )
    if do_streams:
        if not INDEX_PATH.exists():
            print("Missing data/db/index.json. Run with --catalog-only first.", file=sys.stderr)
            return 2
        summary["streams"] = refresh_streams(
            workers=args.stream_workers,
            retries=args.retries,
            limit=args.streams_limit,
            refresh_days=args.refresh_days,
            retry_hours=args.retry_hours,
            refresh_all=args.refresh_streams,
            log=log,
        )
    if do_build:
        if not INDEX_PATH.exists():
            print("Missing data/db/index.json. Run with --catalog-only first.", file=sys.stderr)
            return 2
        summary["build"] = build_addon(stats_path=DATA_DIR / "stats.json", log=log)

    print("Summary: " + ", ".join(f"{key}={value}" for key, value in summary.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
