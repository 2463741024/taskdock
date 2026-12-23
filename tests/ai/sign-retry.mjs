import assert from 'node:assert/strict';
import { test } from 'node:test';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { openDb } from '../../build/ai/dist/db.js';
import { createService, DEFAULT_SETTINGS } from '../../build/ai/dist/service.js';
import { createVault } from '../../build/ai/dist/vault.js';
import { getAdapter } from '../../build/ai/dist/platforms/index.js';
import { PlatformError } from '../../build/ai/dist/errors.js';
import { createScheduler, retryAt } from '../../build/ai/dist/scheduler.js';

const at = (time) => Date.parse(`2026-11-30T${time}:00+08:00`);

test('retry boundaries, deterministic jitter and day clamp', () => {
  for (const [time, due] of [['08:05', '14:05'], ['16:29', '22:29'], ['16:30', '22:30'],
    ['16:31', '22:00'], ['17:59', '22:00'], ['18:00', '22:00'], ['21:59', '22:00']]) {
    assert.equal(retryAt(at(time), 1, 0), at(due));
  }
  assert.equal(retryAt(at('22:00'), 1, 0), null);
  assert.equal(retryAt(at('23:00'), 1, 120), null);
  const late = [];
  for (let id = 1; id <= 1000; id++) {
    const due = retryAt(at('21:59'), id, 120);
    assert.ok(due > at('21:59') && due <= at('23:59'));
    assert.equal(due, retryAt(at('21:59'), id, 120));
    if (due === at('23:59')) late.push(id);
  }
  assert.ok(late.length > 0);
});

test('daily jitter stays inside the requested business day at midnight and day end', () => {
  const scheduler = createScheduler({ service: { _db: { exec() {} } } });
  const now = Date.parse('2026-12-02T12:00:00+08:00');
  const start = Date.parse('2026-12-03T00:00:00+08:00');
  const end = start + 86400_000 - 60_000;
  for (const checkinTime of ['00:00', '23:59']) {
    for (let id = 1; id <= 60; id++) {
      const settings = { checkinTime, jitterMinutes: 120, catchup: false };
      const due = scheduler._computeNext(id, '2026-12-03', settings, now);
      assert.ok(due >= start && due <= end, `${id} ${checkinTime}: ${new Date(due).toISOString()}`);
      assert.equal(due, scheduler._computeNext(id, '2026-12-03', settings, now));
    }
  }
});

test('missed midnight schedule advances to tomorrow without returning a past timestamp', () => {
  const scheduler = createScheduler({ service: { _db: { exec() {} } } });
  const now = Date.parse('2026-12-02T23:54:00+08:00');
  const start = Date.parse('2026-12-03T00:00:00+08:00');
  const settings = { checkinTime: '00:00', jitterMinutes: 120, catchup: false };
  assert.equal(scheduler._computeNext(1, '2026-12-02', settings, now), start);
  assert.equal(scheduler._computeNext(1, '2026-12-03', settings, now), start);
  assert.equal(scheduler._computeNext(1, '2026-12-03', settings, start), start);
  assert.equal(scheduler._computeNext(1, '2026-12-02', { ...settings, catchup: true }, now), now);
});

async function fixture(run) {
  const directory = mkdtempSync(path.join(tmpdir(), 'taskdock-retry-'));
  const db = openDb(directory);
  const adapter = getAdapter('minimax');
  const original = { ...adapter };
  let clock = at('08:00');
  const service = createService({ db, vault: createVault(Buffer.alloc(32, 7)), now: () => clock, dataDir: directory });
  service.updateSettings({ ...DEFAULT_SETTINGS, checkinTime: '08:00', catchup: true, jitterMinutes: 0, autoBackup: false }, 'test');
  adapter.verify = async (cred) => ({ uid: cred.uid });
  adapter.quota = async () => ({ remaining: 10, parts: [], sampledAt: new Date(clock).toISOString() });
  const account = await service.importAccount('minimax', 'default', { uid: 'test', token: 'synthetic' }, 'test');
  service.setAuto(account.id, true, 'test');
  let scheduler = createScheduler({ service, now: () => clock });
  try {
    await run({ db, service, adapter, id: account.id,
      clock: (value) => { clock = value; },
      tick: () => scheduler.tick(),
      restart: () => { scheduler.stop(); scheduler = createScheduler({ service, now: () => clock }); } });
  } finally {
    scheduler.stop();
    Object.assign(adapter, original);
    db.close();
    rmSync(directory, { recursive: true, force: true });
  }
}

