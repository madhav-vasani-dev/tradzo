"""Market Data Service — Upstox REST APIs for price discovery.

Used by the execution engine at 12:00 PM to:
  1. Fetch the Nifty 50 spot price.
  2. Fetch the option chain to find ATM CE/PE instrument keys + LTPs.
  3. Determine the nearest live expiry from Upstox's own contract list.

All calls use the admin's market data access token (stored in token_store
against the isMarketDataSource broker account).

No WebSocket is used in Phase 1. Price polling for P&L display is REST-based.
"""
import logging
import math
from datetime import datetime, date, timedelta

import asyncio
import httpx
import pytz

from utils import token_store
from services import firebase_service

log = logging.getLogger("tradzo.market_data")

UPSTOX_BASE = "https://api.upstox.com/v2"
NIFTY_INDEX_KEY = "NSE_INDEX|Nifty 50"

IST = pytz.timezone("Asia/Kolkata")


# ── Expiry helpers ────────────────────────────────────────────────────────────
# The expiry is NEVER computed from a calendar rule. NSE moves it for holidays (and has
# changed the weekday before), so it is read from Upstox's contract list instead.

_expiry_cache: dict[str, date] = {}     # today's IST date -> chosen expiry


def _today_ist() -> date:
    return datetime.now(IST).date()


# An Upstox call slower than this is abandoned for the fallback sources, so a hung Upstox
# response can never push the 12:00 entry late.
UPSTOX_TIME_LIMIT = 3.0
# After Upstox fails (rejected token, timeout…) it is skipped for this long, so the following
# calls — e.g. the spot re-read 0.6 s before the 12:00 orders — go straight to the fallback.
UPSTOX_SKIP_SECONDS = 60.0
# Kotak is the first price source; a slow Kotak answer is abandoned for the Upstox account.
KOTAK_TIME_LIMIT = 3.0
_upstox_skip: dict = {"until": 0.0}


def _upstox_usable() -> bool:
    import time as _t
    return _t.monotonic() >= _upstox_skip["until"]


def _upstox_failed(exc: BaseException) -> None:
    import time as _t
    _upstox_skip["until"] = _t.monotonic() + UPSTOX_SKIP_SECONDS
    log.warning("Upstox market data failed (%s) — using the fallback sources for %.0fs.",
                str(exc)[:120] or type(exc).__name__, UPSTOX_SKIP_SECONDS)


def pick_nearest_expiry(expiries: list[date], today: date) -> date | None:
    """The soonest expiry on or after `today` (today itself counts: expiry-day trading)."""
    upcoming = sorted(e for e in expiries if e >= today)
    return upcoming[0] if upcoming else None


async def get_nifty_expiries(access_token: str | None = None) -> list[date]:
    """Every live Nifty option expiry on/after today, from Upstox's option-contract list."""
    token = access_token or _get_market_data_token()
    if not token:
        raise RuntimeError("No valid access token available for market data.")

    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.get(
            f"{UPSTOX_BASE}/option/contract",
            params={"instrument_key": NIFTY_INDEX_KEY},
            headers=_auth_headers(token),
        )
    if resp.status_code != 200:
        raise RuntimeError(f"Option contract list failed: {resp.status_code} {resp.text}")

    today = _today_ist()
    found: set[date] = set()
    for row in resp.json().get("data") or []:
        raw = row.get("expiry")
        if not raw:
            continue
        try:
            d = date.fromisoformat(str(raw)[:10])
        except ValueError:
            continue
        if d >= today:
            found.add(d)
    return sorted(found)


async def _probe_expiry_via_chain(token: str | None, today: date, days: int = 14) -> date | None:
    """Fallback: walk forward from today and take the first date that HAS an option chain."""
    for offset in range(days + 1):
        d = today + timedelta(days=offset)
        if d.weekday() >= 5:
            continue
        try:
            if await get_option_chain(d, token):
                log.info("Expiry found by probing the option chain: %s", d)
                return d
        except Exception as exc:  # noqa: BLE001 — a missing expiry just means no chain
            log.debug("No chain for %s: %s", d, exc)
    return None


