/**
 * Point-by-point log: every scoring action saved on the device (replayed to show the score
 * after it) merged with the umpire's notes (lets, timer changes, colour and ends changes).
 */
import { useMemo } from 'react';
import { FlatList, StyleSheet, Text, View } from 'react-native';
import type { LocalEvent, LocalNote } from '../core/store';
import { applyEvent } from '../engine/actions';
import type { State } from '../engine/scoring';
import { pointLabels } from '../engine/scoring';
import { C } from './theme';

interface Line { key: string; at: number; text: string; score: string; tone: 'point' | 'game' | 'set' | 'note' | 'fix'; colour?: string; synced?: boolean }

const time = (ms: number) => new Date(ms).toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit', second: '2-digit' });

export function describeNote(n: LocalNote): string {
  const d = n.data as Record<string, any>;
  switch (n.kind) {
    case 'let': return `Let${d.serve === 2 ? ' (2nd serve)' : ''}`;
    case 'timer_start': return `${d.label} started (${d.text})`;
    case 'timer_adjust': return `${d.label} ${d.text}`;
    case 'timer_end': return `${d.label} ended${d.early ? ' early' : ''} at ${d.text}`;
    case 'timer_default': return `${d.label} time for the rest of the match: ${d.text}`;
    case 'clock_pause': return 'Match clock paused';
    case 'clock_resume': return 'Match clock resumed';
    case 'clock_start': return `Match start time set to ${d.text}`;
    case 'colour': return `${d.name}: colour ${d.colour}`;
    case 'swap_ends': return 'Ends swapped on screen';
    case 'toss': return `Toss: ${d.text}`;
    case 'called': return d.say ? `Called “${d.say}”` : `Done: ${String(d.title || '').toLowerCase()}`;
    case 'new_balls': return `New balls (change ${d.change})`;
    case 'balls_plan': return `Ball changes: ${d.text}`;
    case 'violation': return `${d.kind === 'time' ? 'Time violation' : `Code violation (${d.offence})`}: warning, ${d.name}`;
    default: return n.kind;
  }
}

