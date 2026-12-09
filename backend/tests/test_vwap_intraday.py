"""VWAP Intraday — rules, candle/VWAP building, and end-to-end checkpoints against an in-memory
position store (no network, no Firestore)."""
import asyncio
from datetime import datetime, timedelta

import pytest
import pytz

from services import execution_service as ex
from services import live_feed_service, order_service, position_service
from services import vwap_execution as vx
from services import vwap_market_data as md
from strategies import get_strategy
from strategies import vwap_intraday as vw

IST = pytz.timezone("Asia/Kolkata")
DAY = datetime(2026, 12, 9)


def at(h, m, s=0):
    return IST.localize(DAY.replace(hour=h, minute=m, second=s))


def run(coro):
    return asyncio.run(coro)


def C(h, m, o, hi, lo, c, v, complete=True, minutes=15):
    return vw.Candle(start=at(h, m), open=o, high=hi, low=lo, close=c, volume=v, complete=complete)


# ── Sizing ────────────────────────────────────────────────────────────────────

def test_monthly_quantity_examples_from_spec():
    assert vw.monthly_quantity(2500) == 10        # DATAPATTNS example
    assert vw.monthly_quantity(500) == 50         # GMDCLTD example
    assert vw.monthly_quantity(2500, 2) == 20     # 2x → ₹50,000 buying power
    assert vw.monthly_quantity(2501) == 9         # floor
    assert vw.monthly_quantity(3333.33, 3) == 22  # 75,000 / 3333.33 = 22.5 → 22
    assert vw.monthly_quantity(0) == 0 and vw.monthly_quantity(500, 0) == 0


def test_stock_multipliers():
    dep = {"stockMultipliers": {"DATAPATTNS": 2, "GODFRYPHLP": 0, "GMDCLTD": "3", "BSE": 1}}
    assert vw.stock_multipliers(dep) == {"DATAPATTNS": 2, "GODFRYPHLP": 0, "GMDCLTD": 3, "BSE": 1}
    assert vw.stock_multipliers({"stockMultipliers": {"BSE": 1}}) == \
        {"DATAPATTNS": 0, "GODFRYPHLP": 0, "GMDCLTD": 0, "BSE": 1}          # missing → not traded
    assert vw.stock_multipliers({"multiplier": 2}) == {s: 2 for s in vw.SYMBOLS}
    assert vw.stock_multipliers({"stockMultipliers": {"BSE": -4, "GMDCLTD": 999}})["BSE"] == 0
    assert vw.deployed_capital({"A": 2, "B": 0, "C": 1}) == 15000.0


# ── Candles & VWAP ────────────────────────────────────────────────────────────

def test_vwap_formula_and_aggregation():
    minutes = [C(9, 15 + i, 100 + i, 101 + i, 99 + i, 100.5 + i, 10 * (i + 1)) for i in range(30)]
    c15 = vw.apply_vwap(vw.aggregate(minutes))
    assert [c.start.strftime("%H:%M") for c in c15] == ["09:15", "09:30"]
    a, b = c15
    assert (a.open, a.high, a.low, a.close, a.volume) == (100, 115, 99, 114.5, sum(10 * (i + 1) for i in range(15)))
    tp_a = (115 + 99 + 114.5) / 3
    assert a.vwap == pytest.approx(tp_a)
    tp_b = (b.high + b.low + b.close) / 3
    assert b.vwap == pytest.approx((tp_a * a.volume + tp_b * b.volume) / (a.volume + b.volume))


def test_bucket_alignment():
    assert vw.bucket_start(at(9, 44, 58)) == at(9, 30)
    assert vw.bucket_start(at(9, 45)) == at(9, 45)
    assert vw.bucket_start(at(14, 59, 58)) == at(14, 45)


# ── Entry signal (spec example) ───────────────────────────────────────────────

def test_entry_signal_spec_example():
    c1 = vw.Candle(at(9, 15), 500, 506, 499, 505, 1, vwap=500)
    c2 = vw.Candle(at(9, 30), 505, 509, 504, 508, 1, vwap=502)
    assert vw.entry_signal(c1, c2) == vw.BUY
    c2.close = 502            # equal to VWAP is NOT strictly above
    assert vw.entry_signal(c1, c2) is None
    s1 = vw.Candle(at(9, 15), 0, 0, 0, 495, 1, vwap=500)
    s2 = vw.Candle(at(9, 30), 0, 0, 0, 490, 1, vwap=498)
    assert vw.entry_signal(s1, s2) == vw.SELL


def test_entry_window():
    assert vw.is_entry_candle(at(9, 30)) and vw.is_entry_candle(at(14, 30))
    assert not vw.is_entry_candle(at(9, 15)) and not vw.is_entry_candle(at(14, 45))


