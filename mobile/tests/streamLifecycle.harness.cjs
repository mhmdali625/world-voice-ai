/*
 * Regression for the APK #3 camera reconnection loop (Samsung):
 * hands-free re-armed the microphone -> permission request -> Android permission
 * activity -> AppState background/active -> camera released and restarted -> loop.
 * Compiles the REAL modules (micPermission.ts, streamLifecycle.ts) and replays it.
 *
 *   node tests/streamLifecycle.harness.cjs        (from the mobile folder)
 */

const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const MOBILE = path.resolve(__dirname, '..');
const OUT = fs.mkdtempSync(path.join(os.tmpdir(), 'wv-lifecycle-test-'));
execFileSync(process.execPath, [
  path.join(MOBILE, 'node_modules', 'typescript', 'bin', 'tsc'),
  '--ignoreConfig', '--outDir', OUT, '--module', 'commonjs', '--target', 'es2020', '--skipLibCheck',
  path.join(MOBILE, 'Services', 'micPermission.ts'), path.join(MOBILE, 'Services', 'streamLifecycle.ts'),
], { stdio: 'pipe' });
const { ensureMicPermission, resetMicPermissionCache } = require(path.join(OUT, 'micPermission.js'));
const { AppLifecycle, decideStall, RecoveryLock, BACKGROUND_GRACE_MS, withTimeout, supervisorDelayMs } = require(path.join(OUT, 'streamLifecycle.js'));

