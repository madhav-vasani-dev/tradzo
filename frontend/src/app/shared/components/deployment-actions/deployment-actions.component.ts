import { Component, EventEmitter, Input, OnChanges, OnDestroy, Output, SimpleChanges, inject } from '@angular/core';
import { CommonModule } from '@angular/common';
import { FormsModule } from '@angular/forms';
import { DialogModule } from 'primeng/dialog';
import { Subscription, firstValueFrom } from 'rxjs';
import { DeploymentAction, DeploymentState, StockMinAmount, Strategy, UserStrategy } from '../../../models/strategy.model';
import { BrokerAccount } from '../../../models/broker-account.model';
import { StrategyService } from '../../../core/services/strategy.service';
import { BrokerService } from '../../../core/services/broker.service';
import { ConfirmActionDialogComponent } from '../confirm-action-dialog/confirm-action-dialog.component';

interface ActionButton { key: string; label: string; icon: string; tone: 'danger' | 'primary' | 'warn' | 'plain'; }

const LABELS: Record<string, Omit<ActionButton, 'key'>> = {
  exit_now:        { label: 'Exit positions now',   icon: 'pi-times-circle', tone: 'danger' },
  turn_on:         { label: 'Turn on',              icon: 'pi-play-circle',  tone: 'primary' },
  cancel_turn_off: { label: 'Keep on (cancel turn-off)', icon: 'pi-undo',    tone: 'primary' },
  skip_today:      { label: 'Skip today',           icon: 'pi-calendar-minus', tone: 'plain' },
  undo_skip:       { label: 'Undo skip',            icon: 'pi-undo',         tone: 'primary' },
  no_new_entries:  { label: 'No new entries today', icon: 'pi-ban',          tone: 'warn' },
  allow_entries:   { label: 'Allow new entries',    icon: 'pi-check-circle', tone: 'primary' },
  edit_settings:   { label: 'Edit settings',        icon: 'pi-sliders-h',    tone: 'plain' },
  turn_off:        { label: 'Turn off',             icon: 'pi-power-off',    tone: 'warn' },
  remove:          { label: 'Remove strategy',      icon: 'pi-trash',        tone: 'danger' },
  lock:            { label: 'Lock (admin)',         icon: 'pi-lock',         tone: 'danger' },
  unlock:          { label: 'Unlock',               icon: 'pi-lock-open',    tone: 'primary' },
};

/**
 * Every action on one strategy deployment, for users and admins.
 *
 * Which buttons show comes from the backend (`state.actions`), so the page never offers an
 * action the server would refuse. Pass `state` when you already have it (admin tables);
 * otherwise the component fetches it and refreshes whenever the deployment document changes.
 */
@Component({
  selector: 'app-deployment-actions',
  standalone: true,
  imports: [CommonModule, FormsModule, DialogModule, ConfirmActionDialogComponent],
  templateUrl: './deployment-actions.component.html',
  styleUrl: './deployment-actions.component.scss',
})
export class DeploymentActionsComponent implements OnChanges, OnDestroy {
  private strategyService = inject(StrategyService);
  private brokerService = inject(BrokerService);

  @Input({ required: true }) deployment!: UserStrategy;
  @Input() state: DeploymentState | null = null;
  @Input() admin = false;
  /** 'stack' = full-width buttons (detail page); 'row' = compact buttons (tables, cards). */
  @Input() layout: 'stack' | 'row' = 'stack';
  /** Hide the status notes (locked / no new entries / turning off). */
  @Input() hideNotes = false;

  @Output() changed = new EventEmitter<DeploymentState>();
  @Output() failed = new EventEmitter<Error>();

  current: DeploymentState | null = null;
  loading = false;

  // generic confirm
  showConfirm = false;
  confirmTitle = '';
  confirmMsg = '';
  confirmText = 'Confirm';
  runningText = 'Working…';
  confirmAction: (() => Promise<unknown>) | null = null;

  // turn off with open positions
  showTurnOff = false;
  // admin lock
  showLock = false;
  lockReason = '';
  // edit settings
  showSettings = false;
  settingsStrategy: Strategy | null = null;
  settingsAccounts: BrokerAccount[] = [];
  settingsMultiplier = 1;
  /** Per-stock cash (₹) being edited; 0 = don't trade that stock. */
  settingsStocks: Record<string, number> = {};
  /** Each stock's minimum amount (previous close ÷ leverage); empty when unknown. */
  settingsMins: Record<string, StockMinAmount> = {};
  settingsAccountId = '';
  settingsLoading = false;

