import { ReactNode } from 'react';
import { Modal, Pressable, ScrollView, StyleSheet, Text, TextInput, TextInputProps, View, ViewStyle } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';
import { useSyncStatus, useTick } from './context';
import { C, R } from './theme';

type Variant = 'primary' | 'secondary' | 'danger' | 'ghost' | 'ball';

export function Button({ title, onPress, variant = 'primary', disabled, big, style, subtitle }: {
  title: string; onPress: () => void; variant?: Variant; disabled?: boolean; big?: boolean; style?: ViewStyle; subtitle?: string;
}) {
  const v = VARIANTS[variant];
  return (
    <Pressable
      accessibilityRole="button"
      disabled={disabled}
      onPress={onPress}
      style={({ pressed }) => [s.button, big && s.buttonBig, { backgroundColor: v.bg, borderColor: v.border },
        pressed && { opacity: 0.75, transform: [{ scale: 0.99 }] }, disabled && { opacity: 0.4 }, style]}>
      <Text style={[s.buttonText, big && s.buttonTextBig, { color: v.fg }]}>{title}</Text>
      {subtitle ? <Text style={[s.buttonSub, { color: v.fg }]}>{subtitle}</Text> : null}
    </Pressable>
  );
}
const VARIANTS: Record<Variant, { bg: string; fg: string; border: string }> = {
  primary: { bg: C.green, fg: '#fff', border: C.green },
  secondary: { bg: C.panel, fg: C.ink, border: C.line },
  danger: { bg: C.panel, fg: C.red, border: '#f1c4bf' },
  ghost: { bg: 'transparent', fg: C.green, border: 'transparent' },
  ball: { bg: C.ball, fg: C.ink, border: '#c3d43a' },
};

export function Card({ children, style }: { children: ReactNode; style?: ViewStyle }) {
  return <View style={[s.card, style]}>{children}</View>;
}

export function Field({ label, hint, ...props }: TextInputProps & { label: string; hint?: string }) {
  return (
    <View style={{ marginBottom: 14 }}>
      <Text style={s.label}>{label}</Text>
      <TextInput placeholderTextColor={C.faint} style={s.input} autoCorrect={false} {...props} />
      {hint ? <Text style={s.hint}>{hint}</Text> : null}
    </View>
  );
}

export function Banner({ tone, title, children, actions }: {
  tone: 'info' | 'warn' | 'error' | 'ok'; title: string; children?: ReactNode; actions?: ReactNode;
}) {
  const t = { info: [C.greenSoft, C.green], warn: [C.amberSoft, C.amber], error: [C.redSoft, C.red], ok: [C.greenSoft, C.green] }[tone];
  return (
    <View style={[s.banner, { backgroundColor: t[0], borderLeftColor: t[1] }]}>
      <Text style={[s.bannerTitle, { color: t[1] }]}>{title}</Text>
      {children ? <Text style={s.bannerText}>{children}</Text> : null}
      {actions ? <View style={s.bannerActions}>{actions}</View> : null}
    </View>
  );
}

/** Green "Saved" / amber "3 queued" / red "Offline 2 min": the umpire always knows. */
export function SyncPill({ pending, onPress }: { pending?: number; onPress?: () => void }) {
  const st = useSyncStatus();
  useTick(5000);
  const queued = pending ?? st.pending;
  let tone: 'ok' | 'warn' | 'error' = 'ok';
  let label = 'Synced';
  if (st.connection === 'offline') {
    const secs = st.offlineSinceMs ? Math.round((Date.now() - st.offlineSinceMs) / 1000) : 0;
    tone = secs > 60 ? 'error' : 'warn';
    label = (queued ? `${queued} saved on phone` : 'Offline') + (secs > 60 ? ` · ${Math.round(secs / 60)} min` : '');
  } else if (queued) {
    tone = 'warn';
    label = `Sending ${queued}`;
  } else if (st.connection === 'unknown') {
    label = 'Connecting';
    tone = 'warn';
  }
  const colors = { ok: [C.greenSoft, C.green], warn: [C.amberSoft, C.amber], error: [C.redSoft, C.red] }[tone];
  return (
    <Pressable onPress={onPress} style={[s.pill, { backgroundColor: colors[0] }]} accessibilityLabel={`Sync: ${label}`}>
      <View style={[s.dot, { backgroundColor: colors[1] }]} />
      <Text style={[s.pillText, { color: colors[1] }]}>{label}</Text>
    </Pressable>
  );
}

export interface SheetOption { label: string; detail?: string; onPress: () => void; danger?: boolean; disabled?: boolean }

