import { createHash } from 'node:crypto';
import { PlatformError } from './errors.js';
import { getVariant } from './platforms/index.js';
import type { Service, Settings } from './service.js';
import { beijingDay, beijingTime as baseMs } from './time.js';

const TICK_MS = 30_000;
const PENDING_RECHECK_MS = 30 * 60_000;
// Keep the last slot reachable by the workbench's 30-second poll.
const LAST_DAILY_MINUTE = '23:59';

/** 退避分钟数：30/60/120/240（封顶）。 */
export const backoffMinutes = (failCount: number) => Math.min(240, 30 * 2 ** Math.min(Math.max(failCount, 1) - 1, 3));

export const retryAt = (failedAt: number, id: number, jitter: number): number | null => {
  const day = beijingDay(new Date(failedAt));
  const cutoff = baseMs(day, '22:00');
  if (failedAt >= cutoff) return null;
  const delayed = failedAt + 6 * 3600_000;
  const base = delayed > baseMs(day, '22:30') ? cutoff : delayed;
  const n = parseInt(createHash('sha256').update(`${id}:${day}:retry`).digest('hex').slice(0, 8), 16);
  const offset = (n % (2 * jitter + 1) - jitter) * 60_000;
  return Math.min(baseMs(day, LAST_DAILY_MINUTE), Math.max(failedAt + 1000, base + offset));
};

interface SchedulerDeps {
  service: Service;
  now?: () => number;
}

