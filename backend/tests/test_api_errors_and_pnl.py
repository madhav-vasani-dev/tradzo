"""Unexpected server errors must reach the browser as readable JSON with CORS headers, and the
P&L report must work even before Firestore's composite index exists (15 Dec 2026)."""
from fastapi.testclient import TestClient

import main
from config import settings


def test_unhandled_error_is_json_with_cors_headers():
    @main.app.get("/__boom")
    def boom():
        raise RuntimeError("kaboom")

    origin = settings.cors_origin_list[0]
    client = TestClient(main.app, raise_server_exceptions=False)
    r = client.get("/__boom", headers={"Origin": origin})
    assert r.status_code == 500
    assert "kaboom" in r.json()["detail"]
    assert r.headers.get("access-control-allow-origin") == origin


class _Snap:
    def __init__(self, i, d):
        self.id, self._d = i, d

    def to_dict(self):
        return dict(self._d)


class _Q:
    def __init__(self, rows, filters=(), fail_on_range=True):
        self.rows, self.filters, self.fail = rows, filters, fail_on_range

    def where(self, filter=None):
        return _Q(self.rows, self.filters + ((filter.field_path, filter.op_string, filter.value),), self.fail)

    def stream(self):
        if self.fail and any(op in (">=", "<=") for _, op, _ in self.filters):
            raise RuntimeError("400 The query requires an index")
        return [s for s in self.rows if all(s.to_dict().get(f) == v for f, op, v in self.filters if op == "==")]


def test_pnl_falls_back_when_the_index_is_missing(monkeypatch):
    from routers import execution
    rows = [_Snap("a", {"userId": "u", "date": "2026-12-10", "strategyId": "s1", "status": "squared_off"}),
            _Snap("b", {"userId": "u", "date": "2026-11-01", "strategyId": "s1", "status": "squared_off"}),
            _Snap("c", {"userId": "u", "date": "2026-12-12", "strategyId": "s2", "status": "squared_off"}),
            _Snap("d", {"userId": "x", "date": "2026-12-11", "strategyId": "s1", "status": "squared_off"})]

    class _DB:
        def collection(self, name):
            return _Q(rows)
    monkeypatch.setattr(execution.firebase_service, "get_db", lambda: _DB())
    got = execution._pnl_docs("u", None, "2026-12-01", "2026-12-31")
    assert sorted(s.id for s in got) == ["a", "c"]
    got = execution._pnl_docs("u", "s1", "2026-12-01", "2026-12-31")
    assert [s.id for s in got] == ["a"]
