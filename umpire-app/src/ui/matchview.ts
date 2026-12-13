/**
 * Presentation logic for the scoring screen that isn't part of the score itself:
 * player colours, per-match preferences, serving positions, break timers and the
 * match clock. Nothing here changes the score or goes to the server.
 */
import type { LocalEvent, LocalNote } from '../core/store';
import { applyEvent } from '../engine/actions';
import * as S from '../engine/scoring';

// ---- player colours ------------------------------------------------------------------

export interface PlayerColour { key: string; label: string; hex: string; ink: string }

/**
 * Picked to stay apart for the common colour-vision deficiencies and to read on the muted
 * court surfaces below. Colour is never the only signal: initials go with it everywhere.
 */
export const PALETTE: PlayerColour[] = [
  { key: 'blue', label: 'Blue', hex: '#1f5fd1', ink: '#ffffff' },
  { key: 'orange', label: 'Orange', hex: '#e8730c', ink: '#ffffff' },
  { key: 'purple', label: 'Purple', hex: '#7b3fe4', ink: '#ffffff' },
  { key: 'magenta', label: 'Magenta', hex: '#d02f86', ink: '#ffffff' },
  { key: 'yellow', label: 'Yellow', hex: '#f2c230', ink: '#1a1a1a' },
  { key: 'red', label: 'Red', hex: '#d33a2c', ink: '#ffffff' },
  { key: 'teal', label: 'Teal', hex: '#0f8f86', ink: '#ffffff' },
  { key: 'black', label: 'Black', hex: '#1d2329', ink: '#ffffff' },
];
export const colourOf = (key: string) => PALETTE.find(p => p.key === key) || PALETTE[0];

// ---- names -------------------------------------------------------------------------------

/** One player's name, from any of the feed's forms: "SMITH, John", "BONELLO HALL M (GBR)", "Alex TESTONE". */
export interface Person { surname: string; first: string; initials: string }

