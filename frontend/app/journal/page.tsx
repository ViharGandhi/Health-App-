'use client';

import { useEffect, useState } from 'react';
import Link from 'next/link';
import { features, type ImpactMetric, type JournalDay, type JournalInsights } from '@/lib/features';
import { signed } from '@/lib/featureFormat';
import { dateLabel, localDay, shiftDay } from '@/lib/recovery';
import styles from '@/components/FeaturePage.module.css';
import scale from '@/components/RatingScale.module.css';

const SECTIONS = [['daytime', 'DAYTIME'], ['nighttime', 'EVENING & NIGHT'], ['status', 'HOW THE DAY WAS']] as const;
const METRICS: [ImpactMetric, string][] = [['recovery', 'Recovery'], ['hrv_z', 'HRV'], ['sleep_perf', 'Hours vs. needed']];

/** The behaviour journal (pulse journal): Yes / No for pulse's default behaviours, one day at a time, and how each
 * goes with the next day's Recovery, HRV and sleep once there are 5 days with and 5 without it. */
export default function JournalPage() {
  const [demo, setDemo] = useState<boolean | null>(null);
  const [day, setDay] = useState(localDay());
  const [data, setData] = useState<JournalDay | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [metric, setMetric] = useState<ImpactMetric>('recovery');
  const [insights, setInsights] = useState<JournalInsights | null>(null);
  useEffect(() => { setDemo(new URLSearchParams(window.location.search).get('demo') === 'true'); }, []);
  useEffect(() => {
    if (demo == null) return;
    let active = true;
    setError(null);
    features.getJournal(day, demo).then(value => { if (active) setData(value); })
      .catch(reason => { if (active) setError(reason instanceof Error ? reason.message : 'Journal unavailable.'); });
    return () => { active = false; };
  }, [day, demo]);
  useEffect(() => {
    if (demo == null) return;
    let active = true;
    features.getJournalInsights(metric, demo).then(value => { if (active) setInsights(value); }).catch(() => { if (active) setInsights(null); });
    return () => { active = false; };
  }, [metric, demo]);

  const answer = async (tag: string, value: boolean) => {
    if (!data) return;
    const next = data.entries[tag] === value ? null : value;  // tapping the chosen answer again clears it
    const entries = { ...data.entries };
    if (next == null) delete entries[tag]; else entries[tag] = next;
    setError(null);
    if (data.is_mock) { setData({ ...data, entries, done: Object.keys(entries).length > 0 }); return; }
    const previous = data;
    setData({ ...data, entries }); setBusy(tag);
    try { setData({ ...await features.saveJournal(day, tag, next), teaser: previous.teaser, is_mock: false }); }
    catch (reason) { setData(previous); setError(reason instanceof Error ? reason.message : 'Could not save. Please retry.'); }
    finally { setBusy(null); }
  };
  const today = data?.today ?? localDay();
  const oldest = data?.strip[0]?.day;
  return <div className={styles.page}><div className={styles.container}>
    <header className={styles.header}>
      <Link href={demo ? '/?demo=true' : '/'} aria-label="Back to Home">‹</Link><h1>JOURNAL</h1><span />
    </header>
    <div className={styles.header} style={{ position: 'static', paddingTop: 0 }}>
      <button aria-label="Previous day" disabled={!oldest || day <= oldest} onClick={() => setDay(shiftDay(day, -1))}>‹</button>
      <span>{day === today ? 'TODAY' : dateLabel(day).toUpperCase()}</span>
      <button aria-label="Next day" disabled={day >= today} onClick={() => setDay(shiftDay(day, 1))}>›</button>
    </div>
    {!data ? <div className={styles.notice} role={error ? 'alert' : 'status'}>{error ?? 'Loading journal…'}</div> : <>
      {data.is_mock && <div className={styles.demo}>DEMO · ANSWERS ARE NOT SAVED</div>}
      {SECTIONS.map(([section, title]) => <section className={scale.card} key={section} aria-label={title}>
        <h2 className={scale.title}>{title}</h2>
        {data.behaviours.filter(b => b.section === section).map(b => <div key={b.tag} style={{ marginBottom: 12 }}>
          <p className={scale.question}>{b.question}</p>
          <div className={scale.scale} role="radiogroup" aria-label={b.question} style={{ '--columns': 2 } as React.CSSProperties}>
            {([true, false] as const).map(value => <button key={String(value)} type="button" role="radio" aria-checked={data.entries[b.tag] === value}
              className={data.entries[b.tag] === value ? scale.selected : undefined} disabled={busy === b.tag} onClick={() => answer(b.tag, value)}>
              <strong>{value ? 'Yes' : 'No'}</strong></button>)}
          </div>
        </div>)}
      </section>)}
      <p className={scale.status} role="status" style={{ marginTop: -14, marginBottom: 20 }}>{data.done ? 'Saved for this day. Tap a chosen answer again to clear it.' : 'Answer for the day you are logging; each answer is compared with the next morning.'}</p>
      {error && <p className={scale.error} role="alert">{error}</p>}
      <section className={styles.card} aria-label="What your journal shows">
        <div className={styles.cardHeader}><span>NEXT-DAY EFFECTS</span></div>
        <div className={scale.scale} style={{ '--columns': 3, marginBottom: 10 } as React.CSSProperties} role="radiogroup" aria-label="Outcome">
          {METRICS.map(([key, label]) => <button key={key} type="button" role="radio" aria-checked={metric === key} className={metric === key ? scale.selected : undefined} onClick={() => setMetric(key)}><small>{label}</small></button>)}
        </div>
        {!insights ? <p className={styles.note}>Loading…</p> : <>
          {insights.items.map(item => <div className={styles.row} key={item.key}>
            <span>{item.label}<small>{item.yes} days with · {item.no} without · 90% range {signed(item.ci[0], insights.unit === 'SD' ? 2 : 0)} to {signed(item.ci[1], insights.unit === 'SD' ? 2 : 0)}</small></span>
            <strong style={{ color: item.effect === 'positive' ? '#00D7A1' : item.effect === 'negative' ? '#FFA21A' : '#FFF' }}>{signed(item.delta, insights.unit === 'SD' ? 2 : 0)}{insights.unit === 'SD' ? ' SD' : '%'}</strong>
          </div>)}
          {!!insights.needs_more.length && <div className={styles.chips}>{insights.needs_more.map(item => <span key={item.key}>{item.label} · {item.yes}/5 with · {item.no}/5 without</span>)}</div>}
          {!insights.items.length && !insights.needs_more.length && <p className={styles.note}>No answers yet.</p>}
          <p className={styles.note}>{data.teaser?.text} The difference in the next day&apos;s {METRICS.find(m => m[0] === metric)![1]} between days with and without each behavior, over the last 90 days. Green or orange only when the 90% range excludes no change. An association in your own data, not proof of cause.</p>
        </>}
      </section>
      {!!data.history.length && <section className={styles.card} aria-label="Recent days">
        <div className={styles.cardHeader}><span>LAST 30 DAYS</span><span>{data.history.length} logged</span></div>
        {data.history.slice(0, 7).map(entry => <button key={entry.day} type="button" className={styles.row} style={{ width: '100%', background: 'none', border: 0, borderBottom: '1px solid #FFFFFF17', cursor: 'pointer', textAlign: 'left' }} onClick={() => setDay(entry.day)}>
          <span>{dateLabel(entry.day)}<small>{entry.yes.length ? entry.yes.join(' · ') : 'No to everything answered'}</small></span><strong>›</strong></button>)}
      </section>}
    </>}
  </div></div>;
}
