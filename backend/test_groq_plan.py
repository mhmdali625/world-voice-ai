"""
Groq request plans under the per-minute token budget (offline: no request is sent).
Usage: .venv\\Scripts\\python test_groq_plan.py
"""

import asyncio
import io
import sys
import time

from PIL import Image

import assistant_service as a
import groq_vision as g

results = []


def check(ok, name, detail=""):
    results.append(bool(ok))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}  -> {detail}", flush=True)


def jpeg(w, h):
    b = io.BytesIO()
    Image.new("RGB", (w, h), (120, 120, 120)).save(b, format="JPEG")
    return b.getvalue()


CURRENT = jpeg(1024, 576)
INDEX = [f"- S{i}, about {i * 20} seconds ago: a corridor with a sign | text: 'ROOM {i}' | objects: door, sign"
         for i in range(1, 15)]


async def plan(used_tokens: int, max_wait: float = 15.0, memory=None, picked=()):
    g._token_log[:] = [(time.time() - 30, used_tokens)] if used_tokens else []
    return await a._choose_groq_plan("What does the sign say?", "en", CURRENT, list(picked), memory,
                                     a._memory_text(INDEX, [], time.time()), INDEX, [], "Earlier: hello",
                                     time.time(), max_wait)


async def main():
    p = await plan(0)
    check(p["name"] == "full" and p["wait"] == 0, "budget free -> full request, no wait", f"{p['name']}, {p['tokens']} tokens")
    full = p["tokens"]
    p = await plan(g.TOKENS_PER_MINUTE - full + 150)
    check(p["name"] != "full" and p["wait"] == 0, "budget nearly used -> leaner request sent at once",
          f"{p['name']}, {p['tokens']} tokens (full {full})")
    body_images = [c for c in p["body"]["messages"][1]["content"] if c.get("type") == "image_url"]
    check(len(body_images) == 1 and body_images[0]["image_url"]["url"].endswith(g._data_uri(CURRENT)[-40:]),
          "current view kept, full resolution (OCR / obstacles)", "")
    try:
        p = await plan(g.TOKENS_PER_MINUTE, max_wait=2.0)
        check(False, "budget used up, short time left -> no long wait", f"chose {p['name']} wait {p['wait']:.0f} s")
    except g.GroqUnavailable as e:
        check(True, "budget used up, short time left -> fails fast (honest answer, no long wait)", str(e)[:70])
    shots = [({"captured_at": time.time() - 60 * i, "text": f"ROOM {i}"}, None) for i in (1, 2, 3)]
    # memory plans need real image paths: build 3 small frames on disk
    import tempfile, os
    tmp = tempfile.mkdtemp()
    picked = []
    for i, (f, _) in enumerate(shots):
        path = os.path.join(tmp, f"{i}.jpg")
        Image.new("RGB", (640, 360), (40 * i, 80, 120)).save(path)
        picked.append((f, path))
    mem = await a._memory_collage(picked, time.time())
    g._token_log[:] = []
    full_mem = await plan(0, memory=mem, picked=picked)
    p = await plan(g.TOKENS_PER_MINUTE - full_mem["tokens"] + 150, memory=mem, picked=picked)
    check(p["name"] in ("memory index 8 lines", "2 best memory frames", "best memory frame only") and p["wait"] == 0,
          "past question, budget short -> fewer memory frames / shorter index, sent at once",
          f"{p['name']}, {p['tokens']} tokens (full {full_mem['tokens']})")
    g._token_log[:] = []


asyncio.run(main())
print(f"\n{sum(results)}/{len(results)} Groq plan checks passed")
sys.exit(0 if all(results) else 1)
