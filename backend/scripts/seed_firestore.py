"""Seed the Firestore database with initial documents.

Run once from the backend directory:
  python scripts/seed_firestore.py

Creates:
  strategies/nifty-straddle  — the live strategy configuration
  settings/tradingMode       — defaults to paperTrading=True (safe)

Requires FIREBASE_CREDENTIALS_PATH to be set in .env
"""
import sys
import os

# Add parent directory to path so we can import backend modules
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.firebase_service import init_firebase, get_db
from datetime import datetime
import pytz

IST = pytz.timezone("Asia/Kolkata")


# Real backtest data from Algotest.in (Nifty 12PM Straddle) - 2019 to 2026
MONTHLY_PROFITS = [
    # 2019
    {"year": "2019", "month": "Jan", "profit": 0},
    {"year": "2019", "month": "Feb", "profit": 1956},
    {"year": "2019", "month": "Mar", "profit": 9779},
    {"year": "2019", "month": "Apr", "profit": 9880},
    {"year": "2019", "month": "May", "profit": 14004},
    {"year": "2019", "month": "Jun", "profit": 9288},
    {"year": "2019", "month": "Jul", "profit": -2479},
    {"year": "2019", "month": "Aug", "profit": 4205},
    {"year": "2019", "month": "Sep", "profit": 16828},
    {"year": "2019", "month": "Oct", "profit": 1413},
    {"year": "2019", "month": "Nov", "profit": -2021},
    {"year": "2019", "month": "Dec", "profit": -87},
    # 2020
    {"year": "2020", "month": "Jan", "profit": 10536},
    {"year": "2020", "month": "Feb", "profit": 14592},
    {"year": "2020", "month": "Mar", "profit": 35083},
    {"year": "2020", "month": "Apr", "profit": 15619},
    {"year": "2020", "month": "May", "profit": 10039},
    {"year": "2020", "month": "Jun", "profit": 8245},
    {"year": "2020", "month": "Jul", "profit": 17117},
    {"year": "2020", "month": "Aug", "profit": 13643},
    {"year": "2020", "month": "Sep", "profit": 8482},
    {"year": "2020", "month": "Oct", "profit": 6340},
    {"year": "2020", "month": "Nov", "profit": 4085},
    {"year": "2020", "month": "Dec", "profit": 14173},
    # 2021
    {"year": "2021", "month": "Jan", "profit": 11271},
    {"year": "2021", "month": "Feb", "profit": 9090},
    {"year": "2021", "month": "Mar", "profit": 10903},
    {"year": "2021", "month": "Apr", "profit": 19298},
    {"year": "2021", "month": "May", "profit": 12623},
    {"year": "2021", "month": "Jun", "profit": 5518},
    {"year": "2021", "month": "Jul", "profit": 7647},
    {"year": "2021", "month": "Aug", "profit": 10478},
    {"year": "2021", "month": "Sep", "profit": 12710},
    {"year": "2021", "month": "Oct", "profit": 21875},
    {"year": "2021", "month": "Nov", "profit": -3159},
    {"year": "2021", "month": "Dec", "profit": -8108},
    # 2022
    {"year": "2022", "month": "Jan", "profit": 42},
    {"year": "2022", "month": "Feb", "profit": 9256},
    {"year": "2022", "month": "Mar", "profit": 11573},
    {"year": "2022", "month": "Apr", "profit": -8684},
    {"year": "2022", "month": "May", "profit": 19994},
    {"year": "2022", "month": "Jun", "profit": 10377},
    {"year": "2022", "month": "Jul", "profit": 11316},
    {"year": "2022", "month": "Aug", "profit": 4520},
    {"year": "2022", "month": "Sep", "profit": -6909},
    {"year": "2022", "month": "Oct", "profit": 8401},
    {"year": "2022", "month": "Nov", "profit": 3389},
    {"year": "2022", "month": "Dec", "profit": 4761},
    # 2023
    {"year": "2023", "month": "Jan", "profit": -6376},
    {"year": "2023", "month": "Feb", "profit": -2398},
    {"year": "2023", "month": "Mar", "profit": -692},
    {"year": "2023", "month": "Apr", "profit": 620},
    {"year": "2023", "month": "May", "profit": -4244},
    {"year": "2023", "month": "Jun", "profit": -1774},
    {"year": "2023", "month": "Jul", "profit": 2661},
    {"year": "2023", "month": "Aug", "profit": 6077},
    {"year": "2023", "month": "Sep", "profit": 783},
    {"year": "2023", "month": "Oct", "profit": 3714},
    {"year": "2023", "month": "Nov", "profit": 2694},
    {"year": "2023", "month": "Dec", "profit": 8290},
    # 2024
    {"year": "2024", "month": "Jan", "profit": 8209},
    {"year": "2024", "month": "Feb", "profit": 25535},
    {"year": "2024", "month": "Mar", "profit": 16204},
    {"year": "2024", "month": "Apr", "profit": 7920},
    {"year": "2024", "month": "May", "profit": 5993},
    {"year": "2024", "month": "Jun", "profit": 234},
    {"year": "2024", "month": "Jul", "profit": -1075},
    {"year": "2024", "month": "Aug", "profit": 15843},
    {"year": "2024", "month": "Sep", "profit": -7631},
    {"year": "2024", "month": "Oct", "profit": 19093},
    {"year": "2024", "month": "Nov", "profit": 17280},
    {"year": "2024", "month": "Dec", "profit": 32769},
    # 2025
    {"year": "2025", "month": "Jan", "profit": 5122},
    {"year": "2025", "month": "Feb", "profit": 25116},
    {"year": "2025", "month": "Mar", "profit": 7445},
    {"year": "2025", "month": "Apr", "profit": -3295},
    {"year": "2025", "month": "May", "profit": 16094},
    {"year": "2025", "month": "Jun", "profit": 3799},
    {"year": "2025", "month": "Jul", "profit": 10741},
    {"year": "2025", "month": "Aug", "profit": 4104},
    {"year": "2025", "month": "Sep", "profit": 4598},
    {"year": "2025", "month": "Oct", "profit": 15135},
    {"year": "2025", "month": "Nov", "profit": 7072},
    {"year": "2025", "month": "Dec", "profit": 1686},
    # 2026
    {"year": "2026", "month": "Jan", "profit": 6519},
    {"year": "2026", "month": "Feb", "profit": 17127},
    {"year": "2026", "month": "Mar", "profit": 620},
    {"year": "2026", "month": "Apr", "profit": 18720},
    {"year": "2026", "month": "May", "profit": 1680},
    {"year": "2026", "month": "Jun", "profit": 20185},
    {"year": "2026", "month": "Jul", "profit": 8924},
]

