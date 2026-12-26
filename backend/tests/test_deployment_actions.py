"""Deployment actions (turn on/off, skip today, no new entries, exit, settings, admin lock),
the entry filter every strategy applies, and the app-wide market-data sources."""
import asyncio
import itertools
from datetime import datetime, timedelta

import pytest

from services import deployment_actions as da
from services import execution_service as ex
from services import firebase_service, market_data_sources as mds, position_service
from utils import logger as activity


# ── a tiny in-memory Firestore ────────────────────────────────────────────────

class _Snap:
    def __init__(self, ref, data):
        self.reference, self.id, self._data = ref, ref.id, data

    @property
    def exists(self):
        return self._data is not None

    def to_dict(self):
        return None if self._data is None else dict(self._data)


class _Doc:
    def __init__(self, db, col, doc_id):
        self.db, self.col, self.id = db, col, doc_id

    def _store(self):
        return self.db.data.setdefault(self.col, {})

    def get(self):
        return _Snap(self, self._store().get(self.id))

    def set(self, data, merge=False):
        cur = self._store().get(self.id) if merge else None
        self._store()[self.id] = {**(cur or {}), **data}

    def update(self, data):
        if self.id not in self._store():
            raise KeyError(self.id)
        self._store()[self.id].update(data)

    def delete(self):
        self._store().pop(self.id, None)


class _Col:
    _ids = itertools.count(1)

    def __init__(self, db, name, filters=()):
        self.db, self.name, self.filters = db, name, filters

    def document(self, doc_id=None):
        return _Doc(self.db, self.name, doc_id or f"auto{next(self._ids)}")

    def where(self, *args, filter=None):
        f = (filter.field_path, filter.op_string, filter.value) if filter is not None else args
        return _Col(self.db, self.name, self.filters + (f,))

    def stream(self):
        for doc_id, data in list(self.db.data.get(self.name, {}).items()):
            if all(data.get(k) == v for k, op, v in self.filters):
                yield _Snap(_Doc(self.db, self.name, doc_id), data)

    get = lambda self: list(self.stream())  # noqa: E731


class _Batch:
    def __init__(self):
        self.ops = []

    def update(self, ref, data):
        self.ops.append((ref, data))

    def commit(self):
        for ref, data in self.ops:
            ref.update(data)


class FakeDB:
    def __init__(self):
        self.data = {}

    def collection(self, name):
        return _Col(self, name)

    def batch(self):
        return _Batch()


TODAY = ex._today()


@pytest.fixture
def env(monkeypatch):
    db = FakeDB()
    monkeypatch.setattr(firebase_service, "get_db", lambda: db)
    logs = []
    monkeypatch.setattr(activity, "log_activity", lambda **k: logs.append(k))
    positions = {}          # dep_id -> list of open positions
    monkeypatch.setattr(position_service, "get_open_positions_for_user_strategy",
                        lambda dep_id, date: list(positions.get(dep_id, [])))
    monkeypatch.setattr(position_service, "get_stale_open_positions", lambda date: [])
    square_offs = []

    async def fake_square_off(dep_id):
        square_offs.append(dep_id)
        if positions.get(dep_id) and positions[dep_id][0].get("stuck"):
            return {"status": "partial", "closed": 0, "skipped": 1}
        positions[dep_id] = []
        db.data["userStrategies"][dep_id]["status"] = "disabled_today"
        return {"status": "disabled_today", "closed": 1, "skipped": 0}

    # Patch the UNLOCKED inner function: the real locking wrapper stays in play, so an action that
    # re-takes the per-deployment lock it already holds hangs here (it did in production, 22 Dec 2026).
    monkeypatch.setattr(ex, "_square_off_single_deployment", fake_square_off)
    db.data["users"] = {"u1": {"username": "Rahul"}, "u2": {"username": "Other"},
                        "adm": {"username": "Admin", "isAdmin": True}}
    db.data["userStrategies"] = {"d1": {"userId": "u1", "strategyId": "s-vwap", "strategyCode": "VWAP_INTRADAY",
                                        "strategyName": "VWAP Intraday", "status": "enabled",
                                        "pausedByAdmin": False, "brokerAccountId": "a1", "brokerName": "kotak",
                                        "multiplier": 1}}
    db.data["brokerAccounts"] = {"a1": {"userId": "u1", "broker": "kotak", "isConnected": True},
                                 "a2": {"userId": "u1", "broker": "upstox", "isConnected": True},
                                 "a3": {"userId": "u2", "broker": "upstox", "isConnected": True}}
    db.data["strategies"] = {"s-vwap": {"supportedBrokers": ["kotak", "jainam"]}}
    return type("Env", (), {"db": db, "logs": logs, "positions": positions, "square_offs": square_offs})


