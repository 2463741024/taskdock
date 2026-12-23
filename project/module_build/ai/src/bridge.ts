import { randomBytes } from 'node:crypto';
import { existsSync, linkSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { createInterface } from 'node:readline';
import { DatabaseSync } from 'node:sqlite';
import { openDb } from './db.js';
import { PlatformError } from './errors.js';
import { catalog } from './platforms/index.js';
import { createScheduler } from './scheduler.js';
import { createService } from './service.js';
import { scheduledAfterDay } from './time.js';
import { createVault } from './vault.js';

process.umask(0o077);
const directory = process.argv[2];
if (!directory) throw new Error('Missing data directory');
mkdirSync(directory, { recursive: true, mode: 0o700 });
const keyFile = join(directory, 'master.key');
function readKey(): Buffer {
  if (!existsSync(keyFile)) {
    const file = join(directory, 'creditdock.db');
    if (existsSync(file)) {
      const existing = new DatabaseSync(file, { readOnly: true });
      try {
        const accounts = existing.prepare("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='accounts'").get();
        if (accounts && existing.prepare('SELECT 1 FROM accounts LIMIT 1').get()) {
          throw new PlatformError('FORMAT', 'AI 数据库已有账号。请恢复与该数据库对应的 master.key 后重启 AI 插件');
        }
      } finally {
        existing.close();
      }
    }
    const stage = mkdtempSync(join(directory, '.key-'));
    try {
      const staged = join(stage, 'master.key');
      writeFileSync(staged, randomBytes(32), { flag: 'wx', mode: 0o600, flush: true });
      linkSync(staged, keyFile);
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== 'EEXIST') throw error;
    } finally {
      rmSync(stage, { recursive: true, force: true });
    }
  }
  const key = readFileSync(keyFile);
  if (key.length !== 32) throw new PlatformError('FORMAT', 'AI 密钥文件无效。请恢复与数据库对应的 master.key');
  return key;
}

let key: Buffer;
try {
  key = readKey();
} catch (error) {
  if (!(error instanceof PlatformError)) throw error;
  const requests = createInterface({ input: process.stdin, crlfDelay: Infinity });
  for await (const _ of requests) {
    process.stdout.write(JSON.stringify({ error: error.message, code: error.code }) + '\n');
  }
  process.exit(1);
}
const db = openDb(directory);
const service = createService({ db, vault: createVault(key), dataDir: directory });
const scheduler = createScheduler({ service });
const actor = 'web';

function daily(day?: string) {
  const summary = service.buildDailySummary(day);
  const accounts = new Map(service.listAccounts().map((account) => [account.id, account]));
  return { ...summary, items: summary.items.map((item) => ({
    ...item, canClaim: accounts.get(item.id)?.canClaim ?? false,
    nextRunAt: accounts.get(item.id)?.nextRunAt ?? null,
    skippedToday: !item.journalStatus && scheduledAfterDay(summary.day, accounts.get(item.id)?.nextRunAt),
  })) };
}

async function dispatch(command: string, args: any): Promise<unknown> {
  switch (command) {
    case 'status': return {
      catalog: catalog(), accounts: service.listAccounts(), stats: service.stats(7),
      history: service.listAudit(250).filter((row) => row.action === 'checkin.run').slice(0, 80),
      daily: daily(), settings: service.getSettings(),
    };
    case 'daily':
      if (args.day !== undefined && !/^\d{4}-\d{2}-\d{2}$/.test(args.day)) {
        throw new PlatformError('UNSUPPORTED', '日报日期无效');
      }
      return daily(args.day);
    case 'import': return service.importAccount(args.provider, args.variant, args.fields, actor);
    case 'authStart': return service.startAuthFlow(args.provider, args.variant);
    case 'authPoll': return service.pollAuthFlow(args.flowId, actor);
    case 'quota': return service.refreshQuota(args.id, actor);
    case 'check': return service.runCheckin(args.id, actor);
    case 'auto': {
      const account = service.setAuto(args.id, args.enabled, actor);
      if (!args.enabled) db.prepare('UPDATE accounts SET next_run_at = NULL WHERE id = ?').run(args.id);
      return account;
    }
    case 'resume': return service.resume(args.id, actor);
    case 'remove': return service.removeAccount(args.id, actor);
    case 'settings': {
      // Preserve backoff for submissions still being confirmed.
      const before = service.getSettings();
      const result = service.updateSettings(args, actor);
      if (before.checkinTime !== result.checkinTime || before.jitterMinutes !== result.jitterMinutes
          || before.catchup !== result.catchup) {
        const day = service.buildDailySummary().day;
        db.prepare("UPDATE accounts SET next_run_at = NULL WHERE id NOT IN "
          + "(SELECT account_id FROM checkin_journal WHERE day = ? AND status = 'pending')").run(day);
      }
      return result;
    }
    case 'tick':
      await scheduler.tick();
      return daily();
    default: throw new PlatformError('UNSUPPORTED', '未知的操作');
  }
}

const lines = createInterface({ input: process.stdin, crlfDelay: Infinity });
for await (const line of lines) {
  let response;
  try {
    const { command, args } = JSON.parse(line);
    response = { result: (await dispatch(command, args)) ?? null };
  } catch (error) {
    response = error instanceof PlatformError
      ? { error: error.message, code: error.code }
      : { error: 'AI 平台服务处理失败' };
  }
  process.stdout.write(JSON.stringify(response) + '\n');
}
db.close();