  busy = false;
  dialogError = '';

  private sub?: Subscription;

  ngOnChanges(changes: SimpleChanges): void {
    if (changes['state'] && this.state) {
      this.current = this.state;
      return;
    }
    if (!this.state && this.deployment && (changes['deployment'] || !this.current)) {
      this.refresh();
    }
  }

  ngOnDestroy(): void { this.sub?.unsubscribe(); }

  async refresh() {
    if (!this.deployment?.id) return;
    this.loading = true;
    try {
      this.current = await this.strategyService.getDeploymentState(this.deployment.id);
    } catch (err: any) {
      this.failed.emit(err instanceof Error ? err : new Error(String(err)));
    } finally {
      this.loading = false;
    }
  }

  get buttons(): ActionButton[] {
    const keys = [...(this.current?.actions ?? [])];
    if (this.admin && this.current) keys.push(this.current.locked ? 'unlock' : 'lock');
    if (this.admin && this.current?.locked) {
      // an admin acting on a locked deployment: unlock first, exit stays available
      return keys.filter(k => k === 'exit_now' || k === 'unlock').map(k => ({ key: k, ...LABELS[k] }));
    }
    return keys.filter(k => LABELS[k]).map(k => ({ key: k, ...LABELS[k] }));
  }

  private get name(): string { return this.deployment?.strategyName || 'this strategy'; }

  run(key: string) {
    const s = this.current;
    if (!s) return;
    switch (key) {
      case 'exit_now':
        return this.confirm('Exit positions now',
          `Close all ${s.openPositions} open position(s) of ${this.name} at market now? No new entries will be taken today.`,
          'Exit now', 'Exiting…', 'exit_now');
      case 'turn_on':
        return this.confirm('Turn on', `Turn ${this.name} on? It will place orders automatically from its next entry time.`,
          'Turn on', 'Turning on…', 'turn_on');
      case 'cancel_turn_off':
        return this.confirm('Keep strategy on', `Cancel the turn-off and allow new entries again today?`,
          'Keep on', 'Saving…', 'cancel_turn_off');
      case 'skip_today':
        return this.confirm('Skip today', `${this.name} won't take any entry today. It runs again from the next trading day. You can undo this before the entry time.`,
          'Skip today', 'Saving…', 'skip_today');
      case 'undo_skip':
        return this.confirm('Undo skip', `Let ${this.name} trade again today? Entries whose time has already passed won't be taken.`,
          'Undo skip', 'Saving…', 'undo_skip');
      case 'no_new_entries':
        return this.confirm('No new entries today', `${this.name} won't open any new position today. Open positions keep their stop-loss and normal exit.`,
          'No new entries', 'Saving…', 'no_new_entries');
      case 'allow_entries':
        return this.confirm('Allow new entries', `Allow ${this.name} to take new entries again today?`,
          'Allow', 'Saving…', 'allow_entries');
      case 'turn_off':
        if (s.openPositions > 0) { this.dialogError = ''; this.showTurnOff = true; return; }
        return this.confirm('Turn off', `Turn ${this.name} off? It won't place any orders until you turn it on again.`,
          'Turn off', 'Turning off…', 'turn_off');
      case 'remove':
        return this.confirm('Remove strategy', `Remove ${this.name} from your deployments? You can deploy it again later.`,
          'Remove', 'Removing…', 'remove');
      case 'edit_settings':
        return this.openSettings();
      case 'lock':
        this.lockReason = ''; this.dialogError = ''; this.showLock = true; return;
      case 'unlock':
        return this.confirm('Unlock', `Unlock ${this.name} and turn it back on for the user?`,
          'Unlock', 'Unlocking…', 'unlock', { turnOn: true });
    }
  }

  private confirm(title: string, msg: string, text: string, running: string,
                  action: DeploymentAction, body?: Record<string, unknown>) {
    this.confirmTitle = title;
    this.confirmMsg = msg;
    this.confirmText = text;
    this.runningText = running;
    this.confirmAction = () => this.perform(action, body);
    this.showConfirm = true;
  }

  private async perform(action: DeploymentAction, body?: Record<string, unknown>) {
    const state = await this.strategyService.deploymentAction(this.deployment.id, action, body);
    this.current = state;
    this.changed.emit(state);
    return state;
  }

  onConfirmFailed(err: Error) { this.failed.emit(err); }