START_CAPITAL = 300000.0

# 1. Compute monthly returns list
monthly_returns = []
for item in MONTHLY_PROFITS:
    pct = round((item["profit"] / START_CAPITAL) * 100, 2)
    monthly_returns.append({
        "month": f"{item['month']} {item['year']}",
        "returnPct": pct
    })

# 2. Compute yearly returns list
yearly_profits = {}
for item in MONTHLY_PROFITS:
    yearly_profits[item["year"]] = yearly_profits.get(item["year"], 0.0) + item["profit"]

yearly_returns = []
for yr in sorted(yearly_profits.keys()):
    pct = round((yearly_profits[yr] / START_CAPITAL) * 100, 2)
    yearly_returns.append({
        "year": yr,
        "returnPct": pct
    })

# 3. Compute equity curve list starting from 2019
equity_curve = [{"date": "2019-01-01", "value": START_CAPITAL}]
current_equity = START_CAPITAL
month_nums = {
    "Jan": "01", "Feb": "02", "Mar": "03", "Apr": "04", "May": "05", "Jun": "06",
    "Jul": "07", "Aug": "08", "Sep": "09", "Oct": "10", "Nov": "11", "Dec": "12"
}
for item in MONTHLY_PROFITS:
    current_equity += item["profit"]
    m_num = month_nums[item["month"]]
    equity_curve.append({
        "date": f"{item['year']}-{m_num}-28",
        "value": round(current_equity, 2)
    })

