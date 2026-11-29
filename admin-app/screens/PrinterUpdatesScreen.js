import React, { useCallback, useEffect, useState } from 'react';
import { View, Text, FlatList, TouchableOpacity, ActivityIndicator, RefreshControl, Alert, StyleSheet } from 'react-native';
import { useFocusEffect } from '@react-navigation/native';
import { adminApi } from '../api/admin';

// Super admin: update the software on every printer (each Pi pulls from GitHub, tests, restarts when idle).
const RUNNING = ['requested', 'updating', 'restarting'];
const LABEL = {
  requested: ['#fbbf24', 'Waiting for the printer'],
  updating: ['#fbbf24', 'Updating…'],
  restarting: ['#fbbf24', 'Restarting…'],
  done: ['#3ddc84', 'Updated'],
  up_to_date: ['#3ddc84', 'Up to date'],
  failed: ['#ff5f6d', 'Failed'],
};

export default function PrinterUpdatesScreen() {
  const [rows, setRows] = useState(null);
  const [error, setError] = useState(null);
  const [busy, setBusy] = useState(false);
  const [refreshing, setRefreshing] = useState(false);

  const load = useCallback(async () => {
    try {
      setError(null);
      setRows(await adminApi.printerUpdates());
    } catch (e) {
      setError(e.message);
    }
  }, []);

  useFocusEffect(useCallback(() => { load(); }, [load]));

  const running = (rows || []).some((r) => RUNNING.includes(r.status));
  useEffect(() => {
    if (!running) return;
    const t = setInterval(load, 5000); // live progress while printers are updating
    return () => clearInterval(t);
  }, [running, load]);

  const request = async (ids) => {
    setBusy(true);
    try {
      const { requested } = await adminApi.requestPrinterUpdate(ids);
      if (!requested) Alert.alert('Already updating', 'These printers already have an update running.');
      await load();
    } catch (e) {
      Alert.alert('Could not start the update', e.message);
    } finally {
      setBusy(false);
    }
  };

  const updateAll = () =>
    Alert.alert(
      'Update all printers?',
      'Each printer downloads the latest version from GitHub, tests it, and restarts as soon as it is not printing. A printer whose test fails keeps its current version.',
      [{ text: 'Cancel', style: 'cancel' }, { text: 'Update all', onPress: () => request(null) }],
    );

  const renderItem = ({ item: r }) => {
    const [color, label] = LABEL[r.status] || ['#8a97a5', 'Not updated from the app yet'];
    return (
      <View style={styles.card}>
        <View style={styles.head}>
          <Text style={styles.name}>{r.name || r.printer_id.slice(0, 8)}</Text>
          <Text style={[styles.tag, { color }]}>{label}</Text>
        </View>
        {!!r.institute && <Text style={styles.muted}>{r.institute}</Text>}
        <Text style={styles.muted}>
          {r.online ? 'Online' : 'Offline — updates when it comes back'} · version {r.code_version || 'unknown'}
        </Text>
        {!!r.message && r.status !== 'done' && <Text style={styles.muted}>{r.message}</Text>}
        {r.status === 'failed' && (
          <TouchableOpacity onPress={() => request([r.printer_id])} disabled={busy}>
            <Text style={styles.link}>Try again on this printer</Text>
          </TouchableOpacity>
        )}
      </View>
    );
  };

  if (error) return <Text style={styles.error}>{error}</Text>;
  return (
    <FlatList
      data={rows || []}
      keyExtractor={(r) => String(r.printer_id)}
      renderItem={renderItem}
      contentContainerStyle={{ padding: 16, gap: 12 }}
      ListHeaderComponent={
        <TouchableOpacity style={[styles.primary, (busy || running) && { opacity: 0.5 }]} disabled={busy || running} onPress={updateAll}>
          {busy ? <ActivityIndicator color="#041019" /> : <Text style={styles.primaryText}>{running ? 'Updating printers…' : 'Update all printers'}</Text>}
        </TouchableOpacity>
      }
      ListEmptyComponent={rows ? <Text style={styles.muted}>No printers yet.</Text> : <ActivityIndicator style={{ marginTop: 30 }} color="#36d1dc" />}
      refreshControl={<RefreshControl refreshing={refreshing} tintColor="#36d1dc" onRefresh={async () => { setRefreshing(true); await load(); setRefreshing(false); }} />}
    />
  );
}

const styles = StyleSheet.create({
  primary: { backgroundColor: '#36d1dc', borderRadius: 10, padding: 14, alignItems: 'center', marginBottom: 4 },
  primaryText: { color: '#041019', fontWeight: '700' },
  card: { backgroundColor: '#131a21', borderRadius: 12, padding: 14, borderWidth: 1, borderColor: '#1f2933', gap: 4 },
  head: { flexDirection: 'row', alignItems: 'center', gap: 8 },
  name: { color: '#fff', fontWeight: '700', fontSize: 16, flex: 1 },
  tag: { fontWeight: '700', fontSize: 12 },
  muted: { color: '#8a97a5', fontSize: 12 },
  link: { color: '#36d1dc', fontWeight: '600', fontSize: 13, marginTop: 4 },
  error: { color: '#ff5f6d', padding: 20 },
});
