"""VWAP Intraday (5 NSE stocks, MIS) — scheduled jobs and order flow. Rules: strategies/vwap_intraday.py.

Schedule (IST, Mon–Fri; see scheduler.py)
-----------------------------------------
  09:20             pre_open_check   — NSE tokens, this month's quantities, broker readiness
  09:44:57–14:59:57 run_checkpoint   — every minute: stage at :57, read prices at :59, then
                                       * xx:14/29/44/59: VWAP-stop check on the 15-minute close,
                                                         and (09:44 … 14:44) new entries
                                       * other minutes : only finish an exit that failed earlier
                                         (no trailing stop — the VWAP stop is the only SL)
                                       * 14:59:59      : SQUARE-OFF — everything still open is closed
                                         (reason vwap_sl if the VWAP stop hit on that close)
  15:00:05, 15:01   time_exit(retry) — backup: anything the 14:59:59 square-off could not close
  15:05             eod_summary

One trade per stock per day per deployment. An entry first reserves a position document whose id
is unique to (date, deployment, stock, checkpoint), so two overlapping runs can never both buy;
the order is placed only after the reservation succeeds.

Exits trust the broker, not Tradzo's record: before any closing order the broker's net position
in that stock is read, the close is sized to what is really open in OUR direction, and nothing is
sent if the broker is already flat (closed by hand, broker auto square-off, …).

A deployment the user switched off (disabled_today / stopped / paused) gets no automatic orders —
same rule as the other strategies. Use "Square off" to close its positions.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time as _time
from datetime import datetime, timedelta

from config import settings
from services import execution_service as ex
from services import firebase_service, order_service, position_service
from services import vwap_market_data as md
from strategies import vwap_intraday as vw

log = logging.getLogger("tradzo.vwap")

VWAP_CODE = vw.STRATEGY_CODE
SUPPORTED_BROKERS = ("upstox", "kotak", "jainam")
EXCHANGE = "NSE_EQ"
PRODUCT = "intraday"
ELIGIBLE_STATUSES = ("enabled", "ready", "trade_active")
PENDING = "entry_pending"
ENTRY_FAILED = "entry_failed"
PENDING_STALE_SECONDS = 90
MAX_FAILED_ENTRIES = 2          # per stock per day — a rejected order (e.g. margin) is not retried forever
VERIFY_ATTEMPTS = 3             # broker position reads after an entry whose outcome is unclear
VERIFY_DELAY_SECONDS = 1.0
FIRST_CHECK = vw.FIRST_ENTRY_CANDLE.replace(minute=vw.FIRST_ENTRY_CANDLE.minute + vw.CANDLE_MINUTES - 1)
SQUARE_OFF_MINUTE = vw.TIME_EXIT.replace(second=0)      # the 14:59 checkpoint squares off at :59

_entry_lock = threading.Lock()


def trading_enabled() -> bool:
    return bool(getattr(settings, "vwap_trading_enabled", True))


# The closing candles for the 14:59:59 square-off are read this long before the target second.
FINAL_READ_LEAD_SECONDS = 0.8


def check_second() -> float:
    return float(getattr(settings, "vwap_check_second", 59.0))


# ── Firestore helpers ─────────────────────────────────────────────────────────

def _positions_today(today: str) -> list[dict]:
    return [p for p in position_service.get_positions_for_date(today) if p.get("strategyCode") == VWAP_CODE]


def _active_positions_today(today: str) -> list[dict]:
    """Only today's open / closing / pending VWAP positions — enough for the in-between
    minutes, which just retry failed exits. Reading every position of the day each minute
    (closed ones included) was a steady drain on the Firestore read quota."""
    return [p for p in position_service.get_active_positions_for_date(today) if p.get("strategyCode") == VWAP_CODE]


def _deployments() -> list[dict]:
    out, seen = [], set()
    for status in ELIGIBLE_STATUSES:
        for d in firebase_service.list_deployments_by_status(status):
            if (d.get("strategyCode") == VWAP_CODE and not d.get("pausedByAdmin") and d["id"] not in seen
                    and not firebase_service.entries_blocked_today(d)):
                seen.add(d["id"])
                out.append(d)
    return out


def _user_name(users: dict, user_id: str | None) -> str:
    u = users.get(user_id, {}) or {}
    return u.get("username") or u.get("email") or "User"


def _reserve(doc_id: str, data: dict) -> bool:
    """Create positions/{doc_id} only if it does not exist (atomic). False if it already does."""
    ref = firebase_service.get_db().collection("positions").document(doc_id)
    try:
        ref.create({**data, "id": doc_id, "createdAt": ex._now_ist()})
        return True
    except Exception as exc:  # noqa: BLE001 — AlreadyExists (or a write failure): never trade on it
        log.warning("VWAP: could not reserve %s (%s) — not entering.", doc_id, exc)
        return False


# ── Pure decision logic (unit-tested) ─────────────────────────────────────────

def evaluate_position(pos: dict, snap: md.StockSnapshot, fifteen_minute_close: bool) -> dict:
    """Decide what to do with one open position at a checkpoint.

    The only stop-loss is the VWAP stop: 2 consecutive completed 15m closes after the entry candle
    on the wrong side of VWAP, checked on 15-minute closes. Returns {"exit": reason | None,
    "price": close used, "updates": {field: value}} (`updates` = the latest VWAP, for display).
    """
    side = pos.get("side") or vw.BUY
    anchor = pos.get("entryMinute") or pos.get("entryAt")
    entry_minute = ex._to_dt(anchor).astimezone(md.IST).replace(second=0, microsecond=0)
    entry_candle = ex._to_dt(pos["entryCandleStart"]).astimezone(md.IST) if pos.get("entryCandleStart") \
        else vw.bucket_start(entry_minute)

    cur = snap.current_minute()
    close = cur.close if cur else snap.ltp

    updates: dict = {}
    reason = None
    if pos.get("pendingExitReason"):
        reason = pos["pendingExitReason"]             # an earlier exit attempt failed: finish it
    elif fifteen_minute_close:
        pair = snap.last_two_15m()
        if pair and vw.vwap_stop_hit(side, pair[0], pair[1], entry_candle):
            reason = "vwap_sl"
        if pair:
            updates["lastVwap"] = round(pair[1].vwap, 4)
    return {"exit": reason, "price": close, "updates": updates}


def entry_signals(snaps: dict[str, md.StockSnapshot]) -> dict[str, dict]:
    """{symbol: {"side", "prev", "cur", "price"}} for stocks whose last two 15m candles signal."""
    out = {}
    for sym, snap in snaps.items():
        pair = snap.last_two_15m()
        if not pair or not vw.is_entry_candle(pair[1].start):
            continue
        side = vw.entry_signal(*pair)
        if side:
            out[sym] = {"side": side, "prev": pair[0], "cur": pair[1], "price": pair[1].close}
    return out


# ── Order helpers ─────────────────────────────────────────────────────────────

def _ltp_fn(symbol: str):
    from services import market_data_service

    async def _f():
        return await market_data_service.get_option_ltp(md.upstox_key(symbol))
    return _f


async def _place(side: str, *, token: str, key: str, qty: int, tag: str, paper: bool, ltp: float,
                 broker: str, symbol: str) -> dict:
    fn = order_service.place_buy_market if side == vw.BUY else order_service.place_sell_market
    if ltp <= 0 and not paper:
        try:
            ltp = float(await _ltp_fn(symbol)() or 0)
        except Exception:  # noqa: BLE001
            ltp = 0.0
    return await fn(
        access_token=token, instrument_key=key, quantity=int(qty), tag=tag, paper=paper, ltp=ltp,
        broker=broker, ltp_fn=None if paper else _ltp_fn(symbol), ref_fallback=ltp,
        exchange=EXCHANGE, product=PRODUCT, tick=vw.equity_tick(ltp),
    )


def _closing_side(side: str) -> str:
    return vw.SELL if side == vw.BUY else vw.BUY


async def _broker_open_qty(pos: dict, token: str, broker: str, paper: bool) -> tuple[int, dict | None]:
    """Quantity still open at the broker in this position's direction (capped at our record).

    0 → broker is flat (or holds the OPPOSITE side, which we must not add to). Raises when the
    position can't be read on Upstox/Kotak — closing blind can open a fresh position.
    """
    recorded = int(pos.get("quantity") or 0)
    if paper or broker not in ex.RECONCILABLE_BROKERS:
        return recorded, None
    snap = None
    for attempt in range(3):
        snap = await order_service.get_net_position(token, pos["instrumentKey"], broker, EXCHANGE)
        if snap is not None:
            break
        await asyncio.sleep(0.4 * (attempt + 1))
    if snap is None:
        if broker == "jainam":
            log.warning("Jainam position unreadable for %s — closing Tradzo's recorded qty.", pos.get("symbol"))
            return recorded, None
        raise RuntimeError("could not read the broker position — not sending a blind closing order")
    net = int(snap["net_qty"])
    if pos.get("side") == vw.BUY:
        if net < 0:
            raise RuntimeError(f"broker shows NET SHORT {net} in {pos.get('symbol')} — refusing to SELL more")
        return min(recorded, net), snap
    if net > 0:
        raise RuntimeError(f"broker shows NET LONG {net} in {pos.get('symbol')} — refusing to BUY more")
    return min(recorded, -net), snap


def _activity(event: str, msg: str, pos_or_item: dict, severity: str = "info", **meta) -> None:
    ex._log(event, msg, severity=severity, date_str=ex._today(), user_id=pos_or_item.get("userId"),
            user_name=pos_or_item.get("userName"), strategy_id=pos_or_item.get("strategyId"),
            position_id=pos_or_item.get("id"), paper=bool(pos_or_item.get("isPaper")), metadata=meta)


# ── Exit ──────────────────────────────────────────────────────────────────────

_REASON_LABEL = {"vwap_sl": "VWAP SL", "time_exit": "14:59:59 SQUARE-OFF",
                 "manual_exit": "MANUAL EXIT"}


async def exit_position(pos: dict, reason: str, ref_price: float, accounts: dict, users: dict) -> str:
    """Close one position. Returns "closed" | "skipped" | "failed". Never raises."""
    side = pos.get("side") or vw.BUY
    user_name = pos.get("userName") or _user_name(users, pos.get("userId"))
    pos = {**pos, "userName": user_name}
    stopped = ex._stopped_reason(pos.get("userStrategyId")) if reason != "manual_exit" else None
    if stopped:
        if not pos.get("handsOffWarnedAt"):
            position_service.update_position(pos["id"], {"handsOffWarnedAt": ex._now_ist()})
            _activity("exit_skipped", f"{pos.get('symbol')} {_REASON_LABEL.get(reason, reason)} NOT placed — algo is "
                      f"'{stopped}'. Close it yourself or use Square off (MIS is auto-closed by the broker "
                      f"near 15:20).", pos, "warning", reason=reason)
        return "skipped"
    if not position_service.claim_position_for_exit(pos["id"]):
        return "skipped"

    paper = bool(pos.get("isPaper"))
    broker = pos.get("broker", "upstox")
    token = "paper_token"
    if not ref_price or ref_price <= 0:
        ref_price = float(pos.get("ltp") or 0)
    try:
        if paper and ref_price <= 0:
            raise RuntimeError("no price available for the paper exit")
        if not paper:
            token = await ex._aget_token(accounts.get(pos.get("brokerAccountId", "")))
            if not token:
                raise RuntimeError("broker not connected / session unavailable")
        qty, snap = await _broker_open_qty(pos, token, broker, paper)
        if qty <= 0:
            px = float((snap or {}).get("sell_price" if side == vw.BUY else "buy_price") or 0) or ref_price
            pnl = vw.pnl(side, pos["entryPrice"], px, pos["quantity"])
            position_service.update_position(pos["id"], {
                "status": "squared_off", "exitReason": "closed_externally", "exitPrice": px or None,
                "exitOrderId": None, "exitAt": ex._now_ist(), "pnl": round(pnl, 2),
            })
            _activity("square_off", f"[CLOSED OUTSIDE TRADZO] {pos['symbol']} — broker already flat, no order "
                      f"sent | PnL ≈ ₹{pnl:+.2f}", pos, "warning", reason=reason)
            return "closed"
        close_side = _closing_side(side)
        res = await _place(close_side, token=token, key=pos["instrumentKey"], qty=qty,
                           tag=f"VW_{pos['id'][-6:].upper()}_X", paper=paper, ltp=ref_price,
                           broker=broker, symbol=pos["symbol"])
        exit_price = float(res.get("fill_price") or ref_price)
        remaining = int(pos.get("quantity") or 0) - qty
        pnl = vw.pnl(side, pos["entryPrice"], exit_price, qty)
        position_service.update_position(pos["id"], {
            "status": "squared_off", "exitReason": reason, "exitPrice": round(exit_price, 4),
            "exitOrderId": res.get("order_id"), "exitAt": ex._now_ist(), "pnl": round(pnl, 2),
            "exitTriggerPrice": round(float(ref_price or 0), 4), "pendingExitReason": None,
            **({"quantity": qty, "unmanagedQty": remaining} if remaining > 0 else {}),
        })
        _activity("square_off", f"[{'PAPER ' if paper else ''}{_REASON_LABEL.get(reason, reason)}] {pos['symbol']} "
                  f"{'LONG' if side == vw.BUY else 'SHORT'} | {close_side} {qty}@₹{exit_price:.2f} "
                  f"(entry ₹{float(pos['entryPrice']):.2f}) | PnL ₹{pnl:+.2f}",
                  pos, "success" if pnl >= 0 else "warning", reason=reason, exitPrice=exit_price,
                  quantity=qty, pnl=round(pnl, 2), symbol=pos["symbol"])
        return "closed"
    except Exception as exc:  # noqa: BLE001
        note = ""
        if isinstance(exc, order_service.OrderNotFilled) and exc.filled_qty > 0:
            left = max(int(pos.get("quantity") or 0) - exc.filled_qty, 0)
            position_service.update_position(pos["id"], {"quantity": left, "partialExitQty": exc.filled_qty,
                                                         "partialExitPrice": round(exc.avg_price, 2)})
            note = f" (partially closed {exc.filled_qty}, {left} still open)"
        elif getattr(exc, "ambiguous", False) and not paper:
            try:
                q, _ = await _broker_open_qty(pos, token, broker, paper)
                if q == 0:
                    position_service.update_position(pos["id"], {
                        "status": "squared_off", "exitReason": reason, "exitPrice": ref_price,
                        "exitAt": ex._now_ist(), "pnl": round(vw.pnl(side, pos["entryPrice"], ref_price,
                                                                     pos["quantity"]), 2),
                        "exitPriceEstimated": True})
                    _activity("square_off", f"[{_REASON_LABEL.get(reason, reason)}] {pos['symbol']} — order status "
                              f"unclear but broker is flat: recorded closed at ≈₹{ref_price:.2f}", pos, "warning")
                    return "closed"
            except Exception:  # noqa: BLE001
                pass
        position_service.update_position(pos["id"], {"exitFailedAt": ex._now_ist(), "pendingExitReason": reason})
        position_service.release_position_claim(pos["id"])
        _activity("exit_error", f"{_REASON_LABEL.get(reason, reason)} for {pos.get('symbol')} FAILED — {exc}{note}. "
                  f"Tradzo will retry at the next check and in the 15:00 backup pass.", pos, "error", reason=reason)
        return "failed"


# ── Entry ─────────────────────────────────────────────────────────────────────
#
# ONE ENTRY PER STOCK PER DAY. Guards, in order:
#   1. `_trade_keys`: a stock is blocked for the day once the deployment — or the same user on the
#      same broker account (e.g. after removing and redeploying) — has ANY record in it that is not
#      a confirmed non-fill: open, closed, pending, or outcome unknown.
#   2. The position document is reserved before the order (id unique per checkpoint), so two
#      overlapping runs can never both send an order.
#   3. An order whose outcome is unclear is only written off as "not filled" when the broker
#      confirms it holds no position; otherwise it stays pending (blocking the stock) until the
#      broker can be read.
#   4. A retry after a confirmed rejection first re-reads the broker; any position in that stock
#      (a late fill, or one opened by hand) blocks the retry.

def _trade_keys(user_id, account_id, dep_id, symbol, paper: bool) -> set[tuple]:
    acct = "paper" if paper else (account_id or "")
    return {("dep", dep_id, symbol), ("acct", user_id, acct, symbol)}


async def _broker_position_in(item: dict, key: str) -> dict | None:
    try:
        return await order_service.get_net_position(item["access_token"], key, item["broker"], EXCHANGE)
    except Exception as exc:  # noqa: BLE001
        log.warning("VWAP broker position read failed for %s: %s", key, exc)
        return None


async def _verify_unclear_entry(item: dict, key: str, side: str, qty: int) -> tuple[str, int, float]:
    """After an entry whose outcome is unknown: ("filled", qty, price) | ("flat", 0, 0) | ("unknown", 0, 0)."""
    all_flat = True
    for attempt in range(VERIFY_ATTEMPTS):
        if attempt:
            await asyncio.sleep(VERIFY_DELAY_SECONDS)
        snap = await _broker_position_in(item, key)
        if snap is None:
            all_flat = False
            continue
        net = int(snap.get("net_qty") or 0)
        if (side == vw.BUY and net > 0) or (side == vw.SELL and net < 0):
            px = float(snap.get("buy_price" if side == vw.BUY else "sell_price") or 0)
            return "filled", min(abs(net), qty), px
        if net != 0:
            all_flat = False            # an opposite position we did not open — can't call it flat
    return ("flat", 0, 0.0) if all_flat else ("unknown", 0, 0.0)


async def _enter(item: dict, sym: str, sig: dict, qty: int, amount: float, instr: dict,
                 checkpoint: datetime, today: str, retry: bool = False) -> str:
    """Reserve, place and record one entry. Returns "placed" | "skipped" | "failed"."""
    dep = item["dep"]
    broker = item["broker"]
    paper = item["paper"]
    side = sig["side"]
    cur, prev = sig["cur"], sig["prev"]
    doc_id = f"vw_{today.replace('-', '')}_{dep['id']}_{sym}_{checkpoint.strftime('%H%M')}"
    base = {
        "date": today, "userId": item["user_id"], "userName": item["user_name"],
        "strategyId": dep.get("strategyId") or vw.STRATEGY_ID, "strategyCode": VWAP_CODE,
        "userStrategyId": dep["id"], "brokerAccountId": dep.get("brokerAccountId"), "broker": broker,
        "symbol": sym, "side": side, "optionType": None, "strike": None, "expiry": None,
        "exchange": EXCHANGE, "product": "MIS", "marketDataKey": md.upstox_key(sym),
        "lots": 1, "stockAmount": round(float(amount), 2), "pnlMultiplier": 1.0, "isPaper": paper,
        "entryCandleStart": cur.start, "entryMinute": checkpoint, "signal": {
            "prevCandle": prev.start.strftime("%H:%M"), "prevClose": round(prev.close, 4),
            "prevVwap": round(prev.vwap, 4), "candle": cur.start.strftime("%H:%M"),
            "close": round(cur.close, 4), "vwap": round(cur.vwap, 4)},
        "slOrderId": None, "slPrice": None,
        "exitAt": None, "exitPrice": None, "exitOrderId": None, "exitReason": None, "pnl": None,
    }
    try:
        key = md.broker_instrument(sym, "paper" if paper else broker, instr)
    except Exception as exc:  # noqa: BLE001
        _activity("order_failed", f"VWAP {sym} {side} entry skipped — {exc}", {**base, "id": None}, "error")
        return "failed"
    base["instrumentKey"] = key
    base["quantity"] = qty
    if retry and not paper:
        snap = await _broker_position_in(item, key)
        if snap is None or int(snap.get("net_qty") or 0) != 0:
            why = ("the broker position could not be read" if snap is None
                   else f"the broker already shows {int(snap['net_qty']):+d} {sym}")
            _activity("order_failed", f"VWAP {sym} {side} retry NOT placed — {why}; no second entry in "
                      f"{sym} today.", {**base, "id": None}, "warning")
            return "skipped"
    if not _reserve(doc_id, {**base, "status": PENDING, "requestedQty": qty, "entryAt": ex._now_ist()}):
        return "skipped"
    rec = {**base, "id": doc_id}
    try:
        res = await _place(side, token=item["access_token"], key=key, qty=qty,
                           tag=f"VW_{dep['id'][:6].upper()}_{sym[:4]}_E", paper=paper, ltp=sig["price"],
                           broker=broker, symbol=sym)
        filled, price, order_id = qty, float(res.get("fill_price") or sig["price"]), res.get("order_id")
    except Exception as exc:  # noqa: BLE001 — OrderNotFilled, or anything else mid-order
        nf = exc if isinstance(exc, order_service.OrderNotFilled) else None
        filled = nf.filled_qty if nf else 0
        price = (nf.avg_price if nf else 0.0) or sig["price"]
        order_id = nf.order_id if nf else None
        unclear = (nf is None or nf.ambiguous) and not paper
        if filled <= 0 and unclear:
            outcome, q, px = await _verify_unclear_entry(item, key, side, qty)
            if outcome == "filled":
                filled, price = q, px or sig["price"]
            elif outcome == "unknown":
                # Leave it PENDING: the stock stays blocked for today and the next checks settle it
                # from the broker (opened → managed; confirmed flat → failed).
                position_service.update_position(doc_id, {"outcomeUnknown": True, "error": str(exc)})
                _activity("order_failed", f"VWAP {sym} {side} {qty} entry outcome UNKNOWN — {exc}. No further "
                          f"entry in {sym} today; Tradzo keeps checking the broker. Please check your "
                          f"broker app.", rec, "error")
                return "failed"
        if filled <= 0:
            position_service.update_position(doc_id, {"status": ENTRY_FAILED, "error": str(exc)})
            _activity("order_failed", f"VWAP {sym} {side} {qty} entry NOT filled — {exc}", rec, "error")
            return "failed"

    fired_at = ex._now_ist()
    position_service.update_position(doc_id, {
        "status": "open", "quantity": filled, "entryPrice": round(price, 4), "entryOrderId": order_id,
        "entryAt": fired_at, "signalPrice": round(sig["price"], 4),
    })
    label = "LONG" if side == vw.BUY else "SHORT"
    _activity("order_placed",
              f"[{'PAPER ' if paper else ''}VWAP ENTRY] {sym} {label} | {side} {filled}@₹{price:.2f} "
              f"(₹{amount:,.0f} cash) | {prev.start:%H:%M} close {prev.close:.2f} vs VWAP {prev.vwap:.2f}, "
              f"{cur.start:%H:%M} close {cur.close:.2f} vs VWAP {cur.vwap:.2f}",
              rec, "success", symbol=sym, side=side, quantity=filled, entryPrice=price,
              requestedQty=qty, entryOrderId=order_id)
    if filled < qty:
        _activity("order_failed", f"VWAP {sym} entry partially filled: {filled}/{qty}. Managing {filled}.",
                  rec, "warning")
    return "placed"


async def _reconcile_pending(positions: list[dict], accounts: dict) -> None:
    """Entries stuck in 'entry_pending' (process died between order and record): settle them."""
    now = ex._now_ist()
    for p in positions:
        if p.get("status") != PENDING:
            continue
        age = (now - ex._to_dt(p.get("entryAt") or p.get("createdAt"))).total_seconds()
        if age < PENDING_STALE_SECONDS:
            continue
        if p.get("isPaper"):
            position_service.update_position(p["id"], {"status": ENTRY_FAILED, "error": "abandoned"})
            continue
        try:
            token = await ex._aget_token(accounts.get(p.get("brokerAccountId", "")))
            snap = await order_service.get_net_position(token, p["instrumentKey"], p.get("broker"), EXCHANGE) \
                if token else None
        except Exception as exc:  # noqa: BLE001
            log.warning("VWAP pending reconcile for %s failed: %s", p["id"], exc)
            continue
        if snap is None:
            continue
        net = int(snap.get("net_qty") or 0)
        want_long = p.get("side") == vw.BUY
        if (want_long and net > 0) or (not want_long and net < 0):
            px = float(snap.get("buy_price" if want_long else "sell_price") or 0) or float(
                (p.get("signal") or {}).get("close") or 0)
            qty = min(abs(net), int(p.get("requestedQty") or p.get("quantity") or abs(net)))
            position_service.update_position(p["id"], {"status": "open", "quantity": qty, "entryPrice": px,
                                                       "entryRecovered": True})
            _activity("order_placed", f"VWAP {p.get('symbol')} entry recovered from the broker: "
                      f"{qty}@₹{px:.2f}", p, "warning")
        else:
            position_service.update_position(p["id"], {"status": ENTRY_FAILED, "error": "no fill at broker"})


async def _stage_entries(today: str, accounts: dict, users: dict) -> list[dict]:
    staged = []
    for dep in _deployments():
        user_id = dep.get("userId")
        paper = (users.get(user_id, {}) or {}).get("paperTrading", True)
        broker = dep.get("brokerName", "upstox")
        account = accounts.get(dep.get("brokerAccountId", ""))
        name = _user_name(users, user_id)
        if not paper and broker not in SUPPORTED_BROKERS:
            continue
        if paper:
            token = "paper_token"
        elif broker == "kotak":
            token = "kotak_pending" if (account and account.get("isConnected")) else None
        else:
            token = ex._get_token(account)
        if not token:
            log.info("VWAP: %s skipped — broker not connected (reported at the 09:20 check).", dep["id"])
            continue
        staged.append({"dep": dep, "paper": paper, "broker": broker, "account": account,
                       "access_token": token, "user_id": user_id, "user_name": name})
    return await ex._ensure_kotak_sessions(staged, today)


# ── The per-minute checkpoint ─────────────────────────────────────────────────

async def run_checkpoint(now: datetime | None = None) -> dict:
    """One checkpoint. Scheduled at hh:mm:57 — stages, then reads prices at hh:mm:59."""
    start = (now or ex._now_ist()).astimezone(md.IST)
    minute = start.replace(second=0, microsecond=0)
    # A scheduler run (now=None) starting after its minute ended (server busy) acts on that minute.
    late = now is None and start.second < 50
    if late:
        minute -= timedelta(minutes=1)
    t = minute.time()
    if t < FIRST_CHECK or t > SQUARE_OFF_MINUTE:
        return {"status": "outside_window"}
    final = t == SQUARE_OFF_MINUTE                      # 14:59 → square off everything at :59
    target = minute + timedelta(seconds=check_second())
    fifteen = (minute.minute % vw.CANDLE_MINUTES) == (vw.CANDLE_MINUTES - 1)
    today = minute.strftime("%Y-%m-%d")
    t0 = _time.monotonic()

    # The full day's list is only needed on 15-minute closes (entries check what was already
    # traded); other minutes only retry failed exits.
    todays = _positions_today(today) if fifteen else _active_positions_today(today)
    # Exits are decided on 15-minute closes only; other minutes just finish a failed exit.
    open_pos = [p for p in todays if p.get("status") == "open" and (fifteen or p.get("pendingExitReason"))]
    want_entries = fifteen and trading_enabled() and vw.is_entry_candle(vw.bucket_start(minute))
    has_pending = any(p.get("status") == PENDING for p in todays)
    # Collection-wide reads only when they can be needed: entries (every 15 min) or a live exit.
    accounts = ex._accounts_by_id() if (want_entries or has_pending) else {}
    users = ex._users_by_id() if want_entries else {}
    if has_pending:
        await _reconcile_pending(todays, accounts)
    staged = await _stage_entries(today, accounts, users) if want_entries else []
    if not open_pos and not staged:
        return {"status": "idle", "fifteen": fifteen}

    instr = {}
    if staged and any(not i["paper"] and i["broker"] in ("kotak", "jainam") for i in staged):
        try:
            instr = await md.instruments()
        except Exception as exc:  # noqa: BLE001
            log.warning("VWAP instruments unavailable: %s", exc)
    basis = {}
    if staged:
        try:
            basis = await md.month_basis(minute.date())
        except Exception as exc:  # noqa: BLE001
            log.error("VWAP monthly quantity basis unavailable: %s", exc)

    if final and open_pos and not late:
        # The 14:59:59 square-off must SEND its orders at 14:59:59, not start reading candles
        # then (18 Dec 2026: that pushed them to 15:00:00). Load accounts/users now and read the
        # closing candles a moment early; the orders still wait for the target second.
        if not accounts and any(not p.get("isPaper") for p in open_pos):
            accounts = ex._accounts_by_id()
        if not users:
            users = ex._users_by_id()
        await ex._sleep_until(target - timedelta(seconds=FINAL_READ_LEAD_SECONDS), "vwap:square-off-read")
    else:
        await ex._sleep_until(target, "vwap:checkpoint")
    if late and fifteen:
        lag = (ex._now_ist().astimezone(md.IST) - target).total_seconds()
        ex._log("checkpoint_late", f"VWAP {minute + timedelta(minutes=1):%H:%M} check started {lag:.0f}s late "
                f"(server busy) — acting on the closed candle.", "warning", date_str=today)
    try:
        snaps = await (md.snapshots(now=target, late=True) if late else md.snapshots(now=target))
    except md.MarketClosed:
        log.info("VWAP %s: no candles for any stock — market closed today.", minute.strftime("%H:%M"))
        return {"status": "market_closed"}
    except Exception as exc:  # noqa: BLE001
        log.error("VWAP checkpoint %s: market data failed: %s", minute.strftime("%H:%M"), exc)
        if final:
            # Square-off must not wait for candles: close at the LTP instead.
            return {"status": "square_off_without_candles", **(await time_exit())}
        ex._log("entry_error", f"VWAP {minute:%H:%M} check skipped — market data unavailable: {exc}", "error",
                date_str=today)
        return {"status": "no_data", "error": str(exc)}

    if final and not late:
        await ex._sleep_until(target, "vwap:square-off")
    tasks, labels = [], []
    # Exits (15-minute closes: VWAP stop; any minute: retry of a failed exit)
    state_writes = []
    for pos in open_pos:
        snap = snaps.get(pos.get("symbol"))
        if not snap:
            if final:                                   # no candles for this stock: still square off
                if not accounts and not pos.get("isPaper"):
                    accounts = ex._accounts_by_id()
                tasks.append(exit_position(pos, "time_exit", 0.0, accounts, users))
                labels.append(("exit", pos.get("symbol"), "time_exit", None))
            continue
        try:
            dec = evaluate_position(pos, snap, fifteen)
        except Exception as exc:  # noqa: BLE001
            log.error("VWAP evaluate failed for %s: %s", pos.get("id"), exc)
            continue
        if dec["updates"]:
            state_writes.append((pos["id"], dec["updates"]))
            pos.update(dec["updates"])
        reason = dec["exit"] or ("time_exit" if final else None)
        if reason:
            if not accounts and not pos.get("isPaper"):
                accounts = ex._accounts_by_id()
            tasks.append(exit_position(pos, reason, dec["price"], accounts, users))
            labels.append(("exit", pos.get("symbol"), reason, None))

    # Entries (15-minute closes 09:44 … 14:44)
    entered = 0
    if staged:
        signals = entry_signals(snaps)
        taken: set[tuple] = set()
        fails: dict[tuple, int] = {}
        for p in todays:
            keys = _trade_keys(p.get("userId"), p.get("brokerAccountId"), p.get("userStrategyId"),
                               p.get("symbol"), bool(p.get("isPaper")))
            if p.get("status") == ENTRY_FAILED:
                for k in keys:
                    fails[k] = fails.get(k, 0) + 1
            else:
                taken |= keys                 # open / closed / pending / unknown → no second entry
        taken |= {k for k, n in fails.items() if n >= MAX_FAILED_ENTRIES}
        for sym, sig in signals.items():
            open_px = float((basis.get(sym) or {}).get("open") or 0)
            for item in staged:
                amount = vw.stock_amounts(item["dep"]).get(sym, 0.0)
                keys = _trade_keys(item["user_id"], item["dep"].get("brokerAccountId"), item["dep"]["id"],
                                   sym, item["paper"])
                if amount <= 0 or keys & taken:
                    continue
                qty = vw.amount_quantity(open_px, amount)
                if qty < 1:
                    why = ("this month's quantity is unknown (first-day 09:15 open unavailable)" if open_px <= 0 else
                           f"₹{amount:,.0f} buys no shares at this month's price (₹{open_px:,.2f} needs at least "
                           f"₹{vw.min_stock_amount(open_px):,} at {vw.LEVERAGE}x)")
                    _activity("order_failed", f"VWAP {sym} {sig['side']} signal skipped — {why}.",
                              {"userId": item["user_id"], "strategyId": item["dep"].get("strategyId"),
                               "isPaper": item["paper"]}, "error")
                    continue
                taken |= keys
                retry = any(fails.get(k) for k in keys)
                tasks.append(_enter(item, sym, sig, qty, amount, instr, minute, today, retry=retry))
                labels.append(("entry", sym, sig["side"], item["dep"]))

    results = await asyncio.gather(*tasks, return_exceptions=True) if tasks else []
    fired = ex._now_ist()
    active_deps: dict[str, dict] = {}
    for (kind, sym, what, dep), res in zip(labels, results):
        if isinstance(res, BaseException):
            log.error("VWAP %s %s %s raised: %s", kind, sym, what, res)
        elif kind == "entry" and res == "placed":
            entered += 1
            active_deps[dep["id"]] = dep

    for pid, upd in state_writes:
        try:
            position_service.update_position(pid, upd)
        except Exception as exc:  # noqa: BLE001
            log.warning("VWAP state write for %s failed: %s", pid, exc)

    if final:
        _close_out_deployments({p.get("userStrategyId") for p in open_pos}, today)

    if entered:
        for dep_id, dep in active_deps.items():
            if dep.get("status") != "trade_active":
                try:
                    firebase_service.update_user_strategy_status(dep_id, "trade_active")
                except Exception as exc:  # noqa: BLE001
                    log.warning("VWAP status update for %s failed: %s", dep_id, exc)
        ex._refresh_live_feed()

    summary = {"checkpoint": minute.strftime("%H:%M"), "fifteen": fifteen, "open": len(open_pos),
               "actions": [f"{k}:{s}:{w}={r if not isinstance(r, BaseException) else 'error'}"
                           for (k, s, w, _d), r in zip(labels, results)],
               "firedAt": fired.isoformat(), "elapsedSec": round(_time.monotonic() - t0, 2)}
    if labels:
        log.info("VWAP checkpoint: %s", summary)
    return summary


# ── Square-off backup, EOD, manual square-off ─────────────────────────────────

def _close_out_deployments(dep_ids: set, today: str) -> None:
    """Mark deployments 'trade_closed' once nothing of theirs is open any more."""
    for dep_id in dep_ids:
        if not dep_id or ex._stopped_reason(dep_id):
            continue
        try:
            left = [p for p in position_service.get_open_positions_for_user_strategy(dep_id, today)
                    if p.get("status") in ("open", position_service.CLOSING_STATUS)]
            if not left:
                firebase_service.update_user_strategy_status(dep_id, "trade_closed")
        except Exception as exc:  # noqa: BLE001
            log.warning("VWAP close-out status for %s failed: %s", dep_id, exc)


async def _ltps(symbols: set[str]) -> dict[str, float]:
    from services import market_data_service
    try:
        got = await market_data_service.get_ltps([md.upstox_key(s) for s in symbols])
    except Exception as exc:  # noqa: BLE001
        log.warning("VWAP LTP fetch failed: %s", exc)
        got = {}
    return {s: float(got.get(md.upstox_key(s)) or 0) for s in symbols}


async def time_exit(retry: bool = False) -> dict:
    """Square off every VWAP position still open, at the LTP.

    The scheduled square-off happens inside the 14:59 checkpoint at 14:59:59; this runs as the
    backup at 15:00:05 and 15:01 (and directly from that checkpoint if its candles are unavailable).
    """
    today = ex._today()
    pend = [p for p in _positions_today(today) if p.get("status") == PENDING]
    if pend:
        await _reconcile_pending(pend, ex._accounts_by_id())
    positions = [p for p in position_service.get_exitable_positions_for_date(today)
                 if p.get("strategyCode") == VWAP_CODE]
    if not positions:
        if not retry:
            log.info("VWAP square-off backup: nothing open.")
        return {"closed": 0, "failed": 0, "skipped": 0}
    accounts = ex._accounts_by_id()
    users = ex._users_by_id()
    ltps = await _ltps({p["symbol"] for p in positions})
    results = await asyncio.gather(*[exit_position(p, "time_exit", ltps.get(p["symbol"]) or 0.0, accounts, users)
                                     for p in positions], return_exceptions=True)
    summary = {"closed": sum(r == "closed" for r in results), "failed": sum(r == "failed" for r in results),
               "skipped": sum(r == "skipped" for r in results)}
    _close_out_deployments({p.get("userStrategyId") for p in positions}, today)
    log.info("VWAP time exit%s: %s", " (retry)" if retry else "", summary)
    return summary


def eod_summary() -> dict:
    return ex.eod_cleanup(strategy_codes=(VWAP_CODE,), label="VWAP EOD")


async def square_off_deployment(user_strategy_id: str) -> dict:
    """Manual "Square off": close this deployment's open VWAP positions now, stop it for today."""
    today = ex._today()
    positions = [p for p in position_service.get_open_positions_for_user_strategy(user_strategy_id, today)
                 if p.get("status") in ("open", position_service.CLOSING_STATUS)]
    if not positions:
        firebase_service.update_user_strategy_status(user_strategy_id, "disabled_today")
        return {"closed": 0, "status": "disabled_today"}
    accounts = ex._accounts_by_id()
    users = ex._users_by_id()
    ltps = await _ltps({p["symbol"] for p in positions})
    results = await asyncio.gather(*[exit_position(p, "manual_exit", ltps.get(p["symbol"]) or 0.0, accounts, users)
                                     for p in positions], return_exceptions=True)
    closed = sum(r == "closed" for r in results)
    skipped = len(results) - closed
    if skipped:
        return {"closed": closed, "skipped": skipped, "status": "partial"}
    firebase_service.update_user_strategy_status(user_strategy_id, "disabled_today")
    return {"closed": closed, "skipped": 0, "status": "disabled_today"}


