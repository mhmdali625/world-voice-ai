"""
Obstacle check: Groq as a BACKUP after 4 s (offline, mocked network; approved 1 Dec 2026).

Door test 30 Nov 23:54:24-38: gemini-3.1-flash-lite 503 after 4.3 s, gemini-3.5-flash no answer in
8 s, then Groq found the door in 1.6 s (13.9 s). memory_service._probe_call now starts Groq as well
when Gemini has no result after 4 s (only if Groq's own limits allow it); an obstacle found is used
at once, "no obstacle" only once the other provider has also finished or failed.

REAL code under test: memory_service._probe_call, vision.generate (model order, quota ledger,
cool-downs, 8-s limit), groq_vision.analyze_frame/_send/background_allowed. Only the network is
fake: a fake Gemini client and a fake HTTP client inside groq_vision record every request that
starts, finishes or is CANCELLED. No request can leave the laptop.

  python test_probe_race.py
  WV_TEST_MEMORY_SERVICE_DIR=<folder with a memory_service.py> python test_probe_race.py  (mutations)
"""
import os as _os, sys as _sys, tempfile as _tempfile
_os.environ["WV_DIAG_DIR"] = _tempfile.mkdtemp(prefix="wv_test_diag_")
_os.environ["WV_QUOTA_STATE"] = _os.path.join(_tempfile.mkdtemp(prefix="wv_test_quota_"), "quota_state.json")
for _k in ("GEMINI_API_KEY", "GROQ_API_KEY", "AZURE_SPEECH_KEY", "ELEVENLABS_API_KEY"):
    _os.environ[_k] = ""
_os.environ["WV_NET_PROBE_HOSTS"] = "127.0.0.1:9"
if _os.environ.get("WV_TEST_MEMORY_SERVICE_DIR"):
    _sys.path.insert(0, _os.environ["WV_TEST_MEMORY_SERVICE_DIR"])

import asyncio
import json
import time
import types as _pytypes
from pathlib import Path

import httpx
from google.genai import errors

import config
import groq_vision
import memory_service as m
import quota
import vision

RESULTS = []


def check(ok, name, detail=""):
    RESULTS.append(bool(ok))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}{('  -> ' + str(detail)) if detail and not ok else ''}", flush=True)


DOOR = {"label_en": "closed door", "label_fr": "porte fermée", "label_ar": "باب مغلق", "label_lb": "باب مسكّر",
        "position": "ahead", "in_path": True, "certain": True}
LITE, LITE31, FLASH = "gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3.5-flash"
GROQ = groq_vision.BUDGET_NAME


class Calls:
    """Every fake network request: started / finished / cancelled (per provider)."""
    def __init__(self):
        self.log = []                                   # (provider, model, event, t)
        self.t0 = time.perf_counter()

    def add(self, provider, model, event):
        self.log.append((provider, model, event, round(time.perf_counter() - self.t0, 2)))

    def count(self, provider, event, model=None):
        return sum(1 for p, mo, e, _ in self.log if p == provider and e == event and (model is None or mo == model))

    def running(self):
        started = len([1 for _, _, e, _ in self.log if e == "started"])
        ended = len([1 for _, _, e, _ in self.log if e in ("finished", "failed", "cancelled")])
        return started - ended


class FakeGemini:
    """client.aio.models.generate_content(model=..., ...): scripted per model."""
    def __init__(self, calls, script):
        self.calls, self.script = calls, script
        self.aio = _pytypes.SimpleNamespace(models=_pytypes.SimpleNamespace(generate_content=self.generate_content))

    async def generate_content(self, model, contents, config):
        kind, delay, hazards = self.script.get(model, ("hang", 0, None))
        self.calls.add("gemini", model, "started")
        try:
            if kind == "hang":
                await asyncio.sleep(3600)
            await asyncio.sleep(delay)
            if kind == "503":
                self.calls.add("gemini", model, "failed")
                raise errors.ServerError(503, {"error": {"code": 503, "message": "overloaded", "status": "UNAVAILABLE"}})
            self.calls.add("gemini", model, "finished")
            boxed = [dict(h, box_2d=[100, 200, 900, 800]) for h in hazards]
            return _pytypes.SimpleNamespace(text=json.dumps({"hazards": boxed}, ensure_ascii=False))
        except asyncio.CancelledError:
            self.calls.add("gemini", model, "cancelled")
            raise


