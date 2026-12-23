import { createHash } from 'node:crypto';
import { z } from 'zod';
import { PlatformError } from '../errors.js';
import { platformFetch } from '../http.js';
import { decodeJwt } from '../jwt.js';
import { beijingDay, numeric } from '../time.js';
import type { CheckinState, ClaimResult, Credential, Identity, JournalStore, PlatformAdapter, Quota, QuotaPart } from './types.js';

const ORIGIN = 'https://zcode.z.ai';
const IDENTITY_URL = 'https://bigmodel.cn/api/biz/customer/getCustomerInfo';

const idStr = z.string().min(1).max(256);
const entitlementSchema = z.object({
  entitlement_id: idStr,
  meter: z.literal('model_usage'),
  unit_type: z.literal('token'),
  grant_units: z.number().finite().nonnegative(),
  period: z.literal('one_time'),
  effective_at: z.number().int().positive(),
});
const planSchema = z.object({
  plan_id: idStr,
  name: z.string().max(200).optional(),
  entitlements: z.array(entitlementSchema).min(1).max(32),
});

interface ZcodeEntry {
  key: string;
  planId: string;
  day: string;
  resolved: boolean;
  userPlanId?: string;
  submittedAt?: number;
  beforeUserPlanIds?: string[];
  beforeServerTime?: number;
}
interface ZcodeLog {
  version: 1;
  uid: string;
  entries: ZcodeEntry[];
}

const sha256 = (s: string) => createHash('sha256').update(s).digest('hex');
const entitlementKey = (planId: string, pairs: [string, number][]) => sha256(JSON.stringify([planId, pairs.sort()]));

function session(cred: Credential): { oauthToken: string; deviceMid: string; version: string } {
  if (cred.provider !== 'zcode' || typeof cred.token !== 'string' || !cred.token) {
    throw new PlatformError('IDENTITY_MISMATCH', 'ZCode 授权入口不匹配');
  }
  const s = cred.zcode;
  if (!s?.oauthToken || !s.deviceMid || !/^\d+\.\d+\.\d+(?:\.\d+)?$/.test(s.version ?? '')) {
    throw new PlatformError('FORMAT', 'ZCode 会话缺少 oauthToken/deviceMid/version，请重新导入');
  }
  if (cred.expiresAt && Date.parse(cred.expiresAt) <= Date.now()) {
    throw new PlatformError('AUTH_EXPIRED', 'ZCode 授权已过期，请在官方客户端重新登录后导入');
  }
  const payload = decodeJwt(cred.token);
  const jwtUid = payload?.user_id ?? payload?.sub;
  if (jwtUid !== undefined && jwtUid !== null && String(jwtUid) !== cred.uid) {
    throw new PlatformError('IDENTITY_MISMATCH', 'ZCode 业务授权与登录身份不一致，请重新导入');
  }
  return s;
}

function envelope(raw: any): any {
  if (raw?.code !== 0 || !raw.data || typeof raw.data !== 'object') {
    throw new PlatformError('FORMAT', 'ZCode 活动响应未通过验证，请在官方客户端核实');
  }
  return raw.data;
}

async function zRequest(cred: Credential, path: string, body?: unknown): Promise<any> {
  const s = session(cred);
  return platformFetch(ORIGIN + path, {
    method: body === undefined ? 'GET' : 'POST',
    headers: {
      Authorization: `Bearer ${cred.token}`,
      'Content-Type': 'application/json',
      'X-Device-Mid': s.deviceMid,
      'X-ZCode-App-Version': s.version,
      'X-Platform': 'windows',
      'X-Client-Language': 'zh-CN',
    },
    ...(body === undefined ? {} : { body: JSON.stringify(body) }),
  });
}

async function verify(cred: Credential): Promise<Identity> {
  const s = session(cred);
  const raw = await platformFetch(IDENTITY_URL, { headers: { Authorization: s.oauthToken, 'Content-Type': 'application/json' } });
  if (![0, 200, '0', '200'].includes(raw?.code) || raw.data?.customerNumber !== cred.uid) {
    throw new PlatformError('IDENTITY_MISMATCH', 'ZCode 国内身份查询不匹配，请在官方客户端重新登录');
  }
  const exp = decodeJwt(cred.token)?.exp;
  return {
    uid: cred.uid,
    name: cred.name ?? raw.data?.customerName ?? null,
    expiresAt: typeof exp === 'number' ? new Date(exp * 1000).toISOString() : cred.expiresAt ?? null,
  };
}

async function balance(cred: Credential): Promise<any> {
  const data = envelope(await zRequest(cred, '/api/v1/zcode-plan/billing/balance?app_version=' + session(cred).version));
  if (!Array.isArray(data.plans) || !Array.isArray(data.balances)) throw new PlatformError('FORMAT', 'ZCode 额度格式无法确认');
  return data;
}

