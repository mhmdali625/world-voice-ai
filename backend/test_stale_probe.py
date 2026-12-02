"""
Stale frame after a camera restart must not take the obstacle-check slot (offline, mocked).

APK #12 phone test (30 Nov 2026, 20:41:25-20:41:50): the first frame stored after the camera
restarted was left over from the PREVIOUS camera session (captured ~20:36:59, 273 s old). Its
obstacle check made a vision request, was discarded as stale (hazards.MAX_FRAME_AGE_S = 45 s),
and still took the 10-s check slot: the live door was checked ~13 s later than possible.
memory_service._keep now skips the check for a frame older than MAX_FRAME_AGE_S.

Every analyzer is mocked: the check itself (_probe_call), the vision chain, Groq and the client
all count calls or raise - no Gemini / Groq / Azure request is possible.

  python test_stale_probe.py
  WV_TEST_BACKEND_DIR=<folder> python test_stale_probe.py   (mutation check: an older backend copy)
"""
import os as _os, sys as _sys, tempfile as _tempfile
_os.environ["WV_DIAG_DIR"] = _tempfile.mkdtemp(prefix="wv_test_diag_")
_os.environ["WV_QUOTA_STATE"] = _os.path.join(_tempfile.mkdtemp(prefix="wv_test_quota_"), "quota_state.json")
for _k in ("GEMINI_API_KEY", "GROQ_API_KEY", "AZURE_SPEECH_KEY", "ELEVENLABS_API_KEY"):
    _os.environ[_k] = ""
_os.environ["WV_NET_PROBE_HOSTS"] = "127.0.0.1:9"
if _os.environ.get("WV_TEST_BACKEND_DIR"):
    _sys.path.insert(0, _os.environ["WV_TEST_BACKEND_DIR"])

import asyncio
import json
import time
from pathlib import Path

from PIL import Image, ImageDraw

import groq_vision
import hazards
import memory_service as m
import vision

RESULTS = []


def check(ok, name, detail=""):
    RESULTS.append(bool(ok))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}{('  -> ' + str(detail)) if detail and not ok else ''}", flush=True)


# ---- nothing may leave the laptop ----
EXTERNAL = []


async def _no_vision(*a, **k):
    EXTERNAL.append("vision.generate")
    raise AssertionError("vision.generate called")


async def _no_groq(*a, **k):
    EXTERNAL.append("groq")
    raise AssertionError("groq called")


vision.generate = _no_vision
groq_vision.analyze_frame = _no_groq


class NoClient:
    """A client object (so a check is 'allowed'), but any use of it is recorded and fails."""
    def __getattr__(self, name):
        EXTERNAL.append(f"client.{name}")
        raise AssertionError(f"client.{name} used")


DOOR = {"label_en": "closed door", "label_fr": "porte fermée", "label_ar": "باب مغلق", "label_lb": "باب مسكّر",
        "position": "ahead", "in_path": True, "certain": True}


def frame_image(seed: int) -> Image.Image:
    img = Image.new("RGB", (640, 480), (120 + seed % 60, 110, 100))
    d = ImageDraw.Draw(img)
    for i in range(0, 640, 40):
        d.line([(i, 0), (i + seed % 30, 480)], fill=(30, 30, 30), width=3)
    d.rectangle([220, 80, 420, 470], outline=(20, 20, 20), width=6)
    return img


def sample(age_s: float, seed: int) -> dict:
    return {"image": frame_image(seed), "at": time.time() - age_s, "sharpness": 80.0, "brightness": 120.0,
            "edges": 12.0, "novelty": 64, "reason": "new view"}


def diag_events() -> list[dict]:
    out = []
    for f in Path(_os.environ["WV_DIAG_DIR"]).glob("*.jsonl"):
        out += [json.loads(line) for line in f.read_text(encoding="utf-8").splitlines() if line.strip()]
    return out


def make_service(tmp: Path):
    svc = m.MemoryService()
    svc.store = m.MemoryStore(tmp / "test.db")
    svc.client = NoClient()
    calls = []

    async def fake_probe_call(jpeg):                  # the mocked analyzer
        calls.append(len(jpeg))
        return [dict(DOOR)], "mock", ""

    considered = []

    async def spy_consider(found, row, path=""):       # where a real result would go
        considered.append((row["id"], path, [h["label_en"] for h in found]))

    svc._probe_call = fake_probe_call
    svc._probe_unavailable = lambda: ""               # a model is "available" (no quota state)
    svc._consider_hazards = spy_consider
    return svc, calls, considered


