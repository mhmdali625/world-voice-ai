"""
REAL integration (running backend, LAN): warnings are HELD while the phone plays its answer
(APK #9: a cabinet warning cut an answer that never resumed), and delivered again afterwards.

Usage (backend started by start_all.ps1): .venv\\Scripts\\python integration_warning_hold.py
"""
import asyncio
import sys
import time

import httpx
from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription

from integration_live import DEVICE, H, Scenes, drawn_scene, lan_base, question_wav

results = []


def check(ok, name, detail=""):
    results.append(bool(ok))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}  -> {detail}", flush=True)


async def main() -> bool:
    base = lan_base()
    async with httpx.AsyncClient(timeout=60) as c:
        pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        pc.addTrack(Scenes(drawn_scene("table"), drawn_scene("table"), 0))
        offer = await pc.createOffer()
        await pc.setLocalDescription(offer)
        r = (await c.post(base + "/stream/publish", headers=H, json={
            "sdp": pc.localDescription.sdp, "type": pc.localDescription.type, "device_id": DEVICE})).json()
        await pc.setRemoteDescription(RTCSessionDescription(sdp=r["sdp"], type=r["type"]))
        await asyncio.sleep(4)

        r = await c.post(base + "/ask", headers=H, data={"device_id": DEVICE, "speak": "true"},
                         files={"question_audio": ("q.wav", await question_wav("What is in front of me?"), "audio/wav")})
        d = r.json()
        job = (d.get("speech") or {}).get("id")
        check(r.status_code == 200 and job, "spoken question answered with a voice job", str(d.get("answer"))[:70])

        polls = []

        async def poll_during():
            for _ in range(60):
                a = (await c.get(base + f"/memory/alerts?device={DEVICE}", headers=H)).json()
                polls.append((time.perf_counter(), a.get("held")))
                if a.get("held") and len(polls) % 8 == 0:
                    print("    hold", round(time.perf_counter() - t0_ref[0], 1), a.get("hold"), flush=True)
                await asyncio.sleep(0.5)

        t0_ref = [time.perf_counter()]
        poller = asyncio.create_task(poll_during())
        t0 = time.perf_counter()
        audio = 0
        first = None
        async with c.stream("GET", base + f"/tts/jobs/{job}/audio", headers=H) as s:     # the phone's player
            async for chunk in s.aiter_bytes():
                first = first or time.perf_counter()     # playback starts with the first audio bytes
                audio += len(chunk)
        played = audio / 48000                                    # 24 kHz 16-bit mono
        await asyncio.sleep(max(0.0, first + played - time.perf_counter()) + 2.5)        # playback time + 1 s
        await poller
        during = [h for t, h in polls if first <= t < first + played - 0.5]
        after = [h for t, h in polls if t > first + played + 1.5]
        check(during and all(h == "answer playing" for h in during),
              "warnings HELD while the answer plays", f"{len(during)} polls during {played:.1f} s of audio")
        check(after and not any(after), "warnings delivered again after the answer", f"{len(after)} polls after")
        await pc.close()
    print(f"\n{sum(results)}/{len(results)} warning-hold integration checks passed")
    return all(results)


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main()) else 1)
