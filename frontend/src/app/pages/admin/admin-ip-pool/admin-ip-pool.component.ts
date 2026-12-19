import { Component, OnInit, inject } from '@angular/core';
import { CommonModule } from '@angular/common';
import { FormsModule } from '@angular/forms';
import { RouterLink } from '@angular/router';
import { DialogModule } from 'primeng/dialog';
import { IpPoolService } from '../../../core/services/ip-pool.service';
import { IpPoolEntry, IpPoolOverview, IpPoolUser } from '../../../models/ip-pool.model';

/**
 * IP pool: dedicated static IPs. A user with an IP sends every broker call (login, orders,
 * positions) from it; everyone else uses the server's shared default IP. SEBI: one IP may
 * belong to one client per broker, so two live clients on one broker must not share an IP.
 */
@Component({
  selector: 'app-admin-ip-pool',
  standalone: true,
  imports: [CommonModule, FormsModule, RouterLink, DialogModule],
  templateUrl: './admin-ip-pool.component.html',
  styleUrl: './admin-ip-pool.component.scss',
})
export class AdminIpPoolComponent implements OnInit {
  private pool = inject(IpPoolService);

  data: IpPoolOverview | null = null;
  loading = false;
  busy = false;
  testingId: string | null = null;
  error = '';
  notice = '';

  // add dialog
  showAdd = false;
  addPublic = '';
  addPrivate = '';
  addAllocation = '';
  addLabel = '';
  // assign dialog
  showAssign = false;
  assignEntry: IpPoolEntry | null = null;
  assignSearch = '';
  assignUid = '';
  assignMoveConfirmed = false;
  assignedChecklist: { name: string; ip: string; brokers: string[] } | null = null;
  // edit dialog
  showEdit = false;
  editEntry: IpPoolEntry | null = null;
  editLabel = '';
  editNotes = '';
  editAllocation = '';
  dialogError = '';

  ngOnInit() { this.load(); }

  async load() {
    this.loading = true;
    try {
      this.data = await this.pool.overview();
      this.error = '';
    } catch (err: any) {
      this.error = err?.message || 'Could not load the IP pool.';
    } finally {
      this.loading = false;
    }
  }

  // ── view helpers ────────────────────────────────────────────────────────────

  statusOf(e: IpPoolEntry): { text: string; cls: string } {
    if (e.status === 'disabled') return { text: 'Disabled', cls: 'cc-muted' };
    if (e.status === 'assigned') return { text: 'Assigned', cls: 'cc-info' };
    return { text: 'Free', cls: 'cc-ok' };
  }

  testOf(e: IpPoolEntry): { text: string; cls: string; detail: string } {
    const t = e.lastTest;
    if (!t) return { text: 'Not tested', cls: 'cc-muted', detail: '' };
    return t.ok
      ? { text: '✓ Working', cls: 'cc-ok', detail: `${t.seenIp} · ${this.when(t.at)}` }
      : { text: '✗ Failed', cls: 'cc-err', detail: `${t.error || ''} · ${this.when(t.at)}` };
  }

  brokersOf(e: IpPoolEntry): string[] {
    return [...new Set(e.brokerAccounts.map(a => this.brokerName(a.broker)))];
  }

  brokerName(b: string): string { return ({ kotak: 'Kotak Neo', upstox: 'Upstox', jainam: 'Jainam' } as any)[b] || b; }

  get failedTests(): IpPoolEntry[] {
    return (this.data?.entries ?? []).filter(e => e.status === 'assigned' && e.lastTest && !e.lastTest.ok);
  }

  get freeEntries(): IpPoolEntry[] { return (this.data?.entries ?? []).filter(e => e.status === 'free'); }

  get filteredUsers(): IpPoolUser[] {
    const q = this.assignSearch.trim().toLowerCase();
    const list = this.data?.users ?? [];
    return (q ? list.filter(u => u.name.toLowerCase().includes(q) || (u.email || '').toLowerCase().includes(q)) : list).slice(0, 50);
  }

  get assignTarget(): IpPoolUser | undefined { return this.data?.users.find(u => u.id === this.assignUid); }

  get assignTargetCurrentIp(): string | null {
    const id = this.assignTarget?.ipEntryId;
    return id ? (this.data?.entries.find(e => e.id === id)?.publicIp ?? null) : null;
  }

