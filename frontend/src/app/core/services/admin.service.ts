import { Injectable, Injector, inject, runInInjectionContext } from '@angular/core';
import {
  Firestore,
  collection,
  collectionData,
  doc,
  docData,
  updateDoc,
  serverTimestamp,
  query,
  where,
  orderBy
} from '@angular/fire/firestore';
import { Observable } from 'rxjs';
import { map } from 'rxjs/operators';
import { Auth } from '@angular/fire/auth';
import { TradzoUser } from '../../models/user.model';
import { AdminOverview, AdminUserDetail, MarketDataAdmin, MarketDataSource } from '../../models/admin.model';

@Injectable({ providedIn: 'root' })
export class AdminService {
  private firestore = inject(Firestore);
  private injector = inject(Injector);
  private auth = inject(Auth);

  // ── Users ────────────────────────────────────────────────────────────────

  /**
   * Every user in the app. We deliberately do NOT use a Firestore `orderBy`
   * here: Firestore omits any document missing the ordered field, which would
   * silently hide users whose doc has no `createdAt`. Instead we fetch all docs
   * and sort newest-first in-app (tolerating missing/mixed timestamp types).
   *
   * runInInjectionContext: called from a component's ngOnInit, so we must keep
   * AngularFire in the injection context/zone or emissions miss change detection.
   */
  getAllUsers(): Observable<TradzoUser[]> {
    return runInInjectionContext(this.injector, () => {
      const ref = collection(this.firestore, 'users');
      return (collectionData(ref, { idField: 'uid' }) as Observable<TradzoUser[]>).pipe(
        map(users => (users || []).map(u => ({
          ...u,
          deployedStrategyIds: u.deployedStrategyIds || []
        })).sort((a, b) => this.createdMillis(b) - this.createdMillis(a)))
      );
    });
  }

  /** Best-effort ms-since-epoch from a Firestore Timestamp, ISO string, or nothing. */
  private createdMillis(u: TradzoUser): number {
    const ts: any = (u as any).createdAt;
    if (!ts) return 0;
    if (typeof ts.toMillis === 'function') return ts.toMillis();
    if (typeof ts.seconds === 'number') return ts.seconds * 1000;
    const parsed = Date.parse(ts);
    return isNaN(parsed) ? 0 : parsed;
  }

  getUser(uid: string): Observable<TradzoUser> {
    return runInInjectionContext(this.injector, () => {
      const ref = doc(this.firestore, `users/${uid}`);
      return docData(ref, { idField: 'uid' }) as Observable<TradzoUser>;
    });
  }

  async setAdminRole(uid: string, isAdmin: boolean): Promise<void> {
    const ref = doc(this.firestore, `users/${uid}`);
    await updateDoc(ref, { isAdmin, updatedAt: serverTimestamp() });
  }

  // ── Control Center (backend) ─────────────────────────────────────────────
  // Deployment pause/resume moved to StrategyService.deploymentAction ('lock' / 'unlock'),
  // which the backend checks and logs; the browser no longer writes deployment status.

  private async backend<T = any>(path: string, method = 'GET', body?: unknown): Promise<T> {
    const { BACKEND_BASE_URL } = await import('../config');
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
      const d = data?.detail;
      throw new Error(typeof d === 'string' ? d : (d ? JSON.stringify(d) : `Request failed (${response.status}).`));
    }
    return data as T;
  }

  /** Authenticated call to any admin backend endpoint (used by feature services, e.g. the IP pool). */
  request<T = any>(path: string, method = 'GET', body?: unknown): Promise<T> { return this.backend<T>(path, method, body); }

  getOverview(): Promise<AdminOverview> { return this.backend('/admin/overview'); }
  getUserDetail(uid: string): Promise<AdminUserDetail> { return this.backend(`/admin/users/${uid}`); }
  setUserMode(uid: string, live: boolean): Promise<{ live: boolean }> {
    return this.backend(`/admin/users/${uid}/mode`, 'POST', { live });
  }

  getMarketData(): Promise<MarketDataAdmin> { return this.backend('/admin/market-data'); }
  addAnalyticsToken(name: string, token: string, expiresAt?: string): Promise<MarketDataSource> {
    return this.backend('/admin/market-data/sources/analytics-token', 'POST', { name, token, expiresAt: expiresAt || null });
  }
  addUpstoxAccountSource(brokerAccountId: string, name: string): Promise<MarketDataSource> {
    return this.backend('/admin/market-data/sources/upstox-account', 'POST', { brokerAccountId, name });
  }
  replaceSourceToken(id: string, token: string, expiresAt?: string): Promise<MarketDataSource> {
    return this.backend(`/admin/market-data/sources/${id}/token`, 'POST', { token, expiresAt: expiresAt || null });
  }
  updateSource(id: string, data: { name?: string; enabled?: boolean }): Promise<MarketDataSource> {
    return this.backend(`/admin/market-data/sources/${id}`, 'PATCH', data);
  }
  removeSource(id: string): Promise<unknown> { return this.backend(`/admin/market-data/sources/${id}`, 'DELETE'); }
  reorderSources(ids: string[]): Promise<MarketDataSource[]> {
    return this.backend('/admin/market-data/order', 'POST', { ids });
  }
  checkSources(): Promise<{ activeSourceId: string | null; usable: boolean; sources: MarketDataSource[] }> {
    return this.backend('/admin/market-data/check', 'POST', {});
  }
  setMarketDataSettings(allowUserFallback: boolean): Promise<{ allowUserFallback: boolean }> {
    return this.backend('/admin/market-data/settings', 'PUT', { allowUserFallback });
  }

  // ── Activity Logs & Trading Mode (Phase 2 updates) ───────────────────────

  /** Get real-time activity logs for a specific date (defaults to today) */
  getActivityLogs(dateStr?: string): Observable<any[]> {
    const today = dateStr || new Date().toISOString().split('T')[0];
    return runInInjectionContext(this.injector, () => {
      const ref = collection(this.firestore, 'activityLogs');
      return (collectionData(ref, { idField: 'id' }) as Observable<any[]>).pipe(
        map(logs => [...logs]
          .filter(l => l.date === today)
          .sort((a, b) => this.createdMillisForLog(a) - this.createdMillisForLog(b))
        )
      );
    });
  }

  private createdMillisForLog(log: any): number {
    const ts: any = log.createdAt;
    if (!ts) return 0;
    if (typeof ts.toMillis === 'function') return ts.toMillis();
    if (typeof ts.seconds === 'number') return ts.seconds * 1000;
    const parsed = Date.parse(ts);
    return isNaN(parsed) ? 0 : parsed;
  }

  async toggleTradingMode(paper: boolean, userId: string, userName: string): Promise<void> {
    const { BACKEND_BASE_URL } = await import('../config');
    const token = await this.auth.currentUser?.getIdToken();
    const response = await fetch(`${BACKEND_BASE_URL}/execution/trading-mode`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': `Bearer ${token}`
      },
      body: JSON.stringify({
        paperTrading: paper,
        userId: userId,
        userName: userName
      })
    });
    if (!response.ok) {
      let detail = 'Failed to toggle trading mode.';
      try {
        const err = await response.json();
        if (err?.detail) detail = typeof err.detail === 'string' ? err.detail : JSON.stringify(err.detail);
      } catch { /* ignore */ }
      throw new Error(detail);
    }
  }
}

