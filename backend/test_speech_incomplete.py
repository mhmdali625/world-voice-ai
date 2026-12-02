"""
Incomplete answer audio (APK #10 S3, 30 Nov 2026) - offline: fake voices, no request, no quota.

The home internet was cut while a 1,856-character reading was being spoken: Azure timed out
(504) after 104.05 s of ~114 s of audio. The job ended with an error, the stream simply ended,
and nothing marked the answer as incomplete (the phone reported a normal end).

  1. replay: audio playing, then the voice fails -> status "incomplete", error kept, a
     diagnostics record; no second voice is mixed in (one voice per answer)
  2. the voice fails BEFORE anything was played -> the next approved voice speaks the whole
     answer (fallback preserved), not incomplete
  3. normal answer -> not incomplete
  4. failure with no audio at all -> error, not "incomplete" (nothing was spoken)
  5. a stopped (cancelled) answer is not reported as incomplete
Usage: .venv\\Scripts\\python test_speech_incomplete.py
"""
import os as _os, sys as _sys, tempfile as _tempfile
_os.environ["WV_DIAG_DIR"] = _tempfile.mkdtemp(prefix="wv_test_diag_")
_os.environ["WV_QUOTA_STATE"] = _os.path.join(_tempfile.mkdtemp(prefix="wv_test_quota_"), "quota_state.json")
if "--live" not in _sys.argv:
    _os.environ["GEMINI_API_KEY"] = ""
    _os.environ["GROQ_API_KEY"] = ""

import asyncio
import json
import sys
import time
from pathlib import Path

import config
import speech_jobs as sj
import tts_providers

results: list[tuple[bool, str, str]] = []


def check(ok, name: str, detail: str = "") -> None:
    results.append((bool(ok), name, detail))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}  -> {detail}", flush=True)


CHUNK = b"\x10\x00" * 2400            # 0.1 s of 24 kHz mono PCM
SCRIPT: dict = {}                      # provider -> "ok" | "fail_after_audio" | "fail_before_audio" | "hang"
GATE: dict = {}                        # provider -> asyncio.Event released by the test
CALLS: list[str] = []


async def fake_stream(text, language, on_model=None, models=None, part=None, provider=None):
    CALLS.append(provider)
    mode = SCRIPT.get(provider, "ok")
    if mode == "fail_before_audio":
        raise sj.TTSError(504, "Azure speech timed out.", True)
    for i in range(5):
        yield CHUNK
        if i == 1 and mode in ("fail_after_audio", "hang"):
            await GATE[provider].wait()                 # the phone has started playing meanwhile
            if mode == "fail_after_audio":
                raise sj.TTSError(504, "Azure speech timed out.", False)
    await asyncio.sleep(0)


tts_providers.stream_pcm = fake_stream
tts_providers._configured = lambda name: name in ("azure", "piper")     # noqa: SLF001
tts_providers.provider_blocked_for = lambda name: 0.0
tts_providers.choose_provider = lambda: "azure"
config.TTS_PROVIDERS = ["azure", "piper"]
config.TTS_SPLIT = 1
TEXT = "Vocabulary Strategy: Synonyms and Antonyms. " * 40              # a long reading


def diag_records(event: str) -> list[dict]:
    out = []
    for f in Path(_os.environ["WV_DIAG_DIR"]).glob("diag-*.jsonl"):
        out += [r for r in map(json.loads, f.read_text(encoding="utf-8").splitlines()) if r.get("event") == event]
    return out


async def wait_audio(job, timeout=3.0):
    t = time.perf_counter()
    while not job.pcm and time.perf_counter() - t < timeout:
        await asyncio.sleep(0.01)


