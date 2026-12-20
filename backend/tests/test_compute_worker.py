"""20 Dec 2026: Trade Scanner / predefined-scan work (Drive downloads + pandas over hundreds of stocks)
ran inside the trading server and slowed every thread: the every-minute job took up to 23 s and missed
its start once, and the Control Center hung. These tests pin the fixes."""
import os
import time
import types

import pytest

import scheduler
from config import settings
from services import compute_worker, seasonality_service as ss


@pytest.fixture
def fresh_pool(monkeypatch):
    monkeypatch.setenv("SEASONALITY_WORKERS", "1")
    compute_worker.shutdown()
    yield
    compute_worker.shutdown()


def test_work_runs_in_a_separate_lower_priority_process(fresh_pool):
    assert compute_worker.run(os.getpid) != os.getpid()      # not the trading server's process
    assert compute_worker.run(os.nice, 0) >= os.nice(0) + 10  # and at a lower CPU priority


def test_failures_come_back_as_exceptions(fresh_pool):
    fut = compute_worker.submit(int, "not a number")
    with pytest.raises(ValueError):
        fut.result(timeout=60)
    assert compute_worker.run(int, "7") == 7                  # the pool still works afterwards


def test_inline_mode_for_tests_and_local_runs(monkeypatch):
    monkeypatch.setenv("SEASONALITY_WORKERS", "0")
    assert compute_worker.run(os.getpid) == os.getpid()
    with pytest.raises(ValueError):
        compute_worker.submit(int, "x").result()


def test_recent_failures_are_skipped_for_an_hour(monkeypatch):
    ss._recent_failures.clear()
    clock = types.SimpleNamespace(t=1000.0)
    monkeypatch.setattr(ss.time, "monotonic", lambda: clock.t)
    ss.note_compute_result("inoxwind", False)
    assert ss.skip_recent_failures(["INOXWIND", "BSE"], "test") == ["BSE"]
    clock.t += ss.FAILURE_TTL_S - 1
    assert ss.recently_failed("INOXWIND")
    clock.t += 2                                               # an hour later it is tried again
    assert not ss.recently_failed("INOXWIND")
    ss.note_compute_result("CCL", False)
    ss.forget_failure("ccl")                                   # an admin upload clears it at once
    assert not ss.recently_failed("CCL")
    ss._recent_failures.clear()


def test_missing_stocks_are_computed_through_the_worker(monkeypatch):
    from routers import seasonality as router
    ss._recent_failures.clear()
    sent = []

    def fake_submit(fn, *args, **kwargs):
        from concurrent.futures import Future
        sent.append(args[0])
        f = Future()
        f.set_result(None if args[0] == "BADSTOCK" else {"symbol": args[0]})
        return f
    monkeypatch.setattr(router.compute_worker, "submit", fake_submit)
    router._compute_missing_daily_data(["BSE", "BADSTOCK"])
    assert sorted(sent) == ["BADSTOCK", "BSE"]
    sent.clear()
    router._compute_missing_daily_data(["BSE", "BADSTOCK"])     # BADSTOCK failed: not retried now
    assert sent == ["BSE"]
    ss._recent_failures.clear()


def test_sync_job_tolerates_a_short_stall(monkeypatch):
    monkeypatch.setattr(settings, "enable_scheduler", True)
    scheduler._scheduler = None
    s = scheduler.start_scheduler()
    try:
        job = s.get_job("sync_order_statuses")
        assert job.misfire_grace_time >= 30 and job.coalesce is True and job.max_instances == 1
    finally:
        scheduler.shutdown_scheduler()


def test_a_child_process_never_starts_a_scheduler(monkeypatch):
    import multiprocessing
    monkeypatch.setattr(settings, "enable_scheduler", True)
    monkeypatch.setattr(multiprocessing, "parent_process", lambda: object())
    scheduler._scheduler = None
    assert scheduler.start_scheduler() is None
    assert scheduler._scheduler is None
