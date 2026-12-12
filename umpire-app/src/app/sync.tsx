import { useCallback, useEffect, useState } from 'react';
import { ScrollView, StyleSheet, Text, View } from 'react-native';
import type { LocalEvent, LocalMatch } from '../core/store';
import { Button, Card } from '../ui/components';
import { useAuth, useSyncStatus, useTick, useUmpire } from '../ui/context';
import { ago } from '../ui/format';
import { C } from '../ui/theme';

/** What is on the phone, what the server has confirmed, and the receipt for each action. */
export default function SyncScreen() {
  const umpire = useUmpire();
  const { account } = useAuth();
  const status = useSyncStatus();
  useTick(3000);
  const [matches, setMatches] = useState<{ m: LocalMatch; events: LocalEvent[] }[]>([]);

  const load = useCallback(async () => {
    const list = (await umpire.store.listMatches(true)).filter(m => m.state);
    setMatches(await Promise.all(list.map(async m => ({ m, events: await umpire.store.events(m.matchid) }))));
  }, [umpire]);
  useEffect(() => {
    void load();
    return umpire.store.subscribe(() => { void load(); });
  }, [umpire, load]);

  const conn = status.connection === 'online' ? 'Connected' : status.connection === 'offline'
    ? `Offline since ${ago(status.offlineSinceMs)}` : 'Connecting';
  return (
    <ScrollView contentContainerStyle={{ padding: 16, paddingBottom: 40, gap: 12 }}>
      <Card>
        <Line k="Server" v={account?.server.replace(/^https?:\/\//, '') || '–'} />
        <Line k="Connection" v={conn} tone={status.connection === 'online' ? C.green : C.amber} />
        <Line k="Waiting to send" v={String(status.pending)} tone={status.pending ? C.amber : C.green} />
        <Line k="Last answer from server" v={ago(status.lastOkMs)} />
        <Line k="Clock difference" v={Math.abs(umpire.api.clockOffsetMs) < 500 ? 'In step' : `${(umpire.api.clockOffsetMs / 1000).toFixed(1)} s`} />
        <Line k="Device" v={`${account?.deviceId || ''}`} />
        {status.message ? <Text style={st.msg}>{status.message}</Text> : null}
        <Button title="Send now" onPress={() => umpire.sync.kick()} style={{ marginTop: 10 }} />
      </Card>
      <Text style={st.note}>
        Every action is saved on this phone first, numbered, timestamped and signed with this phone's key.
        The server's receipt (its sequence number and audit hash) is stored against each one.
      </Text>
      {matches.map(({ m, events }) => {
        const sent = events.filter(e => e.sent).length;
        return (
          <Card key={m.matchid}>
            <Text style={st.title}>{m.card.court} · {m.card.player1} v {m.card.player2}</Text>
            <Line k="Actions on phone" v={String(events.length)} />
            <Line k="Confirmed by server" v={`${sent}`} tone={sent === events.length ? C.green : C.amber} />
            <Line k="Score check" v={m.agree === null ? 'Not checked yet' : m.agree ? 'Matches the server' : 'Differs from the server'}
              tone={m.agree === false ? C.red : m.agree ? C.green : C.faint} />
            {m.blocked ? <Line k="Refused" v={m.blocked.error} tone={C.red} /> : null}
            <Line k="Last sync" v={ago(m.lastSyncMs)} />
            <View style={st.log}>
              {events.slice(-8).reverse().map(e => (
                <Text key={e.id} style={st.ev}>
                  #{e.seq} {e.type}{e.data.side ? ` → ${e.data.side}` : ''} · {new Date(e.at).toLocaleTimeString('en-GB')} ·{' '}
                  {e.sent ? <Text style={{ color: C.green }}>server #{e.srv_seq ?? '✓'} {e.srv_hash ? e.srv_hash.slice(0, 8) : ''}</Text>
                    : <Text style={{ color: C.amber }}>waiting</Text>}
                </Text>
              ))}
            </View>
            {m.archived ? null : m.state?.winner && m.state.confirmed && !events.some(e => !e.sent) ? (
              <Button title="Remove from list" variant="ghost" onPress={() => umpire.store.archive(m.matchid)} />
            ) : null}
          </Card>
        );
      })}
    </ScrollView>
  );
}

function Line({ k, v, tone }: { k: string; v: string; tone?: string }) {
  return (
    <View style={st.line}>
      <Text style={st.k}>{k}</Text>
      <Text style={[st.v, tone ? { color: tone } : null]} numberOfLines={2}>{v}</Text>
    </View>
  );
}

const st = StyleSheet.create({
  line: { flexDirection: 'row', justifyContent: 'space-between', paddingVertical: 5, gap: 12 },
  k: { color: C.inkSoft, fontSize: 14 },
  v: { color: C.ink, fontSize: 14, fontWeight: '700', flexShrink: 1, textAlign: 'right' },
  msg: { color: C.amber, marginTop: 6, fontSize: 13 },
  note: { color: C.faint, fontSize: 13, lineHeight: 18 },
  title: { fontSize: 15, fontWeight: '800', color: C.ink, marginBottom: 6 },
  log: { marginTop: 8, borderTopWidth: 1, borderTopColor: C.line, paddingTop: 8 },
  ev: { fontSize: 12, color: C.inkSoft, fontVariant: ['tabular-nums'], marginBottom: 3 },
});
