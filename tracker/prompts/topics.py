"""The blog topic pool: one GSC query per Acme blog, the query the blog already ranks for.

`refresh-topics` (monthly) re-derives it for the blogs already in it; new blogs come in only through
`refresh-topic-pool`, at most 20 a month (the rest carry over). Per blog, the top query by impressions over the last 3
months with average position <= 15 and >= 10 impressions; branded queries, queries with a search
operator or quotes or over 12 words, and prompts already in the Prompts tab are left out. A topic prompt with no AI Overview and no citation in 2 months is retired.
"""
from __future__ import annotations

import csv
import json
import logging
import os
import re
from datetime import date, timedelta
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from rapidfuzz import fuzz

from tracker.config import Blog, BrandRules
from tracker.match import normalise_url

from .curate import CORE, TOPIC_POOL, prompt_key, prompt_set_of
from .select import ACTIVE

log = logging.getLogger(__name__)

MAX_POSITION, MIN_IMPRESSIONS = 15.0, 10
MAX_WORDS = 12
# a query with a search operator or quotes isn't a search people type: after:, before:, site:, -site:,
# inurl:, intitle:, "exact phrase"
_OPERATOR_RE = re.compile(r'(?<![a-z0-9])(after|before|site|inurl|intitle):|["\u201c\u201d]')


def not_a_topic(query: str) -> str:
    """Why a GSC query can't be a topic prompt, or ""."""
    if _OPERATOR_RE.search(query.lower()):
        return "search operator or quotes"
    if len(query.split()) > MAX_WORDS:
        return f"longer than {MAX_WORDS} words"
    return ""
RETIRE_DAYS = 60
POOL_WINDOW_DAYS = 28  # refresh-topic-pool: a new blog's best query over the last 4 weeks
NEAR_DUPLICATE = 90    # rapidfuzz token_sort_ratio at which a query duplicates a core prompt
RETIRED = "retired"
GSC_SCOPE = "https://www.googleapis.com/auth/webmasters.readonly"


def gsc_rows_from_api(site: str, service_account: str, days: int = 90,
                      today: Optional[date] = None) -> List[Dict]:
    """query x page rows for /acme/blog/ pages from the Search Console API (the service account must
    be a user on the property)."""
    from google.oauth2 import service_account as sa  # lazy: offline runs don't need it
    from googleapiclient.discovery import build

    if service_account.lstrip().startswith("{"):
        creds = sa.Credentials.from_service_account_info(json.loads(service_account), scopes=[GSC_SCOPE])
    else:
        creds = sa.Credentials.from_service_account_file(os.path.expanduser(service_account), scopes=[GSC_SCOPE])
    api = build("searchconsole", "v1", credentials=creds, cache_discovery=False)
    end = (today or date.today()) - timedelta(days=3)  # GSC data lags a few days
    body = {"startDate": (end - timedelta(days=days)).isoformat(), "endDate": end.isoformat(),
            "dimensions": ["query", "page"], "rowLimit": 25000,
            "dimensionFilterGroups": [{"filters": [{"dimension": "page", "operator": "contains",
                                                     "expression": "/acme/blog/"}]}]}
    rows, start = [], 0
    while True:
        resp = api.searchanalytics().query(siteUrl=site, body=dict(body, startRow=start)).execute()
        batch = resp.get("rows", [])
        rows += [{"query": r["keys"][0], "page": r["keys"][1], "impressions": int(r.get("impressions", 0)),
                  "position": float(r.get("position", 0))} for r in batch]
        if len(batch) < body["rowLimit"]:
            return rows
        start += len(batch)


def gsc_rows_from_csv(path: Path) -> List[Dict]:
    """query x page rows from an export with query, page, impressions and position columns. A plain
    "Queries" export has no page, so it can't say which blog a query belongs to."""
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        cols = {(c or "").strip().lower(): c for c in reader.fieldnames or []}
        q = cols.get("query") or cols.get("top queries")
        page = cols.get("page") or cols.get("top pages") or cols.get("url")
        if not q or not page or "impressions" not in cols or "position" not in cols:
            raise ValueError(f"{path}: needs query, page, impressions and position columns (a GSC export by query "
                             f"and page); a plain Queries export can't map queries to blogs")
        out = []
        for r in reader:
            try:
                out.append({"query": r[q], "page": r[page], "impressions": int(float(str(r[cols["impressions"]]).replace(",", ""))),
                            "position": float(r[cols["position"]])})
            except (TypeError, ValueError):
                continue
        return out


