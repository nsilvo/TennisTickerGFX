import { useLocalSearchParams, useRouter } from 'expo-router';
import { useEffect, useState } from 'react';
import { KeyboardAvoidingView, Platform, ScrollView, StyleSheet, Text, View } from 'react-native';
import { ApiError, NetworkError, parseEnrolLink } from '../core/api';
import { Banner, Button, Card, Field, Segmented } from '../ui/components';
import { useAuth, useUmpire } from '../ui/context';
import { C } from '../ui/theme';

const PIN_LENGTH = 6;

export default function SignIn() {
  const umpire = useUmpire();
  const { reason } = useAuth();
  const router = useRouter();
  const params = useLocalSearchParams<{ link?: string }>();
  const [mode, setMode] = useState<'enrol' | 'login'>('enrol');
  const [server, setServer] = useState('');
  const [code, setCode] = useState('');
  const [username, setUsername] = useState('');
  const [pin, setPin] = useState('');
  const [pin2, setPin2] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [pending, setPending] = useState(0);

  useEffect(() => {
    (async () => {
      const last = await umpire.store.getKv<{ server: string; username: string }>('last_sign_in');
      if (last) {
        setServer(last.server.replace(/^https:\/\//, ''));
        setUsername(last.username);
        setMode('login');
      }
      setPending(await umpire.store.pendingCount());
    })();
  }, [umpire]);

  // Back from the QR scanner with an enrolment link
  useEffect(() => {
    const link = params.link ? parseEnrolLink(String(params.link)) : null;
    if (link) {
      setMode('enrol');
      setServer(link.server.replace(/^https:\/\//, ''));
      setCode(link.code);
      setError('');
    } else if (params.link) {
      setError("That QR code isn't an enrolment code from the scores server.");
    }
  }, [params.link]);

  const submit = async () => {
    setError('');
    if (!server.trim()) return setError('Enter the scores server address.');
    if (pin.length !== PIN_LENGTH) return setError(`Your PIN is ${PIN_LENGTH} digits.`);
    if (mode === 'enrol' && pin !== pin2) return setError("The two PINs don't match.");
    setBusy(true);
    try {
      if (mode === 'enrol') await umpire.enrol(server, code, pin);
      else await umpire.login(server, username, pin);
      const acct = umpire.account!;
      await umpire.store.setKv('last_sign_in', { server: acct.server, username: acct.official.username });
      router.replace('/');
    } catch (e) {
      if (e instanceof NetworkError) setError("Can't reach the server. Check the address and that the phone has a connection.");
      else if (e instanceof ApiError) setError(e.message);
      else setError(String((e as Error).message || e));
    } finally {
      setBusy(false);
      setPin('');
      setPin2('');
    }
  };

  return (
    <KeyboardAvoidingView style={{ flex: 1 }} behavior={Platform.OS === 'ios' ? 'padding' : undefined}>
      <ScrollView contentContainerStyle={st.wrap} keyboardShouldPersistTaps="handled">
        <View style={st.brand}>
          <View style={st.ball} />
          <Text style={st.title}>Umpire scoring</Text>
          <Text style={st.sub}>Scores are kept on this phone and sent to the server as soon as it can be reached.</Text>
        </View>

        {reason ? (
          <Banner tone="warn" title="Signed out">
            {reason}{pending ? ` ${pending} unsent point${pending === 1 ? '' : 's'} are safe on this phone and will be sent after you sign in.` : ''}
          </Banner>
        ) : null}
        {error ? <Banner tone="error" title="Couldn't sign in">{error}</Banner> : null}

        <Card>
          <Segmented value={mode} onChange={v => { setMode(v); setError(''); }}
            options={[{ value: 'enrol', label: 'First time' }, { value: 'login', label: 'Sign in' }]} />
          <View style={{ height: 16 }} />
          {mode === 'enrol' ? (
            <>
              <Button title="Scan enrolment QR code" variant="ball" onPress={() => router.push('/scan')} />
              <Text style={st.or}>or enter the details</Text>
            </>
          ) : null}
          <Field label="Scores server" value={server} onChangeText={setServer} placeholder="scores.example.com"
            autoCapitalize="none" keyboardType="url" />
          {mode === 'enrol' ? (
            <Field label="Enrolment code" value={code} onChangeText={t => setCode(t.toUpperCase())} placeholder="ABCD-2345"
              autoCapitalize="characters" hint="From the referee or tournament office. Single use." />
          ) : (
            <Field label="Username" value={username} onChangeText={setUsername} autoCapitalize="none" />
          )}
          <Field label={mode === 'enrol' ? `Choose a ${PIN_LENGTH}-digit PIN` : 'PIN'} value={pin}
            onChangeText={t => setPin(t.replace(/\D/g, '').slice(0, PIN_LENGTH))} keyboardType="number-pad" secureTextEntry
            maxLength={PIN_LENGTH} />
          {mode === 'enrol' ? (
            <Field label="PIN again" value={pin2} onChangeText={t => setPin2(t.replace(/\D/g, '').slice(0, PIN_LENGTH))}
              keyboardType="number-pad" secureTextEntry maxLength={PIN_LENGTH} />
          ) : null}
          <Button title={busy ? 'Signing in…' : mode === 'enrol' ? 'Set PIN and sign in' : 'Sign in'} onPress={submit} disabled={busy} big />
        </Card>
      </ScrollView>
    </KeyboardAvoidingView>
  );
}

const st = StyleSheet.create({
  wrap: { padding: 20, paddingBottom: 60 },
  brand: { alignItems: 'center', marginVertical: 18 },
  ball: { width: 44, height: 44, borderRadius: 22, backgroundColor: C.ball, borderWidth: 3, borderColor: C.green, marginBottom: 10 },
  title: { fontSize: 26, fontWeight: '800', color: C.ink },
  sub: { color: C.inkSoft, textAlign: 'center', marginTop: 6, fontSize: 14, lineHeight: 20, maxWidth: 340 },
  or: { textAlign: 'center', color: C.faint, marginVertical: 12, fontSize: 13 },
});
