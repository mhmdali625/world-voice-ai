/**
 * Who may speak, and when: the assistant's ANSWER and the obstacle WARNINGS (Option D).
 *
 * Hands-free test 30 Nov 2026 (snapshot handsfree_snapshot_20261130_034203): a warning that
 * arrived during an 84-s reading STOPPED the reading for good (stopSpeech), and two warnings
 * held back by the laptop expired unspoken. Now:
 *   - a warning PAUSES a playing answer in place (ContinuousSpeech.pause: same player, same
 *     position), warnings play one after another (FIFO, each id at most once), and the
 *     answer RESUMES where it paused once no valid warning is left;
 *   - before each further warning the queue is re-validated against a FRESH poll of the
 *     laptop (it re-checks that the obstacle is still in view and not expired); a queued
 *     warning the laptop no longer lists is dropped with a reason, never played late;
 *   - an answer that becomes ready while warnings play waits for them;
 *   - a warning takes the microphone first (the panel's prepareForAudio closes and discards any
 *     open recording, warningMic.ts), and the microphone is opened again only when everything
 *     has finished (`onIdle`).
 * Pure logic with injected dependencies: tested without a phone (tests/playbackCoordinator.harness.cjs).
 */

export type SessionCallbacks = {
  onFirstSound?: () => void;
  /** incomplete = the audio ended but the laptop never generated the end of the text. */
  onFinished?: (incomplete?: boolean) => void;
  onError?: (heardAnything: boolean) => void;
};

/** What the coordinator needs from a player session (ContinuousSpeech satisfies it). */
export interface PlaybackSession {
  start(): void | Promise<void>;
  stop(): void;
  pause(): number | null;
  resume(): boolean;
  readonly isPaused: boolean;
  lastProgressAt: number;
}

export type CoordinatedAlert = {
  id: string;
  message: string;
  language: string;
  expires_in: number;
};

export type CoordinatorDeps<Job> = {
  createSession: (job: Job, kind: 'answer' | 'warning', callbacks: SessionCallbacks) => PlaybackSession;
  createWarningJob: (alert: CoordinatedAlert) => Promise<Job>;
  ack: (id: string, event: 'spoken' | 'skipped', reason?: string) => void;
  /** Ask the laptop for the warnings valid NOW (the answer comes back through offer()). */
  requestPoll: () => void;
  /** Free the audio path (close the microphone) before a warning plays. false = do not play now
   *  (the warning waits at the front of the queue; the panel no longer returns it, warningMic.ts). */
  prepareForAudio: () => Promise<boolean>;
  /** A warning is about to be spoken (panel: text on screen + alert tone). */
  onWarningStart?: (alert: CoordinatedAlert) => void;
  /** The screen reader speaks it instead of our voice (TalkBack on): true = done, acked by the panel. */
  speakWithoutVoice?: (alert: CoordinatedAlert) => boolean;
  /** The answer ended (true = finished, false = failed; heard = something was audible;
   *  incomplete = it played to its end, but the end of the text was never generated). */
  onAnswerEnded: (finished: boolean, heard: boolean, incomplete?: boolean) => void;
  /** Nothing is playing, waiting or queued any more: the only place listening may start again. */
  onIdle: () => void;
  diag: (event: string, data: Record<string, unknown>) => void;
  now?: () => number;
  setTimer?: (fn: () => void, ms: number) => unknown;
  clearTimer?: (handle: unknown) => void;
};

type Queued = { alert: CoordinatedAlert; receivedAt: number };

/** After a warning, the fresh poll must answer within this time; otherwise the answer resumes
 *  and the queue waits for the next poll (an unconfirmed warning is never played). */
export const FRESH_POLL_WAIT_MS = 3000;
/** A warning is played only while the laptop's validity window is still open. */
const MIN_REMAINING_S = 0.5;

export class PlaybackCoordinator<Job> {
  private deps: CoordinatorDeps<Job>;
  private now: () => number;
  private setTimer: (fn: () => void, ms: number) => unknown;
  private clearTimer: (handle: unknown) => void;

