import { DeploymentState } from './strategy.model';
import { UserStaticIp } from './ip-pool.model';

export type AccountState = 'ready' | 'expired' | 'login_failed' | 'disconnected' | 'missing';

export interface AdminIssue {
  level: 'error' | 'warning' | 'info';
  scope: string;
  title: string;
  detail?: string;
  userId?: string;
  link?: 'events' | 'user' | 'market-data' | 'ip-pool';
}

export interface AdminDeploymentRow {
  id: string;
  userId: string;
  strategyId: string;
  strategyCode: string;
  strategyName: string;
  brokerAccountId: string;
  brokerName: string;
  deployedAmount: number;
  multiplier: number;
  stockMultipliers?: Record<string, number> | null;
  stockAmounts?: Record<string, number> | null;
  status: any;
  pausedByAdmin: boolean;
  lockedReason?: string | null;
  offAfterToday?: boolean;
  statusUpdatedAt?: string | null;
  state: DeploymentState;
  precheck: { type: string; message: string; severity: string; createdAt: string } | null;
  account: { label: string | null; state: AccountState; reason: string | null };
  tradesToday: number;
  pnlToday: number;
  noStocksSelected: boolean;
}

export interface AdminUserRow {
  id: string;
  username?: string;
  email?: string;
  isAdmin: boolean;
  live: boolean;
  hasUidField: boolean;
  accounts: { id: string; broker: string; label?: string; state: AccountState; reason: string | null }[];
  deployments: { id: string; strategyName: string; status: string; locked: boolean }[];
  pnlToday: number;
  lastActivityAt: string | null;
}

export interface AdminLogRow {
  id: string;
  type: string;
  message: string;
  severity: string;
  userId?: string | null;
  userName?: string | null;
  strategyName?: string | null;
  isPaper?: boolean;
  createdAt: string | null;
  metadata?: Record<string, any>;
  system?: boolean;
}

export interface MarketDataSource {
  id: string;
  name: string;
  type: 'analytics_token' | 'upstox_account';
  brokerAccountId?: string | null;
  enabled: boolean;
  priority: number;
  expiresAt: string | null;
  tokenTail?: string | null;
  lastCheckAt: string | null;
  lastOkAt: string | null;
  lastErrorAt: string | null;
  lastError: string | null;
  lastLatencyMs: number | null;
  healthy: boolean;
  active: boolean;
}

export interface ScheduleJob {
  id: string;
  next: string | null;
  last: { at: string; ok: boolean; missed: boolean; error: string | null; summary: string | null } | null;
}

export interface AdminOverview {
  now: string;
  today: string;
  globalPaper: boolean;
  marketData: { activeSourceId: string | null; usable: boolean; sources: MarketDataSource[] };
  kpis: {
    users: number; liveUsers: number; accounts: number; accountsReady: number;
    deployments: number; deploymentsOn: number; deploymentsPaused: number; deploymentsLocked: number;
    ordersPlaced: number; ordersFailed: number; entriesSkipped: number;
    openPositions: number; openLive: number; pnlLive: number; pnlPaper: number;
  };
  issues: AdminIssue[];
  users: AdminUserRow[];
  deployments: AdminDeploymentRow[];
  events: AdminLogRow[];
  schedule: { running: boolean; jobs: ScheduleJob[] };
}

export interface AdminUserDetail {
  user: { id: string; username?: string; email?: string; isAdmin: boolean; hasUidField: boolean; live: boolean;
          createdAt: string | null; modeChangedAt: string | null; modeChangedBy: string | null };
  accounts: (Record<string, any> & { id: string; broker: string; health: { state: AccountState; reason: string | null } })[];
  deployments: AdminDeploymentRow[];
  positions: Record<string, any>[];
  log: AdminLogRow[];
  /** Dedicated static IP (IP pool), or the shared default. Null if the pool couldn't be read. */
  staticIp: UserStaticIp | null;
}

export interface MarketDataAdmin {
  activeSourceId: string | null;
  usable: boolean;
  settings: { allowUserFallback: boolean };
  sources: MarketDataSource[];
  upstoxAccounts: { id: string; label: string; userId: string; state: AccountState; reason: string | null }[];
}
