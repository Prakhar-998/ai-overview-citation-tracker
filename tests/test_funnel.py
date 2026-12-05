"""Funnel stage regression: every labelled prompt in the two fixture files must keep its stage (and, in the
golden set, its rule). A rule change that moves any of them fails here."""
import csv
from pathlib import Path

import pytest

from tracker.funnel import classify
from tracker.output import funnel_for

FIXTURES = Path(__file__).parent / "fixtures" / "funnel"


def _rows(name):
    with open(FIXTURES / name, newline="") as f:
        return list(csv.DictReader(f))


GOLDEN, UNSEEN = _rows("funnel_golden.csv"), _rows("funnel_unseen_tests.csv")


def test_the_fixture_files_are_complete():
    assert len(GOLDEN) == 239 and len(UNSEEN) == 25


@pytest.mark.parametrize("row", GOLDEN, ids=lambda r: r["prompt"])
def test_golden_prompts_keep_their_stage_and_rule(row):
    assert classify(row["prompt"]) == (row["expected_stage"], row["rule"])


@pytest.mark.parametrize("row", UNSEEN, ids=lambda r: r["prompt"])
def test_unseen_prompts_get_the_expected_stage(row):
    assert classify(row["prompt"])[0] == row["expected_stage"]


def test_a_typed_override_wins_over_the_rules():
    assert classify("what is rag") == ("TOFU", "T1 definition / how-to / concept marker")
    assert funnel_for("what is rag", " bofu ") == ("BOFU", "override")
    assert funnel_for("what is rag", "") == funnel_for("what is rag", "maybe") == classify("what is rag")
