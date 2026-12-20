"""Read models for the admin Control Center: one call returns everything the overview shows."""
from __future__ import annotations

import logging
from collections import defaultdict
from datetime import datetime

from google.cloud.firestore_v1.base_query import FieldFilter

from services import deployment_actions as da
from services import execution_service as ex
from services import egress, firebase_service, market_data_sources, position_service

log = logging.getLogger("tradzo.admin.overview")

PRECHECK_TYPES = ("pre_entry_check", "token_invalid")
ORDER_FAIL_TYPES = ("order_failed", "entry_error")
SKIP_TYPES = ("entry_skipped", "token_invalid")


def _iso(v):
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.isoformat()
    if hasattr(v, "timestamp"):
        return datetime.fromtimestamp(v.timestamp(), ex.IST).isoformat()
    return str(v)


def _clean(d: dict, keys) -> dict:
    return {k: (_iso(d.get(k)) if k.endswith("At") else d.get(k)) for k in keys}


def _stream(col: str, *filters) -> list[dict]:
    q = firebase_service.get_db().collection(col)
    for f in filters:
        q = q.where(filter=f)
    return [{**(d.to_dict() or {}), "id": d.id} for d in q.stream()]


def _newest_first(logs: list[dict]) -> list[dict]:
    return sorted(logs, key=lambda l: str(l.get("createdAt") or ""), reverse=True)


def _logs(today: str, *filters, limit: int = 300) -> list[dict]:
    """Today's activity-log entries matching `filters`, newest first, at most `limit` read.

    The overview used to read the whole day's log on every refresh (thousands of documents);
    each query here reads only what the page shows.
    """
    base = firebase_service.get_db().collection("activityLogs").where(filter=FieldFilter("date", "==", today))
    q = base
    for f in filters:
        q = q.where(filter=f)
    try:
        return _newest_first([{**(d.to_dict() or {}), "id": d.id} for d in q.limit(limit).stream()])
    except Exception as exc:  # noqa: BLE001 — e.g. Firestore wants a composite index for this filter
        log.warning("Filtered log query failed (%s); using a capped read of today's log instead.", exc)
        rows = [{**(d.to_dict() or {}), "id": d.id} for d in base.limit(1000).stream()]
        return _newest_first([r for r in rows if all(_matches(r, f) for f in filters)])[:limit]


def _matches(row: dict, f) -> bool:
    field, op, value = getattr(f, "field_path", None), getattr(f, "op_string", "=="), getattr(f, "value", None)
    if op == "in":
        return row.get(field) in (value or [])
    return row.get(field) == value


def _count(today: str, *filters) -> int:
    """Count of today's log entries matching `filters` (a count query: ~1 read per 1000 entries)."""
    q = firebase_service.get_db().collection("activityLogs").where(filter=FieldFilter("date", "==", today))
    for f in filters:
        q = q.where(filter=f)
    try:
        res = q.count(alias="n").get()
        return int(res[0][0].value)
    except Exception as exc:  # noqa: BLE001 — older SDK / emulator: fall back to a capped read
        log.debug("Count query unavailable (%s); counting a capped read instead.", exc)
        return sum(1 for _ in q.limit(1000).stream())


def account_health(acc: dict) -> dict:
    """'ready' | 'expired' | 'login_failed' | 'disconnected', with a one-line reason."""
    if not acc.get("isConnected"):
        return {"state": "disconnected", "reason": "Not connected"}
    if acc.get("lastLoginError"):
        return {"state": "login_failed", "reason": acc["lastLoginError"]}
    if acc.get("needsReauth"):
        return {"state": "expired", "reason": "Needs reconnect"}
    exp = market_data_sources._as_dt(acc.get("expiresAt"))
    if exp and exp <= ex._now_ist() and acc.get("broker") != "kotak":
        return {"state": "expired", "reason": f"Token expired {exp:%d %b %H:%M}"}
    return {"state": "ready", "reason": None}


ACCOUNT_KEYS = ("id", "userId", "broker", "displayName", "brokerAccountId", "isConnected", "needsReauth",
                "connectedAt", "lastRefreshedAt", "expiresAt", "autoLogin", "lastLoginAt", "lastLoginError",
                "kotakSeenIp", "isMarketDataSource", "egressIp", "egressIpDedicated")
