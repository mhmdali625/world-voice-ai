"""
Warning delivery lifecycle (offline, no model). Phone test APK #4: closed-door warnings
were created but never heard; an unheard, expired warning still blocked the same door
for 45 s. Usage: .venv\\Scripts\\python test_alert_delivery.py
"""
# Test isolation (memory_alerts writes diagnostics): temporary diagnostics + quota ledger, no cloud keys.
import os as _os, sys as _sys, tempfile as _tempfile
_os.environ["WV_DIAG_DIR"] = _tempfile.mkdtemp(prefix="wv_test_diag_")
_os.environ["WV_QUOTA_STATE"] = _os.path.join(_tempfile.mkdtemp(prefix="wv_test_quota_"), "quota_state.json")
if "--live" not in _sys.argv:
    _os.environ["GEMINI_API_KEY"] = ""
    _os.environ["GROQ_API_KEY"] = ""

import sys

import hazards

results = []
DOOR = {"label_en": "closed door", "label_fr": "porte fermée", "label_ar": "باب مغلق", "label_lb": "باب مسكّر",
        "position": "ahead", "in_path": True, "certain": True}
H = 0xABCDEF0123456789


def check(ok, name, detail=""):
    results.append(bool(ok))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}  -> {detail}", flush=True)


def frame(t, fid="f1"):
    return {"id": fid, "device": "phone", "captured_at": t - 2}


book = hazards.AlertBook()
t0 = 1000.0
a1 = book.consider(DOOR, frame(t0), H, H, now=t0)
check(a1 is not None and a1["outcome"] == "generated", "closed door ahead -> warning generated", "")
check(book.consider(DOOR, frame(t0 + 4, "f2"), H, H, now=t0 + 4) is None and book.stats["already_waiting"] == 1,
      "same door while the first is still waiting -> no duplicate (refreshed)", f"{book.stats['already_waiting']}")
# The phone never asked (busy): the warning expires undelivered.
book.active("phone", 0, lambda d: H, now=t0 + 4 + hazards.ALERT_TTL_S + 1)
check(a1["outcome"] == "expired" and "not delivered" in a1["reason"], "unheard warning expires with its reason",
      f"{a1['outcome']}: {a1['reason']}")
a2 = book.consider(DOOR, frame(t0 + 20, "f3"), H, H, now=t0 + 20)
check(a2 is not None, "an UNHEARD warning does not block the same door for 45 s (old bug)", "")
got = book.active("phone", 0, lambda d: H, now=t0 + 21)
check([a["id"] for a in got] == [a2["id"]] and a2["outcome"] == "delivered", "phone polls -> delivered",
      a2["outcome"])
book.mark(a2["id"], "displayed", now=t0 + 21.2)
book.mark(a2["id"], "spoken", now=t0 + 23)
check(a2["outcome"] == "spoken" and a2["spoken_at"] == t0 + 23, "phone reports displayed + spoken", a2["outcome"])
check(book.consider(DOOR, frame(t0 + 40, "f4"), H, H, now=t0 + 40) is None and book.stats["repeated"] == 1,
      "a SPOKEN warning is not repeated within 45 s", f"repeated={book.stats['repeated']}")
check(book.consider(DOOR, frame(t0 + 23 + hazards.REPEAT_S + 1, "f5"), H, H,
                    now=t0 + 23 + hazards.REPEAT_S + 1) is not None,
      "after 45 s the same door is warned again (still in front)", "")
a3 = book.consider(dict(DOOR, label_en="stairs going down"), frame(t0 + 80, "f6"), H, H, now=t0 + 80)
book.mark(a3["id"], "skipped", "hands-free off and screen reader speaking", now=t0 + 81)
check(a3["outcome"] == "skipped" and "screen reader" in a3["reason"], "skipped with a reason", a3["reason"])
check(book.mark("nope", "spoken") is None, "unknown warning id -> rejected", "")
check(book.consider(dict(DOOR, in_path=False), frame(t0 + 90, "f7"), H, H, now=t0 + 90) is None,
      "an object not in the path is never a warning (unchanged)", "")

