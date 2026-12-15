"""Crude 12.26 (CRUDEOILM futures, 12/26 EMA cross) — rules, candle building, stop orders, and
end-to-end checkpoints against an in-memory position store (no network, no Firestore)."""
import asyncio
from datetime import date, datetime, timedelta

import pytest
import pytz

from services import crude_ema_execution as cx
from services import crude_ema_market_data as md
from services import execution_service as ex
from services import order_service, position_service
from strategies import crude_ema_cross as ce
from strategies import get_strategy

IST = pytz.timezone("Asia/Kolkata")
DAY = datetime(2026, 12, 10)          # a Thursday in US winter time (MCX closes 23:55)


def at(h, m, s=0, day=DAY):
    return IST.localize(day.replace(hour=h, minute=m, second=s))


def run(coro):
    return asyncio.run(coro)


# ── Rules ─────────────────────────────────────────────────────────────────────

def test_ema_matches_the_textbook_recursion():
    vals = [float(v) for v in range(1, 41)]
    e = ce.ema_series(vals, 12)
    assert e[:11] == [None] * 11
    assert e[11] == pytest.approx(sum(vals[:12]) / 12)             # SMA seed
    a = 2 / 13
    assert e[12] == pytest.approx(a * 13 + (1 - a) * e[11])
    assert ce.ema_series([1.0, 2.0], 12) == [None, None]


def test_cross_signal_and_decide():
    assert ce.cross_signal(99, 100, 101, 100) == ce.BUY
    assert ce.cross_signal(100, 100, 101, 100) == ce.BUY            # touching then above = cross
    assert ce.cross_signal(101, 100, 99, 100) == ce.SELL
    assert ce.cross_signal(101, 100, 102, 100) is None
    assert ce.cross_signal(None, 100, 102, 100) is None
    assert ce.decide(None, ce.BUY, True) == {"exit": False, "enter": ce.BUY}
    assert ce.decide(None, ce.BUY, False) == {"exit": False, "enter": None}
    assert ce.decide(ce.BUY, ce.BUY, True) == {"exit": False, "enter": None}
    assert ce.decide(ce.BUY, ce.SELL, True) == {"exit": True, "enter": ce.SELL}     # reverse
    assert ce.decide(ce.SELL, ce.BUY, False) == {"exit": True, "enter": None}      # after 22:30
    assert ce.decide(ce.SELL, None, True) == {"exit": False, "enter": None}


def test_entry_window_is_closes_1530_to_2230():
    from datetime import time
    assert not ce.is_entry_close(time(15, 15))
    assert ce.is_entry_close(time(15, 30)) and ce.is_entry_close(time(22, 30))
    assert not ce.is_entry_close(time(22, 45))


def test_stop_loss_is_40_points_on_the_rupee_grid():
    assert ce.sl_trigger(ce.BUY, 5520) == 5480
    assert ce.sl_trigger(ce.SELL, 5520) == 5560
    assert ce.sl_trigger(ce.BUY, 5520.4) == 5481                   # never more than 40 points away
    assert ce.sl_trigger(ce.SELL, 5520.4) == 5560
    assert ce.sl_limit(ce.BUY, 5480, 1.0) == 5425                  # long → SELL stop, limit below
    assert ce.sl_limit(ce.SELL, 5560, 1.0) == 5616                 # short → BUY stop, limit above
    assert ce.sl_hit(ce.BUY, 5480, 5479, 5500) and not ce.sl_hit(ce.BUY, 5480, 5481, 5500)
    assert ce.sl_hit(ce.SELL, 5560, 5500, 5560)


def test_sizing_and_pnl_match_the_rules_file():
    assert ce.lots_for(1) == 1 and ce.lots_for(2) == 2 and ce.lots_for(0) == 0   # minimum 1 lot
    # 2 lots, 1 point = ₹20; the backtest's +512 points = ₹10,240 gross
    assert ce.pnl(ce.BUY, 5500, 5501, 2, 10) == 20
    assert ce.pnl(ce.SELL, 5500, 5460, 2, 10) == 800               # 40 points short = ₹800
    assert ce.pnl(ce.BUY, 5500, 5460, 2, 10) == -800               # SL_40PT on 2 lots = −₹800
    assert 512 * ce.pnl(ce.BUY, 0, 1, 2, 10) == 10_240


