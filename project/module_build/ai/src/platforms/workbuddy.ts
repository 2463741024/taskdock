import { PlatformError } from '../errors.js';
import { assertAuthPageUrl, business, platformFetch } from '../http.js';
import { decodeJwt } from '../jwt.js';
import { iso, numeric } from '../time.js';
import type { CheckinState, ClaimResult, Credential, Identity, PlatformAdapter, Quota, QuotaPart } from './types.js';

const CN_DOMAINS = new Set(['www.codebuddy.cn', 'codebuddy.cn', 'www.workbuddy.cn', 'copilot.tencent.com']);
const CN_BASE_HOSTS = ['www.codebuddy.cn', 'www.workbuddy.cn', 'copilot.tencent.com'];
const INTL_HOSTS = new Set(['www.workbuddy.ai', 'www.codebuddy.ai', 'workbuddy.cc']);
const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

// ---------- 国内版 ----------

function cnHost(cred: Credential): string {
  return CN_BASE_HOSTS.includes(cred.domain ?? '') ? (cred.domain as string) : 'www.codebuddy.cn';
}

function cnIdentity(cred: Credential, allowExpired = false): void {
  if (!cred.token || !cred.uid || !CN_DOMAINS.has(cred.domain ?? 'www.codebuddy.cn')) {
    throw new PlatformError('IDENTITY_MISMATCH', 'WorkBuddy 国内版授权身份或区域不一致');
  }
  const payload = decodeJwt(cred.token);
  if (payload?.sub !== undefined && String(payload.sub) !== cred.uid) {
    throw new PlatformError('IDENTITY_MISMATCH', 'WorkBuddy 授权与账号不一致');
  }
  if (!allowExpired && cred.expiresAt && (!Number.isFinite(Date.parse(cred.expiresAt)) || Date.parse(cred.expiresAt) <= Date.now())) {
    throw new PlatformError('AUTH_EXPIRED', 'WorkBuddy 授权已过期，请重新授权');
  }
}

function cnHeaders(cred: Credential): Record<string, string> {
  return {
    'Content-Type': 'application/json',
    Authorization: `Bearer ${cred.token}`,
    'X-User-Id': cred.uid,
    'X-Domain': cred.domain ?? 'www.codebuddy.cn',
    'X-Product': 'SaaS',
    ...(cred.enterpriseId ? { 'X-Enterprise-Id': cred.enterpriseId, 'X-Tenant-Id': cred.enterpriseId } : {}),
  };
}

async function cnRequest(cred: Credential, path: string, method: 'GET' | 'POST' = 'POST'): Promise<any> {
  cnIdentity(cred);
  const raw = await platformFetch(`https://${cnHost(cred)}${path}`, {
    method,
    headers: cnHeaders(cred),
    ...(method === 'GET' ? {} : { body: '{}' }),
  });
  if ([12153, '12153'].includes(raw?.code)) throw new PlatformError('AUTH_EXPIRED', 'WorkBuddy 会话失效，请重新授权');
  return business(raw);
}

async function cnVerify(cred: Credential): Promise<Identity> {
  cnIdentity(cred);
  const raw = await platformFetch('https://www.codebuddy.cn/v2/plugin/login/account', {
    headers: { Authorization: `Bearer ${cred.token}`, 'X-User-Id': cred.uid, 'X-Domain': cred.domain ?? 'www.codebuddy.cn' },
  });
  if ([12153, '12153'].includes(raw?.code)) throw new PlatformError('AUTH_EXPIRED', 'WorkBuddy 会话失效，请重新授权');
  const acc = business(raw);
  if (String(acc?.uid ?? '') !== cred.uid) throw new PlatformError('IDENTITY_MISMATCH', 'WorkBuddy 服务端账号身份不一致，请重新授权');
  return { uid: cred.uid, name: acc.nickname ?? acc.name ?? cred.name ?? null, expiresAt: cred.expiresAt ?? null };
}

async function cnState(cred: Credential): Promise<CheckinState> {
  const d = await cnRequest(cred, '/v2/billing/meter/checkin-activity-status');
  if (d.active === false) return { checked: false, claimable: false };
  const flag = d.today_checked_in ?? d.checked_in;
  if (typeof flag !== 'boolean' && flag !== 0 && flag !== 1) {
    throw new PlatformError('FORMAT', '无法识别 WorkBuddy 签到状态，已停止领取');
  }
  return { checked: !!flag, claimable: !flag };
}

