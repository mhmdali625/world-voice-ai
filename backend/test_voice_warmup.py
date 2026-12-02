"""
Startup voice warm-up (speech_jobs.warm_up_voices): Piper warmed in ar-LB / en / fr through the
normal local path, audio discarded (no speech job, nothing to the phone), Azure client object
created without any request, bounded when the local voice service is down, startup not blocked.
No cloud request.

Usage: .venv\\Scripts\\python test_voice_warmup.py
"""
import asyncio
import sys
import time

import httpx

import local_ai
import speech_jobs as sj
import tts_providers
import tts_service

results = []


def check(ok, name, detail=""):
    results.append(bool(ok))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}  -> {detail}", flush=True)


SPOKEN, NETWORK = [], []


async def no_azure_network(*a, **k):                 # any real Azure synthesis would be a request
    NETWORK.append("azure")
    raise AssertionError("Azure request during warm-up")
    yield b""                                        # noqa: unreachable - makes it an async generator


tts_providers._azure_stream = no_azure_network
tts_providers._configured = lambda name: name in ("azure", "piper")    # noqa: SLF001


class FakeResponse:
    def __init__(self, voices):
        self.status_code = 200
        self._voices = voices

    def json(self):
        return {"status": "ok", "voices_loaded": self._voices}


class FakeClient:
    def __init__(self, ready_after: int | None):
        self.polls, self.ready_after = 0, ready_after

    async def get(self, url, timeout=None):
        self.polls += 1
        if self.ready_after is None:
            raise httpx.ConnectError("sidecar down (test)")
        return FakeResponse(["ar", "en", "fr"] if self.polls > self.ready_after else ["ar"])


async def fake_speak(text, language):
    SPOKEN.append(language)
    await asyncio.sleep(0.01)
    return b"\0\0" * 100, 22050


local_ai.speak_pcm = fake_speak
local_ai.SIDECAR_URL = "http://127.0.0.1:65530"
created = []
real_client = tts_service._client
tts_service._client = lambda: created.append(1) or real_client()

# 1. Voices become ready after 2 health polls -> all three languages warmed, audio discarded.
fake = FakeClient(ready_after=2)
local_ai._client = lambda: fake                                        # noqa: SLF001
jobs_before = len(sj._jobs)
res = asyncio.run(sj.warm_up_voices())
check(SPOKEN == ["ar-LB", "en", "fr"] and set(res["voices"]) == {"ar-LB", "en", "fr"},
      "Arabic, English and French warmed through the local path", str(res["voices"]))
check(fake.polls == 3, "waited until the local service reported all voices loaded", f"{fake.polls} health polls")
check(len(sj._jobs) == jobs_before and not sj._warning_cache, "audio discarded: no speech job, no cached warning, nothing to the phone",
      f"jobs {len(sj._jobs)}")
check(res["azure_client"] and created and not NETWORK, "Azure HTTP client created, NO Azure request", f"requests {NETWORK}")

# 2. Local voice service down -> bounded, no exception, backend unaffected.
SPOKEN.clear()
sj.VOICE_WARMUP_WAIT_S = 1.5
local_ai._client = lambda: FakeClient(ready_after=None)               # noqa: SLF001
t = time.perf_counter()
res = asyncio.run(sj.warm_up_voices())
s = time.perf_counter() - t
check("skipped" in res and not SPOKEN and s < 4, "local voices unavailable -> gives up after the bound, no error",
      f"{s:.1f} s, {res.get('skipped')}")

# 3. One voice fails -> the others are still warmed, no exception.
async def flaky(text, language):
    SPOKEN.append(language)
    if language == "en":
        raise httpx.ReadTimeout("slow (test)")
    return b"\0\0", 22050
local_ai.speak_pcm = flaky
local_ai._client = lambda: FakeClient(ready_after=0)                  # noqa: SLF001
SPOKEN.clear()
res = asyncio.run(sj.warm_up_voices())
check(SPOKEN == ["ar-LB", "en", "fr"] and str(res["voices"]["en"]).startswith("failed"),
      "one voice failing does not stop the warm-up of the others", str(res["voices"]))

# 4. Real backend startup: not blocked while the local service is unreachable; clean shutdown.
import main                                                            # noqa: E402
from fastapi.testclient import TestClient                              # noqa: E402

sj.VOICE_WARMUP_WAIT_S = 60.0                  # would wait a minute: startup must not
local_ai._client = lambda: FakeClient(ready_after=None)               # noqa: SLF001
t = time.perf_counter()
with TestClient(main.app) as client:
    started = time.perf_counter() - t
    ok = client.get("/health").status_code == 200
t2 = time.perf_counter()
check(ok and started < 30, "backend starts and answers while the warm-up is still waiting", f"startup {started:.1f} s")
check(time.perf_counter() - t2 < 10, "shutdown cancels the pending warm-up cleanly",
      f"shutdown {time.perf_counter() - t2:.1f} s")

print(f"\n{sum(results)}/{len(results)} voice warm-up checks passed")
sys.exit(0 if all(results) else 1)
