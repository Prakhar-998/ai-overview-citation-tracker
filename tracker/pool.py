"""A small worker pool for SERP calls, with a single writer.

Workers only fetch. Results are handed to `emit` on the calling thread, in item order, as soon as every
earlier item is done, so saving rows needs no locks and their order doesn't depend on timing.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Callable, Dict, Sequence, TypeVar

T = TypeVar("T")
R = TypeVar("R")


def run_ordered(items: Sequence[T], work: Callable[[int, T], R], workers: int,
                emit: Callable[[int, R], None]) -> None:
    """work(i, item) on up to `workers` threads; emit(i, result) on this thread in item order. If this
    thread is interrupted (Ctrl-C, SIGTERM), results already finished are emitted before it re-raises,
    and work not started is cancelled."""
    if workers <= 1:
        for i, item in enumerate(items):
            emit(i, work(i, item))
        return
    pool = ThreadPoolExecutor(max_workers=workers)
    futures = {pool.submit(work, i, item): i for i, item in enumerate(items)}
    done: Dict[int, R] = {}
    nxt = 0
    try:
        for f in as_completed(futures):
            done[futures[f]] = f.result()
            while nxt in done:
                emit(nxt, done.pop(nxt))
                nxt += 1
    except BaseException:
        pool.shutdown(wait=False, cancel_futures=True)
        for i in sorted(done):
            emit(i, done[i])
        raise
    pool.shutdown()
