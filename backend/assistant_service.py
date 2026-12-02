"""
Live assistant (spec steps 3-4: "Ask" and "Answer").

POST /ask  (multipart)
    question          speech-recognition transcript
    question_language Whisper's detected language (hint)
    question_audio    optional original recording (Gemini hears it)
    speak             start natural speech immediately (same as /analyze)

Evidence given to the vision-language model:
    * CURRENT VIEW : latest live frame from the phone stream
    * MEMORY       : stored frames retrieved by TIME (questions about the
                     past: "the door I just passed") and by MEANING
                     (embedding search), each with when it was seen and
                     the text/objects recorded for it
The model answers ONLY from these images, says roughly when something
was seen, and says "I'm not sure" when the evidence is weak.
Every question/answer is stored for the dashboard history.
"""

import asyncio
import io
import os
import json
import re
import time
import uuid
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from google.genai import errors, types
from PIL import Image, ImageDraw, ImageFont
from pydantic import BaseModel, Field

import config
import diagnostics
import reading
import speech_gate
import whisper_service
from hedge import hedged
from memory_service import READ_PAGE_SOURCE, memory
from quota import budget
import groq_vision
from neterrors import probably_offline
import quota
import vision
from stream_service import device_name, hub

router = APIRouter(tags=["Live Assistant"])

FRESH_FRAME_S = 4.0          # current view must be at most 4 s old
MAX_MEMORY_FRAMES = 4
RECENT_WINDOW_S = 300        # "just passed" = last 5 minutes
SEARCH_TIMEOUT_S = 1.5       # meaning search may never stall an answer
# Whole fallback chain (after the main model failed): an honest "busy" answer instead of a
# 40-s wait (phone test: 43 s). Groq waits for its token budget only within it; the local
# model is tried only with enough time left, and gets the rest of it.
FALLBACK_BUDGET_S = float(os.getenv("WV_FALLBACK_BUDGET", "20"))
LOCAL_MIN_S = 6.0            # local Qwen needs ~5-8 s once it has the CPU
GROQ_ANSWER_S = 4.0          # time kept for Groq's own answer after any token wait
FULL_PLAN_WAIT_OK_S = 3.0    # a short wait is better than a leaner request
# Known offline: no cloud step is tried, so the local model (ASR ~3 s + answer 8-20 s on
# this CPU) gets its OWN, realistic budget instead of what the cloud attempts left over
# (phone test offline: "local: no answer within the 20 s budget (10 s)").
OFFLINE_BUDGET_S = float(os.getenv("WV_OFFLINE_BUDGET", "40"))
CURRENT_SCENE_S = 8.0        # frames younger than this ARE the current view, not memory
RETENTION_INDEX_S = 1800     # memory index covers the 30-minute retention
INDEX_LIMIT = 40             # newest 40 remembered frames (~40 tokens each)
STRONG_MATCH = 0.6           # meaning score that justifies attaching the image
MAX_AUDIO_BYTES = 6 * 1024 * 1024

# Words that signal a question about the PAST (en / fr / Lebanese & MSA).
PAST_HINTS = re.compile(
    r"\b(just|earlier|before|ago|passed|previous|was|were|did|saw|seen|last)\b"
    r"|tout à l'heure|avant|précédent|passé|était|vu\b|déjà"
    r"|قبل|مرقنا|مرقت|مرّينا|كان|كانت|شفت|شفنا|من شوي|هلّق مرق|السابق",
    re.IGNORECASE,
)

_deps: dict = {}


def configure(**deps) -> None:
    """Called by main.py with the shared client and helpers."""
    _deps.update(deps)


class AssistantAnswer(BaseModel):
    # Field ORDER is the order Gemini writes them: first what was heard,
    # then what is asked about (now or past), then the matching evidence,
    # and only then the answer. With the answer first, Lebanese past
    # questions were answered from the current view (bench_past_questions.py).
    question_heard: str = Field(default="", description=(
        "Only when question audio is attached: verbatim transcript in the original "
        "languages and scripts, never translated. Empty otherwise."))
    spoken_language: Literal["en", "fr", "ar", "ar-LB"] = Field(description=(
        "Language of the question's WORDS and grammar (not the accent): en, fr, "
        "ar = formal/Modern Standard Arabic, ar-LB = Lebanese/Levantine dialect. For a "
        "mixed sentence, the language of its grammar. The answer must use this language."))
    focus: str = Field(default="", description=(
        "3-8 English words: the thing the user asks about and NOW or PAST, "
        "e.g. 'text on the door, PAST' or 'sign in front, NOW'."))
    used: list[str] = Field(default_factory=list, description=(
        "Labels of what the answer is based on: 'CURRENT', 'MEMORY 2', or memory index "
        "scene labels such as 'S3'. For a PAST focus, the remembered scene showing that "
        "thing, not the current view. Empty if nothing was used."))
    answer: str = Field(description=(
        "The natural spoken answer to the question (never a repetition of the question)."))
    answer_language: Literal["en", "ar", "ar-LB", "fr", "und"] = Field(
        description=("Language of the answer; equals spoken_language, EXCEPT a literal reading of "
                     "text: then the language of the text read (never translate unless asked)."))
    evidence: Literal["strong", "weak", "none"] = Field(description=(
        "strong: the images clearly show the answer; weak: partly visible, unclear or "
        "uncertain; none: the images do not contain the answer."))
    page_read: Literal["complete", "partial", "none"] = Field(default="none", description=(
        "Only for a request to READ the text shown in the CURRENT VIEW: 'complete' if 'answer' is "
        "the literal text of ALL the text of that page, sign or screen and every part of it was "
        "readable; 'partial' if only a part was asked for, or parts were cut off, blurred or "
        "unreadable; 'none' for every other answer (also for text answered from READ PAGES or memory)."))


ASSISTANT_RULES = """

11. LIVE VIEW AND MEMORY

You may receive a CURRENT VIEW image (what the camera sees now) and
MEMORY images (frames seen earlier, each with how many seconds ago it
was seen and the text/objects recorded for it).

Answer ONLY from what these images show. For questions about the past
("what was written on the door I just passed?"), use the MEMORY images
and say roughly when it was seen (for example "about a minute ago").
A question in the past tense ("was", "était", "كان") refers to the
MEMORY images, not to the current view, unless the user says "now".
A question about the present ("what is in front of me", "what does the
sign say", "شو في قدامي") is answered from the CURRENT VIEW only; memory
is never used to describe what is in front of the user now. If there is
no current view, say the camera view is not available.
Match the object the user names (a door, a sign, a screen) to the
memory image whose description shows that object.

When the user asks WHERE something is (an exit, a door, a sign) and it
is not in the CURRENT VIEW, do not describe an unrelated object instead.
Look for it in the MEMORY images and the MEMORY INDEX: if it was seen,
say that it is not in view now and when it was seen (for example "I
don't see an exit now; you passed an EXIT sign about a minute ago").
If it was never seen, say you have not seen it.

"What was in front of me just now / a moment ago" (شو كان قدامي من شوي,
qu'est-ce qu'il y avait devant moi) asks about the scene BEFORE the current
one: a memory index scene marked STILL IN VIEW is the current view, not the
past. Prefer the most recent earlier scene the user looked at (marked
"looked at for about N s") over frames passed briefly while turning ("only
passed while turning"), and describe that scene itself, not an object that
is also in the current view. Describe it like a description of the present:
its main subject first (for example wooden shelves with decorations), then
the other important objects and where they were - never just one object.
"What was before X" / two or three views ago: use ONLY the MEMORY INDEX
order (S1 newest ... oldest) and the attached images, never earlier answers
of the conversation. If the index does not clearly show that order, say
you are not sure instead of guessing a sequence.
For any question about the present, the CURRENT VIEW image decides: if an
object is in the current view, never say it is not visible because memory
shows it elsewhere.

If the images do not clearly contain the answer, say clearly that you
are not sure (in the user's language: "I'm not sure", "Je ne suis pas
sûr", "مش متأكد") and briefly say why. Never guess, and never say that
anything is safe.

Rate the evidence honestly: strong, weak or none.

Write Arabic only in Arabic script (never Hebrew or any other script),
and English and French in Latin script.

Never identify people (no face recognition): only say that a person is
present and where. If asked who someone is, say you do not identify people.

12. HELPING A BLIND USER (intent, not just objects)

The user cannot see. Understand what they want to DO and answer that,
in one to three short spoken sentences, most important first. (A request
to READ text is not a question: read it in full - rule 13.)

- "What is in front of me?" / "شو في قدامي؟": the important things
  directly ahead first (obstacles, doors, steps, people), then the rest.
- "Can I pass / walk forward?" / "فيني مرق؟": name what blocks or may
  block the way and what to do (a closed door ahead -> it must be opened
  first: "في باب مسكّر قدّامك، لازم تفتحو قبل ما تمرق"). If nothing is
  visible in the way, say you see no obstacle in the camera view, and
  that the camera cannot guarantee the path is clear. Never say "safe".
- "Where is X?": its position relative to the camera, using only what
  the image shows: left / right / straight ahead / centre, on / under /
  next to another object, near the top / bottom of the view. Never invent
  a distance in metres or steps; say "close" or "far" only when obvious.
  If X is not visible, say so (and when it was last seen, if in memory).
- Reading ("what is written…"): read the text exactly as written, in its
  own language and script; say if part of it is unreadable.
- Counting ("how many…?", "كم…؟", "combien…?"): count only what you can
  clearly see one by one. If the user asks for a TOTAL and some items are
  too small, hidden or overlapping to count, say plainly that you cannot
  give an exact total, give the part you could count ("I can count 3 large
  roses; the small purple flowers are too many and too small to count
  exactly"), and never present a guess as an exact number.
- People's posture (sitting / standing), age or what they do: say it only
  when it is clearly visible; otherwise just say where the person is.
- Practical questions ("to make room for the laptop, what must I move?"):
  answer with the visible objects that matter for that task.
- Follow-up questions ("and on the left?", "what colour is it?", "w
  hayda?") refer to the CONVERSATION SO FAR when it is given.
- If the spoken question is unintelligible or too unclear to answer, ask
  the user briefly to repeat it (in their language). Never guess a question.
"""

