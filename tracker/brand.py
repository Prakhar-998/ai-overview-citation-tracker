"""Brand of a prompt: own / partner / competitor / non-branded, from the name lists in config/brands.yaml.

Deterministic, like the funnel rules: the groups are checked in order (own, partner, competitor) and the
first one with a name in the prompt wins; a prompt naming none of them is non-branded.
"""
from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import Dict, List, Optional, Pattern, Tuple

from tracker.config import CONFIG_DIR, load_yaml

OWN, PARTNER, COMPETITOR, NON_BRANDED = "own", "partner", "competitor", "non-branded"
BRANDS = (OWN, PARTNER, COMPETITOR, NON_BRANDED)
BRANDS_FILE = CONFIG_DIR / "brands.yaml"


def name_pattern(name: str) -> str:
    """Whole words, case-insensitive; the words of a name may be joined by a space, dot, hyphen or nothing."""
    words = re.findall(r"[a-z0-9]+", name.lower())
    return r"(?<![a-z0-9])" + r"[\s.\-]*".join(map(re.escape, words)) + r"(?![a-z0-9])"


@lru_cache(maxsize=None)
def load_brand_lists(path: Path = BRANDS_FILE) -> List[Tuple[str, Pattern]]:
    data: Dict[str, Optional[List[str]]] = load_yaml(path)
    lists = [(group, data.get(group) or []) for group in (OWN, PARTNER, COMPETITOR)]
    return [(group, re.compile("|".join(name_pattern(n) for n in names))) for group, names in lists if names]


def classify_brand(prompt: str, path: Path = BRANDS_FILE) -> str:
    text = (prompt or "").lower()
    return next((group for group, pattern in load_brand_lists(path) if pattern.search(text)), NON_BRANDED)
