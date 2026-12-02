"""
Speech gate (offline, no model): silent / noise / click recordings are rejected,
real questions - also short, quiet and noisy ones - pass. Audio is encoded to
AAC m4a like the phone's recorder (16 kHz mono).
Usage: .venv\\Scripts\\python test_speech_gate.py
"""

import io
import sys
import wave
from pathlib import Path

import av
import numpy as np

import speech_gate

RATE = 16000
rng = np.random.default_rng(7)
results = []


def check(ok, name, detail=""):
    results.append(bool(ok))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}  -> {detail}", flush=True)


def m4a(samples: np.ndarray) -> bytes:
    """float [-1,1] 16 kHz -> AAC m4a bytes (what expo-audio records)."""
    buf = io.BytesIO()
    with av.open(buf, "w", format="mp4") as out:
        stream = out.add_stream("aac", rate=RATE)
        stream.layout = "mono"
        pcm = (np.clip(samples, -1, 1) * 32767).astype(np.int16)
        frame = av.AudioFrame.from_ndarray(pcm.reshape(1, -1), format="s16", layout="mono")
        frame.sample_rate = RATE
        for packet in stream.encode(frame):
            out.mux(packet)
        for packet in stream.encode(None):
            out.mux(packet)
    return buf.getvalue()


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


def db_gain(x: np.ndarray, peak_dbfs: float) -> np.ndarray:
    return x / max(1e-9, np.abs(x).max()) * 10 ** (peak_dbfs / 20)


def noise(seconds: float, dbfs: float) -> np.ndarray:
    return (rng.standard_normal(int(seconds * RATE)) * 10 ** (dbfs / 20)).astype(np.float32)


def gate(samples):
    return speech_gate.analyse(m4a(samples))


print("Silence and non-speech (must be REJECTED):")
for name, clip in [
    ("digital silence 4 s", np.zeros(4 * RATE, dtype=np.float32)),
    ("quiet room noise -62 dBFS, 6 s", noise(6, -62)),
    ("noisy room -45 dBFS, 6 s", noise(6, -45)),
    ("single tap/click (40 ms, -10 dBFS) in room noise", np.concatenate(
        [noise(1.5, -60), db_gain(rng.standard_normal(640), -10), noise(2.5, -60)])),
    ("two clicks 0.5 s apart", np.concatenate(
        [noise(1, -60), db_gain(rng.standard_normal(480), -12), noise(0.5, -60),
         db_gain(rng.standard_normal(480), -12), noise(2, -60)])),
    ("very short recording 0.08 s", noise(0.08, -60)),
]:
    r = gate(clip)
    check(not r.speech, name, r.reason)

print("Real speech (must PASS):")
samples = sorted(Path("test_audio/asr").glob("*.wav"))[:6] + sorted(Path("test_audio/azure_asr").glob("*.wav"))[:4]
for path in samples:
    speech = load(path)
    for level, floor_db, label in [(-6, -65, "normal"), (-30, -62, "quiet"), (-18, -48, "noisy room")]:
        clip = np.concatenate([np.zeros(int(0.6 * RATE)), db_gain(speech, level), np.zeros(int(1.3 * RATE))])
        r = gate(clip + noise(clip.size / RATE, floor_db)[: clip.size])
        check(r.speech, f"{path.name} {label} (peak {level} dBFS, floor {floor_db})",
              f"{r.speech_ms} ms voiced, peak {r.peak_db:.0f}, floor {r.floor_db:.0f}")

print("Short quiet question (~0.5 s of a real word, peak -32 dBFS):")
word = load(Path("test_audio/asr/lb_short_fola.wav"))
voiced = np.where(np.abs(word) > np.abs(word).max() * 0.1)[0]
start = voiced[0] if voiced.size else 0
word = word[start:start + int(0.55 * RATE)]
r = gate(np.concatenate([noise(0.8, -64), db_gain(word, -32), noise(1.4, -64)]))
check(r.speech, "0.55 s word at -32 dBFS", r.reason + f" ({r.speech_ms} ms)")

