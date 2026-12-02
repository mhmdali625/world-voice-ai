// ========================================
// VOICE ACTIVITY DETECTION (hands-free mode)
// ========================================
//
// Decides from the microphone level (expo-audio metering, dB) when the
// user STARTED and FINISHED speaking, so hands-free mode can send the
// question without a tap. Pure logic (no React / native code), tested
// on the laptop by tests/voiceActivity.harness.cjs.
//
// Android metering = 20*log10(MediaRecorder.getMaxAmplitude() / 32767): the
// peak since the last read, -160 when the microphone delivered nothing.
//
// The phone only finds the START and END of sound that may be speech. Whether
// it IS a human voice is decided on the laptop by the neural speech detector
// (Silero, local, no cloud quota), which also cuts the question out of a long
// recording. So the phone never throws a recording away because it "looks
// like noise": that rule (APK #6 `steady_noise`) also threw away real questions.
//
// APK #6 phone test (diagnostics, CONFIRMED in this code):
//   - every window discarded as "steady noise" had a threshold of -40..-50 dB,
//     the real questions -30..-39 dB: the room level was calibrated in the
//     first 300 ms after the recorder started, then FROZEN as soon as anything
//     crossed it. A too-low calibration = the whole 15-s window "voiced" (gaps
//     0), and a question spoken inside it was discarded with it;
//   - the 15-s limit counted from the window start, not from the speech start
//     (a question begun at 12 s was cut 3 s later);
//   - "no speech" could fire while a question was just starting;
//   - single 0 dB readings appeared in windows whose recording peaked at
//     -18..-40 dBFS: metering glitches, not sound.
// Now: the room level is tracked CONTINUOUSLY from all readings (it may rise
// only slowly while speech is heard), the first readings after the recorder
// starts are ignored, isolated glitch readings are ignored, the length limit
// counts from the speech start, and the level carries over between windows.

export type VadEvent =
  | 'none'
  | 'speech_start'
  | 'speech_end'      // sound stopped: send it (the laptop decides whether it was a question)
  | 'no_speech'       // nothing for noSpeechMs: discard, listen again
  | 'max_length'      // sound for maxSpeechMs without an end: send what was recorded
  | 'mic_stalled';    // the microphone delivers no sound at all: restart it

export type VadConfig = {
  warmupMs: number;        // readings right after the recorder starts are not used
  calibrationMs: number;
  marginDb: number;        // speech = room level + marginDb ...
  minLevelDb: number;      // ... at least this loud
  maxThresholdDb: number;  // ... and the threshold is never above this
  floorWindowMs: number;   // room level = low percentile of the recent readings
  floorPercentile: number;
  riseDbPerSWhileSpeech: number;  // room level may rise this fast while sound is heard
  riseDbPerSQuiet: number;
  glitchDb: number;        // a reading this loud, far above its neighbours, is a glitch
  startMs: number;         // sound for this long -> speech started
  gapMs: number;           // gaps between syllables shorter than this are still speech
  silenceMs: number;       // quiet this long after speech -> finished
  minSpeechMs: number;     // shorter bursts (a cough, a click) are ignored
  noSpeechMs: number;      // nothing heard: the window is renewed (silently)
  maxSpeechMs: number;     // counted from the speech START
  maxWindowMs: number;     // absolute safety limit of one recording
  noMeteringMs: number;    // phone gives no levels: fixed recording window
  stalledMs: number;       // only "no sound" (-160 dB) this long -> microphone stalled
};

export const DEFAULT_VAD: VadConfig = {
  warmupMs: 400,
  calibrationMs: 300,
  marginDb: 9,
  minLevelDb: -50,
  maxThresholdDb: -30,
  floorWindowMs: 3000,
  floorPercentile: 0.1,
  riseDbPerSWhileSpeech: 3,
  riseDbPerSQuiet: 12,
  glitchDb: -3,
  startMs: 200,
  gapMs: 250,
  silenceMs: 1200,
  minSpeechMs: 400,
  noSpeechMs: 20000,
  maxSpeechMs: 15000,
  maxWindowMs: 30000,
  noMeteringMs: 7000,
  stalledMs: 2500,
};

const SILENT_DB = -150;     // Android reports -160 when the amplitude is 0

function percentiles(values: number[], ps: number[]): number[] {
  if (!values.length) return [];
  const sorted = [...values].sort((a, b) => a - b);
  return ps.map(p => Math.round(sorted[Math.min(sorted.length - 1, Math.floor(p * sorted.length))]));
}

/** Room level of the previous window (carried over: no new calibration on every window). */
export type RoomLevel = { floorDb: number; at: number };
const ROOM_LEVEL_VALID_MS = 30000;

export class VoiceActivityDetector {
  private readonly config: VadConfig;
  private startedAt: number | null = null;
  private recent: { t: number; db: number }[] = [];
  private floor: number | null = null;
  private floorAt: number | null = null;
  private loudSince: number | null = null;
  private lastLoudAt: number | null = null;
  private quietSince: number | null = null;
  private metering = false;
  private soundSeenAt: number | null = null;
  private prevDb: number | null = null;

