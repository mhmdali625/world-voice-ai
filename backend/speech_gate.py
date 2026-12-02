"""
Speech gate: is there a spoken question in this recording at all?

Phone test (APK #4): questions the user never asked ("وين الكاميرا؟", "sho fi edeme")
appeared while the user was silent. Two confirmed mechanisms turn silence into text:
  - Whisper continues its own PROMPT on silence/noise; our prompt contains
    "شو في قدامي" = "sho fi edeme" (cloud prompt AND the offline sidecar prompt);
  - Gemini hears the raw audio with the CONVERSATION HISTORY next to it, so a silent
    clip can be "heard" as a recent question ("وين الكاميرا؟") and answered from the
    new camera view.
So a recording is checked HERE, before any model sees it. Pure signal analysis
(PyAV decode + numpy, ~10-30 ms), no model, no network: works offline too.

Rule (20 ms frames, dBFS): a frame is "voiced" when it is loud in absolute terms
(>= ABS_MIN_DB) AND clearly above the recording's own noise floor (>= floor +
MARGIN_DB). Speech = at least MIN_SPEECH_MS of voiced frames inside a 1.5 s
window, with a peak >= PEAK_MIN_DB. A click / tap / cough burst is shorter than
that; a silent room or the phone's noise floor never reaches it. Short quiet
questions ("shu fi?", ~0.4 s of voice at -40 dBFS) pass.
"""

from __future__ import annotations

import io
import os
from dataclasses import dataclass

import numpy as np

FRAME_MS = 20
ABS_MIN_DB = float(os.getenv("WV_SPEECH_ABS_MIN_DB", "-52"))
MARGIN_DB = float(os.getenv("WV_SPEECH_MARGIN_DB", "8"))
PEAK_MIN_DB = float(os.getenv("WV_SPEECH_PEAK_MIN_DB", "-42"))
MIN_SPEECH_MS = int(os.getenv("WV_SPEECH_MIN_MS", "260"))
WINDOW_MS = 1500
SKIP_START_MS = 120          # recorder start click / earcon tail


@dataclass
class GateResult:
    speech: bool
    reason: str
    duration_s: float
    speech_ms: int
    peak_db: float
    floor_db: float

    def as_dict(self) -> dict:
        return {"speech": self.speech, "reason": self.reason, "duration_s": round(self.duration_s, 2),
                "speech_ms": self.speech_ms, "peak_db": round(self.peak_db, 1),
                "floor_db": round(self.floor_db, 1)}


def decode_16k(data: bytes) -> np.ndarray:
    """Any phone recording (m4a/AAC, wav, webm) -> float32 mono 16 kHz in [-1, 1]."""
    import av

    chunks = []
    with av.open(io.BytesIO(data)) as container:
        resampler = av.AudioResampler(format="s16", layout="mono", rate=16000)
        for frame in container.decode(audio=0):
            for out in resampler.resample(frame):
                chunks.append(out.to_ndarray().reshape(-1))
        for out in resampler.resample(None):
            chunks.append(out.to_ndarray().reshape(-1))
    pcm = np.concatenate(chunks) if chunks else np.zeros(0, dtype=np.int16)
    return pcm.astype(np.float32) / 32768.0


def analyse_samples(samples: np.ndarray, rate: int = 16000) -> GateResult:
    n = int(rate * FRAME_MS / 1000)
    duration = samples.size / rate
    skip = int(SKIP_START_MS / FRAME_MS)
    frames = samples[: samples.size - samples.size % n].reshape(-1, n)[skip:] if samples.size >= n else None
    if frames is None or len(frames) < 5:
        return GateResult(False, "too short", duration, 0, -160.0, -160.0)
    # remove DC, per-frame RMS in dBFS
    frames = frames - frames.mean(axis=1, keepdims=True)
    rms = np.sqrt(np.mean(frames ** 2, axis=1))
    db = 20 * np.log10(np.maximum(rms, 1e-8))
    peak = float(db.max())
    floor = float(np.percentile(db, 15))
    threshold = max(ABS_MIN_DB, floor + MARGIN_DB)
    voiced = db >= threshold
    win = max(1, int(WINDOW_MS / FRAME_MS))
    best = int(np.convolve(voiced.astype(np.int32), np.ones(win, dtype=np.int32), mode="valid").max()
               if len(voiced) >= win else voiced.sum())
    speech_ms = best * FRAME_MS
    if peak < PEAK_MIN_DB:
        return GateResult(False, f"silent (peak {peak:.0f} dBFS)", duration, speech_ms, peak, floor)
    if speech_ms < MIN_SPEECH_MS:
        return GateResult(False, f"no sustained voice ({speech_ms} ms above {threshold:.0f} dBFS)",
                          duration, speech_ms, peak, floor)
    return GateResult(True, "speech", duration, speech_ms, peak, floor)


