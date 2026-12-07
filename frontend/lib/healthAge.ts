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
  /** The Sunday shown (the latest unless `?week=` picked an earlier one). */
  as_of: string;
  /** The latest Sunday; absent from older backends, where it equals `as_of`. */
  latest?: string;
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
/** Years either side of zero that count as "on track" (a factor) or level (the orb's colour). */
export const ON_TRACK_YEARS = 0.3;

const clamp = (v: number, lo: number, hi: number) => Math.min(hi, Math.max(lo, v));

export function easeOutCubic(t: number): number {
  const x = clamp(t, 0, 1);
  return 1 - (1 - x) ** 3;
}

/** The counting number at `elapsed` ms of a `duration` ms ease-out from `from` to `to`. */
export function countValue(from: number, to: number, elapsed: number, duration: number): number {
  if (duration <= 0) return to;
  return from + (to - from) * easeOutCubic(elapsed / duration);
}

/** Text colour for a delta (Home tile arrow): grey only when it rounds to zero. */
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

export function nextUpdateText(days: number): string {
  return `Next update in ${days} ${days === 1 ? 'day' : 'days'}`;
}

// --- The orb -------------------------------------------------------------------------------------------

export type OrbTone = 'younger' | 'older' | 'level';
export type RGB = readonly [number, number, number];

/** The orb's colour state: green at least 0.3 years younger, amber at least 0.3 older; cool blue/teal while
 * building, without a value, or within ±0.3 years. */
export function orbTone(ready: boolean, delta: number | null): OrbTone {
  if (!ready || delta == null || !Number.isFinite(delta)) return 'level';
  if (delta <= -ON_TRACK_YEARS) return 'younger';
  if (delta >= ON_TRACK_YEARS) return 'older';
  return 'level';
}

/** Particle hues per tone: the main colour, a neighbouring hue for variety and a near-white sparkle. */
export const ORB_PALETTE: Record<OrbTone, { base: RGB; alt: RGB; hot: RGB }> = {
  younger: { base: [0, 222, 150], alt: [70, 214, 118], hot: [205, 255, 228] },
  older: { base: [255, 158, 34], alt: [255, 112, 44], hot: [255, 232, 186] },
  level: { base: [78, 166, 236], alt: [52, 204, 206], hot: [212, 238, 255] },
};

/** Every tunable of the particle orb in one place (components/HealthAgeOrb.tsx). */
export const ORB = {
  /** Canvas overhang on each side, as a share of the box, so the glow bleeds past it. */
  pad: 0.2,
  /** Sphere radius as a share of half the box. */
  radius: 0.86,
  particles: { at300: 760, min: 70, max: 760, dimShare: 0.55 },
  /** Share of particles on the shell (the rest float inside, dimmer). */
  shellShare: 0.74,
  /** Rotation about the tilted axis, rad/s, and the axis tilt toward the viewer, rad. */
  spin: 0.13,
  tilt: 0.42,
  /** Radius breathing: amplitude and rad/s. */
  breathe: { amp: 0.012, speed: 0.75 },
  /** Gather-in on mount: seconds of flight and the largest start delay. */
  entry: { duration: 1.5, maxDelay: 0.45 },
  /** Seconds after which ambient motion settles until hover, a tap or coming back into view wakes it (as WCAG
   * 2.2.2 suggests for long motion). Infinity: the orb keeps moving while it is on screen. */
  idleSeconds: Infinity,
  maxDpr: 2,
} as const;

/** How many particles an orb of `size` CSS px gets (by area, clamped). */
export function particleCount(size: number, dim = false): number {
  const p = ORB.particles;
  const n = clamp(p.at300 * (size / 300) ** 2, p.min, p.max);
  return Math.round(dim ? Math.max(p.min, n * p.dimShare) : n);
}