def test_vwap_stop_spec_example():
    entry_candle = at(9, 30)                       # BUY 50 @ 508 at 09:44:58
    c1100 = vw.Candle(at(11, 0), 0, 0, 0, 500, 1, vwap=501.5)
    c1115 = vw.Candle(at(11, 15), 0, 0, 0, 501, 1, vwap=501.2)
    assert vw.vwap_stop_hit(vw.BUY, c1100, c1115, entry_candle)
    assert vw.pnl(vw.BUY, 508, 501, 50) == -350
    # the entry candle itself never counts
    c0930 = vw.Candle(at(9, 30), 0, 0, 0, 500, 1, vwap=501)
    c0945 = vw.Candle(at(9, 45), 0, 0, 0, 500, 1, vwap=501)
    assert not vw.vwap_stop_hit(vw.BUY, c0930, c0945, entry_candle)
    # short: two closes above VWAP
    assert vw.vwap_stop_hit(vw.SELL, vw.Candle(at(10, 0), 0, 0, 0, 503, 1, vwap=502),
                            vw.Candle(at(10, 15), 0, 0, 0, 504, 1, vwap=502.5), entry_candle)


# ── Trailing stop (spec example) ──────────────────────────────────────────────

def test_trail_spec_example_buy():
    entry = 500.0
    assert vw.trail_level(vw.BUY, entry, 502.0) == (None, 0)
    assert vw.trail_level(vw.BUY, entry, 502.5) == (500.0, 1)          # +0.5% → breakeven
    assert vw.trail_level(vw.BUY, entry, 507.5) == (503.75, 2)         # +1.5% → entry × 1.0075
    assert vw.trail_level(vw.BUY, entry, 520.0) == (514.8, 3)          # +4% → peak × 0.99
    sl = None
    for peak in (502.5, 507.5, 520.0):
        sl = vw.ratchet(vw.BUY, sl, vw.trail_level(vw.BUY, entry, peak)[0])
    assert sl == 514.8
    assert vw.trail_stop_hit(vw.BUY, 514.80, sl)
    assert not vw.trail_stop_hit(vw.BUY, 514.85, sl)
    assert vw.pnl(vw.BUY, 500, 514.80, 50) == pytest.approx(740.0)


def test_trail_short_and_ratchet_never_loosens():
    entry = 500.0
    assert vw.trail_level(vw.SELL, entry, 497.5) == (500.0, 1)
    assert vw.trail_level(vw.SELL, entry, 492.5) == (496.25, 2)        # × 0.9925
    assert vw.trail_level(vw.SELL, entry, 480.0) == (484.8, 3)         # trough × 1.01
    assert vw.ratchet(vw.SELL, 484.8, 496.25) == 484.8                 # never loosens
    assert vw.ratchet(vw.BUY, 514.8, 503.75) == 514.8
    assert vw.trail_stop_hit(vw.SELL, 484.8, 484.8)
    assert vw.pnl(vw.SELL, 500, 484.8, 10) == pytest.approx(152.0)


def test_equity_tick():
    assert vw.equity_tick(150) == 0.01
    assert vw.equity_tick(500) == 0.05
    assert vw.equity_tick(900) == 0.10     # near the 1,000 band → coarser (still valid)
    assert vw.equity_tick(2500) == 0.10
    assert vw.equity_tick(7000) == 0.50


# ── Snapshot building ─────────────────────────────────────────────────────────

def rows_for(path, start=(9, 15)):
    """Upstox intraday rows (newest first) from [(o,h,l,c,v), ...] per minute."""
    t0 = at(*start)
    rows = []
    for i, (o, h, l, c, v) in enumerate(path):
        rows.append([(t0 + timedelta(minutes=i)).isoformat(), o, h, l, c, v, 0])
    return list(reversed(rows))


def test_build_snapshot_merges_live_minute_and_ltp():
    # 09:15–09:43 complete from the candle API, 09:44 from live_ohlc, LTP 508.2
    path = [(500, 501, 499, 500.5, 100)] * 15 + [(505, 507, 504, 506, 100)] * 14
    quote = {"last_price": 508.2,
             "live_ohlc": {"open": 506, "high": 508.5, "low": 505.5, "close": 508.0, "volume": 40,
                           "ts": int(at(9, 44).timestamp() * 1000)},
             "prev_ohlc": {"open": 505, "high": 507, "low": 504, "close": 506, "volume": 100,
                           "ts": int(at(9, 43).timestamp() * 1000)}}
    snap = md.build_snapshot("BSE", rows_for(path), quote, at(9, 44, 58))
    assert snap.ltp == 508.2 and snap.missing_minutes == 0
    cur = snap.current_minute()
    assert cur.start == at(9, 44) and cur.close == 508.2 and cur.high == 508.5 and not cur.complete
    prev, c2 = snap.last_two_15m()
    assert prev.start == at(9, 15) and c2.start == at(9, 30)
    assert c2.close == 508.2 and c2.volume == 14 * 100 + 40 and not c2.complete
    assert vw.entry_signal(prev, c2) == vw.BUY


