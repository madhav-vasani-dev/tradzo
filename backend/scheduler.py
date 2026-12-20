"""APScheduler setup — all jobs in IST.

Nifty straddle (Mon–Fri):
  08:00     reset_daily_statuses  — reset userStrategy.status to "enabled"
  11:55     pre_entry_check       — validate tokens, set status="ready" (Nifty only)
  11:59:45  execute_entry         — pre-stage, then place straddle orders + SL at 12:00:00
  15:29     execute_exit          — cancel SL orders, square off remaining
  15:29:30  execute_exit (retry)  — re-run ONLY legs the first pass tried and failed to close
  15:31     eod_cleanup           — compute PnL, log day summary

Crude Oil Mini — MCX CRUDEOILM straddle (Mon–Fri):
  15:24:59  pre_entry_check_crude — Kotak logins, warm MCX instruments, status="ready"
  15:29:44  execute_crude_entry   — pre-stage, then sell ATM CE + PE at 15:29:59 + 20% SL
  23:24:59  execute_crude_exit    — cancel SL orders, square off remaining (US summer time;
  23:49:59                          23:49:59 in US winter time when MCX closes at 23:55)
  +30s      execute_crude_exit (retry)
  +3m       execute_crude_exit (last retry, before the close)
  +4m       eod_cleanup_crude

VWAP Intraday — 5 NSE stocks, MIS (Mon–Fri):
  09:20               vwap_pre_open      — NSE tokens, this month's quantities, broker checks
  09:44:57–14:59:57   vwap_checkpoint    — every minute: stage at :57, prices + orders at :59
                                           (15-min closes: VWAP stop + entries; other minutes
                                           only retry an exit that failed)
  14:59:59            (inside the 14:59 vwap_checkpoint) square off everything still open
  15:00:05, 15:01     vwap_time_exit     — backup square-off for anything still open
  15:05               vwap_eod

Crude 12.26 — CRUDEOILM futures, 12/26 EMA cross on 15-minute candles (Mon–Fri):
  15:25:30            crude_ema_pre_check  — contract, EMA history, broker checks, status="ready"
  15:29:57–23:29:57   crude_ema_checkpoint — every 15-minute candle close: stage at :57, act at :59
                                             (cross → entry / EMA_CROSS exit + reverse; entries on
                                             closes 15:30–22:30; 23:29:59 = EOD exit in US winter)
  every minute :20    crude_ema_sync       — live stop-loss fills, missing stops, paper stops,
                                             retries of failed exits
  23:24:00            crude_ema_time_exit  — EOD exit in US summer time (MCX closes 23:30)
  exit +30s, +3m      crude_ema_time_exit (retry) — backups, both seasons
  exit +5m            crude_ema_eod

Market data sources (Mon–Fri):
  09:05     market_data_pre_market — test every source, log an error if none works, warn on expiry
  every 2 min 09:00–23:58  market_data_health — re-test sources; the getter skips failing ones

Kotak Neo (Mon–Fri):
  08:45     kotak_daily_login     — fresh TOTP + MPIN session for every connected account

Continuous (trading days only):
  every minute  sync_order_statuses — poll open positions for SL/target hits

Market calendar: every job is gated by services/market_calendar.py when it fires. NSE jobs
(Nifty, VWAP) skip NSE holidays; Crude Oil Mini straddle jobs need both MCX sessions; Crude
12.26 needs the MCX evening session (before 17:00 only its pre-check runs on a morning-closed
day); shared jobs (resets, logins, market data, sync) run if NSE or MCX trades that day.
Weekends are always closed.

Entry jobs are scheduled `settings.entry_prestage_lead_seconds` EARLY. The job spends
that lead window on Firestore reads, token decryption, instrument resolution and the
market snapshot, then sleeps to the exact entry second before sending any order — so
the fill lands at 12:00:00 rather than drifting out to 12:00:12.
"""
import asyncio
import logging
from datetime import datetime, timedelta

from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from config import IST, settings
from services import (crude_ema_execution, crude_execution, execution_service, kotak_service,
                      market_data_sources, vwap_execution)

log = logging.getLogger("tradzo.scheduler")

_scheduler: BackgroundScheduler | None = None

