"""Crude 12.26 (CRUDEOILM futures, 12/26 EMA cross) — scheduled jobs and order flow.
Rules: strategies/crude_ema_cross.py. Market data: services/crude_ema_market_data.py.

Schedule (IST, Mon–Fri; see scheduler.py)
-----------------------------------------
  15:25                pre_check       — contract, EMA history, broker readiness, status "ready"
  15:29:57 … 23:29:57  run_checkpoint  — at every 15-minute candle close: stage at :57, read prices
                                         at :59, then
                                         * SL check (paper) — a stop touched since entry is booked
                                         * EMA cross on that close:
                                             flat              → enter (closes 15:30 … 22:30)
                                             open, other way   → exit EMA_CROSS (+ reverse ≤ 22:30)
                                         * 23:29:59 in US winter time = EOD_EXIT for everything
  every minute :20     sync            — live stop-loss fills / stops gone missing (re-placed),
                                         paper stops, and retries of exits that failed
  23:24:00 (summer)    time_exit       — EOD_EXIT when MCX closes at 23:30
  exit +30 s, +3 min   time_exit(retry) — backup passes for anything still open
  exit +5 min          eod_summary

Each deployment holds at most one position at a time. An entry reserves its position document
first (id unique per deployment and candle), so overlapping runs can never both send an order.
A live entry gets a broker stop-limit 40 points away right after it fills; before any closing
order that stop is cancelled AND confirmed dead (an SL that fills during our close would reverse
the position), and the close is sized from the broker's net position, never blindly.

A deployment the user switched off (disabled_today / stopped / paused) gets no automatic orders,
same as the other strategies; its broker stop-loss stays in place. Use "Square off" to close it.
"""
from __future__ import annotations

import asyncio
import logging
import time as _time
from datetime import datetime, timedelta

from config import settings
from services import crude_ema_market_data as md
from services import execution_service as ex
from services import firebase_service, mcx_market_data, order_service, position_service
from strategies import crude_ema_cross as ce

log = logging.getLogger("tradzo.crude_ema")

CODE = ce.STRATEGY_CODE
SUPPORTED_BROKERS = ("kotak", "upstox", "jainam")
EXCHANGE = "MCX"
PRODUCT = "NRML"
ELIGIBLE_STATUSES = ("enabled", "ready", "trade_active")
PENDING = "entry_pending"
ENTRY_FAILED = "entry_failed"
PENDING_STALE_SECONDS = 120
VERIFY_ATTEMPTS = 3
VERIFY_DELAY_SECONDS = 1.0
SL_ATTEMPTS = 2


def trading_enabled() -> bool:
    return bool(getattr(settings, "crude_ema_trading_enabled", True))


def check_second() -> float:
    return float(getattr(settings, "crude_ema_check_second", 59.0))


def sl_buffer_pct() -> float:
    return float(getattr(settings, "crude_ema_sl_limit_buffer_pct", 1.0))


def _exit_settings() -> tuple[str, str]:
    return (str(getattr(settings, "crude_ema_exit_time_summer", ce.EXIT_TIME_SUMMER)),
            str(getattr(settings, "crude_ema_exit_time_winter", ce.EXIT_TIME_WINTER)))


def exit_time_for(day) -> "datetime.time":
    summer, winter = _exit_settings()
    return ce.exit_time_for(day, summer, winter)


def exit_time() -> str:
    """Today's EOD exit (IST, HH:MM:SS): 23:29:59 in US winter time, 23:24:00 in US summer time."""
    return exit_time_for(ex._now_ist().date()).strftime("%H:%M:%S")


def exit_slots() -> list[str]:
    """Both seasons' exit times as HH:MM:SS (the scheduler registers both; one acts per day)."""
    return sorted({ce.parse_hms(t).strftime("%H:%M:%S") for t in _exit_settings()})


# ── Firestore helpers ─────────────────────────────────────────────────────────

def _positions_today(today: str) -> list[dict]:
    return [p for p in position_service.get_positions_for_date(today) if p.get("strategyCode") == CODE]


def _active_positions_today(today: str) -> list[dict]:
    """Open / closing / pending Crude 12.26 positions only — for the every-minute sync, which
    used to read every position of the day (all strategies) each minute until midnight."""
    return [p for p in position_service.get_active_positions_for_date(today) if p.get("strategyCode") == CODE]