def test_build_snapshot_fills_a_lagging_minute_and_ignores_future_rows():
    path = [(500, 501, 499, 500, 10)] * 28        # 09:15..09:42 only (09:43 not yet published)
    rows = rows_for(path) + []
    future = [at(9, 46).isoformat(), 1, 1, 1, 1, 1, 0]
    quote = {"last_price": 501,
             "prev_ohlc": {"open": 500, "high": 502, "low": 500, "close": 501, "volume": 7,
                           "ts": int(at(9, 43).timestamp() * 1000)},
             "live_ohlc": None}
    snap = md.build_snapshot("BSE", [future] + rows, quote, at(9, 44, 58))
    assert [m.start for m in snap.minutes][-2:] == [at(9, 43), at(9, 44)]   # lag filled, LTP minute added
    assert all(m.start <= at(9, 44) for m in snap.minutes)


def test_parse_instrument_rows():
    data = [
        {"segment": "NSE_EQ", "isin": "INE118H01025", "trading_symbol": "BSE", "exchange_token": "19585",
         "instrument_key": "NSE_EQ|INE118H01025", "lot_size": 1},
        {"segment": "NSE_EQ", "isin": "INE118H01025", "trading_symbol": "BSE-BL", "exchange_token": "1"},
        {"segment": "NSE_FO", "isin": "INE118H01025", "trading_symbol": "BSE FUT", "exchange_token": "2"},
    ]
    rows = md.parse_instrument_rows(data)
    assert rows == {"BSE": {"symbol": "BSE", "token": "19585", "upstoxKey": "NSE_EQ|INE118H01025", "lotSize": 1}}
    assert md.broker_instrument("BSE", "kotak", rows) == "nse_cm|19585|BSE-EQ"
    assert md.broker_instrument("BSE", "jainam", rows) == "19585"
    assert md.broker_instrument("BSE", "upstox", rows) == "NSE_EQ|INE118H01025"
    with pytest.raises(RuntimeError):
        md.broker_instrument("GMDCLTD", "jainam", rows)


# ── Orders: product / segment / tick plumbing ─────────────────────────────────

def test_product_and_segment_mapping_defaults_unchanged():
    assert order_service.upstox_product("intraday") == "I"
    assert order_service.jainam_product("intraday") == "MIS"
    assert order_service.kotak_product("NSE_EQ", "intraday") == "MIS"
    assert order_service.jainam_segment("NSE_EQ") == "NSECM"
    assert order_service.jainam_segment("NSE") == "NSEFO" and order_service.jainam_segment("MCX") == "MCXFO"
    # default (settings.equity_product = "delivery") untouched for Nifty/Crude
    assert order_service.upstox_product() == "D" and order_service.kotak_product("NSE") == "NRML"
    assert order_service.kotak_product("MCX", "intraday") == "NRML"


def test_kotak_equity_order_is_mis_ioc_on_tick(monkeypatch):
    from services import kotak_service as ks
    sent = {}

    async def place_order(handle, **kw):
        sent.update(kw)
        return "K1"

    async def order_state(handle, oid):
        return {"terminal": True, "status": "complete", "filled_qty": 9, "avg_price": 2501.3,
                "message": "", "raw_status": "complete"}

    monkeypatch.setattr(ks, "place_order", place_order)
    monkeypatch.setattr(ks, "order_state", order_state)
    res = run(order_service.place_buy_market(
        access_token="h", instrument_key="nse_cm|19585|BSE-EQ", quantity=9, tag="VW_T", paper=False,
        ltp=2500.0, broker="kotak", exchange="NSE_EQ", product="intraday", tick=vw.equity_tick(2500)))
    assert sent["segment"] == "nse_cm" and sent["product"] == "MIS" and sent["validity"] == "IOC"
    assert sent["trading_symbol"] == "BSE-EQ" and sent["side"] == "BUY"
    assert round(sent["price"] / 0.10, 6) == int(round(sent["price"] / 0.10))     # on the 0.10 grid
    assert res["fill_price"] == 2501.3


def test_upstox_equity_payload(monkeypatch):
    sent = {}

    async def real_place(token, payload):
        sent.update(payload)
        return {"data": {"order_id": "U1"}}

    async def state(token, oid, broker):
        return {"terminal": True, "status": "complete", "filled_qty": 10, "avg_price": 500.5, "message": ""}

    monkeypatch.setattr(order_service, "_real_place", real_place)
    monkeypatch.setattr(order_service, "_order_fill_state", state)
    run(order_service.place_sell_market(access_token="t", instrument_key="NSE_EQ|INE131A01031", quantity=10,
                                        tag="VW_S", paper=False, ltp=500, broker="upstox",
                                        exchange="NSE_EQ", product="intraday"))
    assert sent["product"] == "I" and sent["transaction_type"] == "SELL" and sent["order_type"] == "MARKET"
    assert sent["instrument_token"] == "NSE_EQ|INE131A01031"


