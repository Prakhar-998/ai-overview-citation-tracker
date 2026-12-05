"""Read each Acme blog's SEO title (the <title> Yoast / Rank Math renders) and store it in the blogs CSV.

Read-only: one GET per blog page, reading only up to the end of <title>. The WordPress REST API isn't
exposed on acmehub.example/acme (the front end is Next.js), so the page head is the source. Nothing
is ever written to WordPress.
"""
from __future__ import annotations

import csv
import html
import logging
import os
import re
import time
from pathlib import Path
from typing import Callable, Optional

import requests

log = logging.getLogger(__name__)

SEO_TITLE = "seo_title"
USER_AGENT = "Mozilla/5.0 (compatible; acme-citation-tracker; read-only)"
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_OG_TITLE_RE = re.compile(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']*)["\']', re.I)
MAX_BYTES = 512 * 1024


def page_title(html_text: str) -> str:
    """The page's <title>, else og:title; entities decoded, whitespace collapsed."""
    m = _TITLE_RE.search(html_text) or _OG_TITLE_RE.search(html_text)
    return " ".join(html.unescape(m.group(1)).split()) if m else ""


def fetch_seo_title(url: str, session: Optional[requests.Session] = None, timeout: int = 20) -> str:
    """GET the page and read only until </title>. '' on any error."""
    session = session or requests.Session()
    try:
        with session.get(url, headers={"User-Agent": USER_AGENT}, timeout=timeout, stream=True) as resp:
            if resp.status_code != 200:
                log.warning("HTTP %d for %s", resp.status_code, url)
                return ""
            text = ""
            for chunk in resp.iter_content(chunk_size=16384, decode_unicode=True):
                text += chunk if isinstance(chunk, str) else chunk.decode("utf-8", "replace")
                if "</title>" in text.lower() or len(text) > MAX_BYTES:
                    break
            return page_title(text)
    except requests.RequestException as exc:
        log.warning("%s for %s", type(exc).__name__, url)
        return ""


def update_blogs_csv(path: Path, fetch: Callable[[str], str] = fetch_seo_title, refresh: bool = False,
                     delay: float = 0.5) -> dict:
    """Fill the seo_title column for every /acme/blog/ row (keeping every other column as it was).
    Rows that already have one are skipped unless `refresh`. Written to a temp file, then swapped in."""
    from tracker.match import is_acme

    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        fields = list(reader.fieldnames or [])
        rows = list(reader)
    if SEO_TITLE not in fields:
        fields.append(SEO_TITLE)
    url_key = next((k for k in fields if k.strip().lower() in ("url", "link", "permalink")), None)
    counts = {"fetched": 0, "missing": 0, "kept": 0, "skipped": 0}
    todo = [r for r in rows if url_key and is_acme(r.get(url_key) or "")]
    counts["skipped"] = len(rows) - len(todo)
    for i, row in enumerate(todo, 1):
        if row.get(SEO_TITLE) and not refresh:
            counts["kept"] += 1
            continue
        title = fetch(row[url_key])
        row[SEO_TITLE] = title
        counts["fetched" if title else "missing"] += 1
        if i % 25 == 0:
            log.info("seo titles: %d/%d", i, len(todo))
        if delay:
            time.sleep(delay)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows({k: r.get(k, "") for k in fields} for r in rows)
    os.replace(tmp, path)
    return counts
