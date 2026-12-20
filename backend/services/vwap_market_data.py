"""Market data for the VWAP Intraday strategy (Upstox, admin market-data token).

Signals are the same for every user, so data is fetched ONCE per checkpoint for all the stocks,
whatever broker each user trades on.

Per checkpoint (the 59th second of a minute):
  1. Upstox Intraday Candle V3, 1-minute candles for today (one call per stock, concurrently).
  2. Upstox OHLC Quotes V3 (interval I1) for all stocks in one call: LTP, the minute that is
     still forming (live_ohlc) and the previous minute (prev_ohlc, in case the candle API lags).
  3. Merge, set the forming minute's close to the LTP, roll up into session-aligned 15-minute
     candles and compute the cumulative VWAP (strategies/vwap_intraday.py).

The 1-minute candles are rolled up locally rather than asking Upstox for 15-minute candles:
that way the forming 15-minute candle is included (with the LTP as its close) and there is no
dependency on how quickly Upstox publishes the 15-minute series.

Monthly quantity: the 09:15 candle open on the month's first trading day, from Historical
Candle V3 (or today's intraday candles when today IS the first trading day). Cached in memory and
in Firestore (`strategyState/vwap-intraday-YYYY-MM`, readable by the UI to show quantities).

NSE tokens (Kotak/Jainam need them; Upstox trades by ISIN key) come from Upstox's NSE instrument
file, cached for the day and persisted to `strategyState/vwap-intraday-instruments`.
"""
from __future__ import annotations

import asyncio
import gzip
import json
import logging
import threading
import urllib.parse
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import httpx
import pytz

from config import settings
from strategies import vwap_intraday as vw

log = logging.getLogger("tradzo.vwap.data")
IST = pytz.timezone("Asia/Kolkata")

UPSTOX_V3 = "https://api.upstox.com/v3"
STATE_COLLECTION = "strategyState"
INSTRUMENTS_DOC = "vwap-intraday-instruments"


def upstox_key(symbol: str) -> str:
    return f"NSE_EQ|{vw.ISIN_BY_SYMBOL[symbol]}"


def symbol_for_key(key: str) -> str | None:
    for sym, isin in vw.STOCKS:
        if key == f"NSE_EQ|{isin}":
            return sym
    return None


def _token() -> str:
    """The Upstox market-data token, or "" — candles don't need one (see _get_json)."""
    from services import market_data_service
    try:
        return market_data_service._get_market_data_token() or ""
    except Exception:  # noqa: BLE001
        return ""


def _headers(token: str) -> dict:
    h = {"accept": "application/json", "User-Agent": "Tradzo/1.0"}
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def _enc(key: str) -> str:
    return urllib.parse.quote(key, safe="")


def _parse_ts(value) -> datetime | None:
    """ISO string ('2026-12-09T09:15:00+05:30') or epoch ms → aware IST datetime (minute start)."""
    try:
        if isinstance(value, (int, float)) or (isinstance(value, str) and value.isdigit()):
            dt = datetime.fromtimestamp(int(value) / 1000.0, IST)
        else:
            dt = datetime.fromisoformat(str(value))
            dt = IST.localize(dt) if dt.tzinfo is None else dt.astimezone(IST)
        return dt.replace(second=0, microsecond=0)
    except (TypeError, ValueError, OverflowError):
        return None


class MarketClosed(RuntimeError):
    """Every stock answered with no candles at all today — a trading holiday."""


# ── Snapshot building (pure) ──────────────────────────────────────────────────

@dataclass
class StockSnapshot:
    symbol: str
    key: str
    as_of: datetime
    ltp: float
    minutes: list[vw.Candle] = field(default_factory=list)     # 1-minute, ascending
    candles15: list[vw.Candle] = field(default_factory=list)   # 15-minute with VWAP, ascending
    missing_minutes: int = 0

    def candle15_at(self, start: datetime) -> vw.Candle | None:
        for c in self.candles15:
            if c.start == start:
                return c
        return None

    def last_two_15m(self) -> tuple[vw.Candle, vw.Candle] | None:
        """(previous, current) 15m candles ending at the checkpoint's bucket, if both exist and
        are consecutive."""
        cur_start = vw.bucket_start(self.as_of)
        cur = self.candle15_at(cur_start)
        prev = self.candle15_at(cur_start - timedelta(minutes=vw.CANDLE_MINUTES))
        if not cur or not prev:
            return None
        return prev, cur

    def current_minute(self) -> vw.Candle | None:
        m = self.as_of.replace(second=0, microsecond=0)
        for c in reversed(self.minutes):
            if c.start == m:
                return c
        return None


