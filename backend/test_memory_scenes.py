"""
"What was in front of me just now?" - scene choice for spoken questions (offline, no model).
Rebuilt from the real phone memory of 2026-11-28 (APK #4 test): a long look at wooden
shelves, then the camera moved to a sofa with a laptop. Old behaviour: the 8-s-old
frame of the NEW view (not analysed yet) was attached as "the past" and the answer was
"a laptop".
Usage: .venv\\Scripts\\python test_memory_scenes.py
"""

import asyncio
import sys

import assistant_service as a
import memory_service as m

results = []
SOFA, SOFA2, SHELF, SHELF2 = 0x0F0F0F0F0F0F0F0F, 0x0F0F0F0F0F0F0FFF, 0xF0F0F0F000000000, 0xF0F0F0F000000003


def check(ok, name, detail=""):
    results.append(bool(ok))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}  -> {detail}", flush=True)


def frame(fid, age, now, dh, status="analyzed", objects=(), caption=""):
    return {"id": fid, "captured_at": now - age, "status": status, "dhash": f"{dh:016x}",
            "caption": caption if status == "analyzed" else "", "text": "",
            "objects": list(objects) if status == "analyzed" else [], "image_url": ""}


async def scenes(frames, now, live):
    async def recent(*_a, **_k):
        return frames
    a.memory.recent = recent
    m.live_hash = lambda device: live
    return await a.fast_memory(now, "phone")


