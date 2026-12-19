"""IP pool: per-client outgoing IP routing, pool rules, clash detection."""
import asyncio
import time

import httpx
import pytest

from services import egress


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    egress._secrets.clear()
    monkeypatch.setattr(egress, "_state", {"loaded_at": time.monotonic(), "refreshing": False, "miss_at": time.monotonic(),
                                           "acc_user": {}, "user_entry": {}, "entries": []})
    monkeypatch.setattr(egress, "_default", {"ip": "15.206.215.21", "at": time.monotonic()})
    monkeypatch.setattr(egress.settings, "server_public_ip", "", raising=False)
    monkeypatch.setattr(egress.settings, "kotak_expected_static_ip", "", raising=False)
    yield
    egress._secrets.clear()


def assign_state(acc_user, user_ip):
    egress._state["acc_user"] = dict(acc_user)
    egress._state["user_entry"] = {u: {"privateIp": ip, "publicIp": "13.0.0." + ip.split(".")[-1]}
                                   for u, ip in user_ip.items()}


def req(headers):
    return httpx.Request("GET", "https://api.upstox.com/v2/order", headers=headers)


# ── routing ───────────────────────────────────────────────────────────────────

def test_routes_by_auth_header():
    assign_state({"accA": "alice", "accB": "bob"}, {"alice": "172.31.5.10"})
    egress.register("accA", "upstox-token-of-alice-123456")
    egress.register("accB", "upstox-token-of-bob-1234567")
    assert egress._pick(req({"Authorization": "Bearer upstox-token-of-alice-123456"})) == "172.31.5.10"
    assert egress._pick(req({"authorization": "upstox-token-of-alice-123456"})) == "172.31.5.10"   # Jainam style
    assert egress._pick(req({"Auth": "upstox-token-of-alice-123456"})) == "172.31.5.10"            # Kotak session
    assert egress._pick(req({"Authorization": "Bearer upstox-token-of-bob-1234567"})) is None     # no IP: default
    assert egress._pick(req({"Authorization": "Bearer unknown-token-000000000"})) is None
    assert egress._pick(req({})) is None


def test_short_values_never_registered():
    egress.register("accA", "123456", "", None, "x" * 15)
    assert egress._secrets == {}


def test_scope_overrides_headers():
    assign_state({"accA": "alice"}, {"alice": "172.31.5.10", "carol": "172.31.5.11"})
    egress.register("accA", "upstox-token-of-alice-123456")
    with egress.for_user("carol"):
        assert egress._pick(req({"Authorization": "Bearer upstox-token-of-alice-123456"})) == "172.31.5.11"
    with egress.for_user("dave"):            # no dedicated IP: explicitly the default
        assert egress._pick(req({"Authorization": "Bearer upstox-token-of-alice-123456"})) is None
    with egress.for_account("accA"):
        assert egress._pick(req({})) == "172.31.5.10"
    assert egress._pick(req({})) is None     # scope ended


def test_async_client_sends_from_the_clients_ip(monkeypatch):
    assign_state({"accA": "alice"}, {"alice": "172.31.5.10"})
    egress.register("accA", "kotak-access-token-alice-xyz")
    made = []

    def fake_transport(local_ip, **kw):
        made.append((local_ip, kw))
        return httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": True}))
    monkeypatch.setattr(egress, "_make_transport", fake_transport)

    async def go():
        async with egress.async_client(timeout=5, verify=True) as c:
            r1 = await c.get("https://x.test/a", headers={"Authorization": "kotak-access-token-alice-xyz"})
            r2 = await c.get("https://x.test/b")
            r3 = await c.get("https://x.test/c", headers={"Authorization": "kotak-access-token-alice-xyz"})
        return r1.status_code, r2.status_code, r3.status_code
    assert run(go()) == (200, 200, 200)
    assert made == [("172.31.5.10", {"verify": True}), (None, {"verify": True})]   # one transport per IP


