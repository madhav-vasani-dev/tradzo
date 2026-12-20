"""Execution + readiness endpoints for the Morning Readiness Panel and global settings."""
import logging
from pydantic import BaseModel

from fastapi import APIRouter, HTTPException, Depends

from services import execution_service, firebase_service
from utils.auth import get_current_user, get_current_admin

log = logging.getLogger("tradzo.execution.router")
router = APIRouter(prefix="/execution", tags=["execution"])


class TradingModeUpdateRequest(BaseModel):
    paperTrading: bool
    userId: str
    userName: str


def _require_firestore():
    if not firebase_service.is_ready():
        raise HTTPException(
            status_code=503,
            detail="Firestore is not configured. Set FIREBASE_CREDENTIALS_PATH in .env.",
        )


@router.get("/readiness")
def readiness(recompute: bool = False, admin: dict = Depends(get_current_admin)):
    """Return the pre-market readiness snapshot.

    Pass ?recompute=true to force a fresh computation on demand.
    """
    _require_firestore()
    if recompute:
        return execution_service.pre_entry_check()
    return execution_service.get_cached_readiness()


@router.post("/pre-entry-check")
def run_pre_entry_check(admin: dict = Depends(get_current_admin)):
    """Trigger the pre-entry check job."""
    _require_firestore()
    return execution_service.pre_entry_check()


@router.post("/trigger-entry")
async def trigger_entry(admin: dict = Depends(get_current_admin)):
    """Manually trigger the 12:00 PM entry job."""
    _require_firestore()
    summary = await execution_service.execute_entry()
    return {"status": "executed_entry", **summary}


@router.post("/trigger-exit")
async def trigger_exit(admin: dict = Depends(get_current_admin)):
    """Manually trigger the 15:29 PM exit (square-off) job."""
    _require_firestore()
    summary = await execution_service.execute_exit()
    return {"status": "executed_exit", **summary}


@router.post("/reset-status")
def reset_status(admin: dict = Depends(get_current_admin)):
    """Manually trigger status reset to enabled."""
    _require_firestore()
    summary = execution_service.reset_daily_statuses()
    return {"status": "reset", **summary}


@router.post("/eod-cleanup")
def run_eod_cleanup(admin: dict = Depends(get_current_admin)):
    """Manually trigger EOD cleanup job."""
    _require_firestore()
    summary = execution_service.eod_cleanup()
    return {"status": "cleaned_up", **summary}


@router.post("/square-off/{user_strategy_id}")
async def square_off_user_strategy(user_strategy_id: str, current_user: dict = Depends(get_current_user)):
    """Manually square off all open positions for a specific deployment and disable it for today."""
    _require_firestore()
    
    db = firebase_service.get_db()
    strat_doc = db.collection("userStrategies").document(user_strategy_id).get()
    if not strat_doc.exists:
        raise HTTPException(status_code=404, detail="Deployment not found.")
        
    strat_data = strat_doc.to_dict()
    is_owner = strat_data.get("userId") == current_user["uid"]
    
    is_admin = False
    admin_doc = db.collection("users").document(current_user["uid"]).get()
    if admin_doc.exists:
        admin_data = admin_doc.to_dict()
        is_admin = bool(admin_data.get("isAdmin") or admin_data.get("isSuperUser"))
        
    if not is_owner and not is_admin:
        raise HTTPException(status_code=403, detail="Forbidden: You do not own this strategy deployment.")

    summary = await execution_service.square_off_single_deployment(user_strategy_id)
    if summary.get("status") == "partial":
        raise HTTPException(
            status_code=409,
            detail=(
                f"{summary.get('skipped', 0)} leg(s) could not be squared off and are still open "
                f"(see the Activity log). The algo was NOT stopped, so Tradzo keeps managing them - "
                f"retry, or close them in your broker app."
            ),
        )
    return {"status": "success", **summary}


@router.get("/trading-mode")
def get_trading_mode(current_user: dict = Depends(get_current_user)):
    """Get the current global trading mode (paper vs live)."""
    _require_firestore()
    return firebase_service.get_trading_mode()


@router.post("/trading-mode")
def update_trading_mode(req: TradingModeUpdateRequest, admin: dict = Depends(get_current_admin)):
    """Update the current global trading mode."""
    _require_firestore()
    firebase_service.set_trading_mode(
        paper=req.paperTrading,
        updated_by=req.userId,
        updated_by_name=req.userName,
    )
    return {"status": "success", "paperTrading": req.paperTrading}


