/**
 * Safety warnings take the microphone (approved 30 Nov 2026, "Option A"), pure and tested
 * (tests/warningMic.harness.cjs).
 *
 * Before: a warning waited while the voice detector believed the user was speaking (a hands-free
 * question, or room noise taken for speech - the APK #10 "slow warning" finding), and always
 * waited for a recording the user had started with the button. Now a confirmed warning closes
 * ANY open recording first and plays at once:
 *   - the partial recording is discarded, never sent (no half questions, nothing sent twice),
 *     and the microphone is closed BEFORE the warning tone and voice (never recorded as speech);
 *   - the microphone stays closed until every queued warning has finished (coordinator onIdle);
 *   - hands-free: listening resumes by itself; "Please repeat your question" is spoken first,
 *     but only if at least REPEAT_PROMPT_MIN_VOICED_MS of real speech was cut off (background
 *     noise / a false start: no prompt);
 *   - button recording: back to idle with an on-screen message, no spoken prompt, hands-free is
 *     not switched on.
 */

/** Real speech (ms at the voice level) that must have been cut off for the spoken prompt. */
export const REPEAT_PROMPT_MIN_VOICED_MS = 700;

/** Shown (not spoken) after the warnings when a button recording was interrupted. */
export const RETRY_MESSAGE = 'Your question was interrupted. Press Ask a Question to try again.';

/** Spoken after the warnings when a hands-free question was cut off. */
export const REPEAT_PROMPT: Record<string, string> = {
  en: 'Please repeat your question.',
  fr: 'Veuillez répéter votre question.',
  ar: 'من فضلك أعد سؤالك.',
  'ar-LB': 'عيد سؤالك لو سمحت.',
};

/** Who opened the recording: hands-free listening, or the user's Ask a Question button. */
export type MicOrigin = 'hands_free' | 'manual';

export type MicState = {
  recording: boolean;          // the microphone is open
  origin: MicOrigin | null;    // null = unknown (treated as the user's own button recording)
  userSpeaking: boolean;       // the voice detector hears the user right now (hands-free only)
  voicedMs: number;            // speech heard at the voice level in this recording (hands-free only)
};

/** A question the warning cut off (consumed when the warnings are over). */
export type InterruptedQuestion = { origin: MicOrigin; voicedMs: number; userSpeaking: boolean };

/**
 * What a confirmed warning does to the microphone, just before it plays. `close`: stop the
 * recorder and DISCARD the file. `interrupted`: a question was (or may have been) cut off.
 */
export function micOnWarning(s: MicState): { close: boolean; interrupted: InterruptedQuestion | null } {
  if (!s.recording) return { close: false, interrupted: null };
  const origin: MicOrigin = s.origin ?? 'manual';
  const voicedMs = Number.isFinite(s.voicedMs) ? Math.max(0, s.voicedMs) : 0;
  // Hands-free window where nobody is speaking: closed silently (as before this change).
  if (origin === 'hands_free' && !s.userSpeaking) return { close: true, interrupted: null };
  return { close: true, interrupted: { origin, voicedMs, userSpeaking: s.userSpeaking } };
}

export type AfterWarnings = 'listen' | 'repeat_prompt' | 'retry_message' | 'start_held_question' | 'nothing';

/**
 * Every warning has finished (coordinator onIdle). `listen` = the usual re-arm (it does nothing
 * itself when hands-free is off or the stream is down). `askHeld`: Ask a Question was pressed
 * during the warnings - that question now starts (no prompt / retry message for an older one).
 */
export function afterWarnings(cut: InterruptedQuestion | null,
                              ctx: { handsFree: boolean; streaming: boolean; cameraStopped: boolean; askHeld?: boolean }): AfterWarnings {
  // The user stopped the camera / the stream is gone: no held question, no prompt, no message.
  if (!ctx.streaming || ctx.cameraStopped) return cut || ctx.askHeld ? 'nothing' : 'listen';
  if (ctx.askHeld) return 'start_held_question';
  if (!cut) return 'listen';
  if (cut.origin === 'manual') return 'retry_message';
  if (!ctx.handsFree) return 'nothing';              // hands-free switched off meanwhile
  return cut.userSpeaking && cut.voicedMs >= REPEAT_PROMPT_MIN_VOICED_MS ? 'repeat_prompt' : 'listen';
}

// ---------------- the main button never cancels a safety warning (approved 30 Nov 2026) ----------------

/** Shown when Ask a Question is pressed during a safety warning (the press is held). */
export const HOLD_MESSAGE = 'Safety warning first. Listening will start right after it.';
/** Shown when the held request is cancelled by a second press. */
export const HOLD_CANCELLED_MESSAGE = 'Question cancelled. The safety warning continues.';

export type MainButtonAction =
  | 'start_listening' | 'hold' | 'cancel_hold' | 'stop_answer' | 'stop_hands_free' | 'send_question' | 'none';

/**
 * The main button. Before: in idle it stopped ALL speech (a playing safety warning, and the queued
 * ones) to open the microphone. Now during a warning (playing, queued, or re-checked) the press is
 * HELD - the question starts right after the last warning - and a second press cancels it.
 * "Stop Speaking" stops the answer only (coordinator.stopAnswerOnly), never a warning.
 */
export function mainButtonAction(s: { phase: 'idle' | 'listening' | 'thinking' | 'speaking'; handsFree: boolean;
                                      warningsPending: boolean; held: boolean }): MainButtonAction {
  if (s.held) return 'cancel_hold';
  if (s.phase === 'listening') return s.handsFree ? 'stop_hands_free' : 'send_question';
  if (s.phase === 'speaking') return 'stop_answer';
  if (s.phase === 'idle') return s.warningsPending ? 'hold' : 'start_listening';
  return 'none';
}
