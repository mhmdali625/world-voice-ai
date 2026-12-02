"""
LIVE replay for the reading-scope fix (APK #10, 30 Nov 2026). REAL Gemini requests - run only
with approval:   .venv\\Scripts\\python bench_reading_scope.py --yes

Without --yes it prints the plan and the request count, and sends nothing.

Question: with the frames saved at the moment of the phone test, does "Read this text" read only
the heading with the OLD rules and the whole page with the NEW rules (and do a named part and an
ordinary question stay short)? Frames: the APK #10 snapshot (private, git-ignored).
  Q1 moment 12:55:38.7 (motion-blurred body text)   Q2 moment 12:55:57.1 (sharp)
Same request shape as the live answer (text question, CURRENT VIEW, same instructions, schema,
temperature and thinking level); the live phone sends audio instead of text (noted limitation).
Result JSON -> the snapshot's analysis folder.
"""
import asyncio
import json
import sys
import time
from pathlib import Path

from google import genai
from google.genai import types

import assistant_service
import config
import main
import reading
import vision

SNAP = Path(__file__).resolve().parent / "storage" / "apk10_snapshot_20261130_130728"
FRAMES = {"q1_blurred": SNAP / "frames" / "95c9a9c535474245aa289c314b8a45e8.jpg",
          "q2_sharp": SNAP / "frames" / "f4867a31edbb4fd9807539f80d67b045.jpg"}
BODY = "close to each other in meaning"          # first body sentence of the page (Q2 answer)

OLD_FULL = """
13. FULL READING OVERRIDES THE SHORT-ANSWER RULES

- When the user asks to read a page, a document, a book or "everything", read ALL the
  visible text from the first line to the last, every paragraph, in order. There is NO
  length limit for a reading: the short-answer rules do not apply. Never stop after the
  first paragraph and never summarise the rest."""


def instructions(variant: str) -> str:
    base, rules, full = main.AI_SYSTEM_INSTRUCTION, assistant_service.ASSISTANT_RULES, reading.FULL_READING_RULES
    if variant == "old":
        base = base.replace(
            "read the visible\ntext exactly - ALL of it (the whole page,\nsign or label shown), whatever words the\n"
            "request uses, unless the user names one\npart - and say clearly if part of it is\nunreadable.",
            "read the requested\nvisible text exactly - ALL of it when the\nuser asks to read a page or a document - "
            "and\nsay clearly if part of it is unreadable.")
        rules = rules.replace(" (A request\nto READ text is not a question: read it in full - rule 13.)", "")
        full = OLD_FULL + full[full.index("\n- Start directly"):]
        assert "whatever words" not in base and "rule 13" not in rules and "ANY request" not in full
    return base + rules + reading.READING_RULES + full


PLAN = ([(v, f, "Read this text", r) for v in ("old", "new") for f in FRAMES for r in (1, 2)]
        + [("new", "q2_sharp", q, 1) for q in ("Read this page", "Read all of this text", "What does it say?",
                                               "What is the title of this page?", "What is in front of me?")])


async def run() -> None:
    client = genai.Client(api_key=config.GEMINI_API_KEY)
    model = vision.chain()[0]
    rows = []
    for variant, frame, question, rep in PLAN:
        cfg = types.GenerateContentConfig(
            system_instruction=instructions(variant), temperature=0.2,
            max_output_tokens=max(config.VISION_MAX_OUTPUT_TOKENS, config.READING_MAX_OUTPUT_TOKENS),
            response_mime_type="application/json", response_schema=assistant_service.AssistantAnswer,
            thinking_config=types.ThinkingConfig(thinking_level=config.VISION_THINKING_LEVEL))
        contents = [f"Question: {question}",
                    "CURRENT VIEW (what the camera sees right now; use it for every question about the present):",
                    types.Part.from_bytes(data=FRAMES[frame].read_bytes(), mime_type="image/jpeg")]
        t = time.perf_counter()
        response, used = await vision.generate(client, contents, cfg, "user", 30.0, models=[model])
        answer = assistant_service.AssistantAnswer.model_validate_json(response.text or "").answer
        row = {"variant": variant, "frame": frame, "question": question, "rep": rep, "model": used,
               "chars": len(answer), "has_body": BODY in answer.lower(), "s": round(time.perf_counter() - t, 1),
               "answer": answer}
        rows.append(row)
        print(f"{variant:3} {frame:10} {question:32} chars {row['chars']:5}  body {row['has_body']}", flush=True)
    out = SNAP / "analysis" / f"reading_scope_replay_{time.strftime('%H%M%S')}.json"
    out.write_text(json.dumps(rows, indent=1, ensure_ascii=False), encoding="utf-8")
    print(f"-> {out}")


if __name__ == "__main__":
    print(f"{len(PLAN)} REAL requests to {vision.chain()[0]} (user budget):")
    for p in PLAN:
        print("  ", p)
    for variant in ("old", "new"):
        instructions(variant)                    # both variants build (asserts) before anything is sent
    if "--yes" not in sys.argv:
        print("Nothing sent. Run with --yes after approval.")
        sys.exit(0)
    asyncio.run(run())