def run(dep, action, who="u1", body=None):
    async def go():
        return await asyncio.wait_for(da.perform(dep, action, da.actor_for(who), body), 5)   # a deadlock fails fast
    return asyncio.run(go())


def dep(env, dep_id="d1"):
    return env.db.data["userStrategies"][dep_id]


# ── permissions & lock ────────────────────────────────────────────────────────

def test_only_owner_or_admin(env):
    with pytest.raises(da.ActionError) as e:
        run("d1", "skip_today", who="u2")
    assert e.value.status == 403
    run("d1", "skip_today", who="adm")
    assert dep(env)["status"] == "disabled_today"


def test_lock_needs_admin_and_reason_and_blocks_user(env):
    with pytest.raises(da.ActionError) as e:
        run("d1", "lock", body={"reason": "x"})
    assert e.value.status == 403
    with pytest.raises(da.ActionError):
        run("d1", "lock", who="adm", body={"reason": "  "})
    run("d1", "lock", who="adm", body={"reason": "Margin shortfall"})
    d = dep(env)
    assert d["status"] == "paused" and d["pausedByAdmin"] is True and d["lockedReason"] == "Margin shortfall"
    # the user can no longer turn it on (the old bug: pause+resume cleared the admin pause)
    for action in ("turn_on", "turn_off", "update_settings", "remove"):
        with pytest.raises(da.ActionError) as e:
            run("d1", action, body={"multiplier": 2})
        assert e.value.status == 423
    assert dep(env)["pausedByAdmin"] is True
    # …but can still exit open positions
    env.positions["d1"] = [{"id": "p1", "status": "open"}]
    run("d1", "exit_now")
    assert env.square_offs == ["d1"]
    run("d1", "unlock", who="adm", body={"turnOn": True})
    d = dep(env)
    assert d["pausedByAdmin"] is False and d["lockedReason"] is None and d["status"] == "enabled"


# ── standing switch ───────────────────────────────────────────────────────────

def test_turn_off_and_on_without_positions(env):
    out = run("d1", "turn_off")
    assert dep(env)["status"] == "paused" and out["deployment"]["actions"][:1] == ["turn_on"]
    run("d1", "turn_on")
    assert dep(env)["status"] == "enabled"


def test_turn_off_with_positions_requires_a_choice(env):
    env.positions["d1"] = [{"id": "p1", "status": "open"}]
    dep(env)["status"] = "trade_active"
    with pytest.raises(da.ActionError) as e:
        run("d1", "turn_off")
    assert e.value.status == 400
    run("d1", "turn_off", body={"openPositions": "after_today"})
    d = dep(env)
    assert d["status"] == "trade_active"            # still managed today: exits keep working
    assert d["offAfterToday"] is True and d["noNewEntriesDate"] == TODAY
    assert firebase_service.entries_blocked_today(d, TODAY)
    view = da.view({**d, "id": "d1"})
    assert "cancel_turn_off" in view["actions"] and "exit_now" in view["actions"]
    run("d1", "cancel_turn_off")
    assert dep(env)["offAfterToday"] is False and dep(env)["noNewEntriesDate"] is None


def test_turn_off_exit_now_keeps_strategy_on_if_a_leg_is_stuck(env):
    env.positions["d1"] = [{"id": "p1", "status": "open", "stuck": True}]
    dep(env)["status"] = "trade_active"
    with pytest.raises(da.ActionError):
        run("d1", "turn_off", body={"openPositions": "exit_now"})
    assert dep(env)["status"] == "trade_active"
    env.positions["d1"] = [{"id": "p1", "status": "open"}]
    run("d1", "turn_off", body={"openPositions": "exit_now"})
    assert dep(env)["status"] == "paused"


def test_remove_only_when_off_and_flat(env):
    with pytest.raises(da.ActionError):
        run("d1", "remove")
    run("d1", "turn_off")
    run("d1", "remove")
    assert dep(env)["status"] == "stopped"


# ── today only ────────────────────────────────────────────────────────────────

def test_skip_today_and_undo(env):
    run("d1", "skip_today")
    assert dep(env)["status"] == "disabled_today"
    assert "undo_skip" in da.view({**dep(env), "id": "d1"})["actions"]
    run("d1", "undo_skip")
    assert dep(env)["status"] == "enabled"


def test_skip_today_refused_with_open_positions(env):
    env.positions["d1"] = [{"id": "p1", "status": "open"}]
    with pytest.raises(da.ActionError):
        run("d1", "skip_today")