def fake_groq_httpx(calls, behaviour):
    """A stand-in for the httpx module inside groq_vision only (AsyncClient + HTTPError)."""
    kind, delay, hazards = behaviour

    class Response:
        def __init__(self, status, payload):
            self.status_code, self._payload = status, payload
            self.text = json.dumps(payload)

        def json(self):
            return self._payload

    class Client:
        def __init__(self, timeout=None):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None):
            calls.add("groq", GROQ, "started")
            try:
                if kind == "hang":
                    await asyncio.sleep(3600)
                await asyncio.sleep(delay)
                if kind == "500":
                    calls.add("groq", GROQ, "failed")
                    return Response(500, {"error": "server error"})
                calls.add("groq", GROQ, "finished")
                content = __import__("json").dumps({"caption": "a door", "text": "", "text_languages": [],
                                                    "objects": ["door"], "hazards": hazards}, ensure_ascii=False)
                return Response(200, {"usage": {"prompt_tokens": 900},
                                      "choices": [{"message": {"content": content}}]})
            except asyncio.CancelledError:
                calls.add("groq", GROQ, "cancelled")
                raise

    return _pytypes.SimpleNamespace(AsyncClient=Client, HTTPError=httpx.HTTPError)


REAL_HTTPX = groq_vision.httpx


def fresh_world(gemini_script, groq_behaviour, lite_reserved=False, groq_throttled=False):
    """New quota ledger (temp file), no cool-downs, fresh Groq throttle; returns (svc, calls, budget)."""
    b = quota.GeminiBudget(state_path=Path(_tempfile.mkdtemp(prefix="wv_race_q_")) / "q.json")
    if lite_reserved:                       # the door test's state: 147 left -> reserved for questions
        b.daily[LITE] = {"user": 151, "background": 202}
    vision.budget = groq_vision.budget = m.budget = b
    vision._cooling.clear()
    vision.events.clear()
    groq_vision._token_log.clear()
    groq_vision._last_background = time.time() if groq_throttled else 0.0
    config.GROQ_API_KEY = "placeholder-test-key"          # 'configured' - the network itself is fake
    calls = Calls()
    groq_vision.httpx = fake_groq_httpx(calls, groq_behaviour)
    svc = m.MemoryService()
    svc.client = FakeGemini(calls, gemini_script)
    return svc, calls, b


def used(b, model):
    d = b.daily.get(model, {})
    return int(d.get("user", 0)) + int(d.get("background", 0))


async def run(svc, backup_after_s):
    t = time.perf_counter()
    found, source, why = await svc._probe_call(b"\xff\xd8fake-jpeg", backup_after_s=backup_after_s)
    return found, source, why, round(time.perf_counter() - t, 2)


def our_tasks():
    names = ("gemini", "groq", "generate", "analyze_frame", "_send", "generate_content", "post")
    cur = asyncio.current_task()
    return [t for t in asyncio.all_tasks() if t is not cur and not t.done()
            and getattr(t.get_coro(), "__qualname__", "").split(".")[-1] in names]


def labels(found):
    return [h["label_en"] for h in (found or [])]


