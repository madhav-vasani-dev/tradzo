"""Jobs must not run while their market is closed: weekends, NSE holidays, and closed MCX sessions
(MCX often closes only its morning session on a holiday; on New Year's Day only the evening)."""
from datetime import datetime

import pytest

import scheduler
from config import settings
from services import execution_service, market_calendar as mc


@pytest.mark.parametrize("job_id, when, expected", [
    # Christmas 2026 (Fri): NSE and MCX fully closed
    ("vwap_checkpoint_open", (2026, 12, 25, 9, 44), False),
    ("execute_entry", (2026, 12, 25, 11, 59), False),
    ("execute_crude_entry", (2026, 12, 25, 15, 29), False),
    ("crude_ema_checkpoint", (2026, 12, 25, 18, 14), False),
    ("sync_order_statuses", (2026, 12, 25, 12, 5), False),
    ("kotak_daily_login", (2026, 12, 25, 8, 45), False),
    # a Sunday: everything closed
    ("sync_order_statuses", (2026, 12, 20, 18, 16), False),
    ("market_data_health", (2026, 12, 20, 10, 0), False),
    # Guru Nanak Jayanti (Tue 24 Nov 2026): NSE closed; MCX morning closed, evening open
    ("vwap_pre_open", (2026, 11, 24, 9, 20), False),
    ("execute_crude_entry", (2026, 11, 24, 15, 29), False),          # straddle needs both sessions
    ("crude_ema_pre_check", (2026, 11, 24, 15, 25), True),           # prepares for the evening
    ("crude_ema_checkpoint", (2026, 11, 24, 15, 44), False),         # MCX still closed
    ("crude_ema_checkpoint", (2026, 11, 24, 17, 14), True),          # evening session open
    ("sync_order_statuses", (2026, 11, 24, 12, 0), True),            # MCX trades today
    # New Year's Day 2026 (Thu): NSE open; MCX morning open, evening closed
    ("vwap_checkpoint", (2026, 1, 1, 9, 44), True),
    ("execute_crude_entry", (2026, 1, 1, 15, 29), False),            # couldn't exit at night
    ("crude_ema_checkpoint", (2026, 1, 1, 15, 44), False),
    # a normal trading day
    ("vwap_checkpoint", (2026, 12, 21, 9, 44), True),
    ("execute_crude_entry", (2026, 12, 21, 15, 29), True),
    ("crude_ema_time_exit_summer", (2026, 12, 21, 23, 24), True),
    # a year whose list isn't in the app yet: weekdays count as trading days
    ("vwap_pre_open", (2027, 1, 4, 9, 20), True),
])
def test_calendar_rules(job_id, when, expected):
    ok, why = mc.allows(job_id, datetime(*when))
    assert ok is expected, why


def test_job_groups():
    assert mc.job_group("pre_entry_check_crude") == "mcx_full"
    assert mc.job_group("pre_entry_check") == "nse"
    assert mc.job_group("eod_cleanup_crude_winter") == "mcx_full"
    assert mc.job_group("eod_cleanup") == "nse"
    assert mc.job_group("crude_ema_eod_summer") == "mcx_evening"
    assert mc.job_group("vwap_checkpoint_open") == "nse"
    assert mc.job_group("sync_order_statuses") == "any"


@pytest.fixture
def started(monkeypatch):
    ran = []

    async def fake_sync():
        ran.append(True)
        return {"synced": 0}
    monkeypatch.setattr(execution_service, "sync_order_statuses", fake_sync)
    logs = []
    monkeypatch.setattr(execution_service, "_log", lambda kind, msg, sev, **kw: logs.append((kind, msg)))
    monkeypatch.setattr(settings, "enable_scheduler", True)
    scheduler._scheduler = None
    scheduler._market_notes.clear()
    s = scheduler.start_scheduler()
    yield s, ran, logs
    scheduler.shutdown_scheduler()
    scheduler._market_notes.clear()


def _at(monkeypatch, *when):
    monkeypatch.setattr(scheduler, "_ist_now", lambda: scheduler._IST_TZ.localize(datetime(*when)))


def test_every_job_is_gated(started):
    s, _, _ = started
    assert all(getattr(j.func, "__wrapped__", None) for j in s.get_jobs())


def test_closed_market_skips_the_job_and_logs_once(started, monkeypatch):
    s, ran, logs = started
    job = s.get_job("sync_order_statuses")
    _at(monkeypatch, 2026, 12, 25, 12, 5)                     # Christmas
    assert job.func()["status"] == "market_closed"
    assert job.func()["status"] == "market_closed"
    assert ran == []
    closed = [m for k, m in logs if k == "market_closed"]
    assert len(closed) == 1 and "Christmas" in closed[0]      # one Activity note a day, not a minute
    _at(monkeypatch, 2026, 12, 20, 12, 5)                     # a Sunday: skipped, no Activity note
    assert job.func()["status"] == "market_closed" and len(logs) == 1


def test_open_market_runs_the_job(started, monkeypatch):
    s, ran, logs = started
    _at(monkeypatch, 2026, 12, 21, 12, 5)                     # Monday, both markets open
    assert s.get_job("sync_order_statuses").func() == {"synced": 0}
    assert ran == [True] and logs == []


def test_unlisted_year_runs_but_warns_once_a_day(started, monkeypatch):
    s, ran, logs = started
    job = s.get_job("sync_order_statuses")
    _at(monkeypatch, 2028, 1, 3, 12, 5)
    job.func()
    job.func()
    assert ran == [True, True]
    warns = [m for k, m in logs if k == "market_calendar"]
    assert len(warns) == 1 and "2028" in warns[0]


def test_nse_2027_holidays_are_listed():
    from datetime import date
    from services import market_calendar as mc
    for d in (date(2027, 1, 26), date(2027, 3, 10), date(2027, 3, 22), date(2027, 3, 26), date(2027, 4, 14),
              date(2027, 4, 15), date(2027, 4, 19), date(2027, 5, 17), date(2027, 6, 16), date(2027, 10, 29)):
        assert mc.nse_open(d)[0] is False and d.weekday() < 5
    assert mc.nse_open(date(2027, 1, 27))[0] is True
    # MCX: the same days, closed for both sessions (no strategy trades them)
    for d in (date(2027, 1, 26), date(2027, 10, 29), date(2027, 3, 22)):
        assert mc.mcx_sessions(d)[:2] == (False, False)
    assert mc.mcx_sessions(date(2027, 1, 27))[:2] == (True, True)
    assert mc.year_listed("NSE", date(2027, 1, 4)) and mc.year_listed("MCX", date(2027, 1, 4))
