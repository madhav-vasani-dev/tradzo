"""Per-client outgoing IP ("IP pool").

SEBI's static-IP rule: a broker accepts API orders for a client only from the IP that client
whitelisted, and one IP may belong to one client per broker. The server can hold several
public IPs (AWS: secondary private IPs on the network card, each with its own Elastic IP).
An admin assigns one to a user; every broker call made for that user's accounts then leaves
from it. Users without one use the server's default IP.

How a request finds its IP (``RoutingTransport``):
1. an explicit scope (``for_user`` / ``for_account``) — used while logging in, before any
   token exists;
2. otherwise the request's auth header (Upstox ``Authorization: Bearer``, Jainam
   ``authorization``, Kotak ``Authorization`` / ``Auth``): tokens and keys are registered to
   their broker account when the encrypted stores hand them out;
3. otherwise the default IP.

A user with an assigned IP never silently falls back to the default: if that IP is missing on
the server the connection fails with a clear error (the broker would reject the default IP).

Firestore: ``ipPool/{id}`` = {publicIp, privateIp, allocationId, label, notes, status
("free" | "assigned" | "disabled"), assignedUid, assignedUserName, assignedAt, assignedBy,
lastTest {ok, seenIp, error, at}, createdAt, createdBy}. Backend-only.
Broker accounts get ``egressIp`` (public IP they send from) and ``egressIpDedicated`` for
display only — routing always reads the pool.
"""
from __future__ import annotations

import contextlib
import contextvars
import hashlib
import ipaddress
import logging
import threading
import time
from datetime import datetime

import httpx
import pytz

from config import settings

log = logging.getLogger("tradzo.egress")
IST = pytz.timezone("Asia/Kolkata")

POOL = "ipPool"
CHECK_URL = "https://checkip.amazonaws.com"
CACHE_TTL = 300.0           # assignments are re-read at most every 5 min (and on every change)
MISS_RELOAD_GAP = 30.0      # an unknown broker account triggers a re-read at most every 30 s
DEFAULT_IP_TTL = 3600.0


class PoolError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# ── routing state ─────────────────────────────────────────────────────────────

_forced: contextvars.ContextVar[tuple | None] = contextvars.ContextVar("tradzo_egress_forced", default=None)
_secrets: dict[str, str] = {}               # sha256(token/key) -> broker account id
_lock = threading.Lock()
_state: dict = {"loaded_at": None, "refreshing": False, "miss_at": 0.0,
                "acc_user": {}, "user_entry": {}, "entries": []}
_default: dict = {"ip": None, "at": 0.0}


