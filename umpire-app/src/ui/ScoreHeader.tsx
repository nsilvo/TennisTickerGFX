/**
 * Score header shown on every tab: colour chips, names (a ball by the server, a racket by the
 * receiver), sets, games, points, flags, the score as the umpire calls it, and the match clock.
 */
import { Pressable, StyleSheet, Text, View } from 'react-native';
import * as S from '../engine/scoring';
import { BallIcon, RacketIcon } from './Icons';
import { clockText, MatchClock, PlayerColour, scoreCall } from './matchview';
import { C, R } from './theme';

export interface HeaderPlayer {
  name: string; initials: string; colour: PlayerColour;
  /** Doubles: the two players' surnames (the serve ball goes next to the one serving). */
  players?: string[];
}

export function ScoreHeader({ state, players, clock, compact, onClockPress }: {
  state: S.State; players: [HeaderPlayer, HeaderPlayer]; clock: MatchClock; compact?: boolean; onClockPress?: () => void;
}) {
  const finished = Boolean(state.winner);
  const [g1, g2] = S.pointLabels(state);
  const flags = S.pointFlags(state);
  const deciding = S.decidingPoint(state);
  const tiebreak = S.inTiebreak(state);
  const flagText = (side: 1 | 2) => {
    if (finished) return '';
    if (deciding) return deciding === 'golden' ? 'GOLDEN POINT' : 'STAR POINT';
    return flags[side] ? flags[side].toUpperCase() : '';
  };
  const setTime = clock.setMs.length ? clock.setMs[clock.setMs.length - 1] : 0;
  const dbl = S.doublesView(state);
  const call = scoreCall(state, [players[0].name, players[1].name]);

  return (
    <View style={hs.wrap}>
      <View style={hs.board}>
        {([1, 2] as const).map(side => {
          const p = players[side - 1];
          return (
            <View key={side} style={[hs.row, compact && hs.rowCompact, side === 2 && hs.rowLine, state.winner === side && { backgroundColor: C.greenSoft }]}>
              <View style={[hs.chip, { backgroundColor: p.colour.hex }]}>
                <Text style={[hs.chipText, { color: p.colour.ink }]}>{p.initials}</Text>
              </View>
              <View style={{ flex: 1, minWidth: 0 }}>
                {p.players && p.players.length > 1 ? (
                  <View style={{ flexDirection: 'row', alignItems: 'center', gap: 5 }}>
                    {p.players.map((n, i) => {
                      const serving = !finished && dbl?.server[0] === side && dbl.server[1] === i;
                      const receiving = !finished && dbl?.receiver[0] === side && dbl.receiver[1] === i;
                      return (
                        <View key={i} style={{ flexDirection: 'row', alignItems: 'center', gap: 4, flexShrink: 1 }}>
                          {i > 0 ? <Text style={hs.slash}>/</Text> : null}
                          <Text style={[hs.name, compact && { fontSize: 16 }, !serving && dbl?.server[0] === side && { color: C.inkSoft }]} numberOfLines={1}>{n}</Text>
                          {serving ? <BallIcon size={15} style={{ marginLeft: 1 }} /> : null}
                          {receiving ? <RacketIcon size={18} color={C.inkSoft} /> : null}
                        </View>
                      );
                    })}
                  </View>
                ) : (
                  <View style={{ flexDirection: 'row', alignItems: 'center', gap: 6 }}>
                    <Text style={[hs.name, compact && { fontSize: 16 }]} numberOfLines={1}>{p.name}</Text>
                    {!finished ? (state.server === side ? <View accessibilityLabel="Serving"><BallIcon size={15} /></View>
                      : <View accessibilityLabel="Receiving"><RacketIcon size={18} color={C.inkSoft} /></View>) : null}
                  </View>
                )}
                {flagText(side) ? <Text style={hs.flag}>{flagText(side)}</Text> : null}
              </View>
              {state.sets.map(([a, b, tb], i) => {
                const own = side === 1 ? a : b, other = side === 1 ? b : a;
                return (
                  <Text key={i} style={[hs.set, own > other && { color: C.ink }]}>
                    {own}{tb !== null && own < other ? <Text style={hs.tb}>{tb}</Text> : null}
                  </Text>
                );
              })}
              {!finished ? <Text style={[hs.set, { color: C.ink }]}>{state.games[side - 1]}</Text> : null}
              {!finished ? (
                <Text style={[hs.points, { backgroundColor: p.colour.hex, color: p.colour.ink }]}>{side === 1 ? g1 : g2}</Text>
              ) : state.winner === side ? <Text style={hs.won}>WON</Text> : null}
            </View>
          );
        })}
      </View>
      <View style={hs.status}>
        {state.status === 'warmup' ? <Text style={[hs.tag, { backgroundColor: C.ballSoft }]}>WARM-UP</Text> : null}
        {state.status === 'suspended' ? <Text style={[hs.tag, { backgroundColor: C.amberSoft, color: C.amber }]}>SUSPENDED</Text> : null}
        {tiebreak && !finished ? <Text style={hs.tag}>{S.inMatchTiebreak(state) ? 'MATCH TIEBREAK' : 'TIEBREAK'}</Text> : null}
        {call ? (
          <View style={hs.call} accessibilityLabel={`Call: ${call.words || call.score}`}>
            {/* Game, set and match calls are long: the words alone, over two lines if need be */}
            {call.long ? <Text style={[hs.callScore, { fontSize: 14, flexShrink: 1 }]} numberOfLines={2}>“{call.words}”</Text> : (
              <>
                <Text style={hs.callScore} numberOfLines={1}>{call.score}</Text>
                {call.words ? <Text style={hs.callWords} numberOfLines={1}>“{call.words}”</Text> : null}
              </>
            )}
          </View>
        ) : <View style={{ flex: 1 }} />}
        <Pressable onPress={onClockPress} style={hs.clock} accessibilityLabel="Match time">
          <Text style={hs.clockLabel}>MATCH</Text>
          <Text style={[hs.clockValue, clock.pausedNow && { color: C.amber }]}>{clock.started ? clockText(clock.matchMs) : '–'}</Text>
          {clock.started && !finished ? (
            <>
              <Text style={hs.clockLabel}>SET {state.sets.length + 1}</Text>
              <Text style={hs.clockSet}>{clockText(setTime)}</Text>
            </>
          ) : null}
        </Pressable>
      </View>
    </View>
  );
}

