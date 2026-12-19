"""Nifty market data that does not need an Upstox access token.

Used by market_data_service whenever the Upstox market-data token is missing or rejected
(16 Dec 2026: the Analytics token returned 401 and the 12:00 Nifty straddle was not placed).

Sources, in order, for each piece:

* Contracts (expiry, strikes, Upstox keys, exchange tokens, lot) — Upstox's public NSE
  instrument file (no token). Cached for the day.
* Nifty spot — Kotak quote for the index (any connected Kotak account), else the latest
  1-minute candle from Upstox's public intraday candle API.
* Option LTPs — Kotak quotes by NSE exchange token (the same token Upstox's NSE_FO keys use),
  else the latest public 1-minute candle close.

The ATM data it returns has the same shape as market_data_service.get_atm_data(), including an
Upstox-style `chain`, so every broker (Upstox / Kotak / Jainam / paper) is handled unchanged.
"""
from __future__ import annotations

import asyncio
import gzip
import json
import logging
import threading
import urllib.parse
from datetime import date, datetime

import httpx
import pytz

from config import settings

log = logging.getLogger("tradzo.nifty_fallback")
IST = pytz.timezone("Asia/Kolkata")

UPSTOX_V3 = "https://api.upstox.com/v3"
NIFTY_INDEX_KEY = "NSE_INDEX|Nifty 50"
# Kotak names an index either by its name or by its index token; both are documented for the
# market-data websocket ("nse_cm|Nifty 50" for subscribeScrips, "nse_cm|26000" for
# subscribeIndices). The REST quotes API is not documented for indices, so both are tried and the
# one that answers is remembered.
KOTAK_NIFTY_INDEX_CANDIDATES = ("nse_cm|Nifty 50", "nse_cm|26000")
_kotak_index_symbol: dict = {"ok": None}
NIFTY_SPOT_SANITY = (5000.0, 100000.0)   # reject anything that is clearly not the Nifty level
STRIKE_STEP = 50
CHAIN_HALF_WIDTH = 10          # strikes either side of the ATM put into the fallback chain

_rows_cache: dict = {"day": None, "rows": None}
_rows_lock = threading.Lock()


def _today() -> date:
    return datetime.now(IST).date()


def _parse_expiry(v) -> date | None:
    if v in (None, ""):
        return None
    try:
        if isinstance(v, (int, float)) or str(v).isdigit():
            n = float(v)
            return datetime.fromtimestamp(n / 1000 if n > 1e11 else n, IST).date()
        return date.fromisoformat(str(v)[:10])
    except (ValueError, OSError):
        return None


# ── Contracts: Upstox public instrument file ─────────────────────────────────

def parse_nifty_options(data) -> list[dict]:
    """NIFTY index options from Upstox's NSE instrument file →
    [{"key", "token", "symbol", "expiry": date, "strike": float, "type": "CE"/"PE", "lot": int}]."""
    out = []
    for r in data if isinstance(data, list) else []:
        if str(r.get("segment") or "").upper() != "NSE_FO":
            continue
        itype = str(r.get("instrument_type") or "").upper()
        if itype not in ("CE", "PE"):
            continue
        und = str(r.get("underlying_symbol") or r.get("asset_symbol") or r.get("name") or "").upper()
        if und != "NIFTY":
            continue
        exp = _parse_expiry(r.get("expiry"))
        key = str(r.get("instrument_key") or "")
        if not exp or not key:
            continue
        tok = str(r.get("exchange_token") or key.split("|")[-1])
        out.append({"key": key, "token": tok, "symbol": str(r.get("trading_symbol") or ""),
                    "expiry": exp, "strike": float(r.get("strike_price") or 0), "type": itype,
                    "lot": int(float(r.get("lot_size") or 0) or 0)})
    return out


async def nifty_options(force: bool = False) -> list[dict]:
    today = _today()
    with _rows_lock:
        if not force and _rows_cache["day"] == today and _rows_cache["rows"]:
            return _rows_cache["rows"]
    url = getattr(settings, "upstox_nse_instruments_url",
                  "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz")
    async with httpx.AsyncClient(timeout=90, follow_redirects=True) as client:
        resp = await client.get(url)
    if resp.status_code != 200:
        raise RuntimeError(f"Upstox NSE instrument download failed: HTTP {resp.status_code}")
    raw = resp.content
    try:
        raw = gzip.decompress(raw)
    except OSError:
        pass
    rows = parse_nifty_options(json.loads(raw))
    if not rows:
        raise RuntimeError("Upstox NSE instrument file has no NIFTY options")
    log.info("Nifty fallback: %d NIFTY option contracts cached from the public instrument file.", len(rows))
    with _rows_lock:
        _rows_cache.update(day=today, rows=rows)
    return rows