def test_no_new_entries_then_allow(env):
    dep(env)["status"] = "trade_active"
    env.positions["d1"] = [{"id": "p1", "status": "open"}]
    assert "no_new_entries" in da.view({**dep(env), "id": "d1"})["actions"]
    run("d1", "no_new_entries")
    assert dep(env)["noNewEntriesDate"] == TODAY and dep(env)["status"] == "trade_active"
    run("d1", "allow_entries")
    assert dep(env)["noNewEntriesDate"] is None


def test_entries_flag_lapses_by_date():
    assert firebase_service.entries_blocked_today({"noNewEntriesDate": "2026-12-14"}, "2026-12-14")
    assert not firebase_service.entries_blocked_today({"noNewEntriesDate": "2026-12-13"}, "2026-12-14")
    assert not firebase_service.entries_blocked_today({}, "2026-12-14")


def test_reset_turns_off_after_today_and_keeps_admin_lock(env):
    env.db.data["userStrategies"].update({
        "d2": {"status": "trade_closed", "offAfterToday": True},
        "d3": {"status": "disabled_today"},
        "d4": {"status": "paused", "pausedByAdmin": True},
    })
    firebase_service.reset_all_strategy_statuses_to_enabled()
    s = env.db.data["userStrategies"]
    assert s["d2"]["status"] == "paused" and s["d2"]["offAfterToday"] is False
    assert s["d3"]["status"] == "enabled"
    assert s["d4"]["status"] == "paused"


def test_vwap_skips_blocked_deployments_for_entries(env, monkeypatch):
    from services import vwap_execution
    deps = [{"id": "x1", "strategyCode": "VWAP_INTRADAY", "status": "enabled"},
            {"id": "x2", "strategyCode": "VWAP_INTRADAY", "status": "enabled", "noNewEntriesDate": TODAY},
            {"id": "x3", "strategyCode": "VWAP_INTRADAY", "status": "enabled", "pausedByAdmin": True}]
    monkeypatch.setattr(firebase_service, "list_deployments_by_status",
                        lambda st: [d for d in deps if d["status"] == st])
    assert [d["id"] for d in vwap_execution._deployments()] == ["x1"]


# ── settings ──────────────────────────────────────────────────────────────────

def test_settings_validation(env):
    with pytest.raises(da.ActionError):
        run("d1", "update_settings", body={"stockMultipliers": {"NOTASTOCK": 1}})
    from strategies import vwap_intraday as vw
    sym = vw.SYMBOLS[0]
    with pytest.raises(da.ActionError):
        run("d1", "update_settings", body={"stockMultipliers": {sym: vw.MAX_STOCK_MULTIPLIER + 1}})
    with pytest.raises(da.ActionError):                      # another user's account
        run("d1", "update_settings", body={"brokerAccountId": "a3"})
    with pytest.raises(da.ActionError):                      # broker the strategy doesn't support
        run("d1", "update_settings", body={"brokerAccountId": "a2"})
    run("d1", "update_settings", body={"stockMultipliers": {sym: 3}})
    assert dep(env)["stockMultipliers"] == {sym: 3}
    assert any(l["type"] == "deployment_action" for l in env.logs)


def test_settings_stock_amounts(env, monkeypatch):
    from strategies import vwap_intraday as vw
    from services import vwap_market_data
    a, b = vw.SYMBOLS[0], vw.SYMBOLS[1]
    monkeypatch.setattr(vwap_market_data, "cached_min_amounts", lambda today=None: {a: {"minAmount": 500}})
    with pytest.raises(da.ActionError):
        run("d1", "update_settings", body={"stockAmounts": {a: 499}})        # below previous close ÷ 5
    with pytest.raises(da.ActionError):
        run("d1", "update_settings", body={"stockAmounts": {a: 0, b: 0}})    # nothing would trade
    with pytest.raises(da.ActionError):
        run("d1", "update_settings", body={"stockAmounts": {"NOTASTOCK": 1000}})
    with pytest.raises(da.ActionError):
        run("d1", "update_settings", body={"stockAmounts": {a: vw.MAX_STOCK_AMOUNT + 1}})
    run("d1", "update_settings", body={"stockAmounts": {a: 12000, b: 0}})
    assert dep(env)["stockAmounts"] == {a: 12000, b: 0} and dep(env)["deployedAmount"] == 12000


def test_cannot_switch_account_with_positions_open(env):
    env.db.data["brokerAccounts"]["a4"] = {"userId": "u1", "broker": "kotak", "isConnected": True}
    env.positions["d1"] = [{"id": "p1", "status": "open"}]
    with pytest.raises(da.ActionError):
        run("d1", "update_settings", body={"brokerAccountId": "a4"})
    env.positions["d1"] = []
    run("d1", "update_settings", body={"brokerAccountId": "a4"})
    assert dep(env)["brokerAccountId"] == "a4" and dep(env)["brokerName"] == "kotak"


