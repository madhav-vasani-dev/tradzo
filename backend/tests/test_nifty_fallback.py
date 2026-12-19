"""Nifty market data when Upstox fails (16 Dec 2026: Analytics token 401 → 12:00 straddle missed).

Every Nifty data call must fall back: Upstox (token) → Kotak (any connected account) → Upstox's
public instrument file / intraday candles (no token)."""
import asyncio
from datetime import date, datetime

import pytest
import pytz

from config import settings
from services import execution_service as ex, kotak_service as ks, market_data_service as md, nifty_fallback as nf
from tests.test_nifty_and_upstox_mcx import base, _dep  # noqa: F401 — shared order-engine fixture

IST = pytz.timezone("Asia/Kolkata")
EXP = date(2026, 12, 22)


def run(coro):
    return asyncio.run(coro)


def _file_rows():
    rows = [{"segment": "NSE_EQ", "instrument_type": "EQ", "instrument_key": "NSE_EQ|X", "name": "NIFTY"},
            {"segment": "NSE_FO", "instrument_type": "CE", "underlying_symbol": "BANKNIFTY",
             "instrument_key": "NSE_FO|9", "expiry": "2026-12-22", "strike_price": 25000}]
    for k in range(25500, 26501, 50):
        for t in ("CE", "PE"):
            tok = f"{k}{1 if t == 'CE' else 2}"
            rows.append({"segment": "NSE_FO", "instrument_type": t, "underlying_symbol": "NIFTY",
                         "instrument_key": f"NSE_FO|{tok}", "exchange_token": tok,
                         "trading_symbol": f"NIFTY {k} {t} 22 DEC 26", "expiry": "2026-12-22",
                         "strike_price": k, "lot_size": 65})
            rows.append({**rows[-1], "instrument_key": f"NSE_FO|N{tok}", "exchange_token": f"N{tok}",
                         "expiry": "2026-12-29"})
    return rows


@pytest.fixture
def fallback(monkeypatch):
    """Upstox token rejected; Kotak quotes and the public instrument file work."""
    nf._rows_cache.update(day=None, rows=None)
    rows = nf.parse_nifty_options(_file_rows())

    async def options(force=False):
        return rows
    monkeypatch.setattr(nf, "nifty_options", options)
    monkeypatch.setattr(nf, "_today", lambda: date(2026, 12, 16))
    md._expiry_cache.clear()
    monkeypatch.setattr(md, "_today_ist", lambda: date(2026, 12, 16))
    monkeypatch.setattr(md, "_get_market_data_token", lambda: "BAD_TOKEN")

    async def upstox_401(*a, **k):
        raise RuntimeError('Nifty spot fetch failed: 401 {"errorCode":"UDAPI100050"}')
    for name in ("_upstox_nifty_spot", "_upstox_atm_data", "get_nifty_expiries", "_upstox_ltps"):
        monkeypatch.setattr(md, name, upstox_401)

    async def no_ltp(*a, **k):
        return 0.0
    monkeypatch.setattr(md, "_upstox_option_ltp", no_ltp)

    async def handle():
        return "KOTAK_HANDLE"
    monkeypatch.setattr(nf, "_kotak_handle", handle)
    quotes = {"nse_cm|Nifty 50": 26012.4}
    for k in range(25500, 26501, 50):
        quotes[f"nse_fo|{k}1"] = 100.0 + (26000 - k) / 10      # CE
        quotes[f"nse_fo|{k}2"] = 100.0 - (26000 - k) / 10      # PE
    calls = []

    async def quotes_ltp(h, syms):
        calls.append(list(syms))
        return {s: quotes[s] for s in syms if s in quotes}
    monkeypatch.setattr(ks, "quotes_ltp", quotes_ltp)

    async def no_public(key, client=None):
        raise AssertionError("public candles should not be needed when Kotak answers")
    monkeypatch.setattr(nf, "public_last_close", no_public)
    return quotes, calls


def test_parse_keeps_only_nifty_index_options():
    rows = nf.parse_nifty_options(_file_rows())
    assert rows and all(r["key"].startswith("NSE_FO|") and r["type"] in ("CE", "PE") for r in rows)
    assert not any(r["key"] == "NSE_FO|9" for r in rows)                     # BANKNIFTY excluded
    assert nf.nearest_expiry_from(rows, date(2026, 12, 16)) == EXP