def analyse(data: bytes) -> GateResult:
    try:
        samples = decode_16k(data)
    except Exception as error:  # noqa: BLE001 - undecodable: let the models decide (old behaviour)
        return GateResult(True, f"not decodable ({type(error).__name__}), not checked", 0.0, 0, 0.0, 0.0)
    return analyse_samples(samples)


# Diagnostics (System tab / logs): how many recordings were rejected and why.
STATS = {"checked": 0, "rejected": 0, "last_rejected": None}


def record(result: GateResult) -> None:
    STATS["checked"] += 1
    if not result.speech:
        STATS["rejected"] += 1
        STATS["last_rejected"] = result.as_dict()


# ========================================
# 2nd check: is it HUMAN SPEECH? (APK #6)
# ========================================
#
# Phone test APK #5: the energy check above let room noise / a TV through while the
# user was silent ("《Bad Guy》" via Groq Whisper, "sho fi edeme" via Gemini). Energy
# cannot tell speech from noise. Silero VAD (a small neural speech detector shipped
# inside the installed faster-whisper package; no download) runs in the local sidecar:
# ~10-40 ms per recording. Measured on the test clips: every question found (clean,
# -20 dB quieter, with noise; shortest 0.7 s of speech), 0 ms of speech in silence,
# room noise, a hum and a synthetic melody. Unavailable sidecar -> energy check only
# (recorded in the diagnostics as vad "unavailable").

VAD_MIN_SPEECH_MS = int(os.getenv("WV_VAD_MIN_SPEECH_MS", "250"))
# APK #7 (19:00:32): two voice fragments of 0.16 + 0.19 s in a 15.5-s kitchen recording passed
# (352 ms in total) and Gemini "heard" a whole question in them. Every real question of that
# test had a continuous stretch of voice >= 512 ms ("Aya", the shortest).
VAD_MIN_LONGEST_MS = int(os.getenv("WV_VAD_MIN_LONGEST_MS", "300"))
# Far-away voice: the recording had to be raised by more than this to reach normal level
# (APK #7 19:01:17: +15.9 dB, peak -33 dBFS = background conversation; the user's own questions
# that day needed 0 dB). Not rejected (a quiet question must still work): such a recording is
# answered WITHOUT the conversation history (the copy of an earlier question came from it).
FAINT_GAIN_DB = float(os.getenv("WV_FAINT_GAIN_DB", "12"))


FAINT_SHORT_MS = int(os.getenv("WV_FAINT_SHORT_MS", "2000"))


def not_a_voice_question(vad: dict | None) -> str:
    """
    Why Silero's facts show no question spoken TO the phone ("" = may be a question).
    Phone tests APK #7 + APK #8 (check_voice_rules_real.py, every accepted recording): the
    unasked "questions" were voice fragments (longest 192 / 320 / 480 ms) or a FAINT voice
    needing +12.8..+19.6 dB (background talk); every real question had a stretch of voice
    >= 736 ms at 0..2.8 dB.
    """
    if not vad:
        return ""
    if vad.get("longest_ms", vad.get("speech_ms", 0)) < VAD_MIN_LONGEST_MS:
        return f"only voice fragments (longest {vad.get('longest_ms')} ms)"
    if (vad.get("gain_db") or 0) > FAINT_GAIN_DB and vad.get("speech_ms", 0) < FAINT_SHORT_MS:
        return f"faint, short voice (+{vad.get('gain_db')} dB, {vad.get('speech_ms')} ms): background talk"
    return ""


