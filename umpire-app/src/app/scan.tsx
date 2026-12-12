import { CameraView, useCameraPermissions } from 'expo-camera';
import { useRouter } from 'expo-router';
import { useRef } from 'react';
import { StyleSheet, Text, View } from 'react-native';
import { Button } from '../ui/components';
import { C } from '../ui/theme';

export default function Scan() {
  const [permission, requestPermission] = useCameraPermissions();
  const router = useRouter();
  const done = useRef(false);

  if (!permission) return <View style={{ flex: 1, backgroundColor: '#000' }} />;
  if (!permission.granted) {
    return (
      <View style={st.center}>
        <Text style={st.text}>The camera is used only to read the enrolment QR code.</Text>
        <Button title="Allow camera" onPress={requestPermission} />
        <Button title="Enter the code instead" variant="ghost" onPress={() => router.back()} />
      </View>
    );
  }
  return (
    <View style={{ flex: 1, backgroundColor: '#000' }}>
      <CameraView
        style={StyleSheet.absoluteFill}
        facing="back"
        barcodeScannerSettings={{ barcodeTypes: ['qr'] }}
        onBarcodeScanned={({ data }) => {
          if (done.current) return;
          done.current = true;
          router.navigate({ pathname: '/signin', params: { link: data } });
        }}
      />
      <View style={st.frame} pointerEvents="none" />
      <Text style={st.caption}>Point the camera at the QR code on the referee's screen</Text>
    </View>
  );
}

const st = StyleSheet.create({
  center: { flex: 1, alignItems: 'center', justifyContent: 'center', padding: 24, gap: 12, backgroundColor: C.page },
  text: { fontSize: 16, color: C.ink, textAlign: 'center', marginBottom: 8 },
  frame: { position: 'absolute', top: '25%', left: '15%', right: '15%', aspectRatio: 1, borderWidth: 3, borderColor: C.ball, borderRadius: 18 },
  caption: { position: 'absolute', bottom: 60, left: 20, right: 20, textAlign: 'center', color: '#fff', fontSize: 16, fontWeight: '600' },
});