# ---- Option D lifecycle (hands-free test 30 Nov: held warnings expired unspoken) -------------
a4 = book.consider(dict(DOOR, label_en="chair"), frame(t0 + 200, "f8"), H, H, now=t0 + 200)
book.active("phone", 0, lambda d: H, now=t0 + 201)                 # delivered
book.mark(a4["id"], "displayed", now=t0 + 201.2)                     # shown, never spoken
book.active("phone", 0, lambda d: H, now=t0 + 200 + hazards.ALERT_TTL_S + 1)
ended = [e for e in book.ended if e["alert"] is a4]
check(ended and ended[0]["outcome"] == "expired" and a4["reason"],
      "shown but never spoken, then expired -> an EXPLICIT reason (was empty)", repr(a4["reason"]))

# ---- D1 evidence (APK #10: withdrawn on ONE live sample, 20 bits / 0.867, chair still in view) ----
rb = hazards.AlertBook()
NEAR, FAR = H ^ 0b1111, H ^ ((1 << 20) - 1)                        # 4 bits away / 20 bits away
ra = rb.consider(dict(DOOR, label_en="chair"), frame(t0 + 300, "r1"), H, H, now=t0 + 300)
rb.active("phone", 0, lambda d: NEAR, now=t0 + 300.3, colour_for=lambda al: 0.95)
first = list(rb.rechecks)
check(len(first) == 1 and first[0] == {"id": ra["id"], "age_s": 0.3, "bits": 4, "colour": 0.95, "kept": True},
      "a passing pre-delivery re-check is recorded (bits, colour, kept)", str(first))
rb.active("phone", 0, lambda d: FAR, now=t0 + 301, colour_for=lambda al: 0.95)
check(rb.rechecks == [], "after delivery: no more re-check records (only pre-delivery decisions)", str(rb.rechecks))
rc = rb.consider(dict(DOOR, label_en="table"), frame(t0 + 400, "r2"), H, H, now=t0 + 400)
rb.active("phone", 0, lambda d: FAR, now=t0 + 400.3, colour_for=lambda al: 0.867)
check(rb.rechecks == [{"id": rc["id"], "age_s": 0.3, "bits": 20, "colour": 0.867, "kept": False}]
      and rc["outcome"] == "withdrawn",
      "the APK #10 sample (20 bits, 0.867) is recorded and the rule is UNCHANGED (still withdrawn)", str(rb.rechecks))

# The answer hold: APK #9 (no capability) keeps it; a pause/resume phone gets warnings at once.
import asyncio
import time as _time
import memory_service as m

class _PlayingAnswer:                                    # an answer whose audio is still playing
    started = _time.perf_counter()
    done = True
    error = None
    stream_started_at = started
    finished_at = started
    def audio_seconds(self):
        return 84.0

m.live_hash = lambda device: H
m.memory.alert_book = hazards.AlertBook()
m.memory.answer_jobs["phone"] = _PlayingAnswer()
recorded = []
m.diagnostics.record = lambda *a, **k: recorded.append((a, k))
held_alert = m.memory.alert_book.consider(DOOR, {"id": "live", "device": "phone", "captured_at": _time.time()}, H, H)
old = asyncio.run(m.memory_alerts(after=0, device="phone"))
check(old["alerts"] == [] and old.get("held") == "answer playing",
      "APK #9 (no capability): warnings still HELD while the answer plays (unchanged)", str(old)[:80])
new = asyncio.run(m.memory_alerts(after=0, device="phone", caps="pause_resume"))
check([a["id"] for a in new["alerts"]] == [held_alert["id"]] and "held" not in new,
      "pause/resume phone (caps=pause_resume): warning delivered AT ONCE during the answer", str(new)[:80])
re = [k for a, k in recorded if a[:2] == ("warning", "recheck")]
check(len(re) == 1 and re[0]["id"] == held_alert["id"] and re[0]["kept"] is True and re[0]["bits"] == 0,
      "memory_alerts writes the pre-delivery re-check to the diagnostics", str(re)[:120])
m.memory.answer_jobs.pop("phone", None)

print(f"\n{sum(results)}/{len(results)} warning delivery checks passed")
sys.exit(0 if all(results) else 1)
