'use client';

/**
 * Connect Page (/connect)
 * Guides the user through connecting their Fitbit via Google OAuth.
 * Shows connected state if already linked.
 */

import { useEffect, useState } from 'react';
import { useRouter } from 'next/navigation';
import { api, ageOn } from '@/lib/api';
import { lastSyncedAt } from '@/lib/syncStatus';
import type { AuthStatus } from '@/lib/types';
import { parseSeedForm, SEED_FIELDS, type BaselineSeed, type SeedMetric } from '@/lib/baselineSeed';
import styles from './page.module.css';
import { BodyProfileCard, NotificationsCard } from './FeatureSettings';

const ISO_DATE = /^\d{4}-\d{2}-\d{2}$/;

function todayIso() {
  const today = new Date();
  return `${today.getFullYear()}-${String(today.getMonth() + 1).padStart(2, '0')}-${String(today.getDate()).padStart(2, '0')}`;
}

const INPUT_STYLE = { width: '100%', margin: '6px 0 10px', padding: 12, borderRadius: 10, border: '1px solid #454545', background: '#151515', color: '#FFFFFF', fontSize: 16 } as const;
const EMPTY_SEED: Record<SeedMetric, { low: string; high: string }> = { hrv: { low: '', high: '' }, rhr: { low: '', high: '' }, respiratory_rate: { low: '', high: '' } };

/** The one-time Fitbit baseline seed (backend/baseline_seed.py): a form until saved, then read-only. */
function BaselineSeedCard() {
  const [seed, setSeed] = useState<BaselineSeed | null>(null);
  const [form, setForm] = useState(EMPTY_SEED);
  const [confirming, setConfirming] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  useEffect(() => { api.getBaselineSeed().then(setSeed).catch(reason => setError(reason instanceof Error ? reason.message : 'Could not load your baselines.')); }, []);
  const set = (metric: SeedMetric, end: 'low' | 'high', value: string) => { setForm(current => ({ ...current, [metric]: { ...current[metric], [end]: value } })); setConfirming(false); setError(''); };
  const save = async () => {
    const parsed = parseSeedForm(form);
    if ('error' in parsed) { setError(parsed.error); setConfirming(false); return; }
    if (!confirming) { setConfirming(true); return; }
    setSaving(true);
    try { setSeed(await api.saveBaselineSeed(parsed.ranges)); setConfirming(false); }
    catch (reason) { setError(reason instanceof Error ? reason.message : 'Could not save. Please retry.'); }
    finally { setSaving(false); }
  };
  return <div className={`card ${styles.setupCard}`}>
    <p className="section-title" style={{ marginBottom: 10 }}>Your Fitbit baselines</p>
    {!seed ? <p className={styles.setupText} role={error ? 'alert' : 'status'}>{error || 'Loading…'}</p> : seed.saved ? <>
      <p className={styles.setupText}>Saved {seed.entered_at ? new Date(seed.entered_at).toLocaleDateString() : ''} from the Fitbit app. These are locked: from now on only your own nights update your baseline.</p>
      {SEED_FIELDS.map(field => { const m = seed.metrics[field.metric]; return <p key={field.metric} className={styles.setupText}>
        <strong>{field.label}:</strong> {m.low != null && m.high != null ? `${m.low}–${m.high} ${field.unit}` : 'not entered'}
        {m.low != null && (m.reference ? <> · counts as {m.pseudo_nights} of Recovery&apos;s {seed.window.days} reference nights today ({seed.own_nights[field.metric]} are your own)</>
          : <> · waits for 7 nights with both Fitbit&apos;s resting heart rate and ours ({m.method_pairs ?? 0} so far), since Fitbit measures it differently</>)}
      </p>; })}
    </> : <>
      <p className={styles.setupText}>Optional, and only once. Copy the personal ranges the Fitbit app shows (Health Metrics) so Recovery has a reference while it collects your own nights. As your own nights fill Recovery&apos;s 60-day window they replace these; after that they have no effect. Skin temperature is left out: Fitbit shows it as a change from its own baseline, which Recovery cannot use.</p>
      {SEED_FIELDS.map(field => <fieldset key={field.metric} style={{ border: 0, marginTop: 8 }}>
        <legend className={styles.setupText}>{field.label} ({field.unit})</legend>
        <div style={{ display: 'flex', gap: 10 }}>
          <input aria-label={`${field.label} low`} placeholder="Low" type="number" inputMode="decimal" step={field.step} min={field.limits[0]} max={field.limits[1]} value={form[field.metric].low} onChange={event => set(field.metric, 'low', event.target.value)} style={INPUT_STYLE} />
          <input aria-label={`${field.label} high`} placeholder="High" type="number" inputMode="decimal" step={field.step} min={field.limits[0]} max={field.limits[1]} value={form[field.metric].high} onChange={event => set(field.metric, 'high', event.target.value)} style={INPUT_STYLE} />
        </div>
      </fieldset>)}
      {confirming && <p className={styles.setupText} role="status">Saving is final: these ranges cannot be edited later. Press again to confirm.</p>}
      <button type="button" className="btn btn-primary" disabled={saving} onClick={save}>{saving ? 'Saving…' : confirming ? 'Confirm and save' : 'Save baselines'}</button>
      {confirming && <button type="button" className="btn btn-secondary" style={{ marginLeft: 10 }} onClick={() => setConfirming(false)}>Cancel</button>}
      {error && <p className={styles.error} role="alert">{error}</p>}
    </>}
  </div>;
}