async def settle():
    for _ in range(10):
        await asyncio.sleep(0.01)


async def main():
    tmp = Path(_tempfile.mkdtemp(prefix="wv_stale_test_"))
    m.FRAMES_DIR = tmp / "frames"
    m.FRAMES_DIR.mkdir(parents=True, exist_ok=True)
    print(f"[0] limit used: hazards.MAX_FRAME_AGE_S = {hazards.MAX_FRAME_AGE_S} s, "
          f"check interval {m.HAZARD_PROBE_INTERVAL_S} s")

    print("[1] stale frame from the previous camera session (273 s old)")
    svc, calls, considered = make_service(tmp)
    check(svc._probe_allowed(), "1a. before: a check is allowed (slot free)")
    slot_before = svc._last_probe
    await svc._keep(sample(273, 1), "s1", "phone-test")
    await settle()
    check(len(calls) == 0, "1b. no obstacle analysis for the stale frame (mocked analyzer not called)", calls)
    check(not EXTERNAL, "1c. no vision / Groq / client call at all", EXTERNAL)
    check(svc._last_probe == slot_before, "1d. the 10-s check slot was NOT consumed",
          f"{slot_before} -> {svc._last_probe}")
    check(svc._probe_allowed(), "1e. a check is still allowed right after it (live view not blocked)")
    ev = [e for e in diag_events() if e.get("event") == "probe_skipped" and "stale frame" in str(e.get("why", ""))]
    check(len(ev) == 1 and ev[0].get("device") == "phone-test", "1f. diagnostics record why it was not checked",
          ev)
    rows = await svc.store.run(svc.store._pending, 10)
    check(len(rows) == 1, "1g. the frame itself is still kept in memory (only its obstacle check is skipped)",
          len(rows))

    print("[2] the first FRESH frame right after it is checked at once")
    n_before = len(calls)
    await svc._keep(sample(0.2, 2), "s1", "phone-test")
    await settle()
    newest = max(await svc.store.run(svc.store._pending, 10), key=lambda r: r["captured_at"])
    check(len(calls) == n_before + 1, "2a. the FRESH frame itself is analysed immediately (no 10-s wait)",
          (n_before, calls))
    check(time.time() - svc._last_probe < 2, "2b. the fresh check takes the slot as before")
    check(len(considered) == 1 and considered[0][0] == newest["id"]
          and considered[0][1] == "obstacle check (stored frame)" and considered[0][2] == ["closed door"],
          "2c. the fresh frame's result goes to the warning rules unchanged", considered)

    print("[3] unchanged behaviour for fresh frames")
    await svc._keep(sample(0.1, 3), "s1", "phone-test")
    await settle()
    check(len(calls) == 1, "3a. a second fresh frame within 10 s is NOT checked (interval unchanged)", calls)
    svc._last_probe = time.time() - m.HAZARD_PROBE_INTERVAL_S - 1
    await svc._keep(sample(44.0, 4), "s1", "phone-test")
    await settle()
    check(len(calls) == 2, "3b. a frame 44 s old (within the 45-s limit) is still checked", calls)
    svc._last_probe = time.time() - m.HAZARD_PROBE_INTERVAL_S - 1
    slot = svc._last_probe
    await svc._keep(sample(46.0, 5), "s1", "phone-test")
    await settle()
    check(len(calls) == 2 and svc._last_probe == slot, "3c. a frame 46 s old is not checked and keeps the slot free",
          (calls, slot, svc._last_probe))
    await svc._keep(sample(0.0, 6), "s1", "phone-test")
    await settle()
    check(len(calls) == 3, "3d. ...and the next fresh frame is checked at once", calls)

    print("[4] nothing left the laptop")
    check(not EXTERNAL, "4a. zero external calls during the whole test", EXTERNAL)
    svc.store.db.close()


asyncio.run(main())
passed = sum(RESULTS)
print(f"\n{passed}/{len(RESULTS)} stale-frame checks passed")
_sys.exit(0 if passed == len(RESULTS) else 1)
