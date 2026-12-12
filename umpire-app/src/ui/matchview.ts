/**
 * Presentation logic for the scoring screen that isn't part of the score itself:
 * player colours, per-match preferences, serving positions, break timers and the
 * match clock. Nothing here changes the score or goes to the server.
 */
import type { LocalEvent, LocalNote } from '../core/store';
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
  breaks: { changeover: number; set_break: number };   // seconds
  clockStartMs: number | null;                        // umpire's correction of the start time
  countSuspensions: boolean;                          // rain/light delays count towards match time
  swapEnds: boolean;                                  // umpire's manual swap of ends on screen
}
export function defaultPrefs(padel: boolean): MatchPrefs {
  return {
    colours: ['blue', 'orange'], input: 'court', surface: padel ? 'padel' : 'hard',
    breaks: { changeover: 90, set_break: 120 }, clockStartMs: null, countSuspensions: false, swapEnds: false,
  };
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

export type BreakKind = 'changeover' | 'set_break' | 'custom';
export interface TimerState {
  kind: BreakKind;
  label: string;
  totalMs: number;
  endsAtMs: number;          // when running
  remainingMs: number;       // when paused
  paused: boolean;
  startedAtMs: number;
}
export const BREAK_LABEL: Record<BreakKind, string> = { changeover: 'Changeover', set_break: 'Set break', custom: 'Timer' };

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
