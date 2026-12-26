export interface MonthlyReturn {
  month: string;       // e.g. 'Jan 2024'
  returnPct: number;   // e.g. 4.2
}

export interface YearlyReturn {
  year: string;        // e.g. '2024'
  returnPct: number;
}

export interface EquityPoint {
  date: string;        // ISO date string
  value: number;       // cumulative portfolio value
}

export interface StrategyPerformance {
  cagr: number;
  sharpeRatio: number;
  maxDrawdown: number;
  winRate: number;
  totalTrades: number;
  avgTradeReturn: number;
  avgTradeDurationMinutes: number;
  profitFactor: number;
  calmarRatio: number;
  expectancy: number;
  backtestStartDate: string;
  backtestEndDate: string;
  monthlyReturns: MonthlyReturn[];
  yearlyReturns: YearlyReturn[];
  equityCurve: EquityPoint[];
}

export type StrategyCategory = 'Options' | 'Futures' | 'Equity' | 'Index' | 'Crypto';
export type RiskLevel = 'Low' | 'Medium' | 'High';

export interface Strategy {
  id: string;
  name: string;
  description: string;
  category: StrategyCategory;
  instrumentType: string;
  riskLevel: RiskLevel;
  isVisible: boolean;
  minimumAmount: number;
  lotSize: number;          // Units per lot (e.g. 1 for Delta, 65 for Nifty)
  strategyCode: string;     // Matches backend REGISTRY key (e.g. 'NIFTY_STRADDLE')
  stopLossPercent: number;  // e.g. 30 or 100
  entryTime: string;        // 'HH:MM'
  exitTime: string;         // 'HH:MM'
  tags: string[];
  performance: StrategyPerformance;
  createdAt: any;
  updatedAt: any;
  createdByUid: string;
  /** Broker required for this strategy ('upstox' | 'jainam' | 'delta'). Default: 'upstox' */
  broker?: string;
  /** Brokers this strategy can be deployed on (e.g. ['kotak','upstox','jainam']). Absent = any. */
  supportedBrokers?: string[];
  /** Exchange of the traded instruments ('NSE' | 'MCX'). */
  exchange?: string;
  /** True when there is no backtest report — the UI hides backtest metrics/charts. */
  noBacktest?: boolean;
  /** Unit name for lotSize in the deploy dialog (e.g. 'barrels'). Default 'units'. */
  lotUnitLabel?: string;
  /** Settlement currency for PnL display. Default: 'INR' */
  currency?: 'INR' | 'USD';
  /** If true, PnL is stored in USD with a parallel INR equivalent field. */
  dualCurrencyPnl?: boolean;
  /** If true, displays an asterisk (*) next to minimum investment indicating it varies with lot count. */
  hasLotAsterisk?: boolean;
  /** Optional note displayed below the equity curve chart (e.g. "* Equity curve is based on 100 lots"). */
  equityNote?: string;
  /**
   * Underlying units represented by a single unit of a trade's `quantity`.
   * Lets the UI show size in the underlying (e.g. 0.001 BTC per contract → 100 qty = 0.1 BTC).
   */
  contractNotional?: number;
  /** Symbol of the underlying used with contractNotional (e.g. 'BTC'). */
  underlyingSymbol?: string;
  /**
   * Multi-stock strategies (e.g. VWAP Intraday): the user sets a multiple PER STOCK at deploy
   * time instead of one lot multiplier. 0 = don't trade that stock.
   */
  perStockMultiplier?: boolean;
  /** The stock universe for a per-stock strategy. */
  stocks?: StrategyStock[];
  /** Cash per stock at 1x (₹5,000 for VWAP Intraday). */
  capitalPerStock?: number;
  /** Intraday leverage (5 = MIS 5x) — buying power per stock = capitalPerStock × leverage. */
  leverage?: number;
  /** Human-readable stop-loss rule when it isn't a flat % (shown instead of stopLossPercent). */
  stopLossLabel?: string;
  /**
   * Exchange lots traded per 1x of the multiplier (Crude 12.26: 1x = 2 lots). `lotSize` is then
   * the units per 1x (20 barrels). Default 1.
   */
  lotsPerMultiple?: number;
}

export interface StrategyStock {
  symbol: string;
  name?: string;
}

/** The least cash a stock can be deployed with, from GET /execution/vwap/min-amounts. */
export interface StockMinAmount {
  prevDay: string;    // 'YYYY-MM-DD' — last completed trading day
  prevClose: number;  // that day's close
  minAmount: number;  // ceil(prevClose / leverage): one share at 5x MIS
}

/** This month's sizing basis for a per-stock strategy, from GET /execution/vwap/month-basis. */
export interface StockMonthBasis {
  firstDay: string;   // 'YYYY-MM-DD' — first trading day of the month
  open: number;       // that day's 09:15 candle open
  qty1x: number;      // quantity at 1x
}