async def get_nearest_expiry(access_token: str | None = None, *, refresh: bool = False) -> date:
    """The nearest live Nifty expiry, resolved from Upstox (cached for the day).

    Order of trust: Upstox's contract list -> probing option chains day by day.
    Raises RuntimeError only if neither can find one.
    """
    today = _today_ist()
    key = today.isoformat()
    if not refresh and key in _expiry_cache:
        return _expiry_cache[key]

    expiry: date | None = None
    try:
        expiry = pick_nearest_expiry(
            await asyncio.wait_for(get_nifty_expiries(access_token), UPSTOX_TIME_LIMIT), today)
    except Exception as exc:  # noqa: BLE001
        log.warning("Contract-list expiry lookup failed (%s) - using Upstox's public instrument file.",
                    exc or type(exc).__name__)
    if expiry is None:
        try:
            from services import nifty_fallback
            expiry = await nifty_fallback.nearest_expiry()
        except Exception as exc:  # noqa: BLE001
            log.warning("Instrument-file expiry lookup failed (%s) - probing option chains.", exc)
    if expiry is None and (access_token or _get_market_data_token()):
        expiry = await _probe_expiry_via_chain(access_token, today)
    if expiry is None:
        raise RuntimeError("Could not determine the Nifty option expiry (Upstox API and instrument file).")

    _expiry_cache.clear()
    _expiry_cache[key] = expiry
    log.info("Nifty expiry resolved from Upstox: %s", expiry)
    return expiry


def get_atm_strike(spot: float, step: int = 50) -> int:
    """Nearest multiple of `step` to spot; exact ties round UP (22725 -> 22750).

    (Python's round() is banker's rounding, which sent 22725 down but 22775 up.)
    """
    return int(math.floor(spot / step + 0.5)) * step


# ── Market data token ─────────────────────────────────────────────────────────

def _to_dt(value) -> datetime:
    """Coerce a Firestore timestamp / ISO string / datetime to an aware datetime."""
    if isinstance(value, datetime):
        return value if value.tzinfo else IST.localize(value)
    if hasattr(value, "timestamp"):
        return datetime.fromtimestamp(value.timestamp(), IST)
    if isinstance(value, str):
        return datetime.fromisoformat(value)
    return datetime.now(IST)


_TOKEN_TTL_OK = 60.0       # a resolved token is reused this long (tokens last a day)
_TOKEN_TTL_NONE = 20.0     # "no token" is remembered briefly, so a fix is picked up fast
_token_memo: dict = {"at": 0.0, "token": None}


def invalidate_token_cache() -> None:
    """Forget the cached market-data token (a source or broker token just changed)."""
    _token_memo["at"] = 0.0


def _get_market_data_token() -> str | None:
    """The app-wide market-data token, cached in memory.

    Every price request calls this (live P&L for each open position every cycle, VWAP checks,
    option chains). Uncached, each call cost several Firestore reads — and with no working
    Upstox token it scanned every broker account — which exhausted Firestore's daily read
    quota on 15 Dec 2026. Results are now reused for up to a minute.
    """
    import time as _t
    age = _t.monotonic() - _token_memo["at"]
    ttl = _TOKEN_TTL_OK if _token_memo["token"] else _TOKEN_TTL_NONE
    if _token_memo["at"] and age < ttl:
        return _token_memo["token"]
    token = _resolve_market_data_token()
    _token_memo.update(at=_t.monotonic(), token=token)
    return token


def _resolve_market_data_token() -> str | None:
    """Return the token to use for market data, app-wide (uncached — use _get_market_data_token).

    1. The admin's ordered market-data sources (Analytics tokens / Upstox accounts), with
       automatic failover — see services/market_data_sources.py.
    2. If none is configured or usable and "user fallback" is allowed (default): the account
       flagged isMarketDataSource, then any connected Upstox account (the old behaviour).
    """
    try:
        from services import market_data_sources
        token, _source = market_data_sources.get_token()
        if token:
            return token
        if not market_data_sources.user_fallback_allowed():
            log.error("No market data source is usable and the user-account fallback is off.")
            return None
    except Exception as exc:  # noqa: BLE001 — never let the source table break prices
        log.warning("Market data sources unavailable, using the account fallback: %s", exc)

    # 1. Try the primary market data account first
    account = firebase_service.get_market_data_account()
    if account:
        tokens = token_store.get_tokens(account["id"])
        if tokens and tokens.get("access_token"):
            expiry_raw = account.get("expiresAt")
            if expiry_raw is None or _to_dt(expiry_raw) > datetime.now(IST):
                return tokens["access_token"]
            else:
                log.warning("Market data account %s has expired token.", account["id"])
        else:
            log.warning("Market data account %s token is corrupt or missing.", account["id"])

    # 2. Fall back to any other connected Upstox account with a valid token
    log.info("Searching other connected Upstox accounts for active market data token...")
    for acc in firebase_service.list_broker_accounts():
        if acc.get("broker") == "upstox" and acc.get("isConnected"):
            tokens = token_store.get_tokens(acc["id"])
            if tokens and tokens.get("access_token"):
                expiry_raw = acc.get("expiresAt")
                if expiry_raw is None or _to_dt(expiry_raw) > datetime.now(IST):
                    log.info("Using Upstox account %s as market data source fallback.", acc["id"])
                    return tokens["access_token"]

    log.error("No connected Upstox account has a valid, decrypted market data token.")
    return None


