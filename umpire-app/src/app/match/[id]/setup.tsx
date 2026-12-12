import { useLocalSearchParams, useRouter } from 'expo-router';
import { useState } from 'react';
import { Alert, Pressable, ScrollView, StyleSheet, Switch, Text, View } from 'react-native';
import { PRESETS } from '../../../engine/scoring';
import { Button, Card, Segmented } from '../../../ui/components';
import { useLocalMatch, useUmpire } from '../../../ui/context';
import { C } from '../../../ui/theme';

export default function Setup() {
  const { id } = useLocalSearchParams<{ id: string }>();
  const umpire = useUmpire();
  const router = useRouter();
  const { match } = useLocalMatch(String(id));
  const sport = match?.card.sport || 'tennis';
  const presets = Object.entries(PRESETS).filter(([, p]) => p.sport === sport);
  const [preset, setPreset] = useState<string>('');
  const [server, setServer] = useState<1 | 2>(1);
  const [warmup, setWarmup] = useState(true);
  const [busy, setBusy] = useState(false);
  const chosen = preset || presets[0]?.[0] || 'tennis_bo3';

  if (!match) return null;
  const names = [match.card.player1, match.card.player2];

  const start = async () => {
    setBusy(true);
    try {
      await umpire.start(match.matchid, { preset: chosen, firstServer: server, warmup });
      router.replace(`/match/${encodeURIComponent(match.matchid)}`);
    } catch (e) {
      Alert.alert('Could not start', String((e as Error).message || e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <ScrollView contentContainerStyle={st.wrap}>
      <Text style={st.court}>{match.card.court} · {match.card.matchname}</Text>
      <Text style={st.vs}>{names[0]}</Text>
      <Text style={st.v}>v</Text>
      <Text style={st.vs}>{names[1]}</Text>

      <Text style={st.section}>Format</Text>
      <Card style={{ padding: 0 }}>
        {presets.map(([key, p], i) => (
          <Pressable key={key} onPress={() => setPreset(key)}
            style={[st.option, i > 0 && st.optionLine, chosen === key && { backgroundColor: C.greenSoft }]}>
            <View style={[st.radio, chosen === key && st.radioOn]} />
            <Text style={st.optionText}>{p.label}</Text>
          </Pressable>
        ))}
      </Card>

      <Text style={st.section}>Won the toss and serves first</Text>
      <Segmented value={server} onChange={setServer}
        options={[{ value: 1, label: names[0].split(',')[0] }, { value: 2, label: names[1].split(',')[0] }]} />

      <View style={st.switchRow}>
        <View style={{ flex: 1 }}>
          <Text style={st.optionText}>Start with warm-up</Text>
          <Text style={st.hint}>The match goes live with the first point.</Text>
        </View>
        <Switch value={warmup} onValueChange={setWarmup} trackColor={{ true: C.green, false: C.line }} thumbColor={C.panel}
          ios_backgroundColor={C.line} {...({ activeThumbColor: C.panel } as object)} />
      </View>

      <Button title={busy ? 'Starting…' : warmup ? 'Start warm-up' : 'Start match'} onPress={start} disabled={busy} big
        style={{ marginTop: 20 }} />
      <Text style={st.hint}>The score is kept on this phone first, so you can start even without a connection.</Text>
    </ScrollView>
  );
}

const st = StyleSheet.create({
  wrap: { padding: 16, paddingBottom: 40 },
  court: { fontSize: 13, fontWeight: '800', color: C.green, textTransform: 'uppercase', letterSpacing: 0.5 },
  vs: { fontSize: 20, fontWeight: '800', color: C.ink, marginTop: 4 },
  v: { color: C.faint, fontWeight: '700', marginTop: 2 },
  section: { fontSize: 13, fontWeight: '800', color: C.inkSoft, textTransform: 'uppercase', letterSpacing: 0.6, marginTop: 22, marginBottom: 8 },
  option: { flexDirection: 'row', alignItems: 'center', gap: 12, padding: 14 },
  optionLine: { borderTopWidth: 1, borderTopColor: C.line },
  optionText: { fontSize: 16, color: C.ink, fontWeight: '600', flexShrink: 1 },
  radio: { width: 20, height: 20, borderRadius: 10, borderWidth: 2, borderColor: C.line },
  radioOn: { borderColor: C.green, backgroundColor: C.green },
  switchRow: { flexDirection: 'row', alignItems: 'center', marginTop: 20, gap: 12 },
  hint: { fontSize: 13, color: C.faint, marginTop: 6 },
});
