"""Execution Engine — orchestrates all daily trading jobs.

Job sequence (weekdays, IST):
  08:00     reset_daily_statuses  — set all userStrategy.status back to "enabled"
  11:55     pre_entry_check       — validate tokens, set status="ready"
  11:59:45  execute_entry         — pre-stage, then place SELL + SL at 12:00:00 sharp
  15:29     execute_exit          — cancel SL orders, square off, set status="trade_closed"
  15:31     eod_cleanup           — compute PnL, log day summary

Entry timing
------------
The entry jobs are scheduled `entry_prestage_lead_seconds` BEFORE the strategy's entry
time, not at it. Everything slow — Firestore reads, token decryption, broker instrument
resolution, the market snapshot — happens during that lead window; then the job sleeps
to the exact entry second and fires every leg of every deployment concurrently. Placing
the job at 12:00:00 instead used to push the first fill out to ~12:00:12.

Design principles:
  - One user's failure must never block another user's execution.
  - Paper mode is checked at the start of each job and propagated to order_service.
  - Idempotency: entry skips deployments that already have open positions today.
  - All meaningful events are written to activityLogs with date + userId.
"""
import asyncio
import logging
import time
from datetime import datetime, date, timedelta
from typing import Any

import pytz

from config import settings
from services import firebase_service, market_data_service, order_service, position_service
from strategies import get_strategy
from utils import logger as activity, token_store

log = logging.getLogger("tradzo.execution")
IST = pytz.timezone("Asia/Kolkata")

NIFTY_CODE = "NIFTY_STRADDLE"
CRUDE_CODE = "CRUDEOILM_STRADDLE"
VWAP_CODE = "VWAP_INTRADAY"
CRUDE_EMA_CODE = "CRUDEOILM_EMA_CROSS"
# Strategies with their own schedule and exit engine (crude_execution / vwap_execution /
# crude_ema_execution): the Nifty jobs (11:55 pre-check, 15:29 exit, 15:31 EOD, SL sync) must
# never touch them.
SELF_MANAGED_CODES = (CRUDE_CODE, VWAP_CODE, CRUDE_EMA_CODE)
# Position statuses that never traded (a VWAP entry reserved but not filled).
NON_TRADE_STATUSES = ("entry_pending", "entry_failed")
# Brokers whose positions/orders the engine can read back (reconciliation, net-position checks).
RECONCILABLE_BROKERS = ("upstox", "jainam", "kotak")


# ── Helpers ───────────────────────────────────────────────────────────────────

def _today() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d")


def _now_ist() -> datetime:
    return datetime.now(IST)


def parse_hms(value: str) -> tuple[int, int, int]:
    """"HH:MM" or "HH:MM:SS" → (hour, minute, second)."""
    parts = [int(p) for p in str(value).split(":")]
    while len(parts) < 3:
        parts.append(0)
    return parts[0], parts[1], parts[2]


def entry_target_dt(entry_time: str) -> datetime:
    """Today's exact entry instant in IST, e.g. "12:00" → 12:00:00.000, "15:29:59" → 15:29:59.000."""
    hour, minute, second = parse_hms(entry_time)
    return _now_ist().replace(hour=hour, minute=minute, second=second, microsecond=0)


async def _sleep_until(target: datetime, label: str) -> None:
    """Block until `target`. Logs (and returns immediately) if we are already late."""
    remaining = (target - _now_ist()).total_seconds()
    if remaining > 0:
        await asyncio.sleep(remaining)
    elif remaining < -0.5:
        log.warning("%s: %.2fs late for %s — firing immediately.",
                    label, -remaining, target.strftime("%H:%M:%S"))


def _to_dt(value: Any) -> datetime:
    """Coerce a Firestore timestamp / ISO string / datetime to an aware datetime."""
    if isinstance(value, datetime):
        return value if value.tzinfo else IST.localize(value)
    if hasattr(value, "timestamp"):
        return datetime.fromtimestamp(value.timestamp(), IST)
    if isinstance(value, str):
        dt = datetime.fromisoformat(value)
        return dt if dt.tzinfo else IST.localize(dt)
    return _now_ist()


def _get_token(account: dict | None) -> str | None:
    if not account or not account.get("isConnected"):
        return None
    if account.get("broker") == "kotak":
        # Kotak: an opaque session handle. Refresh it if today's session is missing — the
        # stored TOTP secret makes this automatic. On failure fall back to the stored handle;
        # calls re-login by themselves if Kotak reports the session invalid.
        from services import kotak_service
        sess = kotak_service.cached_session(account["id"])
        if sess is None or not sess.is_fresh():
            try:
                sess = kotak_service.ensure_session_sync(account["id"])
            except Exception as exc:  # noqa: BLE001
                log.warning("Kotak session refresh for %s failed: %s", account["id"], exc)
        return sess.to_handle() if sess else None
    tokens = token_store.get_tokens(account["id"])
    if not tokens:
        return None
    if tokens.get("broker") == "jainam":
        return tokens.get("interactive_token")
    return tokens.get("access_token")


def _get_jainam_market_data_token(account: dict | None) -> str | None:
    if account:
        tokens = token_store.get_tokens(account["id"])
        if tokens and tokens.get("marketdata_token"):
            return tokens["marketdata_token"]
            
    md_account = firebase_service.get_market_data_account()
    if md_account and md_account.get("broker") == "jainam":
        tokens = token_store.get_tokens(md_account["id"])
        if tokens and tokens.get("marketdata_token"):
            return tokens["marketdata_token"]
            
    for acc in firebase_service.list_broker_accounts():
        if acc.get("broker") == "jainam" and acc.get("isConnected"):
            tokens = token_store.get_tokens(acc["id"])
            if tokens and tokens.get("marketdata_token"):
                return tokens["marketdata_token"]
    return None


async def _aget_token(account: dict | None) -> str | None:
    """`_get_token` for async code: refreshes a Kotak session without blocking the loop."""
    if account and account.get("broker") == "kotak" and account.get("isConnected"):
        from services import kotak_service
        sess = kotak_service.cached_session(account["id"])
        if sess is None or not sess.is_fresh():
            try:
                sess = await kotak_service.ensure_session(account["id"])
            except Exception as exc:  # noqa: BLE001
                log.warning("Kotak session refresh for %s failed: %s", account["id"], exc)
        return sess.to_handle() if sess else None
    return _get_token(account)


def _kotak_ready(account: dict | None) -> bool:
    """Kotak readiness: credentials are stored, so a session can always be (re)created.

    Logs in now if today's session is missing. A failed login flags the account
    (needsReauth + lastLoginError) but never disables the client's strategies — the next
    attempt (pre-entry, or the entry itself) can still recover it.
    """
    if not account or not account.get("isConnected"):
        return False
    from services import kotak_service
    try:
        kotak_service.ensure_session_sync(account["id"])
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning("Kotak session for %s unavailable: %s", account["id"], exc)
        kotak_service.mark_login_failed(account["id"], str(exc))
        return False


def _is_token_valid(account: dict | None) -> bool:
    """True only if the account is connected and has a non-expired token."""
    if not account or not account.get("isConnected"):
        return False
    if account.get("broker") == "kotak":
        return _kotak_ready(account)
    tokens = token_store.get_tokens(account["id"])
    if not tokens:
        log.warning("Token decryption failed for account %s. Marking disconnected.", account["id"])
        firebase_service.mark_broker_account_disconnected(account["id"])
        return False
    token_key = "interactive_token" if tokens.get("broker") == "jainam" else "access_token"
    if not tokens.get(token_key):
        log.warning("Token key missing for account %s. Marking disconnected.", account["id"])
        firebase_service.mark_broker_account_disconnected(account["id"])
        return False
    expiry_raw = account.get("expiresAt")
    if expiry_raw is None:
        return True
    expiry = _to_dt(expiry_raw)
    if expiry <= _now_ist():
        log.warning("Token expired for account %s. Marking disconnected.", account["id"])
        firebase_service.mark_broker_account_disconnected(account["id"])
        return False
    return True


def _accounts_by_id() -> dict[str, dict]:
    return {a["id"]: a for a in firebase_service.list_broker_accounts()}


def _users_by_id() -> dict[str, dict]:
    db = firebase_service.get_db()
    docs = db.collection("users").stream()
    return {d.id: d.to_dict() for d in docs}


# ── Broker/exchange-aware position helpers ────────────────────────────────────

def _exchange(pos: dict) -> str:
    return str(pos.get("exchange") or "NSE").upper()


def _pnl_units(pos: dict) -> float:
    """Underlying units per unit of `quantity` (10 barrels for a Kotak CRUDEOILM qty in lots)."""
    try:
        return float(pos.get("pnlMultiplier") or 1.0)
    except (TypeError, ValueError):
        return 1.0


def _pnl(pos: dict, exit_price: float, qty: float | None = None) -> float:
    """P&L of a position closed at `exit_price`. Option legs are SHORT (sold at entryPrice);
    a position with side="BUY" (VWAP equity longs) is long."""
    q = float(pos.get("quantity") or 0) if qty is None else float(qty)
    diff = float(pos.get("entryPrice") or 0) - float(exit_price or 0)
    if str(pos.get("side") or "").upper() == "BUY":
        diff = -diff
    return diff * q * _pnl_units(pos)


