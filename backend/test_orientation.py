"""
Camera frame orientation (phone UI locked to portrait, phone held sideways).

The phone reports how it is physically held; the server turns frames upright
ONCE where they become images. Checked: the frames given to memory / warnings
(sampler) and to questions (fresh_image) are upright for 0/90/180/270, no
double rotation, endpoint validation, cost of the turn.

Usage: .venv\\Scripts\\python test_orientation.py      (offline, no AI)
"""

import asyncio
import sys
import time

from av import VideoFrame
from fastapi.testclient import TestClient
from PIL import Image

import stream_service as ss

results = []


def check(ok, name, detail=""):
    results.append(bool(ok))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}  -> {detail}", flush=True)


def world() -> Image.Image:
    """Upright scene: sky (blue) on top, floor (brown) at the bottom, a red sign top-left."""
    im = Image.new("RGB", (1280, 720), (150, 90, 40))
    im.paste((60, 120, 230), (0, 0, 1280, 300))
    im.paste((220, 20, 20), (40, 40, 240, 140))
    return im


# What a portrait-locked phone sends when held at each physical rotation
# (rotation = degrees counter-clockwise that make it upright again).
SEEN_BY_PHONE = {0: lambda im: im, 90: lambda im: im.transpose(Image.Transpose.ROTATE_270),
                 180: lambda im: im.transpose(Image.Transpose.ROTATE_180),
                 270: lambda im: im.transpose(Image.Transpose.ROTATE_90)}


def upright_ok(im: Image.Image) -> bool:
    w, h = im.size
    sky, floor, sign = im.getpixel((w // 2, 20)), im.getpixel((w // 2, h - 20)), im.getpixel((100, 80))
    return (w, h) == (1280, 720) and sky[2] > 200 and floor[0] > 120 and floor[2] < 80 and sign[0] > 200


class FakeTrack:
    def __init__(self, image):
        self.frame = VideoFrame.from_image(image)
        self.n = 0

    async def recv(self):
        self.n += 1
        if self.n > 3:
            raise ss.MediaStreamError() if hasattr(ss, "MediaStreamError") else RuntimeError("end")
        await asyncio.sleep(ss.SAMPLE_INTERVAL_S + 0.01)
        return self.frame


async def sampler_and_question(rotation: int) -> tuple[bool, bool]:
    got = []

    async def memory_callback(image, at, session, device):
        got.append(image)

    stream = ss.DeviceStream("phone", [memory_callback])
    stream.rotation = rotation
    await stream._tap(FakeTrack(SEEN_BY_PHONE[rotation](world())), "s1")
    await asyncio.sleep(0.05)
    fresh = stream.fresh_image()
    return bool(got) and all(upright_ok(i) for i in got) and upright_ok(stream.latest[0]), \
        fresh is not None and upright_ok(fresh[0])


async def main() -> None:
    print("\n[1] Frames for memory/warnings/dashboard and for questions are upright", flush=True)
    for rotation in (0, 90, 180, 270):
        sampled, question = await sampler_and_question(rotation)
        check(sampled and question, f"phone held at {rotation:3d} deg -> AI gets an upright picture",
              f"memory/warnings/dashboard {sampled}, question frame {question}")

    print("\n[2] No double rotation", flush=True)
    stream = ss.DeviceStream("phone", [])
    check(stream.rotation == 0 and stream.upright(world()) is not None and upright_ok(stream.upright(world())),
          "default 0 deg: frames untouched", "")
    stream.rotation = 90
    once = stream.upright(SEEN_BY_PHONE[90](world()))
    check(upright_ok(once) and not upright_ok(stream.upright(once)), "turned exactly once (a second turn would be wrong)", "")

    print("\n[3] Cost", flush=True)
    frame = SEEN_BY_PHONE[90](world())
    t = time.perf_counter()
    for _ in range(50):
        stream.upright(frame)
    ms = (time.perf_counter() - t) / 50 * 1000
    check(ms < 15, "lossless transpose of a 720x1280 frame is cheap", f"{ms:.1f} ms per frame (1 sample/s)")


asyncio.run(main())

print("\n[4] Endpoint", flush=True)
from fastapi import FastAPI  # noqa: E402

app = FastAPI()
app.include_router(ss.router)
with TestClient(app) as c:
    r = c.post("/stream/orientation", json={"device_id": "phone", "rotation": 45})
    check(r.status_code == 422, "invalid rotation (45) refused", str(r.status_code))
    r = c.post("/stream/orientation", json={"device_id": "nobody", "rotation": 90})
    check(r.status_code == 409, "phone not streaming -> 409 (nothing stored)", str(r.status_code))
    ss.hub.devices["phone"] = ss.DeviceStream("phone", [])
    r = c.post("/stream/orientation", json={"device_id": "phone", "rotation": 270})
    s = c.get("/stream/status?device=phone").json()
    check(r.status_code == 200 and s.get("rotation") == 270, "rotation stored and shown in /stream/status (dashboard)",
          f"{r.status_code} rotation={s.get('rotation')}")
    del ss.hub.devices["phone"]

print(f"\n{sum(results)}/{len(results)} orientation checks passed")
sys.exit(0 if all(results) else 1)