def test_side_aware_pnl_helpers():
    assert ex._pnl({"entryPrice": 100, "quantity": 10}, 90) == 100                     # short option leg
    assert ex._pnl({"entryPrice": 100, "quantity": 10, "side": "BUY"}, 110) == 100     # equity long
    assert ex._pnl({"entryPrice": 100, "quantity": 10, "side": "SELL"}, 110) == -100   # equity short


# ── End-to-end checkpoints (paper + live Upstox) with in-memory stores ────────

class Store:
    def __init__(self):
        self.pos: dict[str, dict] = {}
        self.logs: list[tuple] = []
        self.status: dict[str, str] = {}

    def install(self, monkeypatch, deployments, users, accounts=None):
        def reserve(doc_id, data):
            if doc_id in self.pos:
                return False
            self.pos[doc_id] = {**data, "id": doc_id}
            return True

        def update(pid, upd):
            self.pos[pid].update(upd)

        def claim(pid, stale_after_seconds=120):
            if self.pos[pid]["status"] != "open":
                return False
            self.pos[pid]["status"] = "closing"
            return True

        def release(pid):
            self.pos[pid]["status"] = "open"

        def by_date(d):
            return [dict(p) for p in self.pos.values() if p["date"] == d]

        monkeypatch.setattr(vx, "_reserve", reserve)
        monkeypatch.setattr(position_service, "update_position", update)
        monkeypatch.setattr(position_service, "claim_position_for_exit", claim)
        monkeypatch.setattr(position_service, "release_position_claim", release)
        monkeypatch.setattr(position_service, "get_positions_for_date", by_date)
        monkeypatch.setattr(position_service, "get_exitable_positions_for_date",
                            lambda d: [p for p in by_date(d) if p["status"] in ("open", "closing")])
        monkeypatch.setattr(position_service, "get_open_positions_for_user_strategy",
                            lambda dep, d: [p for p in by_date(d) if p["userStrategyId"] == dep])
        monkeypatch.setattr(vx, "_deployments", lambda: [d for d in deployments
                                                         if self.status.get(d["id"], d["status"]) in vx.ELIGIBLE_STATUSES])
        monkeypatch.setattr(vx.firebase_service, "update_user_strategy_status",
                            lambda i, s: self.status.__setitem__(i, s))
        monkeypatch.setattr(ex, "_accounts_by_id", lambda: accounts or {})
        monkeypatch.setattr(ex, "_users_by_id", lambda: users)
        monkeypatch.setattr(ex, "_stopped_reason", lambda dep_id: None)
        monkeypatch.setattr(ex, "_refresh_live_feed", lambda: None)
        monkeypatch.setattr(ex, "_log", lambda *a, **k: self.logs.append((a, k)))
        monkeypatch.setattr(ex, "_today", lambda: "2026-12-09")

        async def basis(today=None, force=False):
            return {"BSE": {"open": 2500.0}, "GMDCLTD": {"open": 500.0},
                    "DATAPATTNS": {"open": 2400.0}, "GODFRYPHLP": {"open": 3000.0}}
        monkeypatch.setattr(vx.md, "month_basis", basis)


class Market:
    """Minute-by-minute price path per symbol; serves snapshots like Upstox would."""

    def __init__(self):
        self.minutes: dict[str, list[tuple]] = {}

    def add(self, sym, start, bars):
        self.minutes.setdefault(sym, [])
        t = at(*start)
        for b in bars:
            self.minutes[sym].append((t, *b))
            t += timedelta(minutes=1)

    async def snapshots(self, symbols=vw.SYMBOLS, now=None):
        out = {}
        for sym, bars in self.minutes.items():
            rows = [[t.isoformat(), o, h, l, c, v, 0] for (t, o, h, l, c, v) in bars if t < now.replace(second=0)]
            cur = [b for b in bars if b[0] == now.replace(second=0)]
            quote = None
            if cur:
                t, o, h, l, c, v = cur[0]
                quote = {"last_price": c, "live_ohlc": {"open": o, "high": h, "low": l, "close": c, "volume": v,
                                                        "ts": int(t.timestamp() * 1000)}}
            out[sym] = md.build_snapshot(sym, rows, quote, now)
        return out


def _flat(px, n, v=1000):
    return [(px, px + 0.5, px - 0.5, px, v)] * n


def _checkpoint(h, m):
    return run(vx.run_checkpoint(now=at(h, m, 57)))


@pytest.fixture
def no_sleep(monkeypatch):
    async def _sleep_until(target, label):
        return None
    monkeypatch.setattr(ex, "_sleep_until", _sleep_until)


