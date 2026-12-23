import fs from 'node:fs';
import path from 'node:path';
import { randomUUID } from 'node:crypto';
import { DatabaseSync } from 'node:sqlite';
import zlib from 'node:zlib';
import { PlatformError } from './errors.js';
import { decodeJwt } from './jwt.js';
import { findVariant, getAdapter, getVariant } from './platforms/index.js';
import type { ClaimResult, Credential, ProviderId, Quota } from './platforms/types.js';
import { beijingDay } from './time.js';
import type { DailySummary, SummaryItem, SummaryTotals } from './summary.js';
import type { createVault } from './vault.js';

export interface Settings {
  checkinTime: string;
  jitterMinutes: number;
  catchup: boolean;
  refreshMinutes: number;
  // Legacy persisted settings remain readable; Python owns notification delivery.
  dailySummaryEmail: boolean;
  snapshotRetentionDays: number;
  auditRetentionDays: number;
  failureAlerts: boolean;
  quotaAlertBelow: number;
  autoBackup: boolean;
  backupKeep: number;
  backupIncludeKey: boolean;
}

export const DEFAULT_SETTINGS: Settings = {
  checkinTime: '11:00',
  jitterMinutes: 30,
  catchup: false,
  refreshMinutes: 60,
  dailySummaryEmail: false,
  snapshotRetentionDays: 180,
  auditRetentionDays: 90,
  failureAlerts: false,
  quotaAlertBelow: 0,
  autoBackup: true,
  backupKeep: 7,
  backupIncludeKey: false,
};

export interface AccountView {
  id: number;
  provider: ProviderId;
  variant: string;
  uid: string;
  name: string | null;
  autoEnabled: boolean;
  status: string;
  expiresAt: string | null;
  lastQuota: Quota | null;
  lastCheckinDay: string | null;
  failCount: number;
  nextRunAt: number | null;
  canClaim: boolean;
  supported: boolean;
  onlineAuth: boolean;
  createdAt: string;
  updatedAt: string;
}

interface ServiceDeps {
  db: DatabaseSync;
  vault: ReturnType<typeof createVault>;
  now?: () => number;
  dataDir?: string;
}

const aad = (c: { provider: string; variant: string; uid: string }) => `${c.provider}:${c.variant}:${c.uid}`;
const validClock = (value: unknown): value is string =>
  typeof value === 'string' && /^(?:[01]\d|2[0-3]):[0-5]\d$/.test(value) && value.length === 5;

/** 从导入字段构造凭据；uid 缺省时尝试从 JWT 推导（verify 会再做服务端交叉校验）。 */
export function buildCredential(provider: ProviderId, variant: string, fields: Record<string, any>): Credential {
  const token = typeof fields.token === 'string' ? fields.token.trim() : '';
  const jwt = token ? decodeJwt(token) : null;
  const jwtUid = jwt?.sub ?? jwt?.user_id ?? (jwt?.data as any)?.id;
  const uid = String(fields.uid ?? jwtUid ?? '').trim();
  const expiresAt =
    fields.expiresAt ?? (typeof jwt?.exp === 'number' ? new Date(jwt.exp * 1000).toISOString() : null);
  const base: Credential = {
    provider,
    variant,
    uid,
    name: fields.name ?? null,
    token,
    refreshToken: fields.refreshToken ?? null,
    expiresAt,
    domain: fields.domain ?? null,
    enterpriseId: fields.enterpriseId ?? null,
    deviceId: fields.deviceId ?? null,
  };
  if (provider === 'codearts') {
    if (!fields.accessKey || !fields.secretKey) throw new PlatformError('FORMAT', 'CodeArts 需要 AccessKey 与 SecretKey');
    base.token = '';
    base.codearts = { accessKey: String(fields.accessKey), secretKey: String(fields.secretKey), securityToken: fields.securityToken ?? null };
  }
  if (provider === 'zcode') {
    if (!fields.oauthToken || !fields.deviceMid || !fields.version) {
      throw new PlatformError('FORMAT', 'ZCode 需要 oauthToken、deviceMid 与客户端 version');
    }
    base.zcode = { oauthToken: String(fields.oauthToken), deviceMid: String(fields.deviceMid), version: String(fields.version) };
  }
  if (!base.uid) throw new PlatformError('FORMAT', '缺少账号标识（uid），请补充后重试');
  if (provider !== 'codearts' && !base.token) throw new PlatformError('FORMAT', '缺少访问令牌（token）');
  return base;
}

