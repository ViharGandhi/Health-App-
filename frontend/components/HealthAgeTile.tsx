'use client';

import { useEffect, useState } from 'react';
import Link from 'next/link';
import { api } from '@/lib/api';
import { deltaColor, orbTone, type HealthAgeData } from '@/lib/healthAge';
import HealthAgeOrb from './HealthAgeOrb';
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
    <span className={styles.icon}><HealthAgeOrb size={22} tone={orbTone(value != null, delta)} dim={value == null} still /></span>
    <span className={styles.name}>HEALTH AGE</span>
    <span className={styles.values}><strong>{value != null ? value.toFixed(1) : '—'}</strong><small>{detail}</small></span>
    <span className={styles.arrow} style={{ color: deltaColor(delta) }}>{delta == null ? '' : Math.abs(delta) < .05 ? '•' : delta < 0 ? '▼' : '▲'}</span>
  </Link>;
}
