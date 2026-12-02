"""
NO_SPEECH is decided BEFORE the language correction (APK #12 phase C, 30 Nov 2026) - offline:
fake model, stubbed speech gate / camera / memory, the REAL /ask code path (assistant_service._ask).

18:33:08 "أهلاً هلا": the model answered NO_SPEECH (answer_language "und") for Lebanese speech; the
language check saw a "mismatch", asked again "give the same answer ONLY in Lebanese Arabic", and
the invented answer replaced the rejection and was spoken.
  1. that exact reply -> 422, and the model is called ONCE (never re-asked)
  2. a genuine short question -> answered
  3. a genuine answer in the wrong language -> the correction still runs (unchanged)
  4. an empty transcript -> rejected (unchanged)
Usage: .venv\\Scripts\\python test_no_speech_order.py
"""
import os as _os, sys as _sys, tempfile as _tempfile
if __name__ == "__main__":
    _os.environ["WV_DIAG_DIR"] = _tempfile.mkdtemp(prefix="wv_test_diag_")
    _os.environ["WV_QUOTA_STATE"] = _os.path.join(_tempfile.mkdtemp(prefix="wv_test_quota_"), "quota_state.json")
    if "--live" not in _sys.argv:
        _os.environ["GEMINI_API_KEY"] = ""
        _os.environ["GROQ_API_KEY"] = ""

import asyncio
import io
import json
import sys
import tempfile
import time
from pathlib import Path

from fastapi import HTTPException, UploadFile
from PIL import Image
from starlette.datastructures import Headers

import assistant_service as a
import config
import quota
import vision

results = []


def check(ok, name, detail=""):
    results.append(bool(ok))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}  -> {detail}", flush=True)


def reply(heard, answer, spoken, answer_language):
    return json.dumps({"question_heard": heard, "spoken_language": spoken, "focus": "front", "used": ["CURRENT"],
                       "answer": answer, "answer_language": answer_language, "evidence": "strong"},
                      ensure_ascii=False)


class FakeClient:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), 0
        outer = self

        class Models:
            async def generate_content(self, model, contents, config):
                outer.calls += 1
                return type("R", (), {"text": outer.replies.pop(0)})()

        self.aio = type("Aio", (), {"models": Models()})()


class Gate:
    speech, reason, peak_db = True, "speech", -10.0

    def as_dict(self):
        return {"speech": True, "reason": "speech"}


async def voice(_audio):
    return {"speech_ms": 1500, "segments": 1, "longest_ms": 1500}


async def no_memory(now, device):
    return [], "none", [], []


async def record_nothing(row):
    return None


a.speech_gate.analyse = lambda b: Gate()
a.speech_gate.verify_voice = voice
a.speech_gate.not_a_voice_question = lambda f: None
a.speech_gate.trim_to_speech = lambda b, f: None
a.speech_gate.weak_voice = lambda f: ""
a.hub.fresh = lambda device: (Image.new("RGB", (64, 64), (120, 120, 120)), time.time())
a.fast_memory = no_memory
a.memory.record_qa = record_nothing
config.VISION_MODELS = ["fake-model"]
vision.budget = quota.GeminiBudget(state_path=Path(tempfile.mkdtemp()) / "q.json")
a.budget = vision.budget


def audio():
    return UploadFile(file=io.BytesIO(b"RIFF" + b"\x00" * 4000), filename="q.wav",
                      headers=Headers({"content-type": "audio/wav"}))


async def ask(client):
    a.configure(client=client, system_instruction="", language_hints={}, audio_types={"audio/wav": "audio/wav"},
                create_speech_job=None, job_urls=None, local_answer=None, read_question_audio=None)
    try:
        return await a._ask("", "", False, audio(), "phone-test", {}), None
    except HTTPException as error:
        return None, error


async def main():
    print("\n[1] APK #12 18:33:08 replay: 'أهلاً هلا' -> NO_SPEECH (answer_language 'und')", flush=True)
    c = FakeClient([reply("أهلاً هلا", "NO_SPEECH", "ar-LB", "und"),
                    reply("أهلاً هلا", "في قدامك شاحن لابتوب أسود محطوط عالبساط.", "ar-LB", "ar-LB")])
    out, err = await ask(c)
    check(err is not None and err.status_code == 422 and out is None, "rejected (422), nothing answered",
          f"{err.status_code if err else out}")
    check(c.calls == 1, "the model is called ONCE: a rejected utterance never enters the language correction",
          f"calls={c.calls}")

    print("\n[2] A genuine short question is answered", flush=True)
    c = FakeClient([reply("شو هيدا؟", "في قدامك شاحن لابتوب عالسجادة.", "ar-LB", "ar-LB")])
    out, err = await ask(c)
    check(out and out["answer"].startswith("في قدامك") and c.calls == 1, "answered once", f"{err or out['answer']}")

    print("\n[3] A genuine answer in the WRONG language is still corrected (unchanged)", flush=True)
    c = FakeClient([reply("شو هيدا؟", "There is a laptop charger on the rug.", "ar-LB", "en"),
                    reply("شو هيدا؟", "في قدامك شاحن لابتوب عالسجادة.", "ar-LB", "ar-LB")])
    out, err = await ask(c)
    check(out and c.calls == 2 and out["answer_language"] == "ar-LB", "corrected to Lebanese (2 calls)",
          f"calls={c.calls} {err or out['answer_language']}")

    print("\n[4] An empty transcript is rejected (unchanged)", flush=True)
    c = FakeClient([reply("", "Something.", "en", "en")])
    out, err = await ask(c)
    check(err is not None and err.status_code == 422 and c.calls == 1, "422, one call", f"calls={c.calls}")

    print(f"\n{sum(results)}/{len(results)} NO_SPEECH ordering checks passed")
    sys.exit(0 if all(results) else 1)


asyncio.run(main())
