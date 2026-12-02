"""
Offline answer formatting (APK #5 phone test: a counting answer was spoken as raw JSON).
No model needed: checks local_ai._plain_answer on real and malformed model outputs, and the
past/present split (memory text only for questions about the past).

Usage: .venv\\Scripts\\python test_local_answer.py
"""

import local_ai

REAL_APK5 = ('{"answer": "10", "evidence": "1. The first book is a single book with a white cover and brown '
             'spine. 2. The second book is a single book with a dark green cover and gold/white calligraphy. '
             '3. The third book is a single b')

CASES = [
    ("real APK #5 truncated JSON", REAL_APK5, True, lambda a: a == "10"),
    ("complete JSON", '{"answer": "A sofa with red cushions.", "evidence": "strong"}', False,
     lambda a: a == "A sofa with red cushions."),
    ("JSON inside prose", 'Sure! {"answer": "About 30 books.", "evidence": "weak"}', False,
     lambda a: a == "About 30 books."),
    ("broken JSON, no answer key", '{"result": "a lamp", ', True, lambda a: "{" not in a and "lamp" in a),
    ("plain text", "A patterned sofa with colored cushions, curtains and a window behind it.", False,
     lambda a: a.startswith("A patterned sofa")),
    ("cut mid-sentence", "A TV stands above wooden shelves full of books. On the left there is a pla", True,
     lambda a: a == "A TV stands above wooden shelves full of books."),
    ("markdown list", "**Objects:**\n- a sofa\n- two cushions", False,
     lambda a: "*" not in a and "\n" not in a and "sofa" in a),
    ("evidence line", "There is a white vase on a shelf.\nEvidence: strong", False,
     lambda a: a == "There is a white vase on a shelf."),
    ("prompt heading copied (measured)", "A general question:\n\nA man in a red jersey is dribbling a ball.", False,
     lambda a: a == "A man in a red jersey is dribbling a ball."),
]

failed = 0
for name, raw, cut, ok in CASES:
    out = local_ai._plain_answer(raw, cut)
    good = ok(out) and "{" not in out and '"answer"' not in out and "evidence" not in out.lower()
    failed += not good
    print(f"{'PASS' if good else 'FAIL'}  {name:30s} -> {out!r}")

PAST = [("What is in front of me?", False), ("How many books are here?", False),
        ("What was in front of me just now?", True), ("Did you see my keys earlier?", True),
        ("Qu'est-ce qu'il y avait avant ?", True), ("شو كان في قدامي من شوي؟", True),
        ("شو في قدامي؟", False)]
for q, want in PAST:
    got = bool(local_ai._PAST.search(q))
    failed += got != want
    print(f"{'PASS' if got == want else 'FAIL'}  past={want!s:5s} {q}")

total = len(CASES) + len(PAST)

# ---------- APK #6 phone test: answers that must never be spoken ----------
REAL_APK6_AR = ("في قدامي هناك:; صندوق خشبي صغير في الأعلى، يحتوي على كلب صغير باللون الأخضر.; صندوق خشبي كبير "
                "في الأسفل، يحتوي على كوكب كوكبي.; صندوق خشبي صغير في الأعلى، يحتوي على كوكب كوكبي.; صندوق خشبي "
                "كبير في الأسفل، يحتوي على كوكب كوكبي.; صندوق خشبي صغير في الأعلى، يحتوي على كوكب كوكبي.")
CHECKS = [
    ("real APK #6 Arabic nonsense (English expected)", REAL_APK6_AR, "en", "شو في قدامي؟", True),
    ("same nonsense, repetition alone", "A box with a planet. A box with a planet. A box with a planet. A dog.",
     "en", "What is in front of me?", True),
    ("real APK #6 echo of the question", "I read everything written on this page word for word.", "en",
     "I read everything written on this page word for word.", True),
    ("too short", "1.", "en", "How many books are there?", True),
    ("good scene answer", "A girl is sitting on a patterned sofa, holding a doll. A wooden shelf is on the left.",
     "en", "What is in front of me?", False),
    ("good French answer", "Une étagère en bois avec des livres, et une télévision au-dessus.", "fr",
     "Qu'est-ce qu'il y a devant moi ?", False),
]
for name, answer, lang, question, bad in CHECKS:
    why = local_ai.check_answer(answer, lang, question)
    good = bool(why) == bad
    failed += not good
    print(f"{'PASS' if good else 'FAIL'}  {'rejected' if bad else 'kept':8s} {name} -> {why or 'usable'}")

REQUESTS = [("شو في قدامي؟ هانه؟", "What is in front of me?"), ("قديش في كتب؟", "How many"),
            ("شو كان في قدامي من شوي؟", "a moment ago"), ("اقرالي كل شي مكتوب", "Read all the text")]
