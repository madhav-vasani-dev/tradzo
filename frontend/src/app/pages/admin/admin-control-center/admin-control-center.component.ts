import { Component, OnDestroy, OnInit, inject } from '@angular/core';
import { CommonModule } from '@angular/common';
import { FormsModule } from '@angular/forms';
import { Router, RouterLink } from '@angular/router';
import { AdminService } from '../../../core/services/admin.service';
import { AdminDeploymentRow, AdminIssue, AdminOverview, AdminUserRow, ScheduleJob } from '../../../models/admin.model';
import { DeploymentActionsComponent } from '../../../shared/components/deployment-actions/deployment-actions.component';
import { UserStrategy } from '../../../models/strategy.model';

/** Scheduler jobs shown on "Today's schedule", in display order. Others are hidden. */
const JOB_LABELS: [string, string][] = [
  ['reset_daily_statuses', 'Daily reset'],
  ['kotak_daily_login', 'Kotak logins'],
  ['market_data_pre_market', 'Market data check'],
  ['vwap_pre_open', 'VWAP pre-open'],
  ['vwap_checkpoint_open', 'VWAP checks (09:44–09:59)'],
  ['vwap_checkpoint', 'VWAP checks (10:00–14:59)'],
  ['pre_entry_check', 'Nifty pre-check'],
  ['execute_entry', 'Nifty entry'],
  ['vwap_time_exit', 'VWAP square-off backup'],
  ['pre_entry_check_crude', 'Crude Mini pre-check'],
  ['crude_ema_pre_check', 'Crude 12.26 pre-check'],
  ['execute_exit', 'Nifty exit'],
  ['execute_crude_entry', 'Crude Mini entry'],
  ['crude_ema_checkpoint', 'Crude 12.26 checks'],
];

@Component({
  selector: 'app-admin-control-center',
  standalone: true,
  imports: [CommonModule, FormsModule, RouterLink, DeploymentActionsComponent],
  templateUrl: './admin-control-center.component.html',
  styleUrl: './admin-control-center.component.scss',
})
export class AdminControlCenterComponent implements OnInit, OnDestroy {
  private admin = inject(AdminService);
  private router = inject(Router);

  data: AdminOverview | null = null;
  loading = false;
  error = '';
  lastLoaded: Date | null = null;

  userSearch = '';
  userMode: 'all' | 'live' | 'sim' = 'all';
  problemsOnly = false;
  depStrategy = 'all';
  depStatus = 'all';
  depBroker = 'all';

  private timer?: ReturnType<typeof setInterval>;

  ngOnInit() {
    // Loads once; the Refresh button reloads. No timer: a page left open (or a PWA in the
    // background) must not keep spending Firestore reads.
    this.load();
  }

  ngOnDestroy() { if (this.timer) clearInterval(this.timer); }

  async load(silent = false) {
    if (this.loading) return;
    this.loading = !silent;
    try {
      this.data = await this.admin.getOverview();
      this.error = '';
      this.lastLoaded = new Date();
    } catch (err: any) {
      this.error = err?.message || 'Could not load the Control Center.';
    } finally {
      this.loading = false;
    }
  }

  // ── header ──
  get activeSourceName(): string {
    const md = this.data?.marketData;
    if (!md) return '—';
    const s = md.sources.find(x => x.id === md.activeSourceId);
    if (s) return s.name;
    return md.usable ? 'Any connected Upstox account' : 'None working';
  }

  // ── issues ──
  openIssue(i: AdminIssue) {
    if (i.link === 'user' && i.userId) this.router.navigate(['/admin/users', i.userId]);
    else if (i.link === 'market-data') this.router.navigate(['/admin/market-data']);
    else if (i.link === 'ip-pool') this.router.navigate(['/admin/ip-pool']);
    else document.getElementById('cc-events')?.scrollIntoView({ behavior: 'smooth' });
  }

  // ── schedule ──
  get schedule(): (ScheduleJob & { label: string; state: string })[] {
    const jobs = this.data?.schedule?.jobs ?? [];
    const today = this.data?.today;
    return JOB_LABELS.map(([id, label]) => {
      const job = jobs.find(j => j.id === id);
      if (!job) return null;
      const ranToday = !!job.last && job.last.at.slice(0, 10) === today;
      const state = !ranToday ? 'upcoming' : job.last!.missed ? 'missed' : job.last!.ok ? 'ok' : 'error';
      return { ...job, label, state };
    }).filter((x): x is ScheduleJob & { label: string; state: string } => !!x);
  }

  time(iso: string | null | undefined): string {
    if (!iso) return '—';
    const d = new Date(iso);
    return isNaN(d.getTime()) ? '—' : d.toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit', hour12: false });
  }