def test_contract_roll_uses_current_month_on_expiry_day():
    exps = [date(2026, 12, 17), date(2027, 1, 19), date(2027, 2, 18)]
    assert ce.pick_future_expiry(exps, date(2026, 12, 16)) == date(2026, 12, 17)
    assert ce.pick_future_expiry(exps, date(2026, 12, 17)) == date(2026, 12, 17)   # expiry day: same
    assert ce.pick_future_expiry(exps, date(2026, 12, 18)) == date(2027, 1, 19)    # next day: roll
    with pytest.raises(RuntimeError):
        ce.pick_future_expiry(exps, date(2027, 3, 1))


def test_exit_time_follows_the_mcx_season():
    from datetime import time
    assert ce.exit_time_for(date(2026, 12, 10)) == time(23, 29, 59)    # winter: 23:30 candle close
    assert ce.exit_time_for(date(2026, 7, 10)) == time(23, 24, 0)      # summer: MCX closes 23:30
    assert ce.exit_time_for(date(2026, 3, 9)) == time(23, 24, 0)       # Monday after the US change


def test_registry_entry():
    s = get_strategy("CRUDEOILM_EMA_CROSS")
    assert s.get_square_off_order({"id": "abcdefghij", "instrumentKey": "k", "quantity": 2,
                                   "side": "SELL"})["transaction_type"] == "BUY"


# ── Candle building ───────────────────────────────────────────────────────────

def _rows(start, closes):
    out, t = [], start
    for c in closes:
        out.append([t.isoformat(), c, c + 1, c - 1, c, 100, 0])
        t += timedelta(minutes=1)
    return out


def test_today_candles_align_to_0900_and_take_the_ltp_at_59s():
    rows = _rows(at(9, 0), [5500 + i for i in range(29)])          # 09:00 … 09:28
    quote = {"last_price": 5540.0, "live_ohlc": {"open": 5529, "high": 5541, "low": 5528, "close": 5539,
                                                 "volume": 50, "ts": int(at(9, 29).timestamp() * 1000)}}
    snap = md.build_snapshot({"key": "K", "symbol": "S"}, [], rows, quote, at(9, 29, 59))
    c15 = snap.candles
    assert [c.start.strftime("%H:%M") for c in c15] == ["09:00", "09:15"]
    assert c15[0].complete and not c15[1].complete
    assert c15[1].close == 5540.0 and c15[1].high == 5541
    assert snap.ltp == 5540.0 and snap.missing_minutes == 0


def test_prev_minute_from_quote_fills_a_lagging_candle_api():
    rows = _rows(at(9, 0), [5500] * 28)                            # 09:28 not published yet
    quote = {"last_price": 5501.0,
             "prev_ohlc": {"open": 5500, "high": 5502, "low": 5499, "close": 5502,
                           "ts": int(at(9, 28).timestamp() * 1000)},
             "live_ohlc": {"open": 5502, "high": 5502, "low": 5500, "close": 5501,
                           "ts": int(at(9, 29).timestamp() * 1000)}}
    snap = md.build_snapshot({"key": "K", "symbol": "S"}, [], rows, quote, at(9, 29, 59))
    assert len(snap.minutes) == 30 and snap.missing_minutes == 0


def _history(n, start_price=5500.0, step=0.0):
    t = IST.localize(datetime(2026, 12, 7, 9, 0))
    out = []
    for i in range(n):
        p = start_price + step * i
        out.append(ce.Candle(start=t, open=p, high=p + 1, low=p - 1, close=p))
        t += timedelta(minutes=15)
    return out


