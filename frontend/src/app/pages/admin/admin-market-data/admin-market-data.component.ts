import { Component, OnInit, inject } from '@angular/core';
import { CommonModule } from '@angular/common';
import { FormsModule } from '@angular/forms';
import { RouterLink } from '@angular/router';
import { DialogModule } from 'primeng/dialog';
import { AdminService } from '../../../core/services/admin.service';
import { MarketDataAdmin, MarketDataSource } from '../../../models/admin.model';

/**
 * Market data sources: the Upstox tokens that feed prices and candles to the whole app.
 * Sources are tried top to bottom; a failing one is skipped automatically.
 */
@Component({
  selector: 'app-admin-market-data',
  standalone: true,
  imports: [CommonModule, FormsModule, RouterLink, DialogModule],
  templateUrl: './admin-market-data.component.html',
  styleUrl: './admin-market-data.component.scss',
})
export class AdminMarketDataComponent implements OnInit {
  private admin = inject(AdminService);

  data: MarketDataAdmin | null = null;
  loading = false;
  checking = false;
  busy = false;
  error = '';

  // add / replace token dialog
  showToken = false;
  tokenMode: 'add' | 'replace' = 'add';
  tokenSource: MarketDataSource | null = null;
  tokenName = '';
  tokenValue = '';
  tokenExpiry = '';
  // add account dialog
  showAccount = false;
  accountId = '';
  accountName = '';
  dialogError = '';

  ngOnInit() { this.load(); }

  async load() {
    this.loading = true;
    try {
      this.data = await this.admin.getMarketData();
      this.error = '';
    } catch (err: any) {
      this.error = err?.message || 'Could not load market data sources.';
    } finally {
      this.loading = false;
    }
  }

  get active(): MarketDataSource | undefined {
    return this.data?.sources.find(s => s.id === this.data?.activeSourceId);
  }

  get nextExpiry(): MarketDataSource | undefined {
    return [...(this.data?.sources ?? [])].filter(s => s.enabled && s.expiresAt)
      .sort((a, b) => (a.expiresAt || '').localeCompare(b.expiresAt || ''))[0];
  }

  get availableAccounts() {
    const used = new Set((this.data?.sources ?? []).map(s => s.brokerAccountId).filter(Boolean));
    return (this.data?.upstoxAccounts ?? []).filter(a => !used.has(a.id));
  }

  statusOf(s: MarketDataSource): { text: string; cls: string } {
    if (!s.enabled) return { text: 'Off', cls: 'cc-muted' };
    if (s.expiresAt && new Date(s.expiresAt) <= new Date()) return { text: 'Expired', cls: 'cc-err' };
    if (s.id === this.data?.activeSourceId) return { text: 'In use', cls: 'cc-ok' };
    if (s.lastErrorAt && (!s.lastOkAt || s.lastErrorAt > s.lastOkAt)) return { text: 'Failing', cls: 'cc-err' };
    if (s.lastOkAt) return { text: 'Standby, healthy', cls: 'cc-ok' };
    return { text: 'Not checked yet', cls: 'cc-muted' };
  }

  when(iso: string | null): string {
    if (!iso) return '—';
    const d = new Date(iso);
    return isNaN(d.getTime()) ? '—' : d.toLocaleString('en-IN', { day: '2-digit', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false });
  }

  date(iso: string | null): string {
    if (!iso) return '—';
    const d = new Date(iso);
    return isNaN(d.getTime()) ? '—' : d.toLocaleDateString('en-IN', { day: '2-digit', month: 'short', year: 'numeric' });
  }

  private async act(fn: () => Promise<unknown>) {
    if (this.busy) return;
    this.busy = true;
    try {
      await fn();
      await this.load();
    } catch (err: any) {
      this.error = err?.message || 'The change failed.';
    } finally {
      this.busy = false;
    }
  }

  async move(index: number, delta: number) {
    const list = [...(this.data?.sources ?? [])];
    const j = index + delta;
    if (j < 0 || j >= list.length) return;
    [list[index], list[j]] = [list[j], list[index]];
    await this.act(() => this.admin.reorderSources(list.map(s => s.id)));
  }

  async makePrimary(index: number) {
    const list = [...(this.data?.sources ?? [])];
    const [s] = list.splice(index, 1);
    list.unshift(s);
    await this.act(() => this.admin.reorderSources(list.map(x => x.id)));
  }

  toggle(s: MarketDataSource) { this.act(() => this.admin.updateSource(s.id, { enabled: !s.enabled })); }

  remove(s: MarketDataSource) {
    if (!confirm(`Remove "${s.name}" from the market data sources?`)) return;
    this.act(() => this.admin.removeSource(s.id));
  }

  async checkNow() {
    this.checking = true;
    try {
      await this.admin.checkSources();
      await this.load();
    } catch (err: any) {
      this.error = err?.message || 'Check failed.';
    } finally {
      this.checking = false;
    }
  }

  setFallback(on: boolean) { this.act(() => this.admin.setMarketDataSettings(on)); }

  openAddToken() {
    this.tokenMode = 'add'; this.tokenSource = null; this.tokenName = ''; this.tokenValue = ''; this.tokenExpiry = '';
    this.dialogError = ''; this.showToken = true;
  }

  openReplace(s: MarketDataSource) {
    this.tokenMode = 'replace'; this.tokenSource = s; this.tokenName = s.name; this.tokenValue = ''; this.tokenExpiry = '';
    this.dialogError = ''; this.showToken = true;
  }

  async saveToken() {
    if (this.tokenValue.trim().length < 20) { this.dialogError = 'Paste the full Analytics token.'; return; }
    this.busy = true;
    this.dialogError = '';
    try {
      if (this.tokenMode === 'add') {
        await this.admin.addAnalyticsToken(this.tokenName || 'Analytics token', this.tokenValue.trim(), this.tokenExpiry || undefined);
      } else if (this.tokenSource) {
        await this.admin.replaceSourceToken(this.tokenSource.id, this.tokenValue.trim(), this.tokenExpiry || undefined);
      }
      this.tokenValue = '';
      this.showToken = false;
      await this.admin.checkSources().catch(() => undefined);
      await this.load();
    } catch (err: any) {
      this.dialogError = err?.message || 'Could not save the token.';
    } finally {
      this.busy = false;
    }
  }

  openAddAccount() {
    this.accountId = this.availableAccounts[0]?.id || ''; this.accountName = ''; this.dialogError = ''; this.showAccount = true;
  }

  async saveAccount() {
    if (!this.accountId) { this.dialogError = 'Pick an Upstox account.'; return; }
    this.busy = true;
    this.dialogError = '';
    try {
      await this.admin.addUpstoxAccountSource(this.accountId, this.accountName);
      this.showAccount = false;
      await this.admin.checkSources().catch(() => undefined);
      await this.load();
    } catch (err: any) {
      this.dialogError = err?.message || 'Could not add the account.';
    } finally {
      this.busy = false;
    }
  }
}
