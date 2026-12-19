"""Market data for Crude 12.26 (CRUDEOILM futures, 12/26 EMA on 15-minute candles).

Candles come from Upstox's Historical / Intraday Candle V3 APIs, which Upstox serves WITHOUT an
access token, so the strategy no longer depends on a working Upstox login (15 Dec 2026: the
Analytics token was rejected and checks were skipped). A token, when one works, is only used as a
retry if Upstox ever starts refusing anonymous requests. The live price of the minute still
forming comes from Upstox's OHLC quote when a token works, otherwise from Kotak (any connected
Kotak account), otherwise from the last 1-minute candle. Kotak itself has no MCX candle history.

* Contract   — the Upstox MCX instrument file (already cached for the crude straddle): the
               CRUDEOILM futures expiring on/after today (rules: `pick_future_expiry`).
* History    — Historical Candle V3, 15-minute candles of that contract for the last ~10 calendar
               days (cached per contract per day; fetched at the 15:25 pre-check).
* Today      — Intraday Candle V3 1-minute candles + OHLC Quote V3 (I1) for the minute still
               forming, rolled up locally into 15-minute candles. The candle being checked is the
               one still forming at the 59th second: its close is the LTP at that second.

Broker instruments for the same contract: Upstox trades the Upstox key (quantity in lots); Kotak
needs its own `mcx_fo|token|symbol` key and lot data (from its futures chain); Jainam needs the
XTS exchangeInstrumentID (from its futureSymbol lookup).
"""
from __future__ import annotations

import asyncio
import logging
import threading
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import httpx
import pytz

from services import mcx_market_data as mcx
from services import vwap_market_data as vmd
from strategies import crude_ema_cross as ce

log = logging.getLogger("tradzo.crude_ema.data")
IST = pytz.timezone("Asia/Kolkata")

STATE_COLLECTION = "strategyState"
STATE_DOC = "crude-ema-12-26"
HISTORY_DAYS = 10


# ── Upstox candle requests (no token needed) ─────────────────────────────────

def _optional_token() -> str | None:
    from services import market_data_service
    try:
        return market_data_service._get_market_data_token()
    except Exception:  # noqa: BLE001
        return None


async def _candles_json(client: httpx.AsyncClient, url: str, tries: int = 2) -> dict:
    """GET an Upstox candle URL anonymously; on 401/403 retry once with a token if one exists.

    Timeouts are retried (`tries` attempts in all) — a single slow response skipped the 18:15
    check on 15 Dec 2026."""
    last: Exception | None = None
    for _ in range(max(1, tries)):
        try:
            resp = await client.get(url, headers={"accept": "application/json",
                                                  "User-Agent": "Tradzo/1.0"})
            if resp.status_code in (401, 403):
                tok = _optional_token()
                if tok:
                    resp = await client.get(url, headers=vmd._headers(tok))
            body = resp.json() if resp.content else {}
            if resp.status_code != 200:
                raise RuntimeError(f"Upstox {url.split('/v3/')[-1][:60]} → HTTP {resp.status_code}: "
                                   f"{str(body)[:200]}")
            return body if isinstance(body, dict) else {}
        except httpx.TimeoutException as exc:
            last = RuntimeError(f"Upstox candles timed out ({type(exc).__name__})")
    raise last or RuntimeError("Upstox candles unavailable")


async def fetch_intraday_minutes(client: httpx.AsyncClient, key: str, tries: int = 2) -> list:
    body = await _candles_json(client, f"{vmd.UPSTOX_V3}/historical-candle/intraday/{vmd._enc(key)}/minutes/1",
                               tries)
    return ((body.get("data") or {}).get("candles")) or []


async def kotak_ltp(con: dict) -> float:
    """CRUDEOILM futures LTP from Kotak with any connected Kotak account (0.0 if unavailable)."""
    from services import kotak_service as ks
    try:
        handle = mcx.cached_data_handle() or await mcx.kotak_data_handle()
        if not handle:
            return 0.0
        acc = ks.KotakSession.from_handle(handle).account_id
        fut = await kotak_future(handle, acc, con["expiry"])
        return float(await ks.get_ltp(handle, fut["key"]) or 0.0)
    except Exception as exc:  # noqa: BLE001
        log.warning("Crude 12.26: Kotak futures LTP failed: %s", exc)
        return 0.0


class MarketClosed(RuntimeError):
    """No candles at all for today — an MCX holiday (or the evening session is closed)."""


# ── Contract ──────────────────────────────────────────────────────────────────

