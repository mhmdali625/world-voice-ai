import { useState } from 'react';
import { usePoll } from '../api';

// Runtime diagnostics for the physical phone tests (APK #6): what the phone and the
// laptop really did - how each answer's playback ended, why a recording was sent or
// discarded, camera lifecycle and recoveries, warnings from detection to speech.
// Data: GET /diag/events (backend/diagnostics.py). No audio, no images.

type DiagEvent = { t: number; source: string; device: string; area: string; event: string } & Record<string, unknown>;
type DiagData = { events: DiagEvent[]; counts: Record<string, number>; total_kept: number };

const AREAS: { key: string; label: string }[] = [
  { key: '', label: 'All' },
  { key: 'speech', label: 'Playback' },
  { key: 'mic,ask', label: 'Microphone / questions' },
  { key: 'camera,app', label: 'Camera' },
  { key: 'warning', label: 'Warnings' },
];

// Events worth spotting at a glance.
const PROBLEMS = new Set([
  'watchdog_no_progress', 'watchdog_no_player', 'stuck_player', 'fail', 'player_error',
  'recording_rejected', 'rejected_no_speech', 'failed', 'cancelled',
  'restart_requested', 'supervisor_restart', 'restart_failed', 'camera_error', 'publish_error',
  'not_created', 'skipped', 'probe_failed', 'probe_skipped', 'ack_failed', 'poll_failed',
]);

function details(e: DiagEvent): string {
  const skip = new Set(['t', 'source', 'device', 'area', 'event']);
  return Object.entries(e)
    .filter(([k, v]) => !skip.has(k) && v !== null && v !== '' && v !== undefined)
    .map(([k, v]) => `${k}=${typeof v === 'object' ? JSON.stringify(v) : String(v)}`)
    .join('  ');
}

export default function PhoneDiagnostics() {
  const [area, setArea] = useState('');
  const data = usePoll<DiagData>(`/diag/events?limit=150${area ? `&area=${encodeURIComponent(area)}` : ''}`, 3000);
  const events = data.data?.events ?? [];
  const counts = Object.entries(data.data?.counts ?? {}).sort((a, b) => b[1] - a[1]).slice(0, 14);

  return (
    <section className="card" aria-labelledby="diag-title">
      <h2 id="diag-title">Phone diagnostics (physical test)</h2>
      <p className="muted">
        What really happened on the phone and the laptop: how each answer&apos;s playback ended
        (<code>how=</code>), why a recording was sent or discarded, camera restarts, and each warning
        from detection to speech. Newest first. Also saved in <code>backend/storage/diagnostics/</code>.
      </p>
      <div role="group" aria-label="Filter by area" style={{ display: 'flex', gap: 6, flexWrap: 'wrap', margin: '10px 0' }}>
        {AREAS.map(a => (
          <button key={a.key || 'all'} type="button" className={`chip${area === a.key ? ' strong' : ''}`}
            aria-pressed={area === a.key} onClick={() => setArea(a.key)}>
            {a.label}
          </button>
        ))}
      </div>
      {counts.length > 0 && (
        <p className="muted" style={{ marginBottom: 8 }}>
          {counts.map(([k, n]) => `${k} ×${n}`).join(' · ')}
        </p>
      )}
      {data.error && <p className="muted">Diagnostics unavailable: {data.error}</p>}
      <div className="table-wrap" style={{ maxHeight: 420, overflowY: 'auto' }}>
        <table className="data">
          <thead>
            <tr><th>Time</th><th>From</th><th>Event</th><th>Details</th></tr>
          </thead>
          <tbody>
            {events.map((e, i) => (
              <tr key={`${e.t}-${i}`}>
                <td style={{ whiteSpace: 'nowrap' }}>{new Date(e.t * 1000).toLocaleTimeString()}</td>
                <td>{e.source}</td>
                <td style={{ whiteSpace: 'nowrap' }}>
                  <span className={`chip${PROBLEMS.has(e.event) ? ' weak' : ''}`}>{e.area}: {e.event}</span>
                </td>
                <td style={{ fontFamily: 'ui-monospace, monospace', fontSize: 12, wordBreak: 'break-word' }}>{details(e)}</td>
              </tr>
            ))}
            {events.length === 0 && (
              <tr><td colSpan={4} className="muted">No events yet - start the app on the phone.</td></tr>
            )}
          </tbody>
        </table>
      </div>
    </section>
  );
}
