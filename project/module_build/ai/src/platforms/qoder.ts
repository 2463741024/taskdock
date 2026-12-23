import crypto from 'node:crypto';
import { PlatformError } from '../errors.js';
import { assertAuthPageUrl, business, platformFetch, platformResponse } from '../http.js';
import { decodeJwt } from '../jwt.js';
import { iso, numeric } from '../time.js';
import type { Credential, Identity, PlatformAdapter, Quota, QuotaPart } from './types.js';

const base = (variant: string) => (variant === 'intl' ? 'https://openapi.qoder.sh' : 'https://openapi.qoder.com.cn');

function headers(cred: Credential): Record<string, string> {
  return {
    'Content-Type': 'application/json',
    Authorization: `Bearer ${cred.token}`,
    'Cosy-ClientType': '10',
    Accept: 'application/json',
    'User-Agent': 'Qoder',
  };
}

async function userinfo(cred: Credential): Promise<any> {
  return business(await platformFetch(`${base(cred.variant)}/api/v1/userinfo`, { headers: headers(cred) }));
}

async function serverIdentity(cred: Credential): Promise<Identity> {
  const user = await userinfo(cred);
  const uid = String(user.id ?? user.userId ?? user.uid ?? '');
  if (!uid) throw new PlatformError('FORMAT', 'Qoder 未返回账号标识');
  const jwt = decodeJwt(cred.token);
  if (jwt?.sub !== undefined && String(jwt.sub) !== uid) {
    throw new PlatformError('IDENTITY_MISMATCH', 'Qoder 授权与账号不一致，请重新导入');
  }
  return {
    uid,
    name: typeof user.name === 'string' ? user.name : typeof user.nickname === 'string' ? user.nickname : null,
    expiresAt: typeof jwt?.exp === 'number' ? iso(jwt.exp) : cred.expiresAt ?? null,
  };
}

export const qoderAdapter: PlatformAdapter = {
  id: 'qoder',
  // Qoder 所有领取均需 Windows 设备证明（原版 ensureQoderDevice），容器内仅查询。
  variants: [
    { id: 'cn', label: 'Qoder 国内', onlineAuth: true, canClaim: false },
    { id: 'intl', label: 'Qoder 国际', onlineAuth: false, canClaim: false },
  ],

  async verify(cred): Promise<Identity> {
    const identity = await serverIdentity(cred);
    if (identity.uid !== cred.uid) throw new PlatformError('IDENTITY_MISMATCH', 'Qoder 服务端账号身份不一致，请重新导入');
    return identity;
  },

  async quota(cred): Promise<Quota> {
    const d = business(await platformFetch(`${base(cred.variant)}/api/v2/quota/usage`, { method: 'GET', headers: headers(cred) }));
    const parts: QuotaPart[] = [];
    for (const [key, name] of [
      ['userQuota', '套餐额度'],
      ['addOnQuota', '附加额度'],
      ['orgResourcePackage', '组织资源包'],
    ] as const) {
      const p = d[key];
      if (!p) continue;
      const remaining = numeric(p.remaining);
      if (remaining === null) continue;
      parts.push({
        id: key,
        name,
        total: numeric(p.total),
        used: numeric(p.used),
        remaining,
        expiresAt: iso(p.expiresAt ?? d.expiresAt),
      });
    }
    const valid = parts.filter((p) => !p.expiresAt || Date.parse(p.expiresAt) > Date.now());
    return {
      remaining: valid.length ? valid.reduce((s, p) => s + p.remaining, 0) : null,
      parts: valid,
      sampledAt: new Date().toISOString(),
    };
  },

  async authStart(variant) {
    if (variant !== 'cn') throw new PlatformError('UNSUPPORTED', 'Qoder 国际版仅支持手动导入');
    const verifier = crypto.randomBytes(32).toString('base64url');
    const nonce = crypto.randomUUID();
    const challenge = crypto.createHash('sha256').update(verifier).digest('base64url');
    const url =
      'https://qoder.cn/device/selectAccounts?' +
      new URLSearchParams({ challenge, challenge_method: 'S256', nonce, machine_id: crypto.randomUUID() });
    assertAuthPageUrl(url);
    return { url, data: { verifier, nonce } };
  },

  async authPoll(data): Promise<Credential | null> {
    const { verifier, nonce } = data as { verifier: string; nonce: string };
    const url =
      'https://openapi.qoder.com.cn/api/v1/deviceToken/poll?' +
      new URLSearchParams({ nonce, verifier, challenge_method: 'S256' });
    const res = await platformResponse(url);
    if (res.status === 202 || res.status === 404) return null;
    if (!res.ok) throw new PlatformError('AUTH_EXPIRED', 'Qoder 授权未完成或已过期，请重新发起');
    const s: any = await res.json().catch(() => null);
    if (!s?.token) throw new PlatformError('FORMAT', 'Qoder 授权响应缺少令牌');
    const cred: Credential = { provider: 'qoder', variant: 'cn', uid: '', token: s.token };
    const identity = await serverIdentity(cred);
    if (s.user_id !== undefined && String(s.user_id) !== identity.uid) {
      throw new PlatformError('IDENTITY_MISMATCH', 'Qoder 授权身份不一致，请重新发起');
    }
    return {
      ...cred,
      uid: identity.uid,
      name: identity.name,
      expiresAt: s.expires_at ? iso(s.expires_at) : identity.expiresAt,
    };
  },
};