/** Status of a deployed strategy for a user throughout the trading day. */
export type UserStrategyStatus =
  'enabled' | 'ready' | 'trade_active' | 'trade_closed' | 'paused' | 'stopped' | 'disabled_today';

/** Actions the backend accepts on a deployment (POST /deployments/{id}/actions/{action}). */
export type DeploymentAction =
  'turn_on' | 'turn_off' | 'cancel_turn_off' | 'skip_today' | 'undo_skip' | 'no_new_entries' |
  'allow_entries' | 'exit_now' | 'remove' | 'update_settings' | 'lock' | 'unlock';

/** A deployment's live state from the backend, with the actions allowed right now. */
export interface DeploymentState {
  id: string;
  status: UserStrategyStatus;
  locked: boolean;
  lockedReason?: string | null;
  noNewEntriesToday: boolean;
  offAfterToday: boolean;
  openPositions: number;
  /** Includes 'edit_settings', which maps to the 'update_settings' action. */
  actions: string[];
}

export interface UserStrategy {
  id: string;
  userId: string;
  strategyId: string;
  strategyCode: string;
  strategyName: string;
  brokerAccountId: string;
  brokerName: 'upstox' | 'jainam' | 'delta' | 'kotak';
  deployedAmount: number;
  multiplier: number;           // 1 = 1 lot, 2 = 2 lots, etc.
  status: UserStrategyStatus;   // live state machine status
  statusUpdatedAt: any;
  deployedAt: any;
  pausedByAdmin: boolean;
  /** Shown to the user while an admin has locked this deployment. */
  lockedReason?: string | null;
  /** 'YYYY-MM-DD': no new entries on that day (open positions are still managed). */
  noNewEntriesDate?: string | null;
  /** Turned off with positions open: becomes 'paused' at the next 08:00 reset. */
  offAfterToday?: boolean;
  lastTradedAt?: any | null;
  pausedAt?: any | null;
  stoppedAt?: any | null;
  /** Settlement/display currency for this deployment. Falls back to 'INR' when absent. */
  currency?: string;
  /** Per-stock multiples for per-stock strategies, e.g. { BSE: 2, GMDCLTD: 0 } (deployments before 20 Dec 2026). */
  stockMultipliers?: Record<string, number>;
  /** Per-stock cash (₹ MIS margin), e.g. { BSE: 12000, GMDCLTD: 0 }; 0 = not traded. Wins over stockMultipliers. */
  stockAmounts?: Record<string, number>;
}

/** A single open/closed leg: an option leg, or an equity position (VWAP Intraday). */
export interface Position {
  id: string;
  date: string;             // 'YYYY-MM-DD'
  userId: string;
  strategyId: string;
  strategyCode: string;
  userStrategyId: string;
  brokerAccountId: string;
  broker: string;
  instrumentKey: string;
  symbol: string;
  optionType: 'CE' | 'PE' | null;
  strike: number | null;
  expiry: string | null;
  /** Equity positions: 'BUY' = long, 'SELL' = short. Option legs (absent) are short. */
  side?: 'BUY' | 'SELL';
  /** Equity positions: the per-stock multiple the quantity was sized with (older positions). */
  stockMultiple?: number;
  /** Equity positions: the per-stock cash (₹) the quantity was sized with. */
  stockAmount?: number;
  quantity: number;
  lots: number;
  entryPrice: number;
  slPrice: number;
  entryOrderId: string;
  slOrderId: string;
  status: 'open' | 'closing' | 'sl_hit' | 'squared_off' | 'error' | 'entry_pending' | 'entry_failed';
  exitReason: string | null;
  exitOrderId: string | null;
  exitPrice: number | null;
  exitAt: any | null;
  /** Booked P&L — only set once the position closes. Use `unrealizedPnl` while open. */
  pnl: number | null;
  entryAt: any;
  isPaper: boolean;
  /** Last traded price, streamed from the broker websocket while the position is open. */
  ltp?: number | null;
  ltpInr?: number | null;
  /** Highest and lowest price seen while the position was open. */
  highLtp?: number | null;
  lowLtp?: number | null;
  highLtpInr?: number | null;
  lowLtpInr?: number | null;
  /** Mark-to-market P&L on an open position, refreshed every few seconds. */
  unrealizedPnl?: number | null;
  unrealizedPnlInr?: number | null;
  /** When `unrealizedPnl` was last marked. */
  pnlUpdatedAt?: any | null;
  /** 'NSE' | 'MCX'. */
  exchange?: string;
  /** Underlying units per unit of `quantity` used for P&L (e.g. 10 barrels per MCX lot). */
  pnlMultiplier?: number;
  /** Native settlement currency for prices/PnL on this position. Falls back to 'INR' when absent. */
  currency?: string;
  /** INR equivalents (populated for non-INR-settled instruments, e.g. crypto). Preferred for display. */
  entryPriceInr?: number | null;
  slPriceInr?: number | null;
  exitPriceInr?: number | null;
  pnlInr?: number | null;
  usdToInrRate?: number | null;
}
