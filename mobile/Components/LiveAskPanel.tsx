import { useEffect, useRef, useState } from 'react';

import {
  AccessibilityInfo,
  AppState,
  Dimensions,
  Pressable,
  ScrollView,
  StyleSheet,
  Text,
  View,
} from 'react-native';

import {
  AudioModule,
  RecordingPresets,
  setAudioModeAsync,
  useAudioRecorder,
} from 'expo-audio';

import type { RecordingOptions } from 'expo-audio';
import { File } from 'expo-file-system';
import { fetch } from 'expo/fetch';

import { reportFirstWord, requestLiveAnswer } from '../Services/aiService';
import { BACKEND_URL, BackendError, authHeaders } from '../Services/config';
import { getDeviceId } from '../Services/device';
import {
  announce,
  getFeedbackLanguage,
  isScreenReaderOn,
  playEarcon,
  setFeedbackLanguage,
  stopFeedback,
} from '../Services/feedback';
import { ContinuousSpeech } from '../Services/speechPlayer';
import type { SpeechPhase } from '../Services/speechPlayer';
import { PlaybackCoordinator } from '../Services/playbackCoordinator';
import type { CoordinatorDeps, PlaybackSession, SessionCallbacks } from '../Services/playbackCoordinator';
import { answerEndedAction, forwardCoordinatorHooks, sessionCallbacksFor } from '../Services/coordinatorWiring';
import { repeatButtonEnabled, runRepeat } from '../Services/repeatControl';
import {
  HOLD_CANCELLED_MESSAGE, HOLD_MESSAGE, REPEAT_PROMPT, RETRY_MESSAGE, afterWarnings, mainButtonAction, micOnWarning,
} from '../Services/warningMic';
import type { InterruptedQuestion, MicOrigin } from '../Services/warningMic';
import { createSpeechJob } from '../Services/ttsService';
import type { SpeechJobRef } from '../Services/ttsService';
import { ensureMicPermission } from '../Services/micPermission';
import { diag } from '../Services/diagnostics';
import { VoiceActivityDetector } from '../Services/voiceActivity';
import type { RoomLevel } from '../Services/voiceActivity';

// ========================================
// LIVE ASSISTANT PANEL
// ========================================
//
// Used inside the streaming screen. While the phone streams to the
// backend, the user asks by voice; the backend answers from the CURRENT
// VIEW and the VISUAL MEMORY (/ask), and the answer is spoken with the
// continuous natural-voice player.
//
//   Manual mode : tap to ask, tap again when finished.
//   Hands-free  : after each answer the panel listens again by itself and
//                 sends the question when the user stops speaking. The
//                 microphone is never open while an answer or a warning
//                 plays (and opens only after the speaker falls silent).
//
// Also speaks warnings about obstacles the camera STILL shows (bonus),
// in the user's language, never while the user is speaking.

const SPEECH_RECORDING: RecordingOptions = {
  ...RecordingPresets.HIGH_QUALITY,
  sampleRate: 16000,
  numberOfChannels: 1,
  bitRate: 48000,
  isMeteringEnabled: true,
};

const EARCON_SETTLE_MS = 280;
const AFTER_SPEECH_MS = 700;          // speaker tail / echo dies down before listening
const VAD_POLL_MS = 100;
// The answer scrolls inside this height (the camera preview and the controls stay on screen).
const ANSWER_MAX_HEIGHT = Math.round(Dimensions.get('window').height * 0.3);
const ALERT_POLL_MS = 2000;
const MIN_MANUAL_RECORDING_MS = 600;  // a tap-tap without a question is not sent
const PHASE_WATCHDOG_MS = 1500;       // "speaking" with no player behind it -> idle
const SPEECH_NO_PROGRESS_MS = 45000;  // player alive but no sign of life for 45 s -> released
const ALERT_FETCH_TIMEOUT_MS = 5000;  // a hung warning request must not freeze the polling
// Option D: this app pauses an answer for a warning and resumes it, so the laptop must NOT hold
// warnings back while an answer plays (memory_service.memory_alerts). APK #9 does not send it.
const ALERT_CAPS = 'pause_resume';
const STREAM_GONE_MS = 15000;         // video down this long (app on screen) -> question cancelled
const NOTICE_TIMEOUT_MS = 5000;       // "answer interrupted" voice not ready by then: tone + text only

type SpeechLanguage = 'en' | 'fr' | 'ar' | 'ar-LB';

// APK #10 (S3): the voice failed mid-answer (internet cut); the rest of the text was never spoken.
const ANSWER_INTERRUPTED: Record<string, string> = {
  en: 'The rest of the answer could not be spoken because of a connection problem. Press Repeat to hear the whole answer again.',
  fr: "La suite de la réponse n'a pas pu être dite à cause d'un problème de connexion. Appuyez sur Répéter pour réentendre toute la réponse.",
  ar: 'تعذّر نطق بقية الإجابة بسبب مشكلة في الاتصال. اضغط على إعادة لسماع الإجابة كاملة من جديد.',
  'ar-LB': 'ما قدرت كفّي الجواب بسبب مشكلة بالاتصال. كبوس على إعادة لتسمع الجواب كلّو من جديد.',
};

// The user's own "hands-free off" survives leaving and reopening the Live
// Assistant during this app session (it is never switched back on by itself).
let handsFreeDisabledByUser = false;
// Room level (dB) measured by the last hands-free window, carried over to the next.
let roomLevel: RoomLevel | null = null;

function speechLanguageOf(language: string | null | undefined): SpeechLanguage {
  const value = (language || '').toLowerCase();
  if (value === 'ar-lb') return 'ar-LB';
  if (value === 'ar' || value === 'fr') return value;
  return 'en';
}

/** Server rejected the recording because nobody spoke (speech gate / model heard nothing). */
function isNoSpeech(error: unknown): boolean {
  return error instanceof BackendError && error.status === 422 &&
    /no speech|no question was heard/i.test(error.message);
}

type Props = {
  /** True while the phone is streaming to the backend. */
  streaming: boolean;
  /** Turn hands-free on by itself whenever streaming is live (app auto-start). */
  autoHandsFree?: boolean;
  /** The USER stopped camera + microphone (not an automatic reconnect): no warning starts. */
  cameraStoppedByUser?: boolean;
};

type Phase = 'idle' | 'listening' | 'thinking' | 'speaking';

type LiveAlert = {
  id: string;
  hazard: string;
  message: string;
  language: string;
  expires_in: number;
};