def _row_candle(row, complete: bool = True) -> vw.Candle | None:
    """Upstox candle array [ts, o, h, l, c, v, oi] → Candle."""
    try:
        start = _parse_ts(row[0])
        if start is None:
            return None
        return vw.Candle(start=start, open=float(row[1]), high=float(row[2]), low=float(row[3]),
                         close=float(row[4]), volume=float(row[5] or 0), complete=complete)
    except (TypeError, ValueError, IndexError):
        return None


def _ohlc_candle(block: dict | None, complete: bool) -> vw.Candle | None:
    if not isinstance(block, dict):
        return None
    start = _parse_ts(block.get("ts"))
    try:
        o, h, l, c = (float(block.get(k) or 0) for k in ("open", "high", "low", "close"))
    except (TypeError, ValueError):
        return None
    if start is None or min(o, h, l, c) <= 0:
        return None
    return vw.Candle(start=start, open=o, high=h, low=l, close=c,
                     volume=float(block.get("volume") or 0), complete=complete)


def build_snapshot(symbol: str, intraday_rows: list, quote: dict | None, now: datetime) -> StockSnapshot:
    """Merge intraday candles + OHLC quote into a snapshot as of `now` (pure)."""
    now = now.astimezone(IST)
    cur_minute = now.replace(second=0, microsecond=0)
    session_open = now.replace(hour=vw.SESSION_START.hour, minute=vw.SESSION_START.minute,
                               second=0, microsecond=0)
    session_close = now.replace(hour=15, minute=30, second=0, microsecond=0)

    by_minute: dict[datetime, vw.Candle] = {}
    for row in intraday_rows or []:
        c = _row_candle(row)
        if c and session_open <= c.start <= cur_minute and c.start < session_close:
            by_minute[c.start] = c

    ltp = 0.0
    if quote:
        try:
            ltp = float(quote.get("last_price") or 0)
        except (TypeError, ValueError):
            ltp = 0.0
        prev = _ohlc_candle(quote.get("prev_ohlc"), complete=True)
        if prev and session_open <= prev.start < cur_minute and prev.start not in by_minute:
            by_minute[prev.start] = prev                      # the candle API lagged a minute
        live = _ohlc_candle(quote.get("live_ohlc"), complete=False)
        if live and live.start == cur_minute:
            by_minute[cur_minute] = live                      # the minute still forming
        elif live and session_open <= live.start < cur_minute and live.start not in by_minute:
            by_minute[live.start] = live                      # quote one minute behind

    for start, c in by_minute.items():
        c.complete = start < cur_minute
    forming = by_minute.get(cur_minute)
    if ltp > 0:
        if forming is None and by_minute:
            # No trade printed in this minute yet (or no live_ohlc): carry the LTP as a flat candle.
            forming = vw.Candle(start=cur_minute, open=ltp, high=ltp, low=ltp, close=ltp, volume=0.0,
                                complete=False)
            by_minute[cur_minute] = forming
        if forming is not None:
            forming.close = ltp
            forming.high = max(forming.high, ltp)
            forming.low = min(forming.low, ltp)
    elif forming is None and by_minute:
        ltp = by_minute[max(by_minute)].close

    minutes = [by_minute[k] for k in sorted(by_minute)]
    if minutes:
        ltp = ltp or minutes[-1].close
    expected = int((cur_minute - session_open).total_seconds() // 60) + 1 if cur_minute >= session_open else 0
    missing = max(0, min(expected, 375) - len(minutes))

    candles15 = vw.apply_vwap(vw.aggregate(minutes))
    return StockSnapshot(symbol=symbol, key=upstox_key(symbol), as_of=now, ltp=ltp, minutes=minutes,
                         candles15=candles15, missing_minutes=missing)


# ── Upstox calls ──────────────────────────────────────────────────────────────

async def _get_json(client: httpx.AsyncClient, url: str, token: str, params: dict | None = None) -> dict:
    """GET an Upstox V3 URL. Candle URLs (historical / intraday) work without a token, so a missing
    or rejected token is retried anonymously there (16 Dec 2026: Analytics token rejected)."""
    candles = "/historical-candle/" in url
    resp = await client.get(url, headers=_headers(token), params=params)
    if candles and token and resp.status_code in (401, 403):
        resp = await client.get(url, headers=_headers(""), params=params)
    body = resp.json() if resp.content else {}
    if resp.status_code != 200:
        raise RuntimeError(f"Upstox {url.split('/v3/')[-1][:60]} → HTTP {resp.status_code}: {str(body)[:200]}")
    return body if isinstance(body, dict) else {}


async def fetch_intraday_minutes(client: httpx.AsyncClient, token: str, key: str) -> list:
    body = await _get_json(client, f"{UPSTOX_V3}/historical-candle/intraday/{_enc(key)}/minutes/1", token)
    return ((body.get("data") or {}).get("candles")) or []


async def fetch_ohlc_quotes(client: httpx.AsyncClient, token: str, keys: list[str]) -> dict[str, dict]:
    """{instrument_key: quote} from OHLC Quotes V3 (interval I1)."""
    body = await _get_json(client, f"{UPSTOX_V3}/market-quote/ohlc", token,
                           params={"instrument_key": ",".join(keys), "interval": "I1"})
    out: dict[str, dict] = {}
    for name, row in (body.get("data") or {}).items():
        if not isinstance(row, dict):
            continue
        key = str(row.get("instrument_token") or "")
        if key in keys:
            out[key] = row
        else:  # fall back to matching the "NSE_EQ:SYMBOL" response key
            sym = str(name).split(":", 1)[-1].upper()
            if sym in vw.ISIN_BY_SYMBOL:
                out[upstox_key(sym)] = row
    return out


async def snapshots(symbols: tuple[str, ...] = vw.SYMBOLS, now: datetime | None = None,
                    late: bool = False) -> dict[str, StockSnapshot]:
    """Fresh snapshot of every stock. Raises if NO stock could be read; a single stock failing is
    logged and left out (its rules are simply not evaluated this checkpoint)."""
    token = _token()
    keys = [upstox_key(s) for s in symbols]
    async with httpx.AsyncClient(timeout=httpx.Timeout(4.0, connect=2.0)) as client:
        results = await asyncio.gather(
            _kotak_quotes(symbols),                      # live prices: Kotak first
            *[fetch_intraday_minutes(client, token, k) for k in keys],
            return_exceptions=True,
        )
        quotes = results[0] if isinstance(results[0], dict) else {}
        missing_keys = [k for k in keys if k not in quotes]
        if missing_keys and token:                       # then a logged-in Upstox account
            try:
                quotes = {**(await fetch_ohlc_quotes(client, token, missing_keys)), **quotes}
            except Exception as exc:  # noqa: BLE001
                log.warning("VWAP: Kotak quotes incomplete and Upstox OHLC quotes failed: %s", exc)
    as_of = (now or datetime.now(IST)).astimezone(IST)
    out: dict[str, StockSnapshot] = {}
    errors = []
    if all(isinstance(r, list) and not r for r in results[1:]) and not quotes:
        raise MarketClosed("no candles for any stock today")
    cur = as_of.replace(second=0, microsecond=0)
    for sym, key, rows in zip(symbols, keys, results[1:]):
        if isinstance(rows, BaseException):
            errors.append(f"{sym}: {rows}")
            continue
        quote = quotes.get(key)
        if late and quote:
            # Running after `now`: the live price belongs to a later minute — use the closed
            # minute's own candle if published, else the quote's previous-minute candle.
            has = any((c := _row_candle(r)) and c.start == cur for r in rows)
            quote = None if has else {"prev_ohlc": quote.get("prev_ohlc")}
        snap = build_snapshot(sym, rows, quote, as_of)
        if not snap.minutes:
            errors.append(f"{sym}: no candles yet")
            continue
        if snap.missing_minutes > 2:
            log.warning("VWAP: %s is missing %d one-minute candles since 09:15.", sym, snap.missing_minutes)
        out[sym] = snap
    if errors:
        log.warning("VWAP data problems: %s", "; ".join(errors))
    if not out:
        raise RuntimeError("VWAP market data unavailable: " + "; ".join(errors or ["no data"]))
    return out


async def _kotak_quotes(symbols: tuple[str, ...]) -> dict[str, dict]:
    """{upstox_key: {"last_price": ltp}} from Kotak (any connected account); {} if unavailable."""
    from services import kotak_service as ks, mcx_market_data
    try:
        handle = mcx_market_data.cached_data_handle() or await mcx_market_data.kotak_data_handle()
        if not handle:
            return {}
        instr = await instruments()
        by_neo = {f"nse_cm|{instr[s]['token']}": s for s in symbols if instr.get(s, {}).get("token")}
        data = await ks.quotes_ltp(handle, list(by_neo))
        return {upstox_key(by_neo[n]): {"last_price": px} for n, px in data.items() if n in by_neo and px > 0}
    except Exception as exc:  # noqa: BLE001
        log.warning("VWAP: Kotak quotes failed: %s", exc)
        return {}


# ── Monthly quantity basis: first trading day's 09:15 open ─────────────────────

_month_cache: dict[str, dict] = {}
_month_lock = threading.Lock()


def _month_doc_id(month: str) -> str:
    return f"vwap-intraday-{month}"


def _load_month_doc(month: str) -> dict:
    try:
        from services import firebase_service
        snap = firebase_service.get_db().collection(STATE_COLLECTION).document(_month_doc_id(month)).get()
        return (snap.to_dict() or {}) if snap.exists else {}
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not read VWAP month basis %s: %s", month, exc)
        return {}


def _save_month_doc(month: str, stocks: dict) -> None:
    try:
        from services import firebase_service
        firebase_service.get_db().collection(STATE_COLLECTION).document(_month_doc_id(month)).set({
            "strategyCode": vw.STRATEGY_CODE,
            "month": month,
            "buyingPowerPerStock": vw.BUYING_POWER_PER_STOCK,
            "stocks": stocks,
            "updatedAt": datetime.now(IST),
        }, merge=True)
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not save VWAP month basis %s: %s", month, exc)


async def _first_day_open(client: httpx.AsyncClient, token: str, symbol: str, today: date) -> dict | None:
    """{"firstDay", "open"} for this month, or None if it can't be determined yet."""
    key = upstox_key(symbol)
    month_start = today.replace(day=1)
    yesterday = today - timedelta(days=1)
    first_day: date | None = None
    day_open = 0.0
    if yesterday >= month_start:
        body = await _get_json(client, f"{UPSTOX_V3}/historical-candle/{_enc(key)}/days/1/"
                                       f"{yesterday.isoformat()}/{month_start.isoformat()}", token)
        rows = [r for r in ((body.get("data") or {}).get("candles") or []) if _parse_ts(r[0])]
        if rows:
            first = min(rows, key=lambda r: _parse_ts(r[0]))
            first_day = _parse_ts(first[0]).date()
            day_open = float(first[1] or 0)
    if first_day is None:
        # Nothing traded earlier this month → today is the first trading day.
        rows = await fetch_intraday_minutes(client, token, key)
        cands = sorted((c for c in (_row_candle(r) for r in rows) if c and c.start.date() == today),
                       key=lambda c: c.start)
        first = next((c for c in cands if c.start.time() == vw.SESSION_START), None)
        if first is None:
            return None
        return {"firstDay": today.isoformat(), "open": first.open, "source": "intraday-09:15"}

    body = await _get_json(client, f"{UPSTOX_V3}/historical-candle/{_enc(key)}/minutes/15/"
                                   f"{first_day.isoformat()}/{first_day.isoformat()}", token)
    cands = [c for c in (_row_candle(r) for r in ((body.get("data") or {}).get("candles") or [])) if c]
    nine15 = next((c for c in cands if c.start.date() == first_day and c.start.time() == vw.SESSION_START), None)
    if nine15:
        return {"firstDay": first_day.isoformat(), "open": nine15.open, "source": "historical-15m-09:15"}
    if day_open > 0:
        return {"firstDay": first_day.isoformat(), "open": day_open, "source": "historical-day-open"}
    return None


async def month_basis(today: date | None = None, force: bool = False) -> dict[str, dict]:
    """{symbol: {"firstDay", "open", "qty1x"}} for the current month (only stocks it could size)."""
    today = today or datetime.now(IST).date()
    month = today.strftime("%Y-%m")
    with _month_lock:
        cached = _month_cache.get(month)
    if cached and not force and all(s in cached for s in vw.SYMBOLS):
        return cached
    stocks = {} if force else dict((_load_month_doc(month).get("stocks") or {}))
    stocks = {s: v for s, v in stocks.items() if isinstance(v, dict) and float(v.get("open") or 0) > 0}
    missing = [s for s in vw.SYMBOLS if s not in stocks]
    if missing:
        token = _token()
        async with httpx.AsyncClient(timeout=15) as client:
            results = await asyncio.gather(*[_first_day_open(client, token, s, today) for s in missing],
                                           return_exceptions=True)
        changed = False
        for sym, res in zip(missing, results):
            if isinstance(res, BaseException) or not res:
                log.warning("VWAP: %s month open not available yet: %s", sym, res)
                continue
            res["qty1x"] = vw.monthly_quantity(res["open"], 1)
            stocks[sym] = res
            changed = True
        if changed:
            _save_month_doc(month, stocks)
    with _month_lock:
        _month_cache[month] = stocks
    return stocks


# ── Previous close: the minimum amount a user can put on a stock ──────────────

_prev_cache: dict = {"day": None, "stocks": {}}
_prev_lock = threading.Lock()


async def _prev_close(client: httpx.AsyncClient, token: str, symbol: str, today: date) -> dict | None:
    """{"prevDay", "prevClose"}: the last completed trading day's close before `today`, from Historical
    Candle V3 daily candles (they work without a token)."""
    key = upstox_key(symbol)
    to_d, from_d = today - timedelta(days=1), today - timedelta(days=15)
    body = await _get_json(client, f"{UPSTOX_V3}/historical-candle/{_enc(key)}/days/1/"
                                   f"{to_d.isoformat()}/{from_d.isoformat()}", token)
    rows = [r for r in ((body.get("data") or {}).get("candles") or []) if _parse_ts(r[0]) and len(r) > 4]
    rows = [r for r in rows if _parse_ts(r[0]).date() < today and float(r[4] or 0) > 0]
    if not rows:
        return None
    last = max(rows, key=lambda r: _parse_ts(r[0]))
    return {"prevDay": _parse_ts(last[0]).date().isoformat(), "prevClose": float(last[4])}


async def min_amounts(today: date | None = None) -> dict[str, dict]:
    """{symbol: {"prevDay", "prevClose", "minAmount"}}: the least cash a deployment can put on each
    stock (previous close ÷ 5, i.e. one share at 5x MIS). Cached for the day; stocks Upstox can't
    answer for are left out (the UI then doesn't enforce a minimum for them)."""
    today = today or datetime.now(IST).date()
    with _prev_lock:
        if _prev_cache["day"] == today and all(s in _prev_cache["stocks"] for s in vw.SYMBOLS):
            return dict(_prev_cache["stocks"])
        have = dict(_prev_cache["stocks"]) if _prev_cache["day"] == today else {}
    missing = [s for s in vw.SYMBOLS if s not in have]
    try:
        token = _token()
    except Exception:  # noqa: BLE001 — candle URLs answer without a token
        token = ""
    async with httpx.AsyncClient(timeout=15) as client:
        results = await asyncio.gather(*[_prev_close(client, token, s, today) for s in missing], return_exceptions=True)
    for sym, res in zip(missing, results):
        if isinstance(res, BaseException) or not res:
            log.warning("VWAP: %s previous close not available: %s", sym, res)
            continue
        res["minAmount"] = vw.min_stock_amount(res["prevClose"])
        have[sym] = res
    with _prev_lock:
        _prev_cache.update(day=today, stocks=dict(have))
    return have


def cached_min_amounts(today: date | None = None) -> dict[str, dict]:
    """Today's minimum amounts if already fetched, else {} (never calls Upstox)."""
    today = today or datetime.now(IST).date()
    with _prev_lock:
        return dict(_prev_cache["stocks"]) if _prev_cache["day"] == today else {}


# ── NSE tokens (Kotak / Jainam) ───────────────────────────────────────────────

_instr_cache: dict = {"day": None, "rows": None}
_instr_lock = threading.Lock()


def parse_instrument_rows(data) -> dict[str, dict]:
    """Pick our NSE_EQ rows out of Upstox's NSE instrument file (pure)."""
    want = {isin: sym for sym, isin in vw.STOCKS}
    out: dict[str, dict] = {}
    for r in data if isinstance(data, list) else []:
        if str(r.get("segment") or "").upper() != "NSE_EQ":
            continue
        sym = want.get(str(r.get("isin") or "").upper())
        if not sym:
            continue
        if str(r.get("trading_symbol") or "").upper() != sym:
            continue  # same ISIN, another series (BE/BL…) — only the EQ line is traded
        tok = str(r.get("exchange_token") or "").strip()
        if not tok.isdigit():
            continue
        out[sym] = {"symbol": sym, "token": tok, "upstoxKey": str(r.get("instrument_key") or upstox_key(sym)),
                    "lotSize": int(float(r.get("lot_size") or 1))}
    return out


async def instruments(force: bool = False) -> dict[str, dict]:
    """{symbol: {"token", "upstoxKey", "lotSize"}} — today's cache, else download, else Firestore."""
    today = datetime.now(IST).date()
    with _instr_lock:
        if not force and _instr_cache["day"] == today and _instr_cache["rows"]:
            return _instr_cache["rows"]
    rows: dict[str, dict] = {}
    try:
        url = getattr(settings, "upstox_nse_instruments_url",
                      "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz")
        async with httpx.AsyncClient(timeout=90, follow_redirects=True) as client:
            resp = await client.get(url)
        if resp.status_code != 200:
            raise RuntimeError(f"HTTP {resp.status_code}")
        raw = resp.content
        try:
            raw = gzip.decompress(raw)
        except OSError:
            pass
        rows = parse_instrument_rows(json.loads(raw))
        if rows:
            _persist_instruments(rows)
    except Exception as exc:  # noqa: BLE001
        log.warning("Upstox NSE instrument download failed: %s — using the saved tokens.", exc)
    if len(rows) < len(vw.SYMBOLS):
        saved = _load_instruments()
        rows = {**saved, **rows}
    if rows:
        with _instr_lock:
            _instr_cache.update(day=today, rows=rows)
    return rows


def _persist_instruments(rows: dict) -> None:
    try:
        from services import firebase_service
        firebase_service.get_db().collection(STATE_COLLECTION).document(INSTRUMENTS_DOC).set(
            {"stocks": rows, "updatedAt": datetime.now(IST)}, merge=True)
    except Exception as exc:  # noqa: BLE001
        log.debug("Could not persist VWAP instruments: %s", exc)


def _load_instruments() -> dict:
    try:
        from services import firebase_service
        snap = firebase_service.get_db().collection(STATE_COLLECTION).document(INSTRUMENTS_DOC).get()
        return dict(((snap.to_dict() or {}).get("stocks") or {})) if snap.exists else {}
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not load saved VWAP instruments: %s", exc)
        return {}


def broker_instrument(symbol: str, broker: str, instr: dict[str, dict]) -> str:
    """The instrument key a broker trades this stock with.

    upstox → "NSE_EQ|<ISIN>"; kotak → "nse_cm|<token>|<SYMBOL>-EQ"; jainam → "<token>" (NSECM).
    Raises if the NSE token is needed but unknown.
    """
    if broker in ("upstox", "paper"):
        return upstox_key(symbol)
    info = instr.get(symbol) or {}
    tok = str(info.get("token") or "")
    if not tok.isdigit():
        raise RuntimeError(f"NSE token for {symbol} unknown (Upstox instrument file unavailable)")
    if broker == "kotak":
        from services import kotak_service
        return kotak_service.make_instrument_key("nse_cm", tok, f"{symbol}-EQ")
    if broker == "jainam":
        return tok
    raise RuntimeError(f"broker '{broker}' is not supported for VWAP Intraday")
