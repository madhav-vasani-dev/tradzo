import { Component, OnDestroy, OnInit, inject } from '@angular/core';
import { CommonModule } from '@angular/common';
import { ActivatedRoute, Router, RouterLink } from '@angular/router';
import { ToastModule } from 'primeng/toast';
import { MessageService } from 'primeng/api';
import { AdminService } from '../../../core/services/admin.service';
import { AdminDeploymentRow, AdminUserDetail } from '../../../models/admin.model';
import { UserStrategy } from '../../../models/strategy.model';
import { DeploymentActionsComponent } from '../../../shared/components/deployment-actions/deployment-actions.component';
import { ConfirmActionDialogComponent } from '../../../shared/components/confirm-action-dialog/confirm-action-dialog.component';

/** Admin drill-down for one user: mode, broker accounts, deployments, today's positions and log. */
@Component({
  selector: 'app-admin-user-detail',
  standalone: true,
  imports: [CommonModule, RouterLink, ToastModule, DeploymentActionsComponent, ConfirmActionDialogComponent],
  templateUrl: './admin-user-detail.component.html',
  styleUrl: './admin-user-detail.component.scss',
  providers: [MessageService]
})
export class AdminUserDetailComponent implements OnInit, OnDestroy {
  private route = inject(ActivatedRoute);
  private router = inject(Router);
  private adminService = inject(AdminService);
  private messageService = inject(MessageService);

  uid = '';
  data: AdminUserDetail | null = null;
  loading = true;
  error = '';
  togglingRole = false;

  showConfirm = false;
  confirmTitle = '';
  confirmMsg = '';
  confirmText = '';
  confirmAction: (() => Promise<unknown>) | null = null;

  private timer?: ReturnType<typeof setInterval>;

  ngOnInit() {
    this.uid = this.route.snapshot.paramMap.get('uid')!;
    this.load();
    this.timer = setInterval(() => { if (!document.hidden) this.load(true); }, 30000);
  }

  ngOnDestroy() { if (this.timer) clearInterval(this.timer); }

  async load(silent = false) {
    if (!silent) this.loading = true;
    try {
      this.data = await this.adminService.getUserDetail(this.uid);
      this.error = '';
    } catch (err: any) {
      this.error = err?.message || 'Could not load this user.';
    } finally {
      this.loading = false;
    }
  }

  get name(): string { return this.data?.user.username || this.data?.user.email || 'User'; }

  setMode(live: boolean) {
    if (!this.data || this.data.user.live === live) return;
    this.confirmTitle = live ? 'Switch to Live orders' : 'Switch to Simulation';
    this.confirmMsg = live
      ? `Switch ${this.name} to LIVE? From the next entry, their deployments place real orders on their broker account.`
      : `Switch ${this.name} to Simulation? From the next entry, their deployments place paper trades only.`;
    this.confirmText = live ? 'Switch to Live' : 'Switch to Simulation';
    this.confirmAction = async () => { await this.adminService.setUserMode(this.uid, live); await this.load(true); };
    this.showConfirm = true;
  }

  async toggleAdmin() {
    if (!this.data || this.togglingRole) return;
    this.togglingRole = true;
    try {
      await this.adminService.setAdminRole(this.uid, !this.data.user.isAdmin);
      await this.load(true);
      this.messageService.add({ severity: 'success', summary: 'Role updated', life: 3000 });
    } catch {
      this.messageService.add({ severity: 'error', summary: 'Error', detail: 'Could not update role.' });
    } finally {
      this.togglingRole = false;
    }
  }

  onFailed(err: Error) {
    this.messageService.add({ severity: 'error', summary: 'Action failed', detail: err.message, life: 6000 });
  }

  onDone() { this.load(true); }

  asDeployment(d: AdminDeploymentRow): UserStrategy { return d as unknown as UserStrategy; }

  time(iso: string | null | undefined): string {
    if (!iso) return '—';
    const d = new Date(iso);
    return isNaN(d.getTime()) ? '—' : d.toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false });
  }

  dateTime(iso: string | null | undefined): string {
    if (!iso) return '—';
    const d = new Date(iso);
    return isNaN(d.getTime()) ? '—' : d.toLocaleString('en-IN', { day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit', hour12: false });
  }

  money(v: any): string {
    if (v === null || v === undefined || v === '') return '—';
    const n = Number(v);
    return `${n > 0 ? '+' : n < 0 ? '−' : ''}₹${Math.abs(n).toLocaleString('en-IN', { maximumFractionDigits: 2 })}`;
  }

  posPnl(p: any): number | null {
    const open = ['open', 'closing', 'entry_pending'].includes(p.status);
    const v = open ? (p.unrealizedPnlInr ?? p.unrealizedPnl) : (p.pnlInr ?? p.pnl);
    return v === undefined ? null : v;
  }

  sizeLabel(d: AdminDeploymentRow): string {
    if (d.stockMultipliers) {
      const on = Object.entries(d.stockMultipliers).filter(([, v]) => v > 0);
      return on.length ? on.map(([s, v]) => `${s} ${v}×`).join(' · ') : 'No stocks selected';
    }
    return `${d.multiplier || 1}× lots`;
  }

  severityClass(s: string): string { return s === 'error' ? 'cc-err' : s === 'warning' ? 'cc-warn' : 'cc-ok'; }

  goBack() { this.router.navigate(['/admin/control-center']); }
}