def _h(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def register(account_id: str | None, *values) -> None:
    """Remember that these tokens/keys belong to `account_id` (only ever matched against auth headers)."""
    if not account_id:
        return
    for v in values:
        if isinstance(v, str) and len(v.strip()) >= 16:
            _secrets[_h(v.strip())] = account_id


def register_bundle(account_id: str | None, bundle: dict | None) -> None:
    if bundle:
        register(account_id, *[v for v in bundle.values() if isinstance(v, str)])


def _load() -> None:
    """Read the pool and the account → user map from Firestore (a handful of documents)."""
    from services import firebase_service
    if not firebase_service.is_ready():
        return
    entries = list_entries()
    accounts = firebase_service.list_broker_accounts()
    with _lock:
        _state["entries"] = entries
        _state["user_entry"] = {e["assignedUid"]: e for e in entries
                                if e.get("status") == "assigned" and e.get("assignedUid")}
        _state["acc_user"] = {a["id"]: a.get("userId") for a in accounts}
        _state["loaded_at"] = time.monotonic()


def _refresh_in_background() -> None:
    def run():
        try:
            _load()
        except Exception as exc:  # noqa: BLE001
            log.warning("IP pool refresh failed (keeping the last known assignments): %s", exc)
        finally:
            _state["refreshing"] = False
    _state["refreshing"] = True
    threading.Thread(target=run, name="egress-refresh", daemon=True).start()


def _ensure_loaded() -> None:
    loaded = _state["loaded_at"]
    if loaded is None:
        try:
            _load()                     # first use: must know the assignments before sending
        except Exception as exc:  # noqa: BLE001
            log.error("IP pool could not be loaded: %s", exc)
            # don't retry on every request: try again in the background in ~30 s
            _state["loaded_at"] = time.monotonic() - CACHE_TTL + MISS_RELOAD_GAP
        return
    if time.monotonic() - loaded > CACHE_TTL and not _state["refreshing"]:
        _refresh_in_background()        # serve the current values; never delay an order


def invalidate() -> None:
    """Re-read now (called after every pool change and broker connect)."""
    try:
        _load()
    except Exception as exc:  # noqa: BLE001
        log.error("IP pool reload failed: %s", exc)


def private_ip_for_user(uid: str | None) -> str | None:
    if not uid:
        return None
    _ensure_loaded()
    entry = _state["user_entry"].get(uid)
    return entry.get("privateIp") if entry else None


def private_ip_for_account(account_id: str | None) -> str | None:
    if not account_id:
        return None
    _ensure_loaded()
    if account_id not in _state["acc_user"] and not account_id.startswith("pending-"):
        now = time.monotonic()
        if now - _state["miss_at"] > MISS_RELOAD_GAP:      # a just-connected account
            _state["miss_at"] = now
            invalidate()
    return private_ip_for_user(_state["acc_user"].get(account_id))


@contextlib.contextmanager
def for_user(uid: str | None):
    """Send every broker request inside this block from `uid`'s IP (login flows)."""
    token = _forced.set((private_ip_for_user(uid),))
    try:
        yield
    finally:
        _forced.reset(token)


@contextlib.contextmanager
def for_account(account_id: str | None):
    token = _forced.set((private_ip_for_account(account_id),))
    try:
        yield
    finally:
        _forced.reset(token)


def _pick(request: httpx.Request) -> str | None:
    forced = _forced.get()
    if forced is not None:
        return forced[0]
    for name in ("authorization", "auth"):
        value = request.headers.get(name)
        if not value:
            continue
        value = value.strip()
        if value.lower().startswith("bearer "):
            value = value[7:].strip()
        account_id = _secrets.get(_h(value))
        if account_id:
            return private_ip_for_account(account_id)
    return None


def _make_transport(local_ip: str | None, **kw) -> httpx.AsyncHTTPTransport:
    if local_ip:
        return httpx.AsyncHTTPTransport(local_address=local_ip, **kw)
    return httpx.AsyncHTTPTransport(**kw)


def _friendly_bind_error(local_ip: str, exc: Exception) -> str:
    text = str(exc)
    if "assign requested address" in text.lower() or "errno 99" in text.lower():
        return (f"Outgoing IP {local_ip} is not configured on this server (add it with netplan) — "
                f"request not sent from any other IP")
    return f"Request from outgoing IP {local_ip} failed: {text or type(exc).__name__}"


class RoutingTransport(httpx.AsyncBaseTransport):
    """Sends each request from the outgoing IP of the client it belongs to."""

    def __init__(self, **transport_kwargs):
        self._kw = transport_kwargs
        self._inner: dict[str | None, httpx.AsyncHTTPTransport] = {}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        local_ip = _pick(request)
        transport = self._inner.get(local_ip)
        if transport is None:
            transport = self._inner[local_ip] = _make_transport(local_ip, **self._kw)
        if not local_ip:
            return await transport.handle_async_request(request)
        try:
            return await transport.handle_async_request(request)
        except httpx.ConnectError as exc:
            raise httpx.ConnectError(_friendly_bind_error(local_ip, exc), request=request) from exc

    async def aclose(self) -> None:
        for transport in self._inner.values():
            await transport.aclose()


_TRANSPORT_KEYS = ("verify", "cert", "trust_env", "http1", "http2", "limits")


def async_client(**kwargs) -> httpx.AsyncClient:
    """Drop-in for ``httpx.AsyncClient(...)`` on every per-account broker call."""
    transport_kw = {k: kwargs[k] for k in _TRANSPORT_KEYS if k in kwargs}
    return httpx.AsyncClient(transport=RoutingTransport(**transport_kw), **kwargs)


# ── checks ────────────────────────────────────────────────────────────────────

async def check_ip(private_ip: str | None, timeout: float = 8.0) -> dict:
    """Which public IP the internet sees when we send from `private_ip` (None = default)."""
    try:
        async with httpx.AsyncClient(transport=_make_transport(private_ip), timeout=timeout) as client:
            resp = await client.get(CHECK_URL)
        seen = resp.text.strip()
        ipaddress.ip_address(seen)
        return {"ok": True, "seenIp": seen, "error": None}
    except Exception as exc:  # noqa: BLE001
        msg = _friendly_bind_error(private_ip, exc) if private_ip else (str(exc) or type(exc).__name__)
        return {"ok": False, "seenIp": None, "error": msg}


def configured_default_ip() -> str | None:
    return (str(getattr(settings, "server_public_ip", "") or "").strip()
            or str(getattr(settings, "kotak_expected_static_ip", "") or "").strip() or None)


def default_ip() -> str | None:
    """The server's default public IP: configured, else the last detected value."""
    return configured_default_ip() or _default["ip"]


async def detect_default_ip(force: bool = False) -> str | None:
    if configured_default_ip():
        return configured_default_ip()
    if not force and _default["ip"] and time.monotonic() - _default["at"] < DEFAULT_IP_TTL:
        return _default["ip"]
    res = await check_ip(None)
    if res["ok"]:
        _default.update(ip=res["seenIp"], at=time.monotonic())
    return _default["ip"]


# ── pool CRUD (Firestore) ─────────────────────────────────────────────────────

def _db():
    from services import firebase_service
    return firebase_service.get_db()


def _now() -> datetime:
    return datetime.now(IST)


def _iso(v):
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.isoformat()
    if hasattr(v, "timestamp"):
        return datetime.fromtimestamp(v.timestamp(), IST).isoformat()
    return str(v)


def list_entries() -> list[dict]:
    return [{**(d.to_dict() or {}), "id": d.id} for d in _db().collection(POOL).stream()]


def _get(entry_id: str) -> dict:
    snap = _db().collection(POOL).document(entry_id).get()
    if not snap.exists:
        raise PoolError("IP not found in the pool.", 404)
    return {**(snap.to_dict() or {}), "id": snap.id}


def _valid_ip(value: str, what: str, *, private: bool) -> str:
    try:
        ip = ipaddress.IPv4Address(str(value or "").strip())
    except ValueError:
        raise PoolError(f"{what} '{value}' is not a valid IPv4 address.")
    if private and not ip.is_private:
        raise PoolError(f"{what} {ip} is not a private address (expected e.g. 172.31.x.x).")
    if not private and (ip.is_private or ip.is_loopback or ip.is_reserved):
        raise PoolError(f"{what} {ip} is not a public address.")
    return str(ip)


def add_entry(public_ip: str, private_ip: str, allocation_id: str = "", label: str = "",
              notes: str = "", actor: str = "admin") -> dict:
    pub = _valid_ip(public_ip, "Public IP", private=False)
    prv = _valid_ip(private_ip, "Private IP", private=True)
    if pub == default_ip():
        raise PoolError(f"{pub} is the server's default IP — it is already shared by everyone without "
                        f"a dedicated IP and can't be added to the pool.")
    for e in list_entries():
        if e.get("publicIp") == pub:
            raise PoolError(f"{pub} is already in the pool.", 409)
        if e.get("privateIp") == prv:
            raise PoolError(f"Private IP {prv} is already in the pool.", 409)
    doc = {"publicIp": pub, "privateIp": prv, "allocationId": str(allocation_id or "").strip() or None,
           "label": str(label or "").strip() or None, "notes": str(notes or "").strip() or None,
           "status": "free", "assignedUid": None, "assignedUserName": None, "assignedAt": None,
           "assignedBy": None, "lastTest": None, "createdAt": _now(), "createdBy": actor}
    ref = _db().collection(POOL).document()
    ref.set(doc)
    invalidate()
    return {**doc, "id": ref.id}


def update_entry(entry_id: str, body: dict) -> dict:
    _get(entry_id)
    upd = {k: (str(body[k]).strip() or None) if body[k] is not None else None
           for k in ("label", "notes", "allocationId") if k in body}
    if upd:
        _db().collection(POOL).document(entry_id).set(upd, merge=True)
        invalidate()
    return _get(entry_id)


def set_disabled(entry_id: str, disabled: bool) -> dict:
    e = _get(entry_id)
    if e.get("status") == "assigned":
        raise PoolError("Release this IP from its user before disabling it.", 409)
    _db().collection(POOL).document(entry_id).set({"status": "disabled" if disabled else "free"}, merge=True)
    invalidate()
    return _get(entry_id)


def remove_entry(entry_id: str) -> None:
    e = _get(entry_id)
    if e.get("status") == "assigned":
        raise PoolError("Release this IP from its user before removing it.", 409)
    _db().collection(POOL).document(entry_id).delete()
    invalidate()


def record_test(entry_id: str, result: dict) -> dict:
    e = _get(entry_id)
    ok = bool(result.get("ok")) and result.get("seenIp") == e.get("publicIp")
    error = result.get("error")
    if result.get("ok") and not ok:
        error = (f"Sending from {e.get('privateIp')} shows up as {result.get('seenIp')}, not "
                 f"{e.get('publicIp')} — check the Elastic IP is associated with this private IP.")
    test = {"ok": ok, "seenIp": result.get("seenIp"), "error": error, "at": _now()}
    _db().collection(POOL).document(entry_id).set({"lastTest": test}, merge=True)
    return {**e, "lastTest": test}


async def test_entry(entry_id: str) -> dict:
    e = _get(entry_id)
    return record_test(entry_id, await check_ip(e.get("privateIp")))


def _user(uid: str) -> dict:
    snap = _db().collection("users").document(uid).get()
    if not snap.exists:
        raise PoolError("User not found.", 404)
    return {**(snap.to_dict() or {}), "id": snap.id}


def _user_accounts(uid: str) -> list[dict]:
    from services import firebase_service
    return [a for a in firebase_service.list_broker_accounts() if a.get("userId") == uid]


def _user_label(u: dict) -> str:
    return u.get("username") or u.get("email") or u.get("id") or "User"


def _drop_kotak_sessions(accounts: list[dict]) -> None:
    """Kotak needs the session to come from the order IP: log in again from the new one."""
    from services import kotak_service
    for a in accounts:
        if a.get("broker") == "kotak":
            try:
                kotak_service.drop_session(a["id"])
            except Exception as exc:  # noqa: BLE001
                log.warning("Could not drop Kotak session %s: %s", a["id"], exc)


def assign(entry_id: str, uid: str, actor: str = "admin", move: bool = False) -> dict:
    e = _get(entry_id)
    if e.get("status") == "disabled":
        raise PoolError("This IP is disabled. Enable it first.", 409)
    if e.get("status") == "assigned":
        if e.get("assignedUid") == uid:
            return e
        raise PoolError(f"This IP is already assigned to {e.get('assignedUserName') or e.get('assignedUid')}. "
                        f"Release it first.", 409)
    u = _user(uid)
    current = next((x for x in list_entries() if x.get("status") == "assigned" and x.get("assignedUid") == uid), None)
    if current and not move:
        raise PoolError(f"{_user_label(u)} already has {current.get('publicIp')}. Confirm to move them to "
                        f"{e.get('publicIp')} (the old IP becomes free).", 409)
    if current:
        _db().collection(POOL).document(current["id"]).set(
            {"status": "free", "assignedUid": None, "assignedUserName": None, "assignedAt": None,
             "assignedBy": None}, merge=True)
    _db().collection(POOL).document(entry_id).set(
        {"status": "assigned", "assignedUid": uid, "assignedUserName": _user_label(u), "assignedAt": _now(),
         "assignedBy": actor}, merge=True)
    invalidate()
    accounts = _user_accounts(uid)
    sync_user_accounts(uid, accounts)
    _drop_kotak_sessions(accounts)
    _log("ip_assigned", f"Static IP {e.get('publicIp')} assigned to {_user_label(u)} by {actor}"
         + (f" (moved from {current.get('publicIp')})" if current else "")
         + ". Whitelist it at each broker before the next order.", uid, u)
    return _get(entry_id)


def release(entry_id: str, actor: str = "admin") -> dict:
    e = _get(entry_id)
    if e.get("status") != "assigned":
        return e
    uid = e.get("assignedUid")
    _db().collection(POOL).document(entry_id).set(
        {"status": "free", "assignedUid": None, "assignedUserName": None, "assignedAt": None,
         "assignedBy": None}, merge=True)
    invalidate()
    if uid:
        accounts = _user_accounts(uid)
        sync_user_accounts(uid, accounts)
        _drop_kotak_sessions(accounts)
        _log("ip_released", f"Static IP {e.get('publicIp')} released from {e.get('assignedUserName') or uid} by "
             f"{actor}. Their broker calls now use the shared server IP {default_ip() or ''}.".rstrip(),
             uid, {"username": e.get("assignedUserName")})
    return _get(entry_id)


def _log(kind: str, message: str, uid: str | None, user: dict | None) -> None:
    try:
        from utils import logger as activity
        activity.log_activity(type=kind, message=message, severity="warning", userId=uid,
                              userName=(user or {}).get("username"))
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not log %s: %s", kind, exc)


def _differs(doc: dict, want: dict) -> bool:
    return any(doc.get(k) != v for k, v in want.items())


def sync_user_accounts(uid: str, accounts: list[dict] | None = None, user: dict | None = None) -> int:
    """Write the display fields (egressIp, egressIpDedicated) on the user and their broker accounts.

    Display only (the app shows "your static IP — whitelist this"); routing always reads the pool.
    """
    from services import firebase_service
    entry = _state["user_entry"].get(uid)
    want = {"egressIp": entry.get("publicIp") if entry else default_ip(), "egressIpDedicated": bool(entry)}
    if want["egressIp"] is None and not entry:
        return 0                                    # default IP unknown yet: write nothing
    n = 0
    for a in accounts if accounts is not None else _user_accounts(uid):
        if _differs(a, want):
            firebase_service.update_broker_account(a["id"], want)
            n += 1
    try:
        u = user if user is not None else _user(uid)
        if _differs(u, want):
            _db().collection("users").document(uid).set(want, merge=True)
    except PoolError:
        pass
    return n


def sync_all() -> int:
    from services import firebase_service
    invalidate()
    by_user: dict[str, list] = {}
    for a in firebase_service.list_broker_accounts():
        by_user.setdefault(a.get("userId"), []).append(a)
    users = {d.id: {**(d.to_dict() or {}), "id": d.id} for d in _db().collection("users").stream()}
    n = 0
    for uid in set(users) | {u for u in by_user if u}:
        n += sync_user_accounts(uid, by_user.get(uid, []), users.get(uid) or {})
    return n


def after_connect(uid: str | None, account_id: str | None) -> None:
    """A broker account was just connected: learn it and stamp its display fields."""
    try:
        invalidate()
        if uid:
            sync_user_accounts(uid)
    except Exception as exc:  # noqa: BLE001
        log.warning("IP pool update after connect failed for %s: %s", account_id, exc)


def expected_public_ip(account_id: str | None) -> str | None:
    """The public IP a broker should see for this account: its dedicated IP, else the default."""
    _ensure_loaded()
    entry = _state["user_entry"].get(_state["acc_user"].get(account_id))
    return entry.get("publicIp") if entry else default_ip()


# ── read models: list, conflicts, issues ─────────────────────────────────────

def _effective(acc: dict, user_entry: dict, default: str | None) -> tuple[str, bool]:
    e = user_entry.get(acc.get("userId"))
    return ((e.get("publicIp") if e else (default or "default")), bool(e))


def conflicts(users: list[dict], accounts: list[dict], entries: list[dict], default: str | None) -> list[dict]:
    """Two or more LIVE clients on the same broker sending from the same IP."""
    live = {u["id"] for u in users if u.get("paperTrading", True) is False}
    names = {u["id"]: _user_label(u) for u in users}
    user_entry = {e["assignedUid"]: e for e in entries if e.get("status") == "assigned" and e.get("assignedUid")}
    groups: dict[tuple, set] = {}
    for a in accounts:
        if not a.get("isConnected") or a.get("userId") not in live or a.get("broker") == "delta":
            continue
        ip, _ = _effective(a, user_entry, default)
        groups.setdefault((a.get("broker"), ip), set()).add(a.get("userId"))
    return [{"broker": b, "ip": ip, "userIds": sorted(uids), "users": sorted(names.get(x, x) for x in uids)}
            for (b, ip), uids in sorted(groups.items()) if len(uids) > 1]


def mismatches(accounts: list[dict], entries: list[dict], default: str | None) -> list[dict]:
    """Kotak accounts whose last login came from a different IP than expected."""
    user_entry = {e["assignedUid"]: e for e in entries if e.get("status") == "assigned" and e.get("assignedUid")}
    out = []
    for a in accounts:
        seen = a.get("kotakSeenIp")
        if a.get("broker") != "kotak" or not seen or not a.get("isConnected"):
            continue
        ip, _ = _effective(a, user_entry, default)
        if ip != "default" and seen != ip:
            out.append({"accountId": a["id"], "userId": a.get("userId"), "seenIp": seen, "expectedIp": ip,
                        "label": a.get("displayName") or a.get("brokerAccountId")})
    return out


def public_entry(e: dict) -> dict:
    t = e.get("lastTest") or None
    return {"id": e["id"], "publicIp": e.get("publicIp"), "privateIp": e.get("privateIp"),
            "allocationId": e.get("allocationId"), "label": e.get("label"), "notes": e.get("notes"),
            "status": e.get("status") or "free", "assignedUid": e.get("assignedUid"),
            "assignedUserName": e.get("assignedUserName"), "assignedAt": _iso(e.get("assignedAt")),
            "assignedBy": e.get("assignedBy"), "createdAt": _iso(e.get("createdAt")),
            "lastTest": ({**t, "at": _iso(t.get("at"))} if t else None), "brokerAccounts": []}


def overview() -> dict:
    """Everything the admin IP Pool page shows."""
    from services import firebase_service
    entries = list_entries()
    accounts = firebase_service.list_broker_accounts()
    users = [{**(d.to_dict() or {}), "id": d.id} for d in _db().collection("users").stream()]
    names = {u["id"]: _user_label(u) for u in users}
    live = {u["id"] for u in users if u.get("paperTrading", True) is False}
    default = default_ip()
    rows = {e["id"]: public_entry(e) for e in entries}
    by_uid = {e["assignedUid"]: e["id"] for e in entries if e.get("status") == "assigned" and e.get("assignedUid")}
    shared = []
    for a in accounts:
        item = {"accountId": a["id"], "broker": a.get("broker"), "label": a.get("displayName") or a.get("brokerAccountId"),
                "userId": a.get("userId"), "userName": names.get(a.get("userId"), a.get("userId")),
                "live": a.get("userId") in live, "connected": bool(a.get("isConnected"))}
        if a.get("userId") in by_uid:
            rows[by_uid[a["userId"]]]["brokerAccounts"].append(item)
        elif a.get("broker") != "delta":
            shared.append(item)
    c = conflicts(users, accounts, entries, default)
    m = mismatches(accounts, entries, default)
    failed = [r for r in rows.values() if r["status"] == "assigned" and r["lastTest"] and not r["lastTest"]["ok"]]
    order = {"assigned": 0, "free": 1, "disabled": 2}
    return {
        "defaultIp": default,
        "defaultAccounts": shared,
        "entries": sorted(rows.values(), key=lambda r: (order.get(r["status"], 3), r["publicIp"] or "")),
        "users": sorted([{"id": u["id"], "name": names[u["id"]], "email": u.get("email"), "live": u["id"] in live,
                          "ipEntryId": by_uid.get(u["id"])} for u in users], key=lambda x: x["name"].lower()),
        "conflicts": c, "mismatches": m,
        "summary": {"total": len(entries), "free": sum(1 for e in entries if (e.get("status") or "free") == "free"),
                    "assigned": len(by_uid), "disabled": sum(1 for e in entries if e.get("status") == "disabled"),
                    "problems": len(c) + len(m) + len(failed)},
    }


def issues(users: list[dict], accounts: list[dict]) -> list[dict]:
    """Control Center issues: IP clashes between live clients, wrong login IP, failed IP tests."""
    try:
        entries = list_entries()
    except Exception as exc:  # noqa: BLE001
        log.warning("IP pool unavailable for issues: %s", exc)
        return []
    default = default_ip()
    out = []
    for c in conflicts(users, accounts, entries, default):
        out.append({"level": "error", "scope": "SHARED IP", "title": f"{c['broker'].title()}: {', '.join(c['users'])} "
                    f"all send live orders from {c['ip']}",
                    "detail": "One IP may belong to one client per broker. Assign dedicated IPs in IP Pool.",
                    "link": "ip-pool"})
    for m in mismatches(accounts, entries, default):
        out.append({"level": "error", "scope": "WRONG IP", "userId": m["userId"],
                    "title": f"{m['label']}: Kotak saw {m['seenIp']}, expected {m['expectedIp']}",
                    "detail": "Orders will be rejected until the account logs in from its assigned IP.",
                    "link": "user"})
    for e in entries:
        t = e.get("lastTest") or {}
        if e.get("status") == "assigned" and t and not t.get("ok"):
            out.append({"level": "error", "scope": "IP TEST FAILED", "userId": e.get("assignedUid"),
                        "title": f"{e.get('publicIp')} ({e.get('assignedUserName')}): {t.get('error')}",
                        "detail": "This client's broker calls will fail until the IP works again.", "link": "ip-pool"})
    return out


def user_info(uid: str) -> dict:
    """Static-IP card on the admin user page."""
    entry = next((e for e in list_entries() if e.get("status") == "assigned" and e.get("assignedUid") == uid), None)
    return {"dedicated": bool(entry), "entry": public_entry(entry) if entry else None, "defaultIp": default_ip()}