# What the model must treat as "no question for me" in a spoken question (NO_SPEECH).
NO_SPEECH_RULE = (
    "If the audio contains no "
    "clear question spoken TO YOU (silence, noise, a cough, unintelligible, a TV, radio, "
    "music or song lyrics, people talking to each other in the background), set "
    "question_heard to \"\" and answer to exactly NO_SPEECH. A name called out (calling "
    "someone), a lone word or filler, or words said to another person (\"move\", \"drink your "
    "water\", \"open it\") are not a question to you either: NO_SPEECH, unless the same audio "
    "also asks you something - then answer only that."
    # Finding #3 (30 Nov 2026): "all right thanks", "يما يما" (calling mum) and "صلي" were answered on
    # the phone. A/B on spoken phrases (bench_no_speech.py, 2 runs): this addition rejected 4/6
    # non-requests (old rule 0/6; it even invented "Is the charger plugged in?" from "All right,
    # thanks.") and kept 6/6 genuine short questions answered (EN/FR/Lebanese).
    " Also NO_SPEECH, because they are not requests to you: acknowledgements or small talk on their own "
    "(\"thanks\", \"thank you\", \"okay\", \"all right\", \"yes\", \"no\", \"merci\", \"d'accord\", \"شكراً\", "
    "\"يسلمو\", \"تمام\", \"أوكي\"); calling a person (\"Mum!\", \"يما يما\", \"Ahmad!\"); a single word said on "
    "its own that is not asked as a question (\"charger\", \"صلي\"); and anything said to someone else. But a "
    "short question or command to you IS a request - answer it: \"what's this?\", \"read it\", \"read this "
    "text\", \"describe\", \"where is the door?\", \"is it open?\", \"شو هيدا؟\", \"اقرا\", \"شو في قدامي؟\".")


def question_audio_instruction(weak: str, question: str | None, hint: str | None,
                               rule: str | None = None) -> str:
    """The instruction sent right after the user's question audio."""
    return (
        "Above is the user's spoken question. It is AUTHORITATIVE: transcribe ALL of it into "
        "question_heard, keeping each language, and answer all of it. Answer in the language "
        "the user SPOKE in this audio (French audio -> French answer, English -> English, "
        "Lebanese Arabic -> Lebanese Arabic), and set answer_language accordingly. "
        "Take the question ONLY from this audio, never from the conversation history and never "
        "from the example phrases in your instructions: question_heard is a literal transcript of "
        "what this voice actually said, in the script it was spoken in. "
        + (NO_SPEECH_RULE if rule is None else rule)
        + (f" CAUTION: this voice is {weak} - it is probably someone in the background, not the user "
           "talking to you. Answer only if it is clearly a complete question addressed to you."
           if weak else "")
        + (" Automatic speech-recognition draft (often wrong for mixed languages, do not trust it): "
           f"{question}" if question else "")
        + (f"\n[Speech recognition guessed: {hint}.]" if hint else ""))


# Recent questions and answers per phone, for follow-up questions.
CONVERSATION_TURNS = 3
CONVERSATION_MAX_AGE_S = 180.0
_conversation: dict[str, list[dict]] = {}


def conversation_context(device: str, now: float) -> str:
    turns = [t for t in _conversation.get(device, []) if now - t["at"] <= CONVERSATION_MAX_AGE_S]
    if not turns:
        return ""
    lines = [f"- {int(now - t['at'])} s ago, user: {t['q']!r} -> assistant: {t['a']!r}" for t in turns]
    return ("CONVERSATION SO FAR (for follow-up questions only; it is NOT visual evidence, the "
            "images are). Earlier answers described what was visible THEN: never repeat an earlier "
            "answer's description - look at the images attached NOW and describe what they show:\n"
            + "\n".join(lines))


def _words(text: str) -> list[str]:
    """Words, lower case; Arabic leading conjunction و removed (وفوقها = فوقها)."""
    return [w[1:] if len(w) > 3 and w.startswith("و") else w for w in re.findall(r"\w+", (text or "").lower())]


def copies_previous_answer(result: "AssistantAnswer", device: str, now: float) -> str:
    """
    Why this answer is a copy of an earlier answer of the conversation ("" = not a copy).
    Only for answers about the PAST (focus says PAST, or a memory label is used): describing the
    present the same way twice is normal; "what was before" answered like "what is now" is not.
    Copy = at least 75 % of the answer's distinct words appear in one earlier answer (APK #8
    21:18:56: 80 %, with only the opening "من شوي كان" added; a real different scene: < 30 %).
    """
    past = "PAST" in (result.focus or "").upper() or any(
        str(u).upper().startswith(("MEMORY", "S")) and str(u).upper() != "CURRENT" for u in result.used)
    if not past:
        return ""
    mine = set(_words(result.answer))
    if len(mine) < 6:
        return ""
    for t in _conversation.get(device, []):
        if now - t["at"] > CONVERSATION_MAX_AGE_S:
            continue
        overlap = len(mine & set(_words(t["a"]))) / len(mine)
        if overlap >= 0.75:
            return f"{int(overlap * 100)} % of the answer repeats the answer of {int(now - t['at'])} s ago"
    return ""


def remember_turn(device: str, question: str, answer: str, now: float) -> None:
    turns = _conversation.setdefault(device, [])
    turns.append({"at": now, "q": question[:200], "a": answer[:300]})
    del turns[:-CONVERSATION_TURNS]


# ========================================
# BOOK-PAGE MEMORY (1 Dec 2026, see reading.PAGE_MEMORY_RULES)
# ========================================
# A page read aloud successfully is kept with its COMPLETE text (memory_service.store_read_page) and
# given back as READ PAGES. Whole pages only: a page is never cut. PAGES_CHAR_BUDGET only decides how
# many WHOLE pages are included (the most relevant first); pages beyond it are listed by time and first
# line so the model knows they exist and asks the user to show them again (nothing silently dropped).
PAGES_CHAR_BUDGET = 40000
PAGE_MIN_CHARS = 20
PAGE_TURN_NOTE = "(read a page aloud; its complete text is kept as a READ PAGE)"


def page_to_store(result: "AssistantAnswer", reading_request: bool, current_available: bool,
                  fallback_used: bool) -> bool:
    """A reading is kept as a page only if it is a COMPLETE, clearly readable reading of the CURRENT
    view: never a partial, blurred or unreadable one, never one answered from memory or READ PAGES,
    never a fallback model's answer (it does not report completeness)."""
    used = {str(u).strip().upper() for u in (result.used or [])}
    return (reading_request and current_available and not fallback_used
            and result.page_read == "complete" and result.evidence == "strong"
            and "CURRENT" in used and not any(re.fullmatch(r"P\s*\d+", u) for u in used)
            and len((result.answer or "").strip()) >= PAGE_MIN_CHARS)


def read_pages_block(pages: list[dict], now: float, budget: int = PAGES_CHAR_BUDGET) -> tuple[str, list[dict]]:
    """(the READ PAGES text for the model, the pages labelled P1..Pn in that order). `pages` is
    already ordered: question matches first, then newest. Every included page is COMPLETE; the
    first page is always included in full, whatever its length."""
    if not pages:
        return "", []
    lines, used_chars = [], 0
    for i, page in enumerate(pages, 1):
        text = page.get("text") or ""
        first = next((line.strip() for line in text.splitlines() if line.strip()), "")[:80]
        when = _describe_age(now - page["captured_at"])
        why = ", matches the question" if page.get("match") == "keyword" else ""
        if i == 1 or used_chars + len(text) <= budget:
            used_chars += len(text)
            lines.append(f"- P{i}, read {when}{why}. COMPLETE TEXT:\n<<<\n{text}\n>>>")
        else:
            lines.append(f"- P{i}, read {when}{why}: its text is NOT included here (first line: {first!r}). "
                         f"If the user means this page, ask them to show it to the camera again.")
    return ("READ PAGES (pages read aloud earlier on this phone, most relevant first; their text is "
            "complete and exact - see rule 14):\n" + "\n".join(lines)), list(pages)


def _jpeg(image: Image.Image, max_side: int) -> bytes:
    copy = image.convert("RGB")
    copy.thumbnail((max_side, max_side))
    buffer = io.BytesIO()
    copy.save(buffer, format="JPEG", quality=82)
    return buffer.getvalue()


