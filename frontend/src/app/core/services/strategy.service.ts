import { Injectable, inject } from '@angular/core';
import {
  Firestore,
  collection,
  collectionData,
  doc,
  docData,
  addDoc,
  setDoc,
  updateDoc,
  deleteDoc,
  query,
  where,
  orderBy,
  serverTimestamp
} from '@angular/fire/firestore';
import { Observable } from 'rxjs';
import { map } from 'rxjs/operators';
import { Strategy, UserStrategy, Position, StockMonthBasis, StockMinAmount, DeploymentState, DeploymentAction } from '../../models/strategy.model';
import { BrokerName } from '../../models/broker-account.model';
import { BACKEND_BASE_URL } from '../config';
import { Auth } from '@angular/fire/auth';


@Injectable({ providedIn: 'root' })
export class StrategyService {
  private firestore = inject(Firestore);
  private auth = inject(Auth);

  // ── Public (user-facing) ──────────────────────────────────────────────────

  /** Underlying units per contract for crypto instruments (used to show size, e.g. 0.001 BTC per contract). */
  private static readonly CRYPTO_CONTRACT_NOTIONAL: Record<string, number> = {
    BTC: 0.001,
    ETH: 0.01,
  };

  /**
   * Normalize a strategy for display.
   * 1) Instruments that settle in a foreign currency (e.g. crypto in USD) are stored with
   *    per-value INR equivalents by the backend, and the product displays everything in INR —
   *    so we surface INR as the display currency (raw settlement value stays in the trade docs).
   * 2) Backfill the underlying contract notional for crypto strategies so quantities can be
   *    shown in the underlying (e.g. 0.1 BTC), driven by the strategy's own tags/instrument.
   */
  private toDisplayCurrency(s: Strategy): Strategy {
    if (!s) return s;
    let out = s;

    if (out.currency && out.currency.toUpperCase() !== 'INR') {
      out = { ...out, currency: 'INR', dualCurrencyPnl: false };
    }

    if (out.category === 'Crypto' && (!out.contractNotional || !out.underlyingSymbol)) {
      const sym = this.detectUnderlying(out);
      if (sym) {
        out = {
          ...out,
          underlyingSymbol: out.underlyingSymbol || sym,
          contractNotional: out.contractNotional || StrategyService.CRYPTO_CONTRACT_NOTIONAL[sym],
        };
      }
    }
    return out;
  }

  /** Best-effort underlying symbol from a strategy's tags or instrument type (BTC, ETH, …). */
  private detectUnderlying(s: Strategy): string | null {
    const known = Object.keys(StrategyService.CRYPTO_CONTRACT_NOTIONAL);
    const haystack = [...(s.tags || []), s.instrumentType || ''].map(t => (t || '').toUpperCase());
    return known.find(sym => haystack.some(h => h.includes(sym))) || null;
  }

  /** Returns only visible strategies for regular users */
  getVisibleStrategies(): Observable<Strategy[]> {
    const ref = collection(this.firestore, 'strategies');
    return (collectionData(ref, { idField: 'id' }) as Observable<Strategy[]>).pipe(
      map(strategies => [...strategies]
        .filter(s => s.isVisible)
        .sort((a, b) => this.createdMillis(b) - this.createdMillis(a))
        .map(s => this.toDisplayCurrency(s))
      )
    );
  }

  /** Returns a single strategy by ID */
  getStrategy(id: string): Observable<Strategy> {
    const ref = doc(this.firestore, `strategies/${id}`);
    return (docData(ref, { idField: 'id' }) as Observable<Strategy>).pipe(
      map(s => this.toDisplayCurrency(s))
    );
  }

  /** Returns all userStrategy deployments for a given user */
  getUserStrategies(userId: string): Observable<UserStrategy[]> {
    const ref = collection(this.firestore, 'userStrategies');
    const q = query(ref, where('userId', '==', userId));
    return (collectionData(q, { idField: 'id' }) as Observable<UserStrategy[]>).pipe(
      map(userStrats => [...userStrats]
        .sort((a, b) => this.deployedMillis(b) - this.deployedMillis(a))
      )
    );
  }

