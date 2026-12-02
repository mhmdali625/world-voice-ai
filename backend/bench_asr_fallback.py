"""
APK #7 follow-up (focused, no download): local ASR decode time and language with/without
faster-whisper's temperature fallback, on an English question with other voices talking
around it (the phone test: children at the table, 17-23-s decodes, English detected as French).

    ..\\..\\local-ai\\piper-venv\\Scripts\\python bench_asr_fallback.py
"""
import sys
import time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import local_sidecar as sc  # noqa: E402

A = HERE / "test_audio"


def load(name: str) -> np.ndarray:
    return sc.decode_16k((A / name).read_bytes())


def babble(seconds: float, level: float) -> np.ndarray:
    """Other people talking: several other recordings overlaid, quieter than the user."""
    out = np.zeros(int(seconds * 16000), dtype=np.float32)
    for k, name in enumerate(["questions/q_lb_now.wav", "questions/q_fr_now.wav", "asr/lb_answer_fola.wav",
                              "questions/l_msa_now.wav", "asr/mix_lb_en.wav"]):
        x = load(name)
        start = int((k * 2.3 % seconds) * 16000)
        while start < len(out):
            n = min(len(x), len(out) - start)
            out[start:start + n] += x[:n]
            start += len(x) + 8000
    return out / (np.abs(out).max() + 1e-9) * level


def scene(question: str, seconds: float = 12.0) -> np.ndarray:
    q = load(question)
    mix = babble(seconds, 0.12)
    at = int(1.5 * 16000)
    mix[at:at + len(q)] += q[: len(mix) - at] / (np.abs(q).max() + 1e-9) * 0.5
    return mix


def old_decode(model, audio, language):
    segments, _ = model.transcribe(audio, language=language, beam_size=1, vad_filter=True,
                                   initial_prompt=sc.ASR_PROMPT_AR if language == "ar" else None,
                                   condition_on_previous_text=False)
    segs = list(segments)
    return " ".join(s.text.strip() for s in segs).strip()


model = sc.asr_model()
cases = [("q_en_now + voices", scene("questions/q_en_now.wav")),
         ("l_en_french_accent + voices", scene("questions/l_en_french_accent.wav")),
         ("q_lb_now + voices", scene("questions/q_lb_now.wav")),
         ("q_en_past clean", load("questions/q_en_past.wav"))]
for name, audio in cases:
    _, _, probs = model.detect_language(audio=audio, vad_filter=True)
    p = {k: round(v, 2) for k, v in probs if k in sc.ASR_LANGS}
    lang = max(p, key=p.get)
    t = time.perf_counter(); old = old_decode(model, audio, lang); t_old = time.perf_counter() - t
    t = time.perf_counter(); new = sc.recognise(audio, None); t_new = time.perf_counter() - t
    print(f"{name}: detect {p} -> {lang}\n  old (temperature fallback) {t_old:5.2f} s: {old[:70]!r}\n"
          f"  new recognise()            {t_new:5.2f} s: [{new['language']}, {new['reason']}] {new['text'][:70]!r}")
