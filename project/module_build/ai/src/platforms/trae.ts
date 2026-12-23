import { PlatformError } from '../errors.js';
import { business, platformFetch } from '../http.js';
import { decodeJwt } from '../jwt.js';
import { beijingDay, iso, numeric } from '../time.js';
import type { CheckinState, ClaimResult, Credential, Identity, PlatformAdapter, Quota, QuotaPart } from './types.js';

const BASE = 'https://api.trae.cn';

function assertIdentity(cred: Credential): void {
  if (!cred.deviceId) throw new PlatformError('IDENTITY_MISMATCH', '缺少 Trae 设备标识（x-device-id），请重新导入');
  const payload = decodeJwt(cred.token);
  const data = payload?.data as { id?: unknown } | undefined;
  const uid = data?.id;
  if (uid !== undefined && uid !== null && String(uid) !== cred.uid) {
    throw new PlatformError('IDENTITY_MISMATCH', '此账号的授权身份不一致，请重新登录该账号');
  }
}

async function request(cred: Credential, path: string, body: Record<string, unknown> = {}): Promise<any> {
  assertIdentity(cred);
  const raw = await platformFetch(BASE + path, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      Authorization: `Cloud-IDE-JWT ${cred.token}`,
      'x-device-id': cred.deviceId!,
      'x-user-region': 'CN',
      'x-lscbd-platform': 'windows',
      'User-Agent': 'Trae',
    },
    body: JSON.stringify({ req_source: 1, ...body }),
  });
  if (String(raw?.code) === '9074') {
    throw new PlatformError('BUSINESS_REJECTED', 'TRAE 暂时拒绝本次领取（9074），可能涉及设备或账号资格');
  }
  if (String(raw?.code) === '9095') {
    throw new PlatformError('BUSINESS_REJECTED', 'TRAE 提示当前设备今日已签到（9095），当前账号到账需核实');
  }
  return business(raw);
}

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

async function state(cred: Credential): Promise<CheckinState> {
  const d = await request(cred, '/trae/api/v2/ug/checkin_credits/status');
  const flag = d.checked_in ?? d.today_checked_in;
  if (typeof flag !== 'boolean' && flag !== 0 && flag !== 1) {
    throw new PlatformError('FORMAT', '无法识别 Trae 签到状态，已停止领取');
  }
  return { checked: !!flag, claimable: !flag, rewardAmount: numeric(d.credits) ?? numeric(d.extra_credits) };
}

export const traeAdapter: PlatformAdapter = {
  id: 'trae',
  variants: [{ id: 'default', label: 'Trae 国内', onlineAuth: false, canClaim: true }],

  async verify(cred): Promise<Identity> {
    assertIdentity(cred);
    await state(cred);
    const payload = decodeJwt(cred.token);
    const exp = typeof payload?.exp === 'number' ? iso(payload.exp) : cred.expiresAt ?? null;
    return { uid: cred.uid, name: cred.name ?? null, expiresAt: exp };
  },

  checkinState: state,

  async claim(cred, st): Promise<ClaimResult> {
    if (st.checked) return { status: 'already', amount: null, message: '本周期此前已领取' };
    if (!st.claimable) return { status: 'no-activity', amount: null, message: '当前暂无可领取活动' };
    let d: any;
    try {
      d = await request(cred, '/trae/api/v2/ug/checkin_credits/claim');
    } catch (e) {
      if (e instanceof PlatformError && e.message.includes('9095')) {
        return { status: 'pending', amount: null, message: 'TRAE 提示设备今日已签，到账需核实；不重复提交' };
      }
      throw e;
    }
    let amount = numeric(d.credits ?? d.credit ?? d.today_credit) ?? st.rewardAmount ?? null;
    if (amount !== null && amount < 0) amount = null;
    for (let i = 0; i < 3; i++) {
      if (i) await sleep(750);
      if ((await state(cred)).checked) {
        return { status: 'success', amount, message: amount === null ? '领取成功，到账金额自动核对中' : `领取成功，到账 +${amount}` };
      }
    }
    return { status: 'pending', amount: null, message: '领取已提交，后台将自动核实结果，不会重复提交' };
  },

  async quota(cred): Promise<Quota> {
    const d = await request(cred, '/trae/api/v2/pay/ide_user_ent_usage', { require_usage: true, req_source: 2 });
    const list = d.user_entitlement_pack_list;
    const day = beijingDay();
    const parts: QuotaPart[] = [];
    let checkinGrants: { day: string; amount: number }[] | undefined;
    let checkinIncome: { day: string; amount: number } | undefined;

    if (Array.isArray(list)) {
      const grants = list.filter((p: any) => {
        const b = p.entitlement_base_info ?? {};
        const extra = b.product_extra?.package_extra ?? {};
        const start = iso(b.start_time);
        const end = iso(p.expire_time ?? b.end_time);
        return (
          extra.package_source_type === 9 &&
          [p.group_name, p.display_desc, extra.package_name].some((n) => typeof n === 'string' && /签到|check.?in/i.test(n)) &&
          start && Date.parse(start) <= Date.now() &&
          (!end || Date.parse(end) > Date.now()) &&
          numeric(b.quota?.credits_limit) !== null && Number(b.quota.credits_limit) >= 0
        );
      });
      if (grants.length) {
        const daily = new Map<string, number>();
        for (const p of grants) {
          const grantDay = beijingDay(new Date(Date.parse(iso(p.entitlement_base_info.start_time)!)));
          daily.set(grantDay, (daily.get(grantDay) ?? 0) + Number(p.entitlement_base_info.quota.credits_limit));
        }
        checkinGrants = [...daily].map(([d2, amount]) => ({ day: d2, amount })).sort((a, b) => a.day.localeCompare(b.day));
        checkinIncome = checkinGrants.find((g) => g.day === day);
      }
      for (const p of list) {
        const b = p.entitlement_base_info ?? {};
        const total = numeric(b.quota?.credits_limit);
        const used = numeric(p.usage?.credits_amount);
        const remaining = total !== null && used !== null ? Math.max(0, total - used) : null;
        if (remaining === null) continue;
        parts.push({
          id: String(p.id ?? p.entitlement_pack_id ?? b.id ?? ''),
          name: String(p.group_name ?? p.display_desc ?? '积分包'),
          total,
          used,
          remaining,
          expiresAt: iso(p.expire_time ?? b.end_time),
        });
      }
    }
    const valid = parts.filter((p) => !p.expiresAt || Date.parse(p.expiresAt) > Date.now());
    const s = d.usage_summary;
    let remaining: number | null = null;
    if (s && numeric(s.total_amount) !== null && numeric(s.consumed_amount) !== null) {
      remaining = Math.max(0, Number(s.total_amount) - Number(s.consumed_amount));
    } else if (valid.length) {
      remaining = valid.reduce((sum, p) => sum + p.remaining, 0);
    }
    return {
      remaining,
      parts: valid,
      sampledAt: new Date().toISOString(),
      ...(checkinIncome ? { checkinIncome } : {}),
      ...(checkinGrants ? { checkinGrants } : {}),
    };
  },
};