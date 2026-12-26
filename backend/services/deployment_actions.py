"""User and admin actions on a strategy deployment (a `userStrategies` document).

Every change to a deployment's status, lock or size goes through here (the browser may no longer
write those fields), so each action is checked against the deployment's open positions, runs under
the same per-deployment lock as a square-off, and is logged with who did it.

Model
-----
Standing switch (until changed):
  turn_on / turn_off       status "enabled" <-> "paused". Turning off with positions open either
                           exits them now, or ("after_today") blocks new entries now and turns the
                           algo off at the next 08:00 reset, so today's positions keep their stop
                           and normal exit.
  remove                   status "stopped" (only with nothing open); the strategy can be deployed again.
  lock / unlock (admin)    pausedByAdmin + lockedReason. A locked user can only exit positions.
Today only (lapses at the next trading day):
  skip_today / undo_skip   status "disabled_today" <-> "enabled", before an entry.
  no_new_entries / allow_entries
                           noNewEntriesDate = today: open positions are managed, no new entries.
  exit_now                 square off everything open now (also stops new entries today).
Settings:
  update_settings          size, per-stock multiples, broker account — used from the next entry.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime

from services import execution_service as ex
from services import firebase_service, position_service
from utils import logger as activity

log = logging.getLogger("tradzo.deployments")

OPEN_STATUSES = ("open", "closing", "entry_pending")
ACTIVE_STATUSES = ("enabled", "ready", "trade_active", "trade_closed", "disabled_today")


class ActionError(Exception):
    """A refused action: `status` is the HTTP code to return, the message is shown to the user."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


# ── helpers ───────────────────────────────────────────────────────────────────

def _ref(dep_id: str):
    return firebase_service.get_db().collection("userStrategies").document(dep_id)


def load(dep_id: str) -> dict:
    snap = _ref(dep_id).get()
    if not snap.exists:
        raise ActionError("Deployment not found.", 404)
    return {**(snap.to_dict() or {}), "id": snap.id}


def actor_for(uid: str) -> dict:
    """{uid, name, isAdmin} for the signed-in user."""
    snap = firebase_service.get_db().collection("users").document(uid).get()
    data = (snap.to_dict() or {}) if snap.exists else {}
    return {"uid": uid, "name": data.get("username") or data.get("email") or "User",
            "isAdmin": bool(data.get("isAdmin") or data.get("isSuperUser"))}


def open_positions(dep_id: str) -> list[dict]:
    """Positions of this deployment that are still open at the broker (today's, plus older carry-forward)."""
    today = ex._today()
    out = [p for p in position_service.get_open_positions_for_user_strategy(dep_id, today)
           if p.get("status") in OPEN_STATUSES]
    try:
        seen = {p["id"] for p in out}
        out += [p for p in position_service.get_stale_open_positions(today)
                if p.get("userStrategyId") == dep_id and p["id"] not in seen]
    except Exception as exc:  # noqa: BLE001 — an index error must not hide today's positions
        log.warning("Could not read older open positions for %s: %s", dep_id, exc)
    return out


def view(dep: dict, positions: list[dict] | None = None) -> dict:
    """The deployment's state as the UI needs it, including which actions are allowed now."""
    if positions is None:
        positions = open_positions(dep["id"])
    status = dep.get("status")
    today = ex._today()
    locked = bool(dep.get("pausedByAdmin"))
    blocked = firebase_service.entries_blocked_today(dep, today)
    has_open = bool(positions)
    on = status in ACTIVE_STATUSES
    actions: list[str] = []
    if has_open:
        actions.append("exit_now")
    if not locked:
        if status == "paused":
            actions.append("turn_on")
        elif dep.get("offAfterToday"):
            actions.append("cancel_turn_off")
        elif on:
            if status == "disabled_today":
                actions.append("undo_skip")
            elif has_open or status == "trade_active":
                actions.append("allow_entries" if blocked else "no_new_entries")
            elif status in ("enabled", "ready"):
                actions.append("allow_entries" if blocked else "skip_today")
            actions.append("turn_off")
        if status != "stopped":
            actions.append("edit_settings")
        if status in ("paused",) and not has_open:
            actions.append("remove")
    return {
        "id": dep["id"], "status": status, "locked": locked, "lockedReason": dep.get("lockedReason"),
        "noNewEntriesToday": blocked, "offAfterToday": bool(dep.get("offAfterToday")),
        "openPositions": len(positions), "actions": actions,
    }


def _log(dep: dict, actor: dict, message: str, severity: str = "info", **meta) -> None:
    activity.log_activity(
        type="deployment_action", message=message, severity=severity, date=ex._today(),
        strategyId=dep.get("strategyId"), strategyName=dep.get("strategyName"),
        userId=dep.get("userId"), userName=None,
        metadata={"deploymentId": dep["id"], "by": actor["uid"], "byName": actor["name"],
                  "byAdmin": actor["isAdmin"], **meta},
    )


