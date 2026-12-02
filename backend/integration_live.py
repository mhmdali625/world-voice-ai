"""
REAL integration test of the RUNNING backend over the phone-facing LAN address (APK #8 audit:
tests had run in-process while the phone talked to an old backend).

  1. /health over the LAN: running build == code on disk;
  2. a simulated phone (aiortc WebRTC, like the app) streams the REAL APK #8 kitchen frames:
     kitchen corner (A) ~25 s, then the laptop table held by hand (B) ~25 s;
  3. spoken questions (/ask with audio, as hands-free sends them):
       "What is in front of me?"            -> current view (B), memory not used
       "What was in front of me a moment ago?" -> memory frames from A, never B, not a copy
     (each check uses the real Gemini path: a few requests of the free quota; no voice quota).

Usage (backend started by start_all.ps1):
    .venv\\Scripts\\python integration_live.py [http://192.168.0.105:8000]
"""
import asyncio
import io
import json
import socket
import sys
import time
import wave
from pathlib import Path

import httpx
from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription, VideoStreamTrack
from av import VideoFrame
from PIL import Image

import build_info
import config

HERE = Path(__file__).resolve().parent
FX = HERE / "storage" / "fixtures" / "apk8_frames"
DEVICE = "itest-phone"
H = {"x-wv-token": config.ACCESS_TOKEN} if config.ACCESS_TOKEN else {}
results = []


def check(ok, name, detail=""):
    results.append(bool(ok))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}  -> {detail}", flush=True)


def lan_base() -> str:
    if len(sys.argv) > 1:
        return sys.argv[1].rstrip("/")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("10.255.255.255", 1))
        return f"http://{s.getsockname()[0]}:8000"


class Scenes(VideoStreamTrack):
    """15 fps; scene A (one view, still) then scene B (hand-held: its real frames in turn)."""

    def __init__(self, a: list[Image.Image], b: list[Image.Image], a_seconds: float):
        super().__init__()
        self.a, self.b, self.a_seconds = a, b, a_seconds
        self.t0 = time.time()

    async def recv(self):
        pts, time_base = await self.next_timestamp()
        t = time.time() - self.t0
        image = self.a[int(t / 3) % len(self.a)] if t < self.a_seconds else self.b[int(t / 2) % len(self.b)]
        frame = VideoFrame.from_image(image)
        frame.pts, frame.time_base = pts, time_base
        return frame

    def scene(self) -> str:
        return "A" if time.time() - self.t0 < self.a_seconds else "B"


def drawn_scene(kind: str) -> list[Image.Image]:
    """Hand-held views of a drawn scene (used when the private real frames are not present)."""
    from PIL import ImageDraw
    views = []
    for dx, dy, angle in ((0, 0, 0), (25, -15, 4), (-30, 10, -5)):
        if kind == "fridge":
            im = Image.new("RGB", (640, 480), (205, 200, 190))
            d = ImageDraw.Draw(im)
            d.rectangle((200, 0, 440, 480), fill=(245, 245, 245))
            d.rectangle((410, 120, 425, 260), fill=(150, 150, 150))
        else:
            im = Image.new("RGB", (640, 480), (90, 60, 40))
            d = ImageDraw.Draw(im)
            d.rectangle((0, 300, 640, 480), fill=(150, 110, 70))
            d.rectangle((180, 150, 460, 310), fill=(30, 30, 35))
            d.ellipse((500, 120, 620, 260), fill=(200, 80, 160))
        views.append(im.rotate(angle, translate=(dx, dy), fillcolor=im.getpixel((5, 5))))
    return views


async def question_wav(text: str) -> bytes:
    import local_ai
    pcm, rate = await local_ai.speak_pcm(text, "en")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\0\0" * int(rate * 0.6) + pcm + b"\0\0" * int(rate * 0.8))
    return buf.getvalue()


async def ask(c: httpx.AsyncClient, base: str, wav: bytes) -> dict:
    t = time.perf_counter()
    r = await c.post(base + "/ask", data={"device_id": DEVICE, "speak": "false"},
                     files={"question_audio": ("q.wav", wav, "audio/wav")}, headers=H, timeout=90)
    d = r.json() if r.status_code == 200 else {"error": r.status_code, "text": r.text[:200]}
    d["_s"] = round(time.perf_counter() - t, 1)
    return d