async def contract(today: date | None = None) -> dict:
    """The CRUDEOILM futures contract to trade today, from the Upstox MCX instrument file."""
    today = today or datetime.now(IST).date()
    rows = await mcx.upstox_instruments()
    _opts, futs = mcx._upstox_index(rows)
    expiry = ce.pick_future_expiry(list(futs), today)
    row = futs[expiry]
    return {
        "expiry": expiry.isoformat(),
        "key": str(row["instrument_key"]),
        "symbol": str(row.get("trading_symbol") or f"{ce.UNDERLYING} FUT {expiry:%d %b %y}".upper()),
        "exchangeToken": str(row.get("exchange_token") or ""),
        "lotSize": int(float(row.get("lot_size") or 0) or 0),
    }


# ── Pure candle building ──────────────────────────────────────────────────────

def row_candle(row, complete: bool = True) -> ce.Candle | None:
    """Upstox candle array [ts, o, h, l, c, v, oi] → Candle."""
    try:
        start = vmd._parse_ts(row[0])
        if start is None:
            return None
        return ce.Candle(start=start, open=float(row[1]), high=float(row[2]), low=float(row[3]),
                         close=float(row[4]), volume=float(row[5] or 0), complete=complete)
    except (TypeError, ValueError, IndexError):
        return None


def _quote_candle(block: dict | None, complete: bool) -> ce.Candle | None:
    if not isinstance(block, dict):
        return None
    start = vmd._parse_ts(block.get("ts"))
    try:
        o, h, l, c = (float(block.get(k) or 0) for k in ("open", "high", "low", "close"))
    except (TypeError, ValueError):
        return None
    if start is None or min(o, h, l, c) <= 0:
        return None
    return ce.Candle(start=start, open=o, high=h, low=l, close=c, volume=float(block.get("volume") or 0),
                     complete=complete)


def parse_history(rows: list, before: date) -> list[ce.Candle]:
    """Historical 15-minute rows → ascending complete candles dated before `before`."""
    out = {}
    for r in rows or []:
        c = row_candle(r)
        if c and c.start.date() < before:
            out[c.start] = c
    return [out[k] for k in sorted(out)]


