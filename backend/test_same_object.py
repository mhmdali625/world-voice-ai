"""
Same physical object vs different objects (Finding #2, 30 Nov 2026) - offline, no request.

Phone tests: one stationary power adapter was warned 4 times in 90 s under 4 wordings and 2
positions (APK #12); one chair "ahead" then "left" (APK #11 T2b). The obstacle check now returns
a box; repetition also recognises the SAME object (D1 same view + box IoU >= 0.3 + a shared noun).
Boxes below are the ones measured on the real frames (bench_hazard_identity.py).
Must hold: different objects - even of one kind - are NEVER merged.
Usage: .venv\\Scripts\\python test_same_object.py
"""
import os as _os, sys as _sys, tempfile as _tempfile
if __name__ == "__main__":
    _os.environ["WV_DIAG_DIR"] = _tempfile.mkdtemp(prefix="wv_test_diag_")
    _os.environ["WV_QUOTA_STATE"] = _os.path.join(_tempfile.mkdtemp(prefix="wv_test_quota_"), "quota_state.json")
    if "--live" not in _sys.argv:
        _os.environ["GEMINI_API_KEY"] = ""
        _os.environ["GROQ_API_KEY"] = ""

import sys

import hazards as hz
import memory_service as m

results = []


def check(ok, name, detail=""):
    results.append(bool(ok))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}  -> {detail}", flush=True)


VIEW = 0x8C8CA42C10503070                          # the stationary APK #12 view
OTHER = VIEW ^ 0xFFFFFFFF00000000                   # 32 bits away: another scene
SIM = lambda a, b: 0.98 if a == b else 0.5          # colour of two looks: same look -> same scene


def hazard(label, position, box, in_path=True):
    return {"label_en": label, "label_fr": label, "label_ar": label, "label_lb": label, "position": position,
            "in_path": in_path, "certain": True, "box_2d": box}


def frame(t, fid="f"):
    return {"id": fid, "device": "phone", "captured_at": t - 2}


def warn_and_speak(book, h, t, view=VIEW, look="L1"):
    a = book.consider(h, frame(t), view, view, now=t, colour=0.98, look=[look], look_similarity=SIM)
    if a:
        book.active("phone", 0, lambda d: view, now=t + 0.3)
        book.mark(a["id"], "displayed", now=t + 0.4)
        book.mark(a["id"], "spoken", now=t + 1.0)
    return a


def offer(book, h, t, view=VIEW, look="L1"):
    return book.consider(h, frame(t), view, view, now=t, colour=0.98, look=[look], look_similarity=SIM)


print("\n[1] APK #12 replay: one stationary adapter, 4 wordings, 2 positions", flush=True)
book = hz.AlertBook()
first = warn_and_speak(book, hazard("cable on the floor", "ahead", [303, 0, 577, 354]), 1000)
again = [offer(book, hazard(l, p, b), t) for l, p, b, t in (
    ("power adapter on the floor", "left", [0, 0, 576, 342], 1010),
    ("power brick and cables on the floor", "ahead", [0, 0, 563, 335], 1025),
    ("power adapter and cable", "left", [0, 0, 597, 344], 1040))]
check(first is not None and again == [None, None, None] and book.stats["same_object"] == 3,
      "first warning spoken; the 3 re-wordings recognised as the SAME object", f"same_object={book.stats['same_object']}")
furniture = offer(book, hazard("furniture", "ahead", [530, 0, 1000, 891]), 1041)
check(furniture is not None, "the furniture next to it (separate box) is still warned", "")

print("\n[2] APK #11 T2b replay: chair 'ahead' then 'left'", flush=True)
book = hz.AlertBook()
warn_and_speak(book, hazard("chair", "ahead", [496, 81, 1000, 585]), 2000)
check(offer(book, hazard("chair", "left", [546, 0, 1000, 477]), 2020) is None and book.stats["same_object"] == 1,
      "the same chair labelled 'left' 20 s later -> not warned again", "")
check(offer(book, hazard("backpack", "right", [693, 616, 966, 977]), 2021) is not None,
      "the backpack beside it -> warned", "")

print("\n[3] Two DIFFERENT objects of the same kind are never merged", flush=True)
book = hz.AlertBook()
warn_and_speak(book, hazard("chair", "left", [450, 0, 1000, 420]), 3000)
check(offer(book, hazard("chair", "right", [450, 560, 1000, 1000]), 3005) is not None,
      "second chair, same view, separate box -> warned", "")
