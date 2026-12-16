"""MCX market data for the Crude Oil Mini (CRUDEOILM) straddle.

ATM rule: CRUDEOILM options are options on FUTURES, so the ATM strike is the listed strike
nearest the LTP of the futures contract of the same month as the option (never spot).

Contract selection
------------------
* Options expiry day: NO trade (`crude_skip_option_expiry_day`, default on).
* Otherwise trade the nearest option expiry after today.
* "Gap" days — after the month's options have expired but on/before that month's FUTURES expiry
  (MCX options expire ~2 business days before their futures): the only options are next month's,
  but two futures trade. Two candidate ATM strikes are formed — one from the current-month futures
  price, one from the next-month futures price — and the one whose CE and PE premiums (next-month
  options) are closest to each other wins. That comparison is made early (15:25 pre-check, see
  `decide_basis`) and only the choice of futures is carried to 15:30, where the ATM strike is taken
  from that futures' live price — so the entry itself is never delayed.

Two sources, same output shape (`snapshot`):
  * Upstox — the public MCX instrument file (Upstox has no MCX option-chain API) + Upstox LTPs
    via the platform market-data account. Used for Upstox, Jainam and paper deployments.
  * Kotak  — Kotak's own expiries / futures-chain / option-chain APIs, authenticated with the
    client's own access token. Kotak deployments therefore don't depend on the Upstox account.
"""
from __future__ import annotations

import asyncio
import gzip
import json
import logging
import math
import threading
from datetime import date, datetime, timedelta

import httpx
import pytz

from config import settings

log = logging.getLogger("tradzo.mcx")
IST = pytz.timezone("Asia/Kolkata")

UNDERLYING = "CRUDEOILM"
KOTAK_SEGMENT = "mcx_fo"
# MCX contract spec: one CRUDEOILM lot = 10 barrels, prices quoted per barrel.
UNITS_PER_LOT = 10


# ── Pure selection helpers (unit-tested) ──────────────────────────────────────

class NoTradeToday(RuntimeError):
    """The strategy must not trade today (e.g. options expiry day)."""


def pick_option_expiry(expiries: list[date], today: date) -> date:
    """Nearest option expiry strictly after today (expiry day itself is never traded)."""
    cands = sorted(e for e in set(expiries) if e > today)
    if not cands:
        raise RuntimeError(f"No {UNDERLYING} option expiry after {today} "
                           f"(available: {sorted(set(expiries))[:6]})")
    return cands[0]


def pick_future_expiry(fut_expiries: list[date], option_expiry: date) -> date:
    """The futures contract underlying an option: the first futures expiry on/after it."""
    cands = sorted(e for e in set(fut_expiries) if e >= option_expiry)
    if not cands:
        raise RuntimeError(f"No {UNDERLYING} futures expiring on/after option expiry {option_expiry}")
    return cands[0]


def plan_contracts(option_expiries: list[date], fut_expiries: list[date], today: date) -> dict:
    """Which contracts today's entry uses.

    Returns {"option_expiry", "paired_fut", "current_fut", "gap"}:
      paired_fut  — the futures underlying the chosen options (normal ATM basis)
      current_fut — the nearest futures still trading today
      gap         — True on the days after this month's options expired, up to and including
                    this month's futures expiry; then both futures are ATM candidates.
    Raises NoTradeToday on an options expiry day.
    """
    opts = sorted(set(option_expiries))
    futs = sorted(set(fut_expiries))
    if today in opts and getattr(settings, "crude_skip_option_expiry_day", True):
        raise NoTradeToday(f"{today:%d %b %Y} is a {UNDERLYING} options expiry day — no trade today.")
    expiry = pick_option_expiry(opts, today - timedelta(days=0 if getattr(
        settings, "crude_skip_option_expiry_day", True) else 1))
    paired = pick_future_expiry(futs, expiry)
    current = next((f for f in futs if f >= today), paired)
    gap = current < paired
    return {"option_expiry": expiry, "paired_fut": paired, "current_fut": current, "gap": gap}


