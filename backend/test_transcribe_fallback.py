"""
Photo Mode speech recognition (/transcribe) offline (APK #7 phone test: stayed on "Whisper is
transcribing" with the internet off). Groq and the local faster-whisper are stubs: no quota,
no audio model needed.

Usage: .venv\\Scripts\\python test_transcribe_fallback.py
"""
import asyncio
import sys
import time

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import local_ai
import neterrors
import whisper_service

results = []


def check(ok, name, detail=""):
    results.append(bool(ok))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}  -> {detail}", flush=True)


app = FastAPI()
app.include_router(whisper_service.router)
client = TestClient(app)
calls = {"groq": 0, "local": 0}


async def sidecar_up(url):
    return True


async def local_ok(audio, language=None):
    calls["local"] += 1
    return "What is in front of me?", "en"


async def groq_ok(audio, mime):
    calls["groq"] += 1
    return {"transcript": "Groq text", "detected_language": "english", "timings": {}}


async def groq_network(audio, mime):
    calls["groq"] += 1
    raise HTTPException(502, "Could not connect to Groq.")


async def groq_hangs(audio, mime):
    calls["groq"] += 1
    await asyncio.sleep(60)


async def groq_silence(audio, mime):
    calls["groq"] += 1
    raise HTTPException(422, "No speech could be recognized.")


def post():
    return client.post("/transcribe", files={"audio": ("q.m4a", b"\0" * 2000, "audio/mp4")})


def reset():
    calls.update(groq=0, local=0)


local_ai.available = sidecar_up
local_ai.transcribe = local_ok

# 1. Online, Groq works: unchanged (cloud result, local not used).
neterrors.probably_offline = lambda: False
whisper_service.transcribe_bytes = groq_ok
reset(); r = post()
check(r.status_code == 200 and r.json()["transcript"] == "Groq text" and calls["local"] == 0,
      "online: Groq transcript, local not used", f"{r.status_code} {calls}")

# 2. Offline: Groq never called, laptop's faster-whisper answers at once.
neterrors.probably_offline = lambda: True
reset(); r = post()
d = r.json()
check(r.status_code == 200 and calls["groq"] == 0 and d["source"] == "local"
      and d["detected_language"] == "english",
      "offline: local faster-whisper, Groq skipped, language name for the phone", f"{r.status_code} {calls} {d.get('source')}")

# 3. Online but Groq unreachable -> local fallback.
neterrors.probably_offline = lambda: False
whisper_service.transcribe_bytes = groq_network
reset(); r = post()
check(r.status_code == 200 and r.json()["source"] == "local" and calls == {"groq": 1, "local": 1},
      "Groq connection error -> local transcript", f"{r.status_code} {calls}")

# 4. Groq hangs -> local after CLOUD_WAIT_S, well inside the phone's 30-s limit.
whisper_service.CLOUD_WAIT_S = 0.5
whisper_service.transcribe_bytes = groq_hangs
reset(); t = time.perf_counter(); r = post(); s = time.perf_counter() - t
check(r.status_code == 200 and r.json()["source"] == "local" and s < 5,
      "Groq hangs -> local transcript after the cloud wait", f"{r.status_code} {s:.1f} s")

# 5. Groq heard no speech (422) -> 422 kept (no second guess).
whisper_service.transcribe_bytes = groq_silence
reset(); r = post()
check(r.status_code == 422 and calls["local"] == 0, "Groq 'no speech' -> 422, not re-transcribed", f"{r.status_code}")

# 6. Offline and the local recognizer hangs -> a bounded 504, never an endless wait.
neterrors.probably_offline = lambda: True
whisper_service.LOCAL_ASR_TIMEOUT_S = 0.5


async def local_hangs(audio, language=None):
    await asyncio.sleep(60)
local_ai.transcribe = local_hangs
t = time.perf_counter(); r = post(); s = time.perf_counter() - t
check(r.status_code == 504 and s < 5, "offline, local recognizer hangs -> 504 in bounded time", f"{r.status_code} {s:.1f} s")

# 7. Offline, nothing recognised -> 422 (the phone says "not understood").


async def local_empty(audio, language=None):
    return "", "en"
local_ai.transcribe = local_empty
r = post()
check(r.status_code == 422, "offline, empty local transcript -> 422", f"{r.status_code}")

print(f"\n{sum(results)}/{len(results)} transcribe fallback checks passed")
sys.exit(0 if all(results) else 1)
