"""Push notifications: routing rules and the guarantees that protect trading jobs."""
import time

from services import push_service as ps


def _payload(**kw):
    base = {"type": "order_placed", "message": "Bought 1 lot", "severity": "success",
            "userId": "u1", "userName": "Pratik", "isPaper": False}
    base.update(kw)
    return base


def test_trade_event_goes_to_the_owner_only(monkeypatch):
    monkeypatch.setattr(ps, "get_admin_uids", lambda: ["admin1"])
    assert ps._recipients(_payload()) == [("u1", "trades")]


def test_info_alert_types_without_error_severity_are_not_pushed(monkeypatch):
    monkeypatch.setattr(ps, "get_admin_uids", lambda: ["admin1"])
    assert ps._recipients(_payload(type="entry_error", severity="info")) == [("u1", "alerts")]
    assert ps._recipients(_payload(type="broker_disconnected", severity="info")) == []


def test_entry_error_also_alerts_admins(monkeypatch):
    monkeypatch.setattr(ps, "get_admin_uids", lambda: ["admin1", "u1"])
    got = ps._recipients(_payload(type="entry_error", severity="error"))
    assert ("u1", "alerts") in got and ("admin1", "admin") in got
    assert ("u1", "admin") not in got          # the owner is not told twice


def test_system_events_go_to_admins_without_a_user(monkeypatch):
    monkeypatch.setattr(ps, "get_admin_uids", lambda: ["admin1"])
    got = ps._recipients(_payload(type="scheduler_problem", severity="error", userId=None))
    assert got == [("admin1", "admin")]
    assert ps._recipients(_payload(type="market_data", severity="info", userId=None)) == []


def test_unlisted_types_never_touch_firestore(monkeypatch):
    submitted = []
    monkeypatch.setattr(ps._pool, "submit", lambda *a, **k: submitted.append(a))
    ps.notify_activity(_payload(type="pre_entry_check"))
    ps.notify_activity(_payload(type="deployment_action"))
    assert submitted == []                       # no thread work, no Firestore reads


def test_notify_returns_immediately_and_never_raises(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("pool is gone")
    monkeypatch.setattr(ps._pool, "submit", boom)
    ps.notify_activity(_payload())               # must not propagate into a trading job


def test_delivery_failure_is_swallowed(monkeypatch):
    monkeypatch.setattr(ps.firebase_service, "is_ready", lambda: True)
    monkeypatch.setattr(ps, "get_prefs_cached", lambda uid: {})
    def boom(*a, **k):
        raise RuntimeError("fcm down")
    monkeypatch.setattr(ps, "send_to_user", boom)
    ps._recent.clear()
    ps._deliver(_payload())                      # logs a warning, does not raise


def test_preferences_switch_a_category_off(monkeypatch):
    sent = []
    monkeypatch.setattr(ps.firebase_service, "is_ready", lambda: True)
    monkeypatch.setattr(ps, "get_prefs_cached", lambda uid: {"trades": False, "alerts": True})
    monkeypatch.setattr(ps, "send_to_user", lambda *a, **k: sent.append(a))
    ps._recent.clear()
    ps._deliver(_payload())
    assert sent == []


def test_identical_messages_are_throttled(monkeypatch):
    sent = []
    monkeypatch.setattr(ps.firebase_service, "is_ready", lambda: True)
    monkeypatch.setattr(ps, "get_prefs_cached", lambda uid: {"trades": True})
    monkeypatch.setattr(ps, "send_to_user", lambda *a, **k: sent.append(a))
    ps._recent.clear()
    for _ in range(5):
        ps._deliver(_payload())
    assert len(sent) == 1
    ps._deliver(_payload(message="Bought 2 lots"))
    assert len(sent) == 2


def test_paper_trades_are_labelled():
    assert ps._title_for(_payload(isPaper=True), "trades").startswith("[Paper]")
    assert ps._title_for(_payload(type="entry_error", userName="Pratik"), "admin") == "[Admin] Entry failed · Pratik"


def test_token_lookup_is_cached(monkeypatch):
    calls = []

    class _Q:
        def where(self, **k):
            calls.append(1)
            return self
        def stream(self):
            return []

    class _DB:
        def collection(self, name):
            return _Q()

    monkeypatch.setattr(ps.firebase_service, "get_db", lambda: _DB())
    ps._token_cache.clear()
    for _ in range(30):
        ps.get_tokens("u1")
    assert len(calls) == 1                       # one Firestore query, not one per event
    ps._invalidate("u1")
    ps.get_tokens("u1")
    assert len(calls) == 2