let passed = 0;
let failed = 0;
function check(ok, name, detail = '') {
  if (ok) passed += 1; else failed += 1;
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}${detail ? `  -> ${detail}` : ''}`);
}

// Virtual clock: timers run when the test advances time.
function clock() {
  let now = 0;
  let queue = [];
  return {
    timers: {
      set: (fn, ms) => { const h = { at: now + ms, fn }; queue.push(h); return h; },
      clear: h => { queue = queue.filter(x => x !== h); },
      now: () => now,
    },
    // Android in the background: wall time passes, JavaScript timers do NOT run.
    frozen(ms) { now += ms; },
    advance(ms) {
      const end = now + ms;
      for (;;) {
        queue.sort((a, b) => a.at - b.at);
        const next = queue[0];
        if (!next || next.at > end) break;
        queue.shift();
        now = next.at;
        next.fn();
      }
      now = end;
    },
  };
}

// The phone: camera + connection state, counting what the lifecycle does to it.
function phone() {
  return { cameraOn: true, wanted: true, releases: 0, restarts: 0, black: 0 };
}
function actionsFor(p) {
  return {
    release: () => { p.releases += 1; p.cameraOn = false; p.black += 1; },
    restart: () => { p.restarts += 1; p.cameraOn = true; },
    streamingWanted: () => p.wanted,
    cameraLive: () => p.cameraOn,
  };
}

// Android: requestPermissions() on an already granted permission pauses the activity ~300 ms.
function androidPermissionApi(onPause, onResume, c, counter) {
  return {
    get: async () => ({ granted: true }),
    request: async () => {
      counter.requests += 1;
      onPause();
      c.advance(300);
      onResume();
      return { granted: true };
    },
  };
}

(async () => {
  // 1. The phone bug, replayed with the OLD APK #3 behaviour (request every re-arm + immediate stop).
  {
    const c = clock();
    const p = phone();
    const counter = { requests: 0 };
    const oldHandler = state => {                 // APK #3: background -> stop at once, active -> restart
      if (state === 'background') { p.releases += 1; p.black += 1; p.cameraOn = false; }
      if (state === 'active') { p.restarts += 1; p.cameraOn = true; }
    };
    const api = androidPermissionApi(() => oldHandler('background'), () => oldHandler('active'), c, counter);
    for (let i = 0; i < 6; i += 1) { await api.request(); c.advance(8000); }   // 6 hands-free re-arms
    check(p.releases === 6 && p.black === 6,
      'replay of APK #3: every hands-free re-arm blacked out and restarted the camera (bug reproduced)',
      `${p.releases} releases, ${p.restarts} restarts in 6 re-arms`);
  }

  // 2. FIX (root cause): permission already granted -> checked, never requested -> no pause at all.
  {
    resetMicPermissionCache();
    const c = clock();
    const p = phone();
    const life = new AppLifecycle(actionsFor(p), BACKGROUND_GRACE_MS, c.timers);
    const counter = { requests: 0 };
    const api = androidPermissionApi(() => life.onAppState('background'), () => life.onAppState('active'), c, counter);
    let ok = true;
    for (let i = 0; i < 6; i += 1) { ok = ok && await ensureMicPermission(api); c.advance(8000); }
    check(ok && counter.requests === 0 && p.releases === 0 && p.restarts === 0,
      'granted permission: 6 re-arms -> no permission activity, camera never touched',
      `${counter.requests} requests, ${p.releases} releases, ${p.restarts} restarts`);
  }

  // 3. FIX (defence in depth): even if Android pauses the activity briefly, the stream stays.
  {
    const c = clock();
    const p = phone();
    const life = new AppLifecycle(actionsFor(p), BACKGROUND_GRACE_MS, c.timers);
    const counter = { requests: 0 };
    const api = androidPermissionApi(() => life.onAppState('background'), () => life.onAppState('active'), c, counter);
    for (let i = 0; i < 6; i += 1) { await api.request(); c.advance(8000); }
    check(p.releases === 0 && p.restarts === 0 && p.black === 0 && life.stats.shortPauses === 6,
      'short system pauses (permission/overlay, 0.3 s) x6 -> camera kept, no black preview, no reconnection',
      `${life.stats.shortPauses} short pauses, ${p.releases} releases`);
  }

  // 4. Real background (Home 10 s): released once, restarted once when the user returns.
  {
    const c = clock();
    const p = phone();
    const life = new AppLifecycle(actionsFor(p), BACKGROUND_GRACE_MS, c.timers);
    life.onAppState('background');
    c.advance(10000);
    const releasedWhileAway = p.releases;
    life.onAppState('active');
    check(releasedWhileAway === 1 && p.restarts === 1 && p.cameraOn,
      'Home for 10 s -> camera released while away, restarted once on return',
      `${p.releases} release, ${p.restarts} restart`);
  }

  // 5. Short pause but the camera track died meanwhile -> restarted (recovery still works).
  {
    const c = clock();
    const p = phone();
    const life = new AppLifecycle(actionsFor(p), BACKGROUND_GRACE_MS, c.timers);
    life.onAppState('background');
    c.advance(400);
    p.cameraOn = false;                                  // system took the camera
    life.onAppState('active');
    check(p.restarts === 1 && p.releases === 0, 'short pause + camera lost -> camera restarted once', `${p.restarts} restart`);
  }

  // 5b. APK #8 phone test: JS timers paused in the background (no release ran), back after 12 s:
  //     the stale track still says "live" -> OLD: kept as a "short pause", camera back only via the
  //     stall check ~9 s later. NOW: restarted at once.
  {
    const c = clock();
    const p = phone();
    const life = new AppLifecycle(actionsFor(p), BACKGROUND_GRACE_MS, c.timers);
    life.onAppState('background');
    c.frozen(12000);
    life.onAppState('active');
    check(p.restarts === 1 && life.stats.shortPauses === 0,
      'APK #8: 12 s away with JS timers frozen -> camera restarted at once on return (not after ~9 s)',
      `${p.restarts} restart, ${life.stats.shortPauses} short pauses`);
    c.advance(5000);
    check(p.releases === 0 && p.restarts === 1, '... and the stale release timer never fires afterwards',
      `${p.releases} releases`);
  }
  // 5c. A 0.4-s permission pause with frozen timers is still a short pause (camera kept).
  {
    const c = clock();
    const p = phone();
    const life = new AppLifecycle(actionsFor(p), BACKGROUND_GRACE_MS, c.timers);
    life.onAppState('background');
    c.frozen(400);
    life.onAppState('active');
    check(p.restarts === 0 && life.stats.shortPauses === 1, 'short pause with frozen timers -> camera kept', '');
  }

  // 6. User stopped the assistant: going to background does nothing.
  {
    const c = clock();
    const p = phone();
    p.wanted = false;
    const life = new AppLifecycle(actionsFor(p), BACKGROUND_GRACE_MS, c.timers);
    life.onAppState('background'); c.advance(5000); life.onAppState('active');
    check(p.releases === 0 && p.restarts === 0, 'assistant stopped by the user -> background/active do nothing', '');
  }

  // 7. Permission really missing -> asked once, then cached.
  {
    resetMicPermissionCache();
    let state = false;
    const counter = { requests: 0 };
    const api = { get: async () => ({ granted: state }), request: async () => { counter.requests += 1; state = true; return { granted: true } } };
    const a = await ensureMicPermission(api);
    const b = await ensureMicPermission(api);
    check(a && b && counter.requests === 1, 'missing permission -> asked once, not again', `${counter.requests} request`);
  }

  // 8. Stall watchdog decisions.
  check(decideStall(1, false, true) === 'none', 'one frozen poll -> nothing yet');
  check(decideStall(2, true, true) === 'reconnect',
    'server sees no pictures but the phone camera still produces frames -> reconnect only, camera kept');
  check(decideStall(2, false, true) === 'restart_camera', 'phone camera stopped producing frames -> restart the camera');
  check(decideStall(2, null, false) === 'restart_camera', 'camera track ended -> restart the camera');
  check(decideStall(2, null, true) === 'reconnect', 'frame counter unknown, track live -> reconnect only');

  // 9. Competing recoveries: only one runs; the others are skipped instead of closing its new stream.
  {
    const lock = new RecoveryLock();
    let closes = 0;
    let release;
    const slow = () => new Promise(r => { closes += 1; release = r; });
    const first = lock.run(slow);
    const second = await lock.run(slow);
    const third = await lock.run(slow);
    release();
    await first;
    const after = await lock.run(async () => { closes += 1; });
    check(!second && !third && closes === 2 && after,
      'AppState + watchdog + reconnect at the same time -> one recovery, the others skipped', `${closes} recoveries`);
  }

  // 10. APK #5: a restart requested DURING another recovery is queued, not dropped.
  {
    const lock = new RecoveryLock();
    let runs = 0;
    let release;
    let cameraDead = true;
    const slow = () => new Promise(r => { runs += 1; release = r; });
    const first = lock.runOrQueue(slow, () => cameraDead);
    const queued = lock.runOrQueue(async () => { runs += 1; cameraDead = false; }, () => cameraDead);
    release();
    await first;
    await queued;
    check(runs === 2 && !cameraDead, 'restart during a recovery -> queued and run afterwards (camera back)', `${runs} runs`);
    // ...and NOT run if the first recovery already brought the camera back.
    let runs2 = 0;
    let release2;
    let dead2 = true;
    const a = lock.runOrQueue(() => new Promise(r => { runs2 += 1; release2 = () => { dead2 = false; r(); }; }), () => dead2);
    lock.runOrQueue(async () => { runs2 += 1; }, () => dead2);
    release2();
    await a;
    check(runs2 === 1, 'queued restart skipped when the camera is already back (no extra restart)', `${runs2} runs`);
  }

  // 11. APK #5: a camera start that never answers does not block recovery forever.
  {
    let error = null;
    try { await withTimeout(new Promise(() => {}), 200, 'Camera start'); } catch (e) { error = e; }
    check(error && /did not answer/.test(error.message), 'hung getUserMedia -> times out (recovery can retry)');
    check(supervisorDelayMs(0) === 3000 && supervisorDelayMs(1) === 6000 && supervisorDelayMs(5) === 20000,
      'supervisor backoff 3 s, 6 s ... max 20 s (no restart loop)');
  }

  // 12. APK #5 offline: laptop blocked (event-loop lag) -> no reconnect; camera dead still restarts.
  check(decideStall(3, true, true, 4.5) === 'none', 'server blocked (lag 4.5 s), phone sending -> no reconnect');
  check(decideStall(3, false, true, 4.5) === 'restart_camera', 'server blocked but phone camera stopped -> restart camera');
  check(decideStall(2, true, true, 0.3) === 'reconnect', 'server responsive, frames missing -> reconnect');

  fs.rmSync(OUT, { recursive: true, force: true });
  console.log(`\n${passed}/${passed + failed} camera lifecycle scenarios passed`);
  process.exit(failed ? 1 : 0);
})();
