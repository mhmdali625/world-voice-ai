"""
D1 on the LIVE-VIEW warning path + warning diagnostics (path, end reason, exact outgoing text).
WARNING_SYSTEM_ROOT_CAUSE_REPORT.md Fix 1 / Fix 2. Drawn hand-held scenes (the real stored frames
have expired); the cloud obstacle check is replaced by a fixed result. No cloud request.

Usage: .venv\\Scripts\\python test_warning_live_d1.py
"""
import asyncio
import os
import sys
import tempfile
import time

import assistant_service as a
import hazards
import memory_service as m
from integration_live import drawn_scene

results = []


def check(ok, name, detail=""):
    results.append(bool(ok))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}  -> {detail}", flush=True)


h = lambda im: m.dhash(m.analysis_image(im))          # noqa: E731
light = lambda im: m.brightness(m.analysis_image(im))  # noqa: E731 - raw brightness, as in production
# D1 colour gate (30 Nov): colour only counts on raw views with brightness >= DARK_BELOW, so the
# scenes' light level is explicit: BRIGHT for the normal-light cases, DARK for the gate cases.
bright = lambda im: im.point(lambda v: min(255, int(v * 1.5)))   # noqa: E731
dark = lambda im: im.point(lambda v: int(v * 0.25))              # noqa: E731
table, fridge = [bright(x) for x in drawn_scene("table")], drawn_scene("fridge")
# The hand-held pair whose fingerprint differs most (the old false "camera moved" case).
probed, shifted = max(((table[i], table[j]) for i in range(3) for j in range(3) if i != j),
                      key=lambda p: hazards.hamming(h(p[0]), h(p[1])))
bits = hazards.hamming(h(probed), h(shifted))
print(f"hand-held same view: {bits} fingerprint bits (limit {hazards.STILL_VISIBLE_BITS}), colour "
      f"{a._look_similarity(a._look_of(probed), a._look_of(shifted)):.2f} (limit {hazards.SAME_COLOURS})")

LIVE = {"image": shifted}                                  # what the camera shows "now"
m.live_hash = lambda device: None if LIVE["image"] is None else h(LIVE["image"])
m._live_frame = lambda device: LIVE["image"]               # the raw frame the camera shows "now"
RECORDS = []
m.diagnostics.record = lambda area, event, device="", **k: RECORDS.append({"event": event, **k})

svc = m.memory
HAZARD = [{"label_en": "table", "position": "ahead", "in_path": True}]


async def fixed_probe(jpeg):
    return [dict(x) for x in HAZARD], "test", ""


svc._probe_unavailable = lambda: ""
svc._probe_call = fixed_probe


def live_probe(image, live, label, old_path=False):
    """One live-view obstacle check of `image` while the camera shows `live` (old_path: no image
    passed = the code before Fix 1, fingerprint rule only)."""
    svc.alert_book = hazards.AlertBook()
    HAZARD[0]["label_en"] = label
    LIVE["image"] = live
    RECORDS.clear()
    asyncio.run(svc._probe_live("phone", b"", h(image), time.time(), None if old_path else image))
    return svc.alert_book, [r for r in RECORDS if r["event"] in ("created", "not_created")]


# ---- Fix 1: D1 at creation on the live-view path --------------------------------------------
book, recs = live_probe(probed, shifted, "table", old_path=True)   # BEFORE: fingerprint only
check(book.stats["camera_moved"] == 1 if bits > hazards.STILL_VISIBLE_BITS else True,
      "before (fingerprint only): hand-held same view dropped as 'camera moved'", str(book.stats["camera_moved"]))
book, recs = live_probe(probed, shifted, "table")        # AFTER
check(book.stats["created"] == 1 and recs[0].get("path") == "live view check" and recs[0].get("colour"),
      "after: same hand-held view -> warning created (colour rule applied)", f"colour {recs[0].get('colour')}")
check(book.alerts[0]["look"] is not None, "alert keeps its colour histogram for the re-check before delivery", "")
book, recs = live_probe(probed, fridge[0], "table")      # false-positive protection
check(book.stats["camera_moved"] == 1 and book.stats["created"] == 0,
      "camera on a different scene -> still rejected", f"colour {recs[0].get('colour')}")
