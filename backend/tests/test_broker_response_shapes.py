"""Broker responses in every shape we've seen or that the docs allow: wrappers, field-name
variants, empty results. The rule throughout: a variant must never turn into a wrong answer,
and an unrecognised positions response must never read as "flat"."""
import asyncio

import pytest

from services import jainam_service, kotak_service as ks


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def kotak(monkeypatch):
    """Route Kotak session/data calls to canned responses: replies[name] = value or exception."""
    replies = {}

    async def session_call(handle, method, path, *, jdata=None, params=None, what="", retry_on_invalid=True):
        r = replies[what]
        if isinstance(r, Exception):
            raise r
        return r

    async def data_call(handle, path, *, params=None, what=""):
        r = replies[what]
        if isinstance(r, Exception):
            raise r
        return r
    monkeypatch.setattr(ks, "_session_call", session_call)
    monkeypatch.setattr(ks, "_data_call", data_call)
    return replies


ROW = {"nOrdNo": "123", "ordSt": "complete", "fldQty": "10", "avgPrc": "101.5", "trdSym": "X", "tok": "11"}


@pytest.mark.parametrize("resp", [
    [ROW], {"data": [ROW]}, {"stat": "Ok", "data": {"data": [ROW]}}, {"data": ROW}, ROW,
])
def test_kotak_order_history_any_wrapper(kotak, resp):
    kotak["Kotak order history"] = resp
    st = ks.normalise_order_state(run(ks.order_history(object(), "123")))
    assert st["status"] == "complete" and st["filled_qty"] == 10 and st["avg_price"] == 101.5


def test_kotak_order_state_long_field_names():
    st = ks.normalise_order_state([{"orderStatus": "rejected", "filledQty": 0, "rejectionReason": "margin"}])
    assert st["status"] == "rejected" and st["message"] == "margin"


def test_kotak_empty_order_book_and_history_are_empty_not_errors(kotak):
    kotak["Kotak order book"] = ks.KotakError("Kotak order book: No Data", code=5203)
    kotak["Kotak order history"] = ks.KotakError("Kotak order history: No Data")
    assert run(ks.order_book(object())) == []
    st = ks.normalise_order_state(run(ks.order_history(object(), "1")))
    assert st["status"] == "unknown" and not st["terminal"]          # never read as filled/closed


def test_kotak_session_errors_still_raise(kotak):
    kotak["Kotak order book"] = ks.KotakError("invalid session", code=1003)
    with pytest.raises(ks.KotakError):
        run(ks.order_book(object()))


def test_kotak_positions_never_read_unknown_or_no_data_as_flat(kotak):
    kotak["Kotak positions"] = ks.KotakError("Kotak positions: No Data", code=5203)
    with pytest.raises(ks.KotakError):
        run(ks.positions(object()))
    kotak["Kotak positions"] = {"stat": "Ok", "something": "else"}
    with pytest.raises(ks.KotakError):
        run(ks.positions(object()))
    kotak["Kotak positions"] = {"stat": "Ok", "data": []}
    assert run(ks.positions(object())) == []
    pos = {"exSeg": "mcx_fo", "tok": "576265", "trdSym": "CRUDEOILM18DEC26FUT", "flBuyQty": "0",
           "flSellQty": "10", "sellAmt": "53210", "multiplier": "1"}
    kotak["Kotak positions"] = {"data": {"data": [pos]}}
    snap = ks.summarise_position_rows(run(ks.positions(object())), "mcx_fo", "576265", "X")
    assert snap["found"] and snap["net_qty"] == -10


def test_kotak_position_long_field_names():
    rows = [{"exchange_segment": "nse_fo", "token": "77", "trading_symbol": "NIFTY", "flBuyQty": "75"}]
    assert ks.summarise_position_rows(rows, "nse_fo", "77", "NIFTY")["net_qty"] == 75