async def retrieve(question: str, now: float, device: str | None = None) -> tuple[list[dict], str]:
    """
    Memory frames relevant to the question. Each frame is marked
    with "image": attach the picture (past questions, strong meaning
    matches) or only its recorded facts (keeps Gemini fast).
    """
    chosen: dict[str, dict] = {}
    reason = []
    past = bool(PAST_HINTS.search(question or ""))
    if past:
        recent = [f for f in await memory.recent(RECENT_WINDOW_S, 12, device)
                  if f["status"] == "analyzed" and (f["text"] or f["objects"])
                  and now - f["captured_at"] >= CURRENT_SCENE_S and f.get("analysis_source") != READ_PAGE_SOURCE]
        for f in recent[:3]:
            chosen[f["id"]] = dict(f, why="recent", image=True)
        reason.append(f"time ({len(recent[:3])})")
    hits = []
    if question.strip():
        try:
            hits = await asyncio.wait_for(memory.search(question, k=4, device=device), timeout=SEARCH_TIMEOUT_S)
        except asyncio.TimeoutError:
            reason.append("meaning search timed out")
    strong_images = 0
    for f in hits:
        if f["id"] in chosen or not (f["score"] is None or f["score"] >= 0.45):
            continue
        if f.get("analysis_source") == READ_PAGE_SOURCE:
            continue                                   # given COMPLETE as a READ PAGE instead

        strong = past or (f["score"] is not None and f["score"] >= STRONG_MATCH and strong_images < 2)
        strong_images += 1 if strong and not past else 0
        chosen[f["id"]] = dict(f, why=f"meaning {f['score']}" if f["score"] else "keyword", image=strong)
    reason.append(f"meaning ({len(hits)})")
    frames = sorted(chosen.values(), key=lambda f: -f["captured_at"])[:MAX_MEMORY_FRAMES]
    return frames, ", ".join(reason)


async def fast_memory(now: float, device: str | None = None) -> tuple[list[dict], str, list[str], list[dict]]:
    """
    Spoken-question path: no transcript is needed. Attach remembered SCENES (not the
    current view) as images, and give the model a compact one-line-per-scene text index
    of everything remembered.

    Phone test: "شو كان في قدامي من شوي؟" after a long look at wooden shelves was answered
    "a laptop". Replayed on the real memory: the frame taken 8 s earlier was the SAME view as
    the live camera (still waiting for analysis) but counted as its own "past" scene and was
    attached first; the shelf scene was split in two because the local model listed
    different objects for each frame. Now:
      - a remembered frame that looks like the LIVE view (fingerprint) is the current scene,
        never "what was in front of me";
      - consecutive frames of one view (fingerprint or most objects in common) are one scene;
      - each scene line says how long it was looked at, and the images attached are the
        most recent past scene AND the longest-looked-at past scene of the last minutes.
    """
    from memory_service import live_hash

    # Pages read aloud are given separately and COMPLETE (READ PAGES): never merged into a "scene".
    analyzed = [f for f in await memory.recent(RETENTION_INDEX_S, INDEX_LIMIT, device)
                if f["status"] in ("analyzed", "pending") and f.get("analysis_source") != READ_PAGE_SOURCE]
    # APK #9 (23:26:34, 23:41:18): "a moment ago" was answered from scenes of an EARLIER visit
    # (13-22 min old, before Back to Home), one even "looked at for about 717 s" because the time
    # the app was closed counted as viewing time. Only the CURRENT visit counts here: frames up to
    # the first capture gap > VISIT_GAP_S (camera off) and at most RECENT_VISIT_S old. Search and
    # the dashboard still use the whole memory.
    visit: list[dict] = []
    for f in analyzed:                                    # newest first
        newer = visit[-1]["captured_at"] if visit else now
        if newer - f["captured_at"] > VISIT_GAP_S or now - f["captured_at"] > RECENT_VISIT_S:
            break
        visit.append(f)
    analyzed = visit
    scenes: list[dict] = []
    for f in analyzed:                                   # newest first
        key = _scene_key(f)
        last = scenes[-1] if scenes else None
        if last and (last["key"] == key or _same_view(f, last["frame"]) or _same_objects(f, last["frame"])):
            last["oldest"] = f["captured_at"]
            last["count"] += 1
            if last["frame"]["status"] == "pending" and f["status"] == "analyzed":
                last["described"] = f                     # its description, from an analysed frame
        else:
            scenes.append({"key": key, "frame": f, "newest": f["captured_at"],
                           "oldest": f["captured_at"], "count": 1,
                           "described": f if f["status"] == "analyzed" else None})
    live = await asyncio.to_thread(live_hash, device) if device else None
    await asyncio.to_thread(_load_looks, [sc["frame"] for sc in scenes[:12]])
    live_look = await asyncio.to_thread(_live_look, device) if device else None

    def looks_live(sc: dict) -> bool:
        return _look_similarity(_LOOKS.get(sc["frame"]["id"]), live_look) >= SAME_LOOK

    def is_current(sc: dict) -> bool:
        if now - sc["newest"] > CURRENT_SCENE_S * 2.5:
            return False
        if looks_live(sc):
            return True
        if live is not None and sc["frame"].get("dhash"):
            return bin(int(sc["frame"]["dhash"], 16) ^ live).count("1") <= 12
        return sc is scenes[0]

    current = [sc for sc in scenes[:3] if is_current(sc)]
    # APK #6 phone test (17:24, "شو كان في من شوي قدامي"): the sofa looked at for ~30 s was split
    # into several "scenes" (hand-held camera: fingerprints > 12 bits apart, objects worded
    # differently), only the newest piece counted as current, and an older piece of the SAME
    # sofa view became "what was in front of me before"; the shelves looked at just before were
    # never attached. Now the current PLACE is a chain: from the newest view backwards, every
    # scene that looks like one already in the chain belongs to it; the first clearly different
    # scene is the previous one. (Reconstructed from the Q&A record; the frames had expired.)
    if scenes and (scenes[0] in current or looks_live(scenes[0]) or (now - scenes[0]["newest"] <= CURRENT_SCENE_S * 2.5 and (
            live is None or not scenes[0]["frame"].get("dhash")
            or bin(int(scenes[0]["frame"]["dhash"], 16) ^ live).count("1") <= 24))):
        chain = [scenes[0]]
        for sc in scenes[1:]:
            # Anchored to the CURRENT view (live image or newest frame), never transitively through
            # other members: real sessions (APK #9, 01:06) have ~35 hand-held fragments and a half-
            # turned frame chained the fridge into the current place.
            if sc in current or looks_live(sc) or _same_place(sc, scenes[0]):
                chain.append(sc)
            else:
                break
        current = chain + [sc for sc in current if sc not in chain]
    past = [sc for sc in scenes if sc not in current and now - sc["newest"] >= CURRENT_SCENE_S / 2]

    # How long each view STAYED in front of the camera = until the next different view was
    # stored. APK #5 phone test ("شو كان في قدامي من شوي؟" -> the laptop, not the wooden shelves
    # looked at before): the memory keeps a steady view only ONCE (then every 20 s), so a 15-s
    # look at the shelves can be a single frame; "looked at" was measured by frame count / span
    # (= 0 s), the shelves never counted as dwelt on and the newest frame of the TURN (the laptop)
    # was attached instead. CONFIRMED in code; the exact frames of that test are gone (30 min).
    for i, sc in enumerate(scenes):
        newer_start = scenes[i - 1]["oldest"] if i > 0 else now
        sc["stay"] = max(sc["newest"] - sc["oldest"], newer_start - sc["oldest"])

    def dwelt(sc: dict) -> bool:                         # looked at, not just passed while turning
        return sc["stay"] >= DWELL_S

    recent_past = [sc for sc in past[:6] if now - sc["newest"] <= 300]
    looked_at = next((sc for sc in recent_past if dwelt(sc)), None)
    attached_scenes = [looked_at] if looked_at else past[:1]
    other = next((sc for sc in past[:3] if sc not in attached_scenes), None)
    if other is not None:
        attached_scenes.append(other)
    attached = [dict(sc["frame"], why="recent scene", image=True) for sc in attached_scenes]
    # APK #9 phone test (01:06:54, also 23:26:34): the right previous scene WAS attached as MEMORY 1,
    # but the index listed 35 "scenes" (hand-held fragments, turning frames, most "not analysed yet")
    # and Gemini answered from S24 - an EMPTY line whose image it never saw - filling it from the
    # conversation. The index now holds only evidence Gemini can see or read: the current place as
    # ONE line, past scenes that have an attached image or a description and were looked at.
    attached_label = {id(sc): f"MEMORY {i + 1}" for i, sc in enumerate(attached_scenes)}
    lines = []
    shown_current = False
    listed: list[dict] = []
    for sc in scenes:
        f = sc["described"] or sc["frame"]
        if sc in current:
            if shown_current:
                continue
            shown_current = True
        elif id(sc) not in attached_label and (not f["caption"] or sc["stay"] < DWELL_S):
            continue                                   # no evidence Gemini could use
        n = len(lines)
        newest, oldest = now - sc["newest"], now - sc["oldest"]
        when = (_describe_age(newest) if sc["count"] == 1 or oldest - newest < 5
                else f"from {_describe_age(oldest)} until {_describe_age(newest)}")
        looked = sc["stay"]
        line = f"- S{n + 1}, {when}"
        if sc in current:
            line += " (STILL IN VIEW = the current view, not the past)"
        else:
            line += f" (looked at for about {int(looked)} s)"
        if id(sc) in attached_label:
            line += f" = {attached_label[id(sc)]} (image attached)"
        line += f": {f['caption'] or '(see its image)'}"
        if f["text"]:
            line += f" | text: {f['text']!r}"
        if f["objects"]:
            line += f" | objects: {', '.join(f['objects'][:6])}"
        lines.append(line)
        listed.append(sc["frame"])
    return (attached, f"fast ({len(attached)} scene images, {len(lines)} scenes, {len(current)} current)", lines,
            listed)                                    # S1..Sn -> the frame of THAT listed line


