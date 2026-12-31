import base64
import json
import tempfile
import unittest
from pathlib import Path

from scraper.build_addon import _poster_url, build_addon
from scraper.catalog import parse_episodes, parse_listing_html, parse_title_html
from scraper.common import normalize_site_url, parse_show_date, slugify
from scraper.streams import (
    extract_player_candidates,
    parse_master,
    quality_label,
    video_id,
    video_key,
)

SERIES_HTML = """
<html><head>
<meta property="og:image" content="https://i1.wp.com/watchanimeworld.ro/wp-content/uploads/poster.jpg?resize=247,350">
</head><body>
<h1 class="entry-title">Test Series</h1>
<div class="entry-content" itemprop="description"><p>A test series &amp; more.</p></div>
<div class="info-content"><div class="spe">
<span><b>Status:</b> Ongoing</span>
<span><b>Network:</b> Test Net</span>
<span><b>Studio:</b> Test Studio</span>
<span><b>Released:</b> 2024-04-01</span>
<span><b>Duration:</b> 24 min</span>
<span><b>Type:</b> TV</span>
<span><b>Episodes:</b> 2</span>
</div></div>
<div class="genxed"><a href="https://watchanimeworld.ro/genres/action/">Action</a><a href="https://watchanimeworld.ro/genres/fantasy/">Fantasy</a></div>
<div class="eplister"><ul>
<li><div class="epl-num">1x2</div><div class="epl-title">Second</div><div class="epl-date">April 2, 2024</div><div class="epl-sub">Dub</div><a href="https://watchanimeworld.ro/test-series-season-1-episode-2/">Episode 2</a></li>
<li><div class="epl-num">1x1</div><div class="epl-title">First</div><div class="epl-date">April 1, 2024</div><div class="epl-sub">Dub</div><a href="https://watchanimeworld.ro/test-series-season-1-episode-1/">Episode 1</a></li>
</ul></div>
</body></html>
"""

MOVIE_HTML = """
<html><head><meta property="og:image" content="https://i1.wp.com/watchanimeworld.ro/wp-content/uploads/movie.jpg"></head><body>
<h1 class="entry-title">Test Movie</h1>
<div class="entry-content" itemprop="description">A movie description.</div>
<div class="info-content"><span><b>Status:</b> Completed</span><span><b>Released:</b> 2024-05-01</span><span><b>Type:</b> Movie</span></div>
<div class="genxed"><a href="https://watchanimeworld.ro/genres/action/">Action</a></div>
<div class="eplister"><ul>
<li><div class="epl-num">1</div><div class="epl-title">Test Movie</div><div class="epl-date">May 1, 2024</div><a href="https://watchanimeworld.ro/test-movie-episode-1/">Watch</a></li>
</ul></div>
</body></html>
"""

EMPTY_HTML = SERIES_HTML.split('<div class="eplister">')[0] + '<div class="eplister"><ul></ul></div></body></html>'

MASTER = """#EXTM3U
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="Hindi",LANGUAGE="hi"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="Tamil",LANGUAGE="ta"
#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="s",NAME="English"
#EXT-X-STREAM-INF:BANDWIDTH=1000,RESOLUTION=1280x720,AUDIO="a"
720.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=2000,RESOLUTION=1920x1080,AUDIO="a"
1080.m3u8
"""