def _deployments() -> list[dict]:
    out, seen = [], set()
    for status in ELIGIBLE_STATUSES:
        for d in firebase_service.list_deployments_by_status(status):
            if (d.get("strategyCode") == CODE and not d.get("pausedByAdmin") and d["id"] not in seen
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
        log.warning("Crude 12.26: could not reserve %s (%s) — not entering.", doc_id, exc)
        return False


def _activity(event: str, msg: str, rec: dict, severity: str = "info", **meta) -> None:
    ex._log(event, msg, severity=severity, date_str=ex._today(), user_id=rec.get("userId"),
            user_name=rec.get("userName"), strategy_id=rec.get("strategyId") or ce.STRATEGY_ID,
            position_id=rec.get("id"), paper=bool(rec.get("isPaper")), metadata=meta)


def _label(side: str) -> str:
    return "LONG" if side == ce.BUY else "SHORT"


# ── Order helpers ─────────────────────────────────────────────────────────────

async def _place(side: str, *, token: str, key: str, qty: int, tag: str, paper: bool, ltp: float,
                 broker: str, md_key: str) -> dict:
    fn = order_service.place_buy_market if side == ce.BUY else order_service.place_sell_market
    if ltp <= 0:
        ltp = await md.ltp(md_key)

    async def _fresh():
        return await md.ltp(md_key)

    return await fn(
        access_token=token, instrument_key=key, quantity=int(qty), tag=tag, paper=paper, ltp=ltp,
        broker=broker, ltp_fn=None if paper else _fresh, ref_fallback=ltp, exchange=EXCHANGE,
        tick=ce.PRICE_TICK,
    )


async def _place_stop(pos: dict, token: str) -> str:
    """Broker stop-limit for an open position (closing side, at pos["slPrice"]). Returns the order id."""
    side = pos["side"]
    trigger = float(pos["slPrice"])
    res = await order_service.place_sl_market(
        access_token=token, instrument_key=pos["instrumentKey"], quantity=int(pos["quantity"]),
        trigger_price=trigger, tag=f"CE_{str(pos.get('id') or '')[-6:].upper()}_SL",
        paper=bool(pos.get("isPaper")), broker=pos.get("broker", "upstox"), exchange=EXCHANGE,
        side=ce.closing_side(side), tick=ce.PRICE_TICK,
        limit_price=ce.sl_limit(side, trigger, sl_buffer_pct()),
    )
    oid = str(res.get("order_id") or "")
    if not oid:
        raise RuntimeError("the broker returned no order id for the stop-loss")
    return oid


async def _broker_open_qty(pos: dict, token: str, paper: bool) -> tuple[int, dict | None]:
    """Quantity still open at the broker in this position's direction (capped at our record).

    0 → broker flat. Raises when the broker shows the OPPOSITE side (we must not add to it) or the
    position can't be read on Upstox/Kotak — closing blind can open a fresh position.
    """
    recorded = int(pos.get("quantity") or 0)
    broker = pos.get("broker", "upstox")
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
    if pos.get("side") == ce.BUY:
        if net < 0:
            raise RuntimeError(f"broker shows NET SHORT {net} in {pos.get('symbol')} — refusing to SELL more")
        return min(recorded, net), snap
    if net > 0:
        raise RuntimeError(f"broker shows NET LONG {net} in {pos.get('symbol')} — refusing to BUY more")
    return min(recorded, -net), snap


def _units(pos: dict) -> float:
    return float(pos.get("pnlMultiplier") or ce.UNITS_PER_LOT)


def _record_sl(pos: dict, price: float, note: str = "") -> float:
    """Book a stop-loss exit (status sl_hit, exitReason sl_40pt). Returns the P&L."""
    side = pos.get("side") or ce.BUY
    p = ce.pnl(side, pos["entryPrice"], price, pos["quantity"], _units(pos))
    position_service.update_position(pos["id"], {
        "status": "sl_hit", "exitReason": ce.REASON_SL, "exitPrice": round(float(price), 2),
        "exitAt": ex._now_ist(), "pnl": round(p, 2), "pendingExitReason": None, "closingAt": None,
    })
    _activity("sl_hit", f"[{'PAPER ' if pos.get('isPaper') else ''}SL_40PT] {pos.get('symbol')} {_label(side)} "
              f"stopped at ₹{float(price):.2f} (entry ₹{float(pos['entryPrice']):.2f}) | PnL ₹{p:+.2f}{note}",
              pos, "error", exitPrice=price, pnl=round(p, 2))
    return p


def _paper_stop_fill(pos: dict, minutes: list) -> float | None:
    """Price a paper stop would have filled at, from the 1-minute candles after the entry minute."""
    if not pos.get("slPrice"):
        return None
    side = pos.get("side") or ce.BUY
    sl = float(pos["slPrice"])
    anchor = pos.get("entryMinute") or pos.get("entryAt")
    entry_minute = ex._to_dt(anchor).astimezone(md.IST).replace(second=0, microsecond=0) if anchor else None
    for m in minutes:
        if entry_minute and m.start <= entry_minute:
            continue
        if ce.sl_hit(side, sl, m.low, m.high):
            # gapped through the stop at the minute's open → filled at the open
            if side == ce.BUY and m.open < sl:
                return m.open
            if side == ce.SELL and m.open > sl:
                return m.open
            return sl
    return None


# ── Exit ──────────────────────────────────────────────────────────────────────

async def exit_position(pos: dict, reason: str, ref_price: float, accounts: dict, users: dict) -> str:
    """Close one position. Returns "closed" | "skipped" | "failed". Never raises.

    "closed" also covers a stop-loss that turned out to have filled already (booked as SL_40PT)
    and a position the broker shows as already flat (closed outside Tradzo)."""
    side = pos.get("side") or ce.BUY
    label = ce.REASON_LABEL.get(reason, reason)
    pos = {**pos, "userName": pos.get("userName") or _user_name(users, pos.get("userId"))}
    stopped = ex._stopped_reason(pos.get("userStrategyId")) if reason != ce.REASON_MANUAL else None
    if stopped:
        if not pos.get("handsOffWarnedAt"):
            position_service.update_position(pos["id"], {"handsOffWarnedAt": ex._now_ist()})
            _activity("exit_skipped", f"{pos.get('symbol')} {label} NOT placed — algo is '{stopped}'. The broker "
                      f"stop-loss stays in place; close the position yourself or use Square off (MCX NRML "
                      f"positions carry overnight).", pos, "warning", reason=reason)
        return "skipped"
    if not position_service.claim_position_for_exit(pos["id"]):
        return "skipped"

    paper = bool(pos.get("isPaper"))
    broker = pos.get("broker", "upstox")
    token = "paper_token"
    sl_cancelled = False
    if not ref_price or ref_price <= 0:
        ref_price = await md.ltp(pos.get("marketDataKey") or pos["instrumentKey"]) or float(pos.get("ltp") or 0)
    try:
        if paper and ref_price <= 0:
            raise RuntimeError("no price available for the paper exit")
        if not paper:
            token = await ex._aget_token(accounts.get(pos.get("brokerAccountId", "")))
            if not token:
                raise RuntimeError("broker not connected / session unavailable")
            if pos.get("slOrderId"):
                res = await order_service.cancel_and_confirm_sl(token, pos["slOrderId"], paper=False, broker=broker)
                if res["state"] == "filled":
                    _record_sl(pos, float(res.get("fill_price") or pos["slPrice"]),
                               note=f" (found while placing {label})")
                    return "closed"
                if res["state"] != "cancelled":
                    raise RuntimeError(f"could not confirm the stop-loss {pos['slOrderId']} is cancelled "
                                       f"({res.get('detail') or 'unknown'}) — not closing, to avoid a double exit")
                sl_cancelled = True
                position_service.update_position(pos["id"], {"slOrderId": None})
        qty, snap = await _broker_open_qty(pos, token, paper)
        if qty <= 0:
            px = float((snap or {}).get("sell_price" if side == ce.BUY else "buy_price") or 0) or ref_price
            p = ce.pnl(side, pos["entryPrice"], px, pos["quantity"], _units(pos))
            position_service.update_position(pos["id"], {
                "status": "squared_off", "exitReason": "closed_externally", "exitPrice": px or None,
                "exitOrderId": None, "exitAt": ex._now_ist(), "pnl": round(p, 2), "pendingExitReason": None,
            })
            _activity("square_off", f"[CLOSED OUTSIDE TRADZO] {pos['symbol']} — broker already flat, no order "
                      f"sent | PnL ≈ ₹{p:+.2f}", pos, "warning", reason=reason)
            return "closed"
        close_side = ce.closing_side(side)
        res = await _place(close_side, token=token, key=pos["instrumentKey"], qty=qty,
                           tag=f"CE_{pos['id'][-6:].upper()}_X", paper=paper, ltp=ref_price, broker=broker,
                           md_key=pos.get("marketDataKey") or pos["instrumentKey"])
        exit_price = float(res.get("fill_price") or ref_price)
        remaining = int(pos.get("quantity") or 0) - qty
        p = ce.pnl(side, pos["entryPrice"], exit_price, qty, _units(pos))
        position_service.update_position(pos["id"], {
            "status": "squared_off", "exitReason": reason, "exitPrice": round(exit_price, 2),
            "exitOrderId": res.get("order_id"), "exitAt": ex._now_ist(), "pnl": round(p, 2),
            "exitTriggerPrice": round(float(ref_price or 0), 2), "pendingExitReason": None,
            **({"quantity": qty, "unmanagedQty": remaining} if remaining > 0 else {}),
        })
        _activity("square_off", f"[{'PAPER ' if paper else ''}{label}] {pos['symbol']} {_label(side)} | "
                  f"{close_side} {qty}@₹{exit_price:.2f} (entry ₹{float(pos['entryPrice']):.2f}) | PnL ₹{p:+.2f}",
                  pos, "success" if p >= 0 else "warning", reason=reason, exitPrice=exit_price, quantity=qty,
                  pnl=round(p, 2), symbol=pos["symbol"])
        return "closed"
    except Exception as exc:  # noqa: BLE001
        note = ""
        left = int(pos.get("quantity") or 0)
        if isinstance(exc, order_service.OrderNotFilled) and exc.filled_qty > 0:
            left = max(left - exc.filled_qty, 0)
            position_service.update_position(pos["id"], {"quantity": left, "partialExitQty": exc.filled_qty,
                                                         "partialExitPrice": round(exc.avg_price, 2)})
            note = f" (partially closed {exc.filled_qty}, {left} still open)"
        elif getattr(exc, "ambiguous", False) and not paper:
            try:
                q, _ = await _broker_open_qty(pos, token, paper)
                if q == 0:
                    position_service.update_position(pos["id"], {
                        "status": "squared_off", "exitReason": reason, "exitPrice": ref_price,
                        "exitAt": ex._now_ist(), "exitPriceEstimated": True, "pendingExitReason": None,
                        "pnl": round(ce.pnl(side, pos["entryPrice"], ref_price, pos["quantity"], _units(pos)), 2)})
                    _activity("square_off", f"[{label}] {pos['symbol']} — order status unclear but broker is flat: "
                              f"recorded closed at ≈₹{ref_price:.2f}", pos, "warning")
                    return "closed"
            except Exception:  # noqa: BLE001
                pass
        rearmed = ""
        if sl_cancelled and left > 0:
            # The stop was cancelled for this exit and the exit failed: put the stop back.
            try:
                oid = await _place_stop({**pos, "quantity": left}, token)
                position_service.update_position(pos["id"], {"slOrderId": oid})
                rearmed = " The stop-loss was placed again."
            except Exception as sl_exc:  # noqa: BLE001
                position_service.update_position(pos["id"], {"slMissing": True})
                rearmed = f" The stop-loss could NOT be placed again ({sl_exc}) — the position is unprotected."
        position_service.update_position(pos["id"], {"exitFailedAt": ex._now_ist(), "pendingExitReason": reason})
        position_service.release_position_claim(pos["id"])
        _activity("exit_error", f"{label} for {pos.get('symbol')} FAILED — {exc}{note}.{rearmed} Tradzo retries "
                  f"every minute.", pos, "error", reason=reason)
        return "failed"


# ── Entry ─────────────────────────────────────────────────────────────────────

async def _resolve_instrument(item: dict, con: dict) -> None:
    """Attach {"key", "qty", "units"} for this deployment's broker to item["instr"] (in place)."""
    lots = ce.lots_for(item["multiple"])
    broker = item["broker"]
    if item["paper"] or broker == "upstox":
        # Upstox takes MCX quantity in lots.
        item["instr"] = {"key": con["key"], "qty": lots, "units": float(ce.UNITS_PER_LOT)}
    elif broker == "kotak":
        fut = await md.kotak_future(item["access_token"], item["dep"].get("brokerAccountId"), con["expiry"])
        qty, units = mcx_market_data.kotak_quantity(lots, fut)
        item["instr"] = {"key": fut["key"], "qty": qty, "units": units}
    elif broker == "jainam":
        fut = await md.jainam_future(item["md_token"], con["expiry"], con)
        lot = int(fut.get("lot_size") or 0)
        if lot not in (1, ce.UNITS_PER_LOT):
            raise RuntimeError(f"unexpected Jainam CRUDEOILM futures lot size {lot!r} — not sizing the order")
        item["instr"] = {"key": fut["key"], "qty": lots * lot, "units": ce.UNITS_PER_LOT / lot}
    else:
        raise RuntimeError(f"broker '{broker}' is not supported")


async def _verify_unclear_entry(item: dict, key: str, side: str, qty: int) -> tuple[str, int, float]:
    """After an entry whose outcome is unknown: ("filled", qty, price) | ("flat", 0, 0) | ("unknown", 0, 0)."""
    all_flat = True
    for attempt in range(VERIFY_ATTEMPTS):
        if attempt:
            await asyncio.sleep(VERIFY_DELAY_SECONDS)
        try:
            snap = await order_service.get_net_position(item["access_token"], key, item["broker"], EXCHANGE)
        except Exception:  # noqa: BLE001
            snap = None
        if snap is None:
            all_flat = False
            continue
        net = int(snap.get("net_qty") or 0)
        if (side == ce.BUY and net > 0) or (side == ce.SELL and net < 0):
            px = float(snap.get("buy_price" if side == ce.BUY else "sell_price") or 0)
            return "filled", min(abs(net), qty), px
        if net != 0:
            all_flat = False
    return ("flat", 0, 0.0) if all_flat else ("unknown", 0, 0.0)


async def _enter(item: dict, side: str, st: dict, con: dict, checkpoint: datetime, today: str) -> str:
    """Reserve, place, protect and record one entry. Returns "placed" | "skipped" | "failed"."""
    dep = item["dep"]
    paper = item["paper"]
    broker = item["broker"]
    instr = item["instr"]
    qty = int(instr["qty"])
    price_ref = float(st.get("close") or 0)
    doc_id = f"ce_{today.replace('-', '')}_{dep['id']}_{checkpoint.strftime('%H%M')}"
    base = {
        "date": today, "userId": item["user_id"], "userName": item["user_name"],
        "strategyId": dep.get("strategyId") or ce.STRATEGY_ID, "strategyCode": CODE,
        "userStrategyId": dep["id"], "brokerAccountId": dep.get("brokerAccountId"), "broker": broker,
        "symbol": con["symbol"], "side": side, "optionType": None, "strike": None, "expiry": con["expiry"],
        "underlying": ce.UNDERLYING, "exchange": EXCHANGE, "product": PRODUCT,
        "instrumentKey": instr["key"], "marketDataKey": con["key"], "quantity": qty,
        "lots": ce.lots_for(item["multiple"]), "multiplier": item["multiple"], "pnlMultiplier": instr["units"],
        "isPaper": paper, "entryCandleStart": st.get("candle"), "entryMinute": checkpoint,
        "signal": {
            "candle": st["candle"].strftime("%H:%M") if st.get("candle") else None,
            "close": round(price_ref, 2),
            "ema12": round(st["fast"], 2), "ema26": round(st["slow"], 2),
            "ema12Prev": round(st["fastPrev"], 2), "ema26Prev": round(st["slowPrev"], 2),
        },
        "slOrderId": None, "slPrice": None,
        "exitAt": None, "exitPrice": None, "exitOrderId": None, "exitReason": None, "pnl": None,
    }
    if not _reserve(doc_id, {**base, "status": PENDING, "requestedQty": qty, "entryAt": ex._now_ist()}):
        return "skipped"
    rec = {**base, "id": doc_id}
    try:
        res = await _place(side, token=item["access_token"], key=instr["key"], qty=qty,
                           tag=f"CE_{dep['id'][:6].upper()}_{checkpoint:%H%M}_E", paper=paper, ltp=price_ref,
                           broker=broker, md_key=con["key"])
        filled, price, order_id = qty, float(res.get("fill_price") or price_ref), res.get("order_id")
    except Exception as exc:  # noqa: BLE001 — OrderNotFilled, or anything else mid-order
        nf = exc if isinstance(exc, order_service.OrderNotFilled) else None
        filled = nf.filled_qty if nf else 0
        price = (nf.avg_price if nf else 0.0) or price_ref
        order_id = nf.order_id if nf else None
        unclear = (nf is None or nf.ambiguous) and not paper
        if filled <= 0 and unclear:
            outcome, q, px = await _verify_unclear_entry(item, instr["key"], side, qty)
            if outcome == "filled":
                filled, price = q, px or price_ref
            elif outcome == "unknown":
                position_service.update_position(doc_id, {"outcomeUnknown": True, "error": str(exc)})
                _activity("order_failed", f"Crude 12.26 {side} {qty} entry outcome UNKNOWN — {exc}. Tradzo keeps "
                          f"checking the broker; no new entry for this deployment until it is settled. Please "
                          f"check your broker app.", rec, "error")
                return "failed"
        if filled <= 0:
            position_service.update_position(doc_id, {"status": ENTRY_FAILED, "error": str(exc)})
            _activity("order_failed", f"Crude 12.26 {side} {qty} entry NOT filled — {exc}", rec, "error")
            return "failed"

    # Stop-loss 40 points from the actual fill, at the broker, before the position counts as open.
    sl = ce.sl_trigger(side, price)
    pos = {**rec, "quantity": filled, "entryPrice": price, "slPrice": sl}
    sl_id, sl_err = None, None
    for _ in range(SL_ATTEMPTS):
        try:
            sl_id = await _place_stop(pos, item["access_token"])
            break
        except Exception as exc:  # noqa: BLE001
            sl_err = exc
            log.warning("Crude 12.26 stop-loss for %s failed: %s", doc_id, exc)
    position_service.update_position(doc_id, {
        "status": "open", "quantity": filled, "entryPrice": round(price, 2), "entryOrderId": order_id,
        "entryAt": ex._now_ist(), "signalPrice": round(price_ref, 2), "slPrice": sl, "slOrderId": sl_id,
        "slMissing": sl_id is None,
    })
    sig = base["signal"]
    _activity("order_placed",
              f"[{'PAPER ' if paper else ''}CRUDE 12.26 ENTRY] {con['symbol']} {_label(side)} | {side} {filled}@₹{price:.2f} "
              f"({base['lots']} lots) | SL ₹{sl:.0f} | {sig['candle']} close {sig['close']:.2f}: 12 EMA "
              f"{sig['ema12']:.2f} {'>' if side == ce.BUY else '<'} 26 EMA {sig['ema26']:.2f}",
              rec, "success", side=side, quantity=filled, entryPrice=price, slPrice=sl, entryOrderId=order_id)
    if sl_id is None:
        _activity("order_failed", f"Stop-loss for {con['symbol']} could NOT be placed ({sl_err}) — the position is "
                  f"open WITHOUT a stop-loss. Tradzo retries every minute.", rec, "error")
    if filled < qty:
        _activity("order_failed", f"Crude 12.26 entry partially filled: {filled}/{qty}. Managing {filled}.",
                  rec, "warning")
    return "placed"


async def _reconcile_pending(positions: list[dict], accounts: dict) -> None:
    """Entries stuck in 'entry_pending' (process died mid-entry, or outcome unknown): settle them.
    A recovered position gets its stop-loss from the next minute's sync."""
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
            log.warning("Crude 12.26 pending reconcile for %s failed: %s", p["id"], exc)
            continue
        if snap is None:
            continue
        net = int(snap.get("net_qty") or 0)
        want_long = p.get("side") == ce.BUY
        if (want_long and net > 0) or (not want_long and net < 0):
            px = float(snap.get("buy_price" if want_long else "sell_price") or 0) or float(
                (p.get("signal") or {}).get("close") or 0)
            qty = min(abs(net), int(p.get("requestedQty") or p.get("quantity") or abs(net)))
            position_service.update_position(p["id"], {"status": "open", "quantity": qty, "entryPrice": px,
                                                       "slPrice": ce.sl_trigger(p["side"], px), "slOrderId": None,
                                                       "slMissing": True, "entryRecovered": True})
            _activity("order_placed", f"Crude 12.26 entry recovered from the broker: {qty}@₹{px:.2f}. Placing its "
                      f"stop-loss.", p, "warning")
        else:
            position_service.update_position(p["id"], {"status": ENTRY_FAILED, "error": "no fill at broker"})


async def _stage(today: str, accounts: dict, users: dict) -> list[dict]:
    staged = []
    for dep in _deployments():
        user_id = dep.get("userId")
        paper = (users.get(user_id, {}) or {}).get("paperTrading", True)
        broker = dep.get("brokerName", "upstox")
        account = accounts.get(dep.get("brokerAccountId", ""))
        if not paper and broker not in SUPPORTED_BROKERS:
            continue
        md_token = None
        if paper:
            token = "paper_token"
        elif broker == "kotak":
            token = "kotak_pending" if (account and account.get("isConnected")) else None
        else:
            token = ex._get_token(account)
            if broker == "jainam" and token:
                md_token = ex._get_jainam_market_data_token(account)
                if not md_token:
                    token = None
        if not token:
            log.info("Crude 12.26: %s skipped — broker not connected (reported at the 15:25 check).", dep["id"])
            continue
        staged.append({"dep": dep, "paper": paper, "broker": broker, "account": account, "access_token": token,
                       "md_token": md_token, "user_id": user_id, "user_name": _user_name(users, user_id),
                       "multiple": max(int(dep.get("multiplier", 1) or 1), 1)})
    return await ex._ensure_kotak_sessions(staged, today)


def _close_out_deployments(dep_ids: set, today: str) -> None:
    """Mark deployments 'trade_closed' once nothing of theirs is open any more (end of day)."""
    for dep_id in dep_ids:
        if not dep_id or ex._stopped_reason(dep_id):
            continue
        try:
            left = [p for p in position_service.get_open_positions_for_user_strategy(dep_id, today)
                    if p.get("status") in ("open", position_service.CLOSING_STATUS)]
            if not left:
                firebase_service.update_user_strategy_status(dep_id, "trade_closed")
        except Exception as exc:  # noqa: BLE001
            log.warning("Crude 12.26 close-out status for %s failed: %s", dep_id, exc)


def _settle_paper_stops(open_pos: list[dict], snap: md.Snapshot | None) -> list[dict]:
    """Book paper stops touched since entry; return the positions still open."""
    still = []
    for p in open_pos:
        if p.get("isPaper") and snap is not None:
            px = _paper_stop_fill(p, snap.minutes)
            if px is not None and position_service.claim_position_for_exit(p["id"]):
                _record_sl(p, px)
                continue
        still.append(p)
    return still


# ── The 15-minute checkpoint ──────────────────────────────────────────────────

async def run_checkpoint(now: datetime | None = None) -> dict:
    """One candle close. Scheduled at hh:mm:57 for mm = 14/29/44/59; acts at hh:mm:59."""
    start = (now or ex._now_ist()).astimezone(md.IST)
    minute = start.replace(second=0, microsecond=0)
    late = False
    prev = minute - timedelta(minutes=1)
    if (now is None and start.second < 50 and minute.minute % ce.CANDLE_MINUTES != ce.CANDLE_MINUTES - 1
            and prev.minute % ce.CANDLE_MINUTES == ce.CANDLE_MINUTES - 1):
        # Started after the candle closed (the scheduler was busy): act on that closed candle
        # rather than skip it — a skipped check is a missed trade.
        minute, late = prev, True
    if minute.minute % ce.CANDLE_MINUTES != ce.CANDLE_MINUTES - 1:
        return {"status": "not_a_candle_close"}
    close_t = (minute + timedelta(minutes=1)).time()
    target = minute + timedelta(seconds=check_second())
    exit_t = exit_time_for(minute.date())
    if close_t.hour == 0 or target.time() > exit_t:
        return {"status": "after_exit"}
    if close_t < ce.ENTRY_FIRST_CLOSE:
        return {"status": "outside_window"}
    final = target.time() >= exit_t
    entries_ok = trading_enabled() and ce.is_entry_close(close_t) and not final
    today = minute.strftime("%Y-%m-%d")
    t0 = _time.monotonic()

    todays = _positions_today(today)
    open_pos = [p for p in todays if p.get("status") == "open"]
    accounts = ex._accounts_by_id()
    users = ex._users_by_id()
    if any(p.get("status") == PENDING for p in todays):
        await _reconcile_pending(todays, accounts)
    staged = await _stage(today, accounts, users)
    if not open_pos and (not staged or not entries_ok):
        if final:
            _close_out_deployments({i["dep"]["id"] for i in staged if i["dep"].get("status") == "trade_active"},
                                   today)
        return {"status": "idle"}

    try:
        con = await md.contract(minute.date())
        await md.history(con["key"], minute.date())
    except Exception as exc:  # noqa: BLE001
        log.error("Crude 12.26 %s: contract/history unavailable: %s", minute.strftime("%H:%M"), exc)
        if final:
            await ex._sleep_until(target, "crude-ema:final")
            return {"status": "square_off_without_candles", **(await time_exit())}
        ex._log("entry_error", f"Crude 12.26 {close_t:%H:%M} check skipped — market data unavailable: {exc}",
                "error", date_str=today)
        return {"status": "no_data", "error": str(exc)}

    if entries_ok and staged:
        async def _res(it):
            try:
                await _resolve_instrument(it, con)
            except Exception as exc:  # noqa: BLE001
                it["instr_error"] = str(exc)
        await asyncio.gather(*[_res(i) for i in staged])

    await ex._sleep_until(target, "crude-ema:checkpoint")
    if late:
        lag = (ex._now_ist().astimezone(md.IST) - target).total_seconds()
        ex._log("checkpoint_late", f"Crude 12.26 {close_t:%H:%M} check started {lag:.0f}s late (server busy) — "
                f"acting on the closed candle.", "warning", date_str=today)
    try:
        snap = await (md.snapshot(con, now=target, late=True) if late else md.snapshot(con, now=target))
    except md.MarketClosed as exc:
        log.info("Crude 12.26 %s: %s — market closed.", close_t.strftime("%H:%M"), exc)
        return {"status": "market_closed"}
    except Exception as exc:  # noqa: BLE001
        log.error("Crude 12.26 checkpoint %s: market data failed: %s", close_t.strftime("%H:%M"), exc)
        if final:
            return {"status": "square_off_without_candles", **(await time_exit())}
        ex._log("entry_error", f"Crude 12.26 {close_t:%H:%M} check skipped — market data unavailable: {exc}",
                "error", date_str=today)
        return {"status": "no_data", "error": str(exc)}

    st = snap.state()
    md.save_state(snap, st)
    signal = st.get("signal")
    log.info("Crude 12.26 %s close %.2f | EMA12 %s EMA26 %s | signal %s%s", close_t.strftime("%H:%M"),
             st.get("close") or 0, _fmt(st.get("fast")), _fmt(st.get("slow")), signal,
             " (final)" if final else "")
    if signal:
        ex._log("signal", f"Crude 12.26 {close_t:%H:%M} close {st['close']:.2f}: 12 EMA {st['fast']:.2f} crossed "
                f"{'ABOVE' if signal == ce.BUY else 'BELOW'} 26 EMA {st['slow']:.2f} → {signal}"
                f"{'' if entries_ok else ' (no new entries now)'}", "info", date_str=today,
                metadata={"ema12": round(st["fast"], 2), "ema26": round(st["slow"], 2), "signal": signal})

    open_pos = _settle_paper_stops(open_pos, snap)
    by_dep: dict[str, dict] = {}
    for p in open_pos:
        by_dep.setdefault(p.get("userStrategyId"), p)
    staged_ids = {i["dep"]["id"] for i in staged}
    blocked = {p.get("userStrategyId") for p in todays if p.get("status") in (PENDING, position_service.CLOSING_STATUS)}
    if signal and entries_ok:
        try:
            blocked |= {p.get("userStrategyId") for p in position_service.get_stale_open_positions(today)
                        if p.get("strategyCode") == CODE}
        except Exception as exc:  # noqa: BLE001
            log.warning("Crude 12.26: could not check for earlier open positions: %s", exc)

    tasks, labels = [], []

    def _exit_reason(pos: dict) -> str | None:
        against = signal is not None and signal != pos.get("side")
        if against:
            return ce.REASON_CROSS
        return ce.REASON_EOD if final else None

    # Positions of deployments that are not staged (broker down, deployment switched off…)
    for dep_id, pos in by_dep.items():
        if dep_id in staged_ids:
            continue
        reason = _exit_reason(pos)
        if reason:
            tasks.append(exit_position(pos, reason, snap.ltp, accounts, users))
            labels.append(("exit", dep_id, reason))

    async def _act(item: dict, pos: dict | None) -> str:
        dep_id = item["dep"]["id"]
        if final:
            if pos:
                return "exit:" + await exit_position(pos, _exit_reason(pos), snap.ltp, accounts, users)
            return "none"
        d = ce.decide(pos.get("side") if pos else None, signal, entries_ok)
        out = []
        if d["exit"] and pos:
            r = await exit_position(pos, ce.REASON_CROSS, snap.ltp, accounts, users)
            out.append(f"exit:{r}")
            if r != "closed":
                return ",".join(out)          # never stack a reverse entry on a position still open
        if d["enter"]:
            if dep_id in blocked:
                return ",".join(out + ["entry:blocked"])
            if item.get("instr_error") or "instr" not in item:
                _activity("order_failed", f"Crude 12.26 {d['enter']} signal skipped — instrument unavailable: "
                          f"{item.get('instr_error') or 'not resolved'}",
                          {"userId": item["user_id"], "userName": item["user_name"],
                           "strategyId": item["dep"].get("strategyId"), "isPaper": item["paper"]}, "error")
                return ",".join(out + ["entry:failed"])
            out.append("entry:" + await _enter(item, d["enter"], st, con, minute, today))
        return ",".join(out) or "none"

    for item in staged:
        pos = by_dep.get(item["dep"]["id"])
        if pos or (signal and entries_ok):
            tasks.append(_act(item, pos))
            labels.append(("dep", item["dep"]["id"], signal))

    results = await asyncio.gather(*tasks, return_exceptions=True) if tasks else []
    entered = set()
    for (kind, dep_id, what), res in zip(labels, results):
        if isinstance(res, BaseException):
            log.error("Crude 12.26 %s %s %s raised: %s", kind, dep_id, what, res)
        elif "entry:placed" in str(res):
            entered.add(dep_id)

    if entered:
        for item in staged:
            if item["dep"]["id"] in entered and item["dep"].get("status") != "trade_active":
                try:
                    firebase_service.update_user_strategy_status(item["dep"]["id"], "trade_active")
                except Exception as exc:  # noqa: BLE001
                    log.warning("Crude 12.26 status update failed: %s", exc)
        ex._refresh_live_feed()
    if final:
        _close_out_deployments({p.get("userStrategyId") for p in open_pos} | staged_ids, today)

    summary = {"checkpoint": close_t.strftime("%H:%M"), "signal": signal, "final": final,
               "ema12": _fmt(st.get("fast")), "ema26": _fmt(st.get("slow")), "close": st.get("close"),
               "actions": [f"{k}:{d}={r if not isinstance(r, BaseException) else 'error'}"
                           for (k, d, _w), r in zip(labels, results)],
               "elapsedSec": round(_time.monotonic() - t0, 2)}
    if labels:
        log.info("Crude 12.26 checkpoint: %s", summary)
    return summary


def _fmt(v) -> str | None:
    return None if v is None else f"{v:.2f}"


# ── Every minute: stop-loss fills, missing stops, failed exits ────────────────

def _sync_quiet(minute: datetime) -> bool:
    """Leave the minute that follows a checkpoint (and the exit minute) to the checkpoint."""
    if minute.minute % ce.CANDLE_MINUTES == 0:
        return True
    return minute.strftime("%H:%M") == exit_time()[:5]


async def sync(now: datetime | None = None) -> dict:
    """Runs every minute at :20 from 15:30 to 23:59 (only does work when something is open)."""
    minute = (now or ex._now_ist()).astimezone(md.IST).replace(second=0, microsecond=0)
    if minute.time() < ce.ENTRY_FIRST_CLOSE or _sync_quiet(minute):
        return {"status": "quiet"}
    today = minute.strftime("%Y-%m-%d")
    todays = _active_positions_today(today)
    open_pos = [p for p in todays if p.get("status") == "open"]
    pending = [p for p in todays if p.get("status") == PENDING]
    if not open_pos and not pending:
        return {"status": "idle"}
    accounts = ex._accounts_by_id()
    users = ex._users_by_id()
    if pending:
        await _reconcile_pending(pending, accounts)
        todays = _active_positions_today(today)
        open_pos = [p for p in todays if p.get("status") == "open"]

    done = {"sl_hit": 0, "sl_replaced": 0, "exits": 0}
    paper = [p for p in open_pos if p.get("isPaper")]
    if paper:
        try:
            snap = await md.snapshot(now=ex._now_ist())
            before = len(paper)
            left = _settle_paper_stops(paper, snap)
            done["sl_hit"] += before - len(left)
            for p in left:
                if p.get("pendingExitReason"):
                    done["exits"] += await exit_position(p, p["pendingExitReason"], snap.ltp, accounts, users) == "closed"
        except Exception as exc:  # noqa: BLE001
            log.warning("Crude 12.26 paper sync failed: %s", exc)

    for p in [p for p in open_pos if not p.get("isPaper")]:
        try:
            await _sync_live(p, accounts, users, done)
        except Exception as exc:  # noqa: BLE001
            log.error("Crude 12.26 sync for %s failed: %s", p.get("id"), exc)
    return {"status": "synced", **done}


async def _sync_live(pos: dict, accounts: dict, users: dict, done: dict) -> None:
    if pos.get("pendingExitReason"):
        done["exits"] += await exit_position(pos, pos["pendingExitReason"], 0.0, accounts, users) == "closed"
        return
    broker = pos.get("broker", "upstox")
    token = await ex._aget_token(accounts.get(pos.get("brokerAccountId", "")))
    if not token:
        return
    if pos.get("slOrderId"):
        state, fill, detail = await order_service._sl_order_state(token, pos["slOrderId"], broker, None)
        if state == "filled":
            if position_service.claim_position_for_exit(pos["id"]):
                _record_sl(pos, float(fill or pos["slPrice"]))
                done["sl_hit"] += 1
            return
        if state != "cancelled":
            return                                        # resting (or unreadable): nothing to do
        note = f"Stop-loss {pos['slOrderId']} is {detail} at the broker"
    else:
        note = "Stop-loss missing"
    # Re-place the stop. Take the exit claim so no exit runs meanwhile, and size from the broker.
    if not position_service.claim_position_for_exit(pos["id"]):
        return
    try:
        qty, _snap = await _broker_open_qty(pos, token, False)
        if qty <= 0:
            position_service.update_position(pos["id"], {
                "status": "squared_off", "exitReason": "closed_externally", "exitAt": ex._now_ist(),
                "pnl": None, "slOrderId": None})
            _activity("square_off", f"[CLOSED OUTSIDE TRADZO] {pos.get('symbol')} — broker is flat. Check the "
                      f"P&L in your broker app.", pos, "warning")
            return
        oid = await _place_stop({**pos, "quantity": qty}, token)
        position_service.update_position(pos["id"], {"slOrderId": oid, "slMissing": False, "status": "open",
                                                     "closingAt": None})
        done["sl_replaced"] += 1
        _activity("sl_replaced", f"{note} — placed a new stop-loss at ₹{float(pos['slPrice']):.0f} for "
                  f"{pos.get('symbol')} ({qty}).", pos, "warning")
    except Exception as exc:  # noqa: BLE001
        position_service.release_position_claim(pos["id"])
        if not pos.get("slAlertedAt"):
            position_service.update_position(pos["id"], {"slAlertedAt": ex._now_ist(), "slMissing": True})
            _activity("exit_error", f"{note} and could not be placed again ({exc}) — {pos.get('symbol')} is open "
                      f"WITHOUT a stop-loss. Tradzo keeps retrying every minute.", pos, "error")


# ── EOD exit, backups, summary, manual square-off ─────────────────────────────

async def time_exit(slot: str | None = None, retry: bool = False) -> dict:
    """EOD_EXIT: close every Crude 12.26 position still open, at the LTP.

    `slot` is the scheduled exit time; a job whose slot is not today's exit does nothing (both
    seasons' jobs are registered). In US winter time the 23:29:59 checkpoint itself is the EOD
    exit and these runs are its backups."""
    if slot and ce.parse_hms(slot) != ce.parse_hms(exit_time()):
        return {"skipped": f"slot {slot} inactive (today's exit {exit_time()})"}
    today = ex._today()
    todays = _positions_today(today)
    if any(p.get("status") == PENDING for p in todays):
        await _reconcile_pending(todays, ex._accounts_by_id())
    positions = [p for p in position_service.get_exitable_positions_for_date(today)
                 if p.get("strategyCode") == CODE]
    try:
        # MCX futures are carry-forward (NRML): one whose exit failed on an earlier day is still
        # open at the broker — close it now rather than let it ride.
        seen = {p["id"] for p in positions}
        positions += [p for p in position_service.get_stale_open_positions(today)
                      if p.get("strategyCode") == CODE and p["id"] not in seen]
    except Exception as exc:  # noqa: BLE001
        log.warning("Crude 12.26: could not load earlier open positions: %s", exc)
    if not positions:
        if not retry:
            log.info("Crude 12.26 EOD exit: nothing open.")
        return {"closed": 0, "failed": 0, "skipped": 0}
    accounts = ex._accounts_by_id()
    users = ex._users_by_id()
    ltps: dict[str, float] = {}
    for key in {p.get("marketDataKey") or p["instrumentKey"] for p in positions}:
        ltps[key] = await md.ltp(key)
    results = await asyncio.gather(*[
        exit_position(p, ce.REASON_EOD, ltps.get(p.get("marketDataKey") or p["instrumentKey"], 0.0), accounts, users)
        for p in positions], return_exceptions=True)
    summary = {"closed": sum(r == "closed" for r in results), "failed": sum(r == "failed" for r in results),
               "skipped": sum(r == "skipped" for r in results)}
    _close_out_deployments({p.get("userStrategyId") for p in positions}, today)
    log.info("Crude 12.26 EOD exit%s: %s", " (retry)" if retry else "", summary)
    return summary


def eod_summary(slot: str | None = None) -> dict:
    if slot and ce.parse_hms(slot) != ce.parse_hms(exit_time()):
        return {"skipped": f"slot {slot} inactive"}
    return ex.eod_cleanup(strategy_codes=(CODE,), label="CRUDE 12.26 EOD")


async def square_off_deployment(user_strategy_id: str) -> dict:
    """Manual "Square off": close this deployment's open position now and stop it for today."""
    today = ex._today()
    positions = [p for p in position_service.get_open_positions_for_user_strategy(user_strategy_id, today)
                 if p.get("status") in ("open", position_service.CLOSING_STATUS)]
    if not positions:
        firebase_service.update_user_strategy_status(user_strategy_id, "disabled_today")
        return {"closed": 0, "status": "disabled_today"}
    accounts = ex._accounts_by_id()
    users = ex._users_by_id()
    results = await asyncio.gather(*[exit_position(p, ce.REASON_MANUAL, 0.0, accounts, users) for p in positions],
                                   return_exceptions=True)
    closed = sum(r == "closed" for r in results)
    if closed < len(results):
        return {"closed": closed, "skipped": len(results) - closed, "status": "partial"}
    firebase_service.update_user_strategy_status(user_strategy_id, "disabled_today")
    return {"closed": closed, "skipped": 0, "status": "disabled_today"}


# ── 15:25 pre-check ───────────────────────────────────────────────────────────

async def pre_check() -> dict:
    """Contract + EMA history warm-up, today's EMAs, broker readiness, status 'ready'."""
    today = ex._today()
    if not trading_enabled():
        ex._log("pre_entry_check", "Crude 12.26 is switched off (CRUDE_EMA_TRADING_ENABLED=false) — no new "
                "entries today.", "info", date_str=today)
        return {"disabled": True}
    deployments = _deployments()
    if not deployments:
        return {"ready": 0, "skipped": 0}
    info = ""
    try:
        con = await md.contract()
        hist = await md.history(con["key"], force=True)
        info = f"{con['symbol']} (expiry {con['expiry']}), {len(hist)} history candles"
        try:
            snap = await md.snapshot(con)
            st = ce.ema_state(snap.candles)
            md.save_state(snap, st)
            info += (f" | now: close {st['close']:.2f}, 12 EMA {st['fast']:.2f}, 26 EMA {st['slow']:.2f} "
                     f"({'12 above 26' if st['fast'] > st['slow'] else '12 below 26'})")
        except Exception as exc:  # noqa: BLE001
            info += f" | live candles unavailable: {exc}"
        ex._log("pre_entry_check", f"Crude 12.26 contract today: {info}.", "info", date_str=today,
                metadata={"contract": con})
    except Exception as exc:  # noqa: BLE001
        ex._log("pre_entry_check", f"Crude 12.26 market data problem at the 15:25 check: {exc}. The 15:30 check "
                f"retries.", "warning", date_str=today)

    accounts = ex._accounts_by_id()
    users = ex._users_by_id()
    ready = skipped = 0
    for dep in deployments:
        user_id = dep.get("userId")
        paper = (users.get(user_id, {}) or {}).get("paperTrading", True)
        broker = dep.get("brokerName", "upstox")
        account = accounts.get(dep.get("brokerAccountId", ""))
        problem = None
        if not paper and broker not in SUPPORTED_BROKERS:
            problem = f"broker '{broker}' is not supported — redeploy on Kotak Neo, Upstox or Jainam"
        elif not paper and not ex._is_token_valid(account):
            problem = f"{broker.title()} account is not connected / its login failed — reconnect it before 15:30"
        if problem:
            skipped += 1
            ex._log("token_invalid", f"Crude 12.26 will not trade: {problem}.", "warning", date_str=today,
                    user_id=user_id, strategy_id=dep.get("strategyId"))
            continue
        ready += 1
        if dep.get("status") == "enabled":
            firebase_service.update_user_strategy_status(dep["id"], "ready")
        mult = max(int(dep.get("multiplier", 1) or 1), 1)
        ex._log("pre_entry_check", f"Crude 12.26 ready ({'paper' if paper else broker}) — {ce.lots_for(mult)} lots "
                f"per trade.", "info", date_str=today, user_id=user_id, strategy_id=dep.get("strategyId"),
                paper=paper)
    summary = {"ready": ready, "skipped": skipped, "info": info}
    log.info("Crude 12.26 pre-check: %s", summary)
    return summary


async def debug_snapshot() -> dict:
    """Admin view: contract, last candles and EMAs as the engine sees them now."""
    con = await md.contract()
    snap = await md.snapshot(con)
    closes = [c.close for c in snap.candles]
    fast = ce.ema_series(closes, ce.FAST)
    slow = ce.ema_series(closes, ce.SLOW)
    st = snap.state()
    tail = []
    for c, f, s in list(zip(snap.candles, fast, slow))[-30:]:
        tail.append({"start": c.start.strftime("%Y-%m-%d %H:%M"), "open": c.open, "high": c.high, "low": c.low,
                     "close": c.close, "ema12": None if f is None else round(f, 2),
                     "ema26": None if s is None else round(s, 2), "complete": c.complete})
    return {"contract": con, "asOf": snap.as_of.isoformat(), "ltp": snap.ltp, "candles": len(snap.candles),
            "missingMinutes": snap.missing_minutes, "signalIfNow": st.get("signal"),
            "ema12": _fmt(st.get("fast")), "ema26": _fmt(st.get("slow")), "last": tail,
            "exitToday": exit_time()}