def test_paper_buy_trail_and_one_trade_per_day(monkeypatch, no_sleep):
    store = Store()
    dep = {"id": "dep1", "userId": "u1", "strategyId": vw.STRATEGY_ID, "strategyCode": vw.STRATEGY_CODE,
           "status": "enabled", "brokerName": "upstox", "brokerAccountId": "acc1",
           "stockMultipliers": {"GMDCLTD": 1, "BSE": 0, "DATAPATTNS": 0, "GODFRYPHLP": 0}}
    store.install(monkeypatch, [dep], {"u1": {"paperTrading": True, "username": "Asha"}})
    mkt = Market()
    # 09:15 candle closes 491 above its VWAP (~489.3); 09:30 closes 500 above VWAP → BUY @ 500
    mkt.add("GMDCLTD", (9, 15), [(486, 487, 485, 486, 3000)] + [(489, 489.5, 488.5, 489, 1000)] * 13
            + [(490, 492, 489.5, 491, 2000)])
    mkt.add("GMDCLTD", (9, 30), _flat(495, 14) + [(498, 500.5, 497.5, 500, 3000)])
    monkeypatch.setattr(vx.md, "snapshots", mkt.snapshots)

    res = _checkpoint(9, 44)
    opened = [p for p in store.pos.values() if p["status"] == "open"]
    assert len(opened) == 1, res
    p = opened[0]
    assert p["side"] == "BUY" and p["quantity"] == 50 and p["entryPrice"] == 500 and p["isPaper"]
    assert p["product"] == "MIS" and p["exchange"] == "NSE_EQ" and store.status["dep1"] == "trade_active"
    assert p["entryCandleStart"] == at(9, 30)
    pid = p["id"]

    # Spec example, minute by minute: 502.50 → SL 500 ; 507.50 → SL 503.75 ; 520 → SL 514.80
    for minute, bar, sl, step in ((45, (501, 502.5, 500.5, 502), 500.0, 1),
                                  (46, (502, 507.5, 501.5, 506), 503.75, 2),
                                  (47, (506, 520, 505, 518), 514.8, 3)):
        mkt.add("GMDCLTD", (9, minute), [(*bar, 2000)])
        _checkpoint(9, minute)
        p = store.pos[pid]
        assert p["status"] == "open" and p["trailSl"] == sl and p["trailStep"] == step, (minute, p)
    assert p["peakPrice"] == 520

    # 09:48 closes at 514.80 → exit at the trail, (514.80 − 500) × 50 = +₹740
    mkt.add("GMDCLTD", (9, 48), [(517, 517.5, 514.5, 514.8, 2000)])
    _checkpoint(9, 48)
    p = store.pos[pid]
    assert p["status"] == "squared_off" and p["exitReason"] == "trail_sl"
    assert p["exitPrice"] == 514.8 and p["pnl"] == pytest.approx(740.0)

    # later the BUY signal is still on at 09:59 — no second trade in GMDCLTD today
    mkt.add("GMDCLTD", (9, 49), _flat(530, 11))
    _checkpoint(9, 59)
    assert len(store.pos) == 1


def test_paper_short_vwap_stop_waits_for_two_post_entry_candles(monkeypatch, no_sleep):
    store = Store()
    dep = {"id": "dep2", "userId": "u2", "strategyId": vw.STRATEGY_ID, "strategyCode": vw.STRATEGY_CODE,
           "status": "ready", "brokerName": "upstox", "stockMultipliers": {"BSE": 2}}
    store.install(monkeypatch, [dep], {"u2": {"paperTrading": True}})
    mkt = Market()
    mkt.add("BSE", (9, 15), [(2520, 2521, 2519, 2520, 9000)] + _flat(2500, 14))
    mkt.add("BSE", (9, 30), _flat(2495, 15))
    monkeypatch.setattr(vx.md, "snapshots", mkt.snapshots)
    _checkpoint(9, 44)
    p = next(iter(store.pos.values()))
    assert p["side"] == "SELL" and p["quantity"] == 20 and p["entryPrice"] == 2495   # floor(50,000/2,500)

    # 09:45 and 10:00 candles close ABOVE VWAP (squeeze up but not enough for the trail to matter)
    mkt.add("BSE", (9, 45), _flat(2530, 15, v=20000))
    _checkpoint(9, 59)                        # only ONE post-entry candle so far → no exit
    assert store.pos[p["id"]]["status"] == "open"
    mkt.add("BSE", (10, 0), _flat(2531, 15, v=20000))
    _checkpoint(10, 14)
    p = store.pos[p["id"]]
    assert p["status"] == "squared_off" and p["exitReason"] == "vwap_sl" and p["exitPrice"] == 2531
    assert p["pnl"] == pytest.approx((2495 - 2531) * 20)


