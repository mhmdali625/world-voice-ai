"""
Finite vs streamed answer audio (APK #6 phone test: Azure answers stuck on
"Stop Speaking"; every stuck job started as a LIVE stream whose WAV header
says "6 hours"). Measures, per provider and answer length, when a job is
ready to START streaming vs when it is COMPLETE (finite WAV with an exact
length): the latency cost of playing only finished audio.

Uses the real speech-job code. A few hundred characters of Azure (free tier);
Fola is not used (its daily quota is exhausted today). No downloads.
Usage: .venv\\Scripts\\python bench_finite_audio.py [providers]
"""

import asyncio
import sys
import time

import config
import speech_jobs

TEXTS = [
    ("ar-LB", "في قدامك تلفزيون عالطاولة، وتحتة رف عليه كتب. وعاليمين في رفوف معلّقة عالـ حيط."),
    ("en", "There is a sofa with a red and cream patterned fabric, several pillows, and a wooden frame. "
           "To the left there is a dark wooden shelf with books and a small plant."),
    ("en", "Jack and Missy had never seen snow. They lived in Florida. The weather there was too warm for "
           "snow. Then last winter they visited their cousins in Michigan. On the second day of their visit, "
           "a snowstorm brought seven inches of the splendid white stuff. Hooray! Jack and Missy borrowed "
           "their cousin's extra boots and other outdoor gear. Then they all ran outside to play. In the "
           "yard, the willow trees looked like they were made of snow. All the branches were covered in white."),
]


async def one(provider: str, language: str, text: str) -> dict:
    config.TTS_PROVIDERS[:] = [provider]
    job = speech_jobs.create_job(text, language)
    t0 = time.perf_counter()
    ready_at = start_at = None
    finite = False
    while not job.done:
        if ready_at is None and job.pcm and job.ready_to_start():
            ready_at = time.perf_counter() - t0
        if start_at is None and job.start_ok():          # the policy the phone now gets
            start_at = time.perf_counter() - t0
        await job.wait_for_change(0.05)
    done_at = time.perf_counter() - t0
    if ready_at is None:
        ready_at = done_at
    if start_at is None:
        start_at, finite = done_at, True
    return {"provider": job.provider, "chars": len(text), "audio_s": round(job.audio_seconds(), 2),
            "live_ready_s": round(ready_at, 2), "done_s": round(done_at, 2),
            "policy_start_s": round(start_at, 2), "policy_finite": finite,
            "policy_cost_s": round(start_at - ready_at, 2), "error": job.error}


async def main() -> None:
    providers = sys.argv[1].split(",") if len(sys.argv) > 1 else ["azure", "piper"]
    for provider in providers:
        for language, text in TEXTS:
            r = await one(provider, language, text)
            print(r, flush=True)


asyncio.run(main())