def test_atm_data_falls_back_when_upstox_rejects_the_token(fallback):
    d = run(md.get_atm_data())
    assert d["spot"] == 26012.4 and d["atm_strike"] == 26000 and d["expiry"] == "2026-12-22"
    assert "kotak (nse_cm|Nifty 50)" in d["source"]
    assert (d["ce_key"], d["pe_key"]) == ("NSE_FO|260001", "NSE_FO|260002")
    assert d["ce_ltp"] == 100.0 and d["pe_ltp"] == 100.0
    assert "fallback" in d["source"] and "upstoxError" not in d             # Kotak answered first
    assert any(r["strike_price"] == 26050 for r in d["chain"])               # strike can still be re-picked


def test_atm_data_without_any_upstox_token(fallback, monkeypatch):
    monkeypatch.setattr(md, "_get_market_data_token", lambda: None)
    d = run(md.get_atm_data())
    assert d["atm_strike"] == 26000 and "kotak" in d["source"]


def test_hung_upstox_is_abandoned_in_time(fallback, monkeypatch):
    monkeypatch.setattr(md, "UPSTOX_TIME_LIMIT", 0.05)

    async def hang(*a, **k):
        await asyncio.sleep(30)
    monkeypatch.setattr(md, "_upstox_atm_data", hang)
    monkeypatch.setattr(md, "get_nifty_expiries", hang)
    import time
    start = time.monotonic()
    d = run(md.get_atm_data())
    assert d["atm_strike"] == 26000 and time.monotonic() - start < 2


def test_spot_and_ltps_fall_back(fallback):
    assert run(md.get_nifty_spot()) == 26012.4
    assert run(md.get_option_ltp("NSE_FO|259001")) == 110.0
    assert run(md.get_ltps(["NSE_FO|260001", "NSE_FO|260002"])) == {"NSE_FO|260001": 100.0,
                                                                    "NSE_FO|260002": 100.0}


def test_public_candles_when_kotak_is_unavailable(fallback, monkeypatch):
    async def no_handle():
        return None
    monkeypatch.setattr(nf, "_kotak_handle", no_handle)
    prices = {"NSE_INDEX|Nifty 50": 25987.0, "NSE_FO|260001": 120.0, "NSE_FO|260002": 80.0}

    async def public(key, client=None):
        return prices.get(key, 50.0)
    monkeypatch.setattr(nf, "public_last_close", public)
    d = run(md.get_atm_data())
    assert d["spot"] == 25987.0 and d["atm_strike"] == 26000
    assert d["ce_ltp"] == 120.0 and d["pe_ltp"] == 80.0 and "upstox-public-candle" in d["source"]


def test_every_source_failing_raises_one_clear_error(fallback, monkeypatch):
    async def no_handle():
        return None
    monkeypatch.setattr(nf, "_kotak_handle", no_handle)

    async def public(key, client=None):
        return 0.0
    monkeypatch.setattr(nf, "public_last_close", public)
    with pytest.raises(RuntimeError) as e:
        run(md.get_atm_data())
    assert "every source" in str(e.value) and "401" in str(e.value)


def test_nifty_entry_is_placed_with_upstox_token_rejected(base, fallback, monkeypatch):
    """The 16 Dec failure, replayed: the 12:00 entry now goes through on fallback data."""
    store = base
    fb = ex.firebase_service
    monkeypatch.setattr(fb, "list_deployments_by_status", lambda st: [_dep("upstox")] if st == "ready" else [])
    monkeypatch.setattr(ex, "_accounts_by_id", lambda: {"acc1": {"id": "acc1", "broker": "upstox",
                                                                 "isConnected": True}})
    monkeypatch.setattr(ex, "_users_by_id", lambda: {"u1": {"paperTrading": False}})
    monkeypatch.setattr(ex, "_get_token", lambda acc: "USER_UPSTOX_TOKEN")      # the user's own login
    monkeypatch.setattr(settings, "order_style", "market")
    monkeypatch.setattr(settings, "entry_spot_refresh_lead_seconds", 0)
    s = run(ex.execute_entry(entry_time=datetime.now(IST).strftime("%H:%M")))
    assert s["placed"] == 2 and s["failed"] == 0, store["logs"][-3:]
    keys = sorted(p["instrumentKey"] for p in store["positions"].values())
    assert keys == ["NSE_FO|260001", "NSE_FO|260002"]
    started = next(l for l in store["logs"] if l.get("action") == "entry_started" or
                   "entry —" in str(l.get("message", "")))
    assert "fallback" in str(started.get("message"))