export function Sheet({ visible, title, options, onClose, children }: {
  visible: boolean; title: string; options?: SheetOption[]; onClose: () => void; children?: ReactNode;
}) {
  const insets = useSafeAreaInsets();
  return (
    <Modal visible={visible} transparent animationType="slide" onRequestClose={onClose}>
      <Pressable style={s.backdrop} onPress={onClose} />
      <View style={[s.sheet, { paddingBottom: insets.bottom + 12 }]}>
        <View style={s.grabber} />
        <Text style={s.sheetTitle}>{title}</Text>
        <ScrollView style={{ maxHeight: 520 }}>
          {children}
          {options?.map(o => (
            <Pressable key={o.label} disabled={o.disabled} onPress={() => { onClose(); o.onPress(); }}
              style={({ pressed }) => [s.option, pressed && { backgroundColor: C.page }, o.disabled && { opacity: 0.4 }]}>
              <Text style={[s.optionText, o.danger && { color: C.red }]}>{o.label}</Text>
              {o.detail ? <Text style={s.optionDetail}>{o.detail}</Text> : null}
            </Pressable>
          ))}
        </ScrollView>
        <Button title="Close" variant="secondary" onPress={onClose} style={{ marginTop: 8 }} />
      </View>
    </Modal>
  );
}

export function Segmented<T extends string | number>({ value, options, onChange }: {
  value: T; options: { value: T; label: string }[]; onChange: (v: T) => void;
}) {
  return (
    <View style={s.segment}>
      {options.map(o => (
        <Pressable key={String(o.value)} onPress={() => onChange(o.value)}
          style={[s.segItem, o.value === value && s.segActive]}>
          <Text style={[s.segText, o.value === value && { color: '#fff' }]}>{o.label}</Text>
        </Pressable>
      ))}
    </View>
  );
}

export const s = StyleSheet.create({
  button: { borderRadius: R.button, borderWidth: 1, paddingVertical: 13, paddingHorizontal: 16, alignItems: 'center', justifyContent: 'center', minHeight: 48 },
  buttonBig: { paddingVertical: 20, minHeight: 64 },
  buttonText: { fontSize: 16, fontWeight: '700' },
  buttonTextBig: { fontSize: 19 },
  buttonSub: { fontSize: 12, marginTop: 2, opacity: 0.8 },
  card: { backgroundColor: C.panel, borderRadius: R.card, borderWidth: 1, borderColor: C.line, padding: 16 },
  label: { fontSize: 13, fontWeight: '700', color: C.inkSoft, marginBottom: 6, textTransform: 'uppercase', letterSpacing: 0.5 },
  input: { backgroundColor: C.panel, borderWidth: 1, borderColor: C.line, borderRadius: 10, paddingHorizontal: 14, paddingVertical: 12, fontSize: 17, color: C.ink },
  hint: { fontSize: 12, color: C.faint, marginTop: 5 },
  banner: { borderLeftWidth: 4, borderRadius: 10, padding: 12, marginBottom: 10 },
  bannerTitle: { fontWeight: '800', fontSize: 15 },
  bannerText: { color: C.ink, marginTop: 3, fontSize: 14, lineHeight: 19 },
  bannerActions: { flexDirection: 'row', gap: 8, marginTop: 10, flexWrap: 'wrap' },
  pill: { flexDirection: 'row', alignItems: 'center', borderRadius: 999, paddingHorizontal: 10, paddingVertical: 5, gap: 6 },
  dot: { width: 8, height: 8, borderRadius: 4 },
  pillText: { fontSize: 13, fontWeight: '700' },
  backdrop: { flex: 1, backgroundColor: 'rgba(15,31,23,0.35)' },
  sheet: { backgroundColor: C.panel, borderTopLeftRadius: 20, borderTopRightRadius: 20, padding: 16 },
  grabber: { alignSelf: 'center', width: 40, height: 4, borderRadius: 2, backgroundColor: C.line, marginBottom: 10 },
  sheetTitle: { fontSize: 18, fontWeight: '800', color: C.ink, marginBottom: 8 },
  option: { paddingVertical: 14, paddingHorizontal: 6, borderBottomWidth: 1, borderBottomColor: C.line },
  optionText: { fontSize: 17, fontWeight: '600', color: C.ink },
  optionDetail: { fontSize: 13, color: C.faint, marginTop: 2 },
  segment: { flexDirection: 'row', backgroundColor: C.page, borderRadius: 10, borderWidth: 1, borderColor: C.line, padding: 3 },
  segItem: { flex: 1, paddingVertical: 10, alignItems: 'center', borderRadius: 8 },
  segActive: { backgroundColor: C.green },
  segText: { fontWeight: '700', color: C.ink, fontSize: 15 },
});