# ── Upstox REST helpers ───────────────────────────────────────────────────────

def _auth_headers(token: str) -> dict:
    return {
        "accept": "application/json",
        "Authorization": f"Bearer {token}",
    }


async def get_nifty_spot(access_token: str | None = None) -> float:
    """Current Nifty 50 index LTP: Kotak first, then a logged-in Upstox account, then Upstox's
    public candles.

    Raises RuntimeError only if every source fails.
    """
    from services import nifty_fallback
    errors = []
    try:
        spot, _src = await asyncio.wait_for(nifty_fallback.nifty_spot(public=False), KOTAK_TIME_LIMIT)
        return spot
    except Exception as exc:  # noqa: BLE001
        errors.append(f"kotak: {str(exc)[:120] or type(exc).__name__}")
    token = access_token or _get_market_data_token()
    if token and _upstox_usable():
        try:
            return await asyncio.wait_for(_upstox_nifty_spot(token), UPSTOX_TIME_LIMIT)
        except Exception as exc:  # noqa: BLE001
            _upstox_failed(exc)
            errors.append(f"upstox: {str(exc)[:120] or type(exc).__name__}")
    else:
        errors.append("upstox: no logged-in account token" if not token else "upstox: skipped after a recent failure")
    try:
        spot, src = await nifty_fallback.nifty_spot()
        log.warning("Nifty spot from the public-candle fallback (%s): %.2f — %s", src, spot, "; ".join(errors))
        return spot
    except Exception as exc:  # noqa: BLE001
        errors.append(f"public: {exc}")
    raise RuntimeError("Nifty spot fetch failed — " + " | ".join(errors))


async def _upstox_nifty_spot(token: str) -> float:

    url = f"{UPSTOX_BASE}/market-quote/ltp"
    params = {"instrument_key": NIFTY_INDEX_KEY}

    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(url, params=params, headers=_auth_headers(token))

    if resp.status_code != 200:
        raise RuntimeError(
            f"Nifty spot fetch failed: {resp.status_code} {resp.text}"
        )

    data = resp.json().get("data", {})
    # Key is like "NSE_INDEX:Nifty 50" in the response
    for key, val in data.items():
        if "Nifty 50" in key or "NIFTY" in key.upper():
            ltp = val.get("last_price") or val.get("ltp") or 0.0
            log.info("Nifty 50 spot LTP: %.2f", ltp)
            return float(ltp)

    raise RuntimeError(f"Nifty 50 LTP not found in response: {data}")


async def get_option_chain(
    expiry: date,
    access_token: str | None = None,
) -> list[dict]:
    """Fetch the Nifty option chain for the given expiry date.

    Returns a list of strike dicts from the Upstox option chain API.
    Each dict has the shape:
      {
        "strike_price": float,
        "call_options": {
          "instrument_key": str,
          "market_data": {"ltp": float, ...}
        },
        "put_options": { ... }
      }
    """
    token = access_token or _get_market_data_token()
    if not token:
        raise RuntimeError("No valid access token available for market data.")

    url = f"{UPSTOX_BASE}/option/chain"
    params = {
        "instrument_key": NIFTY_INDEX_KEY,
        "expiry_date": expiry.isoformat(),
    }

    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.get(url, params=params, headers=_auth_headers(token))

    if resp.status_code != 200:
        raise RuntimeError(
            f"Option chain fetch failed: {resp.status_code} {resp.text}"
        )

    return resp.json().get("data", [])


