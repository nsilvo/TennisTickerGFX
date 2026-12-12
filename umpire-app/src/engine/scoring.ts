/**
 * Tennis / padel scoring engine: a line-for-line port of the server's manual_scoring.py.
 *
 * The app scores on the device with this engine (it works with no connection) and sends
 * every action to the server, which applies the same action with the Python engine.
 * Both must give the same score; scripts/parity.ts replays thousands of random matches
 * through both and compares the state hash after every action.
 */

export type Side = 1 | 2;
export type FinalSet = 'full' | 'advantage' | 'tb10' | 'mtb';
export type DeuceMode = 'advantage' | 'golden' | 'star';
export type Status = 'warmup' | 'live' | 'suspended' | 'finished';
export type PointKind = 'normal' | 'ace' | 'double_fault' | 'winner' | 'forced_error' | 'unforced_error' | 'penalty';
export type EndReason = '' | 'retired' | 'walkover' | 'default';

export interface Rules {
  best_of: number;
  games: number;
  tiebreak_at: number;
  tiebreak_points: number;
  tiebreak_sudden_death: boolean;
  final_set: FinalSet;
  mtb_points: number;
  deuce_mode: DeuceMode;
  star_deuces: number;
  golden_point: boolean;
}

export interface LogEntry {
  w: number;      // point winner
  srv: number;    // server
  sn: number;     // serve number (1st / 2nd)
  t: PointKind;
  bp: boolean;    // break point for the receiver
  tb: boolean;    // played in a tiebreak
  set: number;
  ts: number;
  gw?: number;    // game won by (non-tiebreak)
  sp?: number;    // doubles: server's player index (0/1) in their side
  rp?: number;    // doubles: receiver's player index (0/1) in their side
}

/**
 * Doubles: order[s] is the player (0 or 1) of side s+1 who serves that side's next service
 * game (the current server for the serving side); recv[s] the player who receives in the
 * deuce court this set.
 */
export interface Doubles { order: [number, number]; recv: [number, number] }
export interface DoublesView { server: [number, number]; receiver: [number, number]; order: [number, number]; recv: [number, number] }

export interface State {
  rules: Rules;
  sets: [number, number, number | null][];
  games: [number, number];
  points: [number, number];
  server: number;
  tb_first_server: number;
  winner: number;
  serve: number;
  deuces: number;
  status: Status;
  end_reason: EndReason;
  confirmed: boolean;
  started_at: number;
  ended_at: number;
  log: LogEntry[];
  history: Snapshot[];
  preset?: string;
  feed_lock?: boolean;
  dbl: Doubles | null;
  [extra: string]: unknown;
}

type Snapshot = Omit<State, 'history' | 'log'> & { log_len: number };

export const HISTORY_LIMIT = 400;
const POINT_NAMES = ['00', '15', '30', '40'];

export const DEFAULT_RULES: Rules = {
  best_of: 3,
  games: 6,
  tiebreak_at: 6,
  tiebreak_points: 7,
  tiebreak_sudden_death: false,
  final_set: 'full',
  mtb_points: 10,
  deuce_mode: 'advantage',
  star_deuces: 3,
  golden_point: false,
};

