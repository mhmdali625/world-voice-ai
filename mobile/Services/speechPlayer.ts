import {
  createAudioPlayer,
  setAudioModeAsync,
} from 'expo-audio';

import type { AudioPlayer, AudioStatus } from 'expo-audio';

import { BackendError, authHeaders } from './config';

import { getSpeechJobStatus } from './ttsService';

import type { SpeechJobRef, SpeechJobStatus } from './ttsService';


// ========================================
// ROOT CAUSE OF THE CUTS (verified)
// ========================================
//
// Real-device tests: the voice cut out even when
// REPLAYING fully downloaded audio. The backend audio was
// verified sample-exact, so the fault was playback:
//
//   9 WAV files -> 9 native players. At each boundary
//   the finished player was removed; with nothing playing,
//   expo-audio abandoned Android audio focus, and the next
//   player had to request focus again and start its own
//   audio output. Each hand-off = an audible gap.
//
// FIX: one answer = one continuous WAV stream = ONE player.
// There are no boundaries left. The backend only starts
// the stream when it can run to the end without stalling
// (see backend/speech_jobs.py "START POLICY"), and replay
// plays the same URL as one complete file.


export type SpeechPhase =
  | 'idle'
  | 'preparing'   // waiting for the first sound
  | 'playing'
  | 'waiting'     // player ran out of audio (should not happen)
  | 'finished'
  | 'failed';

export type SpeechMetrics = {
  requestedAt: number;
  firstSoundAt: number | null;
  stalls: number;
  stalledMs: number;
  job: SpeechJobStatus | null;
  /** The audio ended, but the laptop never generated the end of the text (voice failed mid-answer). */
  incomplete: boolean;
};

export type SpeechCallbacks = {
  onPhase?: (phase: SpeechPhase) => void;
  onError?: (error: unknown, heardAnything: boolean) => void;
  onFinished?: (metrics: SpeechMetrics) => void;
  onDiag?: SpeechDiag;
};

// Before playback: check often so playback starts as soon
// as the server says it is safe. After: only for metrics.
const STATUS_POLL_BEFORE_START_MS = 200;
const STATUS_POLL_AFTER_START_MS = 1500;
const START_TIMEOUT_MS = 120000;

// Position must be frozen this long to count as an audible cut.
const STALL_THRESHOLD_MS = 300;

// Network-drop recovery: how many times, and for how long
// the app keeps trying to reach the server.
const MAX_RECOVERIES = 3;
const RECOVERY_WINDOW_MS = 30000;

// ========================================
// END OF PLAYBACK (phone tests APK #4 + #5: "Stop Speaking" stuck)
// ========================================
//
// expo-audio (Android) sends `didJustFinish` ONCE (ExoPlayer STATE_ENDED) and
// sends periodic status updates ONLY while ExoPlayer is playing: once it drops
// into "buffering" at the end of the live WAV stream (header = "6 hours", the
// stream just closes) no event arrives at all. APK #5 still got stuck because
// (CONFIRMED in code):
//   1. the job-status request had no timeout: one request that never returned
//      stopped the polling, the player never learned the audio was complete,
//      and every inferred-end rule below needs that fact;
//   2. the recovery loop awaited the same request, and the end check is
//      skipped while recovering;
//   3. a "stall" that started at the end while the job was not yet known as
//      complete never ended, and the backstop ADDED the running stall time, so
//      it moved away as fast as the clock (never fired).
// Now the end check reads the player's REAL state every 400 ms
// (`player.currentStatus`, no event needed), every request has a timeout, a
// running stall no longer extends the limits, and there is a hard ceiling.
// The rules never cut valid audio: they need the position at/near the end of
// the COMPLETE audio and frozen, or the position frozen for many seconds.
const END_CHECK_MS = 400;
const PAST_END_S = 0.25;             // position beyond the complete audio (it ran on in silence)
const END_FROZEN_MS = 700;           // within 0.35 s of the end, not moving
const NEAR_END_S = 1.0;
const NEAR_END_FROZEN_MS = 2500;     // within 1 s of the end and frozen (last ms not reported)
const STUCK_FROZEN_MS = 8000;        // audio complete, position frozen mid-answer: new player
const NO_STATUS_FROZEN_MS = 15000;   // server unreachable AND nothing moves
const CEILING_MARGIN_MS = 20000;     // complete audio played + completed stalls + 20 s