NIFTY_STRADDLE_DOC = {
    "id": "nifty-straddle",
    "name": "Nifty Straddle",
    "strategyCode": "NIFTY_STRADDLE",
    "description": (
        "Sells ATM Nifty 50 CE + PE at 12:00 PM every trading day using the "
        "current Tuesday weekly expiry. Both legs have a 30% stop-loss placed "
        "as SL-M orders at the time of entry. All positions are squared off at "
        "15:29 PM if not already stopped out."
    ),
    "category": "Options",
    "instrumentType": "Nifty 50 Weekly Options",
    "riskLevel": "High",
    "isVisible": True,
    "minimumAmount": START_CAPITAL,
    "lotSize": 65,
    "stopLossPercent": 30,
    "entryTime": "12:00",
    "exitTime": "15:29",
    "supportedBrokers": ["upstox", "jainam", "kotak"],
    "tags": ["Intraday", "Options Selling", "Straddle", "ATM"],
    "performance": {
        "cagr": 13.63,
        "sharpeRatio": 1.45,
        "maxDrawdown": 8.50,  # -25,496.25 / 300,000
        "winRate": 64.80,
        "totalTrades": 1824,
        "avgTradeReturn": 0.13,  # 394.76 / 300,000 * 100
        "avgTradeDurationMinutes": 209,
        "profitFactor": 1.80,
        "calmarRatio": 1.60,
        "expectancy": 0.28,
        "backtestStartDate": "2019-01-01",
        "backtestEndDate": "2026-07-12",
        "monthlyReturns": monthly_returns,
        "yearlyReturns": yearly_returns,
        "equityCurve": equity_curve,
    },
    "createdAt": datetime.now(IST),
    "updatedAt": datetime.now(IST),
    "createdByUid": "system",
}

TRADING_MODE_DOC = {
    "paperTrading": True,
    "updatedBy": "system",
    "updatedByName": "System Seed",
    "updatedAt": datetime.now(IST),
}


# ── Crude Oil Mini Straddle (MCX CRUDEOILM) ───────────────────────────────────
# No backtest yet — traded live by the strategy owner for ~4 months (Jun–Oct 2026).
CRUDE_OIL_MINI_DOC = {
    "id": "crude-oil-mini-straddle",
    "name": "Crude Oil Mini Straddle",
    "strategyCode": "CRUDEOILM_STRADDLE",
    "description": (
        "Sells the ATM MCX Crude Oil Mini (CRUDEOILM) Call + Put at 15:30 IST every trading day. "
        "The ATM strike is taken from the 15:30 price of the same-month CRUDEOILM futures. Each "
        "leg gets a 20% stop-loss (stop-limit order) placed right after entry, and anything still "
        "open is squared off at 23:24 IST (23:50 IST in winter, when MCX closes at 23:55). "
        "Monthly options; no trade on the options' expiry day. "
        "On the days after options expiry until the futures expiry, the ATM is taken from the "
        "current- or next-month futures, whichever gives the more balanced call/put premiums."
    ),
    "category": "Options",
    "instrumentType": "MCX Crude Oil Mini Monthly Options",
    "riskLevel": "High",
    "isVisible": True,
    "minimumAmount": 60000.0,   # ≈ margin for 1 lot short straddle (Oct 2026)
    "lotSize": 10,              # 1 lot = 10 barrels
    "lotUnitLabel": "barrels",
    "stopLossPercent": 20,
    "entryTime": "15:30",
    "exitTime": "23:24 / 23:50",
    "exchange": "MCX",
    "supportedBrokers": ["kotak", "upstox", "jainam"],
    "currency": "INR",
    "underlyingSymbol": "CRUDEOILM",
    "noBacktest": True,
    "equityNote": "No backtest report yet — this strategy has been traded live for about 4 months.",
    "tags": ["Commodity", "MCX", "Crude Oil", "Options Selling", "Straddle", "ATM"],
    "performance": {
        "cagr": 0, "sharpeRatio": 0, "maxDrawdown": 0, "winRate": 0, "totalTrades": 0,
        "avgTradeReturn": 0, "avgTradeDurationMinutes": 474, "profitFactor": 0, "calmarRatio": 0,
        "expectancy": 0, "backtestStartDate": "", "backtestEndDate": "",
        "monthlyReturns": [], "yearlyReturns": [], "equityCurve": [],
    },
    "createdAt": datetime.now(IST),
    "updatedAt": datetime.now(IST),
    "createdByUid": "system",
}


