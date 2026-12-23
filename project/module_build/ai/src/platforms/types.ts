export type ProviderId = 'qoder' | 'zcode' | 'minimax' | 'trae' | 'workbuddy' | 'codearts';

/** 落盘前整体信封加密的凭据对象。 */
export interface Credential {
  provider: ProviderId;
  variant: string;
  uid: string;
  name?: string | null;
  token: string;
  refreshToken?: string | null;
  expiresAt?: string | null;
  domain?: string | null;
  enterpriseId?: string | null;
  deviceId?: string | null;
  zcode?: { oauthToken: string; deviceMid: string; version: string };
  codearts?: { accessKey: string; secretKey: string; securityToken?: string | null };
}

export interface Identity {
  uid: string;
  name: string | null;
  expiresAt: string | null;
}

export interface QuotaPart {
  id: string;
  name: string;
  total: number | null;
  used: number | null;
  remaining: number;
  expiresAt: string | null;
}

export interface Quota {
  remaining: number | null;
  parts: QuotaPart[];
  sampledAt: string;
  checkinIncome?: { day: string; amount: number };
  checkinGrants?: { day: string; amount: number }[];
}

export interface CheckinState {
  checked: boolean;
  claimable: boolean;
  requiresManual?: boolean;
  rewardAmount?: number | null;
  campaigns?: any[];
  activeCampaignIds?: string[];
  confirmedCampaignIds?: string[];
}

export type ClaimStatus = 'success' | 'already' | 'pending' | 'failed' | 'no-activity' | 'needs-action';

export interface ClaimResult {
  status: ClaimStatus;
  amount: number | null;
  message: string;
}

/** 绑定到 checkin_journal.detail_json 的平台自定义持久状态。 */
export interface JournalStore {
  get(): any;
  save(v: unknown): void;
}

export interface VariantMeta {
  id: string;
  label: string;
  onlineAuth: boolean;
  canClaim: boolean;
}

export interface PlatformAdapter {
  id: ProviderId;
  variants: VariantMeta[];
  verify(cred: Credential): Promise<Identity>;
  quota(cred: Credential): Promise<Quota>;
  checkinState?(cred: Credential): Promise<CheckinState>;
  claim?(cred: Credential, state: CheckinState, journal: JournalStore): Promise<ClaimResult>;
  verifyPending?(cred: Credential, journal: JournalStore): Promise<boolean>;
  refresh?(cred: Credential): Promise<Credential>;
  authStart?(variant: string): Promise<{ url: string; data: unknown }>;
  authPoll?(data: unknown): Promise<Credential | null>;
}
