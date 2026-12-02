"""
ONE first warning after a restart (approved final check): one unique Arabic warning through the
production warning voice route over the LAN (Azure + Piper race), timing + delivered audio saved.
Exactly one request; no Gemini.

Usage: .venv\\Scripts\\python integration_first_warning.py <out_dir>
"""
import json
import socket
import struct
import sys
import time
from pathlib import Path

import httpx

import config

OUT = Path(sys.argv[1])
OUT.mkdir(parents=True, exist_ok=True)
H = {"x-wv-token": config.ACCESS_TOKEN} if config.ACCESS_TOKEN else {}
DIAG = Path(__file__).parent / "storage" / "diagnostics" / time.strftime("diag-%Y%m%d.jsonl")
TEXT = "انتبه: في كرتونة عالأرض قدّامك."            # unique: never sent before (no saved audio)


with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
    s.connect(("10.255.255.255", 1))
    base = f"http://{s.getsockname()[0]}:8000"
with httpx.Client(timeout=30, trust_env=False) as c:
    print("backend build:", c.get(base + "/health").json().get("build"))
    t0 = time.perf_counter()
    job = c.post(base + "/tts/jobs", headers=H, json={"text": TEXT, "language": "ar-LB", "urgent": True}).json()
    first, audio = None, b""
    with c.stream("GET", base + job["audio_path"], headers=H) as r:
        for chunk in r.iter_bytes():
            first = first or time.perf_counter() - t0
            audio += chunk
    st = c.get(base + job["status_path"], headers=H).json()
time.sleep(0.5)
row = [json.loads(x) for x in open(DIAG, encoding="utf-8") if '"warning_voice"' in x][-1]
if audio[:4] == b"RIFF":
    audio = audio[:4] + struct.pack("<I", len(audio) - 8) + audio[8:40] + struct.pack("<I", len(audio) - 44) + audio[44:]
path = OUT / f"first_warning_{st.get('provider')}.wav"
path.write_bytes(audio)
print(json.dumps({"provider": st.get("provider"), "first_audio_byte_s": round(first, 2),
                  "within_3s": first <= 3.0, "attempts": row["attempts"],
                  "job_first_audio_s": row.get("first_audio_s"), "stream_start_s": row.get("stream_start_s"),
                  "audio_s": round((len(audio) - 44) / 48000, 2), "file": str(path)}, ensure_ascii=False, indent=1))
