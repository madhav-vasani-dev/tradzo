"""Firebase Cloud Messaging (web push) for Tradzo.

Design rules (from the 15-16 Dec 2026 incidents):
  * Sending never blocks a trading job: `notify_activity` only queues work onto a small
    background pool. A push failure is logged and swallowed.
  * Firestore read budget: only an allow-listed handful of activity types ever trigger a
    lookup, and token / admin lookups are cached in memory.
  * Tokens live in `pushTokens/{sha256(token)}` and are written by the backend only.
"""
from __future__ import annotations

import hashlib
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from config import settings
from services import firebase_service

log = logging.getLogger("tradzo.push")

TOKENS_COLLECTION = "pushTokens"
PREFS_COLLECTION = "notificationPrefs"

TOKEN_TTL_S = 60          # per-user token list cache
ADMIN_TTL_S = 300         # admin uid list cache
DEDUPE_S = 600            # same (uid, type, message) at most once per 10 min
MAX_TOKENS_PER_USER = 10  # oldest are dropped on register

# activity type -> (category, title). Category is a user-facing preference switch.
#   trades : money-relevant events for the user's own deployments
#   alerts : things that need the user's attention (errors, expired broker tokens)
USER_EVENTS: dict[str, tuple[str, str]] = {
    "order_placed": ("trades", "Order placed"),
    "sl_hit": ("trades", "Stop-loss hit"),
    "square_off": ("trades", "Position squared off"),
    "signal": ("trades", "Strategy signal"),
    "day_summary": ("trades", "Day summary"),
    "order_failed": ("alerts", "Order failed"),
    "entry_error": ("alerts", "Entry failed"),
    "exit_error": ("alerts", "Exit failed"),
    "stale_position": ("alerts", "Position needs attention"),
    "token_expired": ("alerts", "Broker session expired"),
    "token_invalid": ("alerts", "Broker token invalid"),
    "broker_disconnected": ("alerts", "Broker disconnected"),
}

# Events that also go to every admin when severity is error (or always, for system types).
ADMIN_ERROR_TYPES = {"entry_error", "exit_error", "order_failed", "stale_position",
                     "token_invalid", "token_expired"}
ADMIN_SYSTEM_TYPES = {"scheduler_problem", "market_data", "checkpoint_late"}

_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="push")
_lock = threading.Lock()
_token_cache: dict[str, tuple[float, list[str]]] = {}
_admin_cache: tuple[float, list[str]] = (0.0, [])
_recent: dict[tuple, float] = {}


# ── Token storage ───────────────────────────────────────────────────────────