def test_signal_on_the_closing_candle_and_never_on_a_stale_one():
    # falling history (12 EMA below 26 EMA), then a sharp rally today → cross above
    hist = _history(150, 5600, -1.0)
    closes = [5455, 5460, 5470, 5490, 5520, 5560, 5600]
    rows = []
    t = at(9, 0)
    for c in closes:                                               # one flat 15-minute candle each
        rows += _rows(t, [c] * 15)
        t += timedelta(minutes=15)
    snaps = {}
    for k in range(1, len(closes) + 1):
        now = at(9, 0) + timedelta(minutes=15 * k - 1, seconds=59)
        snaps[k] = md.build_snapshot({"key": "K", "symbol": "S"}, hist,
                                     [r for r in rows if r[0] < now.replace(second=0).isoformat()]
                                     + [r for r in rows if r[0] == now.replace(second=0).isoformat()],
                                     {"last_price": closes[k - 1]}, now)
    sigs = [snaps[k].state()["signal"] for k in snaps]
    assert sigs.count(ce.BUY) == 1 and ce.SELL not in sigs
    # the same data read again in the next candle with no new price is stale → no second signal
    k = sigs.index(ce.BUY) + 1
    late = md.Snapshot(contract={}, as_of=snaps[k].as_of + timedelta(minutes=15), ltp=0,
                       candles=snaps[k].candles, minutes=snaps[k].minutes)
    assert late.state()["signal"] is None


def test_history_parsing_drops_today_and_sorts():
    rows = [[at(10, 0, day=datetime(2026, 12, 9)).isoformat(), 1, 2, 0, 1.5, 10, 0],
            [at(9, 45, day=datetime(2026, 12, 9)).isoformat(), 1, 2, 0, 1.2, 10, 0],
            [at(9, 0).isoformat(), 1, 2, 0, 9, 10, 0]]
    got = md.parse_history(rows, DAY.date())
    assert [c.close for c in got] == [1.2, 1.5]


# ── Stop orders on MCX (SELL stops for longs) ─────────────────────────────────

def test_upstox_sell_stop_limit_payload(monkeypatch):
    sent = []

    async def real_place(token, payload):
        sent.append(payload)
        return {"data": {"order_id": "SL1"}}
    monkeypatch.setattr(order_service, "_real_place", real_place)
    res = run(order_service.place_sl_market("tok", "MCX_FO|1", 2, 5480.4, "T", paper=False, broker="upstox",
                                            exchange="MCX", side="SELL", tick=1.0, limit_price=5425.6))
    assert res == {"order_id": "SL1"}
    p = sent[0]
    assert p["transaction_type"] == "SELL" and p["order_type"] == "SL"
    assert p["trigger_price"] == 5480 and p["price"] == 5425 and p["quantity"] == 2


def test_buy_stop_unchanged_and_sell_stop_refused_off_mcx(monkeypatch):
    sent = []

    async def real_place(token, payload):
        sent.append(payload)
        return {"data": {"order_id": "SL2"}}
    monkeypatch.setattr(order_service, "_real_place", real_place)
    run(order_service.place_sl_market("tok", "MCX_FO|9", 1, 120.03, "T", paper=False, broker="upstox",
                                      exchange="MCX"))
    assert sent[0]["transaction_type"] == "BUY" and sent[0]["trigger_price"] == 120.1
    with pytest.raises(ValueError):
        run(order_service.place_sl_market("tok", "NSE_FO|1", 1, 100, "T", paper=False, broker="upstox",
                                          exchange="NSE", side="SELL"))


def test_kotak_sell_stop(monkeypatch):
    from services import kotak_service as ks
    calls = []

    async def place_order(handle, **kw):
        calls.append(kw)
        return "K1"
    monkeypatch.setattr(ks, "place_order", place_order)
    run(order_service.place_sl_market("h", "mcx_fo|77|CRUDEOILM26DECFUT", 2, 5480, "T", paper=False,
                                      broker="kotak", exchange="MCX", side="SELL", tick=1.0, limit_price=5425))
    assert calls[0]["side"] == "SELL" and calls[0]["order_type"] == "SL"
    assert calls[0]["trigger_price"] == 5480 and calls[0]["price"] == 5425 and calls[0]["product"] == "NRML"


# ── End-to-end checkpoints ────────────────────────────────────────────────────

CON = {"expiry": "2026-12-17", "key": "MCX_FO|472789", "symbol": "CRUDEOILM FUT 17 DEC 26",
       "exchangeToken": "472789", "lotSize": 10}