def _update(dep_id: str, data: dict) -> None:
    now = datetime.now(ex.IST)
    if "status" in data:
        data["statusUpdatedAt"] = now
    _ref(dep_id).update(data)


def _who(actor: dict, dep: dict) -> str:
    return "admin " + actor["name"] if actor["isAdmin"] and actor["uid"] != dep.get("userId") else actor["name"]


# ── the actions ───────────────────────────────────────────────────────────────

USER_ACTIONS = {"turn_on", "turn_off", "cancel_turn_off", "skip_today", "undo_skip", "no_new_entries",
                "allow_entries", "exit_now", "remove", "update_settings"}
ADMIN_ACTIONS = {"lock", "unlock"}


# How long an action waits for another action / square-off on the same deployment before giving up
# with a message (instead of the page loading forever).
LOCK_WAIT_SECONDS = 25.0


async def perform(dep_id: str, action: str, actor: dict, body: dict | None = None) -> dict:
    body = body or {}
    if action not in USER_ACTIONS | ADMIN_ACTIONS:
        raise ActionError(f"Unknown action '{action}'.", 400)
    lock = ex._squareoff_lock(dep_id)
    try:
        await asyncio.wait_for(lock.acquire(), LOCK_WAIT_SECONDS)
    except asyncio.TimeoutError:
        raise ActionError("Another action on this strategy is still running. Please try again in a minute.", 409)
    try:
        dep = load(dep_id)
        if dep.get("userId") != actor["uid"] and not actor["isAdmin"]:
            raise ActionError("You do not own this strategy deployment.", 403)
        if action in ADMIN_ACTIONS and not actor["isAdmin"]:
            raise ActionError("Only an admin can do this.", 403)
        if dep.get("pausedByAdmin") and not actor["isAdmin"] and action != "exit_now":
            reason = dep.get("lockedReason") or "no reason given"
            raise ActionError(f"This strategy is locked by an admin ({reason}). You can still exit open positions.", 423)
        result = await _ACTIONS[action](dep, actor, body)
        dep = load(dep_id)
        return {"result": result, "deployment": view(dep)}
    finally:
        lock.release()


async def _turn_on(dep, actor, body):
    if dep.get("status") != "paused":
        raise ActionError("This strategy is already on.")
    _update(dep["id"], {"status": "enabled", "pausedAt": None, "offAfterToday": False})
    _log(dep, actor, f"{dep.get('strategyName')} turned on by {_who(actor, dep)}.")
    return "turned_on"


async def _turn_off(dep, actor, body):
    if dep.get("status") in ("paused", "stopped"):
        raise ActionError("This strategy is already off.")
    positions = open_positions(dep["id"])
    if not positions:
        _update(dep["id"], {"status": "paused", "pausedAt": datetime.now(ex.IST), "offAfterToday": False})
        _log(dep, actor, f"{dep.get('strategyName')} turned off by {_who(actor, dep)}.")
        return "turned_off"
    mode = body.get("openPositions")
    if mode == "exit_now":
        summary = await ex._square_off_single_deployment(dep["id"])
        if summary.get("status") == "partial":
            raise ActionError(f"{summary.get('skipped', 0)} position(s) could not be closed and are still open, "
                              "so the strategy was NOT turned off. Retry, or close them in your broker app.")
        _update(dep["id"], {"status": "paused", "pausedAt": datetime.now(ex.IST), "offAfterToday": False})
        _log(dep, actor, f"{dep.get('strategyName')} turned off by {_who(actor, dep)}; "
             f"{summary.get('closed', 0)} position(s) exited.", closed=summary.get("closed", 0))
        return "exited_and_turned_off"
    if mode == "after_today":
        _update(dep["id"], {"offAfterToday": True, "noNewEntriesDate": ex._today()})
        _log(dep, actor, f"{dep.get('strategyName')} will turn off after today ({_who(actor, dep)}); "
             "open positions keep their stop and normal exit, no new entries.")
        return "off_after_today"
    raise ActionError("Positions are open. Choose openPositions = 'exit_now' or 'after_today'.", 400)


async def _cancel_turn_off(dep, actor, body):
    if not dep.get("offAfterToday"):
        raise ActionError("Nothing to cancel.")
    _update(dep["id"], {"offAfterToday": False, "noNewEntriesDate": None})
    _log(dep, actor, f"{dep.get('strategyName')}: turn-off cancelled by {_who(actor, dep)}.")
    return "turn_off_cancelled"


