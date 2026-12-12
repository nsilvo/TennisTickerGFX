/**
 * The app's single controller: sign-in, the match list, opening/starting a match, scoring,
 * and taking over a match another device was scoring. Screens talk only to this.
 */
import type { EventData, EventType } from '../engine/actions';
import { Api, ApiError, apiError, NetworkError, parseEnrolLink } from './api';
import type { Platform } from './platform';
import { LocalMatch, MatchCard, Store } from './store';
import { RESET_MESSAGE, SyncEngine } from './sync';

export interface StartOptions {
  preset: string;
  firstServer: 1 | 2;
  warmup: boolean;
  rules?: Record<string, unknown>;
  /** Doubles: each team's first server and deuce-court receiver (player 0 or 1). */
  doubles?: { order: [number, number]; recv: [number, number] };
}

export type OpenResult =
  | { kind: 'ready'; match: LocalMatch }          // has a score on this device: go to scoring
  | { kind: 'setup'; match: LocalMatch }          // not started anywhere: choose format, toss
  | { kind: 'leased'; match: LocalMatch; holder: string }
  | { kind: 'cannot_rebuild'; match: LocalMatch; reason: string };

const SKIP_ON_REPLAY = new Set(['lease', 'release']);

export class Umpire {
  api: Api;
  store: Store;
  sync: SyncEngine;
  signedOutReason = '';
  private authListeners = new Set<() => void>();

  constructor(public p: Platform) {
    this.api = new Api(p);
    this.store = new Store(p);
    this.sync = new SyncEngine(this.api, this.store, p);
    this.sync.adoptServer = matchid => this.adoptServer(matchid);
    this.api.onSignedOut = reason => {
      // Tokens no longer work: keep every unsent point on the device, ask for the PIN again
      this.signedOutReason = reason;
      this.sync.stop();
      this.authListeners.forEach(fn => fn());
    };
  }

  async boot() {
    await this.store.init();
    const account = await this.store.getAccount();
    if (account && (await this.api.hasTokens())) {
      this.api.account = account;
      this.sync.start();
    }
    return this.api.account;
  }

  onAuthChange(fn: () => void) {
    this.authListeners.add(fn);
    return () => { this.authListeners.delete(fn); };
  }
  get account() { return this.api.account; }
  get signedIn() { return Boolean(this.api.account) && !this.signedOutReason; }

  // ---- sign in / out -------------------------------------------------------------------
  async enrol(serverOrLink: string, code: string, pin: string) {
    const link = parseEnrolLink(serverOrLink);
    await this.api.enrol(link ? link.server : serverOrLink, link && !code ? link.code : code, pin);
    await this.afterSignIn();
  }
  async login(server: string, username: string, pin: string) {
    await this.api.login(server, username, pin);
    await this.afterSignIn();
  }
  private async afterSignIn() {
    this.signedOutReason = '';
    await this.store.setAccount(this.api.account);
    await this.store.adoptPending(this.api.account!.deviceId);   // unsent points from an earlier sign-in
    this.sync.start();
    this.authListeners.forEach(fn => fn());
  }
  /** Signing out keeps unsent points on the device; they go after the next sign-in. */
  async signOut() {
    this.sync.stop();
    await this.api.signOut();
    await this.store.setAccount(null);
    this.authListeners.forEach(fn => fn());
  }

  // ---- matches --------------------------------------------------------------------------
  async serverMatches(mine = true): Promise<MatchCard[]> {
    const res = await this.api.call('GET', `/matches${mine ? '?mine=1' : ''}`);
    if (res.status !== 200) throw apiError(res);
    return res.data.matches as MatchCard[];
  }

  /** Open a match for scoring: continue on this device, start it, or take it over. */
  async open(card: MatchCard, opts: { takeover?: boolean; force?: boolean } = {}): Promise<OpenResult> {
    await this.store.saveCard(card);
    let match = (await this.store.getMatch(card.matchid))!;
    if ((card.epoch || 0) > match.epoch) {
      // The referee reset this match since this device last had it: the old copy goes
      await this.store.resetLocal(card.matchid, card.epoch || 0, RESET_MESSAGE);
      match = (await this.store.getMatch(card.matchid))!;
    }
    if (match.state) {
      if (match.blocked?.code === 'leased' && (opts.takeover || opts.force)) {
        await this.claimLease(card.matchid, opts);
      }
      return { kind: 'ready', match };   // this device's score is the score
    }
    if (!card.scoring_active) return { kind: 'setup', match };

    // Someone else has been scoring it: take the lease, then rebuild the score from the server's log
    const lease = await this.claimLease(card.matchid, opts);
    if (lease) return { kind: 'leased', match, holder: lease };
    const rebuilt = await this.rebuildFromServer(card.matchid);
    match = (await this.store.getMatch(card.matchid))!;
    if (!rebuilt.ok) return { kind: 'cannot_rebuild', match, reason: rebuilt.reason };
    return { kind: 'ready', match };
  }