class Store:
    def __init__(self):
        self.pos: dict[str, dict] = {}
        self.logs: list[tuple] = []
        self.status: dict[str, str] = {}

    def install(self, monkeypatch, deployments, users, accounts=None, today="2026-12-10"):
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

        monkeypatch.setattr(cx, "_reserve", reserve)
        monkeypatch.setattr(position_service, "update_position", update)
        monkeypatch.setattr(position_service, "claim_position_for_exit", claim)
        monkeypatch.setattr(position_service, "release_position_claim", release)
        monkeypatch.setattr(position_service, "get_positions_for_date", by_date)
        monkeypatch.setattr(position_service, "get_active_positions_for_date",
                            lambda d: [p for p in by_date(d) if p["status"] in ("open", "closing", cx.PENDING)])
        monkeypatch.setattr(position_service, "get_stale_open_positions", lambda d: [])
        monkeypatch.setattr(position_service, "get_exitable_positions_for_date",
                            lambda d: [p for p in by_date(d) if p["status"] in ("open", "closing")])
        monkeypatch.setattr(position_service, "get_open_positions_for_user_strategy",
                            lambda dep, d: [p for p in by_date(d) if p["userStrategyId"] == dep])
        monkeypatch.setattr(cx, "_deployments", lambda: [d for d in deployments
                                                         if self.status.get(d["id"], d["status"]) in cx.ELIGIBLE_STATUSES])
        monkeypatch.setattr(cx.firebase_service, "update_user_strategy_status",
                            lambda i, s: self.status.__setitem__(i, s))
        monkeypatch.setattr(ex, "_accounts_by_id", lambda: accounts or {})
        monkeypatch.setattr(ex, "_users_by_id", lambda: users)
        monkeypatch.setattr(ex, "_stopped_reason", lambda dep_id: None)
        monkeypatch.setattr(ex, "_refresh_live_feed", lambda: None)
        monkeypatch.setattr(ex, "_log", lambda *a, **k: self.logs.append((a, k)))
        monkeypatch.setattr(ex, "_today", lambda: today)

    def messages(self):
        return [a[1] for a, _k in self.logs]


class FakeMarket:
    """Serves snapshots whose EMA state the test sets per checkpoint."""

    def __init__(self, monkeypatch):
        self.states: dict[str, dict] = {}
        self.minutes: list[ce.Candle] = []
        self.ltp = 5520.0

        async def contract(today=None):
            return dict(CON)

        async def history(key, today=None, force=False):
            return []

        async def snapshot(con=None, now=None):
            return self.snap(now)

        async def ltp(key):
            return self.ltp
        monkeypatch.setattr(cx.md, "contract", contract)
        monkeypatch.setattr(cx.md, "history", history)
        monkeypatch.setattr(cx.md, "snapshot", snapshot)
        monkeypatch.setattr(cx.md, "ltp", ltp)
        monkeypatch.setattr(cx.md, "save_state", lambda snap, st: None)

    def set(self, hhmm, signal, close, fast=None, slow=None):
        fast = fast if fast is not None else (close + 1 if signal == ce.BUY else close - 1)
        slow = slow if slow is not None else close
        self.states[hhmm] = {"signal": signal, "close": close, "fast": fast, "slow": slow,
                             "fastPrev": slow, "slowPrev": fast}

    def snap(self, now):
        mkt = self

        class _S:
            contract = CON
            as_of = now
            ltp = mkt.states.get(now.strftime("%H:%M"), {}).get("close") or mkt.ltp
            minutes = list(mkt.minutes)

            def state(self_inner):
                st = dict(mkt.states.get(now.strftime("%H:%M"), {"signal": None, "close": mkt.ltp,
                                                                  "fast": 1.0, "slow": 1.0,
                                                                  "fastPrev": 1.0, "slowPrev": 1.0}))
                st["candle"] = ce.bucket_start(now)
                return st
        return _S()


@pytest.fixture
def no_sleep(monkeypatch):
    async def _sleep_until(target, label):
        return None
    monkeypatch.setattr(ex, "_sleep_until", _sleep_until)


def _checkpoint(h, m, day=DAY):
    return run(cx.run_checkpoint(now=at(h, m, 57, day=day)))


def _paper_dep(dep_id="d1", mult=1):
    return {"id": dep_id, "userId": "u1", "strategyId": ce.STRATEGY_ID, "strategyCode": ce.STRATEGY_CODE,
            "status": "enabled", "brokerName": "upstox", "multiplier": mult}