DEP_KEYS = ("id", "userId", "strategyId", "strategyCode", "strategyName", "brokerAccountId", "brokerName",
            "deployedAmount", "multiplier", "stockMultipliers", "stockAmounts", "status", "statusUpdatedAt", "deployedAt",
            "pausedByAdmin", "lockedReason", "lastTradedAt", "offAfterToday", "settingsUpdatedAt")
POS_KEYS = ("id", "userId", "userStrategyId", "strategyCode", "symbol", "side", "optionType", "strike",
            "quantity", "entryPrice", "exitPrice", "ltp", "pnl", "unrealizedPnl", "pnlInr", "unrealizedPnlInr",
            "status", "isPaper", "entryAt", "exitAt", "exitReason", "broker")
LOG_KEYS = ("id", "type", "message", "severity", "userId", "userName", "strategyId", "strategyName",
            "isPaper", "createdAt", "metadata")


def _pos_pnl(p: dict) -> float:
    for k in ("pnlInr", "pnl") if p.get("status") not in da.OPEN_STATUSES else ("unrealizedPnlInr", "unrealizedPnl"):
        if p.get(k) is not None:
            try:
                return float(p[k])
            except (TypeError, ValueError):
                return 0.0
    return 0.0


def _vwap_no_stocks(dep: dict) -> bool:
    if dep.get("strategyCode") != ex.VWAP_CODE:
        return False
    from strategies import vwap_intraday as vw
    return not any(a > 0 for a in vw.stock_amounts(dep).values())


def _deployment_rows(deps, positions_by_dep, stale_by_dep, prechecks, accounts) -> list[dict]:
    rows = []
    for d in deps:
        open_pos = [p for p in positions_by_dep.get(d["id"], []) if p.get("status") in da.OPEN_STATUSES]
        open_pos += stale_by_dep.get(d["id"], [])
        pc = prechecks.get((d.get("userId"), d.get("strategyId")))
        acc = accounts.get(d.get("brokerAccountId"))
        today_pos = positions_by_dep.get(d["id"], [])
        rows.append({
            **_clean(d, DEP_KEYS),
            "state": da.view(d, open_pos),
            "precheck": _clean(pc, ("type", "message", "severity", "createdAt")) if pc else None,
            "account": {"label": (acc or {}).get("displayName") or (acc or {}).get("brokerAccountId"),
                        **account_health(acc or {})} if acc else {"label": None, "state": "missing",
                                                                  "reason": "Broker account not found"},
            "tradesToday": len(today_pos),
            "pnlToday": round(sum(_pos_pnl(p) for p in today_pos), 2),
            "noStocksSelected": _vwap_no_stocks(d),
        })
    return rows


def _issues(users, deps_rows, accounts, system_logs, md_active) -> list[dict]:
    out = []
    seen = set()
    for l in system_logs:
        if l.get("severity") == "error" and l.get("type") not in seen:
            seen.add(l.get("type"))
            n = sum(1 for x in system_logs if x.get("type") == l.get("type") and x.get("severity") == "error")
            out.append({"level": "error", "scope": "ALL USERS", "title": l.get("message"),
                        "detail": f"{n} time(s) today · last {(_iso(l.get('createdAt')) or '')[11:16]}",
                        "link": "events"})
    if md_active is None and not market_data_sources.list_sources(use_cache=True):
        out.append({"level": "warning", "scope": "MARKET DATA",
                    "title": "No market data source configured — the app relies on any connected Upstox account",
                    "detail": "Add an Analytics token so prices never depend on a daily login.", "link": "market-data"})
    users_by = {u["id"]: u for u in users}
    for r in deps_rows:
        u = users_by.get(r.get("userId"), {})
        name = u.get("username") or u.get("email") or "User"
        live = u.get("paperTrading", True) is False
        st = r["state"]
        if st["locked"] or r.get("status") in ("paused", "stopped"):
            continue
        if live and r["account"]["state"] != "ready":
            out.append({"level": "error" if r["account"]["state"] == "login_failed" else "warning",
                        "scope": "LIVE WITHOUT BROKER", "userId": r.get("userId"),
                        "title": f"{name} · {r.get('strategyName')}: {r['account']['reason']}",
                        "detail": "This deployment will be skipped until the broker is reconnected.", "link": "user"})
        if r["noStocksSelected"]:
            out.append({"level": "warning", "scope": "WILL NEVER TRADE", "userId": r.get("userId"),
                        "title": f"{name} · VWAP Intraday has every stock multiple at 0",
                        "detail": "Edit its settings to choose stocks.", "link": "user"})
    for u in users:
        if not u.get("uid"):
            out.append({"level": "info", "scope": "USER RECORD", "userId": u["id"],
                        "title": f"{u.get('username') or u.get('email') or u['id']}: user record has no uid field",
                        "detail": "Created outside the app. The dashboard now copes, but the record is incomplete.",
                        "link": "user"})
    order = {"error": 0, "warning": 1, "info": 2}
    return sorted(out, key=lambda i: order.get(i["level"], 3))


