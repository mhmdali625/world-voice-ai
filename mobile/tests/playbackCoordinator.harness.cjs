/*
 * Automated tests for mobile/Services/playbackCoordinator.ts (Option D, no phone needed).
 *
 * Hands-free test 30 Nov 2026: an 84-s reading was STOPPED by a warning and never resumed.
 * This harness compiles the REAL coordinator and drives it on a VIRTUAL clock with simulated
 * players (position advances in 10-ms steps only while playing), a simulated laptop (warnings
 * valid 10 s, polled every 2 s and on request) and a simulated microphone. Every scenario
 * checks the invariants:
 *   (a) never two players audible at once;
 *   (b) every 10-ms slice of the answer is played EXACTLY once (nothing missing or repeated);
 *   (c) each warning id is spoken at most once;
 *   (d) the microphone is never open while audio plays;
 *   (e) listening is re-armed (onIdle) exactly once when everything has finished.
 *
 *   node tests/playbackCoordinator.harness.cjs        (from the mobile folder)
 */
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const MOBILE = path.resolve(__dirname, '..');
const OUT = fs.mkdtempSync(path.join(os.tmpdir(), 'wv-coord-test-'));
try {
  execFileSync(process.execPath, [
    path.join(MOBILE, 'node_modules', 'typescript', 'bin', 'tsc'), '--ignoreConfig',
    '--outDir', OUT, '--module', 'commonjs', '--target', 'es2020', '--moduleResolution', 'node',
    '--skipLibCheck', '--strict', '--ignoreDeprecations', '6.0', path.join(MOBILE, 'Services', 'playbackCoordinator.ts'),
  ], { stdio: 'pipe' });
} catch (error) {
  console.error(String(error.stdout || error));     // the coordinator must compile cleanly (strict)
  process.exit(2);
}
const { PlaybackCoordinator } = require(path.join(OUT, 'playbackCoordinator.js'));

const STEP = 10;                       // ms of virtual time per step = 0.01 s of audio

