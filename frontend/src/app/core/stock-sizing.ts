import { formatMoney } from './format';

/**
 * Per-stock sizing of a VWAP Intraday deployment as [symbol, label] pairs for the stocks it trades:
 * "₹12,000" from stockAmounts (20 Dec 2026 on), or "2x" from older stockMultipliers.
 * null when the deployment isn't sized per stock.
 */
export function perStockSizing(d: { stockAmounts?: Record<string, number> | null; stockMultipliers?: Record<string, number> | null }):
    [string, string][] | null {
  if (d.stockAmounts) {
    return Object.entries(d.stockAmounts).filter(([, v]) => Number(v) > 0).map(([s, v]) => [s, formatMoney(Number(v), 'INR')]);
  }
  if (d.stockMultipliers) {
    return Object.entries(d.stockMultipliers).filter(([, v]) => Number(v) > 0).map(([s, v]) => [s, `${v}x`]);
  }
  return null;
}