def test_missing_ip_on_server_fails_clearly(monkeypatch):
    assign_state({"accA": "alice"}, {"alice": "172.31.5.10"})
    egress.register("accA", "upstox-token-of-alice-123456")

    def boom(request):
        raise httpx.ConnectError("[Errno 99] Cannot assign requested address", request=request)
    monkeypatch.setattr(egress, "_make_transport", lambda ip, **kw: httpx.MockTransport(boom))

    async def go():
        async with egress.async_client() as c:
            await c.get("https://x.test/", headers={"Authorization": "Bearer upstox-token-of-alice-123456"})
    with pytest.raises(httpx.ConnectError) as ei:
        run(go())
    assert "172.31.5.10 is not configured on this server" in str(ei.value)


def test_real_socket_binds_to_local_address():
    """local_address really reaches the socket: bind to 127.0.0.1 and talk to a local server."""
    async def go():
        peers = []

        async def handle(reader, writer):
            peers.append(writer.get_extra_info("peername")[0])
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            await writer.drain()
            writer.close()
        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        egress._state["acc_user"] = {"accA": "alice"}
        egress._state["user_entry"] = {"alice": {"privateIp": "127.0.0.1", "publicIp": "13.0.0.1"}}
        egress.register("accA", "local-test-token-1234567890")
        async with egress.async_client(trust_env=False, timeout=5) as c:
            r = await c.get(f"http://127.0.0.1:{port}/", headers={"Authorization": "local-test-token-1234567890"})
        server.close()
        await server.wait_closed()
        return r.text, peers
    text, peers = run(go())
    assert text == "ok" and peers == ["127.0.0.1"]


def test_expected_public_ip():
    assign_state({"accA": "alice", "accB": "bob"}, {"alice": "172.31.5.10"})
    assert egress.expected_public_ip("accA") == "13.0.0.10"
    assert egress.expected_public_ip("accB") == "15.206.215.21"


def test_stores_register_their_secrets(monkeypatch):
    from services import firebase_service
    from utils import credentials_store, token_store
    monkeypatch.setattr(firebase_service, "set_broker_token", lambda *a: None)
    monkeypatch.setattr(firebase_service, "set_broker_credentials", lambda *a: None)
    token_store.save_tokens("accU", {"access_token": "upstox-access-token-abcdef", "broker": "upstox"})
    credentials_store.save_credentials("accK", {"accessToken": "kotak-neo-api-token-abcdef", "mpin": "1234"})
    assert egress._secrets[egress._h("upstox-access-token-abcdef")] == "accU"
    assert egress._secrets[egress._h("kotak-neo-api-token-abcdef")] == "accK"


# ── pool rules (fake Firestore) ───────────────────────────────────────────────

class FakeSnap:
    def __init__(self, id_, data):
        self.id, self._d = id_, data

    @property
    def exists(self):
        return self._d is not None

    def to_dict(self):
        return dict(self._d) if self._d is not None else None


class FakeDoc:
    def __init__(self, store, col, id_):
        self.store, self.col, self.id = store, col, id_

    def get(self):
        return FakeSnap(self.id, self.store.setdefault(self.col, {}).get(self.id))

    def set(self, data, merge=False):
        c = self.store.setdefault(self.col, {})
        c[self.id] = {**(c.get(self.id) or {}), **data} if merge else dict(data)

    def delete(self):
        self.store.setdefault(self.col, {}).pop(self.id, None)


class FakeCol:
    def __init__(self, store, name):
        self.store, self.name = store, name

    def document(self, id_=None):
        if id_ is None:
            self.store["_seq"] = self.store.get("_seq", 0) + 1
            id_ = f"ip{self.store['_seq']}"
        return FakeDoc(self.store, self.name, id_)

    def stream(self):
        return [FakeSnap(k, v) for k, v in self.store.setdefault(self.name, {}).items()]


class FakeDb:
    def __init__(self):
        self.store = {}

    def collection(self, name):
        return FakeCol(self.store, name)