function world(opts = {}) {
  const w = {
    t: 0, timers: [], sessions: [], log: [], acks: [], diags: [], idle: 0, ended: [],
    laptop: [],                         // {id, message, createdAt, validMs, withdrawnAt?}
    userSpeaking: false, mic: false, handsFree: true, pollDelay: 100, genDelay: opts.genDelay ?? 800,
    pollFails: false, violations: [], answerSlices: new Map(),
  };
  const setTimer = (fn, ms) => { const h = { at: w.t + ms, fn }; w.timers.push(h); return h; };
  const clearTimer = (h) => { w.timers = w.timers.filter((x) => x !== h); };
  w.setTimer = setTimer;

  class FakeSession {
    constructor(job, kind, cb) {
      Object.assign(this, { job, kind, cb, position: 0, playing: false, isPaused: false, sounded: false,
        stopped: false, done: false, startAt: null, lastProgressAt: w.t });
      w.sessions.push(this);
    }
    start() { this.startAt = w.t + (this.job.startDelay ?? 300); }
    stop() { this.stopped = true; this.playing = false; }
    pause() {
      if (this.stopped || this.done) return null;
      this.isPaused = true; this.playing = false;
      w.log.push({ t: w.t, ev: 'pause', kind: this.kind, pos: this.position });
      return this.position;
    }
    resume() {
      if (!this.isPaused) return false;
      this.isPaused = false;
      if (this.sounded) this.playing = true;
      w.log.push({ t: w.t, ev: 'resume', kind: this.kind, pos: this.position });
      return true;
    }
    step() {
      if (this.stopped || this.done || this.isPaused) return;
      if (!this.sounded && this.startAt !== null && w.t >= this.startAt) {
        if (this.job.failBeforeSound) { this.done = true; return this.cb.onError && this.cb.onError(false); }
        this.sounded = true; this.playing = true; this.cb.onFirstSound && this.cb.onFirstSound();
      }
      if (!this.playing) return;
      const slice = Math.round(this.position * 100);
      if (this.kind === 'answer') w.answerSlices.set(slice, (w.answerSlices.get(slice) || 0) + 1);
      else w.log.push({ t: w.t, ev: 'warn_audio', id: this.job.id });
      this.position = +(this.position + STEP / 1000).toFixed(2);
      this.lastProgressAt = w.t;
      if (this.position >= this.job.duration - 1e-9) {
        this.done = true; this.playing = false;
        w.log.push({ t: w.t, ev: 'end', kind: this.kind, id: this.job.id });
        this.cb.onFinished && this.cb.onFinished(this.job.incomplete === true);   // laptop voice failed mid-answer
      }
    }
  }

  const listed = () => w.laptop.filter((a) => w.t >= a.createdAt && w.t < a.createdAt + a.validMs &&
    (a.withdrawnAt === undefined || w.t < a.withdrawnAt))
    .map((a) => ({ id: a.id, message: a.id, language: 'en', expires_in: (a.createdAt + a.validMs - w.t) / 1000 }));

  let coord = null;
  const poll = () => setTimer(() => {
    if (w.pollFails) return coord.pollFailed();
    const added = coord.offer(listed(), w.t, !w.userSpeaking);
    for (const a of added) w.log.push({ t: w.t, ev: 'shown', id: a.id });
  }, w.pollDelay);

  coord = new PlaybackCoordinator({
    createSession: (job, kind, cb) => new FakeSession(job, kind, cb),
    createWarningJob: (alert) => new Promise((resolve, reject) => setTimer(() => (
      w.failVoice && w.failVoice.includes(alert.id) ? reject(new Error('voice')) : resolve({ id: alert.id, duration: 2.0, startDelay: 200 })
    ), w.genDelay)),
    ack: (id, event, reason) => w.acks.push({ t: w.t, id, event, reason }),
    requestPoll: () => poll(),
    prepareForAudio: async () => { if (w.userSpeaking) return false; w.mic = false; return true; },
    onWarningStart: (a) => w.log.push({ t: w.t, ev: 'warn_start', id: a.id }),
    onAnswerEnded: (finished, heard, incomplete) => w.ended.push({ t: w.t, finished, heard, incomplete }),
    onIdle: () => { w.idle += 1; if (w.handsFree) w.mic = true; w.log.push({ t: w.t, ev: 'idle' }); },
    diag: (event, data) => w.diags.push({ t: w.t, event, ...data }),
    now: () => w.t, setTimer, clearTimer,
  });
  w.coord = coord;
  let nextPeriodic = 2000;

  w.run = async (untilMs, hooks = {}) => {
    while (w.t < untilMs) {
      w.t += STEP;
      if (hooks[w.t]) hooks[w.t]();
      if (w.t >= nextPeriodic) { nextPeriodic += 2000; poll(); }
      const due = w.timers.filter((h) => h.at <= w.t);
      w.timers = w.timers.filter((h) => h.at > w.t);
      for (const h of due) h.fn();
      for (let i = 0; i < 4; i++) await Promise.resolve();   // flush promise steps
      for (const s of [...w.sessions]) s.step();
      const audible = w.sessions.filter((s) => s.playing && !s.stopped && !s.done && !s.isPaused);
      if (audible.length > 1) w.violations.push(`t=${w.t}: ${audible.length} players audible`);
      if (audible.length && w.mic) w.violations.push(`t=${w.t}: microphone open while audio plays`);
    }
  };
  return w;
}

// ---------- invariants ----------
function invariants(w, answerSeconds) {
  const problems = [...w.violations.slice(0, 3)];
  if (answerSeconds) {
    const n = Math.round(answerSeconds * 100);
    const missing = []; const repeated = [];
    for (let i = 0; i < n; i++) {
      const c = w.answerSlices.get(i) || 0;
      if (c === 0) missing.push(i); else if (c > 1) repeated.push(i);
    }
    if (missing.length) problems.push(`answer slices missing: ${missing.length} (first at ${missing[0] / 100}s)`);
    if (repeated.length) problems.push(`answer slices repeated: ${repeated.length} (first at ${repeated[0] / 100}s)`);
  }
  const spoken = w.acks.filter((a) => a.event === 'spoken').map((a) => a.id);
  if (new Set(spoken).size !== spoken.length) problems.push(`a warning spoken twice: ${spoken}`);
  const starts = w.sessions.filter((s) => s.kind === 'warning').map((s) => s.job.id);
  if (new Set(starts).size !== starts.length) problems.push(`a warning played twice: ${starts}`);
  return problems;
}