async def _skip_today(dep, actor, body):
    if dep.get("status") not in ("enabled", "ready", "trade_closed"):
        raise ActionError("Only a strategy that is on and not in a trade can skip today.")
    if open_positions(dep["id"]):
        raise ActionError("Positions are open: use 'No new entries today' or 'Exit positions now'.")
    _update(dep["id"], {"status": "disabled_today"})
    _log(dep, actor, f"{dep.get('strategyName')} skipped for today by {_who(actor, dep)}.")
    return "skipped_today"


async def _undo_skip(dep, actor, body):
    if dep.get("status") != "disabled_today":
        raise ActionError("This strategy isn't skipped today.")
    _update(dep["id"], {"status": "enabled", "noNewEntriesDate": None})
    _log(dep, actor, f"{dep.get('strategyName')}: today's skip undone by {_who(actor, dep)}.")
    return "skip_undone"


async def _no_new_entries(dep, actor, body):
    if dep.get("status") not in ACTIVE_STATUSES:
        raise ActionError("This strategy is off.")
    _update(dep["id"], {"noNewEntriesDate": ex._today()})
    _log(dep, actor, f"{dep.get('strategyName')}: no new entries today ({_who(actor, dep)}). "
         "Open positions keep their stop and normal exit.")
    return "no_new_entries"


async def _allow_entries(dep, actor, body):
    if dep.get("offAfterToday"):
        raise ActionError("This strategy is turning off after today: cancel that first.")
    _update(dep["id"], {"noNewEntriesDate": None})
    _log(dep, actor, f"{dep.get('strategyName')}: new entries allowed again today ({_who(actor, dep)}).")
    return "entries_allowed"


async def _exit_now(dep, actor, body):
    summary = await ex._square_off_single_deployment(dep["id"])
    if summary.get("status") == "partial":
        raise ActionError(f"{summary.get('skipped', 0)} position(s) could not be closed and are still open "
                          "(see the Activity log). Tradzo keeps managing them: retry, or close them in your broker app.")
    _log(dep, actor, f"{dep.get('strategyName')}: exit now by {_who(actor, dep)} — "
         f"{summary.get('closed', 0)} position(s) closed; no new entries today.", closed=summary.get("closed", 0))
    return summary


async def _remove(dep, actor, body):
    if dep.get("status") != "paused":
        raise ActionError("Turn the strategy off before removing it.")
    if open_positions(dep["id"]):
        raise ActionError("Positions are still open: exit them first.")
    _update(dep["id"], {"status": "stopped", "stoppedAt": datetime.now(ex.IST)})
    try:
        from google.cloud.firestore_v1 import ArrayRemove
        from google.cloud.firestore_v1.base_query import FieldFilter
        others = [d for d in firebase_service.get_db().collection("userStrategies")
                  .where(filter=FieldFilter("userId", "==", dep.get("userId"))).stream()
                  if d.id != dep["id"] and (d.to_dict() or {}).get("strategyId") == dep.get("strategyId")
                  and (d.to_dict() or {}).get("status") != "stopped"]
        if not others:
            firebase_service.get_db().collection("users").document(dep["userId"]).update(
                {"deployedStrategyIds": ArrayRemove([dep.get("strategyId")])})
    except Exception as exc:  # noqa: BLE001 — cosmetic list only
        log.warning("Could not update deployedStrategyIds for %s: %s", dep.get("userId"), exc)
    _log(dep, actor, f"{dep.get('strategyName')} removed by {_who(actor, dep)}.")
    return "removed"


