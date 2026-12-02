import type { Warning } from '../api';
import { ago, clock, usePoll } from '../api';

// Obstacle warnings: valid now and earlier, with what happened to each one
// (detected -> generated -> delivered to the phone -> displayed -> spoken, or
// expired / withdrawn / skipped with the reason). A warning is spoken only
// while the camera still shows the obstacle; it is not repeated within 45 s
// of being DELIVERED (an unheard warning does not block the next one).

function lifecycle(w: Warning): string {
  const s = (v: number | null | undefined) => (v == null ? null : `${v.toFixed(1)} s`);
  const parts = [
    w.detected_after_s != null ? `detected ${s(w.detected_after_s)} after capture` : null,
    s(w.delivered_after_s) ? `delivered +${s(w.delivered_after_s)}` : null,
    s(w.displayed_after_s) ? `displayed +${s(w.displayed_after_s)}` : null,
    s(w.spoken_after_s) ? `spoken +${s(w.spoken_after_s)}` : null,
  ].filter(Boolean);
  return parts.join(' · ');
}

export default function WarningsView({ device }: { device: string | null }) {
  const { data, error } = usePoll<{ warnings: Warning[] }>(
    `/memory/alerts/history?limit=50${device ? `&device=${encodeURIComponent(device)}` : ''}`, 3000);
  const rows = data?.warnings ?? [];

  return (
    <section className="card" aria-labelledby="w-title">
      <div className="card-head">
        <div>
          <h2 id="w-title">Obstacle warnings</h2>
          <p className="muted">Announced without being asked, only for obstacles in the walking path that the camera
            still shows. Spoken in the user's language. Never claims a path is safe.</p>
        </div>
        <span className={`badge ${rows.some(r => r.active) ? 'bad' : 'good'}`}>
          {rows.filter(r => r.active).length} active</span>
      </div>
      {error && <p className="muted">Unavailable ({error}).</p>}
      {rows.length === 0 ? (
        <div className="empty">No warning so far.</div>
      ) : (
        <div className="table-wrap">
          <table className="data">
            <thead><tr><th>Time</th><th>Warning</th><th>Position</th><th>Phone</th><th>What happened</th></tr></thead>
            <tbody>
              {rows.map(w => (
                <tr key={w.id}>
                  <td>{clock(w.at)}<div className="small">{ago(Date.now() / 1000 - w.at)}</div></td>
                  <td>{w.message_en}</td>
                  <td>{w.position ?? '-'}{w.certain === false ? ' (uncertain)' : ''}</td>
                  <td>{w.device}</td>
                  <td>
                    <span className={`badge ${w.outcome === 'spoken' ? 'good' : w.active ? 'bad' : ''}`}>
                      {w.outcome ?? (w.active ? 'active' : 'expired')}</span>
                    <div className="small">{lifecycle(w)}</div>
                    {w.reason ? <div className="small">{w.reason}</div> : null}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
