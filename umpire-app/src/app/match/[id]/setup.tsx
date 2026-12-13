import { useLocalSearchParams, useRouter } from 'expo-router';
import { useState } from 'react';
import { Alert, Pressable, ScrollView, StyleSheet, Switch, Text, View } from 'react-native';
import { PRESETS } from '../../../engine/scoring';
import { Button, Card, Segmented } from '../../../ui/components';
import { useLocalMatch, useUmpire } from '../../../ui/context';
import { DoublesOrder, Pair } from '../../../ui/DoublesOrder';
import { shortName } from '../../../ui/format';
import { BALL_OPTIONS, loadPrefs, MatchPrefs, mmss, prefsKey, sidePlayers, startTimer, timerKey } from '../../../ui/matchview';
import { C } from '../../../ui/theme';

type Choice = 'serve' | 'receive' | 'end' | 'defer';
const CHOICE_TEXT: Record<Choice, string> = { serve: 'to serve', receive: 'to receive', end: 'an end', defer: 'to let the opponent choose first' };

export default function Setup() {
  const { id } = useLocalSearchParams<{ id: string }>();
  const umpire = useUmpire();
  const router = useRouter();
  const { match } = useLocalMatch(String(id));
  const sport = match?.card.sport || 'tennis';
  const presets = Object.entries(PRESETS).filter(([, p]) => p.sport === sport);
  const [preset, setPreset] = useState<string>('');
  const [server, setServer] = useState<1 | 2>(1);
  const [toss, setToss] = useState<1 | 2>(1);
  const [choice, setChoice] = useState<Choice>('serve');
  const [leftSide, setLeftSide] = useState<1 | 2>(1);
  const [warmup, setWarmup] = useState(true);
  const [busy, setBusy] = useState(false);
  const [order, setOrder] = useState<Pair>([0, 0]);
  const [recv, setRecv] = useState<Pair>([0, 0]);
  const [ballsPick, setBallsPick] = useState<string | null>(null);
  const chosen = preset || presets[0]?.[0] || 'tennis_bo3';

  if (!match) return null;
  const names = [match.card.player1, match.card.player2];
  const sides = [{ value: 1 as const, label: shortName(names[0]) }, { value: 2 as const, label: shortName(names[1]) }];
  const teams = [sidePlayers(names[0]), sidePlayers(names[1])] as const;
  // Doubles when either side is a pair ("A / B"); padel is always played in pairs
  const doubles = teams[0].length > 1 || teams[1].length > 1;

  // Ball changes: the tournament's setting, which the umpire may change for this match
  const tournamentBalls = typeof match.card.balls === 'string' ? match.card.balls : null;
  const balls = ballsPick ?? tournamentBalls ?? '';
  const ballName = (v: string) => BALL_OPTIONS.find(o => o.value === v)?.label.replace(/ /g, '') || v;
  const ballsHint = tournamentBalls === null
    ? 'No ball changes are set for this tournament: choose them for this match.'
    : balls === tournamentBalls
      ? `Set for ${match.card.tname || 'this tournament'}: ${tournamentBalls ? `${ballName(tournamentBalls)} games` : 'no ball changes'}.`
      : `Changed for this match only (the tournament uses ${tournamentBalls ? ballName(tournamentBalls) : 'no ball changes'}).`;

  const other = (3 - toss) as 1 | 2;
  // The toss winner's choice settles the server for "serve" or "receive"; otherwise the other side chooses
  const pickToss = (winner: 1 | 2, c: Choice) => {
    setToss(winner); setChoice(c);
    if (c === 'serve') setServer(winner);
    if (c === 'receive') setServer((3 - winner) as 1 | 2);
  };
  const tossHint = {
    serve: `${shortName(names[other - 1])} chooses the end.`,
    receive: `${shortName(names[other - 1])} chooses the end.`,
    end: `${shortName(names[other - 1])} chooses to serve or receive.`,
    defer: `${shortName(names[other - 1])} makes the first choice; ${shortName(names[toss - 1])} the other.`,
  }[choice];

  const start = async () => {
    setBusy(true);
    try {
      // Starting ends from the toss, and the toss itself for the log, kept on this phone
      const saved = await umpire.store.getKv<MatchPrefs>(prefsKey(match.matchid));
      const prefs = { ...loadPrefs(match.padel, saved), swapEnds: leftSide === 2, balls };
      await umpire.store.setKv(prefsKey(match.matchid), prefs);
      await umpire.start(match.matchid, { preset: chosen, firstServer: server, warmup, ...(doubles ? { doubles: { order, recv } } : {}) });
      await umpire.store.addNote(match.matchid, 'toss', {
        text: `${shortName(names[toss - 1])} won the toss and chose ${CHOICE_TEXT[choice]}; ${shortName(names[server - 1])} serves first, ${shortName(names[leftSide - 1])} starts at the umpire's left`,
      }, umpire.api.serverNow());
      await umpire.store.addNote(match.matchid, 'balls_plan', {
        text: `${balls ? ballName(balls) : 'none'}${tournamentBalls !== null && balls !== tournamentBalls ? ' (changed from the tournament setting)' : ''}`,
      }, umpire.api.serverNow());
      // The warm-up countdown starts with the warm-up
      if (warmup) {
        const t = startTimer('warmup', prefs.breaks.warmup, umpire.api.serverNow());
        await umpire.store.setKv(timerKey(match.matchid), t);
        await umpire.store.addNote(match.matchid, 'timer_start', { label: t.label, text: mmss(t.totalMs), kind: 'warmup' }, umpire.api.serverNow());
      }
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

      <Text style={st.section}>Coin toss</Text>
      <Card>
        <Text style={st.label}>Won the toss</Text>
        <Segmented value={toss} onChange={v => pickToss(v, choice)} options={sides} />
        <Text style={st.label}>Chose</Text>
        <Segmented value={choice} onChange={c => pickToss(toss, c)}
          options={[{ value: 'serve', label: 'Serve' }, { value: 'receive', label: 'Receive' }, { value: 'end', label: 'End' }, { value: 'defer', label: 'Defer' }]} />
        <Text style={st.hint}>{tossHint}</Text>
        <Text style={st.label}>Serves first</Text>
        <Segmented value={server} onChange={setServer} options={sides} />
        <Text style={st.label}>Starts at your left (from the chair)</Text>
        <Segmented value={leftSide} onChange={setLeftSide} options={sides} />
      </Card>

      <Text style={st.section}>Ball changes</Text>
      <Card>
        <Segmented value={balls} onChange={setBallsPick} options={BALL_OPTIONS} />
        <Text style={[st.hint, balls !== (tournamentBalls ?? balls) && { color: C.amber, fontWeight: '700' }]}>{ballsHint}</Text>
        <Text style={st.hint}>First change after the first number of games (two fewer, for the warm-up), then every second number.</Text>
      </Card>

      {doubles ? (
        <>
          <Text style={st.section}>Serving order and receiving positions</Text>
          <Card>
            <DoublesOrder teams={[teams[0], teams[1]]} teamNames={[shortName(names[0]), shortName(names[1])]} servingSide={server}
              order={order} recv={recv} onChange={(o, r) => { setOrder(o); setRecv(r); }} />
          </Card>
          <Text style={st.hint}>Both teams can change these at the start of every set.</Text>
        </>
      ) : null}

      <View style={st.switchRow}>
        <View style={{ flex: 1 }}>
          <Text style={st.optionText}>Start with warm-up</Text>
          <Text style={st.hint}>A countdown runs; the match goes live when it ends, or with the first point.</Text>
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
  label: { fontSize: 13, fontWeight: '700', color: C.inkSoft, marginTop: 10, marginBottom: 6 },
});