async function cnClaim(cred: Credential, st: CheckinState): Promise<ClaimResult> {
  if (st.checked) return { status: 'already', amount: null, message: '本周期此前已领取' };
  if (!st.claimable) return { status: 'no-activity', amount: null, message: '当前暂无可领取活动' };
  const d = await cnRequest(cred, '/v2/billing/meter/daily-checkin');
  let amount = numeric(d.credits ?? d.credit ?? d.today_credit);
  if (amount !== null && amount < 0) amount = null;
  for (let i = 0; i < 3; i++) {
    if (i) await sleep(750);
    if ((await cnState(cred)).checked) {
      return { status: 'success', amount, message: amount === null ? '领取成功，到账金额自动核对中' : `领取成功，到账 +${amount}` };
    }
  }
  return { status: 'pending', amount: null, message: '领取已提交，后台将自动核实结果，不会重复提交' };
}

function parseAccounts(list: any[]): { parts: QuotaPart[]; incomplete: boolean } {
  const parts: QuotaPart[] = [];
  let incomplete = false;
  for (const p of list) {
    if (!p || typeof p !== 'object' || Array.isArray(p)) {
      incomplete = true;
      continue;
    }
    const end = iso(p.CycleEndTime);
    const deduct = iso(p.DeductionEndTime);
    const recurring = !!(end && deduct && Date.parse(deduct) - Date.parse(end) > 2 * 86400000);
    const prefix = recurring ? 'CycleCapacity' : 'Capacity';
    const remaining = numeric(p[prefix + 'RemainPrecise'] ?? p[prefix + 'Remain']);
    const expiresAt = recurring ? end : deduct;
    if (expiresAt && Date.parse(expiresAt) <= Date.now()) continue;
    if (remaining === null || remaining < 0) {
      incomplete = true;
      continue;
    }
    const total = numeric(p[prefix + 'SizePrecise'] ?? p[prefix + 'Size']);
    const used = numeric(p[prefix + 'UsedPrecise'] ?? p[prefix + 'Used']);
    parts.push({
      id: String(p.AccountId ?? p.ResourceId ?? p.PackageId ?? `untracked:${parts.length}`),
      name: String(p.PackageName ?? p.SubProductName ?? '积分包').slice(0, 100),
      total: total !== null && total >= 0 ? total : null,
      used: used !== null && used >= 0 ? used : null,
      remaining,
      expiresAt,
    });
  }
  return { parts, incomplete };
}

async function cnQuota(cred: Credential): Promise<Quota> {
  const d = await cnRequest(cred, '/v2/billing/meter/get-user-resource');
  const list = d?.Response?.Data?.Accounts;
  if (!Array.isArray(list)) throw new PlatformError('FORMAT', '无法识别 WorkBuddy 额度数据');
  const { parts } = parseAccounts(list);
  return {
    remaining: parts.length ? parts.reduce((s, p) => s + p.remaining, 0) : null,
    parts,
    sampledAt: new Date().toISOString(),
  };
}

async function cnRefresh(cred: Credential): Promise<Credential> {
  cnIdentity(cred, true);
  if (!cred.refreshToken) throw new PlatformError('AUTH_EXPIRED', '请通过独立官方网页登录更新 WorkBuddy 授权');
  const raw = await platformFetch('https://copilot.tencent.com/v2/plugin/auth/token/refresh', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'X-Refresh-Token': cred.refreshToken,
      'X-Auth-Refresh-Source': 'workbuddy',
      ...(cred.enterpriseId ? { 'X-Enterprise-Id': cred.enterpriseId } : {}),
    },
    body: '{}',
  });
  const data = business(raw);
  if (typeof data.accessToken !== 'string' || !data.accessToken || typeof data.refreshToken !== 'string' || !data.refreshToken) {
    throw new PlatformError('AUTH_EXPIRED', 'WorkBuddy 续期回执不完整，请重新授权');
  }
  const exp = decodeJwt(data.accessToken)?.exp;
  const deadline =
    typeof exp === 'number' && Number.isFinite(exp)
      ? exp * 1000
      : typeof data.expiresIn === 'number' && Number.isFinite(data.expiresIn) && data.expiresIn > 0
        ? Date.now() + data.expiresIn * 1000
        : NaN;
  if (!Number.isFinite(deadline) || deadline <= Date.now() || deadline > 8640000000000000) {
    throw new PlatformError('AUTH_EXPIRED', 'WorkBuddy 续期有效期无法确认，请重新授权');
  }
  const next: Credential = {
    ...cred,
    token: data.accessToken,
    refreshToken: data.refreshToken,
    domain: data.domain ?? cred.domain,
    expiresAt: new Date(deadline).toISOString(),
  };
  cnIdentity(next);
  return next;
}

async function cnAuthStart(): Promise<{ url: string; data: unknown }> {
  const r = business(
    await platformFetch('https://www.codebuddy.cn/v2/plugin/auth/state?platform=WorkBuddy', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-No-Authorization': 'true', 'X-No-User-Id': 'true' },
      body: '{}',
    }),
  );
  if (!r.state || !r.authUrl) throw new PlatformError('FORMAT', '平台未返回授权页面');
  assertAuthPageUrl(r.authUrl);
  return { url: r.authUrl, data: { state: r.state } };
}

