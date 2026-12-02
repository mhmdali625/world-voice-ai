/*
 * Repeat button (APK #12 T5 retest, 30 Nov 2026), no phone needed.
 *
 * With hands-free on, the panel is back in "listening" after every answer, and Repeat was
 * disabled there, although the "answer interrupted" notice tells the user to press it.
 * This harness compiles the REAL repeatControl.ts (LiveAskPanel.repeat calls runRepeat),
 * coordinatorWiring.ts and playbackCoordinator.ts, simulates the microphone and the players,
 * and checks every Repeat path the APK #13 fix must handle.
 *
 *   node tests/repeatControl.harness.cjs        (from the mobile folder)
 */
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const MOBILE = path.resolve(__dirname, '..');
const OUT = fs.mkdtempSync(path.join(os.tmpdir(), 'wv-repeat-test-'));
try {
  execFileSync(process.execPath, [
    path.join(MOBILE, 'node_modules', 'typescript', 'bin', 'tsc'), '--ignoreConfig',
    '--outDir', OUT, '--module', 'commonjs', '--target', 'es2020', '--moduleResolution', 'node',
    '--skipLibCheck', '--esModuleInterop', '--noEmitOnError', 'false', '--ignoreDeprecations', '6.0',
    path.join(MOBILE, 'Services', 'repeatControl.ts'), path.join(MOBILE, 'Services', 'coordinatorWiring.ts'),
    path.join(MOBILE, 'Services', 'playbackCoordinator.ts'), path.join(MOBILE, 'Services', 'warningMic.ts'),
  ], { stdio: 'pipe' });
} catch (error) {
  if (!fs.existsSync(path.join(OUT, 'repeatControl.js'))) { console.error(String(error.stdout || error)); process.exit(2); }
}
const R = require(path.join(OUT, 'repeatControl.js'));
const W = require(path.join(OUT, 'coordinatorWiring.js'));
const { PlaybackCoordinator } = require(path.join(OUT, 'playbackCoordinator.js'));
const M = require(path.join(OUT, 'warningMic.js'));

