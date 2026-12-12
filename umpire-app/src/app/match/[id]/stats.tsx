import { useLocalSearchParams } from 'expo-router';
import { useEffect, useState } from 'react';
import { defaultPrefs, MatchPrefs, colourOf, prefsKey } from '../../../ui/matchview';
import { StatsPanel } from '../../../ui/StatsPanel';
import { useLocalMatch, useUmpire } from '../../../ui/context';
import { shortName } from '../../../ui/format';

export default function Stats() {
  const { id } = useLocalSearchParams<{ id: string }>();
  const umpire = useUmpire();
  const { match } = useLocalMatch(String(id));
  const [prefs, setPrefs] = useState<MatchPrefs | null>(null);
  useEffect(() => { void umpire.store.getKv<MatchPrefs>(prefsKey(String(id))).then(setPrefs); }, [umpire, id]);
  if (!match?.state) return null;
  const p = prefs || defaultPrefs(match.padel);
  return <StatsPanel state={match.state} names={[shortName(match.card.player1), shortName(match.card.player2)]}
    colours={[colourOf(p.colours[0]).hex, colourOf(p.colours[1]).hex]} />;
}