def _sorted_issues(items: list[dict]) -> list[dict]:
    order = {"error": 0, "warning": 1, "info": 2}
    return sorted(items, key=lambda i: order.get(i["level"], 3))


def overview() -> dict:
    today = ex._today()
    users = _stream("users")
    accounts_list = _stream("brokerAccounts")
    accounts = {a["id"]: a for a in accounts_list}
    deps = [d for d in _stream("userStrategies") if d.get("status") != "stopped"]
    positions = position_service.get_positions_for_date(today)
    try:
        stale = position_service.get_stale_open_positions(today)
    except Exception as exc:  # noqa: BLE001
        log.warning("Stale positions unavailable: %s", exc)
        stale = []
    system_logs = _logs(today, FieldFilter("userId", "==", None), limit=150)
    precheck_logs = _logs(today, FieldFilter("type", "in", list(PRECHECK_TYPES)), limit=500)
    order_logs = _logs(today, FieldFilter("type", "in", ["order_placed", "order_failed", "deployment_action",
                                                          "square_off"]), limit=300)
    user_logs = _newest_first(precheck_logs + order_logs)

    by_dep, stale_by_dep = defaultdict(list), defaultdict(list)
    for p in positions:
        by_dep[p.get("userStrategyId")].append(p)
    for p in stale:
        stale_by_dep[p.get("userStrategyId")].append(p)
    prechecks = {}
    for l in precheck_logs:                          # newest first: keep the first per (user, strategy)
        if l.get("userId"):
            prechecks.setdefault((l.get("userId"), l.get("strategyId")), l)

    dep_rows = _deployment_rows(deps, by_dep, stale_by_dep, prechecks, accounts)
    md_token, md_active = market_data_sources.get_token()

    user_rows = []
    for u in users:
        mine = [r for r in dep_rows if r.get("userId") == u["id"]]
        accs = [a for a in accounts_list if a.get("userId") == u["id"]]
        last = next((l for l in user_logs if l.get("userId") == u["id"]), None)
        user_rows.append({
            "id": u["id"], "username": u.get("username"), "email": u.get("email"),
            "isAdmin": bool(u.get("isAdmin") or u.get("isSuperUser")),
            "live": u.get("paperTrading", True) is False, "hasUidField": bool(u.get("uid")),
            "accounts": [{"id": a["id"], "broker": a.get("broker"), "label": a.get("displayName"),
                          **account_health(a)} for a in accs],
            "deployments": [{"id": r["id"], "strategyName": r.get("strategyName"), "status": r.get("status"),
                             "locked": r["state"]["locked"]} for r in mine],
            "pnlToday": round(sum(r["pnlToday"] for r in mine), 2),
            "lastActivityAt": _iso(last.get("createdAt")) if last else None,
        })

    open_pos = [p for p in positions if p.get("status") in da.OPEN_STATUSES] + stale
    live_pnl = sum(_pos_pnl(p) for p in positions if not p.get("isPaper"))
    paper_pnl = sum(_pos_pnl(p) for p in positions if p.get("isPaper"))
    dep_on = [r for r in dep_rows if r.get("status") not in ("paused",)]
    kpis = {
        "users": len(users), "liveUsers": sum(1 for u in user_rows if u["live"]),
        "accounts": len(accounts_list),
        "accountsReady": sum(1 for a in accounts_list if account_health(a)["state"] == "ready"),
        "deployments": len(dep_rows), "deploymentsOn": len(dep_on),
        "deploymentsPaused": sum(1 for r in dep_rows if r.get("status") == "paused"),
        "deploymentsLocked": sum(1 for r in dep_rows if r["state"]["locked"]),
        "ordersPlaced": _count(today, FieldFilter("type", "==", "order_placed")),
        "ordersFailed": _count(today, FieldFilter("type", "==", "order_failed")),
        "entriesSkipped": _count(today, FieldFilter("type", "in", list(SKIP_TYPES))),
        "openPositions": len(open_pos), "openLive": sum(1 for p in open_pos if not p.get("isPaper")),
        "pnlLive": round(live_pnl, 2), "pnlPaper": round(paper_pnl, 2),
    }
    try:
        import scheduler
        sched = scheduler.job_status()
    except Exception as exc:  # noqa: BLE001
        sched = {"running": False, "jobs": [], "error": str(exc)}

    return {
        "now": ex._now_ist().isoformat(), "today": today,
        "globalPaper": firebase_service.is_paper_trading(),
        "marketData": {"activeSourceId": md_active, "usable": bool(md_token),
                       "sources": [market_data_sources.public(s) for s in market_data_sources.list_sources(True)]},
        "kpis": kpis,
        "issues": _sorted_issues(_issues(users, dep_rows, accounts, system_logs, md_active)
                                 + egress.issues(users, accounts_list)),
        "users": user_rows,
        "deployments": dep_rows,
        "events": [_clean(l, LOG_KEYS) for l in system_logs[:100]],
        "schedule": sched,
    }