const answer84 = { id: 'A', duration: 84, startDelay: 300 };
const scenarios = [];
const scenario = (name, fn) => scenarios.push({ name, fn });

scenario('1. 84-s answer, ONE warning at 20 s: pause, warning, resume in place, answer completes, listen once', async () => {
  const w = world();
  w.coord.playAnswer(answer84);
  w.laptop.push({ id: 'W1', createdAt: 20000, validMs: 10000 });
  await w.run(100000);
  const p = invariants(w, 84);
  const pause = w.log.find((e) => e.ev === 'pause' && e.kind === 'answer');
  const resume = w.log.find((e) => e.ev === 'resume' && e.kind === 'answer');
  if (!pause || !resume) p.push('answer was not paused and resumed');
  else if (pause.pos !== resume.pos) p.push(`resumed at ${resume.pos} != paused at ${pause.pos}`);
  if (!w.acks.some((a) => a.id === 'W1' && a.event === 'spoken')) p.push('W1 not spoken');
  if (!(w.ended.length === 1 && w.ended[0].finished && w.ended[0].incomplete === false)) {
    p.push(`answer ended ${JSON.stringify(w.ended)}`);
  }
  if (w.diags.some((d) => d.event === 'answer_incomplete')) p.push('complete answer reported incomplete');
  if (w.idle !== 1) p.push(`onIdle x${w.idle}`);
  return p;
});

scenario('2. 84-s answer, TWO warnings in one poll: both in order, once each, then resume', async () => {
  const w = world();
  w.coord.playAnswer(answer84);
  w.laptop.push({ id: 'W1', createdAt: 20000, validMs: 10000 }, { id: 'W2', createdAt: 20000, validMs: 10000 });
  await w.run(100000);
  const p = invariants(w, 84);
  const order = w.log.filter((e) => e.ev === 'warn_start').map((e) => e.id).join(',');
  if (order !== 'W1,W2') p.push(`warning order ${order}`);
  const lastWarn = Math.max(...w.log.filter((e) => e.ev === 'warn_audio').map((e) => e.t));
  const resume = w.log.find((e) => e.ev === 'resume' && e.kind === 'answer');
  if (!resume || resume.t < lastWarn) p.push('answer resumed before the warnings finished');
  if (w.idle !== 1) p.push(`onIdle x${w.idle}`);
  return p;
});

scenario('3. second warning arrives WHILE the first plays: queued, never interrupts, played after', async () => {
  const w = world();
  w.coord.playAnswer(answer84);
  w.laptop.push({ id: 'W1', createdAt: 20000, validMs: 10000 }, { id: 'W2', createdAt: 23200, validMs: 10000 });
  await w.run(100000);
  const p = invariants(w, 84);
  const w1 = w.log.filter((e) => e.ev === 'warn_audio' && e.id === 'W1').map((e) => e.t);
  const w2 = w.log.filter((e) => e.ev === 'warn_audio' && e.id === 'W2').map((e) => e.t);
  if (!w1.length || !w2.length) p.push('a warning was not played');
  else if (Math.min(...w2) <= Math.max(...w1)) p.push('W2 interrupted W1');
  return p;
});

scenario('4. obstacle gone before its turn (laptop withdraws W2): W2 NOT played, dropped with reason, answer resumes', async () => {
  const w = world({ genDelay: 2500 });
  w.coord.playAnswer(answer84);
  w.laptop.push({ id: 'W1', createdAt: 20000, validMs: 10000 }, { id: 'W2', createdAt: 20000, validMs: 10000, withdrawnAt: 23000 });
  await w.run(100000);
  const p = invariants(w, 84);
  if (w.sessions.some((s) => s.job.id === 'W2')) p.push('W2 played although withdrawn');
  if (!w.diags.some((d) => d.event === 'warning_dropped' && d.id === 'W2')) p.push('no warning_dropped record for W2');
  return p;
});