def choose_basis(cur: dict | None, nxt: dict) -> str:
    """Pick the ATM basis on a gap day: "current" or "paired" (next-month futures).

    Each candidate is {"strike", "ce", "pe"} — the ATM strike from that futures price and the
    next-month CE/PE premiums at it. The candidate whose CE and PE are closest wins; ties, a
    missing price or identical strikes keep the normal (paired) basis.
    """
    if not cur or cur["strike"] == nxt["strike"]:
        return "paired"
    if min(cur["ce"], cur["pe"]) <= 0:
        return "paired"
    if min(nxt["ce"], nxt["pe"]) <= 0:
        return "current"
    return "current" if abs(cur["ce"] - cur["pe"]) < abs(nxt["ce"] - nxt["pe"]) else "paired"


STRIKE_STEP = 50          # CRUDEOILM options are listed every ₹50


class StrikeOutOfRange(RuntimeError):
    """Today's ATM strike is not in the option chain we have (e.g. a partial chain)."""


def atm_strike(price: float, step: float = STRIKE_STEP) -> float:
    """ATM straight from the futures price: rounded to the nearest `step` (a tie rounds down).

    7101 → 7100, 7124.9 → 7100, 7125 → 7100, 7125.1 → 7150.
    """
    if price <= 0:
        raise RuntimeError(f"Invalid {UNDERLYING} futures price {price}")
    lower = math.floor(round(price / step, 9)) * step
    return float(lower + step if price - lower > step / 2 else lower)


def nearest_strike(price: float, strikes: list[float]) -> float:
    """Today's ATM strike, computed from the futures price (see atm_strike), and confirmed
    to be listed. Never substitutes another strike: raises StrikeOutOfRange if it is missing."""
    k = atm_strike(price)
    if k not in set(float(x) for x in strikes):
        rng = f"{min(strikes):g}–{max(strikes):g}, {len(strikes)} strikes" if strikes else "no strikes"
        raise StrikeOutOfRange(
            f"ATM {UNDERLYING} strike {k:g} (futures {price:.2f}) is not in the option chain ({rng}); "
            f"not trading a different strike")
    return k


def _ist_today() -> date:
    return datetime.now(IST).date()


def _parse_date(value) -> date | None:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)) or (isinstance(value, str) and value.isdigit()):
        v = float(value)
        if v > 1e11:            # epoch milliseconds
            v /= 1000.0
        return datetime.fromtimestamp(v, IST).date()
    s = str(value).strip()
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%B-%Y", "%d %b %Y", "%d%b%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(s.title() if "%b" in fmt or "%B" in fmt else s, fmt).date()
        except ValueError:
            continue
    return None


def _strike_key(v) -> float:
    return float(round(float(v), 2))


# ── Upstox source ─────────────────────────────────────────────────────────────

_upstox_cache: dict = {"day": None, "rows": None}
_upstox_lock = threading.Lock()


async def _download_upstox_mcx() -> list[dict]:
    url = getattr(settings, "upstox_mcx_instruments_url",
                  "https://assets.upstox.com/market-quote/instruments/exchange/MCX.json.gz")
    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
        resp = await client.get(url)
    if resp.status_code != 200:
        raise RuntimeError(f"Upstox MCX instrument download failed: HTTP {resp.status_code}")
    raw = resp.content
    try:
        raw = gzip.decompress(raw)
    except OSError:
        pass  # already decompressed by the transport
    data = json.loads(raw)
    rows = []
    for r in data if isinstance(data, list) else []:
        sym = str(r.get("trading_symbol") or "").upper()
        und = str(r.get("underlying_symbol") or r.get("asset_symbol") or "").upper()
        if und != UNDERLYING and not sym.startswith(UNDERLYING + " ") and not sym.startswith(UNDERLYING + "2"):
            continue
        itype = str(r.get("instrument_type") or "").upper()
        if itype not in ("CE", "PE", "FUT", "FUTCOM"):
            continue
        rows.append(r)
    log.info("Upstox MCX instruments: %d %s contracts cached.", len(rows), UNDERLYING)
    return rows


