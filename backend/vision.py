"""
One entry point for every Gemini vision request (live answers, photo
mode, background frame analysis): picks the model, keeps the quota
books, and falls back when a model cannot answer.

    WV_VISION_MODELS = gemini-3.5-flash-lite,gemini-3.1-flash-lite,gemini-3.5-flash

Order of the chain = order of preference. For each request:
  * skip a model marked EXHAUSTED (per-day 429 until Google's retry time)
    or UNAVAILABLE (404: model withdrawn);
  * background work skips a model whose day is down to the reserve for
    questions (quota.USER_DAILY_RESERVE);
  * on a per-day 429 -> mark exhausted, try the next model at once;
    on a per-minute 429, 5xx "high demand" or timeout -> try the next model;
  * if no model can answer -> NoCloudVision (callers then use the local
    model or say clearly that the service is unavailable).
"""

import asyncio
import re
import time

import httpx

from google.genai import errors

import config
import neterrors
from neterrors import is_network_error, note_network_failure, note_network_success
from quota import budget

_unavailable_until: dict[str, float] = {}
# A model that timed out or answered 5xx for a waiting user is skipped for a
# while instead of costing every question another 12 s (measured today:
# gemini-3.1-flash-lite and gemini-3.5-flash timing out / 503 again and again).
COOL_DOWN_S = 600.0
NETWORK_COOL_S = 30.0
# ========================================
# COOL-DOWN SCOPES (APK #10 phone test, 30 Nov 2026, 12:59:06)
# ========================================
# The home internet was cut for ~40 s. ONE background obstacle check timed out (8 s) and the
# single cool-down per model paused gemini for 600 s for EVERYTHING: the next user question
# (13:00:10, internet back) went to the small local model (first word 25 s) and no obstacle
# check ran for the rest of the session. Two flaws, both fixed here:
#   1. scope: a background/probe failure never pauses the model for a waiting user
#      (a user failure still pauses both: a model too slow for a person is not used for
#      background work either);
#   2. cause: a timeout is not proof of a slow model. A TCP reachability check (no request,
#      no quota) runs after it in the background; cloud unreachable -> it was the network
#      (30 s, offline accounting). A timeout / network pause that began before the
#      connectivity monitor saw the internet come back is lifted. 5xx pauses are kept.
# key (model, scope) -> {"until", "since", "cause": "timeout" | "network" | "server"}
_cooling: dict[tuple[str, str], dict] = {}
last_model: dict[str, str] = {}               # kind -> model that answered last
events: list[dict] = []                       # recent fallbacks, for the dashboard
_classify_tasks: set = set()                  # running reachability checks (kept referenced)


def _scope(kind: str) -> str:
    return "user" if kind == "user" else "background"


def _cool(model: str, kind: str, seconds: float, cause: str) -> dict:
    """Pause `model` for this request's scope (a user failure: both scopes)."""
    entry = {"until": time.time() + seconds, "since": time.time(), "cause": cause}
    for scope in (("user", "background") if kind == "user" else ("background",)):
        _cooling[(model, scope)] = entry
    return entry


def _cooling_left(model: str, kind: str, now: float | None = None) -> float:
    """Seconds this model stays paused for `kind` (0 = usable)."""
    now = now or time.time()
    entry = _cooling.get((model, _scope(kind)))
    if not entry or entry["until"] <= now:
        return 0.0
    net = neterrors.NET_STATE
    if (entry["cause"] in ("timeout", "network") and net["online"] is True
            and (net["changed_at"] or 0) > entry["since"]):
        return 0.0                      # the internet came back after this pause began
    return entry["until"] - now


async def _classify_timeout(model: str, kind: str, entry: dict) -> None:
    """After a timeout: was the cloud reachable at all? (TCP connect only, no quota.)"""
    try:
        reachable = await neterrors.probe_once()
    except Exception:  # noqa: BLE001 - a failed check proves nothing either way
        return
    if reachable:
        return                                          # the model itself was slow
    note_network_failure()
    if entry["cause"] == "timeout":                    # this entry object is shared by its scopes
        entry.update(until=time.time() + NETWORK_COOL_S, cause="network")
        _note(kind, model, f"the timeout was the network (cloud unreachable); paused {NETWORK_COOL_S:.0f} s")


class NoCloudVision(RuntimeError):
    """No Gemini model could answer (quota, outage or timeout)."""


def chain() -> list[str]:
    return list(config.VISION_MODELS)


def usable(model: str, kind: str) -> bool:
    if _unavailable_until.get(model, 0) > time.time() or budget.exhausted(model):
        return False
    if _cooling_left(model, kind) > 0:
        return False
    if kind in ("background", "probe"):
        return budget.remaining_today(model) > 0 and budget.background_allowed(model, probe=kind == "probe")
    return True


