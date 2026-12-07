/**
 * Phase 6 features (ported from pulse): Sleep Planner, Recovery forecast, Energy Bank, fitness level, weekly and
 * monthly reports, the behaviour journal and Web Push alerts. Signed out (or `demo`), the backend answers with
 * synthetic data and never reads stored data.
 */
import { inputApi, readApi } from './api';

export interface PlannerPlan { share: number; sleep_min: number; in_bed_min: number; bedtime_min: number }
export interface SleepPlanner {
  is_mock: boolean; date: string; state: 'ready' | 'calibrating'; need_min: number; nights_left?: number;
  parts: { baseline_min: number; strain_min: number; debt_min: number; nap_min: number };
  wake_min?: number; weekend?: boolean; efficiency?: number; nights?: number; plans?: PlannerPlan[];
}

export interface RecoveryForecast {
  is_mock: boolean; state: 'ready' | 'building'; scored_days: number; required_days: number;
  reason?: 'no_recovery_today' | 'not_enough_days'; for_day?: string; charge?: number; band?: number; low?: number;
  high?: number; baseline?: number; planned_sleep_hours?: number; need_hours?: number; confidence?: 'solid' | 'building';
}

export interface EnergyDrain { label: string; kind: string; start: number; end: number; amount: number }
export interface EnergyBank {
  is_mock: boolean; date: string; timezone: string; state: 'ready' | 'unavailable'; reason?: 'no_recovery' | 'no_sleep';
  value?: number; start_level?: number; wake?: number; until?: number; start?: number; charged?: number; drained?: number;
  top_drains?: EnergyDrain[]; naps?: [number, number][]; curve?: (number | null)[];
  inputs?: { recovery: number; sleep_performance: number; resting_hr: number; max_hr: number | null; load_available: boolean };
}

export interface Fitness {
  is_mock: boolean; state: 'ready' | 'needs_profile' | 'no_data'; vo2max?: number; source?: 'run' | 'daily';
  source_day?: string | null; percentile?: number; category?: 'poor' | 'fair' | 'good' | 'excellent' | 'superior';
  reference_vo2max?: number; estimate?: boolean; needs?: string[];
}

export interface BodyProfile { sex: 'female' | 'male' | null; weight_kg: number | null }

export interface Behaviour { tag: string; label: string; question: string; section: string }
export interface JournalDay {
  is_mock?: boolean; day: string; today: string; behaviours: Behaviour[]; entries: Record<string, boolean>; done: boolean;
  strip: { day: string; done: boolean }[]; history: { day: string; yes: string[] }[];
  teaser?: { ready: boolean; text: string };
}
export type ImpactMetric = 'recovery' | 'hrv_z' | 'sleep_perf';
export interface JournalInsights {
  is_mock: boolean; metric: ImpactMetric; unit: '%' | 'SD';
  items: { key: string; label: string; delta: number; effect: 'positive' | 'negative' | 'none'; yes: number; no: number; ci: [number, number] }[];
  needs_more: { key: string; label: string; yes: number; no: number }[];
}

export interface ReportSummary { period: string; start: string; end: string; partial: boolean; recovery: number | null; strain: number | null; sleep_perf: number | null }
export interface ReportArchive { is_mock: boolean; weeks: ReportSummary[]; months: ReportSummary[] }
export interface ReportStat { key: string; label: string; value: number | null; unit: string | null; average: number | null; direction: 'up' | 'down' | 'neutral' }
export interface ReportView {
  is_mock: boolean; period: string; kind: 'week' | 'month'; start: string; end: string; partial: boolean;
  prev: string | null; next: string | null;
  dials: { key: string; label: string; value: number | null; delta: number | null }[];
  insight: string | null; bands: { green: number; yellow: number; red: number } | null; averages: ReportStat[];
  training_balance: { status: string; word: string; acwr: number; line: string } | null;
  top_impacts: { key: string; label: string; delta: number; effect: string; yes: number; no: number; ci: [number, number] }[];
  best_worst: { label: string; day: string; recovery: number; strain: number | null }[] | null;
}

