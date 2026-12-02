"""
NO_SPEECH rule (Finding #3, 30 Nov 2026) - offline, no request.

Phone tests: "all right thanks", "يما يما" (calling mum) and "صلي" were answered as questions.
The live A/B (bench_no_speech.py, 2 runs, Piper-spoken phrases) measured the behaviour: old rule
0/6 non-requests rejected, new rule 4/6, genuine short questions 6/6 answered with both. This suite
checks that production sends EXACTLY the tested rule and that nothing else in the instruction moved.
Usage: .venv\\Scripts\\python test_no_speech_rule.py
"""
import os as _os, sys as _sys, tempfile as _tempfile
if __name__ == "__main__":
    _os.environ["WV_DIAG_DIR"] = _tempfile.mkdtemp(prefix="wv_test_diag_")
    _os.environ["WV_QUOTA_STATE"] = _os.path.join(_tempfile.mkdtemp(prefix="wv_test_quota_"), "quota_state.json")
    if "--live" not in _sys.argv:
        _os.environ["GEMINI_API_KEY"] = ""
        _os.environ["GROQ_API_KEY"] = ""

import sys

import assistant_service as a

results = []


def check(ok, name, detail=""):
    results.append(bool(ok))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}  -> {detail}", flush=True)


text = a.question_audio_instruction("", None, None)
print("\n[1] The tested rule is what production sends", flush=True)
for phrase in ('"thanks"', '"okay"', '"all right"', '"شكراً"', '"يما يما"', '"Mum!"', 'a single word said on its own',
               'anything said to someone else'):
    check(phrase in text, f"NO_SPEECH covers {phrase}")
for phrase in ('"what\'s this?"', '"read this text"', '"where is the door?"', '"شو في قدامي؟"', '"اقرا"'):
    check(phrase in text, f"a genuine short request stays a request: {phrase}")
check(text.count("NO_SPEECH") >= 3 and "unless the same audio also asks you something" in text,
      "the earlier rule is kept (names called out, filler, words to others; a real question in the same audio wins)")

print("\n[2] Nothing else in the instruction changed", flush=True)
check(text.startswith("Above is the user's spoken question. It is AUTHORITATIVE") and
      "question_heard is a literal transcript" in text, "transcription rules unchanged")
weak = a.question_audio_instruction("faint, short voice", "what is this", "English")
check("CAUTION: this voice is faint, short voice" in weak and "draft (often wrong for mixed languages" in weak
      and weak.endswith("[Speech recognition guessed: English.]"), "weak-voice caution, ASR draft and hint unchanged")
check(a.question_audio_instruction("", None, None, rule="X").endswith("X"), "the rule can be swapped (A/B bench)")

print(f"\n{sum(results)}/{len(results)} NO_SPEECH rule checks passed")
sys.exit(0 if all(results) else 1)
