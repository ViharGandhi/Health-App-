'use client';

import { useEffect, useState } from 'react';
import Link from 'next/link';
import { features, type JournalInsights } from '@/lib/features';
import { signed } from '@/lib/featureFormat';
import styles from './page.module.css';

const ICON = <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="#9CA5AD" strokeWidth="1.5"><circle cx="12" cy="10" r="5" /><path d="M9 16h6M10 20h4M12 1V0M3 5l-2-1m20 1 2-1M3 12H0m21 0h3" /></svg>;

/** BEHAVIOR INSIGHTS: how each journaled behaviour goes with next-day Recovery (pulse journal impact), once it has
 * 5 days with and 5 without it. An association, not a cause. */
export default function BehaviorInsights({ demo }: { demo: boolean }) {
  const [data, setData] = useState<JournalInsights | null>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    let active = true;
    setFailed(false);
    features.getJournalInsights('recovery', demo).then(value => { if (active) setData(value); }).catch(() => { if (active) setFailed(true); });
    return () => { active = false; };
  }, [demo]);
  const items = data?.items.slice(0, 4) ?? [];
  return <Link href={demo ? '/journal?demo=true' : '/journal'} className={`${styles.behavior} ${styles.behaviorLink}`}>
    <div className={styles.cardHeader}><span>{ICON}BEHAVIOR INSIGHTS</span><span aria-hidden="true">›</span></div>
    {!data ? <p>{failed ? 'Behavior insights are unavailable right now.' : 'Loading behavior insights…'}</p>
      : items.length ? <>
        <div className={styles.impacts}>{items.map(item => <div className={styles.impactRow} key={item.key}>
          <span>{item.label}</span>
          <strong style={{ color: item.effect === 'positive' ? '#00D7A1' : item.effect === 'negative' ? '#FFA21A' : '#AAB1BA' }}>{signed(item.delta)}%</strong>
        </div>)}</div>
        <p>Next-day Recovery on days with each behavior vs. without it, from your journal. {data.is_mock ? 'Sample data.' : 'An association in your own data, not proof of cause.'}</p>
      </> : <>
        <p>Log your day in the journal. Each behavior shows its link to next-day Recovery after 5 days with it and 5 without.</p>
        <div className={styles.chips}>{data.needs_more.slice(0, 3).map(item => <span key={item.key}>{item.label} · {item.yes}/5 yes · {item.no}/5 no</span>)}
          {!data.needs_more.length && <span>No journal entries yet</span>}</div>
      </>}
    <span className={styles.behaviorCta}>OPEN JOURNAL →</span>
  </Link>;
}
