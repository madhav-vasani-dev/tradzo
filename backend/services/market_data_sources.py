"""Market-data sources: the Upstox tokens that feed prices, candles and signals for the whole app.

Admins keep an ordered list of sources in Firestore (`marketDataSources`):
  - "analytics_token": an Upstox Analytics Token (read-only, valid 1 year). The token itself is
    Fernet-encrypted in `marketDataSecrets/{id}`, which the browser can never read.
  - "upstox_account": a connected Upstox broker account whose daily OAuth token is used.

`get_token()` returns the token of the highest-priority source that is enabled, not expired and
healthy. A health job (every few minutes in market hours) tests each source with one quote call
and records the result, so a dead source is skipped and the next one takes over automatically.
Each switch is logged as a system event. With no source configured (or none usable) and
"user fallback" on, the legacy behaviour applies: any connected Upstox account.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta
from typing import Optional

import httpx
import pytz

from config import settings
from services import firebase_service
from utils import logger as activity

log = logging.getLogger("tradzo.mdsources")
IST = pytz.timezone("Asia/Kolkata")

COLLECTION = "marketDataSources"
SECRETS = "marketDataSecrets"
TYPES = ("analytics_token", "upstox_account")
PROBE_URL = "https://api.upstox.com/v2/market-quote/ltp"
PROBE_KEY = "NSE_INDEX|Nifty 50"
CACHE_SECONDS = 30
UNHEALTHY_FOR = timedelta(minutes=15)      # a failed check counts for this long unless it passes again
EXPIRY_WARN_DAYS = 14

_lock = threading.Lock()
_cache: dict = {"at": 0.0, "sources": None}
_last_used: dict = {"id": None}


def _now() -> datetime:
    return datetime.now(IST)


def _db():
    return firebase_service.get_db()


def _fernet():
    from utils.token_store import _get_fernet
    return _get_fernet()


def _as_dt(v) -> Optional[datetime]:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v if v.tzinfo else IST.localize(v)
    if hasattr(v, "timestamp"):
        return datetime.fromtimestamp(v.timestamp(), IST)
    if isinstance(v, str):
        try:
            d = datetime.fromisoformat(v)
            return d if d.tzinfo else IST.localize(d)
        except ValueError:
            return None
    return None


def invalidate() -> None:
    with _lock:
        _cache["at"] = 0.0
        _settings_cache["at"] = 0.0
    _token_cache.clear()
    try:
        from services import market_data_service
        market_data_service.invalidate_token_cache()
    except Exception:  # noqa: BLE001
        pass


# ── settings ──────────────────────────────────────────────────────────────────

def get_settings() -> dict:
    snap = _db().collection("settings").document("marketData").get()
    data = (snap.to_dict() or {}) if snap.exists else {}
    return {"allowUserFallback": bool(data.get("allowUserFallback", True))}


def set_settings(allow_user_fallback: bool, by: str) -> dict:
    _db().collection("settings").document("marketData").set(
        {"allowUserFallback": bool(allow_user_fallback), "updatedBy": by, "updatedAt": _now()}, merge=True)
    invalidate()
    return get_settings()


_settings_cache: dict = {"at": 0.0, "value": True}


def user_fallback_allowed() -> bool:
    if _settings_cache["at"] and time.monotonic() - _settings_cache["at"] < CACHE_SECONDS:
        return _settings_cache["value"]
    try:
        value = get_settings()["allowUserFallback"]
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not read market-data settings: %s", exc)
        value = True
    _settings_cache.update(at=time.monotonic(), value=value)
    return value


# ── list / edit ───────────────────────────────────────────────────────────────

def list_sources(use_cache: bool = False) -> list[dict]:
    with _lock:
        if use_cache and _cache["sources"] is not None and time.monotonic() - _cache["at"] < CACHE_SECONDS:
            return list(_cache["sources"])
    docs = _db().collection(COLLECTION).stream()
    out = sorted(({**(d.to_dict() or {}), "id": d.id} for d in docs),
                 key=lambda s: (int(s.get("priority") or 0), s.get("name") or ""))
    with _lock:
        _cache["sources"], _cache["at"] = out, time.monotonic()
    return list(out)


def _next_priority() -> int:
    srcs = list_sources()
    return (max(int(s.get("priority") or 0) for s in srcs) + 1) if srcs else 1


def clean_token(token: str) -> str:
    """The token as Upstox expects it, from whatever was pasted.

    Copying from the Upstox developer page can bring a "Bearer " prefix, surrounding quotes,
    line breaks, or invisible characters (zero-width spaces, non-breaking spaces). Any of these
    makes every call fail with 401. A JWT is plain ASCII with no spaces, so keep only that.
    """
    t = "".join(ch for ch in (token or "") if 33 <= ord(ch) <= 126)
    t = t.strip("\"'")
    if t.lower().startswith("bearer"):
        t = t[6:]
    return t


def _check_token_shape(token: str) -> None:
    if len(token) < 20:
        raise ValueError("That doesn't look like an Upstox token.")
    if token.count(".") != 2:
        raise ValueError("That doesn't look like an Upstox token (expected three parts separated by dots). "
                         "Copy the whole Analytics token again from the Upstox developer apps page.")


def add_analytics_token(name: str, token: str, by: str, expires_at: Optional[datetime] = None) -> dict:
    token = clean_token(token)
    _check_token_shape(token)
    ref = _db().collection(COLLECTION).document()
    ref.set({"name": name.strip() or "Analytics token", "type": "analytics_token", "enabled": True,
             "priority": _next_priority(), "expiresAt": expires_at or (_now() + timedelta(days=365)),
             "createdAt": _now(), "createdBy": by, "tokenTail": token[-4:]})
    _db().collection(SECRETS).document(ref.id).set({"ciphertext": _fernet().encrypt(token.encode()).decode()})
    invalidate()
    return public(get_source(ref.id))


def replace_token(source_id: str, token: str, by: str, expires_at: Optional[datetime] = None) -> dict:
    src = get_source(source_id)
    if not src or src.get("type") != "analytics_token":
        raise ValueError("Only an Analytics token source has a token to replace.")
    token = clean_token(token)
    _check_token_shape(token)
    _db().collection(SECRETS).document(source_id).set({"ciphertext": _fernet().encrypt(token.encode()).decode()})
    _db().collection(COLLECTION).document(source_id).update({
        "expiresAt": expires_at or (_now() + timedelta(days=365)), "tokenTail": token[-4:],
        "updatedAt": _now(), "updatedBy": by, "lastError": None, "lastErrorAt": None})
    invalidate()
    return public(get_source(source_id))


def add_upstox_account(broker_account_id: str, name: str, by: str) -> dict:
    acc = firebase_service.get_broker_account(broker_account_id)
    if not acc or acc.get("broker") != "upstox":
        raise ValueError("Pick a connected Upstox broker account.")
    for s in list_sources():
        if s.get("brokerAccountId") == broker_account_id:
            raise ValueError("That account is already a source.")
    ref = _db().collection(COLLECTION).document()
    ref.set({"name": name.strip() or acc.get("displayName") or "Upstox account", "type": "upstox_account",
             "brokerAccountId": broker_account_id, "enabled": True, "priority": _next_priority(),
             "createdAt": _now(), "createdBy": by})
    invalidate()
    return public(get_source(ref.id))


def get_source(source_id: str) -> Optional[dict]:
    snap = _db().collection(COLLECTION).document(source_id).get()
    return {**(snap.to_dict() or {}), "id": snap.id} if snap.exists else None


def update_source(source_id: str, data: dict, by: str) -> dict:
    upd = {}
    if "name" in data:
        upd["name"] = str(data["name"]).strip()[:80]
    if "enabled" in data:
        upd["enabled"] = bool(data["enabled"])
    if not upd:
        raise ValueError("Nothing to change.")
    upd.update({"updatedAt": _now(), "updatedBy": by})
    _db().collection(COLLECTION).document(source_id).update(upd)
    invalidate()
    return public(get_source(source_id))


def reorder(ids: list[str], by: str) -> list[dict]:
    known = {s["id"] for s in list_sources()}
    if set(ids) != known:
        raise ValueError("Send every source id exactly once.")
    batch = _db().batch()
    for i, sid in enumerate(ids, start=1):
        batch.update(_db().collection(COLLECTION).document(sid), {"priority": i})
    batch.commit()
    invalidate()
    _event(f"Market data source order changed by {by}.", "info")
    return [public(s) for s in list_sources()]


def remove_source(source_id: str) -> None:
    _db().collection(COLLECTION).document(source_id).delete()
    _db().collection(SECRETS).document(source_id).delete()
    invalidate()


# ── tokens & health ───────────────────────────────────────────────────────────

def _resolve(src: dict) -> tuple[Optional[str], Optional[str]]:
    """(token, None) or (None, why-not)."""
    if not src.get("enabled", True):
        return None, "disabled"
    if src.get("type") == "analytics_token":
        if not settings.market_data_use_analytics_token:
            return None, "Analytics tokens are switched off (Kotak, then a logged-in Upstox account, is used)"
        exp = _as_dt(src.get("expiresAt"))
        if exp and exp <= _now():
            return None, "token expired"
        snap = _db().collection(SECRETS).document(src["id"]).get()
        if not snap.exists:
            return None, "token missing"
        try:
            # clean_token also heals tokens saved before cleaning existed.
            return clean_token(_fernet().decrypt((snap.to_dict() or {})["ciphertext"].encode()).decode()), None
        except Exception:  # noqa: BLE001
            return None, "token unreadable (encryption key changed?)"
    if src.get("type") == "upstox_account":
        from utils import token_store
        acc = firebase_service.get_broker_account(src.get("brokerAccountId", ""))
        if not acc or not acc.get("isConnected"):
            return None, "account not connected"
        exp = _as_dt(acc.get("expiresAt"))
        if exp and exp <= _now():
            return None, "daily token expired"
        tokens = token_store.get_tokens(acc["id"]) or {}
        return (tokens.get("access_token"), None) if tokens.get("access_token") else (None, "token missing")
    return None, "unknown type"


def _unhealthy(src: dict) -> bool:
    err, ok = _as_dt(src.get("lastErrorAt")), _as_dt(src.get("lastOkAt"))
    return bool(err and (not ok or err > ok) and _now() - err < UNHEALTHY_FOR)


_token_cache: dict[str, tuple[float, Optional[str]]] = {}
TOKEN_CACHE_SECONDS = 60


def _resolve_cached(src: dict) -> Optional[str]:
    """`_resolve` with a short in-memory cache: this runs on every price request, including the
    timed strategy checks, so it must not hit Firestore and decrypt each time."""
    hit = _token_cache.get(src["id"])
    if hit and time.monotonic() - hit[0] < TOKEN_CACHE_SECONDS:
        return hit[1]
    tok, _why = _resolve(src)
    _token_cache[src["id"]] = (time.monotonic(), tok)
    return tok


def get_token() -> tuple[Optional[str], Optional[str]]:
    """(token, source_id) of the source to use now, or (None, None) when none is usable.

    Walks the sources in priority order and stops at the first healthy one; if every usable
    source is failing its health check, the top usable one is still returned.
    """
    try:
        sources = list_sources(use_cache=True)
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not read market data sources: %s", exc)
        return None, None
    pick, first_usable = None, None
    for s in sources:
        if not s.get("enabled", True):
            continue
        tok = _resolve_cached(s)
        if not tok:
            continue
        if first_usable is None:
            first_usable = (s, tok)
        if not _unhealthy(s):
            pick = (s, tok)
            break
    pick = pick or first_usable
    if not pick:
        if sources and _last_used["id"] != "none":
            _event("No configured market data source is usable"
                   + (" — falling back to any connected Upstox account." if user_fallback_allowed()
                      else " and the fallback is off, so prices are unavailable."), "error")
            _last_used["id"] = "none"
        return None, None
    src, tok = pick
    if _last_used["id"] not in (None, src["id"]):
        _event(f"Market data switched to '{src.get('name')}'.", "warning", source=src["id"])
    _last_used["id"] = src["id"]
    return tok, src["id"]


def active_source_id() -> Optional[str]:
    return _last_used["id"] if _last_used["id"] not in (None, "none") else None


def describe_upstox_error(status: int, body: str) -> str:
    """Upstox's own error code and message, plus what usually causes it."""
    code = msg = ""
    try:
        import json
        errs = (json.loads(body or "{}") or {}).get("errors") or []
        if errs:
            code = str(errs[0].get("errorCode") or errs[0].get("error_code") or "")
            msg = str(errs[0].get("message") or "")
    except Exception:  # noqa: BLE001
        msg = (body or "").strip()[:100]
    text = f"HTTP {status}" + (f" {code}" if code else "") + (f": {msg}" if msg else "")
    if "1010" in (body or "") or ("cloudflare" in (body or "").lower() and status == 403):
        hint = "Upstox's firewall blocked the server's request (Cloudflare 1010); retry later or contact Upstox."
    elif status == 401:
        hint = ("Upstox rejected the token. Generate a new Analytics token on the Upstox developer apps page "
                "and replace it here; tokens are also revoked when regenerated.")
    elif status == 403:
        hint = "This token isn't allowed to read market quotes."
    elif status == 429:
        hint = "Upstox rate limit; it will recover by itself."
    else:
        hint = ""
    return (text + (" — " + hint if hint else ""))[:300]


