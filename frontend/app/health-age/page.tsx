'use client';

import { useEffect, useRef, useState } from 'react';
import Link from 'next/link';
import { api } from '@/lib/api';
import HealthAgeOrb from '@/components/HealthAgeOrb';
import {
  BAR_SEGMENTS, FACTOR_GROUPS, HA_META, INPUT_LABEL, OLDER, TICKS, YOUNGER,
  barPosition, contributorValue, countValue, deltaText, factorCopy, healthAgeInsight, nextUpdateText, nextWeek, orbTone,
  paceDescribe, paceFraction, previousWeek, segmentGoodness, tickEmphasis, tickIndex, tickLabelLeft, trendGeometry,
  weekLabel, yearsValue, PACE_MAX, PACE_MIN,
  type HealthAgeContributor, type HealthAgeData, type OrbTone,
} from '@/lib/healthAge';
import styles from './page.module.css';

const COUNT_MS = 1600;
const SLIDE_MS = 1400;
const CHART_W = 340;
const CHART_H = 200;
const TONE_TEXT: Record<OrbTone, string> = { younger: YOUNGER, older: OLDER, level: '#A9AEB3' };

function reducedMotion(): boolean {
  return typeof window !== 'undefined' && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
}

/** A number easing from `from` to `to` over `ms` after `delay` (requestAnimationFrame); `to` at once with reduced
 * motion. The first paint already shows `from`, so the end value never flashes. */
function useTween(to: number | null, from: number | null, ms: number, delay = 0): number | null {
  const [value, setValue] = useState<number | null>(() => (to == null ? null : reducedMotion() ? to : from ?? to));
  useEffect(() => {
    if (to == null) { setValue(null); return; }
    const start = from ?? to;
    if (reducedMotion() || start === to) { setValue(to); return; }
    let frame = 0;
    const began = performance.now() + delay;
    const tick = (now: number) => {
      const elapsed = Math.max(0, now - began);
      setValue(countValue(start, to, elapsed, ms));
      if (elapsed < ms) frame = requestAnimationFrame(tick);
    };
    setValue(start);
    frame = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(frame);
  }, [to, from, ms, delay]);
  return value;
}

/** False on the first paint and true two frames later, so CSS transitions run from their start values. */
function useShown(): boolean {
  const [shown, setShown] = useState(reducedMotion);
  useEffect(() => {
    let inner = 0;
    const outer = requestAnimationFrame(() => { inner = requestAnimationFrame(() => setShown(true)); });
    return () => { cancelAnimationFrame(outer); cancelAnimationFrame(inner); };
  }, []);
  return shown;
}

const ready = (d: HealthAgeData) => d.state === 'ready' && !d.needs_birth_date && d.health_age != null;

// --- Header ------------------------------------------------------------------------------------------

const Chevron = ({ dir }: { dir: 'left' | 'right' }) => <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor"
  strokeWidth="2.25" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d={dir === 'left' ? 'm15 18-6-6 6-6' : 'm9 18 6-6-6-6'} /></svg>;

