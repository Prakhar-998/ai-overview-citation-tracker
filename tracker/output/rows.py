"""Build sheet rows from decisions and checks, and compute the summary."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from tracker.checks.base import STATUS_FAILED, STATUS_INCOMPLETE, STATUS_NO_AIO, STATUS_OK, SerpResult
from tracker.brand import BRANDS, classify_brand
from tracker.funnel import classify
from tracker.match import (METHOD_DOMAIN_ONLY, METHOD_EXACT_URL, METHOD_FUZZY_TITLE, CitationMatch, OurPage,
                           brand_site)
from tracker.site import SITE

PROMPT_HEADERS = ["prompt", "cluster", "source", "brand tag", "intent", "score", "status", "reason",
                  "source inputs", "prompt set", "added", "last probed", "prompt type", "funnel", "funnel rule",
                  "funnel override", "brand", "brand override"]
TOPIC, BUYER = "topic", "buyer"
FUNNEL_STAGES = ("BOFU", "MOFU", "TOFU")
OVERRIDE_RULE = "override"


def prompt_type_for(intent: str) -> str:
    """topic for intent topic (a blog's own GSC query), buyer for every buying intent."""
    return TOPIC if intent == TOPIC else BUYER
CHECK_HEADERS = ["date", "time", "prompt", "cluster", "device", "ai overview shown", "acme cited", "cited url",
                 "position", "brand cited", "organic rank", "rank match", "competing domains", "check status",
                 "error", "prompt set", "brand url", "brand position", "our pages", "acme match", "acme probable",
                 "match method", "aio source title", "provider", "prompt type"]
# "our pages": "#2 https://... | #4 [exact_title] https://<blog> | #5 [fuzzy_title] https://<probable blog> |
# #6 [domain_only] AcmePro page (URL hidden)". Untagged = exact_url. Rows before match methods used
# [title] (a fuzzy title match at the time) and [label] (domain only); they read as fuzzy_title and domain_only.
LEGACY_TAGS = {"title": METHOD_FUZZY_TITLE, "label": METHOD_DOMAIN_ONLY}
OUR_PAGES_SEP = " | "
SUMMARY_HEADERS = ["cluster", "device", "checks", "ok", "incomplete", "no_aio", "failed", "ai overview presence %",
                   "acme citation rate %", "incomplete rate %", "brand citation rate %",
                   "any page citation rate %"]
COST_HEADERS = ["date", "time", "command", "provider", "devices", "checks", "serp calls", "estimated usd",
                "billed usd"]
BLOG_HEADERS = ["title", "primary_keyword", "url", "seo_title", "cluster"]


def funnel_for(prompt: str, override: str = "") -> Tuple[str, str]:
    """(stage, rule id) from tracker/funnel.py; a BOFU/MOFU/TOFU typed into `funnel override` wins."""
    typed = str(override or "").strip().upper()
    if typed in FUNNEL_STAGES:
        return typed, OVERRIDE_RULE
    return classify(prompt)


def brand_for(prompt: str, override: str = "") -> str:
    """own / partner / competitor / non-branded from config/brands.yaml; one typed into `brand override` wins."""
    typed = str(override or "").strip().lower()
    return typed if typed in BRANDS else classify_brand(prompt)


def prompt_row(d) -> List:
    c = d.candidate
    return [c.prompt, c.cluster, c.source, c.brand_tag, c.intent, d.score, d.status, d.reason,
            "; ".join(d.sources), "", "", "", prompt_type_for(c.intent), *funnel_for(c.prompt), "",
            brand_for(c.prompt), ""]


def prompts_rows(records: List[Dict[str, str]]) -> List[List]:
    """Prompts records as rows, with `prompt type` filled in from the intent where it's blank, and `funnel`,
    `funnel rule` and `brand` worked out again on every write (so a new prompt is labelled as it is added)."""
    def cell(r: Dict[str, str], h: str, funnel: Tuple[str, str]) -> str:
        if h == "prompt type":
            return r.get(h) or prompt_type_for(r.get("intent", ""))
        if h in ("funnel", "funnel rule"):
            return funnel[h == "funnel rule"]
        if h == "brand":
            return brand_for(r.get("prompt", ""), r.get("brand override", ""))
        return r.get(h, "")
    out = []
    for r in records:
        funnel = funnel_for(r.get("prompt", ""), r.get("funnel override", ""))
        out.append([cell(r, h, funnel) for h in PROMPT_HEADERS])
    return out


def _yn(v: bool) -> str:
    return "yes" if v else "no"


def check_row(when: datetime, prompt: str, cluster: str, result: SerpResult, m: Optional[CitationMatch],
              device: str = "", prompt_set: str = "", provider: str = "", prompt_type: str = "") -> List:
    m = m or CitationMatch()
    cited_known = result.status == STATUS_OK  # incomplete: AIO shown but sources unknown
    error = result.error or ("AI Overview sources did not load" if result.status == STATUS_INCOMPLETE else "")
    return [
        when.strftime("%Y-%m-%d"), when.strftime("%H:%M"), prompt, cluster, device,
        _yn(result.shown) if result.status != STATUS_FAILED else "",
        _yn(m.acme_cited) if cited_known else "",
        m.cited_url, m.position or "", _yn(m.brand_cited) if cited_known else "",
        m.organic_rank or "", m.rank_match, ", ".join(m.competing_domains[:10]),
        result.status, error, prompt_set,
        (m.brand_urls[0] if m.brand_urls else "") if cited_known else "", (m.brand_position or "") if cited_known else "",
        format_our_pages(m.our_pages) if cited_known else "", m.acme_match if cited_known else "",
        _yn(m.acme_probable) if cited_known else "", m.match_method if cited_known else "",
        m.aio_source_title if cited_known else "", provider, prompt_type,
    ]


def format_our_pages(pages: List[OurPage]) -> str:
    return OUR_PAGES_SEP.join(f"#{p.position or '?'} " + ("" if p.match == METHOD_EXACT_URL else f"[{p.match}] ") + p.name
                              for p in pages)


def parse_our_pages(text: str) -> List[OurPage]:
    out = []
    for part in (text or "").split(OUR_PAGES_SEP):
        pos, _, rest = part.strip().partition(" ")
        match = METHOD_EXACT_URL
        if rest.startswith("[") and "] " in rest:
            match, rest = rest[1:].split("] ", 1)
            match = LEGACY_TAGS.get(match, match)
        if not rest:
            continue
        position = int(pos[1:]) if pos[1:].isdigit() else None
        if match == METHOD_DOMAIN_ONLY:
            out.append(OurPage("", position, rest.split(" ", 1)[0], match))
        else:
            out.append(OurPage(rest, position, brand_site(rest), match))
    return out


def _pct(n: int, d: int) -> str:
    return f"{100 * n / d:.1f}" if d else ""


def summarise(check_rows: List[List]) -> List[List]:
    """Rates per cluster and device, plus an ALL row per device (and ALL / ALL when there is more
    than one device). Mobile and desktop AI Overviews differ, so they are never pooled per cluster.

    AI Overview presence % = AIO detected (ok + incomplete) / (ok + incomplete + no_aio)
    Acme citation rate % = Acme cited / ok        (incomplete: sources unknown)
    Incomplete rate %       = incomplete / AIO detected
    Any page citation rate % = Acme blog or another AcmeHub/AcmePro page cited / ok
    Failed checks are counted but kept out of every denominator.
    """
    idx = {h: i for i, h in enumerate(CHECK_HEADERS)}
    stats: Dict[tuple, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
    devices = {row[idx["device"]] for row in check_rows}
    for row in check_rows:
        cluster, device = row[idx["cluster"]], row[idx["device"]]
        keys = [(cluster, device), ("ALL", device)] + ([("ALL", "ALL")] if len(devices) > 1 else [])
        for key in keys:
            s = stats[key]
            s["checks"] += 1
            status = row[idx["check status"]]
            s[status] += 1
            if status == STATUS_OK:
                s["acme"] += row[idx["acme cited"]] == "yes"
                s["brand"] += row[idx["brand cited"]] == "yes"
                # any page = the Acme blog or another AcmeHub page; AcmePro is reported separately
                s["any"] += row[idx["acme cited"]] == "yes" or any(
                    pg.site == SITE.blog_label for pg in parse_our_pages(row[idx["our pages"]]))
    out = []
    for key in sorted(stats, key=lambda k: (k[0] == "ALL", k[0], k[1] == "ALL", k[1])):
        s = stats[key]
        ok, inc, no_aio = s[STATUS_OK], s[STATUS_INCOMPLETE], s[STATUS_NO_AIO]
        detected = ok + inc
        out.append([*key, s["checks"], ok, inc, no_aio, s[STATUS_FAILED],
                    _pct(detected, detected + no_aio), _pct(s["acme"], ok),
                    _pct(inc, detected), _pct(s["brand"], ok), _pct(s["any"], ok)])
    return out
