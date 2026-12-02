/*
 * Automated tests for mobile/Services/speechPlayer.ts (no phone needed).
 *
 * Compiles the REAL speechPlayer.ts / ttsService.ts / config.ts with
 * TypeScript, replaces the native modules (expo-audio, expo/fetch,
 * expo-file-system) with simulations, and runs every scenario:
 *
 *   node tests/speechPlayer.harness.cjs        (from the mobile folder)
 */

const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const Module = require('node:module');

const MOBILE = path.resolve(__dirname, '..');
const OUT = fs.mkdtempSync(path.join(os.tmpdir(), 'wv-speech-test-'));

// ---------- 1. compile the real sources ----------
try {
  execFileSync(
    process.execPath,
    [
      path.join(MOBILE, 'node_modules', 'typescript', 'bin', 'tsc'),
      '--ignoreConfig',
      '--outDir', OUT, '--module', 'commonjs', '--target', 'es2020',
      '--moduleResolution', 'node', '--skipLibCheck', '--esModuleInterop',
      '--noEmitOnError', 'false',
      path.join(MOBILE, 'Services', 'speechPlayer.ts'),
    ],
    { stdio: 'pipe' }
  );
} catch (error) {
  // Type errors from missing React Native typings are expected
  // here (the real typecheck is `npx tsc --noEmit`); only fail if
  // no JavaScript was produced.
  if (!fs.existsSync(path.join(OUT, 'speechPlayer.js'))) {
    console.error(String(error.stdout || error));
    process.exit(2);
  }
}

// ---------- 2. simulated native world ----------
const world = {
  status: null,          // (n) => status object | 'NETWORK' | 404
  players: [],
  player: null,          // scenario behaviour for players
  statusCalls: 0,
};

class FakePlayer {
  constructor(source) {
    this.source = source;
    this.listeners = [];
    this.position = 0;
    this.removed = false;
    this.playing = false;
    this.seeks = [];
    this.timer = null;
    this.state = 'loading';
    world.players.push(this);
  }
  get currentTime() { return this.position; }
  get currentStatus() {
    return { currentTime: this.position, playbackState: this.state === 'paused' ? 'ready' : this.state,
             playing: this.playing && this.state === 'ready', isBuffering: this.state === 'buffering' };
  }
  addListener(_event, cb) {
    this.listeners.push(cb);
    return { remove: () => { this.listeners = this.listeners.filter((l) => l !== cb); } };
  }
  emit(status) {
    for (const l of [...this.listeners]) l({
      playing: true, isBuffering: false, didJustFinish: false, isLoaded: true,
      playbackState: 'ready', currentTime: this.position, ...status,
    });
  }
  async seekTo(t) { this.position = t; this.seeks.push(t); }
  play() {
    if (this.removed) return;
    if (this.playing) return;            // ExoPlayer: play() on a playing player changes nothing
    this.playCalls = (this.playCalls || 0) + 1;
    this.playing = true;
    const behaviour = world.player;
    const step = 0.05;
    this.timer = setInterval(() => {
      if (this.removed) return clearInterval(this.timer);
      const index = world.players.indexOf(this);
      const action = behaviour(this.position, index);
      if (action === 'error') { clearInterval(this.timer); return this.emit({ error: 'network' }); }
      if (action === 'buffer') {
        // Real expo-audio: ONE status when buffering starts, then nothing (no periodic updates).
        const first = this.state !== 'buffering';
        this.state = 'buffering';
        return first ? this.emit({ isBuffering: true, playbackState: 'buffering' }) : undefined;
      }
      this.state = 'ready';
      this.position = +(this.position + step).toFixed(3);
      if (world.endEvent === 'runon' && this.position >= world.duration) {
        // APK #6 job 879fed: live stream, the position runs on with the clock past the audio.
        return this.emit({});
      }
      if (this.position >= (world.playerEnd ?? world.duration)) {
        clearInterval(this.timer);
        // APK #4/#5 "Stop Speaking" stuck: the one-shot didJustFinish never reached JS.
        if (world.endEvent === 'none') return undefined;
        if (world.endEvent === 'buffering') {
          this.state = 'buffering';
          return this.emit({ isBuffering: true, playbackState: 'buffering' });
        }
        this.state = 'ended';
        return this.emit({ didJustFinish: true, playing: false, playbackState: 'ended' });
      }
      this.emit({});
    }, 10);   // 10 ms real time = 50 ms of audio (5x speed)
  }
  // ExoPlayer pause (expo-audio AudioModule.kt "pause" -> player.ref.pause()): the media item,
  // buffer and position are KEPT, the position stops advancing and no periodic status arrives;
  // play() continues from the same position. (The old fake only cleared a flag and kept
  // advancing the position, which no real player does.)
  pause() {
    this.playing = false;
    clearInterval(this.timer);
    if (this.state !== 'ended') this.state = 'paused';
  }
  remove() { this.removed = true; this.playing = false; clearInterval(this.timer); }
}