async def upstox_instruments(force: bool = False) -> list[dict]:
    today = _ist_today()
    with _upstox_lock:
        if not force and _upstox_cache["day"] == today and _upstox_cache["rows"]:
            return _upstox_cache["rows"]
    rows = await _download_upstox_mcx()
    if not rows:
        raise RuntimeError(f"Upstox MCX instrument file has no {UNDERLYING} contracts")
    with _upstox_lock:
        _upstox_cache.update(day=today, rows=rows)
    return rows


def _upstox_index(rows: list[dict]) -> tuple[dict, dict]:
    """(options {expiry: {strike: {CE: row, PE: row}}}, futures {expiry: row})."""
    opts: dict[date, dict[float, dict]] = {}
    futs: dict[date, dict] = {}
    for r in rows:
        exp = _parse_date(r.get("expiry"))
        if not exp:
            continue
        itype = str(r.get("instrument_type") or "").upper()
        if itype in ("CE", "PE"):
            opts.setdefault(exp, {}).setdefault(_strike_key(r.get("strike_price") or 0), {})[itype] = r
        else:
            futs[exp] = r
    return opts, futs


async def _upstox_plan(today: date) -> tuple[dict, dict, dict]:
    rows = await upstox_instruments()
    opts, futs = _upstox_index(rows)
    plan = plan_contracts(list(opts), list(futs), today)
    return plan, opts, futs


async def upstox_snapshot(today: date | None = None, basis: str = "paired") -> dict:
    from services import market_data_service

    today = today or _ist_today()
    plan, opts, futs = await _upstox_plan(today)
    expiry = plan["option_expiry"]
    use_current = basis == "current" and plan["gap"]
    fut_exp = plan["current_fut"] if use_current else plan["paired_fut"]
    fut = futs[fut_exp]
    fut_key = fut["instrument_key"]

    ltps = await market_data_service.get_ltps([fut_key])
    fut_price = ltps.get(fut_key, 0.0)
    if fut_price <= 0:
        raise RuntimeError(f"No LTP for {UNDERLYING} futures {fut.get('trading_symbol')} ({fut_key})")

    chain = {k: v for k, v in opts[expiry].items() if "CE" in v and "PE" in v}
    atm = nearest_strike(fut_price, list(chain))
    ce, pe = chain[atm]["CE"], chain[atm]["PE"]
    leg_ltps = await market_data_service.get_ltps([ce["instrument_key"], pe["instrument_key"]])
    snap = {
        "source": "upstox",
        "underlying": UNDERLYING,
        "expiry": expiry.isoformat(),
        "fut_expiry": fut_exp.isoformat(),
        "fut_key": fut_key,
        "fut_symbol": fut.get("trading_symbol"),
        "fut_price": fut_price,
        "atm_strike": atm,
        "ce_key": ce["instrument_key"],
        "pe_key": pe["instrument_key"],
        "ce_symbol": ce.get("trading_symbol"),
        "pe_symbol": pe.get("trading_symbol"),
        "ce_ltp": leg_ltps.get(ce["instrument_key"], 0.0),
        "pe_ltp": leg_ltps.get(pe["instrument_key"], 0.0),
        "lot_size": int(float(ce.get("lot_size") or 0) or 0),
        "basis": "current" if use_current else "paired",
        "gap": plan["gap"],
    }
    log.info("CRUDEOILM (Upstox): fut %s=%.2f → ATM %s, option expiry %s, CE %.2f PE %.2f [basis %s]",
             snap["fut_symbol"], fut_price, atm, snap["expiry"], snap["ce_ltp"], snap["pe_ltp"], snap["basis"])
    return snap


