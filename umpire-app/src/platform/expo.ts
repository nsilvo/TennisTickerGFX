/** The phone platform: expo-sqlite (scores + outbox), expo-secure-store (tokens), expo-crypto. */
import * as Application from 'expo-application';
import * as Crypto from 'expo-crypto';
import * as Device from 'expo-device';
import * as SecureStore from 'expo-secure-store';
import * as SQLite from 'expo-sqlite';
import NetInfo from '@react-native-community/netinfo';
import { Platform as RNPlatform } from 'react-native';
import type { Platform, SqlDb } from '../core/platform';

const SECURE_OPTS: SecureStore.SecureStoreOptions = { keychainAccessible: SecureStore.AFTER_FIRST_UNLOCK_THIS_DEVICE_ONLY };
const DB_NAME = 'umpire.db';

/** The database key: random per install, kept in the Keychain / Keystore (never in the database). */
async function databaseKey(): Promise<string> {
  let key = await SecureStore.getItemAsync('db_key', SECURE_OPTS);
  if (!key) {
    key = Array.from(Crypto.getRandomBytes(32), b => b.toString(16).padStart(2, '0')).join('');
    await SecureStore.setItemAsync('db_key', key, SECURE_OPTS);
  }
  return key;
}

/** Open the encrypted (SQLCipher) database. */
async function openEncrypted(): Promise<SQLite.SQLiteDatabase> {
  const key = await databaseKey();
  let db = await SQLite.openDatabaseAsync(DB_NAME);
  try {
    await db.execAsync(`PRAGMA key = "x'${key}'";`);
    await db.getFirstAsync('SELECT count(*) FROM sqlite_master');
  } catch {
    // The key no longer opens it (keychain reset): the data can't be read by anyone, start afresh
    await db.closeAsync().catch(() => undefined);
    await SQLite.deleteDatabaseAsync(DB_NAME);
    db = await SQLite.openDatabaseAsync(DB_NAME);
    await db.execAsync(`PRAGMA key = "x'${key}'";`);
  }
  return db;
}

async function openDb(): Promise<SqlDb> {
  const db = await openEncrypted();
  // WAL: a crash mid-write never corrupts the score; synchronous=FULL: a saved tap survives power loss
  await db.execAsync('PRAGMA journal_mode = WAL; PRAGMA synchronous = FULL;');
  return {
    exec: sql => db.execAsync(sql),
    run: async (sql, params = []) => { await db.runAsync(sql, params); },
    all: (sql, params = []) => db.getAllAsync(sql, params),
    first: (sql, params = []) => db.getFirstAsync(sql, params),
    async transaction(fn) {
      await db.execAsync('BEGIN IMMEDIATE');
      try {
        await fn();
        await db.execAsync('COMMIT');
      } catch (e) {
        await db.execAsync('ROLLBACK');
        throw e;
      }
    },
  };
}

export async function createExpoPlatform(): Promise<Platform> {
  return {
    db: await openDb(),
    secrets: {
      get: k => SecureStore.getItemAsync(k, SECURE_OPTS),
      set: (k, v) => SecureStore.setItemAsync(k, v, SECURE_OPTS),
      remove: k => SecureStore.deleteItemAsync(k, SECURE_OPTS),
    },
    uuid: () => Crypto.randomUUID(),
    now: () => Date.now(),
    deviceInfo: {
      name: Device.modelName || Device.deviceName || 'Phone',
      platform: `${RNPlatform.OS} ${Device.osVersion || ''}`.trim(),
      app_version: Application.nativeApplicationVersion || '1.0.0',
    },
    async status() {
      const net = await NetInfo.fetch();
      return { signal: net.type + (net.isInternetReachable === false ? ' (no internet)' : '') };
    },
  };
}