export type EndFacts = {
  playbackState: string;
  jobDone: boolean;
  audioSeconds: number;      // server's complete audio length (when jobDone)
  position: number;          // live playback position (s)
  frozenMs: number;          // since the position last advanced
  playedMs: number;          // wall clock since the first sound
  stalledMs: number;         // COMPLETED audible interruptions only
  statusAgeMs: number;       // since the last successful job-status answer
};

export type EndDecision =
  | 'ended_state' | 'past_end' | 'at_end' | 'near_end' | 'ceiling' | 'no_status'   // finished
  | 'stuck'                                                             // recreate the player
  | null;

/** Has the answer finished playing although no didJustFinish arrived? */
export function decideEnded(f: EndFacts): EndDecision {
  if (f.playbackState === 'ended') return 'ended_state';
  if (!f.jobDone || f.audioSeconds <= 0) {
    // Audio not known as complete: the server may still be generating (the
    // player legitimately waits). Only when the server cannot be reached AND
    // nothing has moved for a long time is the answer given up.
    return f.frozenMs >= NO_STATUS_FROZEN_MS && f.statusAgeMs >= NO_STATUS_FROZEN_MS
      ? 'no_status' : null;
  }
  // APK #6 job 879fed (Azure, live stream): the position kept ADVANCING with the clock
  // past the real audio (44.35 s of 8.68 s) until the app went to the background; every
  // rule below needs a frozen position, so none fired. A position beyond the complete
  // audio is silence: the answer is over.
  if (f.position >= f.audioSeconds + PAST_END_S) return 'past_end';
  if (f.position >= f.audioSeconds - 0.35 && f.frozenMs >= END_FROZEN_MS) return 'at_end';
  if (f.position >= f.audioSeconds - NEAR_END_S && f.frozenMs >= NEAR_END_FROZEN_MS) return 'near_end';
  if (f.playedMs >= f.audioSeconds * 1000 + f.stalledMs + CEILING_MARGIN_MS &&
      f.frozenMs >= 1500) return 'ceiling';
  if (f.frozenMs >= STUCK_FROZEN_MS) return 'stuck';
  return null;
}

/** One line per playback event, for the phone diagnostics (Services/diagnostics.ts). */
export type SpeechDiag = (event: string, data: Record<string, unknown>) => void;


export class ContinuousSpeech {

  readonly job: SpeechJobRef;

  private callbacks: SpeechCallbacks;
  private player: AudioPlayer | null = null;
  private subscription: { remove: () => void } | null = null;
  private pollTimer: ReturnType<typeof setTimeout> | null = null;
  private startTimer: ReturnType<typeof setTimeout> | null = null;
  private stopped = false;
  private finished = false;
  private started = false;
  private stallStartedAt: number | null = null;
  private stallCheck: ReturnType<typeof setTimeout> | null = null;
  private lastPosition = 0;
  private lastPlaybackState = '';
  private lastAdvanceAt = Date.now();
  private recoveries = 0;
  private recovering = false;
  private endTimer: ReturnType<typeof setInterval> | null = null;
  private lastStatusAt = Date.now();     // last successful job-status answer
  // Option D (hands-free test 30 Nov: a warning destroyed an 84-s reading): an answer is
  // PAUSED in place while warnings play, then RESUMED. ExoPlayer's pause keeps the media
  // item, buffer and position (expo-audio AudioModule.kt "pause" -> player.ref.pause()).
  private paused = false;
  private pausedAt: number | null = null;
  private pausedMs = 0;                  // total time paused: never counted as playing time
  private pendingResumeAt: number | null = null;   // recovery finished while paused
  /** Wall clock of the last sign of life (position advanced / status answered): panel watchdog. */
  lastProgressAt = Date.now();