export const PRESETS: Record<string, { label: string; sport: 'tennis' | 'padel'; rules: Partial<Rules> }> = {
  tennis_bo3: { label: 'Best of 3 sets', sport: 'tennis', rules: {} },
  tennis_bo3_mtb: { label: 'Best of 3, match tiebreak decider', sport: 'tennis', rules: { final_set: 'mtb' } },
  tennis_bo3_noad: { label: 'Best of 3, no-ad, match tiebreak', sport: 'tennis', rules: { final_set: 'mtb', deuce_mode: 'golden' } },
  tennis_bo5: { label: 'Best of 5 sets', sport: 'tennis', rules: { best_of: 5 } },
  tennis_bo5_tb10: { label: 'Best of 5, 10-point tiebreak in the 5th', sport: 'tennis', rules: { best_of: 5, final_set: 'tb10' } },
  tennis_bo3_adv: { label: 'Best of 3, advantage final set', sport: 'tennis', rules: { final_set: 'advantage' } },
  short_sets: { label: 'Short sets · first to 4', sport: 'tennis', rules: { games: 4, tiebreak_at: 4, final_set: 'mtb' } },
  fast4: { label: 'Fast4', sport: 'tennis', rules: { games: 4, tiebreak_at: 3, tiebreak_points: 5, tiebreak_sudden_death: true, deuce_mode: 'golden' } },
  one_set: { label: 'One set · tiebreak at 6-6', sport: 'tennis', rules: { best_of: 1 } },
  padel_bo3: { label: 'Best of 3 sets, advantage', sport: 'padel', rules: {} },
  padel_golden: { label: 'Best of 3, golden point', sport: 'padel', rules: { deuce_mode: 'golden' } },
  padel_star: { label: 'Best of 3, star point', sport: 'padel', rules: { deuce_mode: 'star' } },
  padel_mtb: { label: '2 sets + match tiebreak', sport: 'padel', rules: { final_set: 'mtb' } },
  padel_golden_mtb: { label: 'Golden point, match tiebreak decider', sport: 'padel', rules: { deuce_mode: 'golden', final_set: 'mtb' } },
};

const POINT_KINDS: PointKind[] = ['normal', 'ace', 'double_fault', 'winner', 'forced_error', 'unforced_error', 'penalty'];

/** Clock used for timestamps; tests replace it so runs are reproducible. */
export let now = (): number => Date.now() / 1000;
export function setClock(fn: () => number) { now = fn; }

const clone = <T>(v: T): T => JSON.parse(JSON.stringify(v));
const arrEq = (a: number[], b: number[]) => a.length === b.length && a.every((x, i) => x === b[i]);

export function defaultRules(padel = false): Rules {
  const r = { ...DEFAULT_RULES };
  if (padel) r.final_set = 'mtb';
  return r;
}

export function newState(rules?: Partial<Rules>, server: number = 1): State {
  return ensure({
    rules: { ...(rules ? (rules as Rules) : DEFAULT_RULES) },
    sets: [],
    games: [0, 0],
    points: [0, 0],
    server,
    tb_first_server: 0,
    winner: 0,
    history: [],
  } as unknown as State);
}

/** Fill in keys added since a state was saved (older states keep working). */
export function ensure(state: State): State {
  const s = state as unknown as Record<string, any>;
  if (!s.rules) s.rules = { ...DEFAULT_RULES };
  for (const [k, v] of Object.entries(DEFAULT_RULES)) {
    if (!(k in s.rules)) (s.rules as unknown as Record<string, unknown>)[k] = v;
  }
  if (s.rules.golden_point && s.rules.deuce_mode === 'advantage') s.rules.deuce_mode = 'golden';
  if (!('serve' in s)) s.serve = 1;
  if (!('deuces' in s)) s.deuces = arrEq(s.points, [3, 3]) ? 1 : 0;
  if (!('status' in s)) s.status = 'live';
  if (!('end_reason' in s)) s.end_reason = '';
  if (!('confirmed' in s)) s.confirmed = false;
  if (!('started_at' in s)) s.started_at = 0;
  if (!('ended_at' in s)) s.ended_at = 0;
  if (!('log' in s)) s.log = [];
  if (!('history' in s)) s.history = [];
  if (!('dbl' in s)) s.dbl = null;
  return state;
}

// ---- derived state -----------------------------------------------------------
export function setsWon(state: State): [number, number] {
  const won: [number, number] = [0, 0];
  for (const [p1, p2] of state.sets) won[p1 > p2 ? 0 : 1] += 1;
  return won;
}
export const setsToWin = (state: State) => Math.floor(state.rules.best_of / 2) + 1;
export function inFinalSet(state: State) {
  const won = setsWon(state);
  return won[0] === won[1] && won[1] === setsToWin(state) - 1;
}
export const inMatchTiebreak = (state: State) =>
  !state.winner && state.rules.final_set === 'mtb' && inFinalSet(state);
