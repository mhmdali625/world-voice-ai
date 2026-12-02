"""
A/B warning voice (approved experiment, no production change):
  A = production backend :8000 unchanged (Fola -> Azure -> Piper, urgent 1.5-s windows)
  B = isolated temporary backend :8010 (copy of the code, own storage/diagnostics, no .env/keys,
      WV_TTS_PROVIDERS=piper)
Same 5 Lebanese warning sentences, 1 trial each per side, sent over the LAN like the phone
(POST /tts/jobs urgent, GET the audio). A-requests 25 s apart (max 5 Gemini TTS attempts).
Measures first audio byte and complete audio; saves every WAV for listening.

Usage: .venv\\Scripts\\python bench_warning_voice_ab.py <out_dir>
"""
import asyncio
import socket
import struct
import sys
import time
from pathlib import Path

import httpx

import config

SENTENCES = ["انتبه: في باب مسكّر قدّامك.", "انتبه: في برّاد قدّامك.", "انتبه: في طاولة المطبخ قدّامك.",
             "انتبه: في كرسي عاليمين.", "انتبه: في درج قدّامك."]
OUT = Path(sys.argv[1])
OUT.mkdir(parents=True, exist_ok=True)


def lan_ip() -> str:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]


def fixed_wav(data: bytes) -> bytes:
    """A live stream declares a huge length: rewrite the sizes so any player opens the file."""
    if data[:4] != b"RIFF" or len(data) < 44:
        return data
    return data[:4] + struct.pack("<I", len(data) - 8) + data[8:40] + struct.pack("<I", len(data) - 44) + data[44:]


async def trial(c, base, headers, side, n, text) -> dict:
    t0 = time.perf_counter()
    job = (await c.post(base + "/tts/jobs", headers=headers,
                        json={"text": text, "language": "ar-LB", "urgent": True})).json()
    first, audio = None, b""
    async with c.stream("GET", base + job["audio_path"], headers=headers) as s:
        async for chunk in s.aiter_bytes():
            first = first or time.perf_counter() - t0
            audio += chunk
    total = time.perf_counter() - t0
    st = (await c.get(base + job["status_path"], headers=headers)).json()
    (OUT / f"{side}_{n + 1}_{st.get('provider')}.wav").write_bytes(fixed_wav(audio))
    return {"side": side, "n": n + 1, "first_s": round(first or -1, 2), "total_s": round(total, 2),
            "provider": st.get("provider"), "audio_s": round(max(0, len(audio) - 44) / 48000, 2)}


async def main():
    ip = lan_ip()
    a_base, b_base = f"http://{ip}:8000", f"http://{ip}:8010"
    ha = {"x-wv-token": config.ACCESS_TOKEN} if config.ACCESS_TOKEN else {}
    rows = []
    async with httpx.AsyncClient(timeout=60) as c:
        for n, text in enumerate(SENTENCES):
            rows.append(await trial(c, b_base, {}, "B", n, text))          # Piper only (local)
            rows.append(await trial(c, a_base, ha, "A", n, text))          # production chain
            print(rows[-2], "\n", rows[-1], flush=True)
            if n < len(SENTENCES) - 1:
                await asyncio.sleep(25)                                    # Gemini TTS rate limit
    for side in ("A", "B"):
        r = sorted(x["first_s"] for x in rows if x["side"] == side)
        t = sorted(x["total_s"] for x in rows if x["side"] == side)
        print(f"{side}: first audio median {r[len(r) // 2]:.2f} s, worst {r[-1]:.2f} s | "
              f"complete audio median {t[len(t) // 2]:.2f} s, worst {t[-1]:.2f} s | providers "
              f"{[x['provider'] for x in rows if x['side'] == side]}")

asyncio.run(main())
