import * as Haptics from 'expo-haptics';
import { useKeepAwake } from 'expo-keep-awake';
import { Stack, useLocalSearchParams, useRouter } from 'expo-router';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Alert, LayoutAnimation, Pressable, ScrollView, StyleSheet, Switch, Text, TextInput, useWindowDimensions, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';
import type { LocalEvent, LocalNote } from '../../../core/store';
import type { EventData, EventType } from '../../../engine/actions';
import * as S from '../../../engine/scoring';
import { Banner, Button, Segmented, Sheet, SheetOption, SyncPill } from '../../../ui/components';
import { useAuth, useLocalMatch, useTick, useUmpire } from '../../../ui/context';
import { Court } from '../../../ui/Court';
import { DoublesOrder, Pair } from '../../../ui/DoublesOrder';
import { setsLine, shortName } from '../../../ui/format';
import { LogPanel } from '../../../ui/LogPanel';
import * as V from '../../../ui/matchview';
import { ScoreHeader } from '../../../ui/ScoreHeader';
import { StatsPanel } from '../../../ui/StatsPanel';
import { C, R } from '../../../ui/theme';
import { TimerPanel } from '../../../ui/TimerPanel';

type Tab = 'score' | 'officiating' | 'timers' | 'stats' | 'log' | 'match';
const TABS: { key: Tab; label: string }[] = [
  { key: 'score', label: 'Score' }, { key: 'officiating', label: 'Officiating' }, { key: 'timers', label: 'Timers' },
  { key: 'stats', label: 'Stats' }, { key: 'log', label: 'Log' }, { key: 'match', label: 'Match' },
];
type SheetKind = null | 'detail1' | 'detail2' | 'end' | 'correct' | 'timer_set' | 'clock_start' | 'order';
const SCORING: EventType[] = ['point', 'ace', 'fault', 'game', 'penalty'];