  readonly metrics: SpeechMetrics;

  constructor(
    job: SpeechJobRef,
    callbacks: SpeechCallbacks,
    requestedAt: number = Date.now()
  ) {
    this.job = job;
    this.callbacks = callbacks;
    this.metrics = {
      requestedAt,
      firstSoundAt: null,
      stalls: 0,
      stalledMs: 0,
      job: null,
      incomplete: false,
    };
  }


  // ======================================
  // START
  // ======================================

  async start(): Promise<void> {

    try {
      await setAudioModeAsync({
        playsInSilentMode: true,
        allowsRecording: false,
        interruptionMode: 'duckOthers',
        shouldPlayInBackground: false,
      });
    } catch (error) {
      console.warn('[SPEECH] Audio mode:', error);
    }

    if (this.stopped) return;

    this.setPhase('preparing');

    // The player is NOT created yet. Creating it before
    // the job has audio meant that, after a quota error,
    // Android's ExoPlayer kept retrying the failed audio
    // URL by itself. pollJob() creates the player only
    // when the server reports ready_to_start.
    this.pollJob();

    this.startTimer = setTimeout(() => {
      if (!this.started && !this.stopped) {
        this.fail(new BackendError(504, 'Speech did not start in time.'));
      }
    }, START_TIMEOUT_MS);
  }

  stop(): void {
    if (this.stopped) return;
    this.stopped = true;
    this.paused = false;
    this.pendingResumeAt = null;
    this.cleanup();
    this.setPhase('idle');
  }

  /** True while the answer waits (paused) for warnings to finish. */
  get isPaused(): boolean {
    return this.paused;
  }

  /**
   * Pause IN PLACE (same player, same position). While paused no end/stall/stuck rule
   * runs, no player is created or started, and a recovery only prepares the resume
   * point. Returns the position paused at (s), or null if nothing can be paused.
   */
  pause(): number | null {
    if (this.stopped || this.finished || this.paused) return null;
    const now = Date.now();
    this.paused = true;
    this.pausedAt = now;
    this.clearSuspectedStall();
    if (this.stallStartedAt !== null) {        // a running stall ends here (not an interruption)
      this.metrics.stalledMs += now - this.stallStartedAt;
      this.stallStartedAt = null;
    }
    let position = this.lastPosition;
    if (this.player) {
      try {
        const t = this.player.currentStatus?.currentTime ?? this.player.currentTime;
        if (typeof t === 'number' && t > position) position = t;
      } catch {
        // Released meanwhile: the last known position is used.
      }
      try {
        this.player.pause();
      } catch {
        // Ignore: resume() recreates the player if this one is gone.
      }
    }
    this.lastPosition = position;
    this.diag('paused', { position: +position.toFixed(2), started: this.started });
    return position;
  }

  /** Continue a paused answer exactly where it stopped (or where a recovery left it). */
  resume(): boolean {
    if (!this.paused) return false;
    const now = Date.now();
    if (this.pausedAt !== null) this.pausedMs += now - this.pausedAt;
    this.paused = false;
    this.pausedAt = null;
    if (this.stopped || this.finished) return false;
    this.lastAdvanceAt = now;                  // the pause was not a frozen player
    this.lastProgressAt = now;
    if (this.pendingResumeAt !== null) {
      const at = this.pendingResumeAt;
      this.pendingResumeAt = null;
      this.diag('resumed', { position: +at.toFixed(2), recreated: true, paused_s: +(this.pausedMs / 1000).toFixed(1) });
      this.createPlayer(at);
      return true;
    }
    if (this.player) {
      let position = this.lastPosition;
      try {
        this.player.play();
        const t = this.player.currentStatus?.currentTime ?? this.player.currentTime;
        if (typeof t === 'number') position = t;
      } catch {
        void this.onPlayerError('resume failed');
        return true;
      }
      this.diag('resumed', { position: +position.toFixed(2), paused_s: +(this.pausedMs / 1000).toFixed(1) });
    } else {
      // Paused before the first sound (or during a recovery): pollJob / the recovery
      // creates the player now that the pause is over.
      this.diag('resumed', { position: +this.lastPosition.toFixed(2), before_start: !this.started });
    }
    return true;
  }