def test_paper_buy_then_reverse_then_sl_then_eod(monkeypatch, no_sleep):
    store = Store()
    store.install(monkeypatch, [_paper_dep(mult=2)], {"u1": {"paperTrading": True}})
    mkt = FakeMarket(monkeypatch)

    # 15:15 candle closes at 15:30 with a cross above → LONG 2 lots (2x = the rules file's size)
    mkt.set("15:29", ce.BUY, 5520.0)
    r = _checkpoint(15, 29)
    assert r["signal"] == ce.BUY
    (p1,) = store.pos.values()
    assert p1["status"] == "open" and p1["side"] == "BUY" and p1["quantity"] == 2 and p1["lots"] == 2
    assert p1["entryPrice"] == 5520.0 and p1["slPrice"] == 5480.0 and p1["slOrderId"].startswith("PAPER_")
    assert p1["pnlMultiplier"] == 10.0 and p1["instrumentKey"] == CON["key"] and p1["expiry"] == "2026-12-17"
    assert store.status["d1"] == "trade_active"

    # no signal at 15:45 → nothing
    assert _checkpoint(15, 44)["actions"] == ["dep:d1=none"]

    # 16:00 close: cross below → exit EMA_CROSS and reverse SHORT
    mkt.set("15:59", ce.SELL, 5550.0)
    _checkpoint(15, 59)
    p1 = store.pos[p1["id"]]
    assert p1["status"] == "squared_off" and p1["exitReason"] == "ema_cross"
    assert p1["pnl"] == pytest.approx((5550 - 5520) * 2 * 10)
    short = [p for p in store.pos.values() if p["status"] == "open"]
    assert len(short) == 1 and short[0]["side"] == "SELL" and short[0]["slPrice"] == 5590.0

    # a 1-minute candle after entry touches 5590 → paper SL_40PT at 5590
    mkt.minutes = [ce.Candle(start=at(16, 5), open=5580, high=5591, low=5579, close=5585)]
    run(cx.sync(now=at(16, 6, 20)))
    s = store.pos[short[0]["id"]]
    assert s["status"] == "sl_hit" and s["exitReason"] == "sl_40pt" and s["exitPrice"] == 5590
    assert s["pnl"] == pytest.approx(-800)                    # SL_40PT on 2 lots = −₹800

    # cross above at 17:00 → new LONG (flat again after the SL)
    mkt.minutes = []
    mkt.set("16:59", ce.BUY, 5600.0)
    _checkpoint(16, 59)
    longs = [p for p in store.pos.values() if p["status"] == "open"]
    assert len(longs) == 1 and longs[0]["side"] == "BUY"

    # 22:45 close: cross below but after 22:30 → exit only, no new entry
    mkt.set("22:44", ce.SELL, 5610.0)
    _checkpoint(22, 44)
    assert store.pos[longs[0]["id"]]["exitReason"] == "ema_cross"
    assert not [p for p in store.pos.values() if p["status"] == "open"]


def test_no_entry_before_1530_or_after_2230(monkeypatch, no_sleep):
    store = Store()
    store.install(monkeypatch, [_paper_dep()], {"u1": {"paperTrading": True}})
    mkt = FakeMarket(monkeypatch)
    mkt.set("15:14", ce.BUY, 5500.0)
    mkt.set("22:44", ce.BUY, 5500.0)
    assert _checkpoint(15, 14)["status"] == "outside_window"
    assert _checkpoint(22, 44)["status"] == "idle"
    assert not store.pos
    mkt.set("22:29", ce.SELL, 5500.0)                            # 22:30 close is still allowed
    _checkpoint(22, 29)
    assert [p["side"] for p in store.pos.values()] == ["SELL"]


def test_winter_eod_exit_on_the_2330_close(monkeypatch, no_sleep):
    store = Store()
    store.install(monkeypatch, [_paper_dep()], {"u1": {"paperTrading": True}})
    mkt = FakeMarket(monkeypatch)
    mkt.set("21:59", ce.BUY, 5500.0)
    _checkpoint(21, 59)
    mkt.set("23:29", None, 5512.0)
    r = _checkpoint(23, 29)
    assert r["final"] is True
    (p,) = store.pos.values()
    assert p["status"] == "squared_off" and p["exitReason"] == "eod_exit" and p["exitPrice"] == 5512.0
    assert store.status["d1"] == "trade_closed"
    assert _checkpoint(23, 44)["status"] == "after_exit"


