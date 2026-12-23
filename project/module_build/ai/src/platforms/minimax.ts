import crypto from 'node:crypto';
import { PlatformError } from '../errors.js';
import { assertAuthPageUrl, platformFetch, platformResponse } from '../http.js';
import { numeric } from '../time.js';
import type { CheckinState, ClaimResult, Credential, Identity, PlatformAdapter, Quota } from './types.js';

const AGENT = 'https://agent.minimax.cn';
const ACCOUNT = 'https://account.minimax.cn';
const SUFFIX = '?timezone_offset=28800&is_desktop=1&client=desktop';

function miniData(raw: any): any {
  if (raw?.base_resp?.status_code !== 0) {
    throw new PlatformError('BUSINESS_REJECTED', 'MiniMax 服务未确认操作，请检查授权或活动状态');
  }
  return raw;
}

async function call(cred: Credential, path: string, method = 'GET', body?: unknown): Promise<any> {
  return miniData(
    await platformFetch(AGENT + path, {
      method,
      headers: { Authorization: `Bearer ${cred.token}`, 'Content-Type': 'application/json' },
      ...(body !== undefined ? { body: JSON.stringify(body) } : {}),
    }),
  );
}

async function profile(token: string): Promise<{ uid: string; name: string }> {
  const d = await call({ token } as Credential, '/matrix/api/v1/user/profile');
  if (!d.user_id) throw new PlatformError('FORMAT', 'MiniMax 未返回账号标识');
  return { uid: String(d.user_id), name: String(d.user_name || 'MiniMax Code') };
}

async function state(cred: Credential): Promise<CheckinState> {
  const d = await call(cred, '/minimax-cloud/api/v1/signin/status' + SUFFIX);
  const today = d.data?.days?.find((day: any) => day.is_today === true);
  if (!today || ![1, 2, 3, 4].includes(today.status)) {
    throw new PlatformError('FORMAT', '无法识别 MiniMax 今日签到状态，已停止领取');
  }
  return { checked: today.status === 3, claimable: today.status === 2 };
}

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

async function form(path: string, fields: Record<string, string>): Promise<{ response: Response; data: any }> {
  const response = await platformResponse(ACCOUNT + path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
    body: new URLSearchParams(fields).toString(),
  });
  const data = await response.json().catch(() => null);
  return { response, data };
}

export const minimaxAdapter: PlatformAdapter = {
  id: 'minimax',
  variants: [{ id: 'default', label: 'MiniMax Code', onlineAuth: true, canClaim: true }],

  async verify(cred): Promise<Identity> {
    const p = await profile(cred.token);
    if (p.uid !== cred.uid) throw new PlatformError('IDENTITY_MISMATCH', 'MiniMax 服务端账号身份不一致，请重新导入');
    return { uid: p.uid, name: p.name, expiresAt: cred.expiresAt ?? null };
  },

  async quota(cred): Promise<Quota> {
    const d = await call(cred, '/matrix/api/v1/commerce/get_membership_info', 'POST', {});
    const remaining = numeric(d.op_credit_summary?.total_remaining_amount ?? d.total_remains_credit);
    if (remaining === null) throw new PlatformError('FORMAT', '无法识别 MiniMax 积分余额');
    return { remaining, parts: [], sampledAt: new Date().toISOString() };
  },

  checkinState: state,

  async claim(cred, st): Promise<ClaimResult> {
    if (st.checked) return { status: 'already', amount: null, message: '今日此前已领取' };
    if (!st.claimable) return { status: 'no-activity', amount: null, message: '当前暂无可领取活动' };
    const d = await call(cred, '/minimax-cloud/api/v1/signin/claim' + SUFFIX, 'POST');
    const result = d.data?.claim_result;
    if (result !== 1 && result !== 2) {
      return { status: 'pending', amount: null, message: '请求已提交，尚未获得明确领取结果' };
    }
    for (let i = 0; i < 3; i++) {
      if (i) await sleep(750);
      if ((await state(cred)).checked) {
        return {
          status: result === 2 ? 'already' : 'success',
          amount: result === 2 ? null : numeric(d.data?.points),
          message: result === 2 ? '今日此前已领取' : '平台已确认领取成功',
        };
      }
    }
    return { status: 'pending', amount: null, message: '领取已提交，等待平台确认；稍后可核实结果' };
  },

  async refresh(cred): Promise<Credential> {
    if (!cred.refreshToken) throw new PlatformError('AUTH_EXPIRED', 'MiniMax 授权已过期，请重新授权');
    const { response, data } = await form('/oauth2/token', {
      grant_type: 'refresh_token',
      refresh_token: cred.refreshToken,
      client_id: 'mcode-public',
      scope: 'agent.default',
      audience: 'agent-backend',
    });
    if (!response.ok || !data?.access_token) throw new PlatformError('AUTH_EXPIRED', 'MiniMax 授权已失效，请重新登录');
    return {
      ...cred,
      token: data.access_token,
      refreshToken: data.refresh_token || cred.refreshToken,
      expiresAt: new Date(Date.now() + (Number(data.expires_in) || 3600) * 1000).toISOString(),
    };
  },

  async authStart() {
    const verifier = crypto.randomBytes(32).toString('base64url');
    const { response, data } = await form('/oauth2/device/code', {
      client_id: 'mcode-public',
      scope: 'agent.default',
      audience: 'agent-backend',
      code_challenge: crypto.createHash('sha256').update(verifier).digest('base64url'),
      code_challenge_method: 'S256',
    });
    if (!response.ok || !data?.device_code || !data.verification_uri_complete) {
      throw new PlatformError('AUTH_EXPIRED', 'MiniMax 登录初始化失败，请稍后重试');
    }
    assertAuthPageUrl(data.verification_uri_complete);
    return {
      url: data.verification_uri_complete as string,
      data: {
        verifier,
        deviceCode: data.device_code,
        interval: Math.max(3000, (Number(data.interval) || 3) * 1000),
      },
    };
  },

  async authPoll(data): Promise<Credential | null> {
    const flow = data as { verifier: string; deviceCode: string; interval: number };
    const { response, data: d } = await form('/oauth2/token', {
      grant_type: 'urn:ietf:params:oauth:grant-type:device_code',
      client_id: 'mcode-public',
      device_code: flow.deviceCode,
      code_verifier: flow.verifier,
    });
    if (response.status === 400 && ['authorization_pending', 'slow_down'].includes(d?.error)) {
      if (d.error === 'slow_down') flow.interval += 5000;
      return null;
    }
    if (!response.ok || !d?.access_token) throw new PlatformError('AUTH_EXPIRED', 'MiniMax 授权失败或超时，请重新登录');
    const p = await profile(d.access_token);
    return {
      provider: 'minimax',
      variant: 'default',
      uid: p.uid,
      name: p.name,
      token: d.access_token,
      refreshToken: d.refresh_token ?? null,
      expiresAt: new Date(Date.now() + (Number(d.expires_in) || 3600) * 1000).toISOString(),
    };
  },
};