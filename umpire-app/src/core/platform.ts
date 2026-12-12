/**
 * What the core needs from the platform. The app plugs in expo-sqlite / expo-secure-store /
 * expo-crypto (src/platform/expo.ts); the sync test plugs in node:sqlite and memory.
 */
export type SqlValue = string | number | null;

export interface SqlDb {
  exec(sql: string): Promise<void>;
  run(sql: string, params?: SqlValue[]): Promise<void>;
  all<T>(sql: string, params?: SqlValue[]): Promise<T[]>;
  first<T>(sql: string, params?: SqlValue[]): Promise<T | null>;
  /** Run `fn` inside BEGIN/COMMIT (rolled back on error). Calls are serialised by the caller. */
  transaction(fn: () => Promise<void>): Promise<void>;
}

/** Small secrets (tokens, signing key), kept in the OS keychain / keystore on a phone. */
export interface SecretStore {
  get(key: string): Promise<string | null>;
  set(key: string, value: string): Promise<void>;
  remove(key: string): Promise<void>;
}

export interface Platform {
  db: SqlDb;
  secrets: SecretStore;
  uuid(): string;
  now(): number;           // ms since epoch (device clock)
  deviceInfo: { name: string; platform: string; app_version: string };
  /** Optional readings sent with each sync for the referee's device view. */
  status?(): Promise<{ battery?: number | null; signal?: string }>;
}

/** Serialise async work (all DB writes go through one queue, so a tap is never interleaved). */
export class Mutex {
  private tail: Promise<unknown> = Promise.resolve();
  run<T>(fn: () => Promise<T>): Promise<T> {
    const next = this.tail.then(fn, fn);
    this.tail = next.catch(() => undefined);
    return next;
  }
}
