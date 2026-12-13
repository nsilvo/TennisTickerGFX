/** A running break timer with the umpire's controls: -10 s, +10 s, pause/resume, restart, set time, end now. */
import { Pressable, StyleSheet, Text, View } from 'react-native';
import { mmss, PlayerColour, remaining, timerText, TimerState } from './matchview';
import { C } from './theme';

export function TimerPanel({ timer, nowMs, left, right, onAdjust, onPause, onResume, onRestart, onSetTime, onEnd, overlay, countUp }: {
  timer: TimerState; nowMs: number;
  left?: { initials: string; colour: PlayerColour }; right?: { initials: string; colour: PlayerColour };
  onAdjust: (deltaMs: number) => void; onPause: () => void; onResume: () => void; onRestart: () => void;
  onSetTime: () => void; onEnd: () => void; overlay?: boolean;
  /** Show the time used (counting up to the limit) instead of the time left. */
  countUp?: boolean;
}) {
  const left_ms = remaining(timer, nowMs);
  const over = left_ms <= 0;
  // The warm-up always counts down, and flashes from 1 minute left
  const warmup = timer.kind === 'warmup';
  if (warmup) countUp = false;
  const lastMinute = warmup && !over && left_ms <= 60000;
  const warn = !over && (lastMinute || left_ms <= 15000);
  const flashOn = Math.floor(nowMs / 500) % 2 === 0;
  const blink = over && flashOn;
  return (
    <View style={[ts.wrap, overlay && ts.overlay, over && { borderColor: C.red }, blink && { backgroundColor: '#fff1ef' },
      lastMinute && { borderColor: C.amber, borderWidth: 4 }, lastMinute && flashOn && { backgroundColor: C.amberSoft }]}>
      <View style={ts.top}>
        {left ? <View style={[ts.end, { backgroundColor: left.colour.hex }]}><Text style={[ts.endText, { color: left.colour.ink }]}>{left.initials}</Text></View> : null}
        <View style={{ flex: 1, alignItems: 'center' }}>
          <Text style={ts.kind}>{timer.label.toUpperCase()}{timer.paused ? ' · PAUSED' : ''}</Text>
          <Text style={[ts.time, warn && { color: C.amber }, over && { color: C.red }]}>
            {countUp ? timerText(timer.totalMs, left_ms, true) : over ? 'TIME' : mmss(left_ms)}
          </Text>
          {lastMinute ? <Text style={[ts.minute, !flashOn && { opacity: 0.35 }]}>1 MINUTE LEFT · CALL “ONE MINUTE”</Text> : null}
          {over && warmup ? <Text style={ts.over}>Call “Time”. Over by {mmss(-left_ms).replace('-', '')}</Text>
            : over ? <Text style={ts.over}>{countUp ? 'TIME · ' : ''}over by {mmss(-left_ms).replace('-', '')}</Text>
            : countUp ? <Text style={ts.of}>of {mmss(timer.totalMs)} · {mmss(left_ms)} left</Text> : null}
        </View>
        {right ? <View style={[ts.end, { backgroundColor: right.colour.hex }]}><Text style={[ts.endText, { color: right.colour.ink }]}>{right.initials}</Text></View> : null}
      </View>
      <View style={ts.row}>
        <Ctl label="−10s" onPress={() => onAdjust(-10000)} />
        <Ctl label="+10s" onPress={() => onAdjust(10000)} />
        <Ctl label={timer.paused ? 'Resume' : 'Pause'} onPress={timer.paused ? onResume : onPause} strong />
        <Ctl label="Restart" onPress={onRestart} />
        <Ctl label="Set" onPress={onSetTime} />
        <Ctl label="End" onPress={onEnd} danger />
      </View>
    </View>
  );
}

function Ctl({ label, onPress, strong, danger }: { label: string; onPress: () => void; strong?: boolean; danger?: boolean }) {
  return (
    <Pressable onPress={onPress} accessibilityRole="button" accessibilityLabel={`Timer ${label}`}
      style={({ pressed }) => [ts.ctl, strong && { backgroundColor: C.green, borderColor: C.green }, pressed && { opacity: 0.7 }]}>
      <Text style={[ts.ctlText, strong && { color: '#fff' }, danger && { color: C.red }]}>{label}</Text>
    </Pressable>
  );
}

const ts = StyleSheet.create({
  wrap: { backgroundColor: C.panel, borderRadius: 16, borderWidth: 2, borderColor: C.ball, padding: 10, gap: 8 },
  overlay: { shadowColor: '#000', shadowOpacity: 0.25, shadowRadius: 10, shadowOffset: { width: 0, height: 3 }, elevation: 6 },
  top: { flexDirection: 'row', alignItems: 'center', gap: 8 },
  end: { width: 40, height: 40, borderRadius: 20, alignItems: 'center', justifyContent: 'center' },
  endText: { fontWeight: '900', fontSize: 14 },
  kind: { fontSize: 12, fontWeight: '900', color: C.inkSoft, letterSpacing: 1 },
  time: { fontSize: 46, fontWeight: '900', color: C.ink, fontVariant: ['tabular-nums'], lineHeight: 52 },
  over: { fontSize: 12, fontWeight: '800', color: C.red },
  minute: { fontSize: 14, fontWeight: '900', color: C.amber, letterSpacing: 0.6 },
  of: { fontSize: 12, fontWeight: '700', color: C.inkSoft },
  row: { flexDirection: 'row', gap: 6 },
  ctl: { flex: 1, minHeight: 44, borderRadius: 10, borderWidth: 1, borderColor: C.line, backgroundColor: C.page, alignItems: 'center', justifyContent: 'center' },
  ctlText: { fontSize: 14, fontWeight: '800', color: C.ink },
});