  private answer: { session: PlaybackSession; heard: boolean } | null = null;
  private pendingAnswer: { job: Job; onFirstSound?: () => void } | null = null;
  private warning: { id: string; session: PlaybackSession | null; heard: boolean } | null = null;
  private queue: Queued[] = [];
  private spoken = new Set<string>();
  private awaitingFreshPoll = false;
  private queueUnconfirmed = false;
  private freshTimer: unknown = null;
  private generation = 0;               // stopAll() invalidates every pending async step
  private warningsClosed = false;       // camera + microphone stopped by the user (closeWarnings)
  private needIdle = false;             // onIdle fires once per busy -> idle transition, not per poll

  constructor(deps: CoordinatorDeps<Job>) {
    this.deps = deps;
    this.now = deps.now ?? (() => Date.now());
    this.setTimer = deps.setTimer ?? ((fn, ms) => setTimeout(fn, ms));
    this.clearTimer = deps.clearTimer ?? ((h) => clearTimeout(h as ReturnType<typeof setTimeout>));
  }

  // ---------------- state for the panel ----------------

  /** Anything playing, waiting to play or queued (the microphone must stay closed). */
  isBusy(): boolean {
    return this.answer !== null || this.warning !== null || this.pendingAnswer !== null ||
      this.queue.length > 0 || this.awaitingFreshPoll;
  }

  get answerActive(): boolean {
    return this.answer !== null || this.pendingAnswer !== null;
  }

  get answerPaused(): boolean {
    return this.answer?.session.isPaused ?? false;
  }

  get warningPlaying(): boolean {
    return this.warning !== null;
  }

  /** A safety warning is playing, queued, or being re-validated after one (an Ask press is held). */
  get warningsPending(): boolean {
    return this.warning !== null || this.queue.length > 0 || this.awaitingFreshPoll;
  }

  /** Last sign of life of what is audible now (panel watchdog). null = nothing should move. */
  progressAt(): number | null {
    if (this.warning?.session) return this.warning.session.lastProgressAt;
    if (this.answer && !this.answer.session.isPaused) return this.answer.session.lastProgressAt;
    return null;
  }

  queuedIds(): string[] {
    return this.queue.map((q) => q.alert.id);
  }

  // ---------------- answers ----------------

  /** Play an answer now, or right after the warnings that are playing / queued. */
  playAnswer(job: Job, onFirstSound?: () => void): void {
    this.stopAnswer();
    this.pendingAnswer = { job, onFirstSound };
    this.needIdle = true;
    if (this.warning !== null || (this.queue.length > 0 && !this.queueUnconfirmed) || this.awaitingFreshPoll) {
      this.deps.diag('answer_waits', { queued: this.queue.length, warning: this.warning?.id ?? null });
      return;
    }
    this.startPendingAnswer();
  }

  private startPendingAnswer(): void {
    const pending = this.pendingAnswer;
    if (!pending) return;
    this.pendingAnswer = null;
    const entry: { session: PlaybackSession; heard: boolean } = { session: null as unknown as PlaybackSession, heard: false };
    entry.session = this.deps.createSession(pending.job, 'answer', {
      onFirstSound: () => {
        entry.heard = true;
        pending.onFirstSound?.();
      },
      onFinished: (incomplete) => {
        if (this.answer !== entry) return;
        this.answer = null;
        if (incomplete) this.deps.diag('answer_incomplete', {});
        this.deps.onAnswerEnded(true, true, Boolean(incomplete));
        this.pump();
      },
      onError: (heard) => {
        if (this.answer !== entry) return;
        this.answer = null;
        this.deps.onAnswerEnded(false, heard || entry.heard);
        this.pump();
      },
    });
    this.answer = entry;
    void entry.session.start();
  }

  private stopAnswer(): void {
    if (this.answer) {
      const session = this.answer.session;
      this.answer = null;
      session.stop();
    }
    this.pendingAnswer = null;
  }

  // ---------------- warnings ----------------

