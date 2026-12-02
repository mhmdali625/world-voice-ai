"""
Phase 1 (approved): warning voice cache on the RUNNING backend over the LAN, real Azure + Piper,
no Gemini. 1) new Arabic warning, 2) wait for the background Azure (bounded 20 s), 3) the exact
same warning again (must be saved Azure, no new request), 4) a different warning (must not reuse).
Saves every delivered audio; reads the laptop's `warning_voice` diagnostics for the attempts.
Stops on any provider error.

Usage: .venv\\Scripts\\python integration_warning_cache.py <out_dir>
"""
import asyncio
import json
import struct
import sys
import time
from pathlib import Path

import httpx

import socket

from integration_live import H


def lan_base() -> str:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("10.255.255.255", 1))
        return f"http://{s.getsockname()[0]}:8000"

OUT = Path(sys.argv[1])
OUT.mkdir(parents=True, exist_ok=True)
DIAG = Path(__file__).parent / "storage" / "diagnostics" / time.strftime("diag-%Y%m%d.jsonl")
WARN_1 = "انتبه: في كرسي قدّامك عالشمال."
WARN_2 = "انتبه: في درج نازل قدّامك."


def fixed_wav(data: bytes) -> bytes:
    if data[:4] != b"RIFF" or len(data) < 44:
        return data
    return data[:4] + struct.pack("<I", len(data) - 8) + data[8:40] + struct.pack("<I", len(data) - 44) + data[44:]


def voice_rows() -> list[dict]:
    return [json.loads(x) for x in open(DIAG, encoding="utf-8") if '"warning_voice"' in x]


async def warning(c, base, text, name) -> dict:
    before = len(voice_rows())
    t0 = time.perf_counter()
    job = (await c.post(base + "/tts/jobs", headers=H, json={"text": text, "language": "ar-LB", "urgent": True})).json()
    first, audio = None, b""
    async with c.stream("GET", base + job["audio_path"], headers=H) as s:
        if s.status_code != 200:
            raise SystemExit(f"STOP: audio HTTP {s.status_code}")
        async for chunk in s.aiter_bytes():
            first = first or time.perf_counter() - t0
            audio += chunk
    total = time.perf_counter() - t0
    st = (await c.get(base + job["status_path"], headers=H)).json()
    await asyncio.sleep(0.3)
    rows = voice_rows()[before:]
    attempts = rows[-1]["attempts"] if rows else []
    path = OUT / f"{name}_{st.get('provider')}.wav"
    path.write_bytes(fixed_wav(audio))
    r = {"warning": name, "provider": st.get("provider"), "first_byte_s": round(first or -1, 2),
         "complete_s": round(total, 2), "audio_s": round(max(0, len(audio) - 44) / 48000, 2),
         "attempts": attempts, "file": str(path), "voice_rows": len(rows)}
    print(json.dumps(r, ensure_ascii=False), flush=True)
    if st.get("error") or any(str(a.get("outcome", "")).startswith("error") for a in attempts):
        raise SystemExit(f"STOP: provider error {st.get('error')} {attempts}")
    return r


async def main():
    base = lan_base()
    async with httpx.AsyncClient(timeout=60) as c:
        print("backend", (await c.get(base + "/health")).json().get("build"))
        r1 = await warning(c, base, WARN_1, "1_new")
        if r1["provider"] == "piper":
            print("Piper won the first window: waiting for the background Azure (bounded 20 s)...", flush=True)
            await asyncio.sleep(20)
        r2 = await warning(c, base, WARN_1, "2_same")
        r3 = await warning(c, base, WARN_2, "3_different")
    azure_requests = sum(1 for r in (r1, r2, r3) for a in r["attempts"]
                         if a["provider"] == "azure" and a["outcome"] != "cached")
    hit = any(a["outcome"] == "cached" for a in r2["attempts"])
    print(f"\nsame warning served from saved Azure audio: {hit} | Azure requests made: {azure_requests} | "
          f"exactly one audio per warning: {all(r['voice_rows'] == 1 for r in (r1, r2, r3))}")

asyncio.run(main())
