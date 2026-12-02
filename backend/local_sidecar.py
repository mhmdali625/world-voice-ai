"""
Local AI sidecar: speech recognition (faster-whisper, CPU int8) and speech
synthesis (Piper) kept LOADED, for when the cloud is unavailable.

Runs with the separate local environment (the backend's packages stay
unchanged):
    "C:\\Multimedia Labs\\local-ai\\piper-venv\\Scripts\\python.exe" local_sidecar.py

    GET  /health
    POST /asr?language=xx      body = audio file (wav / m4a / webm)  -> JSON {text, language, probability, seconds}
    POST /tts                  JSON {text, language}                  -> raw 16-bit mono PCM, header X-Sample-Rate
    POST /vad                  body = audio file                      -> JSON {speech_ms, segments, longest_ms} (Silero)

Only listens on 127.0.0.1 (the backend calls it; nothing else can).
"""

import json
import os
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(os.getenv("WV_LOCAL_AI_DIR", r"C:\Multimedia Labs\local-ai"))
PORT = int(os.getenv("WV_SIDECAR_PORT", "8092"))
ASR_MODEL = os.getenv("WV_LOCAL_ASR_MODEL", "base")            # faster-whisper size or a local path
ASR_THREADS = int(os.getenv("WV_LOCAL_ASR_THREADS", "4"))
PIPER_VOICES = {
    "ar-LB": "ar_JO-kareem-medium", "ar": "ar_JO-kareem-medium",
    "fr": "fr_FR-siwis-medium", "en": "en_US-lessac-medium",
}

# Speaking speed per voice (Piper length_scale: < 1 = faster). Phone test: the offline
# voice sounded "in slow motion". Measured: the sample-rate path is exact (22.05 kHz ->
# 24 kHz keeps the duration); the Arabic voice itself speaks ~8 characters/s vs ~17 for
# the English/French voices -> Arabic 0.72 (~11 chars/s). WV_PIPER_SPEED_<LANG> overrides.
PIPER_LENGTH_SCALE = {
    "ar_JO-kareem-medium": float(os.getenv("WV_PIPER_SPEED_AR", "0.72")),
    "fr_FR-siwis-medium": float(os.getenv("WV_PIPER_SPEED_FR", "1.0")),
    "en_US-lessac-medium": float(os.getenv("WV_PIPER_SPEED_EN", "1.0")),
}

_lock = threading.Lock()
_asr = None
_voices: dict = {}


def asr_model():
    global _asr
    with _lock:
        if _asr is None:
            from faster_whisper import WhisperModel
            _asr = WhisperModel(ASR_MODEL, device="cpu", compute_type="int8", cpu_threads=ASR_THREADS,
                                download_root=str(ROOT / "whisper-models"))
    return _asr


def voice(language: str):
    name = PIPER_VOICES.get(language, PIPER_VOICES["en"])
    with _lock:
        if name not in _voices:
            from piper import PiperVoice
            _voices[name] = PiperVoice.load(str(ROOT / "piper-voices" / f"{name}.onnx"))
    return _voices[name]


def decode_16k(data: bytes):
    """
    Any audio file (wav, m4a from the phone, webm) -> float32 mono 16 kHz.
    Decoded here with PyAV's current API: faster-whisper 1.2.1's own decoder
    passes an option the installed PyAV no longer accepts.
    """
    import io

    import av
    import numpy as np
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


# Lebanese prompt, used ONLY when the audio is Arabic (helps dialect words). It was used for
# every language and contained "شو في قدامي" ("sho fi edeme"): Whisper continues its prompt
# on silence/noise (phone test: questions nobody asked); the backend's speech gate now drops
# silent recordings before ASR, and English/French audio gets no Arabic prompt at all.
ASR_PROMPT_AR = "شو في قدامي؟ وين الباب؟"
ASR_LANGS = ("en", "fr", "ar")          # the app's languages: never pick another one
SECOND_LOOK = 0.15                       # English share that makes an "Arabic" decision doubtful