def test_kotak_account_lookup_respects_the_firestore_read_budget(monkeypatch):
    """Live P&L asks for a Kotak handle every few seconds: Firestore is read at most once a minute."""
    from services import firebase_service as fbs, mcx_market_data as mcx
    reads = []
    monkeypatch.setattr(fbs, "list_broker_accounts", lambda: reads.append(1) or [])
    for _ in range(20):
        assert run(mcx.kotak_data_handle()) is None
    assert len(reads) == 1


def test_kotak_index_symbol_falls_back_to_the_index_token(fallback, monkeypatch):
    """If Kotak's REST quotes don't accept the index name, the index token is tried and remembered."""
    quotes, calls = fallback
    nf._kotak_index_symbol["ok"] = None
    quotes.pop("nse_cm|Nifty 50")
    quotes["nse_cm|26000"] = 26020.0
    assert run(md.get_nifty_spot()) == 26020.0
    assert nf._kotak_index_symbol["ok"] == "nse_cm|26000"
    calls.clear()
    run(md.get_nifty_spot())
    assert calls[0] == ["nse_cm|26000"]                 # the working symbol is asked first next time
    nf._kotak_index_symbol["ok"] = None


def test_implausible_kotak_index_price_is_ignored(fallback, monkeypatch):
    quotes, _ = fallback
    nf._kotak_index_symbol["ok"] = None
    quotes["nse_cm|Nifty 50"] = 1.0                      # e.g. a wrong instrument matched

    async def public(key, client=None):
        return 25990.0
    monkeypatch.setattr(nf, "public_last_close", public)
    assert run(md.get_nifty_spot()) == 25990.0


def test_upstox_is_skipped_after_it_fails(fallback, monkeypatch):
    """After a rejected token, later calls go straight to the fallback (no extra round trip)."""
    calls = []

    async def upstox_401(*a, **k):
        calls.append(1)
        raise RuntimeError("401 UDAPI100050")
    monkeypatch.setattr(md, "_upstox_nifty_spot", upstox_401)
    assert run(md.get_nifty_spot()) == 26012.4
    assert calls == []                                        # Kotak answers first: Upstox untouched

    # Kotak down: the Upstox account is tried once, then skipped while it keeps failing.
    md._upstox_skip["until"] = 0.0

    async def kotak_down(public=True):
        if not public:
            raise RuntimeError("Kotak not connected")
        return 26012.4, "upstox-public-candle"
    monkeypatch.setattr(nf, "nifty_spot", kotak_down)
    assert run(md.get_nifty_spot()) == 26012.4
    assert run(md.get_nifty_spot()) == 26012.4
    assert len(calls) == 1                                    # second call skipped Upstox
    md._upstox_skip["until"] = 0.0


def test_pre_fire_spot_refresh_never_delays_the_orders(monkeypatch):
    """The 11:59:59.4 re-read is capped: a slow source keeps the strike already chosen."""
    import time as _time

    async def slow_spot(access_token=None):
        await asyncio.sleep(5)
        return 26100.0
    monkeypatch.setattr(md, "get_nifty_spot", slow_spot)
    monkeypatch.setattr(settings, "entry_spot_refresh_timeout", 0.05)
    atm = {"atm_strike": 26000, "spot": 26012.0, "expiry": "2026-12-22", "chain": []}
    t0 = _time.monotonic()
    changed = run(ex._refresh_strike_before_fire([], atm))
    assert changed is False and atm["atm_strike"] == 26000 and _time.monotonic() - t0 < 1