  /** null when this device has the lease, else the holder's name. */
  private async claimLease(matchid: string, opts: { takeover?: boolean; force?: boolean }): Promise<string | null> {
    const res = await this.sync.claim(matchid, opts);
    if (res.status === 200) {
      await this.store.updateMatch(matchid, { blocked: null, last_error: '' });
      return null;
    }
    if (res.status === 423) return res.data?.lease?.holder_name || 'Another device';
    throw apiError(res);
  }

  /** Replay the server's event log for a match on the device's engine; checks the hash. */
  async rebuildFromServer(matchid: string): Promise<{ ok: boolean; reason: string }> {
    const log: { type: EventType; data: EventData }[] = [];
    let after = 0;
    for (let page = 0; page < 40; page++) {
      const res = await this.api.call('GET', `/matches/${encodeURIComponent(matchid)}/events?after=${after}`);
      if (res.status !== 200) throw apiError(res);
      const events = res.data.events as any[];
      for (const e of events) {
        if (SKIP_ON_REPLAY.has(e.action) || e.result !== 'ok') continue;
        if (e.action === 'stop' || e.action === 'reset') { log.length = 0; continue; }
        if (e.action === 'resync') return { ok: false, reason: 'The score was taken from TennisTicker part-way through.' };
        log.push({ type: e.action as EventType, data: e.data || {} });
      }
      if (events.length < 500) break;
      after = res.data.last_seq;
    }
    const info = await this.api.call('GET', `/matches/${encodeURIComponent(matchid)}`);
    if (info.status !== 200) throw apiError(info);
    if (!log.length) return { ok: false, reason: 'The server has no scoring record for this match.' };
    const hash = await this.store.replaceFromLog(matchid, this.account!.deviceId, log);
    if (hash !== info.data.hash) {
      await this.store.replaceFromLog(matchid, this.account!.deviceId, []);
      return { ok: false, reason: "The server's score could not be rebuilt exactly on this device." };
    }
    await this.store.updateMatch(matchid, { server_hash: info.data.hash, agree: 1 });
    return { ok: true, reason: '' };
  }

  async start(matchid: string, o: StartOptions) {
    return this.sync.score(matchid, 'start', {
      preset: o.preset, side: o.firstServer, status: o.warmup ? 'warmup' : 'live',
      lock: true, from_feed: false, ...(o.rules ? { rules: o.rules } : {}), ...(o.doubles ? { doubles: o.doubles } : {}),
    });
  }

  score(matchid: string, type: EventType, data: EventData = {}) {
    return this.sync.score(matchid, type, data);
  }

  /**
   * The server's score differs from this device's and nothing is waiting to be sent: take the
   * server's. If its log can't be replayed exactly here, keep this device's score (the screen
   * then shows the mismatch for the umpire to sort out).
   */
  async adoptServer(matchid: string): Promise<boolean> {
    const before = await this.store.getMatch(matchid);
    if (!before?.state) return false;
    try {
      if ((await this.rebuildFromServer(matchid)).ok) return true;
    } catch (e) {
      if (!(e instanceof NetworkError || e instanceof ApiError)) throw e;
    }
    await this.store.updateMatch(matchid, { state: JSON.stringify(before.state), hash: before.hash, agree: 0 });
    return false;
  }

  /** Referee: start this match's scoring again on the server. Every device's copy is wiped. */
  async resetOnServer(matchid: string) {
    const res = await this.api.call('POST', `/matches/${encodeURIComponent(matchid)}/reset`, {});
    if (res.status !== 200) throw apiError(res);
    await this.store.resetLocal(matchid, Number(res.data?.epoch) || 0, 'You reset this match. Set it up to start scoring again.');
  }

  /**
   * The server refused an event (e.g. the referee signed the result off, or another device
   * took over). Throw away this device's unsent events and continue from what was sent.
   */
  async discardUnsent(matchid: string) {
    const deviceId = this.account!.deviceId;
    const sent = (await this.store.events(matchid))
      .filter(e => e.sent === 1 && e.device_id === deviceId).sort((a, b) => a.seq - b.seq);
    await this.store.replaceFromLog(matchid, deviceId, [], { dropUnsent: true });
    try {
      // The server's log also holds other devices' actions: rebuild from it when we can
      if ((await this.rebuildFromServer(matchid)).ok) return;
    } catch (e) {
      if (!(e instanceof NetworkError || e instanceof ApiError)) throw e;
    }
    await this.store.replaceFromLog(matchid, deviceId, sent.map(e => ({ type: e.type, data: e.data })));
  }

}