@pytest.fixture
def pool(monkeypatch):
    from services import firebase_service, kotak_service
    db = FakeDb()
    db.store["users"] = {"alice": {"username": "Alice", "paperTrading": False},
                         "bob": {"username": "Bob", "paperTrading": False},
                         "pat": {"username": "Pat", "paperTrading": True}}
    db.store["brokerAccounts"] = {
        "kA": {"userId": "alice", "broker": "kotak", "isConnected": True, "kotakSeenIp": "15.206.215.21"},
        "uA": {"userId": "alice", "broker": "upstox", "isConnected": True},
        "kB": {"userId": "bob", "broker": "kotak", "isConnected": True},
        "kP": {"userId": "pat", "broker": "kotak", "isConnected": True},
    }
    monkeypatch.setattr(firebase_service, "get_db", lambda: db)
    monkeypatch.setattr(firebase_service, "is_ready", lambda: True)
    monkeypatch.setattr(firebase_service, "list_broker_accounts",
                        lambda: [{**v, "id": k} for k, v in db.store["brokerAccounts"].items()])
    monkeypatch.setattr(firebase_service, "update_broker_account",
                        lambda i, d: db.store["brokerAccounts"][i].update(d))
    dropped = []
    monkeypatch.setattr(kotak_service, "drop_session", lambda i: dropped.append(i))
    logs = []
    monkeypatch.setattr(egress, "_log", lambda kind, msg, uid, user: logs.append((kind, uid, msg)))
    egress._state["loaded_at"] = None
    return db, dropped, logs


def test_add_validates(pool):
    with pytest.raises(egress.PoolError):
        egress.add_entry("13.200.1.1", "13.200.1.2")          # private IP must be private
    with pytest.raises(egress.PoolError):
        egress.add_entry("172.31.1.1", "172.31.1.2")          # public IP must be public
    with pytest.raises(egress.PoolError):
        egress.add_entry("15.206.215.21", "172.31.1.2")       # the default IP is not poolable
    e = egress.add_entry("13.200.1.1", "172.31.1.1", label="client A")
    assert e["status"] == "free"
    with pytest.raises(egress.PoolError) as ei:
        egress.add_entry("13.200.1.1", "172.31.1.9")
    assert ei.value.status == 409


def test_assign_move_release(pool):
    db, dropped, logs = pool
    a = egress.add_entry("13.200.1.1", "172.31.1.1")
    b = egress.add_entry("13.200.1.2", "172.31.1.2")
    egress.assign(a["id"], "alice")
    accs = db.store["brokerAccounts"]
    assert accs["kA"]["egressIp"] == "13.200.1.1" and accs["kA"]["egressIpDedicated"] is True
    assert accs["uA"]["egressIp"] == "13.200.1.1"
    assert db.store["users"]["alice"]["egressIp"] == "13.200.1.1"     # shown in the connect dialog
    assert dropped == ["kA"]                                   # Kotak logs in again from the new IP
    assert egress.private_ip_for_account("uA") == "172.31.1.1"
    with pytest.raises(egress.PoolError):
        egress.assign(a["id"], "bob")                          # taken
    with pytest.raises(egress.PoolError):
        egress.assign(b["id"], "alice")                        # already has one: needs move
    egress.assign(b["id"], "alice", move=True)
    assert db.store["ipPool"][a["id"]]["status"] == "free"
    assert egress.private_ip_for_account("kA") == "172.31.1.2"
    with pytest.raises(egress.PoolError):
        egress.set_disabled(b["id"], True)                     # assigned: release first
    with pytest.raises(egress.PoolError):
        egress.remove_entry(b["id"])
    egress.release(b["id"])
    assert accs["kA"]["egressIp"] == "15.206.215.21" and accs["kA"]["egressIpDedicated"] is False
    assert db.store["users"]["alice"]["egressIpDedicated"] is False
    assert egress.private_ip_for_account("kA") is None
    assert [k for k, _, _ in logs] == ["ip_assigned", "ip_assigned", "ip_released"]
    egress.set_disabled(a["id"], True)
    with pytest.raises(egress.PoolError):
        egress.assign(a["id"], "bob")                          # disabled
    egress.remove_entry(a["id"])
    assert a["id"] not in db.store["ipPool"]


