"""
D1 (warning dropped as "camera moved" on a hand-held SAME view) and D3 (obstacle checks starved by
background memory analysis in the per-minute budget). No cloud request.

Usage: .venv\\Scripts\\python test_warning_fixes.py
"""
import sys
import time

import assistant_service as a
import hazards
import memory_service as m
from integration_live import drawn_scene
from quota import GeminiBudget, PROBE_MINUTE_SLOTS

results = []


def check(ok, name, detail=""):
    results.append(bool(ok))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}  -> {detail}", flush=True)


# ---- D1: visibility check ------------------------------------------------------------------
table, fridge = drawn_scene("table"), drawn_scene("fridge")
h = lambda im: m.dhash(m.analysis_image(im))          # noqa: E731
look = a._look_of
same_bits = hazards.hamming(h(table[1]), h(table[2]))
same_col = a._look_similarity(look(table[1]), look(table[2]))
diff_col = a._look_similarity(look(table[0]), look(fridge[0]))
check(not hazards.still_visible(h(table[1]), h(table[2])) if same_bits > hazards.STILL_VISIBLE_BITS else True,
      "fingerprint alone rejects this hand-held same view (the old false 'camera moved')", f"{same_bits} bits")
check(hazards.still_visible(h(table[1]), h(table[2]), same_col), "with colour: same hand-held view kept",
      f"colour {same_col:.2f}")
check(not hazards.still_visible(h(table[0]), h(fridge[0]), diff_col), "different scene still rejected",
      f"colour {diff_col:.2f}")
check(not hazards.still_visible(h(table[0]), None, 1.0), "no live view -> never visible", "")

book = hazards.AlertBook()
hz = {"label_en": "table", "position": "ahead", "in_path": True}
frame = {"id": "f1", "device": "p", "captured_at": time.time()}
alert = book.consider(hz, frame, h(table[1]), h(table[2]), colour=same_col, look=look(table[1]))
check(alert is not None, "obstacle on a hand-held same view -> warning created", str(book.stats.get("camera_moved")))
got = book.active("p", 0, lambda d: h(table[2]), colour_for=lambda al: a._look_similarity(al["look"], look(table[2])))
check(len(got) == 1, "re-check at delivery keeps it while the same view is shown", f"{len(got)} delivered")
book2 = hazards.AlertBook()
book2.consider(hz, frame, h(table[1]), h(table[2]), colour=same_col, look=look(table[1]))
gone = book2.active("p", 0, lambda d: h(fridge[0]), colour_for=lambda al: a._look_similarity(al["look"], look(fridge[0])))
check(not gone and book2.stats["withdrawn"] == 1, "camera turned to another scene -> warning withdrawn", "")

# ---- D3: per-minute priority ---------------------------------------------------------------
b = GeminiBudget(state_path=None)
model = "gemini-test"
cap_analysis = b.per_minute - b.reserve - PROBE_MINUTE_SLOTS
for _ in range(cap_analysis):
    b.record("background", model)
b.last_user_at = -1e9
check(not b.background_allowed(model), "background minute almost full -> memory analysis waits",
      f"{b.used_last_minute(model)} used")
check(b.background_allowed(model, probe=True), "... but an obstacle check still gets its slot", "")
for _ in range(PROBE_MINUTE_SLOTS):
    b.record("background", model)
check(not b.background_allowed(model, probe=True), "question reserve never used by obstacle checks",
      f"{b.used_last_minute(model)} of {b.per_minute} used, {b.reserve} kept for questions")

print(f"\n{sum(results)}/{len(results)} warning fix checks passed")
sys.exit(0 if all(results) else 1)
