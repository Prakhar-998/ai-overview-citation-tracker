"""The tracked site: blog URL prefix, brand domains and labels, from config/site.yaml (or SITE_CONFIG)."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Tuple

import yaml

_DEFAULT = Path(__file__).resolve().parents[1] / "config" / "site.yaml"


@dataclass(frozen=True)
class Site:
    blog_prefix: str                     # e.g. "acmehub.example/acme/blog/"
    blog_name: str                       # e.g. "Acme"
    brand_sites: Tuple[Tuple[str, str], ...]  # (label, domain) pairs

    @property
    def blog_domain(self) -> str:
        return self.blog_prefix.split("/", 1)[0]

    @property
    def domains(self) -> Tuple[str, ...]:
        return tuple(d for _, d in self.brand_sites)

    @property
    def labels(self) -> Dict[str, str]:
        """Lower-case label or domain -> display label ("acmehub" and "acmehub.example" -> "AcmeHub")."""
        out: Dict[str, str] = {}
        for label, domain in self.brand_sites:
            out[label.lower()] = label
            out[domain.lower()] = label
        return out

    @property
    def blog_label(self) -> str:
        """The label of the blog's own domain ("AcmeHub")."""
        return self.labels[self.blog_domain]

    def label_pattern(self) -> str:
        """Regex alternation of the brand labels, longest first, each with an optional TLD (".com")."""
        names = sorted({re.escape(l.lower()) for l, _ in self.brand_sites}, key=len, reverse=True)
        return "(?:" + "|".join(names) + r")(?:\.[a-z]{2,})?"


def load_site(path: os.PathLike | str | None = None) -> Site:
    p = Path(path or os.environ.get("SITE_CONFIG") or _DEFAULT)
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    prefix = str(raw["blog_prefix"]).strip().lower()
    if not prefix.endswith("/"):
        prefix += "/"
    sites = tuple((str(s["label"]), str(s["domain"]).lower()) for s in raw.get("brand_sites", []))
    if not sites:
        raise ValueError(f"{p}: brand_sites is empty")
    if prefix.split("/", 1)[0] not in {d for _, d in sites}:
        raise ValueError(f"{p}: the blog's domain must be one of brand_sites")
    return Site(prefix, str(raw.get("blog_name", "")), sites)


SITE = load_site()
