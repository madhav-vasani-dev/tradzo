import { Component, Input, Output, EventEmitter, OnInit, OnDestroy, OnChanges, SimpleChanges, inject } from '@angular/core';
import { CommonModule } from '@angular/common';
import { FormsModule } from '@angular/forms';
import { DialogModule } from 'primeng/dialog';
import { Auth } from '@angular/fire/auth';
import { Subscription } from 'rxjs';
import { Strategy, StockMonthBasis, StockMinAmount } from '../../../models/strategy.model';
import { BrokerAccount, BrokerName } from '../../../models/broker-account.model';
import { BrokerService } from '../../../core/services/broker.service';
import { StrategyService } from '../../../core/services/strategy.service';
import { formatMoney as fmtMoney } from '../../../core/format';

export interface DeployConfig {
  strategy: Strategy;
  brokerAccountId: string;
  brokerName: BrokerName;
  brokerDisplayName: string;
  multiplier: number;
  deployedAmount: number;
  strategyCode: string;
  /** Per-stock strategies only: { SYMBOL: ₹ cash }, 0 = don't trade that stock. */
  stockAmounts?: Record<string, number>;
}

@Component({
  selector: 'app-deploy-strategy-dialog',
  standalone: true,
  imports: [CommonModule, FormsModule, DialogModule],
  templateUrl: './deploy-strategy-dialog.component.html',
  styleUrl: './deploy-strategy-dialog.component.scss'
})
export class DeployStrategyDialogComponent implements OnInit, OnDestroy, OnChanges {
  @Input() strategy!: Strategy;
  @Input() visible = false;
  @Output() visibleChange = new EventEmitter<boolean>();
  @Output() deployed = new EventEmitter<DeployConfig>();

  private auth = inject(Auth);
  private brokerService = inject(BrokerService);
  private strategyService = inject(StrategyService);

  currentStep = 1;
  totalSteps = 3;
  isDeploying = false;

  brokerAccounts: BrokerAccount[] = [];
  loadingBrokers = true;
  selectedBroker: BrokerAccount | null = null;
  multiplier = 1;

  readonly MULTIPLIER_OPTIONS = [1, 2, 3, 5, 10];

  // ── Per-stock strategies (VWAP Intraday): a cash amount per stock ──
  readonly MAX_STOCK_AMOUNT = 10_000_000;
  /** Starting amount per stock (raised to the stock's minimum when that is higher). */
  readonly DEFAULT_STOCK_AMOUNT = 5_000;
  stockAmounts: Record<string, number> = {};
  monthBasis: Record<string, StockMonthBasis> = {};
  minAmounts: Record<string, StockMinAmount> = {};
  loadingBasis = false;

  private sub?: Subscription;

  ngOnChanges(changes: SimpleChanges) {
    const ch = changes['strategy'];
    if (ch && !ch.firstChange && ch.previousValue?.id !== ch.currentValue?.id) {
      this.reset();
      this.loadMonthBasis();
    }
  }

  ngOnInit() {
    this.reset();
    this.loadMonthBasis();
    const user = this.auth.currentUser;
    if (user) {
      this.sub = this.brokerService.getUserBrokerAccounts(user.uid).subscribe((accounts: BrokerAccount[]) => {
        const allowed = this.strategy?.supportedBrokers?.length
          ? this.strategy.supportedBrokers
          : (this.strategy?.broker ? [this.strategy.broker] : null);
        this.brokerAccounts = accounts.filter((a: BrokerAccount) =>
          a.isConnected && (!allowed || allowed.includes(a.broker)));
        if (this.strategy?.broker) {
          const matching = this.brokerAccounts.find((a: BrokerAccount) => a.broker === this.strategy.broker);
          if (matching) {
            this.selectedBroker = matching;
          }
        }
        this.loadingBrokers = false;
      });
    } else {
      this.loadingBrokers = false;
    }
  }

  ngOnDestroy() { this.sub?.unsubscribe(); }

  reset() {
    this.currentStep = 1;
    this.selectedBroker = null;
    this.multiplier = 1;
    this.isDeploying = false;
    this.stockAmounts = {};
    for (const st of this.strategy?.stocks ?? []) {
      this.stockAmounts[st.symbol] = Math.max(this.DEFAULT_STOCK_AMOUNT, this.minAmount(st.symbol) ?? 0);
    }
  }

  /** Per-stock strategies: this month's first-day opens (to preview quantities) and each stock's
   *  minimum amount (previous close ÷ leverage). */
  private async loadMonthBasis() {
    this.monthBasis = {};
    this.minAmounts = {};
    if (!this.perStock) return;
    this.loadingBasis = true;
    const [basis, mins] = await Promise.all([this.strategyService.getVwapMonthBasis(), this.strategyService.getVwapMinAmounts()]);
    this.monthBasis = basis;
    this.minAmounts = mins;
    // Lift the starting amounts that are now known to be below a stock's minimum.
    for (const st of this.strategy?.stocks ?? []) {
      const min = this.minAmount(st.symbol);
      const cur = this.stockAmounts[st.symbol] || 0;
      if (min && cur > 0 && cur < min) this.stockAmounts[st.symbol] = min;
    }
    this.loadingBasis = false;
  }

