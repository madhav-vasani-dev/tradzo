"""VWAP Intraday — 4 NSE stocks, 15-minute candles, MIS (5x).

Universe & capital
------------------
DATAPATTNS, GODFRYPHLP, GMDCLTD, BSE. Each stock gets ₹5,000 cash × 5x MIS = ₹25,000 of buying
power per 1x. The user picks a multiple PER STOCK when deploying (0 = don't trade that stock),
so a 2x stock gets ₹50,000 of buying power.

Quantity (fixed for the calendar month)
---------------------------------------
Qty = floor(₹25,000 × multiple / open of the 09:15 candle on the month's FIRST trading day).
e.g. DATAPATTNS opens at ₹2,500 on 1 Dec → 10 shares for all of December (20 at 2x).

Candles & VWAP
--------------
15-minute candles from 09:15 (09:15–09:30, …, 14:45–15:00). VWAP resets daily:
    typical = (H + L + C) / 3,   VWAP = Σ(typical × volume) / Σ(volume)   (cumulative from 09:15)

Entry (checks at 09:44:58 … 14:44:58, at the 58th second of each 15-minute candle)
------------------------------------------------------------------------------------
BUY   when 2 consecutive 15m candles close strictly ABOVE their VWAP.
SHORT when 2 consecutive 15m candles close strictly BELOW their VWAP.
The 2nd candle's "close" is its price at the 58th second; the MIS market order goes out then.
Max 1 trade per stock per day. No new entries at/after 14:45.

Exits — whichever triggers first
--------------------------------
VWAP SL   : 2 consecutive COMPLETED 15m candles after the entry candle close strictly on the
            wrong side of VWAP (below for a BUY, above for a SHORT) → exit at the 2nd one's close.
Trail SL  : PeakPrice = best price since entry (max High for BUY / min Low for SHORT).
              Fav% ≥ 0.5% → SL = entry (breakeven)
              Fav% ≥ 1.5% → SL = entry × 1.0075  (SHORT: × 0.9925)
              Fav% ≥ 2.5% → SL = peak × 0.99     (SHORT: × 1.01), ratcheting with the peak
            The SL only ever moves in the favourable direction. Checked on every 1-minute close
            (58th second): exit if close ≤ SL (BUY) / close ≥ SL (SHORT).
Time exit : 15:00 IST — square off whatever is still open.

This module is pure (no I/O) so every rule can be unit-tested; the scheduling, market data and
order placement live in services/vwap_market_data.py and services/vwap_execution.py.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, time, timedelta

from strategies.base_strategy import BaseStrategy

STRATEGY_CODE = "VWAP_INTRADAY"
STRATEGY_ID = "vwap-intraday-stocks"
STRATEGY_NAME = "VWAP Intraday Stocks"

# (NSE symbol, ISIN). The ISIN gives the Upstox key "NSE_EQ|<ISIN>"; the NSE token (needed by
# Kotak and Jainam) is resolved at runtime from the Upstox instrument file.
STOCKS: tuple[tuple[str, str], ...] = (
    ("DATAPATTNS", "INE0IX101010"),
    ("GODFRYPHLP", "INE260B01028"),
    ("GMDCLTD", "INE131A01031"),
    ("BSE", "INE118H01025"),
)
SYMBOLS: tuple[str, ...] = tuple(s for s, _ in STOCKS)
ISIN_BY_SYMBOL: dict[str, str] = dict(STOCKS)

CASH_PER_STOCK = 5_000          # ₹ cash per stock at 1x
LEVERAGE = 5                    # MIS
BUYING_POWER_PER_STOCK = CASH_PER_STOCK * LEVERAGE   # ₹25,000 at 1x
MAX_STOCK_MULTIPLIER = 50

CANDLE_MINUTES = 15
SESSION_START = time(9, 15)
FIRST_ENTRY_CANDLE = time(9, 30)     # the 2nd candle of the first possible pair (checked 09:44:58)
LAST_ENTRY_CANDLE = time(14, 30)     # checked 14:44:58; nothing new at/after 14:45
LAST_CANDLE = time(14, 45)           # the 14:45–15:00 candle is the last one evaluated
TIME_EXIT = time(15, 0)

BUY = "BUY"
SELL = "SELL"                        # a SHORT position

# Trailing-stop steps: (favourable move %, kind, factor)
TRAIL_STEP1_PCT = 0.5
TRAIL_STEP2_PCT = 1.5
TRAIL_STEP3_PCT = 2.5
TRAIL_STEP2_LOCK = 0.0075            # entry × 1.0075 (BUY) / × 0.9925 (SHORT)
TRAIL_STEP3_GAP = 0.01               # peak × 0.99 (BUY) / × 1.01 (SHORT)
_EPS = 1e-9


# ── Sizing ────────────────────────────────────────────────────────────────────

def stock_multipliers(deployment: dict) -> dict[str, int]:
    """Per-stock multiples from a userStrategies doc. 0 = don't trade that stock.

    With a `stockMultipliers` map, a stock missing from it is NOT traded. A doc without the map
    (deployed some other way) applies its plain `multiplier` to every stock.
    """
    raw = deployment.get("stockMultipliers")
    if isinstance(raw, dict):
        vals = {sym: _as_int(raw.get(sym), 0) for sym in SYMBOLS}
    else:
        m = _as_int(deployment.get("multiplier"), 1)
        vals = {sym: m for sym in SYMBOLS}
    return {sym: max(0, min(MAX_STOCK_MULTIPLIER, m)) for sym, m in vals.items()}


def _as_int(value, default: int) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def monthly_quantity(first_day_open: float, multiple: int = 1) -> int:
    """floor(₹25,000 × multiple / first trading day's 09:15 open). 0 if it can't be sized."""
    if not first_day_open or first_day_open <= 0 or multiple <= 0:
        return 0
    return int(math.floor(round(BUYING_POWER_PER_STOCK * multiple / float(first_day_open), 9)))


def deployed_capital(multiples: dict[str, int]) -> float:
    """Cash the deployment ties up: ₹5,000 × Σ multiples."""
    return float(CASH_PER_STOCK * sum(max(0, int(m)) for m in multiples.values()))


# ── Candles & VWAP ────────────────────────────────────────────────────────────

@dataclass
class Candle:
    start: datetime                  # IST, candle start (09:15, 09:30 …)
    open: float
    high: float
    low: float
    close: float
    volume: float
    vwap: float = 0.0                # cumulative session VWAP at this candle's close
    complete: bool = True            # False for the candle still forming at the checkpoint

    @property
    def typical(self) -> float:
        return (self.high + self.low + self.close) / 3.0


def bucket_start(ts: datetime, minutes: int = CANDLE_MINUTES) -> datetime:
    """Start of the session-aligned bucket containing `ts` (09:15-anchored)."""
    anchor = ts.replace(hour=SESSION_START.hour, minute=SESSION_START.minute, second=0, microsecond=0)
    if ts < anchor:
        return anchor
    idx = int((ts - anchor).total_seconds() // (minutes * 60))
    return anchor + timedelta(minutes=minutes * idx)


def aggregate(minutes: list[Candle], bucket_minutes: int = CANDLE_MINUTES) -> list[Candle]:
    """Group 1-minute candles (any order) into session-aligned candles, sorted by time."""
    groups: dict[datetime, list[Candle]] = {}
    for c in sorted(minutes, key=lambda x: x.start):
        groups.setdefault(bucket_start(c.start, bucket_minutes), []).append(c)
    out: list[Candle] = []
    for start in sorted(groups):
        rows = groups[start]
        out.append(Candle(
            start=start,
            open=rows[0].open,
            high=max(r.high for r in rows),
            low=min(r.low for r in rows),
            close=rows[-1].close,
            volume=sum(r.volume for r in rows),
            complete=all(r.complete for r in rows),
        ))
    return out


def apply_vwap(candles: list[Candle]) -> list[Candle]:
    """Set each candle's cumulative VWAP (in place) and return the list."""
    pv = vol = 0.0
    for c in candles:
        pv += c.typical * c.volume
        vol += c.volume
        c.vwap = pv / vol if vol > 0 else c.typical
    return candles


# ── Entry / VWAP-SL signals ───────────────────────────────────────────────────

def entry_signal(prev: Candle, cur: Candle) -> str | None:
    """BUY / SELL (short) / None from the last two 15m candles (strict inequalities)."""
    if prev.close > prev.vwap and cur.close > cur.vwap:
        return BUY
    if prev.close < prev.vwap and cur.close < cur.vwap:
        return SELL
    return None


def is_entry_candle(start: datetime) -> bool:
    """True if a pair ending with the candle starting at `start` may open a trade."""
    return FIRST_ENTRY_CANDLE <= start.time() <= LAST_ENTRY_CANDLE


def vwap_stop_hit(side: str, prev: Candle, cur: Candle, entry_candle_start: datetime) -> bool:
    """2 consecutive candles AFTER the entry candle closed strictly on the wrong side of VWAP."""
    if prev.start <= entry_candle_start or cur.start <= entry_candle_start:
        return False
    if side == BUY:
        return prev.close < prev.vwap and cur.close < cur.vwap
    return prev.close > prev.vwap and cur.close > cur.vwap


# ── Trailing stop ─────────────────────────────────────────────────────────────

def favourable_pct(side: str, entry: float, peak: float) -> float:
    if entry <= 0:
        return 0.0
    move = (peak - entry) if side == BUY else (entry - peak)
    return move / entry * 100.0


def update_peak(side: str, peak: float | None, high: float, low: float) -> float:
    """Best price since entry: max High for BUY, min Low for SHORT."""
    if side == BUY:
        return high if peak is None else max(peak, high)
    return low if peak is None else min(peak, low)


def trail_level(side: str, entry: float, peak: float) -> tuple[float | None, int]:
    """(stop level, step 0-3) implied by the peak alone, before ratcheting."""
    fav = favourable_pct(side, entry, peak) + _EPS
    if fav >= TRAIL_STEP3_PCT:
        lvl = peak * (1 - TRAIL_STEP3_GAP) if side == BUY else peak * (1 + TRAIL_STEP3_GAP)
        return round(lvl, 4), 3
    if fav >= TRAIL_STEP2_PCT:
        lvl = entry * (1 + TRAIL_STEP2_LOCK) if side == BUY else entry * (1 - TRAIL_STEP2_LOCK)
        return round(lvl, 4), 2
    if fav >= TRAIL_STEP1_PCT:
        return round(entry, 4), 1
    return None, 0


def ratchet(side: str, current: float | None, candidate: float | None) -> float | None:
    """Keep the stop that is more favourable to the position (never loosen it)."""
    if candidate is None:
        return current
    if current is None:
        return candidate
    return max(current, candidate) if side == BUY else min(current, candidate)


def trail_stop_hit(side: str, close: float, stop: float | None) -> bool:
    if stop is None or close <= 0:
        return False
    return close <= stop + _EPS if side == BUY else close >= stop - _EPS


def pnl(side: str, entry: float, exit_price: float, qty: float) -> float:
    sign = 1.0 if side == BUY else -1.0
    return (float(exit_price) - float(entry)) * float(qty) * sign


# ── NSE cash-market tick size (NSE/CMTR/67133, from 15 Apr 2025) ───────────────

def equity_tick(price: float) -> float:
    """A tick that is valid for `price`, rounded UP to a coarser band near a boundary.

    NSE reviews each stock's tick monthly from its closing price, so the live price can sit in a
    different band. Every coarser tick is a multiple of the finer ones (0.01 | 0.05 | 0.10 | 0.50
    | 1 | 5), so pricing on the coarser grid of price × 1.25 is always accepted.
    """
    p = float(price or 0) * 1.25
    if p < 250:
        return 0.01
    if p <= 1_000:
        return 0.05
    if p <= 5_000:
        return 0.10
    if p <= 10_000:
        return 0.50
    if p <= 20_000:
        return 1.00
    return 5.00


class VwapIntradayStrategy(BaseStrategy):
    """Registry entry. The option-straddle hooks of BaseStrategy do not apply to this strategy:
    the engine for it is services/vwap_execution.py."""

    STRATEGY_CODE = STRATEGY_CODE
    LOT_SIZE = 1
    STOP_LOSS_PCT = 0.0

    def get_entry_legs(self, deployment: dict, atm_strike: int, expiry: str, lots: int) -> list[dict]:
        raise NotImplementedError("VWAP_INTRADAY is run by services/vwap_execution.py")

    def calculate_sl_price(self, entry_price: float) -> float:
        raise NotImplementedError("VWAP_INTRADAY uses a VWAP + trailing stop, not a fixed % stop")

    def get_square_off_order(self, position: dict) -> dict:
        side = "SELL" if position.get("side") == BUY else "BUY"
        return {
            "instrument_key": position["instrumentKey"],
            "quantity": position["quantity"],
            "transaction_type": side,
            "order_type": "MARKET",
            "product": "MIS",
            "tag": f"VW_SQ_{position['id'][:8].upper()}",
        }
