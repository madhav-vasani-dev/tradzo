"""NSE and MCX trading calendar: which scheduler jobs may run today.

Sources (official circulars, 2026):
- NSE (equity, F&O): circular NSE/FAOP/71777 (12 Dec 2025), plus 15 Jan 2026 (Maharashtra
  municipal election, circular NSE/FAOP/72262).
- MCX: circular MCX/TRD/636/2025 (15 Dec 2025). MCX trades in two sessions, morning 09:00–17:00
  and evening 17:00–23:30/23:55; a holiday can close one or both.

Weekends are always closed. Special weekend sessions (Budget day, Muhurat trading) are NOT traded by
any strategy, so they count as closed too.

ADD EACH NEW YEAR when the exchanges publish their lists (usually mid-December). For a year that
isn't listed, weekdays are treated as trading days and a warning is logged every day.
"""
from __future__ import annotations

from datetime import date, datetime, time

# date → description. Weekday holidays only (weekends are closed anyway).
NSE_HOLIDAYS: dict[date, str] = {
    date(2026, 1, 15): "Municipal Corporation Election (Maharashtra)",
    date(2026, 1, 26): "Republic Day",
    date(2026, 3, 3): "Holi",
    date(2026, 3, 26): "Shri Ram Navami",
    date(2026, 3, 31): "Shri Mahavir Jayanti",
    date(2026, 4, 3): "Good Friday",
    date(2026, 4, 14): "Dr. Baba Saheb Ambedkar Jayanti",
    date(2026, 5, 1): "Maharashtra Day",
    date(2026, 5, 28): "Bakri Id",
    date(2026, 6, 26): "Muharram",
    date(2026, 9, 14): "Ganesh Chaturthi",
    date(2026, 10, 2): "Mahatma Gandhi Jayanti",
    date(2026, 10, 20): "Dussehra",
    date(2026, 11, 10): "Diwali-Balipratipada",
    date(2026, 11, 24): "Prakash Gurpurb Sri Guru Nanak Dev",
    date(2026, 12, 25): "Christmas",
    # 2027 (NSE trading holidays list; all fall on weekdays). Diwali Laxmi Pujan is a Muhurat-only
    # evening session, which no strategy trades, so the day counts as closed.
    date(2027, 1, 26): "Republic Day",
    date(2027, 3, 10): "Id-Ul-Fitr (Ramadan Eid)",
    date(2027, 3, 22): "Holi",
    date(2027, 3, 26): "Good Friday",
    date(2027, 4, 14): "Dr. Baba Saheb Ambedkar Jayanti",
    date(2027, 4, 15): "Shri Ram Navami",
    date(2027, 4, 19): "Shri Mahavir Jayanti",
    date(2027, 5, 17): "Bakri Id",
    date(2027, 6, 16): "Muharram",
    date(2027, 10, 29): "Diwali Laxmi Pujan",
}

# date → (morning session open, evening session open, description). Weekday holidays only.
MCX_HOLIDAYS: dict[date, tuple[bool, bool, str]] = {
    date(2026, 1, 1): (True, False, "New Year Day"),
    date(2026, 1, 15): (False, True, "Municipal Corporation Election (Maharashtra)"),
    date(2026, 1, 26): (False, False, "Republic Day"),
    date(2026, 3, 3): (False, True, "Holi"),
    date(2026, 3, 26): (False, True, "Shri Ram Navami"),
    date(2026, 3, 31): (False, True, "Shri Mahavir Jayanti"),
    date(2026, 4, 3): (False, False, "Good Friday"),
    date(2026, 4, 14): (False, True, "Dr. Baba Saheb Ambedkar Jayanti"),
    date(2026, 5, 1): (False, True, "Maharashtra Day"),
    date(2026, 5, 28): (False, True, "Bakri Id"),
    date(2026, 6, 26): (False, True, "Moharram"),
    date(2026, 9, 14): (False, True, "Ganesh Chaturthi"),
    date(2026, 10, 2): (False, False, "Mahatma Gandhi Jayanti"),
    date(2026, 10, 20): (False, True, "Dussehra"),
    date(2026, 11, 10): (False, True, "Diwali-Balipratipada"),
    date(2026, 11, 24): (False, True, "Guru Nanak Jayanti"),
    date(2026, 12, 25): (False, False, "Christmas"),
    # 2027: the same days as the NSE list. MCX may open its evening session (from 17:00) on some of
    # them, but no strategy trades those days, so they are closed for both sessions.
    date(2027, 1, 26): (False, False, "Republic Day"),
    date(2027, 3, 10): (False, False, "Id-Ul-Fitr (Ramadan Eid)"),
    date(2027, 3, 22): (False, False, "Holi"),
    date(2027, 3, 26): (False, False, "Good Friday"),
    date(2027, 4, 14): (False, False, "Dr. Baba Saheb Ambedkar Jayanti"),
    date(2027, 4, 15): (False, False, "Shri Ram Navami"),
    date(2027, 4, 19): (False, False, "Shri Mahavir Jayanti"),
    date(2027, 5, 17): (False, False, "Bakri Id"),
    date(2027, 6, 16): (False, False, "Muharram"),
    date(2027, 10, 29): (False, False, "Diwali Laxmi Pujan"),
}

