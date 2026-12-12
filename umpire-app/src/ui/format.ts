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

/**
 * Which end each side is at: number of changes of ends so far (odd games in each set,
 * every 6 points in a tiebreak). Odd -> the players have swapped from where they started.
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
