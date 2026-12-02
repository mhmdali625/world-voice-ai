/*
 * F1 regression (final-APK phone test, 1 Dec 2026): explicit "Stop camera and microphone".
 *
 * Found on the phone: a hands-free question sent 128 ms before Stop was still answered and SPOKEN 9 s
 * later (07:43:16-07:43:30; pressing Stop again did nothing); at 08:03:11 a question in flight was
 * cancelled only by the 15-s stream-loss rule. Approved fix: the user's own Stop cancels the question
 * in flight, discards an open recording, stops the answer / a prompt, never cuts a safety warning that
 * is speaking, and plays nothing afterwards; an UNINTENDED stream loss keeps the 15-s protection.
 *
 * Compiles the REAL playbackCoordinator.ts, coordinatorWiring.ts and warningMic.ts, simulates the
 * LiveAskPanel paths around them (stopAndAsk epochs, late answers, notices, Stop, stream loss), and
 * section [0] checks the REAL LiveAskPanel.tsx source wires exactly these paths (no silent drift).
 *
 *   node tests/userStop.harness.cjs                (from the mobile folder)
 *   LIVE_PANEL_TSX=<file>                          (mutation check: test a modified copy)
 */
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const MOBILE = path.resolve(__dirname, '..');
const PANEL_TSX = process.env.LIVE_PANEL_TSX || path.join(MOBILE, 'Components', 'LiveAskPanel.tsx');
const OUT = fs.mkdtempSync(path.join(os.tmpdir(), 'wv-userstop-test-'));
const SRC = path.join(OUT, 'src');
fs.mkdirSync(SRC);
for (const f of ['warningMic.ts', 'playbackCoordinator.ts', 'coordinatorWiring.ts']) {
  fs.copyFileSync(path.join(MOBILE, 'Services', f), path.join(SRC, f));
}
try {
  execFileSync(process.execPath, [
    path.join(MOBILE, 'node_modules', 'typescript', 'bin', 'tsc'), '--ignoreConfig',
    '--outDir', OUT, '--module', 'commonjs', '--target', 'es2020', '--moduleResolution', 'node',
    '--skipLibCheck', '--esModuleInterop', '--noEmitOnError', 'false', '--ignoreDeprecations', '6.0',
    path.join(SRC, 'warningMic.ts'), path.join(SRC, 'playbackCoordinator.ts'), path.join(SRC, 'coordinatorWiring.ts'),
  ], { stdio: 'pipe' });
} catch (error) {
  if (!fs.existsSync(path.join(OUT, 'playbackCoordinator.js'))) { console.error(String(error.stdout || error)); process.exit(2); }
}
const M = require(path.join(OUT, 'warningMic.js'));
const W = require(path.join(OUT, 'coordinatorWiring.js'));
const { PlaybackCoordinator } = require(path.join(OUT, 'playbackCoordinator.js'));