LISTED_YEARS = {"NSE": {2026, 2027}, "MCX": {2026, 2027}}
MCX_EVENING_START = time(17, 0)

# Which market each scheduler job belongs to (first matching prefix wins).
_JOB_GROUPS: tuple[tuple[str, str], ...] = (
    ("pre_entry_check_crude", "mcx_full"),     # Crude Oil Mini straddle: enters 15:29:59 (morning
    ("execute_crude", "mcx_full"),             # session), exits ~23:24 (evening) → needs both
    ("eod_cleanup_crude", "mcx_full"),
    ("crude_ema", "mcx_evening"),              # Crude 12.26: trades to the evening close
    ("pre_entry_check", "nse"),                # Nifty straddle
    ("execute_entry", "nse"),
    ("execute_exit", "nse"),
    ("eod_cleanup", "nse"),
    ("vwap_", "nse"),                          # VWAP Intraday
)
# Jobs that prepare for the evening session and may run before it opens.
_EVENING_PREP = ("crude_ema_pre_check",)


def job_group(job_id: str) -> str:
    """'nse' | 'mcx_full' | 'mcx_evening' | 'any' (status resets, logins, market data, sync)."""
    for prefix, group in _JOB_GROUPS:
        if job_id.startswith(prefix):
            return group
    return "any"


def year_listed(exchange: str, d: date) -> bool:
    return d.weekday() >= 5 or d.year in LISTED_YEARS.get(exchange, set())


def nse_open(d: date) -> tuple[bool, str]:
    """(trading day?, reason if not)."""
    if d.weekday() >= 5:
        return False, "weekend"
    if d in NSE_HOLIDAYS:
        return False, f"NSE holiday: {NSE_HOLIDAYS[d]}"
    return True, ""


def mcx_sessions(d: date) -> tuple[bool, bool, str]:
    """(morning open, evening open, holiday name or 'weekend' or '')."""
    if d.weekday() >= 5:
        return False, False, "weekend"
    if d in MCX_HOLIDAYS:
        return MCX_HOLIDAYS[d]
    return True, True, ""


def allows(job_id: str, now: datetime) -> tuple[bool, str]:
    """May this job run now? (yes/no, reason when no). `now` is IST."""
    d, group = now.date(), job_group(job_id)
    nse_ok, nse_why = nse_open(d)
    morning, evening, mcx_name = mcx_sessions(d)
    if group == "nse":
        return nse_ok, nse_why
    if group == "mcx_full":
        if morning and evening:
            return True, ""
        return False, ("weekend" if mcx_name == "weekend" else
                       f"MCX {_closed(morning, evening)}: {mcx_name}")
    if group == "mcx_evening":
        if not evening:
            return False, ("weekend" if mcx_name == "weekend" else
                           f"MCX {_closed(morning, evening)}: {mcx_name}")
        if not morning and now.time() < MCX_EVENING_START and not job_id.startswith(_EVENING_PREP):
            return False, f"MCX morning session closed: {mcx_name} (opens 17:00)"
        return True, ""
    # 'any': run if either exchange trades today
    if nse_ok or morning or evening:
        return True, ""
    return False, nse_why if nse_why == "weekend" else f"NSE and MCX closed: {mcx_name or nse_why}"


def _closed(morning: bool, evening: bool) -> str:
    if not morning and not evening:
        return "closed"
    return "morning session closed" if not morning else "evening session closed"
