"""
Vision cool-down scopes and causes (APK #10 phone test, 30 Nov 2026) - SIMULATED Gemini, no
request, no quota, no real network check (neterrors.probe_once is replaced).

The defect: during a ~40 s home-internet cut, ONE background obstacle check timed out (8 s) and
paused the only model for 600 s for EVERYTHING -> the next question (internet back) went to the
small local model and no obstacle check ran for 10 minutes.

Checks:
  1. replay: probe timeout (cloud reachable = genuinely slow) -> the user question still uses it;
     obstacle checks / background analysis stay paused
  2. probe timeout while the cloud is unreachable -> a network pause (30 s), offline accounting
  3. the internet comes back (connectivity monitor) -> the pause is lifted at once
  4. a 5xx pause (a real server answer) is NOT lifted by the internet coming back
  5. a USER timeout still pauses the model for users and background (unchanged behaviour)
  6. a USER timeout during an outage -> network pause, lifted when the internet is back
  7. the reachability check never delays the caller
  8. background 5xx / network errors never pause the model for users
Usage: .venv\\Scripts\\python test_vision_cooling.py
"""
import os as _os, sys as _sys, tempfile as _tempfile
_os.environ["WV_DIAG_DIR"] = _tempfile.mkdtemp(prefix="wv_test_diag_")
_os.environ["WV_QUOTA_STATE"] = _os.path.join(_tempfile.mkdtemp(prefix="wv_test_quota_"), "quota_state.json")
if "--live" not in _sys.argv:
    _os.environ["GEMINI_API_KEY"] = ""
    _os.environ["GROQ_API_KEY"] = ""

import asyncio
import sys
import tempfile
import time
from pathlib import Path

from google.genai import errors

import config
import neterrors
import quota
import vision

results: list[tuple[bool, str, str]] = []


def check(ok, name: str, detail: str = "") -> None:
    results.append((bool(ok), name, detail))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}  -> {detail}", flush=True)


class FakeClient:
    def __init__(self, behaviour: dict[str, list]):
        self.behaviour, self.calls = behaviour, []
        outer = self

        class Models:
            async def generate_content(self, model, contents, config):
                outer.calls.append(model)
                action = outer.behaviour[model].pop(0) if outer.behaviour.get(model) else "ok"
                if action == "ok":
                    return type("R", (), {"text": f"answer from {model}"})()
                if action == "slow":
                    await asyncio.sleep(5)
                    return type("R", (), {"text": "late"})()
                raise action

        self.aio = type("Aio", (), {"models": Models()})()


NET = {"reachable": True, "delay": 0.0, "checks": 0}


async def fake_probe_once() -> bool:
    NET["checks"] += 1
    await asyncio.sleep(NET["delay"])
    return NET["reachable"]


def reset(models: list[str], reachable: bool = True, delay: float = 0.0) -> quota.GeminiBudget:
    config.VISION_MODELS = models
    b = quota.GeminiBudget(state_path=Path(tempfile.mkdtemp()) / "quota_state.json")
    vision.budget = b
    vision._unavailable_until.clear()
    vision._cooling.clear()
    neterrors.probe_once = fake_probe_once
    NET.update(reachable=reachable, delay=delay, checks=0)
    neterrors.NET_STATE.update(online=True, failed_probes=0, changed_at=time.time() - 3600)
    neterrors._recent_failures.clear()
    return b


async def settle() -> None:
    """Let the background reachability check finish."""
    for _ in range(50):
        if not vision._classify_tasks:
            return
        await asyncio.sleep(0.02)


def internet_back() -> None:
    """What neterrors.probe_once does when the internet returns after being offline."""
    neterrors.NET_STATE.update(online=True, failed_probes=0, changed_at=time.time())


def api_error(code: int) -> errors.APIError:
    return errors.APIError(code, {"error": {"code": code, "message": "high demand", "status": "X"}})