export function inTiebreak(state: State) {
  const r = state.rules;
  if (inMatchTiebreak(state)) return true;
  if (inFinalSet(state) && r.final_set === 'advantage') return false;
  return state.games[0] === r.tiebreak_at && state.games[1] === r.tiebreak_at;
}
function tiebreakTarget(state: State) {
  const r = state.rules;
  if (inMatchTiebreak(state) || (inFinalSet(state) && r.final_set === 'tb10')) return r.mtb_points;
  return r.tiebreak_points;
}
/** 'golden' / 'star' when the next point decides the game at deuce, else ''. */
export function decidingPoint(state: State): '' | 'golden' | 'star' {
  if (inTiebreak(state) || !arrEq(state.points, [3, 3])) return '';
  const mode = state.rules.deuce_mode;
  if (mode === 'golden' && state.deuces >= 1) return 'golden';
  if (mode === 'star' && state.deuces >= state.rules.star_deuces) return 'star';
  return '';
}
/** Display strings for the current game: '00'/'15'/'30'/'40'/'AD', or tiebreak counts. */
export function pointLabels(state: State): [string, string] {
  const [p1, p2] = state.points;
  if (state.winner) return ['', ''];
  if (inTiebreak(state)) return [String(p1), String(p2)];
  if (p1 >= 3 && p2 >= 3) {
    if (p1 === p2) return ['40', '40'];
    return p1 > p2 ? ['AD', '40'] : ['40', 'AD'];
  }
  return [POINT_NAMES[Math.min(p1, 3)], POINT_NAMES[Math.min(p2, 3)]];
}

// ---- actions -------------------------------------------------------------------
function snapshot(state: State) {
  const snap = {} as Record<string, unknown>;
  for (const [k, v] of Object.entries(state)) {
    if (k !== 'history' && k !== 'log') snap[k] = clone(v);
  }
  snap.log_len = state.log.length;
  state.history.push(snap as unknown as Snapshot);
  if (state.history.length > HISTORY_LIMIT) state.history.splice(0, state.history.length - HISTORY_LIMIT);
}
function completeSet(state: State, p1: number, p2: number, tbLoser: number | null) {
  state.sets.push([p1, p2, tbLoser]);
  state.games = [0, 0];
  state.points = [0, 0];
  const won = setsWon(state);
  if (Math.max(...won) >= setsToWin(state)) {
    state.winner = won[0] > won[1] ? 1 : 2;
    state.status = 'finished';
    state.ended_at = now();
  }
}
function tiebreakServer(state: State) {
  const played = state.points[0] + state.points[1];
  const first = state.tb_first_server || state.server;
  return Math.floor((played + 1) / 2) % 2 === 0 ? first : 3 - first;
}
/** The serve goes to `newServer`; in doubles the side that was serving brings in its other player next time. */
function passServe(state: State, newServer: number) {
  const old = state.server;
  if (newServer !== old && state.dbl) state.dbl.order[old - 1] = 1 - state.dbl.order[old - 1];
  state.server = newServer;
}
const validPair = (v: unknown): v is [number, number] =>
  Array.isArray(v) && v.length === 2 && v.every(x => x === 0 || x === 1);

/** Make a new match doubles (no undo step). */
export function initDoubles(state: State, data: unknown): State {
  const d = (data && typeof data === 'object' ? data : {}) as Record<string, unknown>;
  state.dbl = { order: validPair(d.order) ? [d.order[0], d.order[1]] : [0, 0],
                recv: validPair(d.recv) ? [d.recv[0], d.recv[1]] : [0, 0] };
  return state;
}
/** Doubles serving order / receiving positions, chosen at the start of a set or corrected. */
export function setDoubles(state: State, order: unknown, recv: unknown): State {
  ensure(state);
  if (!state.dbl || !(validPair(order) || validPair(recv))) return state;
  snapshot(state);
  if (validPair(order)) state.dbl.order = [order[0], order[1]];
  if (validPair(recv)) state.dbl.recv = [recv[0], recv[1]];
  return state;
}
/** Doubles: who serves and who receives the next point, as [side, player]; null for singles. */
export function doublesView(state: State): DoublesView | null {
  const d = ensure(state).dbl;
  if (!d) return null;
  const srv = state.server, rcv = 3 - srv;
  const deuceCourt = (state.points[0] + state.points[1]) % 2 === 0;
  const first = d.recv[rcv - 1];
  return { server: [srv, d.order[srv - 1]], receiver: [rcv, deuceCourt ? first : 1 - first],
           order: [d.order[0], d.order[1]], recv: [d.recv[0], d.recv[1]] };
}