def _decode(model, audio, language):
    # APK #7 records: most decodes took 2-3.6 s, but some 17-23 s on 7-12 s of audio (children
    # talking / Arabic). faster-whisper's default re-decodes up to 5 more times at higher
    # temperatures when a result looks poor (compression / log-prob thresholds): on noisy audio
    # that is several full decodes. One greedy decode, output bounded by the audio length.
    seconds = len(audio) / 16000
    segments, info = model.transcribe(audio, language=language, beam_size=1, vad_filter=True,
                                      initial_prompt=ASR_PROMPT_AR if language == "ar" else None,
                                      condition_on_previous_text=False, temperature=0.0,
                                      max_new_tokens=int(min(220, 20 + seconds * 12)))
    segments = list(segments)
    text = " ".join(seg.text.strip() for seg in segments).strip()
    logprob = (sum(seg.avg_logprob for seg in segments) / len(segments)) if segments else -9.0
    return text, logprob


def _latin_share(text: str) -> float:
    """Share of Latin letters among all letters (Arabic vs English transcript)."""
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return 0.0
    return sum(1 for c in letters if c.isascii() or "À" <= c <= "ɏ") / len(letters)


def recognise(audio, language: str | None) -> dict:
    """
    Speech -> text, language restricted to en/fr/ar. Phone test offline: an English question
    came back as Arabic (whisper base: accented English -> "ar"), the local model refused
    ar-LB and the user heard the Arabic "unavailable" message. Now: language decided among
    the app's three only; a doubtful "Arabic" decision is decoded in English too and the more
    confident transcript wins (same idea as the cloud language check).
    """
    model = asr_model()
    probs = {}
    steps = {"audio_s": round(len(audio) / 16000, 2)}
    t0 = time.perf_counter()
    if language not in ASR_LANGS:
        # Phone test APK #5: one offline question failed with HTTP 500 from this service
        # (hypothesis: detect_language with vad_filter raises when its VAD keeps no speech).
        # No speech -> empty transcript (the backend says "not understood"), never a crash.
        if voice_activity(audio)["speech_ms"] < 150:
            return {"text": "", "language": "en", "probability": 0.0, "probs": {}, "avg_logprob": -9.0,
                    "reason": "no speech found"}
        try:
            _, _, all_probs = model.detect_language(audio=audio, vad_filter=True)
        except Exception:  # noqa: BLE001
            _, _, all_probs = model.detect_language(audio=audio, vad_filter=False)
        probs = {k: p for k, p in all_probs if k in ASR_LANGS}
        total = sum(probs.values()) or 1.0
        probs = {k: v / total for k, v in probs.items()}
        language = max(probs, key=probs.get) if probs else "en"
        steps["detect_s"] = round(time.perf_counter() - t0, 2)
    t1 = time.perf_counter()
    text, logprob = _decode(model, audio, language)
    steps["decode_s"] = round(time.perf_counter() - t1, 2)
    reason = "detected"
    if language == "fr" and probs.get("en", 0) >= SECOND_LOOK:
        # APK #7 (19:14-19:15): English questions with children talking nearby were detected as
        # French -> French (empty) transcript and French messages. A doubtful French decision is
        # decoded in English too; the more confident transcript wins (as for Arabic below).
        en_text, en_logprob = _decode(model, audio, "en")
        if en_text and (not text or en_logprob > logprob + 0.02):
            text, logprob, language, reason = en_text, en_logprob, "en", "english decode more confident"
    elif language == "ar" and probs.get("en", 0) >= SECOND_LOOK:
        en_text, en_logprob = _decode(model, audio, "en")
        if en_text and en_logprob > logprob + 0.02:
            text, logprob, language, reason = en_text, en_logprob, "en", "english decode more confident"
    elif language == "ar" and _latin_share(text) >= 0.5:
        # APK #6 phone test: an English question came back as "حال many books do I have
        # here" (decided Arabic, decoded mostly in Latin letters). Mostly Latin letters in
        # an "Arabic" transcript = English speech: decode it again in English.
        en_text, en_logprob = _decode(model, audio, "en")
        if en_text and _latin_share(en_text) >= 0.9:
            text, logprob, language, reason = en_text, en_logprob, "en", "mixed-script transcript re-decoded in English"
    return {"text": text, "language": language, "probability": round(probs.get(language, 1.0), 3),
            "probs": {k: round(v, 3) for k, v in probs.items()}, "avg_logprob": round(logprob, 3),
            "reason": reason,
            # APK #6: 3-s questions took 8-23 s offline; which step was slow (CPU busy?).
            "steps": {**steps, "total_s": round(time.perf_counter() - t0, 2)}}


