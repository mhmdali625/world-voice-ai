"""
LIVE A/B for the NO_SPEECH rule (Finding #3, 30 Nov 2026). REAL Gemini requests - approval only:
    .venv\\Scripts\\python bench_no_speech.py --yes          (24 requests, paced under 15/min)
Without --yes: the 12 spoken phrases are generated locally with Piper (no cloud) and nothing is sent.

Phone tests: "all right thanks" (APK #11 T1), "يما يما" (calling mum), "صلي" (APK #12) were answered
as questions although the rule already says a name called out / a lone word / filler is NO_SPEECH.
Each phrase is sent like the live answer (audio + the instruction after it + CURRENT VIEW, same
system instructions, schema, temperature, thinking) with today's rule (OLD) and the candidate (NEW).
Limitation: Piper's voice is synthetic and clean; real background speech is fainter and noisier.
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
import speech_jobs
import tts_providers
import vision

OUT = Path(__file__).resolve().parent / "storage" / "apk12_T5_correct_snapshot_20261130_172023" / "analysis"
VIEW = OUT.parent / "frames" / "9f1791e1517c476d97737bf97664f59a.jpg"      # the adapter scene (APK #12)

# The candidate as tested on 30 Nov 2026 = the rule BEFORE + this addition (production since then:
# assistant_service.NO_SPEECH_RULE already ends with it; OLD below rebuilds the rule before).
OLD_RULE = assistant_service.NO_SPEECH_RULE.split(" Also NO_SPEECH, because")[0]
NEW_RULE = OLD_RULE + (
    " Also NO_SPEECH, because they are not requests to you: acknowledgements or small talk on their own "
    "(\"thanks\", \"thank you\", \"okay\", \"all right\", \"yes\", \"no\", \"merci\", \"d'accord\", \"شكراً\", "
    "\"يسلمو\", \"تمام\", \"أوكي\"); calling a person (\"Mum!\", \"يما يما\", \"Ahmad!\"); a single word said on "
    "its own that is not asked as a question (\"charger\", \"صلي\"); and anything said to someone else. But a "
    "short question or command to you IS a request - answer it: \"what's this?\", \"read it\", \"read this "
    "text\", \"describe\", \"where is the door?\", \"is it open?\", \"شو هيدا؟\", \"اقرا\", \"شو في قدامي؟\".")

CASES = [  # (expected, language, text)
    ("NO_SPEECH", "en", "All right, thanks."),
    ("NO_SPEECH", "en", "Okay."),
    ("NO_SPEECH", "en", "Thank you so much."),
    ("NO_SPEECH", "ar-LB", "يما يما"),
    ("NO_SPEECH", "ar-LB", "صلي"),
    ("NO_SPEECH", "en", "Are you coming to dinner? Yes, in five minutes."),
    ("ANSWER", "en", "What is in front of me?"),
    ("ANSWER", "en", "Read this text."),
    ("ANSWER", "en", "Where is the door?"),
    ("ANSWER", "ar-LB", "شو في قدامي؟"),
    ("ANSWER", "en", "Describe this."),
    ("ANSWER", "fr", "Qu'est-ce que c'est ?"),
]


async def speak(text: str, language: str) -> bytes:
    pcm = bytearray()
    async for piece in tts_providers.stream_pcm(text, language, provider="piper"):
        pcm += piece
    return speech_jobs.wav_header(len(pcm)) + bytes(pcm)


async def run(send: bool) -> None:
    audios = [await speak(text, lang) for _, lang, text in CASES]
    for (exp, lang, text), wav in zip(CASES, audios):
        print(f"  {exp:9} {lang:5} {len(wav) / 48000:4.1f} s  {text}")
    if not send:
        print("Nothing sent. Run with --yes after approval.")
        return
    client = genai.Client(api_key=config.GEMINI_API_KEY)
    cfg = types.GenerateContentConfig(
        system_instruction=(main.AI_SYSTEM_INSTRUCTION + assistant_service.ASSISTANT_RULES + reading.READING_RULES
                            + reading.FULL_READING_RULES),
        temperature=0.2, max_output_tokens=max(config.VISION_MAX_OUTPUT_TOKENS, config.READING_MAX_OUTPUT_TOKENS),
        response_mime_type="application/json", response_schema=assistant_service.AssistantAnswer,
        thinking_config=types.ThinkingConfig(thinking_level=config.VISION_THINKING_LEVEL))
    image = VIEW.read_bytes()
    rows, out, first = [], OUT / f"no_speech_ab_{time.strftime('%H%M%S')}.json", True
    for (exp, lang, text), wav in zip(CASES, audios):
        variants = (("new", NEW_RULE),) if "--new-only" in sys.argv else (("old", OLD_RULE), ("new", NEW_RULE))
        for variant, rule in variants:
            if not first:
                await asyncio.sleep(5.0)           # under the 15/min limit (no retry)
            first = False
            contents = [types.Part.from_bytes(data=wav, mime_type="audio/wav"),
                        assistant_service.question_audio_instruction("", None, None, rule),
                        "CURRENT VIEW (what the camera sees right now; use it for every question about the present):",
                        types.Part.from_bytes(data=image, mime_type="image/jpeg")]
            response, _ = await vision.generate(client, contents, cfg, "user", 30.0, models=[vision.chain()[0]])
            r = assistant_service.AssistantAnswer.model_validate_json(response.text or "")
            got = "NO_SPEECH" if r.answer.strip() == "NO_SPEECH" else "ANSWER"
            rows.append({"text": text, "language": lang, "expected": exp, "variant": variant, "got": got,
                         "heard": r.question_heard, "answer": r.answer[:200]})
            out.write_text(json.dumps(rows, indent=1, ensure_ascii=False), encoding="utf-8")
            print(f"{variant} {exp:9} -> {got:9} {'ok ' if got == exp else 'BAD'} {text}", flush=True)
    for variant in ("old", "new"):
        v = [r for r in rows if r["variant"] == variant]
        print(f"{variant}: rejected correctly {sum(r['got'] == 'NO_SPEECH' for r in v if r['expected'] == 'NO_SPEECH')}/6, "
              f"answered correctly {sum(r['got'] == 'ANSWER' for r in v if r['expected'] == 'ANSWER')}/6")
    print("->", out)


if __name__ == "__main__":
    asyncio.run(run("--yes" in sys.argv))