book, recs = live_probe(probed, None, "table")           # not streaming any more
check(book.stats["created"] == 0, "no live view -> no warning", str(book.stats))
book, recs = live_probe(probed, probed, "table")         # identical view: unchanged behaviour
check(book.stats["created"] == 1, "unchanged view -> warning created (as before)", "")

# ---- Fix 1 at delivery + Fix 2 diagnostics (the real /memory/alerts route) --------------------
book, _ = live_probe(probed, shifted, "table")
RECORDS.clear()
got = asyncio.run(m.memory_alerts(after=0, device=None, lang="ar-LB"))["alerts"]
sent = [r for r in RECORDS if r["event"] == "sent"]
check(len(got) == 1, "delivery re-check keeps the live warning while the hand-held view is shown", f"{len(got)}")
check(len(sent) == 1 and sent[0]["message"] == got[0]["message"] and sent[0]["language"] == "ar-LB",
      "exact outgoing text logged", sent[0]["message"] if sent else "-")
asyncio.run(m.memory_alerts(after=0, device=None, lang="ar-LB"))
check(len([r for r in RECORDS if r["event"] == "sent"]) == 1, "same text logged once, not at every poll", "")
LIVE["image"] = fridge[0]
RECORDS.clear()
got = asyncio.run(m.memory_alerts(after=0, device=None, lang="ar-LB"))["alerts"]
w = [r for r in RECORDS if r["event"] == "withdrawn"]
check(not got and len(w) == 1 and w[0]["bits"] is not None and w[0]["colour"] is not None and w[0]["delivered"],
      "camera turned away -> withdrawn, with reason, fingerprint bits and colour logged", str(w[0] if w else "-"))
book, _ = live_probe(probed, shifted, "table")
for x in book.alerts:
    x["expires_at"] = time.time() - 1
RECORDS.clear()
asyncio.run(m.memory_alerts(after=0, device=None))
e = [r for r in RECORDS if r["event"] == "expired"]
check(len(e) == 1 and e[0]["delivered"] is False and "not delivered" in e[0]["reason"],
      "expired before delivery -> logged with its reason", e[0]["reason"] if e else "-")

# ---- Fix 2: path tag on the stored-frame path (its D1 logic unchanged) -----------------------
tmp = tempfile.NamedTemporaryFile(suffix=".jpg", delete=False)
try:
    probed.save(tmp, format="JPEG")
    tmp.close()
    svc.alert_book = hazards.AlertBook()
    LIVE["image"] = shifted
    RECORDS.clear()
    row = {"id": "f1", "device": "phone", "captured_at": time.time(), "dhash": f"{h(probed):016x}", "path": tmp.name,
           "brightness": light(probed)}
    asyncio.run(svc._consider_hazards([dict(HAZARD[0])], row, path="obstacle check (stored frame)"))
    r = [x for x in RECORDS if x["event"] in ("created", "not_created")]
    check(r and r[0]["path"] == "obstacle check (stored frame)" and svc.alert_book.stats["created"] == 1,
          "stored-frame path: decision tagged with its path, D1 result as before", str(r[0]["why"] if r else "-"))
    LIVE["image"] = fridge[0]
    svc.alert_book = hazards.AlertBook()
    asyncio.run(svc._consider_hazards([dict(HAZARD[0])], row, path="x"))
    check(svc.alert_book.stats["camera_moved"] == 1, "stored-frame path: different scene still rejected", "")
finally:
    os.unlink(tmp.name)

# ---- C1 identity evidence: every decision names the VIEW it was made on --------------------------
book, recs = live_probe(probed, shifted, "table")
check(recs and recs[0].get("view") == f"{h(probed):016x}",
      "live decision records the checked view's fingerprint (obstacle identity across records)", str(recs[0].get("view") if recs else "-"))