  async turnOff(mode: 'exit_now' | 'after_today') {
    await this.inDialog(() => this.perform('turn_off', { openPositions: mode }), () => this.showTurnOff = false);
  }

  async lock() {
    if (!this.lockReason.trim()) { this.dialogError = 'Give a reason: the user will see it.'; return; }
    await this.inDialog(() => this.perform('lock', { reason: this.lockReason.trim() }), () => this.showLock = false);
  }

  // ── settings ──────────────────────────────────────────────────────────────

  get perStock(): boolean {
    return !!this.settingsStrategy?.perStockMultiplier && !!this.settingsStrategy?.stocks?.length;
  }

  private async openSettings() {
    this.dialogError = '';
    this.showSettings = true;
    this.settingsLoading = true;
    const d = this.deployment;
    this.settingsMultiplier = d.multiplier || 1;
    this.settingsAccountId = d.brokerAccountId;
    try {
      this.settingsStrategy = await firstValueFrom(this.strategyService.getStrategy(d.strategyId));
      this.settingsStocks = {};
      const perMultiple = this.settingsStrategy?.capitalPerStock || 5000;
      for (const st of this.settingsStrategy?.stocks ?? []) {
        // Amounts win; older deployments stored multiples (₹capitalPerStock × multiple).
        const mult = d.stockMultipliers?.[st.symbol] ?? (d.stockMultipliers ? 0 : (d.multiplier || 1));
        this.settingsStocks[st.symbol] = d.stockAmounts ? (d.stockAmounts[st.symbol] ?? 0) : mult * perMultiple;
      }
      this.settingsMins = this.perStock ? await this.strategyService.getVwapMinAmounts() : {};
      const accounts = await firstValueFrom(this.brokerService.getUserBrokerAccounts(d.userId));
      const allowed = this.settingsStrategy?.supportedBrokers?.length
        ? this.settingsStrategy.supportedBrokers
        : (this.settingsStrategy?.broker ? [this.settingsStrategy.broker] : null);
      this.settingsAccounts = (accounts ?? []).filter(a =>
        a.id === d.brokerAccountId || (a.isConnected && (!allowed || allowed.includes(a.broker))));
    } catch (err: any) {
      this.dialogError = err?.message || 'Could not load settings.';
    } finally {
      this.settingsLoading = false;
    }
  }

  accountLabel(a: BrokerAccount): string {
    return `${a.displayName || a.broker} · ${a.brokerAccountId || ''}${a.isConnected ? '' : ' (not connected)'}`;
  }

  async saveSettings() {
    const body: Record<string, unknown> = {};
    const d = this.deployment;
    if (this.perStock) {
      const amounts: Record<string, number> = {};
      for (const [sym, raw] of Object.entries(this.settingsStocks)) {
        const a = Math.round(Number(raw) || 0);
        if (a < 0) { this.dialogError = `${sym}: the amount can't be negative.`; return; }
        const min = this.settingsMins[sym]?.minAmount || 0;
        if (a > 0 && a < min) { this.dialogError = `${sym}: at least ₹${min.toLocaleString('en-IN')} (previous close ÷ 5), or 0 to skip it.`; return; }
        amounts[sym] = a;
      }
      if (!Object.values(amounts).some(a => a > 0)) { this.dialogError = 'Put an amount on at least one stock.'; return; }
      body['stockAmounts'] = amounts;
    } else if (this.settingsMultiplier !== d.multiplier) {
      const m = Math.round(Number(this.settingsMultiplier));
      if (!(m >= 1 && m <= 50)) { this.dialogError = 'Multiplier must be between 1 and 50.'; return; }
      body['multiplier'] = m;
      if (this.settingsStrategy?.minimumAmount) body['deployedAmount'] = m * this.settingsStrategy.minimumAmount;
    }
    if (this.settingsAccountId && this.settingsAccountId !== d.brokerAccountId) {
      body['brokerAccountId'] = this.settingsAccountId;
    }
    if (!Object.keys(body).length) { this.showSettings = false; return; }
    await this.inDialog(() => this.perform('update_settings', body), () => this.showSettings = false);
  }

  private async inDialog(fn: () => Promise<unknown>, close: () => void) {
    if (this.busy) return;
    this.busy = true;
    this.dialogError = '';
    try {
      await fn();
      close();
    } catch (err: any) {
      this.dialogError = err?.message || 'Something went wrong.';
    } finally {
      this.busy = false;
    }
  }
}