async def main():
    base = lan_base()
    print(f"[integration] backend {base}")
    async with httpx.AsyncClient(timeout=30) as c:
        health = (await c.get(base + "/health")).json()
        check(health.get("build") == build_info.code_hash(),
              "running backend (LAN) is the code on disk", f"running {health.get('build')} / disk {build_info.code_hash()} "
              f"started {health.get('started')}")

        if (FX / "frames.json").is_file():          # private real frames (git-ignored), if present
            meta = json.loads((FX / "frames.json").read_text(encoding="utf-8"))
            a_ids = [m["id"] for m in meta if m["captured_at"] < meta[0]["captured_at"] + 60]
            b_ids = [m["id"] for m in meta if m["id"] not in a_ids]
            load = lambda i: Image.open(FX / f"{i}.jpg").convert("RGB").resize((640, 480))   # noqa: E731
            track = Scenes([load(i) for i in a_ids[1:]], [load(i) for i in b_ids], 25.0)
        else:                                       # public: drawn scenes (white fridge, then a laptop table)
            track = Scenes(drawn_scene("fridge"), drawn_scene("table"), 25.0)
        pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        pc.addTrack(track)
        offer = await pc.createOffer()
        await pc.setLocalDescription(offer)
        r = await c.post(base + "/stream/publish", headers=H,
                         json={"sdp": pc.localDescription.sdp, "type": pc.localDescription.type, "device_id": DEVICE})
        answer = r.json()
        await pc.setRemoteDescription(RTCSessionDescription(sdp=answer["sdp"], type=answer["type"]))
        device = answer.get("device", DEVICE)
        print(f"[integration] streaming real APK #8 frames as '{device}': A (kitchen corner) 25 s, then B (laptop table)")

        now_q = await question_wav("What is in front of me?")
        past_q = await question_wav("What was in front of me a moment ago?")
        started = time.time()
        await asyncio.sleep(47)                             # A 25 s + B ~22 s
        d1 = await ask(c, base, now_q)
        used1 = json.loads(json.dumps(d1.get("evidence") or []))
        check("answer" in d1 and d1.get("memory_used", 0) == 0,
              "current-view question -> answered from the current view (memory used 0)",
              f"{d1.get('_s')} s | {d1.get('basis')} | {str(d1.get('answer', d1))[:90]!r}")
        await asyncio.sleep(3)
        d2 = await ask(c, base, past_q)
        ev = (d2.get("evidence_frames") or []) + (d2.get("memory_frames") or [])
        ages = [e.get("age_s") for e in ev]
        # Each evidence frame is classified by its IMAGE (downloaded from the backend), not its
        # timestamp: frames are stamped on arrival, seconds after the camera made them.
        import assistant_service as asv
        look_a = [asv._look_of(i) for i in track.a]
        look_b = [asv._look_of(i) for i in track.b]
        # EVERY unique frame (evidence + attached candidates, which carry only id/age), by its id.
        unique = {e["id"]: e.get("age_s") for e in ev if e.get("id")}
        kinds, ages = [], list(unique.values())
        for fid in unique:
            # Frame images are served to the laptop itself only (privacy rule): fetched via localhost.
            r = await c.get(f"http://127.0.0.1:8000/memory/frames/{fid}.jpg", headers=H)
            if r.status_code != 200:
                kinds.append("?")
                continue
            lk = asv._look_of(Image.open(io.BytesIO(r.content)))
            sa = max(asv._look_similarity(lk, x) for x in look_a)
            sb = max(asv._look_similarity(lk, x) for x in look_b)
            kinds.append("A" if sa > sb else "B")
        check("answer" in d2 and kinds and all(k == "A" for k in kinds),
              "'what was in front of me a moment ago' -> memory frames of scene A only (by image, none of the current B)",
              f"{d2.get('_s')} s | basis {d2.get('basis')} | evidence {list(zip(ages, kinds))} | "
              f"{str(d2.get('answer', d2))[:90]!r}")
        a1, a2 = set(str(d1.get("answer", "")).lower().split()), set(str(d2.get("answer", "")).lower().split())
        overlap = len(a1 & a2) / max(1, len(a2))
        check(overlap < 0.75, "the 'before' answer is not a copy of the current-view answer", f"word overlap {overlap:.0%}")
        await pc.close()

    print(f"\n{sum(results)}/{len(results)} live integration checks passed")
    return all(results)


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main()) else 1)