  // ======================================
  // PLAYER
  // ======================================

  private createPlayer(resumeAt = 0): void {

    this.releasePlayer();

    try {
      // ExoPlayer streams the URL progressively and
      // starts as soon as it has buffered audio.
      this.player = createAudioPlayer(
        { uri: this.job.audioUrl, headers: authHeaders() },
        { updateInterval: 250 }
      );
    } catch (error) {
      this.fail(error);
      return;
    }

    const player = this.player;

    this.subscription = player.addListener(
      'playbackStatusUpdate',
      (status: AudioStatus) => this.onStatus(player, status)
    );

    if (resumeAt > 0) {
      // Resume after a network drop: the complete file is
      // seekable (HTTP Range), so continue where we stopped.
      player
        .seekTo(resumeAt)
        .catch((error) => console.warn('[SPEECH] Resume seek failed:', error))
        .finally(() => {
          if (this.player === player && !this.stopped && !this.paused) player.play();
        });
      return;
    }

    if (!this.paused) player.play();
  }

  private onStatus(player: AudioPlayer, status: AudioStatus): void {

    if (this.stopped || this.finished || player !== this.player) {
      return;
    }

    const nativeError = (status as AudioStatus & { error?: string | null }).error;

    if (nativeError) {
      void this.onPlayerError(nativeError);
      return;
    }

    if (status.playing && !status.isBuffering) {

      if (!this.started) {
        this.started = true;
        this.lastAdvanceAt = Date.now();
        this.metrics.firstSoundAt = Date.now();
        this.lastProgressAt = this.metrics.firstSoundAt;
        this.startEndCheck();
        this.diag('first_sound', {
          s: +((this.metrics.firstSoundAt - this.metrics.requestedAt) / 1000).toFixed(2),
          provider: this.metrics.job?.provider ?? null,
        });
        console.log(
          '[SPEECH] First sound after',
          ((this.metrics.firstSoundAt - this.metrics.requestedAt) / 1000).toFixed(2),
          's'
        );
      }

      if (this.stallStartedAt !== null) {
        this.metrics.stalledMs += Date.now() - this.stallStartedAt;
        this.stallStartedAt = null;
      }

      this.setPhase('playing');
    }

    // ExoPlayer briefly reports "buffering" in situations
    // that are NOT audible (e.g. the last moments of a live
    // stream whose final length is not known yet). The old
    // check counted every such report as an interruption,
    // which is why a warning appeared without any audible
    // cut. A real interruption = the playback POSITION stops
    // advancing for >= 300 ms before the end of the audio.
    const position = status.currentTime ?? 0;
    this.lastPlaybackState = status.playbackState;

    if (position > this.lastPosition + 0.01) {
      this.lastPosition = position;
      this.lastAdvanceAt = Date.now();
      this.lastProgressAt = this.lastAdvanceAt;
      this.clearSuspectedStall();
    }

    if (this.started && status.isBuffering && this.stallCheck === null && !this.paused) {

      this.stallCheck = setTimeout(() => {

        this.stallCheck = null;

        if (this.stopped || this.finished || this.paused) return;

        const totalAudio = this.metrics.job?.done
          ? this.metrics.job.audioSeconds
          : Number.POSITIVE_INFINITY;

        const nearEnd = this.lastPosition >= totalAudio - 0.4;
        const frozenMs = Date.now() - this.lastAdvanceAt;

        if (!nearEnd && frozenMs >= STALL_THRESHOLD_MS && this.stallStartedAt === null) {
          this.stallStartedAt = this.lastAdvanceAt;
          this.metrics.stalls += 1;
          console.warn(
            '[SPEECH] Audible interruption',
            this.metrics.stalls,
            '| position',
            this.lastPosition.toFixed(2),
            's of',
            Number.isFinite(totalAudio) ? totalAudio.toFixed(2) : 'unknown',
            's | frozen',
            frozenMs,
            'ms | player state',
            this.lastPlaybackState,
            '| server audio ready',
            this.metrics.job?.audioSeconds ?? '?',
            's | provider',
            this.metrics.job?.provider ?? '?',
            this.metrics.job?.model ?? ''
          );
          this.setPhase('waiting');
          this.diag('stall', { position: this.lastPosition, done: Boolean(this.metrics.job?.done) });
        } else {
          console.log(
            '[SPEECH] Ignored inaudible buffering report | position',
            this.lastPosition.toFixed(2),
            '| near end:',
            nearEnd
          );
        }
      }, STALL_THRESHOLD_MS);
    }

    if (status.didJustFinish || (this.started && status.playbackState === 'ended')) {
      this.clearSuspectedStall();
      this.complete(status.didJustFinish ? 'didJustFinish' : 'ended_event');
    }
  }

