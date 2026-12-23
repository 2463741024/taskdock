import assert from 'node:assert/strict';
import fs, { existsSync, mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from 'node:fs';
import { spawnSync } from 'node:child_process';
import { tmpdir } from 'node:os';
import { fileURLToPath } from 'node:url';
import path from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { test } from 'node:test';
import { gunzipSync, gzipSync } from 'node:zlib';
import { applyMigrations, openDb, SCHEMA_VERSION } from '../../build/ai/dist/db.js';
import { beijingDay, beijingTime, scheduledAfterDay } from '../../build/ai/dist/time.js';
import { createService, DEFAULT_SETTINGS } from '../../build/ai/dist/service.js';
import { createVault } from '../../build/ai/dist/vault.js';

function seed(db, provider, variant, uid) {
  db.prepare(`INSERT INTO accounts (provider,variant,uid,secret_enc,auto_enabled,created_at,updated_at)
    VALUES (?,?,?,'fixture',1,'2000-01-01','2000-01-01')`).run(provider, variant, uid);
}

test('backup is keyless by default and an opt-in backup restores encrypted data', () => {
  const directory = mkdtempSync(path.join(tmpdir(), 'taskdock-backup-'));
  try {
    const key = Buffer.alloc(32, 23);
    writeFileSync(path.join(directory, 'master.key'), key);
    const db = openDb(directory);
    try {
      const vault = createVault(key);
      const service = createService({ db, vault, dataDir: directory });
      seed(db, 'minimax', 'default', 'fixture');
      db.prepare("UPDATE accounts SET secret_enc=? WHERE uid='fixture'")
        .run(vault.seal('placeholder', 'fixture'));
      assert.equal(service.runBackup({keep: 2, includeKey: false}, 'test').keyFile, null);
      const backup = service.runBackup({keep: 2, includeKey: true}, 'test');
      const destination = path.join(directory, 'restored.db');
      writeFileSync(destination, gunzipSync(readFileSync(path.join(backup.dir, backup.name))));
      const restored = new DatabaseSync(destination);
      try {
        const restoredKey = readFileSync(path.join(backup.dir, backup.keyFile));
        const envelope = restored.prepare("SELECT secret_enc FROM accounts WHERE uid='fixture'").get().secret_enc;
        assert.equal(createVault(restoredKey).open(envelope, 'fixture'), 'placeholder');
      } finally {
        restored.close();
      }
    } finally {
      db.close();
    }
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
});

test('a partial backup write cannot replace a verified backup or advance backup state', (t) => {
  const directory = mkdtempSync(path.join(tmpdir(), 'taskdock-backup-failure-'));
  const db = openDb(directory);
  try {
    const service = createService({ db, vault: createVault(Buffer.alloc(32)), dataDir: directory });
    const good = service.runBackup({keep: 1, includeKey: false}, 'test');
    writeFileSync(path.join(good.dir, 'creditmate-truncated.db.gz'), gzipSync('fixture').subarray(0, 10));
    writeFileSync(path.join(good.dir, 'creditmate-invalid-db.db.gz'),
      gzipSync(Buffer.from('SQLite format 3\0broken')));
    const write = fs.writeFileSync;
    const writeFailure = t.mock.method(fs, 'writeFileSync', (file, data, opts) => {
      if (String(file).endsWith('.db.gz')) {
        write(file, data.subarray(0, 12), opts);
        throw Object.assign(new Error('fixture disk full'), { code: 'ENOSPC' });
      }
      return write(file, data, opts);
    });
    assert.throws(() => service.runBackup({keep: 1, includeKey: false}, 'test'), /disk full/);
    writeFailure.mock.restore();
    assert.equal(readdirSync(good.dir).filter(name => name.startsWith('.backup-')).length, 0);
    assert.deepEqual(service.listBackups().files.map(file => file.name), [good.name]);
    assert.equal(db.prepare("SELECT count(*) AS n FROM audit WHERE action='backup.run'").get().n, 1);
    const replacement = service.runBackup({keep: 2, includeKey: false}, 'test');
    assert.deepEqual(new Set(service.listBackups().files.map(file => file.name)), new Set([good.name, replacement.name]));
    assert.ok(existsSync(path.join(good.dir, good.name)));
  } finally {
    db.close();
    rmSync(directory, { recursive: true, force: true });
  }
});

test('bridge refuses an existing account database without its key and leaves it intact', () => {
  const directory = mkdtempSync(path.join(tmpdir(), 'taskdock-key-recovery-'));
  const key = path.join(directory, 'master.key');
  const database = path.join(directory, 'creditdock.db');
  const bridge = new URL('../../build/ai/dist/bridge.js', import.meta.url);
  const run = () => spawnSync(process.execPath, [fileURLToPath(bridge),
    directory], {input: '{"command":"status"}\n', encoding: 'utf8', timeout: 10000});
  try {
    const db = openDb(directory);
    seed(db, 'minimax', 'default', 'fixture');
    db.close();
    const original = readFileSync(database);
    const missing = run();
    assert.equal(missing.status, 1, missing.stderr);
    assert.match(JSON.parse(missing.stdout).error, /恢复.*master\.key/);
    assert.equal(existsSync(key), false);
    assert.deepEqual(readFileSync(database), original);
    writeFileSync(key, Buffer.alloc(31));
    assert.match(JSON.parse(run().stdout).error, /密钥文件无效/);
    writeFileSync(key, Buffer.alloc(32));
    const restored = run();
    assert.equal(restored.status, 0, restored.stderr);
    assert.equal(JSON.parse(restored.stdout).result.accounts[0].uid, 'fixture');
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
});

test('a published v1 database upgrades once and later DDL executes transactionally', () => {
  const directory = mkdtempSync(path.join(tmpdir(), 'taskdock-v1-'));
  try {
    const legacy = openDb(directory);
    seed(legacy, 'minimax', 'default', 'retained');
    legacy.exec('DROP TABLE daily_reports; DROP TABLE todos; DELETE FROM migrations WHERE version = 2;');
    legacy.close();
    const db = openDb(directory);
    try {
      const future = `ALTER TABLE accounts ADD COLUMN extra TEXT;
        CREATE TRIGGER stamp_extra AFTER UPDATE OF name ON accounts BEGIN
          UPDATE accounts SET extra='applied; once' WHERE id=NEW.id;
        END;`;
      applyMigrations(db, ['', '', future]);
      applyMigrations(db, ['', '', future]);
      db.exec("UPDATE accounts SET name='fixture'");
      assert.equal(db.prepare('SELECT extra FROM accounts WHERE uid=?').get('retained').extra, 'applied; once');
      assert.throws(() => applyMigrations(db, ['', '', future,
        'CREATE TABLE transient (id INTEGER); ALTER TABLE missing ADD COLUMN broken TEXT;']));
      assert.equal(db.prepare("SELECT 1 FROM sqlite_schema WHERE name='transient'").get(), undefined);
      assert.equal(db.prepare('SELECT MAX(version) AS v FROM migrations').get().v, 3);
    } finally {
      db.close();
    }
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
});

test('bridge skip flag follows the scheduler Beijing midnight', () => {
  const midnight = beijingTime('2026-12-06', '00:00');
  assert.equal(beijingDay(new Date(midnight - 1)), '2026-12-05');
  assert.equal(beijingDay(new Date(midnight)), '2026-12-06');
  assert.equal(scheduledAfterDay('2026-12-05', midnight - 1), false);
  assert.equal(scheduledAfterDay('2026-12-05', midnight), true);
  assert.equal(scheduledAfterDay('2026-12-06', midnight), false);
  assert.equal(scheduledAfterDay('2026-12-06', null), false);
});

test('legacy interrupted migration is completed without losing existing records', () => {
  const directory = mkdtempSync(path.join(tmpdir(), 'taskdock-recovery-'));
  try {
    const complete = openDb(directory);
    const schema = complete.prepare("SELECT sql FROM sqlite_schema WHERE name = 'accounts'").get().sql;
    complete.close();
    const partial = new DatabaseSync(path.join(directory, 'creditdock.db'));
    partial.exec(`DROP TABLE checkin_journal; DROP TABLE accounts; ${schema}; DELETE FROM migrations`);
    seed(partial, 'minimax', 'default', 'kept');
    partial.close();
    const reopened = openDb(directory);
    try {
      assert.equal(reopened.prepare('SELECT MAX(version) AS v FROM migrations').get().v, SCHEMA_VERSION);
      assert.equal(reopened.prepare('SELECT uid FROM accounts').get().uid, 'kept');
      assert.equal(reopened.prepare('SELECT count(*) AS n FROM checkin_journal').get().n, 0);
    } finally {
      reopened.close();
    }
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
});

test('migration rolls back its writes if a pre-existing object does not match', () => {
  const directory = mkdtempSync(path.join(tmpdir(), 'taskdock-recovery-'));
  const dbFile = path.join(directory, 'creditdock.db');
  try {
    const invalid = new DatabaseSync(dbFile);
    invalid.exec('CREATE TABLE checkin_journal (legacy TEXT);');
    invalid.close();
    assert.throws(() => openDb(directory), /schema does not match/);
    const unchanged = new DatabaseSync(dbFile);
    try {
      assert.equal(unchanged.prepare('SELECT name FROM sqlite_schema WHERE name = ?').get('accounts'), undefined);
      assert.equal(unchanged.prepare('SELECT name FROM sqlite_schema WHERE name = ?').get('migrations'), undefined);
    } finally {
      unchanged.close();
    }
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
});

test('historical accounts remain visible and removable without running unsupported operations', async () => {
  const directory = mkdtempSync(path.join(tmpdir(), 'taskdock-legacy-account-'));
  const db = openDb(directory);
  try {
    const service = createService({ db, vault: createVault(Buffer.alloc(32)) });
    seed(db, 'minimax', 'default', 'supported');
    seed(db, 'minimax', 'removed', 'legacy');
    const [supported, legacy] = service.listAccounts();
    assert.equal(supported.supported, true);
    assert.equal(legacy.supported, false);
    assert.equal(legacy.status, 'unsupported');
    assert.equal(legacy.autoEnabled, false);
    assert.equal(service.buildDailySummary().items.length, 2);
    await assert.rejects(service.refreshQuota(legacy.id, 'test'), /不支持/);
    service.removeAccount(legacy.id, 'test');
    assert.equal(service.listAccounts().length, 1);
  } finally {
    db.close();
    rmSync(directory, { recursive: true, force: true });
  }
});

test('AI settings reject invalid clock values and schedule old invalid rows with the default', () => {
  const directory = mkdtempSync(path.join(tmpdir(), 'taskdock-clock-'));
  const db = openDb(directory);
  try {
    const service = createService({ db, vault: createVault(Buffer.alloc(32)) });
    db.prepare("INSERT INTO settings VALUES ('scheduler', ?)").run(JSON.stringify({checkinTime: '99:99'}));
    assert.equal(service.getSettings().checkinTime, DEFAULT_SETTINGS.checkinTime);
    for (const checkinTime of ['23:60', '24:00', '00:00\n', null, 1100]) {
      assert.throws(() => service.updateSettings({ checkinTime }, 'test'), /签到时间/);
    }
    assert.equal(service.updateSettings({ checkinTime: '23:59' }, 'test').checkinTime, '23:59');
  } finally {
    db.close();
    rmSync(directory, { recursive: true, force: true });
  }
});