/** Seeded RNG (mulberry32): the same orb draws the same particles every time. */
export function rng(seed: number): () => number {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

// --- Pace of Aging tick scale --------------------------------------------------------------------------

export const TICKS = 48;

/** Position (0-1) of a pace on the −1.0x … 3.0x scale; no value sits at the neutral 1.0x. */
export function paceFraction(value: number | null): number {
  const v = value ?? 1;
  return clamp((v - PACE_MIN) / (PACE_MAX - PACE_MIN), 0, 1);
}

/** The tick (0 … TICKS-1) nearest a scale fraction. */
export function tickIndex(fraction: number): number {
  return Math.round(clamp(fraction, 0, 1) * (TICKS - 1));
}

/** How much tick `i` is part of the marker (1 tall and white, 0 a plain tick) with the marker at the fractional
 * tick `at`: the tick under it and one each side, easing off as it slides. */
export function tickEmphasis(i: number, at: number | null): number {
  if (at == null) return 0;
  return clamp(2 - Math.abs(i - at), 0, 1);
}

/** Left of the value label above the ticks, in %, kept clear of the Slow and Fast ends. */
export function tickLabelLeft(fraction: number | null): number {
  return clamp((fraction ?? 0.5) * 100, 12, 88);
}

export function paceDescribe(value: number | null): string | undefined {
  if (value == null) return undefined;
  if (Math.abs(value - 1) < 0.05) return 'aging at the calendar rate';
  return value < 1 ? 'aging slower than the calendar' : 'aging faster than the calendar';
}

// --- Contributors --------------------------------------------------------------------------------------

export type FactorState = 'outperforming' | 'on_track' | 'underperforming';

export function factorState(years: number): FactorState {
  if (years <= -ON_TRACK_YEARS) return 'outperforming';
  if (years >= ON_TRACK_YEARS) return 'underperforming';
  return 'on_track';
}

/** A label mid-sentence: "Hours of sleep" reads "hours of sleep"; a name with other capitals ("VO2 max",
 * "Active Zone Minutes") keeps them. */
export function inSentence(label: string): string {
  return /^[A-Z][^A-Z]*$/.test(label) ? label.charAt(0).toLowerCase() + label.slice(1) : label;
}

/** The heading and sentence under a factor, from the years it adds or takes off. */
export function factorCopy(label: string, years: number): { state: FactorState; title: string; body: string } {
  const name = inSentence(label);
  const state = factorState(years);
  if (state === 'outperforming')
    return { state, title: 'Outperforming', body: `You're boosting your long-term health with your ${name}. Keep it up to hold on to the benefit.` };
  if (state === 'underperforming')
    return { state, title: 'Room to improve', body: `Your ${name} is adding years to your Health Age. Moving it toward the target would take them off.` };
  return { state, title: 'On track', body: `Your ${name} is moving your Health Age by less than 0.3 years either way. Small gains here add up over the years.` };
}

export type FactorGroup = 'sleep' | 'activity' | 'fitness';
/** Which end of the bar is good: higher, lower, or a band in the middle (sleep duration is U-shaped). */
export type Goodness = { kind: 'higher' } | { kind: 'lower' } | { kind: 'band'; from: number; to: number };

const SOURCE = 'Lee et al. 2026, Coachable Health Age (preprint), Supp. Table 1';

/** Each factor's card, bar and copy. Explanations restate our curves (backend/health_age.py), not other models'. */
export const HA_META: Record<HealthAgeContributor['key'], {
  group: FactorGroup; label: string; unit: string; domain: [number, number]; good: Goodness;
  target: string; explanation: string; source: string;
}> = {
  sleep: {
    group: 'sleep', label: 'Hours of sleep', unit: 'h', domain: [4, 11], good: { kind: 'band', from: 6, to: 9 },
    target: '6 to 9 hours a night',
    explanation: 'Six to nine hours a night adds no risk. Each hour under six is linked to about 20% higher mortality, and each hour over nine to about 34% higher.',
    source: SOURCE,
  },
  sleep_regularity: {
    group: 'sleep', label: 'Sleep regularity', unit: 'min', domain: [0, 120], good: { kind: 'lower' },
    target: 'a sleep midpoint within 30 minutes',
    explanation: 'How far the middle of your night moves from night to night. Within 30 minutes adds no risk; at two hours the risk is about double.',
    source: SOURCE,
  },
  azm: {
    group: 'activity', label: 'Active Zone Minutes', unit: 'min/wk', domain: [0, 600], good: { kind: 'higher' },
    target: '500 minutes a week',
    explanation: 'Past 115 minutes a week, more Active Zone Minutes go with lower mortality, about 32% lower at 500 minutes, where the benefit levels off.',
    source: SOURCE,
  },
  steps: {
    group: 'activity', label: 'Daily steps', unit: 'steps', domain: [0, 12000], good: { kind: 'higher' },
    target: '9,000 steps a day',
    explanation: 'Around 8,000 steps a day, each 1,000 more is linked to about 12% lower mortality. The benefit stops at 9,000.',
    source: SOURCE,
  },
  vo2: {
    group: 'fitness', label: 'VO2 max', unit: 'mL/kg/min', domain: [15, 70], good: { kind: 'higher' },
    target: 'above the level expected for your age, sex and weight',
    explanation: 'Each 3.5 mL/kg/min (1 MET) above the level expected for your age, sex and weight is linked to about 12% lower mortality.',
    source: SOURCE,
  },
  rhr: {
    group: 'fitness', label: 'Resting heart rate', unit: 'bpm', domain: [40, 90], good: { kind: 'lower' },
    target: '60 bpm or lower',
    explanation: 'Up to 60 bpm adds no risk. Above it, each 10 bpm is linked to about 8% higher mortality, rising to about 11% past 70.',
    source: SOURCE,
  },
};

/** The factor cards, in order: Sleep, Activity, Fitness. */
export const FACTOR_GROUPS: { group: FactorGroup; title: string; keys: HealthAgeContributor['key'][] }[] = [
  { group: 'sleep', title: 'Sleep', keys: ['sleep', 'sleep_regularity'] },
  { group: 'activity', title: 'Activity', keys: ['azm', 'steps'] },
  { group: 'fitness', title: 'Fitness', keys: ['vo2', 'rhr'] },
];

/** The input each factor was read from, as a reader says it. */
export const INPUT_LABEL: Record<string, string> = {
  fitbit_daily_resting_hr: 'Fitbit daily resting heart rate',
  active_zone_minutes: 'Fitbit Active Zone Minutes',
  heart_rate_zones: 'Fitbit heart-rate zone minutes (lower bound)',
  fitbit_estimate: 'Fitbit VO2 max estimate',
};

export const BAR_SEGMENTS = 10;

/** How good segment `i` of a factor's bar is, 0 (warning) … 1 (optimal). */
export function segmentGoodness(i: number, domain: [number, number], good: Goodness, segments = BAR_SEGMENTS): number {
  const f = segments < 2 ? 0 : i / (segments - 1);
  if (good.kind === 'higher') return f;
  if (good.kind === 'lower') return 1 - f;
  const [lo, hi] = domain;
  const mid = lo + ((i + 0.5) / segments) * (hi - lo);
  const away = mid < good.from ? good.from - mid : mid > good.to ? mid - good.to : 0;
  return clamp(1 - away / ((hi - lo) / 4), 0, 1);
}

/** Where a value sits on its bar (0-1) and which of the ten segments holds it. */
export function barPosition(value: number, domain: [number, number], segments = BAR_SEGMENTS): { at: number; lit: number } {
  const at = clamp((value - domain[0]) / (domain[1] - domain[0]), 0, 1);
  return { at, lit: Math.min(segments - 1, Math.floor(at * segments)) };
}

/** A factor's value as shown: sleep in h:mm, steps grouped, minutes whole, the rest to one decimal. */
export function contributorValue(c: Pick<HealthAgeContributor, 'key' | 'value'>): string {
  if (c.value == null) return '—';
  if (c.key === 'steps') return `${Math.round(c.value).toLocaleString('en-US')}`;
  if (c.key === 'sleep') {
    const minutes = Math.round(c.value * 60);
    return `${Math.floor(minutes / 60)}:${String(minutes % 60).padStart(2, '0')}`;
  }
  if (c.key === 'azm' || c.key === 'sleep_regularity' || c.key === 'rhr') return String(Math.round(c.value));
  return c.value.toFixed(1);
}

/** Years as the factor row shows them: "−0.6", "1.2", "0.0" under 0.05. */
export function yearsValue(years: number | null): string {
  if (years == null) return '—';
  if (Math.abs(years) < 0.05) return '0.0';
  return `${years < 0 ? '−' : ''}${Math.abs(years).toFixed(1)}`;
}

// --- Insight -------------------------------------------------------------------------------------------

/** The coach card: one idea from the pace and the biggest boost and biggest lever. Null without a result. */
export function healthAgeInsight(data: Pick<HealthAgeData, 'state' | 'delta_years' | 'pace' | 'contributors'>): { title: string; body: string } | null {
  if (data.state !== 'ready' || data.delta_years == null) return null;
  const pace = data.pace.value;
  const tone = orbTone(true, data.delta_years);
  const title = pace != null
    ? pace < 0.9 ? 'Aging slower' : pace > 1.1 ? 'Aging faster' : 'Steady and healthy'
    : tone === 'younger' ? 'Ahead of your age' : tone === 'older' ? 'Years to win back' : 'Right on your age';
  const counted = data.contributors.filter(c => c.included && c.years != null) as (HealthAgeContributor & { years: number })[];
  const best = [...counted].sort((a, b) => a.years - b.years)[0];
  const worst = [...counted].sort((a, b) => b.years - a.years)[0];
  const name = (c: HealthAgeContributor) => HA_META[c.key].label;
  const parts: string[] = [];
  if (pace != null) parts.push(`Your Pace of Aging is ${pace.toFixed(1)}x across your weekly values.`);
  if (best && best.years <= -0.05) parts.push(`Your biggest boost is ${inSentence(name(best))}, worth ${Math.abs(best.years).toFixed(1)} years.`);
  if (worst && worst.years >= 0.05) {
    parts.push(`${name(worst)} adds the most, ${worst.years.toFixed(1)} years: your biggest lever is ${HA_META[worst.key].target}.`);
  } else {
    parts.push('No factor is adding years right now.');
  }
  return { title, body: parts.join(' ') };
}

// --- Week switcher -------------------------------------------------------------------------------------

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

export function addDays(iso: string, days: number): string {
  const d = new Date(`${iso}T00:00:00Z`);
  d.setUTCDate(d.getUTCDate() + days);
  return d.toISOString().slice(0, 10);
}

export function monthDay(iso: string): string {
  return `${MONTHS[Number(iso.slice(5, 7)) - 1]} ${Number(iso.slice(8, 10))}`;
}

/** The pill: the Monday-to-Sunday week the shown Sunday ends ("Nov 30 - Dec 6"). */
export function weekLabel(sunday: string): string {
  return `${monthDay(addDays(sunday, -6))} - ${monthDay(sunday)}`;
}

/** The previous loaded Sunday with any valid week of data, else null. */
export function previousWeek(data: Pick<HealthAgeData, 'as_of' | 'history'>): string | null {
  const prev = addDays(data.as_of, -7);
  return data.history.some(p => p.date === prev && p.valid_weeks > 0) ? prev : null;
}

/** The next Sunday up to the latest, else null (the latest week is showing). */
export function nextWeek(data: Pick<HealthAgeData, 'as_of' | 'latest'>): string | null {
  const latest = data.latest ?? data.as_of;
  return data.as_of < latest ? addDays(data.as_of, 7) : null;
}

// --- History chart -------------------------------------------------------------------------------------

export type TrendGeometry = {
  line: string[];
  area: string[];
  dots: { x: number; y: number; date: string; value: number }[];
  reference: { y: number; value: number } | null;
  yTicks: { y: number; value: number }[];
  xTicks: { x: number; label: string }[];
  min: number;
  max: number;
  average: number | null;
};

/** The 6-month history: a line per run of weeks with a value (gaps break it), the area under it, whole-year y ticks,
 * month ticks and the "Your age" reference. Plot box: `left`, `top`, `right`, `bottom` margins inside width×height. */
export function trendGeometry(
  history: Pick<HealthAgePoint, 'date' | 'health_age'>[], reference: number | null, width: number, height: number,
  m = { left: 30, top: 10, right: 58, bottom: 22 },
): TrendGeometry {
  const values = history.flatMap(p => (p.health_age == null ? [] : [p.health_age]));
  const empty: TrendGeometry = { line: [], area: [], dots: [], reference: null, yTicks: [], xTicks: [], min: 0, max: 0, average: null };
  if (!values.length) return empty;
  const all = reference == null ? values : [...values, reference];
  let min = Math.floor(Math.min(...all) - 0.5);
  let max = Math.ceil(Math.max(...all) + 0.5);
  if (max - min < 4) { const mid = (max + min) / 2; min = Math.floor(mid - 2); max = Math.ceil(mid + 2); }
  const plotW = width - m.left - m.right;
  const plotH = height - m.top - m.bottom;
  const x = (i: number) => m.left + (history.length < 2 ? plotW / 2 : (i / (history.length - 1)) * plotW);
  const y = (v: number) => m.top + (1 - (v - min) / (max - min)) * plotH;
  const runs: { x: number; y: number }[][] = [];
  let run: { x: number; y: number }[] = [];
  history.forEach((p, i) => {
    if (p.health_age == null) { if (run.length) runs.push(run); run = []; return; }
    run.push({ x: x(i), y: y(p.health_age) });
  });
  if (run.length) runs.push(run);
  const base = m.top + plotH;
  const f = (n: number) => n.toFixed(1);
  // Monotone-ish smoothing: horizontal control points a third of the way, so the curve never overshoots in y.
  const path = (pts: { x: number; y: number }[]) => pts.map((p, i) => {
    if (i === 0) return `M${f(p.x)} ${f(p.y)}`;
    const q = pts[i - 1];
    const dx = (p.x - q.x) / 3;
    return `C${f(q.x + dx)} ${f(q.y)} ${f(p.x - dx)} ${f(p.y)} ${f(p.x)} ${f(p.y)}`;
  }).join('');
  const line = runs.map(path);
  const area = runs.map((pts, k) => `${line[k]}L${f(pts[pts.length - 1].x)} ${f(base)}L${f(pts[0].x)} ${f(base)}Z`);
  const step = Math.max(1, Math.round((max - min) / 2));
  const yTicks: { y: number; value: number }[] = [];
  for (let v = min; v <= max; v += step) yTicks.push({ y: y(v), value: v });
  const xTicks = history.flatMap((p, i) =>
    i > 0 && p.date.slice(0, 7) !== history[i - 1].date.slice(0, 7) ? [{ x: x(i), label: MONTHS[Number(p.date.slice(5, 7)) - 1] }] : []);
  const dots = history.flatMap((p, i) => (p.health_age == null ? [] : [{ x: x(i), y: y(p.health_age), date: p.date, value: p.health_age }]));
  return {
    line, area, dots, yTicks, xTicks, min, max,
    reference: reference == null ? null : { y: y(reference), value: reference },
    average: values.reduce((a, b) => a + b, 0) / values.length,
  };
}