async def main():
    q = 0.3                                     # short backup point for the fast scenarios
    print("[1] Gemini answers before the backup point: Groq never called (unchanged behaviour)")
    svc, c, b = fresh_world({LITE: ("ok", 0.05, [DOOR])}, ("ok", 0.05, [DOOR]))
    found, source, why, s = await run(svc, q)
    check(labels(found) == ["closed door"] and source == LITE, "1a. fast Gemini obstacle used", (found, source))
    check(c.count("groq", "started") == 0 and used(b, GROQ) == 0, "1b. no Groq request", c.log)
    check(used(b, LITE) == 1 and c.count("gemini", "started") == 1, "1c. exactly 1 Gemini request counted", c.log)
    svc, c, b = fresh_world({LITE: ("ok", 0.05, [])}, ("ok", 0.05, [DOOR]))
    found, source, why, s = await run(svc, q)
    check(found == [] and source == LITE and c.count("groq", "started") == 0, "1d. fast Gemini 'no obstacle' used, no Groq",
          (found, source, c.log))

    print("[2] slow Gemini, Groq backup finds the obstacle first")
    svc, c, b = fresh_world({LITE: ("ok", 1.5, [DOOR])}, ("ok", 0.1, [DOOR]))
    found, source, why, s = await run(svc, q)
    check(labels(found) == ["closed door"] and source == "groq", "2a. Groq obstacle used", (found, source))
    check(s < 0.9, "2b. result at ~0.4 s, not after the slow Gemini (1.5 s)", s)
    check(c.count("gemini", "cancelled") == 1 and c.count("gemini", "finished") == 0,
          "2c. the slow Gemini REQUEST itself was cancelled (not left running)", c.log)
    check(used(b, LITE) == 1 and used(b, GROQ) == 1, "2d. ledger: exactly 1 Gemini + 1 Groq (both were sent)",
          (b.daily,))
    check(not vision._cooling, "2e. the cancelled model is NOT paused (no false timeout)", vision._cooling)

    print("[3] Groq says 'no obstacle' first, slower Gemini finds it: the obstacle is NOT lost")
    svc, c, b = fresh_world({LITE: ("ok", 1.0, [DOOR])}, ("ok", 0.05, []))
    found, source, why, s = await run(svc, q)
    check(labels(found) == ["closed door"] and source == LITE, "3a. Gemini's obstacle used (Groq's empty answer waited)",
          (found, source))
    check(s >= 0.95, "3b. it waited for Gemini instead of accepting 'no obstacle'", s)
    check(c.count("groq", "finished") == 1 and c.count("gemini", "finished") == 1, "3c. both finished, nothing cancelled",
          c.log)

    print("[4] Gemini says 'no obstacle' first, Groq finds it: the obstacle is NOT lost")
    svc, c, b = fresh_world({LITE: ("ok", 0.6, [])}, ("ok", 0.8, [DOOR]))
    found, source, why, s = await run(svc, q)
    check(labels(found) == ["closed door"] and source == "groq", "4a. Groq's obstacle used", (found, source))
    check(s >= 1.0, "4b. Gemini's empty answer was not accepted while Groq was still running", s)

    print("[5] both say 'no obstacle': accepted only when both have finished")
    svc, c, b = fresh_world({LITE: ("ok", 0.6, [])}, ("ok", 0.9, []))
    found, source, why, s = await run(svc, q)
    check(found == [] and s >= 1.1 and c.count("groq", "finished") == 1 and c.count("gemini", "finished") == 1,
          "5a. empty result after BOTH finished", (found, s, c.log))

    print("[6] Gemini fails BEFORE the backup point: the sequential Groq fallback, as before")
    svc, c, b = fresh_world({LITE: ("503", 0.05, None), LITE31: ("503", 0.05, None), FLASH: ("503", 0.05, None)},
                            ("ok", 0.1, [DOOR]))
    found, source, why, s = await run(svc, q)
    check(labels(found) == ["closed door"] and source == "groq" and c.count("groq", "started") == 1,
          "6a. Groq fallback after the Gemini failures, one Groq request", (found, source, c.log))
    check(used(b, LITE) + used(b, LITE31) + used(b, FLASH) == 3, "6b. 3 Gemini requests counted (all sent)", b.daily)

    print("[7] Groq's own limits are respected (throttled: no backup)")
    svc, c, b = fresh_world({LITE: ("ok", 0.8, [DOOR])}, ("ok", 0.05, [DOOR]), groq_throttled=True)
    found, source, why, s = await run(svc, q)
    check(source == LITE and c.count("groq", "started") == 0 and used(b, GROQ) == 0,
          "7a. throttled Groq never started; slow Gemini used as today", (source, c.log))

    print("[8] Groq backup fails, Gemini still finds the obstacle")
    svc, c, b = fresh_world({LITE: ("ok", 1.0, [DOOR])}, ("500", 0.05, None))
    found, source, why, s = await run(svc, q)
    check(labels(found) == ["closed door"] and source == LITE, "8a. Gemini's obstacle used after Groq's error", (source, why))

    print("[9] both fail: a failed check, as today (with both reasons)")
    svc, c, b = fresh_world({LITE: ("503", 0.5, None), LITE31: ("503", 0.05, None), FLASH: ("503", 0.05, None)},
                            ("500", 0.05, None))
    found, source, why, s = await run(svc, q)
    check(found is None and "gemini:" in why and "groq:" in why, "9a. None + reasons from both providers", (found, why))
    check(c.count("groq", "started") == 1, "9b. Groq tried once only (no second sequential try)", c.log)
    check(why.count("groq:") == 1 and "throttled" not in why,
          "9c. the reason names the real Groq error once (no misleading 'throttled' after the backup ran)", why)

    print("[10] the whole check cancelled from outside (service stop): no request left running")
    svc, c, b = fresh_world({LITE: ("hang", 0, None)}, ("hang", 0, None))
    task = asyncio.ensure_future(svc._probe_call(b"x", backup_after_s=0.2))
    await asyncio.sleep(0.5)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    await asyncio.sleep(0.05)
    check(c.count("gemini", "cancelled") == 1 and c.count("groq", "cancelled") == 1 and c.running() == 0,
          "10a. both underlying requests cancelled", c.log)

    print("[11] REPLAY of the door test, real 4.0-s backup point")
    svc, c, b = fresh_world({LITE31: ("503", 0.4, None), FLASH: ("hang", 0, None)}, ("ok", 0.3, [DOOR]),
                            lite_reserved=True)
    found, source, why, s = await run(svc, 4.0)
    check(labels(found) == ["closed door"] and source == "groq", "11a. door found by the Groq backup", (found, source, why))
    check(4.0 <= s < 5.2, "11b. result at ~4.3 s (was 13.9 s on the phone; 8.7 s if sequential here)", s)
    check(c.count("gemini", "started", LITE) == 0 and used(b, LITE) == 353,
          "11c. flash-lite still reserved for questions (not used, ledger unchanged)", (c.log, b.daily.get(LITE)))
    check(c.count("gemini", "started", LITE31) == 1 and c.count("gemini", "started", FLASH) == 1
          and c.count("gemini", "cancelled", FLASH) == 1, "11d. order unchanged: 3.1-flash-lite (503) then 3.5-flash, cancelled",
          c.log)
    check(used(b, LITE31) == 1 and used(b, FLASH) == 1 and used(b, GROQ) == 1, "11e. ledger: exactly the 3 requests sent",
          b.daily)
    check(("gemini-3.1-flash-lite", "background") in vision._cooling
          and ("gemini-3.5-flash", "background") not in vision._cooling,
          "11f. 503 still pauses 3.1-flash-lite (unchanged); cancelled 3.5-flash not paused", vision._cooling)

    print("[12] the 8-s Gemini limit is unchanged (Groq throttled: Gemini timeout, then fallback refused)")
    svc, c, b = fresh_world({LITE: ("hang", 0, None), LITE31: ("hang", 0, None), FLASH: ("hang", 0, None)},
                            ("ok", 0.05, [DOOR]), groq_throttled=True)
    t0 = time.perf_counter()
    found, source, why, s = await run(svc, 0.3)
    check(found is None and 23.5 <= s <= 25.5 and c.count("gemini", "started") == 3,
          "12a. three 8-s timeouts in model order, then failure (as before)", (s, why))
    check("throttled" in why, "12b. Groq refused by its own limits, reason given", why)

    await asyncio.sleep(0.05)
    check(not our_tasks(), "13. no probe / provider task left running after all scenarios", our_tasks())
    groq_vision.httpx = REAL_HTTPX


asyncio.run(main())
passed = sum(RESULTS)
print(f"\n{passed}/{len(RESULTS)} probe-race checks passed")
_sys.exit(0 if passed == len(RESULTS) else 1)
