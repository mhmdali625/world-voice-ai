"""
Warning voice: Azure preferred (complete within the window), Piper emergency fallback, Azure audio
cache for identical warnings (text + language + voice), one voice per warning, bounded background
Azure, no orphans. Normal answers unchanged. Voices are stubs (no cloud); requests go through the
real routes (POST /tts/jobs, GET audio) on ONE event loop, like the real server.

Usage: .venv\\Scripts\\python test_warning_voice.py
"""
# Offline unless --live (30 Nov 2026: these suites spent Gemini/Groq quota through inherited
# keys and wrote test events into the real diagnostics files). Must run before backend imports.
import os as _os, sys as _sys, tempfile as _tempfile
_os.environ["WV_DIAG_DIR"] = _tempfile.mkdtemp(prefix="wv_test_diag_")
_os.environ["WV_QUOTA_STATE"] = _os.path.join(_tempfile.mkdtemp(prefix="wv_test_quota_"), "quota_state.json")
if "--live" not in _sys.argv:
    _os.environ["GEMINI_API_KEY"] = ""
    _os.environ["GROQ_API_KEY"] = ""

import asyncio
import sys
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient

import local_sidecar
import speech_jobs as sj
import tts_providers

results = []


def check(ok, name, detail=""):
    results.append(bool(ok))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}  -> {detail}", flush=True)


sj.WARNING_AZURE_WINDOW_S = 0.4                 # short windows: fast test, same logic
sj.WARNING_AZURE_BACKGROUND_S = 2.0
B = {"azure_delay": 0.05, "azure_fails": False}
CALLS, CANCELLED = [], []


async def fake_stream(text, language, on_model=None, models=None, part=None, provider=None):
    provider = provider or tts_providers.choose_provider()
    CALLS.append((provider, language, text))
    try:
        if provider == "azure":
            await asyncio.sleep(B["azure_delay"])
            if B["azure_fails"]:
                raise sj.TTSError(503, "azure down (test)", True)
        else:
            await asyncio.sleep(0.02)
        yield (provider[0] * 2 + text[:6] + language).encode("utf-8") * 50     # distinct per voice/text/lang
    except asyncio.CancelledError:
        CANCELLED.append(provider)
        raise


tts_providers.stream_pcm = fake_stream
tts_providers._configured = lambda name: name in ("gemini", "azure", "piper")   # noqa: SLF001
tts_providers.provider_blocked_for = lambda name: 0.0
app = FastAPI()
app.include_router(sj.router)
ctx = TestClient(app)
client = ctx.__enter__()


def audio_of(provider, text, lang):
    return (provider[0] * 2 + text[:6] + lang).encode("utf-8") * 50


def warning(text, lang="ar-LB"):
    CALLS.clear()
    t = time.perf_counter()
    job = client.post("/tts/jobs", json={"text": text, "language": lang, "urgent": True}).json()
    body = client.get(job["audio_path"]).content[44:]
    return client.get(job["status_path"]).json(), body, time.perf_counter() - t, list(CALLS)


def reset():
    sj._warning_cache.clear()
    sj._warning_inflight.clear()
    CANCELLED.clear()


DOOR, FRIDGE = "انتبه: في باب مسكّر قدّامك.", "انتبه: في برّاد قدّامك."

# 1. Azure complete within the window -> Azure delivered (and saved).
reset(); B.update(azure_delay=0.05, azure_fails=False)
st, audio, s, calls = warning(DOOR)
check(st["provider"] == "azure" and audio == audio_of("azure", DOOR, "ar-LB"), "Azure ready within the window -> Azure",
      f"{s:.2f} s")

# 2. Azure late -> Piper at the deadline, Azure keeps going (not cancelled) and is cached afterwards.
reset(); B.update(azure_delay=0.9)
st, audio, s, calls = warning(DOOR)
check(st["provider"] == "piper" and audio == audio_of("piper", DOOR, "ar-LB") and 0.35 < s < 0.9,
      "Azure late -> Piper delivered at the deadline", f"{s:.2f} s")
time.sleep(0.8)
key = sj.warning_cache_key(DOOR, "ar-LB")
check(key in sj._warning_cache and "azure" not in CANCELLED and not sj._warning_inflight,
      "late Azure finished in the background and was cached (never played for that warning)",
      f"cached={key in sj._warning_cache}")

