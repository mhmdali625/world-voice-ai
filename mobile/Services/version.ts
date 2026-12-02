// ========================================
// WHICH APP AND WHICH LAPTOP BACKEND (audit after APK #8)
// ========================================
//
// The APK #8 phone test ran against a backend started BEFORE that round's
// changes, and nothing showed it. The app now shows its own build and the
// backend build reported by the laptop it really talks to (Settings), and
// every diagnostics batch carries both.

import { fetch } from 'expo/fetch';

import { BACKEND_URL, authHeaders } from './config';

/** Changed for every APK build. */
// FINAL combined build (APK #13 postponed): Repeat while hands-free listens + Stop Camera warning
// cancellation + safety warnings take the microphone (warningMic.ts).
// FINAL-F1 (1 Dec 2026): explicit Stop Camera also cancels the question in flight and stops the answer.
export const APP_BUILD = 'FINAL-F1-2026-12-01';

export type BackendBuild = { build: string; started: string };

let last: BackendBuild | null = null;

/** The laptop's running backend build (/health), or null if unreachable. */
export async function fetchBackendBuild(timeoutMs = 4000): Promise<BackendBuild | null> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetch(`${BACKEND_URL}/health`, { signal: controller.signal, headers: authHeaders() });
    if (!response.ok) return null;
    const data = (await response.json()) as { build?: unknown; started?: unknown };
    last = {
      build: typeof data.build === 'string' ? data.build : 'unknown (old backend)',
      started: typeof data.started === 'string' ? data.started : '',
    };
    return last;
  } catch {
    return null;
  } finally {
    clearTimeout(timer);
  }
}

/** Last backend build seen (for diagnostics), without a request. */
export function lastBackendBuild(): string {
  return last?.build ?? '';
}