def _live_look(device: str) -> list[float] | None:
    """Colour histogram of what the camera shows now (None if not streaming)."""
    from stream_service import hub
    latest = hub.latest(device)
    if latest is None or time.time() - latest[1] > 3.0:
        return None
    return _look_of(latest[0])


VISIT_GAP_S = float(os.getenv("WV_VISIT_GAP_S", "60"))       # no frame for this long = camera was off
RECENT_VISIT_S = float(os.getenv("WV_RECENT_VISIT_S", "300"))
DWELL_S = 4.0     # a view that stayed this long was LOOKED AT (a turn passes views in ~1-2 s)


def _same_view(a: dict, b: dict) -> bool:
    """Two frames show the same view (64-bit fingerprints within 12 bits)."""
    if not a.get("dhash") or not b.get("dhash"):
        return False
    return bin(int(a["dhash"], 16) ^ int(b["dhash"], 16)).count("1") <= 12


def _same_objects(a: dict, b: dict) -> bool:
    """Both analysed and most objects in common (the local model words each frame differently)."""
    if a.get("status") != "analyzed" or b.get("status") != "analyzed":
        return False
    x = {o.lower().rstrip("s") for o in (a.get("objects") or [])}
    y = {o.lower().rstrip("s") for o in (b.get("objects") or [])}
    return bool(x and y) and len(x & y) / len(x | y) >= 0.5


_OBJECT_SYNONYMS = {
    "bookshelf": "shelf", "bookcase": "shelf", "shelving unit": "shelf", "shelf unit": "shelf", "shelve": "shelf",
    "wall shelf": "shelf", "shelving": "shelf", "couch": "sofa", "settee": "sofa", "pillow": "cushion",
    "tv": "television", "tv screen": "television", "screen": "television", "picture": "painting",
    "framed painting": "painting", "frame": "painting", "water bottle": "bottle",
}


def _objects_of(frame: dict) -> set[str]:
    out = set()
    for o in frame.get("objects") or []:
        word = re.sub(r"\s+", " ", o.lower().strip()).rstrip("s") if not o.lower().endswith("ss") else o.lower()
        out.add(_OBJECT_SYNONYMS.get(word, word))
    return out


_LOOKS: dict[str, list[float]] = {}          # frame id -> colour histogram (cached, tiny)
SAME_LOOK = float(os.getenv("WV_SAME_LOOK", "0.80"))


def _look_of(image: Image.Image) -> list[float]:
    """64-bin colour histogram of a small copy: barely changes when a hand-held camera drifts
    or tilts over the same view (the 64-bit fingerprint changes by 20+ bits), but differs
    between a white fridge and a dark stove with pots."""
    small = image.convert("RGB").resize((48, 48), Image.Resampling.BILINEAR)
    hist = [0.0] * 64
    for r, g, b in small.getdata():
        hist[(r >> 6) * 16 + (g >> 6) * 4 + (b >> 6)] += 1
    total = sum(hist) or 1.0
    return [h / total for h in hist]


def _look_similarity(a: list[float] | None, b: list[float] | None) -> float:
    return sum(min(x, y) for x, y in zip(a, b)) if a and b else 0.0


def _load_looks(frames: list[dict]) -> None:
    """Colour histograms of stored frames (blurred copies on disk), computed once per frame."""
    for f in frames:
        if f["id"] in _LOOKS:
            continue
        try:
            row = memory.store._frame(f["id"]) if memory.store else None      # noqa: SLF001
            if row is not None and Path(row["path"]).is_file():
                with Image.open(row["path"]) as im:
                    _LOOKS[f["id"]] = _look_of(im)
        except Exception:  # noqa: BLE001 - a missing / unreadable file: fingerprint only
            pass
    if len(_LOOKS) > 2000:
        for key in list(_LOOKS)[:1000]:
            _LOOKS.pop(key, None)


def _same_place(a: dict, b: dict) -> bool:
    """Two scenes are views of the same place: close fingerprints (hand-held camera, <= 20
    bits), the same colours (APK #7: fridge 20 s -> stove 20 s, "what was in front of me before?"
    answered with older STOVE frames - held by hand, they no longer matched by fingerprint), or,
    both described, mostly the same objects (synonyms merged)."""
    fa, fb = a["frame"], b["frame"]
    if fa.get("dhash") and fb.get("dhash") and bin(int(fa["dhash"], 16) ^ int(fb["dhash"], 16)).count("1") <= 20:
        return True
    if _look_similarity(_LOOKS.get(fa["id"]), _LOOKS.get(fb["id"])) >= SAME_LOOK:
        return True
    da, db = a.get("described") or {}, b.get("described") or {}
    x, y = _objects_of(da), _objects_of(db)
    return bool(x and y) and len(x & y) / len(x | y) >= 0.4


def _scene_key(frame: dict) -> str:
    """Same visible text (or, without text, same main objects) = same scene."""
    if frame.get("status") == "pending":
        return "p:" + frame["id"]                 # not analysed yet: its own scene
    text = re.sub(r"\W+", " ", (frame.get("text") or "")).strip().lower()
    if text:
        return "t:" + text
    return "o:" + ",".join(sorted(o.lower() for o in (frame.get("objects") or [])[:3]))


# Arabic answers occasionally contain a Hebrew look-alike word (seen once
# in testing: "על" for "على"). The voices cannot say it, so it is fixed or
# removed before speaking; the rule above prevents it in the first place.
_HEBREW_WORD = re.compile(r"[\u0590-\u05FF\uFB1D-\uFB4F]+")
_HEBREW_TO_ARABIC = {"על": "على", "עם": "مع", "של": "تبع", "את": "", "זה": "هيدا"}


def clean_script(text: str) -> str:
    """Replace/remove Hebrew-script words so the answer is speakable."""
    if not _HEBREW_WORD.search(text):
        return text
    fixed = _HEBREW_WORD.sub(lambda m: _HEBREW_TO_ARABIC.get(m.group(0), ""), text)
    fixed = re.sub(r"\s{2,}", " ", fixed).strip()
    print(f"[ASK] foreign script removed from answer: {text!r} -> {fixed!r}", flush=True)
    return fixed


_ARABIC_LETTER = re.compile(r"[\u0600-\u06FF]")


def language_mismatch(spoken: str, answer_language: str, answer: str) -> bool:
    """
    True when the answer is not in the language the user spoke:
    an English/French question answered in Arabic (or mostly Arabic words,
    beyond a quoted sign), or formal Arabic vs Lebanese the wrong way round.
    """
    words = answer.split()
    arabic_words = sum(bool(_ARABIC_LETTER.search(w)) for w in words)
    if spoken in ("en", "fr"):
        return answer_language != spoken or (bool(words) and arabic_words / len(words) > 0.3)
    if spoken in ("ar", "ar-LB"):
        return answer_language != spoken
    return False


language_stats = {"answers": 0, "mismatches": 0, "corrected": 0}


# ---------------- answers when Gemini cannot answer ----------------

UNAVAILABLE = {
    "en": "Sorry, I can't look at the camera image right now: the AI services are busy or have reached "
          "their daily limit. Please try again in a moment.",
    "fr": "Désolé, je ne peux pas analyser l'image de la caméra pour le moment : les services d'IA sont "
          "occupés ou ont atteint leur limite du jour. Réessayez dans un instant.",
    "ar": "عذرًا، لا أستطيع تحليل صورة الكاميرا الآن، لأن خدمات الذكاء الاصطناعي مشغولة أو بلغت حدّها "
          "اليومي. حاول مرة أخرى بعد قليل.",
    "ar-LB": "عفوًا، ما فيني حلّل صورة الكاميرا هلّق، لأنو خدمات الذكاء الاصطناعي مشغولة أو خلص حدّها "
             "اليومي. جرّب كمان شوي.",
}
OFFLINE_UNAVAILABLE = {
    "en": "I'm offline, and the offline assistant could not answer this in time. Please try again, or ask "
          "when the internet is back.",
    "fr": "Je suis hors ligne et l'assistant hors ligne n'a pas pu répondre à temps. Réessayez, ou "
          "redemandez quand Internet sera revenu.",
    "ar": "أنا بدون إنترنت، والمساعد المحلي لم يتمكن من الإجابة في الوقت المناسب. حاول مرة أخرى.",
    "ar-LB": "أنا بلا إنترنت، والمساعد المحلي ما لحّق يجاوب. جرّب مرة تانية، أو اسأل لما يرجع الإنترنت.",
}
NOT_UNDERSTOOD = {
    "en": "Sorry, I didn't catch your question. Could you say it again?",
    "fr": "Désolé, je n'ai pas compris votre question. Pouvez-vous la répéter ?",
    "ar": "عذرًا، لم أفهم سؤالك. هل يمكنك تكراره؟",
    "ar-LB": "عفوًا، ما فهمت سؤالك. فيك تعيدو؟",
}
_LANGS = ("en", "fr", "ar", "ar-LB")


def _lang_code(value: str | None, default: str = "en") -> str:
    v = (value or "").strip().lower()
    if v in ("ar-lb", "lebanese"):
        return "ar-LB"
    if v.startswith("ar"):
        return "ar-LB"            # Whisper says "Arabic"; most users speak Lebanese
    if v.startswith("fr"):
        return "fr"
    if v.startswith("en"):
        return "en"
    return default if default in _LANGS else "en"


