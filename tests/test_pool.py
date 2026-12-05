import random
import threading
import time
from datetime import datetime

import pytest

from tracker import cli
from tracker.checks.base import CallBudget, Reference, SerpResult, STATUS_OK
from tracker.checks.fake import FakeProvider
from tracker.output import CHECK_HEADERS
from tracker.pool import run_ordered


def test_results_are_emitted_in_order_on_the_calling_thread():
    main, seen = threading.get_ident(), []

    def work(i, x):
        time.sleep(random.random() / 100)
        return x * 2, threading.get_ident()

    def emit(i, r):
        assert threading.get_ident() == main
        seen.append(r[0])
    run_ordered(list(range(20)), work, 6, emit)
    assert seen == [x * 2 for x in range(20)]


def test_finished_results_are_kept_when_interrupted():
    seen = []

    def work(i, x):
        if x == 3:
            raise KeyboardInterrupt
        return x
    with pytest.raises(KeyboardInterrupt):
        run_ordered([0, 1, 2, 3], work, 1, lambda i, r: seen.append(r))
    assert seen == [0, 1, 2]


def test_concurrent_checks_keep_prompt_order_and_share_the_budget():
    ok = SerpResult("x", STATUS_OK, shown=True, references=[Reference("https://a.com", position=1)])

    class Slow(FakeProvider):
        name = "brightdata"

        def fetch_ai_overview(self, query, retry_incomplete=True):
            self.budget.spend()
            time.sleep(random.random() / 50)
            return ok
    budget = CallBudget(15)
    saved = []
    rows = cli.run_checks([{"prompt": f"p{i}", "cluster": "fde"} for i in range(20)], Slow(budget=budget, device="desktop"),
                          datetime(2026, 11, 19), on_row=saved.append, workers=6)
    assert budget.used == 15 and len(rows) == 15 and saved == rows
    col = CHECK_HEADERS.index("prompt")
    assert [r[col] for r in rows] == sorted((r[col] for r in rows), key=lambda p: int(p[1:]))
    assert cli.workers_for(Slow(), {"concurrency": 6}) == 6
    assert cli.workers_for(FakeProvider(), {"concurrency": 6}) == 1
