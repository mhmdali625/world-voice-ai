"""
Silero on peak-normalised audio (APK #6: a real question at -42 dBFS peak was dropped
by the loudness check). Normalising must not make noise look like speech, and quiet
or far questions must be found. Runs the sidecar's own function (piper-venv python):
    ..\\..\\piper-venv\\Scripts\\python test_voice_normalised.py   (path as in start_local_ai.ps1)
"""

import sys
import wave
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
from local_sidecar import _latin_share, voice_activity  # noqa: E402

RATE = 16000
rng = np.random.default_rng(11)
results = []


def check(ok, name, detail=""):
    results.append(bool(ok))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}  -> {detail}", flush=True)


def load(path: Path) -> np.ndarray:
    with wave.open(str(path)) as w:
        data = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768
        if w.getnchannels() > 1:
            data = data.reshape(-1, w.getnchannels()).mean(axis=1)
        rate = w.getframerate()
    if rate != RATE:
        t = np.linspace(0, data.size - 1, int(data.size * RATE / rate))
        data = np.interp(t, np.arange(data.size), data).astype(np.float32)
    return data


def peak(x, dbfs):
    return (x / max(1e-9, np.abs(x).max()) * 10 ** (dbfs / 20)).astype(np.float32)


def noise(seconds, dbfs):
    return (rng.standard_normal(int(seconds * RATE)) * 10 ** (dbfs / 20)).astype(np.float32)


t = np.arange(RATE * 8) / RATE
print("No voice (must stay below 250 ms of speech after normalising):")
for name, clip in [
    ("quiet room -62 dBFS, 8 s", noise(8, -62)),
    ("room -48 dBFS, 8 s", noise(8, -48)),
    ("fan hum 120 Hz + noise", peak(np.sin(2 * np.pi * 120 * t) + 0.3 * rng.standard_normal(t.size), -30)),
    ("tone bursts 300-580 Hz", peak(np.where((t % 0.45) < 0.25, np.sin(2 * np.pi * (300 + 40 * (t // 0.45 % 8)) * t), 0)
                                    + 0.01 * rng.standard_normal(t.size), -20)),
    ("clicks in quiet room", np.concatenate([noise(2, -60), peak(rng.standard_normal(480), -12), noise(2, -60),
                                             peak(rng.standard_normal(480), -15), noise(3, -60)])),
    ("brown noise (traffic-like) -40 dBFS", peak(np.cumsum(rng.standard_normal(t.size)), -40)),
]:
    r = voice_activity(clip.astype(np.float32))
    check(r["speech_ms"] < 250, name, f"{r['speech_ms']} ms, gain {r['gain_db']} dB")

print("Quiet / far questions (must be found):")
files = sorted(Path("test_audio/asr").glob("*.wav"))[:6] + sorted(Path("test_audio/azure_asr").glob("*.wav"))[:3]
for path in files:
    speech = load(path)
    for level, floor in [(-42, -62), (-48, -64)]:
        clip = np.concatenate([noise(3, floor), peak(speech, level) + noise(speech.size / RATE, floor)[:speech.size],
                               noise(6, floor)])
        r = voice_activity(clip.astype(np.float32))
        spans = r["spans"]
        inside = bool(spans) and spans[0][0] >= 2.5 and spans[-1][1] <= 3.6 + speech.size / RATE
        check(r["speech_ms"] >= 250 and inside, f"{path.name} at {level} dBFS (floor {floor})",
              f"{r['speech_ms']} ms, spans {spans[:2]}")

print("Mixed-script transcript rule:")
check(_latin_share("حال many books do I have here") >= 0.5, "'حال many books do I have here' -> re-decode in English")
check(_latin_share("شو في قدامي؟") < 0.5, "'شو في قدامي؟' stays Arabic")
check(_latin_share("شو هيدا الـ laptop؟") < 0.5, "Arabic with one English word stays Arabic")

print(f"\n{sum(results)}/{len(results)} normalised voice checks passed")
sys.exit(0 if all(results) else 1)
