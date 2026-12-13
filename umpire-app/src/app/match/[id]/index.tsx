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
import { BallIcon, RacketIcon } from '../../../ui/Icons';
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
type SheetKind = null | 'detail1' | 'detail2' | 'end' | 'correct' | 'timer_set' | 'clock_start' | 'order' | 'violation' | 'player_break';
/**
 * A notice for something the umpire must tell the players or act on. It stays on screen, on
 * every tab, until the umpire taps it, and the tap is logged as called.
 */
interface Notice { kind: 'ends' | 'balls' | 'time' | 'call'; title: string; detail: string; say?: string }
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
  const [alerts, setAlerts] = useState<Notice[]>([]);
  const [shot, setShot] = useState<V.ShotClock | null>(null);
  const [vio, setVio] = useState<{ kind: V.ViolationKind; side: 1 | 2; offence: string; penalty: V.Penalty | null }>({ kind: 'code', side: 1, offence: '', penalty: null });
  const [breakKind, setBreakKind] = useState<V.PlayerBreak>('toilet');
  const fired = useRef<Record<string, boolean>>({});
  const lastLeft = useRef<{ key: string; left: number } | null>(null);
  useTick(timer || shot ? 250 : 1000);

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
    void umpire.store.getKv<V.MatchPrefs>(V.prefsKey(matchid)).then(p => setPrefsState(V.loadPrefs(match.padel, p)));
  }, [umpire, matchid, match, prefs]);

  const setPrefs = useCallback((p: V.MatchPrefs) => { setPrefsState(p); void umpire.store.setKv(V.prefsKey(matchid), p); }, [umpire, matchid]);
  const setTimer = useCallback((t: V.TimerState | null) => { setTimerState(t); void umpire.store.setKv(V.timerKey(matchid), t); }, [umpire, matchid]);
  const note = useCallback((kind: string, data: Record<string, unknown> = {}) => umpire.store.addNote(matchid, kind, data, now()), [umpire, matchid, now]);

  // Timer warnings: haptic at 30 s and 15 s (the warm-up: at 1 minute), then at 0 ("Time").
  // The umpire's calls go up as notices: "One minute" in the warm-up, "Time" when a timer runs
  // out. When the warm-up runs out the match is put in progress at once.
  const nowMs = now();
  const status = match?.state?.status;
  useEffect(() => {
    if (!timer) return;
    const left = V.remaining(timer, nowMs);
    const key = String(timer.startedAtMs);
    const warmup = timer.kind === 'warmup';
    const marks = warmup ? [[60000, 'w60'], [0, 'time']] as const : [[30000, 'w30'], [15000, 'w15'], [0, 'time']] as const;
    const notices: Notice[] = [];
    // Left at the last check of this timer on this screen: a mark only raises a notice when the
    // timer is seen to pass it, not when the screen reopens long after
    const seen = lastLeft.current?.key === key ? lastLeft.current.left : null;
    lastLeft.current = { key, left };
    for (const [mark, kind] of marks) {
      const id = `${key}:${kind}`;
      if (left <= mark && !fired.current[id] && timer.totalMs > mark) {
        fired.current[id] = true;
        void Haptics.notificationAsync(mark === 0 ? Haptics.NotificationFeedbackType.Error : Haptics.NotificationFeedbackType.Warning);
        const passed = seen !== null && seen > mark;
        if (kind === 'w60' && passed) notices.push({ kind: 'time', title: 'ONE MINUTE', detail: 'Warm-up: 1 minute left.', say: 'One minute' });
        if (kind === 'time' && (warmup || passed)) {
          notices.push({ kind: 'time', title: 'TIME', say: 'Time',
            detail: warmup ? (status === 'warmup' ? 'The warm-up is over. The match is now in progress.' : 'The warm-up is over.') : `${timer.label} is over.` });
        }
      }
    }
    const startMatch = warmup && left <= 0 && status === 'warmup' && !fired.current[`${key}:live`];
    if (startMatch) fired.current[`${key}:live`] = true;
    if (!notices.length && !startMatch) return;
    void (async () => {
      if (notices.length) setAlerts(a => [...a, ...notices]);
      if (!startMatch) return;
      await note('timer_end', { label: timer.label, early: false, text: '0:00' });
      setTimer(null);
      try { setMatch(await umpire.score(matchid, 'status', { status: 'live' })); }
      catch (e) { Alert.alert('Could not start the match', String((e as Error).message || e)); }
    })();
  }, [timer, nowMs, status, note, setTimer, setMatch, umpire, matchid]);
  // Shot clock: one haptic when the time between points runs out
  useEffect(() => {
    if (!shot || V.shotLeft(shot, nowMs) > 0) return;
    const id = `shot:${shot.endsAtMs}`;
    if (!fired.current[id]) { fired.current[id] = true; void Haptics.notificationAsync(Haptics.NotificationFeedbackType.Error); }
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
  const padel = Boolean(match?.padel);
  const vlist = useMemo(() => V.violations(events, notes, padel), [events, notes, padel]);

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
  const begin = (kind: V.BreakKind, side?: 1 | 2) => {
    const secs = kind === 'custom' ? prefs.breaks.changeover : prefs.breaks[kind];
    const t = V.startTimer(kind, secs, now());
    if (side) { t.side = side; t.label = `${t.label} · ${short[side - 1]}`; }
    setTimer(t);
    setShot(null);
    void note('timer_start', { label: t.label, text: V.mmss(t.totalMs), kind, ...(side ? { side } : {}) });
  };
  const breaksTaken = (kind: V.PlayerBreak, side: 1 | 2) =>
    notes.filter(n => n.kind === 'timer_start' && n.data?.kind === kind && n.data?.side === side).length;
  const openBreak = (kind: V.PlayerBreak) => { setBreakKind(kind); setSheet('player_break'); };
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
    // The engine may update a state in place: keep what matters from before the action
    const before = { sets: state.sets.length, games: state.games.join('-'), log: state.log.length, balls: V.ballInfo(state, prefs.balls) };
    try {
      const m = await umpire.score(matchid, type, data);
      setMatch(m);
      if (haptic === 'tap') void Haptics.impactAsync(Haptics.ImpactFeedbackStyle.Medium);
      if (haptic === 'undo') void Haptics.notificationAsync(Haptics.NotificationFeedbackType.Warning);
      if (SCORING.includes(type) && timer) endTimer(true);         // scoring is never blocked by a timer
      if (type === 'undo' && timer) endTimer(true);
      if (type === 'status' && timer?.kind === 'warmup') endTimer(V.remaining(timer, now()) > 0);
      const next = m.state;
      if (type === 'undo') { setShot(null); setAlerts([]); }
      if (next && SCORING.includes(type)) {
        const b = V.breakAfter(prev, next);
        if (b === 'changeover' || b === 'set_break') begin(b);
        if (b && b !== 'ends' && S.changeOfEnds(next)) { setEndsBanner('CHANGE ENDS'); setTimeout(() => setEndsBanner(''), 2500); }
        // Notices the umpire taps away: change of ends with no rest (tie-break, after the first
        // game of a set), then new balls, in that order
        const queue: Notice[] = [];
        if (b === 'ends') {
          queue.push({ kind: 'ends', title: 'CHANGE ENDS', detail: S.inTiebreak(next)
            ? `Tie-break, ${next.points[0] + next.points[1]} points played. No rest.` : 'After the first game of the set. No rest.' });
        }
        const gameDone = next.sets.length !== before.sets || next.games.join('-') !== before.games;
        const pointDone = next.log.length > before.log;
        const balls = V.ballInfo(next, prefs.balls);
        if (gameDone && !next.winner && balls) {
          if (balls.dueNow) {
            queue.push({ kind: 'balls', title: 'NEW BALLS', detail: `Ball change ${balls.changes}: new balls for this game.` });
            void note('new_balls', { change: balls.changes });
          } else if (balls.delayed && !before.balls?.delayed) {
            queue.push({ kind: 'balls', title: 'NO NEW BALLS YET', detail: 'A ball change is due, but not before a tie-break. New balls at the start of the 2nd game of the next set.' });
          }
        }
        if (queue.length) setAlerts(a => [...a, ...queue]);
        // Time between points: runs after a point within a game; a 2nd serve, a game end or a
        // change of ends waits for the umpire to start it
        if (prefs.shotClock && pointDone && !gameDone && !b && !next.winner) setShot(V.startShot(prefs.breaks.shot_clock, now()));
        else setShot(null);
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
    setShot(null);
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

  // ---- time between points ---------------------------------------------------------------
  const shotMs = shot ? V.shotLeft(shot, nowMs) : 0;
  const shotOver = Boolean(shot) && shotMs <= 0;
  const openVio = (kind: V.ViolationKind, side?: 1 | 2) => {
    setVio({ kind, side: side ?? (kind === 'time' ? state.server as 1 | 2 : vio.side), offence: '', penalty: null });
    setSheet('violation');
  };
  const shotPill = (
    <View style={{ flex: 2.2, flexDirection: 'row', gap: 6 }}>
      <Pressable onPress={() => setShot(shot ? V.toggleShot(shot, now()) : V.startShot(prefs.breaks.shot_clock, now()))}
        accessibilityRole="button" accessibilityLabel={shot ? (shot.pausedLeftMs !== null ? 'Resume time between points' : 'Pause time between points') : 'Start time between points'}
        style={({ pressed }) => [st.shot, shot && shotMs <= 5000 && { borderColor: C.amber }, shotOver && { borderColor: C.red, backgroundColor: '#fff1ef' }, pressed && { opacity: 0.75 }]}>
        <Text style={st.shotLabel}>{shot ? (shot.pausedLeftMs !== null ? 'PAUSED' : 'BETWEEN POINTS') : 'BETWEEN POINTS'}</Text>
        <Text style={[st.shotTime, shotOver && { color: C.red }, !shot && { color: C.faint, fontSize: 15 }]}>
          {!shot ? 'Tap to start' : shotOver && !prefs.countUp ? 'TIME' : V.timerText(shot.totalMs, shotMs, prefs.countUp)}
        </Text>
      </Pressable>
      {shotOver ? (
        <Button title="Time violation" variant="danger" style={{ flex: 1 }} onPress={() => openVio('time', state.server as 1 | 2)} />
      ) : (
        <Button title="Reset" variant="secondary" style={{ flex: 0.8 }} disabled={!shot}
          onPress={() => setShot(V.startShot(prefs.breaks.shot_clock, now()))} />
      )}
    </View>
  );

  // ---- violations ------------------------------------------------------------------------
  const vioServing = state.server === vio.side;
  const vioSuggested = V.nextPenalty(vlist, vio.kind, vio.side, vioServing);
  const vioPenalty: V.Penalty = vio.penalty && (vio.kind === 'code' ? vio.penalty !== 'serve' : ['warning', vioServing ? 'serve' : 'point'].includes(vio.penalty))
    ? vio.penalty : vioSuggested;
  const vioCount = vlist.filter(v => v.kind === vio.kind && v.side === vio.side).length + 1;
  const ordinal = (n: number) => `${n}${['th', 'st', 'nd', 'rd'][n % 100 > 10 && n % 100 < 14 ? 0 : n % 10 < 4 ? n % 10 : 0]}`;
  const vioAnnounce = vio.kind === 'code'
    ? `Code violation, ${(vio.offence || '…').toLowerCase()}, ${vioPenalty === 'warning' ? 'warning' : vioPenalty === 'game' ? 'game penalty' : 'point penalty'}, ${short[vio.side - 1]}`
    : `Time violation, ${vioPenalty === 'warning' ? 'warning' : vioPenalty === 'serve' ? 'fault' : 'point penalty'}, ${short[vio.side - 1]}`;
  const recordVio = () => {
    const { kind, side } = vio;
    const offence = kind === 'time' ? 'Time violation' : vio.offence;
    if (kind === 'code' && !offence) { Alert.alert('Choose the offence'); return; }
    setSheet(null);
    setTab('score');
    const detail = { violation: kind, against: side, offence };
    if (vioPenalty === 'warning') {
      void note('violation', { kind, side, offence, penalty: 'warning', name: short[side - 1] });
      void Haptics.notificationAsync(Haptics.NotificationFeedbackType.Warning);
    } else if (vioPenalty === 'point') void act('penalty', { side: 3 - side, ...detail });
    else if (vioPenalty === 'game') void act('game', { side: 3 - side, ...detail });
    else void act('fault', detail);
    setAlerts(a => [...a, { kind: 'call', title: kind === 'code' ? 'CODE VIOLATION' : 'TIME VIOLATION', detail: offence === 'Time violation' ? '' : offence, say: vioAnnounce }]);
  };
  // The umpire taps a notice once it has been called or done: that is logged
  const confirmNotice = () => {
    const n = alerts[0];
    if (!n) return;
    setAlerts(a => a.slice(1));
    void note('called', { title: n.title, ...(n.say ? { say: n.say } : {}) });
    void Haptics.selectionAsync();
  };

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
                    <View style={{ flexDirection: 'row', alignItems: 'center', gap: 6 }}>
                      {state.server === side ? <BallIcon size={20} /> : <RacketIcon size={24} color={cols[side - 1].ink} />}
                      <Text style={[st.pointLabel, { color: cols[side - 1].ink }]}>
                        {state.server === side ? (dv ? `${pname(dv.server[0], dv.server[1]).toUpperCase()} SERVING` : 'SERVING')
                          : dv ? `${pname(dv.receiver[0], dv.receiver[1]).toUpperCase()} RECEIVING` : 'RECEIVING'}
                      </Text>
                    </View>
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
                  <TimerPanel overlay timer={timer} nowMs={nowMs} left={sideInfo(left)} right={sideInfo(right)} countUp={prefs.countUp} {...timerControls} />
                </View>
              </View>
            ) : null}
          </View>
          <View style={st.row}>
            {prefs.shotClock ? shotPill : <View style={{ flex: 2.2 }} />}
            <Button title="Undo" variant="secondary" style={{ flex: 1 }} disabled={!state.history.length} onPress={() => act('undo', {}, 'undo')} />
          </View>
          <View style={st.row}>
            <Button title={state.serve === 1 ? 'Fault' : 'Double fault'} variant={state.serve === 1 ? 'secondary' : 'danger'} style={{ flex: 1.25 }}
              onPress={() => act('fault')} />
            <Button title="Foot fault" variant={state.serve === 1 ? 'secondary' : 'danger'} style={{ flex: 1.25 }}
              onPress={() => act('fault', { how: 'foot' })} />
            <Button title="Let" variant="secondary" style={{ flex: 0.8 }} onPress={recordLet} />
            <Button title="Ace" variant="ball" style={{ flex: 1 }} onPress={() => act('ace')} />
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
        {state.status === 'warmup' && timer?.kind !== 'warmup' ? off(`Start warm-up timer (${V.mmss(prefs.breaks.warmup * 1000)})`, 'Counts down, with a warning at 1 minute left', () => { endTimer(true); begin('warmup'); }) : null}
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
      <Text style={st.section}>Violations and penalties</Text>
      <View style={st.grid}>
        {off('Code violation', 'Ball or racket abuse, obscenity, coaching, delay… Warning, then point penalty, then game penalty',
          () => openVio('code'), { disabled: finished })}
        {off('Time violation', 'Warning, then a fault for the server or a point penalty for the receiver',
          () => openVio('time'), { disabled: finished })}
      </View>
      <View style={[st.card, { marginTop: 6 }]}>
        {([1, 2] as const).map(side => {
          const mine = vlist.filter(v => v.side === side);
          return (
            <View key={side} style={[st.kv, side === 1 && { borderTopWidth: 0 }]}>
              <Text style={st.kvKey}>{short[side - 1]}</Text>
              <Text style={st.kvVal}>{mine.length ? mine.map(v => `${v.kind === 'time' ? 'Time' : v.offence} (${V.PENALTY_LABEL[v.penalty].toLowerCase()})`).join(', ') : 'No violations'}</Text>
            </View>
          );
        })}
      </View>
      <Text style={st.section}>Breaks</Text>
      <View style={st.grid}>
        {V.PLAYER_BREAKS.map(k => off(V.BREAK_LABEL[k], `${V.mmss(prefs.breaks[k] * 1000)} · taken: ${short[0]} ${breaksTaken(k, 1)}, ${short[1]} ${breaksTaken(k, 2)}`,
          () => openBreak(k), { disabled: finished }))}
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

  const stepper = (label: string, value: number, onChange: (v: number) => void, step = 15) => (
    <View style={st.stepRow}>
      <Text style={st.stepLabel}>{label}</Text>
      <Button title={`−${step}s`} variant="secondary" onPress={() => onChange(Math.max(step, value - step))} />
      <Text style={st.stepValue}>{V.mmss(value * 1000)}</Text>
      <Button title={`+${step}s`} variant="secondary" onPress={() => onChange(value + step)} />
    </View>
  );
  const setBreak = (kind: keyof V.MatchPrefs['breaks'], v: number) => {
    setPrefs({ ...prefs, breaks: { ...prefs.breaks, [kind]: v } });
    void note('timer_default', { label: kind === 'shot_clock' ? 'Time between points' : V.BREAK_LABEL[kind], text: V.mmss(v * 1000) });
  };
  const balls = V.ballInfo(state, prefs.balls);
  const ballText = !balls ? 'No ball changes set for this match.'
    : finished ? `${balls.changes} ball change${balls.changes === 1 ? '' : 's'} in the match.`
    : balls.delayed ? 'A change waits for the start of the 2nd game of the next set (no new balls before a tie-break).'
    : balls.dueNow ? 'New balls for this game.'
    : balls.inGames === 1 ? 'New balls after this game.' : `New balls in ${balls.inGames} games.`;
  const sw = (label: string, value: boolean, onChange: (v: boolean) => void) => (
    <View style={st.switchRow}>
      <Text style={[st.offDetail, { flex: 1 }]}>{label}</Text>
      <Switch value={value} onValueChange={onChange}
        trackColor={{ true: C.green, false: C.line }} thumbColor={C.panel} ios_backgroundColor={C.line} {...({ activeThumbColor: C.panel } as object)} />
    </View>
  );
  const timersTab = (
    <ScrollView contentContainerStyle={st.pad}>
      <Text style={st.section}>Break timer</Text>
      {timer && timerControls ? (
        <TimerPanel timer={timer} nowMs={nowMs} left={sideInfo(left)} right={sideInfo(right)} countUp={prefs.countUp} {...timerControls} />
      ) : (
        <View style={st.row}>
          {state.status === 'warmup' ? <Button title={`Warm-up ${V.mmss(prefs.breaks.warmup * 1000)}`} variant="ball" style={{ flex: 1 }} onPress={() => begin('warmup')} /> : null}
          <Button title={`Changeover ${V.mmss(prefs.breaks.changeover * 1000)}`} variant="secondary" style={{ flex: 1 }} onPress={() => begin('changeover')} />
          <Button title={`Set break ${V.mmss(prefs.breaks.set_break * 1000)}`} variant="secondary" style={{ flex: 1 }} onPress={() => begin('set_break')} />
        </View>
      )}
      <View style={[st.row, { marginTop: 8 }]}>
        {V.PLAYER_BREAKS.map(k => (
          <Button key={k} title={{ toilet: 'Toilet', attire: 'Attire', medical: 'Medical' }[k]} subtitle={V.mmss(prefs.breaks[k] * 1000)}
            variant="secondary" style={{ flex: 1 }} disabled={finished} onPress={() => openBreak(k)} />
        ))}
      </View>
      <Text style={st.hint}>The warm-up countdown starts with the warm-up and flashes at 1 minute left. Changeover and set break timers start by themselves. Toilet, change of attire and medical time-out timers are per player. Scoring the next point ends any timer.</Text>
      <Text style={st.section}>Times for this match</Text>
      <View style={st.card}>
        {stepper('Warm-up', prefs.breaks.warmup, v => setBreak('warmup', v), 30)}
        {stepper('Changeover', prefs.breaks.changeover, v => setBreak('changeover', v))}
        {stepper('Set break', prefs.breaks.set_break, v => setBreak('set_break', v))}
        {stepper('Between points', prefs.breaks.shot_clock, v => setBreak('shot_clock', v), 5)}
        {stepper('Toilet break', prefs.breaks.toilet, v => setBreak('toilet', v), 30)}
        {stepper('Change of attire', prefs.breaks.attire, v => setBreak('attire', v), 30)}
        {stepper('Medical time-out', prefs.breaks.medical, v => setBreak('medical', v), 30)}
        {sw('Count timers up (show the time used)', prefs.countUp, v => setPrefs({ ...prefs, countUp: v }))}
        {sw('Time between points (starts after each point)', prefs.shotClock, v => { setPrefs({ ...prefs, shotClock: v }); if (!v) setShot(null); })}
      </View>
      <Text style={st.section}>Ball changes</Text>
      <View style={st.card}>
        <Segmented value={prefs.balls} onChange={v => { setPrefs({ ...prefs, balls: v }); void note('balls_plan', { text: v || 'none' }); }}
          options={V.BALL_OPTIONS} />
        <Text style={[st.offDetail, { marginTop: 10, fontWeight: '700', color: C.ink }]}>{ballText}</Text>
        <Text style={st.hint}>First change after the first number of games (two fewer, for the warm-up), then every second number. A tie-break counts as one game; balls are never changed before a tie-break.</Text>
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
        <View style={{ flex: 1 }}>
          {body}
          {alerts.length ? (
            <Pressable style={st.noticeWrap} onPress={confirmNotice} accessibilityRole="button"
              accessibilityLabel={`${alerts[0].title}. ${alerts[0].say ? `Say: ${alerts[0].say}. ` : ''}Tap once done`}>
              <View style={[st.notice, alerts[0].kind === 'balls' && { borderColor: C.ball },
                (alerts[0].kind === 'time' || alerts[0].kind === 'call') && { borderColor: C.amber },
                alerts[0].kind === 'time' && Math.floor(nowMs / 500) % 2 === 0 && { backgroundColor: C.amberSoft }]}>
                <Text style={st.noticeTitle}>{alerts[0].title}</Text>
                {alerts[0].say ? <Text style={st.noticeSay}>“{alerts[0].say}”</Text> : null}
                {alerts[0].detail ? <Text style={st.noticeDetail}>{alerts[0].detail}</Text> : null}
                <View style={st.noticeBtn}>
                  <Text style={st.noticeTap}>{alerts[0].say ? 'Tap once called' : 'Tap once done'}{alerts.length > 1 ? ` · ${alerts.length - 1} more` : ''}</Text>
                </View>
              </View>
            </Pressable>
          ) : null}
        </View>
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
      <Sheet visible={sheet === 'violation'} title={vio.kind === 'code' ? 'Code violation' : 'Time violation'} onClose={() => setSheet(null)}>
        <Text style={st.sheetLabel}>Against</Text>
        <Segmented value={vio.side} onChange={side => setVio({ ...vio, side, penalty: null })}
          options={[{ value: 1, label: short[0] }, { value: 2, label: short[1] }]} />
        {vio.kind === 'code' ? (
          <>
            <Text style={st.sheetLabel}>Offence</Text>
            <View style={st.chips}>
              {V.OFFENCES.map(o => (
                <Pressable key={o} onPress={() => setVio({ ...vio, offence: o })} accessibilityRole="button" accessibilityState={{ selected: vio.offence === o }}
                  style={[st.chipOpt, vio.offence === o && st.chipOptOn]}>
                  <Text style={[st.chipOptText, vio.offence === o && { color: '#fff' }]}>{o}</Text>
                </Pressable>
              ))}
            </View>
          </>
        ) : (
          <Text style={st.hint}>{short[vio.side - 1]} is {vioServing ? 'serving' : 'receiving'}.</Text>
        )}
        <Text style={st.sheetLabel}>Penalty ({ordinal(vioCount)} {vio.kind} violation for {short[vio.side - 1]})</Text>
        <Segmented value={vioPenalty} onChange={penalty => setVio({ ...vio, penalty })}
          options={(vio.kind === 'code' ? (['warning', 'point', 'game'] as V.Penalty[]) : (['warning', vioServing ? 'serve' : 'point'] as V.Penalty[]))
            .map(v => ({ value: v, label: { warning: 'Warning', point: 'Point penalty', game: 'Game penalty', serve: 'Fault' }[v] }))} />
        {vioPenalty !== vioSuggested ? <Text style={[st.hint, { color: C.amber }]}>The rules give {V.PENALTY_LABEL[vioSuggested].toLowerCase()} for this one.</Text> : null}
        {vio.kind === 'code' && vioCount >= 3 ? <Text style={[st.hint, { color: C.red }]}>From the 3rd code violation each is a game penalty. Call the referee, who decides on a default.</Text> : null}
        <View style={st.announce}><Text style={st.announceText}>“{vioAnnounce}”</Text></View>
        <Button title={vioPenalty === 'warning' ? 'Record warning' : `Record ${V.PENALTY_LABEL[vioPenalty].toLowerCase()}`}
          variant={vioPenalty === 'warning' ? 'primary' : 'danger'} disabled={vio.kind === 'code' && !vio.offence} onPress={recordVio} />
      </Sheet>
      <Sheet visible={sheet === 'player_break'} title={`${V.BREAK_LABEL[breakKind]} (${V.mmss(prefs.breaks[breakKind] * 1000)})`} onClose={() => setSheet(null)}
        options={([1, 2] as const).map(side => ({
          label: short[side - 1],
          detail: `Taken so far: ${breaksTaken(breakKind, side)}`,
          onPress: () => { if (timer) endTimer(true); begin(breakKind, side); setTab('score'); },
        }))} />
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
  noticeWrap: { position: 'absolute', top: 0, left: 0, right: 0, bottom: 0, alignItems: 'center', justifyContent: 'center', backgroundColor: 'rgba(10,20,30,0.35)', borderRadius: 18, padding: 16 },
  notice: { backgroundColor: C.panel, borderRadius: 20, borderWidth: 5, borderColor: C.green, paddingVertical: 22, paddingHorizontal: 24, alignItems: 'center', maxWidth: 520, width: '100%' },
  noticeTitle: { fontSize: 34, fontWeight: '900', color: C.ink, letterSpacing: 1.5, textAlign: 'center' },
  noticeDetail: { fontSize: 16, fontWeight: '600', color: C.inkSoft, textAlign: 'center', marginTop: 8 },
  noticeSay: { fontSize: 22, fontWeight: '800', color: C.ink, textAlign: 'center', marginTop: 10 },
  noticeBtn: { marginTop: 16, backgroundColor: C.green, borderRadius: 999, paddingHorizontal: 18, paddingVertical: 9 },
  noticeTap: { fontSize: 14, fontWeight: '900', color: '#fff', letterSpacing: 0.5, textTransform: 'uppercase' },
  shot: { flex: 1.4, minHeight: 48, borderRadius: 12, borderWidth: 2, borderColor: C.line, backgroundColor: C.panel, alignItems: 'center', justifyContent: 'center', paddingVertical: 2 },
  shotLabel: { fontSize: 10, fontWeight: '900', color: C.inkSoft, letterSpacing: 1 },
  shotTime: { fontSize: 22, fontWeight: '900', color: C.ink, fontVariant: ['tabular-nums'], lineHeight: 26 },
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
  sheetLabel: { fontSize: 12, fontWeight: '900', color: C.inkSoft, textTransform: 'uppercase', letterSpacing: 0.6, marginTop: 12, marginBottom: 6 },
  chips: { flexDirection: 'row', flexWrap: 'wrap', gap: 6 },
  chipOpt: { paddingVertical: 9, paddingHorizontal: 12, borderRadius: 18, borderWidth: 1, borderColor: C.line, backgroundColor: C.page },
  chipOptOn: { backgroundColor: C.red, borderColor: C.red },
  chipOptText: { fontSize: 14, fontWeight: '700', color: C.ink },
  announce: { backgroundColor: C.page, borderRadius: 10, padding: 12, marginVertical: 12 },
  announceText: { fontSize: 16, fontWeight: '800', color: C.ink, textAlign: 'center' },
  reason: { padding: 12, borderRadius: 10, borderWidth: 1, borderColor: C.line, marginBottom: 6 },
  reasonOn: { backgroundColor: C.red, borderColor: C.red },
  reasonText: { fontWeight: '700', color: C.ink, fontSize: 16 },
});
