"""The LookerData tab: one row per Checks row, as plain values for the Looker Studio dashboard.

Columns A-X reproduce the formulas of the hand-built "Looker" tab (ARRAYFORMULAs over Checks and Prompts),
so the dashboard can read values instead of recalculating formulas. Y-AC are extra: the cited page's slug,
the AI Overview source title, one cited flag, and every Acme/AcmeHub page the check cited. AD-AF are
per prompt key, the same on each of its rows: its most-cited page and every page cited for it, and AG its
funnel stage and AH its brand (from the Prompts tab, overrides included, or the rules for a prompt that isn't in
the Prompts tab).
"""
from __future__ import annotations

import re
from typing import Dict, List

from tracker.match import normalise_url

from .rows import brand_for, funnel_for, parse_our_pages
from tracker.site import SITE

LOOKER_HEADERS = ["run", "date", "prompt", "prompt key", "active prompt", "cluster", "device", "answered",
                  "aio with sources", "blog cited", "acme or hub cited", "acmepro cited", "our cited page",
                  "our position", "competitors cited", "check status", "probable blog", "match method",
                  "aio source title", "provider", "set group", "prompt type", "original 38", "cited date",
                  "blog slug", "cited title", "cited flag", "our pages count", "all our pages",
                  "prompt top page url", "prompt top page slug", "prompt pages cited", "funnel",
                  "brand"]
CITED, PROBABLE, BRAND_ONLY, ACMEPRO_ONLY = "cited", "probable", "brand only", "acmepro only"
NOT_CITED, NO_AIO, CHECK_FAILED = "not cited", "no AIO", "check failed"

# REGEXREPLACE(..., "[[:punct:]\s]+$", ""): RE2's [[:punct:]] is ASCII punctuation, \s is [\t\n\f\r ]
_TRAILING = re.compile(r"[!-/:-@\[-`{-~\t\n\f\r ]+\Z")


def _trim(s: str) -> str:
    """Sheets TRIM: strip leading and trailing spaces, collapse repeated spaces."""
    return re.sub(" +", " ", s.strip(" "))


def looker_key(prompt: str) -> str:
    """REGEXREPLACE(LOWER(TRIM(prompt)), "[[:punct:]\\s]+$", "")"""
    return _TRAILING.sub("", _trim(prompt).lower())


def _eq(a: str, b: str) -> bool:
    return a.lower() == b.lower()  # Sheets "=" and "<>" ignore case


def _number(v: str):
    """A position copied from Checks stays a number."""
    return int(v) if re.fullmatch(r"-?\d+", v.strip()) else v


def _slug(url: str) -> str:
    return url.split("?", 1)[0].split("#", 1)[0].rstrip("/").rsplit("/", 1)[-1] if url.count("/") > 2 else ""


def looker_rows(checks: List[Dict[str, str]], prompts: List[Dict[str, str]]) -> List[List]:
    """LookerData rows (LOOKER_HEADERS) for Checks records, given the Prompts records."""
    active = {looker_key(p.get("prompt", "")) for p in prompts if _eq(p.get("status", ""), "active")}
    original = {looker_key(p.get("prompt", "")) for p in prompts if _eq(p.get("status", ""), "active")
                and p.get("added", "") == "" and p.get("prompt set", "") == ""}
    funnel = {looker_key(p.get("prompt", "")): funnel_for(p.get("prompt", ""), p.get("funnel override", ""))[0]
              for p in prompts if p.get("prompt")}
    brand = {looker_key(p.get("prompt", "")): brand_for(p.get("prompt", ""), p.get("brand override", ""))
             for p in prompts if p.get("prompt")}
    rows = []
    for c in checks:
        g = lambda h: str(c.get(h, "") or "")  # noqa: E731
        date, prompt, pset, status = g("date"), g("prompt"), g("prompt set"), g("check status")
        key = looker_key(prompt) if prompt else ""
        cited = _eq(g("acme cited"), "yes")
        brand_url = g("brand url")
        ib = "acmehub" in brand_url.lower()
        ours = (g("our pages") + " " + brand_url).lower()
        row = [f"{date} {g('time')}" if date else "", date, prompt, key]
        if key:
            acme_or_ib = int(cited or "acmehub" in ours)
            row += [int(key in active and not _eq(pset[:5], "file:")), g("cluster"), g("device"),
                    int(_eq(status, "ok") or _eq(status, "no_aio")),
                    int(_eq(status, "ok") and _eq(g("ai overview shown"), "yes")),
                    int(cited), acme_or_ib, int("acmepro" in ours),
                    g("cited url") if cited else (brand_url if ib else ""),
                    _number(g("position")) if cited else (_number(g("brand position")) if ib else ""),
                    g("competing domains"), status]
        else:
            row += [""] * 12
        if prompt:
            set_group = ("topic pool" if _eq(pset, "topic_pool") else "discovery" if _eq(pset, "discovery")
                         else "listicles" if _eq(pset, "listicles")
                         else "test" if _eq(pset[:5], "file:") else "core")
            row += [int(_eq(g("acme probable"), "yes") and not cited), g("match method") or "none",
                    g("aio source title"), g("provider") or "dataforseo", set_group,
                    g("prompt type") or ("topic" if _eq(pset, "topic_pool") else "buyer"),
                    int(bool(key) and key in original), date if row[10] == 1 else ""]
        else:
            row += [""] * 8
        if not any(v != "" for v in row):
            continue  # a blank Checks row
        row += _extras(row) + _all_our_pages(c)
        rows.append(row)
    return [r + ([funnel.get(r[3]) or funnel_for(r[2])[0], brand.get(r[3]) or brand_for(r[2])] if r[2] else ["", ""])
            for r in _per_prompt(rows)]


