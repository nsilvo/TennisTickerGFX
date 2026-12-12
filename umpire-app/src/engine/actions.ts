/**
 * Applies one umpire event to a match state, exactly as the server's apply_manual_action
 * does for the same event, and computes the server's state hash so the app can confirm
 * that both sides agree after every sync.
 */
import { sha256 } from '@noble/hashes/sha2.js';
import { bytesToHex, utf8ToBytes } from '@noble/hashes/utils.js';
import * as S from './scoring';

export type EventType =
  | 'start' | 'point' | 'game' | 'ace' | 'fault' | 'penalty' | 'undo' | 'server' | 'games'
  | 'rules' | 'status' | 'end' | 'lock' | 'complete' | 'doubles';

export interface EventData {
  side?: number;
  kind?: string;
  delta?: number;
  preset?: string;
  rules?: Record<string, unknown>;
  status?: string;
  reason?: string;
  locked?: boolean;
  lock?: boolean;
  from_feed?: boolean;
  // Detail kept for the audit log and stats (not used by the score)
  [k: string]: unknown;
}

/** Python int(x or 1) > 0 for the games correction. */
const deltaSign = (d: unknown) => (Number(d || 1) > 0 ? 1 : -1);

/**
 * Apply an event. `state` is null before the match is started. Returns the new state
 * (mutated in place when not null) or throws for an event the server would reject.
 */
export function applyEvent(state: S.State | null, type: EventType, data: EventData, padel = false): S.State {
  const side = Number(data.side || 0);
  if (type === 'start') {
    if (state) return state;
    const preset = data.preset && S.PRESETS[data.preset] ? data.preset : '';
    let rules = preset ? S.rulesForPreset(preset) : S.defaultRules(padel);
    rules = S.setRules(S.newState(rules), (data.rules as Record<string, unknown>) || {}).rules;
    // The app always starts from 0-0 (from_feed false): the umpire's score is the score
    const st = S.newState(rules, side === 1 || side === 2 ? side : 1);
    if (data.status === 'warmup' || data.status === 'live') st.status = data.status;
    st.feed_lock = Boolean(data.lock);
    st.preset = preset;
    if (data.doubles && typeof data.doubles === 'object' && !Array.isArray(data.doubles)) S.initDoubles(st, data.doubles);
    return st;
  }
  if (!state) throw new Error('not_started');
  switch (type) {
    case 'point': S.point(state, side, String(data.kind || 'normal')); break;
    case 'game': S.awardGame(state, side); break;
    case 'ace': S.ace(state); break;
    case 'fault': S.fault(state); break;
    case 'penalty': S.penalty(state, side); break;
    case 'undo': S.undo(state); break;
    case 'server': S.setServer(state, side, data.player); break;
    case 'doubles': S.setDoubles(state, data.order, data.recv); break;
    case 'games': S.adjustGames(state, side, deltaSign(data.delta)); break;
    case 'rules': {
      const preset = data.preset && S.PRESETS[data.preset] ? data.preset : '';
      S.setRules(state, preset ? (S.rulesForPreset(preset) as unknown as Record<string, unknown>)
                               : ((data.rules as Record<string, unknown>) || {}));
      state.preset = preset;
      break;
    }
    case 'status': S.setStatus(state, String(data.status || '')); break;
    case 'end': S.endMatch(state, side, String(data.reason || '')); break;
    case 'lock': state.feed_lock = Boolean(data.locked); break;
    case 'complete': S.confirmResult(state); break;
    default: throw new Error('bad_action');
  }
  return state;
}

// ---- state hash (same as server.state_hash) ------------------------------------
/** json.dumps(value, sort_keys=True) with Python's default separators. */
export function pyJson(v: unknown): string {
  if (v === null || v === undefined) return 'null';
  if (typeof v === 'boolean') return v ? 'true' : 'false';
  if (typeof v === 'number') return Number.isInteger(v) ? String(v) : pyFloat(v);
  if (typeof v === 'string') return pyString(v);
  if (Array.isArray(v)) return '[' + v.map(pyJson).join(', ') + ']';
  const obj = v as Record<string, unknown>;
  return '{' + Object.keys(obj).sort().map(k => pyString(k) + ': ' + pyJson(obj[k])).join(', ') + '}';
}
function pyFloat(x: number) {
  const s = String(x);
  return /[.e]/.test(s) ? s : s + '.0';
}
function pyString(s: string) {
  let out = '"';
  for (const ch of s) {
    const c = ch.codePointAt(0)!;
    if (ch === '"') out += '\\"';
    else if (ch === '\\') out += '\\\\';
    else if (ch === '\n') out += '\\n';
    else if (ch === '\r') out += '\\r';
    else if (ch === '\t') out += '\\t';
    else if (c < 0x20 || c > 0x7e) {
      if (c > 0xffff) {
        const v = c - 0x10000;
        out += '\\u' + (0xd800 + (v >> 10)).toString(16).padStart(4, '0') + '\\u' + (0xdc00 + (v & 0x3ff)).toString(16).padStart(4, '0');
      } else out += '\\u' + c.toString(16).padStart(4, '0');
    } else out += ch;
  }
  return out + '"';
}

export function stateHash(state: S.State | null): string {
  if (!state) return '';
  const core: Record<string, unknown> = {};
  for (const k of ['sets', 'games', 'points', 'server', 'serve', 'winner', 'status', 'deuces']) core[k] = state[k];
  return bytesToHex(sha256(utf8ToBytes(pyJson(core)))).slice(0, 16);
}