# ── market data sources ───────────────────────────────────────────────────────

def _add_source(db, sid, prio, token, **extra):
    db.data.setdefault("marketDataSources", {})[sid] = {"name": sid, "type": "analytics_token", "enabled": True,
                                                         "priority": prio, **extra}
    db.data.setdefault("marketDataSecrets", {})[sid] = {"ciphertext": mds._fernet().encrypt(token.encode()).decode()}


def test_source_priority_health_and_failover(env, monkeypatch):
    from config import settings
    monkeypatch.setattr(settings, "market_data_use_analytics_token", True)     # off by default
    mds.invalidate()
    mds._last_used["id"] = None
    now = mds._now()
    _add_source(env.db, "A", 1, "token-A" * 4)
    _add_source(env.db, "B", 2, "token-B" * 4)
    _add_source(env.db, "C", 0, "token-C" * 4, enabled=False)
    _add_source(env.db, "D", 0, "token-D" * 4, expiresAt=now - timedelta(days=1))
    assert mds.get_token() == ("token-A" * 4, "A")
    # A fails its health check: B takes over and the switch is logged
    env.db.data["marketDataSources"]["A"].update({"lastErrorAt": now, "lastOkAt": now - timedelta(minutes=5)})
    mds.invalidate()
    assert mds.get_token() == ("token-B" * 4, "B")
    assert any(l["type"] == "market_data" and "switched" in l["message"] for l in env.logs)
    # every source failing: still use the top usable one rather than nothing
    env.db.data["marketDataSources"]["B"].update({"lastErrorAt": now})
    mds.invalidate()
    assert mds.get_token()[1] == "A"


def test_market_data_token_prefers_sources_and_respects_fallback_off(env, monkeypatch):
    from services import market_data_service
    from config import settings
    monkeypatch.setattr(settings, "market_data_use_analytics_token", True)     # off by default
    mds.invalidate()
    mds._last_used["id"] = None
    monkeypatch.setattr(firebase_service, "get_market_data_account", lambda: None)
    monkeypatch.setattr(firebase_service, "list_broker_accounts", lambda: [])
    assert market_data_service._get_market_data_token() is None
    _add_source(env.db, "A", 1, "token-A" * 4)
    mds.invalidate()
    assert market_data_service._get_market_data_token() == "token-A" * 4
    env.db.data["marketDataSources"]["A"]["enabled"] = False
    mds.invalidate()
    mds.set_settings(False, "admin")
    called = []
    monkeypatch.setattr(firebase_service, "get_market_data_account", lambda: called.append(1))
    assert market_data_service._get_market_data_token() is None
    assert not called                                         # legacy user-account path skipped


def test_analytics_tokens_are_ignored_by_default(env, monkeypatch):
    """19 Dec 2026: Analytics tokens are not used for live data — a logged-in Upstox account is."""
    from services import market_data_service
    mds.invalidate()
    mds._last_used["id"] = None
    _add_source(env.db, "A", 1, "token-A" * 4)
    assert mds.get_token() == (None, None)
    monkeypatch.setattr(firebase_service, "get_market_data_account", lambda: {"id": "acc1"})
    from utils import token_store
    monkeypatch.setattr(token_store, "get_tokens", lambda _id: {"access_token": "ACCOUNT-TOKEN"})
    monkeypatch.setattr(market_data_service, "_to_dt", lambda v: mds._now() + timedelta(hours=1))
    mds.invalidate()
    assert market_data_service._get_market_data_token() == "ACCOUNT-TOKEN"


def test_public_view_never_contains_the_token(env):
    mds.invalidate()
    _add_source(env.db, "A", 1, "secret-token-value-123456")
    out = mds.public(mds.list_sources()[0])
    assert "secret" not in str(out)


def test_action_gives_up_with_a_message_when_the_deployment_lock_is_stuck(env, monkeypatch):
    """A stuck earlier action must not leave every later one loading forever."""
    monkeypatch.setattr(da, "LOCK_WAIT_SECONDS", 0.05)

    async def go():
        lock = ex._squareoff_lock("d1")
        await lock.acquire()                      # something else holds the deployment
        try:
            with pytest.raises(da.ActionError) as exc:
                await da.perform("d1", "skip_today", da.actor_for("u1"), {})
            assert exc.value.status == 409
        finally:
            lock.release()
        assert (await da.perform("d1", "skip_today", da.actor_for("u1"), {}))["result"] == "skipped_today"
    asyncio.run(go())
