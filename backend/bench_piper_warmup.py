"""
Piper cold start, measured locally (no cloud, production sidecar :8092 untouched):
  (a) a SEPARATE sidecar on :8093 started like production (WV_SIDECAR_PRELOAD=1): time until the
      voices are loaded, then the FIRST and SECOND synthesis per language (ar-LB, en, fr), and the
      process memory / CPU (Windows) before and after;
  (b) the backend side: a fresh process calling local_ai.speak_pcm twice (first call creates the
      shared HTTP client).

Usage: .venv\\Scripts\\python bench_piper_warmup.py
"""
import asyncio
import os
import subprocess
import time
from pathlib import Path

import httpx

SIDECAR = Path(__file__).parent / "local_sidecar.py"
PY = Path(r"C:\Multimedia Labs\local-ai\piper-venv\Scripts\python.exe")
TEXT = {"ar-LB": "انتبه: في باب مسكّر قدّامك.", "en": "Caution: closed door ahead.",
        "fr": "Attention : porte fermée devant vous."}


def proc_stats(pid: int) -> tuple[float, float]:
    out = subprocess.run([os.path.join(os.environ["SystemRoot"], "System32", "WindowsPowerShell", "v1.0", "powershell.exe"), "-NoProfile", "-Command",
                          f"$p=Get-Process -Id {pid}; '{{0}} {{1}}' -f $p.WorkingSet64, $p.CPU"],
                         capture_output=True, text=True).stdout.split()
    return round(int(out[0]) / 2**20), float(out[1].replace(",", "."))


def main():
    env = {**os.environ, "WV_SIDECAR_PORT": "8093", "WV_SIDECAR_PRELOAD": "1", "PYTHONIOENCODING": "utf-8"}
    t0 = time.perf_counter()
    p = subprocess.Popen([str(PY), str(SIDECAR)], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        base = "http://127.0.0.1:8093"
        c = httpx.Client(timeout=30, trust_env=False)
        up = loaded = None
        while time.perf_counter() - t0 < 120:
            try:
                h = c.get(base + "/health").json()
                up = up or time.perf_counter() - t0
                if len(h.get("voices_loaded", [])) == 3 and h.get("asr_loaded"):
                    loaded = time.perf_counter() - t0
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.2)
        print(f"(a) sidecar answering after {up:.1f} s; ASR + 3 voices loaded after {loaded:.1f} s")
        ram0, cpu0 = proc_stats(p.pid)
        print(f"    after preload: RAM {ram0} MB, CPU used {cpu0:.1f} s")
        for lang in ("ar-LB", "en", "fr"):
            times = []
            for _ in range(3):
                t = time.perf_counter()
                r = c.post(base + "/tts", json={"text": TEXT[lang], "language": lang})
                times.append(round(time.perf_counter() - t, 2))
                assert r.status_code == 200 and r.content
            print(f"    {lang}: 1st synthesis {times[0]} s, 2nd {times[1]} s, 3rd {times[2]} s")
        ram1, cpu1 = proc_stats(p.pid)
        print(f"    after 9 syntheses: RAM {ram1} MB (+{ram1 - ram0}), CPU +{cpu1 - cpu0:.1f} s")
    finally:
        p.terminate()
        p.wait(10)

    # (b) backend side against the PRODUCTION sidecar (already warm): first call vs second.
    import local_ai

    async def b():
        for n in (1, 2):
            t = time.perf_counter()
            await local_ai.speak_pcm(TEXT["ar-LB"], "ar-LB")
            print(f"(b) backend process, speak_pcm call {n}: {time.perf_counter() - t:.2f} s")
    asyncio.run(b())


if __name__ == "__main__":
    main()