# Jobs that act at an exact second (entries, candle-close checks, exits). They run on their own
# thread pool so slow background jobs (pre-checks, syncs, health checks) can never delay them.
# 16 Dec 2026: on the web server's shared ~6-thread pool, the 15:29:57 Crude 12.26 check queued
# behind other jobs, started >2 s late and was silently dropped — missing a BUY cross.
_CRITICAL_PREFIXES = ("execute_entry", "execute_exit", "execute_crude_entry", "execute_crude_exit",
                      "vwap_checkpoint", "vwap_time_exit", "crude_ema_checkpoint", "crude_ema_time_exit")
_WEEKDAYS = "mon-fri"


def _prestage_trigger(entry_time: str, day_of_week: str) -> CronTrigger:
    """CronTrigger that fires `entry_prestage_lead_seconds` before `entry_time` ("HH:MM")."""
    hour, minute, second = _hms(entry_time)
    lead = max(0, int(settings.entry_prestage_lead_seconds))
    fire_at = datetime(2000, 1, 1, hour, minute, second) - timedelta(seconds=lead)
    log.info("Entry %s will pre-stage at %s (lead %ds).",
             entry_time, fire_at.strftime("%H:%M:%S"), lead)
    return CronTrigger(
        day_of_week=day_of_week,
        hour=fire_at.hour,
        minute=fire_at.minute,
        second=fire_at.second,
        timezone=IST,
    )


def _hm(value: str) -> tuple[int, int]:
    hour, minute = (int(part) for part in str(value).split(":")[:2])
    return hour, minute


def _hms(value: str) -> tuple[int, int, int]:
    """"HH:MM" or "HH:MM:SS" → (hour, minute, second)."""
    parts = [int(part) for part in str(value).split(":")]
    while len(parts) < 3:
        parts.append(0)
    return parts[0], parts[1], parts[2]


def _run_async(coro_fn):
    """Wrap an async coroutine so APScheduler can schedule it as a sync callable."""
    def _job():
        return asyncio.run(coro_fn())
    _job.__name__ = getattr(coro_fn, "__name__", "job")
    return _job


def _run_sync(fn):
    """Wrap a sync function for APScheduler (no-op wrapper for clarity)."""
    return fn


