"""Crude market data from Kotak first (any connected Kotak account), Upstox only as fallback;
and the Upstox Analytics-token cleaning / error reporting."""
import asyncio
from datetime import date, datetime

import pytest

from services import crude_execution, execution_service as ex, kotak_service as ks, mcx_market_data as mcx
from services import firebase_service as fbs, market_data_sources as mds
from tests.test_crude_strategy import IST, env  # noqa: F401 — the shared simulated-Kotak fixture


def run(coro):
    return asyncio.run(coro)


def _upstox_rows(expiry="2026-10-15", fut_expiry="2026-10-19"):
    rows = [{"instrument_key": "MCX_FO|FUT1", "trading_symbol": "CRUDEOILM OCT FUT", "expiry": fut_expiry,
             "instrument_type": "FUT", "lot_size": 1}]
    for k in (6050, 6100, 6150):
        for opt in ("CE", "PE"):
            rows.append({"instrument_key": f"MCX_FO|U{k}{opt}", "trading_symbol": f"CRUDEOILM {k} {opt} OCT26",
                         "expiry": expiry, "instrument_type": opt, "strike_price": k, "lot_size": 1})
    return rows


@pytest.fixture
def accounts(monkeypatch):
    accs = [{"id": "upA", "broker": "upstox", "isConnected": True},
            {"id": "kBad", "broker": "kotak", "isConnected": True, "lastLoginError": "OTP"},
            {"id": "kOff", "broker": "kotak", "isConnected": False},
            {"id": "kGood", "broker": "kotak", "isConnected": True}]
    monkeypatch.setattr(fbs, "list_broker_accounts", lambda: accs)
    mcx._data_account["id"] = None
    return accs


def _sess(acc_id):
    return ks.KotakSession(account_id=acc_id, access_token="t", ucc="U", auth="A", sid="S",
                           base_url="https://x", created_at=datetime.now(IST).isoformat())


def test_data_handle_prefers_an_already_logged_in_kotak_account(monkeypatch, accounts):
    monkeypatch.setattr(ks, "cached_session", lambda a: _sess(a) if a == "kGood" else None)

    async def no_login(a, **k):
        raise AssertionError("must not log in when a session is already cached")
    monkeypatch.setattr(ks, "ensure_session", no_login)
    h = run(mcx.kotak_data_handle())
    assert ks.KotakSession.from_handle(h).account_id == "kGood"
    assert ks.KotakSession.from_handle(mcx.cached_data_handle()).account_id == "kGood"  # remembered, no login


def test_data_handle_logs_in_skipping_broken_accounts_first(monkeypatch, accounts):
    monkeypatch.setattr(ks, "cached_session", lambda a: None)
    tried = []

    async def login(a, **k):
        tried.append(a)
        return _sess(a)
    monkeypatch.setattr(ks, "ensure_session", login)
    h = run(mcx.kotak_data_handle())
    assert tried == ["kGood"] and ks.KotakSession.from_handle(h).account_id == "kGood"


def test_data_handle_none_without_kotak_accounts(monkeypatch):
    monkeypatch.setattr(fbs, "list_broker_accounts", lambda: [{"id": "u", "broker": "upstox", "isConnected": True}])
    assert run(mcx.kotak_data_handle()) is None


def test_decide_basis_uses_kotak_before_upstox(env, monkeypatch):
    async def upstox_must_not_run(today):
        raise AssertionError("Upstox should only be the fallback")
    monkeypatch.setattr(mcx, "_upstox_decide", upstox_must_not_run)
    d = run(mcx.decide_basis(date(2026, 10, 6), kotak_handle="h"))
    assert d["basis"] and mcx.cached_decision() is d


def test_decide_basis_falls_back_to_upstox_without_kotak(monkeypatch):
    mcx._decision.clear()

    async def no_handle():
        return None
    monkeypatch.setattr(mcx, "kotak_data_handle", no_handle)
    called = []

    async def up(today):
        called.append(today)
        return {"plan": {"gap": False}, "basis": "current", "source": "upstox"}
    monkeypatch.setattr(mcx, "_upstox_decide", up)
    d = run(mcx.decide_basis(date(2026, 10, 6)))
    assert called and d["basis"] == "current"
    mcx._decision.clear()