  /**
   * A FRESH poll result (the laptop's warnings valid now, oldest first). Queues the new ones,
   * drops queued ones the laptop no longer lists, and plays when `canPlay` (false while the
   * user is speaking). Returns the alerts queued for the first time (the panel shows them).
   */
  offer(alerts: CoordinatedAlert[], receivedAt: number, canPlay: boolean): CoordinatedAlert[] {
    if (this.warningsClosed) {
      // Camera stopped by the user: no warning is queued or started any more. A fresh poll
      // still ends the wait after a warning that was allowed to finish.
      this.awaitingFreshPoll = false;
      this.queueUnconfirmed = false;
      if (this.freshTimer !== null) { this.clearTimer(this.freshTimer); this.freshTimer = null; }
      this.pump();
      return [];
    }
    const valid = new Set(alerts.map((a) => a.id));
    for (const q of this.queue.filter((x) => !valid.has(x.alert.id))) {
      this.deps.diag('warning_dropped', { id: q.alert.id, reason: 'no longer valid on the laptop (withdrawn or expired)' });
    }
    this.queue = this.queue.filter((q) => valid.has(q.alert.id));
    for (const q of this.queue) {                     // refreshed validity window
      const fresh = alerts.find((a) => a.id === q.alert.id);
      if (fresh) { q.alert = fresh; q.receivedAt = receivedAt; }
    }
    const added: CoordinatedAlert[] = [];
    for (const alert of alerts) {
      if (this.spoken.has(alert.id) || this.warning?.id === alert.id) continue;
      if (this.queue.some((q) => q.alert.id === alert.id)) continue;
      if (!(alert.expires_in > MIN_REMAINING_S)) continue;
      this.queue.push({ alert, receivedAt });
      added.push(alert);
    }
    this.awaitingFreshPoll = false;
    this.queueUnconfirmed = false;
    if (this.freshTimer !== null) { this.clearTimer(this.freshTimer); this.freshTimer = null; }
    if (canPlay) this.pump();
    return added;
  }

  /** The panel's poll failed: nothing new is known. Do not play unconfirmed warnings. */
  pollFailed(): void {
    if (this.awaitingFreshPoll) this.endFreshWait('poll failed');
  }

  /** Something that kept audio back has ended (e.g. the user's question was sent). */
  pump(): void {
    if (this.warning !== null || this.awaitingFreshPoll) return;
    if (this.queue.length > 0 && !this.queueUnconfirmed && !this.warningsClosed) {
      const next = this.queue.shift() as Queued;
      void this.playWarning(next);
      return;
    }
    if (this.answer && this.answer.session.isPaused) {
      this.answer.session.resume();
      this.deps.diag('answer_resumed_after_warnings', { queued_unconfirmed: this.queue.length });
      return;
    }
    if (this.pendingAnswer) {
      this.startPendingAnswer();
      return;
    }
    if (!this.answer && this.queue.length === 0 && this.needIdle) {
      this.needIdle = false;
      this.deps.onIdle();
    }
  }

  private async playWarning(item: Queued): Promise<void> {
    const generation = this.generation;
    const { alert } = item;
    this.warning = { id: alert.id, session: null, heard: false };
    this.spoken.add(alert.id);
    this.needIdle = true;
    if (this.answer && !this.answer.session.isPaused) {
      const at = this.answer.session.pause();
      this.deps.diag('answer_paused_for_warning', { id: alert.id, position: at === null ? null : +at.toFixed(2) });
    }
    const free = await this.deps.prepareForAudio();
    if (generation !== this.generation) return;
    if (!free) {
      // The user started speaking: this warning waits (front of the queue), shown already.
      this.spoken.delete(alert.id);
      this.queue.unshift(item);
      this.warning = null;
      this.deps.diag('warning_waits_for_user', { id: alert.id });
      return;
    }
    this.deps.onWarningStart?.(alert);
    if (this.deps.speakWithoutVoice?.(alert)) {
      this.warning.heard = true;
      this.finishWarning(alert.id);
      return;
    }
    let job: Job;
    try {
      job = await this.deps.createWarningJob(alert);
    } catch {
      if (generation !== this.generation) return;
      this.deps.ack(alert.id, 'skipped', 'voice unavailable (shown + tone only)');
      this.finishWarning(alert.id);
      return;
    }
    if (generation !== this.generation) return;
    if (this.now() > item.receivedAt + alert.expires_in * 1000) {
      this.deps.ack(alert.id, 'skipped', 'expired while the voice was prepared (shown + tone only)');
      this.finishWarning(alert.id);
      return;
    }
    const entry: { id: string; session: PlaybackSession | null; heard: boolean } = { id: alert.id, session: null, heard: false };
    const session = this.deps.createSession(job, 'warning', {
      onFirstSound: () => {
        entry.heard = true;
        this.deps.ack(alert.id, 'spoken');
      },
      onFinished: () => {
        if (this.warning !== entry) return;
        if (!entry.heard) this.deps.ack(alert.id, 'skipped', 'voice unavailable (shown + tone only)');
        this.finishWarning(alert.id);
      },
      onError: () => {
        if (this.warning !== entry) return;
        if (!entry.heard) this.deps.ack(alert.id, 'skipped', 'voice unavailable (shown + tone only)');
        this.finishWarning(alert.id);
      },
    });
    entry.session = session;
    this.warning = entry;
    void session.start();
  }