  /** Time (ms) the user started speaking, or null. */
  speechStartedAt: number | null = null;
  /** Time (ms) of the last loud sample: when the user stopped speaking. */
  lastSpeechAt: number | null = null;
  /** Facts about this recording (sent with it; phone diagnostics). */
  voicedMs = 0;
  gaps = 0;
  peakDb = -160;
  glitches = 0;
  starts = 0;
  private firstLevels: number[] = [];
  private seeded = false;
  private lastSampleAt: number | null = null;
  private gapCounted = false;
  /** Last level and current threshold (dB), for the on-screen diagnostics. */
  lastLevel: number | null = null;
  threshold: number | null = null;
  /** Level that counts as the user STILL speaking (>= threshold; see voiceLevel()). */
  private recentVoiced: boolean[] = [];
  private aboveSince: number | null = null;
  private levelLog: number[] = [];

  constructor(config: Partial<VadConfig> = {}, room: RoomLevel | null = null, now = Date.now()) {
    this.config = { ...DEFAULT_VAD, ...config };
    if (room && now - room.at <= ROOM_LEVEL_VALID_MS && Number.isFinite(room.floorDb)) {
      this.floor = room.floorDb;
      this.seeded = true;
      this.applyThreshold();
    }
  }

  /** Room level to carry over to the next window. */
  roomLevel(now: number): RoomLevel | null {
    return this.floor === null ? null : { floorDb: this.floor, at: now };
  }

  /** Facts sent with the recording (no audio). */
  facts(): Record<string, unknown> {
    return {
      voiced_ms: Math.round(this.voicedMs),
      gaps: this.gaps,
      peak_db: Math.round(this.peakDb),
      threshold_db: this.threshold === null ? null : Math.round(this.threshold),
      floor_db: this.floor === null ? null : Math.round(this.floor),
      speech_ms: this.speechStartedAt !== null && this.lastSpeechAt !== null
        ? Math.round(this.lastSpeechAt - this.speechStartedAt) : 0,
      glitches: this.glitches,
      starts: this.starts,
      seeded: this.seeded,
      first_levels: this.firstLevels.map(v => Math.round(v)),
      voice_db: this.floor === null ? null : Math.round(this.voiceLevel()),
      // Distribution of the readings (dB), for the next phone test (no audio).
      levels_p10_p50_p90: percentiles(this.levelLog, [0.1, 0.5, 0.9]),
    };
  }

  /**
   * APK #7 phone test (kitchen): 17 of 34 recordings ran to the 15-s limit although Silero found
   * the question over seconds earlier (one recording held two questions 11 s apart - the user
   * repeated it). Room level -32..-38 dB, threshold capped at -30 dB: room noise counted as
   * "still speaking". Speech START keeps the (sensitive, capped) threshold; CONTINUING speech
   * needs the level well above the room (marginDb, uncapped up to -12 dB).
   */
  voiceLevel(): number {
    const c = this.config;
    const t = this.threshold ?? c.minLevelDb;
    // Only a TRUSTED room level (carried over, or learned for a full floor window): learned
    // from the first readings alone it may be the user's own voice (question started at once).
    const trusted = this.seeded || (this.startedAt !== null && this.lastSampleAt !== null &&
      this.lastSampleAt - this.startedAt >= c.warmupMs + c.floorWindowMs);
    return this.floor === null || !trusted ? t : Math.max(t, Math.min(this.floor + c.marginDb, -12));
  }

  get speaking(): boolean {
    return this.speechStartedAt !== null;
  }

  private applyThreshold(): void {
    const c = this.config;
    if (this.floor === null) return;
    this.threshold = Math.min(Math.max(this.floor + c.marginDb, c.minLevelDb), c.maxThresholdDb);
  }

  /** Room level from ALL recent readings: falls at once, rises slowly while sound is heard. */
  private updateFloor(now: number): void {
    const c = this.config;
    this.recent = this.recent.filter(s => now - s.t <= c.floorWindowMs);
    const levels = this.recent.map(s => s.db).sort((a, b) => a - b);
    if (!levels.length) return;
    const target = levels[Math.floor((levels.length - 1) * c.floorPercentile)];
    if (this.floor === null) {
      this.floor = target;
    } else if (target <= this.floor) {
      this.floor = target;
    } else {
      const dt = this.floorAt === null ? 0 : Math.max(0, now - this.floorAt) / 1000;
      const rate = this.speechStartedAt !== null || this.loudSince !== null
        ? c.riseDbPerSWhileSpeech : c.riseDbPerSQuiet;
      this.floor = Math.min(target, this.floor + rate * dt);
    }
    this.floorAt = now;
    this.applyThreshold();
  }