def atm_from_chain(chain: list[dict], spot: float, expiry: date) -> dict:
    """Pick the ATM row for `spot` out of an already-fetched option chain."""
    atm = get_atm_strike(spot)
    for row in chain:
        if int(row.get("strike_price", 0)) == atm:
            ce = row.get("call_options", {})
            pe = row.get("put_options", {})
            return {
                "spot": spot,
                "atm_strike": atm,
                "expiry": expiry.isoformat(),
                "ce_key": ce.get("instrument_key", ""),
                "pe_key": pe.get("instrument_key", ""),
                "ce_ltp": ce.get("market_data", {}).get("ltp", 0.0),
                "pe_ltp": pe.get("market_data", {}).get("ltp", 0.0),
            }
    strikes = sorted(int(r.get("strike_price", 0)) for r in chain)
    near = [k for k in strikes if abs(k - atm) <= 300]
    raise RuntimeError(
        f"ATM strike {atm} (spot {spot:.2f}) not found in the option chain for expiry {expiry} "
        f"({len(chain)} strikes; near spot: {near or strikes[:5]})."
    )


async def get_atm_data(access_token: str | None = None) -> dict:
    """One-shot helper that returns everything the execution engine needs at entry.

    Returns:
      {
        "spot":         float,
        "atm_strike":   int,
        "expiry":       "YYYY-MM-DD",   # resolved from Upstox, never calendar-guessed
        "ce_key":       str,   # Upstox instrument key for CE leg
        "pe_key":       str,   # Upstox instrument key for PE leg
        "ce_ltp":       float,
        "pe_ltp":       float,
        "chain":        list,  # the full chain, so the strike can be re-picked on a fresher spot
      }

    Kotak quotes first (with Upstox's public instrument file for the contract list), within
    KOTAK_TIME_LIMIT * 2; then a logged-in Upstox account; last, Upstox's public candles
    (services/nifty_fallback). Raises RuntimeError only if every source fails.
    """
    from services import nifty_fallback
    errors = []
    expiry = None
    try:
        expiry = await get_nearest_expiry(access_token)
    except Exception:  # noqa: BLE001
        pass
    try:
        return await asyncio.wait_for(nifty_fallback.atm_data(expiry, public=False), KOTAK_TIME_LIMIT * 2)
    except Exception as exc:  # noqa: BLE001
        errors.append(f"kotak: {str(exc)[:160] or type(exc).__name__}")
    token = access_token or _get_market_data_token()
    if token and _upstox_usable():
        try:
            return await asyncio.wait_for(_upstox_atm_data(token), UPSTOX_TIME_LIMIT * 2)
        except Exception as exc:  # noqa: BLE001
            _upstox_failed(exc)
            errors.append(f"upstox: {str(exc)[:160] or type(exc).__name__}")
    else:
        errors.append("upstox: no logged-in account token" if not token else "upstox: skipped after a recent failure")
    log.warning("Nifty ATM data: Kotak and Upstox unavailable (%s) — using Upstox public candles.", " | ".join(errors))
    try:
        result = await nifty_fallback.atm_data(expiry)
        result["upstoxError"] = errors[-1]
        return result
    except Exception as exc:  # noqa: BLE001
        errors.append(f"public: {exc}")
    raise RuntimeError("Nifty market data unavailable from every source — " + " | ".join(errors))


async def _upstox_atm_data(access_token: str) -> dict:
    spot = await _upstox_nifty_spot(access_token)
    expiry = await get_nearest_expiry(access_token)

    chain = await get_option_chain(expiry, access_token)
    if not chain:
        # The cached/resolved expiry has no chain (rolled, or stale) - resolve again, once.
        log.warning("No option chain for %s - re-resolving the expiry.", expiry)
        expiry = await get_nearest_expiry(access_token, refresh=True)
        chain = await get_option_chain(expiry, access_token)
    if not chain:
        raise RuntimeError(f"Option chain for expiry {expiry} is empty.")

    result = atm_from_chain(chain, spot, expiry)
    result["chain"] = chain
    log.info(
        "Nifty spot=%.2f ATM=%d expiry=%s | CE=%s ltp=%.2f | PE=%s ltp=%.2f",
        spot, result["atm_strike"], expiry,
        result["ce_key"], result["ce_ltp"], result["pe_key"], result["pe_ltp"],
    )
    return result