const mocks = {
  'expo-audio': {
    createAudioPlayer: (source) => new FakePlayer(source),
    setAudioModeAsync: async () => {},
  },
  'expo/fetch': {
    fetch: async (url, options) => {
      world.statusCalls += 1;
      const s = world.status(world.statusCalls);
      if (s === 'HANG') {
        return new Promise((_, reject) => {
          options?.signal?.addEventListener?.('abort', () => reject(new Error('aborted')));
        });
      }
      if (s === 'NETWORK') throw new Error('Network request failed');
      if (s === 404) return { ok: false, status: 404, json: async () => ({}) };
      return { ok: true, status: 200, json: async () => s };
    },
  },
  'expo-file-system': {
    File: class { constructor() { this.exists = true; this.size = 1; } delete() {} },
    Paths: { cache: '/tmp' },
  },
};

const originalLoad = Module._load;
Module._load = function (request, parent, isMain) {
  if (mocks[request]) return mocks[request];
  return originalLoad.call(this, request, parent, isMain);
};

const { ContinuousSpeech } = require(path.join(OUT, 'speechPlayer.js'));

// ---------- 3. helpers ----------
const job = { id: 'j', audioUrl: 'http://x/tts/jobs/j/audio', statusUrl: 'http://x/tts/jobs/j' };

const statusDone = (audio = 4) => ({
  done: true, ready_to_start: true, error: null, audio_seconds: audio,
  provider: 'test', model: null,
});
const statusPreparing = () => ({
  done: false, ready_to_start: false, error: null, audio_seconds: 0, provider: 'test',
});

function run(name, setup, check, timeoutMs = 20000) {
  return new Promise((resolve) => {
    world.players = [];
    world.statusCalls = 0;
    world.duration = 4;
    world.playerEnd = null;
    world.endEvent = 'normal';
    setup();
    const phases = [];
    let finished = null;
    let failed = null;
    const diags = [];
    const speech = new ContinuousSpeech(job, {
      onDiag: (event, data) => diags.push({ event, ...data }),
      onPhase: (p) => phases.push(p),
      onFinished: (m) => { finished = m; },
      onError: (e, heard) => { failed = { e, heard }; },
    });
    const originalWarn = console.warn;
    const originalLog = console.log;
    console.warn = () => {};
    console.log = () => {};
    const done = (ok, detail) => {
      clearInterval(poll);
      console.warn = originalWarn;
      console.log = originalLog;
      speech.stop();
      resolve({ name, ok, detail });
    };
    const startedAt = Date.now();
    const poll = setInterval(() => {
      const verdict = check({ finished, failed, phases, speech, diags, elapsed: Date.now() - startedAt });
      if (verdict === true) done(true, '');
      else if (typeof verdict === 'string') done(false, verdict);
      else if (Date.now() - startedAt > timeoutMs) done(false, 'timeout');
    }, 50);
    speech.start();
  });
}

