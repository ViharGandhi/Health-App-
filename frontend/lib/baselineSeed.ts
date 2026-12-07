/** The one-time Fitbit baseline seed (backend/baseline_seed.py): types and form parsing. */

export type SeedMetric = 'hrv' | 'rhr' | 'respiratory_rate';
export type SeedRanges = Partial<Record<SeedMetric, { low: number; high: number }>>;

export type BaselineSeed = {
  saved: boolean;
  locked: boolean;
  entered_at: string | null;
  window: { start: string; end: string; days: number };
  own_nights: Record<SeedMetric, number>;
  metrics: Record<SeedMetric, {
    unit: string;
    limits: [number, number];
    low: number | null;
    high: number | null;
    reference: { center: number; spread: number; scale: 'ln' | 'linear' } | null;
    pseudo_nights: number;
    first_own_day: string | null;
    method_offset?: number | null;
    method_pairs?: number;
  }>;
  notes: string;
};

export const SEED_FIELDS: { metric: SeedMetric; label: string; unit: string; limits: [number, number]; step: string }[] = [
  { metric: 'hrv', label: 'Heart rate variability', unit: 'ms', limits: [5, 250], step: '1' },
  { metric: 'rhr', label: 'Resting heart rate', unit: 'bpm', limits: [30, 120], step: '1' },
  { metric: 'respiratory_rate', label: 'Breathing rate', unit: 'per min', limits: [5, 40], step: '0.1' },
];

/** The ranges the form holds, or an error message. Empty pairs are left out; at least one range is needed. */
export function parseSeedForm(values: Record<SeedMetric, { low: string; high: string }>): { ranges: SeedRanges } | { error: string } {
  const ranges: SeedRanges = {};
  for (const field of SEED_FIELDS) {
    const { low, high } = values[field.metric];
    if (low.trim() === '' && high.trim() === '') continue;
    const a = Number(low), b = Number(high);
    if (low.trim() === '' || high.trim() === '' || !Number.isFinite(a) || !Number.isFinite(b)) {
      return { error: `${field.label}: enter both ends of the range.` };
    }
    if (!(field.limits[0] <= a && a < b && b <= field.limits[1])) {
      return { error: `${field.label}: the low end must be below the high end, within ${field.limits[0]}–${field.limits[1]} ${field.unit}.` };
    }
    ranges[field.metric] = { low: a, high: b };
  }
  if (!Object.keys(ranges).length) return { error: 'Enter at least one range.' };
  return { ranges };
}