async function cnAuthPoll(data: unknown): Promise<Credential | null> {
  const state = (data as { state?: string })?.state;
  if (!state) throw new PlatformError('FORMAT', '授权会话缺少 state');
  const body = await platformFetch('https://www.codebuddy.cn/v2/plugin/auth/token?state=' + encodeURIComponent(state), {
    headers: { 'X-No-Authorization': 'true' },
  });
  if (body.code === 11217) return null;
  const s = business(body);
  if (!s.accessToken) throw new PlatformError('FORMAT', '授权响应缺少令牌');
  const p = decodeJwt(s.accessToken);
  const info = await platformFetch('https://www.codebuddy.cn/v2/plugin/login/account?state=' + encodeURIComponent(state), {
    headers: { Authorization: `Bearer ${s.accessToken}`, 'X-No-User-Id': 'true' },
  });
  if (info.code === 12151) return null;
  const acc = business(info);
  if (!acc.uid || (p?.sub && String(p.sub) !== String(acc.uid))) throw new PlatformError('IDENTITY_MISMATCH', '授权身份无法确认');
  return {
    provider: 'workbuddy',
    variant: 'default',
    uid: String(acc.uid),
    name: acc.nickname ?? acc.name ?? 'WorkBuddy 账号',
    token: s.accessToken,
    refreshToken: typeof s.refreshToken === 'string' ? s.refreshToken : null,
    expiresAt: typeof p?.exp === 'number' ? new Date(p.exp * 1000).toISOString() : null,
    domain: s.domain ?? 'www.codebuddy.cn',
    enterpriseId: acc.enterpriseId ?? null,
  };
}

// ---------- 国际版 ----------

function intlHost(cred: Credential): string {
  const claims = decodeJwt(cred.token);
  if (!claims) throw new PlatformError('FORMAT', 'WorkBuddy AI 令牌格式无法确认');
  let issuer: URL;
  try {
    issuer = new URL(String(claims.iss));
  } catch {
    throw new PlatformError('IDENTITY_MISMATCH', 'WorkBuddy AI 令牌区域无法确认');
  }
  const host = cred.domain ?? issuer.hostname;
  if (issuer.protocol !== 'https:' || issuer.port || !INTL_HOSTS.has(issuer.hostname) || !INTL_HOSTS.has(host) || String(claims.sub ?? '') !== cred.uid) {
    throw new PlatformError('IDENTITY_MISMATCH', 'WorkBuddy AI 授权身份或区域不一致');
  }
  if (typeof claims.exp !== 'number' || claims.exp * 1000 <= Date.now() || (cred.expiresAt != null && (!Number.isFinite(Date.parse(cred.expiresAt)) || Date.parse(cred.expiresAt) <= Date.now()))) {
    throw new PlatformError('AUTH_EXPIRED', 'WorkBuddy AI 授权已失效，请在国际版客户端重新登录后导入');
  }
  return host;
}

async function intlRequest(cred: Credential, path: string, method: 'GET' | 'POST' = 'POST'): Promise<any> {
  const host = intlHost(cred);
  const raw = await platformFetch(`https://${host}${path}`, {
    method,
    headers: {
      Authorization: `Bearer ${cred.token}`,
      'X-User-Id': cred.uid,
      'X-Domain': host,
      'X-Product': 'SaaS',
      'Content-Type': 'application/json',
      Accept: 'application/json',
      ...(cred.enterpriseId ? { 'X-Enterprise-Id': cred.enterpriseId, 'X-Tenant-Id': cred.enterpriseId } : {}),
    },
    ...(method === 'POST' ? { body: '{}' } : {}),
  });
  if (raw?.code !== 0 && raw?.code !== '0') {
    if ([401, '401', 40100, '40100'].includes(raw?.code)) throw new PlatformError('AUTH_EXPIRED', 'WorkBuddy AI 授权失效，请重新导入');
    if ([40901, '40901'].includes(raw?.code)) {
      throw new PlatformError('BUSINESS_REJECTED', 'WorkBuddy AI 需要先完成官方使用条件，请在客户端自行完成后核实');
    }
    throw new PlatformError('BUSINESS_REJECTED', 'WorkBuddy AI 未确认本次操作，请在官方客户端核对');
  }
  if (!raw.data || typeof raw.data !== 'object' || Array.isArray(raw.data)) {
    throw new PlatformError('FORMAT', 'WorkBuddy AI 返回数据无法识别');
  }
  return raw.data;
}