VWAP_INTRADAY_DOC = {
    "id": "vwap-intraday-stocks",
    "name": "VWAP Intraday Stocks",
    "strategyCode": "VWAP_INTRADAY",
    "description": (
        "Intraday VWAP trend strategy on 5 NSE stocks (DATAPATTNS, GODFRYPHLP, GMDCLTD, BSE, IRCON) "
        "using 15-minute candles and MIS (5x). Goes LONG when 2 consecutive 15-minute candles close "
        "above VWAP, SHORT when 2 close below — checked at the 59th second of each candle from "
        "09:44:59 to 14:44:59, max 1 trade per stock per day. Stop-loss: exit when 2 completed "
        "15-minute candles after entry close back across VWAP (at the 59th second); anything still "
        "open is squared off at 14:59:59. You choose the cash for each stock (at least the previous "
        "day's close ÷ 5, i.e. one share); quantity = cash × 5 ÷ the first trading day's 09:15 open, "
        "fixed for the month."
    ),
    "category": "Equity",
    "instrumentType": "NSE Equity Intraday (MIS 5x)",
    "riskLevel": "Medium",
    "isVisible": True,
    "minimumAmount": 25000.0,          # ₹5,000 × 5 stocks at 1x
    "lotSize": 1,
    "lotUnitLabel": "shares",
    "stopLossPercent": 0,
    "stopLossLabel": "VWAP (2 closes)",
    "entryTime": "09:45",
    "exitTime": "14:59:59",
    "exchange": "NSE",
    "supportedBrokers": ["upstox", "kotak", "jainam"],
    "currency": "INR",
    "perStockMultiplier": True,
    "capitalPerStock": 5000,
    "leverage": 5,
    "stocks": [
        {"symbol": "DATAPATTNS", "name": "Data Patterns (India) Ltd."},
        {"symbol": "GODFRYPHLP", "name": "Godfrey Phillips India Ltd."},
        {"symbol": "GMDCLTD", "name": "Gujarat Mineral Development Corporation Ltd."},
        {"symbol": "BSE", "name": "BSE Ltd."},
        {"symbol": "IRCON", "name": "IRCON International Ltd."},
    ],
    "noBacktest": True,
    "equityNote": "No backtest report yet for this strategy.",
    "tags": ["Equity", "Intraday", "VWAP", "MIS", "Trend Following", "Long/Short"],
    "performance": {
        "cagr": 0, "sharpeRatio": 0, "maxDrawdown": 0, "winRate": 0, "totalTrades": 0,
        "avgTradeReturn": 0, "avgTradeDurationMinutes": 0, "profitFactor": 0, "calmarRatio": 0,
        "expectancy": 0, "backtestStartDate": "", "backtestEndDate": "",
        "monthlyReturns": [], "yearlyReturns": [], "equityCurve": [],
    },
    "createdAt": datetime.now(IST),
    "updatedAt": datetime.now(IST),
    "createdByUid": "system",
}