f_id = tempfile.NamedTemporaryFile(suffix=".jpg", delete=False)
try:
    probed.save(f_id, format="JPEG")
    f_id.close()
    svc.alert_book = hazards.AlertBook()
    LIVE["image"] = shifted
    RECORDS.clear()
    asyncio.run(svc._consider_hazards([dict(HAZARD[0])], {"id": "v1", "device": "phone", "captured_at": time.time(),
                                                          "dhash": f"{h(probed):016x}", "path": f_id.name,
                                                          "brightness": light(probed)}, path="x"))
    r = [x for x in RECORDS if x["event"] in ("created", "not_created")]
    check(r and r[0].get("view") == f"{h(probed):016x}", "stored-frame decision records its frame's fingerprint",
          str(r[0].get("view") if r else "-"))
finally:
    os.unlink(f_id.name)

# ---- D1 colour gate: colour only when the source AND the live view are raw-bright ---------------
print("\n-- D1 colour gate (brightness eligibility) --")
dp, ds, dfr = dark(probed), dark(shifted), dark(fridge[0])
DARK = m.DARK_BELOW
check(light(probed) >= DARK and light(shifted) >= DARK and light(dp) < DARK and light(ds) < DARK and light(dfr) < DARK,
      "preconditions: bright scenes >= DARK_BELOW, dark scenes below",
      f"bright {light(probed):.0f}/{light(shifted):.0f}, dark {light(dp):.0f}/{light(ds):.0f}/{light(dfr):.0f}")
pairs_bits = {n: hazards.hamming(h(x), h(y)) for n, (x, y) in
              {"dark same": (dp, ds), "dark/bright": (dp, shifted), "bright/dark": (probed, ds),
               "dark different": (dp, dfr)}.items()}
raw_dark_diff = a._look_similarity(a._look_of(dp), a._look_of(dfr))
check(all(b > hazards.STILL_VISIBLE_BITS for b in pairs_bits.values()) and raw_dark_diff >= hazards.SAME_COLOURS,
      "preconditions: every gate pair fails the fingerprint; dark DIFFERENT scenes match by raw colour",
      f"bits {pairs_bits}, raw colour dark-different {raw_dark_diff:.2f}")


def stored_decide(file_img, raw_light, live, missing=False):
    """Stored-frame path decision: `file_img` = the stored copy, `raw_light` = frames.brightness."""
    f = tempfile.NamedTemporaryFile(suffix=".jpg", delete=False)
    try:
        file_img.save(f, format="JPEG")
        f.close()
        svc.alert_book = hazards.AlertBook()
        LIVE["image"] = live
        RECORDS.clear()
        r = {"id": "g1", "device": "phone", "captured_at": time.time(), "dhash": f"{h(file_img):016x}", "path": f.name}
        if not missing:
            r["brightness"] = raw_light
        asyncio.run(svc._consider_hazards([dict(HAZARD[0])], r, path="obstacle check (stored frame)"))
        return svc.alert_book, [x for x in RECORDS if x["event"] in ("created", "not_created")][0]
    finally:
        os.unlink(f.name)


def gated(book, rec, off):
    return book.stats["camera_moved"] == 1 and rec.get("colour") is None and rec.get("colour_off") == off


# creation, live-view path (source = probed view, current = live view)
book, recs = live_probe(dp, dfr, "table")
check(gated(book, recs[0], "dark source"), "live create 1: dark source + dark current (DIFFERENT scene) -> fingerprint only, rejected",
      f"{recs[0].get('colour_off')}; without the gate raw colour {raw_dark_diff:.2f} would have kept it")
book, recs = live_probe(dp, ds, "table")
check(gated(book, recs[0], "dark source"), "live create 1b: dark source + dark current (same scene, hand-held) -> fingerprint only (the accepted cost)",
      recs[0].get("colour_off"))
book, recs = live_probe(dp, shifted, "table")
check(gated(book, recs[0], "dark source"), "live create 2: dark source + bright current -> fingerprint only", recs[0].get("colour_off"))
book, recs = live_probe(probed, ds, "table")
check(gated(book, recs[0], "dark or no live view"), "live create 3: bright source + dark current -> fingerprint only",
      recs[0].get("colour_off"))
book, recs = live_probe(probed, shifted, "table")
check(book.stats["created"] == 1 and (recs[0].get("colour") or 0) >= hazards.SAME_COLOURS and not recs[0].get("colour_off"),
      "live create 4: bright + bright (hand-held same view) -> colour allowed, created", f"colour {recs[0].get('colour')}")