export function createService({ db, vault, now = Date.now, dataDir }: ServiceDeps) {
  const iso = () => new Date(now()).toISOString();

  /** 该平台档位是否支持自动领取（仅查询的档位不可开启自动签到）。 */
  const effectiveCanClaim = (provider: ProviderId, variant: string): boolean => getVariant(provider, variant).canClaim;

  const audit = (actor: string, action: string, accountId: number | null, detail?: unknown) => {
    db.prepare('INSERT INTO audit (at, actor, action, account_id, detail_json) VALUES (?, ?, ?, ?, ?)')
      .run(iso(), actor, action, accountId, detail === undefined ? null : JSON.stringify(detail));
  };

  const rowToView = (r: any): AccountView => {
    const meta = findVariant(r.provider, r.variant);
    return {
      id: r.id,
      provider: r.provider,
      variant: r.variant,
      uid: r.uid,
      name: r.name,
      autoEnabled: !!meta && !!r.auto_enabled,
      status: meta ? r.status : 'unsupported',
      expiresAt: r.expires_at,
      lastQuota: r.last_quota_json ? JSON.parse(r.last_quota_json) : null,
      lastCheckinDay: r.last_checkin_day,
      failCount: r.fail_count,
      nextRunAt: meta ? r.next_run_at : null,
      canClaim: meta?.canClaim ?? false,
      supported: !!meta,
      onlineAuth: meta?.onlineAuth ?? false,
      createdAt: r.created_at,
      updatedAt: r.updated_at,
    };
  };

  const getRow = (id: number): any => {
    const r = db.prepare('SELECT * FROM accounts WHERE id = ?').get(id);
    if (!r) throw new PlatformError('UNSUPPORTED', '账号不存在');
    return r;
  };

  const decrypt = (r: any): Credential => JSON.parse(vault.open(r.secret_enc, aad(r))) as Credential;

  const sealSave = (cred: Credential, r: any) => {
    db.prepare('UPDATE accounts SET secret_enc = ?, name = ?, expires_at = ?, updated_at = ? WHERE id = ?')
      .run(vault.seal(JSON.stringify(cred), aad(cred)), cred.name ?? r.name, cred.expiresAt ?? null, iso(), r.id);
  };

  // ---------- 设置 ----------
  const getSettings = (): Settings => {
    const row = db.prepare('SELECT value_json FROM settings WHERE key = ?').get('scheduler') as { value_json: string } | undefined;
    const settings = { ...DEFAULT_SETTINGS, ...(row ? JSON.parse(row.value_json) : {}) };
    if (!validClock(settings.checkinTime)) settings.checkinTime = DEFAULT_SETTINGS.checkinTime;
    return settings;
  };
  const updateSettings = (patch: Partial<Settings>, actor: string): Settings => {
    const next = { ...getSettings(), ...patch };
    if (!validClock(next.checkinTime)) throw new PlatformError('FORMAT', '签到时间须为 00:00 至 23:59');
    next.jitterMinutes = Math.max(0, Math.min(120, Number(next.jitterMinutes) || 0));
    next.refreshMinutes = Math.max(5, Math.min(1440, Number(next.refreshMinutes) || 60));
    next.catchup = !!next.catchup;
    next.dailySummaryEmail = !!next.dailySummaryEmail;
    next.snapshotRetentionDays = Math.max(7, Math.min(3650, Number(next.snapshotRetentionDays) || 180));
    next.auditRetentionDays = Math.max(7, Math.min(3650, Number(next.auditRetentionDays) || 90));
    next.failureAlerts = !!next.failureAlerts;
    next.quotaAlertBelow = Math.max(0, Number(next.quotaAlertBelow) || 0);
    next.autoBackup = !!next.autoBackup;
    next.backupKeep = Math.max(1, Math.min(90, Number(next.backupKeep) || 7));
    next.backupIncludeKey = !!next.backupIncludeKey;
    db.prepare('INSERT INTO settings (key, value_json) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json')
      .run('scheduler', JSON.stringify(next));
    audit(actor, 'settings.update', null, next);
    return next;
  };

  /** 每日维护：按保留天数清理快照与审计，随后 optimize + WAL checkpoint。 */
  const runMaintenance = (settings: Settings): { snapshots: number; audit: number } => {
    const snapDays = Math.max(7, Math.min(3650, settings.snapshotRetentionDays || 180));
    const auditDays = Math.max(7, Math.min(3650, settings.auditRetentionDays || 90));
    const snapCutoff = beijingDay(new Date(now() - snapDays * 86400_000));
    const auditCutoff = new Date(now() - auditDays * 86400_000).toISOString();
    const s = db.prepare('DELETE FROM snapshots WHERE day < ?').run(snapCutoff);
    const a = db.prepare('DELETE FROM audit WHERE at < ?').run(auditCutoff);
    db.exec('PRAGMA optimize;');
    try {
      db.exec('PRAGMA wal_checkpoint(TRUNCATE);');
    } catch {
      /* 有活跃读事务时跳过 checkpoint */
    }
    return { snapshots: Number(s.changes ?? 0), audit: Number(a.changes ?? 0) };
  };

  // ---------- 账号 ----------
  const listAccounts = (): AccountView[] =>
    (db.prepare('SELECT * FROM accounts ORDER BY id').all() as any[]).map(rowToView);

  const importAccount = async (provider: ProviderId, variant: string, fields: Record<string, any>, actor: string): Promise<AccountView> => {
    getVariant(provider, variant);
    const cred = buildCredential(provider, variant, fields);
    const adapter = getAdapter(provider);
    return importVerified(cred, adapter, actor);
  };

  const importVerified = async (cred: Credential, adapter: ReturnType<typeof getAdapter>, actor: string): Promise<AccountView> => {
    const id = await adapter.verify(cred);
    if (id.uid !== cred.uid) throw new PlatformError('IDENTITY_MISMATCH', '服务端身份与导入身份不一致');
    const final: Credential = { ...cred, uid: id.uid, name: id.name ?? cred.name ?? null, expiresAt: id.expiresAt ?? cred.expiresAt ?? null };
    const enc = vault.seal(JSON.stringify(final), aad(final));
    const t = iso();
    db.prepare(
      `INSERT INTO accounts (provider, variant, uid, name, secret_enc, expires_at, created_at, updated_at)
       VALUES (?, ?, ?, ?, ?, ?, ?, ?)
       ON CONFLICT(provider, variant, uid) DO UPDATE SET
         name = excluded.name, secret_enc = excluded.secret_enc, expires_at = excluded.expires_at,
         status = 'active', fail_count = 0, updated_at = excluded.updated_at`,
    ).run(final.provider, final.variant, final.uid, final.name ?? null, enc, final.expiresAt ?? null, t, t);
    const r = db.prepare('SELECT * FROM accounts WHERE provider = ? AND variant = ? AND uid = ?').get(final.provider, final.variant, final.uid) as Record<string, unknown> | undefined;
    if (!r) throw new PlatformError('FORMAT', '账号写入失败');
    audit(actor, 'account.import', Number(r.id), { provider: final.provider, variant: final.variant, uid: final.uid });
    return rowToView(r);
  };

  const refreshQuota = async (id: number, actor: string): Promise<Quota> => {
    const r = getRow(id);
    getVariant(r.provider, r.variant);
    const cred = decrypt(r);
    const quota = await getAdapter(cred.provider).quota(cred);
    const t = iso();
    db.prepare('INSERT INTO snapshots (account_id, at, day, quota_json) VALUES (?, ?, ?, ?)').run(id, t, beijingDay(new Date(now())), JSON.stringify(quota));
    db.prepare('UPDATE accounts SET last_quota_json = ?, updated_at = ? WHERE id = ?').run(JSON.stringify(quota), t, id);
    audit(actor, 'quota.refresh', id, { remaining: quota.remaining });
    return quota;
  };

  // ---------- 签到 journal 状态机 ----------
  const journalOf = (accountId: number, day: string) => {
    const get = () => db.prepare('SELECT * FROM checkin_journal WHERE account_id = ? AND day = ?').get(accountId, day) as any;
    const upsert = (status: string, amount: number | null, message: string, detail?: unknown) => {
      const t = iso();
      db.prepare(
        `INSERT INTO checkin_journal (account_id, day, status, amount, message, detail_json, created_at, updated_at)
         VALUES (?, ?, ?, ?, ?, ?, ?, ?)
         ON CONFLICT(account_id, day) DO UPDATE SET
           status = excluded.status, amount = excluded.amount, message = excluded.message,
           detail_json = COALESCE(excluded.detail_json, checkin_journal.detail_json), updated_at = excluded.updated_at`,
      ).run(accountId, day, status, amount, message, detail === undefined ? null : JSON.stringify(detail), t, t);
    };
    const store = {
      get: () => {
        const row = get();
        return row?.detail_json ? JSON.parse(row.detail_json) : null;
      },
      save: (v: unknown) => {
        db.prepare('UPDATE checkin_journal SET detail_json = ?, updated_at = ? WHERE account_id = ? AND day = ?').run(JSON.stringify(v), iso(), accountId, day);
      },
    };
    return { get, upsert, store };
  };

  const recordHistory = (r: any, day: string, kind: string, amount: number | null, message: string) => {
    db.prepare('INSERT INTO history (account_id, provider, day, kind, amount, message, at) VALUES (?, ?, ?, ?, ?, ?, ?)')
      .run(r.id, r.provider, day, kind, amount, message, iso());
  };

  const runCheckin = async (id: number, actor: string, expectedDay?: string): Promise<ClaimResult> => {
    const currentDay = () => beijingDay(new Date(now()));
    const day = currentDay();
    const missedSchedule: ClaimResult = { status: 'no-activity', amount: null, message: '已跨日，本轮签到未提交' };
    if (expectedDay !== undefined && day !== expectedDay) return missedSchedule;
    const r = getRow(id);
    const meta = getVariant(r.provider, r.variant);
    if (!meta.canClaim) throw new PlatformError('UNSUPPORTED', '该平台档位不支持自动领取（仅查询）');
    const cred = decrypt(r);
    const adapter = getAdapter(cred.provider);
    if (!adapter.checkinState || !adapter.claim) throw new PlatformError('UNSUPPORTED', '该平台不支持签到');
    const j = journalOf(id, day);
    const existing = j.get();

    const finish = (result: ClaimResult): ClaimResult => {
      audit(actor, 'checkin.run', id, { day, status: result.status, amount: result.amount, message: result.message });
      return result;
    };

    // 已有当日记录：pending 仅核实；confirmed/already 跳过；failed 需先恢复
    if (existing && existing.status === 'pending') {
      let confirmed: boolean;
      try {
        confirmed = adapter.verifyPending
          ? await adapter.verifyPending(cred, j.store)
          : (await adapter.checkinState(cred)).checked;
      } catch (error) {
        return finish(await handleCheckinError(error, r, id, day, j, true));
      }
      if (confirmed) {
        j.upsert('confirmed', existing.amount, '此前提交已确认到账');
        recordHistory(r, day, 'checkin', existing.amount, '此前提交已确认到账');
        db.prepare('UPDATE accounts SET fail_count = 0, last_checkin_day = ?, updated_at = ? WHERE id = ?').run(day, iso(), id);
        return finish({ status: 'success', amount: existing.amount, message: '此前提交已确认到账' });
      }
      return finish({ status: 'pending', amount: null, message: '此前提交尚未确认，本次仅核实，不重复领取' });
    }
    if (existing && (existing.status === 'confirmed' || existing.status === 'already')) {
      return finish({ status: 'already', amount: existing.amount, message: '本周期此前已领取' });
    }
    if (existing && existing.status === 'failed') {
      return finish({ status: 'failed', amount: null, message: '本周期此前领取失败，请先恢复账号再试' });
    }

    // 无记录或 idle：查询状态
    let st;
    try {
      st = await adapter.checkinState(cred);
    } catch (e) {
      if (expectedDay !== undefined && currentDay() !== expectedDay) return finish(missedSchedule);
      try {
        return finish(await handleCheckinError(e, r, id, day, j));
      } catch (error) {
        audit(actor, 'checkin.run', id, {day, status: j.get()?.status ?? 'failed',
          message: error instanceof PlatformError ? error.message : '签到状态查询异常'});
        throw error;
      }
    }
    if (expectedDay !== undefined && currentDay() !== expectedDay) return finish(missedSchedule);
    if (st.checked) {
      j.upsert('already', null, '平台显示本周期已领取');
      db.prepare('UPDATE accounts SET last_checkin_day = ?, updated_at = ? WHERE id = ?').run(day, iso(), id);
      return finish({ status: 'already', amount: null, message: '平台显示本周期已领取' });
    }
    if (!st.claimable) {
      const status = st.requiresManual ? 'needs-action' : 'no-activity';
      j.upsert('idle', null, st.requiresManual ? '需在官方客户端完成条件' : '当前暂无可领取活动');
      return finish({ status, amount: null, message: st.requiresManual ? '需在官方客户端完成条件后核实' : '当前暂无可领取活动' });
    }

    // 可领取：先落 pending，再提交
    j.upsert('pending', null, '领取已提交，等待确认');
    let result: ClaimResult;
    try {
      result = await adapter.claim(cred, st, j.store);
    } catch (e) {
      return finish(await handleCheckinError(e, r, id, day, j, true));
    }
    switch (result.status) {
      case 'success':
        j.upsert('confirmed', result.amount, result.message);
        recordHistory(r, day, 'checkin', result.amount, result.message);
        db.prepare('UPDATE accounts SET fail_count = 0, last_checkin_day = ?, status = ?, updated_at = ? WHERE id = ?').run(day, 'active', iso(), id);
        break;
      case 'already':
        j.upsert('already', result.amount, result.message);
        db.prepare('UPDATE accounts SET last_checkin_day = ?, updated_at = ? WHERE id = ?').run(day, iso(), id);
        break;
      case 'pending':
        j.upsert('pending', result.amount, result.message);
        break;
      case 'no-activity':
      case 'needs-action':
        j.upsert('idle', null, result.message);
        break;
      case 'failed':
        j.upsert('failed', null, result.message);
        db.prepare('UPDATE accounts SET status = ?, fail_count = fail_count + 1, updated_at = ? WHERE id = ?').run('suspended', iso(), id);
        break;
    }
    return finish(result);
  };

  const handleCheckinError = async (e: unknown, r: any, id: number, day: string, j: ReturnType<typeof journalOf>, submitted = false): Promise<ClaimResult> => {
    if (e instanceof PlatformError) {
      if (e.code === 'AUTH_EXPIRED') {
        db.prepare('UPDATE accounts SET status = ?, updated_at = ? WHERE id = ?').run('expired', iso(), id);
        j.upsert('failed', null, '授权已失效');
        throw e;
      }
      if (e.code === 'BUSINESS_REJECTED' || e.code === 'FORBIDDEN' || e.code === 'IDENTITY_MISMATCH') {
        db.prepare('UPDATE accounts SET status = ?, fail_count = fail_count + 1, updated_at = ? WHERE id = ?').run('suspended', iso(), id);
        j.upsert('failed', null, e.message);
        return { status: 'failed', amount: null, message: e.message };
      }
      if (!submitted && ['NETWORK', 'RATE_LIMITED', 'HTTP_ERROR'].includes(e.code)) {
        j.upsert('retryable', null, e.message);
        throw e;
      }
      // 已提交或无法确认的错误仅核实，不重复领取。
      db.prepare('UPDATE accounts SET fail_count = fail_count + 1, updated_at = ? WHERE id = ?').run(iso(), id);
      j.upsert('pending', null, e.message);
      return { status: 'pending', amount: null, message: `${e.message}；本次仅核实，不重复领取` };
    }
    throw e;
  };

  // ---------- 自动/恢复/续期/删除 ----------
  const setAuto = (id: number, enabled: boolean, actor: string): AccountView => {
    const r = getRow(id);
    if (enabled && !effectiveCanClaim(r.provider, r.variant)) throw new PlatformError('UNSUPPORTED', '该平台档位仅支持查询，不能开启自动领取');
    db.prepare('UPDATE accounts SET auto_enabled = ?, updated_at = ? WHERE id = ?').run(enabled ? 1 : 0, iso(), id);
    audit(actor, 'account.auto', id, { enabled });
    return rowToView(getRow(id));
  };

  const resume = (id: number, actor: string): AccountView => {
    const r = getRow(id);
    getVariant(r.provider, r.variant);
    const day = beijingDay(new Date(now()));
    db.prepare('UPDATE accounts SET status = ?, fail_count = 0, next_run_at = NULL, updated_at = ? WHERE id = ?').run('active', iso(), id);
    db.prepare("UPDATE checkin_journal SET status = 'idle', updated_at = ? WHERE account_id = ? AND day = ? AND status = 'failed'").run(iso(), id, day);
    audit(actor, 'account.resume', id);
    return rowToView(getRow(id));
  };

  const refreshToken = async (id: number, actor: string): Promise<AccountView> => {
    const r = getRow(id);
    getVariant(r.provider, r.variant);
    const cred = decrypt(r);
    const adapter = getAdapter(cred.provider);
    if (!adapter.refresh) throw new PlatformError('UNSUPPORTED', '该平台不支持自动续期，请重新导入');
    const next = await adapter.refresh(cred);
    sealSave(next, r);
    db.prepare('UPDATE accounts SET status = ?, updated_at = ? WHERE id = ?').run('active', iso(), id);
    audit(actor, 'account.refreshToken', id);
    return rowToView(getRow(id));
  };

  const removeAccount = (id: number, actor: string): void => {
    getRow(id);
    db.prepare('DELETE FROM accounts WHERE id = ?').run(id);
    audit(actor, 'account.remove', id);
  };

  // ---------- 在线授权流 ----------
  const flows = new Map<string, { provider: ProviderId; variant: string; data: unknown; expires: number; next: number }>();

  const startAuthFlow = async (provider: ProviderId, variant: string): Promise<{ flowId: string; url: string; expiresIn: number }> => {
    for (const [id, flow] of flows) if (flow.expires <= now()) flows.delete(id);
    if (flows.size >= 24) throw new PlatformError('RATE_LIMITED', '等待授权的请求过多，请稍后再试');
    const meta = getVariant(provider, variant);
    if (!meta.onlineAuth) throw new PlatformError('UNSUPPORTED', '该平台档位仅支持手动导入');
    const adapter = getAdapter(provider);
    if (!adapter.authStart) throw new PlatformError('UNSUPPORTED', '该平台不支持在线授权');
    const { url, data } = await adapter.authStart(variant);
    const flowId = randomUUID();
    flows.set(flowId, { provider, variant, data, expires: now() + 300_000, next: 0 });
    return { flowId, url, expiresIn: 300 };
  };

  const pollAuthFlow = async (flowId: string, actor: string): Promise<{ status: 'pending' | 'ready' | 'expired'; account?: AccountView }> => {
    const f = flows.get(flowId);
    if (!f || now() > f.expires) {
      flows.delete(flowId);
      return { status: 'expired' };
    }
    if (now() < f.next) return { status: 'pending' };
    f.next = now() + 3000;
    const adapter = getAdapter(f.provider);
    const cred = await adapter.authPoll!(f.data);
    if (!cred) return { status: 'pending' };
    flows.delete(flowId);
    const account = await importVerified(cred, adapter, actor);
    return { status: 'ready', account };
  };

  // ---------- 历史/统计/审计 ----------
  const listHistory = (accountId?: number, days = 30): any[] => {
    const since = beijingDay(new Date(now() - days * 86400_000));
    const rows = accountId
      ? (db.prepare('SELECT * FROM history WHERE account_id = ? AND day >= ? ORDER BY at DESC').all(accountId, since) as any[])
      : (db.prepare('SELECT * FROM history WHERE day >= ? ORDER BY at DESC').all(since) as any[]);
    return rows.map((r) => ({ id: r.id, accountId: r.account_id, provider: r.provider, day: r.day, kind: r.kind, amount: r.amount, message: r.message, at: r.at }));
  };

  const historyCsv = (accountId?: number, days = 90): string => {
    const rows = listHistory(accountId, days);
    const esc = (v: unknown) => `"${String(v ?? '').replace(/"/g, '""')}"`;
    const header = 'id,accountId,provider,day,kind,amount,message,at';
    return [header, ...rows.map((r) => [r.id, r.accountId, r.provider, r.day, r.kind, r.amount ?? '', r.message ?? '', r.at].map(esc).join(','))].join('\n');
  };

  const stats = (days = 7): { day: string; amount: number; count: number }[] => {
    const since = beijingDay(new Date(now() - (days - 1) * 86400_000));
    const rows = db.prepare("SELECT day, SUM(amount) AS amount, COUNT(*) AS count FROM history WHERE kind = 'checkin' AND day >= ? GROUP BY day ORDER BY day").all(since) as any[];
    const map = new Map(rows.map((r) => [r.day, { day: r.day, amount: r.amount ?? 0, count: r.count }]));
    const out: { day: string; amount: number; count: number }[] = [];
    for (let i = days - 1; i >= 0; i--) {
      const day = beijingDay(new Date(now() - i * 86400_000));
      out.push(map.get(day) ?? { day, amount: 0, count: 0 });
    }
    return out;
  };

  const buildDailySummary = (day = beijingDay(new Date(now()))): DailySummary => {
    const items: SummaryItem[] = listAccounts().map((a) => {
      const j = db.prepare('SELECT status, amount, message FROM checkin_journal WHERE account_id = ? AND day = ?').get(a.id, day) as
        | { status: string; amount: number | null; message: string | null }
        | undefined;
      return {
        id: a.id,
        name: a.name || a.uid,
        provider: a.provider,
        variant: a.variant,
        uid: a.uid,
        autoEnabled: a.autoEnabled,
        accountStatus: a.status,
        journalStatus: j?.status ?? null,
        amount: j?.amount ?? null,
        message: j?.message ?? null,
        remaining: a.lastQuota?.remaining ?? null,
      };
    });
    const totals: SummaryTotals = { success: 0, already: 0, pending: 0, failed: 0, idle: 0, notRun: 0, income: 0 };
    for (const it of items) {
      switch (it.journalStatus) {
        case 'confirmed':
          totals.success++;
          totals.income += it.amount ?? 0;
          break;
        case 'already':
          totals.already++;
          break;
        case 'pending':
          totals.pending++;
          break;
        case 'retryable':
        case 'failed':
          totals.failed++;
          break;
        case 'idle':
          totals.idle++;
          break;
        default:
          totals.notRun++;
      }
    }
    return { day, items, totals };
  };

  // ---------- 日历 / 日报 / 待办（本地存储） ----------
  const DAY_RE = /^\d{4}-\d{2}-\d{2}$/;
  const MONTH_RE = /^\d{4}-\d{2}$/;
  const validDay = (day: string): boolean => {
    if (!DAY_RE.test(day)) return false;
    const [y, m, d] = day.split('-').map(Number);
    const dt = new Date(Date.UTC(y, m - 1, d));
    return dt.getUTCFullYear() === y && dt.getUTCMonth() === m - 1 && dt.getUTCDate() === d;
  };
  const assertDay = (day: string): string => {
    if (!validDay(day)) throw new PlatformError('FORMAT', '日期格式应为 YYYY-MM-DD');
    return day;
  };
  const monthRange = (month: string): { first: string; last: string; days: string[] } => {
    if (!MONTH_RE.test(month)) throw new PlatformError('FORMAT', '月份格式应为 YYYY-MM');
    const [y, m] = month.split('-').map(Number);
    if (m < 1 || m > 12) throw new PlatformError('FORMAT', '月份无效');
    const count = new Date(Date.UTC(y, m, 0)).getUTCDate();
    const days = Array.from({ length: count }, (_, i) => `${month}-${String(i + 1).padStart(2, '0')}`);
    return { first: days[0], last: days[count - 1], days };
  };

  const getDay = (day: string) => {
    assertDay(day);
    const report = db.prepare('SELECT content, updated_at FROM daily_reports WHERE day = ?').get(day) as { content: string; updated_at: string } | undefined;
    const todos = db.prepare('SELECT id, text, done, created_at, done_at FROM todos WHERE day = ? ORDER BY id').all(day) as any[];
    return {
      day,
      report: report ? { content: report.content, updatedAt: report.updated_at } : null,
      todos: todos.map((t) => ({ id: t.id, text: t.text, done: !!t.done, createdAt: t.created_at, doneAt: t.done_at })),
    };
  };

  const saveReport = (day: string, content: string, actor: string) => {
    assertDay(day);
    const text = String(content ?? '').trim();
    if (text.length > 20000) throw new PlatformError('FORMAT', '日报内容过长（上限 20000 字符）');
    const t = iso();
    if (!text) {
      db.prepare('DELETE FROM daily_reports WHERE day = ?').run(day);
    } else {
      db.prepare(
        'INSERT INTO daily_reports (day, content, created_at, updated_at) VALUES (?, ?, ?, ?) ON CONFLICT(day) DO UPDATE SET content = excluded.content, updated_at = excluded.updated_at',
      ).run(day, text, t, t);
    }
    audit(actor, 'day.report', null, { day, length: text.length });
    return getDay(day);
  };

  const addTodo = (day: string, text: string, actor: string) => {
    assertDay(day);
    const value = String(text ?? '').trim();
    if (!value) throw new PlatformError('FORMAT', '待办内容不能为空');
    if (value.length > 500) throw new PlatformError('FORMAT', '待办内容过长（上限 500 字符）');
    db.prepare('INSERT INTO todos (day, text, done, created_at) VALUES (?, ?, 0, ?)').run(day, value, iso());
    audit(actor, 'todo.add', null, { day });
    return getDay(day);
  };

  const findTodo = (id: number): any => {
    const row = db.prepare('SELECT * FROM todos WHERE id = ?').get(id);
    if (!row) throw new PlatformError('UNSUPPORTED', '待办不存在');
    return row;
  };

  const updateTodo = (id: number, patch: { text?: string; done?: boolean }, actor: string) => {
    const row = findTodo(id);
    if (patch.text !== undefined) {
      const value = String(patch.text).trim();
      if (!value) throw new PlatformError('FORMAT', '待办内容不能为空');
      if (value.length > 500) throw new PlatformError('FORMAT', '待办内容过长（上限 500 字符）');
      db.prepare('UPDATE todos SET text = ? WHERE id = ?').run(value, id);
    }
    if (patch.done !== undefined) {
      db.prepare('UPDATE todos SET done = ?, done_at = ? WHERE id = ?').run(patch.done ? 1 : 0, patch.done ? iso() : null, id);
    }
    audit(actor, 'todo.update', null, { id, day: row.day });
    return getDay(row.day);
  };

  const removeTodo = (id: number, actor: string) => {
    const row = findTodo(id);
    db.prepare('DELETE FROM todos WHERE id = ?').run(id);
    audit(actor, 'todo.remove', null, { id, day: row.day });
    return getDay(row.day);
  };

  const calendar = (month: string) => {
    const { first, last, days } = monthRange(month);
    const reports = new Set(
      (db.prepare('SELECT day FROM daily_reports WHERE day BETWEEN ? AND ?').all(first, last) as { day: string }[]).map((r) => r.day),
    );
    const todoAgg = new Map<string, { total: number; done: number }>();
    for (const r of db
      .prepare('SELECT day, COUNT(*) AS total, SUM(done) AS done FROM todos WHERE day BETWEEN ? AND ? GROUP BY day')
      .all(first, last) as { day: string; total: number; done: number }[]) {
      todoAgg.set(r.day, { total: r.total, done: Number(r.done ?? 0) });
    }
    const incomeAgg = new Map<string, number>();
    for (const r of db
      .prepare("SELECT day, SUM(amount) AS income FROM history WHERE day BETWEEN ? AND ? AND kind = 'checkin' AND amount IS NOT NULL GROUP BY day")
      .all(first, last) as { day: string; income: number }[]) {
      incomeAgg.set(r.day, Number(r.income ?? 0));
    }
    const checkinAgg = new Map<string, { total: number; done: number }>();
    for (const r of db
      .prepare(
        `SELECT day, COUNT(*) AS total, SUM(CASE WHEN status IN ('confirmed','already') THEN 1 ELSE 0 END) AS done
         FROM checkin_journal WHERE day BETWEEN ? AND ? GROUP BY day`,
      )
      .all(first, last) as { day: string; total: number; done: number }[]) {
      checkinAgg.set(r.day, { total: r.total, done: Number(r.done ?? 0) });
    }
    return {
      month,
      days: days.map((day) => ({
        day,
        hasReport: reports.has(day),
        income: incomeAgg.get(day) ?? 0,
        checkinTotal: checkinAgg.get(day)?.total ?? 0,
        checkinDone: checkinAgg.get(day)?.done ?? 0,
        todoTotal: todoAgg.get(day)?.total ?? 0,
        todoDone: todoAgg.get(day)?.done ?? 0,
      })),
    };
  };

  // ---------- 备份（VACUUM INTO 一致性快照 + gzip） ----------
  const BACKUP_RE = /^(creditmate-[A-Za-z0-9._-]+\.db\.gz|key-[A-Za-z0-9._-]+\.txt)$/;
  const backupDirPath = (): string => {
    if (!dataDir) throw new PlatformError('UNSUPPORTED', '未配置数据目录，无法备份');
    return path.join(dataDir, 'backups');
  };
  const backupState = (): { lastDay: string | null; lastAt: string | null } => {
    const row = db.prepare('SELECT value_json FROM settings WHERE key = ?').get('backup_state') as { value_json: string } | undefined;
    return row ? JSON.parse(row.value_json) : { lastDay: null, lastAt: null };
  };
  const writeBackupState = (s: { lastDay: string | null; lastAt: string | null }) => {
    db.prepare('INSERT INTO settings (key, value_json) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json')
      .run('backup_state', JSON.stringify(s));
  };
  const checkSnapshot = (file: string) => {
    const snapshot = new DatabaseSync(file, { readOnly: true });
    try {
      const checks = snapshot.prepare('PRAGMA quick_check').all();
      return checks.length === 1 && checks[0].quick_check === 'ok';
    } finally {
      snapshot.close();
    }
  };
  const verifiedBackups = new Map<string, string>();
  const backupIdentity = (st: fs.Stats) => `${st.ino}:${st.size}:${st.mtimeMs}:${st.ctimeMs}`;

  const listBackups = () => {
    const dir = backupDirPath();
    let entries: string[] = [];
    try {
      entries = fs.readdirSync(dir);
    } catch {
      entries = [];
    }
    const present = new Set(entries);
    for (const file of verifiedBackups.keys()) {
      if (!present.has(file)) verifiedBackups.delete(file);
    }
    const files = entries
      .filter((n) => BACKUP_RE.test(n))
      .flatMap((n) => {
        try {
          const file = path.join(dir, n);
          const st = fs.statSync(file);
          if (!st.isFile()) return [];
          if (n.endsWith('.db.gz')) {
            const identity = backupIdentity(st);
            if (verifiedBackups.get(n) !== identity) {
              const raw = zlib.gunzipSync(fs.readFileSync(file));
              if (raw.subarray(0, 16).toString() !== 'SQLite format 3\0') return [];
              const stage = fs.mkdtempSync(path.join(dir, '.verify-'));
              try {
                const staged = path.join(stage, 'snapshot.db');
                fs.writeFileSync(staged, raw, { mode: 0o600 });
                if (!checkSnapshot(staged)) return [];
                verifiedBackups.set(n, identity);
              } finally {
                fs.rmSync(stage, { recursive: true, force: true });
              }
            }
          } else if (st.size !== 32) {
            return [];
          }
          return [{ name: n, size: st.size, at: st.mtime.toISOString() }];
        } catch {
          return [];
        }
      })
      .sort((a, b) => (a.at < b.at ? 1 : -1));
    const state = backupState();
    return { dir, files, lastDay: state.lastDay, lastAt: state.lastAt };
  };

  const runBackup = (opts: { keep: number; includeKey: boolean }, actor: string) => {
    const dir = backupDirPath();
    fs.mkdirSync(dir, { recursive: true });
    const at = new Date(now());
    const day = beijingDay(at);
    const stamp = at.toISOString().replace(/[:]/g, '').replace('T', '-') + '-' + randomUUID();
    const name = `creditmate-${day}-${stamp}.db.gz`;
    const stage = fs.mkdtempSync(path.join(dir, '.backup-'));
    const tmp = path.join(stage, 'snapshot.db');
    const keyFile = opts.includeKey ? `key-${day}-${stamp}.txt` : null;
    let publishedKey = false;
    let size = 0;
    try {
      db.exec(`VACUUM INTO '${tmp.replace(/'/g, "''")}'`);
      if (!checkSnapshot(tmp)) throw new PlatformError('FORMAT', 'AI 备份数据库完整性检查失败');
      const raw = fs.readFileSync(tmp);
      const buf = zlib.gzipSync(raw, { level: 6 });
      const stagedBackup = path.join(stage, name);
      fs.writeFileSync(stagedBackup, buf, { mode: 0o600, flush: true });
      if (!zlib.gunzipSync(fs.readFileSync(stagedBackup)).equals(raw)) {
        throw new PlatformError('FORMAT', 'AI 备份内容校验失败');
      }
      if (keyFile) {
        const key = fs.readFileSync(path.join(dataDir!, 'master.key'));
        if (key.length !== 32) throw new PlatformError('FORMAT', 'AI 备份密钥无效');
        fs.writeFileSync(path.join(stage, keyFile), key, { mode: 0o600, flush: true });
        fs.renameSync(path.join(stage, keyFile), path.join(dir, keyFile));
        publishedKey = true;
      }
      const destination = path.join(dir, name);
      fs.renameSync(stagedBackup, destination);
      publishedKey = false;
      if (process.platform !== 'win32') {
        const directoryFd = fs.openSync(dir, 'r');
        try {
          fs.fsyncSync(directoryFd);
        } finally {
          fs.closeSync(directoryFd);
        }
      }
      size = buf.length;
      verifiedBackups.set(name, backupIdentity(fs.statSync(destination)));
    } catch (error) {
      if (publishedKey && keyFile) fs.rmSync(path.join(dir, keyFile), { force: true });
      throw error;
    } finally {
      fs.rmSync(stage, { recursive: true, force: true });
    }

    const keep = Math.max(1, Math.min(90, Number(opts.keep) || 7));
    const earlierBackups = listBackups().files.filter((file) => file.name !== name && file.name.endsWith('.db.gz'));
    for (const backup of earlierBackups.slice(keep - 1)) {
      try {
        fs.unlinkSync(path.join(dir, backup.name));
        fs.rmSync(path.join(dir, 'key-' + backup.name.slice('creditmate-'.length, -'.db.gz'.length) + '.txt'),
          { force: true });
      } catch {
        /* 保留下轮重试的机会 */
      }
    }

    writeBackupState({ lastDay: day, lastAt: at.toISOString() });
    audit(actor, 'backup.run', null, { name, size, includeKey: !!keyFile });
    return { name, size, dir, keyFile };
  };

  const backupPath = (name: string): string => {
    if (!BACKUP_RE.test(name)) throw new PlatformError('FORMAT', '备份文件名无效');
    const dir = path.resolve(backupDirPath());
    const p = path.resolve(path.join(dir, name));
    if (!p.startsWith(dir + path.sep)) throw new PlatformError('FORMAT', '备份文件名无效');
    if (!fs.existsSync(p)) throw new PlatformError('UNSUPPORTED', '备份不存在');
    return p;
  };

  const removeBackup = (name: string, actor: string) => {
    const p = backupPath(name);
    fs.unlinkSync(p);
    audit(actor, 'backup.remove', null, { name });
  };

  const listAudit = (limit = 200): any[] =>
    (db.prepare('SELECT * FROM audit ORDER BY id DESC LIMIT ?').all(Math.max(1, Math.min(1000, limit))) as any[]).map((r) => ({
      id: r.id,
      at: r.at,
      actor: r.actor,
      action: r.action,
      accountId: r.account_id,
      detail: r.detail_json ? JSON.parse(r.detail_json) : null,
    }));

  return {
    getSettings,
    updateSettings,
    runMaintenance,
    listAccounts,
    importAccount,
    refreshQuota,
    runCheckin,
    setAuto,
    resume,
    refreshToken,
    removeAccount,
    startAuthFlow,
    pollAuthFlow,
    listHistory,
    historyCsv,
    stats,
    buildDailySummary,
    listAudit,
    getDay,
    saveReport,
    addTodo,
    updateTodo,
    removeTodo,
    calendar,
    listBackups,
    runBackup,
    backupPath,
    removeBackup,
    effectiveCanClaim,
    // 供调度器使用的内部访问
    _db: db,
    _now: now,
    _decrypt: decrypt,
    _audit: audit,
  };
}

export type Service = ReturnType<typeof createService>;
