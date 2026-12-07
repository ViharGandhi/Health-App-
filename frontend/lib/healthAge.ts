/** Health Age (backend/HEALTH_AGE.md): response types and the pure helpers its screen and Home tile draw with. */

export type HealthAgeContributor = {
  key: 'rhr' | 'steps' | 'sleep' | 'azm' | 'sleep_regularity' | 'vo2';
  label: string;
  unit: string;
  core: boolean;
  included: boolean;
  value: number | null;
  weight: number;
  ln_hr: number | null;
  years: number | null;
  note: string | null;
  source: string | null;
};

export type HealthAgePoint = {
  date: string;
  state: 'ready' | 'building';
  valid_weeks: number;
  delta_years: number | null;
  health_age: number | null;
  chronological_age: number | null;
};

export type HealthAgeData = {
  is_mock: boolean;
  version: string;
  state: 'ready' | 'building';
  as_of: string;
  window: { start: string; end: string };
  needs_birth_date: boolean;
  chronological_age: number | null;
  health_age: number | null;
  delta_years: number | null;
  valid_weeks: number;
  required_weeks: number;
  missing: string[];
  ready_estimate: string | null;
  contributors: HealthAgeContributor[];
  pace: { state: 'ready' | 'building'; value: number | null; snapshots: number; required: number; label: string };
  history: HealthAgePoint[];
  next_update: string;
  next_update_in_days: number;
  finalized: boolean;
  notes: string;
};

export const YOUNGER = '#00D7A1';
export const OLDER = '#FFA21A';
export const NEUTRAL = '#8E969E';
export const PACE_MIN = -1;
export const PACE_MAX = 3;
/** Contribution in years that fills half a contributor bar. */
export const BAR_YEARS = 4;

export function easeOutCubic(t: number): number {
  const x = Math.min(1, Math.max(0, t));
  return 1 - (1 - x) ** 3;
}

/** The counting number at `elapsed` ms of a `duration` ms ease-out from `from` to `to`. */
export function countValue(from: number, to: number, elapsed: number, duration: number): number {
  if (duration <= 0) return to;
  return from + (to - from) * easeOutCubic(elapsed / duration);
}

export function deltaColor(delta: number | null): string {
  if (delta == null || Math.abs(delta) < 0.05) return NEUTRAL;
  return delta < 0 ? YOUNGER : OLDER;
}

/** "1.4 years younger", "0.3 years older", "Same as your age". */
export function deltaText(delta: number | null): string {
  if (delta == null) return '';
  const years = Math.abs(delta).toFixed(1);
  if (years === '0.0') return 'Same as your age';
  return `${years} ${years === '1.0' ? 'year' : 'years'} ${delta < 0 ? 'younger' : 'older'}`;
}

/** Position (0-1) of the pace marker on the −1.0x … 3.0x scale; no value sits at the neutral 1.0x. */
export function paceFraction(value: number | null): number {
  const v = value ?? 1;
  return Math.min(1, Math.max(0, (v - PACE_MIN) / (PACE_MAX - PACE_MIN)));
}

export function paceText(value: number | null): string {
  if (value == null) return 'Building';
  if (Math.abs(value - 1) < 0.05) return 'Ageing at the calendar rate';
  return value < 1 ? 'Ageing slower than the calendar' : 'Ageing faster than the calendar';
}

/** A diverging bar from the centre: younger (negative years) to the left, older to the right; width in % of the half. */
export function contributorBar(years: number | null): { side: 'younger' | 'older' | 'none'; width: number } {
  if (years == null || Math.abs(years) < 0.005) return { side: 'none', width: 0 };
  return { side: years < 0 ? 'younger' : 'older', width: Math.min(100, (Math.abs(years) / BAR_YEARS) * 100) };
}

export function yearsText(years: number | null): string {
  if (years == null) return '—';
  const text = Math.abs(years).toFixed(1);
  if (text === '0.0') return '0.0 yrs';
  return `${years < 0 ? '−' : '+'}${text} yrs`;
}

export function contributorValue(c: HealthAgeContributor): string {
  if (c.value == null) return '—';
  if (c.key === 'steps') return `${Math.round(c.value).toLocaleString('en-US')}`;
  if (c.key === 'sleep') {
    const minutes = Math.round(c.value * 60);
    return `${Math.floor(minutes / 60)}:${String(minutes % 60).padStart(2, '0')}`;
  }
  if (c.key === 'azm' || c.key === 'sleep_regularity') return String(Math.round(c.value));
  return c.value.toFixed(1);
}

export const CONTRIBUTOR_GROUPS: { title: string; keys: HealthAgeContributor['key'][] }[] = [
  { title: 'SLEEP', keys: ['sleep', 'sleep_regularity'] },
  { title: 'ACTIVITY', keys: ['steps', 'azm'] },
  { title: 'FITNESS', keys: ['rhr', 'vo2'] },
];

export function nextUpdateText(days: number): string {
  return `Next update in ${days} ${days === 1 ? 'day' : 'days'}`;
}

/** The trend chart: one point per Sunday with a Health Age; null weeks break the line. */
export function chartGeometry(history: HealthAgePoint[], width: number, height: number, pad = 14) {
  const values = history.flatMap(p => [p.health_age, p.chronological_age]).filter((v): v is number => v != null);
  if (!history.some(p => p.health_age != null)) {
    return { lines: [] as string[], age: [] as string[], dots: [] as { x: number; y: number; date: string; value: number }[], min: 0, max: 0 };
  }
  let min = Math.floor(Math.min(...values) - 1);
  let max = Math.ceil(Math.max(...values) + 1);
  if (max - min < 4) { const mid = (max + min) / 2; min = Math.floor(mid - 2); max = Math.ceil(mid + 2); }
  const x = (i: number) => pad + (history.length < 2 ? 0 : (i / (history.length - 1)) * (width - 2 * pad));
  const y = (v: number) => pad + (1 - (v - min) / (max - min)) * (height - 2 * pad);
  const segments = (key: 'health_age' | 'chronological_age') => {
    const out: string[] = [];
    let current = '';
    history.forEach((p, i) => {
      const v = p[key];
      if (v == null) { if (current) out.push(current); current = ''; return; }
      current += `${current ? 'L' : 'M'}${x(i).toFixed(1)} ${y(v).toFixed(1)}`;
    });
    if (current) out.push(current);
    return out;
  };
  const dots = history.flatMap((p, i) => p.health_age == null ? [] : [{ x: x(i), y: y(p.health_age), date: p.date, value: p.health_age }]);
  return { lines: segments('health_age'), age: segments('chronological_age'), dots, min, max };
}