function Header({ data, demo, collapsed }: { data: HealthAgeData | null; demo: boolean; collapsed: boolean }) {
  const latest = !!data && (data.latest ?? data.as_of) === data.as_of;
  const value = data && ready(data) ? data.delta_years : null;
  const older = value != null && value > 0;
  const pace = data?.pace.value ?? null;
  const openMethod = (e: React.MouseEvent) => {
    const method = document.getElementById('health-age-method') as HTMLDetailsElement | null;
    if (!method) return;
    e.preventDefault();
    method.open = true;
    method.scrollIntoView({ behavior: reducedMotion() ? 'auto' : 'smooth', block: 'start' });
  };
  return <header className={styles.header} data-state={collapsed ? 'collapsed' : 'top'}>
    <div className={styles.band} aria-hidden="true" />
    <div className={styles.headerRow}>
      <Link href={demo ? '/?demo=true' : '/'} aria-label="Back" className={styles.iconButton}>
        <svg width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d="m15 18-6-6 6-6" /></svg>
      </Link>
      <div className={styles.headerCenter}>
        <h1>Health Age</h1>
        {data && latest && data.next_update_in_days > 0 && <p>{nextUpdateText(data.next_update_in_days)}</p>}
      </div>
      <a href="#health-age-method" onClick={openMethod} aria-label="About Health Age" className={styles.iconButton}>
        <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" aria-hidden="true"><circle cx="12" cy="12" r="9.5" /><path d="M12 11v5.5M12 7.6v.1" /></svg>
      </a>
      <div className={styles.collapsedRow} aria-hidden="true">
        <p className={styles.stat}>
          <strong style={{ color: value == null ? undefined : older ? OLDER : YOUNGER }}>{value == null ? '—' : Math.abs(value).toFixed(1)}</strong>
          <span>{older ? 'Years older' : 'Years younger'}</span>
        </p>
        <div className={styles.compactOrb}>
          {data && <CompactOrb data={data} active={collapsed} />}
        </div>
        <p className={styles.stat}><strong>{pace == null ? '—' : `${pace.toFixed(1)}x`}</strong><span>Pace of aging</span></p>
      </div>
    </div>
  </header>;
}

function CompactOrb({ data, active }: { data: HealthAgeData; active: boolean }) {
  const value = ready(data) ? data.health_age : null;
  return <HealthAgeOrb size={108} tone={orbTone(ready(data), data.delta_years)} dim={value == null} active={active} gather={false}>
    <strong className={styles.compactValue}>{value == null ? '—' : value.toFixed(1)}</strong>
    <span className={styles.compactLabel}>Health Age</span>
  </HealthAgeOrb>;
}

function WeekSwitcher({ data, loading, onWeek }: { data: HealthAgeData; loading: boolean; onWeek: (week: string) => void }) {
  const prev = previousWeek(data);
  const next = nextWeek(data);
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const target = e.target as HTMLElement | null;
      if (e.defaultPrevented || e.metaKey || e.ctrlKey || e.altKey || target?.closest('input, textarea, select')) return;
      if (e.key === 'ArrowLeft' && prev) onWeek(prev);
      else if (e.key === 'ArrowRight' && next) onWeek(next);
      else return;
      e.preventDefault();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [prev, next, onWeek]);
  return <div className={styles.switcherWrap}>
    <div className={styles.switcher}>
      <button type="button" aria-label="Previous week" disabled={!prev || loading} onClick={() => prev && onWeek(prev)}><Chevron dir="left" /></button>
      <span className={styles.switcherLabel} aria-live="polite" aria-busy={loading || undefined}>
        {loading ? <i className={styles.spinner} aria-label="Loading" /> : weekLabel(data.as_of)}
      </span>
      <button type="button" aria-label="Next week" disabled={!next || loading} onClick={() => next && onWeek(next)}><Chevron dir="right" /></button>
    </div>
  </div>;
}

// --- Hero --------------------------------------------------------------------------------------------

