"""Shared helpers for the AnimeWorld scraper. Uses only the Python standard library."""

from __future__ import annotations

import html
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASE_URL = "https://watchanimeworld.ro"
SITE_NAME = "Anime World"
SITE_TAG = "animeworld"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
DB_DIR = DATA_DIR / "db"
TITLES_DIR = DB_DIR / "titles"
STREAMS_DIR = DB_DIR / "streams"
INDEX_PATH = DB_DIR / "index.json"
ADDON_DIR = ROOT / "addon"

DEFAULT_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch_full(
    url: str,
    headers: dict[str, str] | None = None,
    *,
    data: bytes | None = None,
    method: str | None = None,
    timeout: int = 25,
    retries: int = 2,
    backoff: float = 0.8,
):
    """Return (status, body, final_url, lower-case headers), or None on network failure."""
    request_headers = dict(DEFAULT_HEADERS)
    if headers:
        request_headers.update(headers)
    req_method = method or ("POST" if data is not None else "GET")
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, data=data, headers=request_headers, method=req_method)
            with urllib.request.urlopen(req, timeout=timeout) as response:
                raw = response.read()
                charset = response.headers.get_content_charset() or "utf-8"
                body = raw.decode(charset, "replace")
                response_headers = {key.lower(): value for key, value in response.headers.items()}
                return response.status, body, response.geturl(), response_headers
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read().decode("utf-8", "replace")
            except Exception:
                body = ""
            response_headers = {key.lower(): value for key, value in exc.headers.items()}
            if exc.code == 404:
                return exc.code, body, url, response_headers
        except Exception:  # network error, timeout, DNS, TLS
            pass
        if attempt < retries:
            time.sleep(backoff * (attempt + 1))
    return None


def fetch(
    url: str,
    headers: dict[str, str] | None = None,
    **kwargs,
):
    """Return (status, body, final_url), or None when every attempt fails at network level."""
    result = fetch_full(url, headers, **kwargs)
    if not result:
        return None
    return result[0], result[1], result[2]


def fetch_text(url: str, headers: dict[str, str] | None = None, **kwargs):
    """Return the body for a successful (2xx) request, else None."""
    result = fetch(url, headers, **kwargs)
    if not result:
        return None
    status, body, _final_url = result
    if not 200 <= status < 300 or not body:
        return None
    return body


def fetch_json(url: str, headers: dict[str, str] | None = None, **kwargs):
    result = fetch(url, headers, **kwargs)
    if not result:
        return None
    status, body, _final_url = result
    if not 200 <= status < 300 or not body:
        return None
    try:
        return json.loads(body)
    except ValueError:
        return None


def clean_text(value: str | None) -> str:
    text = str(value or "")
    text = re.sub(r"<script\b[\s\S]*?</script>", " ", text, flags=re.I)
    text = re.sub(r"<style\b[\s\S]*?</style>", " ", text, flags=re.I)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"</p\s*>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = text.replace("\u00a0", " ")
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def inline_text(value: str | None) -> str:
    return re.sub(r"\s+", " ", clean_text(value)).strip()


def parse_show_date(value: str | None) -> str:
    """Convert 'August 9, 2026' to '2026-08-09'. Return '' when unknown."""
    text = inline_text(value)
    if not text:
        return ""
    match = re.search(r"(\d{4})-(\d{2})-(\d{2})", text)
    if match:
        return match.group(0)
    for fmt in ("%B %d, %Y", "%b %d, %Y", "%d %B %Y", "%d %b %Y"):
        try:
            return datetime.strptime(text, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return ""


def slugify(value: str) -> str:
    text = str(value or "").lower()
    text = re.sub(r"&#0?38;|&amp;", " and ", text)
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    return text or "item"


def read_json(path: Path, default=None):
    try:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return default


def write_json(path: Path, value, *, compact: bool = True) -> bool:
    """Write JSON only when its bytes changed. Return True when the file changed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if compact:
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    else:
        text = json.dumps(value, ensure_ascii=False, indent=2)
    try:
        if path.read_text(encoding="utf-8") == text:
            return False
    except OSError:
        pass
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
    return True


def absolute_url(href: str, base: str = BASE_URL + "/") -> str:
    href = html.unescape(str(href or "").strip())
    if not href:
        return ""
    return urllib.parse.urljoin(base, href)


def normalize_site_url(url: str) -> str:
    """Canonical page URL without query, fragment or trailing slash differences."""
    parsed = urllib.parse.urlsplit(absolute_url(url))
    path = parsed.path or "/"
    if not path.endswith("/"):
        path += "/"
    return urllib.parse.urlunsplit((parsed.scheme or "https", parsed.netloc, path, "", ""))


def is_site_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    host = parsed.netloc.lower().removeprefix("www.")
    return host == "watchanimeworld.ro" and not parsed.path.lower().endswith(
        (".jpg", ".jpeg", ".png", ".webp", ".gif", ".css", ".js")
    )
