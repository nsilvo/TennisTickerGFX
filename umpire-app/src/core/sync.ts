/**
 * Sync engine: sends each match's unsent events to the server in order, signed, and
 * records the server's receipt for each. Works through outages: events wait on the device
 * and go as soon as the server answers again, oldest first. Also
 *  - resends anything the server reports missing (or lost, after a server restore),
 *  - keeps the scoring lease alive between points (empty batch = heartbeat),
 *  - checks after every sync that the server's score matches the device's score.
 * The server is the authority: when its score differs and this device has nothing left to send,
 * the device takes the server's score; when the referee has reset the match, the device wipes
 * its copy.
 */
import type { EventData } from '../engine/actions';
import { Api, ApiResult, NetworkError } from './api';
import type { Platform } from './platform';
import type { Blocked, LocalMatch, Store } from './store';

export type Connection = 'unknown' | 'online' | 'offline';

export interface SyncStatus {
  connection: Connection;
  pending: number;            // unsent events, all matches
  lastOkMs: number;           // last time the server answered
  offlineSinceMs: number;     // 0 when online
  message: string;            // last problem, for the status sheet
  syncing: boolean;
}

export const RESET_MESSAGE = 'The referee reset this match on the server, so this phone\'s copy was cleared.';

/** Match clock sent to the server: playing time and finished sets' times (ms), stopped or not. */
export interface ClockReport { match_ms: number; set_ms: number[]; paused: boolean; ended: boolean }

const HEARTBEAT_MS = 30_000;         // lease lasts 120 s on the server
const MAX_BACKOFF_MS = 30_000;

export class SyncEngine {
  status: SyncStatus = { connection: 'unknown', pending: 0, lastOkMs: 0, offlineSinceMs: 0, message: '', syncing: false };
  /** The match open on the scoring screen: kept leased with heartbeats. */
  activeMatch: string | null = null;
  private listeners = new Set<(s: SyncStatus) => void>();
  private timer: ReturnType<typeof setTimeout> | null = null;
  private running = false;
  private again = false;
  private failures = 0;
  private stopped = true;
  private lastBeat = new Map<string, number>();
  /** Server hashes we already tried to adopt (so a score that can't be rebuilt isn't retried every beat). */
  private adoptTried = new Map<string, string>();
  /** Set by the app: replace this device's score with the server's (true when it worked). */
  adoptServer: ((matchid: string) => Promise<boolean>) | null = null;
  /** The match clock as the scoring screen shows it, sent with each sync so graphics show the same time. */
  private clocks = new Map<string, ClockReport & { atMs: number }>();

  /** Latest match clock for a match (called by the scoring screen as it ticks). */
  reportClock(matchid: string, clock: ClockReport) {
    this.clocks.set(matchid, { ...clock, atMs: this.p.now() });
  }

  /** Send the clock with the next sync, now (paused, resumed or start time corrected). */
  pushClock(matchid: string) {
    this.lastBeat.delete(matchid);
    this.kick();
  }

  /** The clock to send now: playing time moves on since it was reported unless stopped. */
  private clockFor(matchid: string): ClockReport | undefined {
    const c = this.clocks.get(matchid);
    if (!c) return undefined;
    const run = c.paused || c.ended ? 0 : Math.max(0, this.p.now() - c.atMs);
    return { match_ms: c.match_ms + run, set_ms: c.set_ms, paused: c.paused, ended: c.ended };
  }

  constructor(private api: Api, private store: Store, private p: Platform) {
    api.onReachable = (ok, message) => {
      if (ok) {
        const wasDown = this.status.connection !== 'online';
        this.online();
        if (wasDown && this.status.pending) this.kick();
      } else if (this.status.connection !== 'offline') {
        this.set({ connection: 'offline', offlineSinceMs: this.p.now(), message: message || '' });
      }
    };
  }

  subscribe(fn: (s: SyncStatus) => void) {
    this.listeners.add(fn);
    fn(this.status);
    return () => { this.listeners.delete(fn); };
  }
  private set(patch: Partial<SyncStatus>) {
    this.status = { ...this.status, ...patch };
    this.listeners.forEach(fn => fn(this.status));
  }

  start() {
    this.stopped = false;
    this.kick();
  }
  stop() {
    this.stopped = true;
    if (this.timer) clearTimeout(this.timer);
    this.timer = null;
  }