test('large account lists continue from the persisted batch cursor after restart', async () => {
  await fixture(async ({ service, adapter, tick, restart }) => {
    adapter.checkinState = async () => ({ status: 'already', amount: 0, message: 'fixture' });
    adapter.claim = async () => ({ status: 'success', amount: 1, message: 'fixture' });
    for (let index = 2; index <= 11; index++) {
      const account = await service.importAccount('minimax', 'default', {
        uid: `fixture-${index}`, token: 'synthetic',
      }, 'test');
      service.setAuto(account.id, true, 'test');
    }
    await tick();
    assert.equal(service.listAccounts().filter(account => account.nextRunAt != null).length, 8);
    restart();
    await tick();
    assert.equal(service.listAccounts().filter(account => account.nextRunAt != null).length, 11);
  });
});

test('pre-submit failure retries once after six hours and survives scheduler restart', async () => {
  await fixture(async ({ db, service, adapter, id, clock, tick, restart }) => {
    let queries = 0, claims = 0;
    adapter.checkinState = async () => { queries++; throw new PlatformError('NETWORK', 'synthetic'); };
    adapter.claim = async () => { claims++; return { status: 'success', amount: 1, message: 'synthetic success' }; };
    await tick();
    assert.equal(service.listAccounts()[0].nextRunAt, at('14:00'));
    assert.equal(service.buildDailySummary('2026-11-30').totals.failed, 1);
    assert.ok(service.listAudit().some(row => row.action === 'checkin.run' && row.detail?.status === 'retryable'));
    restart();
    clock(at('13:59'));
    await tick();
    assert.equal(queries, 1);
    clock(at('14:00'));
    await tick();
    assert.equal(queries, 2);
    restart();
    clock(at('21:00'));
    await tick();
    assert.equal(queries, 2);
    assert.equal(claims, 0);
    assert.equal(db.prepare('SELECT used FROM signin_retry WHERE account_id=?').get(id).used, 1);
  });
});

test('submitted timeout only verifies; never calls claim again', async () => {
  await fixture(async ({ service, adapter, clock, tick }) => {
    let claims = 0, queries = 0;
    adapter.checkinState = async () => { queries++; return { checked: false, claimable: true }; };
    adapter.claim = async () => { claims++; throw new PlatformError('NETWORK', 'synthetic'); };
    await tick();
    assert.equal(service.buildDailySummary('2026-11-30').items[0].journalStatus, 'pending');
    clock(at('09:00'));
    await tick();
    assert.equal(claims, 1);
    assert.equal(queries, 2);
  });
});

test('expired credentials and manual verification are not automatically replayed', async () => {
  for (const code of ['AUTH_EXPIRED', 'FORBIDDEN', 'BUSINESS_REJECTED']) {
    await fixture(async ({ adapter, clock, tick }) => {
      let queries = 0;
      adapter.checkinState = async () => { queries++; throw new PlatformError(code, 'synthetic'); };
      await tick();
      clock(at('14:00'));
      await tick();
      assert.equal(queries, 1);
    });
  }
});

test('late failures and success do not get additional same-day executions', async () => {
  await fixture(async ({ service, adapter, clock, tick }) => {
    let queries = 0;
    adapter.checkinState = async () => { queries++; throw new PlatformError('RATE_LIMITED', 'synthetic'); };
    clock(at('22:01'));
    await tick();
    clock(at('23:59'));
    await tick();
    assert.equal(queries, 1);
    assert.ok(service.listAccounts()[0].nextRunAt > at('23:59'));
  });
});

test('missed previous-day retry waits for the next normal schedule', async () => {
  await fixture(async ({ service, adapter, clock, tick, restart }) => {
    let queries = 0;
    adapter.checkinState = async () => { queries++; throw new PlatformError('NETWORK', 'synthetic'); };
    await tick();
    assert.equal(queries, 1);
    service.updateSettings({ ...DEFAULT_SETTINGS, checkinTime: '11:00', jitterMinutes: 0, catchup: false, autoBackup: false }, 'test');
    restart();
    clock(Date.parse('2026-12-01T08:00:00+08:00'));
    await tick();
    assert.equal(queries, 1);
    assert.equal(service.listAccounts()[0].nextRunAt, Date.parse('2026-12-01T11:00:00+08:00'));
    clock(Date.parse('2026-12-01T11:00:00+08:00'));
    await tick();
    assert.equal(queries, 2);
    assert.equal(service.listAccounts()[0].nextRunAt, Date.parse('2026-12-01T17:00:00+08:00'));
  });
});

test('a missed prior-day slot cannot trigger an early claim in the new day', async () => {
  await fixture(async ({ db, service, adapter, id, clock, tick }) => {
    let claims = 0;
    adapter.checkinState = async () => ({ checked: false, claimable: true });
    adapter.claim = async () => { claims++; return { status: 'success', amount: 1, message: 'synthetic' }; };
    service.updateSettings({ checkinTime: '11:00', catchup: false }, 'test');
    db.prepare('UPDATE accounts SET next_run_at = ? WHERE id = ?').run(at('23:59'), id);
    clock(Date.parse('2026-12-01T00:00:20+08:00'));
    await tick();
    assert.equal(claims, 0);
    assert.equal(service.listAccounts()[0].nextRunAt, Date.parse('2026-12-01T11:00:00+08:00'));
    clock(Date.parse('2026-12-01T11:00:20+08:00'));
    await tick();
    assert.equal(claims, 1);
    assert.equal(service.buildDailySummary('2026-12-01').items[0].journalStatus, 'confirmed');
  });
});