def voice_activity(audio) -> dict:
    """
    Is there HUMAN SPEECH in the recording? Silero VAD v6 (neural speech detector,
    the ONNX file ships inside the installed faster-whisper package: no download),
    ~1 ms per 30 ms window on the CPU. Phone test APK #5: an energy check alone let
    room noise / TV through ("《Bad Guy》", "sho fi edeme" while the user was silent).
    """
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    import numpy as np

    sr = 16000
    # APK #6 phone test: a real question recorded at -42 dBFS peak (user farther from
    # the phone) was dropped by the loudness check. Silero is run on PEAK-NORMALISED
    # audio (at most +30 dB), so the decision depends on the voice, not on its level.
    peak = float(np.abs(audio).max()) if len(audio) else 0.0
    gain = min(0.5 / peak, 31.6) if 0.0 < peak < 0.5 else 1.0
    options = VadOptions(threshold=0.5, min_speech_duration_ms=120, min_silence_duration_ms=300,
                         speech_pad_ms=0)
    segments = get_speech_timestamps(audio * gain if gain != 1.0 else audio, options)
    lengths = [(s["end"] - s["start"]) / sr for s in segments]
    return {"speech_ms": int(sum(lengths) * 1000), "segments": len(segments),
            "longest_ms": int(max(lengths, default=0) * 1000),
            "duration_s": round(len(audio) / sr, 2),
            "gain_db": round(20 * float(np.log10(gain)), 1),
            # Where the voice is (s): the backend trims long recordings to it.
            "spans": [[round(s["start"] / sr, 2), round(s["end"] / sr, 2)] for s in segments[:40]]}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:   # quiet
        pass

    def _json(self, code: int, data: dict) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if urlparse(self.path).path == "/health":
            self._json(200, {"status": "ok", "asr_loaded": _asr is not None, "voices_loaded": sorted(_voices)})
        else:
            self._json(404, {"detail": "not found"})

    def do_POST(self) -> None:
        url = urlparse(self.path)
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        try:
            if url.path == "/asr":
                language = (parse_qs(url.query).get("language") or [None])[0] or None
                t = time.perf_counter()
                audio = decode_16k(body)
                result = recognise(audio, language)
                self._json(200, {**result, "seconds": round(time.perf_counter() - t, 3)})
            elif url.path == "/vad":
                t = time.perf_counter()
                audio = decode_16k(body)
                self._json(200, {**voice_activity(audio), "seconds": round(time.perf_counter() - t, 3)})
            elif url.path == "/tts":
                data = json.loads(body)
                pcm, rate = b"", 22050
                language = data.get("language", "en")
                name = PIPER_VOICES.get(language, PIPER_VOICES["en"])
                from piper import SynthesisConfig
                config = SynthesisConfig(length_scale=PIPER_LENGTH_SCALE.get(name, 1.0))
                for chunk in voice(language).synthesize(data["text"], syn_config=config):
                    pcm += chunk.audio_int16_bytes
                    rate = chunk.sample_rate
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("X-Sample-Rate", str(rate))
                self.send_header("Content-Length", str(len(pcm)))
                self.end_headers()
                self.wfile.write(pcm)
            else:
                self._json(404, {"detail": "not found"})
        except Exception as error:  # noqa: BLE001
            print(f"[SIDECAR] {url.path} failed: {type(error).__name__}: {error}", flush=True)
            self._json(500, {"detail": f"{type(error).__name__}: {error}"})


def main() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"[SIDECAR] local ASR + TTS on http://127.0.0.1:{PORT} (ASR model: {ASR_MODEL})", flush=True)
    if os.getenv("WV_SIDECAR_PRELOAD", "1") == "1":      # load now: the first question is not slower
        threading.Thread(target=lambda: (asr_model(), voice("ar-LB"), voice("en"), voice("fr"),
                                         voice_activity(__import__("numpy").zeros(16000, "float32"))),
                         daemon=True).start()
    server.serve_forever()


if __name__ == "__main__":
    main()