check(offer(book, hazard("plastic chair", "ahead", [450, 430, 1000, 550]), 3006) is not None,
      "third chair between them (IoU < 0.3) -> warned", "")
book = hz.AlertBook()
warn_and_speak(book, hazard("chair", "ahead", [450, 100, 1000, 600]), 3100)
check(offer(book, hazard("chair", "ahead", [450, 100, 1000, 600]), 3110, view=OTHER, look="L2") is None
      and book.stats["repeated"] == 1, "(today's text rule unchanged: same words + position -> repeated)", "")
check(offer(book, hazard("chair", "left", [450, 100, 1000, 600]), 3111, view=OTHER, look="L2") is not None,
      "same words and box but ANOTHER view (another room) -> warned", f"same_object={book.stats['same_object']}")

print("\n[4] Overlapping boxes but a different object", flush=True)
book = hz.AlertBook()
warn_and_speak(book, hazard("chair", "ahead", [450, 100, 1000, 600]), 4000)
check(offer(book, hazard("bag", "ahead", [500, 150, 950, 550]), 4005) is not None,
      "a bag lying on the chair (IoU high, no shared noun) -> warned", "")

print("\n[5] Without a box the text rule alone decides (Groq, local model, older replies)", flush=True)
book = hz.AlertBook()
warn_and_speak(book, hazard("chair", "ahead", None), 5000)
check(offer(book, hazard("chair", "left", None), 5010) is not None, "no box -> 'chair left' warned as before", "")
book = hz.AlertBook()
warn_and_speak(book, hazard("chair", "ahead", [450, 100, 1000, 600]), 5100)
check(offer(book, hazard("chair", "left", [1200, 0, 50, 10]), 5110) is not None, "invalid box -> ignored (text rule)", "")

print("\n[6] Time and delivery", flush=True)
book = hz.AlertBook()
warn_and_speak(book, hazard("chair", "ahead", [450, 100, 1000, 600]), 6000)
check(offer(book, hazard("chair", "left", [450, 100, 1000, 600]), 6001 + hz.REPEAT_S) is not None,
      "after REPEAT_S the same object is warned again (still in front)", "")
book = hz.AlertBook()
pending = offer(book, hazard("chair", "ahead", [450, 100, 1000, 600]), 6100)
check(pending is not None and offer(book, hazard("plastic chair", "left", [460, 90, 1000, 610]), 6102) is None,
      "a re-worded twin of a warning still WAITING is not queued twice", "")
book = hz.AlertBook()
a = offer(book, hazard("chair", "ahead", [450, 100, 1000, 600]), 6200)
book.mark(a["id"], "skipped", "user pressed Stop Speaking", now=6200.5)
for al in list(book.alerts):
    book.alerts.remove(al)                          # the skipped warning is gone (not waiting)
check(offer(book, hazard("chair", "left", [450, 100, 1000, 600]), 6210) is not None,
      "a warning skipped by Stop does not suppress (as the text rule)", "")

print("\n[7] The obstacle-check reply", flush=True)
with_box = '{"hazards":[{"label_en":"chair","label_fr":"chaise","label_ar":"كرسي","label_lb":"كرسي","position":"ahead","in_path":true,"certain":true,"box_2d":[1,2,3,4]}]}'
no_box = '{"hazards":[{"label_en":"chair","label_fr":"chaise","label_ar":"كرسي","label_lb":"كرسي","position":"ahead","in_path":true,"certain":true}]}'
check(m.parse_probe(with_box)[0]["box_2d"] == [1, 2, 3, 4], "box read", "")
parsed = m.parse_probe(no_box)
check(len(parsed) == 1 and parsed[0]["label_en"] == "chair" and parsed[0].get("box_2d") is None,
      "a reply WITHOUT boxes is not dropped (obstacle still warned)", str(parsed))
check("box_2d" in m.HAZARD_PROMPT and m.HazardProbe.model_json_schema()["$defs"]["HazardWithBox"]["required"].count("box_2d") == 1,
      "the obstacle check asks for the box (as measured)", "")

print(f"\n{sum(results)}/{len(results)} same-object checks passed")
sys.exit(0 if all(results) else 1)