# creation, stored-frame path (file = the stored copy; raw_light = brightness before enhance())
book, rec = stored_decide(probed, 40.0, ds)
check(gated(book, rec, "dark source"), "stored create 1: dark source + dark current -> fingerprint only", rec.get("colour_off"))
book, rec = stored_decide(probed, 40.0, shifted)
check(gated(book, rec, "dark source"),
      "stored create 2: dark source (stored copy brightened) + bright current -> fingerprint only", rec.get("colour_off"))
book, rec = stored_decide(probed, light(probed), ds)
check(gated(book, rec, "dark or no live view"), "stored create 3: bright source + dark current -> fingerprint only",
      rec.get("colour_off"))
book, rec = stored_decide(probed, light(probed), shifted)
check(book.stats["created"] == 1 and (rec.get("colour") or 0) >= hazards.SAME_COLOURS,
      "stored create 4: bright + bright -> colour allowed, created", f"colour {rec.get('colour')}")
book, rec = stored_decide(probed, None, shifted, missing=True)
check(gated(book, rec, "dark source"), "stored: no brightness metadata -> fingerprint only (safe default)", rec.get("colour_off"))


def recheck(current):
    """Re-check before delivery of the alert in svc.alert_book while the camera shows `current`."""
    LIVE["image"] = current
    RECORDS.clear()
    got = asyncio.run(m.memory_alerts(after=0, device=None))["alerts"]
    w = [r for r in RECORDS if r["event"] == "withdrawn"]
    return got, w


# re-check before delivery: alert created on an identical view (fingerprint passes), camera then shifts
for n, (src, cur, keep) in {"1 dark source + dark current": (dp, ds, False),
                            "2 dark source + bright current": (dp, shifted, False),
                            "3 bright source + dark current": (probed, ds, False),
                            "4 bright source + bright current": (probed, shifted, True)}.items():
    book, _ = live_probe(src, src, "table")
    created = book.stats["created"] == 1 and ((book.alerts[0]["look"] is None) != (src is probed))
    got, w = recheck(cur)
    ok = created and (len(got) == 1 if keep else (not got and len(w) == 1 and w[0]["colour"] is None))
    check(ok, f"live re-check {n} -> {'colour allowed, kept' if keep else 'fingerprint only, withdrawn'}",
          f"look {'set' if book.alerts and book.alerts[0]['look'] else 'None'}, withdrawn {w[0] if w else '-'}")
book, _ = stored_decide(probed, 40.0, probed)              # dark (brightened) stored source, identical view
look_none = len(book.alerts) == 1 and book.alerts[0]["look"] is None   # read BEFORE the re-check removes it
got, w = recheck(shifted)
check(look_none and not got and len(w) == 1 and w[0]["colour"] is None,
      "stored re-check: dark source + BRIGHT current -> colour not used (source enhanced), withdrawn",
      str(w[0] if w else "-"))
book, _ = stored_decide(probed, light(probed), probed)     # bright stored source
got, w = recheck(shifted)
check(len(got) == 1, "stored re-check: bright source + bright current -> colour allowed, kept", f"{len(got)}")

# refresh of a waiting warning: the look follows the SAME source as the fingerprint
book = hazards.AlertBook()
fr0 = {"id": "s", "device": "phone", "captured_at": time.time()}
look_b = a._look_of(probed)
first = book.consider({"label_en": "table", "position": "ahead", "in_path": True}, fr0, h(probed), h(probed),
                      look=look_b)
again = book.consider({"label_en": "table", "position": "ahead", "in_path": True}, fr0, h(dp), h(dp), look=None)
check(first is not None and again is None and book.stats["already_waiting"] == 1 and book.alerts[0]["look"] is None
      and book.alerts[0]["hash"] == h(dp), "refresh by a dark source: hash AND look replaced (look None -> fingerprint only)", "")

print(f"\n{sum(results)}/{len(results)} live-view D1 + diagnostics checks passed")
sys.exit(0 if all(results) else 1)