def nearest_expiry_from(rows: list[dict], today: date) -> date | None:
    upcoming = sorted({r["expiry"] for r in rows if r["expiry"] >= today})
    return upcoming[0] if upcoming else None


async def nearest_expiry() -> date:
    exp = nearest_expiry_from(await nifty_options(), _today())
    if not exp:
        raise RuntimeError("No upcoming NIFTY expiry in Upstox's instrument file")
    return exp


# ── Prices ───────────────────────────────────────────────────────────────────

async def _kotak_handle() -> str | None:
    from services import mcx_market_data
    try:
        return mcx_market_data.cached_data_handle() or await mcx_market_data.kotak_data_handle()
    except Exception as exc:  # noqa: BLE001
        log.warning("Nifty fallback: no Kotak account for market data: %s", exc)
        return None


async def public_last_close(key: str, client: httpx.AsyncClient | None = None) -> float:
    """Latest 1-minute close for an Upstox instrument key from the public intraday candle API."""
    url = f"{UPSTOX_V3}/historical-candle/intraday/{urllib.parse.quote(key, safe='')}/minutes/1"
    own = client is None
    client = client or httpx.AsyncClient(timeout=httpx.Timeout(4.0, connect=2.0))
    try:
        resp = await client.get(url, headers={"accept": "application/json", "User-Agent": "Tradzo/1.0"})
        if resp.status_code != 200:
            return 0.0
        candles = ((resp.json() or {}).get("data") or {}).get("candles") or []
        return float(candles[0][4]) if candles else 0.0          # newest first
    except Exception as exc:  # noqa: BLE001
        log.debug("Public candle LTP failed for %s: %s", key, exc)
        return 0.0
    finally:
        if own:
            await client.aclose()


async def nifty_spot(public: bool = True) -> tuple[float, str]:
    """(spot, source). Raises RuntimeError if no source has a price.

    public=False stops after Kotak (no Upstox public-candle step)."""
    from services import kotak_service as ks
    handle = await _kotak_handle()
    if handle:
        known = _kotak_index_symbol["ok"]
        order = [known] + [c for c in KOTAK_NIFTY_INDEX_CANDIDATES if c != known] if known \
            else list(KOTAK_NIFTY_INDEX_CANDIDATES)
        for sym in order:
            try:
                data = await ks.quotes_ltp(handle, [sym])
                px = float(next(iter(data.values()), 0.0))
            except Exception as exc:  # noqa: BLE001
                log.warning("Nifty fallback: Kotak index quote %r failed: %s", sym, exc)
                continue
            if NIFTY_SPOT_SANITY[0] < px < NIFTY_SPOT_SANITY[1]:
                if _kotak_index_symbol["ok"] != sym:
                    log.info("Nifty fallback: Kotak index symbol %r works (%.2f).", sym, px)
                    _kotak_index_symbol["ok"] = sym
                return px, f"kotak ({sym})"
            log.warning("Nifty fallback: Kotak index quote %r gave no usable price (%s).", sym, px)
    if not public:
        raise RuntimeError("Nifty spot unavailable from Kotak")
    px = await public_last_close(NIFTY_INDEX_KEY)
    if px > 0:
        return px, "upstox-public-candle"
    raise RuntimeError("Nifty spot unavailable from Kotak and from Upstox public candles")


def _token_of(key: str, rows_by_key: dict[str, dict]) -> str:
    row = rows_by_key.get(key)
    return row["token"] if row else key.split("|")[-1]