export function createScheduler({ service, now = Date.now }: SchedulerDeps) {
  const db = service._db;
  db.exec(`CREATE TABLE IF NOT EXISTS signin_retry (
    account_id INTEGER REFERENCES accounts(id) ON DELETE CASCADE,
    day TEXT, due INTEGER, used INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(account_id,day))`);
  let timer: ReturnType<typeof setInterval> | null = null;
  let chain: Promise<void> = Promise.resolve();

  // 同一账号同一天抖动稳定（重启不变），范围 [-j, +j]
  const jitterOffset = (id: number, day: string, j: number): number => {
    if (j <= 0) return 0;
    const n = parseInt(createHash('sha256').update(`${id}:${day}`).digest('hex').slice(0, 8), 16);
    return (n % (2 * j + 1)) - j;
  };

  const dailyTarget = (id: number, day: string, settings: { checkinTime: string; jitterMinutes: number }): number => {
    const start = baseMs(day, '00:00');
    const target = baseMs(day, settings.checkinTime) + jitterOffset(id, day, settings.jitterMinutes) * 60_000;
    return Math.min(baseMs(day, LAST_DAILY_MINUTE), Math.max(start, target));
  };

  /** 计算下一次执行时间（毫秒）。已过期且 catchup=false 时顺延次日。 */
  const computeNext = (id: number, day: string, settings: { checkinTime: string; jitterMinutes: number; catchup: boolean }, nowMs: number): number => {
    let target = dailyTarget(id, day, settings);
    if (target < nowMs) {
      if (settings.catchup) return nowMs;
      const nextDay = beijingDay(new Date(nowMs + 86400_000));
      target = dailyTarget(id, nextDay, settings);
    }
    return target;
  };

  const setNext = (id: number, next: number | null) => {
    db.prepare('UPDATE accounts SET next_run_at = ? WHERE id = ?').run(next, id);
  };

  const refreshQuotaIfStale = async (acc: any, settings: { refreshMinutes: number }, nowMs: number): Promise<void> => {
    const last = db.prepare('SELECT at FROM snapshots WHERE account_id = ? ORDER BY at DESC LIMIT 1').get(acc.id) as { at: string } | undefined;
    const stale = !last || nowMs - Date.parse(last.at) >= settings.refreshMinutes * 60_000;
    if (!stale) return;
    try {
      await service.refreshQuota(acc.id, 'scheduler');
    } catch {
      // 额度刷新失败不影响签到调度
    }
  };

  // ---------- 每日维护（保留策略） ----------
  const maybeMaintain = (nowMs: number, settings: Settings, day: string): void => {
    if (nowMs < baseMs(day, '03:00')) return;
    const row = db.prepare('SELECT value_json FROM settings WHERE key = ?').get('maintenance_state') as { value_json: string } | undefined;
    const last = row ? (JSON.parse(row.value_json).lastDay ?? null) : null;
    if (last === day) return;
    try {
      const counts = service.runMaintenance(settings);
      db.prepare('INSERT INTO settings (key, value_json) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json')
        .run('maintenance_state', JSON.stringify({ lastDay: day }));
      service._audit('scheduler', 'maintenance', null, { day, ...counts });
    } catch {
      // 维护失败下次再试
    }
  };

  // ---------- 每日自动备份 ----------
  const maybeBackup = (nowMs: number, settings: Settings, day: string): void => {
    if (!settings.autoBackup) return;
    if (nowMs < baseMs(day, '03:00')) return;
    const row = db.prepare('SELECT value_json FROM settings WHERE key = ?').get('backup_state') as { value_json: string } | undefined;
    const last = row ? (JSON.parse(row.value_json).lastDay ?? null) : null;
    if (last === day) return;
    try {
      service.runBackup({ keep: settings.backupKeep, includeKey: settings.backupIncludeKey }, 'scheduler');
    } catch {
      // 备份失败：下一轮重试（成功后会写入 backup_state.lastDay）
    }
  };

  const runOnce = async (): Promise<void> => {
    const startedAt = now();
    const settings = service.getSettings();
    const day = beijingDay(new Date(startedAt));
    const todayStart = baseMs(day, '00:00');
    const cursorRow = db.prepare("SELECT value_json FROM settings WHERE key='scheduler_cursor'").get() as
      { value_json: string } | undefined;
    const cursor = cursorRow ? JSON.parse(cursorRow.value_json) : null;
    const previousId = cursor?.day === day && Number.isSafeInteger(cursor.id) ? cursor.id : 0;
    const accounts = db.prepare(`SELECT * FROM accounts WHERE status='active'
      ORDER BY id > ? DESC, id LIMIT 8`).all(previousId) as any[];
    const saveCursor = db.prepare(`INSERT INTO settings (key, value_json) VALUES ('scheduler_cursor', ?)
      ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json`);
    const batchDeadline = performance.now() + 20_000;

    for (const acc of accounts) {
      if (beijingDay(new Date(now())) !== day) return;
      if (performance.now() >= batchDeadline) break;
      saveCursor.run(JSON.stringify({ day, id: acc.id }));
      try {
        getVariant(acc.provider, acc.variant);
      } catch {
        continue;
      }
      if (beijingDay(new Date(now())) !== day) return;
      await refreshQuotaIfStale(acc, settings, startedAt);
      const nowMs = now();
      if (beijingDay(new Date(nowMs)) !== day) return;
      if (!acc.auto_enabled || !service.effectiveCanClaim(acc.provider, acc.variant)) continue;

      const nextDay = beijingDay(new Date(nowMs + 86400_000));
      const nextDaily = () => computeNext(acc.id, nextDay, settings, nowMs);
      const verificationAt = (delayMs: number) => {
        const due = nowMs + delayMs;
        return due < baseMs(nextDay, '00:00') ? due : nextDaily();
      };
      const staleRetry = db.prepare('SELECT 1 FROM signin_retry WHERE account_id=? AND day<? AND due=?')
        .get(acc.id, day, acc.next_run_at ?? null);
      if (staleRetry || (acc.next_run_at != null && acc.next_run_at < todayStart)) {
        acc.next_run_at = computeNext(acc.id, day, settings, nowMs);
        setNext(acc.id, acc.next_run_at);
      }
      const journal = db.prepare('SELECT status, updated_at FROM checkin_journal WHERE account_id=? AND day=?')
        .get(acc.id, day) as { status: string; updated_at: string } | undefined;
      if (journal?.status === 'retryable') {
        const failedAt = Date.parse(journal.updated_at);
        const due = Number.isFinite(failedAt) && beijingDay(new Date(failedAt)) === day
          ? retryAt(failedAt, acc.id, settings.jitterMinutes) : null;
        db.prepare('INSERT OR IGNORE INTO signin_retry(account_id,day,due) VALUES (?,?,?)')
          .run(acc.id, day, due);
        const retry = db.prepare('SELECT due, used FROM signin_retry WHERE account_id=? AND day=?')
          .get(acc.id, day) as { due: number | null; used: number };
        if (retry.used || retry.due === null) {
          setNext(acc.id, nextDaily());
          continue;
        }
        setNext(acc.id, retry.due);
        if (nowMs < retry.due) continue;
        // Consume before the call so restarting cannot replay a retry.
        db.prepare('UPDATE signin_retry SET used=1 WHERE account_id=? AND day=?').run(acc.id, day);
        acc.next_run_at = retry.due;
      }
      if (acc.next_run_at == null) {
        const next = computeNext(acc.id, day, settings, nowMs);
        setNext(acc.id, next);
        acc.next_run_at = next;
      }
      if (nowMs < acc.next_run_at) continue;

      let result;
      try {
        result = await service.runCheckin(acc.id, 'scheduler', day);
      } catch (e) {
        if (e instanceof PlatformError && e.code === 'AUTH_EXPIRED') {
          continue; // 状态已置 expired
        }
        const state = db.prepare('SELECT status FROM checkin_journal WHERE account_id=? AND day=?')
          .get(acc.id, day) as { status: string } | undefined;
        if (state?.status === 'retryable') {
          const failedAt = now();
          const due = beijingDay(new Date(failedAt)) === day
            ? retryAt(failedAt, acc.id, settings.jitterMinutes) : null;
          db.prepare('INSERT OR IGNORE INTO signin_retry(account_id,day,due) VALUES (?,?,?)').run(acc.id, day, due);
          const retry = db.prepare('SELECT due, used FROM signin_retry WHERE account_id=? AND day=?')
            .get(acc.id, day) as { due: number | null; used: number };
          const next = !retry.used && retry.due !== null ? retry.due : nextDaily();
          setNext(acc.id, next);
          service._audit('scheduler', 'checkin.retry', acc.id, { day, nextRetryAt: retry.used ? null : retry.due });
          continue;
        }
        if (state?.status !== 'pending') {
          setNext(acc.id, nextDaily());
          continue;
        }
        // 待核实仅执行只读查询，保留原有退避与熔断。
        const fail = (db.prepare('SELECT fail_count FROM accounts WHERE id = ?').get(acc.id) as any).fail_count + 1;
        if (fail >= 5) {
          db.prepare("UPDATE accounts SET status = 'suspended', fail_count = ? WHERE id = ?").run(fail, acc.id);
        } else {
          db.prepare('UPDATE accounts SET fail_count = ?, next_run_at = ? WHERE id = ?')
            .run(fail, verificationAt(backoffMinutes(fail) * 60_000), acc.id);
        }
        continue;
      }

      if (result.status === 'failed') continue; // 已挂起
      if (result.status === 'pending') {
        const fail = (db.prepare('SELECT fail_count FROM accounts WHERE id = ?').get(acc.id) as any).fail_count;
        if (fail >= 5) {
          db.prepare("UPDATE accounts SET status = 'suspended' WHERE id = ?").run(acc.id);
        } else {
          setNext(acc.id, verificationAt(fail > 0 ? backoffMinutes(fail) * 60_000 : PENDING_RECHECK_MS));
        }
        continue;
      }
      // success / already / no-activity / needs-action → 次日
      setNext(acc.id, nextDaily());
    }

    const finishedAt = now();
    if (beijingDay(new Date(finishedAt)) !== day) return;
    maybeMaintain(finishedAt, settings, day);
    maybeBackup(finishedAt, settings, day);
  };

  const tick = (): Promise<void> => {
    chain = chain.then(runOnce).catch(() => {});
    return chain;
  };

  return {
    start() {
      if (!timer) timer = setInterval(() => void tick(), TICK_MS);
    },
    stop() {
      if (timer) clearInterval(timer);
      timer = null;
    },
    tick,
    _computeNext: computeNext,
  };
}

export type Scheduler = ReturnType<typeof createScheduler>;