  /** The player's REAL state, read directly (expo-audio sends no events while buffering). */
  private sampleLivePlayer(now: number): void {
    const player = this.player;
    if (!player) return;
    try {
      const live = player.currentStatus;
      const position = live?.currentTime ?? player.currentTime ?? 0;
      if (position > this.lastPosition + 0.01) {
        this.lastPosition = position;
        this.lastAdvanceAt = now;
        this.lastProgressAt = now;
        if (this.stallStartedAt !== null && live?.playing && !live?.isBuffering) {
          this.metrics.stalledMs += now - this.stallStartedAt;
          this.stallStartedAt = null;
        }
      }
      if (live?.playbackState) this.lastPlaybackState = live.playbackState;
    } catch {
      // Player released meanwhile: the last known facts are used.
    }
  }

  private startEndCheck(): void {
    if (this.endTimer !== null) return;
    this.endTimer = setInterval(() => {
      if (this.stopped || this.finished || !this.started || this.recovering || this.paused) return;
      const now = Date.now();
      this.sampleLivePlayer(now);
      const job = this.metrics.job;
      const how = decideEnded({
        playbackState: this.lastPlaybackState,
        jobDone: Boolean(job?.done),
        audioSeconds: job?.audioSeconds ?? 0,
        position: this.lastPosition,
        frozenMs: now - this.lastAdvanceAt,
        playedMs: now - (this.metrics.firstSoundAt ?? now) - this.pausedMs,   // paused time is not playing time
        stalledMs: this.metrics.stalledMs,          // completed stalls only (see above)
        statusAgeMs: now - this.lastStatusAt,
      });
      if (how === 'stuck') {
        // Complete audio on the server, but this player stopped moving: a new
        // player continues at the same position (same path as a network drop).
        this.diag('stuck_player', { position: this.lastPosition, state: this.lastPlaybackState });
        this.lastAdvanceAt = now;                   // one recovery per 8 s at most
        void this.onPlayerError('position frozen 8 s with the complete audio on the server');
        return;
      }
      if (how) {
        console.log('[SPEECH] End of playback inferred (' + how + ') at',
          this.lastPosition.toFixed(2), 's of', (job?.audioSeconds ?? 0).toFixed(2), 's');
        this.clearSuspectedStall();
        this.complete(how);
      }
    }, END_CHECK_MS);
  }

  private diag(event: string, data: Record<string, unknown> = {}): void {
    try {
      this.callbacks.onDiag?.(event, { job: this.job.id.slice(0, 6), ...data });
    } catch {
      // Diagnostics never break playback.
    }
  }

  private clearSuspectedStall(): void {
    if (this.stallCheck !== null) {
      clearTimeout(this.stallCheck);
      this.stallCheck = null;
    }
  }

