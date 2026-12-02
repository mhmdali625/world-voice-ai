/**
 * Repeat button (APK #12 T5 retest, 30 Nov 2026), pure and tested (tests/repeatControl.harness.cjs).
 *
 * After an interrupted answer the notice says "Press Repeat", but with hands-free on the panel
 * is back in "listening" and Repeat was disabled (phase !== 'idle'): the user had to switch
 * hands-free off first. Repeat is now also allowed while hands-free LISTENS and the user is NOT
 * speaking (a safety warning, unlike Repeat, takes the microphone even then: warningMic.ts):
 * the microphone is closed, the partial recording discarded, the panel goes idle, then the
 * answer is replayed (complete) or generated again from the beginning (cut). A question the
 * user is speaking, or a recording the user started by hand, is never discarded.
 */
import { repeatAction } from './coordinatorWiring';

export type Phase = 'idle' | 'listening' | 'thinking' | 'speaking';

export type RepeatPress = {
  phase: Phase;
  recording: boolean;          // the microphone is open
  handsFree: boolean;
  userSpeaking: boolean;       // the voice detector hears the user right now
  hasJob: boolean;             // there is an answer to repeat
  pending: boolean;            // a Repeat is already being carried out
};

export type RepeatPressAction = 'repeat' | 'close_mic_then_repeat' | 'user_speaking' | 'ignore';

export function repeatPressAction(s: RepeatPress): RepeatPressAction {
  if (s.pending || !s.hasJob) return 'ignore';                 // rapid taps: one Repeat at a time
  if (s.phase === 'idle') return s.recording ? 'ignore' : 'repeat';
  if (s.phase === 'listening' && s.handsFree) return s.userSpeaking ? 'user_speaking' : 'close_mic_then_repeat';
  return 'ignore';                                             // thinking / speaking / a manual question
}

/** The button is enabled when a Repeat could be carried out (speaking is checked at the press). */
export function repeatButtonEnabled(phase: Phase, handsFree: boolean): boolean {
  return phase === 'idle' || (phase === 'listening' && handsFree);
}

export type RepeatDeps<Job> = {
  setPending: (on: boolean) => void;          // while true the panel never opens the microphone
  stopListening: () => void;                  // clears the hands-free re-arm timer
  closeMicDiscard: () => Promise<void>;       // stop the recorder, delete the partial file
  setSpeaking: () => void;
  isStillWanted: () => boolean;               // still mounted and nothing (Stop, a question) intervened
  lastIncomplete: boolean;                    // the last answer's audio was CUT
  answerText: string | null;
  regenerate: (text: string) => Promise<Job>; // a NEW speech job for the whole answer
  lastJob: Job;
  play: (job: Job) => void;                   // panel.playAnswer -> coordinator (warnings first, no overlap)
  onFailed: () => void;
  onUserSpeaking: () => void;
  diag: (event: string, data: Record<string, unknown>) => void;
};

/** Carry out a Repeat press. Returns what was done (for diagnostics and tests). */
export async function runRepeat<Job>(press: RepeatPress, deps: RepeatDeps<Job>):
  Promise<'ignored' | 'user_speaking' | 'replayed' | 'regenerated' | 'failed' | 'abandoned'> {
  const action = repeatPressAction(press);
  if (action === 'ignore') return 'ignored';
  if (action === 'user_speaking') {
    deps.onUserSpeaking();
    return 'user_speaking';
  }
  deps.setPending(true);
  try {
    deps.stopListening();
    if (action === 'close_mic_then_repeat') {
      await deps.closeMicDiscard();
      deps.diag('repeat_closed_mic', { phase: press.phase });
    }
    deps.setSpeaking();
    if (repeatAction(deps.lastIncomplete, Boolean(deps.answerText)) === 'regenerate' && deps.answerText) {
      deps.diag('repeat_regenerated', { chars: deps.answerText.length });
      let job: Job;
      try {
        job = await deps.regenerate(deps.answerText);
      } catch {
        deps.onFailed();
        return 'failed';
      }
      if (!deps.isStillWanted()) return 'abandoned';
      deps.play(job);
      return 'regenerated';
    }
    deps.play(deps.lastJob);
    return 'replayed';
  } finally {
    deps.setPending(false);
  }
}