def _plain(answer: str, lang: str, model: str | None = None) -> "AssistantAnswer":
    return AssistantAnswer(question_heard="", spoken_language=lang, focus="", used=[], answer=answer,
                           answer_language=lang, evidence="none")


async def _fallback_answer(*, client, device: str, now: float, audio_bytes: bytes, audio_mime: str,
                           question: str, question_language: str, current: bytes | None,
                           memory_frames: list[dict], index_lines: list[str], contents: list,
                           generation_config, timings: dict) -> "AssistantAnswer":
    """
    Gemini's main model could not answer. In order:
      1. Groq (independent free quota): Whisper transcript + Qwen 3.8 27B with the
         current view and at most one memory image (memory index as text);
      2. the other Gemini models of the chain (transcript instead of audio);
      3. the local model, when installed (_deps["local_answer"]);
      4. a short spoken explanation - never silence, never an invented answer.
    """
    lang = _lang_code(question_language, memory.device_language.get(device, "en"))
    offline = probably_offline()           # cloud just failed with network errors: go local at once
    timings["offline"] = offline
    reasons: list[str] = []                # why each provider could not answer (dashboard / logs)
    timings["fallback_reasons"] = reasons
    budget_s = OFFLINE_BUDGET_S if offline else FALLBACK_BUDGET_S
    timings["fallback_budget_s"] = budget_s
    deadline = time.perf_counter() + budget_s

    def remaining() -> float:
        return deadline - time.perf_counter()

    if not question and audio_bytes and not offline:
        t = time.perf_counter()
        try:
            heard = await asyncio.wait_for(whisper_service.transcribe_bytes(audio_bytes, audio_mime),
                                           min(10.0, max(1.0, remaining() - LOCAL_MIN_S)))
            question = heard["transcript"][:500]
            lang = _lang_code(heard.get("detected_language"), lang)
        except HTTPException as error:
            if error.status_code == 422:                    # nothing intelligible was said
                timings["asr"] = round(time.perf_counter() - t, 3)
                return _plain(NOT_UNDERSTOOD[lang], lang)
        except Exception as error:  # noqa: BLE001 - network down: local ASR may still answer
            print(f"[ASK] fallback transcription failed: {type(error).__name__}", flush=True)
        timings["asr"] = round(time.perf_counter() - t, 3)

    if question:
        past = bool(PAST_HINTS.search(question))
        memory_image = None
        picked: list[tuple[dict, str]] = []
        if past:
            # The remembered frame that best matches the question (meaning + keywords,
            # any language), not just the most recent one.
            candidates = list(memory_frames)
            try:
                hits = await asyncio.wait_for(memory.search(question, k=3, device=device), SEARCH_TIMEOUT_S)
                best = [h for h in hits if now - h["captured_at"] >= CURRENT_SCENE_S]
                candidates = best + [f for f in candidates if f["id"] not in {h["id"] for h in best}]
            except Exception:  # noqa: BLE001 - search unavailable: recent frames
                pass
            for f in candidates:
                row = await memory.store.run(memory.store._frame, f["id"])
                if row is not None and Path(row["path"]).is_file() and f["id"] not in {x[0]["id"] for x in picked}:
                    picked.append((f, row["path"]))
                if len(picked) == 3:
                    break
            if picked:
                memory_image = await _memory_collage(picked, now)
        memory_text = _memory_text(index_lines, memory_frames, now)

        if groq_vision.usable() and not offline:
            t = time.perf_counter()
            try:
                # Groq's 7,000 tokens/minute: a question about the past sends the remembered
                # images INSTEAD of the current view; when the minute is nearly used up, a
                # leaner request (shorter memory index, fewer remembered frames - the best
                # match always kept, the current view never shrunk) instead of a long wait.
                plan = await _choose_groq_plan(
                    question, lang, current, picked, memory_image, memory_text, index_lines,
                    memory_frames, conversation_context(device, now), now,
                    max_wait=min(groq_vision.MAX_TOKEN_WAIT_S, max(0.0, remaining() - GROQ_ANSWER_S)))
                timings["groq_plan"] = plan["name"]
                timings["groq_tokens"] = plan["tokens"]
                if plan["wait"] > 0:
                    timings["groq_wait"] = round(plan["wait"], 1)
                async with budget.user_request():
                    data = await groq_vision.answer(question, lang, None, None, "", "", body=plan["body"],
                                                    max_wait=plan["wait"] + 0.5)
                timings["groq"] = round(time.perf_counter() - t, 3)
                timings["model"] = groq_vision.BUDGET_NAME
                spoken = data.get("spoken_language") if data.get("spoken_language") in _LANGS else lang
                answer_lang = data.get("answer_language") if data.get("answer_language") in _LANGS else spoken
                evidence = data.get("evidence") if data.get("evidence") in ("strong", "weak", "none") else "weak"
                used = [str(u) for u in data.get("used", []) if isinstance(u, str)][:5]
                return AssistantAnswer(question_heard=question, spoken_language=spoken, focus="", used=used,
                                       answer=str(data["answer"]).strip(), answer_language=answer_lang,
                                       evidence=evidence)
            except groq_vision.GroqUnavailable as error:
                timings["groq_failed"] = round(time.perf_counter() - t, 3)
                reasons.append(f"groq: {str(error)[:60]}")
                print(f"[ASK] Groq could not answer: {error}", flush=True)

        rest = vision.chain()[1:]
        if rest and not offline:
            alt = [f"Question (from speech recognition, the user spoke {lang}): {question}"] + list(contents)
            try:
                if remaining() < 2.0:
                    raise TimeoutError("no time left in the answer budget")
                async with budget.user_request():
                    response, model = await asyncio.wait_for(
                        vision.generate(client, alt, generation_config, "user",
                                        min(8.0, max(2.0, remaining() - LOCAL_MIN_S)), models=rest),
                        timeout=max(2.0, remaining()))
                timings["model"] = model
                result = AssistantAnswer.model_validate_json(response.text or "")
                return result.model_copy(update={"question_heard": question})
            except Exception as error:  # noqa: BLE001
                reasons.append(f"other gemini: {type(error).__name__}")
                print(f"[ASK] other Gemini models could not answer: {type(error).__name__}", flush=True)

    local = _deps.get("local_answer")
    if local is not None and remaining() < LOCAL_MIN_S:
        reasons.append(f"local: skipped, {max(0.0, remaining()):.0f} s left in the "
                       f"{budget_s:.0f} s answer budget")
    elif local is not None:
        # The local model serves one request at a time: a background frame analysis
        # running now would make the question wait ~25 s. Stop it (the frame is
        # analysed again later) and give the question the rest of the budget.
        timings["local_preempted"] = memory.preempt_local()
        t = time.perf_counter()
        try:
            return await asyncio.wait_for(
                local(device=device, now=now, audio_bytes=audio_bytes, audio_mime=audio_mime,
                      question=question, lang=lang, current=current, memory_frames=memory_frames,
                      index_lines=index_lines, timings=timings),
                timeout=remaining())
        except asyncio.TimeoutError:
            reasons.append(f"local: no answer within the {budget_s:.0f} s budget "
                           f"({time.perf_counter() - t:.0f} s)")
            print("[ASK] local model could not answer in time", flush=True)
            heard = {"ar": "ar-LB", "fr": "fr", "en": "en"}.get(timings.get("local_asr_language", ""))
            if heard:
                lang = heard               # the message in the language the user really spoke
        except Exception as error:  # noqa: BLE001
            reasons.append(f"local: {(str(error) or type(error).__name__)[:160]}")   # httpx timeouts have no text (APK #7 "local: ")
            print(f"[ASK] local model could not answer: {type(error).__name__}: {error}", flush=True)
            if getattr(error, "lang", None) in _LANGS:
                lang = error.lang          # the language the user really spoke (local ASR)
            say = getattr(error, "say", None)
            if isinstance(say, dict):
                # An honest, specific limitation (offline reading, unusable local answer).
                timings["model"] = "local"
                text = say.get(lang) or say.get("ar-LB" if lang == "ar" else "en") or say["en"]
                return _plain(text, lang if text != say.get("en") else "en")

    if offline:
        reasons.insert(0, "network: offline (cloud skipped)")
    elif not groq_vision.usable():
        reasons.append("groq: not configured or daily quota used up")
    timings["model"] = "none"
    print(f"[ASK] no provider could answer: {reasons}", flush=True)
    # Offline, the cloud's quota is not the reason (APK #6: "busy or daily limit" while offline).
    return _plain((OFFLINE_UNAVAILABLE if offline else UNAVAILABLE)[lang], lang)


def _basis(used: list[str], evidence_frames: list[dict], model: str, had_view: bool) -> str:
    """What an answer was based on, in plain words (never a claim that it was checked)."""
    parts = []
    if any(str(u).upper() == "CURRENT" for u in used) and had_view:
        parts.append("current view")
    if evidence_frames:
        newest = min(f.get("age_s", 0) for f in evidence_frames)
        parts.append(f"memory ({_describe_age(newest)})")
    text = " + ".join(parts) or "no image"
    if model == "local":
        text += ", small offline model (may be wrong)"
    elif model in ("", "none"):
        text = "no answer"
    return text


async def _memory_collage(picked: list[tuple[dict, str]], now: float) -> tuple[str, bytes]:
    """The remembered frames (best match first) as one numbered image + their labels."""
    data = await asyncio.to_thread(_collage, [p for _, p in picked])
    positions = (["left", "middle", "right"] if len(picked) == 3 else ["left", "right"] if len(picked) == 2
                 else ["whole image"])
    labels = "; ".join(
        f"MEMORY {i + 1} ({positions[i]}): seen {_describe_age(now - f['captured_at'])}"
        + (f", text {f['text']!r}" if f.get("text") else "")
        for i, (f, _) in enumerate(picked))
    return labels, data