def test_summer_eod_exit_at_2324(monkeypatch, no_sleep):
    summer = datetime(2026, 7, 9)
    store = Store()
    store.install(monkeypatch, [_paper_dep()], {"u1": {"paperTrading": True}}, today="2026-07-09")
    mkt = FakeMarket(monkeypatch)
    mkt.set("22:14", ce.SELL, 5400.0)
    _checkpoint(22, 14, day=summer)
    assert _checkpoint(23, 29, day=summer)["status"] == "after_exit"
    monkeypatch.setattr(cx, "exit_time", lambda: "23:24:00")
    mkt.ltp = 5390.0
    assert run(cx.time_exit(slot="23:29:59")).get("skipped")                # winter slot inactive
    assert run(cx.time_exit(slot="23:24:00"))["closed"] == 1
    (p,) = store.pos.values()
    assert p["exitReason"] == "eod_exit" and p["pnl"] == pytest.approx(10 * 1 * 10)


def test_master_switch_stops_entries_but_not_exits(monkeypatch, no_sleep):
    store = Store()
    store.install(monkeypatch, [_paper_dep()], {"u1": {"paperTrading": True}})
    mkt = FakeMarket(monkeypatch)
    mkt.set("15:29", ce.BUY, 5500.0)
    _checkpoint(15, 29)
    monkeypatch.setattr(cx.settings, "crude_ema_trading_enabled", False)
    mkt.set("15:44", ce.SELL, 5490.0)
    _checkpoint(15, 44)
    assert [p["status"] for p in store.pos.values()] == ["squared_off"]


def _live_setup(monkeypatch, sl_cancel_state="cancelled"):
    store = Store()
    dep = {**_paper_dep(), "brokerName": "upstox", "brokerAccountId": "acc"}
    store.install(monkeypatch, [dep], {"u1": {"paperTrading": False}},
                  accounts={"acc": {"id": "acc", "broker": "upstox", "isConnected": True}})
    monkeypatch.setattr(ex, "_get_token", lambda acc: "tok")

    async def token(account):
        return "tok"
    monkeypatch.setattr(ex, "_aget_token", token)
    calls = []

    async def buy(**kw):
        calls.append(("BUY", kw["quantity"], kw["exchange"], kw["tick"]))
        return {"order_id": f"B{len(calls)}", "fill_price": kw["ltp"] + 1}

    async def sell(**kw):
        calls.append(("SELL", kw["quantity"], kw["exchange"], kw["tick"]))
        return {"order_id": f"S{len(calls)}", "fill_price": kw["ltp"] - 1}

    async def stop(**kw):
        calls.append(("STOP", kw["side"], kw["trigger_price"], kw["limit_price"], kw["quantity"]))
        return {"order_id": f"SL{len(calls)}"}

    async def cancel(token, oid, paper, broker="upstox", **kw):
        calls.append(("CANCEL", oid))
        return {"state": sl_cancel_state, "fill_price": 5479.0} if sl_cancel_state == "filled" \
            else {"state": sl_cancel_state}

    net = {"q": 2}

    async def get_net(token, key, broker, exchange):
        assert exchange == "MCX"
        return {"net_qty": net["q"], "buy_price": 5521, "sell_price": 0, "realised": None, "found": True}
    monkeypatch.setattr(order_service, "place_buy_market", buy)
    monkeypatch.setattr(order_service, "place_sell_market", sell)
    monkeypatch.setattr(order_service, "place_sl_market", stop)
    monkeypatch.setattr(order_service, "cancel_and_confirm_sl", cancel)
    monkeypatch.setattr(order_service, "get_net_position", get_net)
    return store, calls, net