function parsePlans(preview: any, marketing: any, now = Date.now()): { plans: any[]; requiresManual: boolean } {
  const p = envelope(preview);
  const m = envelope(marketing);
  if (!Array.isArray(p.plans) || !Array.isArray(m.deliveries)) throw new PlatformError('FORMAT', 'ZCode 活动列表无法识别');
  const plans = new Map<string, any>();
  let requiresManual = false;
  const marketingIds = new Set<string>();
  const walk = (node: any, depth = 0): void => {
    if (depth > 10 || !node || typeof node !== 'object') return;
    if (node.type === 'claim_zcode_plan' && typeof node.args?.plan_id === 'string') marketingIds.add(node.args.plan_id);
    for (const value of Object.values(node).slice(0, 64)) walk(value, depth + 1);
  };
  m.deliveries.slice(0, 100).forEach((d: any) => walk(d));
  for (const raw of p.plans.slice(0, 100)) {
    const parsed = planSchema.safeParse(raw);
    if (
      !parsed.success ||
      ['price', 'amount', 'payment', 'subscription', 'invitation_code', 'conditions'].some((k) => raw[k] != null) ||
      raw.requires_captcha === true ||
      raw.claimable === false
    ) {
      requiresManual = true;
      continue;
    }
    const plan = parsed.data;
    if (plan.entitlements.some((e) => e.effective_at * 1000 > now) || new Set(plan.entitlements.map((e) => e.entitlement_id)).size !== plan.entitlements.length) {
      requiresManual = true;
      continue;
    }
    const key = entitlementKey(plan.plan_id, plan.entitlements.map((e) => [e.entitlement_id, e.effective_at] as [string, number]));
    const previous = plans.get(plan.plan_id);
    if (previous && previous.key !== key) throw new PlatformError('FORMAT', 'ZCode 活动周期冲突，已停止领取');
    plans.set(plan.plan_id, { ...plan, key });
  }
  if ([...marketingIds].some((id) => !plans.has(id))) requiresManual = true;
  return { plans: [...plans.values()], requiresManual };
}

async function discover(cred: Credential): Promise<{ plans: any[]; requiresManual: boolean }> {
  await verify(cred);
  const preview = await zRequest(cred, '/api/v1/zcode-plan/billing/preview?platform=windows&app_version=' + session(cred).version);
  const marketing = await zRequest(cred, '/api/v1/marketing/touch?seq=0');
  return parsePlans(preview, marketing);
}

function correlateGrant(plans: any[], entry: ZcodeEntry): string | null {
  const candidates = plans.filter((p) => {
    if (!p || typeof p !== 'object') return false;
    if (p.plan_id !== entry.planId || p.status !== 'active' || !idStr.safeParse(p.user_plan_id).success) return false;
    if (entry.beforeUserPlanIds?.includes(p.user_plan_id)) return false;
    if (entry.userPlanId) return p.user_plan_id === entry.userPlanId;
    if (!entry.submittedAt || !entry.beforeUserPlanIds) return false;
    const anchor = entry.beforeServerTime ?? entry.submittedAt / 1000;
    if (typeof p.starts_at !== 'number' || !Number.isFinite(p.starts_at) || p.starts_at < anchor - 5 || p.starts_at > anchor + 120) return false;
    if (!Array.isArray(p.entitlements) || !p.entitlements.length || p.entitlements.length > 32) return false;
    const pairs: [string, number][] = [];
    for (const e of p.entitlements) {
      if (!e || !idStr.safeParse(e.entitlement_id).success || !Number.isSafeInteger(e.effective_at) || e.effective_at <= 0) return false;
      pairs.push([e.entitlement_id, e.effective_at]);
    }
    if (new Set(pairs.map((x) => x[0])).size !== pairs.length) return false;
    return entitlementKey(p.plan_id, pairs) === entry.key;
  });
  return candidates.length === 1 ? String(candidates[0].user_plan_id) : null;
}

function readLog(journal: JournalStore, uid: string): ZcodeLog {
  const raw = journal.get();
  if (raw == null) return { version: 1, uid, entries: [] };
  if (raw.version !== 1 || raw.uid !== uid || !Array.isArray(raw.entries)) {
    throw new PlatformError('IDENTITY_MISMATCH', 'ZCode 提交记录身份不一致');
  }
  return raw as ZcodeLog;
}

