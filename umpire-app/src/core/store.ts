/**
 * On-device store. Every scoring tap is written here (event + new score, in one
 * transaction) before the screen changes, so nothing is lost if the app is closed, the
 * phone restarts or the server is down. The sync engine sends the unsent events later.
 */
import { applyEvent, EventData, EventType, stateHash } from '../engine/actions';
import type { State } from '../engine/scoring';
import type { Account } from './api';
import { Mutex, Platform, SqlValue } from './platform';

export interface MatchCard {
  matchid: string; court: string; matchname: string; tname: string; sport: 'tennis' | 'padel';
  player1: string; player2: string; status: string; schedtime: string; score: string;
  scoring_active: boolean; confirmed: boolean; can_score: boolean; reason: string;
  /** Referee resets so far: a copy from an earlier epoch is out of date and gets wiped. */
  epoch?: number;
  /** The tournament's ball changes ('' none, or "first/every"); null/absent when the tournament has none set. */
  balls?: string | null;
  lease: { held: boolean; mine?: boolean; holder_name?: string; takeover_requested_by?: string };
}

export interface Blocked { code: string; error: string; event_id: string; lease?: any }

export interface LocalMatch {
  matchid: string;
  card: MatchCard;
  padel: boolean;
  state: State | null;
  hash: string;
  deviceId: string;
  nextSeq: number;
  serverHash: string;
  serverSummary: any;
  agree: boolean | null;       // server's score matches ours (null: not checked yet)
  blocked: Blocked | null;     // the server refused an event; syncing this match waits for the umpire
  lastSyncMs: number;
  lastError: string;
  updatedMs: number;
  archived: boolean;
  epoch: number;               // the server's reset count this copy belongs to
}

export interface LocalEvent {
  id: string; matchid: string; device_id: string; seq: number; type: EventType; data: EventData;
  at: number; hash_after: string; sent: number; srv_seq: number | null; received_ms: number | null;
  srv_hash: string | null; attempts: number;
}

const SCHEMA = `
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS matches (
  matchid TEXT PRIMARY KEY, card TEXT NOT NULL, padel INTEGER NOT NULL DEFAULT 0,
  state TEXT, hash TEXT NOT NULL DEFAULT '', device_id TEXT NOT NULL DEFAULT '',
  next_seq INTEGER NOT NULL DEFAULT 1, server_hash TEXT NOT NULL DEFAULT '', server_summary TEXT,
  agree INTEGER, blocked TEXT, last_sync_ms INTEGER NOT NULL DEFAULT 0, last_error TEXT NOT NULL DEFAULT '',
  updated_ms INTEGER NOT NULL DEFAULT 0, archived INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS events (
  id TEXT PRIMARY KEY, matchid TEXT NOT NULL, device_id TEXT NOT NULL, seq INTEGER NOT NULL,
  type TEXT NOT NULL, data TEXT NOT NULL, at INTEGER NOT NULL, hash_after TEXT NOT NULL,
  sent INTEGER NOT NULL DEFAULT 0, srv_seq INTEGER, received_ms INTEGER, srv_hash TEXT,
  attempts INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS events_by_match ON events(matchid, seq);
CREATE INDEX IF NOT EXISTS events_pending ON events(sent, matchid);
CREATE TABLE IF NOT EXISTS notes (
  id TEXT PRIMARY KEY, matchid TEXT NOT NULL, kind TEXT NOT NULL, data TEXT NOT NULL, at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS notes_by_match ON notes(matchid, at);
`;

/**
 * Things the umpire records that don't change the score (a let, a timer adjustment, a colour
 * or ends change). Kept on the device and shown in the match log; not sent to the server yet.
 */
export interface LocalNote { id: string; matchid: string; kind: string; data: Record<string, unknown>; at: number }

type Row = Record<string, any>;

function toMatch(r: Row): LocalMatch {
  return {
    matchid: r.matchid, card: JSON.parse(r.card), padel: !!r.padel,
    state: r.state ? JSON.parse(r.state) : null, hash: r.hash, deviceId: r.device_id, nextSeq: r.next_seq,
    serverHash: r.server_hash, serverSummary: r.server_summary ? JSON.parse(r.server_summary) : null,
    agree: r.agree === null || r.agree === undefined ? null : !!r.agree,
    blocked: r.blocked ? JSON.parse(r.blocked) : null, lastSyncMs: r.last_sync_ms, lastError: r.last_error,
    updatedMs: r.updated_ms, archived: !!r.archived, epoch: r.epoch ?? 0,
  };
}
function toEvent(r: Row): LocalEvent {
  return { ...(r as LocalEvent), data: JSON.parse(r.data) };
}

