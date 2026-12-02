/*
 * Safety warnings take the microphone (approved 30 Nov 2026, Option A), no phone needed.
 *
 * Compiles the REAL warningMic.ts, playbackCoordinator.ts and coordinatorWiring.ts, simulates the
 * LiveAskPanel paths that use them (prepareForAudio, onIdle, playNotice, listenHandsFree,
 * stopAndAsk, startListening, stopSpeech), and checks every approved rule:
 *   - a warning interrupts hands-free (even while the user speaks) and button recordings;
 *   - the partial recording is discarded, never sent, nothing is sent twice;
 *   - the microphone is closed before the warning's tone/voice and stays closed until the LAST
 *     queued warning has finished;
 *   - hands-free resumes by itself; "Please repeat your question" only after >= 0.7 s of speech;
 *   - button recording: idle + on-screen retry message, no spoken prompt, hands-free not switched on;
 *   - Stop Camera / Stop Speaking / app left: no stale prompt, queue cancellation unchanged.
 * Section [0] also checks the REAL LiveAskPanel.tsx source uses these paths (so this simulation
 * cannot silently drift from the panel).
 *
 *   node tests/warningMic.harness.cjs                 (from the mobile folder)
 *   WARNING_MIC_TS=<file> / LIVE_PANEL_TSX=<file>     (mutation checks: test a modified copy)
 */
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const MOBILE = path.resolve(__dirname, '..');
const MIC_TS = process.env.WARNING_MIC_TS || path.join(MOBILE, 'Services', 'warningMic.ts');
const PANEL_TSX = process.env.LIVE_PANEL_TSX || path.join(MOBILE, 'Components', 'LiveAskPanel.tsx');
const COORD_TS = process.env.PLAYBACK_COORDINATOR_TS || path.join(MOBILE, 'Services', 'playbackCoordinator.ts');
const OUT = fs.mkdtempSync(path.join(os.tmpdir(), 'wv-warnmic-test-'));
const SRC = path.join(OUT, 'src');
fs.mkdirSync(SRC);
fs.copyFileSync(MIC_TS, path.join(SRC, 'warningMic.ts'));
fs.copyFileSync(COORD_TS, path.join(SRC, 'playbackCoordinator.ts'));
fs.copyFileSync(path.join(MOBILE, 'Services', 'coordinatorWiring.ts'), path.join(SRC, 'coordinatorWiring.ts'));
try {
  execFileSync(process.execPath, [
    path.join(MOBILE, 'node_modules', 'typescript', 'bin', 'tsc'), '--ignoreConfig',
    '--outDir', OUT, '--module', 'commonjs', '--target', 'es2020', '--moduleResolution', 'node',
    '--skipLibCheck', '--esModuleInterop', '--noEmitOnError', 'false', '--ignoreDeprecations', '6.0',
    path.join(SRC, 'warningMic.ts'), path.join(SRC, 'playbackCoordinator.ts'), path.join(SRC, 'coordinatorWiring.ts'),
  ], { stdio: 'pipe' });
} catch (error) {
  if (!fs.existsSync(path.join(OUT, 'warningMic.js'))) { console.error(String(error.stdout || error)); process.exit(2); }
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
const settle = async (n = 15) => { for (let i = 0; i < n; i++) await tick(); };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

/** A simulated LiveAskPanel around the REAL coordinator + wiring + warningMic. */
function panel(opts = {}) {
  const s = {
    phase: 'idle', recording: false, origin: null, vad: null, handsFree: opts.handsFree ?? true,
    streaming: true, cameraStopped: false, interrupted: null, noticePending: false, noticePlaying: false,
    screenReader: !!opts.screenReader, busy: false, fileSeq: 0, file: null,
    sent: [], discarded: [], said: [], notices: [], timeline: [], violations: [], sessions: [],
    armed: 0, idles: 0, laptop: [], acks: [],
  };
  // audible = started, not paused (a paused answer/prompt is silent while a warning plays), not over
  const audible = () => s.sessions.filter((x) => x.started && !x.isPaused && !x.stopped && !x.ended);
  const watch = (where) => {
    if (audible().length && s.recording) s.violations.push(`microphone open while audio plays (${where})`);
    if (audible().length > 1) s.violations.push(`${audible().length} players audible`);
  };
  s.audible = audible;
  // ---- microphone (LiveAskPanel.startRecording / stopRecording) ----
  s.openMic = (origin, vad = null) => {
    s.recording = true; s.origin = origin; s.interrupted = null; s.file = `F${++s.fileSeq}`; s.vad = vad;
    s.phase = 'listening'; s.timeline.push(`mic_open:${s.file}`); watch('mic opened');
  };
  s.stopRecording = () => {
    if (!s.recording) return null;
    s.recording = false; s.origin = null;
    s.timeline.push(`mic_closed:${s.file}`);
    return s.file;
  };
  const hooks = {
    createSession: (job, kind, cb) => {
      const x = { job, kind, cb: W.sessionCallbacksFor(kind, cb, {}), started: false, stopped: false, ended: false,
        isPaused: false, lastProgressAt: 0,
        start() {
          this.started = true; s.timeline.push(`${kind}_start:${job.id}`); watch(`${kind} ${job.id} starts`);
          if (kind === 'answer') s.phase = 'speaking';     // panel onPhase: an answer/notice plays
          if (cb.onFirstSound) cb.onFirstSound();          // audible from now on (the warning counts as heard)
        },
        stop() { this.stopped = true; s.timeline.push(`${kind}_stopped:${job.id}`); },
        pause() { this.isPaused = true; s.timeline.push(`${kind}_paused:${job.id}`); return 0; },
        resume() { this.isPaused = false; s.timeline.push(`${kind}_resumed:${job.id}`); watch(`${kind} ${job.id} resumes`); return true; },
        end() { this.ended = true; s.timeline.push(`${kind}_end:${job.id}`); this.cb.onFinished({ incomplete: false }); } };
      s.sessions.push(x);
      return x;
    },
    createWarningJob: async (alert) => ({ id: alert.id }),
    prepareForAudio: async () => {            // LiveAskPanel.prepareForAudio
      const vad = s.vad; const origin = s.origin;
      const { close, interrupted } = M.micOnWarning({ recording: s.recording, origin,
        userSpeaking: Boolean(vad && vad.speaking), voicedMs: vad ? vad.voicedMs : 0 });
      if (close) {
        s.vad = null;
        const stopping = s.stopRecording();   // claimed synchronously
        if (s.phase === 'listening') s.phase = 'idle';
        if (interrupted) s.interrupted = interrupted;
        await tick();                         // recorder.stop() takes a moment
        if (stopping) s.discarded.push(stopping);
      }
      return true;
    },
    onWarningStart: (alert) => {               // text on screen + alert tone
      s.timeline.push(`warning_shown:${alert.id}`);
      if (s.recording) s.violations.push(`warning tone with the microphone open (${alert.id})`);
      s.said.push(alert.message);
    },
    onAnswerEnded: () => {
      if (s.phase === 'speaking') s.phase = 'idle';
      if (s.noticePlaying) s.noticePlaying = false;
    },
    onIdle: () => {                            // LiveAskPanel onIdle
      s.idles += 1;
      if (s.phase === 'speaking') s.phase = 'idle';
      if (s.noticePending) return;
      const cut = s.interrupted;
      s.interrupted = null;
      const held = s.held;
      if (held) s.held = false;
      const next = M.afterWarnings(cut, { handsFree: s.handsFree, streaming: s.streaming, cameraStopped: s.cameraStopped,
                                          askHeld: held });
      s.timeline.push(`idle:${next}`);
      if (next === 'start_held_question') { s.startListening(); return; }
      if (next === 'repeat_prompt') {
        if (s.playNotice(M.REPEAT_PROMPT.en)) return;
      } else if (next === 'retry_message') {
        s.said.push(M.RETRY_MESSAGE);
      }
      s.arm();
    },
  };
  const coord = new PlaybackCoordinator(W.forwardCoordinatorHooks((k) => hooks[k], {
    ack: (id, event, reason) => s.acks.push({ id, event, reason }),
    requestPoll: () => setTimeout(() => coord.offer(s.laptop, Date.now(), true), 0),
    diag: () => {},
  }));
  s.coord = coord;
  // LiveAskPanel.playNotice (urgent voice job through the coordinator; screen reader: announced)
  s.playNotice = (text) => {
    s.said.push(text);
    if (s.screenReader) { s.notices.push(`announced:${text}`); return false; }
    s.noticePending = true;
    s.notices.push(`voice:${text}`);
    setTimeout(() => {
      if (!s.noticePending) return;
      s.noticePending = false; s.noticePlaying = true;
      coord.playAnswer({ id: 'NOTICE' });
    }, opts.noticeDelay ?? 5);
    return true;
  };
  // armHandsFree + listenHandsFree guards
  s.arm = () => { if (!s.handsFree) return; s.armed += 1; setTimeout(() => s.listen(), 2); };
  s.listen = () => {
    if (!s.handsFree || !s.streaming || s.busy || s.phase !== 'idle') return;
    if (coord.isBusy()) return;
    s.openMic('hands_free', { speaking: false, voicedMs: 0 });
  };
  // stopAndAsk (VAD speech_end or the button): sends the recording it claims, or nothing
  s.stopAndAsk = () => {
    if (s.busy) return 'busy';
    s.vad = null;
    const f = s.stopRecording();
    if (!f) { s.phase = 'idle'; return 'no recording'; }
    if (s.sent.includes(f)) s.violations.push(`recording ${f} sent twice`);
    s.sent.push(f);
    s.phase = 'thinking';
    return 'sent';
  };
  // stopSpeech (app left, panel closed, watchdog): everything stops, a held question too
  s.stopSpeech = (why) => { s.noticePending = false; s.noticePlaying = false; s.interrupted = null; s.held = false; coord.stopAll(why); };
  // stopAnswerOnly (Stop Speaking, a new question): the answer stops, never a warning
  s.stopAnswerOnly = (why) => { s.noticePending = false; s.noticePlaying = false; s.interrupted = null; coord.stopAnswerOnly(why); };
  // startListening (button / held question): answer stopped, mic opened unless a warning is pending
  s.startListening = () => {
    s.stopAnswerOnly('user started a question');
    if (coord.isBusy()) { s.interrupted = { origin: 'manual', voicedMs: 0, userSpeaking: false }; return false; }
    s.openMic('manual');
    return true;
  };
  // onMainButton
  s.held = false;
  s.press = () => {
    const a = M.mainButtonAction({ phase: s.phase, handsFree: s.handsFree, warningsPending: coord.warningsPending, held: s.held });
    s.timeline.push(`press:${a}`);
    if (a === 'cancel_hold') { s.held = false; s.said.push(coord.warningsPending ? M.HOLD_CANCELLED_MESSAGE : 'Question cancelled.'); }
    else if (a === 'hold') { s.held = true; s.said.push(M.HOLD_MESSAGE); }
    else if (a === 'stop_hands_free') { s.handsFree = false; s.vad = null; const f = s.stopRecording(); if (f) s.discarded.push(f); s.phase = 'idle'; }
    else if (a === 'send_question') s.stopAndAsk();
    else if (a === 'stop_answer') { s.stopAnswerOnly('user pressed Stop Speaking'); s.phase = 'idle'; s.arm(); }
    else if (a === 'start_listening') s.startListening();
    return a;
  };
  s.cameraStop = () => {                        // Stop Camera effect
    s.streaming = false; s.cameraStopped = true; s.held = false;
    coord.closeWarnings('camera and microphone stopped by the user');
  };
  s.warn = (...ids) => {
    s.laptop = ids.map((id) => ({ id, message: `Caution: ${id} ahead of you.`, language: 'en', expires_in: 9 }));
    coord.offer(s.laptop, Date.now(), true);
  };
  s.endAudible = async () => { for (const x of audible()) x.end(); await settle(); };
  s.idx = (ev) => s.timeline.indexOf(ev);
  return s;
}

/** Invariants that must hold in EVERY scenario. */
function invariants(s, name) {
  const bad = [...s.violations];
  for (const f of s.discarded) if (s.sent.includes(f)) bad.push(`${f} both discarded and sent`);
  if (new Set(s.sent).size !== s.sent.length) bad.push('a recording sent twice');
  check(bad.length === 0, `   ${name}: mic never open during audio, nothing sent twice, discarded never sent`, bad.join('; '));
}

(async () => {
  // ---------------- [0] the REAL panel uses these paths ----------------
  console.log('[0] LiveAskPanel.tsx source');
  const src = fs.readFileSync(PANEL_TSX, 'utf8');
  const between = (a, b) => { const i = src.indexOf(a); const j = src.indexOf(b, i + 1); return i < 0 || j < 0 ? '' : src.slice(i, j); };
  const code = (t) => t.replace(/\/\/.*$/gm, '');          // comments removed (they mention "await")
  const prep = code(between('prepareForAudio: async () => {', 'onWarningStart:'));
  check(prep.includes('micOnWarning(') && !/return false/.test(prep),
    '0a. prepareForAudio decides with micOnWarning and never holds a warning back (no "return false")');
  check(/vadRef\.current = null;\s*const stopping = stopRecording\(\);/.test(prep) && prep.indexOf('const stopping') < prep.indexOf('await'),
    '0b. the recording is claimed synchronously (VAD detached + stopRecording) before any await');
  check(/coordinator\.offer\(data\.alerts, receivedAt, true\)/.test(src) && !/offer\(data\.alerts, receivedAt, !userBusy\)/.test(src),
    '0c. the warning poll never holds warnings for the user (offer(..., true))');
  const idle = between('onIdle: () => {', '};\n');
  check(idle.includes('afterWarnings(') && idle.includes('REPEAT_PROMPT') && idle.includes('say(RETRY_MESSAGE)') && idle.includes('playNotice('),
    '0d. onIdle: afterWarnings -> spoken prompt (playNotice) / on-screen retry message');
  const notice = between('const playNotice = ', '/** One player session');
  check(/urgent: true/.test(notice) && notice.includes('coordinator.playAnswer(job)'),
    '0e. the prompt uses the urgent (warning) voice path through the coordinator - no Gemini voice, never over a warning');
  check(/micOriginRef\.current = origin;/.test(src) && /startRecording\(!quiet, 'hands_free'\)/.test(src) && /startRecording\(true, 'manual'\)/.test(src),
    '0f. every recording knows its origin (hands-free / button)');
  check(/interruptedRef\.current = null;\s*\/\/ no "repeat your question" after the user's own stop/.test(between('const stopSpeech', 'coordinator.stopAll')),
    '0g. Stop Speaking / app left / a new question clear a pending interruption');
  const start = between('const startListening = async', 'const stopAndAsk');
  check(/started && recordingRef\.current && !coordinator\.isBusy\(\)/.test(start) && start.includes("origin: 'manual'"),
    '0h. button recording that starts while a warning arrives: discarded, retry message');

  // ---------------- [1] the decision (pure) ----------------
  console.log('[1] decision');
  const D = (o) => M.micOnWarning({ recording: true, origin: 'hands_free', userSpeaking: false, voicedMs: 0, ...o });
  check(!M.micOnWarning({ recording: false, origin: null, userSpeaking: false, voicedMs: 0 }).close, '1a. no recording: nothing to close');
  let d = D({});
  check(d.close && d.interrupted === null, '1b. hands-free, nobody speaking: closed silently');
  d = D({ userSpeaking: true, voicedMs: 1200 });
  check(d.close && d.interrupted && d.interrupted.origin === 'hands_free' && d.interrupted.voicedMs === 1200,
    '1c. hands-free, user SPEAKING: closed anyway (warning has priority), question marked interrupted');
  d = D({ origin: 'manual' });
  check(d.close && d.interrupted && d.interrupted.origin === 'manual', '1d. button recording: closed, interrupted');
  d = D({ origin: null });
  check(d.close && d.interrupted && d.interrupted.origin === 'manual', '1e. unknown origin: treated as a button recording (no spoken prompt)');
  check((D({ userSpeaking: true, voicedMs: NaN }).interrupted || {}).voicedMs === 0 &&
        (D({ userSpeaking: true, voicedMs: -5 }).interrupted || {}).voicedMs === 0,
    '1f. invalid speech time counts as 0');
  const A = (cut, o = {}) => M.afterWarnings(cut, { handsFree: true, streaming: true, cameraStopped: false, ...o });
  const hf = (ms, speaking = true) => ({ origin: 'hands_free', voicedMs: ms, userSpeaking: speaking });
  check(A(null) === 'listen', '1g. no interruption: listen again as before');
  check(M.REPEAT_PROMPT_MIN_VOICED_MS === 700 && A(hf(700)) === 'repeat_prompt' && A(hf(699)) === 'listen',
    '1h. prompt from exactly 0.7 s of real speech; 0.699 s (noise / false start): no prompt');
  check(A(hf(5000, false)) === 'listen', '1i. no speech in progress: no prompt');
  check(A({ origin: 'manual', voicedMs: 0, userSpeaking: false }) === 'retry_message' &&
        A({ origin: 'manual', voicedMs: 3000, userSpeaking: true }) === 'retry_message', '1j. button recording: retry message (never the spoken prompt)');
  check(A(hf(2000), { cameraStopped: true }) === 'nothing' && A(hf(2000), { streaming: false }) === 'nothing' &&
        A({ origin: 'manual', voicedMs: 0, userSpeaking: false }, { cameraStopped: true }) === 'nothing',
    '1k. camera stopped / stream gone: no prompt, no message');
  check(A(hf(2000), { handsFree: false }) === 'nothing', '1l. hands-free switched off meanwhile: no prompt');
  check(M.RETRY_MESSAGE === 'Your question was interrupted. Press Ask a Question to try again.' &&
        M.REPEAT_PROMPT.en === 'Please repeat your question.' && ['fr', 'ar', 'ar-LB'].every((l) => M.REPEAT_PROMPT[l]),
    '1m. approved texts (prompt in en/fr/ar/ar-LB)');

  // ---------------- [2] scenarios with the real coordinator ----------------
  console.log('[2] scenarios');
  // S1 user speaking (1.2 s) -> warning first, then the prompt, then listening again
  let p = panel();
  p.openMic('hands_free', { speaking: true, voicedMs: 1200 });
  p.warn('W1');
  await settle();
  check(p.idx('mic_closed:F1') >= 0 && p.idx('mic_closed:F1') < p.idx('warning_shown:W1') &&
        p.idx('warning_shown:W1') < p.idx('warning_start:W1'),
    'S1. user speaking: mic closed BEFORE the warning tone and voice', p.timeline.join(' '));
  check(p.discarded.includes('F1') && !p.sent.length, 'S1. partial recording discarded, not sent');
  await p.endAudible();
  check(p.notices.join() === 'voice:Please repeat your question.' && p.idx('warning_end:W1') < p.idx('answer_start:NOTICE'),
    'S1. after the warning: "Please repeat your question." (spoken, after it)', p.timeline.join(' '));
  check(!p.recording && p.armed === 0, 'S1. microphone still closed while the prompt plays');
  await p.endAudible(); await settle();
  check(p.recording && p.file === 'F2' && p.idx('answer_end:NOTICE') < p.idx('mic_open:F2') && p.armed === 1,
    'S1. hands-free listens again by itself, once, after the prompt', p.timeline.join(' '));
  p.stopAndAsk();                               // the NEW question
  check(JSON.stringify(p.sent) === '["F2"]', 'S1. the next question is sent normally');
  invariants(p, 'S1');

  // S2 noise / false start (0.4 s) -> discarded, no prompt, listening resumes
  p = panel();
  p.openMic('hands_free', { speaking: true, voicedMs: 400 });
  p.warn('W1'); await settle(); await p.endAudible(); await settle();
  check(p.discarded.includes('F1') && !p.notices.length && p.recording && p.file === 'F2',
    'S2. background noise (0.4 s): discarded, NO prompt, listening resumes', p.timeline.join(' '));
  invariants(p, 'S2');

  // S3 hands-free window, nobody speaking: closed silently (behaviour before this change)
  p = panel();
  p.openMic('hands_free', { speaking: false, voicedMs: 0 });
  p.warn('W1'); await settle(); await p.endAudible(); await settle();
  check(p.discarded.includes('F1') && !p.notices.length && p.recording && p.idles === 1, 'S3. silent window: closed, no prompt, listens again');
  invariants(p, 'S3');

  // S4 three queued warnings: mic closed until the LAST one; one prompt only, after it
  p = panel();
  p.openMic('hands_free', { speaking: true, voicedMs: 900 });
  p.warn('W1', 'W2', 'W3');
  await settle();
  let micDuringQueue = false;
  for (let i = 0; i < 3; i++) {
    if (p.recording || !p.coord.isBusy()) micDuringQueue = true;
    await p.endAudible(); await settle();
  }
  check(['W1', 'W2', 'W3'].every((w) => p.idx(`warning_end:${w}`) >= 0) && !micDuringQueue &&
        p.idx('warning_end:W3') < p.idx('answer_start:NOTICE') && p.notices.length === 1,
    'S4. 3 warnings in a row: microphone closed throughout, ONE prompt after the last', p.timeline.join(' '));
  await p.endAudible(); await settle();
  check(p.recording && p.armed === 1, 'S4. listening resumes once, after the prompt');
  invariants(p, 'S4');

  // S5 button recording (hands-free off): warning first, idle + retry message, no voice, no listening
  p = panel({ handsFree: false });
  p.openMic('manual');
  p.warn('W1'); await settle();
  check(p.discarded.includes('F1') && p.phase === 'idle' && p.idx('mic_closed:F1') < p.idx('warning_shown:W1'),
    'S5. button recording: discarded, mic closed before the warning');
  await p.endAudible(); await settle();
  check(p.said.includes(M.RETRY_MESSAGE) && !p.notices.length && !p.recording && p.armed === 0 && !p.handsFree,
    'S5. after the warning: on-screen retry message, NO spoken prompt, idle, hands-free not switched on', JSON.stringify(p.said));
  check(p.stopAndAsk() === 'no recording' && !p.sent.length, 'S5. pressing the button now sends nothing old');
  invariants(p, 'S5');

  // S6 button recording while hands-free is on: retry message (no spoken prompt), hands-free keeps listening
  p = panel({ handsFree: true });
  p.openMic('manual');
  p.warn('W1'); await settle(); await p.endAudible(); await settle();
  check(p.said.includes(M.RETRY_MESSAGE) && !p.notices.length && p.recording && p.file === 'F2',
    'S6. button recording with hands-free on: retry message, no spoken prompt, hands-free continues');
  invariants(p, 'S6');

  // S7 race: the VAD ends the question in the SAME moment the warning takes the mic -> nothing sent
  p = panel();
  p.openMic('hands_free', { speaking: true, voicedMs: 1500 });
  p.warn('W1');                                 // prepareForAudio claimed synchronously
  const r7 = p.stopAndAsk();                    // the speech_end tick right after
  await settle(); await p.endAudible(); await settle();
  check(r7 === 'no recording' && !p.sent.length && p.discarded.includes('F1'),
    'S7. speech_end right after the warning claimed the mic: the partial question is NOT sent', r7);
  invariants(p, 'S7');

  // S8 race the other way: the question ended just BEFORE the warning -> sent once, complete, no prompt
  p = panel();
  p.openMic('hands_free', { speaking: true, voicedMs: 2500 });
  const r8 = p.stopAndAsk();
  p.warn('W1'); await settle(); await p.endAudible(); await settle();
  check(r8 === 'sent' && JSON.stringify(p.sent) === '["F1"]' && !p.discarded.length && !p.notices.length &&
        p.idx('warning_start:W1') >= 0,
    'S8. question complete before the warning: sent exactly once, warning still plays, no prompt');
  invariants(p, 'S8');

  // S9 Stop Camera while W1 speaks and W2 waits: W1 finishes, W2 skipped, no prompt, no listening
  p = panel();
  p.openMic('hands_free', { speaking: true, voicedMs: 1500 });
  p.warn('W1', 'W2'); await settle();
  p.streaming = false; p.cameraStopped = true;
  p.coord.closeWarnings('camera and microphone stopped by the user');
  await p.endAudible(); await settle(); await settle();
  check(p.idx('warning_end:W1') >= 0 && p.idx('warning_start:W2') < 0 && p.acks.some((a) => a.id === 'W2' && a.event === 'skipped') &&
        !p.notices.length && !p.recording,
    'S9. Stop Camera: speaking warning finishes, queued one skipped, NO prompt, no listening', p.timeline.join(' '));
  invariants(p, 'S9');

  // S10 Stop Speaking (stopAll) during the warning: interruption forgotten, no stale prompt later
  p = panel();
  p.openMic('hands_free', { speaking: true, voicedMs: 1500 });
  p.warn('W1'); await settle();
  p.stopSpeech('user pressed Stop Speaking');
  p.warn('W9'); await settle(); await p.endAudible(); await settle();
  check(!p.notices.length && p.idx('warning_end:W9') >= 0, 'S10. Stop Speaking: no stale "repeat" prompt after a later warning', p.timeline.join(' '));
  invariants(p, 'S10');

  // S11 a new warning while the prompt's voice is being PREPARED: the warning first, then the
  // prompt (it waits), never overlapping; the mic opens only after the prompt
  p = panel({ noticeDelay: 250 });
  p.openMic('hands_free', { speaking: true, voicedMs: 1500 });
  p.warn('W1'); await settle(); await p.endAudible();
  check(p.noticePending && !p.recording, 'S11. prompt being prepared, microphone closed');
  p.warn('W1', 'W2'); await settle();
  check(p.idx('warning_start:W2') >= 0 && !p.recording, 'S11. the new warning plays at once', p.timeline.join(' '));
  await sleep(300);                             // the prompt's voice is ready while W2 still plays
  check(p.idx('answer_start:NOTICE') < 0 && !p.recording, 'S11. the prompt waits for the warning');
  await p.endAudible(); await settle();
  check(p.idx('warning_end:W2') < p.idx('answer_start:NOTICE') && !p.recording, 'S11. prompt after the warning', p.timeline.join(' '));
  await p.endAudible(); await settle();
  check(p.recording && p.idx('answer_end:NOTICE') < p.idx(`mic_open:${p.file}`) && p.armed === 1,
    'S11. listening only after the prompt, once', p.timeline.join(' '));
  invariants(p, 'S11');

  // S11b a new warning while the prompt PLAYS: the prompt pauses, the warning plays, the prompt
  // resumes, then listening (existing Option D pause/resume, microphone closed throughout)
  p = panel();
  p.openMic('hands_free', { speaking: true, voicedMs: 1500 });
  p.warn('W1'); await settle(); await p.endAudible(); await sleep(30);
  check(p.idx('answer_start:NOTICE') >= 0, 'S11b. prompt playing');
  p.warn('W1', 'W2'); await settle();
  check(p.idx('answer_paused:NOTICE') >= 0 && p.idx('warning_start:W2') > p.idx('answer_paused:NOTICE') && !p.recording,
    'S11b. prompt paused for the new warning, microphone closed', p.timeline.join(' '));
  await p.endAudible(); await settle();
  check(p.idx('answer_resumed:NOTICE') > p.idx('warning_end:W2') && !p.recording, 'S11b. prompt resumes after the warning');
  await p.endAudible(); await settle();
  check(p.recording && p.idx('answer_end:NOTICE') < p.idx(`mic_open:${p.file}`), 'S11b. listening after the prompt', p.timeline.join(' '));
  invariants(p, 'S11b');

  // S12 screen reader on: the prompt is announced, listening re-armed right away
  p = panel({ screenReader: true });
  p.openMic('hands_free', { speaking: true, voicedMs: 1500 });
  p.warn('W1'); await settle(); await p.endAudible(); await settle();
  check(p.notices.join() === 'announced:Please repeat your question.' && p.recording && p.armed === 1,
    'S12. screen reader: prompt announced, listening resumes');
  invariants(p, 'S12');

  // S13 the user starts a NEW question right after an interruption: no stale prompt for the old one
  p = panel({ handsFree: false });
  p.openMic('manual');
  p.warn('W1'); await settle(); await p.endAudible(); await settle();
  p.openMic('manual');                          // presses Ask again
  check(p.interrupted === null && p.stopAndAsk() === 'sent' && JSON.stringify(p.sent) === '["F2"]',
    'S13. asking again after the retry message works; only the new recording is sent');
  invariants(p, 'S13');

  // ---------------- [3] Ask a Question never cancels a safety warning (held press) ----------------
  console.log('[3] held press: source');
  const btn = code(between('const onMainButton = () => {', '// Repeat:'));
  check(btn.includes('mainButtonAction(') && !btn.includes('stopSpeech(') && btn.includes("stopAnswerOnly('user pressed Stop Speaking')"),
    '3a. main button: decided by mainButtonAction; never stopSpeech (which drops warnings); Stop Speaking = answer only');
  check(btn.includes("setAskHeld(true") && btn.includes('say(HOLD_MESSAGE)') && btn.includes("setAskHeld(false, 'second press')"),
    '3b. press during a warning is held with the approved message; a second press cancels it');
  const listenSrc = code(between('const startListening = async', 'const stopAndAsk'));
  check(listenSrc.includes("stopAnswerOnly('user started a question')") && !listenSrc.includes('stopSpeech('),
    '3c. starting a question stops only an answer, never a warning');
  check(idle.includes("next === 'start_held_question'") && idle.includes('startListening()') && idle.includes('askHeld: held'),
    '3d. onIdle starts the held question after the last warning');
  check(/closeWarnings\('camera and microphone stopped by the user'\);\s*setAskHeld\(false/.test(src) &&
        /if \(!streaming\) setAskHeld\(false, AppState\.currentState !== 'active' \? 'app left' : 'stream lost'\)/.test(src) &&
        /if \(askHeldRef\.current\) setAskHeld\(false, why \|\| 'stopped'\)/.test(between('const stopSpeech', 'coordinator.stopAll')),
    '3e. Stop Camera, leaving the app / losing the stream, and stopSpeech cancel a held question');

  console.log('[3] held press: decision');
  const B = (o) => M.mainButtonAction({ phase: 'idle', handsFree: false, warningsPending: false, held: false, ...o });
  check(B({ warningsPending: true }) === 'hold' && B({}) === 'start_listening', '3f. idle: warning pending -> hold; none -> listen at once');
  check(['idle', 'listening', 'thinking', 'speaking'].every((ph) => B({ phase: ph, held: true, warningsPending: true }) === 'cancel_hold'),
    '3g. a second press always cancels the held request');
  check(B({ phase: 'speaking', warningsPending: true }) === 'stop_answer' && B({ phase: 'listening', handsFree: true }) === 'stop_hands_free' &&
        B({ phase: 'listening' }) === 'send_question' && B({ phase: 'thinking' }) === 'none', '3h. other phases unchanged (Stop Speaking = stop answer)');
  check(A(null, { askHeld: true }) === 'start_held_question' && A(hf(2000), { askHeld: true }) === 'start_held_question' &&
        A({ origin: 'manual', voicedMs: 0, userSpeaking: false }, { askHeld: true }) === 'start_held_question',
    '3i. after the warnings the held question starts (no prompt / retry message for an older one)');
  check(A(null, { askHeld: true, cameraStopped: true }) === 'nothing' && A(null, { askHeld: true, streaming: false }) === 'nothing',
    '3j. camera stopped / stream gone: the held question never starts');
  check(M.HOLD_MESSAGE === 'Safety warning first. Listening will start right after it.', '3k. approved hold message');

  console.log('[3] held press: coordinator');
  p = panel();
  check(!p.coord.warningsPending, '3l. no warning: nothing pending');
  p.warn('W1', 'W2'); await settle();
  check(p.coord.warningsPending && p.coord.warningPlaying, '3m. warning playing (+1 queued): pending');
  for (const x of p.audible()) x.end();       // W1 over, re-validation of W2 not yet answered
  check(p.coord.warningsPending, '3n. between two warnings (re-validation): still pending');
  await settle(); await p.endAudible(); await settle();
  check(!p.coord.warningsPending, '3o. after the last warning: nothing pending');
  p = panel();
  p.warn('W1'); await settle();
  for (const x of p.audible()) x.end();       // the ONLY warning over; laptop re-check not answered yet
  check(p.coord.warningsPending && p.coord.queuedIds().length === 0 && !p.coord.warningPlaying,
    '3n2. nothing queued, but the re-check after a warning is still running: pending');

  console.log('[3] held press: scenarios');
  // S14 Ask during a warning (W1 playing, W2 queued): nothing cancelled, held, recording after the LAST one
  p = panel({ handsFree: false });
  p.warn('W1', 'W2'); await settle();
  check(p.press() === 'hold' && p.said.includes(M.HOLD_MESSAGE) && !p.recording, 'S14. Ask during a warning: held, message shown, mic closed');
  check(!p.sessions.some((x) => x.kind === 'warning' && x.stopped) && !p.acks.some((a) => a.event === 'skipped'),
    'S14. the playing warning is NOT stopped and the queued one NOT skipped', JSON.stringify(p.acks));
  await p.endAudible(); await settle();
  check(p.idx('warning_start:W2') >= 0 && !p.recording, 'S14. the queued warning plays; still no recording');
  await p.endAudible(); await settle();
  check(p.recording && p.file === 'F1' && p.idx('warning_end:W2') < p.idx('mic_open:F1') && !p.held,
    'S14. the requested recording starts automatically after the last warning', p.timeline.join(' '));
  check(p.stopAndAsk() === 'sent' && JSON.stringify(p.sent) === '["F1"]', 'S14. and is sent normally when finished');
  invariants(p, 'S14');

  // S15 second press cancels
  p = panel({ handsFree: false });
  p.warn('W1'); await settle();
  p.press(); const second = p.press();
  check(second === 'cancel_hold' && p.said.includes(M.HOLD_CANCELLED_MESSAGE) && !p.held, 'S15. second press cancels the held request');
  await p.endAudible(); await settle();
  check(!p.recording && p.idx('warning_end:W1') >= 0 && !p.acks.some((a) => a.event === 'skipped'),
    'S15. warning still finishes; no recording starts afterwards');
  invariants(p, 'S15');

  // S16 Stop Camera while held: never starts
  p = panel({ handsFree: false });
  p.warn('W1'); await settle();
  p.press();
  p.cameraStop();
  await p.endAudible(); await settle();
  check(!p.recording && !p.held && p.idx('warning_end:W1') >= 0, 'S16. Stop Camera: held question cancelled, speaking warning finishes, no recording');
  invariants(p, 'S16');

  // S17 leaving the app while held: cancelled
  p = panel({ handsFree: false });
  p.warn('W1'); await settle();
  p.press();
  p.streaming = false; p.stopSpeech('app left');            // panel: streaming effect + app-left stop
  await settle();
  check(!p.held && !p.recording, 'S17. app left: held question cancelled');
  invariants(p, 'S17');

  // S18 Stop Speaking while an answer is paused for a warning: the warning and the queue continue
  p = panel();
  p.coord.playAnswer({ id: 'A1' }); await settle();
  check(p.phase === 'speaking', 'S18. answer playing');
  p.warn('W1', 'W2'); await settle();
  check(p.idx('answer_paused:A1') >= 0 && p.idx('warning_start:W1') >= 0, 'S18. answer paused for W1');
  check(p.press() === 'stop_answer', 'S18. button = Stop Speaking');
  check(p.idx('answer_stopped:A1') >= 0 && !p.sessions.some((x) => x.kind === 'warning' && x.stopped) &&
        !p.acks.some((a) => a.event === 'skipped') && p.coord.warningPlaying,
    'S18. Stop Speaking stopped the ANSWER only: W1 still speaking, W2 still queued', p.timeline.join(' '));
  await p.endAudible(); await settle(); await p.endAudible(); await settle();
  check(p.idx('warning_end:W2') >= 0 && p.idx('answer_resumed:A1') < 0 && p.recording,
    'S18. W2 played, the stopped answer never resumes, hands-free listens after the warnings', p.timeline.join(' '));
  invariants(p, 'S18');

  // S19 held press + a hands-free question cut off by the warning: the held question replaces the prompt
  p = panel();
  p.openMic('hands_free', { speaking: true, voicedMs: 1500 });
  p.warn('W1'); await settle();
  p.press();
  await p.endAudible(); await settle();
  check(!p.notices.length && p.recording && p.origin === 'manual', 'S19. after the warning: the held question starts (no "repeat" prompt)');
  invariants(p, 'S19');

  // S20 press during the re-validation between warnings: held as well (never cancels W2)
  p = panel({ handsFree: false });
  p.warn('W1', 'W2'); await settle();
  for (const x of p.audible()) x.end();       // W1 over, fresh poll not answered yet
  check(p.press() === 'hold', 'S20. press between two warnings: held');
  await settle(); await p.endAudible(); await settle();
  check(p.idx('warning_end:W2') >= 0 && p.recording && !p.acks.some((a) => a.event === 'skipped'),
    'S20. W2 still plays, then the recording starts');
  invariants(p, 'S20');

  // S20b press in the re-check right after the ONLY warning (nothing queued): held, then recording
  p = panel({ handsFree: false });
  p.warn('W1'); await settle();
  for (const x of p.audible()) x.end();
  check(p.press() === 'hold' && !p.said.includes(M.RETRY_MESSAGE), 'S20b. press during the re-check after the last warning: held');
  await settle();
  check(p.recording && !p.said.includes(M.RETRY_MESSAGE), 'S20b. recording starts once the re-check is over (no retry message)');
  invariants(p, 'S20b');

  // S21 no warning: Ask works at once as before; Stop Speaking with no warning = as before (listens again)
  p = panel({ handsFree: false });
  check(p.press() === 'start_listening' && p.recording, 'S21. no warning: Ask opens the microphone at once');
  p = panel();
  p.coord.playAnswer({ id: 'A1' }); await settle();
  p.press(); await settle();
  check(p.idx('answer_stopped:A1') >= 0 && p.recording && p.armed === 1, 'S21. no warning: Stop Speaking stops the answer, listening again');
  invariants(p, 'S21');

  const passed = results.filter(Boolean).length;
  console.log(`\n${passed}/${results.length} warning-microphone checks passed`);
  fs.rmSync(OUT, { recursive: true, force: true });
  process.exit(passed === results.length ? 0 : 1);
})().catch((e) => { console.error(e); process.exit(2); });