function Hero({ data, heroRef }: { data: HealthAgeData; heroRef: React.Ref<HTMLDivElement> }) {
  const value = ready(data) ? data.health_age : null;
  const age = data.chronological_age;
  // Count from your calendar age, so the number moves the way Health Age differs from it.
  const from = value == null ? null : age != null && Math.abs(value - age) >= 1 ? age : value - 1.5;
  const shownValue = useTween(value, from, COUNT_MS, 250);
  const tone = orbTone(ready(data), data.delta_years);
  const label = value != null
    ? `Health Age ${value.toFixed(1)}, ${deltaText(data.delta_years).toLowerCase()}`
    : data.state === 'building' ? `Health Age building: ${data.valid_weeks} of ${data.required_weeks} weeks` : 'Health Age needs your date of birth';
  const byKey = new Map(data.contributors.map(c => [c.key, c]));
  return <div className={styles.hero}>
    <div ref={heroRef} role="img" aria-label={label}>
      <HealthAgeOrb size={300} tone={tone} dim={value == null}>
        <div aria-hidden="true" className={styles.orbText}>
          {value != null && shownValue != null ? <>
            <strong className={styles.orbValue}>{shownValue.toFixed(1)}</strong>
            <span className={styles.orbLabel}>Health Age</span>
            <span className={styles.orbDelta} style={{ color: TONE_TEXT[tone] }}>{deltaText(data.delta_years)}</span>
          </> : data.state === 'building' ? <>
            <strong className={`${styles.orbValue} ${styles.orbMuted}`}>{data.valid_weeks}<small>/{data.required_weeks}</small></strong>
            <span className={styles.orbLabel}>Weeks of data</span>
            <span className={styles.orbDelta}>{data.missing.length ? 'Missing inputs' : 'Building'}</span>
          </> : <>
            <strong className={`${styles.orbValue} ${styles.orbMuted}`}>—</strong>
            <span className={styles.orbLabel}>Health Age</span>
            <span className={styles.orbDelta}>Needs your date of birth</span>
          </>}
        </div>
      </HealthAgeOrb>
    </div>
    <p className={styles.caption}>
      {value != null && age != null ? `Your age: ${age.toFixed(1)}`
        : data.state === 'building' ? (data.missing.length
          ? `Missing: ${data.missing.map(k => byKey.get(k as HealthAgeContributor['key'])?.label ?? k).join(', ')}`
          : `Health Age needs ${data.required_weeks} weeks with at least 2 complete days.${data.ready_estimate ? ` Expected around ${data.ready_estimate}.` : ''}`)
          : 'Health Age needs your date of birth.'}
    </p>
    {data.needs_birth_date && <Link className={styles.prompt} href="/connect">Set your date of birth to see your Health Age →</Link>}
    <p className={styles.disclaimer}>Estimate, not a medical assessment · updated every Sunday morning{!data.is_mock && !data.finalized ? ' · provisional' : ''}</p>
  </div>;
}

// --- Pace of Aging -----------------------------------------------------------------------------------

const Turtle = () => <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
  <path d="M4 15c0-3.9 3.1-7 7-7s7 3.1 7 7H4Z" /><path d="M18 13h1.5a2.5 2.5 0 0 0 0-5H19" /><path d="M7 15v2.5M15 15v2.5" /><path d="M8.5 9.5 11 12l2.5-2.5" /></svg>;
const Rabbit = () => <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
  <path d="M5 19h9a5 5 0 0 0 0-10c-2.5 0-4 1.5-5 3l-2 3a3 3 0 0 0-2 4Z" /><path d="M15.5 9.2 17 3.5c.3-1 1.6-.9 1.7.2l.3 5.8" /><path d="M14 9.1l-.3-4.6" /><circle cx="17" cy="12" r=".4" fill="currentColor" /></svg>;

