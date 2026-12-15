"""Crude 12.26 market data with no working Upstox token (15 Dec 2026: Analytics token rejected).

Upstox candle APIs are fetched anonymously; the forming minute's price comes from Kotak."""
import asyncio
from datetime import datetime

import httpx
import pytest
import pytz

from services import crude_ema_market_data as md

IST = pytz.timezone("Asia/Kolkata")


def run(coro):
    return asyncio.run(coro)


def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_candles_fetched_without_a_token(monkeypatch):
    seen = []

    def handler(req):
        seen.append(req.headers.get("authorization"))
        return httpx.Response(200, json={"status": "success", "data": {"candles": [["t", 1, 1, 1, 1, 0, 0]]}})
    monkeypatch.setattr(md, "_optional_token", lambda: pytest.fail("token must not be needed"))

    async def go():
        async with _client(handler) as c:
            return await md._candles_json(c, "https://api.upstox.com/v3/historical-candle/X/minutes/15/a/b")
    body = run(go())
    assert body["data"]["candles"] and seen == [None]


def test_token_used_only_if_upstox_refuses_anonymous(monkeypatch):
    seen = []

    def handler(req):
        auth = req.headers.get("authorization")
        seen.append(auth)
        return httpx.Response(200 if auth else 401, json={"data": {"candles": []}})
    monkeypatch.setattr(md, "_optional_token", lambda: "TOK")

    async def go():
        async with _client(handler) as c:
            return await md._candles_json(c, "https://api.upstox.com/v3/historical-candle/X")
    run(go())
    assert seen == [None, "Bearer TOK"]


def test_timeout_is_retried(monkeypatch):
    calls = []

    def handler(req):
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ReadTimeout("slow", request=req)
        return httpx.Response(200, json={"data": {"candles": []}})

    async def go():
        async with _client(handler) as c:
            return await md._candles_json(c, "https://api.upstox.com/v3/x", tries=2)
    run(go())
    assert len(calls) == 2


def test_timeout_error_message_is_not_empty():
    def handler(req):
        raise httpx.ReadTimeout("", request=req)

    async def go():
        async with _client(handler) as c:
            return await md._candles_json(c, "https://api.upstox.com/v3/x", tries=2)
    with pytest.raises(RuntimeError, match="timed out"):
        run(go())


def test_snapshot_without_token_prices_forming_minute_from_kotak(monkeypatch):
    now = IST.localize(datetime(2026, 12, 15, 18, 14, 59))
    con = {"key": "MCX_FO|576265", "symbol": "CRUDEOILM FUT 18 DEC 26", "expiry": "2026-12-18"}

    async def hist(key, day, force=False):
        return []
    monkeypatch.setattr(md, "history", hist)
    monkeypatch.setattr(md, "_optional_token", lambda: None)

    async def quote(*a, **k):
        raise AssertionError("no token → no Upstox quote call")
    monkeypatch.setattr(md, "fetch_quote", quote)
    rows = []
    for m in range(9 * 60, 18 * 60 + 14):                 # 09:00 … 18:13 complete minutes
        t = IST.localize(datetime(2026, 12, 15, m // 60, m % 60)).isoformat()
        rows.append([t, 7100, 7101, 7099, 7100, 1, 0])
    rows.reverse()                                          # Upstox: newest first

    async def intraday(client, key, tries=2):
        return rows
    monkeypatch.setattr(md, "fetch_intraday_minutes", intraday)

    async def kltp(c):
        return 7123.0
    monkeypatch.setattr(md, "kotak_ltp", kltp)
    monkeypatch.setattr(md.ce, "MIN_HISTORY_CANDLES", 1)
    snap = run(md.snapshot(con, now=now))
    assert snap.ltp == 7123.0 and snap.minutes[-1].close == 7123.0 and not snap.minutes[-1].complete


def test_snapshot_fails_clearly_when_nothing_works(monkeypatch):
    now = IST.localize(datetime(2026, 12, 15, 18, 14, 59))

    async def hist(key, day, force=False):
        return []
    monkeypatch.setattr(md, "history", hist)
    monkeypatch.setattr(md, "_optional_token", lambda: None)

    async def intraday(client, key, tries=2):
        raise RuntimeError("Upstox candles timed out (ReadTimeout)")
    monkeypatch.setattr(md, "fetch_intraday_minutes", intraday)

    async def kltp(c):
        return 0.0
    monkeypatch.setattr(md, "kotak_ltp", kltp)
    with pytest.raises(RuntimeError, match="timed out"):
        run(md.snapshot({"key": "K", "symbol": "S", "expiry": "2026-12-18"}, now=now))


def test_stop_and_exit_ltp_falls_back_to_kotak(monkeypatch):
    con = {"key": "MCX_FO|576265", "symbol": "S", "expiry": "2026-12-18"}
    from services import market_data_service

    async def feed(key):
        return 0.0
    monkeypatch.setattr(market_data_service, "get_option_ltp", feed)

    async def contract(today=None):
        return con
    monkeypatch.setattr(md, "contract", contract)

    async def kltp(c):
        return 7111.0
    monkeypatch.setattr(md, "kotak_ltp", kltp)
    assert run(md.ltp("MCX_FO|576265")) == 7111.0