export const zcodeAdapter: PlatformAdapter = {
  id: 'zcode',
  variants: [{ id: 'default', label: 'ZCode 智谱国内', onlineAuth: false, canClaim: true }],

  verify,

  async quota(cred): Promise<Quota> {
    await verify(cred);
    const data = await balance(cred);
    const parts: QuotaPart[] = [];
    for (const [i, b] of data.balances.slice(0, 32).entries()) {
      const valid = (v: unknown) => {
        const n = numeric(v);
        return n !== null && n >= 0 ? n : null;
      };
      const remaining = valid(b.remaining_units ?? b.available_units);
      if (remaining === null) continue;
      const end = valid(b.expires_at ?? b.period_end);
      parts.push({
        id: 'zcode-' + i,
        name: `${typeof b.show_name === 'string' ? b.show_name.slice(0, 70) : '活动额度'}（${b.unit_type === 'token' ? 'Token' : '单位待核实'}）`,
        total: valid(b.total_units),
        used: valid(b.used_units),
        remaining,
        expiresAt: end && end < 253402300799 ? new Date(end * 1000).toISOString() : null,
      });
    }
    return { remaining: null, parts, sampledAt: new Date().toISOString() };
  },

  async checkinState(cred): Promise<CheckinState> {
    const s = await discover(cred);
    return { checked: false, claimable: s.plans.length > 0, requiresManual: s.requiresManual };
  },

  async verifyPending(cred, journal) {
    const log = readLog(journal, cred.uid);
    if (!log.entries.length) return false;
    const current = await balance(cred);
    for (const entry of log.entries.filter((item) => !item.resolved)) {
      const matched = correlateGrant(current.plans, entry);
      if (matched) {
        entry.userPlanId = matched;
        entry.resolved = true;
        journal.save(log);
      }
    }
    return log.entries.every((entry) => entry.resolved);
  },

  async claim(cred, _st, journal): Promise<ClaimResult> {
    await verify(cred);
    let log = readLog(journal, cred.uid);
    const result = (status: ClaimResult['status'], message: string): ClaimResult => ({ status, message, amount: null });
    const currentBalance = await balance(cred);
    for (const entry of log.entries.filter((e) => !e.resolved)) {
      const matched = correlateGrant(currentBalance.plans, entry);
      if (matched) {
        entry.userPlanId = matched;
        entry.resolved = true;
        journal.save(log);
      }
    }
    if (log.entries.some((e) => !e.resolved)) return result('pending', 'ZCode 原领取结果待核实，本次未重复提交');

    const found = await discover(cred);
    let manual = found.requiresManual;
    let submitted = false;
    for (const plan of found.plans) {
      if (log.entries.some((e) => e.key === plan.key || e.planId === plan.plan_id) || currentBalance.plans.some((p: any) => p.plan_id === plan.plan_id)) continue;
      const config = envelope(await platformFetch(ORIGIN + '/api/v1/client/configs'));
      if (config.configs?.captcha?.enabled !== false) {
        manual = true;
        continue;
      }
      const latest = await discover(cred);
      if (!latest.plans.some((p: any) => p.key === plan.key)) {
        manual = true;
        continue;
      }
      const before = await balance(cred);
      if (before.plans.some((p: any) => p?.plan_id === plan.plan_id)) continue;
      const beforeUserPlanIds = before.plans.map((p: any) => p?.user_plan_id).filter((x: unknown) => typeof x === 'string' && x) as string[];
      if (new Set(beforeUserPlanIds).size !== beforeUserPlanIds.length) throw new PlatformError('FORMAT', 'ZCode 权益实例重复，已停止领取');
      const entry: ZcodeEntry = {
        key: plan.key,
        planId: plan.plan_id,
        day: beijingDay(),
        resolved: false,
        submittedAt: Date.now(),
        beforeUserPlanIds,
        ...(typeof before.server_time === 'number' && Number.isFinite(before.server_time) && before.server_time > 0 ? { beforeServerTime: before.server_time } : {}),
      };
      log = { ...log, entries: [...log.entries, entry] };
      journal.save(log);
      try {
        const receipt = envelope(await zRequest(cred, '/api/v1/zcode-plan/billing/claim', { plan_id: plan.plan_id }));
        if (receipt.plan?.plan_id === plan.plan_id && typeof receipt.plan.user_plan_id === 'string' && receipt.plan.user_plan_id) {
          entry.userPlanId = receipt.plan.user_plan_id;
          journal.save(log);
        }
        const after = await balance(cred);
        if (!entry.userPlanId || !correlateGrant(after.plans, entry)) return result('pending', 'ZCode 领取已提交，等待官方权益确认');
        entry.resolved = true;
        journal.save(log);
        submitted = true;
      } catch {
        return result('pending', 'ZCode 领取回执未确认，请在官方客户端核实；不自动重试');
      }
    }
    if (submitted) return result('success', manual ? 'ZCode 已确认部分活动权益，另有活动需官方处理；金额未知' : 'ZCode 已确认活动权益，金额未知');
    if (manual) return result('needs-action', 'ZCode 活动条件或验证码需在官方客户端处理');
    return result(found.plans.length ? 'already' : 'no-activity', found.plans.length ? 'ZCode 已处理所发现的活动，未重复领取' : '未发现可领取活动，不代表官方客户端没有活动');
  },
};