def build_today(intraday_rows: list, quote: dict | None, now: datetime) -> tuple[list[ce.Candle], float, int]:
    """Today's 1-minute candles (ascending) as of `now`, the LTP, and how many minutes are missing.

    The minute still forming comes from the quote (live_ohlc) with its close set to the LTP; a
    minute the candle API has not published yet is taken from the quote's prev_ohlc."""
    now = now.astimezone(IST)
    cur_minute = now.replace(second=0, microsecond=0)
    session_open = now.replace(hour=ce.SESSION_START.hour, minute=ce.SESSION_START.minute, second=0,
                               microsecond=0)
    by_minute: dict[datetime, ce.Candle] = {}
    for row in intraday_rows or []:
        c = row_candle(row)
        if c and session_open <= c.start <= cur_minute:
            by_minute[c.start] = c

    ltp = 0.0
    if quote:
        try:
            ltp = float(quote.get("last_price") or 0)
        except (TypeError, ValueError):
            ltp = 0.0
        prev = _quote_candle(quote.get("prev_ohlc"), complete=True)
        if prev and session_open <= prev.start < cur_minute and prev.start not in by_minute:
            by_minute[prev.start] = prev
        live = _quote_candle(quote.get("live_ohlc"), complete=False)
        if live and live.start == cur_minute:
            by_minute[cur_minute] = live
        elif live and session_open <= live.start < cur_minute and live.start not in by_minute:
            by_minute[live.start] = live

    for start, c in by_minute.items():
        c.complete = start < cur_minute
    forming = by_minute.get(cur_minute)
    if ltp > 0:
        if forming is None and by_minute:
            forming = ce.Candle(start=cur_minute, open=ltp, high=ltp, low=ltp, close=ltp, volume=0.0,
                                complete=False)
            by_minute[cur_minute] = forming
        if forming is not None:
            forming.close = ltp
            forming.high = max(forming.high, ltp)
            forming.low = min(forming.low, ltp)
    minutes = [by_minute[k] for k in sorted(by_minute)]
    if minutes and ltp <= 0:
        ltp = minutes[-1].close
    expected = int((cur_minute - session_open).total_seconds() // 60) + 1 if cur_minute >= session_open else 0
    missing = max(0, expected - len(minutes))
    return minutes, ltp, missing


@dataclass
class Snapshot:
    contract: dict
    as_of: datetime
    ltp: float
    candles: list[ce.Candle] = field(default_factory=list)    # history + today, 15-minute, ascending
    minutes: list[ce.Candle] = field(default_factory=list)    # today's 1-minute, ascending
    missing_minutes: int = 0

    def state(self) -> dict:
        """EMAs and signal on the candle that is closing now. The signal is None if that candle
        is not in the data (no price this candle) — an old cross is never acted on twice."""
        st = ce.ema_state(self.candles)
        if not self.candles or self.candles[-1].start != ce.bucket_start(self.as_of):
            st["signal"] = None
            st["stale"] = True
        return st

    def minutes_after(self, start: datetime) -> list[ce.Candle]:
        return [m for m in self.minutes if m.start > start]


def build_snapshot(con: dict, history: list[ce.Candle], intraday_rows: list, quote: dict | None,
                   now: datetime) -> Snapshot:
    minutes, ltp, missing = build_today(intraday_rows, quote, now)
    today = now.astimezone(IST).date()
    candles = [c for c in history if c.start.date() < today] + ce.aggregate(minutes)
    return Snapshot(contract=con, as_of=now.astimezone(IST), ltp=ltp, candles=candles, minutes=minutes,
                    missing_minutes=missing)


# ── Upstox calls ──────────────────────────────────────────────────────────────

_history_cache: dict[tuple[str, str], list[ce.Candle]] = {}
_history_lock = threading.Lock()


async def history(key: str, today: date | None = None, force: bool = False) -> list[ce.Candle]:
    """15-minute candles of `key` for the last HISTORY_DAYS calendar days before today (cached)."""
    today = today or datetime.now(IST).date()
    ck = (key, today.isoformat())
    with _history_lock:
        if not force and ck in _history_cache:
            return _history_cache[ck]
    to_d = today - timedelta(days=1)
    from_d = today - timedelta(days=HISTORY_DAYS)
    url = f"{vmd.UPSTOX_V3}/historical-candle/{vmd._enc(key)}/minutes/15/{to_d.isoformat()}/{from_d.isoformat()}"
    async with httpx.AsyncClient(timeout=20) as client:
        body = await _candles_json(client, url, tries=3)
    candles = parse_history(((body.get("data") or {}).get("candles")) or [], today)
    if len(candles) < ce.MIN_HISTORY_CANDLES:
        log.warning("Crude 12.26: only %d historical 15-minute candles for %s.", len(candles), key)
    with _history_lock:
        for old in [k for k in _history_cache if k[1] != today.isoformat()]:
            _history_cache.pop(old, None)
        _history_cache[ck] = candles
    return candles


async def fetch_quote(client: httpx.AsyncClient, token: str, key: str) -> dict | None:
    body = await vmd._get_json(client, f"{vmd.UPSTOX_V3}/market-quote/ohlc", token,
                               params={"instrument_key": key, "interval": "I1"})
    rows = [r for r in (body.get("data") or {}).values() if isinstance(r, dict)]
    for r in rows:
        if str(r.get("instrument_token") or "") == key:
            return r
    return rows[0] if len(rows) == 1 else None


async def snapshot(con: dict | None = None, now: datetime | None = None, late: bool = False) -> Snapshot:
    """Candles + EMAs as of `now`. Raises MarketClosed when today has no candles at all."""
    con = con or await contract()
    as_of = (now or datetime.now(IST)).astimezone(IST)
    hist = await history(con["key"], as_of.date())
    token = _optional_token()

    async with httpx.AsyncClient(timeout=httpx.Timeout(3.0, connect=1.5)) as client:
        rows, k_ltp = await asyncio.gather(
            fetch_intraday_minutes(client, con["key"]),
            kotak_ltp(con),                              # live price: Kotak first
            return_exceptions=True)
        if isinstance(k_ltp, BaseException):
            k_ltp = 0.0
        quote = None
        # A logged-in Upstox account's OHLC quote only when Kotak gave no price — or on a late run,
        # where its previous-minute candle fills a minute the candle API has not published yet.
        if token and (late or not k_ltp):
            try:
                quote = await fetch_quote(client, token, con["key"])
            except Exception as exc:  # noqa: BLE001
                log.warning("Crude 12.26: Upstox OHLC quote failed: %s", exc)
    if late and isinstance(rows, list):
        # Running after `now`: the live price belongs to a later minute. Use the closed minute's
        # own candle when Upstox has published it; else only the quote's previous-minute candle.
        cur = as_of.replace(second=0, microsecond=0)
        if any((c := row_candle(r)) and c.start == cur for r in rows):
            quote, k_ltp = None, 0.0
        elif quote:
            quote, k_ltp = {"prev_ohlc": quote.get("prev_ohlc")}, 0.0
    if k_ltp > 0:
        quote = {**(quote or {}), "last_price": k_ltp}   # the forming minute's price from Kotak
    if isinstance(rows, BaseException):
        if quote is None:
            raise RuntimeError(f"Upstox candles failed and no live price (Upstox quote / Kotak): "
                               f"{rows or type(rows).__name__}")
        log.warning("Crude 12.26: intraday candles failed (%s) — using the live price only.", rows)
        rows = []
    snap = build_snapshot(con, hist, rows, quote, as_of)
    if not snap.minutes:
        raise MarketClosed(f"no {con['symbol']} candles today")
    if snap.missing_minutes > 3:
        log.warning("Crude 12.26: %d one-minute candles missing since 09:00.", snap.missing_minutes)
    if len(snap.candles) < ce.MIN_HISTORY_CANDLES:
        raise RuntimeError(f"only {len(snap.candles)} 15-minute candles available — the EMAs are not "
                           f"reliable below {ce.MIN_HISTORY_CANDLES}")
    return snap


async def ltp(key: str) -> float:
    """LTP for stops/exits: Upstox feed → Kotak (current contract) → last public 1-minute close."""
    from services import market_data_service
    try:
        px = float(await market_data_service.get_option_ltp(key) or 0.0)
        if px > 0:
            return px
    except Exception as exc:  # noqa: BLE001
        log.warning("Crude 12.26 LTP failed for %s: %s", key, exc)
    try:
        con = await contract()
        if key == con["key"]:
            px = await kotak_ltp(con)
            if px > 0:
                return px
        if key.upper().startswith("MCX_FO|"):
            async with httpx.AsyncClient(timeout=httpx.Timeout(3.0, connect=1.5)) as client:
                rows = await fetch_intraday_minutes(client, key)
            return float(rows[0][4]) if rows else 0.0     # newest first
    except Exception as exc:  # noqa: BLE001
        log.warning("Crude 12.26 fallback LTP failed for %s: %s", key, exc)
    return 0.0


def save_state(snap: Snapshot, st: dict) -> None:
    """Latest EMAs for the UI/admin (strategyState/crude-ema-12-26). Best-effort."""
    try:
        from services import firebase_service
        firebase_service.get_db().collection(STATE_COLLECTION).document(STATE_DOC).set({
            "asOf": snap.as_of, "contract": snap.contract.get("symbol"), "expiry": snap.contract.get("expiry"),
            "ltp": snap.ltp, "candle": st.get("candle"), "close": st.get("close"),
            "ema12": round(st["fast"], 2) if st.get("fast") is not None else None,
            "ema26": round(st["slow"], 2) if st.get("slow") is not None else None,
            "signal": st.get("signal"), "trend": (None if st.get("fast") is None or st.get("slow") is None
                                                 else ("up" if st["fast"] > st["slow"] else "down")),
        }, merge=True)
    except Exception as exc:  # noqa: BLE001
        log.debug("Crude 12.26 state write failed: %s", exc)


# ── Broker instruments ────────────────────────────────────────────────────────

_kotak_cache: dict[tuple[str, str], dict] = {}
_jainam_cache: dict[str, dict] = {}


async def kotak_future(handle, account_id: str, expiry: str) -> dict:
    """{"key", "symbol", "lot_size", "multiplier"} of the CRUDEOILM future at Kotak (cached per day)."""
    from services import kotak_service as ks
    ck = (account_id or "", expiry)
    if ck in _kotak_cache:
        return _kotak_cache[ck]
    want = date.fromisoformat(expiry)
    chain = await ks.option_chain(handle, exchange=mcx.KOTAK_SEGMENT, underlying=ce.UNDERLYING,
                                  instrument_type="fut", expiry=expiry)
    lot, mult = ks.chain_lot_info(chain)
    for f in ks.chain_futures(chain):
        inst = f["inst"]
        if mcx._parse_date(f["expiry"]) != want:
            continue
        neo, sym = f["neo"], f["symbol"]
        seg, tok = neo.split("|", 1)
        lot = lot or int(ks._num(inst.get("lotSize") or inst.get("mktLot")) or 0)
        if not chain.get("common_data"):
            mult = ks._num(inst.get("multiplier")) or mult
        out = {"key": ks.make_instrument_key(seg, tok, sym), "symbol": sym, "lot_size": lot,
               "multiplier": mult or 1.0}
        _kotak_cache[ck] = out
        return out
    raise RuntimeError(f"{ce.UNDERLYING} future {expiry} not found in Kotak's futures chain")


async def jainam_future(md_token: str, expiry: str, con: dict) -> dict:
    """{"key": exchangeInstrumentID, "lot_size"} of the CRUDEOILM future at Jainam (cached per day)."""
    if expiry in _jainam_cache:
        return _jainam_cache[expiry]
    from services import jainam_service
    res = await jainam_service.get_future_instrument(md_token, symbol=ce.UNDERLYING, expiry_date_str=expiry,
                                                     exchange_segment="MCXFO", series="FUTCOM")
    lot = int(res.get("lotSize") or 0)
    out = {"key": str(res["exchangeInstrumentID"]), "lot_size": lot}
    if con.get("exchangeToken") and str(res["exchangeInstrumentID"]) != con["exchangeToken"]:
        log.warning("Jainam %s future id %s differs from the exchange token %s in Upstox's file.",
                    expiry, res["exchangeInstrumentID"], con["exchangeToken"])
    _jainam_cache[expiry] = out
    return out
