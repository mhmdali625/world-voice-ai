"""
Book-page memory (approved 1 Dec 2026) - offline: a fake Gemini client, the REAL /ask code path
(assistant_service._ask, typed and spoken), the REAL memory store (temporary SQLite + FTS5 keyword
index), real face check, real retention / Clear Memory. Nothing leaves the laptop.

Phone test 30 Nov 20:20-20:24: a full page was read (1,084 chars); "what was written on that page?"
then got its title only, another page's text, and "I don't see that page now". Now a COMPLETE,
clearly readable reading of the current view is kept as its own page record (whole text) and given
back as READ PAGES (whole pages, question matches first), with rule 14.

  python test_page_memory.py
  WV_TEST_PATCH_DIR=<folder with modified modules> python test_page_memory.py   (mutation checks)
"""
import os as _os, sys as _sys, tempfile as _tempfile
_os.environ["WV_DIAG_DIR"] = _tempfile.mkdtemp(prefix="wv_test_diag_")
_os.environ["WV_QUOTA_STATE"] = _os.path.join(_tempfile.mkdtemp(prefix="wv_test_quota_"), "quota_state.json")
for _k in ("GEMINI_API_KEY", "GROQ_API_KEY", "AZURE_SPEECH_KEY", "ELEVENLABS_API_KEY"):
    _os.environ[_k] = ""
_os.environ["WV_NET_PROBE_HOSTS"] = "127.0.0.1:9"
if _os.environ.get("WV_TEST_PATCH_DIR"):
    _sys.path.insert(0, _os.environ["WV_TEST_PATCH_DIR"])

import asyncio
import io
import json
import random
import tempfile
import time
from pathlib import Path

from fastapi import HTTPException, UploadFile
from PIL import Image, ImageDraw, ImageFont
from starlette.datastructures import Headers

import assistant_service as a
import config
import memory_service as m
import privacy
import quota
import reading
import vision

RESULTS = []


def pos(text, part):
    """Position of part in 	ext, or a huge number (absent): order checks never crash."""
    i = text.find(part)
    return i if i >= 0 else 10 ** 12


def check(ok, name, detail=""):
    RESULTS.append(bool(ok))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}{('  -> ' + str(detail)[:300]) if detail and not ok else ''}", flush=True)


# ---------------- pages ----------------
WORDS = ("the of and to in that is was for it with as on be at by had are but from or have an they which one you "
         "were all there would their we been has when who will more no if out so said what up its about into than "
         "them can only other new some could time these two may then do first any like over even most made after "
         "also did many before must through back years where much way well down should because each just those "
         "people how too little state good very make world still own see work long get here between both life being "
         "under never day same another know while last might great old year off come since against go came right "
         "used take three").split()


def page_text(title: str, keyword: str, chars: int, seed: int) -> str:
    """A page: title line, then paragraphs of words with `keyword` inside, about `chars` long."""
    rnd = random.Random(seed)
    lines, n = [title], len(title)
    while n < chars:
        words = [rnd.choice(WORDS) for _ in range(rnd.randint(10, 16))]
        if rnd.random() < 0.3:
            words.insert(rnd.randint(0, len(words)), keyword)
        line = " ".join(words).capitalize() + "."
        lines.append(line)
        n += len(line) + 1
    return "\n".join(lines)