def start_scheduler() -> BackgroundScheduler | None:
    global _scheduler
    if not settings.enable_scheduler:
        log.info("Scheduler disabled via ENABLE_SCHEDULER=false.")
        return None
    if _scheduler is not None:
        return _scheduler
    import multiprocessing
    if multiprocessing.parent_process() is not None:
        # A child process (e.g. a seasonality worker) must never run its own scheduler: it would
        # fire every trading job a second time.
        log.warning("Not starting the scheduler in a child process.")
        return None

    # Own thread (not the web server's event loop) and own worker pools: a stalled request
    # handler or a burst of jobs can no longer push a job past its start time.
    _scheduler = BackgroundScheduler(
        timezone=IST,
        executors={"default": ThreadPoolExecutor(max_workers=20),
                   "critical": ThreadPoolExecutor(max_workers=12)},
    )

    # ── 08:00 — Reset all userStrategy statuses to "enabled" ──────────────
    _scheduler.add_job(
        _run_sync(execution_service.reset_daily_statuses),
        CronTrigger(day_of_week=_WEEKDAYS, hour=8, minute=0, timezone=IST),
        id="reset_daily_statuses",
        replace_existing=True,
    )

    # ── Market data sources: morning check, then a health check every 2 min ─
    _scheduler.add_job(
        _run_async(market_data_sources.pre_market_check),
        CronTrigger(day_of_week=_WEEKDAYS, hour=9, minute=5, timezone=IST),
        id="market_data_pre_market",
        replace_existing=True,
        misfire_grace_time=120,
    )
    _scheduler.add_job(
        _run_async(market_data_sources.check_all),
        CronTrigger(day_of_week=_WEEKDAYS, hour="9-23", minute="*/2", second=30, timezone=IST),
        id="market_data_health",
        replace_existing=True,
        max_instances=1,
    )

    # ── 11:55 — Pre-entry token validation + set status="ready" ───────────
    _scheduler.add_job(
        _run_sync(execution_service.pre_entry_check),
        CronTrigger(day_of_week=_WEEKDAYS, hour=11, minute=55, timezone=IST),
        id="pre_entry_check",
        replace_existing=True,
    )

    # ── 11:59:45 — Pre-stage, then fire SELL + SL orders at 12:00:00 sharp ─
    _scheduler.add_job(
        _run_async(execution_service.execute_entry),
        _prestage_trigger(execution_service.NIFTY_ENTRY_TIME, _WEEKDAYS),
        id="execute_entry",
        replace_existing=True,
        misfire_grace_time=10,
    )

    # ── Active Order Polling (every 1 minute 24/7 for crypto + equity) ──────
    _scheduler.add_job(
        _run_async(execution_service.sync_order_statuses),
        CronTrigger(day_of_week="*", hour="*", minute="*", timezone=IST),
        id="sync_order_statuses",
        replace_existing=True,
        # APScheduler's default grace is 1 s: a brief stall dropped the run and raised a "server busy"
        # alarm (20 Dec 2026). A sync a few seconds late is harmless; the next minute's run is coalesced.
        misfire_grace_time=30,
        coalesce=True,
        max_instances=1,
    )

    # ── 15:29 — Nifty Exit: cancel SL orders, square off remaining positions ─
    _scheduler.add_job(
        _run_async(execution_service.execute_exit),
        CronTrigger(day_of_week=_WEEKDAYS, hour=15, minute=29, timezone=IST),
        id="execute_exit",
        replace_existing=True,
        misfire_grace_time=45,    # default is 1s: a brief stall would silently skip the exit
    )

    # ── 15:29:30 — Exit retry: only touches legs still open/closing after the first pass
    #    (e.g. an exit order that didn't fill). Position claims make it safe to overlap. ─
    _scheduler.add_job(
        _run_async(lambda: execution_service.execute_exit(retry=True)),
        CronTrigger(day_of_week=_WEEKDAYS, hour=15, minute=29, second=30, timezone=IST),
        id="execute_exit_retry",
        replace_existing=True,
        misfire_grace_time=20,
    )

    # ── 15:31 — EOD: compute PnL, log daily summary ───────────────────────
    _scheduler.add_job(
        _run_sync(execution_service.eod_cleanup),
        CronTrigger(day_of_week=_WEEKDAYS, hour=15, minute=31, timezone=IST),
        id="eod_cleanup",
        replace_existing=True,
    )

    # ── Kotak Neo — daily automatic login (TOTP + MPIN) ──────────────────
    k_h, k_m = _hm(getattr(settings, "kotak_daily_login_time", "08:45"))
    _scheduler.add_job(
        _run_async(kotak_service.daily_login_all),
        CronTrigger(day_of_week=_WEEKDAYS, hour=k_h, minute=k_m, timezone=IST),
        id="kotak_daily_login",
        replace_existing=True,
        misfire_grace_time=600,
    )

    # ── Crude Oil Mini (MCX) — 15:30 entry, 23:24 exit ────────────────────
    ce_h, ce_m, ce_s = _hms(crude_execution.entry_time())
    pre_at = datetime(2000, 1, 1, ce_h, ce_m, ce_s) - timedelta(minutes=5)
    _scheduler.add_job(
        _run_sync(crude_execution.pre_entry_check_crude),
        CronTrigger(day_of_week=_WEEKDAYS, hour=pre_at.hour, minute=pre_at.minute, second=pre_at.second,
                    timezone=IST),
        id="pre_entry_check_crude",
        replace_existing=True,
        misfire_grace_time=120,
    )
    _scheduler.add_job(
        _run_async(crude_execution.execute_crude_entry),
        _prestage_trigger(crude_execution.entry_time(), _WEEKDAYS),
        id="execute_crude_entry",
        replace_existing=True,
        misfire_grace_time=10,
    )
    # Exit: both seasons' slots are registered (23:24 US summer / 23:50 US winter); each job
    # checks the date and only the slot matching today's MCX close acts.
    for slot in crude_execution.exit_slots():
        cx_h, cx_m, cx_s = _hms(slot)
        base = datetime(2000, 1, 1, cx_h, cx_m, cx_s)
        sid = slot.replace(":", "")
        _scheduler.add_job(
            _run_async(lambda s=slot: crude_execution.execute_crude_exit(slot=s)),
            CronTrigger(day_of_week=_WEEKDAYS, hour=cx_h, minute=cx_m, second=cx_s, timezone=IST),
            id=f"execute_crude_exit_{sid}",
            replace_existing=True,
            misfire_grace_time=45,
        )
        at30 = base + timedelta(seconds=30)
        _scheduler.add_job(
            _run_async(lambda s=slot: crude_execution.execute_crude_exit(retry=True, slot=s)),
            CronTrigger(day_of_week=_WEEKDAYS, hour=at30.hour, minute=at30.minute, second=at30.second,
                        timezone=IST),
            id=f"execute_crude_exit_retry_{sid}",
            replace_existing=True,
            misfire_grace_time=20,
        )
        # Last-chance pass 3 min later — still before the MCX close — for any leg whose exit
        # failed twice; an MCX leg left open carries overnight (NRML).
        late = base + timedelta(minutes=3)
        _scheduler.add_job(
            _run_async(lambda s=slot: crude_execution.execute_crude_exit(retry=True, slot=s)),
            CronTrigger(day_of_week=_WEEKDAYS, hour=late.hour, minute=late.minute, second=late.second,
                        timezone=IST),
            id=f"execute_crude_exit_last_retry_{sid}",
            replace_existing=True,
            misfire_grace_time=30,
        )
        eod_at = base + timedelta(minutes=4)
        _scheduler.add_job(
            _run_sync(lambda s=slot: crude_execution.eod_cleanup_crude(slot=s)),
            CronTrigger(day_of_week=_WEEKDAYS, hour=eod_at.hour, minute=eod_at.minute, second=eod_at.second,
                        timezone=IST),
            id=f"eod_cleanup_crude_{sid}",
            replace_existing=True,
        )

    # ── VWAP Intraday (NSE equity, MIS) ───────────────────────────────────
    _scheduler.add_job(
        _run_async(vwap_execution.pre_open_check),
        CronTrigger(day_of_week=_WEEKDAYS, hour=9, minute=20, timezone=IST),
        id="vwap_pre_open",
        replace_existing=True,
        misfire_grace_time=300,
    )
    # Two triggers cover 09:44:57 … 14:59:57. Each run stages at :57 and acts at :59; a run that
    # starts more than 2 s late is dropped rather than acting on a stale minute.
    for job_id, hour, minute in (("vwap_checkpoint_open", "9", "44-59"), ("vwap_checkpoint", "10-14", "*")):
        _scheduler.add_job(
            _run_async(vwap_execution.run_checkpoint),
            CronTrigger(day_of_week=_WEEKDAYS, hour=hour, minute=minute, second=57, timezone=IST),
            id=job_id,
            replace_existing=True,
            misfire_grace_time=45,    # a late run acts on the closed candle (see run_checkpoint)
            max_instances=1,
            coalesce=True,
        )
    # The square-off itself runs inside the 14:59 checkpoint at 14:59:59. These are its backups:
    # anything that checkpoint could not close (or all of it, if that run was skipped).
    _scheduler.add_job(
        _run_async(vwap_execution.time_exit),
        CronTrigger(day_of_week=_WEEKDAYS, hour=15, minute=0, second=5, timezone=IST),
        id="vwap_time_exit",
        replace_existing=True,
        misfire_grace_time=45,
    )
    _scheduler.add_job(
        _run_async(lambda: vwap_execution.time_exit(retry=True)),
        CronTrigger(day_of_week=_WEEKDAYS, hour=15, minute=1, second=0, timezone=IST),
        id="vwap_time_exit_retry",
        replace_existing=True,
        misfire_grace_time=30,
    )
    _scheduler.add_job(
        _run_sync(vwap_execution.eod_summary),
        CronTrigger(day_of_week=_WEEKDAYS, hour=15, minute=5, timezone=IST),
        id="vwap_eod",
        replace_existing=True,
    )

    # ── Crude 12.26 (MCX CRUDEOILM futures, 12/26 EMA cross) ──────────────
    _scheduler.add_job(
        _run_async(crude_ema_execution.pre_check),
        CronTrigger(day_of_week=_WEEKDAYS, hour=15, minute=25, second=30, timezone=IST),
        id="crude_ema_pre_check",
        replace_existing=True,
        misfire_grace_time=120,
    )
    # Every 15-minute candle close from 15:30 to 23:30: stage at :57, act at :59. A run that starts
    # more than 2 s late is dropped rather than acting on a stale candle.
    _scheduler.add_job(
        _run_async(crude_ema_execution.run_checkpoint),
        CronTrigger(day_of_week=_WEEKDAYS, hour="15-23", minute="14,29,44,59", second=57, timezone=IST),
        id="crude_ema_checkpoint",
        replace_existing=True,
        misfire_grace_time=45,        # a late run acts on the closed candle (see run_checkpoint)
        max_instances=1,
        coalesce=True,
    )
    _scheduler.add_job(
        _run_async(crude_ema_execution.sync),
        CronTrigger(day_of_week=_WEEKDAYS, hour="15-23", minute="*", second=20, timezone=IST),
        id="crude_ema_sync",
        replace_existing=True,
        misfire_grace_time=20,
        max_instances=1,
        coalesce=True,
    )
    for slot in crude_ema_execution.exit_slots():
        h, m, sec = (int(x) for x in slot.split(":"))
        base = datetime(2000, 1, 1, h, m, sec)
        sid = slot.replace(":", "")
        # A slot on a candle close (23:29:59, US winter) is the checkpoint's own EOD exit.
        if not (sec == int(crude_ema_execution.check_second()) and m % 15 == 14):
            _scheduler.add_job(
                _run_async(lambda s=slot: crude_ema_execution.time_exit(slot=s)),
                CronTrigger(day_of_week=_WEEKDAYS, hour=h, minute=m, second=sec, timezone=IST),
                id=f"crude_ema_time_exit_{sid}",
                replace_existing=True,
                misfire_grace_time=45,
            )
        for n, delta in enumerate((timedelta(seconds=30), timedelta(minutes=3)), start=1):
            at = base + delta
            _scheduler.add_job(
                _run_async(lambda s=slot: crude_ema_execution.time_exit(slot=s, retry=True)),
                CronTrigger(day_of_week=_WEEKDAYS, hour=at.hour, minute=at.minute, second=at.second, timezone=IST),
                id=f"crude_ema_time_exit_retry{n}_{sid}",
                replace_existing=True,
                misfire_grace_time=30,
            )
        eod = base + timedelta(minutes=5)
        _scheduler.add_job(
            _run_sync(lambda s=slot: crude_ema_execution.eod_summary(slot=s)),
            CronTrigger(day_of_week=_WEEKDAYS, hour=eod.hour, minute=eod.minute, second=eod.second, timezone=IST),
            id=f"crude_ema_eod_{sid}",
            replace_existing=True,
        )

    for job in _scheduler.get_jobs():
        if job.id.startswith(_CRITICAL_PREFIXES):
            job.modify(executor="critical")
        # Nothing runs while its market is closed (weekends, NSE/MCX holidays, closed MCX sessions).
        job.modify(func=_market_gate(job.id, job.func))
    from apscheduler.events import (EVENT_JOB_ERROR, EVENT_JOB_EXECUTED, EVENT_JOB_MAX_INSTANCES,
                                    EVENT_JOB_MISSED)
    _scheduler.add_listener(_record_job_event, EVENT_JOB_EXECUTED | EVENT_JOB_ERROR | EVENT_JOB_MISSED
                            | EVENT_JOB_MAX_INSTANCES)
    _scheduler.start()
    log.info("Scheduler started (IST) with %d jobs.", len(_scheduler.get_jobs()))
    return _scheduler


