'use client';

import { useEffect, useState } from 'react';
import Link from 'next/link';
import { api } from '@/lib/api';
import {
  CONTRIBUTOR_GROUPS, chartGeometry, contributorBar, contributorValue, countValue, deltaColor, deltaText,
  nextUpdateText, paceFraction, paceText, yearsText, NEUTRAL, PACE_MAX, PACE_MIN,
  type HealthAgeContributor, type HealthAgeData,
} from '@/lib/healthAge';
import styles from './page.module.css';

const COUNT_MS = 1600;
const CHART_W = 340;
const CHART_H = 150;

function reducedMotion(): boolean {
  return typeof window !== 'undefined' && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
}

/** The number counting from `from` to `target` (requestAnimationFrame, ease-out); static with reduced motion. */
function useCountUp(target: number | null, from: number | null): number | null {
  // The first paint already shows the start value, so the number never flashes its final value.
  const [value, setValue] = useState<number | null>(() => (reducedMotion() ? target : from ?? target));
  useEffect(() => {
    if (target == null) { setValue(null); return; }
    const start = from ?? target;
    if (reducedMotion() || start === target) { setValue(target); return; }
    let frame = 0;
    const began = performance.now();
    const tick = (now: number) => {
      const elapsed = now - began;
      setValue(countValue(start, target, elapsed, COUNT_MS));
      if (elapsed < COUNT_MS) frame = requestAnimationFrame(tick);
    };
    setValue(start);
    frame = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(frame);
  }, [target, from]);
  return value;
}

/** False on the first paint and true two frames later, so CSS transitions run from their start values. The view
 * using it mounts only with data (keyed by the snapshot), so the first paint with data is always the start state. */
function useShown(): boolean {
  const [shown, setShown] = useState(false);
  useEffect(() => {
    let inner = 0;
    const outer = requestAnimationFrame(() => { inner = requestAnimationFrame(() => setShown(true)); });
    return () => { cancelAnimationFrame(outer); cancelAnimationFrame(inner); };
  }, []);
  return shown;
}

function AgeOrb({ data, shown }: { data: HealthAgeData; shown: boolean }) {
  const value = data.state === 'ready' && !data.needs_birth_date ? data.health_age : null;
  const age = data.chronological_age;
  // Count from your calendar age, so the number moves the way Health Age differs from it.
  const from = value == null ? null : age != null && Math.abs(value - age) >= 1 ? age : value - 1.5;
  const shownValue = useCountUp(value, from);
  const color = data.state === 'ready' ? deltaColor(data.delta_years) : NEUTRAL;
  const progress = data.state === 'ready' ? 1 : Math.min(1, data.valid_weeks / data.required_weeks);
  const label = value != null
    ? `Health Age ${value.toFixed(1)}, ${deltaText(data.delta_years).toLowerCase()}`
    : data.state === 'building' ? `Health Age building: ${data.valid_weeks} of ${data.required_weeks} weeks` : 'Health Age needs your date of birth';
  return <div className={styles.orb} style={{ '--orb': color } as React.CSSProperties} role="img" aria-label={label}>
    <div className={styles.orbGlow} aria-hidden="true" />
    <div className={styles.orbRing} aria-hidden="true" />
    <svg className={styles.orbArc} viewBox="0 0 240 240" aria-hidden="true">
      <circle cx="120" cy="120" r="112" className={styles.arcTrack} />
      <circle cx="120" cy="120" r="112" pathLength={1} className={styles.arcFill}
        style={{ strokeDashoffset: shown ? 1 - progress : 1 }} />
    </svg>
    <div className={styles.orbBody} aria-hidden="true">
      {value != null && shownValue != null ? <>
        <strong className={styles.orbValue}>{shownValue.toFixed(1)}</strong>
        <span className={styles.orbLabel}>HEALTH AGE</span>
        <span className={styles.orbDelta} style={{ color }}>{deltaText(data.delta_years)}</span>
      </> : data.state === 'building' ? <>
        <strong className={styles.orbBuilding}>{data.valid_weeks}<small>/{data.required_weeks}</small></strong>
        <span className={styles.orbLabel}>WEEKS OF DATA</span>
        <span className={styles.orbDelta}>{data.missing.length ? 'Missing inputs' : 'Building'}</span>
      </> : <>
        <strong className={styles.orbBuilding}>—</strong>
        <span className={styles.orbLabel}>HEALTH AGE</span>
        <span className={styles.orbDelta}>Needs your date of birth</span>
      </>}
    </div>
  </div>;
}