function PaceCard({ data }: { data: HealthAgeData }) {
  const value = data.pace.value;
  const frac = value == null ? null : paceFraction(value);
  const mid = (TICKS - 1) / 2;
  // The marker slides in from 1.0x and the number counts with it.
  const at = useTween(frac == null ? null : tickIndex(frac), mid, SLIDE_MS, 350);
  const count = useTween(value, 1, SLIDE_MS, 350);
  const progress = frac == null || at == null ? null : (at - mid) / (tickIndex(frac) - mid || 1);
  const left = frac == null ? 50 : 50 + (tickLabelLeft(frac) - 50) * (progress ?? 1);
  const describe = paceDescribe(value);
  return <Card title="Pace of Aging" aside={<span className={styles.tag}>{data.pace.label}</span>}>
    <div role="meter" aria-label="Pace of Aging" aria-valuemin={PACE_MIN} aria-valuemax={PACE_MAX} aria-valuenow={value ?? undefined}
      aria-valuetext={value == null ? 'Pace of Aging: building' : `Pace of Aging ${value.toFixed(1)} times${describe ? `: ${describe}` : ''}`}>
      <div className={styles.scaleTop}>
        <span><Turtle /> Slow</span>
        <span>Fast <Rabbit /></span>
        <b aria-hidden="true" className={value == null ? styles.scaleMuted : undefined} style={{ left: `${left}%` }}>
          {value == null || count == null ? '—' : count.toFixed(1)}{value != null && <small>x</small>}
        </b>
      </div>
      <div className={styles.ticks} aria-hidden="true">
        {Array.from({ length: TICKS }, (_, i) => {
          const e = tickEmphasis(i, at);
          return <span key={i} style={e > 0 ? {
            height: 20 + 12 * e, width: 2 + e,
            background: `color-mix(in srgb, #FFFFFF ${Math.round(e * 100)}%, #33383C)`,
          } : undefined} />;
        })}
      </div>
      <div className={styles.scaleEnds} aria-hidden="true"><span>−1.0x</span><span>1.0x</span><span>3.0x</span></div>
    </div>
    <p className={styles.cardCaption}>
      {value == null
        ? `Pace of Aging uses your weekly values. It appears once ${data.pace.required} weeks have a Health Age (${data.pace.snapshots} so far).`
        : 'Years of Health Age gained per calendar year across your weekly values. Not part of Google’s method.'}
    </p>
  </Card>;
}

// --- Insight, cards ----------------------------------------------------------------------------------

function Card({ title, aside, children, className }: { title: string; aside?: React.ReactNode; children: React.ReactNode; className?: string }) {
  const id = `ha-${title.toLowerCase().replace(/[^a-z0-9]+/g, '-')}`;
  return <section className={`${styles.card} ${className ?? ''}`} aria-labelledby={id}>
    <div className={styles.cardHeader}><h3 id={id}>{title}</h3>{aside}</div>
    {children}
  </section>;
}

function InsightCard({ title, body }: { title: string; body: string }) {
  return <div className={styles.insight}><div>
    <p className={styles.insightTitle}>{title}</p>
    <p className={styles.insightBody}>{body}</p>
  </div></div>;
}

// --- History -----------------------------------------------------------------------------------------

function HistoryCard({ data }: { data: HealthAgeData }) {
  const g = trendGeometry(data.history, data.chronological_age, CHART_W, CHART_H);
  const last = g.dots[g.dots.length - 1];
  return <Card title="Health Age history">
    {g.dots.length ? <>
      <div className={styles.chartHead}>
        <p>Average</p>
        <strong>{g.average!.toFixed(1)}</strong>
      </div>
      <svg className={styles.chart} viewBox={`0 0 ${CHART_W} ${CHART_H}`} role="img"
        aria-label={`Health Age over the last 6 months: average ${g.average!.toFixed(1)}, range ${Math.min(...g.dots.map(d => d.value)).toFixed(1)} to ${Math.max(...g.dots.map(d => d.value)).toFixed(1)}${g.reference ? `; your age ${g.reference.value.toFixed(1)}` : ''}.`}>
        <defs>
          <linearGradient id="ha-area" x1="0" x2="0" y1="0" y2="1">
            <stop offset="0" stopColor="#67AEE6" stopOpacity=".18" /><stop offset="1" stopColor="#67AEE6" stopOpacity="0" />
          </linearGradient>
        </defs>
        {g.yTicks.map(t => <g key={t.value}>
          <line x1="30" x2={CHART_W - 58} y1={t.y} y2={t.y} className={styles.grid} />
          <text x="24" y={t.y} dy="0.32em" textAnchor="end" className={styles.axis}>{t.value}</text>
        </g>)}
        {g.xTicks.map(t => <text key={`${t.label}${t.x}`} x={t.x} y={CHART_H - 4} textAnchor="middle" className={styles.axis}>{t.label}</text>)}
        {g.reference && <g>
          <line x1="30" x2={CHART_W - 58} y1={g.reference.y} y2={g.reference.y} className={styles.reference} />
          <text x={CHART_W - 52} y={g.reference.y} dy="0.32em" className={styles.axis}>Your age</text>
        </g>}
        {g.area.map(d => <path key={`a${d}`} d={d} fill="url(#ha-area)" className={styles.area} />)}
        {g.line.map(d => <path key={d} d={d} pathLength={1} className={styles.line} />)}
        {last && <g className={styles.lastDot}>
          <circle cx={last.x} cy={last.y} r="7" fill="#BABAC0" opacity=".25" />
          <circle cx={last.x} cy={last.y} r="3.5" fill="#FFFFFF" />
        </g>}
      </svg>
    </> : <p className={styles.empty}>History builds one week at a time.</p>}
  </Card>;
}