scenario('5. user STOPS while the answer is paused: nothing plays afterwards, queued warning acked skipped, no auto-listen', async () => {
  const w = world();
  w.coord.playAnswer(answer84);
  w.laptop.push({ id: 'W1', createdAt: 20000, validMs: 10000 }, { id: 'W2', createdAt: 20000, validMs: 10000 });
  let stoppedAt = null;
  await w.run(100000, { 23500: () => { w.coord.stopAll('user pressed Stop Speaking'); stoppedAt = w.t; } });
  const p = [...w.violations];
  if (w.sessions.some((s) => s.playing && !s.stopped)) p.push('something still playing');
  const after = w.log.filter((e) => (e.ev === 'warn_audio' || e.ev === 'resume') && e.t > stoppedAt);
  if (after.length) p.push(`audio after stop: ${after[0].ev}`);
  if (!w.acks.some((a) => a.event === 'skipped' && /Stop/.test(a.reason || ''))) p.push('stopped warnings not reported as skipped');
  if (w.idle !== 0) p.push(`onIdle x${w.idle} after a user stop (panel decides)`);
  if (w.coord.isBusy()) p.push('coordinator still busy');
  return p;
});

scenario('6. warning voice cannot be generated (network): skipped with reason, answer resumes and completes', async () => {
  const w = world();
  w.failVoice = ['W1'];
  w.coord.playAnswer(answer84);
  w.laptop.push({ id: 'W1', createdAt: 20000, validMs: 10000 });
  await w.run(100000);
  const p = invariants(w, 84);
  if (!w.acks.some((a) => a.id === 'W1' && a.event === 'skipped' && /voice unavailable/.test(a.reason))) p.push('no skipped ack');
  if (!(w.ended.length === 1 && w.ended[0].finished)) p.push('answer did not complete');
  return p;
});

scenario('7. warning player fails before any sound (Azure+Piper both failed): skipped, answer resumes', async () => {
  const w = world();
  w.coord.playAnswer(answer84);
  w.laptop.push({ id: 'W1', createdAt: 20000, validMs: 10000 });
  const realCreate = w.coord.deps.createWarningJob;
  w.coord.deps.createWarningJob = async (a) => ({ ...(await realCreate(a)), failBeforeSound: true });
  await w.run(100000);
  const p = invariants(w, 84);
  if (!w.acks.some((a) => a.id === 'W1' && a.event === 'skipped')) p.push('no skipped ack');
  if (w.ended.length !== 1) p.push('answer did not end once');
  return p;
});

scenario('8. SHORT answer (5 s) with a warning near its end: pause, warning, the last part still plays', async () => {
  const w = world();
  w.coord.playAnswer({ id: 'S', duration: 5, startDelay: 300 });
  w.laptop.push({ id: 'W1', createdAt: 3900, validMs: 10000 });
  await w.run(20000);
  const p = invariants(w, 5);
  if (!w.log.some((e) => e.ev === 'pause' && e.kind === 'answer')) p.push('answer not paused');
  if (w.idle !== 1) p.push(`onIdle x${w.idle}`);
  return p;
});

// Coordinator CONTRACT (unchanged): when the panel holds a warning back (offer(..., false) /
// prepareForAudio false), nothing plays. Since 30 Nov 2026 the panel no longer holds warnings for
// the user's speech (warningMic.ts, tests/warningMic.harness.cjs); the contract is still kept.
scenario('9. hands-free: no audio while the user SPEAKS; warning after the question, answer waits for it', async () => {
  const w = world();
  w.mic = true;
  w.userSpeaking = true;                                   // the user is asking a question
  w.laptop.push({ id: 'W1', createdAt: 1000, validMs: 10000 });
  await w.run(3000);
  const p = [];
  if (w.sessions.length) p.push('a warning played while the user was speaking');
  w.userSpeaking = false; w.mic = false;                   // question sent (panel: thinking)
  w.coord.pump();
  await w.run(3200);
  w.coord.playAnswer({ id: 'S', duration: 5, startDelay: 300 });   // the answer is ready during W1
  await w.run(20000);
  p.push(...invariants(w, 5));
  const w1End = w.log.find((e) => e.ev === 'end' && e.id === 'W1');
  const answerFirst = Math.min(...[...w.answerSlices.keys()].map(() => Infinity), Infinity);
  if (!w1End) p.push('W1 not played after the question');
  if (!w.diags.some((d) => d.event === 'answer_waits')) p.push('answer did not wait for the warning');
  if (w.idle !== 1) p.push(`onIdle x${w.idle}`);
  void answerFirst;
  return p;
});