function PaceScale({ data, shown }: { data: HealthAgeData; shown: boolean }) {
  const pace = data.pace;
  const ticks = Array.from({ length: 41 }, (_, i) => i);
  const at = paceFraction(pace.value);
  const marker = shown ? at : paceFraction(null);
  return <section className={styles.card} aria-label="Pace of aging">
    <div className={styles.cardHeader}><span>PACE OF AGING</span><em>{pace.label.toUpperCase()}</em></div>
    <div className={styles.pace} role="meter" aria-label="Pace of aging" aria-valuemin={PACE_MIN} aria-valuemax={PACE_MAX}
      aria-valuenow={pace.value ?? undefined} aria-valuetext={pace.value == null ? 'Building' : `${pace.value.toFixed(1)}x, ${paceText(pace.value)}`}>
      <div className={styles.paceEnds}><span>Slower</span><span>Faster</span></div>
      <div className={styles.paceTrack}>
        {ticks.map(i => <i key={i} className={i === 20 ? styles.tickMid : undefined} />)}
        <span className={styles.paceMarker} style={{ left: `${marker * 100}%` }} data-building={pace.value == null || undefined}>
          <b>{pace.value == null ? '—' : `${pace.value.toFixed(1)}x`}</b><i />
        </span>
      </div>
      <div className={styles.paceLabels}><span>−1.0x</span><span>1.0x</span><span>3.0x</span></div>
    </div>
    <p className={styles.caption}>{pace.value == null
      ? `Builds once ${pace.required} weekly values exist (${pace.snapshots} so far).`
      : `${paceText(pace.value)}: change in Health Age per calendar year over the last 26 weeks.`}
      {' '}Our own estimate; not part of Google's method.</p>
  </section>;
}

function TrendChart({ data }: { data: HealthAgeData }) {
  const geometry = chartGeometry(data.history, CHART_W, CHART_H);
  const first = data.history[0]?.date, last = data.history[data.history.length - 1]?.date;
  return <section className={styles.card} aria-label="Health Age over 26 weeks">
    <div className={styles.cardHeader}><span>26-WEEK TREND</span>{geometry.dots.length > 0 && <em>{geometry.min}–{geometry.max} YRS</em>}</div>
    {geometry.dots.length ? <svg className={styles.chart} viewBox={`0 0 ${CHART_W} ${CHART_H}`} role="img"
      aria-label={`Health Age each Sunday: ${geometry.dots.map(d => `${d.date} ${d.value.toFixed(1)}`).join(', ')}`}>
      {[0.25, 0.5, 0.75].map(f => <line key={f} x1="14" x2={CHART_W - 14} y1={14 + f * (CHART_H - 28)} y2={14 + f * (CHART_H - 28)} className={styles.grid} />)}
      {geometry.age.map(path => <path key={`age-${path}`} d={path} className={styles.ageLine} />)}
      {geometry.lines.map(path => <path key={path} d={path} pathLength={1} className={styles.line} />)}
      {geometry.dots.map((dot, i) => <circle key={dot.date} cx={dot.x} cy={dot.y} r={i === geometry.dots.length - 1 ? 4.5 : 2.5}
        className={styles.dot} style={{ animationDelay: `${600 + i * 40}ms` }}><title>{dot.date}: {dot.value.toFixed(1)}</title></circle>)}
    </svg> : <p className={styles.empty}>History builds one week at a time.</p>}
    <div className={styles.chartLegend}><span><i className={styles.legendLine} />Health Age</span><span><i className={styles.legendAge} />Your age</span><span>{first?.slice(5)} – {last?.slice(5)}</span></div>
  </section>;
}

function Factor({ c, index, shown }: { c: HealthAgeContributor; index: number; shown: boolean }) {
  const bar = contributorBar(c.included ? c.years : null);
  const color = bar.side === 'younger' ? deltaColor(-1) : bar.side === 'older' ? deltaColor(1) : NEUTRAL;
  return <div className={styles.factor} data-included={c.included}>
    <div className={styles.factorTop}><span>{c.label.toUpperCase()}</span>
      <strong>{c.included ? contributorValue(c) : '—'}{c.included && <small> {c.unit}</small>}</strong></div>
    <div className={styles.factorBar} aria-hidden="true"><i />
      <span className={styles.factorFill} data-side={bar.side}
        style={{ width: `${shown ? bar.width / 2 : 0}%`, background: color, transitionDelay: `${250 + index * 110}ms` }} /></div>
    <div className={styles.factorBottom}>
      <span style={{ color: c.included ? color : undefined }}>{c.included ? yearsText(c.years) : 'Not included'}</span>
      {c.note && <small>{c.note}</small>}
    </div>
  </div>;
}

