"""Guards against the 15 Dec 2026 outage: Firestore's daily read quota ran out because hot
paths (price lookups every few seconds) read Firestore on every call."""
import asyncio

from services import live_feed_service as lf
from services import market_data_service as mds


def test_market_data_token_is_cached(monkeypatch):
    calls = []
    monkeypatch.setattr(mds, "_resolve_market_data_token", lambda: calls.append(1) or "tok")
    mds.invalidate_token_cache()
    for _ in range(50):
        assert mds._get_market_data_token() == "tok"
    assert len(calls) == 1
    mds.invalidate_token_cache()               # a broker token / source changed
    mds._get_market_data_token()
    assert len(calls) == 2


def test_missing_token_is_cached_briefly(monkeypatch):
    calls = []
    monkeypatch.setattr(mds, "_resolve_market_data_token", lambda: calls.append(1) or None)
    mds.invalidate_token_cache()
    for _ in range(20):
        assert mds._get_market_data_token() is None
    assert len(calls) == 1                     # not one full account scan per price request


def test_saving_a_broker_token_invalidates_the_cache(monkeypatch):
    from utils import token_store
    from services import firebase_service
    monkeypatch.setattr(firebase_service, "set_broker_token", lambda *a: None)
    monkeypatch.setattr(mds, "_resolve_market_data_token", lambda: "old")
    mds.invalidate_token_cache()
    mds._get_market_data_token()
    monkeypatch.setattr(mds, "_resolve_market_data_token", lambda: "new")
    token_store.save_tokens("acc", {"access_token": "new"})
    assert mds._get_market_data_token() == "new"


def test_live_pnl_reads_positions_once_a_minute_and_skips_small_moves(monkeypatch):
    reads, writes = [], []
    pos = {"id": "p1", "status": "open", "entryPrice": 100.0, "quantity": 10, "instrumentKey": "NSE_FO|1"}
    monkeypatch.setattr(lf, "_open_positions", lambda: reads.append(1) or [dict(pos)])
    prices = iter([90.0, 90.05, 90.08, 80.0])

    async def ltp(p):
        return next(prices)
    monkeypatch.setattr(lf, "_resolve_ltp", ltp)
    monkeypatch.setattr(lf, "_apply_subscriptions", lambda rows: set())
    from services import position_service
    monkeypatch.setattr(position_service, "update_position", lambda pid, upd: writes.append(upd["unrealizedPnl"]))
    lf.refresh_positions_now()
    for _ in range(4):
        asyncio.run(lf.mark_open_positions())
    assert len(reads) == 1                     # one Firestore read, not one per cycle
    assert writes == [100.0, 200.0]            # ₹0.5 and ₹0.8 moves were not written


def test_live_pnl_keeps_the_highest_and_lowest_price(monkeypatch):
    writes = []
    pos = {"id": "p1", "status": "open", "entryPrice": 100.0, "quantity": 10, "instrumentKey": "NSE_FO|1"}
    monkeypatch.setattr(lf, "_open_positions", lambda: [dict(pos)])
    monkeypatch.setattr(lf, "_apply_subscriptions", lambda rows: set())
    monkeypatch.setattr(lf, "_tick_range", {})
    monkeypatch.setattr(lf, "_ltp_cache", {})
    from services import position_service
    monkeypatch.setattr(position_service, "update_position", lambda pid, upd: writes.append(upd))
    lf.refresh_positions_now()

    def cycle(*ticks):
        for price in ticks:
            lf._record_ticks({"NSE_FO|1": price})
        asyncio.run(lf.mark_open_positions())

    cycle(150.0, 90.0)            # first mark: earlier ticks may predate the entry
    cycle(130.0, 70.0, 90.0)      # a spike and a dip between marks, back to the same price
    cycle(90.0)                   # nothing new: no write
    cycle(95.0)                   # price moves inside the range: the range is kept
    assert [(w["lowLtp"], w["highLtp"]) for w in writes] == [(90.0, 90.0), (70.0, 130.0), (70.0, 130.0)]


def test_feed_waits_instead_of_spinning_without_a_token(monkeypatch):
    sleeps = []
    monkeypatch.setattr(lf, "_stopping", False)
    monkeypatch.setattr(lf.settings, "enable_live_feed", True, raising=False)
    monkeypatch.setattr(lf, "_cached_open_positions", lambda: [{"id": "p"}])
    monkeypatch.setattr(lf, "_apply_subscriptions", lambda rows: None)
    monkeypatch.setattr(lf, "_wanted", {"NSE_FO|1"})

    async def no_token():
        return False

    async def fake_sleep(s):
        sleeps.append(s)
        lf._stopping = True                    # stop after the first wait
    monkeypatch.setattr(lf, "_feed_session", no_token)
    monkeypatch.setattr(lf.asyncio, "sleep", fake_sleep)
    asyncio.run(lf.run_upstox_feed())
    assert sleeps == [lf.NO_TOKEN_RETRY_SECONDS]


def test_vwap_reads_only_active_positions_between_15_minute_closes(monkeypatch):
    from datetime import datetime
    from services import vwap_execution as ve, market_data_service, vwap_market_data as md
    full, active = [], []
    monkeypatch.setattr(ve, "_positions_today", lambda d: full.append(d) or [])
    monkeypatch.setattr(ve, "_active_positions_today", lambda d: active.append(d) or [])
    monkeypatch.setattr(ve, "trading_enabled", lambda: True)
    t = md.IST.localize(datetime(2026, 12, 15, 10, 31))          # not a 15-minute close
    asyncio.run(ve.run_checkpoint(t))
    assert active and not full