export class Store {
  private lock = new Mutex();
  private listeners = new Set<(matchid: string | null) => void>();

  constructor(private p: Platform) {}

  async init() {
    await this.p.db.exec(SCHEMA);
    // Columns added after the first release
    const cols = (await this.p.db.all<Row>('PRAGMA table_info(matches)')).map(c => c.name);
    if (!cols.includes('epoch')) await this.p.db.exec('ALTER TABLE matches ADD COLUMN epoch INTEGER NOT NULL DEFAULT 0');
  }

  /** Called after any change (matchid null: the list changed). */
  subscribe(fn: (matchid: string | null) => void) {
    this.listeners.add(fn);
    return () => { this.listeners.delete(fn); };
  }
  emit(matchid: string | null) { this.listeners.forEach(fn => { try { fn(matchid); } catch { /* UI listener */ } }); }

  // ---- key/value (account, settings) -------------------------------------------------
  async getKv<T>(key: string): Promise<T | null> {
    const r = await this.p.db.first<Row>('SELECT value FROM kv WHERE key=?', [key]);
    return r ? JSON.parse(r.value) : null;
  }
  async setKv(key: string, value: unknown) {
    await this.lock.run(() => value === null
      ? this.p.db.run('DELETE FROM kv WHERE key=?', [key])
      : this.p.db.run('INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                      [key, JSON.stringify(value)]));
  }
  getAccount() { return this.getKv<Account>('account'); }
  setAccount(a: Account | null) { return this.setKv('account', a); }

  // ---- matches ---------------------------------------------------------------------
  async getMatch(matchid: string): Promise<LocalMatch | null> {
    const r = await this.p.db.first<Row>('SELECT * FROM matches WHERE matchid=?', [matchid]);
    return r ? toMatch(r) : null;
  }
  async listMatches(includeArchived = false): Promise<LocalMatch[]> {
    const rows = await this.p.db.all<Row>(
      `SELECT * FROM matches ${includeArchived ? '' : 'WHERE archived=0'} ORDER BY updated_ms DESC`);
    return rows.map(toMatch);
  }
  /** Keep the server's match card (names, court) for a match this device scores. */
  async saveCard(card: MatchCard) {
    await this.lock.run(async () => {
      const existing = await this.p.db.first<Row>('SELECT matchid FROM matches WHERE matchid=?', [card.matchid]);
      if (existing) {
        await this.p.db.run('UPDATE matches SET card=? WHERE matchid=?', [JSON.stringify(card), card.matchid]);
      } else {
        await this.p.db.run('INSERT INTO matches (matchid, card, padel, updated_ms, epoch) VALUES (?, ?, ?, ?, ?)',
                            [card.matchid, JSON.stringify(card), card.sport === 'padel' ? 1 : 0, this.p.now(), card.epoch || 0]);
      }
    });
    this.emit(null);
  }
  async updateMatch(matchid: string, fields: Partial<Record<string, SqlValue>>) {
    const keys = Object.keys(fields);
    if (!keys.length) return;
    await this.lock.run(() => this.p.db.run(
      `UPDATE matches SET ${keys.map(k => `${k}=?`).join(', ')} WHERE matchid=?`,
      [...keys.map(k => fields[k] as SqlValue), matchid]));
    this.emit(matchid);
  }

  /**
   * Score one action: apply it to the stored score and save the event and the new score in
   * one transaction. Resolves with the new match once it is safely on the device.
   */
  async record(matchid: string, deviceId: string, type: EventType, data: EventData = {}, serverNowMs?: number): Promise<LocalMatch> {
    const result = await this.lock.run(async () => {
      const row = await this.p.db.first<Row>('SELECT * FROM matches WHERE matchid=?', [matchid]);
      if (!row) throw new Error('Match not on this device.');
      const m = toMatch(row);
      const state = applyEvent(m.state ? m.state : null, type, data, m.padel);
      const hash = stateHash(state);
      const id = this.p.uuid();
      const at = Math.round(serverNowMs ?? this.p.now());
      const seq = m.deviceId === deviceId ? m.nextSeq : await this.nextSeqFor(matchid, deviceId);
      await this.p.db.transaction(async () => {
        await this.p.db.run(
          'INSERT INTO events (id, matchid, device_id, seq, type, data, at, hash_after) VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
          [id, matchid, deviceId, seq, type, JSON.stringify(data), at, hash]);
        await this.p.db.run(
          'UPDATE matches SET state=?, hash=?, device_id=?, next_seq=?, updated_ms=?, agree=NULL, archived=0 WHERE matchid=?',
          [JSON.stringify(state), hash, deviceId, seq + 1, this.p.now(), matchid]);
      });
      return { ...m, state, hash, deviceId, nextSeq: seq + 1, agree: null, updatedMs: this.p.now() };
    });
    this.emit(matchid);
    return result;
  }

  private async nextSeqFor(matchid: string, deviceId: string) {
    const r = await this.p.db.first<Row>('SELECT MAX(seq) AS s FROM events WHERE matchid=? AND device_id=?', [matchid, deviceId]);
    return (r?.s || 0) + 1;
  }

  /**
   * After signing in again (a new device id on the server), give unsent events from the old
   * sign-in fresh sequence numbers under the new one, so the server's gap check stays clean.
   */
  async adoptPending(deviceId: string) {
    await this.lock.run(async () => {
      const matches = await this.p.db.all<Row>(
        'SELECT DISTINCT matchid FROM events WHERE sent=0 AND device_id<>?', [deviceId]);
      for (const { matchid } of matches) {
        let seq = await this.nextSeqFor(matchid, deviceId);
        const pending = await this.p.db.all<Row>(
          'SELECT id FROM events WHERE matchid=? AND sent=0 AND device_id<>? ORDER BY seq, at', [matchid, deviceId]);
        await this.p.db.transaction(async () => {
          for (const e of pending) {
            await this.p.db.run('UPDATE events SET device_id=?, seq=? WHERE id=?', [deviceId, seq++, e.id]);
          }
          await this.p.db.run('UPDATE matches SET device_id=?, next_seq=? WHERE matchid=?', [deviceId, seq, matchid]);
        });
      }
    });
    this.emit(null);
  }

  // ---- events / outbox ---------------------------------------------------------------
  async pending(matchid: string, deviceId: string, limit = 200): Promise<LocalEvent[]> {
    const rows = await this.p.db.all<Row>(
      'SELECT * FROM events WHERE matchid=? AND device_id=? AND sent=0 ORDER BY seq LIMIT ?', [matchid, deviceId, limit]);
    return rows.map(toEvent);
  }
  async pendingCount(matchid?: string): Promise<number> {
    const r = await this.p.db.first<Row>(
      `SELECT COUNT(*) AS n FROM events WHERE sent=0 ${matchid ? 'AND matchid=?' : ''}`, matchid ? [matchid] : []);
    return r?.n || 0;
  }
  async matchesWithPending(): Promise<string[]> {
    const rows = await this.p.db.all<Row>('SELECT DISTINCT matchid FROM events WHERE sent=0');
    return rows.map(r => r.matchid);
  }
  async events(matchid: string): Promise<LocalEvent[]> {
    const rows = await this.p.db.all<Row>('SELECT * FROM events WHERE matchid=? ORDER BY at, seq', [matchid]);
    return rows.map(toEvent);
  }
  async markSent(receipts: { id: string; srv_seq?: number; received_ms?: number; hash?: string }[]) {
    if (!receipts.length) return;
    await this.lock.run(() => this.p.db.transaction(async () => {
      for (const r of receipts) {
        await this.p.db.run('UPDATE events SET sent=1, srv_seq=?, received_ms=?, srv_hash=? WHERE id=?',
                            [r.srv_seq ?? null, r.received_ms ?? null, r.hash ?? null, r.id]);
      }
    }));
  }
  async bumpAttempts(ids: string[]) {
    if (!ids.length) return;
    await this.lock.run(() => this.p.db.run(
      `UPDATE events SET attempts=attempts+1 WHERE id IN (${ids.map(() => '?').join(',')})`, ids));
  }
  /**
   * The server says it does not hold these of our events (a lost upload, or a server whose
   * database was restored): mark them unsent so they go again. `missing` lists gaps; anything
   * above `highest` is also not on the server.
   */
  async requeue(matchid: string, deviceId: string, missing: number[], highest: number): Promise<number> {
    let n = 0;
    await this.lock.run(async () => {
      const rows = await this.p.db.all<Row>(
        'SELECT id, seq FROM events WHERE matchid=? AND device_id=? AND sent=1', [matchid, deviceId]);
      const gone = rows.filter(r => r.seq > highest || missing.includes(r.seq));
      if (!gone.length) return;
      n = gone.length;
      await this.p.db.transaction(async () => {
        for (const r of gone) await this.p.db.run('UPDATE events SET sent=0 WHERE id=?', [r.id]);
      });
    });
    if (n) this.emit(matchid);
    return n;
  }

  /**
   * Rebuild a match from an event list (the server's log on takeover, or our own log after
   * discarding refused events). Returns the rebuilt state's hash.
   */
  async replaceFromLog(matchid: string, deviceId: string, log: { type: EventType; data: EventData; at?: number; srv_seq?: number; id?: string }[],
                       opts: { dropUnsent?: boolean } = {}): Promise<string> {
    let hash = '';
    await this.lock.run(async () => {
      const row = await this.p.db.first<Row>('SELECT * FROM matches WHERE matchid=?', [matchid]);
      if (!row) throw new Error('Match not on this device.');
      const m = toMatch(row);
      let state: State | null = null;
      for (const ev of log) state = applyEvent(state, ev.type, ev.data, m.padel);
      hash = stateHash(state);
      await this.p.db.transaction(async () => {
        if (opts.dropUnsent) await this.p.db.run('DELETE FROM events WHERE matchid=? AND sent=0', [matchid]);
        await this.p.db.run(
          'UPDATE matches SET state=?, hash=?, device_id=?, next_seq=?, blocked=NULL, agree=NULL, updated_ms=? WHERE matchid=?',
          [state ? JSON.stringify(state) : null, hash, deviceId, await this.nextSeqFor(matchid, deviceId), this.p.now(), matchid]);
      });
    });
    this.emit(matchid);
    return hash;
  }

  // ---- notes (non-scoring log) -----------------------------------------------------------
  async addNote(matchid: string, kind: string, data: Record<string, unknown> = {}, atMs?: number) {
    const note: LocalNote = { id: this.p.uuid(), matchid, kind, data, at: Math.round(atMs ?? this.p.now()) };
    await this.lock.run(() => this.p.db.run('INSERT INTO notes (id, matchid, kind, data, at) VALUES (?, ?, ?, ?, ?)',
                                            [note.id, matchid, kind, JSON.stringify(data), note.at]));
    this.emit(matchid);
    return note;
  }
  async notes(matchid: string): Promise<LocalNote[]> {
    const rows = await this.p.db.all<Row>('SELECT * FROM notes WHERE matchid=? ORDER BY at, rowid', [matchid]);
    return rows.map(r => ({ ...(r as LocalNote), data: JSON.parse(r.data) }));
  }

  /**
   * The server is the authority: the referee reset this match, so throw away everything this
   * device holds for it (score, events sent or not, notes, timers, colours) and start from the
   * server's epoch. `message` is shown on the match screen.
   */
  async resetLocal(matchid: string, epoch: number, message: string) {
    await this.lock.run(() => this.p.db.transaction(async () => {
      await this.p.db.run('DELETE FROM events WHERE matchid=?', [matchid]);
      await this.p.db.run('DELETE FROM notes WHERE matchid=?', [matchid]);
      await this.p.db.run('DELETE FROM kv WHERE key IN (?, ?)', [`timer:${matchid}`, `prefs:${matchid}`]);
      await this.p.db.run(
        `UPDATE matches SET state=NULL, hash='', next_seq=1, server_hash='', server_summary=NULL, agree=NULL,
           blocked=NULL, last_error=?, epoch=?, updated_ms=? WHERE matchid=?`,
        [message, epoch, this.p.now(), matchid]);
    }));
    this.emit(matchid);
    this.emit(null);
  }

  async archive(matchid: string, archived = true) {
    await this.updateMatch(matchid, { archived: archived ? 1 : 0 });
    this.emit(null);
  }
}