# ── 09:20 pre-open check ──────────────────────────────────────────────────────

async def pre_open_check() -> dict:
    """Warm NSE tokens + this month's quantities, validate brokers, log each user's sizing."""
    today = ex._today()
    if not trading_enabled():
        ex._log("pre_entry_check", "VWAP Intraday is switched off (VWAP_TRADING_ENABLED=false).", "info",
                date_str=today)
        return {"disabled": True}
    try:
        basis = await md.month_basis()
    except Exception as exc:  # noqa: BLE001
        basis = {}
        log.error("VWAP month basis failed: %s", exc)
    instr = {}
    try:
        instr = await md.instruments()
    except Exception as exc:  # noqa: BLE001
        log.warning("VWAP instruments failed: %s", exc)
    accounts = ex._accounts_by_id()
    users = ex._users_by_id()
    ready = skipped = 0
    for dep in _deployments():
        user_id = dep.get("userId")
        paper = (users.get(user_id, {}) or {}).get("paperTrading", True)
        broker = dep.get("brokerName", "upstox")
        account = accounts.get(dep.get("brokerAccountId", ""))
        amounts = vw.stock_amounts(dep)
        sizing = ", ".join(f"{s} {vw.amount_quantity(float((basis.get(s) or {}).get('open') or 0), a)} sh (₹{a:,.0f})"
                           for s, a in amounts.items() if a > 0) or "no stocks selected"
        problems = []
        if not paper and broker not in SUPPORTED_BROKERS:
            problems.append(f"broker '{broker}' is not supported")
        elif not paper and not ex._is_token_valid(account):
            problems.append(f"{broker.title()} account is not connected / login failed")
        if not paper and broker in ("kotak", "jainam"):
            missing = [s for s, a in amounts.items() if a > 0 and s not in instr]
            if missing:
                problems.append(f"NSE token unknown for {', '.join(missing)}")
        if problems:
            skipped += 1
            ex._log("token_invalid", f"VWAP Intraday may not trade today: {'; '.join(problems)}.", "warning",
                    date_str=today, user_id=user_id, strategy_id=dep.get("strategyId"))
        else:
            ready += 1
            if dep.get("status") == "enabled":
                firebase_service.update_user_strategy_status(dep["id"], "ready")
            ex._log("pre_entry_check", f"VWAP Intraday ready ({'paper' if paper else broker}) — this month: {sizing}.",
                    "info", date_str=today, user_id=user_id, strategy_id=dep.get("strategyId"), paper=paper)
    summary = {"ready": ready, "skipped": skipped,
               "basis": {s: {"open": v.get("open"), "firstDay": v.get("firstDay"), "qty1x": v.get("qty1x")}
                         for s, v in basis.items()},
               "tokens": {s: v.get("token") for s, v in instr.items()}}
    log.info("VWAP pre-open: %s", summary)
    return summary


async def debug_snapshot() -> dict:
    """Admin view: current 15m candles + VWAP + signals for every stock."""
    snaps = await md.snapshots()
    out = {}
    for sym, s in snaps.items():
        pair = s.last_two_15m()
        out[sym] = {
            "ltp": s.ltp, "asOf": s.as_of.isoformat(), "missingMinutes": s.missing_minutes,
            "candles15": [{"start": c.start.strftime("%H:%M"), "open": c.open, "high": c.high, "low": c.low,
                           "close": c.close, "volume": c.volume, "vwap": round(c.vwap, 4),
                           "complete": c.complete} for c in s.candles15],
            "signalIfNow": vw.entry_signal(*pair) if pair else None,
        }
    return out
