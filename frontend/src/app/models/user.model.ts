export interface TradzoUser {
  uid: string;
  username: string;
  email: string;
  photoURL: string | null;
  isSuperUser: boolean;
  isAdmin: boolean;
  createdAt: any;
  updatedAt?: any;
  deployedStrategyIds?: string[];
  brokerConnected?: boolean;
  paperTrading?: boolean;
  /** Public IP this user's broker calls leave from (set by the backend from the IP pool). */
  egressIp?: string | null;
  /** True when it is the user's own dedicated IP; false = the server's shared IP. */
  egressIpDedicated?: boolean;
}

