"""
D3 under simulated HEAVY load (WARNING_SYSTEM_ROOT_CAUSE_REPORT.md Fix 4): memory analysis tries to
take every request it can, per minute and over a whole day; obstacle checks must keep their slot
and their daily reserve, and questions their own. Pure budget logic on a private GeminiBudget
(state_path=None: the real quota_state.json is never read or written). No request of any kind.

Usage: .venv\\Scripts\\python test_d3_heavy_load.py
"""
import sys
import time

import quota
import vision
from quota import GeminiBudget, PROBE_DAILY_RESERVE, PROBE_MINUTE_SLOTS, USER_DAILY_RESERVE

results = []


def check(ok, name, detail=""):
    results.append(bool(ok))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}  -> {detail}", flush=True)


MODEL = "gemini-3.5-flash-lite"
LIMIT = quota.daily_limit(MODEL)


def fresh() -> GeminiBudget:
    b = GeminiBudget(state_path=None)
    b.daily = {}
    b.last_user_at = -1e9                     # no question recently
    return b


def new_minute(b: GeminiBudget) -> None:
    """Move every call of the last minute 61 s into the past (the rolling window empties)."""
    b.calls = type(b.calls)((t - 61.0, k, m) for t, k, m in b.calls)


# ---- per minute ---------------------------------------------------------------------------
b = fresh()
analysis = 0
while b.background_allowed(MODEL) and analysis < 100:      # analysis takes all it is allowed
    b.record("background", MODEL)
    analysis += 1
expected = b.per_minute - b.reserve - PROBE_MINUTE_SLOTS
check(analysis == expected, "memory analysis stops one slot before the background share",
      f"{analysis} analysis calls (per minute {b.per_minute}, questions {b.reserve}, probe slots {PROBE_MINUTE_SLOTS})")
check(b.background_allowed(MODEL, probe=True), "obstacle check still allowed in that saturated minute", "")
b.record("background", MODEL)
check(not b.background_allowed(MODEL, probe=True) and not b.background_allowed(MODEL),
      "after the probe slot: neither probes nor analysis touch the question reserve",
      f"{b.used_last_minute(MODEL)} of {b.per_minute} used, {b.per_minute - b.used_last_minute(MODEL)} left for questions")

# Sustained: 30 minutes, analysis greedy every minute, one obstacle check per minute.
b = fresh()
probes_ok = probes_refused = 0
for minute in range(30):
    new_minute(b)
    while b.background_allowed(MODEL):
        b.record("background", MODEL)
    if b.background_allowed(MODEL, probe=True):
        b.record("background", MODEL)
        probes_ok += 1
    else:
        probes_refused += 1
check(probes_ok == 30 and probes_refused == 0, "30 saturated minutes: an obstacle check every minute",
      f"{probes_ok} allowed, {probes_refused} refused; {b.used_today(MODEL)} used today")

# A question in flight still pauses both (questions first) - unchanged.
b = fresh()
b.user_inflight = 1
check(not b.background_allowed(MODEL, probe=True) and not b.background_allowed(MODEL),
      "question in flight: probes and analysis wait (questions first)", "")

# ---- daily --------------------------------------------------------------------------------
b = fresh()
b.daily = {MODEL: {"user": 0, "background": LIMIT - USER_DAILY_RESERVE - 1}}
analysis = 0
while True:
    new_minute(b)
    if not b.background_allowed(MODEL):
        break
    b.record("background", MODEL)
    analysis += 1
check(b.remaining_today(MODEL) == USER_DAILY_RESERVE, "memory analysis stops at the daily reserve",
      f"{analysis} more analysis call(s), {b.remaining_today(MODEL)} of {LIMIT} left")
probes = 0
while probes < 1000:
    new_minute(b)
    if b.background_allowed(MODEL):
        break                                                    # analysis must stay stopped
    if not b.background_allowed(MODEL, probe=True):
        break
    b.record("background", MODEL)
    probes += 1
check(probes == USER_DAILY_RESERVE - PROBE_DAILY_RESERVE and not b.background_allowed(MODEL),
      "obstacle checks keep running below the analysis stop, analysis never resumes",
      f"{probes} obstacle checks after analysis stopped")
check(b.remaining_today(MODEL) == PROBE_DAILY_RESERVE, "the last requests of the day stay for questions",
      f"{b.remaining_today(MODEL)} left for questions")

# Whole heavy day from zero: analysis greedy all day long, probes once a minute.
b = fresh()
analysis = probes = refused_while_analysis_ran = 0
for minute in range(24 * 60):
    new_minute(b)
    while b.background_allowed(MODEL):
        b.record("background", MODEL)
        analysis += 1
    if b.background_allowed(MODEL, probe=True):
        b.record("background", MODEL)
        probes += 1
    elif b.remaining_today(MODEL) > PROBE_DAILY_RESERVE:
        refused_while_analysis_ran += 1
check(refused_while_analysis_ran == 0, "heavy day: no obstacle check refused while the probe reserve lasts",
      f"analysis {analysis}, obstacle checks {probes}")
check(analysis + probes <= LIMIT - PROBE_DAILY_RESERVE and analysis <= LIMIT - USER_DAILY_RESERVE,
      "heavy day: analysis never went past its daily share",
      f"analysis {analysis} <= {LIMIT - USER_DAILY_RESERVE}; analysis + probes {analysis + probes} <= {LIMIT - PROBE_DAILY_RESERVE}")
check(b.remaining_today(MODEL) == PROBE_DAILY_RESERVE, "heavy day: question reserve intact at the end",
      f"{b.remaining_today(MODEL)} left")

# ---- the same decisions through the vision layer the obstacle check really uses -------------
real = vision.budget
real_before = (dict(real.stats), {m: dict(c) for m, c in real.daily.items()}, len(real.calls))
try:
    b = fresh()
    b.daily = {MODEL: {"user": 0, "background": LIMIT - USER_DAILY_RESERVE}}   # analysis share used up
    vision.budget = b
    check(not vision.usable(MODEL, "background") and vision.usable(MODEL, "probe")
          and vision.unusable_reason(MODEL, "probe") == "",
          "vision layer: background refused, obstacle check usable", vision.unusable_reason(MODEL, "background"))
finally:
    vision.budget = real
real_after = ({k: v for k, v in real.stats.items()}, {m: dict(c) for m, c in real.daily.items()}, len(real.calls))
check(real_after[1:] == real_before[1:] and real_after[0].get("background", 0) == real_before[0].get("background", 0),
      "the real budget (quota_state.json) was not used or changed", "no call recorded")

print(f"\n{sum(results)}/{len(results)} D3 heavy-load checks passed")
sys.exit(0 if all(results) else 1)
