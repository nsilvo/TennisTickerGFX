import { useLocalSearchParams } from 'expo-router';
import { ScrollView, StyleSheet, Text, View } from 'react-native';
import { SideStats, stats } from '../../../engine/scoring';
import { useLocalMatch } from '../../../ui/context';
import { setsLine, shortName } from '../../../ui/format';
import { C, R } from '../../../ui/theme';

type Row = { label: string; value: (s: SideStats) => string; bar?: (s: SideStats) => number };
const pct = (v: number | null) => (v === null ? '–' : `${v}%`);
const ROWS: Row[] = [
  { label: 'Points won', value: s => String(s.points_won), bar: s => s.points_won },
  { label: 'Aces', value: s => String(s.aces), bar: s => s.aces },
  { label: 'Double faults', value: s => String(s.double_faults), bar: s => s.double_faults },
  { label: '1st serve in', value: s => `${s.first_serve_in}/${s.serve_points} ${pct(s.first_serve_pct)}`, bar: s => s.first_serve_pct ?? 0 },
  { label: '1st serve points won', value: s => `${s.first_serve_won}/${s.first_serve_in} ${pct(s.first_serve_won_pct)}`, bar: s => s.first_serve_won_pct ?? 0 },
  { label: '2nd serve points won', value: s => `${s.second_serve_won}/${s.second_serve_points} ${pct(s.second_serve_won_pct)}`, bar: s => s.second_serve_won_pct ?? 0 },
  { label: 'Return points won', value: s => `${s.return_points_won}/${s.return_points} ${pct(s.return_points_won_pct)}`, bar: s => s.return_points_won_pct ?? 0 },
  { label: 'Break points won', value: s => `${s.break_points_won}/${s.break_points}`, bar: s => s.break_points_won },
  { label: 'Break points saved', value: s => `${s.break_points_saved}/${s.break_points_faced}`, bar: s => s.break_points_saved },
  { label: 'Service games won', value: s => `${s.service_games_won}/${s.service_games}`, bar: s => s.service_games_won },
  { label: 'Winners', value: s => String(s.winners), bar: s => s.winners },
  { label: 'Forced errors', value: s => String(s.forced_errors), bar: s => s.forced_errors },
  { label: 'Unforced errors', value: s => String(s.unforced_errors), bar: s => s.unforced_errors },
  { label: 'Longest run of points', value: s => String(s.longest_run), bar: s => s.longest_run },
  { label: 'Last 10 points', value: s => String(s.last_10), bar: s => s.last_10 },
  { label: 'Penalties', value: s => String(s.penalties_received) },
];

export default function Stats() {
  const { id } = useLocalSearchParams<{ id: string }>();
  const { match } = useLocalMatch(String(id));
  if (!match?.state) return null;
  const st = stats(match.state);
  const names = [shortName(match.card.player1), shortName(match.card.player2)];
  return (
    <ScrollView contentContainerStyle={{ padding: 16, paddingBottom: 40 }}>
      <View style={sx.head}>
        <Text style={[sx.name, { textAlign: 'left' }]}>{names[0]}</Text>
        <Text style={sx.score}>{setsLine(match.state)}</Text>
        <Text style={[sx.name, { textAlign: 'right' }]}>{names[1]}</Text>
      </View>
      <View style={sx.card}>
        {ROWS.map((r, i) => {
          const a = r.bar?.(st[1]) ?? 0, b = r.bar?.(st[2]) ?? 0;
          const total = a + b || 1;
          return (
            <View key={r.label} style={[sx.row, i > 0 && sx.line]}>
              <View style={sx.values}>
                <Text style={[sx.v, a > b && sx.lead]}>{r.value(st[1])}</Text>
                <Text style={sx.label}>{r.label}</Text>
                <Text style={[sx.v, { textAlign: 'right' }, b > a && sx.lead]}>{r.value(st[2])}</Text>
              </View>
              {r.bar ? (
                <View style={sx.bar}>
                  <View style={{ flex: a / total, backgroundColor: C.green }} />
                  <View style={{ flex: b / total, backgroundColor: C.ball }} />
                </View>
              ) : null}
            </View>
          );
        })}
      </View>
      <Text style={sx.note}>From the points scored on this phone. Winners and errors appear when detailed point entry is on.</Text>
    </ScrollView>
  );
}

const sx = StyleSheet.create({
  head: { flexDirection: 'row', alignItems: 'center', marginBottom: 12, gap: 8 },
  name: { flex: 1, fontSize: 17, fontWeight: '800', color: C.ink },
  score: { fontSize: 14, fontWeight: '700', color: C.inkSoft, fontVariant: ['tabular-nums'] },
  card: { backgroundColor: C.panel, borderRadius: R.card, borderWidth: 1, borderColor: C.line, paddingHorizontal: 14 },
  row: { paddingVertical: 10 },
  line: { borderTopWidth: 1, borderTopColor: C.line },
  values: { flexDirection: 'row', alignItems: 'center' },
  v: { flex: 1, fontSize: 15, fontWeight: '700', color: C.inkSoft, fontVariant: ['tabular-nums'] },
  lead: { color: C.ink, fontWeight: '900' },
  label: { flex: 1.4, textAlign: 'center', fontSize: 13, color: C.faint, fontWeight: '600' },
  bar: { flexDirection: 'row', height: 5, borderRadius: 3, overflow: 'hidden', backgroundColor: C.page, marginTop: 6 },
  note: { color: C.faint, fontSize: 13, marginTop: 12, textAlign: 'center' },
});
