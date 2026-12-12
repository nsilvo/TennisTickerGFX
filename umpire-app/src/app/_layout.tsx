import { Stack, useRouter, useSegments } from 'expo-router';
import { StatusBar } from 'expo-status-bar';
import { useEffect } from 'react';
import { SafeAreaProvider } from 'react-native-safe-area-context';
import { UmpireProvider, useAuth } from '../ui/context';
import { C } from '../ui/theme';

function AuthGate() {
  const { signedIn, version } = useAuth();
  const segments = useSegments();
  const router = useRouter();
  useEffect(() => {
    const onAuthScreen = segments[0] === 'signin' || segments[0] === 'scan';
    if (!signedIn && !onAuthScreen) router.replace('/signin');
    if (signedIn && segments[0] === 'signin') router.replace('/');
  }, [signedIn, version, segments, router]);
  return null;
}

export default function RootLayout() {
  return (
    <SafeAreaProvider>
      <UmpireProvider>
        <StatusBar style="dark" />
        <AuthGate />
        <Stack
          screenOptions={{
            headerStyle: { backgroundColor: C.panel },
            headerTintColor: C.green,
            headerTitleStyle: { color: C.ink, fontWeight: '800' },
            contentStyle: { backgroundColor: C.page },
            headerShadowVisible: false,
          }}>
          <Stack.Screen name="index" options={{ title: 'Matches' }} />
          <Stack.Screen name="signin" options={{ title: 'Sign in', headerBackVisible: false }} />
          <Stack.Screen name="scan" options={{ title: 'Scan QR code', presentation: 'modal' }} />
          <Stack.Screen name="sync" options={{ title: 'Sync & audit' }} />
          <Stack.Screen name="match/[id]/index" options={{ title: 'Scoring' }} />
          <Stack.Screen name="match/[id]/setup" options={{ title: 'Match setup' }} />
          <Stack.Screen name="match/[id]/stats" options={{ title: 'Statistics' }} />
        </Stack>
      </UmpireProvider>
    </SafeAreaProvider>
  );
}
