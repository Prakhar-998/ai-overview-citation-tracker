"""Load YAML config and the CSV inputs (blogs, GSC queries)."""
from __future__ import annotations

import csv
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = ROOT / "config"

log = logging.getLogger(__name__)


@dataclass
class Cluster:
    key: str
    name: str
    weight: float = 1.0
    active: bool = True
    match_terms: List[str] = field(default_factory=list)
    labels: List[str] = field(default_factory=list)  # names for it in blogs.csv's cluster column
    frozen: bool = False  # its active prompts are fixed: select keeps them as they are and drafts none
    # the programme prompts are drafted for (the subject; blogs are only context), and its partner
    programme: str = ""
    partner: str = ""
    description: str = ""
    anchor_terms: List[str] = field(default_factory=list)  # a prompt must name one (select's code filter)
    partner_terms: List[str] = field(default_factory=list)  # how searches name the partner

    def matches(self, text: str) -> bool:
        t = text.lower()
        return any(term.lower() in t for term in self.match_terms)

    def named(self, label: str) -> bool:
        """`label` (an editorial cluster name) is this cluster: its key, name or one of its labels,
        ignoring case, spaces and punctuation."""
        return _squash(label) in {_squash(n) for n in [self.key, self.name, *self.labels]}


@dataclass
class Blog:
    title: str
    primary_keyword: str
    url: str = ""
    cluster: Optional[str] = None
    seo_title: str = ""  # the page's <title> (Yoast / Rank Math), from `tracker seo-titles`
    cluster_label: str = ""  # blogs.csv's editorial cluster column, as written


@dataclass
class GscQuery:
    query: str
    impressions: int
    cluster: Optional[str] = None


def load_yaml(path: Path) -> Dict[str, Any]:
    with open(path) as f:
        return yaml.safe_load(f) or {}


def load_settings(path: Optional[Path] = None) -> Dict[str, Any]:
    return load_yaml(path or CONFIG_DIR / "settings.yaml")


def load_clusters(path: Optional[Path] = None, active_only: bool = True) -> List[Cluster]:
    data = load_yaml(path or CONFIG_DIR / "programs.yaml")
    clusters = [Cluster(**c) for c in data.get("clusters", [])]
    return [c for c in clusters if c.active] if active_only else clusters


@dataclass
class BrandRules:
    brand_terms: List[str] = field(default_factory=list)
    competitors: List[str] = field(default_factory=list)

    @staticmethod
    def _find(text: str, terms: List[str]) -> str:
        t = text.lower()
        for term in terms:
            if re.search(r"(?<![a-z0-9])" + re.escape(term.lower()) + r"(?![a-z0-9])", t):
                return term
        return ""

    def brand(self, text: str) -> str:
        """Our own brand term found in text, or ''."""
        return self._find(text, self.brand_terms)

    def competitor(self, text: str) -> str:
        return self._find(text, self.competitors)


def load_brand_rules(path: Optional[Path] = None) -> BrandRules:
    data = load_yaml(path or CONFIG_DIR / "programs.yaml")
    return BrandRules(list(data.get("brand_terms") or []), list(data.get("competitors") or []))


def assign_cluster(text: str, clusters: List[Cluster]) -> Optional[str]:
    for c in clusters:
        if c.matches(text):
            return c.key
    return None


def _squash(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def blog_cluster(label: str, text: str, clusters: List[Cluster]) -> Optional[str]:
    """A blog's cluster key: from its editorial cluster column when filled in, else by keyword matching
    on `text` (title and primary keyword). A label naming a cluster that isn't in `clusters` (an
    inactive one) gives None."""
    if not label:
        return assign_cluster(text, clusters)
    return next((c.key for c in clusters if c.named(label)), None)


def _pick(row: Dict[str, str], *names: str) -> str:
    lowered = {k.strip().lower(): v for k, v in row.items() if k}
    for n in names:
        if n in lowered and lowered[n] is not None:
            return lowered[n].strip()
    return ""


def load_blogs(path: Path, clusters: List[Cluster]) -> List[Blog]:
    with open(path, newline="", encoding="utf-8-sig") as f:
        return blogs_from_rows(csv.DictReader(f), clusters)


def blogs_from_rows(rows, clusters: List[Cluster]) -> List[Blog]:
    """Blogs from CSV-style dict rows (a blogs export, or the Sheet's Blogs tab)."""
    blogs, unknown = [], set()
    known = clusters + load_clusters(active_only=False)
    for row in rows:
        title = _pick(row, "title", "post title")
        kw = _pick(row, "primary_keyword", "primary keyword", "focus keyword", "keyword")
        if not title:
            continue
        label = _pick(row, "cluster")
        if label and not any(c.named(label) for c in known):
            unknown.add(label)
        blogs.append(Blog(title, kw, _pick(row, "url", "link", "permalink"),
                          blog_cluster(label, f"{title} {kw}", clusters), _pick(row, "seo_title", "seo title"),
                          label))
    for label in sorted(unknown):
        log.warning("blogs: cluster %r isn't in programs.yaml; its blogs have no cluster", label)
    return blogs


def _to_int(value: str) -> int:
    try:
        return int(float(value.replace(",", "")))
    except (AttributeError, ValueError):
        return 0


def load_gsc(path: Path, clusters: List[Cluster]) -> List[GscQuery]:
    """Accepts our CSV or a raw GSC 'Queries' export ('Top queries', 'Impressions')."""
    rows = []
    with open(path, newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            q = " ".join(_pick(row, "query", "top queries", "queries").split())  # GSC can include newlines
            imp = _to_int(_pick(row, "impressions"))
            if q and imp > 0:
                rows.append(GscQuery(q.lower(), imp, assign_cluster(q, clusters)))
    return rows
