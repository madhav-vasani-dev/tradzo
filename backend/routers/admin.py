"""Admin Control Center: overview, user drill-down, user mode, market data sources, IP pool."""
import logging
from datetime import datetime

from fastapi import APIRouter, Body, Depends, HTTPException
from starlette.concurrency import run_in_threadpool

from services import admin_overview, deployment_actions as da, egress, firebase_service, market_data_sources as mds
from utils.auth import get_current_admin

log = logging.getLogger("tradzo.admin.router")
router = APIRouter(prefix="/admin", tags=["admin"])


def _ready():
    if not firebase_service.is_ready():
        raise HTTPException(status_code=503, detail="Firestore is not configured.")


def _guard(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except da.ActionError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/overview")
def get_overview(admin: dict = Depends(get_current_admin)):
    _ready()
    return admin_overview.overview()


@router.get("/users/{uid}")
def get_user(uid: str, admin: dict = Depends(get_current_admin)):
    _ready()
    return _guard(admin_overview.user_detail, uid)


@router.post("/users/{uid}/mode")
def set_user_mode(uid: str, body: dict = Body(...), admin: dict = Depends(get_current_admin)):
    _ready()
    if "live" not in body:
        raise HTTPException(status_code=400, detail="Send {\"live\": true|false}.")
    return _guard(admin_overview.set_user_mode, uid, bool(body["live"]), da.actor_for(admin["uid"]))


# ── market data sources ───────────────────────────────────────────────────────

def _expiry(body: dict):
    v = body.get("expiresAt")
    if not v:
        return None
    try:
        d = datetime.fromisoformat(str(v))
        return d if d.tzinfo else mds.IST.localize(d)
    except ValueError:
        raise HTTPException(status_code=400, detail="expiresAt must be an ISO date.")


@router.get("/market-data")
def market_data(admin: dict = Depends(get_current_admin)):
    _ready()
    token, active = mds.get_token()
    upstox = [a for a in admin_overview._stream("brokerAccounts") if a.get("broker") == "upstox"]
    return {
        "activeSourceId": active, "usable": bool(token), "settings": mds.get_settings(),
        "sources": [mds.public(s) for s in mds.list_sources()],
        "upstoxAccounts": [{"id": a["id"], "label": a.get("displayName") or a.get("brokerAccountId"),
                            "userId": a.get("userId"), **admin_overview.account_health(a)} for a in upstox],
    }


@router.post("/market-data/sources/analytics-token")
def add_token(body: dict = Body(...), admin: dict = Depends(get_current_admin)):
    _ready()
    actor = da.actor_for(admin["uid"])
    return _guard(mds.add_analytics_token, body.get("name") or "", body.get("token") or "", actor["name"], _expiry(body))


@router.post("/market-data/sources/upstox-account")
def add_account(body: dict = Body(...), admin: dict = Depends(get_current_admin)):
    _ready()
    actor = da.actor_for(admin["uid"])
    return _guard(mds.add_upstox_account, body.get("brokerAccountId") or "", body.get("name") or "", actor["name"])


@router.post("/market-data/sources/{source_id}/token")
def replace_token(source_id: str, body: dict = Body(...), admin: dict = Depends(get_current_admin)):
    _ready()
    actor = da.actor_for(admin["uid"])
    return _guard(mds.replace_token, source_id, body.get("token") or "", actor["name"], _expiry(body))


@router.patch("/market-data/sources/{source_id}")
def update_source(source_id: str, body: dict = Body(...), admin: dict = Depends(get_current_admin)):
    _ready()
    return _guard(mds.update_source, source_id, body, da.actor_for(admin["uid"])["name"])


@router.delete("/market-data/sources/{source_id}")
def delete_source(source_id: str, admin: dict = Depends(get_current_admin)):
    _ready()
    mds.remove_source(source_id)
    return {"status": "removed"}


@router.post("/market-data/order")
def reorder(body: dict = Body(...), admin: dict = Depends(get_current_admin)):
    _ready()
    return _guard(mds.reorder, list(body.get("ids") or []), da.actor_for(admin["uid"])["name"])


@router.post("/market-data/check")
async def check(admin: dict = Depends(get_current_admin)):
    _ready()
    sources = await mds.check_all()
    token, active = mds.get_token()
    return {"activeSourceId": active, "usable": bool(token), "sources": sources}


@router.put("/market-data/settings")
def put_settings(body: dict = Body(...), admin: dict = Depends(get_current_admin)):
    _ready()
    return mds.set_settings(bool(body.get("allowUserFallback", True)), da.actor_for(admin["uid"])["name"])

# ── IP pool (per-client static IPs) ──────────────────────────────────────────

async def _pool(fn, *a, **kw):
    """Run a (blocking, Firestore) pool operation off the event loop; map PoolError to HTTP."""
    try:
        return await run_in_threadpool(fn, *a, **kw)
    except egress.PoolError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))


