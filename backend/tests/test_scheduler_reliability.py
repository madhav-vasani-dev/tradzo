"""16 Dec 2026: the 15:29:57 Crude 12.26 check (a BUY cross at the 15:30 close) never ran. Jobs
shared the web server's small thread pool, the check started >2 s late and APScheduler dropped
it — with nothing in the Activity log. These tests pin the fixes."""
import asyncio
import types

import pytest

import scheduler
from config import settings
from services import crude_ema_execution as cx, execution_service as ex
from strategies import crude_ema_cross as ce
from tests.test_crude_ema import DAY, FakeMarket, Store, _paper_dep, at  # noqa: F401


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def started(monkeypatch):
    monkeypatch.setattr(settings, "enable_scheduler", True)
    scheduler._scheduler = None
    s = scheduler.start_scheduler()
    yield s
    scheduler.shutdown_scheduler()


def test_scheduler_runs_on_its_own_thread_with_a_critical_pool(started):
    from apscheduler.schedulers.background import BackgroundScheduler
    assert isinstance(started, BackgroundScheduler)
    jobs = {j.id: j for j in started.get_jobs()}
    for jid in ("crude_ema_checkpoint", "execute_entry", "execute_crude_entry", "vwap_checkpoint"):
        assert jobs[jid].executor == "critical", jid
    for jid in ("crude_ema_sync", "market_data_health", "crude_ema_pre_check"):
        assert jobs[jid].executor == "default", jid
    assert jobs["crude_ema_checkpoint"].misfire_grace_time >= 30
    assert jobs["vwap_checkpoint"].misfire_grace_time >= 30


def test_missed_or_crashed_job_reaches_the_activity_log(monkeypatch):
    from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_MISSED
    logged = []
    monkeypatch.setattr(ex, "_log", lambda *a, **k: logged.append((a, k)))
    scheduler._alerted.clear()
    ev = types.SimpleNamespace(job_id="crude_ema_checkpoint", code=EVENT_JOB_MISSED, scheduled_run_time=None)
    scheduler._record_job_event(ev)
    scheduler._record_job_event(ev)                     # repeats within 10 min are not re-logged
    assert len(logged) == 1 and "did not run" in logged[0][0][1] and logged[0][0][2] == "error"
    scheduler._record_job_event(types.SimpleNamespace(job_id="execute_entry", code=EVENT_JOB_ERROR,
                                                      exception=RuntimeError("boom"), scheduled_run_time=None))
    assert len(logged) == 2 and "crashed: boom" in logged[1][0][1]
    scheduler._alerted.clear()


def test_late_checkpoint_still_takes_the_15_30_cross(monkeypatch):
    """Replay of 16 Dec: the 15:29:57 run starts at 15:30:20 — it must still enter on the 15:30 close."""
    store = Store()
    store.install(monkeypatch, [_paper_dep()], {"u1": {"paperTrading": True}})
    mkt = FakeMarket(monkeypatch)
    mkt.set("15:29", ce.BUY, 7049.0, fast=7041.80, slow=7041.53)
    seen = {}

    async def snapshot(con=None, now=None, late=False):
        seen.update(now=now, late=late)
        return mkt.snap(now)
    monkeypatch.setattr(cx.md, "snapshot", snapshot)

    async def no_sleep(target, label):
        return None
    monkeypatch.setattr(ex, "_sleep_until", no_sleep)
    monkeypatch.setattr(ex, "_now_ist", lambda: at(15, 30, 20))   # the scheduler ran 23 s late
    r = run(cx.run_checkpoint())
    assert r["signal"] == ce.BUY and r["checkpoint"] == "15:30"
    assert seen["late"] is True and seen["now"] == at(15, 29, 59)
    (p,) = store.pos.values()
    assert p["side"] == ce.BUY
    assert any("started" in m and "late" in m for m in store.messages())


