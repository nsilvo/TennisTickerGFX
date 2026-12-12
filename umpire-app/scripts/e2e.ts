/**
 * End-to-end test of the app core against a running server (the Docker test server).
 * Exercises offline scoring, an app restart, a server restart and a server that lost its
 * scoring data, token refresh (including a lost refresh reply), clock skew, and a referee
 * taking a match over from another device.
 *
 *   BASE=http://127.0.0.1:5077 UMP_CODE=XXXX-XXXX REF_CODE=YYYY-YYYY MATCH=1001 \
 *   RESTART_CMD='docker restart ttapp' WIPE_CMD='...' npx tsx scripts/e2e.ts
 */
import { execSync } from 'node:child_process';
import { mkdtempSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Umpire } from '../src/core/umpire';
import { stateHash } from '../src/engine/actions';
import { nodePlatform } from './node-platform';

const BASE = process.env.BASE || 'http://127.0.0.1:5077';
const MATCH = process.env.MATCH || '1001';
const dir = mkdtempSync(join(tmpdir(), 'umpire-e2e-'));
let fails = 0;
function check(name: string, ok: boolean, info: unknown = '') {
  console.log((ok ? 'PASS ' : 'FAIL ') + name + (ok ? '' : `  -> ${JSON.stringify(info).slice(0, 300)}`));
  if (!ok) fails++;
}
const sleep = (ms: number) => new Promise(r => setTimeout(r, ms));

// A switchable network: "offline" makes every request fail like a dead connection
const realFetch = globalThis.fetch;
let offline = false;
let dropNextRefreshReply = false;
globalThis.fetch = (async (url: any, init?: any) => {
  if (offline) throw new TypeError('Network request failed');
  const res = await realFetch(url, init);
  if (dropNextRefreshReply && String(url).endsWith('/auth/token')) {
    dropNextRefreshReply = false;
    throw new TypeError('Network request failed');   // the server rotated the token; the reply never arrives
  }
  return res;
}) as typeof fetch;

async function waitSynced(u: Umpire, ms = 60000) {
  const end = Date.now() + ms;
  while (Date.now() < end) {
    u.sync.kick();
    await sleep(400);
    const m = await u.store.getMatch(MATCH);
    if (!(await u.store.pendingCount()) && m && m.agree !== null && !u.sync.status.syncing) return m;
  }
  return u.store.getMatch(MATCH);
}
async function serverHash(u: Umpire) {
  const r = await u.api.call('GET', `/matches/${MATCH}`);
  return r.data.hash as string;
}
const rng = (() => { let s = 1234567; return () => (s = (s * 1103515245 + 12345) % 2 ** 31) / 2 ** 31; })();
async function play(u: Umpire, n: number) {
  for (let i = 0; i < n; i++) {
    const m = (await u.store.getMatch(MATCH))!;
    if (m.state?.winner) return;
    const r = rng();
    if (r < 0.6) await u.score(MATCH, 'point', { side: rng() < 0.5 ? 1 : 2, kind: ['normal', 'winner', 'unforced_error', 'forced_error'][Math.floor(rng() * 4)] });
    else if (r < 0.8) await u.score(MATCH, 'fault');
    else if (r < 0.9) await u.score(MATCH, 'ace');
    else await u.score(MATCH, 'undo');
  }
}

