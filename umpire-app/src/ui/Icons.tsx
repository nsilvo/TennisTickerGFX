/** Small drawn icons (no icon font needed): a tennis ball for the server, a racket for the receiver. */
import { StyleSheet, View, ViewStyle } from 'react-native';

/** A tennis ball: yellow-green with its two curved seams. */
export function BallIcon({ size, ring, style }: { size: number; ring?: string; style?: ViewStyle }) {
  const seam = Math.max(1.5, size * 0.07);
  const arc = size * 0.92;
  return (
    <View style={[{ width: size, height: size, borderRadius: size / 2, backgroundColor: '#dcef2f', overflow: 'hidden',
      borderWidth: ring ? Math.max(2, size * 0.07) : Math.max(1, size * 0.04), borderColor: ring || '#8a9a12' }, style]}>
      <View style={{ position: 'absolute', width: arc, height: arc, borderRadius: arc / 2, borderWidth: seam, borderColor: '#fff',
        left: -arc * 0.62, top: (size - arc) / 2 - seam }} />
      <View style={{ position: 'absolute', width: arc, height: arc, borderRadius: arc / 2, borderWidth: seam, borderColor: '#fff',
        left: size - arc * 0.38 - seam * 2, top: (size - arc) / 2 - seam }} />
    </View>
  );
}

/** A tennis racket, tilted, drawn in one colour. */
export function RacketIcon({ size, color, style }: { size: number; color: string; style?: ViewStyle }) {
  const headW = size * 0.5, headH = size * 0.6, frame = Math.max(1.5, size * 0.07);
  const string = Math.max(0.75, size * 0.025);
  return (
    <View style={[{ width: size, height: size, alignItems: 'center', justifyContent: 'center' }, style]}>
      <View style={{ alignItems: 'center', transform: [{ rotate: '-40deg' }] }}>
        <View style={{ width: headW, height: headH, borderRadius: headW / 2, borderWidth: frame, borderColor: color, overflow: 'hidden' }}>
          {[0.3, 0.5, 0.7].map(f => (
            <View key={`v${f}`} style={[st.abs, { left: headW * f - frame - string / 2, top: 0, bottom: 0, width: string, backgroundColor: color, opacity: 0.6 }]} />
          ))}
          {[0.28, 0.5, 0.72].map(f => (
            <View key={`h${f}`} style={[st.abs, { top: headH * f - frame - string / 2, left: 0, right: 0, height: string, backgroundColor: color, opacity: 0.6 }]} />
          ))}
        </View>
        <View style={{ width: frame, height: size * 0.1, backgroundColor: color }} />
        <View style={{ width: frame * 1.7, height: size * 0.26, borderRadius: frame, backgroundColor: color }} />
      </View>
    </View>
  );
}

const st = StyleSheet.create({ abs: { position: 'absolute' } });