test('rolling a stale slot over honors catchup for the new day only', async () => {
  for (const catchup of [true, false]) {
    await fixture(async ({ db, service, adapter, id, clock, tick }) => {
      let claims = 0;
      adapter.checkinState = async () => ({ checked: false, claimable: true });
      adapter.claim = async () => { claims++; return { status: 'success', amount: 1, message: 'synthetic' }; };
      service.updateSettings({ checkinTime: '11:00', catchup }, 'test');
      db.prepare('UPDATE accounts SET next_run_at = ? WHERE id = ?').run(at('23:59'), id);
      clock(Date.parse('2026-12-01T11:01:00+08:00'));
      await tick();
      assert.equal(claims, catchup ? 1 : 0);
      assert.equal(service.listAccounts()[0].nextRunAt, Date.parse('2026-12-02T11:00:00+08:00'));
    });
  }
});

test('crossing midnight during quota refresh or state verification does not start a claim', async () => {
  for (const stage of ['quota', 'state']) {
    await fixture(async ({ db, service, adapter, id, clock, tick }) => {
      const midnight = Date.parse('2026-12-01T00:00:03+08:00');
      let queries = 0;
      let claims = 0;
      let advanced = false;
      const advance = () => {
        if (!advanced) clock(midnight);
        advanced = true;
      };
      adapter.quota = async () => {
        if (stage === 'quota') advance();
        return { remaining: 10, parts: [], sampledAt: new Date(midnight).toISOString() };
      };
      adapter.checkinState = async () => {
        queries++;
        if (stage === 'state') advance();
        return { checked: false, claimable: true };
      };
      adapter.claim = async () => { claims++; return { status: 'success', amount: 1, message: 'synthetic' }; };
      service.updateSettings({ catchup: false }, 'test');
      db.prepare('UPDATE accounts SET next_run_at = ? WHERE id = ?').run(at('23:59'), id);
      clock(at('23:59'));
      await tick();
      assert.equal(queries, stage === 'state' ? 1 : 0);
      assert.equal(claims, 0);
      assert.equal(db.prepare('SELECT COUNT(*) AS count FROM checkin_journal').get().count, 0);
      await tick();
      assert.equal(claims, 0);
      assert.equal(service.listAccounts()[0].nextRunAt, Date.parse('2026-12-01T08:00:00+08:00'));
    });
  }
});

test('an unconfirmed late submission cannot move the following day ahead of its normal schedule', async () => {
  await fixture(async ({ db, service, adapter, id, clock, tick }) => {
    let claims = 0;
    adapter.checkinState = async () => ({ checked: false, claimable: true });
    adapter.claim = async () => { claims++; throw new PlatformError('NETWORK', 'synthetic'); };
    service.updateSettings({ checkinTime: '11:00', catchup: false }, 'test');
    db.prepare('UPDATE accounts SET next_run_at = ? WHERE id = ?').run(at('23:50'), id);
    clock(at('23:50'));
    await tick();
    assert.equal(claims, 1);
    assert.equal(service.buildDailySummary('2026-11-30').items[0].journalStatus, 'pending');
    assert.equal(service.listAccounts()[0].nextRunAt, Date.parse('2026-12-01T11:00:00+08:00'));
    clock(Date.parse('2026-12-01T00:30:00+08:00'));
    await tick();
    assert.equal(claims, 1);
  });
});

test('only the failed account retries and then succeeds', async () => {
  await fixture(async ({ service, adapter, clock, tick }) => {
    const other = await service.importAccount('minimax', 'default', { uid: 'other', token: 'synthetic' }, 'test');
    service.setAuto(other.id, true, 'test');
    const queries = [], claims = [];
    let first = true;
    adapter.checkinState = async cred => {
      queries.push(cred.uid);
      if (cred.uid === 'other' && first) {
        first = false;
        throw new PlatformError('NETWORK', 'synthetic');
      }
      return { checked: false, claimable: true };
    };
    adapter.claim = async cred => { claims.push(cred.uid); return { status: 'success', amount: 1, message: 'synthetic success' }; };
    await tick();
    clock(at('14:00'));
    await tick();
    assert.deepEqual(queries, ['test', 'other', 'other']);
    assert.deepEqual(claims, ['test', 'other']);
    assert.equal(service.buildDailySummary('2026-11-30').totals.success, 2);
  });
});