def test_live_entry_places_a_sell_stop_and_reverse_cancels_it_first(monkeypatch, no_sleep):
    store, calls, net = _live_setup(monkeypatch)
    mkt = FakeMarket(monkeypatch)
    mkt.set("15:29", ce.BUY, 5520.0)
    _checkpoint(15, 29)
    assert calls[0] == ("BUY", 1, "MCX", 1.0)                           # 1x = 1 lot (minimum)
    assert calls[1] == ("STOP", "SELL", 5481.0, ce.sl_limit(ce.BUY, 5481.0, 1.0), 1)   # fill 5521 − 40
    (p,) = store.pos.values()
    assert p["slOrderId"] == "SL2" and p["entryPrice"] == 5521.0

    mkt.set("15:44", ce.SELL, 5540.0)
    calls.clear()
    _checkpoint(15, 44)
    assert [c[0] for c in calls] == ["CANCEL", "SELL", "SELL", "STOP"]   # cancel SL, close, short, new SL
    assert calls[3][1] == "BUY"                                          # short's stop buys back
    old = store.pos[p["id"]]
    assert old["exitReason"] == "ema_cross" and old["slOrderId"] is None


def test_live_reverse_when_the_stop_already_filled(monkeypatch, no_sleep):
    store, calls, net = _live_setup(monkeypatch, sl_cancel_state="filled")
    mkt = FakeMarket(monkeypatch)
    mkt.set("15:29", ce.BUY, 5520.0)
    _checkpoint(15, 29)
    (p,) = store.pos.values()
    mkt.set("15:44", ce.SELL, 5470.0)
    calls.clear()
    _checkpoint(15, 44)
    # SL found filled → booked as SL_40PT, no closing order; the reverse SHORT still goes in
    assert [c[0] for c in calls] == ["CANCEL", "SELL", "STOP"]
    old = store.pos[p["id"]]
    assert old["status"] == "sl_hit" and old["exitPrice"] == 5479.0


def test_live_exit_refused_when_stop_state_unknown(monkeypatch, no_sleep):
    store, calls, net = _live_setup(monkeypatch, sl_cancel_state="unknown")
    mkt = FakeMarket(monkeypatch)
    mkt.set("15:29", ce.BUY, 5520.0)
    _checkpoint(15, 29)
    mkt.set("15:44", ce.SELL, 5470.0)
    calls.clear()
    _checkpoint(15, 44)
    assert [c[0] for c in calls] == ["CANCEL"]                           # no close, no reverse
    (p,) = store.pos.values()
    assert p["status"] == "open" and p["pendingExitReason"] == "ema_cross"


def test_live_sync_books_a_filled_stop_and_replaces_a_missing_one(monkeypatch, no_sleep):
    store, calls, net = _live_setup(monkeypatch)
    mkt = FakeMarket(monkeypatch)
    mkt.set("15:29", ce.BUY, 5520.0)
    _checkpoint(15, 29)
    (p,) = store.pos.values()
    states = {"SL2": ("cancelled", None, "rejected")}

    async def sl_state(token, oid, broker, creds):
        return states.get(oid, ("unknown", None, "open"))
    monkeypatch.setattr(order_service, "_sl_order_state", sl_state)
    calls.clear()
    run(cx.sync(now=at(15, 35, 20)))
    assert calls == [("STOP", "SELL", 5481.0, ce.sl_limit(ce.BUY, 5481.0, 1.0), 1)]
    assert store.pos[p["id"]]["slOrderId"] == "SL1" and store.pos[p["id"]]["status"] == "open"
    states["SL1"] = ("filled", 5480.0, "complete")
    run(cx.sync(now=at(15, 36, 20)))
    assert store.pos[p["id"]]["status"] == "sl_hit" and store.pos[p["id"]]["pnl"] == pytest.approx(-41 * 1 * 10)


def test_sync_stays_out_of_the_checkpoint_minutes(monkeypatch):
    monkeypatch.setattr(cx, "exit_time", lambda: "23:29:59")
    assert run(cx.sync(now=at(16, 0, 20)))["status"] == "quiet"
    assert run(cx.sync(now=at(23, 29, 20)))["status"] == "quiet"
    assert run(cx.sync(now=at(14, 0, 20)))["status"] == "quiet"


