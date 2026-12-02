"""
Camera stream stability under a real hands-free session (regression for the APK #3 loop:
"camera on -> black -> connecting -> camera on ..." while nobody stopped the camera).

A simulated phone streams 720x1280 @ 15 fps (changing scene: memory, local analysis and the
hazard probe all run) and asks a spoken question every 12 s with speech (recording ->
processing -> voice), for DURATION seconds. Meanwhile it applies the app's stall watchdog
exactly as written in APK #3 (poll /stream/status every 4 s; "frozen" = stalled or last frame
> 6 s; 2 frozen polls in a row -> restart the camera) and records what that rule WOULD do.

Pass criteria (the phone keeps sending all the time):
  * the phone's WebRTC connection never leaves "connected"
  * the server never reports the stream stalled / frames older than 6 s
  * the APK #3 watchdog rule would never restart the camera
  * every question is answered
Usage: .venv\\Scripts\\python test_stream_stability.py [seconds]   (default 150; Groq/Gemini + Azure voice)
"""

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx
from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription, VideoStreamTrack
from av import VideoFrame
from PIL import Image

from test_assistant_flow import draw_scene
from test_helpers import wipe
from test_live_latency import free_port

HERE = Path(__file__).resolve().parent
DURATION = float(sys.argv[1]) if len(sys.argv) > 1 else 150
QUESTIONS = sorted((HERE / "test_audio" / "questions").glob("*.wav"))
results: list[tuple[bool, str, str]] = []


def check(ok, name, detail=""):
    results.append((bool(ok), name, detail))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}  -> {detail}", flush=True)


class PhoneCamera(VideoStreamTrack):
    """720x1280 portrait frames; the scene changes every 8 s like a walking user."""

    def __init__(self):
        super().__init__()
        self.kinds = ["door", "cafe", "exit", "wall"]
        self.t0 = time.time()

    async def recv(self):
        pts, time_base = await self.next_timestamp()
        kind = self.kinds[int((time.time() - self.t0) / 8) % len(self.kinds)]
        img = draw_scene(kind, int(time.time() * 3) % 6).resize((720, 1280))
        frame = VideoFrame.from_image(img)
        frame.pts, frame.time_base = pts, time_base
        return frame


async def main() -> None:
    store = HERE / "storage" / "memory_stability_test"
    wipe(store)
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    log = open(HERE / "test_stream_stability_server.log", "w", encoding="utf-8")
    server = subprocess.Popen(
        [str(HERE / ".venv" / "Scripts" / "python.exe"), "-m", "uvicorn", "main:app", "--host", "127.0.0.1",
         "--port", str(port)], cwd=HERE, stdout=log, stderr=subprocess.STDOUT,
        env={**os.environ, "PYTHONIOENCODING": "utf-8", "WV_MEMORY_DIR": str(store),
             "WV_TTS_PROVIDERS": os.environ.get("WV_TEST_TTS_PROVIDERS", "azure")})
    states: list[tuple[float, str]] = []
    polls: list[dict] = []
    asks: list[tuple[int, float]] = []
    would_restart = 0
    phone = None
    try:
        async with httpx.AsyncClient(timeout=90) as c:
            for _ in range(120):
                try:
                    await c.get(base + "/health")
                    break
                except httpx.HTTPError:
                    await asyncio.sleep(0.25)
            phone = RTCPeerConnection(RTCConfiguration(iceServers=[]))
            phone.addTrack(PhoneCamera())

            @phone.on("connectionstatechange")
            def _state():
                states.append((time.time(), phone.connectionState))

            await phone.setLocalDescription(await phone.createOffer())
            a = (await c.post(base + "/stream/publish", json={"sdp": phone.localDescription.sdp,
                 "type": phone.localDescription.type, "device_id": "phone"})).json()
            await phone.setRemoteDescription(RTCSessionDescription(sdp=a["sdp"], type=a["type"]))
            await asyncio.sleep(4)
            end = time.time() + DURATION

            async def watchdog():
                nonlocal would_restart
                frozen_checks = 0
                while time.time() < end:
                    await asyncio.sleep(4)
                    t = time.perf_counter()
                    s = (await c.get(base + "/stream/status?device=phone")).json()
                    s["poll_s"] = round(time.perf_counter() - t, 2)
                    polls.append(s)
                    frozen = bool(s.get("stalled")) or (s.get("last_frame_age_s") or 0) > 6
                    frozen_checks = frozen_checks + 1 if frozen else 0
                    if frozen_checks >= 2:                       # APK #3 rule -> camera restart
                        would_restart += 1
                        frozen_checks = 0

            async def hands_free():
                i = 0
                while time.time() < end - 10:
                    wav = QUESTIONS[i % len(QUESTIONS)]
                    t = time.perf_counter()
                    r = await c.post(base + "/ask", data={"device_id": "phone", "speak": "true"},
                                     files={"question_audio": (wav.name, wav.read_bytes(), "audio/wav")})
                    asks.append((r.status_code, round(time.perf_counter() - t, 1)))
                    if r.status_code == 200 and r.json().get("speech"):
                        # the phone plays the answer: wait for the speech job like the player does
                        for _ in range(60):
                            j = (await c.get(base + r.json()["speech"]["status_path"])).json() \
                                if r.json()["speech"].get("status_path") else {"done": True}
                            if j.get("done"):
                                break
                            await asyncio.sleep(0.5)
                    i += 1
                    await asyncio.sleep(12)

            await asyncio.gather(watchdog(), hands_free())
            session_states = list(states)                    # before the test closes the phone itself
            log.flush()
            session_log = (HERE / "test_stream_stability_server.log").read_text(encoding="utf-8", errors="replace")
    finally:
        if phone:
            await phone.close()
        server.terminate()
        server.wait(15)
        log.close()
        wipe(store)

    left_connected = [s for _, s in session_states if s not in ("connecting", "connected")]
    stalled = [p for p in polls if p.get("stalled") or (p.get("last_frame_age_s") or 0) > 6]
    ages = [p.get("last_frame_age_s") or 0 for p in polls]
    lags = [p.get("server_loop_lag_max_s") or 0 for p in polls]
    fps = [p.get("fps") for p in polls if p.get("fps")]
    print(f"\n{len(polls)} status polls, {len(asks)} questions, phone states {[s for _, s in session_states]}")
    check(not left_connected, "phone WebRTC connection stays connected (no disconnected/failed/closed)",
          f"{left_connected or 'always connected'}")
    check(not stalled, "server never reports the stream stalled / frames older than 6 s",
          f"max last-frame age {max(ages, default=0)} s, max server loop lag {max(lags, default=0)} s, "
          f"slowest status poll {max((p['poll_s'] for p in polls), default=0)} s, fps {min(fps, default=0)}-{max(fps, default=0)}")
    check(would_restart == 0, "APK #3 stall watchdog would NOT restart a healthy camera", f"{would_restart} restarts")
    check(asks and all(code == 200 for code, _ in asks), "every hands-free question answered",
          f"{[code for code, _ in asks]} in {[s for _, s in asks]} s")
    check("track ended" not in session_log and "publisher closed" not in session_log,
          "server log: the stream was never closed during the session", "")
    passed = sum(ok for ok, _, _ in results)
    print(f"\n{passed}/{len(results)} stream stability checks passed")
    sys.exit(0 if passed == len(results) else 1)


if __name__ == "__main__":
    asyncio.run(main())