export default function ConnectPage() {
  const router = useRouter();
  const [status, setStatus] = useState<AuthStatus | null>(null);
  const [loading, setLoading] = useState(true);
  const [disconnecting, setDisconnecting] = useState(false);
  const [syncing, setSyncing] = useState(false);
  const [lastSynced, setLastSynced] = useState<number | null>(null);
  const [error, setError] = useState('');
  const [birthDate, setBirthDate] = useState('');
  const [ageSaved, setAgeSaved] = useState('');
  const [ageError, setAgeError] = useState('');
  const [maxHr, setMaxHr] = useState('');
  const [maxHrNote, setMaxHrNote] = useState('');
  const [maxHrError, setMaxHrError] = useState('');

  useEffect(() => {
    if (status?.connected) api.getSyncStatus().then(data => setLastSynced(lastSyncedAt(data))).catch(() => {});
    // The account's saved birth date wins over this device's copy.
    if (status?.connected) api.getProfile().then(profile => {
      if (!profile.birth_date) return;
      setBirthDate(profile.birth_date);
      window.localStorage.setItem('ojas_birth_date', profile.birth_date);
    }).catch(() => {});
  }, [status?.connected]);

  useEffect(() => {
    setBirthDate(window.localStorage.getItem('ojas_birth_date') ?? '');
    setMaxHr(window.localStorage.getItem('ojas_max_hr') ?? '');
    const reason = new URLSearchParams(window.location.search).get('error');
    if (reason) {
      setError({
        invalid_state: 'Connection expired. Please try again.',
        health_account_not_linked: 'This Google account is not linked to a Google Health profile.',
        health_access_failed: 'Google Health access failed. Check that this project has API access.',
        token_exchange_failed: 'Google sign-in could not finish. Please try again.',
      }[reason] || 'Connection could not finish. Please try again.');
    }
    api.getAuthStatus()
      .then(setStatus)
      .catch(reason => setError(reason instanceof Error ? reason.message : 'Connection status unavailable.'))
      .finally(() => setLoading(false));
  }, []);

  const handleConnect = () => api.startLogin();

  const handleDisconnect = async () => {
    setDisconnecting(true);
    await api.disconnect();
    setStatus({ connected: false, is_mock: true, can_connect: status?.can_connect ?? false, user_email: null, user_name: null });
    setDisconnecting(false);
  };

  if (loading) {
    return (
      <div className="page" style={{ paddingTop: 24 }}>
        <div className="skeleton" style={{ height: 300, borderRadius: 24 }} />
      </div>
    );
  }

  return (
    <div className="page">
      <div className="page-header">
        <h1 className="page-title">Connect</h1>
      </div>

      {status?.connected ? (
        /* â”€â”€ Connected state â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€ */
        <div className="fade-in">
          <div className={`card ${styles.connectedCard}`}>
            <div className={styles.connectedIcon}>✓</div>
            <div className={styles.connectedInfo}>
              <p className={styles.connectedTitle}>Fitbit Connected</p>
              {status.user_name && (
                <p className={styles.connectedName}>{status.user_name}</p>
              )}
              {status.user_email && (
                <p className={styles.connectedEmail}>{status.user_email}</p>
              )}
            </div>
          </div>

          <div className={styles.steps}>
            <p className={styles.stepsTitle}>Google Health is connected</p>
            <p className={styles.stepsText}>
              The dashboard reads available Fitbit data from Google Health when you open it.
              Scores depend on the measurements your device provides.
            </p>
          </div>

          <button
            id="disconnect-btn"
            className="btn btn-danger btn-full"
            onClick={handleDisconnect}
            disabled={disconnecting}
          >
            {disconnecting ? 'Disconnecting...' : 'Disconnect Device'}
          </button>
          <p className={styles.setupText} style={{ marginTop: 16 }}>
            {lastSynced != null ? `Last fetched: ${new Date(lastSynced).toLocaleString()}` : 'No readings stored yet.'}
            {' '}Google Health syncs every 15 minutes, and when you open the app if the last sync is over 5 minutes old.
          </p>
          <button className="btn btn-primary btn-full" disabled={syncing || disconnecting} style={{ marginTop: 12 }} onClick={async () => {
            setSyncing(true); setError('');
            try {
              const result = await api.syncNow();
              if (!result.ok) throw new Error('Sync failed. Your saved stats are still available.');
              router.push('/');
            }
            catch (reason) { setError(reason instanceof Error ? reason.message : 'Sync could not start.'); setSyncing(false); }
          }}>{syncing ? 'Starting sync…' : 'Sync now'}</button>
          {error && <p className={styles.error} role="alert">{error}</p>}
        </div>

      ) : (
        /* â”€â”€ Not connected state â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€ */
        <div className="fade-in">
          {/* Hero */}
          <div className={styles.heroSection}>
            <div className={styles.heroGlow} />
            <div className={styles.heroIcon} aria-hidden="true">
              <svg width="60" height="60" viewBox="0 0 60 60" fill="none" stroke="currentColor" strokeWidth="2.5">
                <path d="M22 5h16l3 10H19L22 5ZM19 45h22l-3 10H22l-3-10Z" />
                <rect x="13" y="14" width="34" height="32" rx="10" />
                <circle cx="30" cy="30" r="9" />
              </svg>
            </div>
            <h2 className={styles.heroTitle}>Connect Your Fitbit</h2>
            <p className={styles.heroSubtitle}>
              Link the Google account used by your Fitbit and Google Health profile
              to read available HRV, heart rate, and sleep data.
            </p>
          </div>

          {error && <p className={styles.error} role="alert">{error}</p>}

          {/* Steps */}
          <div className={`card ${styles.stepsCard}`}>
            <p className="section-title" style={{ marginBottom: 16 }}>How It Works</p>
            {[
              { n: '1', title: 'Sign in with Google', desc: 'We use Google OAuth 2.0 with the account linked to your Fitbit.' },
              { n: '2', title: 'Grant Health Permissions', desc: 'Allow access to HRV, heart rate, sleep, and activity data.' },
              { n: '3', title: 'View Your Data', desc: 'The dashboard reads available Fitbit measurements from Google Health.' },
            ].map(({ n, title, desc }) => (
              <div key={n} className={styles.step}>
                <div className={styles.stepNum}>{n}</div>
                <div className={styles.stepInfo}>
                  <p className={styles.stepTitle}>{title}</p>
                  <p className={styles.stepDesc}>{desc}</p>
                </div>
              </div>
            ))}
          </div>

          {/* CTA */}
          <button
            id="connect-btn"
            className={`btn btn-primary btn-full ${styles.connectBtn}`}
            onClick={handleConnect}
            disabled={!status?.can_connect}
          >
            <span>G</span> {status?.can_connect ? 'Sign in with Google' : 'Google Health access not configured'}
          </button>

          {/* Note */}
          <p className={styles.note}>
            Google Health stores and serves your Fitbit data. This app requests read-only access
            and calculates scores in its Python backend.
          </p>

          {/* Setup instructions */}
          <div className={`card ${styles.setupCard}`}>
            <p className="section-title" style={{ marginBottom: 14 }}>First-Time Setup</p>
            <p className={styles.setupText}>
              Google currently says it is not onboarding new Health API projects. When access
              opens, configure credentials in <code className={styles.code}>backend/.env</code>:
            </p>
            <ol className={styles.setupList}>
              <li>Go to <strong>console.cloud.google.com</strong></li>
              <li>Create a project and enable <strong>Google Health API</strong></li>
              <li>Create OAuth 2.0 credentials (Web Application)</li>
              <li>Set redirect URI: <code className={styles.code}>http://localhost:8000/api/auth/callback</code></li>
              <li>Copy <code className={styles.code}>GOOGLE_CLIENT_ID</code> and <code className={styles.code}>GOOGLE_CLIENT_SECRET</code> to <code className={styles.code}>.env</code></li>
            </ol>
          </div>
        </div>
      )}
      <div className={`card ${styles.setupCard}`}>
        <p className="section-title" style={{ marginBottom: 10 }}>Your date of birth</p>
        <p className={styles.setupText}>Your age is worked out from this every day, so it stays right after each birthday. It sets the estimated maximum heart rate used for Strain and heart-rate zones; Fitbit Air does not report a measured maximum. Demo scores do not use this setting.</p>
        <label htmlFor="user-birth-date" className={styles.setupText}>Date of birth</label>
        <input id="user-birth-date" type="date" value={birthDate} max={todayIso()} onChange={(event) => { setBirthDate(event.target.value); setAgeSaved(''); }} style={{ width: '100%', margin: '8px 0 12px', padding: 12, borderRadius: 10, border: '1px solid #454545', background: '#151515', color: '#FFFFFF', fontSize: 16, colorScheme: 'dark' }} />
        {ISO_DATE.test(birthDate) && <p className={styles.setupText}>Age {ageOn(birthDate, todayIso())} · estimated max heart rate {Math.round(208 - .7 * ageOn(birthDate, todayIso()))} bpm (208 − 0.7 × age). If you know your measured max, enter it below.</p>}
        <button type="button" className="btn btn-primary" onClick={async () => {
          const age = ISO_DATE.test(birthDate) ? ageOn(birthDate, todayIso()) : NaN;
          if (!(age >= 18 && age <= 100)) { setAgeError('Enter a date of birth for an age from 18 to 100.'); return; }
          setAgeError('');
          window.localStorage.setItem('ojas_birth_date', birthDate);
          window.localStorage.removeItem('ojas_age');
          if (!status?.connected) { setAgeSaved('Saved on this device.'); return; }
          try { await api.saveProfile(birthDate); setAgeSaved('Saved to your account and this device.'); }
          catch (reason) { setAgeSaved('Saved on this device only.'); setAgeError(reason instanceof Error ? reason.message : 'Could not save to your account.'); }
        }}>Save date of birth</button>
        {ageSaved && <p className={styles.setupText} role="status">{ageSaved}</p>}
        {ageError && <p className={styles.error} role="alert">{ageError}</p>}
      </div>
      <div className={`card ${styles.setupCard}`}>
        <p className="section-title" style={{ marginBottom: 10 }}>Your max heart rate</p>
        <p className={styles.setupText}>Optional. If you know your maximum heart rate from a hard effort or a test, Strain and heart-rate zones use it in place of the age estimate. It applies from today onward; earlier days keep their scores. Leave it empty to use the age estimate.</p>
        <label htmlFor="user-max-hr" className={styles.setupText}>Max heart rate in bpm</label>
        <input id="user-max-hr" type="number" min="120" max="230" value={maxHr} onChange={(event) => { setMaxHr(event.target.value); setMaxHrNote(''); }} style={{ width: '100%', margin: '8px 0 12px', padding: 12, borderRadius: 10, border: '1px solid #454545', background: '#151515', color: '#FFFFFF', fontSize: 16 }} />
        <button type="button" className="btn btn-primary" onClick={() => {
          setMaxHrError('');
          if (maxHr.trim() === '') {
            window.localStorage.removeItem('ojas_max_hr');
            setMaxHrNote('Cleared. Using the age estimate.');
            return;
          }
          const value = Number(maxHr);
          if (!Number.isInteger(value) || value < 120 || value > 230) { setMaxHrError('Enter a max heart rate from 120 to 230 bpm.'); return; }
          window.localStorage.setItem('ojas_max_hr', String(value));
          setMaxHrNote('Saved on this device.');
        }}>Save max heart rate</button>
        {maxHrNote && <p className={styles.setupText} role="status">{maxHrNote}</p>}
        {maxHrError && <p className={styles.error} role="alert">{maxHrError}</p>}
      </div>
      {status?.connected && <BaselineSeedCard />}
      {status?.connected && <BodyProfileCard />}
      {status?.connected && <NotificationsCard />}
      <div className={`card ${styles.setupCard}`}>
        <p className="section-title" style={{ marginBottom: 10 }}>Install on iPhone</p>
        <p className={styles.setupText}>Open the deployed Ojas site in Safari, tap Share, then Add to Home Screen. A secure HTTPS address is required outside local development. Device readings still need Google Health access.</p>
      </div>
    </div>
  );
}
