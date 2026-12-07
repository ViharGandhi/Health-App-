'use client';

import { useEffect, useState } from 'react';
import Link from 'next/link';
import { features, type EnergyBank } from '@/lib/features';
import styles from './HomeDashboard.module.css';

function Icon({ children }: { children: React.ReactNode }) {
  return <span className={styles.icon}><svg width="21" height="21" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">{children}</svg></span>;
}

/** Home "My Dashboard" rows for the Phase 6 features: today's Energy Bank, the behaviour journal and reports. Each
 * loads on its own; a failure shows a dash and never affects the rest of Home. */
export default function DashboardFeatureRows({ demo }: { demo: boolean }) {
  const [energy, setEnergy] = useState<EnergyBank | null>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    let active = true;
    setFailed(false);
    features.getEnergyBank(demo).then(value => { if (active) setEnergy(value); }).catch(() => { if (active) setFailed(true); });
    return () => { active = false; };
  }, [demo]);
  const query = demo ? '?demo=true' : '';
  const value = energy?.state === 'ready' ? energy.value ?? null : null;
  const detail = !energy ? (failed ? 'Unavailable' : 'Loading…')
    : value != null ? `Started at ${Math.round(energy.start_level ?? 0)}`
      : energy.reason === 'no_sleep' ? 'Waiting for last night' : 'Waiting for Recovery';
  return <>
    <Link className={styles.row} href={`/energy-bank${query}`}>
      <Icon><rect x="3" y="7" width="16" height="10" rx="2" /><path d="M21 11v2" /><path d="M7 10v4M10.5 10v4" /></Icon>
      <span className={styles.name}>ENERGY BANK</span>
      <span className={styles.values}><strong>{value != null ? Math.round(value) : '—'}</strong><small>{detail}</small></span>
      <span className={styles.arrow} />
    </Link>
    <Link className={styles.row} href={`/journal${query}`}>
      <Icon><path d="M6 3h11a2 2 0 0 1 2 2v16H8a2 2 0 0 1-2-2z" /><path d="M6 17a2 2 0 0 1 2-2h11M10 7h6M10 11h4" /></Icon>
      <span className={styles.name}>JOURNAL</span>
      <span className={styles.values}><small>Log today&apos;s behaviors</small></span>
      <span className={styles.arrow} />
    </Link>
    <Link className={styles.row} href={`/reports${query}`}>
      <Icon><path d="M4 20V10M10 20V4M16 20v-7M22 20H2" /></Icon>
      <span className={styles.name}>WEEKLY &amp; MONTHLY REPORTS</span>
      <span className={styles.values}><small>Finished weeks and months</small></span>
      <span className={styles.arrow} />
    </Link>
  </>;
}
