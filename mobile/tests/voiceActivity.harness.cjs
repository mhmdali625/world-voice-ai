/*
 * Automated tests for mobile/Services/voiceActivity.ts (hands-free mode).
 * Compiles the REAL module and feeds simulated microphone levels.
 *
 *   node tests/voiceActivity.harness.cjs        (from the mobile folder)
 */

const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const MOBILE = path.resolve(__dirname, '..');
const OUT = fs.mkdtempSync(path.join(os.tmpdir(), 'wv-vad-test-'));
execFileSync(process.execPath, [
  path.join(MOBILE, 'node_modules', 'typescript', 'bin', 'tsc'),
  '--ignoreConfig', '--outDir', OUT, '--module', 'commonjs', '--target', 'es2020',
  '--skipLibCheck', path.join(MOBILE, 'Services', 'voiceActivity.ts'),
], { stdio: 'pipe' });
const { VoiceActivityDetector } = require(path.join(OUT, 'voiceActivity.js'));

let passed = 0;
let failed = 0;
function check(ok, name, detail = '') {
  if (ok) passed += 1; else failed += 1;
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}${detail ? `  -> ${detail}` : ''}`);
}

const FINAL = new Set(['speech_end', 'no_speech', 'max_length', 'mic_stalled']);

// A level script: [[durationMs, levelDb], ...]; small deterministic jitter.
function run(script, step = 100) {
  const vad = new VoiceActivityDetector({}, null, 0);
  const events = [];
  let t = 0;
  let i = 0;
  for (const [duration, level] of script) {
    for (let elapsed = 0; elapsed < duration; elapsed += step) {
      const value = level === null ? undefined : level + ((i++ % 5) - 2);
      const event = vad.push(value, t);
      if (event !== 'none') events.push({ event, t, lastSpeechAt: vad.lastSpeechAt, from: vad.speechStartedAt });
      if (FINAL.has(event)) return events;
      t += step;
    }
  }
  return events;
}

// Hands-free as on the phone: one recording after the other (0.3 s gap to restart
// the recorder), the room level carried over. Returns the recordings SENT to the laptop.
function listen(script, step = 100, restartGapMs = 300) {
  const timeline = [];
  let t = 0;
  let i = 0;
  for (const [duration, level] of script) {
    for (let elapsed = 0; elapsed < duration; elapsed += step) {
      timeline.push([t, level === null ? undefined : level + ((i++ % 5) - 2)]);
      t += step;
    }
  }
  const sent = [];
  const discarded = [];
  let room = null;
  let k = 0;
  while (k < timeline.length) {
    const vad = new VoiceActivityDetector({}, room, timeline[k][0]);
    const openedAt = timeline[k][0];
    let event = 'none';
    for (; k < timeline.length; k++) {
      const [now, level] = timeline[k];
      event = vad.push(level, now);
      if (FINAL.has(event)) break;
    }
    if (k >= timeline.length) break;
    const now = timeline[k][0];
    room = vad.roomLevel(now);
    const rec = { event, from: openedAt, to: now, speechFrom: vad.speechStartedAt, speechTo: vad.lastSpeechAt, facts: vad.facts() };
    (event === 'speech_end' || event === 'max_length' ? sent : discarded).push(rec);
    while (k < timeline.length && timeline[k][0] < now + restartGapMs) k++;   // recorder restart
  }
  return { sent, discarded };
}
const names = events => events.map(e => `${e.event}@${e.t}`).join(', ');
const recs = list => list.map(r => `${r.event} ${r.from}-${r.to}`).join(', ');
/** A sent recording that contains the whole question [a, b] (ms). */
const caught = (sent, a, b) => sent.some(r => r.from <= a && r.to >= b);

// 1. Quiet room: 2 s question, then silence.
let ev = run([[800, -60], [2000, -25], [3000, -60]]);
let end = ev.find(e => e.event === 'speech_end');
check(ev[0]?.event === 'speech_start' && end && end.t >= 3900 && end.t <= 4200 && end.lastSpeechAt >= 2600,
  'quiet room: question detected, sent ~1.2 s after the user stops', names(ev));

// 2. Noisy street: noise -35 dB, speech -18 dB (threshold adapts to the room).
ev = run([[800, -35], [2500, -18], [3000, -35]]);
check(ev.some(e => e.event === 'speech_start') && ev.some(e => e.event === 'speech_end'),
  'noisy place: speech still separated from background noise', names(ev));

// 3. Pauses inside a sentence (700 ms) do not cut the question.
ev = run([[800, -60], [1200, -25], [700, -60], [1500, -25], [3000, -60]]);
end = ev.find(e => e.event === 'speech_end');
check(end && end.lastSpeechAt >= 4100, 'a 0.7 s pause mid-sentence does not end the question', names(ev));

// 4. Nobody speaks: the window is renewed after 20 s (silently).
ev = run([[25000, -60]]);
check(ev.length === 1 && ev[0].event === 'no_speech' && ev[0].t >= 20000, 'silence: window renewed after 20 s', names(ev));

// 5. A short click or cough is not a question.
ev = run([[800, -60], [300, -20], [9000, -60]]);
check(!ev.some(e => e.event === 'speech_end'), 'a 0.3 s cough is ignored (nothing sent)', names(ev));

// 6. Cough, then a real question: the question is sent.
ev = run([[800, -60], [300, -20], [1500, -60], [1800, -25], [3000, -60]]);
check(ev.some(e => e.event === 'speech_end'), 'cough then a real question: the question is sent', names(ev));

// 7. Phone gives no levels: fixed 7 s window.
ev = run([[9000, null]]);
check(ev.length === 1 && ev[0].event === 'max_length' && ev[0].t >= 7000 && ev[0].t < 7200,
  'no metering available: recording sent after a fixed 7 s', names(ev));

// 8. A fan switched on (steady sound, no speech): the room level follows it and the
//    recording ends within seconds; it is SENT and the laptop's voice check rejects it.
ev = run([[800, -60], [20000, -42]]);
end = ev.find(e => e.event === 'speech_end');
check(end && end.t <= 10000, 'steady new sound (-42 dB): room level adapts within seconds (laptop decides)', names(ev));
// 8a. A steady sound louder than normal speech's threshold cap (TV/music close by): energy
//     cannot tell it from a voice, so it is SENT at the 15-s stop (Silero on the laptop
//     decides and cuts a question out of it) - never silently discarded (APK #6).
ev = run([[800, -60], [20000, -25]]);
check(ev.some(e => (e.event === 'max_length' || e.event === 'speech_end') && e.t <= 16000),
  'loud steady sound (-25 dB): sent within 15 s, laptop decides (never discarded)', names(ev));

// 8b. A real 15-s question (words with pauses) reaches the safety stop and IS sent.
const long = [[800, -60]];
for (let k = 0; k < 40; k++) long.push([300, -25], [200, -60]);
ev = run(long);
check(ev.some(e => e.event === 'max_length' && e.t >= 15800), 'long question with pauses: safety stop 15 s after it began, sent', names(ev));

// 9. Very quiet room: normal speech above -50 dB.
ev = run([[800, -80], [1500, -45], [3000, -80]]);
check(ev.some(e => e.event === 'speech_end'), 'very quiet room: normal speech above -50 dB detected', names(ev));

// --- Phone bug (2026-11-27): "Listening (hands-free)" shown, question never detected ---

// 10. Loud first moments (earcon tail / echo of the answer), then a quiet room.
ev = run([[400, -12], [1200, -55], [2000, -30], [3000, -55]]);
check(ev.some(e => e.event === 'speech_end'), 'loud start (earcon/echo) does not lock the threshold above speech', names(ev));

// 11. User starts speaking at once (during calibration).
ev = run([[2400, -24], [3000, -58]]);
check(ev.some(e => e.event === 'speech_end'), 'question started immediately is still detected', names(ev));

// 12. Noisy cafe (-38 dB) and a soft voice (-27 dB): threshold capped at -30 dB.
ev = run([[1000, -38], [2000, -27], [3000, -38]]);
check(ev.some(e => e.event === 'speech_end'), 'soft voice in a noisy cafe detected (threshold cap)', names(ev));

// 13. Real Android metering is peaky: syllables with short dips.
const peaky = [[800, -55]];
for (let k = 0; k < 10; k += 1) peaky.push([200, -24], [100, -52]);
peaky.push([3000, -55]);
ev = run(peaky);
check(ev.some(e => e.event === 'speech_start') && ev.some(e => e.event === 'speech_end'),
  'peaky speech (syllables + dips) detected as one question', names(ev));

// 14. Microphone delivers nothing (-160 dB = amplitude 0): restart it.
ev = run([[6000, -160]]);
check(ev.length === 1 && ev[0].event === 'mic_stalled' && ev[0].t >= 2500 && ev[0].t < 2700,
  'microphone giving only -160 dB -> mic_stalled after 2.5 s', names(ev));

// 15. Background noise alone never becomes a question.
ev = run([[10000, -40]]);
check(!ev.some(e => e.event === 'speech_start'), 'steady background noise (-40 dB) is not speech', names(ev));

// --- APK #6 phone test (diagnostics): questions lost after long silences ---

// 16. THE confirmed failure: quiet first readings (-62 dB) calibrate the threshold, the room
//     then sits at -46 dB. Old code: threshold -50 frozen, the whole window "voiced", the
//     question at 12 s discarded with it as steady_noise. Now the question is sent.
let r = listen([[700, -62], [11300, -46], [2000, -24], [8000, -46]]);
check(caught(r.sent, 12000, 14000), 'low calibration + louder room: question at 12 s still sent', `sent: ${recs(r.sent)}`);

// 17. Isolated 0 dB metering glitches in a quiet room are not speech.
const glitchy = [[800, -58]];
for (let k = 0; k < 12; k++) glitchy.push([100, 0], [1500, -58]);
ev = run(glitchy);
check(!ev.some(e => e.event === 'speech_start'), 'isolated 0 dB readings (metering glitches) ignored', names(ev));

// 18. Question begun 12 s into a window is not cut 3 s later.
ev = run([[12000, -60], [5000, -25], [3000, -60]]);
end = ev.find(e => e.event === 'speech_end');
check(end && end.lastSpeechAt >= 16800 && !ev.some(e => e.event === 'max_length'),
  'question starting at 12 s: whole question kept (limit counts from the speech start)', names(ev));

// 19. Question beginning just before the window renewal is not cut in two.
ev = run([[19900, -60], [2000, -25], [3000, -60]]);
end = ev.find(e => e.event === 'speech_end');
check(end && !ev.some(e => e.event === 'no_speech'), 'question starting at 19.9 s: not cut by the window renewal', names(ev));

// 20. One minute of silence (3 windows), then a short quiet question (0.6 s at -38 dB).
r = listen([[60000, -60], [600, -38], [3000, -60]]);
check(caught(r.sent, 60000, 60600) && r.sent.length === 1,
  'after 60 s of silence a short quiet question is sent (and nothing else)', `sent: ${recs(r.sent)}; renewed ${r.discarded.length}x`);

// 21. Question mixed with a steady fan (-40 dB): sent, not discarded.
const fan = [[6000, -40]];
for (let k = 0; k < 8; k++) fan.push([250, -22], [150, -40]);
fan.push([5000, -40]);
r = listen(fan);
check(caught(r.sent, 6000, 9200), 'question over a steady fan noise is sent', `sent: ${recs(r.sent)}`);

// 22. The room gets louder during a long silence (AGC / a door opens): the question still counts.
r = listen([[20000, -60], [20000, -44], [2000, -22], [4000, -44]]);
check(caught(r.sent, 40000, 42000), 'room 16 dB louder after a long silence: question still sent', `sent: ${recs(r.sent)}`);

// 23. The microphone delivers nothing (-160) right after a question: the question still ends.
ev = run([[800, -60], [1800, -25], [4000, -160]]);
end = ev.find(e => e.event === 'speech_end');
check(end && end.t <= 4200, 'mic dropout (-160) after a question: the question is still sent', names(ev));

// --- APK #7 phone test (kitchen, 19:00-19:26): 17/34 recordings ran to the 15-s limit ---
// Room floor -32 dB (phone facts), threshold at its -30 cap: room noise "was speech". Readings
// below follow that room: 10th percentile -32, peaks up to -23 (a fan / hood / dishes).
const KITCHEN = [-32, -28, -25, -30, -27, -23, -29, -31, -26, -28];
function kitchen(ms, extra = []) {          // [[atMs, durationMs, levelDb]] spoken on top
  const out = [];
  for (let t = 0; t < ms; t += 100) {
    const voice = extra.find(([at, d]) => t >= at && t < at + d);
    out.push([t, voice ? voice[2] + ((t / 100) % 3) - 1 : KITCHEN[(t / 100) % KITCHEN.length]]);
  }
  return out;
}
function listenTimeline(timeline, restartGapMs = 300) {
  const sent = [];
  let room = null;
  let k = 0;
  while (k < timeline.length) {
    const vad = new VoiceActivityDetector({}, room, timeline[k][0]);
    const openedAt = timeline[k][0];
    let event = 'none';
    for (; k < timeline.length; k++) {
      event = vad.push(timeline[k][1], timeline[k][0]);
      if (FINAL.has(event)) break;
    }
    if (k >= timeline.length) break;
    const now = timeline[k][0];
    room = vad.roomLevel(now);
    if (event === 'speech_end' || event === 'max_length') sent.push({ event, from: openedAt, to: now, facts: vad.facts() });
    while (k < timeline.length && timeline[k][0] < now + restartGapMs) k++;
  }
  return sent;
}

// 24. A 2-s question in the kitchen, 20 s after listening started: sent within ~2 s of its end.
let sent = listenTimeline(kitchen(40000, [[20000, 2000, -12]]));
let q = sent.find(r => r.from <= 20000 && r.to >= 22000);
check(q && q.event === 'speech_end' && q.to - 22000 <= 2200,
  'kitchen (-32 dB room): question sent ~1.5 s after it ends, not at the 15-s limit',
  sent.map(r => `${r.event} ${r.from}-${r.to}`).join(', '));

// 25. Question right at the start of a fresh window (no room level carried over yet).
sent = listenTimeline(kitchen(20000, [[600, 2500, -14]]));
q = sent.find(r => r.from <= 600 && r.to >= 3100);
check(q && q.to <= 9000, 'kitchen, question at the window start: sent within seconds',
  sent.map(r => `${r.event} ${r.from}-${r.to}`).join(', '));

// 26. A softer voice in the kitchen (about 10 dB above the room) is still a question.
sent = listenTimeline(kitchen(40000, [[18000, 2500, -21]]));
q = sent.find(r => r.from <= 18000 && r.to >= 20500);
check(q && q.to - 20500 <= 2500, 'kitchen, soft voice (-21 dB): question sent at its end',
  sent.map(r => `${r.event} ${r.from}-${r.to}`).join(', '));

// 27. Kitchen noise alone: never cut into "questions" (only the 15-s safety send, Silero rejects it).
// Known limit: the FIRST window of a fresh start (no room level yet) may send one ~4.6-s
// recording of noise when the room level becomes trusted; Silero rejects it (no answer).
sent = listenTimeline(kitchen(45000));
check(sent.slice(1).every(r => r.event === 'max_length' && r.to - r.from >= 14000) && sent.length <= 3,
  'kitchen noise alone: after the first window, no short "question" recordings (noise peaks are not speech)',
  sent.map(r => `${r.event} ${r.from}-${r.to}`).join(', ') || 'nothing sent');

// 28. Two questions 11 s apart (the APK #7 19:13 recording held both): two separate recordings.
sent = listenTimeline(kitchen(40000, [[16000, 1500, -12], [27500, 1500, -12]]));
check(sent.filter(r => r.event === 'speech_end' && ((r.from <= 16000 && r.to >= 17500 && r.to < 27500) ||
  (r.from <= 27500 && r.to >= 29000))).length === 2,
  'two questions 11 s apart: answered separately (the user does not have to repeat)',
  sent.map(r => `${r.event} ${r.from}-${r.to}`).join(', '));

// 29. Facts carry the level distribution (next phone test: the real room levels).
check(Array.isArray(sent[0]?.facts.levels_p10_p50_p90) && sent[0].facts.levels_p10_p50_p90.length === 3
  && typeof sent[0].facts.voice_db === 'number', 'recording facts include level percentiles and the voice level',
  JSON.stringify(sent[0]?.facts.levels_p10_p50_p90));

fs.rmSync(OUT, { recursive: true, force: true });
console.log(`\n${passed}/${passed + failed} voice-activity scenarios passed`);
process.exit(failed ? 1 : 0);