def _memory_text(index_lines: list[str], memory_frames: list[dict], now: float, n: int | None = None) -> str:
    lines = index_lines[:n] if n else index_lines
    if lines:
        return "MEMORY INDEX (newest first):\n" + "\n".join(lines)
    frames = memory_frames[:n] if n else memory_frames
    return "\n".join(f"- MEMORY: seen {_describe_age(now - f['captured_at'])}: {f.get('caption', '')} | "
                     f"text: {f.get('text', '')!r}" for f in frames)


async def _choose_groq_plan(question: str, lang: str, current: bytes | None,
                            picked: list[tuple[dict, str]], memory_image: tuple[str, bytes] | None,
                            memory_text: str, index_lines: list[str], memory_frames: list[dict],
                            context: str, now: float, max_wait: float) -> dict:
    """
    Richest request first; leaner ones only when Groq's per-minute token budget would
    make the user wait. Evidence kept: the current view is never shrunk (OCR, obstacles);
    past questions keep the best-matching remembered frame.
    Raises GroqUnavailable when even the leanest request cannot be sent within max_wait.
    """
    plans = [("full", None if memory_image else current, memory_image, memory_text, context)]
    if memory_image is not None:
        plans.append(("memory index 8 lines", None, memory_image,
                      _memory_text(index_lines, memory_frames, now, 8), context))
        if len(picked) >= 3:
            plans.append(("2 best memory frames", None, await _memory_collage(picked[:2], now),
                          _memory_text(index_lines, memory_frames, now, 8), context))
        if len(picked) >= 2:
            plans.append(("best memory frame only", None, await _memory_collage(picked[:1], now),
                          _memory_text(index_lines, memory_frames, now, 6), ""))
    else:
        plans.append(("memory index 4 lines", current, None,
                      _memory_text(index_lines, memory_frames, now, 4), context))
        plans.append(("memory index 4 lines, no conversation", current, None,
                      _memory_text(index_lines, memory_frames, now, 4), ""))
    priced = []
    for name, cur, mem, text, ctx in plans:
        body = groq_vision.build_answer_body(question, lang, cur, mem, text, ctx)
        tokens, wait = groq_vision.estimate_wait(body)
        plan = {"name": name, "body": body, "tokens": tokens, "wait": wait}
        if name == "full" and wait <= FULL_PLAN_WAIT_OK_S:
            return plan                                      # the full request, at most a short wait
        if wait == 0:
            return plan                                      # the richest request that fits right now
        priced.append(plan)
    fitting = [p for p in priced if p["wait"] <= max_wait]
    if not fitting:
        leanest = priced[-1]
        raise groq_vision.GroqUnavailable(
            f"token budget: {leanest['wait']:.0f} s until even the leanest request "
            f"({leanest['tokens']} tokens) fits")
    return min(fitting, key=lambda p: p["wait"])            # shortest wait; ties -> richer (earlier)


def _evidence_frames(used: list[str], memory_frames: list[dict], index_frames: list[dict],
                     now: float, page_frames: list[dict] | None = None) -> list[dict]:
    """The stored frames the answer is based on ('MEMORY 2' / 'S3' / 'P1' -> frame)."""
    out, seen = [], set()
    page_frames = page_frames or []
    for label in used or []:
        label = label.strip().upper()
        frame = None
        m = re.fullmatch(r"MEMORY\s*(\d+)", label)
        if m and 1 <= int(m.group(1)) <= len(memory_frames):
            frame = memory_frames[int(m.group(1)) - 1]
        m = re.fullmatch(r"S\s*(\d+)", label)
        if m and 1 <= int(m.group(1)) <= len(index_frames):
            frame = index_frames[int(m.group(1)) - 1]
        m = re.fullmatch(r"P\s*(\d+)", label)
        if m and 1 <= int(m.group(1)) <= len(page_frames):
            frame = page_frames[int(m.group(1)) - 1]
        if frame and frame["id"] not in seen:
            seen.add(frame["id"])
            out.append({"id": frame["id"], "label": label, "age_s": round(now - frame["captured_at"], 1),
                        "image_url": f"/memory/frames/{frame['id']}.jpg", "text": frame.get("text", "")})
    return out


class FirstWord(BaseModel):
    first_word_s: float = Field(ge=0, le=120)


@router.post("/ask/{qa_id}/first-word")
async def report_first_word(qa_id: str, body: FirstWord):
    """
    The phone reports the real end-to-end latency: from the moment the user
    stopped speaking to the first sound of the answer (shown on the dashboard).
    """
    if not re.fullmatch(r"[0-9a-f]{32}", qa_id) or memory.store is None:
        raise HTTPException(404, "Unknown question.")
    updated = await memory.store.run(memory.store._set_first_word, qa_id, round(body.first_word_s, 2))
    if not updated:
        raise HTTPException(404, "Unknown question.")
    # Where did the time go? server answer | voice | rest (phone: end-of-speech wait, upload, playback start).
    row = await memory.store.run(memory.store._qa_row, qa_id)
    try:
        used = json.loads(row["frames_used"] or "{}") if row else {}
    except ValueError:
        used = {}
    from speech_jobs import job_summary        # lazy: speech_jobs imports heavy TTS modules
    tts = job_summary(used.get("speech_job") or "") or {}
    if row and tts:
        server = row["latency_s"] or 0.0
        voice = tts.get("tts_first_audio_s") or 0.0
        tts["phone_and_network_s"] = round(body.first_word_s - server - voice, 2)
        used["latency"] = tts
        await memory.store.run(memory.store._set_frames_used, qa_id, json.dumps(used))
        print(f"[LATENCY] first word {body.first_word_s:.1f} s = answer {server:.1f} s + voice "
              f"{voice:.1f} s ({tts['tts_provider']}, tried {tts['tts_attempts']}) + phone/network "
              f"{tts['phone_and_network_s']:.1f} s", flush=True)
    return {"ok": True}


def _collage(paths: list[str], tile: int = 448) -> bytes:
    """Up to three remembered frames side by side, numbered: one image for the model."""
    images = []
    for path in paths:
        with Image.open(path) as im:
            im = im.convert("RGB")
            im.thumbnail((tile, tile))
            images.append(im.copy())
    height = max(im.height for im in images)
    out = Image.new("RGB", (sum(im.width for im in images) + 8 * (len(images) - 1), height), (0, 0, 0))
    x = 0
    draw = ImageDraw.Draw(out)
    for i, im in enumerate(images, 1):
        out.paste(im, (x, 0))
        draw.rectangle([x, 0, x + 34, 30], fill=(0, 0, 0))
        draw.text((x + 8, 4), str(i), fill=(255, 255, 0), font=_label_font())
        x += im.width + 8
    buffer = io.BytesIO()
    out.save(buffer, format="JPEG", quality=82)
    return buffer.getvalue()


def _label_font():
    try:
        return ImageFont.truetype("arial.ttf", 22)
    except OSError:
        return ImageFont.load_default()


def _describe_age(seconds: float) -> str:
    if seconds < 90:
        return f"{int(seconds)} seconds ago"
    return f"about {round(seconds / 60)} minutes ago"


@router.post("/ask")
async def ask(
    question: str = Form(""),
    question_language: str = Form(""),
    speak: bool = Form(False),
    question_audio: UploadFile | None = File(None),
    device_id: str = Form(""),
    recording_info: str = Form(""),
):
    # Live questions first: no background local analysis starts while a question is
    # answered (it resumes by itself afterwards); see memory.question_priority.
    try:
        info = json.loads(recording_info) if recording_info else {}
        info = info if isinstance(info, dict) else {}
    except ValueError:
        info = {}
    async with memory.question_priority():
        return await _ask(question, question_language, speak, question_audio, device_id, info)


def _reject_recording(device: str, why: str, info: dict, gate: dict | None, vad: dict | None,
                      heard: str = "", provider: str = "") -> HTTPException:
    """A recording with no real question: logged for the phone diagnostics, never answered."""
    speech_gate.STATS["rejected"] = speech_gate.STATS.get("rejected", 0) + 1
    speech_gate.STATS["last_rejected"] = {"why": why, "gate": gate, "vad": vad, "heard": heard[:60]}
    diagnostics.record("ask", "recording_rejected", device, why=why, phone=info, gate=gate, vad=vad,
                       heard=heard[:80], provider=provider)
    print(f"[ASK] recording rejected: {why} | phone {info} | energy {gate} | voice {vad}"
          + (f" | heard {heard[:60]!r} ({provider})" if heard else ""), flush=True)
    return HTTPException(422, "No speech in the recording.")