  private async onPlayerError(message: string): Promise<void> {

    console.warn('[SPEECH] Player error:', message);
    this.diag('player_error', { message: String(message).slice(0, 120), position: this.lastPosition });

    // Stop the failed player now, so it cannot keep retrying
    // the URL in the background while we recover.
    if (this.recovering) return;          // one recovery at a time
    this.recovering = true;

    const resumeAt = this.started ? Math.max(0, this.lastPosition - 0.3) : 0;
    this.releasePlayer();
    this.setPhase('waiting');

    if (this.recoveries >= MAX_RECOVERIES) {
      this.fail(new Error(`Audio playback failed: ${message}`));
      return;
    }
    this.recoveries += 1;

    // Typical cause: the Wi-Fi dropped for a moment. Keep
    // checking (the network may be down) until the server has
    // the COMPLETE answer, then continue from the last
    // position in the same voice.
    const giveUpAt = Date.now() + RECOVERY_WINDOW_MS;

    while (!this.stopped && Date.now() < giveUpAt) {
      const latest = await this.safeStatus();

      if (latest?.error && !latest.audioSeconds) {
        this.fail(new BackendError(latest.error.status, latest.error.message));
        return;
      }

      if (latest) {
        this.lastStatusAt = Date.now();
        this.metrics.job = latest;
      }
      if (latest?.done && latest.audioSeconds > 0) {
        if (this.started && resumeAt >= latest.audioSeconds - 0.4) {
          // The "error" came at the very end: nothing is left to play.
          this.recovering = false;
          this.complete('error_at_end');
          return;
        }
        this.diag('recover', { at: +resumeAt.toFixed(2), of: latest.audioSeconds, attempt: this.recoveries,
                               deferred: this.paused });
        console.log('[SPEECH] Recovering playback at', resumeAt.toFixed(2), 's');
        this.recovering = false;
        if (this.paused) {
          // A warning is playing: never start the answer now; resume() continues here.
          this.pendingResumeAt = resumeAt;
          return;
        }
        this.createPlayer(resumeAt);
        return;
      }

      await new Promise((resolve) => setTimeout(resolve, 700));
    }

    if (!this.stopped) {
      this.fail(new Error(`Audio playback failed: ${message}`));
    }
  }


  // ======================================
  // JOB STATUS (errors + metrics)
  // ======================================

  private async safeStatus(): Promise<SpeechJobStatus | null> {
    try {
      return await getSpeechJobStatus(this.job);
    } catch {
      return null;
    }
  }

  private pollJob(): void {

    this.pollTimer = setTimeout(async () => {

      if (this.stopped || this.finished) return;

      let status: SpeechJobStatus | null = null;
      let networkError = false;

      try {
        status = await getSpeechJobStatus(this.job);
      } catch (error) {
        // Network blip: keep polling (the start timeout still
        // applies). Previously this was mistaken for a 404.
        networkError = true;
        console.warn('[SPEECH] Status check failed:', error);
      }

      if (this.stopped || this.finished) return;

      if (status === null && !networkError && !this.started) {
        // A real 404: job expired or the server restarted.
        this.fail(new BackendError(404, 'Speech job not found.'));
        return;
      }

      if (status) {
        this.metrics.job = status;
        this.lastStatusAt = Date.now();
        this.lastProgressAt = this.lastStatusAt;
        if (status.done && this.stallStartedAt !== null &&
            this.lastPosition >= status.audioSeconds - 0.5) {
          // The "interruption" was the player reaching the end before the server
          // had marked the audio complete: it was the END, not an audible cut.
          this.stallStartedAt = null;
          this.metrics.stalls = Math.max(0, this.metrics.stalls - 1);
        }

        // Terminal error before any audio (e.g. daily
        // quota): stop immediately. No player was created,
        // so nothing retries in the background.
        if (status.error && !this.player) {
          this.fail(new BackendError(status.error.status, status.error.message));
          return;
        }

        // Only the FIRST start happens here; after a network
        // drop, onPlayerError() resumes at the saved position.
        if (
          !this.player &&
          !this.started &&
          !this.recovering &&
          !this.paused &&                  // paused before the first sound: start after resume()
          (status.readyToStart || (status.done && !status.error))
        ) {
          this.createPlayer();
        }
      }

      if (!status?.done || !this.started) {
        this.pollJob();
      }

    }, this.player ? STATUS_POLL_AFTER_START_MS : STATUS_POLL_BEFORE_START_MS);
  }