async def _position_ltp(pos: dict, access_token: str | None = None) -> float:
    """Current LTP of a position's instrument, from the right source. Never raises.

    Kotak keys → Kotak quotes (the account's own session); otherwise the Upstox market-data
    feed, preferring `marketDataKey` (set when the traded key isn't an Upstox key, e.g. Jainam
    MCX tokens) over `instrumentKey`.
    """
    key = str(pos.get("instrumentKey") or "")
    try:
        from services import kotak_service
        if kotak_service.is_kotak_key(key):
            handle = access_token if kotak_service.is_handle(access_token) else None
            if handle is None and pos.get("brokerAccountId"):
                sess = kotak_service.cached_session(pos["brokerAccountId"])
                handle = sess.to_handle() if sess else None
            if handle is None:                     # e.g. paper positions priced off Kotak data
                from services import mcx_market_data
                handle = mcx_market_data.cached_data_handle()
            md_key = pos.get("marketDataKey")
            if handle:
                ltp = await kotak_service.get_ltp(handle, key)
                if ltp > 0:
                    return ltp
            if md_key:
                ltp = float(await market_data_service.get_option_ltp(md_key) or 0.0)
                if ltp > 0:
                    return ltp
            if handle and pos.get("expiry") and pos.get("strike") and pos.get("optionType"):
                # Last resort: read the leg off Kotak's option chain (also covers segments the
                # REST quotes API may not serve).
                seg = kotak_service.parse_instrument_key(key)[0]
                underlying = pos.get("underlying") or ("CRUDEOILM" if seg == "mcx_fo" else "NIFTY")
                legs = await kotak_service.option_legs(handle, exchange=seg, underlying=underlying,
                                                       expiry=str(pos["expiry"]), strike=float(pos["strike"]))
                return float(legs[str(pos["optionType"]).upper()]["ltp"] or 0.0)
            return 0.0
        md_key = pos.get("marketDataKey") or key
        ltp = float(await market_data_service.get_option_ltp(md_key) or 0.0) if md_key else 0.0
        if ltp > 0 or str(pos.get("exchange") or "").upper() != "MCX":
            return ltp
        # MCX leg on an Upstox/Jainam key with no Upstox price (no Upstox data source working):
        # read the same contract off Kotak's option chain with the crude data account.
        from services import mcx_market_data
        handle = mcx_market_data.cached_data_handle()
        if handle and pos.get("expiry") and pos.get("strike") and pos.get("optionType"):
            legs = await kotak_service.option_legs(handle, exchange="mcx_fo", underlying="CRUDEOILM",
                                                   expiry=str(pos["expiry"]), strike=float(pos["strike"]))
            return float(legs[str(pos["optionType"]).upper()]["ltp"] or 0.0)
        return 0.0
    except Exception as exc:  # noqa: BLE001
        log.warning("LTP lookup failed for %s: %s", pos.get("symbol") or key, exc)
        return 0.0


def _ltp_fn(pos: dict, access_token: str | None, paper: bool):
    """Async LTP refresher for order retries (None in paper mode)."""
    if paper:
        return None
    return lambda p=pos, t=access_token: _position_ltp(p, t)  # noqa: E731


def _log(
    event_type: str,
    message: str,
    severity: str = "info",
    date_str: str | None = None,
    user_id: str | None = None,
    user_name: str | None = None,
    strategy_id: str | None = None,
    position_id: str | None = None,
    paper: bool = False,
    metadata: dict | None = None,
) -> None:
    if user_id == "system":
        return
    activity.log_activity(
        type=event_type,
        message=message,
        severity=severity,
        date=date_str or _today(),
        userId=user_id,
        userName=user_name,
        strategyId=strategy_id,
        positionId=position_id,
        isPaper=paper,
        metadata=metadata or {},
    )


# ── 08:00 — Reset daily statuses ──────────────────────────────────────────────

def reset_daily_statuses() -> dict:
    """Reset all non-paused userStrategy documents to status='enabled'.

    Called once at 08:00 AM each trading day so the status badges refresh.
    """
    count = firebase_service.reset_all_strategy_statuses_to_enabled()
    log.info("Daily status reset: %d deployment(s) set to 'enabled'.", count)
    try:
        for p in position_service.get_stale_open_positions(_today()):
            _log(
                "stale_position",
                f"{p.get('symbol')} from {p.get('date')} is still marked open in Tradzo. Check your broker "
                f"account; if it is closed there, fix the record.",
                severity="warning",
                date_str=_today(),
                user_id=p.get("userId"),
                strategy_id=p.get("strategyId"),
                position_id=p["id"],
                paper=p.get("isPaper", False),
            )
    except Exception as exc:  # noqa: BLE001
        log.warning("Stale-position check failed: %s", exc)
    _log("daily_reset", f"Daily reset complete — {count} deployment(s) set to enabled.", "info")
    return {"reset": count}


# ── 11:55 — Pre-entry check ───────────────────────────────────────────────────

def pre_entry_check() -> dict:
    """Validate broker tokens for 'enabled' deployments ahead of the 12:00 entry.

    Sets status='ready' for those with valid tokens.
    Logs a warning for those that will be skipped.
    Crude Oil Mini (15:30) has its own pre-check (`crude_execution.pre_entry_check_crude`),
    so it is intentionally excluded here.
    Returns a readiness summary.
    """
    today = _today()
    deployments = firebase_service.list_deployments_by_status("enabled")
    accounts = _accounts_by_id()
    users = _users_by_id()

    ready = skipped = 0
    for dep in deployments:
        if dep.get("pausedByAdmin") or firebase_service.entries_blocked_today(dep, today):
            skipped += 1
            continue

        # Crude (15:25) and VWAP (09:20) have their own pre-checks.
        if dep.get("strategyCode") in SELF_MANAGED_CODES:
            continue

        account = accounts.get(dep.get("brokerAccountId", ""))
        user_id = dep.get("userId")
        user_doc = users.get(user_id, {})
        paper = user_doc.get("paperTrading", True)

        if paper or _is_token_valid(account):
            firebase_service.update_user_strategy_status(dep["id"], "ready")
            ready += 1
        else:
            skipped += 1
            _log(
                "token_invalid",
                f"Skipped {dep.get('strategyName')} for user {dep.get('userId')}: "
                "broker token missing or expired — user must reconnect.",
                severity="warning",
                date_str=today,
                user_id=dep.get("userId"),
                strategy_id=dep.get("strategyId"),
            )

    summary = {"ready": ready, "skipped": skipped}
    log.info("Pre-entry check: %s/%s ready.", ready, ready + skipped)
    _log("pre_entry_check", f"Pre-entry check: {ready} ready, {skipped} skipped.", "info",
         date_str=today, metadata=summary)
    if ready:
        summary["marketData"] = _check_nifty_market_data(today)
    return summary


def _check_nifty_market_data(today: str) -> str:
    """11:55: prove a Nifty price source works and warm the fallback, so 12:00 never waits on it.

    Downloads Upstox's public instrument file (needed by the fallback; too slow to fetch at T-6s),
    then reads the ATM snapshot through the normal path (Upstox → Kotak → public candles) and
    logs which source answered. An error here gives ~5 minutes to fix it before the entry.
    """
    from services import kotak_service, nifty_fallback

    async def _probe():
        try:
            await nifty_fallback.nifty_options()
        except Exception as exc:  # noqa: BLE001
            log.warning("Nifty fallback instrument file unavailable: %s", exc)
        return await market_data_service.get_atm_data()
    try:
        data = kotak_service.run_sync(_probe())
    except Exception as exc:  # noqa: BLE001
        _log("market_data", f"Nifty market data NOT available from any source at pre-check: {exc}",
             "error", date_str=today)
        return "unavailable"
    source = data.get("source") or "upstox"
    if source != "upstox":
        _log("market_data",
             f"Nifty pre-check: Upstox market data failed ({data.get('upstoxError', '')[:160]}) — the 12:00 entry "
             f"will use {source}. Spot {data['spot']:.2f}, ATM {data['atm_strike']}, expiry {data['expiry']}.",
             "warning", date_str=today)
    else:
        log.info("Nifty pre-check: Upstox market data OK (spot %.2f).", data["spot"])
    return source


# ── 12:00 — Execute entry (job runs at 11:59:45, orders fire at 12:00:00) ─────

NIFTY_ENTRY_TIME = "12:00"


def _stage_nifty_deployments(today: str) -> tuple[list[dict], int]:
    """Resolve everything an entry needs that does NOT depend on the market snapshot.

    Runs in the pre-stage window so no Firestore read, token decryption or user lookup
    sits between the entry bell and the first order. Returns (staged, skipped).
    """
    accounts = _accounts_by_id()
    users = _users_by_id()
    all_ready = firebase_service.list_deployments_by_status("ready")
    all_enabled = firebase_service.list_deployments_by_status("enabled")
    deployments = [
        d for d in (all_ready + all_enabled)
        if d.get("strategyCode") == NIFTY_CODE and not d.get("pausedByAdmin")
        and not firebase_service.entries_blocked_today(d, today)
    ]

    staged: list[dict] = []
    skipped = 0

    for dep in deployments:
        # Idempotency: never double-enter a deployment that already traded today.
        if position_service.get_open_positions_for_user_strategy(dep["id"], today):
            log.warning("Deployment %s already has positions today — skipping.", dep["id"])
            skipped += 1
            continue

        user_id = dep.get("userId")
        user_doc = users.get(user_id, {}) or {}
        paper = user_doc.get("paperTrading", True)
        account = accounts.get(dep.get("brokerAccountId", ""))
        user_name = user_doc.get("username") or user_doc.get("email") or "User"
        broker = dep.get("brokerName", "upstox")
        if broker == "kotak" and not paper:
            # The session is (re)validated asynchronously in `_ensure_kotak_sessions`.
            access_token = "kotak_pending" if (account and account.get("isConnected")) else None
        else:
            access_token = _get_token(account) if not paper else "paper_token"

        if not paper and not access_token:
            log.warning("Skipping deployment %s — no valid broker token.", dep["id"])
            _log(
                "token_invalid",
                "Skipped entry — broker token missing or expired. Please reconnect your broker.",
                severity="warning",
                date_str=today,
                user_id=user_id,
                user_name=user_name,
                strategy_id=dep.get("strategyId"),
                paper=paper,
            )
            skipped += 1
            continue

        # Jainam resolves its own exchangeInstrumentID; without the market-data token we
        # would otherwise send an Upstox instrument key to Jainam.
        md_token = _get_jainam_market_data_token(account) if (not paper and broker == "jainam") else None
        if not paper and broker == "jainam" and not md_token:
            log.warning("Skipping deployment %s — no valid Jainam market data token.", dep["id"])
            _log(
                "token_invalid",
                "Skipped entry — Jainam market data token missing or expired. Please reconnect your Jainam account.",
                severity="warning",
                date_str=today,
                user_id=user_id,
                user_name=user_name,
                strategy_id=dep.get("strategyId"),
                paper=paper,
            )
            skipped += 1
            continue

        try:
            strategy = get_strategy(dep.get("strategyCode", dep.get("strategyId", "")))
        except ValueError as exc:
            log.error("Unknown strategy for deployment %s: %s", dep["id"], exc)
            skipped += 1
            continue

        staged.append({
            "dep": dep,
            "strategy": strategy,
            "account": account,
            "paper": paper,
            "access_token": access_token,
            "user_id": user_id,
            "user_name": user_name,
            "broker": broker,
            "lots": dep.get("multiplier", 1),
            "md_token": md_token,
        })

    return staged, skipped