// ---------- 4. scenarios ----------
// APK #10 S3: the laptop's voice failed (internet cut) at 104 of ~114 s; the cut audio ended
// like a normal answer. Status of such a job: done, error, audio > 0, incomplete.
const statusCut = (audio = 3, flag = true) => ({
  done: true, ready_to_start: true, error: { status: 504, message: 'Azure speech timed out.' },
  audio_seconds: audio, provider: 'azure', model: null, ...(flag ? { incomplete: true } : {}),
});
const statusLive = (audio = 2) => ({
  done: false, ready_to_start: true, error: null, audio_seconds: audio, provider: 'azure', model: null,
});
const endOf = (diags) => diags.find((d) => d.event === 'end');

const scenarios = [
  () => run('voice failed mid-answer: the cut audio plays to its end, reported INCOMPLETE (not a clean finish)',
    () => {
      world.duration = 12;                     // 2.4 s real: the 1.5-s status poll sees the cut mid-playback
      world.status = (n) => (n === 1 ? statusLive() : statusCut(12));
      world.player = () => 'play';
    },
    ({ finished, failed, diags }) => {
      if (failed) return `failed: ${failed.e.message}`;
      if (!finished) return null;
      if (world.statusCalls !== 2) return `status calls=${world.statusCalls} (cut must be known before the end)`;
      const end = endOf(diags);
      if (finished.incomplete !== true) return `metrics.incomplete=${finished.incomplete}`;
      if (!end || end.incomplete !== true || end.error_status !== 504) return `end diag ${JSON.stringify(end)}`;
      if (world.players.length !== 1) return `players=${world.players.length}`;
      return true;
    }),

  () => run('older laptop without the flag: done + error + audio is still incomplete',
    () => {
      world.duration = 12;
      world.status = (n) => (n === 1 ? statusLive() : statusCut(12, false));
      world.player = () => 'play';
    },
    ({ finished, failed }) => {
      if (failed) return `failed: ${failed.e.message}`;
      if (!finished) return null;
      return finished.incomplete === true ? true : `metrics.incomplete=${finished.incomplete}`;
    }),

  () => run('end reached BEFORE the final status was polled: one last status check -> incomplete',
    () => {
      world.duration = 4;                      // 0.8 s real time: ends before the 1.5 s status poll
      world.status = (n) => (n === 1 ? statusLive(4) : statusCut(4));
      world.player = () => 'play';
    },
    ({ finished, failed, diags }) => {
      if (failed) return `failed: ${failed.e.message}`;
      if (!finished) return null;
      if (world.statusCalls !== 2) return `status calls=${world.statusCalls} (expected the one final check)`;
      return finished.incomplete === true && endOf(diags)?.done === true
        ? true : `incomplete=${finished.incomplete} end=${JSON.stringify(endOf(diags))}`;
    }),

  () => run('same timing, normal answer: the final check finds it complete (not incomplete)',
    () => {
      world.duration = 4;
      world.status = (n) => (n === 1 ? statusLive(4) : statusDone(4));
      world.player = () => 'play';
    },
    ({ finished, failed, diags }) => {
      if (failed) return `failed: ${failed.e.message}`;
      if (!finished) return null;
      return finished.incomplete === false && endOf(diags)?.incomplete === false
        ? true : `incomplete=${finished.incomplete}`;
    }),

  () => run('normal answer: one player, created only when ready, 0 interruptions',
    () => {
      world.status = (n) => (n < 3 ? statusPreparing() : statusDone());
      world.player = () => 'play';
    },
    ({ finished, failed }) => {
      if (failed) return `failed: ${failed.e.message}`;
      if (!finished) return null;
      if (world.players.length !== 1) return `players=${world.players.length}`;
      if (finished.stalls !== 0) return `stalls=${finished.stalls}`;
      return true;
    }),

  () => run('quota error before audio: fails cleanly, NO player created (no retries)',
    () => {
      world.status = () => ({ ...statusPreparing(), done: true,
        error: { status: 429, message: 'Natural voice quota reached.' } });
      world.player = () => 'play';
    },
    ({ failed, finished }) => {
      if (finished) return 'should not finish';
      if (!failed) return null;
      if (failed.e.status !== 429) return `status=${failed.e.status}`;
      if (world.players.length !== 0) return `players=${world.players.length}`;
      return true;
    }),

  () => run('network blip while preparing: keeps waiting, then plays (not a false 404)',
    () => {
      world.status = (n) => (n <= 2 ? statusPreparing() : n <= 5 ? 'NETWORK' : statusDone());
      world.player = () => 'play';
    },
    ({ finished, failed }) => {
      if (failed) return `failed: ${failed.e.message}`;
      return finished ? true : null;
    }),

  () => run('network drop mid-answer: resumes at last position, single active player',
    () => {
      world.status = (n) => (n <= 2 ? statusDone() : n <= 6 ? 'NETWORK' : statusDone());
      // First player errors at 2.0 s; the replacement plays normally.
      world.player = (position, index) => (index === 0 && position >= 2.0 ? 'error' : 'play');
    },
    ({ finished, failed }) => {
      if (failed) return `failed: ${failed.e.message}`;
      if (!finished) return null;
      if (world.players.length !== 2) return `players=${world.players.length}`;
      const seek = world.players[1].seeks[0];
      if (!(seek > 1.5 && seek < 2.0)) return `resume seek=${seek}`;
      const active = world.players.filter((p) => !p.removed).length;
      if (active > 1) return `active players=${active}`;
      return true;
    }),

  () => run('inaudible buffering report at the very end: NOT counted as interruption',
    () => {
      // 0.5 s "buffering" report 0.15 s before the end (longer
      // than the 300 ms threshold, so the near-end rule is tested).
      let until = null;
      world.status = () => statusDone(4);
      world.player = (position) => {
        if (position >= 3.85 && until === null) until = Date.now() + 500;
        if (until && Date.now() < until) return 'buffer';
        return 'play';
      };
    },
    ({ finished }) => (finished ? (finished.stalls === 0 ? true : `stalls=${finished.stalls}`) : null)),

  () => run('real stall mid-answer (position frozen 0.6 s): counted exactly once',
    () => {
      let frozenUntil = null;
      world.status = () => statusDone(4);
      world.player = (position) => {
        if (position >= 1.5 && frozenUntil === null) frozenUntil = Date.now() + 600;
        if (frozenUntil && Date.now() < frozenUntil) return 'buffer';
        return 'play';
      };
    },
    ({ finished }) => (finished ? (finished.stalls === 1 ? true : `stalls=${finished.stalls}`) : null)),

  () => run('stop during playback: player removed, nothing restarts',
    () => {
      world.status = () => statusDone(4);
      world.player = () => 'play';
    },
    ({ speech, elapsed, finished }) => {
      if (elapsed > 400 && !speech._stoppedByTest) {
        speech.stop();
        speech._stoppedByTest = Date.now();
      }
      if (speech._stoppedByTest && Date.now() - speech._stoppedByTest > 1500) {
        if (finished) return 'finished after stop';
        if (world.players.some((p) => !p.removed)) return 'player still active';
        return true;
      }
      return null;
    }),

  () => run('APK #4: end reached but NO didJustFinish (stream left buffering) -> still finishes',
    () => {
      world.status = () => statusDone(4);
      world.player = () => 'play';
      world.endEvent = 'buffering';
    },
    ({ finished, failed, elapsed }) => {
      if (failed) return `failed: ${failed.e.message}`;
      if (finished) return elapsed < 4000 ? true : `too late (${elapsed} ms)`;
      return null;
    }, 8000),

  () => run('APK #4: player goes silent at the end (no event at all) -> still finishes',
    () => {
      world.status = () => statusDone(4);
      world.player = () => 'play';
      world.endEvent = 'none';
    },
    ({ finished, failed }) => {
      if (failed) return `failed: ${failed.e.message}`;
      return finished ? true : null;
    }, 12000),

  () => run('long network stall mid-answer is NOT taken for the end',
    () => {
      world.status = () => statusDone(4);
      const stallUntil = Date.now() + 9000;      // > audio length + backstop margin
      world.player = (position) => (position >= 1.0 && Date.now() < stallUntil ? 'buffer' : 'play');
      world.endEvent = 'normal';
    },
    ({ finished, failed, speech }) => {
      if (failed) return `failed: ${failed.e.message}`;
      if (!finished) return null;
      const last = world.players[world.players.length - 1];
      return last.position >= 3.9 ? true : `finished early at ${last.position} s`;
    }, 25000),

  // ---------- APK #5 physical test: "Stop Speaking" stuck again (confirmed code paths) ----------
  () => run('APK #5: end reached BEFORE the job is reported done, player left buffering -> finishes',
    () => {
      // Server marks the audio complete only after the player has caught up (log: stream start
      // 2.8 s + 12.71 s audio, job done at 15.7 s). Old code: "stall" counted, never ended,
      // the backstop moved away with it.
      const t0 = Date.now();
      world.status = () => (Date.now() - t0 < 1300 ? { ...statusDone(4), done: false } : statusDone(4));
      world.player = () => 'play';
      world.endEvent = 'buffering';
    },
    ({ finished, failed, elapsed, diags }) => {
      if (failed) return `failed: ${failed.e.message}`;
      if (!finished) return null;
      if (finished.stalls !== 0) return `end counted as interruption (stalls=${finished.stalls})`;
      if (!diags.some((d) => d.event === 'end')) return 'no end diagnostic';
      return elapsed < 6000 ? true : `too late (${elapsed} ms)`;
    }, 12000),

  () => run('APK #5: a status request HANGS forever after the start -> still finishes',
    () => {
      // First answers normal (not done yet), then every request hangs: before the fix the
      // polling chain stopped at the first hang and the player never learned "done".
      world.status = (n) => (n <= 2 ? { ...statusDone(4), done: false } : n === 3 ? 'HANG' : statusDone(4));
      world.player = () => 'play';
      world.endEvent = 'none';
    },
    ({ finished, failed, elapsed }) => {
      if (failed) return `failed: ${failed.e.message}`;
      if (!finished) return null;
      return elapsed < 12000 ? true : `too late (${elapsed} ms)`;
    }, 20000),

  () => run('APK #5: server unreachable after the start, no end event -> ends (no_status), never stuck',
    () => {
      world.status = (n) => (n <= 2 ? { ...statusDone(4), done: false } : 'NETWORK');
      world.player = () => 'play';
      world.endEvent = 'none';
    },
    ({ finished, failed, diags }) => {
      if (failed) return `failed: ${failed.e.message}`;
      if (!finished) return null;
      const end = diags.find((d) => d.event === 'end');
      return end && end.how === 'no_status' ? true : `ended by ${end && end.how}`;
    }, 25000),

  // ---------- APK #6 physical test (job 879fed: position 44.35 s of 8.68 s audio, ended only after backgrounding) ----------
  () => run('APK #6: position keeps advancing PAST the complete audio, no end event -> finishes right after the end',
    () => {
      world.status = () => statusDone(4);
      world.player = () => 'play';
      world.endEvent = 'runon';
    },
    ({ finished, failed, diags, elapsed }) => {
      if (failed) return `failed: ${failed.e.message}`;
      if (!finished) return null;
      const end = diags.find((d) => d.event === 'end');
      if (!end || end.how !== 'past_end') return `ended by ${end && end.how}`;
      // Harness plays at 5x: one 400-ms end check = 2 s of audio (phone: ~0.65 s after the end).
      if (end.position > 4 + 0.25 + 2.0) return `ended late at ${end.position} s of 4 s`;
      return elapsed < 2000 ? true : `too late (${elapsed} ms)`;
    }, 12000),

  () => run('APK #6: run-on stream while the job is still generating -> NOT ended until the audio is complete',
    () => {
      const t0 = Date.now();
      // Server still generating for 1.5 s (player has played what exists); then complete at 4 s.
      world.status = () => (Date.now() - t0 < 1500 ? { ...statusDone(4), done: false, audio_seconds: 2 } : statusDone(4));
      world.player = () => 'play';
      world.endEvent = 'normal';
    },
    ({ finished, failed, diags }) => {
      if (failed) return `failed: ${failed.e.message}`;
      if (!finished) return null;
      const end = diags.find((d) => d.event === 'end');
      return end && end.position >= 3.9 ? true : `ended early at ${end && end.position} s (${end && end.how})`;
    }, 12000),

  () => run('player reports a position ~1.5 s short of the audio length at the end -> stuck rule, new player, finishes',
    () => {
      world.status = () => statusDone(4);
      world.playerEnd = 2.5;          // first player freezes at 2.5 s of 4 s
      world.player = () => 'play';
      world.endEvent = 'none';
    },
    ({ finished, failed, diags }) => {
      if (failed) return `failed: ${failed.e.message}`;
      if (!finished) return null;
      if (world.playerEnd !== null) world.playerEnd = null;
      return diags.some((d) => d.event === 'stuck_player') ? true : 'no stuck-player recovery';
    }, 25000),

  // ---------- Option D (hands-free test 30 Nov: a warning destroyed an 84-s reading) ----------
  // A warning must PAUSE the answer in place and the answer must RESUME at the same position.
  () => run('PAUSE mid-answer: position frozen, no end/stuck rule while paused (9 s), resume in place, ends once',
    () => {
      world.status = () => statusDone(8);
      world.duration = 8;
      world.player = () => 'play';
    },
    ({ finished, failed, speech, diags }) => {
      if (failed) return `failed: ${failed.e.message}`;
      const p = world.players[0];
      if (!speech._t && p && p.position >= 2.0) {
        speech._at = speech.pause();
        speech._t = Date.now();
        speech._frozen = p.position;
      }
      if (speech._t && !speech._resumed) {
        if (finished) return 'finished while paused';
        if (diags.some((d) => d.event === 'stuck_player' || d.event === 'end')) return 'end/stuck rule fired while paused';
        if (p.position !== speech._frozen) return `position moved while paused (${speech._frozen} -> ${p.position})`;
        if (Date.now() - speech._t > 9000) { speech._resumed = true; speech.resume(); }
        return null;
      }
      if (!finished) return null;
      if (world.players.length !== 1) return `players=${world.players.length} (answer was recreated)`;
      if (p.seeks.length) return `seeked ${p.seeks} (should resume in place)`;
      const paused = diags.find((d) => d.event === 'paused');
      const resumed = diags.find((d) => d.event === 'resumed');
      if (!paused || !resumed) return 'missing paused/resumed diagnostics';
      if (Math.abs(paused.position - resumed.position) > 0.1) return `resume moved ${paused.position} -> ${resumed.position}`;
      if (Math.abs(speech._at - paused.position) > 0.01) return `pause() returned ${speech._at}`;
      const end = diags.find((d) => d.event === 'end');
      if (!end || end.position < 7.9) return `ended early (${end && end.position})`;
      return diags.filter((d) => d.event === 'end').length === 1 ? true : 'ended twice';
    }, 30000),

  () => run('PAUSE before the first sound: no player created while paused, starts from 0 after resume',
    () => {
      const t0 = Date.now();
      world.status = () => (Date.now() - t0 < 600 ? statusPreparing() : statusDone(4));
      world.player = () => 'play';
    },
    ({ finished, failed, speech, elapsed }) => {
      if (failed) return `failed: ${failed.e.message}`;
      if (!speech._t) { speech.pause(); speech._t = Date.now(); return null; }
      if (!speech._resumed) {
        if (world.players.length) return 'player created while paused';
        if (elapsed > 2000) { speech._resumed = true; speech.resume(); }
        return null;
      }
      if (!finished) return null;
      return world.players.length === 1 && world.players[0].seeks.length === 0 ? true
        : `players=${world.players.length} seeks=${world.players[0] && world.players[0].seeks}`;
    }),

  () => run('NETWORK ERROR while paused: recovery stays silent until resume, then continues at pos-0.3 on ONE player',
    () => {
      world.status = () => statusDone(8);
      world.duration = 8;
      world.player = () => 'play';
    },
    ({ finished, failed, speech, diags }) => {
      if (failed) return `failed: ${failed.e.message}`;
      const p0 = world.players[0];
      if (!speech._t && p0 && p0.position >= 2.0) {
        speech.pause(); speech._t = Date.now(); speech._pos = p0.position;
        p0.emit({ error: 'network', playing: false });        // the paused stream's connection dies
        return null;
      }
      if (speech._t && !speech._resumed) {
        if (world.players.some((p) => p.playing)) return 'a player is PLAYING while the answer is paused';
        if (Date.now() - speech._t > 2500) { speech._resumed = true; speech.resume(); }
        return null;
      }
      if (!finished) return null;
      const last = world.players[world.players.length - 1];
      const seek = last.seeks[0];
      if (!(seek >= speech._pos - 0.35 && seek <= speech._pos)) return `resume seek=${seek} for pause at ${speech._pos}`;
      if (world.players.filter((p) => !p.removed).length > 1) return 'two players alive';
      return diags.some((d) => d.event === 'recover') ? true : 'no recover diagnostic';
    }, 25000),

  () => run('STOP while paused: player removed, no finish/error callback, nothing plays again',
    () => {
      world.status = () => statusDone(8);
      world.duration = 8;
      world.player = () => 'play';
    },
    ({ finished, failed, speech }) => {
      const p = world.players[0];
      if (!speech._t && p && p.position >= 1.0) { speech.pause(); speech._t = Date.now(); return null; }
      if (speech._t && !speech._stopped && Date.now() - speech._t > 300) { speech.stop(); speech._stopped = Date.now(); speech.resume(); }
      if (speech._stopped && Date.now() - speech._stopped > 1500) {
        if (finished || failed) return 'callback after stop';
        if (world.players.some((x) => !x.removed || x.playing)) return 'player still alive';
        return true;
      }
      return null;
    }),

  () => run('LONG PAUSE (23.5 s, beyond the 4 s + 20 s ceiling) is not playing time: a later 2.5-s buffering does not trigger the ceiling end',
    () => {
      world.status = () => statusDone(4);
      world.player = (position) => {
        if (world._bufferFrom && Date.now() < world._bufferFrom + 2500) return 'buffer';
        return 'play';
      };
    },
    ({ finished, failed, speech, diags }) => {
      if (failed) return `failed: ${failed.e.message}`;
      const p = world.players[0];
      if (!speech._t && p && p.position >= 1.0) { speech.pause(); speech._t = Date.now(); return null; }
      if (speech._t && !speech._resumed) {
        if (Date.now() - speech._t > 23500) { speech._resumed = true; speech.resume(); world._bufferFrom = Date.now() + 100; }
        return null;
      }
      if (!finished) return null;
      world._bufferFrom = null;
      const end = diags.find((d) => d.event === 'end');
      return end && end.how !== 'ceiling' && end.position >= 3.9 ? true : `ended by ${end && end.how} at ${end && end.position}`;
    }, 40000),
];

(async () => {
  let failures = 0;
  for (const scenario of scenarios) {
    const result = await scenario();
    if (!result.ok) failures += 1;
    console.log(`${result.ok ? 'PASS' : 'FAIL'}  ${result.name}${result.detail ? '  -> ' + result.detail : ''}`);
  }
  console.log(`\n${scenarios.length - failures}/${scenarios.length} scenarios passed`);
  fs.rmSync(OUT, { recursive: true, force: true });
  process.exit(failures ? 1 : 0);
})();