@router.get("/debug-deployments")
def debug_deployments(admin: dict = Depends(get_current_admin)):
    """Temporary endpoint to dump all enabled deployments for debugging."""
    _require_firestore()
    deployments = firebase_service.list_deployments_by_status("enabled")
    
    debug_info = []
    for d in deployments:
        debug_info.append({
            "id": d.get("id"),
            "status": d.get("status"),
            "pausedByAdmin": d.get("pausedByAdmin"),
            "pausedByAdmin_type": str(type(d.get("pausedByAdmin"))),
            "userId": d.get("userId"),
        })
        
    return {
        "count": len(deployments),
        "deployments": debug_info,
        "paper": firebase_service.is_paper_trading(),
    }


@router.get("/pnl")
def get_pnl_report(
    userId: str | None = None,
    strategyId: str | None = None,
    startDate: str | None = None,
    endDate: str | None = None,
    current_user: dict = Depends(get_current_user)
):
    """Get the P&L report for a user, strategy, and date range."""
    _require_firestore()
    caller_uid = current_user["uid"]
    target_uid = userId if userId else caller_uid

    if target_uid != caller_uid:
        # Check if caller is admin
        db = firebase_service.get_db()
        admin_doc = db.collection("users").document(caller_uid).get()
        is_admin = False
        if admin_doc.exists:
            admin_data = admin_doc.to_dict()
            is_admin = bool(admin_data.get("isAdmin") or admin_data.get("isSuperUser"))
            
        if not is_admin:
            raise HTTPException(status_code=403, detail="Forbidden: You cannot view another user's P&L report.")

    docs = _pnl_docs(target_uid, strategyId, startDate, endDate)
    positions = []
    for d in docs:
        pos = d.to_dict()
        if pos.get("status") in execution_service.NON_TRADE_STATUSES:
            continue   # a VWAP entry that never filled is not a trade
        pos["id"] = d.id
        for k, v in list(pos.items()):
            if hasattr(v, "isoformat"):
                pos[k] = v.isoformat()
        positions.append(pos)
        
    positions.sort(key=lambda p: (p.get("date", ""), p.get("symbol", "")))
    return {"positions": positions}


def _pnl_docs(uid: str, strategy_id: str | None, start: str | None, end: str | None) -> list:
    """The user's positions in the date range.

    The indexed query needs composite indexes on positions (userId, date) and
    (userId, strategyId, date) — see firestore.indexes.json. Until they exist (or while they
    build), Firestore refuses it; then read the user's positions and filter here instead, so
    the report works either way. (A refused query used to surface as a CORS "failed to fetch"
    and the page showed "No trades recorded".)
    """
    from google.cloud.firestore_v1.base_query import FieldFilter
    ref = firebase_service.get_db().collection("positions")
    query = ref.where(filter=FieldFilter("userId", "==", uid))
    if strategy_id:
        query = query.where(filter=FieldFilter("strategyId", "==", strategy_id))
    if start:
        query = query.where(filter=FieldFilter("date", ">=", start))
    if end:
        query = query.where(filter=FieldFilter("date", "<=", end))
    try:
        return list(query.stream())
    except Exception as exc:  # noqa: BLE001 — typically FailedPrecondition: index missing/building
        log.warning("P&L indexed query failed (%s); filtering the user's positions in code instead.", exc)
    try:
        out = []
        for d in ref.where(filter=FieldFilter("userId", "==", uid)).stream():
            p = d.to_dict() or {}
            date = str(p.get("date") or "")
            if strategy_id and p.get("strategyId") != strategy_id:
                continue
            if (start and date < start) or (end and date > end):
                continue
            out.append(d)
        return out
    except Exception as exc:  # noqa: BLE001
        log.error("P&L report failed for %s: %s", uid, exc)
        raise HTTPException(status_code=503, detail=f"Could not load the P&L report: {exc}")


@router.post("/sync-orders")
async def trigger_sync_orders(admin: dict = Depends(get_current_admin)):
    """Manually trigger stop-loss order status syncing."""
    _require_firestore()
    summary = await execution_service.sync_order_statuses()
    return {"status": "success", **summary}


# ── Crude Oil Mini (MCX) ─────────────────────────────────────────────────────

@router.post("/crude-pre-entry-check")
def run_crude_pre_entry_check(admin: dict = Depends(get_current_admin)):
    """Manually run the 15:25 Crude pre-entry check (Kotak logins + readiness)."""
    _require_firestore()
    from services import crude_execution
    return crude_execution.pre_entry_check_crude()