function gamePointForReceiver(state: State) {
  if (inTiebreak(state)) return false;
  const receiver = 3 - state.server;
  const me = receiver - 1, opp = 2 - receiver;
  const p = state.points;
  if (decidingPoint(state)) return true;
  return p[me] >= 3 && p[me] - p[opp] >= 1;
}
function award(state: State, side: Side): number {
  const me = side - 1, opp = 2 - side;
  const r = state.rules;
  if (inTiebreak(state)) {
    const mtb = inMatchTiebreak(state);
    if (!state.tb_first_server) state.tb_first_server = state.server;
    state.points[me] += 1;
    const target = tiebreakTarget(state);
    const pts = state.points;
    const sudden = r.tiebreak_sudden_death && !mtb;
    if (pts[me] >= target && (sudden || pts[me] - pts[opp] >= 2)) {
      const nextServer = 3 - state.tb_first_server;
      state.tb_first_server = 0;
      if (mtb) {
        completeSet(state, pts[0], pts[1], null);
      } else {
        const games: [number, number] = [state.games[0], state.games[1]];
        games[me] += 1;
        completeSet(state, games[0], games[1], Math.min(pts[0], pts[1]));
      }
      passServe(state, nextServer);
      return side;
    }
    passServe(state, tiebreakServer(state));
    return 0;
  }
  const deciding = Boolean(decidingPoint(state));
  state.points[me] += 1;
  const pts = state.points;
  if (deciding || (pts[me] >= 4 && pts[me] - pts[opp] >= 2)) {
    winGame(state, me);
    return side;
  }
  if (arrEq(pts, [3, 3]) || (pts[0] >= 4 && pts[0] === pts[1])) {
    state.points = [3, 3];
    state.deuces += 1;
  }
  return 0;
}
function winGame(state: State, me: number) {
  const r = state.rules;
  const opp = 1 - me;
  state.games[me] += 1;
  state.points = [0, 0];
  state.deuces = 0;
  passServe(state, 3 - state.server);
  const g = state.games;
  if (g[me] >= r.games && g[me] - g[opp] >= 2) completeSet(state, g[0], g[1], null);
}
function startIfNeeded(state: State) {
  if (state.status === 'warmup' || state.status === 'suspended') state.status = 'live';
  if (!state.started_at) state.started_at = now();
}