const results = [];
const check = (ok, name, detail = '') => {
  results.push(!!ok);
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}${ok ? '' : '  -> ' + detail}`);
};
const tick = () => new Promise((r) => setTimeout(r, 1));
const settle = async (n = 20) => { for (let i = 0; i < n; i++) await tick(); };
const STOP = 'camera and microphone stopped by the user';

/** A simulated LiveAskPanel around the REAL coordinator (+ the F1 stopForUser and the 15-s rule). */
function panel(opts = {}) {
  const s = {
    phase: 'idle', recording: false, origin: null, vad: null, handsFree: opts.handsFree ?? true,
    streaming: true, cameraStopped: false, interrupted: null, noticePending: false, noticePlaying: false,
    held: false, epoch: 0, inflight: null, goneTimer: null, fileSeq: 0, file: null,
    sent: [], discarded: [], said: [], timeline: [], violations: [], sessions: [], diags: [], laptop: [], acks: [],
  };
  const audible = () => s.sessions.filter((x) => x.started && !x.isPaused && !x.stopped && !x.ended);
  const watch = (where) => {
    if (audible().length && s.recording) s.violations.push(`microphone open while audio plays (${where})`);
    if (audible().length > 1) s.violations.push(`${audible().length} players audible`);
    if (s.cameraStopped && s.stoppedAt !== undefined && where.endsWith('starts') && !where.startsWith('warning'))
      s.violations.push(`${where} AFTER the user's Stop`);
  };
  s.audible = audible;
  s.diag = (area, event, data = {}) => s.diags.push({ area, event, ...data });
  s.openMic = (origin, vad = null) => {
    s.recording = true; s.origin = origin; s.interrupted = null; s.file = `F${++s.fileSeq}`; s.vad = vad;
    s.phase = 'listening'; s.timeline.push(`mic_open:${s.file}`); watch('mic opened');
  };
  s.stopRecording = () => {
    if (!s.recording) return null;
    s.recording = false; s.origin = null; s.timeline.push(`mic_closed:${s.file}`);
    return s.file;
  };
  const hooks = {
    createSession: (job, kind, cb) => {
      const x = { job, kind, cb: W.sessionCallbacksFor(kind, cb, {}), started: false, stopped: false, ended: false,
        isPaused: false, lastProgressAt: 0,
        start() {
          this.started = true; s.timeline.push(`${kind}_start:${job.id}`); watch(`${kind} ${job.id} starts`);
          if (kind === 'answer') s.phase = 'speaking';
          if (cb.onFirstSound) cb.onFirstSound();
        },
        stop() { this.stopped = true; s.timeline.push(`${kind}_stopped:${job.id}`); },
        pause() { this.isPaused = true; s.timeline.push(`${kind}_paused:${job.id}`); return 0; },
        resume() {
          this.isPaused = false; s.timeline.push(`${kind}_resumed:${job.id}`); watch(`${kind} ${job.id} resumes starts`);
          return true;
        },
        end() { this.ended = true; s.timeline.push(`${kind}_end:${job.id}`); this.cb.onFinished({ incomplete: false }); } };
      s.sessions.push(x);
      return x;
    },
    createWarningJob: async (alert) => ({ id: alert.id }),
    prepareForAudio: async () => {                    // LiveAskPanel.prepareForAudio (warningMic.ts)
      const vad = s.vad; const origin = s.origin;
      const { close, interrupted } = M.micOnWarning({ recording: s.recording, origin,
        userSpeaking: Boolean(vad && vad.speaking), voicedMs: vad ? vad.voicedMs : 0 });
      if (close) {
        s.vad = null;
        const f = s.stopRecording();
        if (s.phase === 'listening') s.phase = 'idle';
        if (interrupted) s.interrupted = interrupted;
        await tick();
        if (f) s.discarded.push(f);
      }
      return true;
    },
    onWarningStart: (alert) => { s.timeline.push(`warning_shown:${alert.id}`); s.said.push(alert.message); },
    onAnswerEnded: () => { if (s.phase === 'speaking') s.phase = 'idle'; if (s.noticePlaying) s.noticePlaying = false; },
    onIdle: () => {                                    // LiveAskPanel onIdle
      if (s.phase === 'speaking') s.phase = 'idle';
      if (s.noticePending) return;
      const cut = s.interrupted; s.interrupted = null;
      const held = s.held; if (held) s.held = false;
      const next = M.afterWarnings(cut, { handsFree: s.handsFree, streaming: s.streaming, cameraStopped: s.cameraStopped,
                                          askHeld: held });
      s.timeline.push(`idle:${next}`);
      if (next === 'start_held_question') { s.openMic('manual'); return; }
      if (next === 'repeat_prompt') { if (s.playNotice(M.REPEAT_PROMPT.en)) return; }
      else if (next === 'retry_message') s.said.push(M.RETRY_MESSAGE);
      s.arm();
    },
  };
  const coord = new PlaybackCoordinator(W.forwardCoordinatorHooks((k) => hooks[k], {
    ack: (id, event, reason) => s.acks.push({ id, event, reason }),
    requestPoll: () => setTimeout(() => coord.offer(s.laptop, Date.now(), true), 0),
    diag: (event, data) => s.diag('speech', event, data),
  }));
  s.coord = coord;
  s.playNotice = (text) => {                          // LiveAskPanel.playNotice
    s.said.push(text); s.noticePending = true; s.timeline.push(`notice_prepared:${text}`);
    s.noticeArrives = () => {                         // the voice job comes back (maybe late)
      if (!s.noticePending) { s.timeline.push('notice_dropped'); return; }
      s.noticePending = false; s.noticePlaying = true; coord.playAnswer({ id: 'NOTICE' });
    };
    return true;
  };
  s.arm = () => { if (!s.handsFree) return; setTimeout(() => s.listen(), 2); };
  s.listen = () => {
    if (!s.handsFree || !s.streaming || s.phase !== 'idle' || coord.isBusy()) return;
    s.openMic('hands_free', { speaking: false, voicedMs: 0 });
  };
  // stopAndAsk: sends the claimed recording; the answer arrives later via s.answerArrives()
  s.ask = () => {
    s.vad = null;
    const f = s.stopRecording();
    if (!f) return null;
    s.sent.push(f); s.phase = 'thinking';
    const epoch = s.epoch;
    const req = { file: f, aborted: false };
    s.inflight = req;
    s.answerArrives = (jobId = `A${f}`) => {         // LiveAskPanel.stopAndAsk after requestLiveAnswer()
      if (s.inflight === req) s.inflight = null;
      if (req.aborted) { s.timeline.push(`answer_aborted:${jobId}`); if (epoch !== s.epoch) return 'aborted'; }
      if (epoch !== s.epoch) { s.phase = 'idle'; s.timeline.push(`answer_discarded:${jobId}`); return 'discarded'; }
      s.phase = 'speaking';
      coord.playAnswer({ id: jobId });
      return 'played';
    };
    return f;
  };
  s.stopAnswerOnly = (why) => { s.noticePending = false; s.noticePlaying = false; s.interrupted = null; coord.stopAnswerOnly(why); };
  // ---- the user's explicit Stop (LiveAskPanel cameraStoppedByUser effect + stopForUser, F1) ----
  s.userStop = (opts2 = {}) => {
    s.streaming = false; s.cameraStopped = true; s.stoppedAt = s.timeline.length;
    s.timeline.push('USER_STOP');
    coord.closeWarnings(STOP);
    s.held = false;
    if (opts2.withoutFix) return;                     // the 1 Dec final APK behaviour (for the "before" check)
    if (s.inflight || s.phase === 'thinking') s.diag('ask', 'cancelled', { why: STOP });
    s.epoch += 1;
    if (s.inflight) { s.inflight.aborted = true; s.inflight = null; }
    if (s.recording) { s.vad = null; const f = s.stopRecording(); if (f) s.discarded.push(f); s.diag('mic', 'discarded', { reason: STOP }); }
    s.stopAnswerOnly(STOP);
    if (s.phase !== 'idle') s.phase = 'idle';
  };
  // ---- an UNINTENDED stream loss with the app on screen: the 15-s rule (unchanged) ----
  s.streamLost = () => {
    s.streaming = false; s.timeline.push('STREAM_LOST');
    s.goneTimer = () => {                             // fires after STREAM_GONE_MS if still down
      if (s.streaming) return;
      if (!s.inflight && s.phase !== 'thinking') return;
      s.diag('ask', 'cancelled', { why: 'stream down for 15 s' });
      s.epoch += 1;
      if (s.inflight) { s.inflight.aborted = true; s.inflight = null; }
    };
  };
  s.streamBack = () => { s.streaming = true; s.goneTimer = null; s.timeline.push('STREAM_BACK'); };
  s.cameraStart = () => { s.streaming = true; s.cameraStopped = false; s.stoppedAt = undefined; coord.openWarnings(); };
  s.warn = (...ids) => {
    s.laptop = ids.map((id) => ({ id, message: `Caution: ${id} ahead of you.`, language: 'en', expires_in: 9 }));
    coord.offer(s.laptop, Date.now(), true);
  };
  s.endAudible = async () => { for (const x of audible()) x.end(); await settle(); };
  s.idx = (ev) => s.timeline.indexOf(ev);
  s.started = (kind, id) => s.sessions.some((x) => x.kind === kind && x.job.id === id && x.started);
  s.afterStop = (pred) => s.timeline.slice(s.stoppedAt ?? 0).some(pred);
  return s;
}

