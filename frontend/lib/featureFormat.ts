/** Pure formatting helpers for the Phase 6 cards (Sleep Planner, forecast, Energy Bank, reports, journal). */

/** "10:45 PM" for minutes from a local midnight; negative is the evening before, 1440+ the next day. */
export function clockLabel(minutes: number): string {
  const total = ((Math.round(minutes) % 1440) + 1440) % 1440;
  const hours = Math.floor(total / 60), mins = total % 60;
  return `${hours % 12 === 0 ? 12 : hours % 12}:${String(mins).padStart(2, '0')} ${hours < 12 ? 'AM' : 'PM'}`;
}

/** "7h 54m" (or "45m") for a duration in minutes; "—" when unknown. */
export function durationLabel(minutes: number | null | undefined): string {
  if (minutes == null || !Number.isFinite(minutes)) return '—';
  const total = Math.max(0, Math.round(minutes));
  const hours = Math.floor(total / 60), mins = total % 60;
  return hours ? `${hours}h ${String(mins).padStart(2, '0')}m` : `${mins}m`;
}

/** "+3", "−2.5" (true minus sign) for a change; "—" when unknown. */
export function signed(value: number | null | undefined, digits = 0): string {
  if (value == null || !Number.isFinite(value)) return '—';
  const rounded = Number(value.toFixed(digits));
  if (rounded === 0) return (0).toFixed(digits);
  return `${rounded > 0 ? '+' : '−'}${Math.abs(rounded).toFixed(digits)}`;
}

/** An SVG path through the non-null points of a per-minute curve (0–100), in a width x height box. Gaps break it. */
export function curvePath(curve: (number | null)[], width: number, height: number): string {
  const n = Math.max(curve.length - 1, 1);
  let path = '', drawing = false;
  curve.forEach((value, i) => {
    if (value == null) { drawing = false; return; }
    const x = (i / n) * width, y = height - (Math.max(0, Math.min(100, value)) / 100) * height;
    path += `${drawing ? 'L' : 'M'}${x.toFixed(1)} ${y.toFixed(1)}`;
    drawing = true;
  });
  return path;
}

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

/** "Nov 23 – Nov 29, 2026" for a week, "November 2026" for a month (start / end are YYYY-MM-DD). */
export function periodLabel(kind: 'week' | 'month', start: string, end: string): string {
  const [sy, sm, sd] = start.split('-').map(Number), [ey, em, ed] = end.split('-').map(Number);
  if (kind === 'month') return `${new Date(Date.UTC(sy, sm - 1, 1)).toLocaleString('en-US', { month: 'long', timeZone: 'UTC' })} ${sy}`;
  return `${MONTHS[sm - 1]} ${sd}${sy !== ey ? `, ${sy}` : ''} – ${MONTHS[em - 1]} ${ed}, ${ey}`;
}

/** Recovery colour bands (pulse recovery bands: red under 34, yellow under 67, else green). */
export function recoveryBandColor(value: number | null | undefined): string {
  if (value == null) return '#858A8F';
  return value < 34 ? '#FF0026' : value < 67 ? '#FFDE00' : '#00E82D';
}

/** "1st", "22nd", "63rd", "11th". */
export function ordinal(n: number): string {
  const v = Math.round(n), tens = v % 100;
  return `${v}${tens >= 11 && tens <= 13 ? 'th' : ({ 1: 'st', 2: 'nd', 3: 'rd' } as Record<number, string>)[v % 10] ?? 'th'}`;
}
