"""Code-only filter, scoring and dedupe for drafted candidates.

A candidate survives only if it closely matches a real GSC query with impressions, or one
probe SERP check shows an AI Overview. Every candidate gets a decision and a reason.
"""
from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from rapidfuzz import fuzz, process

from tracker.checks.base import STATUS_FAILED, STATUS_INCOMPLETE, BudgetExceeded, SerpProvider, query_label
from tracker.config import Cluster, GscQuery

from .generate import Candidate
from .groups import IntentGroups

log = logging.getLogger(__name__)

W_INTENT, W_DEMAND, W_AIO, W_PROGRAM = 0.35, 0.30, 0.25, 0.10
MIN_WORDS, MAX_WORDS = 3, 12
MIN_WORDS_GSC = 2  # real queries like "fde salary" are short but genuine

ACTIVE, DROPPED = "active", "dropped"

# A programme cluster's prompt needs one of these as well as an anchor term; technique-level ("takt
# time"), tooling and platform searches rarely carry one.
BUYER_INTENT_TERMS = ("course", "courses", "certification", "certifications", "certificate", "program",
                      "programs", "programme", "programmes", "fee", "fees", "best", "worth it", "review",
                      "reviews", "vs", "versus", "for working professionals", "online", "india", "salary",
                      "salaries", "career", "careers")


def _terms_re(terms) -> re.Pattern:
    return re.compile(r"(?<![a-z0-9])(" + "|".join(re.escape(t.lower()) for t in terms) + r")(?![a-z0-9])")


_BUYER_RE = _terms_re(BUYER_INTENT_TERMS)


class IntentMix:
    """The intent mix of a programme cluster's kept prompts (settings.yaml `programme_selection`): at most
    `keep_per_cluster` prompts per cluster, at most `intent_caps[intent]` of each intent, and at most
    `partner_cap` naming the partner. Intents without a cap (course, other) only count toward the total."""

    def __init__(self, settings: Dict):
        self.per_cluster = int(settings.get("keep_per_cluster", 20))
        self.caps = {k: int(v) for k, v in (settings.get("intent_caps") or {}).items()}
        self.partner_cap = settings.get("partner_cap")
        self.kept: Dict[str, List[Decision]] = {}

    def full(self, d: Decision, cluster: Cluster) -> str:
        """Why `d` can't be kept, or ""."""
        kept = self.kept.get(cluster.key, [])
        intent = d.candidate.intent
        if len(kept) >= self.per_cluster:
            return f"below top {self.per_cluster} for {cluster.name} by score"
        if intent in self.caps and sum(k.candidate.intent == intent for k in kept) >= self.caps[intent]:
            return f"{intent} quota ({self.caps[intent]}) for {cluster.name} full"
        if (self.partner_cap is not None and partner_named(d.prompt, cluster)
                and sum(partner_named(k.prompt, cluster) for k in kept) >= int(self.partner_cap)):
            return f"partner-branded quota ({self.partner_cap}) for {cluster.name} full"
        return ""

    def take(self, d: Decision, cluster: Cluster) -> None:
        self.kept.setdefault(cluster.key, []).append(d)


def partner_named(prompt: str, cluster: Cluster) -> bool:
    return bool(cluster.partner_terms) and bool(_terms_re(cluster.partner_terms).search(prompt.lower()))


def programme_filter(prompt: str, cluster: Optional[Cluster]) -> str:
    """Why a prompt fails a programme cluster's code filter, or "" if it passes (or the cluster has no
    anchor terms)."""
    if cluster is None or not cluster.anchor_terms:
        return ""
    if not _terms_re(cluster.anchor_terms).search(prompt.lower()):
        return f"no anchor term ({', '.join(cluster.anchor_terms)})"
    if not _BUYER_RE.search(prompt.lower()):
        return "no buyer-intent term"
    return ""


@dataclass
class Decision:
    candidate: Candidate
    status: str = DROPPED
    reason: str = ""
    gsc_query: str = ""
    gsc_impressions: int = 0
    gsc_similarity: float = 0.0
    probed: bool = False
    probe_aio: Optional[bool] = None
    score: float = 0.0
    sources: List[str] = field(default_factory=list)

    @property
    def prompt(self) -> str:
        return self.candidate.prompt


