import { CurrencyCode } from './format';

export interface PnlPoint {
  /** Price per unit. */
  price: number;
  /** price × quantity (× contract units). */
  value: number;
  pnl: number;
}

export interface PnlRange {
  highest: PnlPoint;
  lowest: PnlPoint;
  currency: CurrencyCode | undefined;
}

/**
 * Highest and lowest P&L a position reached while it was open, with the price at each.
 * The entry and exit prices are part of the range, so the final P&L always falls inside it.
 * Null for positions that have no tracked prices (opened before tracking existed).
 */
export function pnlRange(pos: any): PnlRange | null {
  if (pos?.highLtp == null || pos?.lowLtp == null) return null;
  const inr = pos.highLtpInr != null && pos.entryPriceInr != null;
  const pick = (base: string): number | null | undefined => (inr ? pos[`${base}Inr`] : pos[base]);

  const entry = Number(pick('entryPrice'));
  const prices = [pick('highLtp'), pick('lowLtp'), entry, pick('exitPrice')]
    .map(Number)
    .filter((p) => p > 0);
  const units = Number(pos.quantity) * Number(pos.pnlMultiplier || 1);
  // Option legs are short; only side="BUY" (equity longs) gains when the price rises.
  const long = String(pos.side ?? '').toUpperCase() === 'BUY';

  const point = (price: number): PnlPoint => ({
    price,
    value: price * units,
    pnl: (long ? price - entry : entry - price) * units,
  });
  const high = point(Math.max(...prices));
  const low = point(Math.min(...prices));

  return {
    highest: long ? high : low,
    lowest: long ? low : high,
    currency: inr ? 'INR' : (pos.currency as CurrencyCode | undefined),
  };
}