async def _upstox_decide(today: date) -> dict:
    from services import market_data_service

    plan, opts, futs = await _upstox_plan(today)
    out = {"date": today.isoformat(), "plan": {k: (v.isoformat() if isinstance(v, date) else v)
                                               for k, v in plan.items()}, "basis": "paired", "source": "upstox"}
    if not plan["gap"]:
        return out
    chain = {k: v for k, v in opts[plan["option_expiry"]].items() if "CE" in v and "PE" in v}
    cur_key = futs[plan["current_fut"]]["instrument_key"]
    nxt_key = futs[plan["paired_fut"]]["instrument_key"]
    fut_ltps = await market_data_service.get_ltps([cur_key, nxt_key])
    cands = {}
    for name, key in (("current", cur_key), ("paired", nxt_key)):
        price = fut_ltps.get(key, 0.0)
        if price > 0:
            k = nearest_strike(price, list(chain))
            cands[name] = {"fut_price": price, "strike": k,
                           "ce_key": chain[k]["CE"]["instrument_key"], "pe_key": chain[k]["PE"]["instrument_key"]}
    if "paired" not in cands:
        raise RuntimeError("No LTP for next-month CRUDEOILM futures")
    opt_ltps = await market_data_service.get_ltps(
        [c[x] for c in cands.values() for x in ("ce_key", "pe_key")])
    for c in cands.values():
        c["ce"] = opt_ltps.get(c["ce_key"], 0.0)
        c["pe"] = opt_ltps.get(c["pe_key"], 0.0)
    out["candidates"] = cands
    out["basis"] = choose_basis(cands.get("current"), cands["paired"])
    return out


def upstox_key_for(expiry: str, strike: float, option_type: str) -> str | None:
    """Upstox instrument key for a CRUDEOILM option, from the cached file (no network)."""
    rows = _upstox_cache.get("rows") or []
    if not rows:
        return None
    opts, _ = _upstox_index(rows)
    leg = opts.get(_parse_date(expiry), {}).get(_strike_key(strike), {}).get(option_type.upper())
    return leg.get("instrument_key") if leg else None


# ── Kotak source ──────────────────────────────────────────────────────────────

async def _kotak_futures(handle) -> dict[date, tuple[str, str, float]]:
    """{expiry: (neoSymbol, trading symbol, LTP)} for the listed CRUDEOILM futures."""
    from services import kotak_service

    out: dict[date, tuple[str, str, float]] = {}
    chain = await kotak_service.option_chain(handle, exchange=KOTAK_SEGMENT, underlying=UNDERLYING,
                                             instrument_type="fut")
    for f in kotak_service.chain_futures(chain):
        exp = _parse_date(f["expiry"])
        if exp:
            out[exp] = (f["neo"], f["symbol"], f["ltp"])
    if not out:
        # Fall back to the expiries API + one single-contract futures chain per expiry.
        for e in await kotak_service.expiries(handle, UNDERLYING, KOTAK_SEGMENT, "fut"):
            fexp = _parse_date(e)
            if not fexp:
                continue
            ch = await kotak_service.option_chain(handle, exchange=KOTAK_SEGMENT, underlying=UNDERLYING,
                                                  instrument_type="fut", expiry=fexp.isoformat())
            for f in kotak_service.chain_futures(ch):
                if _parse_date(f["expiry"]) in (None, fexp):
                    out[fexp] = (f["neo"], f["symbol"], f["ltp"])
    return out


async def _kotak_fut_ltp(handle, futs: dict, fexp: date) -> tuple[str, str, float]:
    from services import kotak_service

    neo, sym, ltp = futs[fexp]
    if ltp <= 0 and neo:
        ltp = (await kotak_service.quotes_ltp(handle, [neo])).get(neo, 0.0)
    if ltp <= 0:
        raise RuntimeError(f"No LTP for {UNDERLYING} futures {sym or fexp}")
    return neo, sym, ltp


async def _kotak_plan(handle, today: date) -> tuple[dict, dict]:
    from services import kotak_service

    exps = [d for d in (_parse_date(e) for e in await kotak_service.expiries(
        handle, UNDERLYING, KOTAK_SEGMENT, "option")) if d]
    futs = await _kotak_futures(handle)
    return plan_contracts(exps, list(futs), today), futs


KOTAK_CHAIN_COUNT = 40
KOTAK_WIDE_CHAIN_COUNT = 300


def _paired_strikes(chain: dict) -> dict:
    from services import kotak_service

    return {k: v for k, v in kotak_service.chain_strikes(chain).items() if "CE" in v and "PE" in v}


