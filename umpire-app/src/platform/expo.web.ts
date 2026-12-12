/**
 * Browser build (for previews and screenshots only - umpires use the phone app):
 * expo-sqlite's web build for the store, localStorage for the tokens.
 */
import * as SQLite from 'expo-sqlite';
import type { Platform, SqlDb } from '../core/platform';

async function openDb(): Promise<SqlDb> {
  const db = await SQLite.openDatabaseAsync('umpire.db');
  return {
    exec: sql => db.execAsync(sql),
    run: async (sql, params = []) => { await db.runAsync(sql, params); },
    all: (sql, params = []) => db.getAllAsync(sql, params),
    first: (sql, params = []) => db.getFirstAsync(sql, params),
    async transaction(fn) {
      await db.execAsync('BEGIN');
      try { await fn(); await db.execAsync('COMMIT'); } catch (e) { await db.execAsync('ROLLBACK'); throw e; }
    },
  };
}

export async function createExpoPlatform(): Promise<Platform> {
  return {
    db: await openDb(),
    secrets: {
      get: async k => localStorage.getItem('umpire.' + k),
      set: async (k, v) => localStorage.setItem('umpire.' + k, v),
      remove: async k => localStorage.removeItem('umpire.' + k),
    },
    uuid: () => crypto.randomUUID(),
    now: () => Date.now(),
    deviceInfo: { name: 'Browser preview', platform: 'web', app_version: '1.0.0' },
  };
}
