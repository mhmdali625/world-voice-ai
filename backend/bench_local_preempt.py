"""
Does stopping a background analysis free the local model for a question?
(llama-server serves one request at a time.)  Uses the running local server (:8091).

  A. question while a frame analysis runs            -> waits behind it (the 43-s case)
  B. same, but the analysis is cancelled first       -> the question should start at once
Usage: .venv\\Scripts\\python bench_local_preempt.py
"""

import asyncio
import io
import time

from PIL import Image

import local_ai
from test_assistant_flow import draw_scene


def jpeg(im: Image.Image, side: int) -> bytes:
    im = im.convert("RGB")
    im.thumbnail((side, side))
    b = io.BytesIO()
    im.save(b, format="JPEG", quality=80)
    return b.getvalue()


FRAME = jpeg(draw_scene("door", 2), 1024)
# a DIFFERENT image for every question: no prompt/image cache can make one case look faster
VIEWS = iter([jpeg(draw_scene(k, j), 1024) for k, j in
              (("wall", 1), ("cafe", 1), ("exit", 3), ("cafe", 4), ("exit", 5), ("cafe", 5))])
QUESTION = "What does the sign in front of me say?"


async def ask() -> float:
    t = time.perf_counter()
    await local_ai.ask_vlm(local_ai.LOCAL_RULES, QUESTION, next(VIEWS), "")
    return time.perf_counter() - t


async def main() -> None:
    await ask()                                       # warm-up (model load, first image)
    idle = (await ask() + await ask()) / 2
    print(f"question on an idle local model (avg of 2): {idle:.1f} s", flush=True)

    bg = asyncio.ensure_future(local_ai.analyze_frame(FRAME))
    await asyncio.sleep(2.0)
    waited = await ask()
    await asyncio.gather(bg, return_exceptions=True)
    print(f"A. question while a background analysis runs: {waited:.1f} s", flush=True)

    bg = asyncio.ensure_future(local_ai.analyze_frame(FRAME))
    await asyncio.sleep(2.0)
    bg.cancel()                                       # what memory.preempt_local() does
    await asyncio.gather(bg, return_exceptions=True)
    preempted = await ask()
    print(f"B. question after stopping the background analysis: {preempted:.1f} s", flush=True)
    print(f"\nsaved by preemption: {waited - preempted:.1f} s | B vs idle: +{preempted - idle:.1f} s "
          f"({'llama-server dropped the cancelled generation' if preempted < idle + 3 else 'the cancelled generation still ran'})")


if __name__ == "__main__":
    asyncio.run(main())
