import { fetch } from 'expo/fetch';

import { BACKEND_URL, authHeaders } from './config';
import { getDeviceId } from './device';
import { APP_BUILD } from './version';

// ========================================
// PHONE RUNTIME DIAGNOSTICS (APK #6)
// ========================================
//
// APK #5 passed every automated test but failed on the Samsung, and the real
// cause could only be guessed. Short structured events (playback end and how
// it was detected, microphone/VAD decisions and why a recording was sent or
// discarded, camera lifecycle and recoveries, warnings) are batched and sent
// to the laptop (POST /diag/mobile), visible in the dashboard System tab
// ("Phone diagnostics") and in backend/storage/diagnostics/*.jsonl.
//
// Privacy: never audio or images; only numbers, states and short reasons.
// Never blocks the app: a failed upload is retried with the next batch.

export type DiagArea = 'speech' | 'mic' | 'ask' | 'camera' | 'warning' | 'app' | 'photo';

type DiagEvent = { t: number; area: DiagArea; event: string } & Record<string, unknown>;

const MAX_QUEUE = 400;
const FLUSH_MS = 3000;
const UPLOAD_TIMEOUT_MS = 5000;

const queue: DiagEvent[] = [];
let timer: ReturnType<typeof setTimeout> | null = null;
let sending = false;

export function diag(area: DiagArea, event: string, data: Record<string, unknown> = {}): void {
  try {
    queue.push({ t: Date.now(), area, event, ...data });
    if (queue.length > MAX_QUEUE) queue.splice(0, queue.length - MAX_QUEUE);
    console.log('[DIAG]', area, event, JSON.stringify(data));
    schedule();
  } catch {
    // Diagnostics never break the app.
  }
}

function schedule(): void {
  if (timer !== null) return;
  timer = setTimeout(() => { timer = null; void flush(); }, FLUSH_MS);
}

async function flush(): Promise<void> {
  if (sending || queue.length === 0) return;
  sending = true;
  const batch = queue.splice(0, 150);
  const controller = new AbortController();
  const guard = setTimeout(() => controller.abort(), UPLOAD_TIMEOUT_MS);
  try {
    const response = await fetch(`${BACKEND_URL}/diag/mobile`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...authHeaders() },
      body: JSON.stringify({ device: getDeviceId(), app_build: APP_BUILD, events: batch }),
      signal: controller.signal,
    });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
  } catch {
    queue.unshift(...batch.slice(-200));       // keep the newest; retried with the next batch
    if (queue.length > MAX_QUEUE) queue.splice(0, queue.length - MAX_QUEUE);
  } finally {
    clearTimeout(guard);
    sending = false;
    if (queue.length) schedule();
  }
}
