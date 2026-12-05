"""Curated prompt sets, kept in the Sheet's Prompts tab: hand-picked prompt files appended to a set.

Every Prompts row belongs to a prompt set (`prompt set` column):
- core: the headline set. The original 38 FDE/GenAI prompts (blank `prompt set`) plus curated files.
- topic_pool: one GSC top query per blog (`refresh-topics`), prompt type topic.
- listicles: one buyer search per Acme listicle whose primary keyword isn't tracked yet, from a
  curated file (prompt, cluster, blog_url); each row is tagged with its blog.
- discovery: LLM drafts from `select`, rotated monthly, kept out of the core headline.
"""
from __future__ import annotations

import csv
import logging
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from tracker.checks.base import STATUS_FAILED, BudgetExceeded, query_label
from tracker.config import Cluster

from rapidfuzz import fuzz

from tracker.pool import run_ordered

from .generate import classify_intent, clean_prompt
from .select import ACTIVE

log = logging.getLogger(__name__)

CORE, TOPIC_POOL, LISTICLES, DISCOVERY = "core", "topic_pool", "listicles", "discovery"
PROMPT_SETS = (CORE, TOPIC_POOL, LISTICLES, DISCOVERY)  # check order: core first if the budget runs out
NEAR_DUPLICATE = 90  # rapidfuzz token_sort_ratio at which a curated prompt duplicates one already tracked
CANDIDATE = "candidate"  # added, not probed yet (or its probe failed)
INACTIVE, NO_AIO = "inactive", "no_aio"  # probed, no AI Overview: kept and re-probed monthly
REPROBE_DAYS = 28
ROTATED = "rotated"  # a discovery prompt replaced by the next month's pool


def prompt_set_of(record: Dict[str, str]) -> str:
    """A Prompts row's set; the original rows have none and are core."""
    return record.get("prompt set") or CORE


def prompt_key(prompt: str) -> str:
    return " ".join(prompt.lower().split())


def _cluster_key(value: str, clusters: List[Cluster]) -> Optional[str]:
    return next((c.key for c in clusters if c.named(value)), None) if value else None


def read_prompt_file(path: Path, clusters: List[Cluster], prompt_set: str,
                     today: Optional[date] = None) -> List[Dict[str, str]]:
    """Prompts records (keyed by PROMPT_HEADERS names) from a curated file, status candidate.

    Two layouts: a prompt file (prompt, cluster, intent, source, brand_tag, gsc_impressions_3m,
    our_avg_position; a listicle file adds blog_url, slug and primary_keyword) or a blog topic pool (cluster, blog_slug, top_query, impressions_3m,
    our_avg_position), whose prompts are topic intent. A row whose cluster isn't in programs.yaml is
    skipped with a warning."""
    today = today or date.today()
    out = []
    with open(path, newline="", encoding="utf-8-sig") as f:
        for n, row in enumerate(csv.DictReader(f), start=2):
            row = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
            topic = "top_query" in row
            prompt = clean_prompt(row.get("top_query" if topic else "prompt", ""))
            cluster = _cluster_key(row.get("cluster", ""), clusters)
            if not prompt:
                continue
            if cluster is None:
                log.warning("%s line %d: cluster %r isn't in programs.yaml; skipped: %s", path, n,
                            row.get("cluster", ""), prompt)
                continue
            impressions = row.get("impressions_3m" if topic else "gsc_impressions_3m", "")
            slug = row.get("blog_slug") or row.get("slug") or (row["blog_url"].rstrip("/").rsplit("/", 1)[-1]
                                                               if row.get("blog_url") else "")
            inputs = [f"blog: {slug}"] if slug else []
            if row.get("blog_url"):
                inputs.append(f"blog url: {row['blog_url']}")
            if row.get("primary_keyword"):
                inputs.append(f"primary keyword: {row['primary_keyword']}")
            if impressions and impressions != "0":
                inputs.append(f"gsc: {prompt} ({impressions} impr)")
            if row.get("our_avg_position"):
                inputs.append(f"our avg position {row['our_avg_position']}")
            out.append({
                "prompt": prompt, "cluster": cluster,
                "source": "gsc" if topic else row.get("source") or ("listicle" if prompt_set == LISTICLES else "manual"),
                "brand tag": row.get("brand_tag", ""),
                "intent": "topic" if topic else (row.get("intent") or classify_intent(prompt)[0]),
                "score": "", "status": CANDIDATE, "reason": f"curated from {Path(path).name}",
                "source inputs": "; ".join(inputs), "prompt set": prompt_set, "added": today.isoformat(),
                "last probed": "", "prompt type": "topic" if topic or row.get("intent") == "topic" else "buyer",
            })
    return out


