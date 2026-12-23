import { DatabaseSync } from 'node:sqlite';
import fs from 'node:fs';
import path from 'node:path';

const MIGRATIONS: string[] = [
  `
  CREATE TABLE accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL,
    variant TEXT NOT NULL DEFAULT 'default',
    uid TEXT NOT NULL,
    name TEXT,
    secret_enc TEXT NOT NULL,
    auto_enabled INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active',
    expires_at TEXT,
    last_quota_json TEXT,
    last_checkin_day TEXT,
    fail_count INTEGER NOT NULL DEFAULT 0,
    next_run_at INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(provider, variant, uid)
  );
  CREATE TABLE checkin_journal (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    day TEXT NOT NULL,
    status TEXT NOT NULL,
    amount REAL,
    message TEXT,
    detail_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(account_id, day)
  );
  CREATE TABLE history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL,
    provider TEXT NOT NULL,
    day TEXT NOT NULL,
    kind TEXT NOT NULL,
    amount REAL,
    message TEXT,
    at TEXT NOT NULL
  );
  CREATE TABLE snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL,
    at TEXT NOT NULL,
    day TEXT NOT NULL,
    quota_json TEXT NOT NULL
  );
  CREATE TABLE audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    account_id INTEGER,
    detail_json TEXT
  );
  CREATE TABLE settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL
  );
  CREATE TABLE sessions (
    token_hash TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    expires_at INTEGER NOT NULL
  );
  CREATE INDEX idx_history_account_day ON history(account_id, day);
  CREATE INDEX idx_snapshots_account ON snapshots(account_id, at);
  CREATE INDEX idx_journal_account_day ON checkin_journal(account_id, day);
  `,
  `
  CREATE TABLE daily_reports (
    day TEXT PRIMARY KEY,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
  );
  CREATE TABLE todos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL,
    text TEXT NOT NULL,
    done INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    done_at TEXT
  );
  CREATE INDEX idx_todos_day ON todos(day, id);
  `,
];

export const SCHEMA_VERSION = MIGRATIONS.length;

export function applyMigrations(db: DatabaseSync, migrations: readonly string[] = MIGRATIONS): void {
  db.exec('BEGIN IMMEDIATE');
  try {
    db.exec('CREATE TABLE IF NOT EXISTS migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)');
    const current = (db.prepare('SELECT MAX(version) AS v FROM migrations').get() as { v: number | null }).v ?? 0;
    if (current > migrations.length) throw new Error('AI database schema is newer than this build');
    const lookup = db.prepare('SELECT sql FROM sqlite_schema WHERE type = ? AND name = ?');
    const mark = db.prepare('INSERT INTO migrations (version, applied_at) VALUES (?, ?)');
    const canonical = (sql: string) => sql.replace(/\s+/g, ' ').trim().toLowerCase();
    for (let i = current; i < migrations.length; i++) {
      if (i >= 2) {
        db.exec(migrations[i]);
      } else {
        // Only the two published migrations need to reconcile older partial CREATEs.
        for (const statement of migrations[i].trim().split(/;\s*(?=CREATE |$)/).filter(Boolean)) {
          const [, type, name] = /^CREATE (TABLE|INDEX) (\w+)/.exec(statement)!;
          const existing = lookup.get(type.toLowerCase(), name) as { sql: string } | undefined;
          if (!existing) db.exec(statement);
          else if (canonical(existing.sql) !== canonical(statement)) {
            throw new Error(`AI database schema does not match migration ${i + 1}: ${name}`);
          }
        }
      }
      mark.run(i + 1, new Date().toISOString());
    }
    db.exec('COMMIT');
  } catch (error) {
    if (db.isTransaction) db.exec('ROLLBACK');
    throw error;
  }
}

export function openDb(dataDir: string): DatabaseSync {
  fs.mkdirSync(dataDir, { recursive: true });
  const db = new DatabaseSync(path.join(dataDir, 'creditdock.db'));
  try {
    db.exec('PRAGMA busy_timeout = 5000; PRAGMA journal_mode = WAL; PRAGMA foreign_keys = ON;');
    applyMigrations(db);
    return db;
  } catch (error) {
    db.close();
    throw error;
  }
}