def test_upstox_view_maps_kotak_contracts_to_upstox_keys(monkeypatch):
    async def rows(force=False):
        return _upstox_rows()
    monkeypatch.setattr(mcx, "upstox_instruments", rows)
    ref = {"source": "kotak", "expiry": "2026-10-15", "fut_expiry": "2026-10-19", "atm_strike": 6100.0,
           "ce_key": "mcx_fo|6100CE", "pe_key": "mcx_fo|6100PE", "ce_ltp": 152.35, "pe_ltp": 140.1,
           "fut_price": 6087.0}
    v = run(mcx.upstox_view_of(ref))
    assert (v["ce_key"], v["pe_key"]) == ("MCX_FO|U6100CE", "MCX_FO|U6100PE")
    assert v["atm_strike"] == 6100.0 and v["ce_ltp"] == 152.35 and v["fut_key"] == "MCX_FO|FUT1"
    assert run(mcx.upstox_view_of({**ref, "atm_strike": 9999.0})) is None


def test_upstox_paper_deployment_trades_the_kotak_strike(env, monkeypatch):
    """No Kotak deployment at all, Upstox paper user: the strike still comes from Kotak data."""
    fake, store = env
    fb = ex.firebase_service
    dep = {"id": "depU", "userId": "u2", "strategyId": "crude-oil-mini-straddle",
           "strategyCode": "CRUDEOILM_STRADDLE", "brokerAccountId": "accU", "brokerName": "upstox",
           "multiplier": 1, "status": "ready"}
    monkeypatch.setattr(fb, "list_deployments_by_status", lambda st: [dep] if st == "ready" else [])
    monkeypatch.setattr(fb, "is_paper_trading", lambda: True)
    monkeypatch.setattr(ex, "_accounts_by_id", lambda: {"accU": {"id": "accU", "broker": "upstox",
                                                                 "isConnected": True}})
    monkeypatch.setattr(ex, "_users_by_id", lambda: {"u2": {"paperTrading": True, "username": "p"}})
    monkeypatch.setattr(fbs, "list_broker_accounts",
                        lambda: [{"id": "accK", "broker": "kotak", "isConnected": True}])
    mcx._data_account["id"] = None

    async def rows(force=False):
        return _upstox_rows()
    monkeypatch.setattr(mcx, "upstox_instruments", rows)

    async def upstox_snap(basis=None, **k):          # Upstox would have picked another strike
        return {"source": "upstox", "expiry": "2026-10-15", "atm_strike": 6050.0, "ce_key": "MCX_FO|U6050CE",
                "pe_key": "MCX_FO|U6050PE", "ce_ltp": 1.0, "pe_ltp": 1.0, "fut_price": 6040.0, "lot_size": 1}
    monkeypatch.setattr(mcx, "upstox_snapshot", upstox_snap)

    now = datetime.now(IST).strftime("%H:%M")
    summary = run(crude_execution.execute_crude_entry(entry=now))
    assert summary["placed"] == 2, (summary, store["logs"][-3:])
    keys = sorted(p["instrumentKey"] for p in store["positions"].values())
    assert keys == ["MCX_FO|U6100CE", "MCX_FO|U6100PE"]
    assert all(p["strike"] == 6100.0 for p in store["positions"].values())


def test_mcx_position_priced_from_kotak_when_upstox_has_no_price(env, monkeypatch):
    fake, _ = env
    mcx._data_account["id"] = "accK"

    async def no_price(key):
        return 0.0
    monkeypatch.setattr(ex.market_data_service, "get_option_ltp", no_price)
    pos = {"instrumentKey": "MCX_FO|U6100CE", "exchange": "MCX", "expiry": "2026-10-15",
           "strike": 6100.0, "optionType": "CE"}
    assert run(ex._position_ltp(pos)) == 152.35


# ── Analytics token ───────────────────────────────────────────────────────────

JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.c2lnbmF0dXJl"


@pytest.mark.parametrize("pasted", [
    JWT, f"Bearer {JWT}", f"  {JWT}\n", f'"{JWT}"', f"{JWT[:10]}​{JWT[10:]}", f" {JWT} ",
])
def test_pasted_token_is_cleaned(pasted):
    assert mds.clean_token(pasted) == JWT


def test_token_shape_check():
    mds._check_token_shape(JWT)
    with pytest.raises(ValueError):
        mds._check_token_shape("abc.def")
    with pytest.raises(ValueError):
        mds._check_token_shape("x" * 40)


def test_upstox_error_is_explained():
    body = '{"status":"error","errors":[{"errorCode":"UDAPI100050","message":"Invalid token used to access API"}]}'
    msg = mds.describe_upstox_error(401, body)
    assert "UDAPI100050" in msg and "Invalid token" in msg and "Generate a new Analytics token" in msg
    assert "Cloudflare" in mds.describe_upstox_error(403, "error code: 1010")
    assert mds.describe_upstox_error(400, "").startswith("HTTP 400")