scenario('10. fresh poll FAILS after a warning: answer resumes after the bounded wait; queued warning not played unconfirmed', async () => {
  const w = world({ genDelay: 2500 });
  w.coord.playAnswer(answer84);
  w.laptop.push({ id: 'W1', createdAt: 20000, validMs: 10000 }, { id: 'W2', createdAt: 20000, validMs: 10000 });
  await w.run(24000);
  w.pollFails = true;                                      // laptop unreachable from now on (W1 still playing)
  const failFrom = w.t;
  await w.run(40000);
  const p = [...w.violations];
  const w1End = w.log.find((e) => e.ev === 'end' && e.id === 'W1');
  if (!w1End || w1End.t <= failFrom) p.push(`precondition: W1 must end AFTER the failure starts (W1 end ${w1End && w1End.t}, failure ${failFrom})`);
  const resume = w.log.find((e) => e.ev === 'resume' && e.kind === 'answer');
  if (!resume) p.push('answer never resumed');
  if (w.sessions.some((s) => s.job.id === 'W2')) p.push('W2 played without a fresh confirmation');
  if (!w.diags.some((d) => d.event === 'warning_queue_unconfirmed')) p.push('no unconfirmed-queue record');
  w.pollFails = false;                                     // laptop back: W2 confirmed (still valid?) or dropped
  await w.run(100000);
  p.push(...invariants(w, 84));
  return p;
});

scenario('11. no warnings at all: periodic polls never re-arm listening (no onIdle spam)', async () => {
  const w = world();
  await w.run(20000);
  return w.idle === 0 ? [] : [`onIdle x${w.idle} without any audio`];
});

scenario('12. answer ready while a warning plays (no answer yet): answer waits, then plays from 0, complete', async () => {
  const w = world();
  w.laptop.push({ id: 'W1', createdAt: 1000, validMs: 10000 });
  await w.run(2500);                                       // W1 being prepared/played
  w.coord.playAnswer({ id: 'S', duration: 6, startDelay: 300 });
  await w.run(30000);
  const p = invariants(w, 6);
  const w1End = w.log.find((e) => e.ev === 'end' && e.id === 'W1');
  const firstAnswerAudio = w.sessions.find((s) => s.kind === 'answer');
  if (!w1End || !firstAnswerAudio) p.push('missing W1 or answer');
  if (w.idle !== 1) p.push(`onIdle x${w.idle}`);
  return p;
});

scenario('13. screen reader on: the warning goes to TalkBack (no voice job), answer still pauses and resumes', async () => {
  const w = world();
  w.coord.deps.speakWithoutVoice = (a) => { w.acks.push({ t: w.t, id: a.id, event: 'spoken', reason: 'screen reader' }); return true; };
  w.coord.playAnswer(answer84);
  w.laptop.push({ id: 'W1', createdAt: 20000, validMs: 10000 });
  await w.run(100000);
  const p = invariants(w, 84);
  if (w.sessions.some((s) => s.kind === 'warning')) p.push('a voice job was played although the screen reader speaks');
  if (!w.acks.some((a) => a.id === 'W1' && a.reason === 'screen reader')) p.push('no screen-reader ack');
  if (w.idle !== 1) p.push(`onIdle x${w.idle}`);
  return p;
});

scenario('14. APK #10 S3: the laptop voice failed mid-answer (cut audio) + a warning: pause/resume as usual, the end is reported INCOMPLETE once', async () => {
  const w = world();
  w.coord.playAnswer({ id: 'CUT', duration: 30, startDelay: 300, incomplete: true });
  w.laptop.push({ id: 'W1', createdAt: 10000, validMs: 10000 });
  await w.run(50000);
  const p = invariants(w, 30);
  if (!(w.ended.length === 1 && w.ended[0].finished === true && w.ended[0].incomplete === true)) {
    p.push(`answer ended ${JSON.stringify(w.ended)}`);
  }
  const marks = w.diags.filter((d) => d.event === 'answer_incomplete');
  if (marks.length !== 1) p.push(`answer_incomplete diag x${marks.length}`);
  if (!w.acks.some((a) => a.id === 'W1' && a.event === 'spoken')) p.push('W1 not spoken');
  if (w.idle !== 1) p.push(`onIdle x${w.idle}`);
  return p;
});