# ── Market calendar gate ──────────────────────────────────────────────────────

def _ist_now() -> datetime:
    return datetime.now(_IST_TZ)


_market_notes: set[tuple[str, str]] = set()      # (date, key) already logged today


def _market_gate(job_id: str, fn):
    """Wrap a job so it does nothing while its market is closed (services/market_calendar.py)."""
    import functools

    @functools.wraps(fn)
    def _gated(*args, **kwargs):
        from services import market_calendar
        now = _ist_now()
        ok, why = market_calendar.allows(job_id, now)
        if not ok:
            _note_market(now, f"job:{job_id}", lambda: log.info("Market closed (%s): skipping %s.", why, job_id))
            if why != "weekend":
                _note_market(now, f"closed:{why}", lambda: _activity(
                    "market_closed", f"Market closed today ({why}): trading jobs for it are skipped.", "info", now))
            return {"status": "market_closed", "reason": why}
        _warn_unlisted_year(now)
        return fn(*args, **kwargs)
    return _gated


def _warn_unlisted_year(now: datetime) -> None:
    from services import market_calendar
    d = now.date()
    missing = [ex for ex in ("NSE", "MCX") if not market_calendar.year_listed(ex, d)]
    if missing:
        msg = (f"The {' and '.join(missing)} holiday list for {d.year} isn't in the app yet, so every weekday "
               f"is treated as a trading day. Add it to backend/services/market_calendar.py.")
        _note_market(now, f"unlisted:{d.year}", lambda: (log.warning(msg), _activity("market_calendar", msg, "warning", now)))