/** Tells the laptop what happened to a warning (dashboard: delivered -> displayed -> spoken). */
function ackAlert(id: string, event: 'displayed' | 'spoken' | 'skipped', reason = '') {
  diag('warning', event, { id, reason });
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), ALERT_FETCH_TIMEOUT_MS);
  void fetch(
    `${BACKEND_URL}/memory/alerts/${encodeURIComponent(id)}/ack?event=${event}` +
      (reason ? `&reason=${encodeURIComponent(reason)}` : ''),
    { method: 'POST', headers: authHeaders(), signal: controller.signal }
  )
    .then(r => { if (!r.ok) diag('warning', 'ack_failed', { id, event, status: r.status }); })
    .catch(error => diag('warning', 'ack_failed', { id, event, error: String(error).slice(0, 80) }))
    .finally(() => clearTimeout(timer));
}

const delay = (ms: number) =>
  new Promise<void>(resolve => setTimeout(resolve, ms));

function removeFile(uri: string | null) {
  if (!uri) return;
  try {
    const file = new File(uri);
    if (file.exists) file.delete();
  } catch {
    // Ignore.
  }
}

export default function LiveAskPanel({ streaming, autoHandsFree = false, cameraStoppedByUser = false }: Props) {
  const recorder = useAudioRecorder(SPEECH_RECORDING);

  const [phase, setPhaseState] = useState<Phase>('idle');
  const [handsFree, setHandsFreeState] = useState(false);
  const [askHeld, setAskHeldState] = useState(false);   // Ask pressed during a warning (held)
  const [status, setStatus] = useState('Start streaming, then ask a question.');
  const [question, setQuestion] = useState('');
  const [answer, setAnswer] = useState('');
  const [details, setDetails] = useState('');
  const [micInfo, setMicInfo] = useState('');
  const stallsRef = useRef(0);
  const resumeHandsFreeRef = useRef(false);

  const phaseRef = useRef<Phase>('idle');
  const handsFreeRef = useRef(false);
  const streamingRef = useRef(streaming);
  const lastJobRef = useRef<SpeechJobRef | null>(null);
  // APK #10 (S3): the voice failed mid-answer; the cut audio ended like a normal answer.
  const lastAnswerRef = useRef<{ text: string; language: SpeechLanguage } | null>(null);
  const lastIncompleteRef = useRef(false);     // last answer's audio was cut: Repeat regenerates it
  const noticePendingRef = useRef(false);      // the "answer interrupted" notice is being prepared
  const noticePlayingRef = useRef(false);      // ... is the answer the coordinator plays now
  const repeatPendingRef = useRef(false);      // a Repeat is being carried out: the mic stays closed
  const busyRef = useRef(false);
  const mountedRef = useRef(true);
  const recordingRef = useRef(false);
  const micOriginRef = useRef<MicOrigin | null>(null);   // who opened the recording (warningMic.ts)
  const interruptedRef = useRef<InterruptedQuestion | null>(null);   // question a warning cut off
  const askHeldRef = useRef(false);            // Ask a Question held until the warnings finish
  const vadRef = useRef<VoiceActivityDetector | null>(null);
  const vadTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const armTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const shownAlertsRef = useRef<Set<string>>(new Set());
  const pollAlertsNowRef = useRef<(() => void) | null>(null);
  // Option D: answer + warnings go through ONE coordinator (pause/resume, FIFO, re-validation).
  // It is created once and calls the panel's CURRENT handlers through this ref.
  const coordinatorHooksRef = useRef<Partial<CoordinatorDeps<SpeechJobRef>>>({});
  const coordinatorRef = useRef<PlaybackCoordinator<SpeechJobRef> | null>(null);
  if (coordinatorRef.current === null) {
    // Every call reaches the panel's current handler with ALL its arguments (coordinatorWiring.ts;
    // APK #11 T5: a hand-written forward dropped `incomplete`).
    coordinatorRef.current = new PlaybackCoordinator<SpeechJobRef>(forwardCoordinatorHooks<SpeechJobRef>(
      (k) => coordinatorHooksRef.current[k],
      {
        ack: (id, event, reason) => ackAlert(id, event, reason ?? ''),
        requestPoll: () => pollAlertsNowRef.current?.(),
        diag: (event, data) => diag('speech', event, data),
      },
    ));
  }
  const coordinator = coordinatorRef.current;
  // Every question carries the epoch it started in; leaving the app / losing the
  // stream starts a new epoch, so an answer to an OLD recording is never played
  // over the new camera view (phone test: an old question answered after reopening).
  const epochRef = useRef(0);
  const askAbortRef = useRef<AbortController | null>(null);
  const streamGoneTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const clearGoneTimer = () => {
    if (streamGoneTimerRef.current) clearTimeout(streamGoneTimerRef.current);
    streamGoneTimerRef.current = null;
  };
  const recordingStartedAtRef = useRef(0);
  const lastSentUriRef = useRef<string | null>(null);
  // The user switched hands-free off: do not switch it back on by itself.
  const userDisabledRef = useRef(handsFreeDisabledByUser);

  streamingRef.current = streaming;

  const setPhase = (p: Phase) => {
    phaseRef.current = p;
    if (mountedRef.current) setPhaseState(p);
  };

  const say = (message: string) => {
    if (mountedRef.current) setStatus(message);
  };

  // ---------------- microphone ----------------

  const clearVadTimer = () => {
    if (vadTimerRef.current) clearTimeout(vadTimerRef.current);
    vadTimerRef.current = null;
  };

  const clearArmTimer = () => {
    if (armTimerRef.current) clearTimeout(armTimerRef.current);
    armTimerRef.current = null;
  };

  /**
   * Stops the microphone; returns the recording file (or null). `keepAudioMode`: a
   * hands-free window renewed in silence keeps Android's recording audio mode (APK #6:
   * the mode was switched off and on every few seconds of silence; nothing plays
   * in between, and the speech player switches it off itself before playing).
   */
  const stopRecording = async (keepAudioMode = false): Promise<string | null> => {
    clearVadTimer();
    if (!recordingRef.current) return null;
    recordingRef.current = false;
    micOriginRef.current = null;
    try {
      await recorder.stop();
    } catch {
      // Already stopped.
    }
    const uri = recorder.uri;
    if (!keepAudioMode) {
      await setAudioModeAsync({ playsInSilentMode: true, allowsRecording: false }).catch(() => undefined);
    }
    return uri;
  };

  /** `earcon`: false when hands-free silently re-opens the mic (no beep every 8 s).
   *  `origin`: hands-free listening or the user's button (what a warning does to it: warningMic.ts). */
  const startRecording = async (earcon = true, origin: MicOrigin = 'manual'): Promise<boolean> => {
    // Check first; ask Android only if missing. Asking when already granted still
    // starts Android's permission activity, which paused the app and made the camera
    // lifecycle restart the stream at every hands-free re-arm (APK #3 loop).
    const permitted = await ensureMicPermission({
      get: () => AudioModule.getRecordingPermissionsAsync(),
      request: () => AudioModule.requestRecordingPermissionsAsync(),
    });
    if (!permitted) {
      say('Microphone permission is required.');
      return false;
    }
    if (earcon) {
      await playEarcon('listen_start');
      await delay(EARCON_SETTLE_MS);
    }
    // Never record our own voice: nothing may play (or wait to play) while the mic is open
    // (a Repeat being prepared counts: its answer is about to play).
    if (coordinator.isBusy() || repeatPendingRef.current) return false;
    await setAudioModeAsync({ playsInSilentMode: true, allowsRecording: true });
    // A recorder left prepared or running (interrupted stop, system
    // interruption) refuses to prepare again: reset it first.
    try {
      const s = recorder.getStatus();
      if (s.isRecording || s.canRecord) await recorder.stop();
    } catch {
      // Nothing to reset.
    }
    try {
      await recorder.prepareToRecordAsync();
    } catch {
      try { await recorder.stop(); } catch { /* reset */ }
      await recorder.prepareToRecordAsync();
    }
    recorder.record();
    recordingRef.current = true;
    micOriginRef.current = origin;
    interruptedRef.current = null;         // a new question: an older interrupted one is no longer pending
    recordingStartedAtRef.current = Date.now();
    return true;
  };

  // ---------------- speech ----------------

  /** Stops every answer/warning (and drops queued warnings, reported as skipped with `why`). */
  const stopSpeech = (why = '') => {
    if (coordinator.isBusy() && why) diag('speech', 'stopped', { why });
    noticePendingRef.current = false;        // a pending "answer interrupted" notice is dropped too
    noticePlayingRef.current = false;        // (a stopped session never reports its end)
    interruptedRef.current = null;           // no "repeat your question" after the user's own stop
    if (askHeldRef.current) setAskHeld(false, why || 'stopped');   // app left / panel closed: no held question
    coordinator.stopAll(why || 'stopped');
    stopFeedback();
  };

  /** Stop Speaking / a new question: the ANSWER (or a notice) stops; a safety warning never does. */
  const stopAnswerOnly = (why: string) => {
    noticePendingRef.current = false;
    noticePlayingRef.current = false;
    interruptedRef.current = null;
    coordinator.stopAnswerOnly(why);
    stopFeedback();
  };

  /** Ask a Question held during a safety warning: set / cleared (with why, for the diagnostics). */
  const setAskHeld = (on: boolean, why: string) => {
    if (askHeldRef.current === on) return;
    askHeldRef.current = on;
    if (mountedRef.current) setAskHeldState(on);
    diag('ask', on ? 'ask_held' : 'ask_hold_ended', { why });
  };

  /**
   * The answer's audio ended early because the laptop's voice failed (e.g. the internet dropped):
   * say so, audibly. The notice goes through the laptop's WARNING voice path (Azure, or Piper
   * on the laptop itself when the internet is down) and through the coordinator, so it never
   * overlaps a warning and the microphone opens only after it. No exact resume is attempted:
   * the voices return audio without word timings, so any guessed resume point would repeat or
   * skip words. Repeat regenerates the whole answer instead of replaying the cut audio.
   */
  const tellAnswerInterrupted = () => {
    const language = getFeedbackLanguage() as SpeechLanguage;
    playNotice(ANSWER_INTERRUPTED[language] ?? ANSWER_INTERRUPTED.en, language, 'answer_interrupted_notice');
  };

  /**
   * A short spoken notice (the "answer interrupted" one, or "Please repeat your question" after
   * warnings cut a hands-free question off): shown, then spoken through the laptop's WARNING voice
   * path and the coordinator (never over a warning; the microphone opens only after it).
   * true = its voice is being prepared and its end re-arms listening; false = nothing will play
   * (screen reader: announced instead), the caller re-arms.
   */
  const playNotice = (text: string, language: SpeechLanguage, event: string): boolean => {
    say(text);
    diag('speech', event, { language, screen_reader: isScreenReaderOn() });
    if (isScreenReaderOn()) {
      AccessibilityInfo.announceForAccessibility(text);
      return false;
    }
    noticePendingRef.current = true;
    const giveUp = setTimeout(() => {
      if (!noticePendingRef.current) return;
      noticePendingRef.current = false;        // laptop unreachable: tone + text, listening resumes
      void playEarcon('error');
      armHandsFree();
    }, NOTICE_TIMEOUT_MS);
    createSpeechJob({ text, language, urgent: true })
      .then((job) => {
        clearTimeout(giveUp);
        if (!mountedRef.current || !noticePendingRef.current) return;
        noticePendingRef.current = false;
        noticePlayingRef.current = true;
        coordinator.playAnswer(job);           // not playAnswer(): Repeat keeps the real answer
      })
      .catch(() => {
        clearTimeout(giveUp);
        if (!noticePendingRef.current) return;
        noticePendingRef.current = false;
        void playEarcon('error');
        armHandsFree();
      });
    return true;
  };

  /** One player session (answer or warning) for the coordinator. */
  const createSession = (job: SpeechJobRef, kind: 'answer' | 'warning', cb: SessionCallbacks): PlaybackSession =>
    new ContinuousSpeech(job, sessionCallbacksFor(kind, cb, {
      active: () => mountedRef.current,
      onDiag: (event, data) => diag('speech', event, { kind, ...data }),
      onPhase: (p: SpeechPhase) => {
        if ((p === 'playing' || p === 'waiting') && kind === 'answer') setPhase('speaking');
      },
      onDone: (incomplete) => diag('speech', 'panel_done', { kind, phase: phaseRef.current,
                                                             hands_free: handsFreeRef.current, incomplete }),
    }));

  /** Plays an answer (now, or right after the warnings that are playing / queued). */
  const playAnswer = (job: SpeechJobRef, onFirstSound?: () => void) => {
    lastJobRef.current = job;
    lastIncompleteRef.current = false;
    noticePendingRef.current = false;        // a new answer replaces a notice not yet played
    noticePlayingRef.current = false;        // coordinator.playAnswer() stops a notice playing
    coordinator.playAnswer(job, onFirstSound);
  };

  // The coordinator calls the panel's CURRENT handlers (see coordinatorRef).
  coordinatorHooksRef.current = {
    createSession,
    createWarningJob: (alert) => createSpeechJob({
      text: alert.message,
      language: alert.language as 'en' | 'fr' | 'ar' | 'ar-LB',
      urgent: true,
    }),
    prepareForAudio: async () => {
      // A confirmed warning takes the microphone (warningMic.ts, approved 30 Nov 2026): ANY open
      // recording - hands-free, even while the user speaks, or started with the button - is closed
      // and DISCARDED before the warning's tone and voice, so it is never sent (no half question)
      // and the warning is never recorded. The mic stays closed until every warning has finished.
      const vad = vadRef.current;
      const origin = micOriginRef.current;
      const { close, interrupted } = micOnWarning({
        recording: recordingRef.current, origin,
        userSpeaking: Boolean(vad?.speaking), voicedMs: vad?.voicedMs ?? 0,
      });
      if (close) {
        // Claimed synchronously, before any await: the VAD tick (speech_end -> stopAndAsk) and the
        // button can no longer send this recording (stopRecording clears recordingRef at once).
        vadRef.current = null;
        const stopping = stopRecording();
        if (phaseRef.current === 'listening') setPhase('idle');
        if (interrupted) interruptedRef.current = interrupted;
        diag('mic', 'closed_for_warning', { origin: origin ?? 'unknown', user_speaking: Boolean(vad?.speaking),
          voiced_ms: Math.round(vad?.voicedMs ?? 0), question_interrupted: Boolean(interrupted) });
        removeFile(await stopping);
      }
      clearArmTimer();
      return true;
    },
    onWarningStart: (alert) => {
      say(alert.message);
      void playEarcon('error');
    },
    speakWithoutVoice: (alert) => {
      if (!isScreenReaderOn()) return false;
      AccessibilityInfo.announceForAccessibility(alert.message);
      ackAlert(alert.id, 'spoken', 'screen reader');
      return true;
    },
    onAnswerEnded: (finished, _heard, incomplete) => {
      if (!mountedRef.current) return;
      if (phaseRef.current === 'speaking') setPhase('idle');
      const action = answerEndedAction(finished, incomplete, noticePlayingRef.current);
      if (action === 'notice_ended') {
        noticePlayingRef.current = false;      // the notice itself ended (never a new notice)
        return;                                // (its text is already on screen)
      }
      if (action === 'failed') {
        say('Voice unavailable. The answer is shown on screen.');
        void announce('voice_unavailable', 'error');
        return;
      }
      lastIncompleteRef.current = action === 'interrupted';
      if (action === 'interrupted') tellAnswerInterrupted();
    },
    onIdle: () => {
      if (!mountedRef.current) return;
      if (phaseRef.current === 'speaking') setPhase('idle');
      if (noticePendingRef.current) return;    // the notice plays first; its end re-arms listening
      // Every warning has finished: a question one of them cut off is handled now (warningMic.ts).
      const cut = interruptedRef.current;
      interruptedRef.current = null;
      const held = askHeldRef.current;
      if (held) setAskHeld(false, 'warnings finished');
      const next = afterWarnings(cut, { handsFree: handsFreeRef.current, streaming: streamingRef.current,
                                        cameraStopped: cameraStoppedByUser, askHeld: held });
      if (cut) diag('mic', 'after_warnings', { origin: cut.origin, voiced_ms: Math.round(cut.voicedMs), next });
      if (next === 'start_held_question') {
        // Ask a Question was pressed during the warnings: the requested recording starts now.
        clearArmTimer();
        void startListening();
        return;
      }
      if (next === 'repeat_prompt') {
        const language = getFeedbackLanguage() as SpeechLanguage;
        if (playNotice(REPEAT_PROMPT[language] ?? REPEAT_PROMPT.en, language, 'repeat_question_prompt')) return;
      } else if (next === 'retry_message') {
        say(RETRY_MESSAGE);                    // on screen only; hands-free is not switched on
      }
      armHandsFree();                          // (does nothing while hands-free is off)
    },
  };

  // ---------------- hands-free listening ----------------

  /** Listens again after a short pause (hands-free mode only). */
  const armHandsFree = (waitMs = AFTER_SPEECH_MS, quiet = false) => {
    clearArmTimer();
    if (!handsFreeRef.current) return;
    armTimerRef.current = setTimeout(() => {
      armTimerRef.current = null;
      void listenHandsFree(quiet);
    }, waitMs);
  };

  /** Microphone delivers nothing / stopped by the system: restart it (silently). */
  const restartMicrophone = async (reason: string) => {
    console.warn(`[LIVE] Hands-free microphone ${reason}: restarting`);
    diag('mic', 'restart', { reason, failures: stallsRef.current + 1 });
    vadRef.current = null;
    removeFile(await stopRecording());
    setPhase('idle');
    stallsRef.current += 1;
    if (stallsRef.current >= 3) {
      // Keep trying, slower, and tell the user a manual tap still works.
      say('The microphone is not responding. Tap "Ask a Question" to ask.');
      if (stallsRef.current === 3) {
        AccessibilityInfo.announceForAccessibility('The microphone is not responding. Tap Ask a Question.');
      }
      armHandsFree(5000, true);
    } else {
      armHandsFree(300, true);
    }
  };

  const listenHandsFree = async (quiet = false) => {
    if (!handsFreeRef.current || !streamingRef.current || !mountedRef.current) return;
    if (busyRef.current || phaseRef.current !== 'idle') return;
    if (coordinator.isBusy() || repeatPendingRef.current) {
      return;                         // something plays / waits to play: onIdle re-arms after it
    }
    busyRef.current = true;
    let started = false;
    try {
      started = await startRecording(!quiet, 'hands_free');
    } catch (error) {
      console.warn('[LIVE] Hands-free microphone error:', error);
    } finally {
      busyRef.current = false;
    }
    if (!started) {
      armHandsFree(1500, quiet);
      return;
    }
    if (!handsFreeRef.current) {      // switched off while the earcon played
      removeFile(await stopRecording());
      return;
    }
    if (repeatPendingRef.current || coordinator.isBusy() || phaseRef.current !== 'idle' ||
        !recordingRef.current) {
      // Repeat (or audio) started while the recorder was being prepared, or a warning already
      // closed it: never listen over it (onIdle listens again after it).
      removeFile(await stopRecording());
      return;
    }
    setPhase('listening');
    if (!quiet || stallsRef.current < 3) say('Listening (hands-free)... speak your question.');
    // The room level of the previous window carries over (no fresh calibration on the
    // recorder's first readings every time: APK #6 root cause, see voiceActivity.ts).
    const vad = new VoiceActivityDetector({}, roomLevel, Date.now());
    vadRef.current = vad;
    const openedAt = Date.now();
    let ticks = 0;

    const tick = () => {
      if (!recordingRef.current || vadRef.current !== vad) return;
      let status: ReturnType<typeof recorder.getStatus> | undefined;
      try {
        status = recorder.getStatus();
      } catch {
        status = undefined;
      }
      const now = Date.now();
      // Watchdog: the system can stop the recorder (audio focus, another
      // app); "Listening" would then be shown while nothing is captured.
      if (status && !status.isRecording && now - openedAt > 1500) {
        void restartMicrophone('stopped by the system');
        return;
      }
      const event = vad.push(status?.metering, now);
      ticks += 1;
      if (ticks % 5 === 0 && mountedRef.current && vad.lastLevel !== null) {
        setMicInfo(`Mic ${vad.lastLevel.toFixed(0)} dB | speech above ` +
          `${vad.threshold === null ? '...' : vad.threshold.toFixed(0)} dB${vad.speaking ? ' | hearing you' : ''}`);
      }
      if (event === 'speech_start') stallsRef.current = 0;
      if (event === 'mic_stalled') {
        void restartMicrophone('gives no sound');
        return;
      }
      if (event === 'speech_end' || event === 'max_length') {
        // The user stopped speaking when the level was last loud. Whether it was a
        // human voice is decided on the laptop (Silero), which also trims the recording.
        roomLevel = vad.roomLevel(now);
        setMicInfo('');
        void stopAndAsk(vad.lastSpeechAt ?? Date.now(), false,
          { reason: event, listened_ms: now - openedAt, ...vad.facts() });
        return;
      }
      if (event === 'no_speech') {
        // Nothing heard: renew the window silently (no beep, audio mode kept).
        roomLevel = vad.roomLevel(now);
        diag('mic', 'renewed', { reason: event, listened_ms: now - openedAt, ...vad.facts() });
        void (async () => {
          vadRef.current = null;
          removeFile(await stopRecording(true));
          setPhase('idle');
          armHandsFree(100, true);
        })();
        return;
      }
      vadTimerRef.current = setTimeout(tick, VAD_POLL_MS);
    };
    vadTimerRef.current = setTimeout(tick, VAD_POLL_MS);
  };

  /** `quiet`: an automatic pause/resume during a camera recovery (no "hands-free off/on" announcements). */
  const setHandsFree = (on: boolean, byUser = false, quiet = false) => {
    if (byUser) {
      userDisabledRef.current = !on;
      handsFreeDisabledByUser = !on;
    }
    handsFreeRef.current = on;
    if (mountedRef.current) setHandsFreeState(on);
    if (on) {
      if (!quiet) {
        say('Hands-free on: I listen again after each answer.');
        AccessibilityInfo.announceForAccessibility('Hands-free on');
      }
      if (phaseRef.current === 'idle') armHandsFree(200);
    } else {
      clearArmTimer();
      if (phaseRef.current === 'listening') {
        vadRef.current = null;
        void stopRecording().then(removeFile);
        setPhase('idle');
      }
      if (!quiet) {
        say('Hands-free off.');
        AccessibilityInfo.announceForAccessibility('Hands-free off. Listening stopped.');
      }
    }
  };

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      handsFreeRef.current = false;
      clearArmTimer();
      clearVadTimer();
      void stopRecording().then(removeFile);
      stopSpeech('panel closed');
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  /**
   * F1 (final-APK phone test, 1 Dec 2026): "Stop camera and microphone" closed the warnings only. A
   * hands-free question sent 128 ms before Stop (07:43:16) was still answered and SPOKEN 9 s later,
   * and pressing Stop again did not stop it; at 08:03:11 the question in flight was cancelled only by
   * the 15-s stream-loss rule. The user's OWN Stop now ends the question side at once:
   *   - the question in flight is cancelled; an answer that still arrives is discarded (new epoch);
   *   - an open recording is discarded (never sent);
   *   - the answer (playing, paused for a warning or waiting) and a notice / prompt stop;
   *   - a safety warning already speaking still finishes (closeWarnings / stopAnswerOnly never cut it).
   * An UNINTENDED stream loss keeps the 15-s protection (streaming effect below) - not called there.
   */
  const stopForUser = () => {
    const why = 'camera and microphone stopped by the user';
    clearArmTimer();
    if (askAbortRef.current || phaseRef.current === 'thinking') diag('ask', 'cancelled', { why });
    epochRef.current += 1;
    askAbortRef.current?.abort();
    askAbortRef.current = null;
    if (recordingRef.current) {
      vadRef.current = null;
      void stopRecording().then((uri) => {
        removeFile(uri);
        diag('mic', 'discarded', { reason: why });
      });
    }
    stopAnswerOnly(why);
    if (phaseRef.current !== 'idle') setPhase('idle');
  };

  // APK #11 T2b: a warning received just before "Stop camera and microphone" was still spoken.
  useEffect(() => {
    if (cameraStoppedByUser) {
      coordinator.closeWarnings('camera and microphone stopped by the user');
      setAskHeld(false, 'camera stopped by the user');   // a held question never starts after Stop Camera
      stopForUser();                                      // F1: no question / answer / prompt after Stop
    } else {
      coordinator.openWarnings();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [cameraStoppedByUser]);

  useEffect(() => {
    // App left / stream lost: a question held during a warning is cancelled (asked again later).
    if (!streaming) setAskHeld(false, AppState.currentState !== 'active' ? 'app left' : 'stream lost');
    if (!streaming) {
      // App left / stream gone for good: a question still in flight belongs to the
      // old view -> cancelled and never answered later. APK #5 regression: a SHORT
      // video reconnect (laptop busy with the offline model) also cancelled the
      // question being answered. Now: app in the background -> cancel at once;
      // app on screen -> only if the stream stays down for STREAM_GONE_MS.
      const cancel = (why: string) => {
        if (!askAbortRef.current && phaseRef.current !== 'thinking') return;
        diag('ask', 'cancelled', { why });
        epochRef.current += 1;
        askAbortRef.current?.abort();
        askAbortRef.current = null;
      };
      if (AppState.currentState !== 'active') {
        cancel('app left');
        // Option D: a paused answer, a warning or queued warnings belong to the OLD view.
        if (coordinator.answerPaused || coordinator.warningPlaying || coordinator.queuedIds().length) {
          stopSpeech('app left');
          if (phaseRef.current === 'speaking') setPhase('idle');
        }
      } else {
        clearGoneTimer();
        streamGoneTimerRef.current = setTimeout(() => {
          streamGoneTimerRef.current = null;
          if (!streamingRef.current) cancel('stream down for 15 s');
        }, STREAM_GONE_MS);
      }
    } else {
      clearGoneTimer();
    }
    if (!streaming && handsFreeRef.current) {
      // Connection lost / app in the background: come back on afterwards.
      resumeHandsFreeRef.current = true;
      setHandsFree(false, false, true);
      // APK #8 (21:27): the status still said "Listening (hands-free)" next to a switch showing
      // OFF and disabled buttons. Say what is really happening.
      say('Camera reconnecting - hands-free resumes when it is back.');
    }
    // Auto-start: hands-free comes on (again, after a reconnect) unless
    // the user switched it off.
    if (streaming && (autoHandsFree || resumeHandsFreeRef.current) &&
        !handsFreeRef.current && !userDisabledRef.current) {
      const resuming = resumeHandsFreeRef.current;
      resumeHandsFreeRef.current = false;
      setHandsFree(true, false, resuming);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [streaming, autoHandsFree]);

  useEffect(() => {
    // Belt and braces for "Stop Speaking" stuck: the phase says speaking but no
    // answer player exists any more -> back to idle and listen again.
    if (phase !== 'speaking') return;
    const timer = setInterval(() => {
      if (phaseRef.current !== 'speaking') return;
      // A PAUSED answer (warnings playing) is a player too; only "nothing at all" is stuck.
      const progressAt = coordinator.progressAt();
      if (!coordinator.isBusy()) {
        console.warn('[LIVE] "speaking" without a player: back to listening');
        diag('speech', 'watchdog_no_player', {});
        setPhase('idle');
        armHandsFree();
      } else if (progressAt !== null && Date.now() - progressAt > SPEECH_NO_PROGRESS_MS) {
        // Last resort: the player gives no sign of life at all (no position, no status).
        console.warn('[LIVE] speech player without progress for 45 s: released');
        diag('speech', 'watchdog_no_progress', {});
        stopSpeech('watchdog');
        setPhase('idle');
        armHandsFree();
      }
    }, PHASE_WATCHDOG_MS);
    return () => clearInterval(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [phase]);

  useEffect(() => {
    // A long wait (offline local AI ~30 s) must not be silent for a blind user:
    // a soft "still working" tone every 6 s after the first 5 s.
    if (phase !== 'thinking') return;
    let timer: ReturnType<typeof setTimeout> | null = null;
    const tick = (wait: number) => {
      timer = setTimeout(() => {
        if (phaseRef.current !== 'thinking' || coordinator.warningPlaying) return;
        void playEarcon('processing');
        tick(6000);
      }, wait);
    };
    tick(5000);
    return () => { if (timer) clearTimeout(timer); };
  }, [phase]);

  // ---------------- ask ----------------

  const startListening = async () => {
    if (busyRef.current || !streaming) {
      if (!streaming) {
        say('Start streaming first.');
        void announce('ask_question_first', 'error');
      }
      return;
    }
    busyRef.current = true;
    try {
      // Never record our own voice: an answer stops; a safety warning is never stopped here (the
      // button holds the press during warnings; if one starts meanwhile, it takes the mic first).
      stopAnswerOnly('user started a question');
      const started = await startRecording(true, 'manual');
      if (started && recordingRef.current && !coordinator.isBusy()) {
        setPhase('listening');
        say('Listening... tap again when you finish.');
      } else if (coordinator.isBusy()) {
        // A warning arrived while the microphone was starting: it has priority (warningMic.ts).
        // Nothing recorded is kept; after the warnings: idle + the on-screen retry message.
        removeFile(await stopRecording());
        interruptedRef.current = { origin: 'manual', voicedMs: 0, userSpeaking: false };
        diag('mic', 'closed_for_warning', { origin: 'manual', user_speaking: false, voiced_ms: 0,
          question_interrupted: true, while: 'starting' });
      }
    } catch (error) {
      console.warn('[LIVE] Microphone error:', error);
      say('Could not start the microphone.');
      void announce('connection_failed', 'error');
    } finally {
      busyRef.current = false;
    }
  };

  /** `finishedAt`: when the user stopped speaking (ms) - the latency clock starts here. */
  const stopAndAsk = async (finishedAt: number, manual = false,
                            info: Record<string, unknown> = { reason: 'manual' }) => {
    if (busyRef.current) return;
    busyRef.current = true;
    vadRef.current = null;
    let audioUri: string | null = null;
    const epoch = epochRef.current;
    try {
      const recordedMs = Date.now() - recordingStartedAtRef.current;
      audioUri = await stopRecording();
      if (manual && recordedMs < MIN_MANUAL_RECORDING_MS) {
        // Opened and closed without a question: nothing is sent.
        diag('mic', 'discarded', { reason: 'manual_too_short', recorded_ms: recordedMs });
        setPhase('idle');
        say("I didn't hear a question.");
        return;
      }
      // Never send the same recording twice (stale file after an interrupted recorder).
      if (audioUri && audioUri === lastSentUriRef.current) audioUri = null;
      void playEarcon('listen_stop');
      setPhase('thinking');
      say('Thinking...');
      coordinator.pump();                 // warnings that waited for the user's question play now

      if (!audioUri) throw new Error('No recording');
      lastSentUriRef.current = audioUri;
      const recordingInfo = { ...info, recorded_ms: recordedMs, hands_free: handsFreeRef.current };
      diag('ask', 'sent', recordingInfo);

      // ONE request: the server hears the recording, takes the newest
      // camera frame and the memory, and answers.
      const controller = new AbortController();
      askAbortRef.current = controller;
      const result = await requestLiveAnswer({
        question: '',
        questionAudioUri: audioUri,
        recordingInfo,
      }, controller.signal);
      if (askAbortRef.current === controller) askAbortRef.current = null;

      if (!mountedRef.current) return;
      if (epoch !== epochRef.current) {
        // The app left / the stream restarted meanwhile: this answer is about the old view.
        console.warn('[LIVE] Answer to an old recording discarded');
        setPhase('idle');
        return;
      }
      diag('ask', 'answered', { basis: result.basis, memory_used: result.memoryUsed,
        heard_chars: (result.questionHeard || '').length,
        ready_s: +((Date.now() - finishedAt) / 1000).toFixed(1) });
      setFeedbackLanguage(result.answerLanguage);
      setQuestion(result.questionHeard || result.question);
      setAnswer(result.answer);
      lastAnswerRef.current = { text: result.answer, language: speechLanguageOf(result.answerLanguage) };
      // APK #6: "Evidence strong" was shown on wrong answers (it is the model's own rating,
      // offline only "an image was available"). Show what the answer was BASED ON instead.
      const base =
        `Based on: ${result.basis || 'current view'} | memory used ${result.memoryUsed} | ` +
        `answer ready ${((Date.now() - finishedAt) / 1000).toFixed(1)} s`;
      setDetails(base);
      say('Answer ready.');
      // APK #7: "Answer ready" was shown while the button still said "Thinking..." (disabled)
      // until the first sound - up to 15 s for a long reading. The answer's speech has begun
      // from now on: the button is "Stop Speaking" and works at once.
      if (result.speechJob) setPhase('speaking');

      if (epoch !== epochRef.current || !mountedRef.current) return;
      if (result.speechJob && phaseRef.current !== 'speaking') return;   // stopped before it started
      if (result.speechJob) {
        // Warnings playing / queued: the answer starts right after them (never cuts them),
        // and a warning arriving later pauses it and it resumes (Option D, coordinator).
        playAnswer(result.speechJob, () => {
          // Real end-to-end latency: user stopped speaking -> first word heard.
          const seconds = (Date.now() - finishedAt) / 1000;
          if (mountedRef.current) setDetails(`${base} | first word ${seconds.toFixed(1)} s`);
          if (result.qaId) void reportFirstWord(result.qaId, seconds);
        });
      } else {
        setPhase('idle');
        armHandsFree();
      }
      if (isScreenReaderOn() && !result.speechJob) {
        AccessibilityInfo.announceForAccessibility(result.answer);
      }
    } catch (error) {
      console.warn('[LIVE] Ask failed:', error);
      diag('ask', isNoSpeech(error) ? 'rejected_no_speech' : 'failed', {
        status: error instanceof BackendError ? error.status : null,
        message: error instanceof Error ? error.message.slice(0, 100) : String(error).slice(0, 100),
      });
      setPhase('idle');
      if (epoch !== epochRef.current || !mountedRef.current) {
        return;                           // cancelled with the old view: say nothing
      }
      if (isNoSpeech(error) || (error instanceof Error && error.message === 'No recording')) {
        // Nobody spoke (noise, a cough, the mic opened and closed): the laptop
        // rejected the recording before any AI saw it. Hands-free: listen again quietly.
        if (manual || !handsFreeRef.current) {
          say("I didn't hear a question. Please try again.");
          void announce('not_understood', 'error');
        }
        armHandsFree(300, true);
        return;
      }
      if (error instanceof BackendError && error.status === 422) {
        say('I could not understand the question. Please try again.');
        void announce('not_understood', 'error');
      } else if (error instanceof BackendError && error.status === 401) {
        say('The laptop needs the access code. Check Settings > Access code.');
        AccessibilityInfo.announceForAccessibility('The laptop needs the access code. Check the settings.');
      } else if (error instanceof BackendError && error.status === 409) {
        say('The camera is not streaming yet.');
        void announce('ask_question_first', 'error');
      } else if (error instanceof BackendError) {
        say('I could not answer right now. Please try again.');
        void announce('analysis_failed', 'error');
      } else {
        say('Connection problem. Please try again.');
        void announce('connection_failed', 'error');
      }
      armHandsFree(2500);
    } finally {
      removeFile(audioUri);               // the recording is never kept
      busyRef.current = false;
    }
  };

  // The main button never cancels a safety warning (warningMic.mainButtonAction, approved 30 Nov 2026).
  const onMainButton = () => {
    const action = mainButtonAction({ phase: phaseRef.current, handsFree: handsFreeRef.current,
                                      warningsPending: coordinator.warningsPending, held: askHeldRef.current });
    if (action === 'cancel_hold') {
      setAskHeld(false, 'second press');
      say(coordinator.warningsPending ? HOLD_CANCELLED_MESSAGE : 'Question cancelled.');
    } else if (action === 'hold') {
      clearArmTimer();
      setAskHeld(true, 'pressed during a safety warning');
      say(HOLD_MESSAGE);
    } else if (action === 'stop_hands_free') {
      setHandsFree(false, true);          // accessible way to stop listening
    } else if (action === 'send_question') {
      void stopAndAsk(Date.now(), true);
    } else if (action === 'stop_answer') {
      // Stop Speaking: the answer stops; a warning speaking finishes and queued ones still play.
      const warnings = coordinator.warningsPending;
      stopAnswerOnly('user pressed Stop Speaking');
      setPhase('idle');
      say(warnings ? 'Answer stopped. The safety warning continues.' : 'Stopped.');
      armHandsFree();                     // (listens only once no warning is left)
    } else if (action === 'start_listening') {
      clearArmTimer();
      void startListening();
    }
  };

  // Repeat: also while hands-free LISTENS and the user is not speaking (repeatControl.ts).
  const repeat = () => {
    const lastJob = lastJobRef.current;
    if (!lastJob) return;
    const last = lastAnswerRef.current;
    void runRepeat<SpeechJobRef>({
      phase: phaseRef.current, recording: recordingRef.current, handsFree: handsFreeRef.current,
      userSpeaking: Boolean(vadRef.current?.speaking), hasJob: true, pending: repeatPendingRef.current,
    }, {
      setPending: (on) => { repeatPendingRef.current = on; },
      stopListening: clearArmTimer,
      closeMicDiscard: async () => {
        vadRef.current = null;
        removeFile(await stopRecording());
        setPhase('idle');
      },
      setSpeaking: () => setPhase('speaking'),
      isStillWanted: () => mountedRef.current && phaseRef.current === 'speaking',
      lastIncomplete: lastIncompleteRef.current,
      answerText: last?.text ?? null,
      // The saved audio is the CUT one: generate the whole answer again (a voice request).
      regenerate: (text) => createSpeechJob({ text, language: last?.language ?? 'en' }),
      lastJob,
      play: (job) => playAnswer(job),         // a replay is cached on the server: no quota
      onFailed: () => {
        if (!mountedRef.current) return;
        setPhase('idle');
        say('Voice unavailable. The answer is shown on screen.');
        void announce('voice_unavailable', 'error');
        armHandsFree();
      },
      onUserSpeaking: () => say('Still listening to you. Press Repeat after your question.'),
      diag: (event, data) => diag('speech', event, { ...data, language: last?.language }),
    }).then((done) => {
      if (done !== 'ignored') diag('speech', 'repeat', { done });
    });
  };

  // ---------------- warnings without being asked (bonus) ----------------

  useEffect(() => {
    if (!streaming) return;
    let active = true;
    let timer: ReturnType<typeof setTimeout> | null = null;

    const poll = async () => {
      if (timer) clearTimeout(timer);
      timer = null;
      const controller = new AbortController();
      const guard = setTimeout(() => controller.abort(), ALERT_FETCH_TIMEOUT_MS);
      try {
        const response = await fetch(
          `${BACKEND_URL}/memory/alerts?device=${encodeURIComponent(getDeviceId())}&caps=${ALERT_CAPS}`,
          { headers: authHeaders(), signal: controller.signal }
        );
        const receivedAt = Date.now();
        if (response.ok) {
          const data = (await response.json()) as { alerts: LiveAlert[] };
          // The server returns only warnings valid NOW (not expired, scene still in view),
          // oldest first. Every new one is SHOWN at once; the coordinator queues them (FIFO,
          // each id once), plays them one after another, PAUSES a playing answer and
          // resumes it afterwards, and drops a queued one this list no longer contains.
          // A warning never waits for the user any more: it takes the microphone first
          // (prepareForAudio, warningMic.ts) - the question is asked again afterwards.
          const micOpen = recordingRef.current;
          const userSpeaking = Boolean(vadRef.current?.speaking);
          const added = coordinator.offer(data.alerts, receivedAt, true);
          for (const a of added) {
            if (shownAlertsRef.current.has(a.id)) continue;
            shownAlertsRef.current.add(a.id);
            diag('warning', 'received', { id: a.id, expires_in: a.expires_in, mic_open: micOpen,
              user_speaking: userSpeaking, phase: phaseRef.current, hands_free: handsFreeRef.current,
              answer_paused: coordinator.answerPaused, queued: coordinator.queuedIds().length });
            ackAlert(a.id, 'displayed');
          }
        } else {
          coordinator.pollFailed();
          diag('warning', 'poll_failed', { status: response.status });
        }
      } catch (error) {
        // Network blip / timeout: try again on the next poll. APK #6: "Fetch request has been
        // canceled" = OUR 5-s timeout fired (laptop did not answer), not a network error text.
        coordinator.pollFailed();       // an unconfirmed warning is never played
        diag('warning', 'poll_failed', controller.signal.aborted
          ? { error: `timeout: no answer from the laptop within ${ALERT_FETCH_TIMEOUT_MS / 1000} s` }
          : { error: String(error).slice(0, 80) });
      } finally {
        clearTimeout(guard);
      }
      if (active) timer = setTimeout(() => { void poll(); }, ALERT_POLL_MS);
    };
    pollAlertsNowRef.current = () => { if (active) void poll(); };

    void poll();
    return () => {
      active = false;
      pollAlertsNowRef.current = null;
      if (timer) clearTimeout(timer);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [streaming]);

  // ---------------- UI ----------------

  const mainLabel =
    askHeld ? 'Cancel Question (starts after the warning)'
    : phase === 'listening'
      ? handsFree ? 'Stop Listening' : 'Stop and Get Answer'
      : phase === 'thinking' ? 'Thinking...'
        : phase === 'speaking' ? 'Stop Speaking'
          : 'Ask a Question';

  return (
    <View style={styles.container}>
      <Text
        style={styles.status}
        accessibilityLiveRegion="polite"
      >
        {status}
      </Text>
      {phase === 'listening' && handsFree && micInfo.length > 0 && (
        // Visual diagnostic for the phone test (not read by the screen reader).
        <Text style={styles.micInfo} importantForAccessibility="no-hide-descendants" accessibilityElementsHidden>
          {micInfo}
        </Text>
      )}

      <Pressable
        style={[
          styles.mainButton,
          phase === 'listening' && styles.listening,
          (!streaming || phase === 'thinking') && styles.disabled,
        ]}
        onPress={onMainButton}
        disabled={!streaming || phase === 'thinking'}
        accessibilityRole="button"
        accessibilityLabel={mainLabel}
        accessibilityHint={
          askHeld
            ? 'Cancels the question that waits for the safety warning'
            : phase === 'idle'
            ? 'Starts listening to your question about what the camera sees'
            : phase === 'listening' && handsFree
              ? 'Stops hands-free listening'
              : undefined
        }
        accessibilityState={{ disabled: !streaming || phase === 'thinking', busy: phase === 'thinking' }}
      >
        <Text style={styles.mainText}>{mainLabel}</Text>
      </Pressable>

      <Pressable
        style={[styles.handsFree, handsFree && styles.handsFreeOn, !streaming && styles.disabled]}
        onPress={() => setHandsFree(!handsFree, true)}
        disabled={!streaming}
        accessibilityRole="switch"
        accessibilityLabel="Hands-free conversation"
        accessibilityHint="When on, I listen again automatically after each answer"
        accessibilityState={{ checked: handsFree, disabled: !streaming }}
      >
        <Text style={styles.handsFreeText}>
          {handsFree ? 'Hands-free: ON (tap to stop)' : 'Hands-free: OFF'}
        </Text>
      </Pressable>

      {answer.length > 0 && (<>
        {/* APK #7: a long answer (a full page) pushed the preview and the buttons off the
            screen with no way to scroll. The answer scrolls in its own area (never shortened);
            each paragraph is its own element so TalkBack can move through a long reading. */}
        <ScrollView
          style={[styles.answerScroll, { maxHeight: ANSWER_MAX_HEIGHT }]}
          contentContainerStyle={styles.answerBox}
          nestedScrollEnabled={true}
          persistentScrollbar={true}
          accessibilityLabel="Answer"
        >
          {question.length > 0 && (
            <Text style={styles.question}>{`You asked: ${question}`}</Text>
          )}
          {answer.split(/\n+/).filter(p => p.trim().length > 0).map((paragraph, i) => (
            <Text key={i} style={styles.answer}>{paragraph}</Text>
          ))}
          <Text style={styles.details}>{details}</Text>
        </ScrollView>
        <Pressable
          style={[styles.repeat, !repeatButtonEnabled(phase, handsFree) && styles.disabled]}
          onPress={repeat}
          disabled={!repeatButtonEnabled(phase, handsFree)}
          accessibilityRole="button"
          accessibilityLabel="Repeat the answer"
          accessibilityState={{ disabled: !repeatButtonEnabled(phase, handsFree) }}
        >
          <Text style={styles.repeatText}>Repeat Answer</Text>
        </Pressable>
      </>)}
    </View>
  );
}

const styles = StyleSheet.create({
  container: { width: '100%', marginTop: 10, flexShrink: 1 },
  answerScroll: { marginTop: 10, flexGrow: 0, flexShrink: 1, borderRadius: 12, backgroundColor: '#1E293B' },
  status: { color: '#FFFFFF', fontSize: 15, textAlign: 'center', marginBottom: 8 },
  micInfo: { color: '#94A3B8', fontSize: 12, textAlign: 'center', marginBottom: 6 },
  mainButton: {
    backgroundColor: '#5DD6C0', padding: 20, borderRadius: 16,
    alignItems: 'center', minHeight: 72, justifyContent: 'center',
  },
  listening: { backgroundColor: '#F87171' },
  disabled: { opacity: 0.5 },
  mainText: { color: '#101827', fontSize: 20, fontWeight: 'bold' },
  handsFree: {
    backgroundColor: '#334155', padding: 14, borderRadius: 14,
    alignItems: 'center', marginTop: 10, minHeight: 52, justifyContent: 'center',
  },
  handsFreeOn: { backgroundColor: '#0F766E' },
  handsFreeText: { color: '#FFFFFF', fontSize: 17, fontWeight: 'bold' },
  answerBox: { padding: 12 },
  question: { color: '#94A3B8', fontSize: 14, marginBottom: 6 },
  answer: { color: '#FFFFFF', fontSize: 17, lineHeight: 25, marginBottom: 6 },
  details: { color: '#94A3B8', fontSize: 12, marginTop: 6 },
  repeat: {
    backgroundColor: '#94A3B8', padding: 12, borderRadius: 12,
    alignItems: 'center', marginTop: 8,
  },
  repeatText: { color: '#101827', fontSize: 16, fontWeight: 'bold' },
});