const results = [];
const check = (ok, name, detail = '') => {
  results.push(!!ok);
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}${ok ? '' : '  -> ' + detail}`);
};
const tick = () => new Promise((r) => setTimeout(r, 0));
const deferred = () => { let resolve, reject; const p = new Promise((a, b) => { resolve = a; reject = b; }); return { p, resolve, reject }; };

/** A simulated panel around the REAL coordinator + wiring + runRepeat. */
function panel(opts = {}) {
  const s = {
    phase: opts.phase ?? 'idle', recording: opts.recording ?? false, handsFree: opts.handsFree ?? true,
    userSpeaking: opts.userSpeaking ?? false, pending: false, discarded: [], sent: [], said: [],
    sessions: [], violations: [], plays: [], regenerateCalls: 0, diags: [], acks: [],
    lastIncomplete: opts.lastIncomplete ?? false, answerText: 'The whole page text.',
  };
  const audible = () => s.sessions.filter((x) => x.started && !x.stopped && !x.ended);
  const watch = () => {
    if (audible().length > 1) s.violations.push(`${audible().length} players audible`);
    if (audible().length && s.recording) s.violations.push('microphone open while audio plays');
  };
  const hooks = {
    createSession: (job, kind, cb) => {
      const x = { job, kind, cb: W.sessionCallbacksFor(kind, cb, {}), started: false, stopped: false, ended: false,
        isPaused: false, lastProgressAt: 0,
        start() { this.started = true; s.plays.push(`${kind}:${job.id}`); this.cb.onPhase && this.cb.onPhase('playing'); watch(); },
        stop() { this.stopped = true; }, pause() { this.isPaused = true; return 0; }, resume() { this.isPaused = false; return true; },
        end() { this.ended = true; this.cb.onFinished({ incomplete: false }); watch(); } };
      s.sessions.push(x);
      return x;
    },
    createWarningJob: async (alert) => ({ id: alert.id }),
    prepareForAudio: async () => {             // same rule as LiveAskPanel.prepareForAudio (warningMic.ts)
      const { close } = M.micOnWarning({ recording: s.recording, origin: s.handsFree ? 'hands_free' : 'manual',
        userSpeaking: s.userSpeaking, voicedMs: 0 });
      if (close) { s.recording = false; s.discarded.push('warning'); if (s.phase === 'listening') s.phase = 'idle'; }
      return true;
    },
    onAnswerEnded: () => {},
    onIdle: () => {},
  };
  const coord = new PlaybackCoordinator(W.forwardCoordinatorHooks((k) => hooks[k], {
    ack: (id, event, reason) => s.acks.push({ id, event, reason }),
    requestPoll: () => setTimeout(() => coord.offer(s.laptop ?? [], Date.now(), true), 0),
    diag: (event, data) => s.diags.push({ event, ...data }),
  }));
  s.coord = coord;
  s.regen = opts.regen ?? (() => Promise.resolve({ id: `NEW${++s.regenerateCalls}` }));
  s.press = () => R.runRepeat({ phase: s.phase, recording: s.recording, handsFree: s.handsFree,
    userSpeaking: s.userSpeaking, hasJob: true, pending: s.pending }, {
    setPending: (on) => { s.pending = on; },
    stopListening: () => {},
    closeMicDiscard: async () => {
      if (opts.closeGate) {                             // mic closed + idle, Repeat not finished yet
        s.recording = false; s.discarded.push('repeat'); s.phase = 'idle';
        await opts.closeGate.p;
        return;
      }
      await tick(); s.recording = false; s.discarded.push('repeat'); s.phase = 'idle';
    },
    setSpeaking: () => { s.phase = 'speaking'; },
    isStillWanted: () => s.phase === 'speaking',
    lastIncomplete: s.lastIncomplete, answerText: s.answerText,
    regenerate: (text) => { if (!opts.regen) s.regenerateCalls += 0; return s.regen(text); },
    lastJob: { id: 'OLD' },
    play: (job) => { coord.playAnswer(job); watch(); },
    onFailed: () => { s.phase = 'idle'; s.said.push('voice unavailable'); },
    onUserSpeaking: () => s.said.push('still listening'),
    diag: (event, data) => s.diags.push({ event, ...data }),
  });
  // the panel's mic guard (startRecording / listenHandsFree): never open while busy or a Repeat is pending
  s.micMayOpen = () => !coord.isBusy() && !s.pending;
  return s;
}

(async () => {
  // ---- the button and the decision ----
  check(R.repeatButtonEnabled('idle', false) && R.repeatButtonEnabled('listening', true), 'button enabled: idle, and hands-free listening');
  check(!R.repeatButtonEnabled('listening', false) && !R.repeatButtonEnabled('thinking', true) && !R.repeatButtonEnabled('speaking', true),
    'button disabled: manual question, thinking, speaking');
  const base = { phase: 'idle', recording: false, handsFree: true, userSpeaking: false, hasJob: true, pending: false };
  check(R.repeatPressAction(base) === 'repeat', 'idle -> repeat');
  check(R.repeatPressAction({ ...base, phase: 'listening', recording: true }) === 'close_mic_then_repeat', 'hands-free listening, silent -> close mic, repeat');
  check(R.repeatPressAction({ ...base, phase: 'listening', recording: true, userSpeaking: true }) === 'user_speaking', 'user speaking -> never cut off');
  check(R.repeatPressAction({ ...base, phase: 'listening', recording: true, handsFree: false }) === 'ignore', 'manual question being recorded -> ignored');
  check(R.repeatPressAction({ ...base, pending: true }) === 'ignore' && R.repeatPressAction({ ...base, hasJob: false }) === 'ignore',
    'a Repeat in progress / no answer -> ignored');

  // 1. Repeat during idle (complete answer): replay the saved audio, no request
  let p = panel();
  check(await p.press() === 'replayed' && JSON.stringify(p.plays) === '["answer:OLD"]' && p.regenerateCalls === 0 && !p.discarded.length,
    '1. idle, complete answer: replays the saved job (no new request)', JSON.stringify(p));

  // 2. Repeat during hands-free listening (cut answer): mic closed + discarded BEFORE the new answer
  p = panel({ phase: 'listening', recording: true, lastIncomplete: true });
  let r = await p.press();
  check(r === 'regenerated' && JSON.stringify(p.discarded) === '["repeat"]' && !p.recording && p.plays[0] === 'answer:NEW1',
    '2. hands-free listening: mic closed, partial recording discarded, NEW answer from the beginning',
    `${r} ${JSON.stringify(p.discarded)} ${p.plays}`);
  check(p.diags.some((d) => d.event === 'repeat_closed_mic') && p.violations.length === 0, '   no audio while the mic was open',
    JSON.stringify(p.violations));

  // 3. Repeat while a partial recording exists: it is discarded, never sent as a question
  p = panel({ phase: 'listening', recording: true });
  await p.press();
  check(p.discarded.length === 1 && p.sent.length === 0 && p.plays[0] === 'answer:OLD', '3. partial recording discarded, not sent; complete answer replayed');

  // 4. user speaking: nothing is closed, nothing plays
  p = panel({ phase: 'listening', recording: true, userSpeaking: true });
  check(await p.press() === 'user_speaking' && p.recording && !p.plays.length && p.said[0] === 'still listening',
    '4. user speaking: the question keeps recording, no playback');

  // 5. a WARNING arrives during the transition (while the new answer is generated)
  const gate = deferred();
  p = panel({ phase: 'listening', recording: true, lastIncomplete: true, regen: () => gate.p });
  const pressing = p.press();
  await tick(); await tick();
  check(p.pending && !p.micMayOpen(), '5. during the transition the microphone may not reopen (Repeat pending)');
  p.laptop = [{ id: 'W1', message: 'Caution: chair ahead of you.', language: 'en', expires_in: 9 }];
  p.coord.offer(p.laptop, Date.now(), true);
  for (let i = 0; i < 5; i++) await tick();
  const warning = p.sessions.find((x) => x.kind === 'warning');
  check(warning && warning.started, '   the warning plays (not lost)', JSON.stringify(p.plays));
  gate.resolve({ id: 'NEW' });
  check(await pressing === 'regenerated', '   the Repeat completes', '');
  check(p.diags.some((d) => d.event === 'answer_waits') && !p.sessions.some((x) => x.kind === 'answer' && x.started),
    '   the new answer WAITS while the warning plays (no overlap)', JSON.stringify(p.plays));
  p.laptop = [];
  warning.end();
  for (let i = 0; i < 10; i++) await tick();
  await new Promise((res) => setTimeout(res, 50));
  for (let i = 0; i < 10; i++) await tick();
  check(JSON.stringify(p.plays) === '["warning:W1","answer:NEW"]' && p.acks.some((a) => a.id === 'W1' && a.event === 'spoken'),
    '   then the new answer starts; the warning was spoken once', JSON.stringify(p.plays));
  check(p.violations.length === 0, '   never two players / mic open during audio', JSON.stringify(p.violations));

  // 6. rapid taps: one Repeat only
  const gate2 = deferred();
  let calls = 0;
  p = panel({ phase: 'listening', recording: true, lastIncomplete: true, regen: () => { calls += 1; return gate2.p; } });
  const first = p.press();
  await tick();
  const second = await p.press();
  const third = await p.press();
  gate2.resolve({ id: 'NEW' });
  await first;
  check(second === 'ignored' && third === 'ignored' && calls === 1 && p.plays.filter((x) => x.startsWith('answer')).length === 1,
    '6. rapid taps: ONE new job, ONE playback', `${second} ${third} calls=${calls} plays=${p.plays}`);

  // 6b. a tap in the narrow window: mic already closed and panel idle, Repeat not finished
  const closeGate = deferred();
  p = panel({ phase: 'listening', recording: true, closeGate });
  const firstTap = p.press();
  await tick();
  const secondTap = await p.press();                  // phase is 'idle' here: only the pending guard stops it
  closeGate.resolve();
  await firstTap;
  check(p.phase === 'speaking' && secondTap === 'ignored' && p.plays.length === 1,
    '6b. tap while the mic is closed and idle but the Repeat is unfinished: ignored (one playback)',
    `${secondTap} plays=${p.plays}`);

  // 7. regeneration fails: no playback, the panel is idle again, pending cleared
  p = panel({ lastIncomplete: true, regen: () => Promise.reject(new Error('network')) });
  check(await p.press() === 'failed' && !p.plays.length && p.phase === 'idle' && !p.pending && p.said[0] === 'voice unavailable',
    '7. regeneration fails: nothing plays, idle, "voice unavailable"');

  // 8. Stop pressed while the new answer is generated: it is not played
  const gate3 = deferred();
  p = panel({ lastIncomplete: true, regen: () => gate3.p });
  const pr = p.press();
  await tick();
  p.phase = 'idle';                                  // Stop Speaking
  gate3.resolve({ id: 'NEW' });
  check(await pr === 'abandoned' && !p.plays.length && !p.pending, '8. Stop during generation: the new answer is not played');

  console.log(`\n${results.filter(Boolean).length}/${results.length} repeat checks passed`);
  fs.rmSync(OUT, { recursive: true, force: true });
  process.exit(results.every(Boolean) ? 0 : 1);
})();