  /** Deploy a strategy for a user */
  async deployStrategy(
    userId: string,
    strategyId: string,
    strategyCode: string,
    strategyName: string,
    brokerAccountId: string,
    brokerName: BrokerName,
    deployedAmount: number,
    multiplier: number,
    stockAmounts?: Record<string, number>,
  ): Promise<void> {
    const userStrategyRef = collection(this.firestore, 'userStrategies');
    await addDoc(userStrategyRef, {
      userId,
      strategyId,
      strategyCode,
      strategyName,
      brokerAccountId,
      brokerName,
      deployedAmount,
      multiplier,
      ...(stockAmounts ? { stockAmounts } : {}),
      status: 'enabled',
      statusUpdatedAt: serverTimestamp(),
      deployedAt: serverTimestamp(),
      pausedByAdmin: false,
    });

    // Update user's deployedStrategyIds array via arrayUnion
    const { arrayUnion } = await import('@angular/fire/firestore');
    const userRef = doc(this.firestore, `users/${userId}`);
    await updateDoc(userRef, {
      deployedStrategyIds: arrayUnion(strategyId)
    });
  }

  /** Get real-time paper trading mode from settings/tradingMode */
  getTradingMode(): Observable<{ paperTrading: boolean; updatedByName?: string }> {
    const ref = doc(this.firestore, 'settings/tradingMode');
    return docData(ref) as Observable<{ paperTrading: boolean; updatedByName?: string }>;
  }

  /**
   * This month's sizing basis for VWAP Intraday: each stock's first-trading-day 09:15 open and
   * its 1x quantity. Empty object when the backend can't tell yet (e.g. before 09:15 on the 1st).
   */
  async getVwapMonthBasis(): Promise<Record<string, StockMonthBasis>> {
    try {
      const token = await this.auth.currentUser?.getIdToken();
      const res = await fetch(`${BACKEND_BASE_URL}/execution/vwap/month-basis`, {
        headers: { 'Authorization': `Bearer ${token}` }
      });
      if (!res.ok) return {};
      return await res.json();
    } catch {
      return {};
    }
  }

  /**
   * VWAP Intraday: the least cash each stock can be deployed with — previous close ÷ 5 (one share
   * at 5x MIS). Empty object (no minimum enforced) when the backend can't tell.
   */
  async getVwapMinAmounts(): Promise<Record<string, StockMinAmount>> {
    try {
      const token = await this.auth.currentUser?.getIdToken();
      const res = await fetch(`${BACKEND_BASE_URL}/execution/vwap/min-amounts`, {
        headers: { 'Authorization': `Bearer ${token}` }
      });
      if (!res.ok) return {};
      return await res.json();
    } catch {
      return {};
    }
  }

  /** Get all positions for a user on a specific date (defaults to today) */
  getUserPositions(userId: string, dateStr?: string): Observable<Position[]> {
    const today = dateStr || new Date().toISOString().split('T')[0];
    const ref = collection(this.firestore, 'positions');
    const q = query(ref, where('userId', '==', userId), where('date', '==', today));
    return (collectionData(q, { idField: 'id' }) as Observable<Position[]>).pipe(
      map(positions => positions
        // a VWAP entry that was reserved but never filled is not a position
        .filter(p => p.status !== 'entry_failed' && p.status !== 'entry_pending')
        .sort((a, b) => this.entryMillis(a) - this.entryMillis(b))
      )
    );
  }

  private deployedMillis(us: UserStrategy): number {
    const ts: any = us.deployedAt;
    if (!ts) return 0;
    if (typeof ts.toMillis === 'function') return ts.toMillis();
    if (typeof ts.seconds === 'number') return ts.seconds * 1000;
    const parsed = Date.parse(ts);
    return isNaN(parsed) ? 0 : parsed;
  }

  private entryMillis(p: Position): number {
    const ts: any = p.entryAt;
    if (!ts) return 0;
    if (typeof ts.toMillis === 'function') return ts.toMillis();
    if (typeof ts.seconds === 'number') return ts.seconds * 1000;
    const parsed = Date.parse(ts);
    return isNaN(parsed) ? 0 : parsed;
  }


  // ── Deployment actions (all go through the backend) ──────────────────────
  // Status, admin lock, today's flags and sizing can only change via
  // POST /deployments/{id}/actions/{action}: the backend checks open positions,
  // serialises with square-offs and logs who did what. Firestore rules block
  // direct writes to these fields.

