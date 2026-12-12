import NetInfo from '@react-native-community/netinfo';
import { createContext, ReactNode, useContext, useEffect, useState } from 'react';
import { ActivityIndicator, AppState, View } from 'react-native';
import type { LocalMatch } from '../core/store';
import type { SyncStatus } from '../core/sync';
import { Umpire } from '../core/umpire';
import { createExpoPlatform } from '../platform/expo';
import { C } from './theme';

interface Ctx { umpire: Umpire; authVersion: number }
const UmpireContext = createContext<Ctx | null>(null);

export function UmpireProvider({ children }: { children: ReactNode }) {
  const [umpire, setUmpire] = useState<Umpire | null>(null);
  const [authVersion, setAuthVersion] = useState(0);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      const u = new Umpire(await createExpoPlatform());
      await u.boot();
      u.onAuthChange(() => setAuthVersion(v => v + 1));
      if (!cancelled) setUmpire(u);
    })();
    return () => { cancelled = true; };
  }, []);

  useEffect(() => {
    if (!umpire) return;
    // Send queued points the moment the connection comes back, or the app returns to the front
    const unNet = NetInfo.addEventListener(s => { if (s.isConnected) umpire.sync.kick(); });
    const sub = AppState.addEventListener('change', s => { if (s === 'active') umpire.sync.kick(); });
    return () => { unNet(); sub.remove(); };
  }, [umpire]);

  if (!umpire) {
    return (
      <View style={{ flex: 1, alignItems: 'center', justifyContent: 'center', backgroundColor: C.page }}>
        <ActivityIndicator color={C.green} size="large" />
      </View>
    );
  }
  return <UmpireContext.Provider value={{ umpire, authVersion }}>{children}</UmpireContext.Provider>;
}

export function useUmpire() {
  const ctx = useContext(UmpireContext);
  if (!ctx) throw new Error('useUmpire outside UmpireProvider');
  return ctx.umpire;
}
export function useAuth() {
  const ctx = useContext(UmpireContext)!;
  return { signedIn: ctx.umpire.signedIn, account: ctx.umpire.account, reason: ctx.umpire.signedOutReason, version: ctx.authVersion };
}

/** The match as stored on the device; re-renders on every change. */
export function useLocalMatch(matchid: string) {
  const umpire = useUmpire();
  const [match, setMatch] = useState<LocalMatch | null>(null);
  const [pending, setPending] = useState(0);
  useEffect(() => {
    let live = true;
    const load = async () => {
      const [m, n] = await Promise.all([umpire.store.getMatch(matchid), umpire.store.pendingCount(matchid)]);
      if (live) { setMatch(m); setPending(n); }
    };
    void load();
    const unsub = umpire.store.subscribe(id => { if (id === null || id === matchid) void load(); });
    return () => { live = false; unsub(); };
  }, [umpire, matchid]);
  return { match, pending, setMatch };
}

export function useSyncStatus(): SyncStatus {
  const umpire = useUmpire();
  const [s, setS] = useState(umpire.sync.status);
  useEffect(() => umpire.sync.subscribe(setS), [umpire]);
  return s;
}

/** Re-render every `ms` (for "offline 2 min" style labels). */
export function useTick(ms: number) {
  const [, set] = useState(0);
  useEffect(() => {
    const t = setInterval(() => set(x => x + 1), ms);
    return () => clearInterval(t);
  }, [ms]);
}