const titleCase = (t: string) => t.toLowerCase().replace(/(^|[\s\-'])(\p{L})/gu, (_m, a: string, b: string) => a + b.toUpperCase())
  .replace(/\bMc(\p{L})/gu, (_m, b: string) => 'Mc' + b.toUpperCase());

export function parsePerson(raw: string): Person {
  const t = raw.replace(/\([A-Za-z]{2,3}\)/g, ' ').replace(/\s+/g, ' ').trim();
  let surname = '', first = '';
  if (t.includes(',')) {
    [surname, first] = t.split(',').map(x => x.trim());
  } else {
    const w = t.split(' ').filter(Boolean);
    const caps = w.filter(x => x.length > 1 && /\p{Lu}/u.test(x) && x === x.toUpperCase());
    if (w.length > 1 && /^\p{Lu}{1,2}\.?$/u.test(w[w.length - 1])) {          // "BONELLO HALL M"
      first = w.pop()!; surname = w.join(' ');
    } else if (caps.length && caps.length < w.length) {                        // "Alex TESTONE"
      surname = caps.join(' '); first = w.filter(x => !caps.includes(x)).join(' ');
    } else {
      surname = w.pop() || '?'; first = w.join(' ');
    }
  }
  surname = titleCase(surname || '?');
  return { surname, first: first.trim(), initials: `${first.trim().charAt(0)}${surname.charAt(0)}`.toUpperCase() || '?' };
}
/** The one or two players of a side ("A / B" is a doubles team). */
export const sidePlayers = (full: string): Person[] => full.split('/').map(p => p.trim()).filter(Boolean).map(parsePerson);

/** Chip text for a side: "JS" for a player, "T/T" (surname initials) for a team. */
export function initials(full: string): string {
  const people = sidePlayers(full);
  if (people.length > 1) return people.map(p => p.surname.charAt(0)).join('/');
  return people[0]?.initials || '?';
}

// ---- per-match preferences (kept on the device) ---------------------------------------

export type Surface = 'hard' | 'grass' | 'clay' | 'padel';
export interface MatchPrefs {
  colours: [string, string];
  input: 'court' | 'buttons';
  surface: Surface;
  breaks: { changeover: number; set_break: number; shot_clock: number; toilet: number; attire: number; medical: number; warmup: number };   // seconds
  clockStartMs: number | null;                        // umpire's correction of the start time
  countSuspensions: boolean;                          // rain/light delays count towards match time
  swapEnds: boolean;                                  // umpire's manual swap of ends on screen
  countUp: boolean;                                   // timers show the time used rather than the time left
  shotClock: boolean;                                 // time between points, started after each point
  balls: string;                                      // ball changes: '' (none), or "first/every" games, e.g. "7/9"
}
export const DEFAULT_BREAKS = (padel: boolean) => ({ changeover: 90, set_break: 120, shot_clock: padel ? 20 : 25, toilet: 180, attire: 180, medical: 180, warmup: 300 });
export function defaultPrefs(padel: boolean): MatchPrefs {
  return {
    colours: ['blue', 'orange'], input: 'court', surface: padel ? 'padel' : 'hard',
    breaks: DEFAULT_BREAKS(padel), clockStartMs: null, countSuspensions: false, swapEnds: false,
    countUp: true, shotClock: true, balls: '',
  };
}
/** Saved preferences over the defaults (older saves have fewer break times). */
export function loadPrefs(padel: boolean, saved: Partial<MatchPrefs> | null | undefined): MatchPrefs {
  const d = defaultPrefs(padel);
  return { ...d, ...(saved || {}), breaks: { ...d.breaks, ...(saved?.breaks || {}) } };
}
export const prefsKey = (matchid: string) => `prefs:${matchid}`;
export const timerKey = (matchid: string) => `timer:${matchid}`;

export const SURFACES: Record<Surface, { label: string; court: string; runoff: string; line: string }> = {
  hard: { label: 'Hard', court: '#4d6f8c', runoff: '#5d7f6a', line: '#ffffff' },
  grass: { label: 'Grass', court: '#5f8d58', runoff: '#557f4f', line: '#ffffff' },
  clay: { label: 'Clay', court: '#b7735a', runoff: '#ad6b52', line: '#ffffff' },
  padel: { label: 'Padel', court: '#4a6d93', runoff: '#3f5f80', line: '#ffffff' },
};

// ---- ends and serving positions --------------------------------------------------------

/**
 * Changes of ends so far: odd games in each set, and every 6 points in a tiebreak.
 * An odd number means the players have swapped from where they started.
 */
export function changeovers(state: S.State | null): number {
  if (!state) return 0;
  const r = state.rules;
  let n = 0;
  state.sets.forEach(([a, b, tb]) => {
    n += Math.ceil((a + b) / 2);
    if (tb !== null && tb !== undefined) {
      const target = r.tiebreak_points;
      const played = tb + (r.tiebreak_sudden_death ? target : Math.max(target, tb + 2));
      n += Math.floor((played - 1) / 6);
    }
  });
  n += Math.ceil((state.games[0] + state.games[1]) / 2);
  if (S.inTiebreak(state)) n += Math.floor((state.points[0] + state.points[1]) / 6);
  return n;
}

/** Side (1 or 2) at the umpire's left end. */
export function leftSide(state: S.State, manualSwap: boolean): 1 | 2 {
  const swapped = (changeovers(state) % 2 === 1) !== manualSwap;
  return swapped ? 2 : 1;
}

/**
 * Which court the next serve is from. Points played in the game (or tiebreak) even ->
 * deuce court. The engine folds advantage back to 3-3, which keeps the parity right.
 */
export function serveCourt(state: S.State): 'deuce' | 'ad' {
  return (state.points[0] + state.points[1]) % 2 === 0 ? 'deuce' : 'ad';
}

// ---- break timers ------------------------------------------------------------------------

export type BreakKind = 'changeover' | 'set_break' | 'toilet' | 'attire' | 'medical' | 'warmup' | 'custom';
export interface TimerState {
  kind: BreakKind;
  label: string;
  totalMs: number;
  endsAtMs: number;          // when running
  remainingMs: number;       // when paused
  paused: boolean;
  startedAtMs: number;
  side?: 1 | 2;              // the player taking a toilet break or medical time-out
}
export const BREAK_LABEL: Record<BreakKind, string> = {
  changeover: 'Changeover', set_break: 'Set break', toilet: 'Toilet break', attire: 'Change of attire',
  medical: 'Medical time-out', warmup: 'Warm-up', custom: 'Timer',
};
/** Breaks a player takes (counted per player). */
export const PLAYER_BREAKS = ['toilet', 'attire', 'medical'] as const;
export type PlayerBreak = typeof PLAYER_BREAKS[number];

/**
 * What the action that turned `prev` into `next` calls for:
 * a set break (end of a set), a changeover (odd game, not after the first game of a set),
 * 'ends' (change ends with no rest: after the first game, or in a tiebreak), or nothing.
 */
export function breakAfter(prev: S.State | null, next: S.State): BreakKind | 'ends' | null {
  if (!prev || next.winner) return null;
  if (next.sets.length > prev.sets.length) return 'set_break';
  if (next.log.length <= prev.log.length || !S.changeOfEnds(next)) return null;
  if (S.inTiebreak(next)) return 'ends';
  return next.games[0] + next.games[1] === 1 ? 'ends' : 'changeover';
}

export function startTimer(kind: BreakKind, seconds: number, nowMs: number): TimerState {
  return { kind, label: BREAK_LABEL[kind], totalMs: seconds * 1000, endsAtMs: nowMs + seconds * 1000,
           remainingMs: seconds * 1000, paused: false, startedAtMs: nowMs };
}
export function remaining(t: TimerState, nowMs: number): number {
  return t.paused ? t.remainingMs : t.endsAtMs - nowMs;
}
export function adjust(t: TimerState, deltaMs: number, nowMs: number): TimerState {
  if (t.paused) return { ...t, remainingMs: Math.max(0, t.remainingMs + deltaMs) };
  return { ...t, endsAtMs: Math.max(nowMs, t.endsAtMs + deltaMs) };
}
export function setRemaining(t: TimerState, ms: number, nowMs: number): TimerState {
  return t.paused ? { ...t, remainingMs: ms } : { ...t, endsAtMs: nowMs + ms };
}
export function pause(t: TimerState, nowMs: number): TimerState {
  return t.paused ? t : { ...t, paused: true, remainingMs: Math.max(0, t.endsAtMs - nowMs) };
}
export function resume(t: TimerState, nowMs: number): TimerState {
  return t.paused ? { ...t, paused: false, endsAtMs: nowMs + t.remainingMs } : t;
}

/** "1:30", "0:07", "-0:12" (overrun). */
export function mmss(ms: number): string {
  const neg = ms < 0;
  const s = Math.floor(Math.abs(ms) / 1000 + (neg ? 0 : 0.999));
  return `${neg ? '-' : ''}${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
}
/** "1:47" (h:mm) for match time; under an hour "47:05" (m:ss). */
export function clockText(ms: number): string {
  const s = Math.max(0, Math.floor(ms / 1000));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
  return h ? `${h}:${String(m).padStart(2, '0')}` : `${m}:${String(s % 60).padStart(2, '0')}`;
}
/** Parse "1:30", "90", "2:05" -> ms, or null. */
export function parseMmss(text: string): number | null {
  const t = text.trim();
  const m = /^(\d{1,2}):(\d{2})$/.exec(t) || /^()(\d{1,4})$/.exec(t);
  if (!m) return null;
  const mins = m[1] ? Number(m[1]) : 0, secs = Number(m[2]);
  if (m[1] && secs > 59) return null;
  return (mins * 60 + secs) * 1000;
}

// ---- match clock -------------------------------------------------------------------------

const SCORING = new Set(['point', 'ace', 'fault', 'game', 'penalty']);

export interface MatchClock {
  started: boolean;
  startMs: number;
  endMs: number | null;      // set when the match is finished
  matchMs: number;           // playing time (suspensions excluded unless the setting says so)
  setMs: number[];           // per set, current set last
  suspendedMs: number;       // total time suspended (always kept)
  pausedNow: boolean;        // suspended or paused by hand right now
}

/**
 * Match time from the first serve (the first scoring action), worked out from saved event
 * times, so an app restart, a locked phone or a time-zone change never resets it.
 * Suspensions (status events) and the umpire's manual pauses (notes) are excluded unless
 * countSuspensions is set; both totals are kept.
 */
export function matchClock(events: LocalEvent[], notes: LocalNote[], state: S.State, prefs: MatchPrefs, nowMs: number): MatchClock {
  const scoring = events.filter(e => SCORING.has(e.type));
  const firstAt = scoring.length ? scoring[0].at : 0;
  const startMs = prefs.clockStartMs ?? firstAt;
  if (!startMs) return { started: false, startMs: 0, endMs: null, matchMs: 0, setMs: [], suspendedMs: 0, pausedNow: false };
  const endMs = state.winner ? (scoring.length ? scoring[scoring.length - 1].at : nowMs) : null;
  const until = endMs ?? nowMs;

  // Stopped intervals: suspensions (status events) and manual pauses (notes)
  const marks: { at: number; stop: boolean; manual: boolean }[] = [];
  events.forEach(e => {
    if (e.type === 'status' && e.data?.status === 'suspended') marks.push({ at: e.at, stop: true, manual: false });
    else if ((e.type === 'status' && e.data?.status === 'live') || SCORING.has(e.type)) marks.push({ at: e.at, stop: false, manual: false });
  });
  notes.forEach(n => {
    if (n.kind === 'clock_pause') marks.push({ at: n.at, stop: true, manual: true });
    if (n.kind === 'clock_resume') marks.push({ at: n.at, stop: false, manual: true });
  });
  marks.sort((a, b) => a.at - b.at);
  const stops: { from: number; to: number; manual: boolean }[] = [];
  let open: { at: number; manual: boolean } | null = null;
  for (const m of marks) {
    if (m.stop && !open) open = { at: m.at, manual: m.manual };
    else if (!m.stop && open && (m.manual === open.manual || !open.manual)) { stops.push({ from: open.at, to: m.at, manual: open.manual }); open = null; }
  }
  const pausedNow = Boolean(open) && !endMs;
  if (open) stops.push({ from: open.at, to: until, manual: open.manual });

  const overlap = (a: number, b: number, s: { from: number; to: number }) => Math.max(0, Math.min(b, s.to) - Math.max(a, s.from));
  const excluded = (a: number, b: number) =>
    stops.filter(s => s.manual || !prefs.countSuspensions).reduce((n, s) => n + overlap(a, b, s), 0);
  const suspendedMs = stops.filter(s => !s.manual).reduce((n, s) => n + overlap(startMs, until, s), 0);

  // Set boundaries: the last point of each finished set (log times are whole seconds)
  const bounds: number[] = [startMs];
  for (let i = 1; i <= state.sets.length; i++) {
    const last = [...state.log].reverse().find(e => e.set === i);
    bounds.push(last ? last.ts * 1000 : bounds[bounds.length - 1]);
  }
  if (!state.winner) bounds.push(until);
  const setMs: number[] = [];
  for (let i = 0; i + 1 < bounds.length; i++) {
    const a = Math.max(bounds[i], startMs), b = Math.min(bounds[i + 1], until);
    setMs.push(Math.max(0, b - a - excluded(a, b)));
  }
  return { started: true, startMs, endMs, matchMs: Math.max(0, until - startMs - excluded(startMs, until)), setMs, suspendedMs, pausedNow };
}

// ---- ball changes --------------------------------------------------------------------------

/** Ball change schedules: first change after N games (two fewer, for the warm-up), then every M. */
export const BALL_OPTIONS: { value: string; label: string }[] = [
  { value: '', label: 'None' }, { value: '7/9', label: '7 / 9' }, { value: '9/11', label: '9 / 11' }, { value: '11/13', label: '11 / 13' },
];
export function parseBalls(text: string): { first: number; every: number } | null {
  const m = /^(\d{1,2})\/(\d{1,2})$/.exec(text.trim());
  return m && Number(m[1]) > 0 && Number(m[2]) > 0 ? { first: Number(m[1]), every: Number(m[2]) } : null;
}

interface GameSlot { set: number; inSet: number; tiebreak: boolean }
/** Every game started so far, in order; the game being played now is last. A tie-break is one game. */
function gameSlots(state: S.State): GameSlot[] {
  const r = state.rules, out: GameSlot[] = [];
  state.sets.forEach(([a, b, tb], k) => {
    const mtb = r.final_set === 'mtb' && k === r.best_of - 1;
    const n = mtb ? 1 : a + b;
    const endedInTiebreak = mtb || (tb !== null && tb !== undefined) || (Math.max(a, b) === r.tiebreak_at + 1 && Math.min(a, b) === r.tiebreak_at);
    for (let j = 0; j < n; j++) out.push({ set: k, inSet: j, tiebreak: endedInTiebreak && j === n - 1 });
  });
  if (!state.winner) {
    const k = state.sets.length, g = state.games[0] + state.games[1];
    for (let j = 0; j < g; j++) out.push({ set: k, inSet: j, tiebreak: false });
    out.push({ set: k, inSet: g, tiebreak: S.inTiebreak(state) });
  }
  return out;
}

export interface BallInfo {
  /** New balls for the game about to start (no point of it played yet). */
  dueNow: boolean;
  /** Games from now to the next change (0 = this game), or null while a change waits for the next set. */
  inGames: number | null;
  /** A change fell due at the start of a tie-break and waits for the 2nd game of the next set. */
  delayed: boolean;
  changes: number;
}

/**
 * Ball changes as the Rules of Tennis (Rule 3) set them: after an agreed number of games, the first
 * one two games early for the warm-up. A tie-break counts as one game; a change never takes place
 * at the start of a tie-break (or match tie-break) and is delayed to the start of the second game
 * of the next set. Later changes count from the delayed one.
 */
export function ballInfo(state: S.State, plan: string): BallInfo | null {
  const p = parseBalls(plan);
  if (!p) return null;
  const slots = gameSlots(state);
  let next = p.first, pendingSet = -1;
  const at = new Set<number>();
  slots.forEach((g, i) => {
    if (pendingSet >= 0) {
      if (g.set > pendingSet && g.inSet === 1) { at.add(i); next = i + p.every; pendingSet = -1; }
      return;
    }
    if (i >= next) {
      if (g.tiebreak) pendingSet = g.set;
      else { at.add(i); next = i + p.every; }
    }
  });
  const cur = slots.length - 1;
  const fresh = !state.winner && state.points[0] + state.points[1] === 0 && state.serve === 1;
  return {
    dueNow: fresh && at.has(cur), delayed: pendingSet >= 0, changes: at.size,
    inGames: pendingSet >= 0 ? null : Math.max(0, next - cur),
  };
}

// ---- violations ------------------------------------------------------------------------------

export type ViolationKind = 'code' | 'time';
export type Penalty = 'warning' | 'point' | 'game' | 'serve';
export const OFFENCES = [
  'Ball abuse', 'Racket abuse', 'Audible obscenity', 'Visible obscenity', 'Verbal abuse', 'Physical abuse',
  'Unsportsmanlike conduct', 'Coaching', 'Delay of game', 'Best effort', 'Leaving the court', 'Other',
];
export interface Violation { kind: ViolationKind; side: 1 | 2; penalty: Penalty; offence: string; at: number }

/** Scoring events still standing after undos, in order. */
export function standingEvents(events: LocalEvent[], padel: boolean): LocalEvent[] {
  const stack: LocalEvent[] = [];
  let state: S.State | null = null;
  for (const e of events) {
    const top = state?.history[state.history.length - 1];
    try { state = applyEvent(state, e.type, e.data, padel); } catch { continue; }
    if (e.type === 'undo') { if (top && state.history[state.history.length - 1] !== top) stack.pop(); continue; }
    if (state.history[state.history.length - 1] !== top) stack.push(e);
  }
  return stack;
}

/** Each player's code and time violations: warnings are notes, penalties are scoring events. */
export function violations(events: LocalEvent[], notes: LocalNote[], padel: boolean): Violation[] {
  const out: Violation[] = [];
  notes.forEach(n => {
    const d = n.data as Record<string, unknown>;
    if (n.kind === 'violation' && (d.side === 1 || d.side === 2))
      out.push({ kind: d.kind === 'time' ? 'time' : 'code', side: d.side, penalty: 'warning', offence: String(d.offence || ''), at: n.at });
  });
  standingEvents(events, padel).forEach(e => {
    const d = e.data || {};
    if (!d.violation || (d.against !== 1 && d.against !== 2)) return;
    const penalty: Penalty = e.type === 'game' ? 'game' : e.type === 'fault' ? 'serve' : 'point';
    out.push({ kind: d.violation === 'time' ? 'time' : 'code', side: d.against, penalty, offence: String(d.offence || ''), at: e.at });
  });
  return out.sort((a, b) => a.at - b.at);
}

/**
 * The next penalty under the Point Penalty System: code violations go warning, point penalty,
 * then a game penalty each time (the referee may default at any stage). Time violations: a warning,
 * then a fault (loss of serve) for the server or a point penalty for the receiver.
 */
export function nextPenalty(list: Violation[], kind: ViolationKind, side: 1 | 2, serving: boolean): Penalty {
  const n = list.filter(v => v.kind === kind && v.side === side).length;
  if (kind === 'time') return n === 0 ? 'warning' : serving ? 'serve' : 'point';
  return n === 0 ? 'warning' : n === 1 ? 'point' : 'game';
}
export const PENALTY_LABEL: Record<Penalty, string> = { warning: 'Warning', point: 'Point penalty', game: 'Game penalty', serve: 'Fault (loss of serve)' };

// ---- shot clock (time between points) --------------------------------------------------------

export interface ShotClock { totalMs: number; endsAtMs: number; pausedLeftMs: number | null }
export const startShot = (seconds: number, nowMs: number): ShotClock => ({ totalMs: seconds * 1000, endsAtMs: nowMs + seconds * 1000, pausedLeftMs: null });
export const shotLeft = (c: ShotClock, nowMs: number) => (c.pausedLeftMs ?? c.endsAtMs - nowMs);
export const toggleShot = (c: ShotClock, nowMs: number): ShotClock =>
  c.pausedLeftMs === null ? { ...c, pausedLeftMs: Math.max(0, c.endsAtMs - nowMs) } : { ...c, endsAtMs: nowMs + c.pausedLeftMs, pausedLeftMs: null };

/** Timer text: time left, or with countUp the time used ("0:00" up to the limit, then on past it). */
export function timerText(totalMs: number, leftMs: number, countUp: boolean): string {
  if (!countUp) return mmss(Math.max(0, leftMs));
  const s = Math.max(0, Math.floor((totalMs - leftMs) / 1000));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
}

// ---- the umpire's score call ---------------------------------------------------------------

const CALL_POINTS = ['Love', 'Fifteen', 'Thirty', 'Forty'];
const CALL_NUMS = ['zero', 'one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine', 'ten',
  'eleven', 'twelve', 'thirteen', 'fourteen', 'fifteen', 'sixteen', 'seventeen', 'eighteen', 'nineteen', 'twenty'];
const SET_ORD = ['first', 'second', 'third', 'fourth', 'fifth'];
const num = (n: number) => CALL_NUMS[n] ?? String(n);
const cap = (t: string) => t.charAt(0).toUpperCase() + t.slice(1);

/**
 * The score as the umpire calls it. In a game the server's score comes first ("Love–fifteen",
 * "Fifteen all", "Deuce", "Advantage Smith"); in a tie-break the leader's points, then their
 * name ("Three–two, Smith"); after a game, the game and the games score ("Game Smith. Smith
 * leads 3 games to 2"). `score` is the short form for the screen, `words` what is said.
 */
export function scoreCall(state: S.State, names: [string, string]): { score: string; words: string; long?: boolean } | null {
  if (state.status === 'warmup' && !state.log.length) return null;
  const [p1, p2] = state.points;
  const srv = (state.server === 2 ? 2 : 1) as 1 | 2;
  const last = state.log[state.log.length - 1];
  const name = (side: number) => names[side - 1];
  if (state.winner) return { score: `GAME, SET AND MATCH ${name(state.winner).toUpperCase()}`, words: `Game, set and match ${name(state.winner)}`, long: true };

  // Just after a game (or a set): the game call stands until the next point
  if (last && p1 === 0 && p2 === 0 && (last.gw || last.tb)) {
    const w = last.w as 1 | 2;
    const [g1, g2] = state.games;
    if (g1 === 0 && g2 === 0 && state.sets.length) {
      const [a, b] = state.sets[state.sets.length - 1];
      const sw = a > b ? 1 : 2, hi = Math.max(a, b), lo = Math.min(a, b);
      const ord = SET_ORD[state.sets.length - 1] || `${state.sets.length}th`;
      return { score: `GAME AND SET ${name(sw).toUpperCase()} · ${hi}–${lo}`, words: `Game and ${ord} set ${name(sw)}, ${hi} games to ${lo}`, long: true };
    }
    const lead = g1 === g2 ? 0 : g1 > g2 ? 1 : 2, hi = Math.max(g1, g2), lo = Math.min(g1, g2);
    const games = lead ? `${name(lead)} leads ${hi} game${hi === 1 ? '' : 's'} to ${lo === 0 ? 'love' : lo}` : `${g1} game${g1 === 1 ? '' : 's'} all`;
    return { score: `GAME ${name(w).toUpperCase()} · ${lead ? `${hi}–${lo}` : `${g1} ALL`}`, words: `Game ${name(w)}. ${games}`, long: true };
  }
  if (S.inTiebreak(state)) {
    if (p1 === p2) return { score: p1 ? `${p1} ALL` : '0–0', words: p1 ? `${cap(num(p1))} all` : '' };
    const lead = p1 > p2 ? 1 : 2, hi = Math.max(p1, p2), lo = Math.min(p1, p2);
    return { score: `${hi}–${lo} ${name(lead).toUpperCase()}`, words: `${cap(num(hi))}–${num(lo)}, ${name(lead)}` };
  }
  const s = srv === 1 ? p1 : p2, r = srv === 1 ? p2 : p1;
  if (s >= 3 && r >= 3) {
    if (s === r) {
      const deciding = S.decidingPoint(state);
      return { score: 'DEUCE', words: deciding ? 'Deuce, deciding point' : 'Deuce' };
    }
    const adv = s > r ? srv : (3 - srv) as 1 | 2;
    return { score: `AD ${name(adv).toUpperCase()}`, words: `Advantage ${name(adv)}` };
  }
  const short = (n: number) => (n === 0 ? '0' : ['', '15', '30', '40'][n]);
  if (s === r) return { score: s ? `${short(s)} ALL` : '0–0', words: s ? `${CALL_POINTS[s]} all` : '' };
  return { score: `${short(s)}–${short(r)}`, words: `${CALL_POINTS[s]}–${CALL_POINTS[r].toLowerCase()}` };
}