async def main() -> None:
    print("\n[1] APK #10 S3 replay: the voice fails while the answer is playing", flush=True)
    SCRIPT.clear(); CALLS.clear(); SCRIPT["azure"] = "fail_after_audio"; GATE["azure"] = asyncio.Event()
    job = sj.SpeechJob(TEXT, "en", switch_after=2.5)
    await wait_audio(job)
    job.stream_started_at = time.perf_counter()        # the phone's player is playing this stream
    GATE["azure"].set()
    await asyncio.wait_for(job.task, 5)
    st = job.status()
    check(st["done"] and st["incomplete"] is True, "status: done AND incomplete", f"incomplete={st['incomplete']}")
    check(st["error"] and st["error"]["status"] == 504 and st["audio_seconds"] > 0,
          "the error and the partial audio are kept (phone can play what exists)",
          f"error {st['error']}, {st['audio_seconds']} s")
    check(CALLS == ["azure"] and job.provider == "azure", "no second voice mixed into the answer", f"calls {CALLS}")
    check(st["estimated_total_seconds"] > st["audio_seconds"], "the missing part is visible (estimate > audio)",
          f"{st['audio_seconds']} of ~{st['estimated_total_seconds']} s")
    rec = diag_records("answer_incomplete")
    check(len(rec) == 1 and rec[0]["audio_s"] == st["audio_seconds"] and rec[0]["provider"] == "azure",
          "diagnostics record 'answer_incomplete'", str(rec[:1])[:160])

    print("\n[2] The voice fails BEFORE anything was played -> next voice, complete", flush=True)
    SCRIPT.clear(); CALLS.clear(); SCRIPT["azure"] = "fail_before_audio"
    job = sj.SpeechJob(TEXT, "en", switch_after=2.5)
    await asyncio.wait_for(job.task, 5)
    st = job.status()
    # (a retryable error before any audio is retried TTS_RETRIES times first: existing behaviour)
    check(st["done"] and not st["error"] and st["incomplete"] is False and job.provider == "piper"
          and CALLS[-1] == "piper" and set(CALLS[:-1]) == {"azure"}
          and len(CALLS) - 1 == config.TTS_RETRIES + 1, "fallback to Piper preserved, answer complete",
          f"provider {job.provider}, calls {CALLS}, incomplete {st['incomplete']}")

    print("\n[3] Normal answer", flush=True)
    SCRIPT.clear(); CALLS.clear()
    job = sj.SpeechJob(TEXT, "en", switch_after=2.5)
    await asyncio.wait_for(job.task, 5)
    st = job.status()
    check(st["done"] and not st["error"] and st["incomplete"] is False, "complete -> not incomplete",
          f"{st['audio_seconds']} s")

    print("\n[4] No audio at all", flush=True)
    SCRIPT.clear(); CALLS.clear(); SCRIPT["azure"] = SCRIPT["piper"] = "fail_before_audio"
    job = sj.SpeechJob(TEXT, "en", switch_after=2.5)
    await asyncio.wait_for(job.task, 15)                # retries with back-off for both voices
    st = job.status()
    check(st["error"] and st["incomplete"] is False and st["audio_seconds"] == 0,
          "error, but not 'incomplete' (nothing was spoken)", f"error {st['error']}")

    print("\n[5] A stopped answer is not 'incomplete'", flush=True)
    SCRIPT.clear(); CALLS.clear(); SCRIPT["azure"] = "hang"; GATE["azure"] = asyncio.Event()
    job = sj.SpeechJob(TEXT, "en", switch_after=2.5)
    await wait_audio(job)
    job.stream_started_at = time.perf_counter()
    job.task.cancel()
    try:
        await job.task
    except asyncio.CancelledError:
        pass
    st = job.status()
    check(st["error"] and st["error"]["status"] == 499 and st["incomplete"] is False,
          "cancelled (499) -> not incomplete", f"error {st['error']}")
    check(len(diag_records("answer_incomplete")) == 1, "no extra 'answer_incomplete' record",
          f"{len(diag_records('answer_incomplete'))}")

    print("\n[6] Device-test fault switch (WV_FAULT_TTS_CUT_AFTER_S)", flush=True)
    check(_os.environ.get("WV_FAULT_TTS_CUT_AFTER_S") is None and sj.FAULT_CUT_AFTER_S == 0,
          "OFF by default (no environment variable -> 0)", f"{sj.FAULT_CUT_AFTER_S}")
    SCRIPT.clear(); CALLS.clear()
    sj.FAULT_CUT_AFTER_S = 0.25                         # as a test backend would set it (2.5 chunks)
    try:
        job = sj.SpeechJob(TEXT, "en", switch_after=2.5)
        await wait_audio(job)
        job.stream_started_at = time.perf_counter()    # playing (the switch only cuts after audio exists)
        await asyncio.wait_for(job.task, 5)
        st = job.status()
        check(st["incomplete"] is True and "test fault" in st["error"]["message"] and 0.25 <= st["audio_seconds"] < 0.5,
              "set -> an Azure answer is cut like S3 (incomplete, 504)", f"{st['audio_seconds']} s, {st['error']}")
        warn = sj.SpeechJob("Caution: chair ahead of you.", "en", warning=True)
        await asyncio.wait_for(warn.task, 10)
        check(not warn.error and not warn.status()["incomplete"], "warnings are never cut by the switch",
              f"provider {warn.provider}, error {warn.error}")
    finally:
        sj.FAULT_CUT_AFTER_S = 0.0

    failed = [r for r in results if not r[0]]
    print(f"\n{len(results) - len(failed)}/{len(results)} incomplete-audio checks passed", flush=True)
    sys.exit(1 if failed else 0)


asyncio.run(main())