print("Transcripts that are not questions (APK #5: '《Bad Guy》', 'sho fi edeme' while silent):")
for text, bad in [("《Bad Guy》", True), ("sho fi edeme", True), ("Sho fi edeme?", True),
                  ("Thank you for watching!", True), ("Sous-titres réalisés par la communauté", True),
                  ("ترجمة نانسي قنقر", True),
                  ("شو في قدامي؟", False), ("What is in front of me?", False), ("ترجمة هيدا النص", False),
                  ("Lis-moi ce texte", False), ("sho fi edeme w shu hayda l a7mar", False)]:
    why = speech_gate.not_a_question(text)
    check(bool(why) == bad, f"{'rejected' if bad else 'kept'}: {text}", why or "question")

print("Human-voice check (Silero in the local sidecar; skipped if the sidecar is not running):")
import asyncio  # noqa: E402

async def _voice_checks():
    speech_clip = Path("test_audio/asr/en_short_david.wav").read_bytes()
    facts = await speech_gate.verify_voice(speech_clip)
    if facts is None:
        print("  (sidecar not running: human-voice check not tested)")
        return
    check(facts["speech_ms"] >= speech_gate.VAD_MIN_SPEECH_MS, "real question: human voice found",
          f"{facts['speech_ms']} ms of speech")
    import io
    import wave
    rng = np.random.default_rng(3)
    hum = (0.05 * np.sin(2 * np.pi * 120 * np.arange(RATE * 4) / RATE) + rng.normal(0, 0.02, RATE * 4))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes((np.clip(hum, -1, 1) * 32767).astype(np.int16).tobytes())
    noise_facts = await speech_gate.verify_voice(buf.getvalue())
    check(noise_facts is not None and noise_facts["speech_ms"] < speech_gate.VAD_MIN_SPEECH_MS,
          "loud hum + noise (passes the energy check): no human voice",
          f"{noise_facts and noise_facts['speech_ms']} ms of speech; energy gate: {gate(hum.astype(np.float32)).speech}")

asyncio.run(_voice_checks())

print("APK #7 recordings (Silero facts from diag-20261128.jsonl):")
# (time, Silero facts, was it the user asking?) - real facts of the 19:00-19:26 test.
APK7 = [("19:00:32 'potato' #1: two fragments", {"speech_ms": 352, "longest_ms": 192, "gain_db": 0.0}, False),
        ("19:01:17 'potato' #2: faint background voice", {"speech_ms": 1696, "longest_ms": 1504, "gain_db": 15.9}, False),
        ("19:03:11 'Aya' (shortest real utterance)", {"speech_ms": 832, "longest_ms": 512, "gain_db": 0.0}, True),
        ("19:22:25 'شو في قدامي؟'", {"speech_ms": 1855, "longest_ms": 1024, "gain_db": 0.0}, True),
        ("19:25:20 'كم وردة موجود قدامي؟'", {"speech_ms": 1856, "longest_ms": 1856, "gain_db": 0.0}, True)]
APK7 += [("21:11:57 'شوفي' (unasked, APK #8)", {"speech_ms": 320, "longest_ms": 320, "gain_db": 12.8}, False),
         ("21:18:02 'حط اللاب توب' (unasked, APK #8)", {"speech_ms": 1536, "longest_ms": 1344, "gain_db": 19.6}, False),
         ("18:52:21 'شو هيدا؟' (real, shortest)", {"speech_ms": 544, "longest_ms": 544, "gain_db": 0.0}, True),
         ("21:15:05 'شو في قدامي؟' (real, after 2 min silence)", {"speech_ms": 736, "longest_ms": 736, "gain_db": 0.0},
          True)]
for name, facts, real in APK7:
    why = speech_gate.not_a_voice_question(facts)
    if real or name.startswith("19:03:11"):
        check(not why, f"kept: {name}", why or "may be a question")
    else:
        check(bool(why), f"rejected: {name}", why)
# 21:16:27 (unasked, 0.6 s, not faint) cannot be told apart from 'شو هيدا؟' by voice facts: it is
# answered WITHOUT the conversation history (little voice) - the copy mechanism is removed.
check(speech_gate.weak_voice({"speech_ms": 608, "longest_ms": 480, "gain_db": 2.8}).startswith("little"),
      "21:16:27 'شو في قدامي؟' (0.6 s): answered without history + caution", "little voice")

print(f"\n{sum(results)}/{len(results)} speech gate checks passed")
sys.exit(0 if all(results) else 1)
