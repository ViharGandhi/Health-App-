'use client';

import { useEffect, useState } from 'react';
import { features, type SleepPlanner } from '@/lib/features';
import { clockLabel, durationLabel } from '@/lib/featureFormat';
import styles from './SleepAnalytics.module.css';

const SHARE_LABEL: Record<number, string> = { 1: 'PEAK · 100%', 0.85: 'PERFORM · 85%', 0.7: 'GET BY · 70%' };

/** Sleep Planner (pulse sleepPlanner): tonight's need and the bedtimes that reach 100 / 85 / 70 % of it, from your
 * usual wake time. A failed load hides the card and never affects the rest of Sleep. */
export default function SleepPlannerCard({ revision = 0 }: { revision?: number }) {
  const [plan, setPlan] = useState<SleepPlanner | null>(null);
  useEffect(() => {
    let active = true;
    features.getSleepPlanner().then(value => { if (active) setPlan(value); }).catch(() => { if (active) setPlan(null); });
    return () => { active = false; };
  }, [revision]);
  if (!plan) return null;
  const parts = plan.parts;
  return <div className={styles.stack}><section className={styles.card} aria-label="Sleep Planner">
    <div className={styles.heading}>SLEEP PLANNER · TONIGHT<span className={styles.info} title="Tonight's need is your baseline need plus extra for today's strain and part of your sleep debt, minus today's naps. Bedtimes count back from your usual wake time on that weekday type, using your usual time awake in bed.">i</span></div>
    <div className={styles.score}>{durationLabel(plan.need_min)}</div>
    <div className={styles.baseline}>Sleep needed tonight</div>
    <div className={styles.components}>
      {([['Baseline need', parts.baseline_min, '#55585E'], ['Recent strain', parts.strain_min, '#008ADF'], ['Sleep debt', parts.debt_min, '#D2D3D6'], ['Nap credit', -parts.nap_min, '#6D97B1']] as const)
        .filter(([, minutes], i) => i === 0 || Math.round(minutes) !== 0)
        .map(([label, minutes, color], i) => <div className={styles.component} key={label}><span className={styles.swatch} style={{ background: color }} />{label}
          <strong>{i === 0 ? '' : minutes < 0 ? '−' : '+'}{durationLabel(Math.abs(minutes))}</strong></div>)}
    </div>
    {plan.state === 'ready' && plan.plans ? <>
      {plan.plans.map(p => <div className={styles.row} key={p.share}><span>{SHARE_LABEL[p.share] ?? `${Math.round(p.share * 100)}%`}</span>
        <strong>{clockLabel(p.bedtime_min)}</strong></div>)}
      <p className={styles.note}>In bed by these times to wake at about {clockLabel(plan.wake_min ?? 0)} ({plan.weekend ? 'your usual weekend wake time' : 'your usual weekday wake time'}).
        {' '}{plan.is_mock ? 'Sample data.' : `From your last ${plan.nights} nights.`}</p>
    </> : <p className={styles.note}>Bedtimes appear after {plan.nights_left} more {plan.nights_left === 1 ? 'night' : 'nights'} of recorded sleep, once your usual wake time is known.</p>}
  </section></div>;
}
