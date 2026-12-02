"""
Warning voice timing on the RUNNING backend over the LAN, exactly as the phone asks for a warning
(POST /tts/jobs urgent=true, then GET the audio). No Gemini request. Prints the laptop's new
`warning_voice` diagnostics (provider attempts) and the time to the first audio byte, plus Piper
alone on the same text (what skipping the cloud attempt would give).

Usage (backend started by start_all.ps1): .venv\\Scripts\\python integration_warning_voice.py
"""
import asyncio
import json
import time
from pathlib import Path

import httpx

from integration_live import H, lan_base

TEXT = {"en": "Caution: closed door ahead of you.", "ar-LB": "انتبه: في باب مسكّر قدّامك."}


async def main():
    base = lan_base()
    async with httpx.AsyncClient(timeout=30) as c:
        for lang in ("ar-LB", "en", "ar-LB"):
            t0 = time.perf_counter()
            job = (await c.post(base + "/tts/jobs", headers=H,
                                json={"text": TEXT[lang], "language": lang, "urgent": True})).json()
            first = None
            async with c.stream("GET", base + job["audio_path"], headers=H) as s:
                async for chunk in s.aiter_bytes():
                    first = first or time.perf_counter() - t0
            print(f"{lang}: first audio byte at the 'phone' {first:.2f} s after the request")
            await asyncio.sleep(1.0)
    import local_ai
    for lang in ("ar-LB", "en"):
        t = time.perf_counter()
        await local_ai.speak_pcm(TEXT[lang], lang)
        print(f"Piper alone ({lang}): audio ready in {time.perf_counter() - t:.2f} s")
    rows = [json.loads(x) for x in open(Path(__file__).parent / "storage" / "diagnostics" /
                                         time.strftime("diag-%Y%m%d.jsonl"), encoding="utf-8")]
    for r in [r for r in rows if r.get("event") == "warning_voice"][-3:]:
        print("warning_voice:", {k: r.get(k) for k in ("provider", "attempts", "first_audio_s", "stream_start_s")})

asyncio.run(main())