  dayTime(iso: string | null | undefined): string {
    if (!iso) return '—';
    const d = new Date(iso);
    if (isNaN(d.getTime())) return '—';
    const sameDay = iso.slice(0, 10) === this.data?.today;
    return sameDay ? this.time(iso) : d.toLocaleDateString('en-IN', { day: '2-digit', month: 'short' });
  }

  money(v: number | null | undefined): string {
    const n = Number(v || 0);
    const s = Math.abs(n).toLocaleString('en-IN', { maximumFractionDigits: 0 });
    return `${n > 0 ? '+' : n < 0 ? '−' : ''}₹${s}`;
  }

  // ── users ──
  userHasProblem(u: AdminUserRow): boolean {
    return (u.live && u.accounts.some(a => a.state !== 'ready')) || !u.hasUidField
      || u.accounts.some(a => a.state === 'login_failed');
  }

  get users(): AdminUserRow[] {
    const q = this.userSearch.trim().toLowerCase();
    return (this.data?.users ?? [])
      .filter(u => !q || (u.username || '').toLowerCase().includes(q) || (u.email || '').toLowerCase().includes(q))
      .filter(u => this.userMode === 'all' || (this.userMode === 'live') === u.live)
      .filter(u => !this.problemsOnly || this.userHasProblem(u))
      .sort((a, b) => Number(this.userHasProblem(b)) - Number(this.userHasProblem(a))
        || Number(b.live) - Number(a.live) || (a.username || '').localeCompare(b.username || ''));
  }

  userName(id: string): string {
    const u = this.data?.users.find(x => x.id === id);
    return u?.username || u?.email || id.slice(0, 6);
  }

  openUser(id: string) { this.router.navigate(['/admin/users', id]); }

  // ── deployments ──
  get strategies(): string[] { return [...new Set((this.data?.deployments ?? []).map(d => d.strategyName))].sort(); }
  get brokers(): string[] { return [...new Set((this.data?.deployments ?? []).map(d => d.brokerName))].sort(); }

  get deployments(): AdminDeploymentRow[] {
    return (this.data?.deployments ?? [])
      .filter(d => this.depStrategy === 'all' || d.strategyName === this.depStrategy)
      .filter(d => this.depBroker === 'all' || d.brokerName === this.depBroker)
      .filter(d => this.depStatus === 'all'
        || (this.depStatus === 'locked' ? d.state.locked : d.status === this.depStatus))
      .sort((a, b) => this.depRank(a) - this.depRank(b) || this.userName(a.userId).localeCompare(this.userName(b.userId)));
  }

  private depRank(d: AdminDeploymentRow): number {
    if (d.account.state !== 'ready' && !d.state.locked && d.status !== 'paused') return 0;
    if (d.noStocksSelected) return 1;
    if (d.state.openPositions > 0) return 2;
    return 3;
  }

  statusLabel(d: AdminDeploymentRow): string {
    if (d.state.locked) return 'locked';
    if (d.state.offAfterToday) return 'turning off';
    const map: Record<string, string> = { paused: 'off', disabled_today: 'skipped today', trade_active: 'in trade',
                                          trade_closed: 'done today', ready: 'ready', enabled: 'on' };
    return (map[d.status] || d.status) + (d.state.noNewEntriesToday && d.status !== 'disabled_today' ? ' · no new entries' : '');
  }

  statusClass(d: AdminDeploymentRow): string {
    if (d.state.locked) return 'cc-err';
    if (d.status === 'paused' || d.status === 'disabled_today') return 'cc-muted';
    if (d.status === 'trade_active') return 'cc-info';
    return 'cc-ok';
  }

  sizeLabel(d: AdminDeploymentRow): string {
    if (d.stockMultipliers) {
      const on = Object.entries(d.stockMultipliers).filter(([, v]) => v > 0);
      if (!on.length) return 'No stocks selected';
      const shown = on.slice(0, 2).map(([s, v]) => `${s} ${v}×`).join(' · ');
      return on.length > 2 ? `${shown} · +${on.length - 2}` : shown;
    }
    return `${d.multiplier || 1}×`;
  }

  asDeployment(d: AdminDeploymentRow): UserStrategy { return d as unknown as UserStrategy; }

  onActionDone() { this.load(true); }

  get updatedLabel(): string {
    return this.lastLoaded ? this.lastLoaded.toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit', hour12: false }) : '';
  }
  onActionFailed(err: Error) { this.error = err.message; }

  severityClass(s: string): string { return s === 'error' ? 'cc-err' : s === 'warning' ? 'cc-warn' : 'cc-ok'; }
}