/** Award a point to side 1 or 2. */
export function point(state: State, side: number, kind: string = 'normal'): State {
  ensure(state);
  if (state.winner || (side !== 1 && side !== 2)) return state;
  const k = (POINT_KINDS as string[]).includes(kind) ? (kind as PointKind) : 'normal';
  snapshot(state);
  startIfNeeded(state);
  const entry: LogEntry = {
    w: side, srv: state.server, sn: state.serve, t: k,
    bp: gamePointForReceiver(state), tb: inTiebreak(state),
    set: state.sets.length + 1, ts: Math.floor(now()),
  };
  if (state.dbl) {
    const v = doublesView(state)!;
    entry.sp = v.server[1];
    entry.rp = v.receiver[1];
  }
  const gameWonBy = award(state, side as Side);
  if (gameWonBy && !entry.tb) entry.gw = gameWonBy;
  state.serve = 1;
  state.log.push(entry);
  return state;
}
export const ace = (state: State) => point(state, state.server, 'ace');
/** Service fault: 1st serve -> 2nd serve; 2nd serve -> double fault (point to the receiver). */
export function fault(state: State): State {
  ensure(state);
  if (state.winner) return state;
  if (state.serve === 1) {
    snapshot(state);
    startIfNeeded(state);
    state.serve = 2;
    return state;
  }
  return point(state, 3 - state.server, 'double_fault');
}
/** Game-by-game scoring: award the current game (tiebreak / match tiebreak handled like the server). */
export function awardGame(state: State, side: number): State {
  ensure(state);
  if (state.winner || (side !== 1 && side !== 2)) return state;
  snapshot(state);
  startIfNeeded(state);
  const me = side - 1;
  if (inMatchTiebreak(state)) {
    award(state, side as Side);
  } else if (inTiebreak(state)) {
    const games: [number, number] = [state.games[0], state.games[1]];
    games[me] += 1;
    const nextServer = 3 - (state.tb_first_server || state.server);
    state.tb_first_server = 0;
    completeSet(state, games[0], games[1], null);
    passServe(state, nextServer);
  } else {
    winGame(state, me);
  }
  state.points = !inMatchTiebreak(state) ? [0, 0] : state.points;
  state.deuces = 0;
  state.serve = 1;
  return state;
}
export const penalty = (state: State, side: number) => point(state, side, 'penalty');
export function undo(state: State): State {
  ensure(state);
  if (state.history.length) {
    const prev = state.history.pop() as unknown as Record<string, unknown>;
    const history = state.history, log = state.log;
    const logLen = (prev.log_len as number) ?? log.length;
    delete prev.log_len;
    for (const k of Object.keys(state)) delete (state as Record<string, unknown>)[k];
    Object.assign(state, prev);
    state.history = history;
    state.log = log.slice(0, logLen);
    ensure(state);
  }
  return state;
}
/** Change the serving side, or in doubles also which player of it serves. Points played stand. */
export function setServer(state: State, side: number, player?: unknown): State {
  ensure(state);
  const d = state.dbl;
  if (d && (player === 0 || player === 1) && (side === 1 || side === 2)
      && (side !== state.server || d.order[side - 1] !== player)) {
    snapshot(state);
    if (side !== state.server) {
      state.server = side;
      state.serve = 1;
      if (inTiebreak(state) && !(state.points[0] + state.points[1])) state.tb_first_server = 0;
    }
    state.dbl!.order[side - 1] = player;
    return state;
  }
  if ((side === 1 || side === 2) && side !== state.server) {
    snapshot(state);
    state.server = side;
    state.serve = 1;
    if (inTiebreak(state) && !(state.points[0] + state.points[1])) state.tb_first_server = 0;
  }
  return state;
}
export function adjustGames(state: State, side: number, delta: number): State {
  ensure(state);
  if ((side !== 1 && side !== 2) || state.winner) return state;
  snapshot(state);
  state.games[side - 1] = Math.max(0, state.games[side - 1] + delta);
  state.points = [0, 0];
  state.deuces = 0;
  state.serve = 1;
  return state;
}
export function setStatus(state: State, status: string): State {
  ensure(state);
  if (['warmup', 'live', 'suspended'].includes(status) && !state.winner && status !== state.status) {
    snapshot(state);
    state.status = status as Status;
    if (status === 'live' && !state.started_at) state.started_at = now();
  }
  return state;
}
export function endMatch(state: State, winner: number, reason: string): State {
  ensure(state);
  if ((winner === 1 || winner === 2) && ['retired', 'walkover', 'default'].includes(reason) && !state.winner) {
    snapshot(state);
    state.winner = winner;
    state.end_reason = reason as EndReason;
    state.status = 'finished';
    state.ended_at = now();
  }
  return state;
}
export const awaitingConfirmation = (state: State) => Boolean(ensure(state).winner) && !state.confirmed;
export function confirmResult(state: State): State {
  ensure(state);
  if (state.winner && !state.confirmed) {
    snapshot(state);
    state.confirmed = true;
  }
  return state;
}
/** Python int(): accepts ints, integral floats and integer strings, else throws. */
function pyInt(v: unknown): number {
  if (typeof v === 'boolean') return v ? 1 : 0;
  if (typeof v === 'number' && Number.isFinite(v)) return Math.trunc(v);
  if (typeof v === 'string' && /^\s*[-+]?\d+\s*$/.test(v)) return parseInt(v, 10);
  throw new Error('not an int');
}
export function setRules(state: State, rules: Record<string, unknown>): State {
  ensure(state);
  snapshot(state);
  const merged = { ...state.rules } as unknown as Record<string, unknown>;
  for (const [key, def] of Object.entries(DEFAULT_RULES)) {
    if (!(key in rules)) continue;
    const value = rules[key];
    if (typeof def === 'boolean') {
      merged[key] = Boolean(value) && !['0', 'false', 'off'].includes(value as string);
    } else if (typeof def === 'number') {
      try { merged[key] = Math.max(1, pyInt(value)); } catch { /* keep */ }
    } else if (key === 'final_set' && ['full', 'advantage', 'tb10', 'mtb'].includes(value as string)) {
      merged[key] = value;
    } else if (key === 'deuce_mode' && ['advantage', 'golden', 'star'].includes(value as string)) {
      merged[key] = value;
    }
  }
  if (![1, 3, 5].includes(merged.best_of as number)) merged.best_of = 3;
  merged.golden_point = merged.deuce_mode === 'golden';
  state.rules = merged as unknown as Rules;
  return state;
}
export function rulesForPreset(name: string, overrides?: Partial<Rules>): Rules {
  return { ...DEFAULT_RULES, ...(PRESETS[name]?.rules || {}), ...(overrides || {}) };
}