def _per_prompt(rows: List[List]) -> List[List]:
    """AD prompt top page url, AE its slug, AF prompt pages cited ("slug (×n) · slug (×n)"), counted from
    "our cited page" over all the rows of a prompt key; ties go to the most recently cited page."""
    key_i, page_i, run_i = (LOOKER_HEADERS.index(h) for h in ("prompt key", "our cited page", "run"))
    pages: Dict[str, Dict[str, list]] = {}  # key -> normalised url -> [count, last run, url as written]
    for r in rows:
        if r[key_i] and r[page_i]:
            p = pages.setdefault(r[key_i], {}).setdefault(normalise_url(r[page_i]), [0, "", r[page_i]])
            p[0] += 1
            p[1] = max(p[1], r[run_i])
    for r in rows:
        ranked = sorted(pages.get(r[key_i], {}).values(), key=lambda p: (p[0], p[1]), reverse=True) if r[key_i] else []
        top = ranked[0][2] if ranked else ""
        r += [top, _slug(top), " · ".join(f"{_slug(p[2]) or p[2]} (×{p[0]})" for p in ranked)]
    return rows


def _extras(row: List) -> List:
    """Y blog slug, Z cited title, AA cited flag. Citations come first, so an incomplete check that cited a
    blog is still "cited"; probable rows have no slug (the Looker formula leaves their cited page empty)."""
    h = {name: row[i] for i, name in enumerate(LOOKER_HEADERS[:24])}
    if h["blog cited"] == 1:
        flag = CITED
    elif h["probable blog"] == 1:
        flag = PROBABLE
    elif h["acme or hub cited"] == 1:
        flag = BRAND_ONLY  # an AcmeHub/Acme page, no verified blog
    elif h["acmepro cited"] == 1:
        flag = ACMEPRO_ONLY
    elif h["answered"] != 1:
        flag = CHECK_FAILED  # failed or incomplete: not the same as no AI Overview
    elif h["aio with sources"] == 1:
        flag = NOT_CITED
    else:
        flag = NO_AIO
    title = h["aio source title"] if flag in (CITED, PROBABLE, BRAND_ONLY, ACMEPRO_ONLY) else ""
    return [_slug(h["our cited page"]), title, flag]


def _all_our_pages(c: Dict[str, str]) -> List:
    """AB our pages count, AC all our pages: the distinct Acme/AcmeHub pages in Checks "our pages"
    (plus the cited url and brand url, for rows written before it), best position first. A page the AI
    Overview showed without its URL (domain_only) counts but has no URL to list. AcmePro pages are left out."""
    pages = [(p.position, p.url) for p in parse_our_pages(str(c.get("our pages", "") or ""))
             if p.site == SITE.blog_label]
    for url, pos in ((c.get("cited url", ""), c.get("position", "")), (c.get("brand url", ""), c.get("brand position", ""))):
        url, pos = str(url or ""), str(pos or "")
        if "acmehub" in url.lower():
            pages.append((int(pos) if pos.isdigit() else None, url))
    seen, ordered, hidden = set(), [], 0
    for pos, url in sorted(pages, key=lambda p: (p[0] is None, p[0] or 0)):
        if not url:
            hidden += 1
        elif normalise_url(url) not in seen:
            seen.add(normalise_url(url))
            ordered.append(url)
    return [len(ordered) + hidden, ", ".join(ordered)]


def looker_totals(rows: List[List]) -> Dict[str, int]:
    """Row count and the citation totals, for comparing LookerData with the Looker tab."""
    def total(name: str) -> int:
        i = LOOKER_HEADERS.index(name)
        return sum(1 for r in rows if len(r) > i and str(r[i]) == "1")
    return {"rows": len(rows), "blog cited": total("blog cited"), "acme or hub cited": total("acme or hub cited"),
            "probable blog": total("probable blog")}
