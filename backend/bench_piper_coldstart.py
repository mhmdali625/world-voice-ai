"""
First warning after a restart, reproduced in isolation (no cloud, production untouched):
fresh sidecar :8093 (preload like production) + fresh temporary backend copy :8011 (no .env -> no
Azure, Piper only). Times the FIRST and SECOND warning through POST /tts/jobs (urgent) + GET audio,
and the RAM / CPU of the real Python processes (the venv python.exe is only a launcher).

Usage: .venv\\Scripts\\python bench_piper_coldstart.py
"""
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import httpx

HERE = Path(__file__).parent
PS = os.path.join(os.environ["SystemRoot"], "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
TEXT = "انتبه: في باب مسكّر قدّامك."


def stats(launcher_pid: int) -> tuple[int, float]:
    """RAM (MB) and CPU seconds of the launcher's child python (the real interpreter)."""
    out = subprocess.run([PS, "-NoProfile", "-Command",
                          f"$c=Get-CimInstance Win32_Process -Filter 'ParentProcessId={launcher_pid}' | "
                          f"Select-Object -First 1; $p=Get-Process -Id $c.ProcessId; "
                          f"'{{0}} {{1}}' -f $p.WorkingSet64, $p.CPU"], capture_output=True, text=True).stdout.split()
    return round(int(out[0]) / 2**20), float(out[1].replace(",", "."))


def wait_http(url: str, until: float) -> float | None:
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < until:
        try:
            httpx.get(url, timeout=1, trust_env=False)
            return time.perf_counter() - t0
        except httpx.HTTPError:
            time.sleep(0.2)
    return None


def warning(c, n):
    t = time.perf_counter()
    job = c.post("http://127.0.0.1:8011/tts/jobs", json={"text": TEXT, "language": "ar-LB", "urgent": True}).json()
    first = None
    with c.stream("GET", "http://127.0.0.1:8011" + job["audio_path"]) as s:
        for chunk in s.iter_bytes():
            first = first or time.perf_counter() - t
    st = c.get("http://127.0.0.1:8011" + job["status_path"]).json()
    print(f"    warning {n}: {st.get('provider')} first audio byte {first:.2f} s")


def main():
    tmp = Path(tempfile.mkdtemp(prefix="wv_piper_cold_"))
    for f in HERE.glob("*.py"):
        shutil.copy(f, tmp)
    env_side = {**os.environ, "WV_SIDECAR_PORT": "8093", "PYTHONIOENCODING": "utf-8"}
    env_back = {**os.environ, "WV_LOCAL_SIDECAR_URL": "http://127.0.0.1:8093", "WV_MEMORY_DIR": str(tmp / "mem"),
                "WV_PHOTO_DIR": str(tmp / "photo"), "WV_QUOTA_STATE": str(tmp / "q.json"),
                "WV_LOCAL_BACKGROUND": "0", "PYTHONIOENCODING": "utf-8"}
    side = subprocess.Popen([r"C:\Multimedia Labs\local-ai\piper-venv\Scripts\python.exe", str(HERE / "local_sidecar.py")],
                            env=env_side, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    back = None
    try:
        t0 = time.perf_counter()
        wait_http("http://127.0.0.1:8093/health", 60)
        while len(httpx.get("http://127.0.0.1:8093/health", trust_env=False).json().get("voices_loaded", [])) < 3:
            time.sleep(0.2)
        print(f"sidecar: voices loaded {time.perf_counter() - t0:.1f} s after start")
        ram, cpu = stats(side.pid)
        print(f"    sidecar process: RAM {ram} MB, CPU {cpu:.1f} s (ASR + Silero + 3 voices loaded)")
        back = subprocess.Popen([str(HERE / ".venv" / "Scripts" / "python.exe"), "-m", "uvicorn", "main:app",
                                 "--host", "127.0.0.1", "--port", "8011"], cwd=tmp, env=env_back,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        print(f"backend copy answering after {wait_http('http://127.0.0.1:8011/health', 90):.1f} s")
        time.sleep(5)                                  # first warning comes later in real use
        ram_w, cpu_w = stats(side.pid)
        print(f"    sidecar after the backend's startup warm-up: RAM {ram_w} MB (+{ram_w - ram}), CPU +{cpu_w - cpu:.1f} s")
        ram, cpu = ram_w, cpu_w
        with httpx.Client(timeout=30, trust_env=False) as c:
            for n in (1, 2, 3):
                warning(c, n)
                time.sleep(0.5)
        ram2, cpu2 = stats(side.pid)
        print(f"    sidecar after 3 warnings: RAM {ram2} MB (+{ram2 - ram}), CPU +{cpu2 - cpu:.1f} s")
    finally:
        for p in (back, side):
            if p is not None:
                subprocess.run([os.path.join(os.environ["SystemRoot"], "System32", "taskkill.exe"), "/PID", str(p.pid), "/T", "/F"], capture_output=True)
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
