"""
Reading scope (APK #10, 30 Nov 2026) - offline, no request, no quota.

Phone test: "Read this text" at a full page -> only the heading; "read ALL of the text" -> the
whole page. Root cause: the full-reading rule was triggered by the nouns the user said ("a
page, a document, a book or everything"), so other wordings fell back to the short-answer rule.

This suite checks WHAT THE MODEL IS TOLD (the instructions exactly as the live and photo paths
assemble them) and the intent detection. It does not prove what the model does: that needs the
live replay (bench_reading_scope.py, real requests, run only with approval).
  1. the live and photo instructions make ANY request to read a full reading
  2. no instruction still restricts a full reading to page / document / book wording
  3. the short-answer rule still exists for ordinary questions, with the reading exception
  4. a named part ("read the title") and a question ABOUT the text stay short
  5. reading-intent detection: EN / FR / AR wordings yes, ordinary questions no
Usage: .venv\\Scripts\\python test_reading_scope.py
"""
import os as _os, sys as _sys, tempfile as _tempfile
_os.environ["WV_DIAG_DIR"] = _tempfile.mkdtemp(prefix="wv_test_diag_")
_os.environ["WV_QUOTA_STATE"] = _os.path.join(_tempfile.mkdtemp(prefix="wv_test_quota_"), "quota_state.json")
if "--live" not in _sys.argv:
    _os.environ["GEMINI_API_KEY"] = ""
    _os.environ["GROQ_API_KEY"] = ""

import re
import sys

import assistant_service
import main
import reading

results: list[tuple[bool, str, str]] = []


def check(ok, name: str, detail: str = "") -> None:
    results.append((bool(ok), name, detail))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}  -> {detail}", flush=True)


def flat(text: str) -> str:
    return re.sub(r"\s+", " ", text).lower()


# Exactly as assistant_service.answer() and main /analyze assemble them.
LIVE = flat(main.AI_SYSTEM_INSTRUCTION + assistant_service.ASSISTANT_RULES + reading.READING_RULES
            + reading.FULL_READING_RULES)
PHOTO = flat(main.AI_SYSTEM_INSTRUCTION + reading.READING_RULES + reading.FULL_READING_RULES)

print("\n[1] Any request to read is a full reading (live + photo)", flush=True)
for name, text in (("live", LIVE), ("photo", PHOTO)):
    check("any request to read is a full reading, whatever words are used" in text,
          f"{name}: the full-reading rule is triggered by the intent, not by nouns")
    for wording in ('"read this text"', '"read this"', '"read it (to me)"', '"what does it say?"',
                    '"what is written here?"', '"read all of it"'):
        check(wording in text, f"{name}: names {wording} as a full reading")
    check("not only the title or the largest words" in text, f"{name}: forbids reading only the title")

print("\n[2] No instruction still restricts a full reading to page/document/book wording", flush=True)
for old in ("when the user asks to read a page, a document, a book",
            "all of it when the user asks to read a page or a document"):
    check(old not in LIVE and old not in PHOTO, f"old trigger gone: '{old[:50]}...'")

print("\n[3] Short answers for ordinary questions are kept, with the reading exception", flush=True)
check("in one to three short spoken sentences, most important first" in LIVE, "live short-answer rule kept")
check("a request to read text is not a question: read it in full - rule 13" in LIVE,
      "the short-answer rule names the reading exception")
check("a simple question (\"what is this?\", \"what colour is it?\") gets a short, direct answer" in LIVE,
      "base rule for simple questions kept")

print("\n[4] A named part and a question about the text stay short", flush=True)
check("only when the user names one part" in LIVE and '"read the title"' in LIVE,
      "a named part (\"read the title\") -> only that part")
check("a question about the text" in LIVE and "is not a reading request: answer it briefly" in LIVE,
      "a question about the text -> brief answer")

print("\n[5] Reading-intent detection (speech language of a reading)", flush=True)
READ = ["Read this text", "Read all of this text", "Read this page", "Read it to me", "What does it say?",
        "What is written here?", "All the text read all the text", "Lis-moi ce texte", "اقرالي هالنص",
        "شو مكتوب هون"]
NOT_READ = ["What is in front of me?", "Can I walk forward?", "Where is the chair?", "How many chairs are there?",
            "What colour is the door?", "Is the door open?"]
for q in READ:
    check(reading.is_reading_request(q), f"reading: {q!r}")
for q in NOT_READ:
    check(not reading.is_reading_request(q), f"not reading: {q!r}")

failed = [r for r in results if not r[0]]
print(f"\n{len(results) - len(failed)}/{len(results)} reading scope checks passed", flush=True)
sys.exit(1 if failed else 0)