def _validate_settings(dep: dict, body: dict) -> dict:
    from strategies import vwap_intraday as vw
    upd: dict = {}
    if "multiplier" in body and body["multiplier"] is not None:
        try:
            m = int(body["multiplier"])
        except (TypeError, ValueError):
            raise ActionError("Multiplier must be a whole number.", 400)
        if not 1 <= m <= 50:
            raise ActionError("Multiplier must be between 1 and 50.", 400)
        upd["multiplier"] = m
    if "stockMultipliers" in body and body["stockMultipliers"] is not None:
        if dep.get("strategyCode") != vw.STRATEGY_CODE:
            raise ActionError("Per-stock multiples only apply to VWAP Intraday.", 400)
        raw = body["stockMultipliers"]
        if not isinstance(raw, dict):
            raise ActionError("stockMultipliers must be an object.", 400)
        clean = {}
        for sym, val in raw.items():
            if sym not in vw.SYMBOLS:
                raise ActionError(f"Unknown stock {sym}.", 400)
            try:
                v = int(val)
            except (TypeError, ValueError):
                raise ActionError(f"{sym}: multiple must be a whole number.", 400)
            if not 0 <= v <= vw.MAX_STOCK_MULTIPLIER:
                raise ActionError(f"{sym}: multiple must be 0–{vw.MAX_STOCK_MULTIPLIER}.", 400)
            clean[sym] = v
        upd["stockMultipliers"] = clean
    if "stockAmounts" in body and body["stockAmounts"] is not None:
        if dep.get("strategyCode") != vw.STRATEGY_CODE:
            raise ActionError("Per-stock amounts only apply to VWAP Intraday.", 400)
        raw = body["stockAmounts"]
        if not isinstance(raw, dict):
            raise ActionError("stockAmounts must be an object.", 400)
        from services import vwap_market_data
        mins = vwap_market_data.cached_min_amounts()
        clean_amt = {}
        for sym, val in raw.items():
            if sym not in vw.SYMBOLS:
                raise ActionError(f"Unknown stock {sym}.", 400)
            try:
                a = round(float(val), 2)
            except (TypeError, ValueError):
                raise ActionError(f"{sym}: amount must be a number.", 400)
            if not 0 <= a <= vw.MAX_STOCK_AMOUNT:
                raise ActionError(f"{sym}: amount must be between ₹0 and ₹{vw.MAX_STOCK_AMOUNT:,}.", 400)
            least = int((mins.get(sym) or {}).get("minAmount") or 0)
            if 0 < a < least:
                raise ActionError(f"{sym}: at least ₹{least:,} (previous close ÷ {vw.LEVERAGE}), or 0 to skip it.", 400)
            clean_amt[sym] = a
        if not any(a > 0 for a in clean_amt.values()):
            raise ActionError("Put an amount on at least one stock.", 400)
        upd["stockAmounts"] = clean_amt
        upd["deployedAmount"] = vw.deployed_amount(clean_amt)
    if body.get("deployedAmount") is not None:
        try:
            amt = float(body["deployedAmount"])
        except (TypeError, ValueError):
            raise ActionError("Amount must be a number.", 400)
        if amt < 0:
            raise ActionError("Amount can't be negative.", 400)
        upd["deployedAmount"] = amt
    if body.get("brokerAccountId") and body["brokerAccountId"] != dep.get("brokerAccountId"):
        acc = firebase_service.get_broker_account(body["brokerAccountId"])
        if not acc or acc.get("userId") != dep.get("userId"):
            raise ActionError("That broker account doesn't belong to this user.", 400)
        cfg = firebase_service.get_strategy_config(dep.get("strategyId")) or {}
        allowed = cfg.get("supportedBrokers")
        if allowed and acc.get("broker") not in allowed:
            raise ActionError(f"{dep.get('strategyName')} doesn't support {acc.get('broker')}.", 400)
        if open_positions(dep["id"]):
            raise ActionError("Positions are open on the current account: exit them before switching accounts.")
        upd["brokerAccountId"] = acc["id"] if "id" in acc else body["brokerAccountId"]
        upd["brokerName"] = acc.get("broker")
    return upd


async def _update_settings(dep, actor, body):
    upd = _validate_settings(dep, body)
    if not upd:
        raise ActionError("Nothing to change.", 400)
    upd["settingsUpdatedAt"] = datetime.now(ex.IST)
    _update(dep["id"], upd)
    shown = {k: v for k, v in upd.items() if k != "settingsUpdatedAt"}
    _log(dep, actor, f"{dep.get('strategyName')} settings changed by {_who(actor, dep)} "
         f"(from the next entry): {shown}.", changes=shown)
    return "settings_updated"


async def _lock(dep, actor, body):
    reason = (body.get("reason") or "").strip()[:200]
    if not reason:
        raise ActionError("Give a reason: the user sees it.", 400)
    _update(dep["id"], {"status": "paused", "pausedByAdmin": True, "lockedReason": reason,
                        "pausedAt": datetime.now(ex.IST), "offAfterToday": False})
    _log(dep, actor, f"{dep.get('strategyName')} locked by admin {actor['name']}: {reason}. "
         "Open positions are still exited by the schedule.", "warning")
    return "locked"


async def _unlock(dep, actor, body):
    if not dep.get("pausedByAdmin"):
        raise ActionError("This strategy isn't locked.")
    turn_on = bool(body.get("turnOn", True))
    _update(dep["id"], {"pausedByAdmin": False, "lockedReason": None,
                        **({"status": "enabled", "pausedAt": None} if turn_on else {})})
    _log(dep, actor, f"{dep.get('strategyName')} unlocked by admin {actor['name']}"
         f"{' and turned on' if turn_on else ' (left off)'}.")
    return "unlocked"


_ACTIONS = {
    "turn_on": _turn_on, "turn_off": _turn_off, "cancel_turn_off": _cancel_turn_off,
    "skip_today": _skip_today, "undo_skip": _undo_skip, "no_new_entries": _no_new_entries,
    "allow_entries": _allow_entries, "exit_now": _exit_now, "remove": _remove,
    "update_settings": _update_settings, "lock": _lock, "unlock": _unlock,
}