def _note_overlap(kept: Decision, dropped: Decision) -> None:
    """When sources overlap (an LLM draft duplicates a GSC query), say so on the survivor."""
    src = dropped.candidate.source
    note = f"also from {src}"
    if src != kept.candidate.source and note not in kept.sources:
        kept.sources.append(note)


def _best_gsc_match(prompt: str, gsc: List[GscQuery], threshold: float):
    if not gsc:
        return None, 0.0
    hit = process.extractOne(prompt, [g.query for g in gsc], scorer=fuzz.token_sort_ratio)
    if hit and hit[1] >= threshold:
        return gsc[hit[2]], float(hit[1])
    return None, float(hit[1]) if hit else 0.0


def _demand(impressions: int, max_impressions: int) -> float:
    if impressions <= 0 or max_impressions <= 0:
        return 0.0
    return math.log1p(impressions) / math.log1p(max_impressions)


def score(d: Decision, max_impressions: int, cluster_weight: float, max_weight: float) -> float:
    aio = 1.0 if d.probe_aio else 0.0
    program = cluster_weight / max_weight if max_weight else 0.0
    return round(
        W_INTENT * d.candidate.intent_weight
        + W_DEMAND * _demand(d.gsc_impressions, max_impressions)
        + W_AIO * aio
        + W_PROGRAM * program,
        4,
    )