def unusable_reason(model: str, kind: str) -> str:
    """Why `model` cannot take a `kind` call now ("" = usable). For the diagnostics."""
    now = time.time()
    if _unavailable_until.get(model, 0) > now:
        return "model not available"
    if budget.exhausted(model):
        return "daily quota used up"
    left = _cooling_left(model, kind, now)
    if left > 0:
        return f"paused {int(left)} s after an error ({_cooling[(model, _scope(kind))]['cause']})"
    if kind in ("background", "probe"):
        if budget.remaining_today(model) <= 0:
            return "daily budget used up"
        if not budget.background_allowed(model, probe=kind == "probe"):
            return "background share of the budget used up / questions first"
    return ""


def _retry_seconds(error: errors.APIError) -> float | None:
    text = str(error)
    m = re.search(r"retryDelay['\"]?:\s*['\"](\d+(?:\.\d+)?)s", text)
    return float(m.group(1)) if m else None


def _note(kind: str, model: str, reason: str) -> None:
    events.append({"at": time.time(), "kind": kind, "model": model, "reason": reason})
    del events[:-30]
    print(f"[VISION] {kind}: {model} skipped ({reason})", flush=True)


async def generate(client, contents, generation_config, kind: str = "user",
                   attempt_timeout: float | None = None, models: list[str] | None = None):
    """
    Returns (response, model). Raises NoCloudVision when no model can answer.
    `kind`: "user" (a person is waiting) or "background".
    `models`: only these models of the chain (default: the whole chain).
    """
    tried = []
    for model in (models if models is not None else chain()):
        if not usable(model, kind):
            continue
        tried.append(model)
        budget.record("background" if kind == "probe" else kind, model)   # probes count as background
        try:
            call = client.aio.models.generate_content(model=model, contents=contents, config=generation_config)
            response = await (asyncio.wait_for(call, attempt_timeout) if attempt_timeout else call)
            if len(tried) > 1:
                budget.stats["fallbacks"] += 1
            last_model[kind] = model
            note_network_success()
            return response, model
        except asyncio.TimeoutError:
            entry = _cool(model, kind, COOL_DOWN_S, "timeout")
            limit = f"{attempt_timeout:.0f} s" if attempt_timeout else "the time limit"
            _note(kind, model, f"no answer within {limit}; paused {COOL_DOWN_S / 60:.0f} min "
                               f"for {'everything' if kind == 'user' else 'background work'} unless the "
                               f"network was the cause")
            task = asyncio.ensure_future(_classify_timeout(model, kind, entry))   # never delays the caller
            _classify_tasks.add(task)
            task.add_done_callback(_classify_tasks.discard)
        except errors.APIError as error:
            text = str(error)
            if error.code == 429 and "PerDay" in text:
                budget.mark_exhausted(model, _retry_seconds(error))
                _note(kind, model, "daily quota exhausted")
            elif error.code == 429:
                budget.rate_limited(30)
                _note(kind, model, "per-minute limit")
            elif error.code == 404:
                _unavailable_until[model] = time.time() + 24 * 3600
                _note(kind, model, "model not available")
            elif error.code in (500, 502, 503, 504):
                if model != chain()[0]:       # the main model keeps its hedged retries
                    _cool(model, kind, COOL_DOWN_S, "server")
                _note(kind, model, f"HTTP {error.code} (temporary)")
            else:
                raise
        except Exception as error:  # noqa: BLE001
            if not is_network_error(error):
                raise
            # No internet / connection reset: not the model's fault. Skip it briefly
            # (30 s, so it is tried again soon after the connection returns).
            _cool(model, kind, NETWORK_COOL_S, "network")
            _note(kind, model, f"network: {type(error).__name__}")
            note_network_failure()
    raise NoCloudVision(f"no Gemini model could answer (tried: {', '.join(tried) or 'none usable'})")


def answer_chain() -> list[dict]:
    """The order a waiting user's question is answered in (assistant_service)."""
    import groq_vision
    import local_ai
    rows = [{"name": chain()[0], "provider": "gemini", "usable": usable(chain()[0], "user")}]
    rows.append({"name": groq_vision.BUDGET_NAME, "provider": "groq", "usable": groq_vision.usable()})
    rows += [{"name": m, "provider": "gemini", "usable": usable(m, "user")} for m in chain()[1:]]
    local = local_ai._health.get(local_ai.VLM_URL)                       # cached /health of the local model
    rows.append({"name": "local (Qwen, offline)", "provider": "local", "usable": bool(local and local[1])})
    return rows


def status() -> dict:
    return {"chain": chain(), "answer_chain": answer_chain(),
            "usable_for_questions": [m for m in chain() if usable(m, "user")],
            "cooling": {f"{m} ({scope})": round(left) for (m, scope) in list(_cooling)
                        if (left := _cooling_left(m, scope))},
            "last_model": dict(last_model), "recent_fallbacks": events[-8:]}
