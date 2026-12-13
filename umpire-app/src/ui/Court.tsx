/**
 * Top-down court as the chair umpire sees it: the net runs down the middle of the screen,
 * the player at the umpire's left end is on the left. Each half is tinted in that player's
 * colour with their initials; a ball marks where the server stands for the next point and a
 * racket where the receiver stands, and the box the serve must land in is outlined. Tapping a half (anywhere, run-off
 * included) gives the point to the player at that end. In doubles all four players are
 * shown: the server and receiver with their initials under the ball and racket, and both
 * partners by their initials.
 */
import { useRef, useState } from 'react';
import { GestureResponderEvent, LayoutChangeEvent, Pressable, StyleSheet, Text, View } from 'react-native';
import { BallIcon, RacketIcon } from './Icons';
import { PlayerColour, Surface, SURFACES } from './matchview';

// Metres. Tennis: 23.77 x 10.97 (doubles), singles 8.23 wide, service line 6.40 from the net.
// Padel: 20 x 10, service line 6.95 from the net.
const GEOM = {
  tennis: { length: 23.77, width: 10.97, inner: 8.23, service: 6.4, back: 3.4, side: 2.4 },
  padel: { length: 20, width: 10, inner: 10, service: 6.95, back: 1.6, side: 1.6 },
};

export interface CourtProps {
  sport: 'tennis' | 'padel';
  surface: Surface;
  left: { side: 1 | 2; name: string; initials: string; colour: PlayerColour };
  right: { side: 1 | 2; name: string; initials: string; colour: PlayerColour };
  server: 1 | 2;
  serveCourt: 'deuce' | 'ad';
  secondServe: boolean;
  disabled?: boolean;
  onPoint: (side: 1 | 2) => void;
  /** Ignore a second tap this soon after the last one (ms). */
  guardMs?: number;
  /** Doubles: initials of the individual server and receiver and their partners. */
  doubles?: { server: string; receiver: string; serverPartner: string; receiverPartner: string };
}