async def main() -> None:
    print("\n[1] APK #10 replay: a slow background obstacle check must not block a question", flush=True)
    reset(["gemini"], reachable=True)
    c = FakeClient({"gemini": ["slow"]})
    try:
        await vision.generate(c, ["probe"], None, "probe", attempt_timeout=0.2)
        probe_failed = False
    except vision.NoCloudVision:
        probe_failed = True
    await settle()
    check(probe_failed and NET["checks"] == 1, "probe timeout -> NoCloudVision for the probe, one reachability check",
          f"checks {NET['checks']}")
    check(vision.usable("gemini", "user"), "the user question may still use the model",
          vision.unusable_reason("gemini", "user") or "usable")
    c2 = FakeClient({})
    _, model = await vision.generate(c2, ["question"], None, "user")
    check(model == "gemini" and c2.calls == ["gemini"], "the next question is answered by it (not the local model)",
          f"calls {c2.calls}")
    check(not vision.usable("gemini", "probe") and not vision.usable("gemini", "background"),
          "a genuinely slow model stays paused for obstacle checks / background analysis",
          vision.unusable_reason("gemini", "probe"))
    left = vision._cooling_left("gemini", "probe")
    check(590 < left <= 600, "background pause = 600 s (cloud was reachable: slow model)", f"{left:.0f} s")

    print("\n[2] Probe timeout while the cloud is unreachable = the network, not the model", flush=True)
    reset(["gemini"], reachable=False)
    c = FakeClient({"gemini": ["slow"]})
    try:
        await vision.generate(c, ["probe"], None, "probe", attempt_timeout=0.2)
    except vision.NoCloudVision:
        pass
    await settle()
    left = vision._cooling_left("gemini", "probe")
    entry = vision._cooling[("gemini", "background")]
    check(entry["cause"] == "network" and 25 < left <= 30, "re-classified: network pause of 30 s",
          f"{entry['cause']}, {left:.1f} s")
    check(len(neterrors._recent_failures) == 1, "counted as a network failure (offline accounting)",
          f"{len(neterrors._recent_failures)}")
    check(vision.usable("gemini", "user"), "users unaffected", vision.unusable_reason("gemini", "user") or "usable")

    print("\n[3] The internet comes back -> obstacle checks resume at once", flush=True)
    neterrors.NET_STATE.update(online=False, changed_at=time.time())       # monitor: offline
    check(not vision.usable("gemini", "probe"), "still paused while offline", vision.unusable_reason("gemini", "probe"))
    time.sleep(0.01)
    internet_back()
    check(vision.usable("gemini", "probe"), "monitor saw the internet return -> pause lifted",
          vision.unusable_reason("gemini", "probe") or "usable")
    reset(["gemini"], reachable=True)                                      # slow-model pause, then a later outage
    c = FakeClient({"gemini": ["slow"]})
    try:
        await vision.generate(c, ["probe"], None, "probe", attempt_timeout=0.2)
    except vision.NoCloudVision:
        pass
    await settle()
    neterrors.NET_STATE.update(online=False, changed_at=time.time())
    time.sleep(0.01)
    internet_back()
    check(vision.usable("gemini", "probe"), "a timeout pause from before an outage+return is lifted too",
          vision.unusable_reason("gemini", "probe") or "usable")

    print("\n[4] A real server answer (5xx) is not lifted by connectivity", flush=True)
    reset(["main", "second"])
    c = FakeClient({"second": [api_error(503)]})
    try:
        await vision.generate(c, ["q"], None, "user", models=["second"])
    except vision.NoCloudVision:
        pass
    time.sleep(0.01)
    internet_back()
    check(not vision.usable("second", "user") and vision._cooling[("second", "user")]["cause"] == "server",
          "503 pause kept after the internet returns", vision.unusable_reason("second", "user"))

    print("\n[5] A USER timeout (cloud reachable) keeps today's behaviour", flush=True)
    reset(["model-a", "model-b"], reachable=True)
    c = FakeClient({"model-a": ["slow"]})
    t = time.perf_counter()
    _, model = await vision.generate(c, ["q"], None, "user", attempt_timeout=0.3)
    await settle()
    check(model == "model-b" and time.perf_counter() - t < 1.5, "slow model abandoned, next model answers",
          f"{model}, {time.perf_counter() - t:.2f} s")
    check(not vision.usable("model-a", "user") and not vision.usable("model-a", "background")
          and vision._cooling_left("model-a", "user") > 590,
          "paused 600 s for users AND background", vision.unusable_reason("model-a", "user"))

    print("\n[6] A USER timeout during an outage -> network pause, lifted when the internet is back", flush=True)
    reset(["model-a", "model-b"], reachable=False)
    c = FakeClient({"model-a": ["slow"]})
    await vision.generate(c, ["q"], None, "user", attempt_timeout=0.3)
    await settle()
    left = vision._cooling_left("model-a", "user")
    check(vision._cooling[("model-a", "user")]["cause"] == "network" and left <= 30,
          "re-classified for both scopes: 30 s", f"{left:.1f} s")
    time.sleep(0.01)
    internet_back()
    check(vision.usable("model-a", "user"), "usable for the next question once the internet is back",
          vision.unusable_reason("model-a", "user") or "usable")

    print("\n[7] The reachability check never delays the caller", flush=True)
    reset(["model-a", "model-b"], reachable=False, delay=2.0)
    c = FakeClient({"model-a": ["slow"]})
    t = time.perf_counter()
    _, model = await vision.generate(c, ["q"], None, "user", attempt_timeout=0.3)
    took = time.perf_counter() - t
    check(model == "model-b" and took < 1.0, "answer returned before the 2 s check finished", f"{took:.2f} s")
    await asyncio.sleep(2.2)
    check(vision._cooling[("model-a", "user")]["cause"] == "network", "the late check still re-classifies",
          vision._cooling[("model-a", "user")]["cause"])

    print("\n[8] Background 5xx / network errors never pause the model for users", flush=True)
    reset(["main", "second"])
    c = FakeClient({"second": [api_error(503)]})
    try:
        await vision.generate(c, ["q"], None, "background", models=["second"])
    except vision.NoCloudVision:
        pass
    check(vision.usable("second", "user") and not vision.usable("second", "background"),
          "background 503 -> background paused, users not", vision.unusable_reason("second", "background"))
    reset(["main"])
    c = FakeClient({"main": [ConnectionResetError("reset")]})
    try:
        await vision.generate(c, ["q"], None, "probe")
    except vision.NoCloudVision:
        pass
    check(vision.usable("main", "user") and not vision.usable("main", "probe"),
          "probe connection reset -> 30 s for obstacle checks only", vision.unusable_reason("main", "probe"))
    check("main (background)" in vision.status()["cooling"] and "main (user)" not in vision.status()["cooling"],
          "dashboard status names the scope", str(vision.status()["cooling"]))

    failed = [r for r in results if not r[0]]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed", flush=True)
    sys.exit(1 if failed else 0)


asyncio.run(main())