def select_prompts(
    candidates: List[Candidate],
    gsc: List[GscQuery],
    clusters: List[Cluster],
    provider: Optional[SerpProvider],
    settings: Dict,
) -> List[Decision]:
    """Return a Decision for every candidate, in the order: kept (by score), then dropped."""
    gsc_threshold = float(settings.get("gsc_match_threshold", 85))
    dedupe_threshold = float(settings.get("dedupe_threshold", 90))
    max_per_group = int(settings.get("max_per_intent_group", 2))
    keep_top = int(settings.get("keep_top", 50))
    probe = bool(settings.get("probe_unmatched", True)) and provider is not None
    mix = IntentMix(settings.get("programme_selection") or {})

    weights = {c.key: c.weight for c in clusters}
    max_weight = max(weights.values(), default=1.0)
    max_imp = max((g.impressions for g in gsc), default=0)

    decisions = [Decision(candidate=c, sources=[f"blog: {c.source_blog}"] if c.source_blog else [])
                 for c in candidates]
    pending: List[Decision] = []

    # 1. sanity, programme code filter, exact duplicates
    by_key = {c.key: c for c in clusters}
    seen: Dict[str, Decision] = {}
    for d in decisions:
        n = len(d.prompt.split())
        min_words = MIN_WORDS_GSC if d.candidate.source == "gsc" else MIN_WORDS
        cluster = by_key.get(d.candidate.cluster)
        failed = "" if d.candidate.curated else programme_filter(d.prompt, cluster)
        if cluster is not None and partner_named(d.prompt, cluster):
            d.candidate.brand_tag = "partner"  # e.g. Metro Tech: the programme's partner, not a competitor
        if d.candidate.pre_drop:
            d.reason = d.candidate.pre_drop
        elif failed:
            d.reason = failed
        elif not min_words <= n <= MAX_WORDS:
            d.reason = f"length {n} words outside {min_words}-{MAX_WORDS}"
        elif d.prompt in seen:
            d.reason = "exact duplicate"
            _note_overlap(seen[d.prompt], d)
        else:
            seen[d.prompt] = d
            pending.append(d)

    # 2. GSC match (same cluster first, then any)
    for d in pending:
        same = [g for g in gsc if g.cluster == d.candidate.cluster]
        hit, sim = _best_gsc_match(d.prompt, same, gsc_threshold)
        if hit is None:
            hit, sim = _best_gsc_match(d.prompt, gsc, gsc_threshold)
        d.gsc_similarity = sim
        if hit is not None:
            d.gsc_query, d.gsc_impressions = hit.query, hit.impressions
            d.sources.append(f"gsc: {hit.query} ({hit.impressions} impr)")

    # 3. dedupe before probing so we never pay for near-duplicates
    pending.sort(key=lambda d: score(d, max_imp, weights.get(d.candidate.cluster, 0), max_weight), reverse=True)
    # (intent groups: at most max_per_group per group, plus fuzzy matches across groups; see groups.py)
    unique: List[Decision] = []
    groups = IntentGroups(max_per_group, dedupe_threshold)
    by_prompt: Dict[str, Decision] = {}
    for d in pending:
        dup, reason = groups.check(d.prompt)
        if dup is not None:
            d.reason = reason
            _note_overlap(by_prompt[dup], d)
        else:
            groups.add(d.prompt)
            by_prompt[d.prompt] = d
            unique.append(d)

    # 4. probe candidates with no GSC match (curated prompts are kept as they are). A programme cluster
    # probes every candidate, GSC matches too, so each prompt it keeps has a confirmed AI Overview; it
    # makes at most `probes_per_cluster` probes, and none for a prompt its intent mix couldn't keep.
    sel = settings.get("programme_selection") or {}
    probe_all = bool(sel.get("probe_all", True))
    per_cluster = int(sel.get("probes_per_cluster", 50))
    planned, probes = IntentMix(sel), {}

    def must_probe(d: Decision) -> bool:
        cluster = by_key.get(d.candidate.cluster)
        return probe_all and cluster is not None and bool(cluster.anchor_terms)

    survivors: List[Decision] = []
    budget_hit = False
    n_probes = sum(1 for d in unique if (not d.gsc_query or must_probe(d)) and not d.candidate.curated) \
        if probe else 0
    probe_no = 0
    for d in unique:
        programme = must_probe(d)
        match = "GSC match" if d.gsc_query else "no GSC match"
        if d.candidate.curated or (d.gsc_query and not programme):
            survivors.append(d)
            continue
        if not probe:
            d.reason = f"{match}; probing disabled"
            continue
        if budget_hit:
            d.reason = f"{match}; not probed (SERP budget used up)"
            continue
        if programme:
            cluster = by_key[d.candidate.cluster]
            full = planned.full(d, cluster)
            if full:
                d.reason = f"{match}; not probed ({full})"
                continue
            if probes.get(cluster.key, 0) >= per_cluster:
                d.reason = f"{match}; not probed ({per_cluster}-probe cap for {cluster.name} used up)"
                continue
            probes[cluster.key] = probes.get(cluster.key, 0) + 1
        probe_no += 1
        log.info("probe %d/%d: %s", probe_no, n_probes, query_label(d.prompt))
        try:
            # an incomplete AI Overview already proves one is shown, so don't pay for a retry
            res = provider.fetch_ai_overview(d.prompt, retry_incomplete=False)
        except BudgetExceeded:
            budget_hit = True
            d.reason = f"{match}; not probed (SERP budget used up)"
            continue
        d.probed = True
        if res.status == STATUS_FAILED:
            d.reason = f"{match}; probe failed ({res.error})"
        elif res.shown:
            d.probe_aio = True
            note = " (sources not loaded)" if res.status == STATUS_INCOMPLETE else ""
            d.sources.append(f"probe: AI Overview shown{note}")
            survivors.append(d)
            if programme:
                planned.take(d, by_key[d.candidate.cluster])
        else:
            d.probe_aio = False
            best = "" if d.gsc_query else f" (best {d.gsc_similarity:.0f})"
            d.reason = f"{match}{best}; probe showed no AI Overview"

    # 5. score and keep the top N; curated prompts are always kept and take their slots first. A programme
    # cluster keeps its own top prompts within its intent mix.
    for d in survivors:
        d.score = score(d, max_imp, weights.get(d.candidate.cluster, 0), max_weight)
    survivors.sort(key=lambda d: (not d.candidate.curated, -d.score))
    i = 0
    for d in survivors:
        if d.candidate.curated:
            d.status, d.reason = ACTIVE, "curated, not probed"
            i += 1
            continue
        why = ("GSC match, AI Overview on probe" if d.gsc_query and d.probe_aio else
               "GSC match" if d.gsc_query else "AI Overview on probe")
        cluster = by_key.get(d.candidate.cluster)
        if cluster is not None and cluster.anchor_terms:
            full = mix.full(d, cluster)
            if full:
                d.reason = f"{why} but {full}"
            else:
                mix.take(d, cluster)
                d.status, d.reason = ACTIVE, f"kept: {why}"
        elif i < keep_top:
            d.status, d.reason = ACTIVE, f"kept: {why}"
            i += 1
        else:
            d.reason = f"{why} but below top {keep_top} by score"

    kept = [d for d in survivors if d.status == ACTIVE]
    return kept + [d for d in decisions if d.status != ACTIVE]