def test_test_result_must_match_public_ip(pool):
    e = egress.add_entry("13.200.1.1", "172.31.1.1")
    ok = egress.record_test(e["id"], {"ok": True, "seenIp": "13.200.1.1"})
    assert ok["lastTest"]["ok"] is True
    bad = egress.record_test(e["id"], {"ok": True, "seenIp": "15.206.215.21"})
    assert bad["lastTest"]["ok"] is False and "not 13.200.1.1" in bad["lastTest"]["error"]


def test_clashes_and_issues(pool):
    db, _, _ = pool
    users = [{**v, "id": k} for k, v in db.store["users"].items()]
    accounts = [{**v, "id": k} for k, v in db.store["brokerAccounts"].items()]
    # Alice and Bob are live Kotak clients on the shared IP; Pat is paper (ignored).
    c = egress.conflicts(users, accounts, [], "15.206.215.21")
    assert c == [{"broker": "kotak", "ip": "15.206.215.21", "userIds": ["alice", "bob"], "users": ["Alice", "Bob"]}]
    e = egress.add_entry("13.200.1.1", "172.31.1.1")
    egress.assign(e["id"], "alice")
    accounts = [{**v, "id": k} for k, v in db.store["brokerAccounts"].items()]
    entries = egress.list_entries()
    assert egress.conflicts(users, accounts, entries, "15.206.215.21") == []
    m = egress.mismatches(accounts, entries, "15.206.215.21")      # Alice's Kotak last login came from the old IP
    assert [(x["accountId"], x["seenIp"], x["expectedIp"]) for x in m] == [("kA", "15.206.215.21", "13.200.1.1")]
    kinds = [i["scope"] for i in egress.issues(users, accounts)]
    assert kinds == ["WRONG IP"]


def test_overview(pool):
    e = egress.add_entry("13.200.1.1", "172.31.1.1")
    egress.assign(e["id"], "alice")
    ov = egress.overview()
    assert ov["defaultIp"] == "15.206.215.21"
    assert ov["summary"]["assigned"] == 1 and ov["summary"]["total"] == 1
    row = ov["entries"][0]
    assert row["assignedUserName"] == "Alice" and {a["accountId"] for a in row["brokerAccounts"]} == {"kA", "uA"}
    assert {a["accountId"] for a in ov["defaultAccounts"]} == {"kB", "kP"}
    assert next(u for u in ov["users"] if u["id"] == "alice")["ipEntryId"] == e["id"]


def test_kotak_session_registers_and_drops(monkeypatch):
    from services import kotak_service as ks
    from utils import token_store
    sess = ks.KotakSession(account_id="accK", access_token="kotak-neo-api-token-zzzzzz", ucc="AB1",
                           auth="kotak-session-auth-jwt-zzzzzz", sid="S", base_url="https://e21.kotaksecurities.com",
                           created_at="2026-12-19T09:00:00+05:30")
    monkeypatch.setattr(ks, "cached_session", lambda a: None)
    ks._session_from(sess.to_handle())
    assert egress._secrets[egress._h("kotak-session-auth-jwt-zzzzzz")] == "accK"
    store = {"accK": {"broker": "kotak", "session": sess.to_handle(), "access_token": sess.to_handle()}}
    monkeypatch.setattr(token_store, "get_tokens", lambda a: store.get(a))
    monkeypatch.setattr(token_store, "save_tokens", lambda a, t: store.__setitem__(a, t))
    ks.drop_session("accK")
    assert store["accK"] == {"broker": "kotak"}


def test_sync_all_stamps_users_without_accounts(pool):
    db, _, _ = pool
    db.store["users"]["newbie"] = {"username": "New"}
    egress.sync_all()
    assert db.store["users"]["newbie"]["egressIp"] == "15.206.215.21"
    assert db.store["brokerAccounts"]["kB"]["egressIp"] == "15.206.215.21"
    before = dict(db.store["users"]["newbie"])
    assert egress.sync_all() == 0 and db.store["users"]["newbie"] == before      # no rewrites when unchanged