// ---- stats, flags and summaries ---------------------------------------------------
/** Python round() (banker's rounding on .5) so percentages match the server exactly. */
function pyRound(x: number) {
  const f = Math.floor(x), d = x - f;
  if (Math.abs(d - 0.5) < 1e-9) return f % 2 === 0 ? f : f + 1;
  return Math.round(x);
}
const pyPct = (num: number, den: number) => (den ? pyRound((100 * num) / den) : null);

export interface SideStats {
  points_won: number; aces: number; double_faults: number; first_serve_in: number; serve_points: number;
  first_serve_pct: number | null; first_serve_won: number; first_serve_won_pct: number | null;
  second_serve_points: number; second_serve_won: number; second_serve_won_pct: number | null;
  winners: number; forced_errors: number; unforced_errors: number;
  break_points_won: number; break_points: number; break_points_saved: number; break_points_faced: number;
  service_games_won: number; service_games: number; penalties_received: number;
  service_points_won: number; service_points_won_pct: number | null;
  return_points: number; return_points_won: number; return_points_won_pct: number | null;
  longest_run: number; last_10: number;
}

export function stats(state: State): Record<1 | 2, SideStats> {
  const log = ensure(state).log;
  const out = {} as Record<1 | 2, SideStats>;
  for (const s of [1, 2] as const) {
    const o = 3 - s;
    const served = log.filter(e => e.srv === s && e.t !== 'penalty');
    const firstIn = served.filter(e => e.sn === 1 && e.t !== 'double_fault');
    const second = served.filter(e => e.sn === 2);
    const bpChances = log.filter(e => e.bp && e.srv === o);
    const bpFaced = log.filter(e => e.bp && e.srv === s);
    const serviceGames = log.filter(e => e.gw && e.srv === s);
    const ret = log.filter(e => e.srv === o && e.t !== 'penalty');
    const count = (arr: LogEntry[], f: (e: LogEntry) => boolean) => arr.filter(f).length;
    out[s] = {
      points_won: count(log, e => e.w === s),
      aces: count(served, e => e.t === 'ace'),
      double_faults: count(served, e => e.t === 'double_fault'),
      first_serve_in: firstIn.length,
      serve_points: served.length,
      first_serve_pct: pyPct(firstIn.length, served.length),
      first_serve_won: count(firstIn, e => e.w === s),
      first_serve_won_pct: pyPct(count(firstIn, e => e.w === s), firstIn.length),
      second_serve_points: second.length,
      second_serve_won: count(second, e => e.w === s),
      second_serve_won_pct: pyPct(count(second, e => e.w === s), second.length),
      winners: count(log, e => e.w === s && (e.t === 'winner' || e.t === 'ace')),
      forced_errors: count(log, e => e.w === o && e.t === 'forced_error'),
      unforced_errors: count(log, e => e.w === o && e.t === 'unforced_error'),
      break_points_won: count(bpChances, e => e.w === s),
      break_points: bpChances.length,
      break_points_saved: count(bpFaced, e => e.w === s),
      break_points_faced: bpFaced.length,
      service_games_won: count(serviceGames, e => e.gw === s),
      service_games: serviceGames.length,
      penalties_received: count(log, e => e.w === o && e.t === 'penalty'),
      service_points_won: count(served, e => e.w === s),
      service_points_won_pct: pyPct(count(served, e => e.w === s), served.length),
      return_points: ret.length,
      return_points_won: count(ret, e => e.w === s),
      return_points_won_pct: pyPct(count(ret, e => e.w === s), ret.length),
      longest_run: longestRun(log, s),
      last_10: count(log.slice(-10), e => e.w === s),
    };
  }
  return out;
}
export interface PlayerServeStats {
  serve_points: number; serve_points_won: number; aces: number; double_faults: number;
  service_games: number; service_games_won: number;
}
/** Doubles: serving stats per player, {side: [player0, player1]}; null for singles. */
export function playerStats(state: State): Record<1 | 2, PlayerServeStats[]> | null {
  if (!ensure(state).dbl) return null;
  const out = {} as Record<1 | 2, PlayerServeStats[]>;
  for (const s of [1, 2] as const) {
    out[s] = [0, 1].map(p => {
      const served = state.log.filter(e => e.srv === s && e.sp === p && e.t !== 'penalty');
      return {
        serve_points: served.length,
        serve_points_won: served.filter(e => e.w === s).length,
        aces: served.filter(e => e.t === 'ace').length,
        double_faults: served.filter(e => e.t === 'double_fault').length,
        service_games: served.filter(e => e.gw).length,
        service_games_won: served.filter(e => e.gw === s).length,
      };
    });
  }
  return out;
}

