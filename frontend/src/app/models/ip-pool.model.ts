/** IP pool: dedicated static IPs the server can send a client's broker calls from (admin only). */

export type IpStatus = 'free' | 'assigned' | 'disabled';

export interface IpTest {
  ok: boolean;
  seenIp: string | null;
  error: string | null;
  at: string | null;
}

export interface IpPoolAccount {
  accountId: string;
  broker: string;
  label: string | null;
  userId: string;
  userName: string;
  live: boolean;
  connected: boolean;
}

export interface IpPoolEntry {
  id: string;
  publicIp: string;
  privateIp: string;
  allocationId: string | null;
  label: string | null;
  notes: string | null;
  status: IpStatus;
  assignedUid: string | null;
  assignedUserName: string | null;
  assignedAt: string | null;
  assignedBy: string | null;
  createdAt: string | null;
  lastTest: IpTest | null;
  brokerAccounts: IpPoolAccount[];
}

export interface IpConflict { broker: string; ip: string; userIds: string[]; users: string[]; }
export interface IpMismatch { accountId: string; userId: string; seenIp: string; expectedIp: string; label: string | null; }

export interface IpPoolUser { id: string; name: string; email?: string; live: boolean; ipEntryId: string | null; }

export interface IpPoolOverview {
  defaultIp: string | null;
  defaultAccounts: IpPoolAccount[];
  entries: IpPoolEntry[];
  users: IpPoolUser[];
  conflicts: IpConflict[];
  mismatches: IpMismatch[];
  summary: { total: number; free: number; assigned: number; disabled: number; problems: number };
}

export interface UserStaticIp {
  dedicated: boolean;
  entry: IpPoolEntry | null;
  defaultIp: string | null;
}