  private async backend<T = any>(path: string, method = 'GET', body?: unknown): Promise<T> {
    const token = await this.auth.currentUser?.getIdToken();
    // Give up after 30 s so a stalled server shows an error instead of an endless "Loading…".
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), 30000);
    let response: Response;
    try {
      response = await fetch(`${BACKEND_BASE_URL}${path}`, {
        method,
        headers: { 'Content-Type': 'application/json', 'Authorization': `Bearer ${token}` },
        body: body === undefined ? undefined : JSON.stringify(body),
        signal: ctrl.signal,
      });
    } catch (err: any) {
      throw new Error(err?.name === 'AbortError'
        ? (method === 'GET'
            ? 'The server took too long to respond. Please try again.'
            : 'The server is taking long to answer. The action may still complete: refresh in a minute to check before trying again.')
        : 'Could not reach the server. Check your connection and try again.');
    } finally {
      clearTimeout(timer);
    }
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(data?.detail || `Request failed (${response.status}).`);
    }
    return data as T;
  }

  /** Current state of a deployment and the actions allowed right now. */
  getDeploymentState(userStrategyId: string): Promise<DeploymentState> {
    return this.backend<DeploymentState>(`/deployments/${userStrategyId}`);
  }

  /** Run one deployment action; resolves to the new state. */
  async deploymentAction(userStrategyId: string, action: DeploymentAction,
                         body?: Record<string, unknown>): Promise<DeploymentState> {
    const res = await this.backend<{ deployment: DeploymentState }>(
      `/deployments/${userStrategyId}/actions/${action}`, 'POST', body ?? {});
    return res.deployment;
  }

  /** Exit every open position of this deployment now (also blocks new entries today). */
  squareOffUserStrategy(userStrategyId: string): Promise<DeploymentState> {
    return this.deploymentAction(userStrategyId, 'exit_now');
  }


  // ── Admin ─────────────────────────────────────────────────────────────────

  /** Returns ALL strategies (including hidden) — admin only */
  getAllStrategies(): Observable<Strategy[]> {
    const ref = collection(this.firestore, 'strategies');
    return (collectionData(ref, { idField: 'id' }) as Observable<Strategy[]>).pipe(
      map(strategies => [...strategies]
        .sort((a, b) => this.createdMillis(b) - this.createdMillis(a))
        .map(s => this.toDisplayCurrency(s))
      )
    );
  }

  /** Best-effort ms-since-epoch from a Firestore Timestamp, ISO string, or nothing. */
  private createdMillis(s: Strategy): number {
    const ts: any = s.createdAt;
    if (!ts) return 0;
    if (typeof ts.toMillis === 'function') return ts.toMillis();
    if (typeof ts.seconds === 'number') return ts.seconds * 1000;
    const parsed = Date.parse(ts);
    return isNaN(parsed) ? 0 : parsed;
  }

  /** Create a new strategy */
  async createStrategy(strategy: Omit<Strategy, 'id' | 'createdAt' | 'updatedAt'>): Promise<void> {
    const ref = collection(this.firestore, 'strategies');
    await addDoc(ref, {
      ...strategy,
      createdAt: serverTimestamp(),
      updatedAt: serverTimestamp()
    });
  }

  /** Update an existing strategy */
  async updateStrategy(id: string, data: Partial<Strategy>): Promise<void> {
    const ref = doc(this.firestore, `strategies/${id}`);
    await updateDoc(ref, { ...data, updatedAt: serverTimestamp() });
  }

  /** Toggle visibility */
  async toggleVisibility(id: string, isVisible: boolean): Promise<void> {
    const ref = doc(this.firestore, `strategies/${id}`);
    await updateDoc(ref, { isVisible, updatedAt: serverTimestamp() });
  }

  /** Delete a strategy */
  async deleteStrategy(id: string): Promise<void> {
    const ref = doc(this.firestore, `strategies/${id}`);
    await deleteDoc(ref);
  }

  /** Get P&L report for a user, strategy, and date range */
  async getPnlReport(
    userId?: string,
    strategyId?: string,
    startDate?: string,
    endDate?: string
  ): Promise<any> {
    const params = new URLSearchParams();
    if (userId) params.append('userId', userId);
    if (strategyId) params.append('strategyId', strategyId);
    if (startDate) params.append('startDate', startDate);
    if (endDate) params.append('endDate', endDate);

    // Shared helper: 30 s timeout and a readable error (a non-JSON error body used to throw a
    // parse error, and network failures were hidden by the page).
    return this.backend(`/execution/pnl?${params.toString()}`);
  }
}