async def _kotak_chain_covering(handle, expiry: date, prices: list[float]) -> tuple[dict, dict]:
    """Option chain that lists the ATM strike (futures price rounded to ₹50) for every price.

    Kotak's `count` returns a window of strikes that is not always centred on the futures price
    (on 15 Dec 2026 a 40-strike CRUDEOILM chain topped out at 5400 with futures at 7101). If the
    first window lacks a needed strike, ask again for the whole chain.
    """
    from services import kotak_service

    chain = await kotak_service.option_chain(handle, exchange=KOTAK_SEGMENT, underlying=UNDERLYING,
                                             expiry=expiry.isoformat(), count=KOTAK_CHAIN_COUNT)
    strikes = _paired_strikes(chain)

    wanted = {atm_strike(p) for p in prices if p > 0}

    def covers(ks) -> bool:
        return wanted <= set(ks)

    if not covers(strikes):
        log.warning("Kotak %s chain (%s strikes, %s–%s) lacks ATM %s — fetching the full chain",
                    UNDERLYING, len(strikes), min(strikes, default=None), max(strikes, default=None), sorted(wanted))
        try:
            wide = await kotak_service.option_chain(handle, exchange=KOTAK_SEGMENT, underlying=UNDERLYING,
                                                    expiry=expiry.isoformat(), count=KOTAK_WIDE_CHAIN_COUNT)
            wide_strikes = _paired_strikes(wide)
            if len(wide_strikes) >= len(strikes):
                chain, strikes = wide, wide_strikes
        except Exception as exc:  # noqa: BLE001 — nearest_strike() below refuses if still uncovered
            log.warning("Kotak full %s chain request failed: %s", UNDERLYING, exc)
    return chain, strikes


async def kotak_snapshot(handle, today: date | None = None, basis: str = "paired") -> dict:
    from services import kotak_service

    today = today or _ist_today()
    plan, futs = await _kotak_plan(handle, today)
    expiry = plan["option_expiry"]
    use_current = basis == "current" and plan["gap"]
    fut_exp = plan["current_fut"] if use_current else plan["paired_fut"]
    fut_neo, fut_sym, fut_price = await _kotak_fut_ltp(handle, futs, fut_exp)

    chain, strikes = await _kotak_chain_covering(handle, expiry, [fut_price])
    atm = nearest_strike(fut_price, list(strikes))
    lot, mult = kotak_service.chain_lot_info(chain)
    ce, pe = strikes[atm]["CE"], strikes[atm]["PE"]
    snap = {
        "source": "kotak",
        "underlying": UNDERLYING,
        "expiry": expiry.isoformat(),
        "fut_expiry": fut_exp.isoformat(),
        "fut_key": fut_neo,
        "fut_symbol": fut_sym,
        "fut_price": fut_price,
        "atm_strike": atm,
        "ce_key": ce["key"],
        "pe_key": pe["key"],
        "ce_symbol": ce["symbol"],
        "pe_symbol": pe["symbol"],
        "ce_ltp": ce["ltp"],
        "pe_ltp": pe["ltp"],
        "lot_size": lot,
        "multiplier": mult,
        "basis": "current" if use_current else "paired",
        "gap": plan["gap"],
    }
    log.info("CRUDEOILM (Kotak): fut %s=%.2f → ATM %s, option expiry %s, CE %s %.2f, PE %s %.2f, "
             "mktLot=%s multiplier=%s [basis %s]", fut_sym, fut_price, atm, snap["expiry"], ce["symbol"],
             ce["ltp"], pe["symbol"], pe["ltp"], lot, mult, snap["basis"])
    return snap


async def _kotak_decide(handle, today: date) -> dict:
    from services import kotak_service

    plan, futs = await _kotak_plan(handle, today)
    out = {"date": today.isoformat(), "plan": {k: (v.isoformat() if isinstance(v, date) else v)
                                               for k, v in plan.items()}, "basis": "paired", "source": "kotak"}
    if not plan["gap"]:
        return out
    prices = {}
    for name, fexp in (("current", plan["current_fut"]), ("paired", plan["paired_fut"])):
        try:
            _, _, prices[name] = await _kotak_fut_ltp(handle, futs, fexp)
        except RuntimeError:
            continue
    if "paired" not in prices:
        raise RuntimeError("No LTP for next-month CRUDEOILM futures")
    _, strikes = await _kotak_chain_covering(handle, plan["option_expiry"], list(prices.values()))
    cands = {}
    for name, price in prices.items():
        k = nearest_strike(price, list(strikes))
        cands[name] = {"fut_price": price, "strike": k, "ce": strikes[k]["CE"]["ltp"], "pe": strikes[k]["PE"]["ltp"]}
    if "paired" not in cands:
        raise RuntimeError("No LTP for next-month CRUDEOILM futures")
    out["candidates"] = cands
    out["basis"] = choose_basis(cands.get("current"), cands["paired"])
    return out