async def _probe(token: str) -> tuple[bool, str, int]:
    t0 = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(PROBE_URL, params={"instrument_key": PROBE_KEY},
                                 headers={"accept": "application/json", "Authorization": f"Bearer {token}",
                                          "User-Agent": "Tradzo/1.0 (+https://tradzo-backend.duckdns.org)"})
        ms = int((time.monotonic() - t0) * 1000)
        if r.status_code == 200:
            return True, "", ms
        return False, describe_upstox_error(r.status_code, r.text), ms
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)[:160], int((time.monotonic() - t0) * 1000)


async def check_all(log_failures: bool = False) -> list[dict]:
    """Test every source once and store the result. Returns the public view of each."""
    out = []
    for s in list_sources():
        if s.get("type") == "analytics_token" and not settings.market_data_use_analytics_token:
            out.append(s)          # switched off: not probed, so no failure is recorded or reported
            continue
        tok, why = _resolve(s)
        upd = {"lastCheckAt": _now()}
        if not tok:
            ok, err, ms = False, why or "unusable", None
        else:
            ok, err, ms = await _probe(tok)
        if ok:
            upd.update({"lastOkAt": _now(), "lastLatencyMs": ms, "lastError": None})
        elif s.get("enabled", True):
            upd.update({"lastErrorAt": _now(), "lastError": err})
        _db().collection(COLLECTION).document(s["id"]).update(upd)
        if not ok and log_failures and s.get("enabled", True):
            _event(f"Market data source '{s.get('name')}' failed its check: {err}", "warning", source=s["id"])
        exp = _as_dt(s.get("expiresAt"))
        if log_failures and exp and timedelta(0) < exp - _now() < timedelta(days=EXPIRY_WARN_DAYS):
            _event(f"Market data source '{s.get('name')}' expires on {exp:%d %b %Y} — replace its token.",
                   "warning", source=s["id"])
        out.append({**s, **upd})
    invalidate()
    return [public(s) for s in out]