export default function Scoring() {
  useKeepAwake();
  const { id } = useLocalSearchParams<{ id: string }>();
  const matchid = String(id);
  const umpire = useUmpire();
  const { account } = useAuth();
  const router = useRouter();
  const insets = useSafeAreaInsets();
  const { width, height } = useWindowDimensions();
  const wide = width >= 900 && width > height;
  const { match, pending, setMatch } = useLocalMatch(matchid);

  const [tab, setTab] = useState<Tab>('score');
  const [sheet, setSheet] = useState<SheetKind>(null);
  const [endReason, setEndReason] = useState<'retired' | 'walkover' | 'default'>('retired');
  const [detailed, setDetailed] = useState(false);
  const [prefs, setPrefsState] = useState<V.MatchPrefs | null>(null);
  const [timer, setTimerState] = useState<V.TimerState | null>(null);
  const [events, setEvents] = useState<LocalEvent[]>([]);
  const [notes, setNotes] = useState<LocalNote[]>([]);
  const [endsBanner, setEndsBanner] = useState('');
  const [entry, setEntry] = useState('');
  const [orderDraft, setOrderDraft] = useState<{ order: Pair; recv: Pair; midSet: boolean }>({ order: [0, 0], recv: [0, 0], midSet: false });
  const fired = useRef<Record<string, boolean>>({});
  useTick(timer ? 250 : 1000);

  const now = useCallback(() => umpire.api.serverNow(), [umpire]);

  // ---- load and keep in step ---------------------------------------------------------
  useEffect(() => {
    umpire.sync.activeMatch = matchid;
    umpire.sync.kick();
    void umpire.store.getKv<boolean>('detailed_points').then(v => setDetailed(Boolean(v)));
    void umpire.store.getKv<V.TimerState>(V.timerKey(matchid)).then(t => setTimerState(t));
    const loadLog = async () => {
      const [e, n] = await Promise.all([umpire.store.events(matchid), umpire.store.notes(matchid)]);
      setEvents(e); setNotes(n);
    };
    void loadLog();
    return umpire.store.subscribe(m => { if (m === matchid) void loadLog(); });
  }, [umpire, matchid]);
  useEffect(() => {
    if (!match || prefs) return;
    void umpire.store.getKv<V.MatchPrefs>(V.prefsKey(matchid)).then(p => setPrefsState({ ...V.defaultPrefs(match.padel), ...(p || {}) }));
  }, [umpire, matchid, match, prefs]);

  const setPrefs = useCallback((p: V.MatchPrefs) => { setPrefsState(p); void umpire.store.setKv(V.prefsKey(matchid), p); }, [umpire, matchid]);
  const setTimer = useCallback((t: V.TimerState | null) => { setTimerState(t); void umpire.store.setKv(V.timerKey(matchid), t); }, [umpire, matchid]);
  const note = useCallback((kind: string, data: Record<string, unknown> = {}) => umpire.store.addNote(matchid, kind, data, now()), [umpire, matchid, now]);

  // Timer warnings: haptic at 30 s and 15 s, then at 0 ("Time")
  const nowMs = now();
  useEffect(() => {
    if (!timer) return;
    const left = V.remaining(timer, nowMs);
    const key = String(timer.startedAtMs);
    for (const [mark, kind] of [[30000, 'w30'], [15000, 'w15'], [0, 'time']] as const) {
      const id = `${key}:${kind}`;
      if (left <= mark && !fired.current[id] && timer.totalMs > mark) {
        fired.current[id] = true;
        void Haptics.notificationAsync(mark === 0 ? Haptics.NotificationFeedbackType.Error : Haptics.NotificationFeedbackType.Warning);
      }
    }
  });

  const state = match?.state || null;
  const left = state && prefs ? V.leftSide(state, prefs.swapEnds) : 1;
  const prevLeft = useRef(left);
  useEffect(() => {
    if (prevLeft.current !== left) LayoutAnimation.configureNext(LayoutAnimation.Presets.easeInEaseOut);
    prevLeft.current = left;
  }, [left]);

  const second = Math.floor(nowMs / 1000);
  const clock = useMemo(() => (state && prefs ? V.matchClock(events, notes, state, prefs, second * 1000) : null),
    [events, notes, state, prefs, second]);

  // Graphics show the same match time: report it with each sync, and at once when it stops,
  // restarts or the start time is corrected
  useEffect(() => {
    if (!clock?.started || !state) return;
    const done = state.winner ? state.sets.length : Math.max(0, clock.setMs.length - 1);
    umpire.sync.reportClock(matchid, { match_ms: clock.matchMs, set_ms: clock.setMs.slice(0, done),
                                       paused: clock.pausedNow, ended: clock.endMs != null });
  }, [clock, state, matchid, umpire.sync]);
  const clockShape = clock?.started ? `${clock.startMs}:${clock.pausedNow}:${clock.endMs}:${prefs?.countSuspensions}` : '';
  useEffect(() => {
    if (clockShape) umpire.sync.pushClock(matchid);
  }, [clockShape, matchid, umpire.sync]);

  if (!match || !prefs) return null;
  if (!state) {
    return (
      <View style={st.center}>
        {match.lastError ? <Text style={[st.muted, { fontWeight: '700', color: C.ink }]}>{match.lastError}</Text> : null}
        <Text style={st.muted}>This match has not been started on this phone.</Text>
        <Button title="Set up match" onPress={() => router.replace(`/match/${encodeURIComponent(matchid)}/setup`)} />
      </View>
    );
  }

  const names: [string, string] = [match.card.player1, match.card.player2];
  const short: [string, string] = [shortName(names[0]), shortName(names[1])];
  const cols: [V.PlayerColour, V.PlayerColour] = [V.colourOf(prefs.colours[0]), V.colourOf(prefs.colours[1])];
  const ini: [string, string] = [V.initials(names[0]), V.initials(names[1])];
  const right = (3 - left) as 1 | 2;
  const finished = Boolean(state.winner);
  const referee = ['referee', 'admin'].includes(account?.official.role || '');
  const lease = match.serverSummary?.lease;
  const takeoverBy = lease?.mine && lease?.takeover_requested_by;
  const sideInfo = (side: 1 | 2) => ({ side, name: short[side - 1], initials: ini[side - 1], colour: cols[side - 1] });
  // Doubles: who serves and receives, by player
  const teams: [V.Person[], V.Person[]] = [V.sidePlayers(names[0]), V.sidePlayers(names[1])];
  const dv = S.doublesView(state);
  const pname = (side: number, idx: number) => teams[side - 1][idx]?.surname || short[side - 1];
  const pini = (side: number, idx: number) => teams[side - 1][idx]?.initials || ini[side - 1];
  const teamList = (side: 1 | 2) => (teams[side - 1].length > 1 ? teams[side - 1].map(p => p.surname) : undefined);
  const openOrder = (st: S.State, midSet: boolean) => {
    const v = S.doublesView(st);
    if (!v) return;
    setOrderDraft({ order: v.order, recv: v.recv, midSet });
    setSheet('order');
  };

  const confirm = (msg: string, fn: () => void) => Alert.alert(msg, undefined, [{ text: 'Cancel', style: 'cancel' }, { text: 'Confirm', onPress: fn }]);

  // ---- timers ----------------------------------------------------------------------------
  const endTimer = (early: boolean) => {
    if (!timer) return;
    void note('timer_end', { label: timer.label, early, text: V.mmss(V.remaining(timer, now())) });
    setTimer(null);
  };
  const begin = (kind: V.BreakKind) => {
    const secs = kind === 'set_break' ? prefs.breaks.set_break : prefs.breaks.changeover;
    const t = V.startTimer(kind, secs, now());
    setTimer(t);
    void note('timer_start', { label: t.label, text: V.mmss(t.totalMs) });
  };
  const timerControls = timer ? {
    onAdjust: (d: number) => { setTimer(V.adjust(timer, d, now())); void note('timer_adjust', { label: timer.label, text: `${d > 0 ? '+' : '−'}${Math.abs(d) / 1000} s` }); },
    onPause: () => { setTimer(V.pause(timer, now())); void note('timer_adjust', { label: timer.label, text: 'paused' }); },
    onResume: () => { setTimer(V.resume(timer, now())); void note('timer_adjust', { label: timer.label, text: 'resumed' }); },
    onRestart: () => { setTimer({ ...V.startTimer(timer.kind, timer.totalMs / 1000, now()), label: timer.label }); void note('timer_adjust', { label: timer.label, text: 'restarted' }); },
    onSetTime: () => { setEntry(V.mmss(Math.max(0, V.remaining(timer, now())))); setSheet('timer_set'); },
    onEnd: () => endTimer(true),
  } : null;

  // ---- scoring -----------------------------------------------------------------------------
  const act = async (type: EventType, data: EventData = {}, haptic: 'tap' | 'undo' | 'none' = 'tap') => {
    const prev = state;
    try {
      const m = await umpire.score(matchid, type, data);
      setMatch(m);
      if (haptic === 'tap') void Haptics.impactAsync(Haptics.ImpactFeedbackStyle.Medium);
      if (haptic === 'undo') void Haptics.notificationAsync(Haptics.NotificationFeedbackType.Warning);
      if (SCORING.includes(type) && timer) endTimer(true);         // scoring is never blocked by a timer
      if (type === 'undo' && timer) endTimer(true);
      const next = m.state;
      if (next && SCORING.includes(type)) {
        const b = V.breakAfter(prev, next);
        if (b === 'changeover' || b === 'set_break') begin(b);
        if (b && S.changeOfEnds(next)) { setEndsBanner('CHANGE ENDS'); setTimeout(() => setEndsBanner(''), 2500); }
        // Doubles: a new set has started, so both teams may choose their order again
        if (next.dbl && !next.winner && next.sets.length > (prev?.sets.length ?? 0)) openOrder(next, false);
      }
    } catch (e) {
      Alert.alert('Not recorded', String((e as Error).message || e));
    }
  };
  const tapSide = (side: 1 | 2) => {
    if (finished) return;
    if (detailed) setSheet(side === 1 ? 'detail1' : 'detail2');
    else void act('point', { side });
  };
  const recordLet = () => {
    void note('let', { serve: state.serve });
    void Haptics.selectionAsync();
    setEndsBanner(state.serve === 2 ? 'LET · 2ND SERVE' : 'LET · 1ST SERVE');
    setTimeout(() => setEndsBanner(''), 1500);
  };
  const detailOptions = (side: 1 | 2): SheetOption[] => [
    { label: 'Winner', detail: `${short[side - 1]} hit a winner`, onPress: () => act('point', { side, kind: 'winner' }) },
    { label: 'Forced error', detail: `${short[2 - side]} was forced into an error`, onPress: () => act('point', { side, kind: 'forced_error' }) },
    { label: 'Unforced error', detail: `${short[2 - side]} made an unforced error`, onPress: () => act('point', { side, kind: 'unforced_error' }) },
    { label: 'Point (no detail)', onPress: () => act('point', { side }) },
  ];

  // ---- banners ---------------------------------------------------------------------------
  const banners = (
    <>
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
    </>
  );

  // ---- tabs ------------------------------------------------------------------------------
  const scoreTab = (
    <View style={{ flex: 1, padding: 10, gap: 8 }}>
      {finished ? (
        <ScrollView contentContainerStyle={{ gap: 10 }}>
          <View style={st.resultCard}>
            <Text style={st.resultLabel}>{state.confirmed ? 'RESULT SIGNED OFF' : 'MATCH FINISHED'}</Text>
            <Text style={st.resultTitle}>{names[state.winner - 1]} won</Text>
            <Text style={st.resultScore}>{setsLine(state)}{state.end_reason ? `  ${{ retired: 'ret.', walkover: 'w/o', default: 'def.' }[state.end_reason]}` : ''}</Text>
            {clock?.started ? <Text style={st.muted}>Duration {V.clockText(clock.matchMs)}</Text> : null}
            <Text style={st.muted}>{state.confirmed ? (pending ? 'Sending to the server…' : 'The referee has the result.')
              : 'Check the score with the players, then sign the result off.'}</Text>
          </View>
          {state.confirmed ? null : (
            <Button title="Sign off result" big onPress={() => confirm('Sign off this result? After this only the referee can change it.', () => act('complete'))} />
          )}
          <View style={st.row}>
            <Button title="Undo" variant="secondary" style={{ flex: 1 }} disabled={!state.history.length || state.confirmed} onPress={() => act('undo', {}, 'undo')} />
            <Button title="Matches" variant="secondary" style={{ flex: 1 }} onPress={() => router.back()} />
          </View>
        </ScrollView>
      ) : (
        <>
          <View style={{ flex: 1 }}>
            {prefs.input === 'court' ? (
              <Court sport={match.padel ? 'padel' : 'tennis'} surface={prefs.surface}
                left={sideInfo(left)} right={sideInfo(right)} server={state.server as 1 | 2}
                serveCourt={V.serveCourt(state)} secondServe={state.serve === 2} onPoint={tapSide}
                doubles={dv ? { server: pini(dv.server[0], dv.server[1]), receiver: pini(dv.receiver[0], dv.receiver[1]),
                  serverPartner: pini(dv.server[0], 1 - dv.server[1]), receiverPartner: pini(dv.receiver[0], 1 - dv.receiver[1]) } : undefined} />
            ) : (
              <View style={st.pointRow}>
                {[left, right].map(side => (
                  <Pressable key={side} onPress={() => tapSide(side)} accessibilityRole="button" accessibilityLabel={`Point to ${names[side - 1]}`}
                    style={({ pressed }) => [st.pointBtn, { backgroundColor: cols[side - 1].hex }, pressed && { opacity: 0.8 }]}>
                    <Text style={[st.pointIni, { color: cols[side - 1].ink }]}>{ini[side - 1]}</Text>
                    <Text style={[st.pointName, { color: cols[side - 1].ink }]} numberOfLines={2}>{short[side - 1]}</Text>
                    <Text style={[st.pointLabel, { color: cols[side - 1].ink }]}>
                      {state.server === side ? (dv ? `● ${pname(dv.server[0], dv.server[1]).toUpperCase()} SERVING` : '● SERVING')
                        : dv ? `${pname(dv.receiver[0], dv.receiver[1]).toUpperCase()} RECEIVING` : 'POINT'}
                    </Text>
                  </Pressable>
                ))}
              </View>
            )}
            {endsBanner ? (
              <View pointerEvents="none" style={st.endsBanner}><Text style={st.endsText}>{endsBanner}</Text></View>
            ) : null}
            {timer && timerControls ? (
              <View pointerEvents="box-none" style={st.timerOverlay}>
                <View style={{ width: Math.min(560, width - 40) }}>
                  <TimerPanel overlay timer={timer} nowMs={nowMs} left={sideInfo(left)} right={sideInfo(right)} {...timerControls} />
                </View>
              </View>
            ) : null}
          </View>
          <View style={st.row}>
            <Button title={state.serve === 1 ? 'Fault' : 'Double fault'} variant={state.serve === 1 ? 'secondary' : 'danger'} style={{ flex: 1.3 }}
              onPress={() => act('fault')} />
            <Button title="Let" variant="secondary" style={{ flex: 0.8 }} onPress={recordLet} />
            <Button title="Ace" variant="ball" style={{ flex: 1.3 }} onPress={() => act('ace')} />
            <Button title="Undo" variant="secondary" style={{ flex: 1 }} disabled={!state.history.length} onPress={() => act('undo', {}, 'undo')} />
          </View>
        </>
      )}
    </View>
  );

  const off = (label: string, detail: string, onPress: () => void, o: { danger?: boolean; disabled?: boolean } = {}) => (
    <Pressable key={label} onPress={onPress} disabled={o.disabled}
      style={({ pressed }) => [st.offBtn, pressed && { backgroundColor: C.page }, o.disabled && { opacity: 0.4 }]}>
      <Text style={[st.offLabel, o.danger && { color: C.red }]}>{label}</Text>
      {detail ? <Text style={st.offDetail}>{detail}</Text> : null}
    </Pressable>
  );
  const officiatingTab = (
    <ScrollView contentContainerStyle={st.pad}>
      <Text style={st.section}>Play</Text>
      <View style={st.grid}>
        {state.status === 'warmup' ? off('Start match', 'End the warm-up (the first point also does this)', () => act('status', { status: 'live' })) : null}
        {state.status === 'live' && !finished ? off('Suspend play', 'Rain, light or medical. The match clock stops.', () => act('status', { status: 'suspended' })) : null}
        {state.status === 'suspended' ? off('Resume play', 'The match clock starts again', () => act('status', { status: 'live' })) : null}
        {dv ? (
          <>
            {off(`Wrong server: ${pname(dv.server[0], 1 - dv.server[1])} should serve`, `Points already played stand; ${pname(dv.server[0], 1 - dv.server[1])} serves from the next point`,
              () => confirm(`${pname(dv.server[0], 1 - dv.server[1])} serves instead of ${pname(dv.server[0], dv.server[1])}?`,
                () => act('server', { side: dv.server[0], player: 1 - dv.server[1] })), { disabled: finished })}
            {off(`Change serving team to ${short[2 - state.server]}`, 'If the wrong team was set to serve',
              () => act('server', { side: 3 - state.server, player: dv.order[2 - state.server] }), { disabled: finished })}
            {off('Serving order and receiving positions', 'Set at the start of each set, or correct a wrong receiving order',
              () => openOrder(state, Boolean(state.games[0] + state.games[1] + state.points[0] + state.points[1])), { disabled: finished })}
          </>
        ) : off(`Change server to ${short[2 - state.server]}`, 'If the wrong player was set to serve', () => act('server', { side: 3 - state.server }), { disabled: finished })}
      </View>
      <Text style={st.section}>Penalties</Text>
      <View style={st.grid}>
        {([1, 2] as const).map(side => off(`Point penalty against ${short[side - 1]}`, `Point to ${short[2 - side]}`,
          () => confirm(`Point penalty against ${names[side - 1]}?`, () => act('penalty', { side: 3 - side })), { disabled: finished }))}
        {([1, 2] as const).map(side => off(`Game penalty against ${short[side - 1]}`, `Game to ${short[2 - side]}`,
          () => confirm(`Game penalty against ${names[side - 1]}?`, () => act('game', { side: 3 - side })), { disabled: finished }))}
      </View>
      <Text style={st.section}>Corrections</Text>
      <View style={st.grid}>
        {off('Correct games in this set', 'Add or remove a game for either player', () => setSheet('correct'), { disabled: finished })}
        {([1, 2] as const).map(side => off(`Award game to ${short[side - 1]}`, 'Scoring game by game', () => act('game', { side }), { disabled: finished }))}
      </View>
      <Text style={st.section}>Finish</Text>
      <View style={st.grid}>
        {off('End match early', 'Retirement, walkover or default', () => setSheet('end'), { danger: true, disabled: finished })}
      </View>
    </ScrollView>
  );

  const stepper = (label: string, value: number, onChange: (v: number) => void) => (
    <View style={st.stepRow}>
      <Text style={st.stepLabel}>{label}</Text>
      <Button title="−15s" variant="secondary" onPress={() => onChange(Math.max(15, value - 15))} />
      <Text style={st.stepValue}>{V.mmss(value * 1000)}</Text>
      <Button title="+15s" variant="secondary" onPress={() => onChange(value + 15)} />
    </View>
  );
  const setBreak = (kind: 'changeover' | 'set_break', v: number) => {
    setPrefs({ ...prefs, breaks: { ...prefs.breaks, [kind]: v } });
    void note('timer_default', { label: V.BREAK_LABEL[kind], text: V.mmss(v * 1000) });
  };
  const timersTab = (
    <ScrollView contentContainerStyle={st.pad}>
      <Text style={st.section}>Break timer</Text>
      {timer && timerControls ? (
        <TimerPanel timer={timer} nowMs={nowMs} left={sideInfo(left)} right={sideInfo(right)} {...timerControls} />
      ) : (
        <View style={st.row}>
          <Button title={`Changeover ${V.mmss(prefs.breaks.changeover * 1000)}`} variant="secondary" style={{ flex: 1 }} onPress={() => begin('changeover')} />
          <Button title={`Set break ${V.mmss(prefs.breaks.set_break * 1000)}`} variant="secondary" style={{ flex: 1 }} onPress={() => begin('set_break')} />
        </View>
      )}
      <Text style={st.hint}>Break timers start by themselves at each change of ends and set break. Scoring the next point ends them.</Text>
      <Text style={st.section}>Break times for this match</Text>
      <View style={st.card}>
        {stepper('Changeover', prefs.breaks.changeover, v => setBreak('changeover', v))}
        {stepper('Set break', prefs.breaks.set_break, v => setBreak('set_break', v))}
      </View>
      <Text style={st.section}>Match time</Text>
      <View style={st.card}>
        <View style={st.clockRow}>
          <Text style={st.clockBig}>{clock?.started ? V.clockText(clock.matchMs) : '–'}</Text>
          <Text style={st.hint}>{clock?.started ? `Started ${new Date(clock.startMs).toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' })}${clock.pausedNow ? ' · stopped now' : ''}` : 'Starts with the first serve'}</Text>
        </View>
        {clock?.setMs.map((ms, i) => (
          <View key={i} style={st.kv}><Text style={st.kvKey}>Set {i + 1}</Text><Text style={st.kvVal}>{V.clockText(ms)}</Text></View>
        ))}
        {clock?.suspendedMs ? <View style={st.kv}><Text style={st.kvKey}>Suspended</Text><Text style={st.kvVal}>{V.clockText(clock.suspendedMs)}</Text></View> : null}
        <View style={[st.row, { marginTop: 10 }]}>
          <Button title={clock?.pausedNow && !state.status.startsWith('susp') ? 'Resume clock' : 'Pause clock'} variant="secondary" style={{ flex: 1 }}
            disabled={!clock?.started || finished || state.status === 'suspended'}
            onPress={() => void note(clock?.pausedNow ? 'clock_resume' : 'clock_pause')} />
          <Button title="Set start time" variant="secondary" style={{ flex: 1 }}
            onPress={() => { setEntry(clock?.started ? new Date(clock.startMs).toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' }) : ''); setSheet('clock_start'); }} />
        </View>
        <View style={st.switchRow}>
          <Text style={[st.offDetail, { flex: 1 }]}>Count suspensions (rain, light) in the match time</Text>
          <Switch value={prefs.countSuspensions} onValueChange={v => setPrefs({ ...prefs, countSuspensions: v })}
            trackColor={{ true: C.green, false: C.line }} thumbColor={C.panel} ios_backgroundColor={C.line} {...({ activeThumbColor: C.panel } as object)} />
        </View>
      </View>
    </ScrollView>
  );

  const matchTab = (
    <ScrollView contentContainerStyle={st.pad}>
      <Text style={st.section}>Players</Text>
      {([1, 2] as const).map(side => (
        <View key={side} style={[st.card, { marginBottom: 8 }]}>
          <View style={{ flexDirection: 'row', alignItems: 'center', gap: 10, marginBottom: 10 }}>
            <View style={[st.chip, { backgroundColor: cols[side - 1].hex }]}><Text style={{ color: cols[side - 1].ink, fontWeight: '900' }}>{ini[side - 1]}</Text></View>
            <Text style={st.playerName} numberOfLines={1}>{names[side - 1]}</Text>
          </View>
          <View style={st.swatches}>
            {V.PALETTE.map(c => {
              const taken = prefs.colours[2 - side] === c.key;
              const on = prefs.colours[side - 1] === c.key;
              return (
                <Pressable key={c.key} disabled={taken} accessibilityLabel={`${c.label}${taken ? ' (other player)' : ''}`}
                  onPress={() => {
                    const colours: [string, string] = [...prefs.colours] as [string, string];
                    colours[side - 1] = c.key;
                    setPrefs({ ...prefs, colours });
                    void note('colour', { name: short[side - 1], colour: c.label });
                  }}
                  style={[st.swatch, { backgroundColor: c.hex }, on && st.swatchOn, taken && { opacity: 0.2 }]} />
              );
            })}
          </View>
        </View>
      ))}
      <Text style={st.section}>Scoring</Text>
      <View style={st.card}>
        <Text style={st.offDetail}>Point entry</Text>
        <Segmented value={prefs.input} onChange={v => setPrefs({ ...prefs, input: v })}
          options={[{ value: 'court', label: 'Court picture' }, { value: 'buttons', label: 'Two buttons' }]} />
        {!match.padel ? (
          <>
            <Text style={[st.offDetail, { marginTop: 12 }]}>Court surface</Text>
            <Segmented value={prefs.surface} onChange={v => setPrefs({ ...prefs, surface: v })}
              options={(['hard', 'grass', 'clay'] as const).map(s => ({ value: s, label: V.SURFACES[s].label }))} />
          </>
        ) : null}
        <View style={st.switchRow}>
          <Text style={[st.offDetail, { flex: 1 }]}>Detailed point entry (winners and errors)</Text>
          <Switch value={detailed} onValueChange={v => { setDetailed(v); void umpire.store.setKv('detailed_points', v); }}
            trackColor={{ true: C.green, false: C.line }} thumbColor={C.panel} ios_backgroundColor={C.line} {...({ activeThumbColor: C.panel } as object)} />
        </View>
        <Button title="Swap ends on screen" variant="secondary" style={{ marginTop: 8 }}
          onPress={() => { setPrefs({ ...prefs, swapEnds: !prefs.swapEnds }); void note('swap_ends'); }} />
      </View>
      <Text style={st.section}>Match</Text>
      <View style={st.card}>
        <View style={st.kv}><Text style={st.kvKey}>Court</Text><Text style={st.kvVal}>{match.card.court}</Text></View>
        <View style={st.kv}><Text style={st.kvKey}>Event</Text><Text style={st.kvVal} numberOfLines={1}>{match.card.matchname}</Text></View>
        <View style={st.kv}><Text style={st.kvKey}>Format</Text><Text style={st.kvVal} numberOfLines={1}>{S.PRESETS[state.preset || '']?.label || 'Custom'}</Text></View>
        <View style={st.row}>
          <Button title="Sync & audit" variant="secondary" style={{ flex: 1, marginTop: 10 }} onPress={() => router.push('/sync')} />
          <Button title="Matches" variant="secondary" style={{ flex: 1, marginTop: 10 }} onPress={() => router.back()} />
        </View>
      </View>
      {['referee', 'admin'].includes(umpire.account?.official.role || '') ? (
        <>
          <Text style={st.section}>Referee</Text>
          {off('Reset match on the server', 'Throws away all scoring for this match, on the server and on every phone, and starts again from 0-0',
            () => confirm('Reset this match? All scoring for it is thrown away, on the server and on every phone.',
              () => umpire.resetOnServer(matchid).catch(e => Alert.alert('Not possible now', String(e.message || e)))),
            { danger: true })}
        </>
      ) : null}
    </ScrollView>
  );

  const body = {
    score: scoreTab, officiating: officiatingTab, timers: timersTab,
    stats: <StatsPanel state={state} names={short} colours={[cols[0].hex, cols[1].hex]} />,
    log: <LogPanel events={events} notes={notes} padel={match.padel} names={short} colours={[cols[0].hex, cols[1].hex]}
      players={dv ? [teams[0].map(p => p.surname), teams[1].map(p => p.surname)] : undefined} />,
    match: matchTab,
  }[tab];

  const tabBar = (
    <View style={wide ? [st.rail, { paddingBottom: insets.bottom + 8 }] : [st.tabBar, { paddingBottom: Math.max(insets.bottom, 6) }]}>
      {TABS.map(t => {
        const badge = t.key === 'timers' && timer && tab !== 'score' && tab !== 'timers';
        return (
          <Pressable key={t.key} onPress={() => setTab(t.key)} accessibilityRole="tab" accessibilityState={{ selected: tab === t.key }}
            style={[wide ? st.railItem : st.tabItem, tab === t.key && st.tabOn]}>
            <Text style={[st.tabText, tab === t.key && st.tabTextOn]} numberOfLines={1}>{t.label}</Text>
            {badge ? <View style={st.badge} /> : null}
          </Pressable>
        );
      })}
    </View>
  );

  return (
    <View style={{ flex: 1, flexDirection: wide ? 'row' : 'column' }}>
      <Stack.Screen options={{
        title: match.card.court || 'Scoring',
        headerRight: () => <SyncPill pending={pending} onPress={() => router.push('/sync')} />,
      }} />
      {wide ? tabBar : null}
      <View style={{ flex: 1 }}>
        <View style={{ paddingHorizontal: 10, paddingTop: 8 }}>
          {banners}
          {clock ? <ScoreHeader state={state} clock={clock} compact={!wide && height < 760}
            players={[{ name: short[0], initials: ini[0], colour: cols[0], players: teamList(1) }, { name: short[1], initials: ini[1], colour: cols[1], players: teamList(2) }]}
            onClockPress={() => setTab('timers')} /> : null}
        </View>
        <View style={{ flex: 1 }}>{body}</View>
        {!wide ? tabBar : null}
      </View>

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
      <Sheet visible={sheet === 'order'} title={orderDraft.midSet ? 'Serving order and receiving positions' : `Set ${state.sets.length + 1}: serving order`}
        onClose={() => setSheet(null)}>
        <Text style={st.hint}>{orderDraft.midSet
          ? 'A wrong receiving order stands for the rest of this game; the correct order applies from the next game that team receives.'
          : 'Both teams may change their serving order and receiving positions for the new set. Leave as it is to keep the current order.'}</Text>
        <View style={{ marginVertical: 10 }}>
          <DoublesOrder teams={teams} teamNames={short} servingSide={state.server as 1 | 2} midSet={orderDraft.midSet}
            order={orderDraft.order} recv={orderDraft.recv} onChange={(o, r) => setOrderDraft({ ...orderDraft, order: o, recv: r })} />
        </View>
        <Button title="Confirm" onPress={() => {
          setSheet(null);
          const changed = dv && (dv.order.join() !== orderDraft.order.join() || dv.recv.join() !== orderDraft.recv.join());
          if (changed) void act('doubles', { order: orderDraft.order, recv: orderDraft.recv }, 'none');
        }} />
      </Sheet>
      <Sheet visible={sheet === 'timer_set'} title="Set time remaining" onClose={() => setSheet(null)}>
        <TextInput value={entry} onChangeText={setEntry} style={st.input} keyboardType="numbers-and-punctuation" autoFocus placeholder="1:30" />
        <Button title="Set" onPress={() => {
          const ms = V.parseMmss(entry);
          if (ms === null || !timer) { Alert.alert('Use minutes:seconds, e.g. 1:30'); return; }
          setTimer(V.setRemaining(timer, ms, now()));
          void note('timer_adjust', { label: timer.label, text: `set to ${V.mmss(ms)}` });
          setSheet(null);
        }} />
      </Sheet>
      <Sheet visible={sheet === 'clock_start'} title="Match start time" onClose={() => setSheet(null)}>
        <Text style={st.hint}>The time of the first serve, as hours:minutes (24-hour), today.</Text>
        <TextInput value={entry} onChangeText={setEntry} style={st.input} keyboardType="numbers-and-punctuation" autoFocus placeholder="14:32" />
        <View style={st.row}>
          <Button title="Use first serve" variant="secondary" style={{ flex: 1 }} onPress={() => {
            setPrefs({ ...prefs, clockStartMs: null }); void note('clock_start', { text: 'first serve' }); setSheet(null);
          }} />
          <Button title="Set" style={{ flex: 1 }} onPress={() => {
            const m = /^(\d{1,2}):(\d{2})$/.exec(entry.trim());
            if (!m || Number(m[1]) > 23 || Number(m[2]) > 59) { Alert.alert('Use hours:minutes, e.g. 14:32'); return; }
            const d = new Date(now()); d.setHours(Number(m[1]), Number(m[2]), 0, 0);
            setPrefs({ ...prefs, clockStartMs: d.getTime() });
            void note('clock_start', { text: entry.trim() });
            setSheet(null);
          }} />
        </View>
      </Sheet>
    </View>
  );
}

const st = StyleSheet.create({
  center: { flex: 1, alignItems: 'center', justifyContent: 'center', padding: 24, gap: 12 },
  muted: { color: C.inkSoft, fontSize: 15, textAlign: 'center', marginVertical: 4 },
  pad: { padding: 12, paddingBottom: 40 },
  row: { flexDirection: 'row', gap: 8 },
  section: { fontSize: 12, fontWeight: '900', color: C.inkSoft, textTransform: 'uppercase', letterSpacing: 0.7, marginTop: 14, marginBottom: 6 },
  hint: { fontSize: 13, color: C.faint, marginVertical: 6 },
  card: { backgroundColor: C.panel, borderRadius: R.card, borderWidth: 1, borderColor: C.line, padding: 12 },
  grid: { gap: 6 },
  offBtn: { backgroundColor: C.panel, borderRadius: 12, borderWidth: 1, borderColor: C.line, paddingVertical: 13, paddingHorizontal: 14 },
  offLabel: { fontSize: 16, fontWeight: '800', color: C.ink },
  offDetail: { fontSize: 13, color: C.inkSoft, marginTop: 2 },
  pointRow: { flex: 1, flexDirection: 'row', gap: 10 },
  pointBtn: { flex: 1, borderRadius: 18, alignItems: 'center', justifyContent: 'center', padding: 12 },
  pointIni: { fontSize: 34, fontWeight: '900' },
  pointName: { fontSize: 20, fontWeight: '800', textAlign: 'center' },
  pointLabel: { fontSize: 13, fontWeight: '800', marginTop: 8, letterSpacing: 1, opacity: 0.9 },
  endsBanner: { position: 'absolute', top: '38%', left: 0, right: 0, alignItems: 'center' },
  endsText: { backgroundColor: C.ball, color: C.ink, fontWeight: '900', fontSize: 22, letterSpacing: 1.5, paddingHorizontal: 22, paddingVertical: 10, borderRadius: 14, overflow: 'hidden' },
  timerOverlay: { position: 'absolute', top: 8, left: 0, right: 0, alignItems: 'center' },
  resultCard: { backgroundColor: C.panel, borderRadius: R.card, borderWidth: 1, borderColor: C.line, borderTopWidth: 4, borderTopColor: C.green, padding: 18, alignItems: 'center' },
  resultLabel: { fontSize: 12, fontWeight: '900', color: C.green, letterSpacing: 1, marginBottom: 6 },
  resultTitle: { fontSize: 24, fontWeight: '900', color: C.ink, textAlign: 'center' },
  resultScore: { fontSize: 20, fontWeight: '700', color: C.inkSoft, textAlign: 'center', fontVariant: ['tabular-nums'] },
  tabBar: { flexDirection: 'row', backgroundColor: C.panel, borderTopWidth: 1, borderTopColor: C.line, paddingTop: 4, paddingHorizontal: 4 },
  tabItem: { flex: 1, alignItems: 'center', justifyContent: 'center', paddingVertical: 10, borderRadius: 10 },
  rail: { width: 112, backgroundColor: C.panel, borderRightWidth: 1, borderRightColor: C.line, paddingTop: 10, paddingHorizontal: 6, gap: 4 },
  railItem: { paddingVertical: 16, paddingHorizontal: 8, borderRadius: 10, alignItems: 'center' },
  tabOn: { backgroundColor: C.greenSoft },
  tabText: { fontSize: 12, fontWeight: '800', color: C.inkSoft },
  tabTextOn: { color: C.green },
  badge: { position: 'absolute', top: 6, right: 10, width: 8, height: 8, borderRadius: 4, backgroundColor: C.amber },
  stepRow: { flexDirection: 'row', alignItems: 'center', gap: 8, paddingVertical: 4 },
  stepLabel: { flex: 1, fontSize: 15, fontWeight: '700', color: C.ink },
  stepValue: { fontSize: 18, fontWeight: '900', color: C.ink, minWidth: 52, textAlign: 'center', fontVariant: ['tabular-nums'] },
  clockRow: { alignItems: 'center', marginBottom: 6 },
  clockBig: { fontSize: 44, fontWeight: '900', color: C.ink, fontVariant: ['tabular-nums'] },
  kv: { flexDirection: 'row', justifyContent: 'space-between', paddingVertical: 6, borderTopWidth: 1, borderTopColor: C.line, gap: 12 },
  kvKey: { fontSize: 14, color: C.inkSoft, fontWeight: '600' },
  kvVal: { fontSize: 14, color: C.ink, fontWeight: '800', fontVariant: ['tabular-nums'], flexShrink: 1, textAlign: 'right' },
  switchRow: { flexDirection: 'row', alignItems: 'center', gap: 10, marginTop: 10 },
  chip: { minWidth: 36, height: 30, borderRadius: 8, alignItems: 'center', justifyContent: 'center', paddingHorizontal: 4 },
  playerName: { fontSize: 17, fontWeight: '800', color: C.ink, flex: 1 },
  swatches: { flexDirection: 'row', flexWrap: 'wrap', gap: 10 },
  swatch: { width: 40, height: 40, borderRadius: 20, borderWidth: 2, borderColor: 'rgba(0,0,0,0.12)' },
  swatchOn: { borderWidth: 4, borderColor: C.ink },
  input: { backgroundColor: C.page, borderWidth: 1, borderColor: C.line, borderRadius: 10, padding: 14, fontSize: 22, fontWeight: '800', color: C.ink, marginBottom: 10, textAlign: 'center' },
  reason: { padding: 12, borderRadius: 10, borderWidth: 1, borderColor: C.line, marginBottom: 6 },
  reasonOn: { backgroundColor: C.red, borderColor: C.red },
  reasonText: { fontWeight: '700', color: C.ink, fontSize: 16 },
});
