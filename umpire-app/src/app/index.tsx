import { Stack, useFocusEffect, useRouter } from 'expo-router';
import { useCallback, useEffect, useState } from 'react';
import { Alert, Pressable, RefreshControl, ScrollView, StyleSheet, Text, View } from 'react-native';
import { ApiError, NetworkError } from '../core/api';
import type { LocalMatch, MatchCard } from '../core/store';
import { Banner, Button, SyncPill } from '../ui/components';
import { useAuth, useUmpire } from '../ui/context';
import { setsLine, statusLabel } from '../ui/format';
import { C, R } from '../ui/theme';

export default function Matches() {
  const umpire = useUmpire();
  const { account } = useAuth();
  const router = useRouter();
  const [cards, setCards] = useState<MatchCard[] | null>(null);
  const [local, setLocal] = useState<LocalMatch[]>([]);
  const [pendingBy, setPendingBy] = useState<Record<string, number>>({});
  const [error, setError] = useState('');
  const [refreshing, setRefreshing] = useState(false);
  const [showAll, setShowAll] = useState(false);
  const [opening, setOpening] = useState('');

  const loadLocal = useCallback(async () => {
    const list = (await umpire.store.listMatches()).filter(m => m.state);
    setLocal(list);
    const counts: Record<string, number> = {};
    for (const m of list) counts[m.matchid] = await umpire.store.pendingCount(m.matchid);
    setPendingBy(counts);
  }, [umpire]);

  const loadServer = useCallback(async () => {
    try {
      setCards(await umpire.serverMatches(!showAll));
      setError('');
    } catch (e) {
      setError(e instanceof NetworkError ? 'No connection to the server. Matches on this phone can still be scored.'
        : (e as Error).message);
    }
  }, [umpire, showAll]);

  useFocusEffect(useCallback(() => {
    umpire.sync.activeMatch = null;
    void loadLocal();
    void loadServer();
  }, [umpire, loadLocal, loadServer]));
  useEffect(() => umpire.store.subscribe(() => { void loadLocal(); }), [umpire, loadLocal]);

  const refresh = async () => {
    setRefreshing(true);
    umpire.sync.kick();
    await Promise.all([loadLocal(), loadServer()]);
    setRefreshing(false);
  };

  const open = async (card: MatchCard, opts: { takeover?: boolean; force?: boolean } = {}) => {
    setOpening(card.matchid);
    try {
      const res = await umpire.open(card, opts);
      if (res.kind === 'setup') router.push(`/match/${encodeURIComponent(card.matchid)}/setup`);
      else if (res.kind === 'ready') router.push(`/match/${encodeURIComponent(card.matchid)}`);
      else if (res.kind === 'leased') {
        const referee = ['referee', 'admin'].includes(account?.official.role || '');
        Alert.alert(`${res.holder} is scoring this match`, 'Only one device can score a match at a time.', [
          { text: 'Cancel', style: 'cancel' },
          { text: 'Request takeover', onPress: () => open(card, { takeover: true }) },
          ...(referee ? [{ text: 'Take over now', style: 'destructive' as const, onPress: () => open(card, { force: true }) }] : []),
        ]);
      } else {
        Alert.alert("Can't continue this match here", res.reason);
      }
    } catch (e) {
      Alert.alert('Could not open the match', e instanceof NetworkError
        ? 'No connection to the server. A match must be opened online the first time; after that it can be scored offline.'
        : e instanceof ApiError ? e.message : String(e));
    } finally {
      setOpening('');
    }
  };

  const openLocal = (m: LocalMatch) => router.push(`/match/${encodeURIComponent(m.matchid)}`);

  const signOut = async () => {
    const pending = await umpire.store.pendingCount();
    Alert.alert('Sign out?', pending
      ? `${pending} point${pending === 1 ? ' has' : 's have'} not reached the server yet. They stay on this phone and are sent after the next sign-in.`
      : 'You will need your PIN to sign in again.', [
      { text: 'Cancel', style: 'cancel' },
      { text: 'Sign out', style: 'destructive', onPress: () => umpire.signOut() },
    ]);
  };

  const localIds = new Set(local.map(m => m.matchid));
  const serverCards = (cards || []).filter(c => !localIds.has(c.matchid));

  return (
    <>
      <Stack.Screen options={{ headerRight: () => <SyncPill onPress={() => router.push('/sync')} /> }} />
      <ScrollView contentContainerStyle={st.wrap} refreshControl={<RefreshControl refreshing={refreshing} onRefresh={refresh} tintColor={C.green} />}>
        {error ? <Banner tone="warn" title="Offline">{error}</Banner> : null}

        {local.length ? <Text style={st.section}>On this phone</Text> : null}
        {local.map(m => {
          const pending = pendingBy[m.matchid] || 0;
          return (
            <Pressable key={m.matchid} onPress={() => openLocal(m)} style={({ pressed }) => [st.card, pressed && st.pressed]}>
              <View style={st.row}>
                <Text style={st.court}>{m.card.court || 'Court'}</Text>
                <Text style={[st.badge, m.state?.winner ? st.badgeDone : st.badgeLive]}>{statusLabel(m.state)}</Text>
              </View>
              <Text style={st.players}>{m.card.player1}</Text>
              <Text style={st.players}>{m.card.player2}</Text>
              <Text style={st.score}>{setsLine(m.state)}</Text>
              <View style={st.row}>
                <Text style={st.meta}>{m.card.matchname}</Text>
                {m.blocked ? <Text style={[st.flag, { color: C.red }]}>Needs attention</Text>
                  : pending ? <Text style={[st.flag, { color: C.amber }]}>{pending} not sent yet</Text>
                  : m.agree === false ? <Text style={[st.flag, { color: C.red }]}>Score differs</Text>
                  : <Text style={[st.flag, { color: C.green }]}>On server</Text>}
              </View>
            </Pressable>
          );
        })}

        <View style={[st.row, { marginTop: 14 }]}>
          <Text style={st.section}>{showAll ? 'All matches' : 'Your matches today'}</Text>
          <Pressable onPress={() => setShowAll(v => !v)}><Text style={st.link}>{showAll ? 'Only mine' : 'Show all'}</Text></Pressable>
        </View>
        {cards === null && !error ? <Text style={st.empty}>Loading…</Text> : null}
        {cards !== null && !serverCards.length ? (
          <Text style={st.empty}>{showAll ? 'No other matches in the feed.' : cards.length ? 'No other matches assigned to you today.'
            : 'No matches assigned to you today. Ask the referee to assign your court.'}</Text>
        ) : null}
        {serverCards.map(c => (
          <Pressable key={c.matchid} disabled={!c.can_score || !!opening} onPress={() => open(c)}
            style={({ pressed }) => [st.card, pressed && st.pressed, !c.can_score && { opacity: 0.55 }]}>
            <View style={st.row}>
              <Text style={st.court}>{c.court || 'Court'}{c.schedtime ? ` · ${c.schedtime}` : ''}</Text>
              {c.lease.held && !c.lease.mine ? <Text style={[st.badge, st.badgeWarn]}>{c.lease.holder_name || 'In use'}</Text>
                : c.scoring_active ? <Text style={[st.badge, st.badgeLive]}>Being scored</Text> : null}
            </View>
            <Text style={st.players}>{c.player1}</Text>
            <Text style={st.players}>{c.player2}</Text>
            {c.score ? <Text style={st.score}>{c.score}</Text> : null}
            <Text style={st.meta}>{opening === c.matchid ? 'Opening…' : c.can_score ? `${c.matchname}${c.sport === 'padel' ? ' · Padel' : ''}` : c.reason}</Text>
          </Pressable>
        ))}

        <View style={st.footer}>
          <Text style={st.meta}>Signed in as {account?.official.name} ({account?.official.role}) · {account?.server.replace(/^https?:\/\//, '')}</Text>
          <Button title="Sign out" variant="ghost" onPress={signOut} />
        </View>
      </ScrollView>
    </>
  );
}

const st = StyleSheet.create({
  wrap: { padding: 16, paddingBottom: 40 },
  section: { fontSize: 13, fontWeight: '800', color: C.inkSoft, textTransform: 'uppercase', letterSpacing: 0.6, marginBottom: 8 },
  card: { backgroundColor: C.panel, borderRadius: R.card, borderWidth: 1, borderColor: C.line, padding: 14, marginBottom: 10 },
  pressed: { backgroundColor: C.greenSoft },
  row: { flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between', gap: 8 },
  court: { fontSize: 13, fontWeight: '800', color: C.green, textTransform: 'uppercase', letterSpacing: 0.5 },
  players: { fontSize: 17, fontWeight: '700', color: C.ink, marginTop: 4 },
  score: { fontSize: 16, fontWeight: '700', color: C.inkSoft, marginTop: 6, fontVariant: ['tabular-nums'] },
  meta: { fontSize: 13, color: C.faint, marginTop: 6, flexShrink: 1 },
  flag: { fontSize: 13, fontWeight: '700', marginTop: 6 },
  badge: { fontSize: 12, fontWeight: '800', paddingHorizontal: 8, paddingVertical: 3, borderRadius: 999, overflow: 'hidden' },
  badgeLive: { backgroundColor: C.ballSoft, color: C.ink },
  badgeDone: { backgroundColor: C.greenSoft, color: C.green },
  badgeWarn: { backgroundColor: C.amberSoft, color: C.amber },
  link: { color: C.green, fontWeight: '700', marginBottom: 8 },
  empty: { color: C.faint, fontSize: 15, marginVertical: 10 },
  footer: { marginTop: 24, alignItems: 'center' },
});