async def _ask(question: str, question_language: str, speak: bool, question_audio: UploadFile | None,
               device_id: str, info: dict | None = None):
    info = info or {}
    gate_facts: dict | None = None
    vad_facts: dict | None = None
    started = time.perf_counter()
    # The asking phone's own stream and memory (another phone's are never used).
    if device_id.strip():
        device = device_name(device_id)
    else:
        primary = hub.primary()
        device = primary.device if primary else "phone"
    timings: dict[str, float] = {}
    client = _deps.get("client")
    if client is None:
        raise HTTPException(503, "Gemini API key is not configured.")

    question = question.strip()[:500]
    if not question and question_audio is None:
        raise HTTPException(400, "Ask a question first.")

    now = time.time()

    # ---- the recording is read ONCE (Whisper and Gemini share it) ----
    audio_bytes, audio_mime = b"", ""
    if question_audio is not None:
        try:
            audio_mime = (question_audio.content_type or "").split(";")[0].strip().lower()
            audio_bytes = await question_audio.read(MAX_AUDIO_BYTES + 1)
        finally:
            await question_audio.close()
        if not audio_bytes or len(audio_bytes) > MAX_AUDIO_BYTES:
            audio_bytes = b""
        if audio_bytes and not question:
            # Silence never reaches a model: Whisper continues its prompt on silence and
            # Gemini can "hear" a recent question from the conversation history (phone
            # test: questions the user never asked). See speech_gate.py.
            t = time.perf_counter()
            gate = await asyncio.to_thread(speech_gate.analyse, audio_bytes)
            speech_gate.STATS["checked"] = speech_gate.STATS.get("checked", 0) + 1
            gate_facts = gate.as_dict()
            timings["speech_gate"] = round(time.perf_counter() - t, 3)
            # The neural speech detector (Silero, local sidecar) is the judge whenever it
            # is running: energy cannot tell speech from noise (APK #5: room noise / TV
            # became questions) and its level limit dropped a real, quiet question (APK #6,
            # 16:43:18, peak -42 dBFS). The energy check decides alone only without the sidecar.
            t = time.perf_counter()
            vad_facts = await speech_gate.verify_voice(audio_bytes) if gate.reason != "too short" else None
            timings["voice_check"] = round(time.perf_counter() - t, 3)
            timings["voice_ms"] = vad_facts.get("speech_ms") if vad_facts else "unavailable"
            if vad_facts is None:
                if not gate.speech:
                    raise _reject_recording(device, f"energy: {gate.reason}", info, gate_facts, None)
            elif gate.peak_db < speech_gate.DIGITAL_SILENCE_DB:
                raise _reject_recording(device, f"energy: digital silence (peak {gate.peak_db:.0f} dBFS)",
                                        info, gate_facts, vad_facts)
            elif vad_facts.get("speech_ms", 0) < speech_gate.VAD_MIN_SPEECH_MS:
                raise _reject_recording(device, f"no human voice ({vad_facts.get('speech_ms')} ms of speech)",
                                        info, gate_facts, vad_facts)
            elif speech_gate.not_a_voice_question(vad_facts):
                # Fragments or a faint short voice = background talk (APK #7 + #8: 4 of 5 unasked
                # "questions", 0 of 47 real ones - check_voice_rules_real.py).
                raise _reject_recording(device, speech_gate.not_a_voice_question(vad_facts),
                                        info, gate_facts, vad_facts)
            else:
                # A long recording with a short question in it (hands-free window with room
                # noise / TV around the question): only the voiced part reaches the models.
                trimmed = await asyncio.to_thread(speech_gate.trim_to_speech, audio_bytes, vad_facts)
                if trimmed is not None:
                    audio_bytes, audio_mime = trimmed[0], "audio/wav"
                    timings["trimmed_to_s"] = trimmed[1]

    # ---- in parallel: speech recognition + current view ----
    async def current_view():
        # The newest decoded frame at the moment of the question (not the
        # last 0.5 s memory sample): "now" really means now.
        latest = await asyncio.to_thread(hub.fresh, device)
        if latest and time.time() - latest[1] <= FRESH_FRAME_S:
            timings["view_age"] = round(time.time() - latest[1], 2)
            return await asyncio.to_thread(_jpeg, latest[0], 1024)
        return None

    # Spoken question: Gemini hears the audio itself, so Whisper and the
    # embedding search are NOT on the critical path (measured ~1.5 s).
    fast = bool(audio_bytes) and not question

    async def transcribe():
        if question or not audio_bytes or fast:
            return None
        t0 = time.perf_counter()
        try:
            return await whisper_service.transcribe_bytes(audio_bytes, audio_mime)
        finally:
            timings["asr"] = round(time.perf_counter() - t0, 3)

    current, heard = await asyncio.gather(current_view(), transcribe())
    if heard:
        question = heard["transcript"][:500]
        question_language = heard.get("detected_language") or question_language

    # ---- memory ----
    t = time.perf_counter()
    if fast:
        memory_frames, retrieval, index_lines, index_frames = await fast_memory(now, device)
    else:
        memory_frames, retrieval = await retrieve(question, now, device)
        index_lines, index_frames = [], []
    # Book-page memory: this phone's pages read aloud in the retention window, COMPLETE. A typed /
    # transcribed question ranks them with the keyword index first; a spoken one (no transcript yet)
    # gets them newest first and the model picks the page from what the user says (rule 14).
    read_pages = await memory.read_pages(device, now - RETENTION_INDEX_S, None if fast else question)
    pages_block, page_frames = read_pages_block(read_pages, now)
    timings["retrieval"] = round(time.perf_counter() - t, 3)
    if index_lines and os.environ.get("WV_DEBUG_ASK") == "1":
        print("[ASK] memory index:\n" + "\n".join(index_lines), flush=True)

    if current is None and not memory_frames:
        raise HTTPException(409, "No live camera view and nothing in memory yet. Start streaming first.")

    gemini_mime = _deps["audio_types"].get(audio_mime) if audio_bytes else None
    audio_part = types.Part.from_bytes(data=audio_bytes, mime_type=gemini_mime) if gemini_mime else None

    hint = _deps["language_hints"].get((question_language or "").strip().lower())
    weak = speech_gate.weak_voice(vad_facts) if audio_part is not None else ""
    contents: list = []
    if audio_part is not None:
        contents += [audio_part, question_audio_instruction(weak, question, hint)]
    else:
        contents.append((f"[Speech recognition: the user spoke {hint}.]\n" if hint else "") +
                        f"Question: {question}")

    # APK #7: a faint background voice was "heard" as the SAME question as an earlier turn
    # ("شو في قدامي عالبطاطا" twice), and a repeated "what was in front of me before?" got the
    # previous answer word for word. A weak recording gets no history to copy from.
    context = "" if weak else conversation_context(device, now)
    if context:
        contents.append(context)
    timings["weak_voice"] = weak or None
    if current is not None:
        contents += ["CURRENT VIEW (what the camera sees right now; use it for every question about "
                     "the present):", types.Part.from_bytes(data=current, mime_type="image/jpeg")]
    images = 0
    for i, f in enumerate(memory_frames, 1):
        facts = f"seen {_describe_age(now - f['captured_at'])}"
        if f.get("caption"):
            facts += f"; scene: {f['caption']}"
        if f["text"]:
            facts += f"; text recorded: {f['text']!r}"
        if f["objects"]:
            facts += f"; objects: {', '.join(f['objects'][:8])}"
        row = await memory.store.run(memory.store._frame, f["id"]) if f.get("image") else None
        if row is not None and Path(row["path"]).is_file():
            data = await asyncio.to_thread(lambda p=row["path"]: _jpeg(Image.open(p), 640))
            contents += [f"MEMORY {i} ({facts}):", types.Part.from_bytes(data=data, mime_type="image/jpeg")]
            images += 1
        else:
            contents.append(f"MEMORY {i} ({facts}) [recorded description only, image not attached]")
    if index_lines:
        contents.append(
            "MEMORY INDEX (every scene remembered in the last 30 minutes, newest first, "
            "labelled S1, S2, ...; use it to find what the user asks about, say when it was "
            "seen, and list the labels you used in 'used'):\n"
            + "\n".join(index_lines))
        contents.append(
            "Before answering: find the exact thing the user asked about. If it is not in "
            "the CURRENT VIEW but appears in MEMORY or the MEMORY INDEX, say it is not in "
            "view now and when it was seen. Never answer with a different object.")
    if pages_block:
        contents.append(pages_block)
    timings["images"] = images + (1 if current is not None else 0)
    timings["read_pages"] = len(page_frames)

    generation_config = types.GenerateContentConfig(
        system_instruction=(_deps["system_instruction"] + ASSISTANT_RULES + reading.READING_RULES
                            + reading.FULL_READING_RULES + reading.PAGE_MEMORY_RULES),
        temperature=0.2,
        # A full page can be long (and thinking tokens count against this cap): room for it.
        max_output_tokens=max(config.VISION_MAX_OUTPUT_TOKENS, config.READING_MAX_OUTPUT_TOKENS),
        response_mime_type="application/json",
        response_schema=AssistantAnswer,
        thinking_config=types.ThinkingConfig(thinking_level=config.VISION_THINKING_LEVEL),
    )

    primary = vision.chain()[0]

    async def one_request():
        # vision.generate: model chain + daily quota books; an overloaded,
        # exhausted or slow model hands over to the next one at once.
        response, model = await vision.generate(client, contents, generation_config, "user",
                                                config.VISION_ATTEMPT_TIMEOUT, models=[primary])
        timings["model"] = model
        return response

    # A backup request doubles quota use: only while the day is far from its limit.
    hedge_after = (config.VISION_HEDGE_AFTER_SECONDS
                   if budget.remaining_today(primary) > quota.daily_limit(primary) // 2 else 0)

    timings["before_model"] = round(time.perf_counter() - started, 3)
    t = time.perf_counter()
    fallback_used = False
    try:
        if budget.exhausted(primary):
            raise vision.NoCloudVision(f"{primary} daily quota used up")
        if probably_offline():
            # Known offline (connectivity probe / repeated network errors): do not spend
            # seconds on a cloud request that cannot succeed; the local model answers.
            raise vision.NoCloudVision("offline: cloud skipped")
        async with budget.user_request():          # pauses background analysis
            response, _ = await asyncio.wait_for(
                hedged(one_request, hedge_after), config.VISION_TIMEOUT_SECONDS)
        result = AssistantAnswer.model_validate_json(response.text or "")
        timings["gemini"] = round(time.perf_counter() - t, 3)
        copied = copies_previous_answer(result, device, now) if context else ""
        if copied:
            # APK #7 19:02:35 / APK #8 21:18:56: "what was in front of me before?" answered with
            # the previous answer almost word for word (history copy). A prompt sentence did not
            # prevent it; the answer is rejected and the question asked ONCE more WITHOUT history.
            timings["history_copy"] = copied
            retry_contents = [c for c in contents if c is not context]
            async with budget.user_request():
                response, _ = await asyncio.wait_for(
                    vision.generate(client, retry_contents, generation_config, "user",
                                    config.VISION_ATTEMPT_TIMEOUT, models=[primary]),
                    config.VISION_TIMEOUT_SECONDS)
            result = AssistantAnswer.model_validate_json(response.text or "")
            timings["gemini_no_history"] = round(time.perf_counter() - t, 3)
    except (vision.NoCloudVision, asyncio.TimeoutError, errors.APIError, ValueError) as error:
        # The main model cannot answer (quota, overload, timeout, bad reply):
        # Groq -> other Gemini models -> local model -> spoken explanation.
        print(f"[ASK] {primary} unavailable ({type(error).__name__}: {str(error)[:80]}); using fallback",
              flush=True)
        timings["primary_failed"] = round(time.perf_counter() - t, 3)
        fallback_used = True
        result = await _fallback_answer(
            client=client, device=device, now=now, audio_bytes=audio_bytes, audio_mime=audio_mime,
            question=question, question_language=question_language, current=current,
            memory_frames=memory_frames, index_lines=index_lines,
            contents=contents[2:] if audio_part is not None else contents[1:],      # images + memory only
            generation_config=generation_config, timings=timings)
        if result.question_heard:
            question = result.question_heard

    # Gemini heard no question in the audio: never answer a question nobody asked. Decided BEFORE
    # the language correction (APK #12 phase C, 18:33:08: "أهلاً هلا" -> correct NO_SPEECH with
    # answer_language "und" -> "language mismatch" -> "give the same answer again in Lebanese" ->
    # an invented answer was spoken). A rejected utterance never reaches the correction.
    if audio_part is not None and fast and not fallback_used and (
            result.answer.strip().upper().strip(".") == "NO_SPEECH" or not (result.question_heard or "").strip()):
        speech_gate.STATS["rejected_by_model"] = speech_gate.STATS.get("rejected_by_model", 0) + 1
        print(f"[ASK] model heard no question in the audio (answer {result.answer[:40]!r}): rejected", flush=True)
        raise HTTPException(422, "No question was heard in the recording.")

    # ---- the answer must be in the language the user spoke ----
    language_stats["answers"] += 1
    reading_request = reading.is_reading_request(result.question_heard or question)
    if not fallback_used and not reading_request and language_mismatch(
            result.spoken_language, result.answer_language, result.answer):
        # (never for a literal reading: an English page read for a Lebanese question must stay
        # English - "correcting" it would translate the page)
        language_stats["mismatches"] += 1
        names = {"en": "English", "fr": "French", "ar": "formal Modern Standard Arabic",
                 "ar-LB": "Lebanese Arabic"}
        wanted = names.get(result.spoken_language, result.spoken_language)
        print(f"[ASK] language mismatch: spoken {result.spoken_language}, answer "
              f"{result.answer_language}: {result.answer[:60]!r} -> asking again in {wanted}", flush=True)
        contents.append(
            f"CORRECTION: the user spoke {wanted}. Your answer was in another language. "
            f"Give the same answer again ONLY in {wanted} (quote sign text exactly as written).")
        t2 = time.perf_counter()
        try:
            async with budget.user_request():
                retry, _ = await asyncio.wait_for(hedged(one_request, 0), config.VISION_TIMEOUT_SECONDS)
            fixed = AssistantAnswer.model_validate_json(retry.text or "")
            if not language_mismatch(result.spoken_language, fixed.answer_language, fixed.answer):
                result = fixed.model_copy(update={"question_heard": result.question_heard or fixed.question_heard,
                                                  "spoken_language": result.spoken_language})
                language_stats["corrected"] += 1
        except Exception as error:   # keep the first answer rather than failing
            print(f"[ASK] language correction failed: {type(error).__name__}", flush=True)
        timings["language_fix"] = round(time.perf_counter() - t2, 3)

    if audio_part is not None or audio_bytes:
        # The transcript itself: a Whisper hallucination ("《Bad Guy》") or a copy of a
        # prompt example ("sho fi edeme") is not a question the user asked.
        heard_text = (result.question_heard or "").strip()
        why = speech_gate.not_a_question(heard_text) if heard_text else None
        if why:
            raise _reject_recording(device, f"transcript: {why}", info, gate_facts, vad_facts,
                                    heard_text, str(timings.get("model", "")))
    answer = clean_script(result.answer.strip())
    # The language the user really spoke (decided from the audio itself).
    question_language = result.spoken_language
    # Warnings and later messages use it - but ONLY from a question really understood. APK #7
    # (19:14-19:15): a wrong "French" detection produced a French limitation message, which set
    # the device language, and the next failure (an empty transcript) was explained in French.
    if (result.question_heard or "").strip() and timings.get("model") not in ("none", None) \
            and not timings.get("local_rejected"):
        memory.device_language[device] = result.spoken_language
    if fast and result.question_heard:
        question = result.question_heard.strip()[:500]     # Gemini's transcript of the audio
    speech = None
    speech_job_id = None
    # The voice speaks the language of the TEXT for a reading (APK #5: English page read with
    # the Lebanese voice because the answer was labelled ar-LB).
    speech_lang = reading.speech_language(answer, result.answer_language, reading_request)
    timings["speech_language"] = speech_lang
    if speak and answer:
        job = _deps["create_speech_job"](answer, speech_lang, config.LIVE_TTS_SWITCH_AFTER)
        memory.answer_jobs[device] = job                   # warnings wait while it plays (memory_alerts)
        speech = _deps["job_urls"](job)
        speech_job_id = job.id

    timings["total"] = round(time.perf_counter() - started, 3)
    if audio_bytes:
        diagnostics.record("ask", "recording_accepted", device, phone=info, gate=gate_facts, vad=vad_facts,
                           heard=(result.question_heard or "")[:80], model=str(timings.get("model", "")),
                           fallback=fallback_used, total_s=timings["total"])
    frames_used = [{"id": f["id"], "age_s": round(now - f["captured_at"], 1), "why": f["why"]}
                   for f in memory_frames]
    evidence_frames = _evidence_frames(result.used, memory_frames, index_frames, now, page_frames)

    # Book-page memory: a COMPLETE, clearly readable reading of the CURRENT view becomes its own page
    # record with the whole text (no length limit). A failure here never fails the answer.
    page_stored = None
    if page_to_store(result, reading_request, current is not None, fallback_used):
        try:
            page_stored = await memory.store_read_page(device, current, answer, result.answer_language, now)
        except Exception as error:  # noqa: BLE001
            print(f"[ASK] read page not stored: {type(error).__name__}: {error}", flush=True)
    timings["page_stored"] = page_stored
    # The conversation keeps 300 characters per answer: for a stored page only a pointer, so a later
    # question never sees a cut copy of the page as if it were the text.
    remember_turn(device, question, PAGE_TURN_NOTE if page_stored else answer, now)
    qa_id = uuid.uuid4().hex
    await memory.record_qa({
        "id": qa_id, "device": device, "asked_at": now, "question": question,
        "question_heard": (result.question_heard or "").strip() if audio_part is not None else "",
        "answer": answer, "answer_language": result.answer_language,
        "frames_used": json.dumps({"current": current is not None, "memory": frames_used, "used": result.used,
                                   "evidence": evidence_frames, "model": timings.get("model"),
                                   "speech_job": speech_job_id,
                                   "timings": {k: v for k, v in timings.items() if k != "model"}}),
        "evidence": result.evidence, "latency_s": timings["total"], "mode": "live"})

    print(f"[ASK] evidence={result.evidence} current={current is not None} memory={len(memory_frames)} "
          f"({retrieval}) timings={timings}", flush=True)

    return {
        "answer": answer,
        "answer_language": result.answer_language,
        "question_received": question,
        "question_language": question_language,
        "question_heard": (result.question_heard or "").strip() if audio_part is not None else "",
        # APK #6: "Evidence strong" was shown on a missed person, a wrong count and nonsense:
        # it is the model's OWN rating (or, offline, only "an image was available"). The phone
        # now shows what the answer was BASED ON, and nothing is presented as verified.
        "basis": _basis(result.used, evidence_frames, str(timings.get("model", "")), current is not None),
        "memory_used": len(evidence_frames),
        "evidence": result.evidence,
        "used": result.used,
        "current_view": current is not None,
        "memory_frames": frames_used,
        "evidence_frames": evidence_frames,
        "qa_id": qa_id,
        "device": device,
        "retrieval": retrieval,
        "source": "gemini",
        "model": timings.get("model", config.VISION_MODEL),
        "timings": timings,
        "speech": speech,
    }