  get perStock(): boolean {
    return !!this.strategy?.perStockMultiplier && !!this.strategy?.stocks?.length;
  }

  get capitalPerStock(): number {
    return this.strategy?.capitalPerStock || 0;
  }

  get leverage(): number {
    return this.strategy?.leverage || 1;
  }

  get totalStockAmount(): number {
    return Object.values(this.stockAmounts).reduce((a, v) => a + (v || 0), 0);
  }

  get selectedStockCount(): number {
    return Object.values(this.stockAmounts).filter(v => (v || 0) > 0).length;
  }

  setStockAmount(symbol: string, value: any) {
    const n = Math.round(Number(value));
    this.stockAmounts[symbol] = Number.isFinite(n) ? Math.min(Math.max(n, 0), this.MAX_STOCK_AMOUNT) : 0;
  }

  /** Least cash for this stock: previous close ÷ leverage (null when unknown — not enforced then). */
  minAmount(symbol: string): number | null {
    const m = this.minAmounts?.[symbol]?.minAmount;
    return m && m > 0 ? m : null;
  }

  /** An amount is set but below the stock's minimum. */
  belowMin(symbol: string): boolean {
    const a = this.stockAmounts[symbol] || 0;
    const min = this.minAmount(symbol);
    return a > 0 && !!min && a < min;
  }

  /** Shares this stock would trade this month for its amount (null until the basis is known). */
  stockQty(symbol: string): number | null {
    const open = this.monthBasis?.[symbol]?.open;
    const a = this.stockAmounts[symbol] || 0;
    if (!open || open <= 0) return null;
    return Math.floor((a * this.leverage) / open + 1e-9);
  }

  /** An amount is set but buys no shares at this month's sizing price. */
  noShares(symbol: string): boolean {
    return (this.stockAmounts[symbol] || 0) > 0 && this.stockQty(symbol) === 0;
  }

  /** Amount needed for one share at this month's sizing price (shown when noShares). */
  monthMin(symbol: string): number {
    const open = this.monthBasis?.[symbol]?.open || 0;
    return Math.ceil(open / this.leverage);
  }

  get stockAmountsValid(): boolean {
    const stocks = this.strategy?.stocks ?? [];
    return this.totalStockAmount > 0 && !stocks.some(st => this.belowMin(st.symbol) || this.noShares(st.symbol));
  }

  get unitLabel(): string {
    return this.strategy?.lotUnitLabel || 'units';
  }

  /** Exchange lots per 1x (Crude 12.26 trades 2 lots per 1x). */
  get lotsPerMultiple(): number {
    return Math.max(1, Number(this.strategy?.lotsPerMultiple) || 1);
  }

  get supportedBrokerLabel(): string {
    const names: Record<string, string> = { upstox: 'Upstox', jainam: 'Jainam', kotak: 'Kotak Neo', delta: 'Delta Exchange' };
    const list = this.strategy?.supportedBrokers ?? (this.strategy?.broker ? [this.strategy.broker] : []);
    return list.map(b => names[b] ?? b).join(', ');
  }

  get hasConnectedBrokers(): boolean {
    return this.brokerAccounts.length > 0;
  }

  get deployedCapital(): number {
    if (this.perStock) return this.totalStockAmount;
    return this.multiplier * (this.strategy?.minimumAmount || 0);
  }

  get canGoNext(): boolean {
    if (this.currentStep === 1) return !!this.selectedBroker;
    if (this.currentStep === 2) return this.perStock ? this.stockAmountsValid : this.multiplier >= 1;
    return true;
  }

  validateAmount() { /* no-op — multiplier is always valid */ }


  next() {
    if (!this.canGoNext) return;
    if (this.currentStep < this.totalSteps) this.currentStep++;
  }

  prev() {
    if (this.currentStep > 1) this.currentStep--;
  }

  async confirm() {
    // Re-entrancy guard: a deployment creates a userStrategy that trades real money,
    // so a second click must never emit a second `deployed`.
    if (this.isDeploying || !this.selectedBroker || !this.strategy) return;
    if (this.perStock && !this.stockAmountsValid) return;
    this.isDeploying = true;
    await new Promise(r => setTimeout(r, 1200));

    this.deployed.emit({
      strategy: this.strategy,
      brokerAccountId: this.selectedBroker.id,
      brokerName: this.selectedBroker.broker,
      brokerDisplayName: this.selectedBroker.displayName,
      multiplier: this.perStock ? 1 : this.multiplier,
      deployedAmount: this.deployedCapital,
      strategyCode: this.strategy.strategyCode,
      ...(this.perStock ? { stockAmounts: { ...this.stockAmounts } } : {}),
    });

    this.isDeploying = false;
    this.close();
  }

  close() {
    this.reset();
    this.visibleChange.emit(false);
  }

  selectBroker(account: BrokerAccount) {
    this.selectedBroker = account;
  }

  setMultiplier(value: number) {
    this.multiplier = value;
  }

  formatMoney(value: number): string {
    return fmtMoney(value, this.strategy?.currency);
  }
}