def test_no_entries_after_1444_and_time_exit(monkeypatch, no_sleep):
    store = Store()
    dep = {"id": "dep3", "userId": "u3", "strategyCode": vw.STRATEGY_CODE, "status": "enabled",
           "brokerName": "upstox", "stockMultipliers": {"GMDCLTD": 1}}
    store.install(monkeypatch, [dep], {"u3": {"paperTrading": True}})
    mkt = Market()
    mkt.add("GMDCLTD", (9, 15), _flat(500, 330))                              # flat all day …
    mkt.add("GMDCLTD", (14, 45), _flat(520, 15))                               # … breakout too late
    monkeypatch.setattr(vx.md, "snapshots", mkt.snapshots)
    assert _checkpoint(14, 59)["status"] == "idle"
    assert not store.pos

    # an open position is squared off at 15:00 at the LTP
    store.pos["x"] = {"id": "x", "date": "2026-12-09", "status": "open", "strategyCode": vw.STRATEGY_CODE,
                      "symbol": "GMDCLTD", "side": "BUY", "quantity": 50, "entryPrice": 505.0, "isPaper": True,
                      "userStrategyId": "dep3", "userId": "u3", "broker": "upstox",
                      "instrumentKey": md.upstox_key("GMDCLTD")}

    async def ltps(symbols):
        return {s: 512.0 for s in symbols}
    monkeypatch.setattr(vx, "_ltps", ltps)
    out = run(vx.time_exit())
    assert out == {"closed": 1, "failed": 0, "skipped": 0}
    assert store.pos["x"]["exitReason"] == "time_exit" and store.pos["x"]["pnl"] == 350.0
    assert store.status["dep3"] == "trade_closed"


def test_live_upstox_exit_sizes_from_broker_and_refuses_wrong_direction(monkeypatch, no_sleep):
    store = Store()
    store.install(monkeypatch, [], {"u4": {"paperTrading": False}},
                  accounts={"acc": {"id": "acc", "broker": "upstox", "isConnected": True}})

    async def token(account):
        return "tok"
    monkeypatch.setattr(ex, "_aget_token", token)
    sent = []

    async def place(side, **kw):
        sent.append((side, kw["qty"], kw["key"]))
        return {"order_id": "U9", "fill_price": 498.0}
    monkeypatch.setattr(vx, "_place", place)
    net = {"q": 30}

    async def get_net(token, key, broker, exchange):
        assert exchange == "NSE_EQ"
        return {"net_qty": net["q"], "buy_price": 505, "sell_price": 0, "realised": None, "found": True}
    monkeypatch.setattr(order_service, "get_net_position", get_net)

    base = {"date": "2026-12-09", "strategyCode": vw.STRATEGY_CODE, "symbol": "GMDCLTD", "side": "BUY",
            "entryPrice": 505.0, "isPaper": False, "broker": "upstox", "brokerAccountId": "acc",
            "userStrategyId": "d", "userId": "u4", "instrumentKey": md.upstox_key("GMDCLTD")}
    store.pos["a"] = {**base, "id": "a", "status": "open", "quantity": 50}
    assert run(vx.exit_position(store.pos["a"], "vwap_sl", 498.0, ex._accounts_by_id(), {})) == "closed"
    assert sent == [("SELL", 30, md.upstox_key("GMDCLTD"))]           # only what the broker still holds
    assert store.pos["a"]["pnl"] == pytest.approx((498 - 505) * 30)

    net["q"] = -10                                                     # broker is SHORT → never sell more
    store.pos["b"] = {**base, "id": "b", "status": "open", "quantity": 50}
    assert run(vx.exit_position(store.pos["b"], "vwap_sl", 498.0, ex._accounts_by_id(), {})) == "failed"
    assert len(sent) == 1 and store.pos["b"]["status"] == "open"
    assert store.pos["b"]["pendingExitReason"] == "vwap_sl"           # retried next minute


def test_pending_exit_is_retried_every_minute():
    snap = md.build_snapshot("BSE", rows_for(_flat(2500, 40)), None, at(9, 55, 58))
    pos = {"side": "BUY", "entryPrice": 2500, "entryMinute": at(9, 44), "pendingExitReason": "vwap_sl"}
    assert vx.evaluate_position(pos, snap, False)["exit"] == "vwap_sl"


def test_peak_ignores_the_entry_minute():
    # the entry minute (09:44) spiked to 530 BEFORE the 09:44:58 entry — it must not arm the trail
    path = _flat(500, 29) + [(500, 530, 499, 508, 100)] + [(508, 509, 507, 508, 100)]
    snap = md.build_snapshot("BSE", rows_for(path), None, at(9, 45, 58))
    pos = {"side": "BUY", "entryPrice": 508.0, "entryMinute": at(9, 44), "entryAt": at(9, 44, 58)}
    dec = vx.evaluate_position(pos, snap, False)
    assert dec["peak"] == 509 and dec["stop"] is None and dec["exit"] is None


def test_live_feed_marks_longs_positive(monkeypatch):
    written = {}
    monkeypatch.setattr(live_feed_service, "_open_positions", lambda: [
        {"id": "L", "status": "open", "side": "BUY", "entryPrice": 100, "quantity": 10, "marketDataKey": "K"},
        {"id": "S", "status": "open", "entryPrice": 100, "quantity": 10, "marketDataKey": "K"}])
    monkeypatch.setattr(live_feed_service, "_apply_subscriptions", lambda p: set())

    async def ltp(p):
        return 105.0
    monkeypatch.setattr(live_feed_service, "_resolve_ltp", ltp)
    monkeypatch.setattr(position_service, "update_position", lambda pid, u: written.__setitem__(pid, u))
    run(live_feed_service.mark_open_positions())
    assert written["L"]["unrealizedPnl"] == 50 and written["S"]["unrealizedPnl"] == -50