for q, want in REQUESTS:
    got = local_ai._english_request(q)
    good = want in got and not any("؀" <= c <= "ۿ" for c in got) and "English" in got
    failed += not good
    print(f"{'PASS' if good else 'FAIL'}  Arabic -> English request without Arabic text: {q} -> {got}")

COUNTS = [("There are about 10 books in front of me. They are all green.", "They are all green."),
          ("Many books stand on a wooden shelf.", "Many books stand on a wooden shelf."),
          ("1.", "")]
for raw, want in COUNTS:
    got = local_ai._drop_numbers(local_ai._plain_answer(raw, False))
    good = got == want
    failed += not good
    print(f"{'PASS' if good else 'FAIL'}  counting offline gives no number: {raw!r} -> {got!r}")

total += len(CHECKS) + len(REQUESTS) + len(COUNTS)

# --- APK #7 phone test (19:07): the system prompt itself was shown as the answer ---
LEAK = ("answer in one or two sentences. FIRST any person (where they are, what they are doing or holding), then "
        "the large things (furniture, screens, doors, shelves), then smaller objects, each with where it is (left, "
        "right, middle, on, under, next to). Up to five things; skip small decorations if space is short. A specific "
        "question: answer it directly in the first sentence. If something is not visible, say so. Never say a path is "
        "safe. Never say who a person is. Answer in plain sentences in the SAME language as the question (English or "
        "French). No JSON, no lists, no headings.")
REAL_GOOD = [   # every real offline answer of the APK #7 test that was correct
    "A basket of oranges and bananas sits on the left side of the image, while a foil-wrapped package is placed on the right.",
    "Two young children are sitting at a table with plates of food in front of them.",
    "In front of me, there is a table covered with a patterned tablecloth. On the table sits a laptop displaying what "
    "appears to be a programming or coding interface with dark text on a light background. To the right of the "
    "laptop, there is a vase holding pink and purple flowers.",
]
LEAKS = [("the 19:07 answer (whole prompt)", LEAK, "en"),
         ("part of the prompt", "First any person, then the large things, then smaller objects. No JSON, no lists.", "en"),
         ("the counting request", local_ai.LOCAL_COUNT_REQUEST, "en"),
         ("markup", "<image> a table </image> and chairs", "en"),
         ("garbled letters", "Xkcd brtz plmq frst thng zzzz wrrd.", "en")]
for name, text, lang in LEAKS:
    why = local_ai.check_answer(text, lang, "What is in front of me? Tell me please describe describe")
    failed += not why
    print(f"{'PASS' if why else 'FAIL'}  rejected {name} -> {why or 'ACCEPTED'}")
for text in REAL_GOOD:
    why = local_ai.check_answer(text, "en", "What is in front of me?")
    failed += bool(why)
    print(f"{'PASS' if not why else 'FAIL'}  kept real APK #7 answer -> {why or 'usable'}: {text[:40]}")
total += len(LEAKS) + len(REAL_GOOD)


# The first answer copies the rules -> ONE short retry; a usable retry is spoken, a second leak never.
async def retry_case(second: str) -> tuple[str, dict]:
    import asyncio  # noqa: F401
    replies = [LEAK, second]

    async def fake_vlm(system, question, image, extra_text="", max_tokens=200):
        return replies.pop(0), False
    real = local_ai.ask_vlm_text
    local_ai.ask_vlm_text = fake_vlm
    timings: dict = {}
    try:
        from PIL import Image
        import io
        buf = io.BytesIO()
        Image.new("RGB", (64, 64), "white").save(buf, format="JPEG")
        try:
            return await local_ai.describe_image("Describe what is in front of me", "Describe what is in front of me",
                                                 "en", "en", buf.getvalue(), "", timings, time.perf_counter()), timings
        except local_ai.LocalUnavailable as error:
            return f"UNAVAILABLE: {error.say['en'] if error.say else error}", timings
    finally:
        local_ai.ask_vlm_text = real

import asyncio  # noqa: E402
import time  # noqa: E402
got, t = asyncio.run(retry_case("Two children sit at a table with plates of food; flowers stand on the right."))
good = got.startswith("Two children") and t.get("local_first_rejected") == "repeats its instructions"
failed += not good
print(f"{'PASS' if good else 'FAIL'}  prompt leak -> one retry with a short prompt -> usable answer kept: {got[:50]}")
got, t = asyncio.run(retry_case(LEAK))
good = got.startswith("UNAVAILABLE: Offline, I could not get a reliable description") and "JSON" not in got
failed += not good
print(f"{'PASS' if good else 'FAIL'}  leak twice -> honest message, never the prompt: {got[:60]}")
total += 2
print(f"\n{total - failed}/{total} offline answer checks passed")
raise SystemExit(1 if failed else 0)
