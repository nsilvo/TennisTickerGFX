/** Platform for running the app core under Node (tests): node:sqlite + in-memory secrets. */
import { DatabaseSync } from 'node:sqlite';
import { randomUUID } from 'node:crypto';
import type { Platform, SqlDb, SqlValue } from '../src/core/platform';

export function nodeDb(file: string): SqlDb {
  const db = new DatabaseSync(file);
  return {
    async exec(sql) { db.exec(sql); },
    async run(sql, params: SqlValue[] = []) { db.prepare(sql).run(...params); },
    async all<T>(sql: string, params: SqlValue[] = []) { return db.prepare(sql).all(...params) as T[]; },
    async first<T>(sql: string, params: SqlValue[] = []) { return (db.prepare(sql).get(...params) as T) ?? null; },
    async transaction(fn) {
      db.exec('BEGIN');
      try { await fn(); db.exec('COMMIT'); } catch (e) { db.exec('ROLLBACK'); throw e; }
    },
  };
}

export function nodePlatform(file: string, secrets = new Map<string, string>(), name = 'node-test') {
  const p: Platform & { skewMs: number; secretMap: Map<string, string> } = {
    db: nodeDb(file),
    secretMap: secrets,
    secrets: {
      async get(k) { return secrets.get(k) ?? null; },
      async set(k, v) { secrets.set(k, v); },
      async remove(k) { secrets.delete(k); },
    },
    skewMs: 0,
    uuid: () => randomUUID(),
    now() { return Date.now() + p.skewMs; },
    deviceInfo: { name, platform: 'node', app_version: '1.0.0-test' },
    async status() { return { battery: 0.8, signal: 'wifi' }; },
  };
  return p;
}