def test_nifty_jobs_leave_vwap_positions_alone(monkeypatch):
    vpos = {"id": "v", "strategyCode": vw.STRATEGY_CODE, "status": "open", "date": "2026-12-09"}
    monkeypatch.setattr(position_service, "get_exitable_positions_for_date", lambda d: [vpos])
    monkeypatch.setattr(ex.firebase_service, "is_paper_trading", lambda: True)
    monkeypatch.setattr(ex, "_log", lambda *a, **k: None)
    monkeypatch.setattr(ex, "_accounts_by_id", lambda: {})
    assert run(ex.execute_exit()) == {"closed": 0, "failed": 0}


def test_registry():
    s = get_strategy("VWAP_INTRADAY")
    assert s.get_square_off_order({"id": "abcdefghij", "instrumentKey": "k", "quantity": 5,
                                   "side": "BUY"})["transaction_type"] == "SELL"


def test_holiday_is_quiet(monkeypatch, no_sleep):
    store = Store()
    dep = {"id": "d", "userId": "u", "strategyCode": vw.STRATEGY_CODE, "status": "enabled",
           "brokerName": "upstox", "stockMultipliers": {"BSE": 1}}
    store.install(monkeypatch, [dep], {"u": {"paperTrading": True}})

    async def closed(symbols=vw.SYMBOLS, now=None):
        raise md.MarketClosed("holiday")
    monkeypatch.setattr(vx.md, "snapshots", closed)
    assert _checkpoint(10, 14) == {"status": "market_closed"}
    assert not store.logs and not store.pos


def test_idle_minute_reads_nothing_heavy(monkeypatch, no_sleep):
    store = Store()
    store.install(monkeypatch, [], {})
    monkeypatch.setattr(ex, "_users_by_id", lambda: (_ for _ in ()).throw(AssertionError("users read")))
    monkeypatch.setattr(ex, "_accounts_by_id", lambda: (_ for _ in ()).throw(AssertionError("accounts read")))
    assert _checkpoint(10, 3)["status"] == "idle"


def test_live_jainam_entry_payload(monkeypatch, no_sleep):
    from services import jainam_service
    store = Store()
    dep = {"id": "dj", "userId": "uj", "strategyCode": vw.STRATEGY_CODE, "status": "enabled",
           "brokerName": "jainam", "brokerAccountId": "accj", "stockMultipliers": {"GMDCLTD": 2}}
    store.install(monkeypatch, [dep], {"uj": {"paperTrading": False}},
                  accounts={"accj": {"id": "accj", "broker": "jainam", "isConnected": True}})
    monkeypatch.setattr(ex, "_get_token", lambda acc: "jtok")

    async def instruments(force=False):
        return {"GMDCLTD": {"token": "5204", "upstoxKey": md.upstox_key("GMDCLTD")}}
    monkeypatch.setattr(vx.md, "instruments", instruments)
    sent = {}

    async def place_order(token, order):
        sent.update(order)
        return {"result": {"appOrderID": 777}}

    async def state(token, oid, broker):
        return {"terminal": True, "status": "complete", "filled_qty": 100, "avg_price": 499.9, "message": ""}
    monkeypatch.setattr(jainam_service, "place_order", place_order)
    monkeypatch.setattr(order_service, "_order_fill_state", state)

    mkt = Market()
    mkt.add("GMDCLTD", (9, 15), [(510, 511, 509, 510, 9000)] + _flat(502, 14))
    mkt.add("GMDCLTD", (9, 30), _flat(500, 15))
    monkeypatch.setattr(vx.md, "snapshots", mkt.snapshots)
    _checkpoint(9, 44)
    p = next(iter(store.pos.values()))
    assert sent["exchangeSegment"] == "NSECM" and sent["productType"] == "MIS" and sent["orderSide"] == "SELL"
    assert sent["exchangeInstrumentID"] == 5204 and sent["orderQuantity"] == 100      # floor(50,000/500)
    assert p["status"] == "open" and p["side"] == "SELL" and p["entryPrice"] == 499.9 and p["broker"] == "jainam"
    assert p["instrumentKey"] == "5204" and p["marketDataKey"] == md.upstox_key("GMDCLTD")


# ── One entry per stock per day: the edge cases ───────────────────────────────

def _gmdc_buy_market(mkt):
    """GMDCLTD signals BUY at 09:44:58 and again at 09:59:58."""
    mkt.add("GMDCLTD", (9, 15), [(486, 487, 485, 486, 3000)] + [(489, 489.5, 488.5, 489, 1000)] * 13
            + [(490, 492, 489.5, 491, 2000)])
    mkt.add("GMDCLTD", (9, 30), _flat(495, 14) + [(498, 500.5, 497.5, 500, 3000)])
    mkt.add("GMDCLTD", (9, 45), _flat(505, 15))


