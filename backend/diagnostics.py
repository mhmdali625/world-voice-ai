"""
Runtime diagnostics for the physical phone tests (APK #6).

APK #5 passed every automated test but still failed on the Samsung; the real
failures could only be guessed. This module collects short, structured events
from the PHONE (playback, microphone/VAD, camera lifecycle, warnings) and from
the LAPTOP (recordings accepted / rejected by the speech checks, why), so the
next physical test can be diagnosed from facts.

    POST /diag/mobile            {device, events: [{t, area, event, ...}]}  (phone, batched)
    GET  /diag/events?device=&area=&limit=   newest first (dashboard System tab)

Privacy: NO audio, NO images, text fields capped at 120 characters. Kept in
memory (last 3000 events) and appended to storage/diagnostics/diag-YYYYMMDD.jsonl
(storage/ is excluded from Git); files older than DIAG_KEEP_DAYS are deleted.
Recognised speech ("heard") is kept in memory only; the files store its length.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections import deque
from pathlib import Path
import build_info

from fastapi import APIRouter, Request

router = APIRouter()

# WV_DIAG_DIR: tests point this at a temporary folder (30 Nov: offline test suites wrote their
# records into the real diagnostics files, mixing test events with phone-test evidence).
DIR = Path(os.getenv("WV_DIAG_DIR") or Path(__file__).resolve().parent / "storage" / "diagnostics")
MAX_EVENTS = 3000
KEEP_DAYS = 3
TEXT_CAP = 120

_events: deque[dict] = deque(maxlen=MAX_EVENTS)
_lock = threading.Lock()
_last_cleanup = 0.0


def _clean(value):
    if isinstance(value, str):
        return value[:TEXT_CAP]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, (list, tuple)):
        return [_clean(v) for v in list(value)[:20]]
    if isinstance(value, dict):
        return {str(k)[:40]: _clean(v) for k, v in list(value.items())[:30]}
    return str(value)[:TEXT_CAP]


# What the user SAID (recognised question text, or what a TV/radio said) is personal. It is
# kept only in memory for the live dashboard (gone at the next restart); the files on disk
# (kept KEEP_DAYS) store only its length (APK #6 review: transcripts were written to disk).
PRIVATE_FIELDS = ("heard", "question", "transcript")


def _for_disk(row: dict) -> dict:
    out = dict(row)
    for key in PRIVATE_FIELDS:
        if isinstance(out.get(key), str) and out[key]:
            out[key] = f"<{len(out[key])} chars, not stored>"
    return out


def _write(rows: list[dict]) -> None:
    global _last_cleanup
    try:
        DIR.mkdir(parents=True, exist_ok=True)
        path = DIR / f"diag-{time.strftime('%Y%m%d')}.jsonl"
        with path.open("a", encoding="utf-8") as f:
            for row in rows:
                f.write(json.dumps(_for_disk(row), ensure_ascii=False) + "\n")
        if time.time() - _last_cleanup > 3600:
            _last_cleanup = time.time()
            for old in DIR.glob("diag-*.jsonl"):
                if time.time() - old.stat().st_mtime > KEEP_DAYS * 86400:
                    old.unlink(missing_ok=True)
    except OSError:
        pass                                   # diagnostics never break the assistant


def record(area: str, event: str, device: str = "", source: str = "laptop", **data) -> None:
    """One event from the laptop side (e.g. a recording rejected by the speech check)."""
    row = {"t": round(time.time(), 3), "source": source, "device": device[:64], "area": area[:24],
           "backend_build": build_info.BUILD_ID,
           "event": event[:40], **{k: _clean(v) for k, v in data.items()}}
    with _lock:
        _events.append(row)
    _write([row])


@router.post("/diag/mobile")
async def mobile_events(request: Request):
    try:
        body = await request.json()
    except ValueError:
        return {"stored": 0}
    device = str(body.get("device", ""))[:64]
    app_build = str(body.get("app_build", ""))[:40]     # which APK sent it (audit M1)
    now = time.time()
    rows = []
    for e in list(body.get("events") or [])[:200]:
        if not isinstance(e, dict):
            continue
        t = e.get("t")
        t = t / 1000.0 if isinstance(t, (int, float)) and t > 1e11 else now   # phone sends ms
        rows.append({"t": round(t, 3), "source": "phone", "device": device,
                     "app_build": app_build, "backend_build": build_info.BUILD_ID,
                     "area": str(e.get("area", ""))[:24], "event": str(e.get("event", ""))[:40],
                     **{k: _clean(v) for k, v in e.items() if k not in ("t", "area", "event")}})
    with _lock:
        _events.extend(rows)
    _write(rows)
    return {"stored": len(rows)}


@router.get("/diag/events")
async def events(device: str = "", area: str = "", limit: int = 300):
    with _lock:
        rows = list(_events)
    if device:
        rows = [r for r in rows if r.get("device") == device]
    if area:
        wanted = set(area.split(","))
        rows = [r for r in rows if r.get("area") in wanted]
    rows = rows[-max(1, min(limit, MAX_EVENTS)):]
    rows.reverse()
    counts: dict[str, int] = {}
    for r in rows:
        key = f"{r.get('area')}:{r.get('event')}"
        counts[key] = counts.get(key, 0) + 1
    return {"events": rows, "counts": counts, "total_kept": len(_events)}
