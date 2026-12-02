// ========================================
// PHYSICAL PHONE ORIENTATION (camera frames)
// ========================================
//
// The app UI is locked to portrait, so WebRTC always sends portrait-shaped
// frames: a phone held sideways sends a sideways picture. The accelerometer
// still works with the screen locked; from gravity we decide how the phone
// is held and the SERVER turns every frame upright once (AI, OCR, memory,
// warnings and dashboard all see the same picture; no double rotation).
//
// Android (expo-sensors) reports the axis pointing UP as +1 g:
//   upright portrait y=+1 -> 0 | right edge up x=+1 -> 90 | upside down y=-1 -> 180 | left edge up x=-1 -> 270
// Rotation = degrees counter-clockwise that make the picture upright.
// Pure logic, tested on the laptop by tests/orientation.harness.cjs.

export type Rotation = 0 | 90 | 180 | 270;

export type OrientationConfig = {
  dominant: number;     // the axis pointing up must carry at least this much gravity (g)
  margin: number;       // ... and beat the other screen axis by this much (no flip-flop at 45 deg)
  flat: number;         // |z| above this = lying flat / pointing at the floor: keep the last orientation
  stableMs: number;     // a new orientation must hold this long before it is reported
};

export const DEFAULT_ORIENTATION: OrientationConfig = {
  dominant: 0.6,
  margin: 0.25,
  flat: 0.85,
  stableMs: 700,
};

/** Orientation from one sample, or null when it is unclear (flat, diagonal). */
export function classify(x: number, y: number, z: number, c: OrientationConfig = DEFAULT_ORIENTATION): Rotation | null {
  if (Math.abs(z) > c.flat) return null;
  const ax = Math.abs(x);
  const ay = Math.abs(y);
  if (ay >= c.dominant && ay - ax >= c.margin) return y > 0 ? 0 : 180;
  if (ax >= c.dominant && ax - ay >= c.margin) return x > 0 ? 90 : 270;
  return null;
}

export class OrientationTracker {
  private readonly config: OrientationConfig;
  private candidate: Rotation | null = null;
  private since = 0;
  current: Rotation = 0;

  constructor(config: Partial<OrientationConfig> = {}) {
    this.config = { ...DEFAULT_ORIENTATION, ...config };
  }

  /** Feed one accelerometer sample; returns the new orientation when it changes, else null. */
  push(x: number, y: number, z: number, now: number): Rotation | null {
    const seen = classify(x, y, z, this.config);
    if (seen === null || seen === this.current) {
      this.candidate = null;
      return null;
    }
    if (seen !== this.candidate) {
      this.candidate = seen;
      this.since = now;
      return null;
    }
    if (now - this.since >= this.config.stableMs) {
      this.current = seen;
      this.candidate = null;
      return seen;
    }
    return null;
  }
}