async def _ensure_kotak_sessions(staged: list[dict], today: str) -> list[dict]:
    """Swap the placeholder token of every live Kotak item for a fresh session handle.

    Runs in the pre-stage window; logs in (TOTP + MPIN) if today's session is missing.
    Items whose login fails are dropped with an activity-log warning. Returns kept items.
    """
    from services import kotak_service

    kotak_items = [i for i in staged if i["broker"] == "kotak" and not i["paper"]]
    if not kotak_items:
        return staged
    account_ids = sorted({i["dep"].get("brokerAccountId") for i in kotak_items})

    async def _one(acc_id: str):
        try:
            return acc_id, await kotak_service.ensure_session(acc_id), None
        except Exception as exc:  # noqa: BLE001
            return acc_id, None, exc

    results = await asyncio.gather(*[_one(a) for a in account_ids])
    handles = {a: (sess.to_handle() if sess else None) for a, sess, _ in results}
    errors = {a: err for a, _, err in results if err}
    for acc_id, err in errors.items():
        kotak_service.mark_login_failed(acc_id, str(err))

    kept = []
    for item in staged:
        if item["broker"] != "kotak" or item["paper"]:
            kept.append(item)
            continue
        acc_id = item["dep"].get("brokerAccountId")
        if handles.get(acc_id):
            item["access_token"] = handles[acc_id]
            kept.append(item)
            continue
        _log(
            "token_invalid",
            f"Skipped entry — Kotak login failed: {errors.get(acc_id)}",
            severity="error",
            date_str=today,
            user_id=item["user_id"],
            user_name=item["user_name"],
            strategy_id=item["dep"].get("strategyId"),
            paper=False,
        )
    return kept


async def _resolve_leg_instruments(staged: list[dict], atm_data: dict) -> None:
    """Attach the broker instrument key + reference LTP to every leg, in place.

    Upstox keys come straight from the option chain; Jainam needs one lookup per leg; Kotak
    needs one option-chain call per account. All lookups run concurrently and still inside
    the pre-stage window.
    """
    from services import jainam_service

    leg_map = {
        "CE": (atm_data["ce_key"], atm_data["ce_ltp"]),
        "PE": (atm_data["pe_key"], atm_data["pe_ltp"]),
    }

    lookups = []
    for item in staged:
        legs = item["strategy"].get_entry_legs(
            item["dep"], atm_data["atm_strike"], atm_data["expiry"], item["lots"]
        )
        item["legs"] = legs
        item["orders"] = []
        for leg in legs:
            option_type = leg["optionType"]
            key, ltp = leg_map.get(option_type, ("", 0.0))
            order = {
                "item": item,
                "leg": leg,
                "option_type": option_type,
                "qty": leg["quantity"],
                "tag_prefix": f"NS_{item['dep']['id'][:6].upper()}_{option_type}",
                "instrument_key": key,
                "ltp": ltp,
                "error": None,
                "exchange": "NSE",
                "symbol": f"NIFTY{atm_data['expiry'].replace('-', '')[-4:]}{leg['strike']}{option_type}",
                "pnl_multiplier": 1.0,
                "extra": {},
            }
            item["orders"].append(order)

            if item["md_token"]:
                lookups.append(_resolve_jainam_key(order, item, leg, option_type, jainam_service))

        if item["broker"] == "kotak" and not item["paper"]:
            lookups.append(_resolve_kotak_nifty_keys(item, atm_data))

    if lookups:
        await asyncio.gather(*lookups, return_exceptions=True)