export function LogPanel({ events, notes, padel, names, colours, players }: {
  events: LocalEvent[]; notes: LocalNote[]; padel: boolean; names: [string, string]; colours: [string, string];
  /** Doubles: each side's player surnames, to name the individual server. */
  players?: [string[], string[]];
}) {
  const lines = useMemo(() => {
    const violationText = (d: Record<string, unknown>) =>
      `${d.violation === 'time' ? 'time violation' : `code violation, ${String(d.offence || '').toLowerCase()}`}, ${names[Number(d.against) - 1] || ''}`;
    const playerName = (side: number, idx: number | undefined) =>
      (idx !== undefined && players?.[side - 1]?.[idx]) || names[side - 1];
    const out: Line[] = [];
    let state: State | null = null;
    for (const e of events) {
      // The engine updates the score in place, so keep the counts from before the action
      const before = { sets: state?.sets.length ?? 0, log: state?.log.length ?? 0 };
      try { state = applyEvent(state, e.type, e.data, padel); } catch { continue; }
      if (!state) continue;
      const s: State = state;
      const [a, b] = pointLabels(s);
      const score = s.winner ? s.sets.map(x => `${x[0]}-${x[1]}`).join(' ')
        : `${s.sets.map(x => `${x[0]}-${x[1]}`).concat(`${s.games[0]}-${s.games[1]}`).join(' ')}  ${a}-${b}`;
      const lastLog = s.log.length > before.log ? s.log[s.log.length - 1] : null;
      let text = '', tone: Line['tone'] = 'point', colour: string | undefined;
      const side = Number(e.data?.side) as 1 | 2;
      switch (e.type) {
        case 'start': text = 'Match set up'; tone = 'note'; break;
        case 'point':
        case 'ace':
        case 'penalty': {
          const w = lastLog ? lastLog.w : side;
          const kind = lastLog?.t;
          const how = { ace: 'Ace', double_fault: 'Double fault', winner: 'Winner', forced_error: 'Forced error', unforced_error: 'Unforced error', penalty: 'Point penalty', normal: '' }[kind || 'normal'];
          // In doubles an ace or double fault names the player who served it
          const byServer = lastLog?.sp !== undefined && (kind === 'ace' || kind === 'double_fault') ? ` (${playerName(lastLog.srv, lastLog.sp)})` : '';
          text = `Point ${names[w - 1]}${how ? ` · ${how}${byServer}` : ''}`;
          if (e.data?.violation) text += ` (${violationText(e.data)})`;
          colour = colours[w - 1];
          if (s.sets.length > before.sets) { tone = 'set'; text += ` · Set ${names[w - 1]}`; }
          else if (lastLog?.gw) { tone = 'game'; text += ` · Game ${names[w - 1]}`; }
          break;
        }
        case 'fault':
          if (lastLog) {
            const what = e.data?.violation ? `Double fault (${violationText(e.data)})` : e.data?.how === 'foot' ? 'Double fault (foot fault)' : 'Double fault';
            text = `${what}${lastLog.sp !== undefined ? ` (${playerName(lastLog.srv, lastLog.sp)})` : ''} · point ${names[lastLog.w - 1]}`; colour = colours[lastLog.w - 1];
            if (s.sets.length > before.sets) { tone = 'set'; text += ` · Set ${names[lastLog.w - 1]}`; }
            else if (lastLog.gw) { tone = 'game'; text += ` · Game ${names[lastLog.w - 1]}`; }
          }
          else text = e.data?.violation ? `Fault (${violationText(e.data)})` : e.data?.how === 'foot' ? 'Foot fault' : 'Fault';
          break;
        case 'game': text = e.data?.violation ? `Game penalty: game to ${names[side - 1]} (${violationText(e.data)})` : `Game awarded to ${names[side - 1]}`;
          tone = 'fix'; colour = colours[side - 1]; break;
        case 'undo': text = 'Undo'; tone = 'fix'; break;
        case 'server': {
          const pl = e.data?.player;
          text = typeof pl === 'number' && s.dbl ? `Server corrected: ${playerName(side, pl)} serves` : `Server changed to ${names[side - 1]}`;
          tone = 'fix'; break;
        }
        case 'doubles': {
          const v = s.dbl;
          text = v ? `Serving order: ${playerName(1, v.order[0])} and ${playerName(2, v.order[1])} serve first; deuce court ${playerName(1, v.recv[0])} and ${playerName(2, v.recv[1])}`
            : 'Serving order'; tone = 'fix'; break;
        }
        case 'games': text = `Games corrected: ${names[side - 1]} ${Number(e.data?.delta) > 0 ? '+1' : '−1'}`; tone = 'fix'; break;
        case 'status': text = { live: 'Play started', suspended: 'Play suspended', warmup: 'Warm-up' }[String(e.data?.status)] || 'Status'; tone = 'note'; break;
        case 'end': text = `Match ended: ${names[side - 1]} wins (${e.data?.reason})`; tone = 'set'; break;
        case 'complete': text = 'Result signed off'; tone = 'set'; break;
        case 'rules': text = 'Format changed'; tone = 'fix'; break;
        default: text = e.type; tone = 'note';
      }
      out.push({ key: e.id, at: e.at, text, score, tone, colour, synced: Boolean(e.sent) });
    }
    for (const n of notes) out.push({ key: n.id, at: n.at, text: describeNote(n), score: '', tone: 'note' });
    out.sort((x, y) => y.at - x.at);
    return out;
  }, [events, notes, padel, names, colours, players]);

  return (
    <FlatList data={lines} keyExtractor={l => l.key} contentContainerStyle={{ padding: 12, paddingBottom: 40 }}
      ListEmptyComponent={<Text style={ls.empty}>Nothing recorded yet.</Text>}
      renderItem={({ item }) => (
        <View style={[ls.row, item.tone === 'game' && ls.game, item.tone === 'set' && ls.set]}>
          <View style={[ls.bar, { backgroundColor: item.colour || 'transparent' }]} />
          <Text style={ls.time}>{time(item.at)}</Text>
          <View style={{ flex: 1 }}>
            <Text style={[ls.text, item.tone === 'fix' && { color: C.amber }, item.tone === 'note' && { color: C.inkSoft }]}>{item.text}</Text>
            {item.score ? <Text style={ls.score}>{item.score}</Text> : null}
          </View>
          {item.tone !== 'note' || item.score ? <Text style={[ls.sync, item.synced && { color: C.green }]}>{item.synced ? '✓' : '•'}</Text> : null}
        </View>
      )} />
  );
}

const ls = StyleSheet.create({
  empty: { color: C.faint, textAlign: 'center', marginTop: 30 },
  row: { flexDirection: 'row', alignItems: 'center', gap: 10, backgroundColor: C.panel, borderRadius: 10, paddingVertical: 8, paddingRight: 10, marginBottom: 4, borderWidth: 1, borderColor: C.line, overflow: 'hidden' },
  game: { borderColor: '#b9d3c2' },
  set: { borderColor: C.green, borderWidth: 2 },
  bar: { width: 5, alignSelf: 'stretch' },
  time: { fontSize: 12, color: C.faint, fontVariant: ['tabular-nums'], width: 62 },
  text: { fontSize: 15, fontWeight: '700', color: C.ink },
  score: { fontSize: 12, color: C.inkSoft, fontVariant: ['tabular-nums'], marginTop: 1 },
  sync: { fontSize: 14, color: C.faint, fontWeight: '900' },
});