@router.post("/trigger-crude-entry")
async def trigger_crude_entry(admin: dict = Depends(get_current_admin)):
    """Manually trigger the Crude Oil Mini entry NOW (sells the ATM straddle immediately)."""
    _require_firestore()
    from services import crude_execution
    from datetime import datetime
    import pytz
    now = datetime.now(pytz.timezone("Asia/Kolkata"))
    summary = await crude_execution.execute_crude_entry(entry=now.strftime("%H:%M"))
    return {"status": "executed_crude_entry", **summary}


@router.post("/trigger-crude-exit")
async def trigger_crude_exit(admin: dict = Depends(get_current_admin)):
    """Manually trigger the 23:24 Crude Oil Mini exit."""
    _require_firestore()
    from services import crude_execution
    summary = await crude_execution.execute_crude_exit()
    return {"status": "executed_crude_exit", **summary}


@router.post("/kotak-login-all")
async def trigger_kotak_login_all(admin: dict = Depends(get_current_admin)):
    """Run the daily Kotak auto-login for every connected Kotak account now."""
    _require_firestore()
    from services import kotak_service
    return await kotak_service.daily_login_all()


# ── VWAP Intraday (NSE equity, MIS) ──────────────────────────────────────────

@router.post("/vwap/pre-open-check")
async def vwap_pre_open_check(admin: dict = Depends(get_current_admin)):
    """Run the 09:20 VWAP check now: NSE tokens, this month's quantities, broker readiness."""
    _require_firestore()
    from services import vwap_execution
    return await vwap_execution.pre_open_check()


@router.get("/vwap/snapshot")
async def vwap_snapshot(admin: dict = Depends(get_current_admin)):
    """Today's 15-minute candles with VWAP for every stock, as the engine sees them now."""
    _require_firestore()
    from services import vwap_execution
    try:
        return await vwap_execution.debug_snapshot()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=str(exc))


@router.get("/vwap/month-basis")
async def vwap_month_basis(force: bool = False, current_user: dict = Depends(get_current_user)):
    """This month's first-trading-day 09:15 opens and 1x quantities (force=true recomputes; admin)."""
    _require_firestore()
    from services import vwap_market_data
    if force:
        db = firebase_service.get_db()
        doc = db.collection("users").document(current_user["uid"]).get()
        data = doc.to_dict() if doc.exists else {}
        if not (data.get("isAdmin") or data.get("isSuperUser")):
            raise HTTPException(status_code=403, detail="Admin only.")
    return await vwap_market_data.month_basis(force=force)


@router.get("/vwap/min-amounts")
async def vwap_min_amounts(current_user: dict = Depends(get_current_user)):
    """Least cash per stock for VWAP Intraday: previous close ÷ 5 (one share at 5x MIS).
    {symbol: {prevDay, prevClose, minAmount}}; a stock Upstox can't answer for is left out."""
    from services import vwap_market_data
    try:
        return await vwap_market_data.min_amounts()
    except Exception as exc:  # noqa: BLE001
        log.warning("VWAP min amounts failed: %s", exc)
        return {}


@router.post("/trigger-vwap-exit")
async def trigger_vwap_exit(admin: dict = Depends(get_current_admin)):
    """Square off every open VWAP Intraday position now (same as the 14:59:59 square-off)."""
    _require_firestore()
    from services import vwap_execution
    summary = await vwap_execution.time_exit()
    return {"status": "executed_vwap_exit", **summary}


# ── Crude 12.26 (MCX CRUDEOILM futures, 12/26 EMA cross) ──────────────────────

@router.post("/crude-ema/pre-check")
async def crude_ema_pre_check(admin: dict = Depends(get_current_admin)):
    """Run the 15:25 Crude 12.26 check now: contract, EMA history, broker readiness."""
    _require_firestore()
    from services import crude_ema_execution
    return await crude_ema_execution.pre_check()


@router.get("/crude-ema/snapshot")
async def crude_ema_snapshot(admin: dict = Depends(get_current_admin)):
    """The CRUDEOILM futures contract, its last 15-minute candles and 12/26 EMAs as the engine sees them."""
    _require_firestore()
    from services import crude_ema_execution
    try:
        return await crude_ema_execution.debug_snapshot()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=str(exc))


@router.post("/trigger-crude-ema-exit")
async def trigger_crude_ema_exit(admin: dict = Depends(get_current_admin)):
    """Close every open Crude 12.26 position now (same as the EOD exit)."""
    _require_firestore()
    from services import crude_ema_execution
    summary = await crude_ema_execution.time_exit()
    return {"status": "executed_crude_ema_exit", **summary}