class ParseTests(unittest.TestCase):
    def test_show_date(self):
        self.assertEqual(parse_show_date("August 9, 2026"), "2026-08-09")
        self.assertEqual(parse_show_date("2026-12-18"), "2026-12-18")
        self.assertEqual(parse_show_date(""), "")

    def test_slug_and_url(self):
        self.assertEqual(slugify("Slice of Life"), "slice-of-life")
        self.assertEqual(
            normalize_site_url("https://watchanimeworld.ro/test-series?x=1#top"),
            "https://watchanimeworld.ro/test-series/",
        )

    def test_series_title_page(self):
        listing = {"url": "https://watchanimeworld.ro/test-series/", "name": "Test Series", "site_type": "TV"}
        title = parse_title_html(SERIES_HTML, listing)
        self.assertEqual(title["type"], "series")
        self.assertEqual(title["name"], "Test Series")
        self.assertEqual(title["description"], "A test series & more.")
        self.assertEqual(title["poster"], "https://i1.wp.com/watchanimeworld.ro/wp-content/uploads/poster.jpg")
        self.assertEqual([g["name"] for g in title["genres"]], ["Action", "Fantasy"])
        self.assertEqual(title["status"], "Ongoing")
        self.assertEqual(title["runtime"], "24 min")
        self.assertEqual(title["studio"], "Test Studio")
        self.assertEqual(title["latest"], "2024-04-02")
        self.assertEqual([v["episode"] for v in title["videos"]], [1, 2])
        self.assertEqual(title["videos"][0]["title"], "First")
        self.assertEqual(title["videos"][1]["released"], "2024-04-02")

    def test_movie_title_page(self):
        listing = {"url": "https://watchanimeworld.ro/test-movie/", "name": "Test Movie", "site_type": "Movie"}
        title = parse_title_html(MOVIE_HTML, listing)
        self.assertEqual(title["type"], "movie")
        self.assertEqual(len(title["videos"]), 1)
        self.assertEqual(title["videos"][0]["url"], "https://watchanimeworld.ro/test-movie-episode-1/")
        self.assertEqual(title["videos"][0]["season"], 0)
        self.assertEqual(video_key(title, title["videos"][0]), "movie")
        self.assertEqual(video_id("aw-0002", title, "movie"), "aw-0002")

    def test_empty_episode_list(self):
        listing = {"url": "https://watchanimeworld.ro/test-series/", "name": "Test Series", "site_type": "TV"}
        title = parse_title_html(EMPTY_HTML, listing)
        self.assertEqual(title["videos"], [])
        self.assertEqual(parse_episodes(EMPTY_HTML, listing["url"], False), [])

    def test_listing_cards(self):
        html = """
        <article class="bs">
          <a href="https://watchanimeworld.ro/test-series/" itemprop="url" title="Test"><h2 itemprop="headline">Test Series</h2></a>
          <div class="typez TV">TV</div>
        </article>
        """
        items = parse_listing_html(html)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["url"], "https://watchanimeworld.ro/test-series/")
        self.assertEqual(items[0]["name"], "Test Series")
        self.assertEqual(items[0]["site_type"], "TV")

    def test_video_ids(self):
        title = {"type": "series"}
        video = {"season": 2, "episode": 7}
        key = video_key(title, video)
        self.assertEqual(key, "s02e007")
        self.assertEqual(video_id("aw-0042", title, key), "aw-0042-s02e007")

    def test_player_candidates(self):
        zpp_html = '<iframe src="https://watchanimeworld.ro/wp-json/zpp/v1/play?id=abc123"></iframe>'
        encoded = base64.b64encode(zpp_html.encode()).decode()
        html = f"""
        <iframe src="https://player.nekomux.com/episode/8310"></iframe>
        <option value="{encoded}">Server 2</option>
        """
        candidates = extract_player_candidates(html)
        self.assertEqual(candidates["nekomux"], ["8310"])
        self.assertEqual(candidates["zpp"], ["abc123"])

    def test_poster_cdn(self):
        self.assertEqual(
            _poster_url("https://watchanimeworld.ro/wp-content/uploads/a.jpg"),
            "https://i0.wp.com/watchanimeworld.ro/wp-content/uploads/a.jpg",
        )
        self.assertEqual(_poster_url("https://i1.wp.com/x.jpg"), "https://i1.wp.com/x.jpg")

    def test_master_parse(self):
        info = parse_master(MASTER)
        self.assertEqual(info["heights"], [1080, 720])
        self.assertEqual(info["audio"], ["Hindi", "Tamil"])
        self.assertEqual(quality_label(info["heights"]), "1080p")
        self.assertEqual(quality_label([]), "Auto")


