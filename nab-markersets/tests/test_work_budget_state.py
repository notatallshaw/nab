"""Bounded marker operations keep their work state within each thread."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from nab_markersets._algebra import formula
from nab_markersets._algebra import operations as engine
from nab_markersets._algebra import rows as row_operations

_THREAD_TIMEOUT_SECONDS = 10.0


def test_a_fresh_thread_can_compare_without_a_work_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(engine.work_meter, "remaining", 7, raising=False)

    def compare() -> tuple[bool, int | None]:
        """Exercise unmetered operations in a fresh worker thread."""
        engine.charge_work(1)
        equivalent = row_operations.equivalent_within_rows(
            formula.TRUE, formula.TRUE, formula.TRUE, 1
        )
        return equivalent, engine.work_meter.remaining

    with ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(compare).result(timeout=_THREAD_TIMEOUT_SECONDS) == (
            True,
            None,
        )

    assert engine.work_meter.remaining == 7


def test_two_threads_debit_only_their_own_work_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(engine.work_meter, "remaining", 777, raising=False)
    ready = Barrier(2, timeout=_THREAD_TIMEOUT_SECONDS)

    def spend(budget_and_charge: tuple[int, int]) -> tuple[int | None, int | None]:
        """Synchronize active workers before debiting their own budgets."""
        budget, units = budget_and_charge
        initial = engine.work_meter.remaining
        engine.work_meter.remaining = budget
        ready.wait()
        engine.charge_work(units)
        return initial, engine.work_meter.remaining

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(spend, [(17, 3), (29, 5)]))

    assert results == [(None, 14), (None, 24)]
    assert engine.work_meter.remaining == 777
