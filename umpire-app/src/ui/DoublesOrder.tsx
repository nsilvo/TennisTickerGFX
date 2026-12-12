/**
 * Doubles serving order and receiving positions, chosen at the toss and again at the start of
 * every set (both teams may change them then). Shows the resulting serving sequence.
 */
import { StyleSheet, Text, View } from 'react-native';
import { Segmented } from './components';
import type { Person } from './matchview';
import { C } from './theme';

export type Pair = [number, number];

export function DoublesOrder({ teams, teamNames, servingSide, order, recv, onChange, midSet }: {
  teams: [Person[], Person[]];
  teamNames: [string, string];
  /** The team serving the first game of the set. */
  servingSide: 1 | 2;
  order: Pair;
  recv: Pair;
  onChange: (order: Pair, recv: Pair) => void;
  /** Corrected during a set rather than chosen at its start. */
  midSet?: boolean;
}) {
  const who = (side: 1 | 2, idx: number) => teams[side - 1][idx]?.surname || `${teamNames[side - 1]} ${idx + 1}`;
  const other = (3 - servingSide) as 1 | 2;
  const sequence = [
    who(servingSide, order[servingSide - 1]), who(other, order[other - 1]),
    who(servingSide, 1 - order[servingSide - 1]), who(other, 1 - order[other - 1]),
  ];
  const set = (pair: Pair, side: 1 | 2, v: number): Pair => (side === 1 ? [v, pair[1]] : [pair[0], v]);

  return (
    <View style={st.wrap}>
      {([servingSide, other] as const).map(side => (
        <View key={side} style={st.team}>
          <Text style={st.teamName}>{teamNames[side - 1]}{side === servingSide ? (midSet ? ' · serving' : ' · serves first') : ''}</Text>
          <Text style={st.label}>{midSet ? (side === servingSide ? 'Serving this game' : 'Serves their next game')
            : side === servingSide ? 'Serves the first game' : 'Serves their first game'}</Text>
          <Segmented value={order[side - 1]} onChange={v => onChange(set(order, side, v), recv)}
            options={[0, 1].map(i => ({ value: i, label: who(side, i) }))} />
          <Text style={st.label}>Receives in the deuce court (right)</Text>
          <Segmented value={recv[side - 1]} onChange={v => onChange(order, set(recv, side, v))}
            options={[0, 1].map(i => ({ value: i, label: who(side, i) }))} />
        </View>
      ))}
      <Text style={st.sequence} accessibilityLabel={`Serving order ${sequence.join(', ')}`}>
        Serving order: {sequence.join('  →  ')}
      </Text>
    </View>
  );
}

const st = StyleSheet.create({
  wrap: { gap: 12 },
  team: { gap: 6 },
  teamName: { fontSize: 16, fontWeight: '800', color: C.ink },
  label: { fontSize: 13, color: C.inkSoft, fontWeight: '600', marginTop: 2 },
  sequence: { fontSize: 14, fontWeight: '800', color: C.green, marginTop: 4 },
});