  /** Feed one level sample (dB, undefined if not available) at time `now` (ms). */
  push(levelDb: number | undefined | null, now: number): VadEvent {
    const c = this.config;
    if (this.startedAt === null) this.startedAt = now;
    const elapsed = now - this.startedAt;

    if (typeof levelDb !== 'number' || !Number.isFinite(levelDb)) {
      if (!this.metering && elapsed >= c.noMeteringMs) return 'max_length';
      return elapsed >= c.maxWindowMs ? 'max_length' : 'none';
    }
    this.metering = true;
    if (this.firstLevels.length < 8) this.firstLevels.push(levelDb);
    const dt = this.lastSampleAt === null ? 0 : Math.min(now - this.lastSampleAt, 300);
    this.lastSampleAt = now;

    // A working microphone always hears SOME sound; only -160 for seconds
    // means it delivers nothing (taken by the system, not really started).
    if (levelDb > SILENT_DB) this.soundSeenAt = now;
    if (now - (this.soundSeenAt ?? this.startedAt) >= c.stalledMs && this.speechStartedAt === null) {
      return 'mic_stalled';
    }
    const dropout = levelDb <= SILENT_DB;
    // "Nothing delivered" while not speaking: no information about the room.
    if (dropout && this.speechStartedAt === null) return this.idleEvent(elapsed);

    // Isolated near-full-scale reading far above the previous one: a metering glitch.
    // A dropout during speech counts as quiet (the end of a question is still found).
    let db = dropout ? (this.floor ?? -90) - 20 : levelDb;
    if (!dropout && db >= c.glitchDb && this.prevDb !== null && db - this.prevDb >= 25) {
      this.glitches += 1;
      db = this.prevDb;
    }
    if (!dropout) this.prevDb = levelDb;
    this.lastLevel = db;
    if (elapsed < c.warmupMs) return 'none';        // recorder still starting
    if (db > this.peakDb) this.peakDb = db;

    if (!dropout) {
      this.recent.push({ t: now, db });
      this.updateFloor(now);
    }
    if (this.threshold === null) return 'none';
    if (!this.seeded && elapsed < c.warmupMs + c.calibrationMs) return 'none';

    const loud = db >= this.threshold;
    if (loud) this.lastLoudAt = now;
    if (!dropout && this.levelLog.length < 400) this.levelLog.push(db);
    // Sound above the start threshold without a real pause (a loud room, TV): sent after
    // maxSpeechMs as before (Silero on the laptop decides), not held to the 30-s window limit.
    if (loud) this.aboveSince = this.aboveSince ?? now;
    else if (this.lastLoudAt === null || now - this.lastLoudAt > c.silenceMs) this.aboveSince = null;
    // Still speaking = at the voice level for 2 of the last 3 readings: one isolated noise
    // peak (a clink, a fan surge) no longer restarts the 1.2-s end-of-question wait.
    this.recentVoiced.push(db >= this.voiceLevel());
    if (this.recentVoiced.length > 3) this.recentVoiced.shift();
    const voiced = db >= this.voiceLevel() && this.recentVoiced.filter(Boolean).length >= 2;
    if (voiced) this.aboveSince = now;       // a voice: its own limit (from the speech start) applies
    if (this.aboveSince !== null && now - this.aboveSince >= c.maxSpeechMs) return 'max_length';

    if (this.speechStartedAt === null) {
      if (loud) {
        this.loudSince = this.loudSince ?? now;
      } else if (this.lastLoudAt === null || now - this.lastLoudAt > c.gapMs) {
        this.loudSince = null;
      }
      if (this.loudSince !== null && (this.lastLoudAt ?? 0) - this.loudSince >= c.startMs) {
        this.speechStartedAt = this.loudSince;
        this.lastSpeechAt = now;
        this.quietSince = null;
        this.starts += 1;
        return 'speech_start';
      }
      return this.idleEvent(elapsed);
    }

    if (voiced) {
      this.lastSpeechAt = now;
      this.quietSince = null;
      this.voicedMs += dt;
      this.gapCounted = false;
    } else {
      this.quietSince = this.quietSince ?? now;
      // Diagnostics only: speech has short pauses between words.
      if (!this.gapCounted && now - (this.lastSpeechAt ?? now) >= 150) {
        this.gaps += 1;
        this.gapCounted = true;
      }
      const spoke = (this.lastSpeechAt ?? now) - this.speechStartedAt;
      if (now - this.quietSince >= c.silenceMs) {
        if (spoke >= c.minSpeechMs) return 'speech_end';
        // Too short to be a question (a cough, a click): forget it, keep listening.
        this.speechStartedAt = null;
        this.lastSpeechAt = null;
        this.loudSince = null;
        this.quietSince = null;
      }
    }
    if (this.speechStartedAt !== null &&
        (now - this.speechStartedAt >= c.maxSpeechMs || elapsed >= c.maxWindowMs)) {
      return 'max_length';
    }
    return 'none';
  }

  /** Not speaking: renew the window after noSpeechMs, but never while a sound is starting. */
  private idleEvent(elapsed: number): VadEvent {
    if (this.loudSince !== null) return elapsed >= this.config.maxWindowMs ? 'max_length' : 'none';
    return elapsed >= this.config.noSpeechMs ? 'no_speech' : 'none';
  }
}
