'use client';

import { useEffect, useState } from 'react';
import Link from 'next/link';
import { features, type ReportView } from '@/lib/features';
import { periodLabel, recoveryBandColor, signed } from '@/lib/featureFormat';
import { dateLabel } from '@/lib/recovery';
import styles from './FeaturePage.module.css';

const BAND_COLORS = { green: '#00E82D', yellow: '#FFDE00', red: '#FF0026' } as const;

function value(v: number | null, unit: string | null, digits = 0) {
  if (v == null) return '—';
  return `${v.toFixed(digits)}${unit === '%' ? '%' : unit ? ` ${unit}` : ''}`;
}

/** One weekly or monthly report (pulse getReport): key averages against the previous period, Recovery bands,
 * training balance, the strongest journal effects and the best and worst day. */
export default function ReportDetail({ period }: { period: string }) {
  const [demo, setDemo] = useState<boolean | null>(null);
  const [data, setData] = useState<ReportView | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => { setDemo(new URLSearchParams(window.location.search).get('demo') === 'true'); }, []);
  useEffect(() => {
    if (demo == null) return;
    let active = true;
    setData(null); setError(null);
    features.getReport(period, demo).then(v => { if (active) setData(v); })
      .catch(reason => { if (active) setError(reason instanceof Error ? reason.message : 'Report unavailable.'); });
    return () => { active = false; };
  }, [period, demo]);
  const query = demo ? '?demo=true' : '';
  const word = data?.kind ?? (period.includes('W') ? 'week' : 'month');
  const scored = data?.bands ? data.bands.green + data.bands.yellow + data.bands.red : 0;
  return <div className={styles.page}><div className={styles.container}>
    <header className={styles.header}><Link href={`/reports${query}`} aria-label="Back to reports">‹</Link><h1>{word === 'week' ? 'WEEKLY REPORT' : 'MONTHLY REPORT'}</h1><span /></header>
    {!data ? <div className={styles.notice} role={error ? 'alert' : 'status'}>{error ?? 'Loading report…'}</div> : <>
      <div className={styles.header} style={{ position: 'static', paddingTop: 0 }}>
        {data.prev ? <Link href={`/reports/${data.prev}${query}`} aria-label={`Previous ${word}`}>‹</Link> : <span />}
        <span>{periodLabel(data.kind, data.start, data.end).toUpperCase()}</span>
        {data.next ? <Link href={`/reports/${data.next}${query}`} aria-label={`Next ${word}`}>›</Link> : <span />}
      </div>
      {data.is_mock && <div className={styles.demo}>DEMO · SYNTHETIC HISTORY</div>}
      {data.partial && <p className={styles.caption} style={{ marginBottom: 14 }}>Partial {word}: your data starts part-way through it.</p>}
      <section className={styles.card} aria-label="Summary">
        {data.dials.map(d => <div className={styles.row} key={d.key}><span>{d.label}<small>{d.delta == null ? 'No previous ' + word : `${signed(d.delta, d.key === 'strain' ? 1 : 0)} vs. last ${word}`}</small></span>
          <strong style={d.key === 'recovery' ? { color: recoveryBandColor(d.value) } : undefined}>{d.value == null ? '—' : d.key === 'strain' ? d.value.toFixed(1) : `${Math.round(d.value)}%`}</strong></div>)}
        {data.insight && <p className={styles.note}>{data.insight}</p>}
      </section>
      {data.bands && <section className={styles.card} aria-label="Recovery days">
        <div className={styles.cardHeader}><span>RECOVERY DAYS</span><span>{scored} scored</span></div>
        <div style={{ display: 'flex', height: 12, borderRadius: 4, overflow: 'hidden', background: '#34434B' }}>
          {(['green', 'yellow', 'red'] as const).map(k => <span key={k} style={{ width: `${100 * data.bands![k] / Math.max(scored, 1)}%`, background: BAND_COLORS[k] }} />)}
        </div>
        <div className={styles.chips}>{(['green', 'yellow', 'red'] as const).map(k => <span key={k}>{data.bands![k]} {k}</span>)}</div>
      </section>}
      <section className={styles.card} aria-label="Averages">
        <div className={styles.cardHeader}><span>AVERAGES</span><span>vs. last {word}</span></div>
        {data.averages.map(s => {
          const better = s.value == null || s.average == null || s.direction === 'neutral' ? null : (s.value - s.average) * (s.direction === 'up' ? 1 : -1) > 0;
          return <div className={styles.row} key={s.key}><span>{s.label}<small>{value(s.average, s.unit, s.key === 'strain' || s.key === 'sleep_hours' ? 1 : 0)}</small></span>
            <strong style={{ color: better == null ? '#FFF' : better ? '#00D7A1' : '#FFA21A' }}>{value(s.value, s.unit, s.key === 'strain' || s.key === 'sleep_hours' ? 1 : 0)}</strong></div>;
        })}
      </section>
      {data.training_balance && <section className={styles.card} aria-label="Training balance">
        <div className={styles.cardHeader}><span>TRAINING BALANCE</span><span>{data.training_balance.word.toUpperCase()}</span></div>
        <p className={styles.note} style={{ marginTop: 0 }}>{data.training_balance.line} Acute:chronic strain ratio {data.training_balance.acwr.toFixed(2)} at the end of the {word}.</p>
      </section>}
      {!!data.top_impacts.length && <section className={styles.card} aria-label="Behavior effects">
        <div className={styles.cardHeader}><span>BEHAVIOR EFFECTS</span><Link className={styles.link} href={`/journal${query}`}>JOURNAL →</Link></div>
        {data.top_impacts.map(t => <div className={styles.row} key={t.key}><span>{t.label}<small>{t.yes} days with · {t.no} without</small></span>
          <strong style={{ color: t.effect === 'positive' ? '#00D7A1' : t.effect === 'negative' ? '#FFA21A' : '#FFF' }}>{signed(t.delta)}%</strong></div>)}
        <p className={styles.note}>Next-day Recovery with vs. without, as of the end of this {word}. An association, not proof of cause.</p>
      </section>}
      {data.best_worst && <section className={styles.card} aria-label="Best and worst day">
        {data.best_worst.map(d => <div className={styles.row} key={d.label}><span>{d.label}<small>{dateLabel(d.day, { weekday: 'short', month: 'short', day: 'numeric' })}{d.strain != null ? ` · strain ${d.strain.toFixed(1)}` : ''}</small></span>
          <strong style={{ color: recoveryBandColor(d.recovery) }}>{Math.round(d.recovery)}%</strong></div>)}
      </section>}
      <p className={styles.note}>Hours vs. needed: last night&apos;s sleep against your sleep need. Recovery for past days is the trend estimate shown on the Recovery charts. Written once when the {word} ended.</p>
    </>}
  </div></div>;
}