class BuildTests(unittest.TestCase):
    def test_static_addon_from_database(self):
        series = parse_title_html(
            SERIES_HTML,
            {"url": "https://watchanimeworld.ro/test-series/", "name": "Test Series", "site_type": "TV"},
        )
        movie = parse_title_html(
            MOVIE_HTML,
            {"url": "https://watchanimeworld.ro/test-movie/", "name": "Test Movie", "site_type": "Movie"},
        )
        with tempfile.TemporaryDirectory() as tmp_name:
            root = Path(tmp_name)
            titles_dir = root / "titles"
            streams_dir = root / "streams"
            titles_dir.mkdir()
            streams_dir.mkdir()
            index = {
                "version": 1,
                "site": "https://watchanimeworld.ro",
                "next_id": 3,
                "items": {
                    "aw-0001": {
                        "url": series["url"],
                        "type": "series",
                        "name": series["name"],
                        "active": True,
                        "latest": "2024-04-02",
                        "poster": series["poster"],
                        "latest_rank": 0,
                    },
                    "aw-0002": {
                        "url": movie["url"],
                        "type": "movie",
                        "name": movie["name"],
                        "active": True,
                        "latest": "2024-05-01",
                        "poster": movie["poster"],
                    },
                },
            }
            (root / "index.json").write_text(json.dumps(index), encoding="utf-8")
            (titles_dir / "aw-0001.json").write_text(json.dumps(series), encoding="utf-8")
            (titles_dir / "aw-0002.json").write_text(json.dumps(movie), encoding="utf-8")
            (streams_dir / "aw-0001.json").write_text(
                json.dumps(
                    {
                        "id": "aw-0001",
                        "videos": {
                            "s01e002": {
                                "checked": "2026-01-01T00:00:00Z",
                                "streams": [
                                    {
                                        "url": "https://cdn.nekomux.com/hls/TEST/master.m3u8",
                                        "player": "nekomux",
                                        "type": "hls",
                                        "quality": "1080p",
                                        "audio": ["Hindi", "Tamil"],
                                    }
                                ],
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            (streams_dir / "aw-0002.json").write_text(
                json.dumps(
                    {
                        "id": "aw-0002",
                        "videos": {
                            "movie": {
                                "checked": "2026-01-01T00:00:00Z",
                                "streams": [
                                    {
                                        "url": "https://watchanimeworld.ro/wp-json/zpp/v1/hls?id=abc",
                                        "player": "zpp",
                                        "type": "hls",
                                        "quality": "720p",
                                        "audio": [],
                                        "headers": {
                                            "Referer": "https://watchanimeworld.ro/",
                                            "Origin": "https://watchanimeworld.ro",
                                        },
                                    }
                                ],
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            addon_dir = root / "addon"
            stats_path = root / "stats.json"
            summary = build_addon(
                index_path=root / "index.json",
                titles_dir=titles_dir,
                streams_dir=streams_dir,
                addon_dir=addon_dir,
                stats_path=stats_path,
                log=lambda *_args: None,
            )

            manifest = json.loads((addon_dir / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["id"], "org.freebuff.animeworld")
            self.assertEqual(manifest["types"], ["series", "movie"])
            self.assertIn("catalog", manifest["resources"])
            self.assertIn("stream", manifest["resources"])
            catalog_ids = {c["id"] for c in manifest["catalogs"]}
            self.assertIn("animeworld-latest", catalog_ids)
            self.assertIn("animeworld-series", catalog_ids)
            self.assertIn("animeworld-movies", catalog_ids)
            self.assertIn("animeworld-series-action", catalog_ids)
            self.assertEqual(manifest["name"], "Anime World")
            latest_entry = next(c for c in manifest["catalogs"] if c["id"] == "animeworld-latest")
            self.assertEqual(latest_entry["extra"][0]["name"], "genre")
            self.assertIn("Action", latest_entry["extra"][0]["options"])
            self.assertNotIn("skip", [e["name"] for e in latest_entry["extra"]])
            genre_file = addon_dir / "catalog" / "series" / "animeworld-latest" / "genre=Action.json"
            self.assertEqual(
                [m["id"] for m in json.loads(genre_file.read_text(encoding="utf-8"))["metas"]],
                ["aw-0001"],
            )

            latest = json.loads(
                (addon_dir / "catalog" / "series" / "animeworld-latest.json").read_text(encoding="utf-8")
            )
            self.assertEqual([m["id"] for m in latest["metas"]], ["aw-0001"])

            meta = json.loads((addon_dir / "meta" / "series" / "aw-0001.json").read_text(encoding="utf-8"))
            self.assertEqual(len(meta["videos"]), 2)
            self.assertEqual(meta["videos"][1]["id"], "aw-0001-s01e002")

            episode_two = json.loads(
                (addon_dir / "stream" / "series" / "aw-0001-s01e002.json").read_text(encoding="utf-8")
            )
            self.assertEqual(len(episode_two["streams"]), 1)
            stream = episode_two["streams"][0]
            self.assertEqual(stream["url"], "https://cdn.nekomux.com/hls/TEST/master.m3u8")
            self.assertIn("1080p", stream["name"])
            self.assertIn("Multi Audio", stream["name"])
            self.assertNotIn("proxyHeaders", stream["behaviorHints"])
            self.assertEqual(stream["behaviorHints"]["bingeGroup"], "animeworld-1080p-hindi-tamil")

            episode_one = json.loads(
                (addon_dir / "stream" / "series" / "aw-0001-s01e001.json").read_text(encoding="utf-8")
            )
            self.assertEqual(episode_one, {"streams": []})

            movie_stream = json.loads(
                (addon_dir / "stream" / "movie" / "aw-0002.json").read_text(encoding="utf-8")
            )
            self.assertEqual(movie_stream["streams"][0]["url"], "https://watchanimeworld.ro/wp-json/zpp/v1/hls?id=abc")
            self.assertEqual(
                movie_stream["streams"][0]["behaviorHints"]["proxyHeaders"]["request"]["Origin"],
                "https://watchanimeworld.ro",
            )

            self.assertEqual(summary["titles_active"], 2)
            self.assertEqual(summary["videos"], 3)
            self.assertEqual(summary["streams_available"], 2)
            self.assertEqual(summary["streams_empty"], 1)
            self.assertEqual(json.loads(stats_path.read_text(encoding="utf-8"))["videos"], 3)


if __name__ == "__main__":
    unittest.main()
