/** GET /api/sync/status: the server's sync state for the signed-in account (backend/sync/api.py). */
export interface SyncTypeStatus {
  type: string;
  synced_through: string | null;
  backfill_days_done: number | null;
  backfill_days_total: number | null;
  last_attempt_at: string | null;
  last_success_at: string | null;
  last_error: string | null;
}

export interface SyncStatus {
  enabled: boolean;
  connected: boolean;
  revoked: boolean;
  missing_scopes: string[];
  types: SyncTypeStatus[];
  running: boolean;
  /** Worker times are epoch milliseconds; per-type times are ISO strings. */
  last_run_at: number | null;
  last_success_at: number | null;
  last_error: string | null;
  last_changed_at?: number | null;
}

/**
 * The first backfill's progress (days done of days to fetch), or null when nothing is backfilling. The server
 * reports each data type once its job starts, so this is the incomplete type with the longest backfill (180 days;
 * heart rate dominates the time), the slowest of those: a steady "N/180 days" rather than a short type's count.
 */
export function backfillProgress(status: SyncStatus): { done: number; total: number } | null {
  let shown: { done: number; total: number } | null = null;
  for (const item of status.types) {
    const total = item.backfill_days_total ?? 0;
    const done = item.backfill_days_done ?? 0;
    if (total <= 0 || done >= total) continue;
    if (!shown || total > shown.total || (total === shown.total && done < shown.done)) shown = { done, total };
  }
  return shown;
}

/** Epoch ms of the newest successful sync, from the worker or any data type; null if none yet. */
export function lastSyncedAt(status: SyncStatus): number | null {
  const times = status.types.map(item => item.last_success_at ? Date.parse(item.last_success_at) : NaN);
  if (status.last_success_at != null) times.push(status.last_success_at);
  const valid = times.filter(Number.isFinite);
  return valid.length ? Math.max(...valid) : null;
}

/** Whether a sync finished with new data since `previous` was seen (pages then reload their data). */
export function changedSince(previous: SyncStatus | null, current: SyncStatus): boolean {
  const before = previous?.last_changed_at ?? null;
  const now = current.last_changed_at ?? null;
  return now != null && (before == null ? previous != null : now > before);
}

/** A sync problem worth telling the user about: the run's own error, or a lost grant. */
export function syncProblem(status: SyncStatus): boolean {
  return status.enabled && (status.revoked || (!status.running && status.last_error != null));
}