async def pre_market_check() -> dict:
    """Morning check (scheduled before the first strategy needs prices)."""
    results = await check_all(log_failures=True)
    tok, sid = get_token()
    if not tok:
        from services.market_data_service import _get_market_data_token
        tok = _get_market_data_token()
    if not tok:
        _event("No working market data source before the open — strategies will skip their checks until one "
               "is fixed. Add or reconnect a source in Admin → Market data.", "error")
    return {"ok": bool(tok), "active": sid, "sources": results}


def public(src: Optional[dict]) -> Optional[dict]:
    """What the admin UI may see (never the token)."""
    if not src:
        return None
    keys = ("id", "name", "type", "brokerAccountId", "enabled", "priority", "expiresAt", "tokenTail",
            "lastCheckAt", "lastOkAt", "lastErrorAt", "lastError", "lastLatencyMs", "createdAt")
    out = {k: src.get(k) for k in keys}
    for k in ("expiresAt", "lastCheckAt", "lastOkAt", "lastErrorAt", "createdAt"):
        d = _as_dt(out.get(k))
        out[k] = d.isoformat() if d else None
    out["healthy"] = not _unhealthy(src) and bool(src.get("lastOkAt"))
    out["active"] = src.get("id") == active_source_id()
    return out


def _event(message: str, severity: str, **meta) -> None:
    log.log(logging.ERROR if severity == "error" else logging.WARNING if severity == "warning" else logging.INFO,
            message)
    try:
        activity.log_activity(type="market_data", message=message, severity=severity,
                              date=_now().strftime("%Y-%m-%d"), metadata=meta or None)
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not log market data event: %s", exc)
