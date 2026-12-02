/*
 * Automated tests for mobile/Services/orientation.ts (camera frame orientation).
 * Compiles the REAL module and feeds simulated accelerometer samples (g).
 *
 *   node tests/orientation.harness.cjs        (from the mobile folder)
 */

const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const MOBILE = path.resolve(__dirname, '..');
const OUT = fs.mkdtempSync(path.join(os.tmpdir(), 'wv-orient-test-'));
execFileSync(process.execPath, [
  path.join(MOBILE, 'node_modules', 'typescript', 'bin', 'tsc'),
  '--ignoreConfig', '--outDir', OUT, '--module', 'commonjs', '--target', 'es2020',
  '--skipLibCheck', path.join(MOBILE, 'Services', 'orientation.ts'),
], { stdio: 'pipe' });
const { OrientationTracker, classify } = require(path.join(OUT, 'orientation.js'));

let passed = 0;
let failed = 0;
function check(ok, name, detail = '') {
  if (ok) passed += 1; else failed += 1;
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}${detail ? `  -> ${detail}` : ''}`);
}

// [[durationMs, x, y, z], ...] at 200 ms per sample, small jitter; returns reported changes.
function run(script) {
  const t = new OrientationTracker();
  const changes = [];
  let now = 0;
  let i = 0;
  for (const [duration, x, y, z] of script) {
    for (let e = 0; e < duration; e += 200) {
      const j = ((i++ % 5) - 2) * 0.03;
      const r = t.push(x + j, y - j, z + j, now);
      if (r !== null) changes.push(`${r}@${now}`);
      now += 200;
    }
  }
  return { changes, current: t.current };
}

// Holding the camera up, slightly tilted back (typical for a blind user walking).
check(classify(0.05, 0.95, 0.3) === 0, 'upright portrait -> 0');
check(classify(0.95, 0.1, 0.3) === 90, 'right edge up (turned left) -> 90');
check(classify(0.0, -0.95, 0.3) === 180, 'upside down -> 180');
check(classify(-0.95, 0.1, 0.3) === 270, 'left edge up (turned right) -> 270');
check(classify(0.1, 0.1, 0.99) === null, 'lying flat -> unclear (keep last)');
check(classify(0.6, 0.6, 0.3) === null, 'diagonal 45 deg -> unclear (no flip-flop)');

let r = run([[2000, 0, 0.95, 0.3]]);
check(r.changes.length === 0 && r.current === 0, 'upright the whole time -> nothing sent', r.changes.join(', '));

r = run([[1000, 0, 0.95, 0.3], [3000, 0.95, 0.05, 0.3]]);
check(r.changes.length === 1 && r.changes[0].startsWith('90@'), 'turned sideways -> one change to 90', r.changes.join(', '));

r = run([[1000, 0.95, 0.05, 0.3], [400, 0, 0.95, 0.3], [1000, 0.95, 0.05, 0.3]]);
check(r.changes.length === 1, 'brief swing back (0.4 s) is ignored, one report only', r.changes.join(', '));

r = run([[1500, -0.95, 0.05, 0.2], [2000, 0.05, 0.1, 0.99]]);
check(r.current === 270 && r.changes.length === 1, 'turned right, then laid flat -> stays 270', r.changes.join(', '));

r = run([[1500, 0.66, 0.68, 0.3]]);
check(r.changes.length === 0, 'held around 45 deg -> no oscillating reports', r.changes.join(', '));

fs.rmSync(OUT, { recursive: true, force: true });
console.log(`\n${passed}/${passed + failed} orientation scenarios passed`);
process.exit(failed ? 1 : 0);