// ---- APK #11 T2b (15:59:18): a warning received just before "Stop camera and microphone" was spoken ----
const skippedWith = (w, id, reason) => w.acks.some((a) => a.id === id && a.event === 'skipped' && a.reason === reason);
const CAM = 'camera and microphone stopped by the user';

scenario('15. camera stopped while a warning SPEAKS: it finishes (not cut), the queued one is skipped, nothing starts after', async () => {
  const w = world();
  w.coord.playAnswer(answer84);
  w.laptop.push({ id: 'W1', createdAt: 20000, validMs: 10000 }, { id: 'W2', createdAt: 20000, validMs: 10000 });
  await w.run(21600);                                        // W1 speaking, W2 queued
  const s1 = w.sessions.find((s) => s.kind === 'warning' && s.job.id === 'W1');
  const p = [];
  if (!(s1 && s1.sounded && !s1.done)) p.push('precondition: W1 not speaking');
  w.coord.closeWarnings(CAM);
  await w.run(60000);
  if (!s1.done || s1.stopped) p.push('W1 was cut instead of finishing');
  if (w.sessions.some((s) => s.kind === 'warning' && s.job.id === 'W2')) p.push('W2 started after the stop');
  if (!skippedWith(w, 'W2', CAM)) p.push('W2 not skipped with the reason');
  if (!w.log.some((e) => e.ev === 'resume' && e.kind === 'answer')) p.push('answer did not resume');
  return p.concat(w.violations.slice(0, 2));
});

scenario('16. camera stopped while a warning is still PREPARED (not audible): skipped, never plays, answer resumes', async () => {
  const w = world({ genDelay: 3000 });
  w.coord.playAnswer(answer84);
  w.laptop.push({ id: 'W1', createdAt: 20000, validMs: 10000 });
  await w.run(21000);                                        // voice job being generated
  const p = [];
  if (w.sessions.some((s) => s.kind === 'warning')) p.push('precondition: W1 already has a player');
  w.coord.closeWarnings(CAM);
  await w.run(60000);
  if (w.sessions.some((s) => s.kind === 'warning')) p.push('W1 played after the stop');
  if (!skippedWith(w, 'W1', CAM)) p.push('W1 not skipped with the reason');
  if (w.acks.some((a) => a.id === 'W1' && a.event === 'spoken')) p.push('W1 reported spoken');
  if (!w.log.some((e) => e.ev === 'resume' && e.kind === 'answer')) p.push('answer did not resume');
  return p.concat(w.violations.slice(0, 2));
});

scenario('17. after the stop, warnings the laptop still lists are never started (no answer playing)', async () => {
  const w = world();
  w.coord.closeWarnings(CAM);
  w.laptop.push({ id: 'W1', createdAt: 1000, validMs: 20000 });
  await w.run(25000);
  return w.sessions.some((s) => s.kind === 'warning') ? ['a warning started while the camera was stopped'] : [];
});

scenario('18. camera running again (openWarnings): warnings are delivered normally', async () => {
  const w = world();
  w.coord.closeWarnings(CAM);
  w.coord.openWarnings();
  w.coord.playAnswer({ id: 'S', duration: 20, startDelay: 300 });
  w.laptop.push({ id: 'W1', createdAt: 5000, validMs: 10000 });
  await w.run(40000);
  const p = invariants(w, 20);
  if (!w.acks.some((a) => a.id === 'W1' && a.event === 'spoken')) p.push('W1 not spoken after the camera restarted');
  return p;
});

(async () => {
  let failures = 0;
  for (const s of scenarios) {
    let problems;
    try { problems = await s.fn(); } catch (e) { problems = [`threw ${e && e.stack}`]; }
    const ok = problems.length === 0;
    if (!ok) failures += 1;
    console.log(`${ok ? 'PASS' : 'FAIL'}  ${s.name}${ok ? '' : '  -> ' + problems.join(' | ')}`);
  }
  console.log(`\n${scenarios.length - failures}/${scenarios.length} coordinator scenarios passed`);
  fs.rmSync(OUT, { recursive: true, force: true });
  process.exit(failures ? 1 : 0);
})();
