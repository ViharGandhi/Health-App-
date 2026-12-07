'use client';

import { useEffect, useState } from 'react';
import { features, type RecoveryForecast } from '@/lib/features';
import { recoveryBandColor } from '@/lib/featureFormat';
import styles from './page.module.css';

/** Tomorrow morning's Recovery (pulse forecast): your recent Recovery, nudged for today's strain, tonight's planned
 * sleep and the recent trend. Uses Ojas's Recovery scores; needs 14 scored days. Hidden if it cannot load. */
export default function RecoveryForecastCard({ demo }: { demo: boolean }) {
  const [data, setData] = useState<RecoveryForecast | null>(null);
  useEffect(() => {
    let active = true;
    features.getRecoveryForecast(demo).then(value => { if (active) setData(value); }).catch(() => { if (active) setData(null); });
    return () => { active = false; };
  }, [demo]);
  if (!data) return null;
  const ready = data.state === 'ready' && data.charge != null;
  return <section className={styles.behavior} aria-label="Recovery forecast">
    <div className={styles.cardHeader}><span>TOMORROW&apos;S RECOVERY FORECAST</span>
      {ready && <strong className={styles.forecastValue} style={{ color: recoveryBandColor(data.charge) }}>{Math.round(data.charge!)}%</strong>}</div>
    {ready ? <>
      <p>Likely {Math.round(data.low!)}–{Math.round(data.high!)}% if you sleep the {data.planned_sleep_hours!.toFixed(1)} h you need tonight. Based on your last {data.scored_days} scored days, today&apos;s strain and your recent trend.</p>
      <div className={styles.chips}><span>{data.confidence === 'solid' ? 'Solid estimate' : 'Still building'}</span><span>Not a score: an estimate</span>{data.is_mock && <span>Sample data</span>}</div>
    </> : <p>{data.reason === 'no_recovery_today'
      ? 'Appears once today’s Recovery is scored.'
      : `Appears after ${data.required_days} scored Recovery days (${data.scored_days} so far).`}</p>}
  </section>;
}
