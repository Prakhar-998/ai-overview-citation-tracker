"""The live Acme blog list from the public WordPress REST API (read-only GETs, no login).

`blog_rows` returns blogs.csv-style rows (title, url, seo_title, cluster), so they go through the same
`blogs_from_rows` as the file. The cluster is the post's first WordPress category that names a cluster in
programs.yaml (its key, name or labels); a post with none gets its cluster from match_terms, like a
blogs.csv row with an empty cluster column.
"""
from __future__ import annotations

import html
import logging
import re
from typing import Callable, Dict, List, Optional

log = logging.getLogger(__name__)

PER_PAGE = 100
USER_AGENT = "acme-citation-tracker (read-only)"


def _text(rendered: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", "", rendered or "")).split())


def _get_json(get: Callable, url: str, params: Dict, timeout: float):
    resp = get(url, params=params, timeout=timeout, headers={"User-Agent": USER_AGENT})
    resp.raise_for_status()
    return resp.json(), resp.headers


def blog_rows(api: str, cluster_named: Callable[[str], bool], timeout: float = 20.0,
              get: Optional[Callable] = None) -> List[Dict[str, str]]:
    """Every published post as {title, url, seo_title, cluster}. Raises on any HTTP or JSON error."""
    if get is None:
        import requests
        get = requests.get
    api = api.rstrip("/")
    categories, _ = _get_json(get, f"{api}/categories", {"per_page": PER_PAGE, "_fields": "id,name"}, timeout)
    names = {c["id"]: _text(c["name"]) for c in categories}
    rows, page, pages = [], 1, 1
    while page <= pages:
        posts, headers = _get_json(get, f"{api}/posts", {
            "per_page": PER_PAGE, "page": page, "status": "publish",
            "_fields": "link,title,categories,yoast_head_json.title"}, timeout)
        pages = int(headers.get("X-WP-TotalPages") or headers.get("x-wp-totalpages") or 1)
        for p in posts:
            labels = [names.get(i, "") for i in p.get("categories") or []]
            rows.append({"title": _text((p.get("title") or {}).get("rendered", "")), "url": p.get("link", ""),
                         "seo_title": _text((p.get("yoast_head_json") or {}).get("title", "")),
                         "cluster": next((n for n in labels if n and cluster_named(n)), "")})
        page += 1
    return [r for r in rows if r["title"] and r["url"]]
