/*
 * Panel <-> coordinator wiring (APK #11 phone test T5, 30 Nov 2026), no phone needed.
 *
 * The phone reported a cut answer `incomplete`, but the panel never spoke the "answer
 * interrupted" notice and Repeat replayed the cut job: the panel's hand-written forwarding
 * dropped the third argument of onAnswerEnded. The coordinator harness could not see it (it
 * uses its own wiring). This harness compiles the REAL coordinatorWiring.ts (used by
 * LiveAskPanel) + playbackCoordinator.ts and drives the coordinator THROUGH that wiring:
 *   fake player --sessionCallbacksFor--> coordinator --forwardCoordinatorHooks--> panel hooks
 *
 *   node tests/coordinatorWiring.harness.cjs        (from the mobile folder)
 */
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const MOBILE = path.resolve(__dirname, '..');
const OUT = fs.mkdtempSync(path.join(os.tmpdir(), 'wv-wiring-test-'));
try {
  execFileSync(process.execPath, [
    path.join(MOBILE, 'node_modules', 'typescript', 'bin', 'tsc'), '--ignoreConfig',
    '--outDir', OUT, '--module', 'commonjs', '--target', 'es2020', '--moduleResolution', 'node',
    '--skipLibCheck', '--esModuleInterop', '--noEmitOnError', 'false', '--ignoreDeprecations', '6.0',
    path.join(MOBILE, 'Services', 'coordinatorWiring.ts'), path.join(MOBILE, 'Services', 'playbackCoordinator.ts'),
  ], { stdio: 'pipe' });
} catch (error) {
  if (!fs.existsSync(path.join(OUT, 'coordinatorWiring.js'))) { console.error(String(error.stdout || error)); process.exit(2); }
}
const W = require(path.join(OUT, 'coordinatorWiring.js'));
const { PlaybackCoordinator } = require(path.join(OUT, 'playbackCoordinator.js'));