def test_on_time_checkpoint_is_not_treated_as_late(monkeypatch):
    store = Store()
    store.install(monkeypatch, [_paper_dep()], {"u1": {"paperTrading": True}})
    mkt = FakeMarket(monkeypatch)
    mkt.set("15:29", ce.BUY, 7049.0)
    seen = {}

    async def snapshot(con=None, now=None, late=False):
        seen["late"] = late
        return mkt.snap(now)
    monkeypatch.setattr(cx.md, "snapshot", snapshot)

    async def no_sleep(target, label):
        return None
    monkeypatch.setattr(ex, "_sleep_until", no_sleep)
    monkeypatch.setattr(ex, "_now_ist", lambda: at(15, 29, 57))
    r = run(cx.run_checkpoint())
    assert r["signal"] == ce.BUY and seen["late"] is False


def test_late_snapshot_uses_the_closed_minute_not_a_later_price(monkeypatch):
    """A late snapshot must not stamp the 15:29 candle with the 15:30:20 price."""
    from datetime import datetime
    import pytz
    from services import crude_ema_market_data as md
    IST = pytz.timezone("Asia/Kolkata")
    now = IST.localize(datetime(2026, 12, 16, 15, 29, 59))

    async def hist(key, day, force=False):
        return []
    monkeypatch.setattr(md, "history", hist)
    monkeypatch.setattr(md, "_optional_token", lambda: "T")
    rows = [[IST.localize(datetime(2026, 12, 16, h, m)).isoformat(), 7050, 7052, 7046, 7049, 1, 0]
            for h, m in [(15, 29), (15, 28)]] + \
           [[IST.localize(datetime(2026, 12, 16, 9 + i // 60, i % 60)).isoformat(), 7000, 7001, 6999, 7000, 1, 0]
            for i in range(0, 6 * 60 + 28)][::-1]

    async def intraday(client, key, tries=2):
        return rows
    monkeypatch.setattr(md, "fetch_intraday_minutes", intraday)

    async def quote(client, token, key):
        return {"last_price": 7090.0, "live_ohlc": None, "prev_ohlc": None}   # the price at 15:30:20
    monkeypatch.setattr(md, "fetch_quote", quote)

    async def kltp(c):
        return 7090.0
    monkeypatch.setattr(md, "kotak_ltp", kltp)
    monkeypatch.setattr(md.ce, "MIN_HISTORY_CANDLES", 1)
    snap = run(md.snapshot({"key": "K", "symbol": "S", "expiry": "2026-12-18"}, now=now, late=True))
    assert snap.minutes[-1].close == 7049.0


# ── Crude straddle at :59 seconds (19 Dec 2026) ───────────────────────────────

def test_entry_target_and_times_accept_seconds():
    from services import crude_execution, execution_service as ex
    assert ex.parse_hms("15:29:59") == (15, 29, 59) and ex.parse_hms("12:00") == (12, 0, 0)
    t = ex.entry_target_dt(crude_execution.entry_time())
    assert (t.hour, t.minute, t.second) == (15, 29, 59)
    assert crude_execution.exit_time_for(__import__("datetime").date(2026, 12, 9)) == "23:49:59"
    assert crude_execution.exit_time_for(__import__("datetime").date(2026, 7, 1)) == "23:24:59"


def test_crude_jobs_fire_at_the_59th_second():
    import scheduler
    from config import settings
    settings.enable_scheduler = True
    scheduler._scheduler = None
    try:
        s = scheduler.start_scheduler()
        jobs = {j.id: j for j in s.get_jobs()}
        def fields(job_id):
            return {f.name: str(f) for f in jobs[job_id].trigger.fields}
        assert fields("execute_crude_entry")["second"] == "44" and fields("execute_crude_entry")["minute"] == "29"
        assert fields("execute_crude_exit_234959")["second"] == "59"
        assert fields("execute_crude_exit_retry_234959")["minute"] == "50" and fields("execute_crude_exit_retry_234959")["second"] == "29"
        assert fields("execute_crude_exit_last_retry_234959")["minute"] == "52" and fields("execute_crude_exit_last_retry_234959")["second"] == "59"
        assert fields("execute_crude_exit_232459")["second"] == "59"
    finally:
        scheduler.shutdown_scheduler()