@router.get("/ip-pool")
async def ip_pool(admin: dict = Depends(get_current_admin)):
    _ready()
    await egress.detect_default_ip()
    return await _pool(egress.overview)


@router.post("/ip-pool")
async def ip_pool_add(body: dict = Body(...), admin: dict = Depends(get_current_admin)):
    _ready()
    await egress.detect_default_ip()
    actor = da.actor_for(admin["uid"])["name"]
    entry = await _pool(egress.add_entry, body.get("publicIp") or "", body.get("privateIp") or "",
                        body.get("allocationId") or "", body.get("label") or "", body.get("notes") or "", actor)
    tested = await egress.test_entry(entry["id"])           # added = tested straight away
    return egress.public_entry(tested)


@router.patch("/ip-pool/{entry_id}")
async def ip_pool_update(entry_id: str, body: dict = Body(...), admin: dict = Depends(get_current_admin)):
    _ready()
    return egress.public_entry(await _pool(egress.update_entry, entry_id, body))


@router.post("/ip-pool/{entry_id}/assign")
async def ip_pool_assign(entry_id: str, body: dict = Body(...), admin: dict = Depends(get_current_admin)):
    _ready()
    if not body.get("uid"):
        raise HTTPException(status_code=400, detail="Send {\"uid\": \"...\"}.")
    actor = da.actor_for(admin["uid"])["name"]
    return egress.public_entry(await _pool(egress.assign, entry_id, str(body["uid"]), actor, bool(body.get("move"))))


@router.post("/ip-pool/{entry_id}/release")
async def ip_pool_release(entry_id: str, admin: dict = Depends(get_current_admin)):
    _ready()
    return egress.public_entry(await _pool(egress.release, entry_id, da.actor_for(admin["uid"])["name"]))


@router.post("/ip-pool/{entry_id}/test")
async def ip_pool_test(entry_id: str, admin: dict = Depends(get_current_admin)):
    _ready()
    try:
        return egress.public_entry(await egress.test_entry(entry_id))
    except egress.PoolError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))


@router.post("/ip-pool/{entry_id}/disable")
async def ip_pool_disable(entry_id: str, body: dict = Body(...), admin: dict = Depends(get_current_admin)):
    _ready()
    return egress.public_entry(await _pool(egress.set_disabled, entry_id, bool(body.get("disabled", True))))


@router.delete("/ip-pool/{entry_id}")
async def ip_pool_remove(entry_id: str, admin: dict = Depends(get_current_admin)):
    _ready()
    await _pool(egress.remove_entry, entry_id)
    return {"status": "removed"}


@router.post("/ip-pool/test-default")
async def ip_pool_test_default(admin: dict = Depends(get_current_admin)):
    res = await egress.check_ip(None)
    return {**res, "configuredIp": egress.configured_default_ip()}


@router.post("/ip-pool/sync")
async def ip_pool_sync(admin: dict = Depends(get_current_admin)):
    _ready()
    await egress.detect_default_ip()
    return {"updatedAccounts": await _pool(egress.sync_all)}