def _live_setup(monkeypatch, deployments, outcomes, net_reads):
    """Live Upstox user; `_place` pops results from `outcomes`, broker reads pop from `net_reads`."""
    store = Store()
    store.install(monkeypatch, deployments, {"u": {"paperTrading": False}},
                  accounts={"acc": {"id": "acc", "broker": "upstox", "isConnected": True}})
    monkeypatch.setattr(ex, "_get_token", lambda acc: "tok")
    monkeypatch.setattr(vx, "VERIFY_DELAY_SECONDS", 0)
    placed = []

    async def place(side, **kw):
        placed.append((side, kw["qty"]))
        res = outcomes.pop(0)
        if isinstance(res, BaseException):
            raise res
        return res
    monkeypatch.setattr(vx, "_place", place)

    async def get_net(token, key, broker, exchange):
        val = net_reads.pop(0) if net_reads else None
        return None if val is None else {"net_qty": val, "buy_price": 500.2, "sell_price": 0, "found": True}
    monkeypatch.setattr(order_service, "get_net_position", get_net)
    mkt = Market()
    _gmdc_buy_market(mkt)
    monkeypatch.setattr(vx.md, "snapshots", mkt.snapshots)
    return store, placed


def _dep(dep_id):
    return {"id": dep_id, "userId": "u", "strategyCode": vw.STRATEGY_CODE, "status": "enabled",
            "brokerName": "upstox", "brokerAccountId": "acc", "stockMultipliers": {"GMDCLTD": 1}}


def test_unclear_entry_with_unreadable_broker_blocks_the_stock(monkeypatch, no_sleep):
    unclear = order_service.OrderNotFilled("timeout", ambiguous=True)
    store, placed = _live_setup(monkeypatch, [_dep("d1")], [unclear], [None, None, None])
    _checkpoint(9, 44)
    p = next(iter(store.pos.values()))
    assert p["status"] == vx.PENDING and p["outcomeUnknown"]
    _checkpoint(9, 59)                        # signal again — still unknown → NO second order
    assert len(placed) == 1 and len(store.pos) == 1


def test_unclear_entry_later_seen_at_broker_becomes_managed(monkeypatch, no_sleep):
    unclear = order_service.OrderNotFilled("timeout", ambiguous=True)
    store, placed = _live_setup(monkeypatch, [_dep("d1")], [unclear], [None, None, None, 50])
    monkeypatch.setattr(vx, "PENDING_STALE_SECONDS", 0)
    _checkpoint(9, 44)
    _checkpoint(9, 59)                        # reconcile finds 50 long at the broker
    p = next(iter(store.pos.values()))
    assert p["status"] == "open" and p["quantity"] == 50 and p["entryRecovered"]
    assert len(placed) == 1


def test_unclear_entry_confirmed_by_broker_is_recorded_not_retried(monkeypatch, no_sleep):
    unclear = order_service.OrderNotFilled("timeout", ambiguous=True)
    store, placed = _live_setup(monkeypatch, [_dep("d1")], [unclear], [None, 50])
    _checkpoint(9, 44)
    p = next(iter(store.pos.values()))
    assert p["status"] == "open" and p["quantity"] == 50
    _checkpoint(9, 59)
    assert len(placed) == 1


def test_retry_after_rejection_checks_broker_first(monkeypatch, no_sleep):
    rejected = order_service.OrderNotFilled("RMS: insufficient margin")          # clear non-fill
    store, placed = _live_setup(monkeypatch, [_dep("d1")], [rejected], [50])    # …but a fill shows up
    _checkpoint(9, 44)
    assert next(iter(store.pos.values()))["status"] == vx.ENTRY_FAILED
    _checkpoint(9, 59)
    assert len(placed) == 1 and len(store.pos) == 1                            # retry NOT placed


def test_retry_after_rejection_when_broker_is_flat(monkeypatch, no_sleep):
    rejected = order_service.OrderNotFilled("RMS: insufficient margin")
    store, placed = _live_setup(monkeypatch, [_dep("d1")], [rejected, {"order_id": "O2", "fill_price": 505}], [0])
    _checkpoint(9, 44)
    _checkpoint(9, 59)
    assert len(placed) == 2
    assert sorted(p["status"] for p in store.pos.values()) == [vx.ENTRY_FAILED, "open"]
    _checkpoint(10, 14)                                                        # traded now → no third
    assert len(placed) == 2


def test_redeploy_same_day_cannot_reenter_the_stock(monkeypatch, no_sleep):
    store, placed = _live_setup(monkeypatch, [_dep("new")], [], [])
    store.pos["old"] = {"id": "old", "date": "2026-12-09", "status": "squared_off", "symbol": "GMDCLTD",
                        "strategyCode": vw.STRATEGY_CODE, "userStrategyId": "removed-deployment",
                        "userId": "u", "brokerAccountId": "acc", "isPaper": False}
    _checkpoint(9, 44)
    assert placed == [] and len(store.pos) == 1
