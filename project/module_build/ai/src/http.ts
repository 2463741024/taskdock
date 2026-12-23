import { PlatformError } from './errors.js';

export const MAX_RESPONSE_BYTES = 1_000_000;

/** 出站 API 域名白名单（17 个，与原版一致，硬编码）。 */
export const API_HOSTS = new Set([
  'zcode.z.ai',
  'bigmodel.cn',
  'api.trae.cn',
  'api.trae.com.cn',
  'www.trae.cn',
  'www.codebuddy.cn',
  'www.workbuddy.cn',
  'www.workbuddy.ai',
  'www.codebuddy.ai',
  'workbuddy.cc',
  'copilot.tencent.com',
  'openapi.qoder.com.cn',
  'openapi.qoder.sh',
  'agent.minimax.cn',
  'account.minimax.cn',
  'snap-access.cn-north-4.myhuaweicloud.com',
  'sts.cn-north-4.myhuaweicloud.com',
]);

/** 授权页域名白名单（仅展示给用户的链接/二维码，服务端不抓取）。 */
export const AUTH_PAGE_HOSTS = new Set([
  'www.trae.cn',
  'qoder.cn',
  'www.codebuddy.cn',
  'www.workbuddy.cn',
  'copilot.tencent.com',
  'account.minimax.cn',
  'codearts.huaweicloud.com',
]);

export function assertAuthPageUrl(url: string): void {
  let u: URL;
  try {
    u = new URL(url);
  } catch {
    throw new PlatformError('HOST_NOT_ALLOWED', '授权页地址无效');
  }
  if (u.protocol !== 'https:' || u.username || u.password || u.port || !AUTH_PAGE_HOSTS.has(u.hostname)) {
    throw new PlatformError('HOST_NOT_ALLOWED', '授权页地址不在允许范围');
  }
}

function platformStatusError(status: number): PlatformError | null {
  if (status === 401) return new PlatformError('AUTH_EXPIRED', '授权已失效，请重新登录或导入');
  if (status === 429) return new PlatformError('RATE_LIMITED', '平台请求过于频繁，请稍后重试');
  if (status === 403) return new PlatformError('FORBIDDEN', '平台拒绝请求，请检查账号资格');
  return null;
}

async function requestPlatform(url: string, init: RequestInit, rejectKnownStatus = false): Promise<Response> {
  const u = new URL(url);
  if (u.protocol !== 'https:' || u.username || u.password || u.port || !API_HOSTS.has(u.hostname)) {
    throw new PlatformError('HOST_NOT_ALLOWED', '平台地址不在允许范围');
  }
  try {
    const response = await fetch(url, { ...init, redirect: 'error', signal: AbortSignal.timeout(15_000) });
    const statusError = rejectKnownStatus ? platformStatusError(response.status) : null;
    if (statusError) {
      void response.body?.cancel().catch(() => {});
      throw statusError;
    }
    if (!response.body) return response;
    const reader = response.body.getReader();
    const chunks: Uint8Array[] = [];
    let size = 0;
    try {
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        size += value.byteLength;
        if (size > MAX_RESPONSE_BYTES) {
          throw new PlatformError('FORMAT', '平台响应超过大小限制，请检查适配版本');
        }
        chunks.push(value);
      }
    } finally {
      try {
        await reader.cancel();
      } catch {
        // The original read failure remains the useful diagnostic.
      }
      reader.releaseLock();
    }
    const body = new Uint8Array(size);
    let offset = 0;
    for (const chunk of chunks) {
      body.set(chunk, offset);
      offset += chunk.byteLength;
    }
    return new Response(body, { status: response.status, statusText: response.statusText, headers: response.headers });
  } catch (error) {
    if (error instanceof PlatformError) throw error;
    throw new PlatformError('NETWORK', '网络异常，请稍后查询确认');
  }
}

export function platformResponse(url: string, init: RequestInit = {}): Promise<Response> {
  return requestPlatform(url, init);
}

export async function platformFetch(url: string, init: RequestInit = {}): Promise<any> {
  const res = await requestPlatform(url, init, true);
  let body: any;
  try {
    body = await res.json();
  } catch {
    throw new PlatformError('FORMAT', '平台返回格式无法识别，请检查适配版本');
  }
  if (!res.ok) throw new PlatformError('HTTP_ERROR', `平台返回 HTTP ${res.status}`);
  return body;
}

export function scope(body: any): any {
  return body?.data && typeof body.data === 'object' ? body.data : body;
}

export function business(body: any): any {
  if (body?.code !== undefined && ![0, '0', 200, '200'].includes(body.code)) {
    throw new PlatformError('BUSINESS_REJECTED', `平台业务返回异常（${String(body.code).slice(0, 16)}）`);
  }
  return scope(body);
}