function invariants(s, name) {
  const bad = [...s.violations];
  for (const f of s.discarded) if (s.sent.includes(f)) bad.push(`${f} both discarded and sent`);
  if (new Set(s.sent).size !== s.sent.length) bad.push('a recording sent twice');
  check(bad.length === 0, `   ${name}: nothing audible after Stop except the speaking warning, mic never open during audio`,
        bad.join('; '));
}

(async () => {
  // ---------------- [0] the REAL panel wires exactly these paths ----------------
  console.log('[0] LiveAskPanel.tsx source');
  const src = fs.readFileSync(PANEL_TSX, 'utf8').replace(/\r\n/g, '\n');
  const between = (a, b) => { const i = src.indexOf(a); const j = src.indexOf(b, i + a.length); return i < 0 || j < 0 ? '' : src.slice(i, j); };
  const fn = between('const stopForUser = () => {', '\n  };');
  check(fn.length > 0, '0a. stopForUser exists');
  check(/epochRef\.current \+= 1;/.test(fn) && /askAbortRef\.current\?\.abort\(\);/.test(fn) && /askAbortRef\.current = null;/.test(fn),
    '0b. Stop cancels the question in flight (new epoch + abort): a late answer is discarded');
  check(/if \(recordingRef\.current\)/.test(fn) && /stopRecording\(\)/.test(fn) && /removeFile\(uri\)/.test(fn) &&
        /diag\('mic', 'discarded'/.test(fn),
    '0c. Stop discards an open recording (never sent)');
  check(/stopAnswerOnly\(why\);/.test(fn) && /setPhase\('idle'\)/.test(fn) && /clearArmTimer\(\);/.test(fn),
    '0d. Stop stops the answer / notice (stopAnswerOnly) and goes idle without re-arming');
  check(!/stopSpeech\(|coordinator\.stopAll\(|stopAll\(/.test(fn),
    '0e. Stop never uses stopAll / stopSpeech (a speaking safety warning is never cut)');
  const effect = between('useEffect(() => {\n    if (cameraStoppedByUser) {', '}, [cameraStoppedByUser]);');
  check(/closeWarnings\('camera and microphone stopped by the user'\);\s*setAskHeld\(false, 'camera stopped by the user'\);[^\n]*\n\s*stopForUser\(\);/.test(effect),
    '0f. the explicit-Stop effect: closeWarnings -> cancel held question -> stopForUser');
  check((src.match(/stopForUser\(\)/g) || []).length === 1,
    '0g. stopForUser is called ONLY from the explicit-Stop effect (not on an unintended stream loss)');
  check(/const STREAM_GONE_MS = 15000;/.test(src) &&
        /streamGoneTimerRef\.current = setTimeout\(\(\) => \{[\s\S]{0,120}if \(!streamingRef\.current\) cancel\('stream down for 15 s'\);[\s\S]{0,40}\}, STREAM_GONE_MS\);/.test(src) &&
        /if \(AppState\.currentState !== 'active'\) \{\s*cancel\('app left'\);/.test(src),
    '0h. reconnect protection unchanged: app on screen -> cancel only after 15 s; app left -> at once');
  check(/if \(epoch !== epochRef\.current\) \{[\s\S]{0,200}Answer to an old recording discarded/.test(src) &&
        /if \(epoch !== epochRef\.current \|\| !mountedRef\.current\) \{\s*return;/.test(src),
    '0i. a late answer / a late failure of an old-epoch question is discarded silently (no say, no re-arm)');
  check(/isStillWanted: \(\) => mountedRef\.current && phaseRef\.current === 'speaking'/.test(src),
    '0j. a Repeat finishing after Stop is not played (needs phase speaking; Stop sets idle)');
  check(/if \(!mountedRef\.current \|\| !noticePendingRef\.current\) return;/.test(src),
    '0k. a prompt / notice voice arriving after Stop is not played (stopAnswerOnly clears noticePending)');

  // ---------------- [1] scenarios with the REAL coordinator ----------------
  console.log('\n[1] F1 scenarios (real coordinator)');

  // Before the fix (documents the phone finding): the late answer WAS played after Stop.
  let p = panel();
  p.openMic('hands_free', { speaking: true, voicedMs: 2000 }); p.ask();
  p.userStop({ withoutFix: true }); await settle();
  check(p.answerArrives('A_late') === 'played' && p.started('answer', 'A_late'),
    'F1-0. (old behaviour reproduced) without the fix, the answer to a question sent before Stop is spoken after it');

  // F1-1 question in flight -> Stop -> the answer arrives later -> discarded, nothing plays
  p = panel();
  p.openMic('hands_free', { speaking: true, voicedMs: 2000 }); p.ask();
  p.userStop(); await settle();
  const r1 = p.answerArrives('A1'); await settle();
  check(r1 !== 'played' && !p.started('answer', 'A1') && p.phase === 'idle' &&
        p.diags.some((d) => d.area === 'ask' && d.event === 'cancelled' && d.why === STOP),
    'F1-1. question in flight at Stop: cancelled at once, the late answer is never played', `${r1} ${p.timeline.join(',')}`);
  invariants(p, 'F1-1');

  // F1-2 answer playing -> Stop -> stops at once
  p = panel();
  p.openMic('hands_free', { speaking: true, voicedMs: 2000 }); p.ask(); p.answerArrives('A2'); await settle();
  const a2 = p.sessions.find((x) => x.job.id === 'A2');
  p.userStop(); await settle(50);
  check(a2 && a2.started && a2.stopped && p.idx('answer_stopped:A2') > p.idx('USER_STOP') && p.phase === 'idle' && !p.recording,
    'F1-2. answer playing at Stop: stopped immediately, phase idle, microphone closed', p.timeline.join(','));
  invariants(p, 'F1-2');

  // F1-3 warning speaking + answer paused -> Stop -> warning finishes, answer never resumes, nothing after
  p = panel();
  p.openMic('hands_free', { speaking: true, voicedMs: 2000 }); p.ask(); p.answerArrives('A3'); await settle();
  p.warn('W1'); await settle();
  const a3 = p.sessions.find((x) => x.job.id === 'A3');
  const w1 = p.sessions.find((x) => x.kind === 'warning' && x.job.id === 'W1');
  const pre3 = a3 && a3.isPaused && w1 && w1.started;
  p.userStop(); await settle();
  check(pre3 && w1 && !w1.stopped, 'F1-3a. Stop during a warning: the speaking warning is NOT cut', p.timeline.join(','));
  await p.endAudible(); await settle(50);
  check(w1.ended && a3.stopped && p.idx('answer_resumed:A3') < 0 && !p.recording && !p.noticePending &&
        !p.afterStop((e) => /^notice|^mic_open|answer_start/.test(e)),
    'F1-3b. ... it finishes normally; the paused answer never resumes; no prompt, no listening', p.timeline.join(','));
  invariants(p, 'F1-3');

  // F1-4 two warnings queued + answer paused -> Stop -> W1 finishes, W2 skipped, answer never resumes
  p = panel();
  p.openMic('hands_free', { speaking: true, voicedMs: 2000 }); p.ask(); p.answerArrives('A4'); await settle();
  p.warn('W1', 'W2'); await settle();
  p.userStop(); await settle();
  await p.endAudible(); await settle(50); await p.endAudible(); await settle(50);
  check(p.started('warning', 'W1') && !p.started('warning', 'W2') && p.acks.some((a) => a.id === 'W2' && a.event === 'skipped') &&
        p.idx('answer_resumed:A4') < 0,
    'F1-4. queued warning skipped, speaking one finishes, the answer never resumes', p.timeline.join(','));
  invariants(p, 'F1-4');

  // F1-5 a warning cut a hands-free question (>= 0.7 s speech) -> Stop during the warning -> no repeat prompt
  p = panel();
  p.openMic('hands_free', { speaking: true, voicedMs: 1500 });
  p.warn('W1'); await settle();
  const cut5 = p.discarded.length === 1 && !p.recording;
  p.userStop(); await settle();
  await p.endAudible(); await settle(50);
  check(cut5 && !p.said.includes(M.REPEAT_PROMPT.en) && !p.said.includes(M.RETRY_MESSAGE) && !p.recording &&
        !p.afterStop((e) => /^notice|^mic_open/.test(e)),
    'F1-5. warning cut a question, then Stop: no "Please repeat", no retry message, mic stays closed', p.timeline.join(','));
  invariants(p, 'F1-5');

  // F1-6 the repeat prompt is being prepared -> Stop -> its voice arrives late -> not played
  p = panel();
  p.openMic('hands_free', { speaking: true, voicedMs: 1500 });
  p.warn('W1'); await settle(); await p.endAudible(); await settle();
  const pre6 = p.noticePending;
  p.userStop(); await settle();
  p.noticeArrives(); await settle();
  check(pre6 && !p.started('answer', 'NOTICE') && p.idx('notice_dropped') > p.idx('USER_STOP'),
    'F1-6. a prompt being prepared at Stop is dropped when its voice arrives', p.timeline.join(','));
  invariants(p, 'F1-6');

  // F1-7 Stop while a warning speaks; the answer to the earlier question arrives DURING the warning -> discarded
  p = panel();
  p.openMic('manual'); p.ask();
  p.warn('W1'); await settle();
  p.userStop(); await settle();
  const r7 = p.answerArrives('A7'); await settle();
  await p.endAudible(); await settle(50);
  check(r7 !== 'played' && !p.started('answer', 'A7') && p.started('warning', 'W1') &&
        p.sessions.find((x) => x.job.id === 'W1').ended,
    'F1-7. late answer arriving while the warning speaks after Stop: discarded; the warning finishes', p.timeline.join(','));
  invariants(p, 'F1-7');

  // F1-8 button recording open at Stop -> discarded, never sent (a later send finds nothing)
  p = panel({ handsFree: false });
  p.openMic('manual');
  p.userStop(); await settle();
  const later = p.ask();
  check(p.discarded.length === 1 && !p.sent.length && later === null && !p.recording &&
        p.diags.some((d) => d.area === 'mic' && d.event === 'discarded'),
    'F1-8. open button recording at Stop: discarded, never sent', p.timeline.join(','));
  invariants(p, 'F1-8');

  // F1-9 the laptop still lists a warning after Stop -> it never starts
  p = panel();
  p.userStop(); await settle();
  p.warn('W9'); await settle(50);
  check(!p.started('warning', 'W9'), 'F1-9. a warning offered after Stop never starts', p.timeline.join(','));
  invariants(p, 'F1-9');

  // F1-10 Stop pressed again later (already stopped): nothing new happens, nothing plays
  p = panel();
  p.openMic('hands_free', { speaking: true, voicedMs: 2000 }); p.ask();
  p.userStop(); p.userStop(); await settle();
  check(p.answerArrives('A10') !== 'played' && !p.started('answer', 'A10'),
    'F1-10. repeated Stop presses are harmless; the late answer is still discarded');
  invariants(p, 'F1-10');

  // ---------------- [2] the 15-s reconnect protection is preserved ----------------
  console.log('\n[2] unintended stream loss (15-s rule unchanged)');
  p = panel();
  p.openMic('hands_free', { speaking: true, voicedMs: 2000 }); p.ask();
  p.streamLost(); await settle();
  p.streamBack();                                   // short reconnect, well within 15 s
  const r11 = p.answerArrives('A11'); await settle();
  check(r11 === 'played' && p.started('answer', 'A11') && !p.diags.some((d) => d.event === 'cancelled'),
    'R-1. short reconnect: the question in flight is NOT cancelled and its answer plays', p.timeline.join(','));
  invariants(p, 'R-1');

  p = panel();
  p.openMic('hands_free', { speaking: true, voicedMs: 2000 }); p.ask();
  p.streamLost(); await settle();
  const early = p.answerArrives;                    // nothing cancelled before the 15 s
  check(!p.diags.some((d) => d.event === 'cancelled') && p.epoch === 0, 'R-2a. stream down < 15 s: nothing cancelled yet');
  p.goneTimer(); await settle();                    // 15 s pass, stream still down
  const r12 = early('A12'); await settle();
  check(r12 !== 'played' && p.diags.some((d) => d.event === 'cancelled' && d.why === 'stream down for 15 s'),
    'R-2b. stream down 15 s: cancelled by the existing rule (unchanged)', p.timeline.join(','));
  invariants(p, 'R-2');

  // ---------------- [3] camera started again after Stop: questions work normally ----------------
  console.log('\n[3] after Stop, the camera is started again');
  p = panel();
  p.openMic('hands_free', { speaking: true, voicedMs: 2000 }); p.ask();
  p.userStop(); await settle();
  p.cameraStart();
  p.openMic('manual'); p.ask();
  const r13 = p.answerArrives('A13'); await settle();
  check(r13 === 'played' && p.started('answer', 'A13'), 'N-1. a new question after restarting the camera is answered normally',
        p.timeline.join(','));
  p.warn('W13'); await settle();
  check(p.started('warning', 'W13'), 'N-2. warnings are delivered again after restarting the camera');
  invariants(p, 'N');

  const passed = results.filter(Boolean).length;
  console.log(`\n${passed}/${results.length} user-stop (F1) checks passed`);
  fs.rmSync(OUT, { recursive: true, force: true });
  process.exit(passed === results.length ? 0 : 1);
})();
