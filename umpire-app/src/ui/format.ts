import * as S from '../engine/scoring';

/** "6-4 3-6 2-1" (+ tiebreak loser points as 7-6(5)). */
export function setsLine(state: S.State | null): string {
  if (!state) return '';
  const parts = state.sets.map(([a, b, tb]) => `${a}-${b}${tb !== null && tb !== undefined ? `(${tb})` : ''}`);
  if (!state.winner) parts.push(`${state.games[0]}-${state.games[1]}`);
  return parts.join('  ');
}

export function statusLabel(state: S.State | null): string {
  if (!state) return 'Not started';
  if (state.winner) return state.confirmed ? 'Signed off' : 'Finished';
  return { warmup: 'Warm-up', live: 'Live', suspended: 'Suspended', finished: 'Finished' }[state.status];
}

/** Changes of ends so far (kept with the other court logic). */
export { changeovers } from './matchview';

export function shortName(full: string): string {
  // "SMITH, John" -> "Smith"; doubles "A / B" kept short
  return full.split('/').map(p => {
    const t = p.trim();
    const surname = t.includes(',') ? t.split(',')[0] : t.split(' ').slice(-1)[0];
    return surname.charAt(0).toUpperCase() + surname.slice(1).toLowerCase();
  }).join(' / ');
}

export function ago(ms: number): string {
  if (!ms) return 'never';
  const s = Math.round((Date.now() - ms) / 1000);
  if (s < 5) return 'just now';
  if (s < 60) return `${s}s ago`;
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  return `${Math.round(s / 3600)} h ago`;
}