def _note_market(now: datetime, key: str, action) -> None:
    """Run `action` once per day per key (keeps logs and Firestore writes to one a day)."""
    day = now.strftime("%Y-%m-%d")
    if (day, key) in _market_notes:
        return
    _market_notes.add((day, key))
    if len(_market_notes) > 500:                   # forget earlier days
        for k in [k for k in _market_notes if k[0] != day]:
            _market_notes.discard(k)
    try:
        action()
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not log the market-calendar note: %s", exc)


def _activity(kind: str, msg: str, severity: str, now: datetime) -> None:
    from services import execution_service
    execution_service._log(kind, msg, severity, date_str=now.strftime("%Y-%m-%d"))


# ── Job results, for the admin Control Center ────────────────────────────────

_job_results: dict[str, dict] = {}
# config.IST is the zone NAME (a str, used by CronTrigger); datetimes need a tzinfo object.
import pytz as _pytz
_IST_TZ = _pytz.timezone("Asia/Kolkata")


def _short(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, dict):
        keep = {k: v for k, v in value.items() if isinstance(v, (int, float, str, bool)) and k not in ("basis", "tokens")}
        return ", ".join(f"{k}={v}" for k, v in list(keep.items())[:6]) or None
    return str(value)[:160]


_alerted: dict[str, float] = {}
_ALERT_EVERY_SECONDS = 600       # at most one Activity entry per job per 10 min (Firestore writes)