CRUDE_EMA_DOC = {
    "id": "crude-ema-12-26",
    "name": "Crude 12.26",
    "strategyCode": "CRUDEOILM_EMA_CROSS",
    "description": (
        "Trend-following on MCX Crude Oil Mini (CRUDEOILM) current-month futures with 15-minute "
        "candles. BUYS when the 12 EMA crosses above the 26 EMA on a candle close and SELLS when it "
        "crosses below; new entries only on candle closes from 15:30 to 22:30 IST. Every trade has a "
        "fixed 40-point stop-loss, placed at the broker as soon as the entry fills. An opposite "
        "crossover closes the trade and, until 22:30, opens the opposite side. Anything still open is "
        "closed on the 23:30 candle close (23:24 IST in US summer time, when MCX closes at 23:30). "
        "On the futures expiry day the expiring contract is traded; from the next day, the next month's. "
        "Minimum 1 lot (10 barrels); the strategy's rules are written for 2 lots (2x)."
    ),
    "category": "Futures",
    "instrumentType": "MCX Crude Oil Mini Futures (current month)",
    "riskLevel": "High",
    "isVisible": True,
    # ≈ NRML margin for 1 lot: ~₹25,350 for CRUDEOILM Dec-26 (30% + 1.25% ELM, Dec 2026).
    "minimumAmount": 25500.0,
    "lotSize": 10,                 # 1 lot = 10 barrels; 1x = 1 lot (minimum)
    "lotsPerMultiple": 1,
    "lotUnitLabel": "barrels",
    "stopLossPercent": 0,
    "stopLossLabel": "40 points (stop-limit at broker)",
    "entryTime": "15:30",
    "exitTime": "23:30 / 23:24",
    "exchange": "MCX",
    "supportedBrokers": ["kotak", "upstox", "jainam"],
    "currency": "INR",
    "underlyingSymbol": "CRUDEOILM",
    "noBacktest": True,
    "equityNote": (
        "Backtest 20 Nov – 11 Dec 2026 on 2 lots: 12 trades (6 wins, 6 losses), +512 points, gross "
        "+₹10,240; net +₹9,160 after slippage (₹40) and charges (₹50) per trade."
    ),
    "tags": ["Commodity", "MCX", "Crude Oil", "Futures", "EMA Crossover", "Trend Following", "Long/Short"],
    "performance": {
        "cagr": 0, "sharpeRatio": 0, "maxDrawdown": 0, "winRate": 50, "totalTrades": 12,
        "avgTradeReturn": 0, "avgTradeDurationMinutes": 0, "profitFactor": 0, "calmarRatio": 0,
        "expectancy": 0, "backtestStartDate": "2026-11-20", "backtestEndDate": "2026-12-11",
        "monthlyReturns": [], "yearlyReturns": [], "equityCurve": [],
    },
    "createdAt": datetime.now(IST),
    "updatedAt": datetime.now(IST),
    "createdByUid": "system",
}


def seed():
    print("Initialising Firebase…")
    init_firebase()
    db = get_db()

    # ── strategies/nifty-straddle ─────────────────────────────────────────
    strategies_ref = db.collection("strategies").document("nifty-straddle")
    strategies_ref.set(NIFTY_STRADDLE_DOC)
    print("[OK] Created/updated strategies/nifty-straddle with real stats")

    # ── strategies/crude-oil-mini-straddle ─────────────────────────────────
    crude_ref = db.collection("strategies").document("crude-oil-mini-straddle")
    crude_ref.set(CRUDE_OIL_MINI_DOC)
    print("[OK] Created/updated strategies/crude-oil-mini-straddle (MCX CRUDEOILM)")

    # ── strategies/vwap-intraday-stocks ────────────────────────────────────
    db.collection("strategies").document("vwap-intraday-stocks").set(VWAP_INTRADAY_DOC)
    print("[OK] Created/updated strategies/vwap-intraday-stocks (NSE equity, MIS)")

    # ── strategies/crude-ema-12-26 ─────────────────────────────────────────
    db.collection("strategies").document("crude-ema-12-26").set(CRUDE_EMA_DOC)
    print("[OK] Created/updated strategies/crude-ema-12-26 (MCX CRUDEOILM futures)")

    # ── settings/tradingMode ──────────────────────────────────────────────
    settings_ref = db.collection("settings").document("tradingMode")
    if settings_ref.get().exists:
        print("[OK] settings/tradingMode already exists — skipping.")
    else:
        settings_ref.set(TRADING_MODE_DOC)
        print("[OK] Created settings/tradingMode (paperTrading=True)")

    print("\nSeeding complete.")



if __name__ == "__main__":
    seed()
