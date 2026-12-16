"""VWAP market data with no working Upstox token: candles anonymously, live price from Kotak."""
import asyncio
from datetime import datetime

import httpx
import pytz

from services import vwap_market_data as vmd

IST = pytz.timezone("Asia/Kolkata")


def run(coro):
    return asyncio.run(coro)


def test_candle_request_retried_without_rejected_token():
    seen = []

    def handler(req):
        seen.append(req.headers.get("authorization"))
        ok = req.headers.get("authorization") is None
        return httpx.Response(200 if ok else 401, json={"data": {"candles": []}})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await vmd._get_json(c, f"{vmd.UPSTOX_V3}/historical-candle/intraday/X/minutes/1", "BAD")
    run(go())
    assert seen == ["Bearer BAD", None]


def test_no_token_means_no_auth_header():
    assert "Authorization" not in vmd._headers("")


def test_snapshots_use_kotak_price_when_upstox_quotes_fail(monkeypatch):
    sym = vmd.vw.SYMBOLS[0]
    now = IST.localize(datetime(2026, 12, 16, 9, 44, 59))
    monkeypatch.setattr(vmd, "_token", lambda: "")

    async def quotes(client, token, keys):
        raise RuntimeError("Upstox market-quote/ohlc → HTTP 401")
    monkeypatch.setattr(vmd, "fetch_ohlc_quotes", quotes)
    rows = [[IST.localize(datetime(2026, 12, 16, 9, 15 + m)).isoformat(), 100, 101, 99, 100, 10, 0]
            for m in range(29)]
    rows.reverse()

    async def intraday(client, token, key):
        return rows
    monkeypatch.setattr(vmd, "fetch_intraday_minutes", intraday)

    async def kotak(symbols):
        return {vmd.upstox_key(sym): {"last_price": 104.5}}
    monkeypatch.setattr(vmd, "_kotak_quotes", kotak)
    snaps = run(vmd.snapshots((sym,), now=now))
    assert snaps[sym].ltp == 104.5 and snaps[sym].minutes[-1].close == 104.5