const hs = StyleSheet.create({
  wrap: { gap: 6 },
  board: { backgroundColor: C.panel, borderRadius: R.card, borderWidth: 1, borderColor: C.line, overflow: 'hidden' },
  row: { flexDirection: 'row', alignItems: 'center', paddingVertical: 9, paddingHorizontal: 10, gap: 8 },
  rowCompact: { paddingVertical: 6 },
  rowLine: { borderTopWidth: 1, borderTopColor: C.line },
  chip: { minWidth: 34, height: 28, borderRadius: 8, alignItems: 'center', justifyContent: 'center', paddingHorizontal: 4 },
  chipText: { fontSize: 13, fontWeight: '900' },
  name: { fontSize: 18, fontWeight: '800', color: C.ink, flexShrink: 1 },
  slash: { fontSize: 16, fontWeight: '700', color: C.faint },
  call: { flex: 1, minWidth: 150, flexDirection: 'row', alignItems: 'baseline', gap: 8, backgroundColor: C.panel, borderWidth: 1, borderColor: C.line,
    borderRadius: 14, paddingHorizontal: 12, paddingVertical: 3 },
  callScore: { fontSize: 17, fontWeight: '900', color: C.ink, fontVariant: ['tabular-nums'], flexShrink: 0 },
  callWords: { fontSize: 13, fontWeight: '700', color: C.inkSoft, flexShrink: 1 },
  flag: { fontSize: 11, fontWeight: '900', color: C.amber, letterSpacing: 0.6, marginTop: 1 },
  set: { fontSize: 21, fontWeight: '700', color: C.faint, minWidth: 20, textAlign: 'center', fontVariant: ['tabular-nums'] },
  tb: { fontSize: 11 },
  points: { fontSize: 24, fontWeight: '900', minWidth: 54, textAlign: 'center', paddingVertical: 4, borderRadius: 8, overflow: 'hidden', fontVariant: ['tabular-nums'] },
  won: { fontSize: 14, fontWeight: '900', color: C.green, marginLeft: 6 },
  status: { flexDirection: 'row', alignItems: 'center', gap: 6, flexWrap: 'wrap' },
  tag: { fontSize: 12, fontWeight: '800', color: C.ink, backgroundColor: C.panel, borderWidth: 1, borderColor: C.line, borderRadius: 999, paddingHorizontal: 10, paddingVertical: 3, overflow: 'hidden', letterSpacing: 0.4 },
  clock: { flexDirection: 'row', alignItems: 'baseline', gap: 5, backgroundColor: C.panel, borderWidth: 1, borderColor: C.line, borderRadius: 999, paddingHorizontal: 10, paddingVertical: 3 },
  clockLabel: { fontSize: 10, fontWeight: '900', color: C.faint, letterSpacing: 0.6 },
  clockValue: { fontSize: 16, fontWeight: '900', color: C.ink, fontVariant: ['tabular-nums'] },
  clockSet: { fontSize: 14, fontWeight: '800', color: C.inkSoft, fontVariant: ['tabular-nums'] },
});