# 3. Identical warning -> cached Azure at once, no Azure (and no Piper) request.
st, audio, s, calls = warning(DOOR)
check(st["provider"] == "azure" and audio == audio_of("azure", DOOR, "ar-LB") and not calls and s < 0.3,
      "identical warning -> cached Azure, no new request", f"{s:.2f} s, requests {calls}")

# 4. Different wording -> not the cached audio.
B.update(azure_delay=0.05)
st, audio, s, calls = warning(FRIDGE)
check(audio == audio_of("azure", FRIDGE, "ar-LB") and any(p == "azure" for p, _, _ in calls),
      "different wording -> its own Azure audio, not the cached one", str([p for p, _, _ in calls]))

# 5. Different language -> separate cache entry (and voice).
st, audio, s, calls = warning("Caution: closed door ahead.", "en")
check(audio == audio_of("azure", "Caution: closed door ahead.", "en") and any(p == "azure" for p, _, _ in calls)
      and sj.warning_cache_key("x", "en")[2] == "en-US-AndrewNeural",
      "English warning -> separate entry, Andrew", "")
keys = {k[2] for k in (sj.warning_cache_key("x", l) for l in ("ar-LB", "en", "fr"))}
check(keys == {"ar-LB-RamiNeural", "en-US-AndrewNeural", "fr-FR-HenriNeural"}
      and local_sidecar.PIPER_VOICES["fr"] == "fr_FR-siwis-medium",
      "language routing: Rami / Andrew / Henri (Piper fallback per language)", str(sorted(keys)))

# 6. Azure fails -> Piper at once, nothing cached.
reset(); B.update(azure_delay=0.01, azure_fails=True)
st, audio, s, calls = warning(DOOR)
time.sleep(0.05)
check(st["provider"] == "piper" and s < 0.35 and not sj._warning_cache, "Azure failure -> Piper immediately, not cached",
      f"{s:.2f} s")

# 7. Exactly one voice's audio per warning (no concatenation of both).
reset(); B.update(azure_delay=0.05, azure_fails=False)
st, audio, s, calls = warning(DOOR)
check(audio in (audio_of("azure", DOOR, "ar-LB"), audio_of("piper", DOOR, "ar-LB")), "exactly one voice per warning",
      f"{len(audio)} bytes")

# 8. Same warning twice while Azure is still running -> ONE Azure request (in-flight shared).
reset(); B.update(azure_delay=0.9)
_, _, _, c1 = warning(DOOR)
_, _, _, c2 = warning(DOOR)
check(sum(p == "azure" for p, _, _ in c1 + c2) == 1, "repeat during an in-flight Azure -> no duplicate request",
      f"{sum(p == 'azure' for p, _, _ in c1 + c2)} Azure request(s)")
time.sleep(0.8)

# 9. Background bound: Azure slower than the bound -> cancelled, nothing cached, nothing left running.
reset(); B.update(azure_delay=5.0)
warning(DOOR)
time.sleep(2.0)
check(not sj._warning_cache and not sj._warning_inflight and "azure" in CANCELLED,
      "background Azure bounded: cancelled at the limit, not cached, no orphan", str(CANCELLED))

# 10. Cache capacity (oldest dropped).
reset(); B.update(azure_delay=0.01); sj.WARNING_CACHE_MAX = 3
for n in range(5):
    warning(f"warning {n} text")
check(len(sj._warning_cache) == 3 and sj.warning_cache_key("warning 0 text", "ar-LB") not in sj._warning_cache,
      "cache keeps at most WARNING_CACHE_MAX entries (oldest dropped)", f"{len(sj._warning_cache)} entries")
sj.WARNING_CACHE_MAX = 50

# 11. Shutdown cleanup: in-flight background voices cancelled.
reset(); B.update(azure_delay=5.0)
warning(FRIDGE)
client.portal.call(sj.cancel_warning_voices)
check(not sj._warning_inflight, "shutdown cancels background Azure voices (no orphan)", "")

# 12. Normal answer: unchanged path (first voice Fola, no race, no cache).
CALLS.clear()
job = client.post("/tts/jobs", json={"text": "This is a normal answer.", "language": "en"}).json()
client.get(job["audio_path"])
check(CALLS and CALLS[0][0] == "gemini" and len(CALLS) == 1, "normal answer: original path, Fola first",
      str([p for p, _, _ in CALLS]))

ctx.__exit__(None, None, None)
print(f"\n{sum(results)}/{len(results)} warning voice checks passed")
sys.exit(0 if all(results) else 1)