export default function HealthAgePage() {
  const [demo, setDemo] = useState<boolean | null>(null);
  const [data, setData] = useState<HealthAgeData | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    setDemo(new URLSearchParams(window.location.search).get('demo') === 'true');
    const refresh = () => setRevision(v => v + 1);
    window.addEventListener('ojas:dynamic-sync', refresh);
    return () => window.removeEventListener('ojas:dynamic-sync', refresh);
  }, []);
  useEffect(() => {
    if (demo == null) return;
    let active = true;
    setError(null);
    api.getHealthAge(demo).then(value => { if (active) setData(value); })
      .catch(reason => { if (active) setError(reason instanceof Error ? reason.message : 'Health Age could not be loaded.'); });
    return () => { active = false; };
  }, [demo, revision]);
  return <div className={styles.page}><div className={styles.container}>
    <header className={styles.header}><Link href={demo ? '/?demo=true' : '/'} aria-label="Back to Home">‹</Link>
      <div><h1>HEALTH AGE</h1>{data && <span>{nextUpdateText(data.next_update_in_days)}</span>}</div>
      <a href="#health-age-method" aria-label="How Health Age is calculated">ⓘ</a></header>
    {!data ? <section className={styles.notice} role={error ? 'alert' : 'status'}>{error ?? 'Loading Health Age…'}
      {error && <button onClick={() => setRevision(v => v + 1)}>Retry</button>}</section>
      : <HealthAgeView key={`${data.as_of}|${data.is_mock}`} data={data} />}
  </div></div>;
}

function HealthAgeView({ data }: { data: HealthAgeData }) {
  const shown = useShown();
  const byKey = new Map(data.contributors.map(c => [c.key, c]));
  let index = 0;
  return <>
      {data.is_mock && <div className={styles.banner}>SAMPLE DATA · SYNTHETIC ATHLETE <Link href="/health-age">Live data →</Link></div>}
      <section className={styles.hero}>
        <AgeOrb data={data} shown={shown} />
        <p className={styles.heroCaption}>
          {data.state === 'ready' && data.chronological_age != null ? `Your age: ${data.chronological_age.toFixed(1)}`
            : data.state === 'building' ? (data.missing.length
              ? `Missing: ${data.missing.map(k => byKey.get(k as HealthAgeContributor['key'])?.label ?? k).join(', ')}`
              : `Needs ${data.required_weeks} weeks with at least 2 complete days.${data.ready_estimate ? ` Expected around ${data.ready_estimate}.` : ''}`)
            : ''}
        </p>
        {data.needs_birth_date && <Link className={styles.prompt} href="/connect">Set your date of birth to see your Health Age →</Link>}
        <p className={styles.disclaimer}>ESTIMATE, NOT A MEDICAL ASSESSMENT · UPDATED EVERY SUNDAY MORNING{!data.is_mock && !data.finalized ? ' · PROVISIONAL' : ''}</p>
      </section>
      <PaceScale data={data} shown={shown} />
      <TrendChart data={data} />
      <h2 className={styles.sectionTitle}>CONTRIBUTORS <small>90 DAYS TO {data.window.end}</small></h2>
      <div className={styles.groups}>{CONTRIBUTOR_GROUPS.map(group => <section key={group.title} className={styles.card} aria-label={group.title}>
        <div className={styles.cardHeader}><span>{group.title}</span></div>
        {group.keys.map(key => { const c = byKey.get(key); return c ? <Factor key={key} c={c} index={index++} shown={shown} /> : null; })}
      </section>)}</div>
      <details className={styles.method} id="health-age-method"><summary>How Health Age works</summary>
        <p>Health Age follows Google&apos;s Coachable Health Age (a research preprint): each habit is turned into a mortality hazard ratio, weighted, and converted to years at about 10% higher risk per year of age. Health Age is your age plus that sum, never below 18.</p>
        <p>Every Sunday it uses the 90 days to Saturday: your average resting heart rate, daily steps, main-sleep hours and weekly Active Zone Minutes from Fitbit, plus sleep regularity (how much your sleep midpoint varies) once 14 nights exist. It needs 5 weeks with at least 2 days that have steps, sleep and resting heart rate.</p>
        <p>Differences from the paper: Fitbit&apos;s daily resting heart rate stands in for the lowest minute heart rate, and VO2 max is left out until your profile has sex and weight. The pace of aging is our own estimate from your weekly values, not part of Google&apos;s method.</p>
        <p>{data.notes}</p>
      </details>
      <a className={styles.preview} href={data.is_mock ? '/health-age' : '/health-age?demo=true'}>{data.is_mock ? 'Return to connected data' : 'Explore synthetic demo'} →</a>
  </>;
}