@pytest.mark.parametrize("resp", [{"nOrdNo": "9"}, {"data": {"nOrdNo": "9"}}, {"stat": "Ok", "orderNo": "9"}])
def test_kotak_place_order_number_any_shape(kotak, resp):
    kotak["Kotak place order"] = resp
    no = run(ks.place_order(object(), segment="nse_fo", trading_symbol="X", side="SELL", quantity=75,
                            order_type="L", price=10.0))
    assert no == "9"


def test_kotak_place_order_without_number_raises(kotak):
    kotak["Kotak place order"] = {"stat": "Ok"}
    with pytest.raises(ks.KotakError):
        run(ks.place_order(object(), segment="nse_fo", trading_symbol="X", side="SELL", quantity=75,
                           order_type="L", price=10.0))


@pytest.mark.parametrize("resp", [
    [{"exchange": "mcx_fo", "exchange_token": "576265", "ltp": "5321"}],
    {"data": [{"exSeg": "mcx_fo", "tk": "576265", "lp": "5321"}]},
    {"data": {"data": [{"exchange": "MCX_FO", "exchange_token": "576265", "last_traded_price": "5321"}]}},
])
def test_kotak_quotes_any_shape(kotak, resp):
    kotak["Kotak quotes"] = resp
    assert run(ks.quotes_ltp(object(), ["mcx_fo|576265"])) == {"mcx_fo|576265": 5321.0}


@pytest.mark.parametrize("resp", [
    {"data": {"expiries": ["2027-01-15", "2026-12-16"]}},
    {"expiries": ["2027-01-15", "2026-12-16"]},
    ["2027-01-15", "2026-12-16"],
    {"data": [{"expiry": "2027-01-15"}, {"expiry": "2026-12-16"}]},
])
def test_kotak_expiries_any_shape(kotak, resp):
    kotak["Kotak expiries"] = resp
    assert run(ks.expiries(object(), "CRUDEOILM", "mcx_fo")) == ["2026-12-16", "2027-01-15"]


def test_kotak_expiries_sorted_by_date_not_text(kotak):
    kotak["Kotak expiries"] = {"expiries": ["16-Jan-2027", "16-Dec-2026", "09-Dec-2026"]}
    assert run(ks.expiries(object(), "CRUDEOILM", "mcx_fo")) == ["09-Dec-2026", "16-Dec-2026", "16-Jan-2027"]


# ── Jainam ────────────────────────────────────────────────────────────────────

class _Resp:
    def __init__(self, body, status=200):
        self._body, self.status_code, self.content, self.text = body, status, b"x", str(body)

    def json(self):
        return self._body


class _Client:
    def __init__(self, body):
        self.body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, *a, **k):
        return _Resp(self.body)


def _jainam(monkeypatch, body):
    monkeypatch.setattr(jainam_service.httpx, "AsyncClient", lambda *a, **k: _Client(body))


@pytest.mark.parametrize("result", [[{"OrderStatus": "Filled"}], {"OrderStatus": "Filled"},
                                    {"orderList": [{"OrderStatus": "Filled"}]}])
def test_jainam_order_history_always_a_list(monkeypatch, result):
    _jainam(monkeypatch, {"type": "success", "result": result})
    assert run(jainam_service.get_order_history("t", "1")) == [{"OrderStatus": "Filled"}]


def test_jainam_positions_unknown_shape_is_an_error(monkeypatch):
    _jainam(monkeypatch, {"type": "success", "result": {"positionList": [{"Quantity": "-50"}]}})
    assert run(jainam_service.get_positions("t")) == [{"Quantity": "-50"}]
    _jainam(monkeypatch, {"type": "success", "result": {"positionList": []}})
    assert run(jainam_service.get_positions("t")) == []
    _jainam(monkeypatch, {"type": "success", "result": {"weird": 1}})
    with pytest.raises(RuntimeError):
        run(jainam_service.get_positions("t"))