def _record_job_event(event) -> None:
    from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_MAX_INSTANCES, EVENT_JOB_MISSED
    bad = event.code in (EVENT_JOB_ERROR, EVENT_JOB_MISSED, EVENT_JOB_MAX_INSTANCES)
    _job_results[event.job_id] = {
        "at": datetime.now(_IST_TZ).isoformat(),
        "ok": not bad,
        "missed": event.code in (EVENT_JOB_MISSED, EVENT_JOB_MAX_INSTANCES),
        "error": str(getattr(event, "exception", None) or "")[:200] or None,
        "summary": _short(getattr(event, "retval", None)),
    }
    if bad:
        _alert_job_problem(event)


def _alert_job_problem(event) -> None:
    """A missed, skipped or crashed job goes to the Activity log (it used to reach only the
    server log, which is why the missed 15:29:57 Crude 12.26 check on 16 Dec left no trace)."""
    import time as _t
    from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_MISSED
    now = _t.monotonic()
    if now - _alerted.get(event.job_id, -1e9) < _ALERT_EVERY_SECONDS:
        return
    _alerted[event.job_id] = now
    when = getattr(event, "scheduled_run_time", None)
    at = when.astimezone(_IST_TZ).strftime("%H:%M:%S") if when else "?"
    if event.code == EVENT_JOB_ERROR:
        msg = f"Scheduler job '{event.job_id}' ({at}) crashed: {str(getattr(event, 'exception', ''))[:200]}"
    elif event.code == EVENT_JOB_MISSED:
        msg = (f"Scheduler job '{event.job_id}' did not run at {at}: it could not start within its grace "
               f"period (server busy).")
    else:
        msg = (f"Scheduler job '{event.job_id}' ({at}) was skipped: the previous run of it was still going.")
    log.error(msg)
    try:
        from services import execution_service
        execution_service._log("scheduler_problem", msg, "error",
                               date_str=datetime.now(_IST_TZ).strftime("%Y-%m-%d"),
                               metadata={"job": event.job_id})
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not write the scheduler alert to Activity: %s", exc)


def job_status() -> dict:
    """Every scheduled job with its next run and its last result in this process."""
    if _scheduler is None:
        return {"running": False, "jobs": []}
    jobs = []
    for j in _scheduler.get_jobs():
        nxt = j.next_run_time.astimezone(_IST_TZ).isoformat() if getattr(j, "next_run_time", None) else None
        jobs.append({"id": j.id, "next": nxt, "last": _job_results.get(j.id)})
    jobs.sort(key=lambda j: j["next"] or "9999")
    return {"running": bool(_scheduler.running), "jobs": jobs}


def shutdown_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None