def user_detail(uid: str) -> dict:
    snap = firebase_service.get_db().collection("users").document(uid).get()
    if not snap.exists:
        raise da.ActionError("User not found.", 404)
    u = {**(snap.to_dict() or {}), "id": snap.id}
    today = ex._today()
    accounts_list = _stream("brokerAccounts", FieldFilter("userId", "==", uid))
    accounts = {a["id"]: a for a in accounts_list}
    deps = [d for d in _stream("userStrategies", FieldFilter("userId", "==", uid)) if d.get("status") != "stopped"]
    positions = position_service.get_user_positions_for_date(uid, today)
    try:
        stale = [p for p in position_service.get_stale_open_positions(today) if p.get("userId") == uid]
    except Exception:  # noqa: BLE001
        stale = []
    own = _logs(today, FieldFilter("userId", "==", uid), limit=200)
    system_errors = _logs(today, FieldFilter("userId", "==", None), FieldFilter("severity", "==", "error"), limit=30)
    by_dep, stale_by_dep = defaultdict(list), defaultdict(list)
    for p in positions:
        by_dep[p.get("userStrategyId")].append(p)
    for p in stale:
        stale_by_dep[p.get("userStrategyId")].append(p)
    prechecks = {}
    for l in own:
        if l.get("type") in PRECHECK_TYPES:
            prechecks.setdefault((uid, l.get("strategyId")), l)
    mine = _newest_first(own + system_errors)
    return {
        "user": {"id": u["id"], "username": u.get("username"), "email": u.get("email"),
                 "isAdmin": bool(u.get("isAdmin") or u.get("isSuperUser")), "hasUidField": bool(u.get("uid")),
                 "live": u.get("paperTrading", True) is False, "createdAt": _iso(u.get("createdAt")),
                 "modeChangedAt": _iso(u.get("modeChangedAt")), "modeChangedBy": u.get("modeChangedBy")},
        "accounts": [{**_clean(a, ACCOUNT_KEYS), **{"health": account_health(a)}} for a in accounts_list],
        "staticIp": _static_ip(uid),
        "deployments": _deployment_rows(deps, by_dep, stale_by_dep, prechecks, accounts),
        "positions": [_clean(p, POS_KEYS) for p in sorted(positions + stale, key=lambda p: str(p.get("entryAt") or ""))],
        "log": [{**_clean(l, LOG_KEYS), "system": not l.get("userId")} for l in mine[:100]],
    }


def _static_ip(uid: str) -> dict | None:
    try:
        return egress.user_info(uid)
    except Exception as exc:  # noqa: BLE001
        log.warning("IP pool unavailable for user %s: %s", uid, exc)
        return None


def set_user_mode(uid: str, live: bool, actor: dict) -> dict:
    ref = firebase_service.get_db().collection("users").document(uid)
    snap = ref.get()
    if not snap.exists:
        raise da.ActionError("User not found.", 404)
    ref.update({"paperTrading": not live, "modeChangedAt": ex._now_ist(), "modeChangedBy": actor["name"]})
    data = snap.to_dict() or {}
    ex._log("mode_change", f"{data.get('username') or data.get('email') or 'User'} switched to "
            f"{'LIVE' if live else 'Simulation'} by admin {actor['name']}.", "warning" if live else "info",
            user_id=uid, user_name=data.get("username"))
    return {"live": live}