async def get_option_ltp(
    instrument_key: str,
    access_token: str | None = None,
) -> float:
    """Current LTP for one instrument: Kotak first, then a logged-in Upstox account, then public
    candles. 0.0 if none."""
    from services import nifty_fallback
    try:
        px = float((await asyncio.wait_for(nifty_fallback.ltps([instrument_key], public=False),
                                           KOTAK_TIME_LIMIT)).get(instrument_key) or 0.0)
        if px > 0:
            return px
    except Exception as exc:  # noqa: BLE001
        log.warning("Kotak LTP failed for %s: %s", instrument_key, exc)
    px = await _upstox_option_ltp(instrument_key, access_token) if _upstox_usable() else 0.0
    if px > 0:
        return px
    try:
        return float((await nifty_fallback.ltps([instrument_key])).get(instrument_key) or 0.0)
    except Exception as exc:  # noqa: BLE001
        log.warning("Fallback LTP failed for %s: %s", instrument_key, exc)
        return 0.0


async def _upstox_option_ltp(instrument_key: str, access_token: str | None = None) -> float:
    token = access_token or _get_market_data_token()
    if not token:
        return 0.0

    url = f"{UPSTOX_BASE}/market-quote/ltp"
    params = {"instrument_key": instrument_key}

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(url, params=params, headers=_auth_headers(token))
        if resp.status_code in (401, 403):
            # Rejected token: skip Upstox for a minute so every following price call (one per
            # order) goes straight to the fallback instead of paying a failed round trip first.
            _upstox_failed(RuntimeError(f"HTTP {resp.status_code} on LTP"))
            return 0.0
        if resp.status_code != 200:
            return 0.0
        data = resp.json().get("data", {})
        for val in data.values():
            return float(val.get("last_price") or val.get("ltp") or 0.0)
    except Exception as exc:  # noqa: BLE001
        log.warning("LTP fetch failed for %s: %s", instrument_key, exc)
    return 0.0


async def get_ltps(instrument_keys: list[str], access_token: str | None = None) -> dict[str, float]:
    """LTPs for several Upstox instrument keys in one call → {instrument_key: ltp}.

    Upstox keys the response by "EXCHANGE:TRADINGSYMBOL", so each row is matched back to the
    requested key through its `instrument_token` field. Missing/failed keys are omitted.
    """
    keys = [k for k in dict.fromkeys(instrument_keys) if k]
    if not keys:
        return {}
    from services import nifty_fallback
    out: dict[str, float] = {}
    err = None
    try:      # 1. Kotak
        out.update(await asyncio.wait_for(nifty_fallback.ltps(keys, public=False), KOTAK_TIME_LIMIT))
    except Exception as exc:  # noqa: BLE001
        log.warning("Kotak LTPs failed: %s", exc)
    missing = [k for k in keys if k not in out]
    if missing and _upstox_usable():      # 2. a logged-in Upstox account
        try:
            out.update(await asyncio.wait_for(_upstox_ltps(missing, access_token), UPSTOX_TIME_LIMIT))
        except Exception as exc:  # noqa: BLE001
            err = exc
            if not isinstance(exc, RuntimeError) or "token" not in str(exc).lower() or "401" in str(exc):
                _upstox_failed(exc)
    elif missing:
        err = RuntimeError("Upstox skipped after a recent failure")
    missing = [k for k in keys if k not in out]
    if missing:      # 3. Upstox public candles
        try:
            out.update(await nifty_fallback.ltps(missing))
        except Exception as exc:  # noqa: BLE001
            log.warning("Fallback LTPs failed: %s", exc)
    if not out and err is not None:
        raise RuntimeError(f"LTPs unavailable from Kotak, Upstox ({err}) and the public fallback")
    return out


async def _upstox_ltps(keys: list[str], access_token: str | None = None) -> dict[str, float]:
    token = access_token or _get_market_data_token()
    if not token:
        raise RuntimeError("No valid Upstox market-data token (connect the admin Upstox account).")
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.get(f"{UPSTOX_BASE}/market-quote/ltp",
                                params={"instrument_key": ",".join(keys)},
                                headers=_auth_headers(token))
    if resp.status_code != 200:
        raise RuntimeError(f"Upstox LTP fetch failed: {resp.status_code} {resp.text[:200]}")
    out: dict[str, float] = {}
    rows = (resp.json() or {}).get("data", {}) or {}
    for name, val in rows.items():
        key = str(val.get("instrument_token") or "")
        ltp = float(val.get("last_price") or val.get("ltp") or 0.0)
        if key in keys and ltp > 0:
            out[key] = ltp
        elif len(keys) == 1 and ltp > 0:
            out[keys[0]] = ltp
    return out