  /** Sync now (after a tap, on reconnect, on app resume). */
  kick() {
    if (this.stopped) return;
    if (this.timer) { clearTimeout(this.timer); this.timer = null; }
    if (this.running) { this.again = true; return; }
    void this.run();
  }

  private schedule(ms: number) {
    if (this.stopped) return;
    if (this.timer) clearTimeout(this.timer);
    this.timer = setTimeout(() => { this.timer = null; void this.run(); }, ms);
  }

  private async run() {
    this.running = true;
    this.set({ syncing: true });
    let delay = HEARTBEAT_MS / 3;
    try {
      if (!this.api.account) return;
      const ids = new Set(await this.store.matchesWithPending());
      if (this.activeMatch) ids.add(this.activeMatch);
      // Just reconnected: check the open match now (the server may have restarted or been restored)
      const reconnected = this.status.connection !== 'online' || this.failures > 0;
      for (const matchid of ids) {
        await this.syncMatch(matchid, { beat: reconnected && matchid === this.activeMatch });
      }
      // Nothing to send: still check the server is there, so the indicator never goes stale
      if (this.p.now() - this.status.lastOkMs > HEARTBEAT_MS) await this.api.call('GET', '/me');
      this.failures = 0;
      delay = (await this.store.pendingCount()) ? 1000 : HEARTBEAT_MS / 3;
    } catch (e) {
      if (e instanceof NetworkError) {
        this.failures++;
        if (this.status.connection !== 'offline') this.set({ connection: 'offline', offlineSinceMs: this.p.now() });
        this.set({ message: e.message });
        const base = Math.min(MAX_BACKOFF_MS, 1000 * 2 ** Math.min(this.failures - 1, 5));
        delay = base / 2 + Math.random() * base / 2;
      } else {
        this.set({ message: (e as Error).message || 'Sync failed' });
        delay = 5000;
      }
    } finally {
      this.running = false;
      this.set({ syncing: false, pending: await this.store.pendingCount() });
      if (this.again) { this.again = false; this.schedule(0); } else this.schedule(delay);
    }
  }

  private online() {
    this.set({ connection: 'online', offlineSinceMs: 0, lastOkMs: this.p.now(), message: '' });
  }

  /** Push one match's unsent events (in batches) or, with none, a lease heartbeat. */
  async syncMatch(matchid: string, opts: { force?: boolean; beat?: boolean } = {}) {
    const acct = this.api.account!;
    for (let round = 0; round < 50; round++) {
      const m = await this.store.getMatch(matchid);
      if (!m || (m.blocked && !opts.force)) return;
      const batch = await this.store.pending(matchid, acct.deviceId);
      const isActive = matchid === this.activeMatch;
      if (!batch.length) {
        // Heartbeat only for the open match, and not more than every 30 s
        if (!isActive || !m.state || m.state.winner && m.state.confirmed) return;
        if (this.p.now() - (this.lastBeat.get(matchid) || 0) < HEARTBEAT_MS && !opts.force && !opts.beat) return;
      }
      const extra = (await this.p.status?.().catch(() => ({}))) || {};
      const body = {
        events: batch.map(e => ({ id: e.id, seq: e.seq, type: e.type, data: e.data, at: new Date(e.at).toISOString() })),
        epoch: m.epoch,
        status: { ...extra, queue: await this.store.pendingCount(), app_version: this.p.deviceInfo.app_version,
                  clock: this.clockFor(matchid) },
      };
      await this.store.bumpAttempts(batch.map(e => e.id));
      const res = await this.api.call('POST', `/matches/${encodeURIComponent(matchid)}/events`, body, { signed: true });
      this.online();
      this.lastBeat.set(matchid, this.p.now());
      const more = await this.handleResponse(m, batch.map(e => e.id), res);
      if (!more) return;
    }
  }

