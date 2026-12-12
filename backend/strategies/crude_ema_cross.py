"""Crude 12.26 — MCX CRUDEOILM futures, 12/26 EMA crossover on 15-minute candles.

Instrument & size
-----------------
CRUDEOILM futures, current month. 1 lot per 1x (1 lot = 10 barrels; 1 point = ₹10 per lot). The
minimum deployment is 1 lot; the rules file's 2 lots (1 point = ₹20) is a 2x deployment.

Contract
--------
The nearest futures expiry ON OR AFTER today: on the futures expiry day the expiring (current
month) contract is still traded, and from the next day the next month's contract. EMAs are
computed on the candles of the contract being traded.

Candles & EMAs
--------------
15-minute candles aligned to the MCX open (09:00, 09:15, …). EMA(12) and EMA(26) of the closes,
seeded with the simple average of the first N closes and carried over several days of history, so
the values match a chart. The engine reads prices at the 59th second of each candle's last minute
(xx:14:59, xx:29:59, …): the candle's close is the price at that second.

Entry (candle closes 15:30 … 22:30; no new entry after 22:30)
----------------------------------------------------------
BUY  when the 12 EMA crosses ABOVE the 26 EMA on a candle close (12 ≤ 26 on the previous close,
     12 > 26 now).
SELL when the 12 EMA crosses BELOW the 26 EMA (12 ≥ 26 before, 12 < 26 now).
Only a fresh cross triggers an entry — a trend that was already in place at 15:30 does not.

Exits — whichever comes first
-----------------------------
SL_40PT   : fixed 40-point stop from the entry fill, placed at the broker as a stop-limit order
            right after the entry fills (fires on any tick, even if the server is down).
EMA_CROSS : the EMAs cross the other way on a candle close → exit, and if that close is still
            inside the entry window (≤ 22:30) enter the opposite side straight away (reverse).
EOD_EXIT  : 23:30 candle close (23:29:59) while MCX closes at 23:55 (US winter time); 23:24:00
            in US summer time, when MCX closes at 23:30.

This module is pure (no I/O). Market data: services/crude_ema_market_data.py. Jobs and orders:
services/crude_ema_execution.py.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

import pytz

from strategies.base_strategy import BaseStrategy

STRATEGY_CODE = "CRUDEOILM_EMA_CROSS"
STRATEGY_ID = "crude-ema-12-26"
STRATEGY_NAME = "Crude 12.26"
UNDERLYING = "CRUDEOILM"

FAST = 12
SLOW = 26
CANDLE_MINUTES = 15
SESSION_START = time(9, 0)            # MCX opens 09:00 IST; 15-minute candles are aligned to it
ENTRY_FIRST_CLOSE = time(15, 30)      # first candle close that may open a trade
ENTRY_LAST_CLOSE = time(22, 30)       # last candle close that may open a trade
SL_POINTS = 40.0
LOTS_PER_MULTIPLE = 1                 # 1x = 1 lot (minimum); the rules file's 2 lots = 2x
UNITS_PER_LOT = 10                    # barrels per CRUDEOILM lot
PRICE_TICK = 1.0                      # CRUDEOILM futures tick = ₹1
# The EMAs need history to settle; fewer candles than this and the engine refuses to trade.
MIN_HISTORY_CANDLES = 4 * SLOW

# Exit time follows MCX's seasonal evening close.
EXIT_TIME_SUMMER = "23:24:00"         # US summer time: MCX closes 23:30
EXIT_TIME_WINTER = "23:29:59"         # US winter time: MCX closes 23:55 → the 23:30 candle close

BUY = "BUY"
SELL = "SELL"

# exitReason values (the rules file's names in brackets)
REASON_SL = "sl_40pt"                 # SL_40PT
REASON_CROSS = "ema_cross"            # EMA_CROSS
REASON_EOD = "eod_exit"               # EOD_EXIT
REASON_MANUAL = "manual_exit"
REASON_LABEL = {REASON_SL: "SL_40PT", REASON_CROSS: "EMA_CROSS", REASON_EOD: "EOD_EXIT",
                REASON_MANUAL: "MANUAL EXIT"}

_NEW_YORK = pytz.timezone("America/New_York")


@dataclass
class Candle:
    start: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0
    complete: bool = True


# ── Candles ───────────────────────────────────────────────────────────────────

def bucket_start(dt: datetime) -> datetime:
    """Start of the 15-minute candle containing `dt` (aligned to 09:00, i.e. clock quarters)."""
    return dt.replace(minute=dt.minute - dt.minute % CANDLE_MINUTES, second=0, microsecond=0)


def candle_close_time(start: datetime) -> datetime:
    return start + timedelta(minutes=CANDLE_MINUTES)


def aggregate(minutes: list[Candle]) -> list[Candle]:
    """Roll ascending 1-minute candles up into 15-minute candles. A 15-minute candle is complete
    only when all its minutes are complete."""
    out: list[Candle] = []
    for m in minutes:
        start = bucket_start(m.start)
        if out and out[-1].start == start:
            c = out[-1]
            c.high = max(c.high, m.high)
            c.low = min(c.low, m.low)
            c.close = m.close
            c.volume += m.volume
            c.complete = c.complete and m.complete
        else:
            out.append(Candle(start=start, open=m.open, high=m.high, low=m.low, close=m.close,
                              volume=m.volume, complete=m.complete))
    return out


# ── EMAs & signal ─────────────────────────────────────────────────────────────

def ema_series(values: list[float], period: int) -> list[float | None]:
    """EMA with α = 2 / (period + 1), seeded with the simple average of the first `period`
    values (None before that) — the usual charting definition."""
    out: list[float | None] = [None] * len(values)
    if len(values) < period:
        return out
    alpha = 2.0 / (period + 1)
    ema = sum(values[:period]) / period
    out[period - 1] = ema
    for i in range(period, len(values)):
        ema = alpha * values[i] + (1 - alpha) * ema
        out[i] = ema
    return out


def cross_signal(fast_prev: float | None, slow_prev: float | None,
                 fast_now: float | None, slow_now: float | None) -> str | None:
    """BUY on a cross above, SELL on a cross below, else None."""
    if None in (fast_prev, slow_prev, fast_now, slow_now):
        return None
    if fast_prev <= slow_prev and fast_now > slow_now:
        return BUY
    if fast_prev >= slow_prev and fast_now < slow_now:
        return SELL
    return None


def ema_state(candles: list[Candle]) -> dict:
    """EMAs on the last two candles and the signal on the last one.

    {"fast", "slow", "fastPrev", "slowPrev", "signal", "candle": start of the last candle,
     "close": its close, "count": number of candles}."""
    closes = [c.close for c in candles]
    fast = ema_series(closes, FAST)
    slow = ema_series(closes, SLOW)
    if len(closes) < 2:
        return {"fast": None, "slow": None, "fastPrev": None, "slowPrev": None, "signal": None,
                "candle": candles[-1].start if candles else None,
                "close": closes[-1] if closes else None, "count": len(closes)}
    return {
        "fast": fast[-1], "slow": slow[-1], "fastPrev": fast[-2], "slowPrev": slow[-2],
        "signal": cross_signal(fast[-2], slow[-2], fast[-1], slow[-1]),
        "candle": candles[-1].start, "close": closes[-1], "count": len(closes),
    }


def is_entry_close(close_at: time) -> bool:
    """True when a candle closing at `close_at` may open a trade (15:30 … 22:30)."""
    return ENTRY_FIRST_CLOSE <= close_at <= ENTRY_LAST_CLOSE


def decide(position_side: str | None, signal: str | None, entry_allowed: bool) -> dict:
    """What to do on a candle close: {"exit": bool, "enter": BUY | SELL | None}.

    flat + cross            → enter (if allowed)
    open + cross same way   → nothing
    open + cross other way  → exit (EMA_CROSS) and, if allowed, enter the other side (reverse)
    """
    if signal not in (BUY, SELL):
        return {"exit": False, "enter": None}
    if position_side is None:
        return {"exit": False, "enter": signal if entry_allowed else None}
    if position_side == signal:
        return {"exit": False, "enter": None}
    return {"exit": True, "enter": signal if entry_allowed else None}


# ── Stop-loss, sizing, P&L ────────────────────────────────────────────────────

def sl_trigger(side: str, entry_price: float, points: float = SL_POINTS, tick: float = PRICE_TICK) -> float:
    """Stop trigger `points` from the entry, on the tick grid, never further than `points`.

    BUY  (long)  → entry − 40, rounded UP to the tick   (a SELL stop below)
    SELL (short) → entry + 40, rounded DOWN to the tick (a BUY stop above)
    """
    if side == BUY:
        return round(math.ceil(round((entry_price - points) / tick, 6)) * tick, 2)
    return round(math.floor(round((entry_price + points) / tick, 6)) * tick, 2)


def sl_limit(side: str, trigger: float, buffer_pct: float, tick: float = PRICE_TICK) -> float:
    """Limit price of the stop-limit order: `buffer_pct` past the trigger in the closing direction,
    so it fills through a fast move while capping the worst price."""
    pad = max(trigger * buffer_pct / 100.0, 2 * tick)
    if side == BUY:          # long → the stop SELLS
        return max(round(math.floor(round((trigger - pad) / tick, 6)) * tick, 2), tick)
    return round(math.ceil(round((trigger + pad) / tick, 6)) * tick, 2)


def sl_hit(side: str, sl_price: float, low: float, high: float) -> bool:
    """Would a candle with this low/high have touched the stop?"""
    return low <= sl_price if side == BUY else high >= sl_price


def closing_side(side: str) -> str:
    return SELL if side == BUY else BUY


def lots_for(multiple: int) -> int:
    return LOTS_PER_MULTIPLE * max(int(multiple or 0), 0)


def pnl(side: str, entry: float, exit_price: float, qty: float, units: float) -> float:
    diff = float(exit_price) - float(entry)
    if side == SELL:
        diff = -diff
    return diff * float(qty) * float(units)


# ── Contract & exit time ──────────────────────────────────────────────────────

def pick_future_expiry(expiries: list[date], today: date) -> date:
    """Current-month futures: the nearest expiry on or after today (the expiring contract is
    still used on its expiry day; the next month's from the day after)."""
    upcoming = sorted(e for e in expiries if e >= today)
    if not upcoming:
        raise RuntimeError(f"No {UNDERLYING} futures expiring on/after {today}")
    return upcoming[0]


def is_us_summer_time(day: date) -> bool:
    """MCX moves its evening close with US daylight saving (the Monday after the US change);
    New York at midday gives exactly those trading days."""
    noon = _NEW_YORK.localize(datetime(day.year, day.month, day.day, 12, 0))
    return bool(noon.dst())


def parse_hms(value: str) -> time:
    parts = [int(p) for p in str(value).split(":")]
    while len(parts) < 3:
        parts.append(0)
    return time(parts[0], parts[1], parts[2])


def exit_time_for(day: date, summer: str = EXIT_TIME_SUMMER, winter: str = EXIT_TIME_WINTER) -> time:
    return parse_hms(summer if is_us_summer_time(day) else winter)


class CrudeEmaCrossStrategy(BaseStrategy):
    """Registry entry. The option-straddle hooks of BaseStrategy do not apply: the engine for this
    strategy is services/crude_ema_execution.py."""

    STRATEGY_CODE = STRATEGY_CODE
    LOT_SIZE = LOTS_PER_MULTIPLE
    STOP_LOSS_PCT = 0.0

    def get_entry_legs(self, deployment: dict, atm_strike: int, expiry: str, lots: int) -> list[dict]:
        raise NotImplementedError("CRUDEOILM_EMA_CROSS is run by services/crude_ema_execution.py")

    def calculate_sl_price(self, entry_price: float) -> float:
        raise NotImplementedError("CRUDEOILM_EMA_CROSS uses a fixed 40-point stop (see sl_trigger)")

    def get_square_off_order(self, position: dict) -> dict:
        return {
            "instrument_key": position["instrumentKey"],
            "quantity": position["quantity"],
            "transaction_type": closing_side(position.get("side") or BUY),
            "order_type": "LIMIT",
            "validity": "DAY",
            "exchange": "MCX",
            "tag": f"CE_SQ_{position['id'][:8].upper()}",
        }
