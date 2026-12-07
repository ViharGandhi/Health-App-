'use client';

import { useEffect, useState, useSyncExternalStore } from 'react';
import { usePathname } from 'next/navigation';
import { announceNewData, api } from '@/lib/api';
import { getSyncActivity, getServerSyncActivity, subscribeSyncActivity } from '@/lib/syncActivity';
import { backfillProgress, changedSince, lastSyncedAt, syncProblem, type SyncStatus } from '@/lib/syncStatus';
import styles from './DynamicSync.module.css';

// While the server is syncing, its status is read this often.
const RUNNING_POLL_MS = 2000;

// The last status seen in this tab, so a navigation does not re-announce data already shown.
let seen: SyncStatus | null = null;

/**
 * Sync state from the backend's sync worker. Opening a page, returning to the tab or navigating reads
 * GET /api/sync/status, which also starts pulse's on-open sync on the server (skipped when the last run finished
 * under 5 minutes ago; the worker syncs every 15 minutes on its own). While a run is going the status is polled
 * and the first backfill's progress is shown; when a run brings new data, open pages reload theirs.
 */
export default function DynamicSync() {
  const pathname = usePathname();
  const requesting = useSyncExternalStore(subscribeSyncActivity, getSyncActivity, getServerSyncActivity);
  const [status, setStatus] = useState<SyncStatus | null>(seen);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    if (new URLSearchParams(window.location.search).get('demo') === 'true') return;
    let active = true;
    let timer: number | undefined;
    const check = async () => {
      if (timer) window.clearTimeout(timer);
      timer = undefined;
      try {
        const next = await api.getSyncStatus();
        if (!active) return;
        if (changedSince(seen, next)) announceNewData();
        seen = next;
        setStatus(next);
        setFailed(false);
        if (next.running) timer = window.setTimeout(() => { void check(); }, RUNNING_POLL_MS);
      } catch {
        if (!active) return;
        setFailed(Boolean(seen?.connected));
        // A failed poll during a run (a network blip in a long backfill) tries again rather than stopping.
        if (seen?.running) timer = window.setTimeout(() => { void check(); }, RUNNING_POLL_MS);
      }
    };
    const returned = () => { if (!document.hidden) void check(); };
    document.addEventListener('visibilitychange', returned);
    window.addEventListener('focus', returned);
    void check();
    return () => {
      active = false;
      if (timer) window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', returned);
      window.removeEventListener('focus', returned);
    };
  }, [pathname]);
  const connected = Boolean(status?.connected);
  const syncing = requesting || Boolean(status?.running);
  const message = failed || (status && syncProblem(status)) ? 'Sync failed. Your saved stats are still available.' : '';
  if (!connected && !message && !syncing) return null;
  const last = status ? lastSyncedAt(status) : null;
  const label = last == null ? 'Not synced yet' : `Last synced: ${new Date(last).toLocaleString([], {
    month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit',
  })}`;
  const progress = status ? backfillProgress(status) : null;
  return <div style={{ margin: '8px 16px', fontSize: 12, color: '#AEB8C1' }}>
    {syncing && <p className={styles.activity} role="status" aria-live="polite">
      <span className={styles.spinner} aria-hidden="true" /> Syncing your data...
      {progress && ` ${progress.done}/${progress.total} days`}
    </p>}
    {connected && <p style={{ margin: 0 }}>{label}</p>}
    {message && <p role="status" style={{ margin: '4px 0 0' }}>{message}</p>}
  </div>;
}