async def ltps(upstox_keys: list[str], public: bool = True) -> dict[str, float]:
    """{upstox_key: ltp} for NSE_FO / MCX_FO / index keys — Kotak quotes first, public candles for the rest."""
    from services import kotak_service as ks
    keys = [k for k in dict.fromkeys(upstox_keys) if k]
    if not keys:
        return {}
    try:
        rows_by_key = {r["key"]: r for r in await nifty_options()}
    except Exception:  # noqa: BLE001
        rows_by_key = {}
    out: dict[str, float] = {}
    seg_map = {"NSE_FO": "nse_fo", "MCX_FO": "mcx_fo", "BSE_FO": "bse_fo"}
    fo = [k for k in keys if k.split("|")[0].upper() in seg_map]
    eq = [k for k in keys if k.split("|")[0].upper() == "NSE_EQ"]
    handle = await _kotak_handle() if (fo or eq) else None
    if handle:
        by_neo = {f"{seg_map[k.split('|')[0].upper()]}|{_token_of(k, rows_by_key)}": k for k in fo}
        if eq:
            # NSE cash: Kotak quotes by exchange token (not ISIN) — from the VWAP instrument list.
            try:
                from services import vwap_market_data as _vmd
                tok_by_key = {v["upstoxKey"]: v["token"] for v in (await _vmd.instruments()).values()
                              if v.get("token") and v.get("upstoxKey")}
                by_neo.update({f"nse_cm|{tok_by_key[k]}": k for k in eq if k in tok_by_key})
            except Exception as exc:  # noqa: BLE001
                log.warning("Fallback: NSE cash tokens unavailable for Kotak quotes: %s", exc)
        neos = list(by_neo)
        for i in range(0, len(neos), 50):
            try:
                data = await ks.quotes_ltp(handle, neos[i:i + 50])
            except Exception as exc:  # noqa: BLE001
                log.warning("Nifty fallback: Kotak quotes failed: %s", exc)
                break
            for neo, px in data.items():
                k = by_neo.get(neo) or by_neo.get(neo.lower())
                if k and px > 0:
                    out[k] = float(px)
    missing = [k for k in keys if k not in out]
    if missing and public:
        async with httpx.AsyncClient(timeout=httpx.Timeout(4.0, connect=2.0)) as client:
            vals = await asyncio.gather(*[public_last_close(k, client) for k in missing[:20]])
        for k, px in zip(missing, vals):
            if px > 0:
                out[k] = px
    return out


# ── ATM snapshot ─────────────────────────────────────────────────────────────

def build_chain(rows: list[dict], expiry: date, atm: int, prices: dict[str, float]) -> list[dict]:
    """Upstox-shaped chain rows for strikes within CHAIN_HALF_WIDTH steps of `atm`."""
    lo, hi = atm - CHAIN_HALF_WIDTH * STRIKE_STEP, atm + CHAIN_HALF_WIDTH * STRIKE_STEP
    by_strike: dict[int, dict] = {}
    for r in rows:
        if r["expiry"] != expiry or not (lo <= r["strike"] <= hi):
            continue
        side = "call_options" if r["type"] == "CE" else "put_options"
        by_strike.setdefault(int(r["strike"]), {"strike_price": float(r["strike"])})[side] = {
            "instrument_key": r["key"], "market_data": {"ltp": float(prices.get(r["key"]) or 0.0)}}
    return [v for _, v in sorted(by_strike.items()) if "call_options" in v and "put_options" in v]


async def atm_data(expiry: date | None = None, public: bool = True) -> dict:
    """Same shape as market_data_service.get_atm_data(), built without an Upstox token."""
    from services.market_data_service import atm_from_chain, get_atm_strike
    rows = await nifty_options()
    expiry = expiry or nearest_expiry_from(rows, _today())
    if not expiry:
        raise RuntimeError("No upcoming NIFTY expiry in Upstox's instrument file")
    spot, spot_src = await nifty_spot(public=public)
    atm = get_atm_strike(spot)
    skeleton = build_chain(rows, expiry, atm, {})
    keys = [row[s]["instrument_key"] for row in skeleton for s in ("call_options", "put_options")]
    near = [row[s]["instrument_key"] for row in skeleton if abs(row["strike_price"] - atm) <= 2 * STRIKE_STEP
            for s in ("call_options", "put_options")]
    prices = await ltps(near + [k for k in keys if k not in near], public=public)
    chain = build_chain(rows, expiry, atm, prices)
    result = atm_from_chain(chain, spot, expiry)
    if result["ce_ltp"] <= 0 or result["pe_ltp"] <= 0:
        raise RuntimeError(f"No live price for Nifty {atm} CE/PE (expiry {expiry}) from Kotak or Upstox candles")
    result["chain"] = chain
    result["source"] = f"fallback (spot: {spot_src})"
    log.warning("Nifty market data from FALLBACK — spot %.2f (%s), ATM %d, expiry %s, CE %.2f, PE %.2f",
                spot, spot_src, atm, expiry, result["ce_ltp"], result["pe_ltp"])
    return result