// --- Contributors ------------------------------------------------------------------------------------

const ICON: Record<HealthAgeContributor['key'], React.ReactNode> = {
  sleep: <path d="M20 14.5A8 8 0 1 1 9.5 4a6.5 6.5 0 0 0 10.5 10.5Z" />,
  sleep_regularity: <path d="M20 14.5A8 8 0 1 1 9.5 4a6.5 6.5 0 0 0 10.5 10.5Z" />,
  azm: <><circle cx="12" cy="13" r="8" /><path d="M12 9v4l2.5 2M10 2h4" /></>,
  steps: <><path d="M5 17.5c-.6-3.5-1-6.5 1.5-7.5S9.5 13 9 17.5Z" /><path d="M5.5 20.5h3" /><path d="M19 11.5c.6-3.5 1-6.5-1.5-7.5S14.5 7 15 11.5Z" /><path d="M15.5 14.5h3" /></>,
  vo2: <><path d="M4.5 16a8 8 0 1 1 15 0" /><path d="m12 13 4-4" /><circle cx="12" cy="13" r="1" /></>,
  rhr: <path d="M12 20s-7.5-4.6-7.5-10A4.3 4.3 0 0 1 12 7.4 4.3 4.3 0 0 1 19.5 10c0 5.4-7.5 10-7.5 10Z" />,
};

const domainText = (key: HealthAgeContributor['key'], v: number) => contributorValue({ key, value: v });

