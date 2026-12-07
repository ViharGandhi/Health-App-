'use client';

import { useEffect, useState } from 'react';
import { currentPush, disablePush, enablePush, features, pushSupported, type BodyProfile, type Fitness } from '@/lib/features';
import { ordinal } from '@/lib/featureFormat';
import styles from './page.module.css';

const INPUT_STYLE = { width: '100%', margin: '8px 0 12px', padding: 12, borderRadius: 10, border: '1px solid #454545', background: '#151515', color: '#FFFFFF', fontSize: 16 } as const;
const CATEGORY: Record<string, string> = { poor: 'Poor', fair: 'Fair', good: 'Good', excellent: 'Excellent', superior: 'Superior' };

/** Optional sex and weight (account only) for the fitness level and Health Age's VO2 max domain. They never change
 * Strain, which keeps its own sex setting. Shows the resulting fitness level (FRIEND norms). */
export function BodyProfileCard() {
  const [form, setForm] = useState<{ sex: '' | 'female' | 'male'; weight: string }>({ sex: '', weight: '' });
  const [fitness, setFitness] = useState<Fitness | null>(null);
  const [note, setNote] = useState('');
  const [error, setError] = useState('');
  const [saving, setSaving] = useState(false);
  const loadFitness = () => features.getFitness().then(setFitness).catch(() => setFitness(null));
  useEffect(() => {
    features.getBodyProfile().then(body => setForm({ sex: body.sex ?? '', weight: body.weight_kg == null ? '' : String(Math.round(body.weight_kg * 10) / 10) }))
      .catch(reason => setError(reason instanceof Error ? reason.message : 'Could not load your profile.'));
    loadFitness();
  }, []);
  const save = async () => {
    setError(''); setNote('');
    const weight = form.weight.trim() === '' ? null : Number(form.weight);
    if (weight != null && !(weight >= 25 && weight <= 400)) { setError('Enter a weight from 25 to 400 kg, or leave it empty.'); return; }
    setSaving(true);
    try {
      const body: BodyProfile = await features.saveBodyProfile({ sex: form.sex || null, weight_kg: weight });
      setForm({ sex: body.sex ?? '', weight: body.weight_kg == null ? '' : String(Math.round(body.weight_kg * 10) / 10) });
      setNote('Saved to your account.');
      loadFitness();
    } catch (reason) { setError(reason instanceof Error ? reason.message : 'Could not save. Please retry.'); }
    finally { setSaving(false); }
  };
  return <div className={`card ${styles.setupCard}`}>
    <p className="section-title" style={{ marginBottom: 10 }}>Sex and weight (optional)</p>
    <p className={styles.setupText}>Used only for your fitness level and for Health Age&apos;s VO2 max part (with your date of birth). Strain does not use them: it keeps its own setting and its note about default coefficients.</p>
    <label htmlFor="body-sex" className={styles.setupText}>Sex</label>
    <select id="body-sex" value={form.sex} onChange={event => { setForm({ ...form, sex: event.target.value as typeof form.sex }); setNote(''); }} style={INPUT_STYLE}>
      <option value="">Not set</option><option value="female">Female</option><option value="male">Male</option>
    </select>
    <label htmlFor="body-weight" className={styles.setupText}>Weight in kg</label>
    <input id="body-weight" type="number" inputMode="decimal" min="25" max="400" step="0.1" value={form.weight} onChange={event => { setForm({ ...form, weight: event.target.value }); setNote(''); }} style={INPUT_STYLE} />
    <button type="button" className="btn btn-primary" disabled={saving} onClick={save}>{saving ? 'Saving…' : 'Save'}</button>
    {note && <p className={styles.setupText} role="status">{note}</p>}
    {error && <p className={styles.error} role="alert">{error}</p>}
    <p className="section-title" style={{ margin: '18px 0 8px' }}>Fitness level</p>
    <p className={styles.setupText}>{!fitness ? 'Loading…'
      : fitness.state === 'no_data' ? 'No VO2 max from your Fitbit yet.'
        : fitness.state === 'needs_profile' ? `VO2 max ${fitness.vo2max?.toFixed(1)} mL/kg/min. Add your ${fitness.needs?.includes('birth_date') ? 'date of birth' : ''}${fitness.needs?.length === 2 ? ' and ' : ''}${fitness.needs?.includes('sex') ? 'sex' : ''} to compare it with people like you.`
          : `${CATEGORY[fitness.category ?? ''] ?? '—'}: VO2 max ${fitness.vo2max?.toFixed(1)} mL/kg/min, about the ${ordinal(fitness.percentile ?? 0)} percentile for your age and sex (FRIEND treadmill norms; the 75th percentile is ${fitness.reference_vo2max?.toFixed(1)}). ${fitness.estimate ? 'Fitbit’s daily estimate, not a measured test.' : 'From a recent run.'}`}</p>
  </div>;
}

/** Web Push on this browser: Recovery ready, a bedtime reminder from the Sleep Planner, and a sync problem alert. */
export function NotificationsCard() {
  const [supported, setSupported] = useState<boolean | null>(null);
  const [subscription, setSubscription] = useState<PushSubscription | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  useEffect(() => {
    const ok = pushSupported();
    setSupported(ok);
    if (ok) currentPush().then(setSubscription).catch(() => setSubscription(null));
  }, []);
  const toggle = async () => {
    setBusy(true); setError('');
    try {
      if (subscription) { await disablePush(subscription); setSubscription(null); }
      else setSubscription(await enablePush());
    } catch (reason) { setError(reason instanceof Error ? reason.message : 'Could not change notifications.'); }
    finally { setBusy(false); }
  };
  return <div className={`card ${styles.setupCard}`}>
    <p className="section-title" style={{ marginBottom: 10 }}>Notifications</p>
    <p className={styles.setupText}>On this browser: when your Recovery is ready in the morning, about 30 minutes before your Sleep Planner bedtime, and if Google access is lost. At most one of each a day.</p>
    {supported === false ? <p className={styles.setupText}>This browser does not support notifications. On iPhone, add Ojas to your Home Screen first.</p>
      : <button type="button" className={`btn ${subscription ? 'btn-secondary' : 'btn-primary'}`} disabled={busy || supported == null} aria-pressed={!!subscription} onClick={toggle}>
        {busy ? 'Working…' : subscription ? 'Turn off notifications' : 'Turn on notifications'}</button>}
    {error && <p className={styles.error} role="alert">{error}</p>}
  </div>;
}
