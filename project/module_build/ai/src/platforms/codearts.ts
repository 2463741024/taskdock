import { createHash, createHmac } from 'node:crypto';
import { PlatformError } from '../errors.js';
import { business, platformFetch } from '../http.js';
import { beijingDay, numeric } from '../time.js';
import type { CheckinState, ClaimResult, Credential, Identity, PlatformAdapter, Quota } from './types.js';

const SNAP = 'https://snap-access.cn-north-4.myhuaweicloud.com';
const STS = 'https://sts.cn-north-4.myhuaweicloud.com';

const sha256 = (s: string) => createHash('sha256').update(s).digest('hex');
const encode = (s: string) => encodeURIComponent(s).replace(/[!'()*]/g, (x) => '%' + x.charCodeAt(0).toString(16).toUpperCase());

/** 华为云 SDK-HMAC-SHA256 规范化请求签名（仅 agent/IDE 档位）。 */
export function signCodearts(cred: Credential, url: string, method: string, body = '', now = new Date()): Record<string, string> {
  const key = cred.codearts;
  if (!key?.accessKey || !key.secretKey) throw new PlatformError('AUTH_EXPIRED', '码道授权不完整，请重新导入 AK/SK');
  const u = new URL(url);
  const headers: Record<string, string> = {
    'content-type': 'application/json',
    host: u.host,
    'x-sdk-date': now.toISOString().replace(/[-:]|\.\d{3}/g, ''),
    'app-id': 'CodeAgent3.0',
    'agent-type': 'PromptCenter',
    'plugin-name': 'codemate_vscode',
    'plugin-version': '26.9.902',
    'ide-name': 'VSCode',
    'ide-version': '26.9.902',
    'x-ot-client-type': 'IDE',
  };
  if (key.securityToken) headers['x-security-token'] = key.securityToken;
  const names = Object.keys(headers).sort();
  let uri = u.pathname.split('/').map((x) => encode(decodeURIComponent(x))).join('/');
  if (!uri.endsWith('/')) uri += '/';
  const query = [...u.searchParams.entries()]
    .sort(([a, av], [b, bv]) => (a < b ? -1 : a > b ? 1 : av < bv ? -1 : av > bv ? 1 : 0))
    .map(([k, v]) => `${encode(k)}=${encode(v)}`)
    .join('&');
  const canonical = [method, uri, query, names.map((k) => k + ':' + headers[k].trim() + '\n').join(''), names.join(';'), sha256(body)].join('\n');
  const signature = createHmac('sha256', key.secretKey).update(['SDK-HMAC-SHA256', headers['x-sdk-date'], sha256(canonical)].join('\n')).digest('hex');
  return { ...headers, Authorization: `SDK-HMAC-SHA256 Access=${key.accessKey}, SignedHeaders=${names.join(';')}, Signature=${signature}` };
}

async function request(cred: Credential, path: string, method: 'GET' | 'POST' = 'GET', data?: unknown, identity = false): Promise<any> {
  const url = (identity ? STS : SNAP) + path;
  const body = data ? JSON.stringify(data) : '';
  return business(
    await platformFetch(url, {
      method,
      headers: signCodearts(cred, url, method, body),
      ...(data ? { body } : {}),
    }),
  );
}

function daily(x: any): boolean {
  if (x?.type !== 'USER_LOGIN' || !x.campaignId) return false;
  if (x.extra?.triggerMode && x.extra.triggerMode !== 'MANUAL_CLAIM') return false;
  const start = Date.parse(x.extra?.startTime);
  const end = Date.parse(x.extra?.endTime);
  return !(Number.isFinite(start) && start > Date.now()) && !(Number.isFinite(end) && end <= Date.now());
}

const granted = (status: unknown) => ['CONFIRMED', 'CONSUMED'].includes(String(status));

async function state(cred: Credential): Promise<CheckinState> {
  const d = await request(cred, '/v1/ops/delivery?channel=IDE');
  if (!Array.isArray(d.items)) throw new PlatformError('FORMAT', '无法识别码道活动状态');
  const campaigns = d.items.filter(daily);
  return {
    checked: campaigns.length > 0 && campaigns.every((x: any) => granted(x.status)),
    claimable: campaigns.some((x: any) => x.status === 'ELIGIBLE' && x.claimable === true),
    campaigns,
  };
}

export const codeartsAdapter: PlatformAdapter = {
  id: 'codearts',
  variants: [{ id: 'agent', label: 'CodeArts Agent/IDE', onlineAuth: false, canClaim: true }],

  async verify(cred): Promise<Identity> {
    const d = await request(cred, '/v5/caller-identity', 'GET', undefined, true);
    const uid = d.user?.id ?? d.principal_id;
    if (typeof uid !== 'string' || !uid.trim()) throw new PlatformError('FORMAT', '码道未返回账号标识');
    if (uid !== cred.uid) throw new PlatformError('IDENTITY_MISMATCH', '码道 AK/SK 与账号身份不一致，请重新导入');
    return { uid, name: String(d.user?.name || '华为云码道'), expiresAt: cred.expiresAt ?? null };
  },

  checkinState: state,

  async claim(cred, st): Promise<ClaimResult> {
    if (st.checked) return { status: 'already', amount: null, message: '平台已确认此前领取；未重复领取或计入收入' };
    const day = beijingDay();
    const submitted = new Map<string, number | null>();
    const targets: string[] = [];
    for (const x of st.campaigns ?? []) {
      if (!daily(x)) continue;
      if (x.status === 'ELIGIBLE' && x.claimable === true && st.claimable) {
        const r = await request(cred, '/v1/ops/claim', 'POST', {
          campaignId: x.campaignId,
          channel: 'IDE',
          idempotentKey: sha256(`${cred.uid}:${day}:${x.campaignId}`),
        });
        const amount = numeric(r?.amount ?? r?.benefitAmount);
        submitted.set(String(x.campaignId), amount !== null && amount >= 0 ? amount : null);
      } else if (x.status !== 'CLAIMED') {
        continue;
      }
      targets.push(String(x.campaignId));
      await request(cred, '/v1/ops/confirm', 'POST', { campaignId: x.campaignId });
    }
    if (!targets.length) return { status: 'no-activity', amount: null, message: '当前没有可领取的每日活动，请检查积分套餐资格' };
    const after = await state(cred);
    const done = targets.every((id) => after.campaigns?.some((x: any) => String(x.campaignId) === id && granted(x.status)));
    if (done && after.claimable) return { status: 'already', amount: null, message: '已确认此前领取，仍有其他每日活动可领取' };
    const amounts = [...submitted].map(([id, receiptAmount]) => {
      if (receiptAmount !== null) return receiptAmount;
      const matches = after.campaigns?.filter((x: any) => String(x.campaignId) === id && granted(x.status)) ?? [];
      if (matches.length !== 1 || matches[0].benefitUnit !== 'CREDIT') return null;
      const value = numeric(matches[0].benefitAmount);
      return value !== null && value >= 0 ? value : null;
    });
    const amount = amounts.length && amounts.every((x) => x !== null) ? amounts.reduce((sum, x) => sum + (x ?? 0), 0) : null;
    if (!done) return { status: 'pending', amount: null, message: '领取已提交，尚待平台确认；下次仅核实并补确认' };
    return submitted.size
      ? { status: 'success', amount, message: amount === null ? '平台已确认领取成功，到账金额未知' : `平台已确认领取成功，到账 +${amount}` }
      : { status: 'already', amount: null, message: '已确认此前领取结果' };
  },

  async quota(cred): Promise<Quota> {
    const d = await request(cred, '/snap-manager/v1/statistics/plugin');
    if (!Array.isArray(d.metrics)) throw new PlatformError('FORMAT', '无法识别码道额度数据');
    const metric = d.metrics.find((x: any) => x.name === 'usageTotalPackageCredit');
    if (!metric) return { remaining: null, parts: [], sampledAt: new Date().toISOString() };
    const total = numeric(metric.package_credit_amount);
    const used = numeric(metric.package_credit_used);
    const remaining = numeric(metric.package_credit_remain) ?? (total !== null && used !== null ? Math.max(0, total - used) : null);
    if (remaining === null) throw new PlatformError('FORMAT', '码道未返回积分余额');
    return { remaining, parts: [], sampledAt: new Date().toISOString() };
  },
};