function Factor({ c, order, shown }: { c: HealthAgeContributor; order: number; shown: boolean }) {
  const meta = HA_META[c.key];
  const value = c.included ? c.value : null;
  const years = value == null ? null : c.years;
  const pos = value == null ? null : barPosition(value, meta.domain);
  const copy = years == null ? null : factorCopy(meta.label, years);
  const shownYears = years == null ? null : Math.abs(years) < 0.05 ? 0 : years;
  const goodEnd = (i: number) => segmentGoodness(i, meta.domain, meta.good) >= 0.5 ? YOUNGER : OLDER;
  const sentence = value == null
    ? `${meta.label}: ${c.note ?? 'No data'}`
    : `${meta.label}: 90-day average ${contributorValue(c)} ${meta.unit}${shownYears == null ? '' : shownYears === 0 ? ', no change in years' : `, ${Math.abs(shownYears).toFixed(1)} years ${shownYears < 0 ? 'younger' : 'older'}`}`;
  const delay = (i: number) => `${200 + order * 120 + i * 28}ms`;
  return <details className={styles.factor}>
    <summary>
      <div className={styles.factorMain}>
        <span className={styles.srOnly}>{sentence}</span>
        <div aria-hidden="true">
          <span className={styles.factorLabel}>
            <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round">{ICON[c.key]}</svg>
            <span>{meta.label}</span>
          </span>
          <div className={styles.factorBody}>
            <div className={styles.barArea} data-marker={pos != null || undefined}>
              {pos != null && <span className={styles.marker} style={{ left: `clamp(0px, calc(${(shown ? pos.at : 0) * 100}% - 50px), calc(100% - 100px))`, transitionDelay: delay(BAR_SEGMENTS) }}>
                <small>90 Day avg.</small>
                <b>{contributorValue(c)}</b>
                <i />
              </span>}
              <div className={styles.bar}>
                {Array.from({ length: BAR_SEGMENTS }, (_, i) => {
                  const good = segmentGoodness(i, meta.domain, meta.good);
                  const lit = pos?.lit === i;
                  return <span key={i} data-lit={lit || undefined} style={{
                    background: lit ? undefined : `color-mix(in oklab, #00F19F ${Math.round(good * 100)}%, #FFA722)`,
                    transitionDelay: delay(i),
                  }} />;
                })}
                <em style={{ left: 6, color: pos?.lit === 0 ? '#FFF' : goodEnd(0) }}>{domainText(c.key, meta.domain[0])}</em>
                <em style={{ right: 6, color: pos?.lit === BAR_SEGMENTS - 1 ? '#FFF' : goodEnd(BAR_SEGMENTS - 1) }}>{domainText(c.key, meta.domain[1])}</em>
              </div>
            </div>
            <span className={styles.years}>
              <strong style={{ color: shownYears == null ? '#A9AEB3' : shownYears < 0 ? YOUNGER : shownYears > 0 ? OLDER : '#BABAC0' }}>{yearsValue(shownYears)}</strong>
              <small>years</small>
            </span>
          </div>
          {value == null && <span className={styles.reason}>{c.note ?? 'No data'}</span>}
        </div>
      </div>
      <svg className={styles.chevron} width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d="m6 9 6 6 6-6" /></svg>
    </summary>
    <div className={styles.factorMore}>
      {copy && <div><p className={styles.stateTitle}>{copy.title}</p><p className={styles.stateBody}>{copy.body}</p></div>}
      <p className={styles.secondary}>Target: {meta.target}</p>
      {value != null && c.note && <p className={styles.small}>{c.note}</p>}
      <p className={styles.explanation}>{meta.explanation}</p>
      <p className={styles.small}>Source: {meta.source}.{c.source && INPUT_LABEL[c.source] ? ` Input: ${INPUT_LABEL[c.source]}.` : ''}</p>
    </div>
  </details>;
}

// --- Page --------------------------------------------------------------------------------------------

function readParams(): { demo: boolean; week: string | null } {
  const params = new URLSearchParams(window.location.search);
  const week = params.get('week');
  return { demo: params.get('demo') === 'true', week: week && /^\d{4}-\d{2}-\d{2}$/.test(week) ? week : null };
}