export const features = {
  getSleepPlanner: (demo = false) => readApi<SleepPlanner>(`/api/sleep/planner?demo=${demo}`),
  getRecoveryForecast: (demo = false) => readApi<RecoveryForecast>(`/api/recovery/forecast?demo=${demo}`),
  getEnergyBank: (demo = false) => readApi<EnergyBank>(`/api/energy-bank?demo=${demo}`),
  getFitness: (demo = false) => readApi<Fitness>(`/api/fitness?demo=${demo}`),
  getBodyProfile: () => inputApi<BodyProfile>('GET', '/api/profile/body'),
  saveBodyProfile: (body: BodyProfile) => inputApi<BodyProfile>('PUT', '/api/profile/body', body),
  getJournal: (day?: string, demo = false) =>
    inputApi<JournalDay>('GET', `/api/journal?${new URLSearchParams({ demo: String(demo), ...(day ? { day } : {}) })}`),
  saveJournal: (day: string, tag: string, value: boolean | null) =>
    inputApi<JournalDay>('PUT', '/api/journal', { day, tag, value }),
  getJournalInsights: (metric: ImpactMetric = 'recovery', demo = false) =>
    inputApi<JournalInsights>('GET', `/api/journal/insights?metric=${metric}&demo=${demo}`),
  getReports: (demo = false) => readApi<ReportArchive>(`/api/reports?demo=${demo}`),
  getReport: (period: string, demo = false) => readApi<ReportView>(`/api/reports/${encodeURIComponent(period)}?demo=${demo}`),
};

// --- Web Push ---------------------------------------------------------------------------------------

export function pushSupported(): boolean {
  return typeof window !== 'undefined' && 'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window;
}

function keyBytes(base64url: string): Uint8Array<ArrayBuffer> {
  const base64 = (base64url + '='.repeat((4 - (base64url.length % 4)) % 4)).replace(/-/g, '+').replace(/_/g, '/');
  const raw = window.atob(base64);
  const bytes = new Uint8Array(new ArrayBuffer(raw.length));
  for (let i = 0; i < raw.length; i++) bytes[i] = raw.charCodeAt(i);
  return bytes;
}

async function registration(): Promise<ServiceWorkerRegistration> {
  await navigator.serviceWorker.register('/sw.js', { scope: '/', updateViaCache: 'none' });
  return navigator.serviceWorker.ready;
}

function serverCopy(subscription: PushSubscription) {
  const json = subscription.toJSON();
  return { endpoint: subscription.endpoint, keys: { p256dh: json.keys?.p256dh ?? '', auth: json.keys?.auth ?? '' } };
}

/** This browser's subscription, re-sent to the server so a dropped copy is restored; null when not subscribed. */
export async function currentPush(): Promise<PushSubscription | null> {
  if (!pushSupported()) return null;
  const existing = await navigator.serviceWorker.getRegistration('/');
  const subscription = existing ? await existing.pushManager.getSubscription() : null;
  if (subscription) await inputApi('PUT', '/api/push/subscription', serverCopy(subscription));
  return subscription;
}

/** Asks for permission, subscribes this browser and saves it to the account. */
export async function enablePush(): Promise<PushSubscription> {
  if (!pushSupported()) throw new Error('This browser does not support notifications.');
  const permission = await Notification.requestPermission();
  if (permission !== 'granted') throw new Error('Notifications are blocked for this site. Allow them in your browser settings.');
  const { public_key } = await readApi<{ public_key: string }>('/api/push/public-key');
  const reg = await registration();
  const subscription = await reg.pushManager.getSubscription()
    ?? await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: keyBytes(public_key) });
  await inputApi('PUT', '/api/push/subscription', serverCopy(subscription));
  return subscription;
}

/** Removes this browser's subscription from the account and the browser. */
export async function disablePush(subscription: PushSubscription): Promise<void> {
  await inputApi('DELETE', '/api/push/subscription', { endpoint: subscription.endpoint });
  await subscription.unsubscribe();
}