const results = [];
const check = (ok, name, detail = '') => {
  results.push(!!ok);
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}${ok ? '' : '  -> ' + detail}`);
};

// ---------- 1. every forwarded hook receives ALL its arguments ----------
const KEYS = ['createSession', 'createWarningJob', 'prepareForAudio', 'onWarningStart', 'speakWithoutVoice', 'onAnswerEnded', 'onIdle'];
const got = {};
const hooks = {};
for (const k of KEYS) hooks[k] = (...args) => { got[k] = args; return k === 'speakWithoutVoice' ? true : undefined; };
const deps = W.forwardCoordinatorHooks((k) => hooks[k], { ack() {}, requestPoll() {}, diag() {} });
for (const k of KEYS) {
  deps[k]('a1', 'a2', 'a3', 'a4');
  check(JSON.stringify(got[k]) === JSON.stringify(['a1', 'a2', 'a3', 'a4']), `forward ${k}: all 4 arguments reach the panel`,
    JSON.stringify(got[k]));
}
check(deps.speakWithoutVoice({}) === true, 'speakWithoutVoice returns the panel result (boolean)');
let late = 0;
const swap = {};
const deps2 = W.forwardCoordinatorHooks((k) => swap[k], { ack() {}, requestPoll() {}, diag() {} });
swap.onIdle = () => { late += 1; };                 // handler set AFTER the deps were built (React re-render)
deps2.onIdle();
check(late === 1, 'the CURRENT panel handler is called (looked up at call time)');

// ---------- 2. end to end: player end -> sessionCallbacksFor -> coordinator -> forward -> panel ----------
function world() {
  const w = { t: 0, timers: [], ended: [], idle: 0, diags: [], sessions: [] };
  class FakePlayer {                               // stands for ContinuousSpeech: calls the SpeechCallbacks
    constructor(job, callbacks) { Object.assign(this, { job, callbacks, isPaused: false, lastProgressAt: 0 }); w.sessions.push(this); }
    start() { this.callbacks.onPhase && this.callbacks.onPhase('playing'); }
    stop() { this.stopped = true; }
    pause() { this.isPaused = true; return 1; }
    resume() { this.isPaused = false; return true; }
    finish(incomplete) { this.callbacks.onFinished({ incomplete, job: null, stalls: 0, stalledMs: 0, requestedAt: 0, firstSoundAt: 0 }); }
  }
  const panel = {
    createSession: (job, kind, cb) => new FakePlayer(job, W.sessionCallbacksFor(kind, cb, { active: () => true })),
    createWarningJob: async (alert) => ({ id: alert.id }),
    prepareForAudio: async () => true,
    onAnswerEnded: (...args) => w.ended.push(args),
    onIdle: () => { w.idle += 1; },
  };
  w.coord = new PlaybackCoordinator(W.forwardCoordinatorHooks((k) => panel[k], {
    ack() {}, requestPoll() {}, diag: (event) => w.diags.push(event),
  }));
  return w;
}

let w = world();
w.coord.playAnswer({ id: 'CUT' });
w.sessions[0].finish(true);
check(JSON.stringify(w.ended) === JSON.stringify([[true, true, true]]),
  'CUT answer: the panel receives onAnswerEnded(finished=true, heard=true, incomplete=TRUE)', JSON.stringify(w.ended));
check(w.diags.includes('answer_incomplete') && w.idle === 1, 'coordinator logged answer_incomplete; listening re-armed once',
  `${w.diags} idle=${w.idle}`);

w = world();
w.coord.playAnswer({ id: 'OK' });
w.sessions[0].finish(false);
check(JSON.stringify(w.ended) === JSON.stringify([[true, true, false]]), 'normal answer: incomplete=false (no notice)',
  JSON.stringify(w.ended));

// A warning player can never make an answer "incomplete".
const seen = [];
const cbs = W.sessionCallbacksFor('warning', { onFinished: (i) => seen.push(i) }, {});
cbs.onFinished({ incomplete: true });
check(JSON.stringify(seen) === '[false]', 'a warning session never reports incomplete', JSON.stringify(seen));
const once = [];
const cbs2 = W.sessionCallbacksFor('answer', { onFinished: (i) => once.push(i), onError: () => once.push('err') }, {});
cbs2.onFinished({ incomplete: true }); cbs2.onFinished({ incomplete: false }); cbs2.onError(new Error('x'), true);
check(JSON.stringify(once) === '[true]', 'the end is reported exactly once', JSON.stringify(once));
const fs1 = [];
const cbs3 = W.sessionCallbacksFor('answer', { onFirstSound: () => fs1.push(1) }, { active: () => false });
cbs3.onPhase('playing');
check(fs1.length === 0, 'unmounted panel: no first-sound callback (old createSession behaviour kept)');

// ---------- 3. the panel's decisions (used by LiveAskPanel) ----------
check(W.answerEndedAction(true, true, false) === 'interrupted', 'cut answer -> speak the interrupted notice');
check(W.answerEndedAction(true, false, false) === 'complete', 'complete answer -> nothing extra');
check(W.answerEndedAction(false, undefined, false) === 'failed', 'failed answer -> "voice unavailable" (unchanged)');
check(W.answerEndedAction(true, true, true) === 'notice_ended', 'the notice itself ending never triggers another notice');
check(W.repeatAction(true, true) === 'regenerate', 'Repeat after a CUT answer -> a NEW job from the beginning');
check(W.repeatAction(false, true) === 'replay', 'Repeat after a complete answer -> replay the saved audio (no request)');
check(W.repeatAction(true, false) === 'replay', 'no answer text -> replay (cannot regenerate)');

// ---------- 4. the panel flow over these pieces: cut -> notice once -> Repeat regenerates ----------
w = world();
const flow = { notices: 0, noticePlaying: false, lastIncomplete: false };
const onEnded = (finished, _heard, incomplete) => {           // same steps as LiveAskPanel.onAnswerEnded
  const a = W.answerEndedAction(finished, incomplete, flow.noticePlaying);
  if (a === 'notice_ended') { flow.noticePlaying = false; return; }
  if (a === 'failed') return;
  flow.lastIncomplete = a === 'interrupted';
  if (a === 'interrupted') { flow.notices += 1; flow.noticePlaying = true; w.coord.playAnswer({ id: 'NOTICE' }); }
};
w = (() => { const x = world(); return x; })();
const panel2 = { createSession: (job, kind, cb) => { const p = { job, cb: W.sessionCallbacksFor(kind, cb, {}), start() {}, stop() {}, pause: () => 1, resume: () => true, isPaused: false, lastProgressAt: 0 }; sessions2.push(p); return p; },
  createWarningJob: async () => ({}), prepareForAudio: async () => true, onAnswerEnded: (...a) => onEnded(...a), onIdle() {} };
const sessions2 = [];
const coord2 = new PlaybackCoordinator(W.forwardCoordinatorHooks((k) => panel2[k], { ack() {}, requestPoll() {}, diag() {} }));
w.coord = coord2;
coord2.playAnswer({ id: 'CUT' });
sessions2[0].cb.onFinished({ incomplete: true });            // the cut answer ends
check(flow.notices === 1 && sessions2.length === 2 && sessions2[1].job.id === 'NOTICE', 'cut answer -> ONE notice is played',
  `notices=${flow.notices} sessions=${sessions2.map((s) => s.job.id)}`);
sessions2[1].cb.onFinished({ incomplete: false });           // the notice ends
check(flow.notices === 1 && !flow.noticePlaying && flow.lastIncomplete, 'the notice ending does not repeat it; Repeat state = cut',
  JSON.stringify(flow));
check(W.repeatAction(flow.lastIncomplete, true) === 'regenerate', 'Repeat now regenerates the whole answer');

console.log(`\n${results.filter(Boolean).length}/${results.length} wiring checks passed`);
fs.rmSync(OUT, { recursive: true, force: true });
process.exit(results.every(Boolean) ? 0 : 1);