def font(size):
    for name in ("arial.ttf", "segoeui.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def page_image(seed: int) -> Image.Image:
    """Same layout for every seed (only the words differ): pages that LOOK alike."""
    rnd = random.Random(seed)
    im = Image.new("RGB", (1024, 576), (238, 235, 228))
    d = ImageDraw.Draw(im)
    d.rectangle([0, 0, 120, 576], fill=(90, 70, 60))
    d.text((160, 30), "Practice and Apply", font=font(30), fill=(20, 20, 20))
    y = 80
    while y < 546:
        d.text((160, y), " ".join(rnd.choice(WORDS) for _ in range(rnd.randint(9, 13))), font=font(20), fill=(30, 30, 30))
        y += 28
    return im


# ---------------- fake model, stubs ----------------
class FakeClient:
    """Records every request (contents + system instruction); answers from a script."""
    def __init__(self, replies):
        self.replies, self.requests = list(replies), []
        outer = self

        class Models:
            async def generate_content(self, model, contents, config):
                outer.requests.append({"contents": contents, "system": config.system_instruction or ""})
                return type("R", (), {"text": outer.replies.pop(0)})()

        self.aio = type("Aio", (), {"models": Models()})()

    def text_sent(self, i=-1) -> str:
        return "\n".join(c for c in self.requests[i]["contents"] if isinstance(c, str))


def reply(answer, used=("CURRENT",), evidence="strong", page_read="complete", heard="Read this page",
          spoken="en", lang="en"):
    return json.dumps({"question_heard": heard, "spoken_language": spoken, "focus": "page, NOW", "used": list(used),
                       "answer": answer, "answer_language": lang, "evidence": evidence, "page_read": page_read},
                      ensure_ascii=False)


class Gate:
    speech, reason, peak_db = True, "speech", -10.0

    def as_dict(self):
        return {"speech": True, "reason": "speech"}


async def voice(_audio):
    return {"speech_ms": 1500, "segments": 1, "longest_ms": 1500}


a.speech_gate.analyse = lambda b: Gate()
a.speech_gate.verify_voice = voice
a.speech_gate.not_a_voice_question = lambda f: None
a.speech_gate.trim_to_speech = lambda b, f: None
a.speech_gate.weak_voice = lambda f: ""
config.VISION_MODELS = ["fake-model"]
vision.budget = quota.GeminiBudget(state_path=Path(tempfile.mkdtemp()) / "q.json")
a.budget = vision.budget

VIEW = {"image": page_image(1)}
a.hub.fresh = lambda device: (VIEW["image"], time.time())

TMP = Path(tempfile.mkdtemp(prefix="wv_page_mem_"))
m.FRAMES_DIR = TMP / "frames"
m.FRAMES_DIR.mkdir(parents=True, exist_ok=True)
a.memory.store = m.MemoryStore(TMP / "pages.db")
a.memory.client = None                      # no embeddings: keyword index only, nothing sent anywhere


def audio():
    return UploadFile(file=io.BytesIO(b"RIFF" + b"\x00" * 4000), filename="q.wav",
                      headers=Headers({"content-type": "audio/wav"}))


async def ask(client, question="", device="phone-a", spoken=False):
    a.configure(client=client, system_instruction="", language_hints={}, audio_types={"audio/wav": "audio/wav"},
                create_speech_job=None, job_urls=None, local_answer=None, read_question_audio=None)
    try:
        return await a._ask(question, "en", False, audio() if spoken else None, device, {}), None
    except HTTPException as error:
        return None, error


async def pages(device="phone-a"):
    return await a.memory.read_pages(device, time.time() - 1800)


async def reset():
    a.memory.store.db.execute("DELETE FROM frames"); a.memory.store.db.execute("DELETE FROM frames_fts")
    a.memory.store.db.execute("DELETE FROM qa"); a.memory.store.db.commit()
    a._conversation.clear()


async def main():
    A = page_text("Practice and Apply: Dependent and Independent Clauses", "apostrophe", 3600, 1)
    B = page_text("Practice Test 1: Listening directions", "semicolon", 2400, 2)
    print(f"[0] page A {len(A)} chars (~{len(A) // 4} tokens, > 300), page B {len(B)} chars")

    print("[1] a complete reading is stored COMPLETE, as its own page")
    await reset()
    VIEW["image"] = page_image(1)
    c = FakeClient([reply(A)])
    out, err = await ask(c, "Read this page")
    rows = await pages()
    check(err is None and out and out["answer"] == A, "1a. the reading is answered as usual", err)
    check(len(rows) == 1 and rows[0]["text"] == A and len(rows[0]["text"]) == len(A) >= 3000,
          "1b. stored text == the full reading, 3,600 chars, no truncation", [len(r["text"]) for r in rows])
    row = await a.memory.store.run(a.memory.store._frame, rows[0]["id"]) if rows else None
    check(row is not None and row["analysis_source"] == m.READ_PAGE_SOURCE and row["status"] == "analyzed"
          and row["device"] == "phone-a" and row["faces"] is not None and Path(row["path"]).is_file(),
          "1c. own record: source 'reading', analyzed, this phone, face-checked image on disk", dict(row) if row else None)
    hits = await a.memory.store.run(a.memory.store._fts, "apostrophe", 10, "phone-a")
    check(any(h["id"] == rows[0]["id"] for h in hits), "1d. found by the keyword index (FTS5)")
    check(a._conversation["phone-a"][-1]["a"] == a.PAGE_TURN_NOTE,
          "1e. the conversation keeps a pointer, not a 300-char cut of the page", a._conversation["phone-a"][-1])
    check(out and out["timings"].get("page_stored") == rows[0]["id"], "1f. the Q&A record notes which page was stored")

    print("[2] weak, blurry, partial or non-camera readings are NOT stored as pages")
    cases = [
        ("partial", reply(A, page_read="partial"), "Read this page"),
        ("weak evidence", reply(A, evidence="weak"), "Read this page"),
        ("blurry / unreadable", reply("The text on the page is too blurry and small to read clearly.",
                                     evidence="weak", page_read="none"), "Read this page"),
        ("from memory, not the camera", reply(A, used=("MEMORY 1",)), "Read this page"),
        ("re-read from a READ PAGE", reply(A, used=("CURRENT", "P1")), "Read the previous page again"),
        ("not a reading request", reply("There is a closed door in front of you, about two metres away.",
                                        page_read="complete", heard="What is in front of me?"),
         "What is in front of me?"),
        ("model said nothing about completeness", json.dumps({"question_heard": "Read this page",
            "spoken_language": "en", "focus": "page", "used": ["CURRENT"], "answer": A, "answer_language": "en",
            "evidence": "strong"}), "Read this page"),
    ]
    for name, r, q in cases:
        await reset()
        out, err = await ask(FakeClient([r]), q)
        check(not await pages() and (err is None), f"2. {name}: answered, nothing stored", err)
    check(not a.page_to_store(a.AssistantAnswer.model_validate_json(reply(A)), True, False, False),
          "2. no current view (camera not streaming): not stored")
    check(not a.page_to_store(a.AssistantAnswer.model_validate_json(reply(A)), True, True, True),
          "2. a fallback model's reading (no completeness report): not stored")
    await reset()
    real_protect = privacy.protect_faces

    def broken(image):
        raise privacy.FacePrivacyError("face model missing (simulated)")
    privacy.protect_faces = broken
    out, err = await ask(FakeClient([reply(A)]), "Read this page")
    privacy.protect_faces = real_protect
    check(err is None and out is not None and not await pages(),
          "2. faces cannot be checked -> nothing stored (fail-safe), answer still given", err)

    print("[3] two DIFFERENT pages that look almost the same are two records")
    await reset()
    fp = lambda im: m.dhash(m.analysis_image(im))
    dist = bin(fp(page_image(1)) ^ fp(page_image(2))).count("1")
    check(dist <= m.REUSE_BITS, f"3a. the two page images are {dist} bits apart (<= reuse limit {m.REUSE_BITS})", dist)
    VIEW["image"] = page_image(1)
    await ask(FakeClient([reply(A)]), "Read this page")
    VIEW["image"] = page_image(2)
    await ask(FakeClient([reply(B)]), "Read this page")
    rows = await pages()
    texts = sorted(r["text"] for r in rows)
    check(len(rows) == 2 and texts == sorted([A, B]), "3b. two separate records, each with its own complete text",
          [len(t) for t in texts])
    # the background reuse path: a refresh frame that looks like a stored page never inherits its text
    page_row = max(rows, key=lambda r: r["captured_at"])        # page B's record (the newest)
    refresh_id = "refresh-of-other-page"
    await a.memory.store.run(a.memory.store._insert_frame, {
        "id": refresh_id, "session": "s", "device": "phone-a", "captured_at": time.time(), "path": str(TMP / "x.jpg"),
        "width": 10, "height": 10, "sharpness": 1, "brightness": 1, "edges": 1, "novelty": 0, "enhanced": "",
        "keep_reason": "periodic refresh", "faces": 0, "dhash": page_row["dhash"]})
    pending = [r for r in await a.memory.store.run(a.memory.store._pending, 10) if r["id"] == refresh_id]
    remaining = await a.memory._reuse_unchanged(pending)
    fresh = await a.memory.store.run(a.memory.store._frame, refresh_id)
    check(len(remaining) == 1 and fresh["status"] == "pending" and not fresh["ocr_text"],
          "3c. reuse refused: a look-alike frame is analysed itself, never given a read page's text", dict(fresh))
    # an ordinary text-heavy analysed frame (background OCR of a page) is not copied either
    await a.memory.store.run(a.memory.store._insert_frame, {
        "id": "bg-page", "session": "s", "device": "phone-a", "captured_at": time.time(), "path": str(TMP / "y.jpg"),
        "width": 10, "height": 10, "sharpness": 1, "brightness": 1, "edges": 1, "novelty": 0, "enhanced": "",
        "keep_reason": "new view", "faces": 0, "dhash": "00000000000000ff"})
    await a.memory.store.run(a.memory.store._save_analysis, "bg-page", {"caption": "a book page",
        "text": A[:500], "objects": ["book"], "hazards": [], "text_languages": ["en"]}, None)
    await a.memory.store.run(a.memory.store._insert_frame, {
        "id": "refresh-2", "session": "s", "device": "phone-a", "captured_at": time.time(), "path": str(TMP / "z.jpg"),
        "width": 10, "height": 10, "sharpness": 1, "brightness": 1, "edges": 1, "novelty": 0, "enhanced": "",
        "keep_reason": "periodic refresh", "faces": 0, "dhash": "00000000000000fe"})
    pending = [r for r in await a.memory.store.run(a.memory.store._pending, 10) if r["id"] == "refresh-2"]
    remaining = await a.memory._reuse_unchanged(pending)
    check(len(remaining) == 1, "3d. reuse refused for a text-heavy background analysis (> 40 chars)")
    # unchanged: a short sign is still reused (no extra request)
    await a.memory.store.run(a.memory.store._insert_frame, {
        "id": "sign", "session": "s", "device": "phone-b", "captured_at": time.time(), "path": str(TMP / "s.jpg"),
        "width": 10, "height": 10, "sharpness": 1, "brightness": 1, "edges": 1, "novelty": 0, "enhanced": "",
        "keep_reason": "new view", "faces": 0, "dhash": "0f0f0f0f0f0f0f0f"})
    await a.memory.store.run(a.memory.store._save_analysis, "sign", {"caption": "exit sign", "text": "EXIT",
        "objects": ["sign"], "hazards": [], "text_languages": ["en"]}, None)
    await a.memory.store.run(a.memory.store._insert_frame, {
        "id": "sign-refresh", "session": "s", "device": "phone-b", "captured_at": time.time(), "path": str(TMP / "t.jpg"),
        "width": 10, "height": 10, "sharpness": 1, "brightness": 1, "edges": 1, "novelty": 0, "enhanced": "",
        "keep_reason": "periodic refresh", "faces": 0, "dhash": "0f0f0f0f0f0f0f0e"})
    pending = [r for r in await a.memory.store.run(a.memory.store._pending, 10) if r["id"] == "sign-refresh"]
    remaining = await a.memory._reuse_unchanged(pending)
    sr = await a.memory.store.run(a.memory.store._frame, "sign-refresh")
    check(not remaining and sr["ocr_text"] == "EXIT", "3e. unchanged: a short sign ('EXIT') is still reused")

    print("[4] read A, then B, then ask about A")
    VIEW["image"] = page_image(3)          # the camera now shows something else
    c = FakeClient([reply(A, used=("P1",), page_read="none", heard="What did the page about apostrophe say?")])
    out, err = await ask(c, "What did the page about apostrophe say?")
    sent = c.text_sent()
    check("READ PAGES" in sent and A in sent and B in sent, "4a. both pages sent to the model, each COMPLETE",
          (len(sent), A in sent, B in sent))
    check(A in sent and pos(sent, A) < pos(sent, B) and "P1, read" in sent and "matches the question" in sent.split(B)[0],
          "4b. typed question: page A (keyword match) is P1, before the newer page B")
    check("14. TEXT READ EARLIER" in c.requests[-1]["system"], "4c. rule 14 is in the system instruction")
    check(out and out["evidence_frames"] and out["evidence_frames"][0]["label"] == "P1"
          and out["evidence_frames"][0]["text"] == A, "4d. the answer's evidence = page A's record (P1 -> A)",
          out and out["evidence_frames"])
    check(len(await pages()) == 2, "4e. answering from a READ PAGE stores nothing new")
    c = FakeClient([reply(B, used=("P1",), page_read="none", heard="What was written on the last page?")])
    out, err = await ask(c, spoken=True)
    sent = c.text_sent()
    check(A in sent and B in sent and pos(sent, B) < pos(sent, A),
          "4f. spoken question (no transcript yet): both pages COMPLETE, newest first")
    check("Page read aloud" not in "\n".join(s for s in sent.split("READ PAGES")[0:1]),
          "4g. read pages are not merged into the scene index (MEMORY INDEX)")

    print("[5] many pages: whole pages only, question matches first, nothing silently dropped")
    await reset()
    big = [page_text(f"Chapter {i} heading", f"keyword{i}x", 9000, 10 + i) for i in range(6)]
    for i, text in enumerate(big):
        VIEW["image"] = page_image(20 + i)
        await ask(FakeClient([reply(text)]), "Read this page")
    rows = await pages()
    check(len(rows) == 6 and all(len(r["text"]) == len(big[5 - i]) for i, r in enumerate(rows)),
          "5a. six 9,000-char pages stored complete", [len(r["text"]) for r in rows])
    c = FakeClient([reply("x", used=("P1",), page_read="none")])
    await ask(c, "What did the chapter about keyword0x say?")
    sent = c.text_sent()
    included = [t for t in big if t in sent]
    partial = [t for t in big if t not in sent and t[:2000] in sent]
    check(big[0] in sent and len(included) > 1 and pos(sent, big[0]) < min(pos(sent, t) for t in included if t is not big[0]),
          "5b. the OLDEST page, matching the question's keyword, comes first and complete")
    check(not partial and 1 < len(included) < 6
          and sum(len(t) for t in included) - len(big[0]) <= a.PAGES_CHAR_BUDGET,
          f"5c. {len(included)} WHOLE pages within the {a.PAGES_CHAR_BUDGET}-char budget; no page cut",
          (len(included), len(partial)))
    check(sent.count("its text is NOT included here") == 6 - len(included),
          "5d. the others are listed (time + first line) and the model is told to ask for them again")
    huge = page_text("One very long page", "giganticword", 60000, 99)
    block, labelled = a.read_pages_block([{"text": huge, "captured_at": time.time(), "match": "keyword"}], time.time())
    check(huge in block, "5e. a single page longer than the budget is still given COMPLETE")

    print("[6] pages never cross phones")
    await reset()
    VIEW["image"] = page_image(1)
    await ask(FakeClient([reply(A)]), "Read this page", device="phone-a")
    c = FakeClient([reply("I do not have the text of that page. Please show it to the camera again.",
                          page_read="none", used=())])
    await ask(c, "What was written on the page?", device="phone-b")
    check(not await pages("phone-b") and "READ PAGES" not in c.text_sent() and A not in c.text_sent(),
          "6a. phone-b's question never sees phone-a's page")

    print("[7] 30-minute deletion and Clear Memory")
    await reset()
    old_id = await a.memory.store_read_page("phone-a", a._jpeg(page_image(1), 1024), A, "en", time.time() - 31 * 60)
    new_id = await a.memory.store_read_page("phone-a", a._jpeg(page_image(2), 1024), B, "en", time.time())
    other_id = await a.memory.store_read_page("phone-b", a._jpeg(page_image(3), 1024), B, "en", time.time())
    old_path = (await a.memory.store.run(a.memory.store._frame, old_id))["path"]
    await a.memory.store.run(a.memory.store._delete_old, time.time() - m.RETENTION_S)
    check(await a.memory.store.run(a.memory.store._frame, old_id) is None and not Path(old_path).exists()
          and not [h for h in await a.memory.store.run(a.memory.store._fts, "apostrophe", 10, "phone-a")],
          "7a. a page older than 30 min: row, image file and keyword index entry deleted")
    check(await a.memory.store.run(a.memory.store._frame, new_id) is not None, "7b. a recent page is kept")
    await a.memory.store.run(a.memory.store._clear, "phone-a")
    check(await a.memory.store.run(a.memory.store._frame, new_id) is None
          and await a.memory.store.run(a.memory.store._frame, other_id) is not None,
          "7c. Clear Memory (phone-a) removes its pages only")

    print("[8] the requested page is not available: no text to invent from")
    await reset()
    VIEW["image"] = page_image(4)
    c = FakeClient([reply("I do not have the text of that page. Please show it to the camera again.",
                          page_read="none", used=())])
    out, err = await ask(c, "What was written on the page I read before?")
    sent = c.text_sent()
    check("READ PAGES" not in sent and "COMPLETE TEXT" not in sent, "8a. no pages: no page text in the request")
    system = " ".join(c.requests[-1]["system"].split())          # the rule text wraps lines
    check("ask the user to show it to the camera again" in system
          and "Never fill in its text from another page" in system,
          "8b. rule 14 tells the model to ask for the page again, never to fill it in")
    check(out and not await pages(), "8c. answered, nothing stored")

    print("[9] face check on every stored page image")
    await reset()
    calls = []
    real = privacy.protect_faces

    def counting(image):
        calls.append(image.size)
        return real(image)
    privacy.protect_faces = counting
    VIEW["image"] = page_image(1)
    await ask(FakeClient([reply(A)]), "Read this page")
    privacy.protect_faces = real
    check(len(calls) == 1 and len(await pages()) == 1, "9a. the image is face-checked before it is written", calls)

    a.memory.store.db.close()


asyncio.run(main())
passed = sum(RESULTS)
print(f"\n{passed}/{len(RESULTS)} page-memory checks passed")
_sys.exit(0 if passed == len(RESULTS) else 1)
