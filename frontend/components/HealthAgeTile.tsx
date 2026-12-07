'use client';

import { useEffect, useState } from 'react';
import Link from 'next/link';
import { api } from '@/lib/api';
import { deltaColor, type HealthAgeData } from '@/lib/healthAge';
import styles from './HomeDashboard.module.css';

/** The Home "My Dashboard" Health Age row: the latest Sunday's value, linking to /health-age. A failed load shows a
 * dash and never affects the rest of Home. */
export default function HealthAgeTile({ demo }: { demo: boolean }) {
  const [data, setData] = useState<HealthAgeData | null>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    let active = true;
    setFailed(false);
    api.getHealthAge(demo).then(value => { if (active) setData(value); }).catch(() => { if (active) setFailed(true); });
    return () => { active = false; };
  }, [demo]);
  const value = data?.state === 'ready' && !data.needs_birth_date ? data.health_age : null;
  const detail = !data ? (failed ? 'Unavailable' : 'Loading…')
    : value != null && data.chronological_age != null ? `Age ${data.chronological_age.toFixed(1)}`
      : data.state === 'building' ? `Building ${data.valid_weeks}/${data.required_weeks} wks`
        : 'Set birth date';
  const delta = value != null ? data?.delta_years ?? null : null;
  return <Link className={styles.row} href={demo ? '/health-age?demo=true' : '/health-age'}>
    <span className={styles.icon}><svg width="21" height="21" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" aria-hidden="true">
      <circle cx="12" cy="12" r="9" /><circle cx="12" cy="12" r="4.5" strokeOpacity=".6" /><path d="M12 3v2.2M21 12h-2.2M12 21v-2.2M3 12h2.2" /></svg></span>
    <span className={styles.name}>HEALTH AGE</span>
    <span className={styles.values}><strong>{value != null ? value.toFixed(1) : '—'}</strong><small>{detail}</small></span>
    <span className={styles.arrow} style={{ color: deltaColor(delta) }}>{delta == null ? '' : Math.abs(delta) < .05 ? '•' : delta < 0 ? '▼' : '▲'}</span>
  </Link>;
}