def _doc_id(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def register_token(uid: str, token: str, platform: str = "web", user_agent: str = "") -> None:
    db = firebase_service.get_db()
    col = db.collection(TOKENS_COLLECTION)
    col.document(_doc_id(token)).set({
        "uid": uid, "token": token, "platform": platform[:20], "userAgent": user_agent[:200],
        "updatedAt": firebase_service.server_timestamp(),
    }, merge=True)
    # A browser re-registering for another account must not keep the old account's pushes.
    _invalidate(uid)
    _prune_old(uid)


def unregister_token(uid: str, token: str) -> None:
    db = firebase_service.get_db()
    ref = db.collection(TOKENS_COLLECTION).document(_doc_id(token))
    snap = ref.get()
    if snap.exists and (snap.to_dict() or {}).get("uid") == uid:
        ref.delete()
    _invalidate(uid)


def _prune_old(uid: str) -> None:
    from google.cloud.firestore_v1.base_query import FieldFilter
    docs = list(firebase_service.get_db().collection(TOKENS_COLLECTION)
                .where(filter=FieldFilter("uid", "==", uid)).stream())
    if len(docs) <= MAX_TOKENS_PER_USER:
        return
    docs.sort(key=lambda d: str((d.to_dict() or {}).get("updatedAt") or ""))
    for d in docs[: len(docs) - MAX_TOKENS_PER_USER]:
        d.reference.delete()
    _invalidate(uid)


def _invalidate(uid: str) -> None:
    with _lock:
        _token_cache.pop(uid, None)


def get_tokens(uid: str) -> list[str]:
    now = time.time()
    with _lock:
        hit = _token_cache.get(uid)
        if hit and now - hit[0] < TOKEN_TTL_S:
            return hit[1]
    from google.cloud.firestore_v1.base_query import FieldFilter
    docs = (firebase_service.get_db().collection(TOKENS_COLLECTION)
            .where(filter=FieldFilter("uid", "==", uid)).stream())
    tokens = [(d.to_dict() or {}).get("token") for d in docs]
    tokens = [t for t in tokens if t]
    with _lock:
        _token_cache[uid] = (now, tokens)
    return tokens


def get_admin_uids() -> list[str]:
    global _admin_cache
    now = time.time()
    with _lock:
        if now - _admin_cache[0] < ADMIN_TTL_S:
            return _admin_cache[1]
    from google.cloud.firestore_v1.base_query import FieldFilter
    db = firebase_service.get_db()
    uids: set[str] = set()
    for flag in ("isAdmin", "isSuperUser"):
        for d in db.collection("users").where(filter=FieldFilter(flag, "==", True)).stream():
            uids.add(d.id)
    with _lock:
        _admin_cache = (now, sorted(uids))
    return _admin_cache[1]


# ── Preferences ─────────────────────────────────────────────────────────────

DEFAULT_PREFS = {"trades": True, "alerts": True, "admin": True}


def get_prefs(uid: str) -> dict:
    snap = firebase_service.get_db().collection(PREFS_COLLECTION).document(uid).get()
    data = snap.to_dict() if snap.exists else {}
    return {k: bool(data.get(k, v)) for k, v in DEFAULT_PREFS.items()}


def set_prefs(uid: str, prefs: dict) -> dict:
    clean = {k: bool(prefs[k]) for k in DEFAULT_PREFS if k in prefs}
    if clean:
        firebase_service.get_db().collection(PREFS_COLLECTION).document(uid).set(clean, merge=True)
    return get_prefs(uid)


# ── Sending ─────────────────────────────────────────────────────────────────

def _abs(path: str) -> str:
    """Absolute URL under the deployed frontend (it lives under /tradzo/ on GitHub Pages)."""
    if path.startswith("http"):
        return path
    return settings.frontend_base_url.rstrip("/") + "/" + path.lstrip("/")


def send_to_user(uid: str, title: str, body: str, *, link: str = "/dashboard",
                 tag: Optional[str] = None) -> int:
    """Send to every device of `uid`. Returns the number of successful deliveries."""
    from firebase_admin import messaging

    tokens = get_tokens(uid)
    if not tokens:
        return 0
    msg = messaging.MulticastMessage(
        tokens=tokens,
        notification=messaging.Notification(title=title, body=body[:300]),
        data={"link": _abs(link), "tag": tag or ""},
        webpush=messaging.WebpushConfig(
            headers={"Urgency": "high", "TTL": "3600"},
            notification=messaging.WebpushNotification(
                icon=_abs("icons/icon-192x192.png"), badge=_abs("icons/icon-96x96.png"), tag=tag),
            fcm_options=messaging.WebpushFCMOptions(link=_abs(link)),
        ),
    )
    resp = messaging.send_each_for_multicast(msg)
    dead = []
    for tok, r in zip(tokens, resp.responses):
        if r.success:
            continue
        exc = r.exception
        # Unregistered / invalid token: the browser was uninstalled or permission revoked.
        if isinstance(exc, (messaging.UnregisteredError, messaging.SenderIdMismatchError)) or \
                "INVALID_ARGUMENT" in str(exc):
            dead.append(tok)
        else:
            log.warning("FCM send failed for %s: %s", uid, exc)
    for tok in dead:
        try:
            firebase_service.get_db().collection(TOKENS_COLLECTION).document(_doc_id(tok)).delete()
        except Exception:  # noqa: BLE001
            pass
    if dead:
        _invalidate(uid)
    return resp.success_count


def _throttled(uid: str, typ: str, message: str) -> bool:
    key = (uid, typ, message[:120])
    now = time.time()
    with _lock:
        if len(_recent) > 500:
            for k in [k for k, t in _recent.items() if now - t > DEDUPE_S]:
                _recent.pop(k, None)
        if now - _recent.get(key, 0) < DEDUPE_S:
            return True
        _recent[key] = now
    return False


def _recipients(payload: dict) -> list[tuple[str, str]]:
    """[(uid, category)] that should be pushed for this activity payload."""
    typ = payload.get("type") or ""
    severity = payload.get("severity") or "info"
    out: list[tuple[str, str]] = []
    uid = payload.get("userId")
    if typ in USER_EVENTS and uid and uid != "system":
        category = USER_EVENTS[typ][0]
        if category == "trades" or severity in ("error", "warning") or typ in ADMIN_ERROR_TYPES:
            out.append((uid, category))
    is_admin_event = (typ in ADMIN_SYSTEM_TYPES and severity in ("error", "warning")) or \
        (typ in ADMIN_ERROR_TYPES and severity == "error")
    if is_admin_event:
        for admin_uid in get_admin_uids():
            if admin_uid != uid:
                out.append((admin_uid, "admin"))
    return out


def _title_for(payload: dict, category: str) -> str:
    typ = payload.get("type") or ""
    base = USER_EVENTS.get(typ, (None, typ.replace("_", " ").capitalize()))[1]
    if category == "admin":
        who = payload.get("userName")
        base = f"[Admin] {base}" + (f" · {who}" if who else "")
    if payload.get("isPaper"):
        base = f"[Paper] {base}"
    return base


def _deliver(payload: dict) -> None:
    try:
        if not firebase_service.is_ready():
            return
        typ = payload.get("type") or ""
        message = str(payload.get("message") or "")
        for uid, category in _recipients(payload):
            if not get_prefs_cached(uid).get(category, True):
                continue
            if _throttled(uid, typ, message):
                continue
            link = "/admin/control-center" if category == "admin" else "/dashboard"
            send_to_user(uid, _title_for(payload, category), message, link=link,
                         tag=f"{typ}:{payload.get('positionId') or payload.get('strategyId') or ''}")
    except Exception as exc:  # noqa: BLE001 — push must never break trading
        log.warning("Push delivery failed (%s): %s", payload.get("type"), exc)


_prefs_cache: dict[str, tuple[float, dict]] = {}


def get_prefs_cached(uid: str) -> dict:
    now = time.time()
    with _lock:
        hit = _prefs_cache.get(uid)
        if hit and now - hit[0] < TOKEN_TTL_S:
            return hit[1]
    prefs = get_prefs(uid)
    with _lock:
        _prefs_cache[uid] = (now, prefs)
    return prefs


def invalidate_prefs(uid: str) -> None:
    with _lock:
        _prefs_cache.pop(uid, None)


def notify_activity(payload: dict) -> None:
    """Hook called by utils.logger.log_activity. Cheap check inline, work on the pool."""
    typ = payload.get("type") or ""
    if typ not in USER_EVENTS and typ not in ADMIN_SYSTEM_TYPES:
        return
    try:
        _pool.submit(_deliver, dict(payload))
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not queue push (%s): %s", typ, exc)