export function Court(p: CourtProps) {
  const [box, setBox] = useState({ w: 0, h: 0 });
  const lastTap = useRef(0);
  const [flash, setFlash] = useState<0 | 1 | 2>(0);
  const g = GEOM[p.sport];
  const totalL = g.length + 2 * g.back, totalW = g.width + 2 * g.side;
  const scale = box.w && box.h ? Math.min(box.w / totalL, box.h / totalW) : 0;
  const surf = SURFACES[p.surface];

  const onLayout = (e: LayoutChangeEvent) => setBox({ w: e.nativeEvent.layout.width, h: e.nativeEvent.layout.height });
  const tap = (side: 1 | 2, e: GestureResponderEvent) => {
    const t = e.nativeEvent.timestamp;
    if (p.disabled || t - lastTap.current < (p.guardMs ?? 300)) return;
    lastTap.current = t;
    setFlash(side);
    setTimeout(() => setFlash(0), 180);
    p.onPoint(side);
  };

  // Court rectangle in screen points, centred in the view
  const cw = g.length * scale, ch = g.width * scale;
  const ox = (box.w - cw) / 2, oy = (box.h - ch) / 2;
  const X = (m: number) => ox + m * scale;            // metres from the left baseline
  const Y = (m: number) => oy + m * scale;            // metres from the top sideline
  const netX = X(g.length / 2);
  const innerTop = (g.width - g.inner) / 2, innerBottom = g.width - innerTop;
  const line = Math.max(2, Math.round(scale * 0.08));

  // Serve geometry: from the server's point of view the deuce court is on their right.
  // Left-end player faces right, so their right is down the screen; right-end player: up.
  const serverOnLeft = p.left.side === p.server;
  const down = serverOnLeft ? p.serveCourt === 'deuce' : p.serveCourt === 'ad';
  const offset = g.width * 0.25;
  const serverY = g.width / 2 + (down ? offset : -offset);
  const receiverY = g.width - serverY;
  // Tennis serves from behind the baseline; padel from behind the service line
  const serveFrom = p.sport === 'padel' ? g.length / 2 - g.service - 0.9 : -0.9;
  const serverX = serverOnLeft ? serveFrom : g.length - serveFrom;
  const receiverX = serverOnLeft ? g.length - (p.sport === 'padel' ? 2 : 0.6) : (p.sport === 'padel' ? 2 : 0.6);
  // Target box: receiver's half, same row as the receiver
  const boxX0 = serverOnLeft ? g.length / 2 : g.length / 2 - g.service;
  const boxY0 = receiverY > g.width / 2 ? g.width / 2 : innerTop;
  const boxH = g.width / 2 - innerTop;
  const marker = Math.max(30, Math.min(54, scale * 2.1));
  // Doubles partners: the server's partner at the net, the receiver's partner near the
  // service line, each on the other half of the court width from their team-mate
  const netGap = p.sport === 'padel' ? 2.2 : 2.6;
  const serverPartnerX = serverOnLeft ? g.length / 2 - netGap : g.length / 2 + netGap;
  const receiverPartnerX = serverOnLeft ? g.length / 2 + g.service - 0.6 : g.length / 2 - g.service + 0.6;
  const partner = marker * 0.82;

  const half = (who: CourtProps['left'], isLeft: boolean) => (
    <Pressable key={who.side} onPress={e => tap(who.side, e)} disabled={p.disabled}
      accessibilityRole="button" accessibilityLabel={`Point to ${who.name}`}
      style={[st.half, isLeft ? { left: 0 } : { right: 0 }]}>
      <View pointerEvents="none" style={[StyleSheet.absoluteFill, { backgroundColor: who.colour.hex, opacity: flash === who.side ? 0.42 : 0.16 }]} />
      {/* Colour band along the back of the half */}
      <View pointerEvents="none" style={[st.band, isLeft ? { left: 0 } : { right: 0 }, { backgroundColor: who.colour.hex }]} />
      <View pointerEvents="none" style={[st.nameTag, isLeft ? { left: 14 } : { right: 14 }]}>
        <Text style={[st.bigInitials, { color: '#fff' }]}>{who.initials}</Text>
        <Text style={st.tagName} numberOfLines={1}>{who.name}</Text>
      </View>
    </Pressable>
  );

  const server = serverOnLeft ? p.left : p.right;
  const receiver = serverOnLeft ? p.right : p.left;

  return (
    <View style={[st.wrap, { backgroundColor: surf.runoff }]} onLayout={onLayout}>
      {scale ? (
        <View pointerEvents="none" style={StyleSheet.absoluteFill}>
          {/* Surface and lines */}
          <View style={{ position: 'absolute', left: ox, top: oy, width: cw, height: ch, backgroundColor: surf.court, borderWidth: line, borderColor: surf.line }} />
          {p.sport === 'tennis' ? (
            <>
              <View style={[st.hLine, { left: ox, top: Y(innerTop) - line / 2, width: cw, height: line, backgroundColor: surf.line }]} />
              <View style={[st.hLine, { left: ox, top: Y(innerBottom) - line / 2, width: cw, height: line, backgroundColor: surf.line }]} />
              <View style={[st.hLine, { left: X(g.length / 2 - g.service), top: Y(g.width / 2) - line / 2, width: 2 * g.service * scale, height: line, backgroundColor: surf.line }]} />
              {/* Centre marks */}
              <View style={[st.hLine, { left: X(0), top: Y(g.width / 2) - line / 2, width: scale * 0.3, height: line, backgroundColor: surf.line }]} />
              <View style={[st.hLine, { left: X(g.length) - scale * 0.3, top: Y(g.width / 2) - line / 2, width: scale * 0.3, height: line, backgroundColor: surf.line }]} />
            </>
          ) : (
            <View style={[st.hLine, { left: X(g.length / 2 - g.service), top: Y(g.width / 2) - line / 2, width: 2 * g.service * scale, height: line, backgroundColor: surf.line }]} />
          )}
          {/* Service lines */}
          {[g.length / 2 - g.service, g.length / 2 + g.service].map(x => (
            <View key={x} style={[st.vLine, { left: X(x) - line / 2, top: Y(innerTop), width: line, height: (innerBottom - innerTop) * scale, backgroundColor: surf.line }]} />
          ))}
          {/* Target service box */}
          <View style={{ position: 'absolute', left: X(boxX0), top: Y(boxY0), width: g.service * scale, height: boxH * scale,
            borderWidth: 3, borderColor: '#f4ff7a', backgroundColor: 'rgba(244,255,122,0.18)' }} />
          {/* Net */}
          <View style={[st.vLine, { left: netX - 2, top: oy - scale * 0.9, width: 4, height: ch + scale * 1.8, backgroundColor: '#1b1f1d' }]} />
        </View>
      ) : null}

      {half(p.left, true)}
      {half(p.right, false)}

      {scale ? (
        <View pointerEvents="none" style={StyleSheet.absoluteFill}>
          {p.doubles ? (
            <>
              <View style={[st.marker, { width: partner, height: partner, borderRadius: partner / 2, left: X(serverPartnerX) - partner / 2,
                top: Y(g.width - serverY) - partner / 2, backgroundColor: server.colour.hex, borderColor: 'rgba(255,255,255,0.75)', opacity: 0.9 }]}>
                <Text style={[st.markerText, { color: server.colour.ink, fontSize: partner * 0.36 }]}>{p.doubles.serverPartner}</Text>
              </View>
              <View style={[st.marker, { width: partner, height: partner, borderRadius: partner / 2, left: X(receiverPartnerX) - partner / 2,
                top: Y(g.width - receiverY) - partner / 2, backgroundColor: receiver.colour.hex, borderColor: 'rgba(255,255,255,0.75)', opacity: 0.9 }]}>
                <Text style={[st.markerText, { color: receiver.colour.ink, fontSize: partner * 0.36 }]}>{p.doubles.receiverPartner}</Text>
              </View>
            </>
          ) : null}
          {/* Receiver: a racket on their colour */}
          <View accessibilityLabel={`${receiver.name} receiving`} style={[st.marker, { width: marker, height: marker, borderRadius: marker / 2,
            left: X(receiverX) - marker / 2, top: Y(receiverY) - marker / 2, backgroundColor: receiver.colour.hex, borderColor: '#fff' }]}>
            <RacketIcon size={marker * 0.78} color={receiver.colour.ink} />
          </View>
          {p.doubles ? <Text style={[st.who, { left: X(receiverX) - 30, top: Y(receiverY) + marker / 2 + 1 }]}>{p.doubles.receiver}</Text> : null}
          {/* Server: the ball, ringed in their colour */}
          <View accessibilityLabel={`${server.name} serving`} style={[st.marker, { width: marker, height: marker, borderRadius: marker / 2,
            left: X(serverX) - marker / 2, top: Y(serverY) - marker / 2, borderWidth: 0 }]}>
            <BallIcon size={marker} ring={server.colour.hex} />
          </View>
          {p.doubles ? <Text style={[st.who, { left: X(serverX) - 30, top: Y(serverY) + marker / 2 + 1 }]}>{p.doubles.server}</Text> : null}
          <Text style={[st.serveTag, serverOnLeft ? { left: 8 } : { right: 8 }, { bottom: 6 }]}>
            {p.secondServe ? '2ND SERVE' : '1ST SERVE'} · {p.serveCourt === 'deuce' ? 'DEUCE' : 'AD'} COURT
          </Text>
        </View>
      ) : null}
    </View>
  );
}