  // ======================================
  // END STATES
  // ======================================

  private complete(how = 'unknown'): void {

    if (this.finished) return;

    this.finished = true;
    // APK #10 (S3): Azure failed at 104 of ~114 s, the stream just ended, and this was reported
    // as a normal end. The end of the audio is only "finished" if the laptop finished the TEXT:
    // when its final status is not known yet, ask once (bounded by the status timeout).
    if (!this.metrics.job?.done) {
      void this.safeStatus().then((latest) => {
        if (latest) this.metrics.job = latest;
        this.finishComplete(how);
      });
      return;
    }
    this.finishComplete(how);
  }

  private finishComplete(how: string): void {

    if (this.stopped) return;                 // stopped while the last status was fetched
    this.metrics.incomplete = Boolean(this.metrics.job?.incomplete);
    this.diag('end', {
      how,
      incomplete: this.metrics.incomplete,
      ...(this.metrics.incomplete ? { error_status: this.metrics.job?.error?.status ?? null } : {}),
      position: +this.lastPosition.toFixed(2),
      audio: this.metrics.job?.audioSeconds ?? null,
      done: Boolean(this.metrics.job?.done),
      state: this.lastPlaybackState,
      stalls: this.metrics.stalls,
      first_sound_s: this.metrics.firstSoundAt
        ? +((this.metrics.firstSoundAt - this.metrics.requestedAt) / 1000).toFixed(2) : null,
      played_s: this.metrics.firstSoundAt ? +((Date.now() - this.metrics.firstSoundAt) / 1000).toFixed(1) : 0,
      paused_s: +(this.pausedMs / 1000).toFixed(1),
    });

    if (this.stallStartedAt !== null) {
      this.metrics.stalledMs += Date.now() - this.stallStartedAt;
      this.stallStartedAt = null;
    }

    console.log('[SPEECH] Metrics:', JSON.stringify({
      firstSound_s: this.metrics.firstSoundAt
        ? (this.metrics.firstSoundAt - this.metrics.requestedAt) / 1000
        : null,
      interruptions: this.metrics.stalls,
      interrupted_s: this.metrics.stalledMs / 1000,
      job: this.metrics.job,
    }));

    this.cleanup();
    this.setPhase('finished');
    this.callbacks.onFinished?.(this.metrics);
  }

  private fail(error: unknown): void {

    if (this.finished || this.stopped) return;

    this.finished = true;
    this.diag('fail', {
      message: error instanceof Error ? error.message.slice(0, 120) : String(error).slice(0, 120),
      started: this.started, position: this.lastPosition,
    });
    this.cleanup();
    this.setPhase('failed');
    this.callbacks.onError?.(error, this.started);
  }

  private setPhase(phase: SpeechPhase): void {
    this.callbacks.onPhase?.(phase);
  }

  private releasePlayer(): void {
    try {
      this.subscription?.remove();
    } catch {
      // Ignore.
    }
    this.subscription = null;

    if (this.player) {
      try {
        this.player.pause();
      } catch {
        // Ignore.
      }
      try {
        this.player.remove();
      } catch {
        // Ignore.
      }
      this.player = null;
    }
  }

  private cleanup(): void {
    this.clearSuspectedStall();
    if (this.endTimer !== null) {
      clearInterval(this.endTimer);
      this.endTimer = null;
    }
    if (this.pollTimer !== null) {
      clearTimeout(this.pollTimer);
      this.pollTimer = null;
    }
    if (this.startTimer !== null) {
      clearTimeout(this.startTimer);
      this.startTimer = null;
    }
    this.releasePlayer();
  }
}