def weak_voice(vad: dict | None) -> str:
    """Why this recording's voice is weak evidence of a question to the assistant ("" = not weak)."""
    if not vad:
        return ""
    if (vad.get("gain_db") or 0) > FAINT_GAIN_DB:
        return f"faint voice (+{vad.get('gain_db')} dB to normal level)"
    if vad.get("speech_ms", 0) < 1000:
        return f"little voice ({vad.get('speech_ms')} ms)"
    return ""
VAD_TIMEOUT_S = 1.5
# With Silero available, the energy check rejects only a recording with no sound at all.
DIGITAL_SILENCE_DB = -65.0
TRIM_MIN_DURATION_S = 4.0
TRIM_LEAD_S = 0.4
TRIM_TAIL_S = 0.6


def trim_to_speech(data: bytes, vad: dict) -> tuple[bytes, float] | None:
    """
    The voiced part of a long recording as 16 kHz WAV (+ its length), or None when
    trimming would not remove much. Silero's spans come from the same decode.
    """
    import wave

    spans = vad.get("spans") or []
    duration = float(vad.get("duration_s") or 0)
    if not spans or duration < TRIM_MIN_DURATION_S:
        return None
    start = max(0.0, spans[0][0] - TRIM_LEAD_S)
    end = min(duration, spans[-1][1] + TRIM_TAIL_S)
    if end - start > 0.8 * duration:
        return None
    try:
        samples = decode_16k(data)
    except Exception:  # noqa: BLE001 - keep the original recording
        return None
    pcm = (np.clip(samples[int(start * 16000): int(end * 16000)], -1, 1) * 32767).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(pcm.tobytes())
    return buf.getvalue(), round(end - start, 2)


async def verify_voice(data: bytes) -> dict | None:
    """Silero speech facts {speech_ms, segments, longest_ms}, or None if the sidecar is unavailable."""
    import local_ai

    if not local_ai.SIDECAR_URL:
        return None
    try:
        r = await local_ai._client().post(f"{local_ai.SIDECAR_URL}/vad", content=data, timeout=VAD_TIMEOUT_S)
        if r.status_code != 200:
            return None
        return r.json()
    except Exception:  # noqa: BLE001 - sidecar down / slow: energy check only
        return None


# ========================================
# 3rd check: transcripts that are not questions
# ========================================
#
# Whisper's well-known hallucinations on music / noise / silence (subtitle credits,
# "thanks for watching", song titles in 《》 like "《Bad Guy》"), and the EXAMPLE
# phrases of our own system prompt written in Latin letters ("sho fi edeme" is an
# example in main.py; in 50+ real Lebanese questions the transcript was ALWAYS in
# Arabic script, so a Latin copy of the prompt example is prompt leakage).

import re as _re

_HALLUCINATIONS = _re.compile(
    r"^\s*[《「『].*[》」』]\s*$"                       # a title in Chinese brackets
    r"|thank(s| you) for watching|please subscribe|subscribe to (my|the) channel"
    r"|sous-titr|merci d'avoir regard|abonnez-vous"
    r"|ترجمة نانسي|نانسي قنقر|^\s*ترجمة\s*[:：]|اشتركوا في القناة|اشترك في القناة|شكرا للمشاهدة|شكرًا للمشاهدة"
    r"|^\s*(music|musique|موسيقى|applause|\[.*\]|\(.*\)|♪.*)\s*$",
    _re.IGNORECASE,
)
PROMPT_EXAMPLES_LATIN = {
    "sho fi edeme", "2elle sho fi edeme", "shou hayda", "wasifli l soura",
    "sho fi edeme describe", "3melle describe la hayda",
}


def _norm(text: str) -> str:
    return _re.sub(r"[\s\.\?\!،؟,]+", " ", text.lower()).strip()


def not_a_question(transcript: str) -> str | None:
    """Reason why this transcript is not a real spoken question, or None."""
    t = (transcript or "").strip()
    if not t:
        return "empty transcript"
    if _HALLUCINATIONS.search(t):
        return "known speech-recognition hallucination (music / noise)"
    if _norm(t) in PROMPT_EXAMPLES_LATIN:
        return "copy of an example from the system prompt"
    return None