  /** Apply the server's answer to the outbox. True when there is more to send now. */
  private async handleResponse(m: LocalMatch, sentIds: string[], res: ApiResult): Promise<boolean> {
    const d = res.data || {};
    const acct = this.api.account!;
    if (res.status === 401) {
      await this.store.updateMatch(m.matchid, { last_error: d.error || 'Signed out' });
      return false;
    }
    if (typeof d.epoch === 'number' && d.epoch > m.epoch) {
      // The referee reset the match: the server's (empty) record wins over anything held here
      await this.store.resetLocal(m.matchid, d.epoch, RESET_MESSAGE);
      return false;
    }
    if (!Array.isArray(d.accepted) && !Array.isArray(d.rejected)) {
      // Not an events answer: heartbeat refused (leased / not assigned) or a server error
      if (res.status === 423 || res.status === 403 || res.status === 404) {
        const blocked: Blocked = { code: d.code || 'error', error: d.error || `Server error ${res.status}`, event_id: '', lease: d.lease };
        if (sentIds.length || res.status !== 423) await this.store.updateMatch(m.matchid, { blocked: JSON.stringify(blocked) });
        await this.store.updateMatch(m.matchid, { last_error: blocked.error, server_summary: d.lease ? JSON.stringify({ ...(m.serverSummary || {}), lease: d.lease }) : (m.serverSummary ? JSON.stringify(m.serverSummary) : null) });
        return false;
      }
      throw new Error(d.error || `Server error ${res.status}`);
    }
    const receipts: { id: string; srv_seq?: number; received_ms?: number; hash?: string }[] = d.receipts || [];
    const got = new Set(receipts.map(r => r.id));
    const acked = [...receipts];
    for (const id of [...(d.accepted || []), ...(d.duplicates || [])]) if (!got.has(id)) acked.push({ id });
    await this.store.markSent(acked);

    let blocked: Blocked | null = null;
    if (d.rejected?.length) {
      const r = d.rejected[0];
      blocked = { code: r.code || 'rejected', error: r.error || 'The server refused this action.', event_id: r.id, lease: r.lease };
    }
    let requeued = 0;
    if (d.sync) requeued = await this.store.requeue(m.matchid, acct.deviceId, d.sync.missing || [], d.sync.highest || 0);

    const left = await this.store.pending(m.matchid, acct.deviceId, 1);
    const now = await this.store.getMatch(m.matchid);
    const fields: Record<string, string | number | null> = {
      server_hash: d.hash || '', server_summary: JSON.stringify({ ...(d.state || {}), lease: d.lease || null }),
      last_sync_ms: this.p.now(), last_error: blocked ? blocked.error : '',
    };
    if (blocked) fields.blocked = JSON.stringify(blocked);
    if (!left.length && !blocked && now) fields.agree = scoresAgree(now, d) ? 1 : 0;
    await this.store.updateMatch(m.matchid, fields);
    if (fields.agree === 0 && d.hash && this.adoptServer && this.adoptTried.get(m.matchid) !== d.hash) {
      // Everything here has reached the server and the scores still differ: the server's wins
      this.adoptTried.set(m.matchid, d.hash);
      if (await this.adoptServer(m.matchid).catch(() => false)) {
        await this.store.updateMatch(m.matchid, { last_error: 'This phone\'s score differed from the server\'s, so it now shows the server\'s score.' });
      }
    }
    return !blocked && (left.length > 0 || requeued > 0) && (acked.length > 0 || requeued > 0);
  }

  /** Clear a refusal and try again (after a takeover, or once the referee has sorted it). */
  async retry(matchid: string) {
    await this.store.updateMatch(matchid, { blocked: null, last_error: '' });
    this.kick();
  }

  /** Ask the server for the lease (optionally requesting a takeover / referee force). */
  async claim(matchid: string, opts: { takeover?: boolean; force?: boolean } = {}) {
    const res = await this.api.call('POST', `/matches/${encodeURIComponent(matchid)}/lease`, opts);
    this.online();
    return res;
  }
  async release(matchid: string) {
    try {
      await this.api.call('DELETE', `/matches/${encodeURIComponent(matchid)}/lease`);
    } catch { /* the lease expires by itself */ }
  }

  /** Record a scoring action on the device, then send it. */
  async score(matchid: string, type: Parameters<Store['record']>[2], data: EventData = {}) {
    const acct = this.api.account;
    if (!acct) throw new Error('Signed out');
    const m = await this.store.record(matchid, acct.deviceId, type, data, this.api.serverNow());
    this.set({ pending: this.status.pending + 1 });
    this.kick();
    return m;
  }
}

/** The server's score matches ours: same hash, or the same visible score. */
export function scoresAgree(m: LocalMatch, d: any): boolean {
  if (!m.state) return !d.state;
  if (d.hash && d.hash === m.hash) return true;
  const s = d.state;
  if (!s) return false;
  const st = m.state;
  const same = (a: unknown, b: unknown) => JSON.stringify(a) === JSON.stringify(b);
  return same(s.sets, st.sets) && same(s.games, st.games) && s.server === st.server && s.winner === st.winner;
}