async function intlVerify(cred: Credential): Promise<Identity> {
  const acc = await intlRequest(cred, '/v2/plugin/login/account', 'GET');
  if (String(acc.uid ?? '') !== cred.uid) throw new PlatformError('IDENTITY_MISMATCH', 'WorkBuddy AI 官方身份与当前授权不一致');
  const exp = decodeJwt(cred.token)?.exp;
  return { uid: cred.uid, name: acc.nickname ?? acc.name ?? cred.name ?? null, expiresAt: typeof exp === 'number' ? new Date(exp * 1000).toISOString() : cred.expiresAt ?? null };
}

async function intlState(cred: Credential): Promise<CheckinState> {
  await intlVerify(cred);
  const d = await intlRequest(cred, '/billing/meter/checkin-activity-status');
  const flag = d.today_checked_in;
  if (typeof d.active !== 'boolean' || typeof flag !== 'boolean') {
    throw new PlatformError('FORMAT', 'WorkBuddy AI 签到状态不明确，已停止领取');
  }
  const requiresManual = !flag && (d.task_completed === false || d.eligible === false);
  return { checked: flag, claimable: d.active && !flag && !requiresManual, requiresManual };
}

async function intlClaim(cred: Credential, st: CheckinState): Promise<ClaimResult> {
  if (st.checked) return { status: 'already', amount: null, message: 'WorkBuddy AI 今日此前已领取，未新增收入' };
  if (st.requiresManual) return { status: 'needs-action', amount: null, message: '请在 WorkBuddy AI 官方客户端自行完成使用条件后核实' };
  if (!st.claimable) return { status: 'no-activity', amount: null, message: 'WorkBuddy AI 当前没有开放可领取的签到奖励' };
  try {
    const receipt = await intlRequest(cred, '/v2/billing/meter/daily-checkin');
    const after = await intlState(cred);
    if (!after.checked) return { status: 'pending', amount: null, message: 'WorkBuddy AI 领取已提交，到账尚未确认；后续仅核实' };
    const n = numeric(receipt.credits ?? receipt.reward ?? receipt.amount);
    const amount = n !== null && n >= 0 ? n : null;
    return { status: 'success', amount, message: amount === null ? 'WorkBuddy AI 已领取，金额未知' : `WorkBuddy AI 领取成功，到账 +${amount}` };
  } catch (e) {
    if (e instanceof PlatformError && ['AUTH_EXPIRED', 'IDENTITY_MISMATCH'].includes(e.code)) throw e;
    return {
      status: 'pending',
      amount: null,
      message:
        e instanceof PlatformError && e.code === 'BUSINESS_REJECTED'
          ? 'WorkBuddy AI 提示需完成使用条件，请自行在官方客户端完成；本次提交仅核实，不重发'
          : 'WorkBuddy AI 领取结果未确认，后续仅核实，不重复领取',
    };
  }
}

async function intlQuota(cred: Credential): Promise<Quota> {
  await intlVerify(cred);
  const d = await intlRequest(cred, '/v2/billing/meter/get-user-resource');
  const list = d.Response?.Data?.Accounts;
  if (!Array.isArray(list)) throw new PlatformError('FORMAT', 'WorkBuddy AI 额度数据无法识别');
  const { parts, incomplete } = parseAccounts(list);
  return {
    remaining: parts.length && !incomplete ? parts.reduce((s, p) => s + p.remaining, 0) : null,
    parts,
    sampledAt: new Date().toISOString(),
  };
}

// ---------- 适配器 ----------

export const workbuddyAdapter: PlatformAdapter = {
  id: 'workbuddy',
  variants: [
    { id: 'default', label: 'WorkBuddy 国内', onlineAuth: true, canClaim: true },
    { id: 'intl', label: 'WorkBuddy AI 国际', onlineAuth: false, canClaim: true },
  ],

  async verify(cred) {
    return cred.variant === 'intl' ? intlVerify(cred) : cnVerify(cred);
  },
  async quota(cred) {
    return cred.variant === 'intl' ? intlQuota(cred) : cnQuota(cred);
  },
  async checkinState(cred) {
    return cred.variant === 'intl' ? intlState(cred) : cnState(cred);
  },
  async claim(cred, st) {
    return cred.variant === 'intl' ? intlClaim(cred, st) : cnClaim(cred, st);
  },
  async refresh(cred) {
    if (cred.variant === 'intl') throw new PlatformError('UNSUPPORTED', 'WorkBuddy AI 不支持自动续期，请重新导入');
    return cnRefresh(cred);
  },
  async authStart(variant) {
    if (variant === 'intl') throw new PlatformError('UNSUPPORTED', 'WorkBuddy AI 仅支持手动导入');
    return cnAuthStart();
  },
  async authPoll(data) {
    return cnAuthPoll(data);
  },
};