def topic_candidates(rows: Iterable[Dict], blogs: List[Blog], rules: BrandRules, existing: Iterable[str],
                     today: Optional[date] = None) -> List[Dict[str, str]]:
    """Prompts records (topic_pool, candidate) for each blog's top query."""
    today = today or date.today()
    by_url = {normalise_url(b.url): b for b in blogs if b.url}
    have = {prompt_key(p) for p in existing}
    best: Dict[str, Dict] = {}
    for r in rows:
        blog = by_url.get(normalise_url(r["page"]))
        query = " ".join(str(r["query"]).lower().split())
        if blog is None or not blog.cluster or r["position"] > MAX_POSITION or r["impressions"] < MIN_IMPRESSIONS:
            continue
        if rules.brand(query) or prompt_key(query) in have or not_a_topic(query):
            continue
        if blog.url not in best or r["impressions"] > best[blog.url]["impressions"]:
            best[blog.url] = dict(r, query=query, blog=blog)
    out = []
    for r in sorted(best.values(), key=lambda r: -r["impressions"]):
        if prompt_key(r["query"]) in have:
            continue  # two blogs' top query
        have.add(prompt_key(r["query"]))
        slug = r["blog"].url.rstrip("/").rsplit("/", 1)[-1]
        out.append({"prompt": r["query"], "cluster": r["blog"].cluster, "source": "gsc", "brand tag": "",
                    "intent": "topic", "score": "", "status": "candidate", "reason": "refresh-topics",
                    "source inputs": f"blog: {slug}; gsc: {r['query']} ({r['impressions']} impr); "
                                     f"our avg position {r['position']:.1f}",
                    "prompt set": TOPIC_POOL, "added": today.isoformat(), "last probed": "", "prompt type": "topic"})
    return out


def blog_slug(url: str) -> str:
    return url.rstrip("/").rsplit("/", 1)[-1]


def pool_blog_slugs(records: List[Dict[str, str]], include_retired: bool = True) -> set:
    """Blogs that already have a topic_pool prompt, from the "blog: <slug>" in its source inputs. Any
    status by default, so refresh-topic-pool never re-adds a retired topic's blog; refresh-topics passes
    include_retired=False, so it doesn't bring one back either."""
    slugs = set()
    for r in records:
        if prompt_set_of(r) == TOPIC_POOL and (include_retired or r.get("status") != RETIRED):
            m = re.search(r"blog: ([^;]+)", r.get("source inputs", ""))
            if m:
                slugs.add(m.group(1).strip())
    return slugs


def new_blog_topics(rows: Iterable[Dict], blogs: List[Blog], rules: BrandRules, records: List[Dict[str, str]],
                    cap: int, today: Optional[date] = None) -> Dict[str, List]:
    """refresh-topic-pool: for each blog not yet in the topic pool, its best GSC query (topic_candidates'
    rules), leaving out near-duplicates of a core prompt; the `cap` with the most impressions are "new"."""
    have = pool_blog_slugs(records)
    blogs = [b for b in blogs if b.url and blog_slug(b.url) not in have]
    existing = [r["prompt"] for r in records if r.get("prompt") and r.get("status") != "rotated"]
    core = [prompt_key(r["prompt"]) for r in records if r.get("prompt") and prompt_set_of(r) == CORE]
    found = topic_candidates(rows, blogs, rules, existing, today)
    kept, dupes = [], []
    for r in found:
        (dupes if any(fuzz.token_sort_ratio(r["prompt"], c) >= NEAR_DUPLICATE for c in core) else kept).append(r)
    return {"blogs": blogs, "new": kept[:cap], "over cap": kept[cap:], "core duplicates": dupes}


def retire_stale(records: List[Dict[str, str]], checks: List[Dict[str, str]], today: Optional[date] = None) -> List[str]:
    """Retire active topic_pool prompts added RETIRE_DAYS+ ago that had no AI Overview and no citation in
    their checks over the last RETIRE_DAYS. Returns the retired prompts."""
    today = today or date.today()
    since = (today - timedelta(days=RETIRE_DAYS)).isoformat()
    seen = set()
    for c in checks:
        if c.get("date", "") < since:
            continue
        hit = (c.get("ai overview shown") == "yes" or c.get("acme cited") == "yes" or c.get("brand cited") == "yes"
               or bool(c.get("our pages")))
        if hit:
            seen.add(prompt_key(c.get("prompt", "")))
    retired = []
    for r in records:
        if prompt_set_of(r) != TOPIC_POOL or r.get("status") != ACTIVE or r.get("added", "9999") > since:
            continue
        if prompt_key(r["prompt"]) not in seen:
            r["status"], r["reason"] = RETIRED, f"no AI Overview or citation in {RETIRE_DAYS} days ({today.isoformat()})"
            retired.append(r["prompt"])
    return retired