# ── Daily basis decision (made at the 15:25 pre-check, reused at 15:30) ──────

_decision: dict = {}


def cached_decision(today: date | None = None) -> dict | None:
    today = today or _ist_today()
    return _decision.get("value") if _decision.get("date") == today.isoformat() else None


async def decide_basis(today: date | None = None, kotak_handle=None) -> dict:
    """Decide today's contracts and ATM basis once; cached for the entry.

    Raises NoTradeToday on an options expiry day. Kotak data first (any logged-in Kotak
    account: `kotak_handle`, else one found by kotak_data_handle()); Upstox only as fallback.
    """
    today = today or _ist_today()
    errors = []
    result = None
    if not kotak_handle:
        kotak_handle = await kotak_data_handle()
    if kotak_handle:
        try:
            result = await _kotak_decide(kotak_handle, today)
        except NoTradeToday:
            raise
        except Exception as exc:  # noqa: BLE001
            errors.append(f"kotak: {exc}")
    else:
        errors.append("kotak: no logged-in Kotak account")
    if result is None:
        try:
            result = await _upstox_decide(today)
        except NoTradeToday:
            raise
        except Exception as exc:  # noqa: BLE001
            errors.append(f"upstox: {exc}")
    if result is None:
        raise RuntimeError("Could not decide today's CRUDEOILM contracts — " + "; ".join(errors))
    _decision.update(date=today.isoformat(), value=result)
    log.info("CRUDEOILM basis for %s: %s", today, result)
    return result


def describe_decision(d: dict) -> str:
    plan = d.get("plan", {})
    if not plan.get("gap"):
        return (f"options {plan.get('option_expiry')} with futures {plan.get('paired_fut')} "
                f"(normal day — ATM from that futures at 15:30)")
    c = d.get("candidates", {})

    def fmt(name):
        x = c.get(name)
        if not x:
            return f"{name}: no price"
        return (f"{name}-month futures {x['fut_price']:.0f} → ATM {x['strike']:g} "
                f"(CE {x['ce']:.1f} / PE {x['pe']:.1f}, diff {abs(x['ce'] - x['pe']):.1f})")
    chosen = "current-month" if d.get("basis") == "current" else "next-month"
    return f"gap day — {fmt('current')} vs {fmt('paired')} → using {chosen} futures for the ATM at 15:30"


def kotak_quantity(lots: int, snap: dict) -> tuple[int, float]:
    """(order quantity, P&L units per quantity) for a Kotak CRUDEOILM order of `lots` lots.

    Kotak expects `qt` in multiples of its market lot. Whether that lot is 1 (quantity in lots,
    price multiplier 10) or 10 (quantity in barrels, multiplier 1), mktLot × multiplier must
    equal the 10-barrel contract — anything else is refused rather than guessed.
    """
    lot = int(snap.get("lot_size") or 0)
    mult = float(snap.get("multiplier") or 1.0)
    if lot <= 0:
        raise RuntimeError("Kotak did not report a market lot for CRUDEOILM — refusing to size the order")
    if lot == 1 and abs(mult - 1.0) < 1e-9:
        # Lot of 1 with no multiplier: quantity is in lots (how Neo takes commodity orders).
        # If Kotak wanted barrels instead, qt=1 is not a lot multiple and is rejected — safe.
        log.warning("Kotak CRUDEOILM chain reports mktLot=1, multiplier=1 — sizing in lots.")
        return int(lots), float(UNITS_PER_LOT)
    if abs(lot * mult - UNITS_PER_LOT) > 1e-6:
        raise RuntimeError(
            f"Unexpected Kotak CRUDEOILM lot data (mktLot={lot}, multiplier={mult}); "
            f"expected mktLot×multiplier = {UNITS_PER_LOT} barrels. Not placing orders."
        )
    return int(lots) * lot, mult