async def main():
    now = 10_000.0
    shelf = dict(objects=["shelving unit", "plant", "basket", "plate", "frame"],
                 caption="A dark wooden shelving unit with decorative items")
    shelf_b = dict(objects=["plant", "vase", "shelves", "picture", "frame", "basket", "plate"],
                   caption="A dark wooden shelving unit with a vase")
    # Case 13:06:32: live = sofa; frames 5 s and 8 s ago show the sofa (pending);
    # the shelves 26-33 s ago (analysed by the local model, objects worded differently).
    frames = [frame("f5", 5, now, SOFA, "pending"), frame("f8", 8, now, SOFA2, "pending"),
              frame("s26", 26, now, SHELF, objects=shelf_b["objects"], caption=shelf_b["caption"]),
              frame("s33", 33, now, SHELF2, objects=shelf["objects"], caption=shelf["caption"])]
    att, info, lines, _ = await scenes(frames, now, SOFA)
    check(att and att[0]["id"] in ("s26", "s33"), "13:06 case: the shelf scene is attached first",
          f"attached {[f['id'] for f in att]} | {info}")
    check(not any(f["id"] in ("f5", "f8") for f in att), "13:06 case: frames of the live view are never 'the past'",
          "")
    check(sum("shelving" in line for line in lines) == 1, "the two shelf frames form ONE scene", lines[-1][:80])
    check("STILL IN VIEW" in lines[0], "the live view is labelled as the current view", lines[0][:80])

    # Case 13:08:02: the camera turned (two short transitional frames 13-14 s ago, different
    # views), after looking at the shelves from 65 s until 32 s ago.
    frames = [frame("c6", 6, now, SOFA, "pending"), frame("c11", 11, now, SOFA2, "pending"),
              frame("t13", 13, now, 0x123456789ABCDEF0, "pending"),
              frame("r32", 32, now, SHELF, "pending"),
              frame("s56", 56, now, SHELF2, objects=shelf["objects"] + ["laptop"], caption=shelf["caption"]),
              frame("s65", 65, now, SHELF, objects=shelf_b["objects"], caption=shelf_b["caption"]),
              frame("l85", 85, now, 0x00FF00FF00FF00FF, objects=["laptop", "sofa", "curtain"],
                    caption="A laptop screen in the foreground")]
    att, info, lines, _ = await scenes(frames, now, SOFA)
    check(att and att[0]["id"] in ("r32", "s56", "s65"),
          "13:08 case: the long-looked-at shelf scene first, not the 13-s transition frame",
          f"attached {[f['id'] for f in att]}")
    shelf_line = next((line for line in lines if "shelving" in line), "")
    check("looked at for about" in shelf_line, "the shelf scene says how long it was looked at", shelf_line[:110])

    # APK #5 case (15:04, "شو كان في قدامي من شوي؟" -> "a laptop"): the memory keeps a steady
    # view ONCE, so a 15-s look at the shelves is ONE pending frame; the turn to the sofa passed
    # the laptop (one frame 21 s ago, then the sofa 18 s ago). The shelves (stayed ~15 s) must be
    # attached, not the laptop passed for 3 s.
    frames = [frame("v4", 4, now, SOFA, "pending"),
              frame("v18", 18, now, SOFA2, "pending"),
              frame("lap21", 21, now, 0x00FF00FF00FF00FF, "pending"),
              frame("shelf36", 36, now, SHELF, "pending")]
    att, _, lines, _ = await scenes(frames, now, SOFA)
    check(att and att[0]["id"] == "shelf36",
          "APK #5 case: ONE frame of a 15-s look (pending) beats the laptop passed while turning",
          f"attached {[f['id'] for f in att]}")
    lap_line = next((line for line in lines if "21 seconds" in line or "S2" in line), "")
    # (Index no longer labels turning frames - APK #9: only usable evidence is listed.) Behaviour:
    # the 15-s look is MEMORY 1, the 3-s turning frame never is.
    check(any("MEMORY 1" in line and "looked at for about 15 s" in line for line in lines),
          "the long look is MEMORY 1 in the index (the turn frame is not)", " | ".join(x[:60] for x in lines))

    # APK #6 case (17:24:07, "شو كان في من شوي قدامي" -> sofa + shelves mixed): rebuilt from the
    # Q&A record (captions / objects of the real frames; fingerprints of a hand-held camera, the
    # sofa views 13-26 bits apart). Shelves looked at 17:23:12-17:23:35, then the sofa until now.
    sofa_v = [SOFA ^ m for m in (0x0000000000FFFF00, 0x00000FFFFF000000, 0x0FFF000000000FFF, 0xF00000000FFFFF00)]
    sofa_objs = [["sofa", "cushions", "water bottle", "shelf", "painting"],
                 ["sofa", "cushions", "water bottle", "bookshelf"],
                 ["sofa", "pillows", "water bottle", "wall shelf", "framed painting"],
                 ["sofa", "shelf unit", "painting"]]
    shelf_objs = [["shelving unit", "decorative items", "tape", "cushion"],
                  ["bookshelf", "books", "plant", "tape", "curtain"]]
    frames = [frame("fb0b", 8, now, sofa_v[0], objects=sofa_objs[3],
                    caption="A living room with a patterned sofa, a wooden shelf unit, and a painting on the wall."),
              frame("6270", 19, now, sofa_v[1], "analyzed", objects=sofa_objs[1],
                    caption="A wooden sofa with patterned cushions and a water bottle next to a bookshelf."),
              frame("42b2", 24, now, sofa_v[2], objects=sofa_objs[2],
                    caption="A living room featuring a patterned sofa with cushions and a water bottle."),
              frame("16f9", 26, now, sofa_v[3], objects=sofa_objs[3],
                    caption="A living room with a patterned sofa, a wooden shelf unit, and a painting on the wall."),
              frame("c768", 32, now, SHELF, objects=shelf_objs[0],
                    caption="A corner of a room with a dark wooden shelving unit containing decorative items."),
              frame("6916", 54, now, SHELF2, objects=shelf_objs[0],
                    caption="A corner of a room with a dark wooden shelving unit containing decorative items."),
              frame("845f", 55, now, SHELF2 ^ 0xF, objects=shelf_objs[1],
                    caption="A dark wooden bookshelf with books, a small plant and a white roll of tape.")]
    att, info, lines, _ = await scenes(frames, now, SOFA)
    check(att and att[0]["id"] in ("c768", "6916", "845f"),
          "APK #6 case: the shelves looked at BEFORE are attached first, not an older piece of the sofa view",
          f"attached {[f['id'] for f in att]} | {info}")
    check(not any(f["id"] in ("fb0b", "6270", "42b2", "16f9") for f in att),
          "APK #6 case: no sofa frame is presented as 'the past'", "")
    # (Current place = ONE index line since APK #9.) Behaviour: no sofa piece listed as a past scene.
    check(sum("STILL IN VIEW" in line for line in lines) == 1 and not any("sofa" in line and "MEMORY" in line
                                                                        for line in lines),
          "the sofa pieces form the single current-view line, none listed as the past",
          " | ".join(x[:50] for x in lines))

    # APK #7 case (19:01:41, "شو كان في قدامي من شوي"): fridge looked at ~20 s, then the stove ~20 s.
    # The record: both frames given as "before" were STOVE frames (5.7 s and 9.5 s old) and the
    # answer described the stove; the fridge was never attached. Frames pending (background
    # analysis budget used up) and held by hand: fingerprints > 20 bits apart. Rebuilt with
    # drawn images (the real frames had expired): the colours of one view barely change.
    from PIL import Image, ImageDraw

    def stove(dx, dy, angle):
        im = Image.new("RGB", (480, 360), (70, 70, 75))
        d = ImageDraw.Draw(im)
        d.rectangle((60, 120, 420, 340), fill=(30, 30, 32))
        for x in (110, 230, 350):
            d.ellipse((x - 45, 150, x + 45, 240), fill=(150, 150, 155))
        d.rectangle((300, 40, 420, 120), fill=(180, 90, 40))           # a pot
        return im.rotate(angle, translate=(dx, dy), fillcolor=(70, 70, 75))

    def fridge(dx, dy, angle):
        im = Image.new("RGB", (480, 360), (205, 200, 190))
        d = ImageDraw.Draw(im)
        d.rectangle((120, 0, 360, 360), fill=(245, 245, 245))
        d.rectangle((330, 90, 345, 200), fill=(160, 160, 160))         # handle
        d.rectangle((150, 40, 220, 110), fill=(40, 90, 200))            # a calendar
        return im.rotate(angle, translate=(dx, dy), fillcolor=(205, 200, 190))

    views = {"st5": stove(30, -20, 6), "st9": stove(-35, 15, -5), "st18": stove(10, 25, 3),
             "fr24": fridge(-20, 10, 4), "fr33": fridge(25, -15, -6), "fr41": fridge(0, 0, 0)}
    hashes = {k: m.dhash(m.analysis_image(v)) for k, v in views.items()}
    live_img = stove(0, 0, 0)
    live = m.dhash(m.analysis_image(live_img))
    a._LOOKS.update({k: a._look_of(v) for k, v in views.items()})
    real_live_look = a._live_look
    a._live_look = lambda device: a._look_of(live_img)
    far = [bin(hashes[k] ^ live).count("1") for k in ("st5", "st9", "st18")]
    frames = [frame(k, int(k[2:]), now, hashes[k], "pending") for k in ("st5", "st9", "st18", "fr24", "fr33", "fr41")]
    att, info, lines, _ = await scenes(frames, now, live)
    a._live_look = real_live_look
    check(att and att[0]["id"].startswith("fr"),
          "APK #7 case: fridge (looked at before) attached first, not older stove frames",
          f"attached {[f['id'] for f in att]} | stove fingerprints {far} bits from live | {info}")
    check(not any(f["id"].startswith("st") for f in att), "APK #7 case: no stove frame presented as 'the past'",
          " | ".join(x[:45] for x in lines))
    check(a._look_similarity(a._LOOKS["st9"], a._LOOKS["fr24"]) < a.SAME_LOOK <= a._look_similarity(
        a._LOOKS["st9"], a._LOOKS["st18"]), "colour check: stove~stove same place, stove vs fridge different",
          f"stove/stove {a._look_similarity(a._LOOKS['st9'], a._LOOKS['st18']):.2f}, "
          f"stove/fridge {a._look_similarity(a._LOOKS['st9'], a._LOOKS['fr24']):.2f}")

    # APK #8 REAL frames (git-ignored fixture copied from the phone test's memory before expiry;
    # skipped if absent): scene A = kitchen corner with a water bottle (21:35:17-21:35:33), scene B =
    # laptop table held by hand (21:37:13-21:37:29) = current place. Same failure as 21:18:56: the
    # "before" image must be A, never an older piece of B.
    import json
    from pathlib import Path
    fx = Path(__file__).parent / "storage" / "fixtures" / "apk8_frames"
    if (fx / "frames.json").is_file():
        meta = json.loads((fx / "frames.json").read_text(encoding="utf-8"))
        # Fixture artefact: the frames BETWEEN the two scenes had expired before the copy (100 s gap);
        # the live camera stores a frame at least every 20 s. Scene B is moved to follow A 20 s later.
        gap = [y["captured_at"] - x["captured_at"] for x, y in zip(meta, meta[1:])]
        cut = gap.index(max(gap)) + 1
        shift = max(gap) - 20.0
        meta = meta[:cut] + [dict(f, captured_at=f["captured_at"] - shift) for f in meta[cut:]]
        newest = meta[-1]["captured_at"]
        real_now = newest + 2.0
        frames = []
        for f in reversed(meta):                                    # newest first, as memory.recent
            frames.append({"id": f["id"], "captured_at": f["captured_at"], "status": "pending",
                           "dhash": f["dhash"], "caption": "", "text": "", "objects": [], "image_url": ""})
            with Image.open(fx / f"{f['id']}.jpg") as im:
                a._LOOKS[f["id"]] = a._look_of(im)
        with Image.open(fx / f"{meta[-1]['id']}.jpg") as live_im:
            live_look = a._look_of(live_im)
            live_h = m.dhash(m.analysis_image(live_im))
        scene_a = {f["id"] for f in meta if f["captured_at"] < meta[0]["captured_at"] + 60}
        real_live_look = a._live_look
        a._live_look = lambda device: live_look
        att, info, lines, _ = await scenes(frames, real_now, live_h)
        a._live_look = real_live_look
        check(att and att[0]["id"] in scene_a,
              "APK #8 REAL frames: 'before' = the kitchen corner, not an older piece of the laptop table",
              f"attached {[(f['id'][:6], 'A' if f['id'] in scene_a else 'B') for f in att]} | {info}")
        check(not any(f["id"] not in scene_a for f in att),
              "APK #8 REAL frames: no frame of the current place presented as 'before'", "")
    else:
        print("  (APK #8 real-frame fixture not present: skipped)")

    # APK #9 REAL frames (23:41:18, after Back to Home): only the CURRENT visit may be "a moment ago";
    # old code: 18 index lines back to 17 minutes, one "looked at for about 717 s" (closed app time).
    if (Path(__file__).parent / "storage" / "fixtures" / "apk9_frames" / "frames.json").is_file():
        import check_memory_apk9 as replay
        saved = (a.memory.recent, a._live_look, m.live_hash)
        att, lines, info = await replay.replay("23:41:18")
        a.memory.recent, a._live_look, m.live_hash = saved
        check(att and "refrigerator" in att[0][2] and all(age <= 300 for _, age, _ in att),
              "APK #9 REAL 23:41:18: 'before' = the fridge of THIS visit, nothing from the earlier visit",
              f"attached {[(i[:6], age) for i, age, _ in att]}")
        check(not any("minutes ago" in x and ("13" in x or "17" in x) for x in lines) and len(lines) <= 6,
              "APK #9 REAL: memory index limited to the current visit (no 13-17 min scenes)", f"{len(lines)} lines")
    else:
        print("  (APK #9 real-frame fixture not present: skipped)")

    # Plain case: one earlier scene, no dwell information -> still attached.
    frames = [frame("n2", 2, now, SOFA, "pending"),
              frame("d40", 40, now, SHELF, objects=["door"], caption="A closed wooden door")]
    att, _, _, _ = await scenes(frames, now, SOFA)
    check([f["id"] for f in att] == ["d40"], "single earlier scene is attached", f"{[f['id'] for f in att]}")


asyncio.run(main())
print(f"\n{sum(results)}/{len(results)} memory scene checks passed")
sys.exit(0 if all(results) else 1)
