'use client';

import { useEffect, useState } from 'react';
import Link from 'next/link';
import { features, type ReportArchive, type ReportSummary } from '@/lib/features';
import { periodLabel, recoveryBandColor } from '@/lib/featureFormat';
import styles from '@/components/FeaturePage.module.css';

/** Weekly and monthly reports (pulse reports): every finished week and month, stored once when it ends. */
export default function ReportsPage() {
  const [demo, setDemo] = useState<boolean | null>(null);
  const [data, setData] = useState<ReportArchive | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [kind, setKind] = useState<'week' | 'month'>('week');
  useEffect(() => { setDemo(new URLSearchParams(window.location.search).get('demo') === 'true'); }, []);
  useEffect(() => {
    if (demo == null) return;
    let active = true;
    features.getReports(demo).then(value => { if (active) setData(value); })
      .catch(reason => { if (active) setError(reason instanceof Error ? reason.message : 'Reports unavailable.'); });
    return () => { active = false; };
  }, [demo]);
  const list: ReportSummary[] = data ? (kind === 'week' ? data.weeks : data.months) : [];
  const query = data?.is_mock ? '?demo=true' : '';
  return <div className={styles.page}><div className={styles.container}>
    <header className={styles.header}><Link href={demo ? '/?demo=true' : '/'} aria-label="Back to Home">‹</Link><h1>REPORTS</h1><span /></header>
    <div className={styles.chips} role="radiogroup" aria-label="Report type" style={{ marginTop: 0, marginBottom: 18 }}>
      {(['week', 'month'] as const).map(k => <button key={k} type="button" role="radio" aria-checked={kind === k} onClick={() => setKind(k)}
        style={{ border: 0, cursor: 'pointer', font: '800 10px var(--font-body)', letterSpacing: '.08em', padding: '9px 14px', borderRadius: 7, color: kind === k ? '#FFF' : '#A8AFB7', background: kind === k ? '#32373E' : '#151A20' }}>
        {k === 'week' ? 'WEEKLY' : 'MONTHLY'}</button>)}
    </div>
    {!data ? <div className={styles.notice} role={error ? 'alert' : 'status'}>{error ?? 'Loading reports…'}</div> : <>
      {data.is_mock && <div className={styles.demo}>DEMO · SYNTHETIC HISTORY</div>}
      {!list.length ? <div className={styles.notice}>Your first {kind === 'week' ? 'weekly' : 'monthly'} report appears after the first full {kind === 'week' ? 'week (Monday to Sunday)' : 'month'} of synced data has ended.</div>
        : <section className={styles.card} aria-label={kind === 'week' ? 'Weekly reports' : 'Monthly reports'}>
          {list.map(r => <Link key={r.period} href={`/reports/${r.period}${query}`} className={styles.row} style={{ textDecoration: 'none' }}>
            <span>{periodLabel(kind, r.start, r.end)}<small>{r.partial ? 'Partial · ' : ''}Strain {r.strain == null ? '—' : r.strain.toFixed(1)} · hours vs. needed {r.sleep_perf == null ? '—' : `${Math.round(r.sleep_perf)}%`}</small></span>
            <strong style={{ color: recoveryBandColor(r.recovery) }}>{r.recovery == null ? '—' : `${Math.round(r.recovery)}%`}</strong>
          </Link>)}
        </section>}
      <p className={styles.note}>Average Recovery shown on the right. A report is written once its period has ended and every day in it is final; it never changes afterwards.</p>
    </>}
  </div></div>;
}