# ── Kotak as the crude market-data source ──────────────────────────────────────

_data_account: dict = {"id": None}
# Firestore read budget: the account list is cached 5 min, and "no usable Kotak account" for 60 s,
# because live P&L / LTP fallbacks can ask for a handle every few seconds.
_accounts_memo: dict = {"at": 0.0, "rows": None}
_none_memo: dict = {"at": 0.0}
_ACCOUNTS_TTL = 300.0
_NONE_TTL = 60.0


async def kotak_data_handle() -> str | None:
    """A session handle on ANY connected Kotak account, for reading CRUDEOILM data.

    Kotak serves MCX quotes, expiries and the option chain, so crude data does not depend on
    an Upstox login. Prefers an account with a fresh session already cached (no new login);
    otherwise logs one in. Remembers the account that worked. None if no Kotak account works.
    """
    import time as _t
    from services import firebase_service, kotak_service
    now = _t.monotonic()
    if _none_memo["at"] and now - _none_memo["at"] < _NONE_TTL:
        return None
    if _accounts_memo["rows"] is not None and now - _accounts_memo["at"] < _ACCOUNTS_TTL:
        accounts = list(_accounts_memo["rows"])
    else:
        try:
            accounts = [a for a in firebase_service.list_broker_accounts()
                        if a.get("broker") == "kotak" and a.get("isConnected")]
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not list Kotak accounts for market data: %s", exc)
            _none_memo["at"] = now
            return None
        _accounts_memo.update(at=now, rows=list(accounts))
    if not accounts:
        _none_memo["at"] = now
        return None
    # Order: the account that worked last, then accounts without a login error.
    accounts.sort(key=lambda a: (a["id"] != _data_account["id"], bool(a.get("lastLoginError"))))
    for a in accounts:
        sess = kotak_service.cached_session(a["id"])
        if sess and sess.is_fresh():
            _data_account["id"] = a["id"]
            return sess.to_handle()
    for a in accounts[:3]:                      # bounded: each attempt is a real login
        try:
            sess = await kotak_service.ensure_session(a["id"])
            _data_account["id"] = a["id"]
            return sess.to_handle()
        except Exception as exc:  # noqa: BLE001
            log.warning("Kotak account %s unusable for market data: %s", a["id"], exc)
    _none_memo["at"] = _t.monotonic()
    return None


def cached_data_handle() -> str | None:
    """The crude data account's session if it is already logged in today (never logs in).

    For hot paths such as live P&L pricing, which must not trigger broker logins.
    """
    from services import kotak_service
    acc_id = _data_account["id"]
    sess = kotak_service.cached_session(acc_id) if acc_id else None
    return sess.to_handle() if sess and sess.is_fresh() else None


async def upstox_view_of(ref: dict) -> dict | None:
    """The same contracts as `ref` (a Kotak snapshot), with Upstox instrument keys.

    Upstox and Jainam deployments (and paper) then trade exactly the strike and expiry Kotak
    data chose. Keys come from Upstox's public instrument file (no token needed); prices are
    the same exchange contract's, so Kotak's LTPs are used. None if a key can't be mapped.
    """
    try:
        rows = await upstox_instruments()
    except Exception as exc:  # noqa: BLE001
        log.warning("Upstox MCX instrument file unavailable: %s", exc)
        return None
    opts, futs = _upstox_index(rows)
    legs = opts.get(_parse_date(ref.get("expiry")), {}).get(_strike_key(ref.get("atm_strike") or 0), {})
    ce, pe = legs.get("CE"), legs.get("PE")
    if not ce or not pe:
        return None
    fut = futs.get(_parse_date(ref.get("fut_expiry"))) or {}
    return {**ref,
            "source": "kotak",
            "ce_key": ce["instrument_key"], "pe_key": pe["instrument_key"],
            "ce_symbol": ce.get("trading_symbol"), "pe_symbol": pe.get("trading_symbol"),
            "fut_key": fut.get("instrument_key") or ref.get("fut_key"),
            "lot_size": int(float(ce.get("lot_size") or 0) or 0)}
