'use client';

import { useEffect, useState } from 'react';
import Link from 'next/link';
import { features, type EnergyBank } from '@/lib/features';
import { curvePath, signed } from '@/lib/featureFormat';
import styles from '@/components/FeaturePage.module.css';

const W = 320, H = 140;

function timeOf(ts: number, timezone: string) {
  return new Date(ts * 1000).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit', timeZone: timezone });
}

/** Energy Bank (pulse energyBank): today's 0–100 reserve, minute by minute from waking. */
export default function EnergyBankPage() {
  const [demo, setDemo] = useState<boolean | null>(null);
  const [data, setData] = useState<EnergyBank | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => { setDemo(new URLSearchParams(window.location.search).get('demo') === 'true'); }, []);
  useEffect(() => {
    if (demo == null) return;
    let active = true;
    features.getEnergyBank(demo).then(value => { if (active) setData(value); })
      .catch(reason => { if (active) setError(reason instanceof Error ? reason.message : 'Energy Bank unavailable.'); });
    return () => { active = false; };
  }, [demo]);
  const ready = data?.state === 'ready' && data.curve && data.value != null;
  const ticks = [0, 6, 12, 18, 24];
  return <div className={styles.page}><div className={styles.container}>
    <header className={styles.header}><Link href={demo ? '/?demo=true' : '/'} aria-label="Back to Home">‹</Link><h1>ENERGY BANK</h1><span /></header>
    {!data ? <div className={styles.notice} role={error ? 'alert' : 'status'}>{error ?? 'Loading Energy Bank…'}</div>
      : !ready ? <div className={styles.notice}>{data.reason === 'no_sleep'
        ? 'Your Energy Bank starts once last night’s sleep has synced.'
        : 'Your Energy Bank starts from today’s Recovery score, which is not available yet.'}</div> : <>
        {data.is_mock && <div className={styles.demo}>DEMO · SYNTHETIC DAY</div>}
        <section className={styles.hero} aria-label="Energy Bank now">
          <span className={styles.eyebrow}>{data.until && (data.is_mock || data.until < Date.now() / 1000 - 15 * 60) ? `AS OF ${timeOf(data.until, data.timezone)}` : 'NOW'}</span>
          <div className={styles.big}>{Math.round(data.value!)}<small>/ 100</small></div>
          <p className={styles.caption}>Started at {Math.round(data.start_level!)} when you woke ({timeOf(data.wake!, data.timezone)}).</p>
        </section>
        <section className={styles.card} aria-label="Energy through the day">
          <div className={styles.cardHeader}><span>TODAY</span></div>
          <svg className={styles.chart} viewBox={`-4 -6 ${W + 8} ${H + 26}`} role="img" aria-label={`Energy Bank from ${Math.round(data.start_level!)} at waking to ${Math.round(data.value!)} now`}>
            {[0, 50, 100].map(level => <line key={level} x1={0} x2={W} y1={H - level / 100 * H} y2={H - level / 100 * H} stroke="#FFFFFF14" />)}
            {(data.naps ?? []).map(([a, b], i) => <rect key={i} x={(a - data.start!) / 86400 * W} width={Math.max(1, (b - a) / 86400 * W)} y={0} height={H} fill="#6D97B133" />)}
            <path d={curvePath(data.curve!, W, H)} fill="none" stroke="#3299DD" strokeWidth={2.2} strokeLinejoin="round" />
            {ticks.map(hour => <text key={hour} className={styles.axis} x={hour / 24 * W} y={H + 18} textAnchor={hour === 0 ? 'start' : hour === 24 ? 'end' : 'middle'}>{hour === 0 || hour === 24 ? '12A' : hour === 12 ? '12P' : hour < 12 ? `${hour}A` : `${hour - 12}P`}</text>)}
          </svg>
        </section>
        <section className={styles.card} aria-label="Charged and drained">
          <div className={styles.row}><span>At waking<small>Recovery {Math.round(data.inputs!.recovery)}% · hours vs. needed {Math.round(data.inputs!.sleep_performance)}%</small></span><strong>{Math.round(data.start_level!)}</strong></div>
          <div className={styles.row}><span>Charged<small>Calm minutes and naps</small></span><strong style={{ color: '#00D7A1' }}>{signed(data.charged)}</strong></div>
          <div className={styles.row}><span>Drained<small>Time awake, activity and stress</small></span><strong style={{ color: '#FFA21A' }}>{signed(data.drained)}</strong></div>
        </section>
        {!!data.top_drains?.length && <section className={styles.card} aria-label="Biggest drains">
          <div className={styles.cardHeader}><span>BIGGEST DRAINS</span></div>
          {data.top_drains.map((drain, i) => <div className={styles.row} key={i}><span>{drain.label}<small>{timeOf(drain.start, data.timezone)}–{timeOf(drain.end, data.timezone)}</small></span><strong>{signed(-drain.amount)}</strong></div>)}
        </section>}
        <p className={styles.note}>An Ojas estimate (ported from pulse), not a measurement. It starts from today&apos;s Recovery and last night&apos;s hours vs. needed, drains with time awake{data.inputs!.load_available ? ', heart-rate load' : ''} and stress, and recharges in calm minutes and naps.{data.inputs!.load_available ? '' : ' Heart-rate load is left out until your age is set (it needs a maximum heart rate).'}</p>
      </>}
  </div></div>;
}
