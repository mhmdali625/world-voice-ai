/**
 * LiveAskPanel <-> PlaybackCoordinator wiring, as pure functions (tested by
 * tests/coordinatorWiring.harness.cjs with the REAL coordinator).
 *
 * APK #11 phone test T5 (30 Nov 2026): the laptop cut an answer (test fault) and the player
 * reported it `incomplete`, but the panel never spoke the "answer interrupted" notice and Repeat
 * replayed the cut job ("Voice unavailable"). Root cause: the panel's hand-written forwarding
 * `onAnswerEnded: (finished, heard) => hook(...)(finished, heard)` dropped the third argument
 * (`incomplete`) added that morning; TypeScript accepts a function with fewer parameters and
 * the coordinator tests used their own wiring. Every call is now forwarded with ALL arguments,
 * and the panel's decisions live here, so the real path is tested.
 */
import type { CoordinatorDeps, SessionCallbacks } from './playbackCoordinator';
import type { SpeechCallbacks, SpeechMetrics } from './speechPlayer';

type Deps<Job> = CoordinatorDeps<Job>;
type HookKey = 'createSession' | 'createWarningJob' | 'prepareForAudio' | 'onWarningStart' |
  'speakWithoutVoice' | 'onAnswerEnded' | 'onIdle';

/** The panel's handlers, looked up at call time (they change on every render). */
export type HookLookup<Job> = <K extends HookKey>(key: K) => Deps<Job>[K] | undefined;

/** Coordinator dependencies that call the panel's CURRENT handlers with every argument. */
export function forwardCoordinatorHooks<Job>(
  hook: HookLookup<Job>,
  fixed: Pick<Deps<Job>, 'ack' | 'requestPoll' | 'diag'>,
): Deps<Job> {
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const call = (key: HookKey, args: unknown[]): any => (hook(key) as ((...a: unknown[]) => unknown) | undefined)?.(...args);
  return {
    createSession: (...args) => call('createSession', args),
    createWarningJob: (...args) => call('createWarningJob', args),
    prepareForAudio: (...args) => call('prepareForAudio', args),
    onWarningStart: (...args) => { call('onWarningStart', args); },
    speakWithoutVoice: (...args) => Boolean(call('speakWithoutVoice', args)),
    onAnswerEnded: (...args) => { call('onAnswerEnded', args); },
    onIdle: (...args) => { call('onIdle', args); },
    ack: fixed.ack,
    requestPoll: fixed.requestPoll,
    diag: fixed.diag,
  };
}

/** Player callbacks for one coordinator session (answer or warning). */
export function sessionCallbacksFor(
  kind: 'answer' | 'warning',
  cb: SessionCallbacks,
  hooks: {
    onPhase?: SpeechCallbacks['onPhase']; onDiag?: SpeechCallbacks['onDiag'];
    onDone?: (incomplete: boolean) => void; active?: () => boolean;      // active = panel still mounted
  },
): SpeechCallbacks {
  let firstSound = false;
  let over = false;
  return {
    onDiag: hooks.onDiag,
    onPhase: (p) => {
      if (over || (hooks.active && !hooks.active())) return;
      if (p === 'playing' && !firstSound) {
        firstSound = true;
        cb.onFirstSound?.();
      }
      hooks.onPhase?.(p);
    },
    onFinished: (metrics: SpeechMetrics) => {
      if (over) return;
      over = true;
      const incomplete = kind === 'answer' && Boolean(metrics.incomplete);
      hooks.onDone?.(incomplete);
      cb.onFinished?.(incomplete);
    },
    onError: (_error, heard) => {
      if (over) return;
      over = true;
      cb.onError?.(heard);
    },
  };
}

/** What the panel does when the coordinator reports the end of an answer. */
export type AnswerEndedAction = 'notice_ended' | 'failed' | 'interrupted' | 'complete';

export function answerEndedAction(finished: boolean, incomplete: boolean | undefined, noticePlaying: boolean): AnswerEndedAction {
  if (noticePlaying) return 'notice_ended';      // the "answer interrupted" notice itself ended
  if (!finished) return 'failed';
  return incomplete ? 'interrupted' : 'complete';
}

/** Repeat: the saved audio of a CUT answer is incomplete -> generate the whole answer again. */
export function repeatAction(lastIncomplete: boolean, hasAnswerText: boolean): 'regenerate' | 'replay' {
  return lastIncomplete && hasAnswerText ? 'regenerate' : 'replay';
}