function longestRun(log: LogEntry[], side: number) {
  let best = 0, run = 0;
  for (const e of log) { run = e.w === side ? run + 1 : 0; best = Math.max(best, run); }
  return best;
}

function simulate(state: State, side: number): State {
  const sim = {} as Record<string, unknown>;
  for (const [k, v] of Object.entries(state)) if (k !== 'history' && k !== 'log') sim[k] = clone(v);
  sim.history = []; sim.log = [];
  return point(sim as unknown as State, side);
}

export type Flag = '' | 'match point' | 'set point' | 'break point' | 'game point';
/** What the next point means for each side. */
export function pointFlags(state: State): Record<1 | 2, Flag> {
  ensure(state);
  const flags: Record<1 | 2, Flag> = { 1: '', 2: '' };
  if (state.winner) return flags;
  for (const side of [1, 2] as const) {
    const sim = simulate(state, side);
    if (sim.winner === side) flags[side] = 'match point';
    else if (sim.sets.length > state.sets.length) flags[side] = 'set point';
    else if (!arrEq(sim.games, state.games)) flags[side] = side !== state.server ? 'break point' : 'game point';
  }
  return flags;
}
/** True when the players change ends before the next point. */
export function changeOfEnds(state: State): boolean {
  ensure(state);
  if (state.winner || !state.log.length) return false;
  const last = state.log[state.log.length - 1];
  if (inTiebreak(state)) {
    const played = state.points[0] + state.points[1];
    return played > 0 && played % 6 === 0;
  }
  if (last.gw || last.tb) {
    const total = state.games[0] + state.games[1];
    if (total === 0 && state.sets.length) {
      const prev = state.sets[state.sets.length - 1];
      return (prev[0] + prev[1]) % 2 === 1;
    }
    return total % 2 === 1;
  }
  return false;
}
