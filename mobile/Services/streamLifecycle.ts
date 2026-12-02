// ========================================
// CAMERA STREAM LIFECYCLE DECISIONS
// ========================================
//
// Pure logic (no React / native code) behind the camera recovery, tested
// on the laptop by tests/streamLifecycle.harness.cjs.
//
// 1. AppLifecycle: Android takes the camera away from an app that really
//    left the screen (Home, another app). Short pauses - a system
//    permission activity, a system overlay - also report "background" for a
//    moment but leave the camera running. The camera is released only if the
//    app is STILL in the background after a short grace period; coming back
//    within it keeps the stream (restarted only if the camera track died).
//
// 2. decideStall: the server says it receives no pictures. Restart the
//    CAMERA only if the phone's own camera stopped producing frames;
//    otherwise the camera is fine and only the connection is redone.
//
// 3. RecoveryLock: one recovery at a time (AppState, stall watchdog and
//    reconnection never close each other's fresh stream).

export type LifecycleActions = {
  /** Release the camera and the connection (app really in the background). */
  release: () => void;
  /** Start camera + connection again (same as the auto-start). */
  restart: (reason: string) => void;
  /** The user wants the assistant streaming (not stopped by the user). */
  streamingWanted: () => boolean;
  /** The local camera track is still live. */
  cameraLive: () => boolean;
};

type Timers = {
  set: (fn: () => void, ms: number) => unknown;
  clear: (handle: unknown) => void;
  /** Wall clock (ms); tests pass their own. */
  now?: () => number;
};

export const BACKGROUND_GRACE_MS = 1500;

export class AppLifecycle {
  private releaseTimer: unknown = null;
  private released = false;
  private resumeWanted = false;
  private backgroundAt: number | null = null;
  /** For tests / diagnostics. */
  stats = { shortPauses: 0, releases: 0, restarts: 0 };

  constructor(
    private readonly actions: LifecycleActions,
    private readonly graceMs: number = BACKGROUND_GRACE_MS,
    private readonly timers: Timers = {
      set: (fn, ms) => setTimeout(fn, ms),
      clear: handle => clearTimeout(handle as ReturnType<typeof setTimeout>),
      now: () => Date.now(),
    }
  ) {}

  private clock(): number {
    return this.timers.now ? this.timers.now() : Date.now();
  }

  onAppState(state: string): void {
    if (state === 'background') {
      if (this.releaseTimer !== null || this.released) return;
      this.backgroundAt = this.clock();
      this.resumeWanted = this.actions.streamingWanted();
      if (!this.resumeWanted) return;                 // nothing streaming: nothing to release
      this.releaseTimer = this.timers.set(() => {
        this.releaseTimer = null;
        this.released = true;
        this.stats.releases += 1;
        this.actions.release();
      }, this.graceMs);
    } else if (state === 'active') {
      const awayMs = this.backgroundAt === null ? 0 : this.clock() - this.backgroundAt;
      this.backgroundAt = null;
      if (this.releaseTimer !== null && awayMs >= this.graceMs) {
        // APK #8 phone test: Android PAUSES JavaScript timers in the background, so the release
        // timer had not fired after 10-20 s away; the return counted as a "short pause", the
        // track still said "live" but delivered nothing, and the stall check restarted the
        // camera only ~9 s later. A pause measured by the CLOCK as long = real background:
        // camera + connection restarted at once (restart takes < 1 s on the phone).
        this.timers.clear(this.releaseTimer);
        this.releaseTimer = null;
        this.stats.releases += 1;
        if (this.resumeWanted && this.actions.streamingWanted()) {
          this.stats.restarts += 1;
          this.actions.restart('Reopening the camera...');
        }
        return;
      }
      if (this.releaseTimer !== null) {
        // Short pause (permission activity, overlay): the stream stays.
        this.timers.clear(this.releaseTimer);
        this.releaseTimer = null;
        this.stats.shortPauses += 1;
        if (!this.actions.cameraLive() && this.actions.streamingWanted()) {
          this.stats.restarts += 1;
          this.actions.restart('The camera stopped - restarting it...');
        }
        return;
      }
      if (this.released) {
        this.released = false;
        if (this.resumeWanted) {
          this.stats.restarts += 1;
          this.actions.restart('Reopening the camera...');
        }
      }
    }
  }
}

export type StallDecision = 'none' | 'reconnect' | 'restart_camera';

/**
 * `frozenPolls`: consecutive server polls without pictures.
 * `localFramesAdvancing`: the phone's encoder produced new frames since the last poll
 * (null = unknown on this phone). `cameraLive`: local track readyState is "live".
 */
export function decideStall(frozenPolls: number, localFramesAdvancing: boolean | null,
                            cameraLive: boolean, serverLagS = 0): StallDecision {
  if (frozenPolls < 2) return 'none';
  if (!cameraLive || localFramesAdvancing === false) return 'restart_camera';
  // Phone test APK #5 (offline): the LAPTOP was blocked (local AI at full CPU), its
  // frames looked old although the phone kept sending; the phone reconnected and
  // the question in flight was lost. A blocked server is not a broken connection.
  if (serverLagS >= SERVER_BLOCKED_LAG_S) return 'none';
  return 'reconnect';                                  // camera fine: only the connection is broken
}

export const SERVER_BLOCKED_LAG_S = 2;

export class RecoveryLock {
  private busy = false;

  /** Runs `task` unless another recovery is running; returns false if skipped. */
  async run(task: () => Promise<void>): Promise<boolean> {
    if (this.busy) return false;
    this.busy = true;
    try {
      await task();
    } finally {
      this.busy = false;
    }
    return true;
  }

  get running(): boolean {
    return this.busy;
  }

  private queued: { task: () => Promise<void>; stillNeeded: () => boolean } | null = null;

  /**
   * Like run(), but a request that arrives DURING another recovery is not lost
   * (APK #5: "camera lost after reopening, manual restart needed" - a restart
   * requested while an earlier recovery was still running was simply dropped).
   * It runs once afterwards, only if `stillNeeded()` (e.g. the camera is still dead).
   */
  async runOrQueue(task: () => Promise<void>, stillNeeded: () => boolean): Promise<boolean> {
    if (this.busy) {
      this.queued = { task, stillNeeded };
      return false;
    }
    let ran = await this.run(task);
    while (this.queued) {
      const next = this.queued;
      this.queued = null;
      if (next.stillNeeded()) ran = (await this.run(next.task)) || ran;
    }
    return ran;
  }
}

/** Promise with a deadline (a camera start that never answers must not block recovery). */
export function withTimeout<T>(promise: Promise<T>, ms: number, what: string): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | null = null;
  const deadline = new Promise<never>((_, reject) => {
    timer = setTimeout(() => reject(new Error(`${what} did not answer within ${ms / 1000} s`)), ms);
  });
  return Promise.race([promise, deadline]).finally(() => { if (timer) clearTimeout(timer); });
}

/** Supervisor backoff: 3 s, 6 s, 12 s, max 20 s between automatic camera restarts. */
export function supervisorDelayMs(consecutiveFailures: number): number {
  return Math.min(3000 * Math.pow(2, Math.max(0, consecutiveFailures)), 20000);
}