async function main() {
  // ---- device A: umpire -------------------------------------------------------------
  const secretsA = new Map<string, string>();
  const pa = nodePlatform(join(dir, 'a.db'), secretsA, 'Umpire phone');
  let a = new Umpire(pa);
  await a.boot();
  check('not signed in at first', !a.signedIn);
  await a.enrol(`${BASE}/scorer/login?code=${process.env.UMP_CODE}&mode=enrol`, '', '482913');
  check('enrol from QR link', a.signedIn && a.account!.official.role === 'umpire', a.account);

  const cards = await a.serverMatches(true);
  const card = cards.find(c => c.matchid === MATCH)!;
  check('assigned match listed', Boolean(card), cards.map(c => c.matchid));
  const opened = await a.open(card);
  check('new match -> setup', opened.kind === 'setup', opened.kind);
  a.sync.activeMatch = MATCH;
  await a.start(MATCH, { preset: 'tennis_bo3', firstServer: 2, warmup: false });
  let m = await waitSynced(a);
  check('start synced and agrees', m?.agree === true && m.hash === (await serverHash(a)), m);

  await play(a, 25);
  m = await waitSynced(a);
  check('online scoring agrees', m?.agree === true && m.hash === (await serverHash(a)), { local: m?.hash, agree: m?.agree });

  // ---- offline: points keep being kept on the device ----------------------------------
  offline = true;
  await play(a, 40);
  await sleep(1500);
  const queued = await a.store.pendingCount(MATCH);
  check('offline: points queued on device', queued >= 30, queued);
  check('offline: status shows offline', a.sync.status.connection === 'offline', a.sync.status);

  // ---- app killed and reopened while offline ------------------------------------------
  const before = (await a.store.getMatch(MATCH))!;
  a.sync.stop();
  a = new Umpire(pa);
  await a.boot();
  a.sync.activeMatch = MATCH;
  const after = (await a.store.getMatch(MATCH))!;
  check('app restart: score and queue survive', after.hash === before.hash && (await a.store.pendingCount(MATCH)) === queued
    && stateHash(after.state) === after.hash, { before: before.hash, after: after.hash });

  offline = false;
  m = await waitSynced(a);
  check('back online: queue delivered, scores agree', m?.agree === true && m.hash === (await serverHash(a)) && !(await a.store.pendingCount()), m?.agree);
  const evs = await a.store.events(MATCH);
  check('every event has a server receipt', evs.every(e => e.sent === 1 && e.srv_seq && e.srv_hash), evs.filter(e => !e.srv_seq).length);

  // ---- server restart mid-match ---------------------------------------------------------
  if (process.env.RESTART_CMD) {
    execSync(process.env.RESTART_CMD, { stdio: 'ignore' });
    await play(a, 20);                      // scored while the server is down
    m = await waitSynced(a, 90000);
    check('server restart: points scored meanwhile delivered', m?.agree === true && m.hash === (await serverHash(a)), m?.agree);
  }

  // ---- server lost its scoring data (restored from an old backup) -----------------------
  if (process.env.WIPE_CMD) {
    const local = (await a.store.getMatch(MATCH))!.hash;
    execSync(process.env.WIPE_CMD, { stdio: 'ignore' });
    // The next heartbeat (every 30 s while the match is open) notices; don't wait for it
    for (let i = 0; i < 60; i++) {
      try { await a.sync.syncMatch(MATCH, { force: true }); break; } catch { await sleep(1000); }
    }
    m = await waitSynced(a, 90000);
    check('server data loss: device resends its whole match', m?.agree === true && m.hash === local && (await serverHash(a)) === local,
      { local, server: await serverHash(a).catch(() => '?') });
  }

  // ---- tokens ---------------------------------------------------------------------------
  secretsA.set('access_expires_at', '1');
  await play(a, 3);
  m = await waitSynced(a);
  check('expired access token refreshed', m?.agree === true && !a.signedOutReason, a.signedOutReason);
  secretsA.set('access_expires_at', '1');
  dropNextRefreshReply = true;
  await play(a, 3);
  await sleep(1500);
  m = await waitSynced(a);
  check('lost refresh reply: retry still works (no revoke)', m?.agree === true && !a.signedOutReason, a.signedOutReason);

  // ---- device clock 10 minutes fast -------------------------------------------------------
  pa.skewMs = 10 * 60 * 1000;
  a.api.clockOffsetMs = 0;
  await play(a, 3);
  m = await waitSynced(a);
  check('clock skew corrected from server time', m?.agree === true, a.sync.status.message);
  pa.skewMs = 0;

  // ---- referee takes over on another device ----------------------------------------------
  const pb = nodePlatform(join(dir, 'b.db'), new Map(), 'Referee tablet');
  const b = new Umpire(pb);
  await b.boot();
  await b.enrol(BASE, process.env.REF_CODE || '', '550912');
  const cardB = (await b.serverMatches(false)).find(c => c.matchid === MATCH)!;
  let ob = await b.open(cardB);
  check('takeover: refused while umpire holds lease', ob.kind === 'leased', ob.kind);
  ob = await b.open(cardB, { force: true });
  const aHash = (await a.store.getMatch(MATCH))!.hash;
  check('takeover: score rebuilt from server log', ob.kind === 'ready' && ob.match.hash === aHash, ob);
  const statsA = (await a.store.getMatch(MATCH))!.state!.log.length;
  check('takeover: point log (stats) carried over', ob.kind === 'ready' && ob.match.state!.log.length === statsA);
  b.sync.activeMatch = MATCH;
  await b.score(MATCH, 'point', { side: 1, kind: 'winner' });
  const mb = await waitSynced(b);
  check('referee scores after takeover', mb?.agree === true);

  await a.score(MATCH, 'point', { side: 2 });          // umpire's phone did not notice
  await sleep(500);
  a.sync.kick();
  await sleep(2500);
  const ma = (await a.store.getMatch(MATCH))!;
  check('old device: refused event blocks its queue', ma.blocked?.code === 'leased', ma.blocked);
  await a.discardUnsent(MATCH);
  const ma2 = (await a.store.getMatch(MATCH))!;
  check('old device: discard -> matches server again', ma2.hash === (await serverHash(b)) && !(await a.store.pendingCount(MATCH)), ma2.hash);

  // ---- the server is the authority ---------------------------------------------------------
  // A device whose score has drifted from the server's (nothing left to send) takes the server's
  const good = (await b.store.getMatch(MATCH))!;
  const drifted = JSON.parse(JSON.stringify(good.state));
  drifted.server = drifted.server === 1 ? 2 : 1;
  await b.store.updateMatch(MATCH, { state: JSON.stringify(drifted), hash: 'drifted' });
  await b.sync.syncMatch(MATCH, { force: true });
  const mb2 = (await b.store.getMatch(MATCH))!;
  check('drifted device takes the server score', mb2.hash === (await serverHash(b)) && mb2.hash === good.hash, mb2.hash);

  // ---- referee reset: wipes the server's scoring and every phone's copy ----------------------
  await a.store.addNote(MATCH, 'let');
  let umpErr = '';
  await a.resetOnServer(MATCH).catch(e => { umpErr = e.code || String(e); });
  check('reset: refused for an umpire', umpErr === 'not_referee', umpErr);
  await b.resetOnServer(MATCH);
  const rb = (await b.store.getMatch(MATCH))!;
  check('reset: referee device cleared, epoch 1', !rb.state && rb.epoch === 1 && !(await b.store.events(MATCH)).length, rb);
  check('reset: server has no score', (await serverHash(b)) === '');
  await a.score(MATCH, 'point', { side: 1 });           // the old phone still has its copy
  a.sync.kick();
  await sleep(2500);
  const ra = (await a.store.getMatch(MATCH))!;
  check('reset: old phone wiped on its next sync', !ra.state && ra.epoch === 1 && !(await a.store.events(MATCH)).length
        && !(await a.store.notes(MATCH)).length && !(await a.store.pendingCount(MATCH)), ra);
  check('reset: old phone\'s point not applied', (await serverHash(b)) === '');
  await b.start(MATCH, { preset: 'tennis_bo3', firstServer: 2, warmup: false });
  await play(b, 12);
  const rb2 = await waitSynced(b);
  check('reset: match scored again from 0-0', rb2?.agree === true && rb2.state!.log.length > 0, rb2?.agree);
  const cardA = (await a.serverMatches(false)).find(c => c.matchid === MATCH);
  check('reset: match list carries the epoch', cardA?.epoch === 1, cardA?.epoch);

  a.sync.stop(); b.sync.stop();
  console.log(fails ? `${fails} FAILED` : 'ALL PASSED');
  process.exit(fails ? 1 : 0);
}
main().catch(e => { console.error(e); process.exit(2); });