def test_other_engines_leave_crude_ema_positions_alone(monkeypatch):
    pos = {"id": "c", "strategyCode": ce.STRATEGY_CODE, "status": "open", "date": "2026-12-10", "side": "BUY",
           "isPaper": True, "slPrice": 5480, "entryPrice": 5520, "quantity": 2}
    monkeypatch.setattr(position_service, "get_exitable_positions_for_date", lambda d: [pos])
    monkeypatch.setattr(position_service, "get_open_positions_for_date", lambda d: [pos])
    monkeypatch.setattr(ex.firebase_service, "is_paper_trading", lambda: True)
    monkeypatch.setattr(ex, "_log", lambda *a, **k: None)
    monkeypatch.setattr(ex, "_accounts_by_id", lambda: {})
    assert run(ex.execute_exit()) == {"closed": 0, "failed": 0}
    assert ce.STRATEGY_CODE in ex.SELF_MANAGED_CODES


def test_manual_square_off_routes_to_the_crude_ema_engine(monkeypatch):
    monkeypatch.setattr(position_service, "get_open_positions_for_user_strategy", lambda dep, d: [])
    monkeypatch.setattr(ex, "_deployment_code", lambda dep: ce.STRATEGY_CODE)
    monkeypatch.setattr(ex.firebase_service, "is_paper_trading", lambda: True)
    seen = []

    async def sq(dep_id):
        seen.append(dep_id)
        return {"closed": 0, "status": "disabled_today"}
    monkeypatch.setattr(cx, "square_off_deployment", sq)
    assert run(ex.square_off_single_deployment("dX"))["status"] == "disabled_today"
    assert seen == ["dX"]


def test_broker_instruments_and_sizing(monkeypatch):
    from services import kotak_service as ks

    async def chain(handle, **kw):
        assert kw["instrument_type"] == "fut" and kw["expiry"] == "2026-12-17"
        return {"common_data": {"mktLot": 1, "multiplier": 1},
                "fut": [{"inst": {"expiryDt": "17-Dec-2026", "neoSymbol": "mcx_fo|472789",
                                  "symbol": "CRUDEOILM26DECFUT"}}]}
    monkeypatch.setattr(ks, "option_chain", chain)
    md._kotak_cache.clear()
    k = {"paper": False, "broker": "kotak", "multiple": 2, "access_token": "h", "dep": {"brokerAccountId": "a"}}
    run(cx._resolve_instrument(k, CON))
    assert k["instr"] == {"key": "mcx_fo|472789|CRUDEOILM26DECFUT", "qty": 2, "units": 10.0}

    from services import jainam_service

    async def fut(token, **kw):
        assert kw["series"] == "FUTCOM" and kw["exchange_segment"] == "MCXFO"
        return {"exchangeInstrumentID": 472789, "lotSize": 10}
    monkeypatch.setattr(jainam_service, "get_future_instrument", fut)
    md._jainam_cache.clear()
    j = {"paper": False, "broker": "jainam", "multiple": 1, "md_token": "m", "dep": {}}
    run(cx._resolve_instrument(j, CON))
    assert j["instr"] == {"key": "472789", "qty": 10, "units": 1.0}       # 1 lot × 10 barrels

    u = {"paper": False, "broker": "upstox", "multiple": 3, "dep": {}}
    run(cx._resolve_instrument(u, CON))
    assert u["instr"] == {"key": CON["key"], "qty": 3, "units": 10.0}      # Upstox: quantity in lots


def test_eod_exit_also_closes_an_earlier_days_position(monkeypatch, no_sleep):
    store = Store()
    store.install(monkeypatch, [], {"u1": {"paperTrading": True}})
    FakeMarket(monkeypatch).ltp = 5500.0
    old = {"id": "old", "date": "2026-12-09", "strategyCode": ce.STRATEGY_CODE, "status": "open", "side": "SELL",
           "isPaper": True, "entryPrice": 5510.0, "quantity": 2, "pnlMultiplier": 10.0, "userStrategyId": "d1",
           "instrumentKey": CON["key"], "marketDataKey": CON["key"], "symbol": "X"}
    store.pos["old"] = old
    monkeypatch.setattr(position_service, "get_stale_open_positions",
                        lambda d: [dict(p) for p in store.pos.values() if p["date"] < d and p["status"] == "open"])
    assert run(cx.time_exit())["closed"] == 1
    assert store.pos["old"]["exitReason"] == "eod_exit" and store.pos["old"]["pnl"] == pytest.approx(200)
