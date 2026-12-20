"""Separate worker processes for heavy seasonality work (Google Drive downloads + pandas over years of
1-minute data).

Python runs one thread at a time per process, so a scan that crunches hundreds of CSVs inside the web
server slows every other thread, the trading checkpoints included (20 Dec 2026: a Trade Scanner /
predefined-scan run made the every-minute job take up to 23 s and miss its start once). Work sent here
runs in up to SEASONALITY_WORKERS (default 2) child processes at a lower CPU priority (nice +10), so the
trading process always gets the CPU first.

Only top-level functions with picklable arguments can be sent. SEASONALITY_WORKERS=0 runs the work
inline in the calling thread (tests, local debugging).
"""
from __future__ import annotations

import logging
import multiprocessing as mp
import os
import threading
from concurrent.futures import Future, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool

log = logging.getLogger("tradzo.compute_worker")

_pool: ProcessPoolExecutor | None = None
_lock = threading.Lock()


def workers() -> int:
    try:
        return max(0, int(os.getenv("SEASONALITY_WORKERS", "2")))
    except ValueError:
        return 2


def _init_worker() -> None:
    """Runs once in each child process."""
    try:
        os.nice(10)                       # the trading process wins any fight for the CPU
    except (AttributeError, OSError):
        pass
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(name)s [worker]: %(message)s")
    from services.firebase_service import init_firebase
    init_firebase()


def _get_pool() -> ProcessPoolExecutor:
    global _pool
    with _lock:
        if _pool is None:
            # "spawn", not fork: forking a process that holds gRPC (Firestore) threads is unsafe.
            _pool = ProcessPoolExecutor(max_workers=workers(), mp_context=mp.get_context("spawn"),
                                        initializer=_init_worker)
            log.info("Seasonality worker pool started (%d processes).", workers())
        return _pool


def _reset(pool: ProcessPoolExecutor) -> None:
    """Drop a broken pool (a worker died, e.g. out of memory); the next submit starts a fresh one."""
    global _pool
    with _lock:
        if _pool is pool:
            _pool = None
    try:
        pool.shutdown(wait=False, cancel_futures=True)
    except Exception:  # noqa: BLE001
        pass
    log.warning("Seasonality worker pool was broken and has been reset.")


def submit(fn, /, *args, **kwargs) -> Future:
    """Run fn(*args, **kwargs) in a worker process; returns a concurrent.futures.Future."""
    if workers() == 0:
        fut: Future = Future()
        try:
            fut.set_result(fn(*args, **kwargs))
        except BaseException as exc:  # noqa: BLE001
            fut.set_exception(exc)
        return fut
    pool = _get_pool()
    try:
        fut = pool.submit(fn, *args, **kwargs)
    except (BrokenProcessPool, RuntimeError):
        _reset(pool)
        pool = _get_pool()
        fut = pool.submit(fn, *args, **kwargs)

    def _check(f: Future, pool=pool) -> None:
        if not f.cancelled() and isinstance(f.exception(), BrokenProcessPool):
            _reset(pool)
    fut.add_done_callback(_check)
    return fut


def run(fn, /, *args, **kwargs):
    """Run fn in a worker process and wait for the result (the calling thread waits without using CPU)."""
    return submit(fn, *args, **kwargs).result()


def shutdown() -> None:
    global _pool
    with _lock:
        pool, _pool = _pool, None
    if pool is not None:
        pool.shutdown(wait=False, cancel_futures=True)
