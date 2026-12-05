"""Brand of a prompt from config/brands.yaml: own, then partner, then competitor; anything else non-branded."""
import csv
from collections import Counter
from pathlib import Path

import pytest

from tracker.brand import classify_brand
from tracker.output import brand_for

GOLDEN = Path(__file__).parent / "fixtures" / "funnel" / "funnel_golden.csv"


def test_brand_counts_over_the_golden_prompts():
    with open(GOLDEN, newline="") as f:
        prompts = [r["prompt"] for r in csv.DictReader(f)]
    assert Counter(classify_brand(p) for p in prompts) == {"non-branded": 215, "partner": 12, "competitor": 11,
                                                           "own": 1}


@pytest.mark.parametrize("prompt, brand", [
    ("acmepro vs fde hub for forward deployed engineering", "own"),  # own is checked first
    ("AcmeHub FDE course", "own"),
    ("metro tech generative ai course fees", "partner"),
    ("mtech quantum computing", "partner"),
    ("harbor bschool supply chain course", "partner"),
    ("harbor business school vs iim kozhikode", "partner"),  # partner before competitor
    ("fde.hub fees", "competitor"),
    ("fde-hub reviews", "competitor"),
    ("FDEHub price", "competitor"),
    ("deeplearning.ai generative ai course", "competitor"),
    ("iit bombay agentic ai course fees", "competitor"),
    ("iim ahmedabad product management", "competitor"),
    ("best iit generative ai course in india", "non-branded"),  # a bare IIT names no institute
    ("what is a kanban board", "non-branded"),
    ("isbn of the dragon book", "non-branded"),  # whole words only
])
def test_brand_rules(prompt, brand):
    assert classify_brand(prompt) == brand


def test_a_typed_brand_override_wins():
    assert brand_for("what is rag", " Competitor ") == "competitor"
    assert brand_for("acmepro fde course", "") == brand_for("acmepro fde course", "maybe") == "own"