  when(iso: string | null): string {
    if (!iso) return '—';
    const d = new Date(iso);
    return isNaN(d.getTime()) ? '—' : d.toLocaleString('en-IN', { day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit', hour12: false });
  }

  async copy(text: string | null) {
    if (!text) return;
    try { await navigator.clipboard.writeText(text); this.notice = `Copied ${text}`; } catch { /* ignore */ }
  }

  // ── actions ─────────────────────────────────────────────────────────────────

  private async act(fn: () => Promise<unknown>, done?: string) {
    if (this.busy) return;
    this.busy = true;
    this.error = '';
    this.notice = '';
    try {
      await fn();
      await this.load();
      if (done) this.notice = done;
    } catch (err: any) {
      this.error = err?.message || 'The change failed.';
    } finally {
      this.busy = false;
    }
  }

  async test(e: IpPoolEntry) {
    this.testingId = e.id;
    try {
      const r = await this.pool.test(e.id);
      await this.load();
      this.notice = r.lastTest?.ok ? `${e.publicIp} works.` : '';
      if (!r.lastTest?.ok) this.error = `${e.publicIp}: ${r.lastTest?.error || 'test failed'}`;
    } catch (err: any) {
      this.error = err?.message || 'Test failed.';
    } finally {
      this.testingId = null;
    }
  }

  async testDefault() {
    this.testingId = 'default';
    try {
      const r = await this.pool.testDefault();
      this.notice = r.ok ? `The server's default IP is ${r.seenIp}.` : '';
      if (!r.ok) this.error = `Default IP check failed: ${r.error}`;
      if (r.ok && r.configuredIp && r.configuredIp !== r.seenIp) {
        this.error = `SERVER_PUBLIC_IP is set to ${r.configuredIp}, but the server actually sends from ${r.seenIp}.`;
      }
    } catch (err: any) {
      this.error = err?.message || 'Check failed.';
    } finally {
      this.testingId = null;
    }
  }

  release(e: IpPoolEntry) {
    if (!confirm(`Release ${e.publicIp} from ${e.assignedUserName}?\n\nTheir broker calls switch to the shared server IP ` +
      `${this.data?.defaultIp || ''} right away, and Kotak logs in again. Their brokers will reject orders unless that IP is ` +
      `whitelisted for them. Avoid doing this during market hours with open positions.`)) return;
    this.act(() => this.pool.release(e.id), `${e.publicIp} is free again.`);
  }

  toggleDisabled(e: IpPoolEntry) {
    this.act(() => this.pool.setDisabled(e.id, e.status !== 'disabled'));
  }

  remove(e: IpPoolEntry) {
    if (!confirm(`Remove ${e.publicIp} from the pool?\n\nThis only removes it from Tradzo. To stop paying for it, also release ` +
      `the Elastic IP in the AWS console (EC2 → Elastic IPs → Actions → Release).`)) return;
    this.act(() => this.pool.remove(e.id), `${e.publicIp} removed.`);
  }

  openAdd() {
    this.addPublic = ''; this.addPrivate = ''; this.addAllocation = ''; this.addLabel = '';
    this.dialogError = ''; this.showAdd = true;
  }

  async saveAdd() {
    const ipv4 = /^\d{1,3}(\.\d{1,3}){3}$/;
    if (!ipv4.test(this.addPublic.trim()) || !ipv4.test(this.addPrivate.trim())) {
      this.dialogError = 'Enter both IPs as four numbers, e.g. 13.200.10.20 and 172.31.5.10.'; return;
    }
    this.busy = true;
    this.dialogError = '';
    try {
      const e = await this.pool.add({ publicIp: this.addPublic.trim(), privateIp: this.addPrivate.trim(),
                                      allocationId: this.addAllocation.trim(), label: this.addLabel.trim() });
      this.showAdd = false;
      await this.load();
      if (e.lastTest?.ok) this.notice = `${e.publicIp} added and working.`;
      else this.error = `${e.publicIp} added, but the test failed: ${e.lastTest?.error || 'unknown error'}`;
    } catch (err: any) {
      this.dialogError = err?.message || 'Could not add the IP.';
    } finally {
      this.busy = false;
    }
  }

  openAssign(e: IpPoolEntry) {
    this.assignEntry = e; this.assignSearch = ''; this.assignUid = ''; this.assignMoveConfirmed = false;
    this.assignedChecklist = null; this.dialogError = ''; this.showAssign = true;
  }

  async saveAssign() {
    const e = this.assignEntry;
    const u = this.assignTarget;
    if (!e || !u) { this.dialogError = 'Pick a user.'; return; }
    const moving = !!u.ipEntryId;
    if (moving && !this.assignMoveConfirmed) { this.dialogError = 'Tick the box to confirm moving this user to the new IP.'; return; }
    this.busy = true;
    this.dialogError = '';
    try {
      const res = await this.pool.assign(e.id, u.id, moving);
      await this.load();
      const row = this.data?.entries.find(x => x.id === res.id);
      this.assignedChecklist = { name: u.name, ip: res.publicIp, brokers: row ? this.brokersOf(row) : [] };
    } catch (err: any) {
      this.dialogError = err?.message || 'Could not assign the IP.';
    } finally {
      this.busy = false;
    }
  }

  openEdit(e: IpPoolEntry) {
    this.editEntry = e; this.editLabel = e.label || ''; this.editNotes = e.notes || ''; this.editAllocation = e.allocationId || '';
    this.dialogError = ''; this.showEdit = true;
  }

  async saveEdit() {
    if (!this.editEntry) return;
    this.busy = true;
    this.dialogError = '';
    try {
      await this.pool.update(this.editEntry.id, { label: this.editLabel, notes: this.editNotes, allocationId: this.editAllocation });
      this.showEdit = false;
      await this.load();
    } catch (err: any) {
      this.dialogError = err?.message || 'Could not save.';
    } finally {
      this.busy = false;
    }
  }
}
