"""Regression: 15 Dec 2026 — Kotak returned a 40-strike CRUDEOILM chain topping out at 5400 with
futures at 7101, and the engine sold the 5400 CE/PE. ATM must always come from strikes that cover
the futures price, and a broker rejection must not be retried."""
import asyncio
from datetime import date

import pytest

from services import kotak_service as ks, mcx_market_data as mcx, order_service


def run(coro):
    return asyncio.run(coro)


def test_atm_is_futures_rounded_to_50():
    assert mcx.atm_strike(7101.0) == 7100.0
    assert mcx.atm_strike(7124.9) == 7100.0
    assert mcx.atm_strike(7125.0) == 7100.0          # exact tie -> lower strike
    assert mcx.atm_strike(7125.1) == 7150.0
    assert mcx.atm_strike(7074.0) == 7050.0
    assert mcx.atm_strike(7076.0) == 7100.0


def test_nearest_strike_never_substitutes():
    low_window = [float(k) for k in range(3450, 5401, 50)]          # 40 strikes, 3450–5400
    with pytest.raises(mcx.StrikeOutOfRange):
        mcx.nearest_strike(7101.0, low_window)
    with pytest.raises(mcx.StrikeOutOfRange):                       # 7150 missing: no fallback to 7100
        mcx.nearest_strike(7160.0, [7000.0, 7050.0, 7100.0])
    assert mcx.nearest_strike(7101.0, [7050.0, 7100.0, 7150.0]) == 7100.0


class ChainKotak:
    """count=40 returns the LOWEST 40 strikes (what Kotak did); a wide count returns all of them."""

    def __init__(self, wide_ok=True):
        self.counts = []
        self.wide_ok = wide_ok

    async def expiries(self, handle, underlying, exchange, instrument_type="option"):
        return ["2026-12-16", "2027-01-15"] if instrument_type == "option" else ["2026-12-18", "2027-01-19"]

    async def option_chain(self, handle, *, exchange, underlying, expiry=None, instrument_type="option", count=40):
        if instrument_type == "fut":
            return {"fut": [
                {"inst": {"neoSymbol": "mcx_fo|900", "symbol": "CRUDEOILM18DEC26FUT", "expiryDt": "18-DEC-2026"},
                 "quote": {"ltp": "7101.00"}},
                {"inst": {"neoSymbol": "mcx_fo|901", "symbol": "CRUDEOILM19JAN27FUT", "expiryDt": "19-JAN-2027"},
                 "quote": {"ltp": "7150.00"}}]}
        self.counts.append(count)
        allk = list(range(3450, 11001, 50))                              # 151 strikes
        if count > 40 and not self.wide_ok:
            raise ks.KotakError("count too large")
        ks_ = allk[:count] if count <= 40 else allk
        rows = {"call": [], "put": [], "common_data": {"mktLot": "1", "multiplier": "10"}}
        for k in ks_:
            for side, opt in (("call", "CE"), ("put", "PE")):
                sym = f"CRUDEOILM16DEC26{k}{opt}"
                rows[side].append({"instrument": {"neoSymbol": f"mcx_fo|{k}{opt}", "symbol": sym,
                                                  "optionType": opt, "strikePrice": str(k)},
                                   "quote": {"ltp": "200.0"}})
        return rows


@pytest.fixture
def chain(monkeypatch):
    fake = ChainKotak()
    for name in ("expiries", "option_chain"):
        monkeypatch.setattr(ks, name, getattr(fake, name))
    return fake


def test_kotak_snapshot_refetches_full_chain(chain):
    snap = run(mcx.kotak_snapshot(object(), today=date(2026, 12, 15)))
    assert snap["atm_strike"] == 7100.0
    assert snap["ce_symbol"] == "CRUDEOILM16DEC267100CE"
    assert chain.counts == [40, mcx.KOTAK_WIDE_CHAIN_COUNT]


def test_kotak_snapshot_refuses_when_chain_never_covers(chain):
    chain.wide_ok = False
    with pytest.raises(mcx.StrikeOutOfRange):
        run(mcx.kotak_snapshot(object(), today=date(2026, 12, 15)))


def test_option_legs_refetches_full_chain(chain):
    legs = run(ks.option_legs(object(), exchange="mcx_fo", underlying="CRUDEOILM", expiry="2026-12-16",
                              strike=7100))
    assert legs["CE"]["symbol"] == "CRUDEOILM16DEC267100CE"
    assert chain.counts == [40, ks.WIDE_CHAIN_COUNT]


def test_rejection_is_not_retried(monkeypatch):
    submits = []

    async def submit(token, key, qty, side, price, tag, broker, exchange, *rest, **kw):
        submits.append(price)
        return f"OID{len(submits)}"

    async def terminal(token, oid, broker, timeout):
        return {"terminal": True, "status": "rejected", "filled_qty": 0, "avg_price": 0.0,
                "message": "MCX API orders are not allowed"}

    monkeypatch.setattr(order_service, "_submit_limit", submit)
    monkeypatch.setattr(order_service, "_await_terminal", terminal)
    with pytest.raises(order_service.OrderNotFilled) as ei:
        run(order_service._place_protected(access_token="t", instrument_key="mcx_fo|1|X", quantity=50,
                                           side="SELL", tag="e", ltp=200.0, broker="kotak", exchange="MCX"))
    assert len(submits) == 1
    assert "MCX API orders are not allowed" in str(ei.value)