const st = StyleSheet.create({
  wrap: { flex: 1, borderRadius: 16, overflow: 'hidden', minHeight: 170 },
  half: { position: 'absolute', top: 0, bottom: 0, width: '50%' },
  band: { position: 'absolute', top: 0, bottom: 0, width: 8 },
  nameTag: { position: 'absolute', top: 8, maxWidth: '80%' },
  bigInitials: { fontSize: 26, fontWeight: '900', textShadowColor: 'rgba(0,0,0,0.45)', textShadowRadius: 4, textShadowOffset: { width: 0, height: 1 } },
  tagName: { color: '#fff', fontSize: 13, fontWeight: '800', textShadowColor: 'rgba(0,0,0,0.5)', textShadowRadius: 3, textShadowOffset: { width: 0, height: 1 } },
  hLine: { position: 'absolute' },
  vLine: { position: 'absolute' },
  marker: { position: 'absolute', alignItems: 'center', justifyContent: 'center', borderWidth: 2,
    shadowColor: '#000', shadowOpacity: 0.35, shadowRadius: 3, shadowOffset: { width: 0, height: 1 }, elevation: 3 },
  markerText: { fontWeight: '900' },
  who: { position: 'absolute', width: 60, textAlign: 'center', color: '#fff', fontSize: 12, fontWeight: '900',
    textShadowColor: 'rgba(0,0,0,0.6)', textShadowRadius: 3, textShadowOffset: { width: 0, height: 1 } },
  serveTag: { position: 'absolute', color: '#fff', fontSize: 11, fontWeight: '900', letterSpacing: 0.6, backgroundColor: 'rgba(0,0,0,0.35)', paddingHorizontal: 7, paddingVertical: 3, borderRadius: 6, overflow: 'hidden' },
});
