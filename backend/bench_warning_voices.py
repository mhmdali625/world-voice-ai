"""
Warning voices, Azure vs Piper, called DIRECTLY (isolated: no backend, no production change, no
Gemini). The same production provider functions (tts_providers._azure_stream / _piper_stream),
sequential, 1 request per sentence and voice, no retries. Measures first audio and complete audio;
saves every sample as WAV (24 kHz mono) for listening.

Usage: .venv\\Scripts\\python bench_warning_voices.py <out_dir>
"""
import asyncio
import io
import sys
import time
import wave
from pathlib import Path

import tts_providers

OUT = Path(sys.argv[1])
OUT.mkdir(parents=True, exist_ok=True)
CASES = [("ar-LB", s) for s in ["انتبه: في باب مسكّر قدّامك.", "انتبه: في برّاد قدّامك.",
                                "انتبه: في طاولة المطبخ قدّامك.", "انتبه: في كرسي عاليمين.",
                                "انتبه: في درج قدّامك."]]
CASES += [("en", "Caution: a closed door is ahead of you."), ("fr", "Attention : une porte fermée devant vous.")]


async def one(provider: str, lang: str, text: str) -> tuple[float, float, bytes]:
    stream = tts_providers._azure_stream if provider == "azure" else tts_providers._piper_stream
    t0 = time.perf_counter()
    first, pcm = None, b""
    async for piece in stream(text, lang):
        first = first or time.perf_counter() - t0
        pcm += piece
    return first or -1, time.perf_counter() - t0, pcm


def save(path: Path, pcm: bytes) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(pcm)


async def main():
    rows = []
    for n, (lang, text) in enumerate(CASES, 1):
        for provider in ("piper", "azure"):
            try:
                first, total, pcm = await one(provider, lang, text)
                save(OUT / f"{n}_{lang}_{provider}.wav", pcm)
                rows.append((provider, lang, first, total, len(pcm) / 48000))
                print(f"{n} {lang:5s} {provider:5s} first {first:.2f} s | complete {total:.2f} s | "
                      f"audio {len(pcm) / 48000:.1f} s", flush=True)
            except Exception as error:  # noqa: BLE001 - reported, no retry
                print(f"{n} {lang} {provider} ERROR {type(error).__name__}: {str(error)[:100]}", flush=True)
            await asyncio.sleep(1.0)
    for provider in ("piper", "azure"):
        f = sorted(r[2] for r in rows if r[0] == provider and r[1] == "ar-LB")
        t = sorted(r[3] for r in rows if r[0] == provider and r[1] == "ar-LB")
        if f:
            print(f"{provider} ar-LB: first audio median {f[len(f) // 2]:.2f} s worst {f[-1]:.2f} s | "
                  f"complete median {t[len(t) // 2]:.2f} s worst {t[-1]:.2f} s")

asyncio.run(main())
