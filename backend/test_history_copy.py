"""
"What was in front of me before?" answered by COPYING the previous answer (history copy).
Real answer texts from the Q&A records of the APK #7 and APK #8 phone tests.
Before the fix nothing checked this (the copy was spoken); now copies_previous_answer finds it and
/ask asks once more without the conversation history.

Usage: .venv\\Scripts\\python test_history_copy.py
"""
import sys

import assistant_service as a

results = []


def check(ok, name, detail=""):
    results.append(bool(ok))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}  -> {detail}", flush=True)


def answer(text, focus, used):
    return a.AssistantAnswer(question_heard="q", spoken_language="ar-LB", focus=focus, used=used, answer=text,
                             answer_language="ar-LB", evidence="strong")


NOW = 10_000.0
DEV = "phone-test"

# APK #8 21:18:34 (current view) -> 21:18:56 "شو كان في قدامي من شوي؟" (MEMORY 2)
a._conversation[DEV] = [{"at": NOW - 22, "q": "شو في قدامي؟",
                         "a": "في قدامك طاولة خشب مع غراض عليها، فوقها خزانة خشب، وعلى اليمين غاز وفرن."}]
copy = answer("من شوي كان قدامك طاولة خشب مع غراض عليها، وفوقها خزانة خشب، وعلى اليمين غاز وفرن.",
              "what was in front, PAST", ["MEMORY 2"])
why = a.copies_previous_answer(copy, DEV, NOW)
check(bool(why), "APK #8 21:18:56: 'before' answer = copy of the 21:18:34 current-view answer -> detected", why)

# APK #7 19:01:41 -> 19:02:35: the second "before" answer identical to the first.
first = ("من شوي قبل ما تحرّك الكاميرا، كان في قدامك غاز مع طناجر فوقه، وعلى اليسار شفت عجانة، ولابتوب مفتوح "
         "قريب منك.")
a._conversation[DEV] = [{"at": NOW - 54, "q": "شوي شو كان في قدامي من شوي", "a": first}]
why = a.copies_previous_answer(answer(first, "front, PAST", ["S5"]), DEV, NOW)
check(bool(why), "APK #7 19:02:35: identical 'before' answer -> detected", why)

# Not copies: a real 'before' answer that differs from the previous answer (APK #7 19:01:41 after 19:01:17).
a._conversation[DEV] = [{"at": NOW - 24, "q": "شو في قدامي",
                         "a": "ما عم بشوف بطاطا قدامك، بس في صحن فواكه فيه برتقال وموز، وحدّه صينية أكل مغطّية "
                              "بالقصدير فوق الطاولة."}]
why = a.copies_previous_answer(answer(first, "front, PAST", ["MEMORY 2"]), DEV, NOW)
check(not why, "a real, different 'before' answer is kept", why or "kept")

# The same present-view description twice is normal (no PAST focus, CURRENT used): never rejected.
desc = "في قدامك طاولة خشب مع غراض عليها، فوقها خزانة خشب، وعلى اليمين غاز وفرن."
a._conversation[DEV] = [{"at": NOW - 20, "q": "شو في قدامي؟", "a": desc}]
why = a.copies_previous_answer(answer(desc, "front, NOW", ["CURRENT"]), DEV, NOW)
check(not why, "same CURRENT view described twice -> not a copy (normal)", why or "kept")

# History older than the conversation window is not compared.
a._conversation[DEV] = [{"at": NOW - 400, "q": "x", "a": first}]
why = a.copies_previous_answer(answer(first, "PAST", ["S2"]), DEV, NOW)
check(not why, "answer older than the conversation window is ignored", why or "kept")

print(f"\n{sum(results)}/{len(results)} history copy checks passed")
sys.exit(0 if all(results) else 1)