export default function HealthAgePage() {
  const [query, setQuery] = useState<{ demo: boolean; week: string | null } | null>(null);
  const [data, setData] = useState<HealthAgeData | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [revision, setRevision] = useState(0);
  const [collapsed, setCollapsed] = useState(false);
  const [hero, setHero] = useState<HTMLDivElement | null>(null);

  useEffect(() => {
    setQuery(readParams());
    const refresh = () => setRevision(v => v + 1);
    window.addEventListener('ojas:dynamic-sync', refresh);
    return () => window.removeEventListener('ojas:dynamic-sync', refresh);
  }, []);

  useEffect(() => {
    if (!query) return;
    let active = true;
    setError(null);
    setLoading(true);
    api.getHealthAge(query.demo, query.week ?? undefined)
      .then(value => { if (active) setData(value); })
      .catch(reason => { if (active) setError(reason instanceof Error ? reason.message : 'Health Age could not be loaded.'); })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [query, revision]);

  // The header collapses once the hero orb has scrolled under it.
  useEffect(() => {
    if (!hero) { setCollapsed(false); return; }
    const io = new IntersectionObserver(([entry]) => setCollapsed(!entry.isIntersecting && entry.boundingClientRect.top < 60),
      { rootMargin: '-56px 0px 0px 0px' });
    io.observe(hero);
    return () => io.disconnect();
  }, [hero]);

  const weekRef = useRef<(week: string) => void>(() => {});
  weekRef.current = (week: string) => {
    if (!query) return;
    const latest = data?.latest ?? data?.as_of;
    const next = { demo: query.demo, week: week === latest ? null : week };
    const params = new URLSearchParams(window.location.search);
    if (next.week) params.set('week', next.week); else params.delete('week');
    const search = params.toString();
    window.history.replaceState(window.history.state, '', `${window.location.pathname}${search ? `?${search}` : ''}`);
    setQuery(next);
  };
  const [onWeek] = useState(() => (week: string) => weekRef.current(week));

  const demo = query?.demo ?? false;
  return <div className={styles.page}>
    <Header data={data} demo={demo} collapsed={collapsed && !!data} />
    <div className={styles.container}>
      {!data ? <section className={styles.notice} role={error ? 'alert' : 'status'}>{error ?? 'Loading Health Age…'}
        {error && <button onClick={() => setRevision(v => v + 1)}>Retry</button>}</section>
        : <>
          {error && <section className={styles.notice} role="alert">{error} <button onClick={() => setRevision(v => v + 1)}>Retry</button></section>}
          <WeekSwitcher data={data} loading={loading} onWeek={onWeek} />
          <HealthAgeView key={`${data.as_of}|${data.is_mock}`} data={data} heroRef={setHero} />
        </>}
    </div>
  </div>;
}

function HealthAgeView({ data, heroRef }: { data: HealthAgeData; heroRef: React.Ref<HTMLDivElement> }) {
  const shown = useShown();
  const byKey = new Map(data.contributors.map(c => [c.key, c]));
  const insight = healthAgeInsight(data);
  let order = 0;
  return <div className={styles.view} data-shown={shown || undefined}>
    {data.is_mock && <div className={styles.banner}>Sample data · synthetic athlete <Link href="/health-age">Live data →</Link></div>}
    <div className={styles.top}>
      <Hero data={data} heroRef={heroRef} />
      <PaceCard data={data} />
    </div>
    {insight && <InsightCard title={insight.title} body={insight.body} />}
    <HistoryCard data={data} />
    <div className={styles.groups}>
      {FACTOR_GROUPS.map(group => <Card key={group.group} title={group.title}>
        <div className={styles.factors}>
          {group.keys.map(key => { const c = byKey.get(key); return c ? <Factor key={key} c={c} order={order++} shown={shown} /> : null; })}
        </div>
      </Card>)}
    </div>
    <details className={styles.method} id="health-age-method"><summary>How Health Age works</summary>
      <p>Health Age follows Google&apos;s Coachable Health Age (a research preprint): each habit is turned into a mortality hazard ratio, weighted, and converted to years at about 10% higher risk per year of age. Health Age is your age plus that sum, never below 18.</p>
      <p>Every Sunday it uses the 90 days to Saturday: your average resting heart rate, daily steps, main-sleep hours and weekly Active Zone Minutes from Fitbit, plus sleep regularity (how much your sleep midpoint varies) once 14 nights exist. It needs 5 weeks with at least 2 days that have steps, sleep and resting heart rate.</p>
      <p>Differences from the paper: Fitbit&apos;s daily resting heart rate stands in for the lowest minute heart rate, and VO2 max is left out until your profile has sex and weight. The Pace of Aging is our own estimate from your weekly values, not part of Google&apos;s method.</p>
      <p>{data.notes}</p>
    </details>
    <a className={styles.preview} href={data.is_mock ? '/health-age' : '/health-age?demo=true'}>{data.is_mock ? 'Return to connected data' : 'Explore synthetic demo'} →</a>
  </div>;
}
