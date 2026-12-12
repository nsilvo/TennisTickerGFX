import * as Haptics from 'expo-haptics';
import { useKeepAwake } from 'expo-keep-awake';
import { Stack, useLocalSearchParams, useRouter } from 'expo-router';
import { useEffect, useState } from 'react';
import { Alert, Pressable, ScrollView, StyleSheet, Text, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';
import type { EventData, EventType } from '../../../engine/actions';
import * as S from '../../../engine/scoring';
import { Banner, Button, Sheet, SheetOption, SyncPill } from '../../../ui/components';
import { useAuth, useLocalMatch, useUmpire } from '../../../ui/context';
import { changeovers, setsLine, shortName } from '../../../ui/format';
import { C, R } from '../../../ui/theme';

type SheetKind = null | 'menu' | 'detail1' | 'detail2' | 'end' | 'correct';

export default function Scoring() {
  useKeepAwake();
  const { id } = useLocalSearchParams<{ id: string }>();
  const matchid = String(id);
  const umpire = useUmpire();
  const { account } = useAuth();
  const router = useRouter();
  const insets = useSafeAreaInsets();
  const { match, pending, setMatch } = useLocalMatch(matchid);
  const [sheet, setSheet] = useState<SheetKind>(null);
  const [endReason, setEndReason] = useState<'retired' | 'walkover' | 'default'>('retired');
  const [manualSwap, setManualSwap] = useState(false);
  const [detailed, setDetailed] = useState(false);

  useEffect(() => {
    umpire.sync.activeMatch = matchid;
    umpire.sync.kick();
    void umpire.store.getKv<boolean>('detailed_points').then(v => setDetailed(Boolean(v)));
  }, [umpire, matchid]);

  if (!match) return null;
  const state = match.state;
  if (!state) {
    return (
      <View style={st.center}>
        <Text style={st.muted}>This match has not been started on this phone.</Text>
        <Button title="Set up match" onPress={() => router.replace(`/match/${encodeURIComponent(matchid)}/setup`)} />
      </View>
    );
  }

  const names = [match.card.player1, match.card.player2];
  const short = names.map(shortName);
  const [g1, g2] = S.pointLabels(state);
  const flags = S.pointFlags(state);
  const deciding = S.decidingPoint(state);
  const tiebreak = S.inTiebreak(state);
  const swapped = (changeovers(state) % 2 === 1) !== manualSwap;
  const left = (swapped ? 2 : 1) as 1 | 2;
  const right = (3 - left) as 1 | 2;
  const finished = Boolean(state.winner);

  const act = async (type: EventType, data: EventData = {}, haptic: 'tap' | 'undo' | 'none' = 'tap') => {
    try {
      const m = await umpire.score(matchid, type, data);
      setMatch(m);
      if (haptic === 'tap') void Haptics.impactAsync(Haptics.ImpactFeedbackStyle.Medium);
      if (haptic === 'undo') void Haptics.notificationAsync(Haptics.NotificationFeedbackType.Warning);
    } catch (e) {
      Alert.alert('Not recorded', String((e as Error).message || e));
    }
  };
  const tapSide = (side: 1 | 2) => {
    if (finished) return;
    if (detailed) setSheet(side === 1 ? 'detail1' : 'detail2');
    else void act('point', { side });
  };

  const lease = match.serverSummary?.lease;
  const takeoverBy = lease?.mine && lease?.takeover_requested_by;
  const referee = ['referee', 'admin'].includes(account?.official.role || '');

  const menu: SheetOption[] = [
    ...(state.status === 'warmup' ? [{ label: 'Start match', detail: 'End the warm-up (the first point also does this)', onPress: () => act('status', { status: 'live' }) }] : []),
    ...(state.status === 'live' && !finished ? [{ label: 'Suspend play', detail: 'Rain, light or medical', onPress: () => act('status', { status: 'suspended' }) }] : []),
    ...(state.status === 'suspended' ? [{ label: 'Resume play', onPress: () => act('status', { status: 'live' }) }] : []),
    { label: `Change server to ${short[2 - state.server]}`, detail: 'If the wrong player was set to serve', disabled: finished, onPress: () => act('server', { side: 3 - state.server }) },
    { label: `Point penalty against ${short[1]}`, detail: `Point to ${short[0]}`, disabled: finished, onPress: () => confirm(`Point penalty against ${names[1]}?`, () => act('penalty', { side: 1 })) },
    { label: `Point penalty against ${short[0]}`, detail: `Point to ${short[1]}`, disabled: finished, onPress: () => confirm(`Point penalty against ${names[0]}?`, () => act('penalty', { side: 2 })) },
    { label: `Award game to ${short[0]}`, detail: 'Game penalty, or scoring game by game', disabled: finished, onPress: () => act('game', { side: 1 }) },
    { label: `Award game to ${short[1]}`, disabled: finished, onPress: () => act('game', { side: 2 }) },
    { label: 'Correct games in this set', disabled: finished, onPress: () => setTimeout(() => setSheet('correct'), 250) },
    { label: detailed ? 'Simple point entry' : 'Detailed point entry', detail: detailed ? 'One tap per point' : 'Record winners and errors for the statistics', onPress: () => { setDetailed(!detailed); void umpire.store.setKv('detailed_points', !detailed); } },
    { label: 'Swap ends on screen', detail: 'If the buttons are on the wrong sides', onPress: () => setManualSwap(v => !v) },
    { label: 'End match early', detail: 'Retirement, walkover or default', disabled: finished, danger: true, onPress: () => setTimeout(() => setSheet('end'), 250) },
    { label: 'Sync & audit', onPress: () => router.push('/sync') },
  ];
  const confirm = (msg: string, fn: () => void) => Alert.alert(msg, undefined, [{ text: 'Cancel', style: 'cancel' }, { text: 'Confirm', onPress: fn }]);

  const detailOptions = (side: 1 | 2): SheetOption[] => [
    { label: 'Winner', detail: `${short[side - 1]} hit a winner`, onPress: () => act('point', { side, kind: 'winner' }) },
    { label: 'Forced error', detail: `${short[2 - side]} was forced into an error`, onPress: () => act('point', { side, kind: 'forced_error' }) },
    { label: 'Unforced error', detail: `${short[2 - side]} made an unforced error`, onPress: () => act('point', { side, kind: 'unforced_error' }) },
    { label: 'Point (no detail)', onPress: () => act('point', { side }) },
  ];

  const flagText = (side: 1 | 2) => {
    if (deciding && !finished) return deciding === 'golden' ? 'GOLDEN POINT' : 'STAR POINT';
    return flags[side] ? flags[side].toUpperCase() : '';
  };

  return (
    <View style={{ flex: 1 }}>
      <Stack.Screen options={{
        title: match.card.court || 'Scoring',
        headerRight: () => <SyncPill pending={pending} onPress={() => router.push('/sync')} />,
      }} />
      <ScrollView contentContainerStyle={{ padding: 12, paddingBottom: 8 }} style={{ flexGrow: 0 }}>
        {match.blocked ? (
          <Banner tone="error" title={match.blocked.code === 'leased' ? 'Another device is scoring this match' : 'The server refused a point'}
            actions={<>
              {match.blocked.code === 'leased' ? <Button title="Request takeover" variant="secondary" onPress={async () => { await umpire.open(match.card, { takeover: true }).catch(() => null); void umpire.sync.retry(matchid); }} /> : null}
              {match.blocked.code === 'leased' && referee ? <Button title="Take over now" variant="danger" onPress={async () => { await umpire.open(match.card, { force: true }).catch(() => null); void umpire.sync.retry(matchid); }} /> : null}
              <Button title="Try again" variant="secondary" onPress={() => umpire.sync.retry(matchid)} />
              <Button title="Use server's score" variant="danger" onPress={() => confirm('Throw away the points this phone has not sent, and continue from the score on the server?', () => umpire.discardUnsent(matchid).catch(e => Alert.alert('Not possible now', String(e.message || e))))} />
            </>}>
            {match.blocked.error} {pending ? `${pending} point${pending === 1 ? ' is' : 's are'} waiting on this phone.` : ''}
          </Banner>
        ) : null}
        {!match.blocked && match.agree === false ? (
          <Banner tone="error" title="The server shows a different score"
            actions={<Button title="Use server's score" variant="danger" onPress={() => confirm("Replace this phone's score with the server's?", () => umpire.discardUnsent(matchid).catch(e => Alert.alert('Not possible now', String(e.message || e))))} />}>
            Server: {match.serverSummary?.sets?.map((x: number[]) => `${x[0]}-${x[1]}`).join(' ')} {match.serverSummary?.games?.join('-')} ({match.serverSummary?.points?.join('-')}). Check with the referee.
          </Banner>
        ) : null}
        {takeoverBy ? (
          <Banner tone="warn" title={`${takeoverBy} asked to take over`}
            actions={<Button title="Hand over" variant="secondary" onPress={async () => { await umpire.sync.release(matchid); router.back(); }} />}>
            Hand over only once every point here has been sent.
          </Banner>
        ) : null}

        {/* Scoreboard */}
        <View style={st.board}>
          {[1, 2].map(side => (
            <View key={side} style={[st.boardRow, side === 2 && st.boardRowLine, state.winner === side && { backgroundColor: C.greenSoft }]}>
              <View style={[st.serveDot, state.server === side && !finished && st.serveOn]} />
              <View style={{ flex: 1 }}>
                <Text style={st.name} numberOfLines={1}>{names[side - 1]}</Text>
                {flagText(side as 1 | 2) ? <Text style={st.flag}>{flagText(side as 1 | 2)}</Text> : null}
              </View>
              {state.sets.map(([a, b, tb], i) => {
                const own = side === 1 ? a : b, other = side === 1 ? b : a;
                return (
                  <Text key={i} style={[st.set, own > other && { color: C.ink }]}>
                    {own}{tb !== null && own < other ? <Text style={st.tb}>{tb}</Text> : null}
                  </Text>
                );
              })}
              {!finished ? <Text style={[st.set, { color: C.ink }]}>{state.games[side - 1]}</Text> : null}
              {!finished ? <Text style={st.points}>{side === 1 ? g1 : g2}</Text> : state.winner === side ? <Text style={st.won}>WON</Text> : null}
            </View>
          ))}
        </View>

        <View style={st.statusRow}>
          {state.status === 'warmup' ? <Text style={[st.chip, { backgroundColor: C.ballSoft }]}>WARM-UP</Text> : null}
          {state.status === 'suspended' ? <Text style={[st.chip, { backgroundColor: C.amberSoft, color: C.amber }]}>SUSPENDED</Text> : null}
          {tiebreak && !finished ? <Text style={st.chip}>{S.inMatchTiebreak(state) ? 'MATCH TIEBREAK' : 'TIEBREAK'}</Text> : null}
          {!finished ? <Text style={st.chip}>{state.serve === 2 ? '2ND SERVE' : '1ST SERVE'} · {short[state.server - 1]}</Text> : null}
          {S.changeOfEnds(state) ? <Text style={[st.chip, { backgroundColor: C.ball }]}>CHANGE ENDS</Text> : null}
        </View>
        {finished ? (
          <View style={st.resultCard}>
            <Text style={st.resultLabel}>{state.confirmed ? 'RESULT SIGNED OFF' : 'MATCH FINISHED'}</Text>
            <Text style={st.resultTitle}>{names[state.winner - 1]} won</Text>
            <Text style={st.resultScore}>{setsLine(state)}{state.end_reason ? `  ${{ retired: 'ret.', walkover: 'w/o', default: 'def.' }[state.end_reason]}` : ''}</Text>
            <Text style={st.muted}>{state.confirmed ? (pending ? 'Sending to the server…' : 'The referee has the result.')
              : 'Check the score with the players, then sign the result off.'}</Text>
          </View>
        ) : null}
      </ScrollView>

      {finished ? (
        <View style={[st.result, { paddingBottom: insets.bottom + 12 }]}>
          {state.confirmed ? null : (
            <Button title="Sign off result" big onPress={() => confirm('Sign off this result? After this only the referee can change it.', () => act('complete'))} />
          )}
          <View style={st.bottomRow}>
            <Button title="Undo" variant="secondary" style={{ flex: 1 }} disabled={!state.history.length || state.confirmed} onPress={() => act('undo', {}, 'undo')} />
            <Button title="Statistics" variant="secondary" style={{ flex: 1 }} onPress={() => router.push(`/match/${encodeURIComponent(matchid)}/stats`)} />
            <Button title="Matches" variant="secondary" style={{ flex: 1 }} onPress={() => router.back()} />
          </View>
        </View>
      ) : (
        <View style={[st.controls, { paddingBottom: insets.bottom + 8 }]}>
          <View style={st.serveRow}>
            <Button title={state.serve === 1 ? 'Fault' : 'Double fault'} variant={state.serve === 1 ? 'secondary' : 'danger'} style={{ flex: 1 }}
              onPress={() => act('fault')} />
            <Button title="Ace" variant="ball" style={{ flex: 1 }} onPress={() => act('ace')} />
          </View>
          <View style={st.pointRow}>
            {[left, right].map(side => (
              <Pressable key={side} onPress={() => tapSide(side)} accessibilityRole="button" accessibilityLabel={`Point to ${names[side - 1]}`}
                style={({ pressed }) => [st.pointBtn, pressed && { backgroundColor: C.greenDark }]}>
                <Text style={st.pointName} numberOfLines={2}>{short[side - 1]}</Text>
                <Text style={st.pointLabel}>{state.server === side ? '● SERVING' : 'POINT'}</Text>
              </Pressable>
            ))}
          </View>
          <View style={st.bottomRow}>
            <Button title="Undo" variant="secondary" style={{ flex: 1 }} disabled={!state.history.length} onPress={() => act('undo', {}, 'undo')} />
            <Button title="Stats" variant="secondary" style={{ flex: 1 }} onPress={() => router.push(`/match/${encodeURIComponent(matchid)}/stats`)} />
            <Button title="Menu" variant="secondary" style={{ flex: 1 }} onPress={() => setSheet('menu')} />
          </View>
        </View>
      )}

      <Sheet visible={sheet === 'menu'} title="Match" options={menu} onClose={() => setSheet(null)} />
      <Sheet visible={sheet === 'detail1'} title={`Point to ${short[0]}`} options={detailOptions(1)} onClose={() => setSheet(null)} />
      <Sheet visible={sheet === 'detail2'} title={`Point to ${short[1]}`} options={detailOptions(2)} onClose={() => setSheet(null)} />
      <Sheet visible={sheet === 'correct'} title="Correct games in this set" onClose={() => setSheet(null)} options={[
        { label: `${short[0]} +1 game`, onPress: () => act('games', { side: 1, delta: 1 }) },
        { label: `${short[0]} −1 game`, onPress: () => act('games', { side: 1, delta: -1 }) },
        { label: `${short[1]} +1 game`, onPress: () => act('games', { side: 2, delta: 1 }) },
        { label: `${short[1]} −1 game`, onPress: () => act('games', { side: 2, delta: -1 }) },
      ]} />
      <Sheet visible={sheet === 'end'} title="End match early" onClose={() => setSheet(null)}
        options={[1, 2].map(w => ({
          label: `${short[w - 1]} wins`, detail: `${{ retired: 'Retirement', walkover: 'Walkover', default: 'Default' }[endReason]} by ${short[2 - w]}`, danger: true,
          onPress: () => confirm(`${names[w - 1]} wins by ${endReason}?`, () => act('end', { side: w, reason: endReason })),
        }))}>
        <View style={{ marginBottom: 8 }}>
          {(['retired', 'walkover', 'default'] as const).map(r => (
            <Pressable key={r} onPress={() => setEndReason(r)} style={[st.reason, endReason === r && st.reasonOn]}>
              <Text style={[st.reasonText, endReason === r && { color: '#fff' }]}>{{ retired: 'Retirement', walkover: 'Walkover', default: 'Default' }[r]}</Text>
            </Pressable>
          ))}
        </View>
      </Sheet>
    </View>
  );
}

const st = StyleSheet.create({
  center: { flex: 1, alignItems: 'center', justifyContent: 'center', padding: 24, gap: 12 },
  muted: { color: C.inkSoft, fontSize: 15, textAlign: 'center', marginVertical: 8 },
  board: { backgroundColor: C.panel, borderRadius: R.card, borderWidth: 1, borderColor: C.line, overflow: 'hidden' },
  boardRow: { flexDirection: 'row', alignItems: 'center', paddingVertical: 12, paddingHorizontal: 12, gap: 8 },
  boardRowLine: { borderTopWidth: 1, borderTopColor: C.line },
  serveDot: { width: 12, height: 12, borderRadius: 6, backgroundColor: 'transparent' },
  serveOn: { backgroundColor: C.ball, borderWidth: 2, borderColor: '#9fb02a' },
  name: { fontSize: 18, fontWeight: '800', color: C.ink },
  flag: { fontSize: 11, fontWeight: '900', color: C.amber, letterSpacing: 0.6, marginTop: 2 },
  set: { fontSize: 22, fontWeight: '700', color: C.faint, minWidth: 22, textAlign: 'center', fontVariant: ['tabular-nums'] },
  tb: { fontSize: 12 },
  points: { fontSize: 26, fontWeight: '900', color: '#fff', backgroundColor: C.green, minWidth: 56, textAlign: 'center', paddingVertical: 6, borderRadius: 8, overflow: 'hidden', fontVariant: ['tabular-nums'] },
  won: { fontSize: 14, fontWeight: '900', color: C.green, marginLeft: 6 },
  statusRow: { flexDirection: 'row', flexWrap: 'wrap', gap: 6, marginTop: 10 },
  chip: { fontSize: 12, fontWeight: '800', color: C.ink, backgroundColor: C.panel, borderWidth: 1, borderColor: C.line, borderRadius: 999, paddingHorizontal: 10, paddingVertical: 4, overflow: 'hidden', letterSpacing: 0.4 },
  controls: { flex: 1, paddingHorizontal: 12, gap: 10 },
  serveRow: { flexDirection: 'row', gap: 10 },
  pointRow: { flex: 1, flexDirection: 'row', gap: 10, minHeight: 150 },
  pointBtn: { flex: 1, backgroundColor: C.green, borderRadius: 18, alignItems: 'center', justifyContent: 'center', padding: 12 },
  pointName: { color: '#fff', fontSize: 24, fontWeight: '900', textAlign: 'center' },
  pointLabel: { color: C.ball, fontSize: 13, fontWeight: '800', marginTop: 8, letterSpacing: 1 },
  bottomRow: { flexDirection: 'row', gap: 10 },
  result: { padding: 12, gap: 10, marginTop: 'auto' },
  resultCard: { backgroundColor: C.panel, borderRadius: R.card, borderWidth: 1, borderColor: C.line, borderTopWidth: 4, borderTopColor: C.green, padding: 18, marginTop: 14, alignItems: 'center' },
  resultLabel: { fontSize: 12, fontWeight: '900', color: C.green, letterSpacing: 1, marginBottom: 6 },
  resultTitle: { fontSize: 24, fontWeight: '900', color: C.ink, textAlign: 'center' },
  resultScore: { fontSize: 20, fontWeight: '700', color: C.inkSoft, textAlign: 'center', fontVariant: ['tabular-nums'] },
  reason: { padding: 12, borderRadius: 10, borderWidth: 1, borderColor: C.line, marginBottom: 6 },
  reasonOn: { backgroundColor: C.red, borderColor: C.red },
  reasonText: { fontWeight: '700', color: C.ink, fontSize: 16 },
});