  /** One warning is over: re-validate the rest with a fresh poll before anything else plays. */
  private finishWarning(id: string): void {
    if (this.warning?.id !== id) return;
    this.warning = null;
    this.awaitingFreshPoll = true;
    this.deps.diag('warning_done', { id, queued: this.queue.length });
    if (this.freshTimer !== null) this.clearTimer(this.freshTimer);
    this.freshTimer = this.setTimer(() => {
      this.freshTimer = null;
      if (this.awaitingFreshPoll) this.endFreshWait('no fresh poll in time');
    }, FRESH_POLL_WAIT_MS);
    this.deps.requestPoll();
  }

  private endFreshWait(reason: string): void {
    this.awaitingFreshPoll = false;
    if (this.queue.length > 0) {
      this.queueUnconfirmed = true;           // played only if the next poll still lists them
      this.deps.diag('warning_queue_unconfirmed', { ids: this.queue.map((q) => q.alert.id), reason });
    }
    this.pump();
  }

  /**
   * "Stop Speaking" / a new question (approved 30 Nov 2026): stops the ANSWER (playing, paused for
   * a warning, or waiting to start) and NEVER a safety warning: the one speaking finishes, queued
   * ones still play. With no warning pending it ends like stopAll (the caller re-arms listening);
   * otherwise onIdle follows the last warning as usual.
   */
  stopAnswerOnly(reason: string): void {
    const had = this.answer !== null || this.pendingAnswer !== null;
    this.stopAnswer();
    if (!this.warningsPending) this.needIdle = false;
    if (had) this.deps.diag('answer_stopped', { reason, warnings_continue: this.warningsPending });
  }

  // ---------------- camera stopped by the user ----------------

  /**
   * APK #11 T2b (15:59:18): a warning received 0.2 s before "Stop camera and microphone" was
   * still spoken after it. From now on no warning STARTS: queued ones and one still being
   * prepared (not yet audible) are skipped with `reason`; one already speaking finishes (never
   * cut mid-sentence) and nothing follows it. Answers are not affected.
   */
  closeWarnings(reason: string): void {
    if (this.warningsClosed) return;
    this.warningsClosed = true;
    const skipped: string[] = [];
    for (const q of this.queue) {
      this.spoken.add(q.alert.id);
      this.deps.ack(q.alert.id, 'skipped', reason);
      skipped.push(q.alert.id);
    }
    this.queue = [];
    this.queueUnconfirmed = false;
    if (this.warning && !this.warning.heard) {
      const w = this.warning;
      this.warning = null;
      this.generation += 1;                  // its voice preparation stops (only warnings use it)
      w.session?.stop();
      this.deps.ack(w.id, 'skipped', reason);
      skipped.push(w.id);
      this.pump();                           // a paused answer continues / idle as usual
    }
    this.deps.diag('warnings_closed', { skipped, speaking: this.warning?.id ?? null, reason });
  }

  /** The camera runs again: warnings are delivered normally. */
  openWarnings(): void {
    this.warningsClosed = false;
  }

  // ---------------- stop ----------------

  /** The user stopped (or the panel closes): nothing plays any more; queued warnings are
   *  reported as skipped with the reason. Does NOT call onIdle (the caller decides). */
  stopAll(reason: string): void {
    this.generation += 1;
    if (this.freshTimer !== null) { this.clearTimer(this.freshTimer); this.freshTimer = null; }
    this.awaitingFreshPoll = false;
    this.queueUnconfirmed = false;
    this.needIdle = false;
    if (this.warning) {
      const w = this.warning;
      this.warning = null;
      w.session?.stop();
      if (!w.heard) this.deps.ack(w.id, 'skipped', reason);
    }
    for (const q of this.queue) {
      this.spoken.add(q.alert.id);           // shown already; never played after a stop
      this.deps.ack(q.alert.id, 'skipped', reason);
    }
    this.queue = [];
    this.stopAnswer();
  }
}