async def _refresh_strike_before_fire(staged: list[dict], atm_data: dict) -> bool:
    """Re-read the spot just before T0; switch the strike if it no longer rounds to the same ATM.

    The snapshot is taken several seconds early so instrument lookups can finish, which means
    the strike can be picked from a price that has since moved. Returns True if it changed.
    Any failure keeps the strike already chosen.
    """
    try:
        # Capped so a slow source can never delay the orders: if it doesn't answer in time the
        # strike chosen a few seconds ago is kept.
        fresh = await asyncio.wait_for(market_data_service.get_nifty_spot(),
                                       float(getattr(settings, "entry_spot_refresh_timeout", 0.5)))
        new_atm = market_data_service.get_atm_strike(fresh)
        if new_atm == atm_data["atm_strike"]:
            atm_data["spot"] = fresh
            return False
        picked = market_data_service.atm_from_chain(
            atm_data["chain"], fresh, date.fromisoformat(atm_data["expiry"])
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("Pre-fire spot refresh failed (%s) - keeping strike %s.", exc or type(exc).__name__,
                    atm_data.get("atm_strike"))
        return False

    old = atm_data["atm_strike"]
    atm_data.update(picked)
    log.warning("Spot moved to %.2f before firing: ATM strike %d -> %d.", fresh, old, picked["atm_strike"])
    _log(
        "entry_strike_adjusted",
        f"Nifty moved to {fresh:.2f} just before entry - strike changed {old} -> {picked['atm_strike']}.",
        "info",
        date_str=_today(),
        metadata={"oldStrike": old, "newStrike": picked["atm_strike"], "spot": fresh},
    )
    await _resolve_leg_instruments(staged, atm_data)
    return True


async def _resolve_kotak_nifty_keys(item: dict, atm_data: dict) -> None:
    """Kotak keys/LTPs for the Nifty ATM CE + PE from Kotak's own option chain."""
    from services import kotak_service
    try:
        legs = await kotak_service.option_legs(
            item["access_token"], exchange="nse_fo", underlying="NIFTY",
            expiry=atm_data["expiry"], strike=atm_data["atm_strike"],
        )
        lot = int(legs.get("lot") or 0)
        for order in item["orders"]:
            leg = legs[order["option_type"]]
            if lot and order["qty"] % lot:
                raise RuntimeError(f"quantity {order['qty']} is not a multiple of Kotak's lot {lot}")
            order["instrument_key"] = leg["key"]
            order["ltp"] = leg["ltp"] or order["ltp"]
            order["symbol"] = leg["symbol"] or order["symbol"]
            order["extra"]["marketDataKey"] = (atm_data["ce_key"] if order["option_type"] == "CE"
                                               else atm_data["pe_key"])
    except Exception as exc:  # noqa: BLE001 — fail this deployment's legs, not the others
        for order in item["orders"]:
            order["error"] = RuntimeError(f"Kotak instrument lookup failed: {exc}")


async def _resolve_jainam_key(order: dict, item: dict, leg: dict, option_type: str, jainam_service) -> None:
    try:
        res = await jainam_service.get_option_instrument(
            token=item["md_token"],
            symbol="NIFTY",
            expiry_date_str=leg["expiry"],
            option_type=option_type,
            strike_price=leg["strike"],
        )
        order["instrument_key"] = str(res["exchangeInstrumentID"])
    except Exception as exc:  # noqa: BLE001 — one leg failing must not stop the rest
        order["error"] = RuntimeError(f"Jainam instrument lookup failed: {exc}")


async def execute_entry(entry_time: str = NIFTY_ENTRY_TIME) -> dict:
    """Enter the Nifty straddle for every eligible deployment at `entry_time` sharp.

    Timeline (default entry 12:00:00, job scheduled at 11:59:45):
      T-15s  stage deployments — Firestore reads, tokens, strategy objects, idempotency
      T-6s   fetch the market snapshot, then resolve broker instrument keys concurrently
      T-0s   fire every SELL MARKET, for every leg of every deployment, concurrently
      T+     attach the protective SL, persist positions, write activity logs

    Only the SELL orders are on the critical path; everything else happens before or
    after. Called with no arguments by the scheduler.
    """
    today = _today()
    target = entry_target_dt(entry_time)
    t_start = time.monotonic()

    # ── Stage 1 (T-lead): everything slow that the market snapshot doesn't gate ──
    staged, skipped = _stage_nifty_deployments(today)
    n_staged = len(staged)
    staged = await _ensure_kotak_sessions(staged, today)
    skipped += n_staged - len(staged)
    if not staged:
        log.info("Entry: no eligible Nifty deployments (%d skipped).", skipped)
        return {"placed": 0, "failed": 0, "skipped": skipped, "elapsedSec": 0.0}

    # Resolve the expiry now (T-15s) so the T-6s snapshot doesn't spend time on it.
    try:
        await market_data_service.get_nearest_expiry()
    except Exception as exc:  # noqa: BLE001 — get_atm_data retries it properly
        log.warning("Early expiry lookup failed: %s", exc)

    # ── Stage 2 (T-6s): market snapshot, as late as instrument resolution allows ──
    md_lead = max(0, int(getattr(settings, "entry_marketdata_lead_seconds", 6)))
    await _sleep_until(target - timedelta(seconds=md_lead), "entry:market-data")
    try:
        atm_data = await market_data_service.get_atm_data()
    except Exception as exc:
        log.error("Market data fetch failed at entry: %s", exc)
        _log("entry_error", f"Market data fetch failed: {exc}", "error", date_str=today)
        return {"placed": 0, "failed": 1, "skipped": skipped}

    paper_global = firebase_service.is_paper_trading()
    log.info(
        "Entry: Nifty spot=%.2f ATM=%d expiry=%s CE=%s PE=%s [global paper=%s] — %d deployment(s)",
        atm_data["spot"], atm_data["atm_strike"], atm_data["expiry"],
        atm_data["ce_key"], atm_data["pe_key"], paper_global, len(staged),
    )
    _log(
        "entry_started",
        f"{entry_time} entry — Nifty {atm_data['atm_strike']} "
        f"CE+PE | expiry {atm_data['expiry']} | paper={paper_global}"
        + (f" | data: {atm_data['source']}" if atm_data.get("source") else ""),
        "info",
        date_str=today,
        paper=paper_global,
        metadata={
            "atmStrike": atm_data["atm_strike"],
            "expiry": atm_data["expiry"],
            "spot": atm_data["spot"],
        },
    )

    # ── Stage 3 (still pre-T0): resolve every leg's broker instrument key ────────
    await _resolve_leg_instruments(staged, atm_data)

    # ── Stage 3b: re-read the spot a moment before T0 and correct the strike if it moved ──
    refresh_lead = float(getattr(settings, "entry_spot_refresh_lead_seconds", 0.6))
    if refresh_lead > 0:
        await _sleep_until(target - timedelta(seconds=refresh_lead), "entry:spot-refresh")
        await _refresh_strike_before_fire(staged, atm_data)
    all_orders = [o for item in staged for o in item["orders"]]

    # ── Stage 4 + 5: fire at exactly T0, then protect + persist ─────────────────
    summary = await _fire_and_protect(staged, all_orders, target, today, t_start,
                                      default_strategy_id="nifty-straddle", default_code=NIFTY_CODE)
    summary["skipped"] = skipped
    log.info("Entry complete: %s", summary)
    return summary


async def _fire_and_protect(staged: list[dict], all_orders: list[dict], target: datetime, today: str,
                            t_start: float, *, default_strategy_id: str, default_code: str) -> dict:
    """Shared entry tail: SELL every leg concurrently at `target`, then SL + persist + log.

    Each order dict carries: item, leg, option_type, qty, tag_prefix, instrument_key, ltp,
    error, exchange ("NSE"/"MCX"), symbol, pnl_multiplier and `extra` (fields merged into the
    position document).
    """
    await _sleep_until(target, "entry")
    fired_at = _now_ist()

    async def _sell(order: dict) -> dict:
        if order["error"]:
            raise order["error"]
        item = order["item"]
        ltp_fn = None
        if not item["paper"] and (item["broker"] in ("upstox", "kotak") or order["extra"].get("marketDataKey")):
            probe = {"instrumentKey": order["instrument_key"], "brokerAccountId": item["dep"].get("brokerAccountId"),
                     "marketDataKey": order["extra"].get("marketDataKey"), "symbol": order.get("symbol")}
            ltp_fn = _ltp_fn(probe, item["access_token"], False)
        try:
            result = await order_service.place_sell_market(
                access_token=item["access_token"],
                instrument_key=order["instrument_key"],
                quantity=order["qty"],
                tag=f"{order['tag_prefix']}_E",
                paper=item["paper"],
                ltp=order["ltp"],
                broker=item["broker"],
                ltp_fn=ltp_fn,
                exchange=order.get("exchange", "NSE"),
            )
        except order_service.OrderNotFilled as exc:
            if exc.filled_qty <= 0:
                rec = await _reconcile_ambiguous_sell(order, item, exc) if exc.ambiguous else None
                if not rec:
                    raise
                # The status was unreadable but the broker shows the short: it filled.
                log.warning("Entry SELL status unknown for %s but broker shows a short of %d - keeping the leg.",
                            order["instrument_key"], rec["qty"])
                order["qty"] = rec["qty"]
                result = rec["result"]
            else:
                # Partially filled: carry the shares that DID fill (with an SL) rather than
                # leaving an unprotected short the position book knows nothing about.
                log.warning("Entry partially filled (%d/%d) for %s — continuing with the filled quantity.",
                            exc.filled_qty, order["qty"], order["instrument_key"])
                order["qty"] = exc.filled_qty
                result = {"order_id": exc.order_id, "fill_price": exc.avg_price}
        order["sell_result"] = result
        order["fill_price"] = result["fill_price"] or order["ltp"]

        # Protect THIS leg immediately — never wait for the other legs (an MCX limit can take
        # several re-pricing rounds) while a filled short sits without a stop-loss.
        order["sl_price"] = None
        order["sl_result"] = None
        order["sl_error"] = None
        try:
            order["sl_price"] = item["strategy"].calculate_sl_price(order["fill_price"])
            limit_fn = getattr(item["strategy"], "sl_limit_price", None)   # e.g. crude: trigger + ₹5
            order["sl_result"] = await order_service.place_sl_market(
                access_token=item["access_token"],
                instrument_key=order["instrument_key"],
                quantity=order["qty"],
                trigger_price=order["sl_price"],
                tag=f"{order['tag_prefix']}_SL",
                paper=item["paper"],
                broker=item["broker"],
                exchange=order.get("exchange", "NSE"),
                limit_price=limit_fn(order["sl_price"]) if limit_fn else None,
            )
        except Exception as exc:  # noqa: BLE001 — recorded below as an unprotected leg
            log.error("Stop-loss placement failed for %s: %s", order.get("symbol"), exc)
            order["sl_error"] = exc
        return order

    outcomes = await asyncio.gather(*[_sell(o) for o in all_orders], return_exceptions=True)
    log.info(
        "Entry fired at %s (%+.3fs vs %s) for %d leg(s); fills settled in %.2fs.",
        fired_at.strftime("%H:%M:%S.%f")[:-3],
        (fired_at - target).total_seconds(),
        target.strftime("%H:%M:%S"),
        len(all_orders),
        time.monotonic() - t_start,
    )

    # ── Attach the protective SL, persist the position, log ──────────────────────
    placed = failed = 0
    per_dep: dict[str, list[int]] = {item["dep"]["id"]: [0, 0] for item in staged}

    for order, outcome in zip(all_orders, outcomes):
        item = order["item"]
        dep = item["dep"]
        option_type = order["option_type"]
        counters = per_dep[dep["id"]]

        if isinstance(outcome, BaseException):
            log.error("Entry (SELL) failed for %s %s: %s", dep["id"], option_type, outcome)
            counters[1] += 1
            _log(
                "order_failed",
                f"Entry failed for {option_type} leg — {outcome}",
                severity="error",
                date_str=today,
                user_id=item["user_id"],
                user_name=item["user_name"],
                strategy_id=dep.get("strategyId"),
                paper=item["paper"],
                metadata={"error": str(outcome), "optionType": option_type},
            )
            continue

        sl_result = order.get("sl_result")
        try:
            leg = order["leg"]
            fill_price = order["fill_price"]
            sell_result = order["sell_result"]
            exchange = order.get("exchange", "NSE")

            # SL was computed from the ACTUAL fill price and placed right after the fill.
            if order.get("sl_error") is not None or sl_result is None:
                raise order.get("sl_error") or RuntimeError("stop-loss was not placed")
            sl_price = order["sl_price"]

            symbol = order["symbol"]
            pos_id = position_service.create_position({
                "date": today,
                "userId": item["user_id"],
                "strategyId": dep.get("strategyId", default_strategy_id),
                "strategyCode": dep.get("strategyCode", default_code),
                "userStrategyId": dep["id"],
                "brokerAccountId": dep.get("brokerAccountId"),
                "broker": item["broker"],
                "instrumentKey": order["instrument_key"],
                "symbol": symbol,
                "optionType": option_type,
                "strike": leg["strike"],
                "expiry": leg["expiry"],
                "quantity": order["qty"],
                "lots": item["lots"],
                "exchange": exchange,
                "pnlMultiplier": order.get("pnl_multiplier", 1.0),
                "entryOrderId": sell_result["order_id"],
                "slOrderId": sl_result["order_id"],
                "entryPrice": fill_price,
                "slPrice": sl_price,
                "status": "open",
                "isPaper": item["paper"],
                "entryAt": fired_at,
                "exitAt": None,
                "exitPrice": None,
                "exitOrderId": None,
                "exitReason": None,
                "pnl": None,
                **order.get("extra", {}),
            })

            _log(
                "order_placed",
                f"[{'PAPER ' if item['paper'] else ''}ENTRY] {symbol} | "
                f"SELL {order['qty']}@₹{fill_price:.2f} | SL ₹{sl_price:.2f}",
                severity="success",
                date_str=today,
                user_id=item["user_id"],
                user_name=item["user_name"],
                strategy_id=dep.get("strategyId"),
                position_id=pos_id,
                paper=item["paper"],
                metadata={
                    "symbol": symbol,
                    "optionType": option_type,
                    "entryPrice": fill_price,
                    "slPrice": sl_price,
                    "quantity": order["qty"],
                    "entryOrderId": sell_result["order_id"],
                    "slOrderId": sl_result["order_id"],
                },
            )
            counters[0] += 1

        except Exception as exc:  # noqa: BLE001
            log.error("Entry (SL/persist) failed for %s %s: %s", dep["id"], option_type, exc)
            counters[1] += 1
            if sl_result is None and not item["paper"]:
                # The SELL filled but no stop-loss could be placed: record the leg anyway so the
                # exit jobs (and the UI) know about this short instead of leaving it orphaned.
                try:
                    position_service.create_position({
                        "date": today,
                        "userId": item["user_id"],
                        "strategyId": dep.get("strategyId", default_strategy_id),
                        "strategyCode": dep.get("strategyCode", default_code),
                        "userStrategyId": dep["id"],
                        "brokerAccountId": dep.get("brokerAccountId"),
                        "broker": item["broker"],
                        "instrumentKey": order["instrument_key"],
                        "symbol": order["symbol"],
                        "optionType": option_type,
                        "strike": order["leg"]["strike"],
                        "expiry": order["leg"]["expiry"],
                        "quantity": order["qty"],
                        "lots": item["lots"],
                        "exchange": order.get("exchange", "NSE"),
                        "pnlMultiplier": order.get("pnl_multiplier", 1.0),
                        "entryOrderId": order["sell_result"]["order_id"],
                        "slOrderId": None,
                        "entryPrice": order["fill_price"],
                        "slPrice": item["strategy"].calculate_sl_price(order["fill_price"]),
                        "status": "open",
                        "isPaper": False,
                        "entryAt": fired_at,
                        "exitAt": None, "exitPrice": None, "exitOrderId": None, "exitReason": None,
                        "pnl": None,
                        "slMissing": True,
                        **order.get("extra", {}),
                    })
                except Exception as e2:  # noqa: BLE001
                    log.error("Could not record unprotected leg %s: %s", order.get("symbol"), e2)
            _log(
                "order_failed",
                f"Entry {option_type} leg SOLD but stop-loss/persist failed — {exc}. "
                f"The leg is OPEN without a stop-loss; it will still be squared off at exit.",
                severity="error",
                date_str=today,
                user_id=item["user_id"],
                user_name=item["user_name"],
                strategy_id=dep.get("strategyId"),
                paper=item["paper"],
                metadata={"error": str(exc), "optionType": option_type},
            )

    for dep_id, (dep_placed, dep_failed) in per_dep.items():
        placed += dep_placed
        failed += dep_failed
        if dep_placed > 0:
            firebase_service.update_user_strategy_status(dep_id, "trade_active")
        elif dep_failed > 0:
            firebase_service.update_user_strategy_status(dep_id, "enabled")

    # Pick the new legs up on the live feed straight away instead of waiting a cycle.
    _refresh_live_feed()

    elapsed = round(time.monotonic() - t_start, 2)
    return {
        "placed": placed,
        "failed": failed,
        "elapsedSec": elapsed,
        "firedAt": fired_at.isoformat(),
        "latencySec": round((fired_at - target).total_seconds(), 3),
    }


def _refresh_live_feed() -> None:
    """Ask the websocket feed to re-read the open-position set. Never raises."""
    try:
        from services import live_feed_service
        live_feed_service.refresh_subscriptions()
    except Exception as exc:  # noqa: BLE001
        log.debug("Live feed subscription refresh skipped: %s", exc)


# Deployment statuses that mean "the user switched this algo off" — the automatic EOD
# exit must NOT place orders for them (admin pauses are exempt: those still get closed).
_HANDS_OFF_STATUSES = ("disabled_today", "stopped", "paused")


def _stopped_reason(user_strategy_id: str | None) -> str | None:
    """Why the automatic exit must leave this deployment alone, or None if it may act."""
    if not user_strategy_id or str(user_strategy_id).startswith("system"):
        return None
    try:
        doc = firebase_service.get_db().collection("userStrategies").document(user_strategy_id).get()
    except Exception as exc:  # noqa: BLE001 — can't read it: don't block a safety exit on that
        log.warning("Could not read status of deployment %s: %s", user_strategy_id, exc)
        return None
    if not doc.exists:
        return None
    data = doc.to_dict() or {}
    if data.get("pausedByAdmin"):
        return None
    status = data.get("status")
    return status if status in _HANDS_OFF_STATUSES else None


async def _broker_exit_quantity(pos: dict, access_token: str, broker: str, pos_paper: bool) -> tuple[int, dict | None]:
    """How many lots-worth of shares the exit BUY should be, per the BROKER's own books.

    Returns (qty, snapshot). qty == 0 means the broker is already flat (closed by hand,
    SL fill, ...) and NO order must be sent. Raises if the broker shows a net-long or the
    position can't be read (Upstox) — buying blind is how a net-long gets created.
    """
    recorded = int(pos.get("quantity") or 0)
    if pos_paper or broker not in RECONCILABLE_BROKERS:
        return recorded, None
    snap = None
    for attempt in range(3):
        snap = await order_service.get_net_position(access_token, pos["instrumentKey"], broker, _exchange(pos))
        if snap is not None:
            break
        await asyncio.sleep(0.5 * (attempt + 1))
    if snap is None:
        if broker == "jainam":
            # Jainam's positions payload is unverified — don't let a parsing gap block exits.
            log.warning("Jainam position unreadable for %s — proceeding on Tradzo's record.", pos.get("symbol"))
            return recorded, None
        raise RuntimeError(
            "could not read the broker's position - not buying blind (risk of going net long)"
        )
    net = snap["net_qty"]
    if net > 0:
        raise RuntimeError(f"broker shows NET LONG {net} for {pos.get('symbol')} - refusing to BUY more")
    short = -net
    return min(recorded, short), snap


def _record_closed_externally(pos: dict, snap: dict | None, today: str, user_name: str, pos_paper: bool,
                              exit_reason: str = "closed_externally",
                              label: str = "CLOSED OUTSIDE TRADZO") -> float:
    """The broker is already flat for this leg: reconcile the record, place nothing."""
    entry = float(pos.get("entryPrice") or 0)
    qty = int(pos.get("quantity") or 0)
    exit_price = float((snap or {}).get("buy_price") or 0)
    realised = (snap or {}).get("realised")
    if realised is not None:
        pnl = float(realised)
    elif exit_price > 0:
        pnl = _pnl(pos, exit_price, qty)
    else:
        pnl = 0.0
    position_service.update_position(pos["id"], {
        "status": "squared_off",
        "exitReason": exit_reason,
        "exitOrderId": None,
        "exitPrice": exit_price or None,
        "exitAt": _now_ist(),
        "pnl": round(pnl, 2),
    })
    _log(
        "square_off",
        f"[{label}] {pos.get('symbol')} | broker already flat - no order placed | "
        f"PnL {pnl:+.2f}" + ("" if realised is not None or exit_price > 0 else " (unknown, recorded as 0)"),
        severity="warning",
        date_str=today,
        user_id=pos.get("userId"),
        user_name=user_name,
        strategy_id=pos.get("strategyId"),
        position_id=pos["id"],
        paper=pos_paper,
        metadata={"symbol": pos.get("symbol"), "pnl": round(pnl, 2), "exitPrice": exit_price or None},
    )
    return pnl


async def _reconcile_failed_exit(pos: dict, access_token: str, broker: str, pos_paper: bool,
                                 today: str, user_name: str, exit_reason: str) -> bool:
    """After an exit 'failure': did the BUY actually fill? Ask the broker, not our logs.

    A timeout or unreadable order status does not mean the order failed. If the broker is
    now flat the leg IS closed — record it, and above all do NOT re-arm a stop-loss on it
    or let the retry pass buy again (that is how a net-long gets created).
    Returns True when the leg was found flat and reconciled.
    """
    if pos_paper or broker not in RECONCILABLE_BROKERS:
        return False
    snap = await order_service.get_net_position(access_token, pos["instrumentKey"], broker, _exchange(pos))
    if snap is None or snap["net_qty"] != 0:
        return False
    _record_closed_externally(pos, snap, today, user_name, pos_paper, exit_reason=exit_reason,
                              label="EXIT CONFIRMED VIA BROKER")
    return True


async def _reconcile_ambiguous_sell(order: dict, item: dict, exc) -> dict | None:
    """Entry SELL outcome unknown: if the broker shows a short, the leg IS open - keep it."""
    if item["paper"] or item["broker"] not in RECONCILABLE_BROKERS:
        return None
    snap = await order_service.get_net_position(item["access_token"], order["instrument_key"], item["broker"],
                                                order.get("exchange", "NSE"))
    if not snap or snap["net_qty"] >= 0:
        return None
    qty = min(-snap["net_qty"], int(order["qty"]))
    return {"qty": qty, "result": {"order_id": exc.order_id, "fill_price": snap["sell_price"] or order["ltp"]}}


async def _rearm_sl_after_failed_exit(pos: dict, access_token: str, broker: str, quantity: int) -> str | None:
    """Put a protective BUY stop back after an exit failed once the old SL was cancelled.

    Without this a failed square-off leaves the short leg naked. Returns the new SL order
    id, or None if it could not be placed.
    """
    try:
        ltp = 0.0
        if broker in ("upstox", "kotak") or pos.get("marketDataKey"):
            ltp = await _position_ltp(pos, access_token)
        trigger = float(pos.get("slPrice") or 0.0)
        if ltp > 0 and trigger <= ltp * 1.02:
            trigger = ltp * 1.10          # a BUY stop's trigger must sit above the market
        if trigger <= 0:
            return None
        trigger = order_service._round_up_tick(trigger, order_service.tick_for(_exchange(pos)))
        limit_fn = None
        try:
            limit_fn = getattr(get_strategy(pos.get("strategyCode") or ""), "sl_limit_price", None)
        except Exception:  # noqa: BLE001 — unknown code: keep the default protective limit
            pass
        res = await order_service.place_sl_market(
            access_token=access_token,
            instrument_key=pos["instrumentKey"],
            quantity=quantity,
            trigger_price=trigger,
            tag=f"SQ_RE_{pos['id'][:8].upper()}",
            paper=False,
            broker=broker,
            exchange=_exchange(pos),
            limit_price=limit_fn(trigger) if limit_fn else None,
        )
        position_service.update_position(pos["id"], {"slOrderId": res["order_id"], "slPrice": trigger})
        return res["order_id"]
    except Exception as exc:  # noqa: BLE001
        log.error("Could not re-arm SL for %s after failed exit: %s", pos.get("id"), exc)
        return None


async def _handle_failed_exit(pos: dict, exc: Exception, access_token: str, broker: str, sl_cancelled: bool) -> str:
    """After a failed square-off BUY: record any partial fill and re-arm the SL.

    Returns a short note to append to the error log entry.
    """
    notes: list[str] = []
    qty = int(pos.get("quantity") or 0)
    try:
        position_service.update_position(pos["id"], {"exitFailedAt": _now_ist()})
    except Exception as e:  # noqa: BLE001
        log.error("Could not flag failed exit on %s: %s", pos.get("id"), e)
    if isinstance(exc, order_service.OrderNotFilled) and exc.filled_qty > 0:
        qty = max(qty - exc.filled_qty, 0)
        try:
            position_service.update_position(pos["id"], {
                "quantity": qty,
                "partialExitQty": exc.filled_qty,
                "partialExitPrice": round(exc.avg_price, 2),
            })
        except Exception as e:  # noqa: BLE001
            log.error("Could not record partial exit on %s: %s", pos.get("id"), e)
        notes.append(f"partially filled {exc.filled_qty}, {qty} still open")
    if sl_cancelled and qty > 0 and broker in RECONCILABLE_BROKERS:
        stray_id = getattr(exc, "order_id", "") if getattr(exc, "ambiguous", False) else ""
        if stray_id:
            # The exit BUY's outcome is unknown and it may still be resting (MCX DAY limit).
            # A stop-loss on top of a live BUY could leave the client net long — kill it first.
            st = await order_service.cancel_until_terminal(access_token, stray_id, broker, total_seconds=10.0)
            if not st or not st.get("terminal"):
                notes.append(f"exit order {stray_id} may still be LIVE - stop-loss NOT re-armed; check the broker app")
                return "; ".join(notes)
        if getattr(exc, "ambiguous", False):
            # The BUY may have filled. A stop-loss on a flat leg would open a LONG when it
            # triggers, so only re-arm if the broker confirms we are still short.
            snap = await order_service.get_net_position(access_token, pos["instrumentKey"], broker, _exchange(pos))
            if snap is None or snap["net_qty"] >= 0:
                notes.append("BUY outcome unknown and broker position unreadable - stop-loss NOT re-armed; "
                             "check the broker app")
                return "; ".join(notes)
        sl_id = await _rearm_sl_after_failed_exit(pos, access_token, broker, qty)
        notes.append("stop-loss re-armed" if sl_id else "STOP-LOSS COULD NOT BE RE-ARMED - position is unprotected")
    return "; ".join(notes)


# ── 15:29 — Execute exit ──────────────────────────────────────────────────────

async def execute_exit(retry: bool = False, strategy_codes: tuple[str, ...] | None = None,
                       label: str = "15:29") -> dict:
    """Square off all remaining open positions at 15:29 PM.

    Deployments the user has stopped (disabled_today / stopped / paused) are skipped, and
    before any BUY the broker's real net position is checked so a leg that was already
    closed by hand is never bought again. `retry=True` (the 15:29:30 pass) only revisits
    legs whose first attempt FAILED — it never touches anything else.

    Steps per open position:
      1. Cancel the SL-M order (it's no longer needed).
      2. Place BUY MARKET to square off the short.
      3. Record exit price and PnL.
      4. Update position.status = 'squared_off'.
    After all positions for a deployment are closed, set status='trade_closed'.
    """
    today = _today()
    paper = firebase_service.is_paper_trading()
    # Default: the 15:29 EOD exit for the NSE intraday (Nifty) strategy. Crude exits at 23:24
    # (strategy_codes=(CRUDE_CODE,)) — never here.
    if strategy_codes:
        wanted = set(strategy_codes)
        open_positions = [
            p for p in position_service.get_exitable_positions_for_date(today)
            if p.get("strategyCode") in wanted
        ]
        if CRUDE_CODE in wanted:
            # MCX legs are carry-forward (NRML): a leg whose exit failed on an earlier day is
            # still open at the broker — close it now rather than let it ride indefinitely.
            try:
                seen = {p["id"] for p in open_positions}
                open_positions += [p for p in position_service.get_stale_open_positions(today)
                                   if p.get("strategyCode") in wanted and p["id"] not in seen]
            except Exception as exc:  # noqa: BLE001
                log.warning("Could not load earlier open %s legs: %s", wanted, exc)
    else:
        open_positions = [
            p for p in position_service.get_exitable_positions_for_date(today)
            if p.get("strategyCode") not in SELF_MANAGED_CODES
        ]
    if retry:
        open_positions = [p for p in open_positions if p.get("exitFailedAt")]
    accounts = _accounts_by_id()

    if not open_positions:
        log.info("No open positions at %s exit time.", label)
        if not retry:
            _log("exit_skipped", f"{label} exit — no open positions found.", "info",
                 date_str=today, paper=paper)
        return {"closed": 0, "failed": 0}

    closed = failed = 0
    closed_deployment_ids: set[str] = set()

    async def _exit_one(pos: dict) -> None:
        nonlocal closed, failed
        # The user switched this algo off: place NO automatic orders for it.
        stopped = _stopped_reason(pos.get("userStrategyId"))
        if stopped:
            log.warning("EOD exit: %s skipped - deployment is '%s'.", pos.get("symbol"), stopped)
            _log(
                "exit_skipped",
                f"{pos.get('symbol')} left untouched - algo is '{stopped}'. If it is still open in "
                f"your broker account, close it yourself (its stop-loss expires at end of day).",
                severity="warning",
                date_str=today,
                user_id=pos.get("userId"),
                strategy_id=pos.get("strategyId"),
                position_id=pos["id"],
                paper=pos.get("isPaper", paper),
                metadata={"deploymentStatus": stopped},
            )
            return

        # Take exclusive ownership before any broker call — a manual square-off or a
        # second /trigger-exit could otherwise be closing this same leg right now.
        if not position_service.claim_position_for_exit(pos["id"]):
            log.info("EOD exit: position %s is already being closed — skipping.", pos["id"])
            return

        # Use the position's own paper flag (set per-user at entry), not the global one.
        pos_paper = pos.get("isPaper", paper)
        # Get access token for this position's account
        account = accounts.get(pos.get("brokerAccountId", ""))
        access_token = await _aget_token(account) if not pos_paper else "paper_token"
        broker = pos.get("broker", "upstox")

        user_name = "User"
        try:
            user_doc = firebase_service.get_db().collection("users").document(pos.get("userId")).get()
            if user_doc.exists:
                user_name = user_doc.to_dict().get("username") or user_doc.to_dict().get("email") or "User"
        except Exception:
            pass

        sl_cancelled = False
        try:
            # Step 1: Cancel the SL-M and CONFIRM it can't fill, before squaring off.
            sl_order_id = pos.get("slOrderId", "")
            sl_state = await order_service.cancel_and_confirm_sl(
                access_token=access_token,
                order_id=sl_order_id,
                paper=pos_paper,
                broker=broker,
            )
            if sl_state["state"] == "unknown":
                # Could not confirm the SL is cancelled — squaring off now risks a double-fill
                # (SL + buy → net long). Leave the position open for the next sync / manual review.
                raise RuntimeError(
                    f"SL {sl_order_id} could not be confirmed cancelled ({sl_state.get('detail') or 'no detail'}) "
                    f"— skipping square-off to avoid double-fill"
                )
            if sl_state["state"] == "filled":
                # The SL already closed the short. Reconcile from the SL fill; do NOT buy again.
                exit_price = sl_state.get("fill_price") or pos.get("slPrice") or pos["entryPrice"]
                pnl = _pnl(pos, exit_price)
                position_service.update_position(pos["id"], {
                    "status": "squared_off",
                    "exitReason": "sl_hit",
                    "exitOrderId": sl_order_id,
                    "exitPrice": exit_price,
                    "exitAt": _now_ist(),
                    "pnl": round(pnl, 2),
                })
                _log(
                    "square_off",
                    f"[{'PAPER ' if pos_paper else ''}EXIT via SL] {pos['symbol']} | "
                    f"SL filled @₹{exit_price:.1f} | PnL ₹{pnl:+.2f}",
                    severity="success" if pnl >= 0 else "warning",
                    date_str=today,
                    user_id=pos.get("userId"),
                    user_name=user_name,
                    strategy_id=pos.get("strategyId"),
                    position_id=pos["id"],
                    paper=pos_paper,
                    metadata={"symbol": pos["symbol"], "exitPrice": exit_price, "pnl": round(pnl, 2)},
                )
                closed += 1
                closed_deployment_ids.add(pos.get("userStrategyId", ""))
                return

            sl_cancelled = bool(sl_order_id) and not pos_paper
            if not sl_order_id and not pos_paper and broker == "kotak":
                # No stop-loss on record (its placement failed or timed out). If one reached
                # Kotak anyway it would open a LONG after this buy-back — cancel any open BUY.
                from services import kotak_service
                try:
                    stray = await kotak_service.cancel_open_orders(access_token, pos["instrumentKey"], "B")
                    if stray:
                        log.warning("Cancelled stray open BUY order(s) %s on %s before exit.", stray, pos.get("symbol"))
                except Exception as exc:  # noqa: BLE001
                    raise RuntimeError(f"could not verify there is no stray stop-loss order: {exc}") from exc

            # Step 1b: trust the BROKER, not our record. Already flat -> nothing to buy;
            # smaller than recorded -> buy only what is really short.
            exit_qty, snap = await _broker_exit_quantity(pos, access_token, broker, pos_paper)
            if exit_qty <= 0:
                _record_closed_externally(pos, snap, today, user_name, pos_paper)
                closed += 1
                closed_deployment_ids.add(pos.get("userStrategyId", ""))
                return

            # Step 2: Get current LTP (prices the exit order and the PnL calculation)
            current_ltp = 0.0
            ltp_fn = None
            if pos_paper:
                current_ltp = await _position_ltp(pos)
            elif broker in ("upstox", "kotak") or pos.get("marketDataKey"):
                current_ltp = await _position_ltp(pos, access_token)
                ltp_fn = _ltp_fn(pos, access_token, False)

            # Step 3: BUY to square off (SL is confirmed cancelled). Brokers no longer take
            # API MARKET orders, so this is a protected IOC limit; it raises OrderNotFilled
            # if it can't fill — we must NOT mark the leg closed in that case.
            tag = f"SQ_{pos['id'][:8].upper()}"
            buy_result = await order_service.place_buy_market(
                access_token=access_token,
                instrument_key=pos["instrumentKey"],
                quantity=exit_qty,
                tag=tag,
                paper=pos_paper,
                ltp=current_ltp,
                broker=broker,
                ltp_fn=ltp_fn,
                ref_fallback=float(pos.get("slPrice") or pos.get("entryPrice") or 0.0),
                exchange=_exchange(pos),
            )
            exit_price = buy_result["fill_price"] or current_ltp or pos["entryPrice"]

            # Step 4: Calculate PnL (we SOLD entry, BUY to close → profit if exit < entry)
            pnl = _pnl(pos, exit_price)

            position_service.update_position(pos["id"], {
                "status": "squared_off",
                "exitReason": "eod_exit",
                "exitOrderId": buy_result["order_id"],
                "exitPrice": exit_price,
                "exitAt": _now_ist(),
                "pnl": round(pnl, 2),
            })

            _log(
                "square_off",
                f"[{'PAPER ' if pos_paper else ''}EXIT] {pos['symbol']} | "
                f"BUY {pos['quantity']}@₹{exit_price:.2f} | PnL ₹{pnl:+.2f}",
                severity="success" if pnl >= 0 else "warning",
                date_str=today,
                user_id=pos.get("userId"),
                user_name=user_name,
                strategy_id=pos.get("strategyId"),
                position_id=pos["id"],
                paper=pos_paper,
                metadata={
                    "symbol": pos["symbol"],
                    "entryPrice": pos["entryPrice"],
                    "exitPrice": exit_price,
                    "quantity": pos["quantity"],
                    "pnl": round(pnl, 2),
                },
            )
            closed += 1
            closed_deployment_ids.add(pos.get("userStrategyId", ""))

        except Exception as exc:  # noqa: BLE001
            log.error("Exit failed for position %s: %s", pos["id"], exc)
            if await _reconcile_failed_exit(pos, access_token, broker, pos_paper, today, user_name, "eod_exit"):
                closed += 1
                closed_deployment_ids.add(pos.get("userStrategyId", ""))
                return
            failed += 1
            # The SL was cancelled before the BUY — put protection back and record any
            # partial fill BEFORE releasing the claim, so the 15:29:30 retry sees true state.
            recovery = await _handle_failed_exit(pos, exc, access_token, broker, sl_cancelled)
            # Give the claim back so a retry or manual square-off can pick this leg up
            # immediately rather than waiting out the staleness window.
            position_service.release_position_claim(pos["id"])
            _log(
                "exit_error",
                f"Exit failed for {pos.get('symbol')} — {exc}" + (f" [{recovery}]" if recovery else ""),
                severity="error",
                date_str=today,
                user_id=pos.get("userId"),
                user_name=user_name,
                strategy_id=pos.get("strategyId"),
                position_id=pos["id"],
                paper=pos_paper,
                metadata={"error": str(exc)},
            )

    # Every leg at once: one after another, the 2nd/3rd leg (or user) exited seconds late.
    await asyncio.gather(*[_exit_one(p) for p in open_positions])

    # Mark all closed user deployments as trade_closed
    for dep_id in closed_deployment_ids:
        if dep_id and not dep_id.startswith("system"):
            try:
                firebase_service.update_user_strategy_status(dep_id, "trade_closed")
            except Exception as e:
                log.warning("Could not update userStrategy status for %s: %s", dep_id, e)

    summary = {"closed": closed, "failed": failed, "paper": paper}
    log.info("Exit complete: %s", summary)
    return summary


# ── 15:31 — EOD cleanup ───────────────────────────────────────────────────────

def eod_cleanup(strategy_codes: tuple[str, ...] | None = None, label: str = "EOD") -> dict:
    """Compute per-deployment day PnL and write a day summary to activityLogs.

    Called at 15:31 after the Nifty exit (Crude excluded — it is still open then), and at
    23:26 for Crude only (`strategy_codes=(CRUDE_CODE,)`).
    """
    today = _today()
    paper = firebase_service.is_paper_trading()
    positions = position_service.get_positions_for_date(today)
    if strategy_codes:
        positions = [p for p in positions if p.get("strategyCode") in set(strategy_codes)]
    else:
        positions = [p for p in positions if p.get("strategyCode") not in SELF_MANAGED_CODES]
    positions = [p for p in positions if p.get("status") not in NON_TRADE_STATUSES]

    # Group by userId + strategyId
    user_pnl: dict[str, float] = {}
    for pos in positions:
        if pos.get("userId") == "system":
            continue
        key = f"{pos.get('userId')}_{pos.get('strategyId')}"
        user_pnl[key] = user_pnl.get(key, 0.0) + (pos.get("pnl") or 0.0)

    total_pnl = sum(user_pnl.values())

    _log(
        "day_summary",
        f"[{'PAPER ' if paper else ''}{label}] {today} — "
        f"{len(positions)} legs | {len(user_pnl)} users | total PnL ₹{total_pnl:+.2f}",
        severity="info",
        date_str=today,
        paper=paper,
        metadata={
            "totalPositions": len(positions),
            "uniqueUsers": len(user_pnl),
            "totalPnl": round(total_pnl, 2),
        },
    )

    log.info("EOD cleanup complete. Total PnL: ₹%.2f across %d user(s).", total_pnl, len(user_pnl))
    return {"positions": len(positions), "users": len(user_pnl), "totalPnl": round(total_pnl, 2)}


# One in-flight manual square-off per deployment. A double-clicked button sends the
# request two or three times; without this they interleave and each places its own BUY.
# The Firestore claim below is the authoritative guard (it also covers multiple backend
# instances) — this lock just makes the duplicates wait instead of racing.
_squareoff_locks: dict[str, asyncio.Lock] = {}


def _squareoff_lock(user_strategy_id: str) -> asyncio.Lock:
    lock = _squareoff_locks.get(user_strategy_id)
    if lock is None:
        lock = _squareoff_locks[user_strategy_id] = asyncio.Lock()
    return lock


def _deployment_code(user_strategy_id: str) -> str | None:
    try:
        doc = firebase_service.get_db().collection("userStrategies").document(user_strategy_id).get()
        return (doc.to_dict() or {}).get("strategyCode") if doc.exists else None
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not read deployment %s: %s", user_strategy_id, exc)
        return None


async def square_off_single_deployment(user_strategy_id: str) -> dict:
    """Square off open positions for a single userStrategy deployment immediately.

    Safe to call concurrently: duplicate requests serialise on the deployment lock and
    then find every position already claimed, so they close nothing and return closed=0.
    """
    async with _squareoff_lock(user_strategy_id):
        return await _square_off_single_deployment(user_strategy_id)


async def _square_off_single_deployment(user_strategy_id: str) -> dict:
    today = _today()
    paper = firebase_service.is_paper_trading()
    all_positions = position_service.get_open_positions_for_user_strategy(user_strategy_id, today)
    if any(p.get("strategyCode") == VWAP_CODE for p in all_positions) or _deployment_code(user_strategy_id) == VWAP_CODE:
        # Equity longs AND shorts — closed by the VWAP engine (side-aware), not by a blanket BUY.
        from services import vwap_execution
        return await vwap_execution.square_off_deployment(user_strategy_id)
    if any(p.get("strategyCode") == CRUDE_EMA_CODE for p in all_positions) \
            or _deployment_code(user_strategy_id) == CRUDE_EMA_CODE:
        # Futures longs AND shorts with a broker stop to cancel first — the Crude 12.26 engine.
        from services import crude_ema_execution
        return await crude_ema_execution.square_off_deployment(user_strategy_id)
    # "closing" is included so an exit abandoned by a crashed request can be retried.
    open_positions = [
        p for p in all_positions
        if p.get("status") in ("open", position_service.CLOSING_STATUS)
    ]
    accounts = _accounts_by_id()

    if not open_positions:
        # If no positions are open, just disable the strategy for today
        firebase_service.update_user_strategy_status(user_strategy_id, "disabled_today")
        return {"closed": 0, "status": "disabled_today"}

    closed = skipped = 0
    for pos in open_positions:
        # Take exclusive ownership of this exit before any broker call.
        if not position_service.claim_position_for_exit(pos["id"]):
            log.info("Square-off: position %s is already being closed — skipping.", pos["id"])
            skipped += 1
            continue

        account = accounts.get(pos.get("brokerAccountId", ""))
        pos_paper = pos.get("isPaper", paper)  # per-position paper flag, not the global one
        access_token = await _aget_token(account) if not pos_paper else "paper_token"
        broker = pos.get("broker", "upstox")
        delta_creds = None
        if not pos_paper and broker == "delta" and account:
            tokens = token_store.get_tokens(account["id"])
            if tokens and tokens.get("broker") == "delta":
                delta_creds = {"api_key": tokens.get("api_key"), "api_secret": tokens.get("api_secret")}

        user_name = "User"
        try:
            user_doc = firebase_service.get_db().collection("users").document(pos.get("userId")).get()
            if user_doc.exists:
                user_name = user_doc.to_dict().get("username") or user_doc.to_dict().get("email") or "User"
        except Exception:
            pass

        # 1. Cancel the SL-M and CONFIRM it can't fill, before squaring off.
        sl_order_id = pos.get("slOrderId", "")
        try:
            sl_state = await order_service.cancel_and_confirm_sl(
                access_token=access_token,
                order_id=sl_order_id,
                paper=pos_paper,
                broker=broker,
                delta_creds=delta_creds,
                product_id=pos.get("instrumentKey"),
            )
        except Exception as exc:  # noqa: BLE001
            log.error("Manual exit: SL cancel raised for %s — releasing claim: %s", pos["id"], exc)
            position_service.release_position_claim(pos["id"])
            skipped += 1
            continue

        if sl_state["state"] == "unknown":
            # Can't confirm the SL is gone — skip this leg to avoid a double-fill; leave it open.
            log.error("Manual exit: SL %s not confirmed cancelled for %s — skipping square-off.", sl_order_id, pos["id"])
            _log(
                "exit_error",
                f"Square-off skipped for {pos.get('symbol')} — stop-loss could not be confirmed cancelled. Retry shortly.",
                severity="error",
                date_str=today,
                user_id=pos.get("userId"),
                user_name=user_name,
                strategy_id=pos.get("strategyId"),
                position_id=pos["id"],
                paper=pos_paper,
                metadata={"slOrderId": sl_order_id},
            )
            # Hand the position back so the next attempt (or the EOD job) can retry it.
            position_service.release_position_claim(pos["id"])
            skipped += 1
            continue

        if sl_state["state"] == "filled":
            # SL already closed the short — reconcile, don't buy again.
            exit_price = sl_state.get("fill_price") or pos.get("slPrice") or pos["entryPrice"]
            exit_order_id = sl_order_id
            exit_reason = "sl_hit"
        else:
            # 2. Get current LTP + place BUY MARKET to close (SL confirmed cancelled).
            #    The SL is already cancelled here, so a failure must NOT release the claim
            #    silently without saying so — log loudly and leave it for the EOD job.
            try:
                exit_qty, snap = await _broker_exit_quantity(pos, access_token, broker, pos_paper)
                if exit_qty <= 0:
                    _record_closed_externally(pos, snap, today, user_name, pos_paper)
                    closed += 1
                    continue
                if broker == "delta":
                    current_ltp = await market_data_service.get_option_ltp(pos["instrumentKey"])
                else:
                    current_ltp = await _position_ltp(pos, None if pos_paper else access_token)
                tag = f"SQ_MAN_{pos['id'][:6].upper()}"
                buy_result = await order_service.place_buy_market(
                    access_token=access_token,
                    instrument_key=pos["instrumentKey"],
                    quantity=exit_qty,
                    tag=tag,
                    paper=pos_paper,
                    ltp=current_ltp,
                    broker=broker,
                    delta_creds=delta_creds,
                    ltp_fn=_ltp_fn(pos, access_token, False)
                    if (not pos_paper and (broker in ("upstox", "kotak") or pos.get("marketDataKey"))) else None,
                    ref_fallback=float(pos.get("slPrice") or pos.get("entryPrice") or 0.0),
                    exchange=_exchange(pos),
                )
            except Exception as exc:  # noqa: BLE001
                log.error("Manual exit: square-off BUY failed for %s: %s", pos["id"], exc)
                if await _reconcile_failed_exit(pos, access_token, broker, pos_paper, today, user_name, "manual_exit"):
                    closed += 1
                    continue
                recovery = await _handle_failed_exit(
                    pos, exc, access_token, broker, sl_cancelled=bool(sl_order_id) and not pos_paper,
                )
                if recovery:
                    exc = RuntimeError(f"{exc} [{recovery}]")
                _log(
                    "exit_error",
                    f"Square-off failed for {pos.get('symbol')} — {exc}. "
                    f"The stop-loss was cancelled; this leg needs attention.",
                    severity="error",
                    date_str=today,
                    user_id=pos.get("userId"),
                    user_name=user_name,
                    strategy_id=pos.get("strategyId"),
                    position_id=pos["id"],
                    paper=pos_paper,
                    metadata={"error": str(exc)},
                )
                position_service.release_position_claim(pos["id"])
                skipped += 1
                continue
            exit_price = buy_result["fill_price"] or current_ltp
            exit_order_id = buy_result["order_id"]
            exit_reason = "manual_exit"

        # 4. Calculate PnL
        pnl = _pnl(pos, exit_price)

        position_service.update_position(pos["id"], {
            "status": "squared_off",
            "exitReason": exit_reason,
            "exitOrderId": exit_order_id,
            "exitPrice": exit_price,
            "exitAt": _now_ist(),
            "pnl": round(pnl, 2),
        })

        _log(
            "square_off",
            f"[MANUAL EXIT{' via SL' if exit_reason == 'sl_hit' else ''}] {pos['symbol']} | "
            f"BUY {pos['quantity']}@₹{exit_price:.1f} | PnL {pnl:+.2f}",
            severity="success" if pnl >= 0 else "warning",
            date_str=today,
            user_id=pos.get("userId"),
            user_name=user_name,
            strategy_id=pos.get("strategyId"),
            position_id=pos["id"],
            paper=pos_paper,
            metadata={
                "symbol": pos["symbol"],
                "entryPrice": pos["entryPrice"],
                "exitPrice": exit_price,
                "quantity": pos["quantity"],
                "pnl": round(pnl, 2),
            },
        )
        closed += 1

    if skipped:
        # A leg is still open. Do NOT mark the algo stopped: a stopped algo is skipped by the
        # EOD exit, which would leave this leg open (and its stop-loss expiring) overnight.
        return {"closed": closed, "skipped": skipped, "status": "partial"}

    # Set status to disabled_today so that EOD job does not process it again and it does not re-enter today
    firebase_service.update_user_strategy_status(user_strategy_id, "disabled_today")
    return {"closed": closed, "skipped": skipped, "status": "disabled_today"}


async def sync_order_statuses() -> dict:
    """Sync order status for active open positions to catch stop-loss triggers."""
    now = _now_ist()
    # Trading window: Nifty 12:00–15:29, Crude 15:30–23:24 (23:50 in US winter time).
    if now.hour < 12:
        return {"status": "outside_market_hours", "hour": now.hour}
    if now.hour == 12 and now.minute == 0:
        return {"status": "skipping_exact_entry"}
    # The crude entry/exit fire in the last second of a minute, so their orders and stops settle in
    # the next one: skip the minute they fire in and the one after.
    crude_entry_h, crude_entry_m, _ = parse_hms(str(getattr(settings, "crude_entry_time", "15:29:59")))
    from services import crude_execution
    crude_exit_h, crude_exit_m, _ = parse_hms(crude_execution.exit_time())
    busy = set()
    for h, m in ((crude_entry_h, crude_entry_m), (crude_exit_h, crude_exit_m)):
        busy.add((h, m))
        busy.add(divmod(h * 60 + m + 1, 60))
    if (now.hour, now.minute) in busy:
        return {"status": "skipping_crude_entry_exit_minute"}

    today = _today()
    # VWAP positions have no broker stop order: their stops are run by vwap_execution. Crude 12.26
    # (long AND short futures) syncs its own stops in crude_ema_execution.sync.
    open_positions = [p for p in position_service.get_open_positions_for_date(today)
                      if p.get("strategyCode") not in (VWAP_CODE, CRUDE_EMA_CODE)]
    if now.hour >= 18 and not any(p.get("strategyCode") == CRUDE_CODE for p in open_positions):
        return {"status": "outside_market_hours", "hour": now.hour}

    # At 15:29 the Nifty EOD exit runs; don't race it.
    if now.hour == 15 and now.minute == 29:
        return {"status": "skipping_exact_exit"}

    if not open_positions:
        return {"synced": 0, "hits": 0}

    paper = firebase_service.is_paper_trading()
    accounts = _accounts_by_id()
    synced = hits = 0

    for pos in open_positions:
        if pos.get("status") != "open":
            continue

        user_id = pos.get("userId")
        account = accounts.get(pos.get("brokerAccountId", ""))
        user_name = "User"
        try:
            user_doc = firebase_service.get_db().collection("users").document(user_id).get()
            if user_doc.exists:
                user_name = user_doc.to_dict().get("username") or user_doc.to_dict().get("email") or "User"
        except Exception:
            pass

        # Paper mode trigger simulation for other strategies
        if pos.get("isPaper"):
            try:
                current_ltp = await _position_ltp(pos)
                if current_ltp > 0 and current_ltp >= pos["slPrice"]:
                    if not position_service.claim_position_for_exit(pos["id"]):
                        log.info("Sync: %s is already being closed — skipping paper SL.", pos["id"])
                        continue
                    pnl = _pnl(pos, pos["slPrice"])
                    position_service.update_position(pos["id"], {
                        "status": "sl_hit",
                        "exitReason": "sl_hit",
                        "exitPrice": pos["slPrice"],
                        "exitAt": _now_ist(),
                        "pnl": round(pnl, 2),
                    })
                    _log(
                        "sl_hit",
                        f"[PAPER SL HIT] {pos['symbol']} | Triggered at ₹{pos['slPrice']:.1f} | PnL {pnl:+.2f}",
                        severity="error",
                        date_str=today,
                        user_id=user_id,
                        user_name=user_name,
                        strategy_id=pos.get("strategyId"),
                        position_id=pos["id"],
                        paper=True,
                    )
                    hits += 1
                synced += 1
            except Exception as e:
                log.error("Paper SL simulation failed for position %s: %s", pos["id"], e)
            continue

        # Live trading status query
        broker = pos.get("broker", "upstox")
        account = accounts.get(pos.get("brokerAccountId", ""))
        access_token = await _aget_token(account)
        if not access_token:
            continue

        sl_order_id = pos.get("slOrderId")
        if not sl_order_id:
            continue

        try:
            is_hit = False
            exit_price = 0.0

            if broker == "upstox":
                order_data = await order_service.get_order_details(access_token, sl_order_id)
                if order_data.get("status", "").lower() == "complete":
                    is_hit = True
                    exit_price = float(order_data.get("average_price") or order_data.get("trigger_price") or pos["slPrice"])
            
            elif broker == "jainam":
                from services import jainam_service
                history = await jainam_service.get_order_history(access_token, sl_order_id)
                if history:
                    latest = history[-1]
                    if latest.get("orderstatus", "").upper() == "FILLED":
                        is_hit = True
                        exit_price = float(latest.get("averageprice") or latest.get("stopPrice") or pos["slPrice"])

            elif broker == "kotak":
                from services import kotak_service
                st = await kotak_service.order_state(access_token, sl_order_id)
                if st["status"] == "complete":
                    is_hit = True
                    exit_price = float(st["avg_price"] or st["trigger"] or pos["slPrice"])
                elif st["status"] in ("rejected", "cancelled") and st["filled_qty"] <= 0:
                    # The stop-loss is gone without filling (e.g. rejected by RMS / price band):
                    # the short leg is unprotected. Flag it loudly once.
                    if not pos.get("slAlertedAt"):
                        position_service.update_position(pos["id"], {"slAlertedAt": _now_ist(),
                                                                     "slMissing": True})
                        _log(
                            "exit_error",
                            f"Stop-loss for {pos.get('symbol')} is {st['status']} at Kotak "
                            f"({st['message'] or 'no reason given'}) — the leg is open WITHOUT a "
                            f"stop-loss until the scheduled exit.",
                            severity="error",
                            date_str=today,
                            user_id=user_id,
                            user_name=user_name,
                            strategy_id=pos.get("strategyId"),
                            position_id=pos["id"],
                            paper=False,
                        )

            if is_hit:
                if not position_service.claim_position_for_exit(pos["id"]):
                    log.info("Sync: %s is already being closed — skipping SL reconcile.", pos["id"])
                    continue
                pnl = _pnl(pos, exit_price)
                position_service.update_position(pos["id"], {
                    "status": "sl_hit",
                    "exitReason": "sl_hit",
                    "exitPrice": exit_price,
                    "exitAt": _now_ist(),
                    "pnl": round(pnl, 2),
                })
                _log(
                    "sl_hit",
                    f"[SL HIT] {pos['symbol']} | Triggered at ₹{exit_price:.2f} | PnL {pnl:+.2f}",
                    severity="error",
                    date_str=today,
                    user_id=user_id,
                    user_name=user_name,
                    strategy_id=pos.get("strategyId"),
                    position_id=pos["id"],
                    paper=False,
                )
                hits += 1
            synced += 1
        except Exception as e:
            log.error("Failed to sync order status for position %s: %s", pos["id"], e)

    return {"synced": synced, "hits": hits}



# ── Legacy stubs (kept for backward compat / readiness endpoint) ──────────────

def get_cached_readiness() -> dict:
    """Return a simple readiness snapshot (used by /execution/readiness)."""
    deployments = firebase_service.list_deployments_by_status("ready")
    enabled = firebase_service.list_deployments_by_status("enabled")
    return {
        "computedAt": _now_ist().isoformat(),
        "totalDeployments": len(deployments) + len(enabled),
        "readyDeployments": len(deployments),
        "paperTrading": firebase_service.is_paper_trading(),
    }


def compute_readiness() -> dict:
    return pre_entry_check()


def refresh_broker_tokens() -> dict:
    """Flag expired broker tokens as needing re-authentication."""
    flagged = 0
    for account in firebase_service.list_broker_accounts():
        if not account.get("isConnected"):
            continue
        if account.get("broker") == "kotak":
            continue  # Kotak re-logs in automatically with the stored TOTP secret.
        tokens = token_store.get_tokens(account["id"])
        if not tokens:
            continue
        expiry_raw = account.get("expiresAt")
        if expiry_raw is None:
            continue
        if _to_dt(expiry_raw) <= _now_ist():
            firebase_service.update_broker_account(
                account["id"], {"needsReauth": True}
            )
            token_store.delete_tokens(account["id"])
            flagged += 1
            _log(
                "token_expired",
                "Broker token expired — user must reconnect.",
                severity="warning",
                user_id=account.get("userId"),
                metadata={"accountId": account["id"]},
            )
    log.info("Token sweep: %d account(s) flagged.", flagged)
    return {"flagged": flagged}