def due_for_probe(record: Dict[str, str], today: date, every_days: int = REPROBE_DAYS) -> bool:
    """A candidate, or an inactive no_aio prompt last probed `every_days` or more ago."""
    if record.get("status") == CANDIDATE:
        return True
    if record.get("status") != INACTIVE or record.get("reason") != NO_AIO:
        return False
    try:
        last = date.fromisoformat(record.get("last probed", ""))
    except ValueError:
        return True
    return (today - last).days >= every_days


def probe_records(records: List[Dict[str, str]], provider, today: Optional[date] = None,
                  on_probed: Optional[Callable[[Dict[str, str]], None]] = None, workers: int = 1) -> Counter:
    """Probe each record once, on up to `workers` threads: an AI Overview makes it active, none makes it
    inactive (reason no_aio). A failed probe leaves it as it was (a candidate stays a candidate). Records
    left when the budget runs out aren't probed. Workers only fetch; records are updated on this thread.
    Returns the count of each outcome."""
    today = today or date.today()
    outcome: Counter = Counter()

    def work(i: int, r: Dict[str, str]):
        log.info("probe %d/%d: %s", i + 1, len(records), query_label(r["prompt"]))
        try:
            return provider.fetch_ai_overview(r["prompt"], retry_incomplete=False)
        except BudgetExceeded:
            return None

    def emit(i: int, res) -> None:
        r = records[i]
        if res is None:
            outcome["not probed"] += 1
            return
        if res.status == STATUS_FAILED:
            if r.get("status") == CANDIDATE:
                r["reason"] = f"probe failed ({res.error})"
            outcome["failed"] += 1
        else:
            r["last probed"] = today.isoformat()
            if res.shown:
                r["status"], r["reason"] = ACTIVE, f"AI Overview on probe {today.isoformat()}"
                outcome[ACTIVE] += 1
            else:
                r["status"], r["reason"] = INACTIVE, NO_AIO
                outcome[NO_AIO] += 1
        if on_probed is not None:
            on_probed(r)

    run_ordered(records, work, workers, emit)
    if outcome["not probed"]:
        log.warning("SERP budget used up: %d of %d not probed", outcome["not probed"], len(records))
    return outcome


def append_new(records: List[Dict[str, str]], new: List[Dict[str, str]]) -> Tuple[List[Dict[str, str]], List[str]]:
    """`new` rows whose prompt isn't in the Prompts tab yet (any set, any status), and the skipped prompts."""
    have = {prompt_key(r.get("prompt", "")) for r in records}
    added, skipped = [], []
    for r in new:
        k = prompt_key(r["prompt"])
        if k in have:
            skipped.append(r["prompt"])
        else:
            have.add(k)
            added.append(r)
    return added, skipped


def near_duplicates(records: List[Dict[str, str]], new: List[Dict[str, str]], threshold: int = NEAR_DUPLICATE,
                    keep: Iterable[str] = ()) -> Tuple[List[Dict[str, str]], List[Tuple[str, str]]]:
    """`new` rows that aren't a near-duplicate (token_sort_ratio >= threshold) of a prompt in the Prompts tab
    (any set or status but rotated) or of an earlier row of `new`, and the (prompt, its match) pairs left out.
    Prompts in `keep` are a different search despite the wording, and are never left out."""
    have = [r["prompt"] for r in records if r.get("prompt") and r.get("status") != ROTATED]
    keep = {prompt_key(k) for k in keep}
    kept, dupes = [], []
    for r in new:
        match = None if prompt_key(r["prompt"]) in keep else next(
            (h for h in have if fuzz.token_sort_ratio(r["prompt"], h) >= threshold), None)
        if match is None:
            kept.append(r)
            have.append(r["prompt"])
        else:
            dupes.append((r["prompt"], match))
    return kept, dupes
