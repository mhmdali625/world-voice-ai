"""
Local (offline) AI: the last answer provider, used when no cloud model can
answer (no internet, every quota used up). Two local processes, started by
start_local_ai.ps1 and kept LOADED:

  * llama-server (llama.cpp, CPU) with Qwen3.5 + its vision projector
      -> vision-language answers and, if validated, background frame analysis;
  * local_sidecar.py -> faster-whisper (speech to text) and Piper (speech).

    WV_LOCAL_VLM_URL     = http://127.0.0.1:8091   (empty = off)
    WV_LOCAL_SIDECAR_URL = http://127.0.0.1:8092   (empty = off)
    WV_LOCAL_BACKGROUND  = 0 | 1   use the local model for background analysis
                                    when Gemini cannot (only if validated)

Nothing here runs unless those processes answer /health.
"""

import base64
import json
import os
import re
import time

import httpx

VLM_URL = os.getenv("WV_LOCAL_VLM_URL", "http://127.0.0.1:8091").rstrip("/")
SIDECAR_URL = os.getenv("WV_LOCAL_SIDECAR_URL", "http://127.0.0.1:8092").rstrip("/")
# Local-first background analysis (default ON): used whenever the local model runs;
# when it does not, the cloud analyses frames exactly as before.
BACKGROUND = os.getenv("WV_LOCAL_BACKGROUND", "1") == "1"
# Languages the local model answers correctly (bench_local_vlm.py): Qwen3.5-0.8B read English and
# French signs but misread Arabic and answered a Lebanese question in English -> en,fr only.
# An Arabic question offline gets the honest "unavailable" message instead of a wrong answer.
LANGS = {x.strip() for x in os.getenv("WV_LOCAL_LANGS", "en,fr").split(",") if x.strip()}
ANSWER_TIMEOUT_S = float(os.getenv("WV_LOCAL_TIMEOUT", "40"))
# Arabic / Lebanese question while offline: 0.8B cannot answer in Arabic (bench: wrong
# script / nonsense), but it reads and describes well in English. 1 = answer in English and
# say so (spoken by the English offline voice); 0 = the honest "unavailable" message only.
ARABIC_AS_ENGLISH = os.getenv("WV_LOCAL_ARABIC_AS_ENGLISH", "1") == "1"
ANSWER_SIDE = int(os.getenv("WV_LOCAL_ANSWER_SIDE", "768"))     # image side for ordinary questions
ANSWER_MAX_TOKENS = int(os.getenv("WV_LOCAL_ANSWER_TOKENS", "160"))
READ_MAX_TOKENS = int(os.getenv("WV_LOCAL_READ_TOKENS", "700"))   # a full page
READ_SIDE = 1024                                                # reading text: full detail


class LocalUnavailable(RuntimeError):
    """
    The local model cannot answer; `lang` = the language the user really spoke;
    `say` = an honest message for the user (per language) instead of the generic one.
    """

    def __init__(self, message: str, lang: str = "", say: dict | None = None):
        super().__init__(message)
        self.lang = lang
        self.say = say


# Honest offline limitations (APK #6: a 40-s wait ended with "the AI services are busy or have
# reached their daily limit" while the laptop was simply offline).
OFFLINE_NO_GOOD_ANSWER = {
    "en": "Offline, I could not get a reliable description of this view. Please try again, or ask when "
          "the internet is back.",
    "fr": "Hors ligne, je n'ai pas pu obtenir une description fiable de cette vue. Réessayez, ou demandez "
          "quand Internet sera revenu.",
    "ar-LB": "بلا إنترنت ما قدرت إعطيك وصف أكيد لهالمنظر. جرّب مرة تانية، أو اسأل لما يرجع الإنترنت.",
}
OFFLINE_CANNOT_READ = {
    "en": "Offline, I can't read a full page reliably from the live video. Use Photo Mode, or ask again "
          "when the internet is back.",
    "fr": "Hors ligne, je ne peux pas lire une page entière de façon fiable depuis la vidéo. Utilisez le "
          "mode Photo, ou redemandez quand Internet sera revenu.",
    "ar-LB": "بلا إنترنت ما فيني إقرا صفحة كاملة بشكل أكيد من الفيديو. استعمل وضع الصورة، أو اسأل لما يرجع "
             "الإنترنت.",
}
OFFLINE_NOTICE = {"ar-LB": "Offline, I can only answer in English."}
COUNT_OFFLINE = {
    "en": "Offline, I can't determine the exact number.",
    "fr": "Hors ligne, je ne peux pas donner le nombre exact.",
}

# Common Arabic/Lebanese questions -> an English request the small model understands. The Arabic
# text is NOT passed on (APK #6: with the Arabic question inside the request the model answered
# in broken, repetitive Arabic - "a green dog", "planets").
_AR_INTENTS = [
    (re.compile(r"مكتوب|اقرا|اقرأ|إقرأ|قرالي|قريلي|قرا لي|نص|كتابة"), "Read all the text in the image exactly as written."),
    (re.compile(r"كم|قديش|عدد"), "How many of the main items are there?"),
    (re.compile(r"كان في|من شوي|قبل"), "What was in front of me a moment ago?"),
    (re.compile(r"باب|درج|عائق|بمرق|فيني مر|فيني إمشي|طريق"),
     "Is there an obstacle, a door or stairs in front of me? Never say the path is safe."),
    (re.compile(r"لون"), "What colour is the main object in front of me?"),
    (re.compile(r"وين|فين"), "Where is the main object in front of me? Say left, right or ahead."),
]


def _english_request(question: str) -> str:
    for pattern, request in _AR_INTENTS:
        if pattern.search(question):
            return request + " Answer in English."
    return "What is in front of me? Describe the scene. Answer in English."


def _resize(jpeg: bytes, side: int) -> bytes:
    import io

    from PIL import Image
    with Image.open(io.BytesIO(jpeg)) as im:
        if max(im.size) <= side:
            return jpeg
        im = im.convert("RGB")
        im.thumbnail((side, side))
        out = io.BytesIO()
        im.save(out, format="JPEG", quality=85)
        return out.getvalue()

_health: dict[str, tuple[float, bool]] = {}
_http: httpx.AsyncClient | None = None


def _client() -> httpx.AsyncClient:
    """ONE client for the local services. Measured: creating an httpx client costs ~0.9 s on
    this laptop (TLS context), and each offline question created four (~4-5 s lost)."""
    global _http
    if _http is None or _http.is_closed:
        _http = httpx.AsyncClient(timeout=ANSWER_TIMEOUT_S, trust_env=False)   # localhost: no proxy
    return _http


async def available(url: str) -> bool:
    """/health of a local service, cached 10 s."""
    if not url:
        return False
    cached = _health.get(url)
    if cached and time.time() - cached[0] < 10:
        return cached[1]
    try:
        ok = (await _client().get(f"{url}/health", timeout=1.5)).status_code == 200
    except httpx.HTTPError:
        ok = False
    _health[url] = (time.time(), ok)
    return ok


async def transcribe(audio: bytes, language: str | None = None) -> tuple[str, str]:  # noqa: D401
    """Local speech recognition -> (text, language code)."""
    r = await _client().post(f"{SIDECAR_URL}/asr" + (f"?language={language}" if language else ""),
                             content=audio, timeout=30)
    if r.status_code >= 400:
        # APK #5: "local: Server error '500 ...'" with no detail. The sidecar's own error text
        # now reaches the Q&A reasons and the diagnostics.
        raise LocalUnavailable(f"local speech recognition error HTTP {r.status_code}: {r.text[:120]}")
    data = r.json()
    global last_asr_steps
    last_asr_steps = {**(data.get("steps") or {}), "reason": data.get("reason", "")}
    return data["text"], data["language"]


last_asr_steps: dict = {}


async def speak_pcm(text: str, language: str) -> tuple[bytes, int]:
    """Local speech (Piper) -> (16-bit mono PCM, sample rate)."""
    r = await _client().post(f"{SIDECAR_URL}/tts", json={"text": text, "language": language}, timeout=30)
    r.raise_for_status()
    return r.content, int(r.headers.get("X-Sample-Rate", "22050"))


# Phone test APK #5 (offline): answers were one object ("a sofa", "a white vase") and a counting
# question was spoken as raw JSON ({"answer": "10", "evidence": "1. The first book ...). CONFIRMED
# from the Q&A record: the model had to reply in JSON with max_tokens 110; a longer reply was cut
# mid-JSON, json.loads failed and the raw text went to the screen and the voice. The short-answer
# rule + 110 tokens also produced the one-object descriptions. Now: PLAIN TEXT (no JSON for small
# models), a scene rule asking for the main objects and their positions, an honest counting rule,
# realistic token limits, and _plain_answer() so JSON / evidence never reach the user.
LOCAL_RULES = """You are the eyes of a blind person. Look ONLY at the image.
- A general question (what is in front of me, describe, what do you see): answer in one or two
  sentences. FIRST every person, also one partly hidden behind something (where they are, what
  they are doing or holding), then the large
  things (furniture, screens, doors, shelves), then smaller objects, each with where it is (left,
  right, middle, on, under, next to). Up to five things; skip small decorations if space is short.
- A specific question: answer it directly in the first sentence.
- If something is not visible, say so. Never say a path is safe. Never say who a person is.
Answer in plain sentences in the SAME language as the question (English or French).
No JSON, no lists, no headings."""

# Second try after an unusable answer (APK #7: the rules above came back as the answer). Short,
# no rule text for the model to continue; people first (APK #6: a person was missed).
LOCAL_SIMPLE_RULES = "Describe the photo for a blind person in two short sentences. Mention people first."
RETRY_IF_UNDER_S = float(os.getenv("WV_LOCAL_RETRY_IF_UNDER", "18"))   # time used so far

# APK #6: "How many books?" -> "1." and "about 10" for a shelf of 30. The 0.8B model cannot count
# (also measured: bench_offline_models.py). Offline counting questions get NO number: the honest
# limitation + what is there.
LOCAL_COUNT_REQUEST = ("Describe the items the user asks about and where they are, in one or two "
                       "sentences. Do NOT give any number or count.")

LOCAL_READ_RULES = """You read text for a blind person. Copy ALL the words and numbers visible in the
image EXACTLY as written, in reading order (top to bottom), keeping paragraphs, without translating,
correcting, summarising or completing them. Write [unreadable] for any part you cannot read. Never
invent or guess text. If no text is readable, say so and suggest moving the phone closer.
Output only the text itself (no JSON, no comments)."""

# Questions about the PAST use the memory text; questions about NOW use only the freshest image
# (old scene lines made the small model describe the wrong scene).
_PAST = re.compile(r"\b(before|earlier|just now|ago|previous|last time|was there|did you see|avant|tout à "
                   r"l'heure|plus tôt|précédent)\b|من شوي|قبل|كان في|شفت|كنت", re.I)

_JSON_ANSWER = re.compile(r'"answer"\s*:\s*"((?:[^"\\]|\\.)*)', re.S)
_UNCERTAIN = re.compile(r"\b(not sure|unclear|can't tell|cannot tell|may not|might|about \d|pas sûr|environ|"
                        r"peut-être)\b", re.I)
_COUNTING = re.compile(r"\b(how many|count|number of|combien|compte)\b|كم|قديش|عدد", re.I)


def _plain_answer(raw: str, cut: bool) -> str:
    """Model output -> clean sentences for the screen and the voice. Never JSON, never 'evidence'."""
    text = (raw or "").strip()
    if "{" in text or '"answer"' in text:
        m = re.search(r"\{.*\}", text, re.S)
        parsed = None
        if m:
            try:
                parsed = json.loads(m.group(0))
            except ValueError:
                parsed = None
        if isinstance(parsed, dict) and isinstance(parsed.get("answer"), (str, int, float)):
            text = str(parsed["answer"])
        else:
            m = _JSON_ANSWER.search(text)                 # truncated JSON: keep only the answer field
            if m:
                try:
                    text = json.loads('"' + m.group(1).rstrip("\\") + '"')   # keeps accents / Arabic
                except ValueError:
                    text = m.group(1)
            else:
                text = re.sub(r"[{}\[\]\"]", "", text)
    text = re.sub(r"(?is)\bevidence\b.*$", "", text)          # the evidence part is never spoken
    text = re.sub(r"(?im)^\s*(answer|réponse)\s*:\s*", "", text)
    # A rule heading copied from the prompt (measured: "A general question:\n\nA man in ...").
    text = re.sub(r"(?i)^\s*(a\s+)?(general|specific)\s+question\s*:\s*", "", text)
    text = re.sub(r"[*#`]+", "", text)
    text = re.sub(r"\s*\n\s*[-•]\s*", "; ", text)          # list -> one sentence
    text = re.sub(r"[ \t]+", " ", text).strip()
    if cut:                                              # cut by the token limit: end on a full sentence
        end = max(text.rfind(". "), text.rfind("! "), text.rfind("? "), text.rfind("."))
        if end > 20:
            text = text[:end + 1]
    return text.strip(" ;,")


_NUMBER_WORDS = re.compile(r"\b(\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
                           r"twenty|thirty|forty|fifty|dozens?|hundreds?)\b", re.I)


def _drop_numbers(answer: str) -> str:
    """Counting offline: sentences that state a number are dropped (no invented count)."""
    sentences = re.split(r"(?<=[.!?])\s+", answer)
    kept = [s for s in sentences if not _NUMBER_WORDS.search(s)]
    return " ".join(kept).strip()


def _latin_share(text: str) -> float:
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return 0.0
    return sum(1 for c in letters if c.isascii() or "À" <= c <= "ɏ") / len(letters)


def _grams(text: str, n: int = 4) -> set[str]:
    words = re.findall(r"\w+", (text or "").lower())
    return {" ".join(words[i:i + n]) for i in range(len(words) - n + 1)}


def _instruction_texts() -> list[str]:
    """Every instruction text the local model is given (its own words must never be the answer)."""
    return [LOCAL_RULES, LOCAL_SIMPLE_RULES, LOCAL_COUNT_REQUEST, LOCAL_READ_RULES, ANALYSIS_RULES,
            *(request for _, request in _AR_INTENTS), _english_request("")]


# Words that describe HOW to answer (formatting / rules), not what is in an image.
_META = re.compile(r"\b(json|headings?|bullets?|lists?|plain sentences?|one or two sentences|the question|"
                   r"answer (?:it|in|directly)|do not|never say|same language|up to (?:five|\d+) things|"
                   r"skip small|first any person|if something is not visible|no comments|output only)\b", re.I)
_VOWELS = set("aeiouyàâäéèêëîïôöûùü")


def copies_instructions(answer: str, extra: tuple[str, ...] = ()) -> bool:
    """
    APK #7 phone test (19:07): the offline answer WAS the system prompt ("answer in one or two
    sentences. FIRST any person ... No JSON, no lists, no headings."). Not a phrase blacklist:
    the answer is compared with the instruction texts actually sent (shared 4-word sequences),
    and text that talks about answering rules is rejected too.
    """
    a = _grams(answer)
    if a:
        prompt = set().union(*(_grams(t) for t in (*_instruction_texts(), *extra)))
        shared = len(a & prompt)
        if shared >= 6 or (shared >= 3 and shared / len(a) >= 0.15):
            return True
    return len({m.group(0).lower() for m in _META.finditer(answer or "")}) >= 3


def malformed(answer: str, answer_lang: str) -> str:
    """Markup, code, garbled letters: not a spoken description ("" = fine)."""
    text = answer or ""
    if re.search(r"[{}<>|\\]|```|\[/?\w+\]|https?://", text):
        return "malformed (markup or code)"
    chars = [c for c in text if not c.isspace()]
    letters = [c for c in chars if c.isalpha()]
    if chars and len(letters) / len(chars) < 0.7:
        return "malformed (mostly symbols or digits)"
    words = re.findall(r"[^\W\d_]+", text.lower())
    if any(len(w) > 25 for w in words):
        return "garbled (overlong word)"
    if answer_lang in ("en", "fr"):
        long_words = [w for w in words if len(w) >= 4]
        if long_words and sum(1 for w in long_words if not set(w) & _VOWELS) / len(long_words) > 0.2:
            return "garbled (words without vowels)"
    return ""


def check_answer(answer: str, answer_lang: str, question: str, extra_prompts: tuple[str, ...] = ()) -> str:
    """
    Why a local answer must not be shown or spoken ("" = usable). APK #6: Arabic nonsense
    repeated eight times, an answer that only echoed the question. APK #7: the system prompt
    itself shown as the answer.
    """
    text = (answer or "").strip()
    if len(re.findall(r"\w", text)) < 8:
        return "empty or too short"
    if answer_lang in ("en", "fr") and _latin_share(text) < 0.85:
        return f"wrong script for {answer_lang}"
    if copies_instructions(text, extra_prompts):
        return "repeats its instructions"
    problem = malformed(text, answer_lang)
    if problem:
        return problem
    segments = [re.sub(r"\W+", " ", s).strip().lower() for s in re.split(r"[.;!?\n]+", text)]
    segments = [s for s in segments if len(s) > 3]
    if len(segments) >= 3 and len(set(segments)) / len(segments) < 0.7:
        return "repetitive"
    words = re.findall(r"\w+", text.lower())
    grams = [" ".join(words[i:i + 5]) for i in range(max(0, len(words) - 4))]
    if grams and max(grams.count(g) for g in set(grams)) >= 3:
        return "repetitive"
    q = re.sub(r"\W+", " ", question).strip().lower()
    a = re.sub(r"\W+", " ", text).strip().lower()
    if q and (a == q or (len(q) > 15 and q in a and len(a) < len(q) + 15)):
        return "repeats the question"
    return ""


async def ask_vlm_text(system: str, question: str, image: bytes | None, extra_text: str = "",
                       max_tokens: int = 200) -> tuple[str, bool]:
    """Plain-text answer from the local VLM -> (text, cut_by_token_limit)."""
    content: list[dict] = []
    if image is not None:
        content.append({"type": "image_url", "image_url": {"url": _uri(image)}})
    content.append({"type": "text", "text": (extra_text + "\n" if extra_text else "") + question})
    body = {"messages": [{"role": "system", "content": system}, {"role": "user", "content": content}],
            "max_tokens": max_tokens, "temperature": 0.2,
            "chat_template_kwargs": {"enable_thinking": False}}
    r = await _client().post(f"{VLM_URL}/v1/chat/completions", json=body)
    if r.status_code >= 400:
        raise LocalUnavailable(f"local vision model error HTTP {r.status_code}: {r.text[:120]}")
    choice = r.json()["choices"][0]
    return choice["message"]["content"] or "", choice.get("finish_reason") == "length"


def _uri(jpeg: bytes) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(jpeg).decode()


async def ask_vlm(system: str, question: str, image: bytes | None, extra_text: str = "",
                  max_tokens: int = 160) -> dict:
    content: list[dict] = []
    if image is not None:
        content.append({"type": "image_url", "image_url": {"url": _uri(image)}})
    content.append({"type": "text", "text": (extra_text + "\n" if extra_text else "") + question})
    body = {"messages": [{"role": "system", "content": system}, {"role": "user", "content": content}],
            "max_tokens": max_tokens, "temperature": 0.2,
            "chat_template_kwargs": {"enable_thinking": False}}     # Qwen3.5 thinking off: short answers
    r = await _client().post(f"{VLM_URL}/v1/chat/completions", json=body)
    r.raise_for_status()
    raw = r.json()["choices"][0]["message"]["content"]
    m = re.search(r"\{.*\}", raw, re.S)
    try:
        return json.loads(m.group(0)) if m else {"answer": raw.strip()}
    except ValueError:
        return {"answer": raw.strip()}


def make_answer_provider(answer_model):
    """Builds the `local_answer` hook for assistant_service (answer_model = AssistantAnswer)."""

    async def local_answer(*, device, now, audio_bytes, audio_mime, question, lang, current, memory_frames,
                           index_lines, timings):
        from reading import is_reading_request

        t_local = time.perf_counter()
        if not await available(VLM_URL):
            raise LocalUnavailable("local vision model not running", lang)
        if not question and audio_bytes:
            if not await available(SIDECAR_URL):
                raise LocalUnavailable("local speech recognition not running", lang)
            t = time.perf_counter()
            question, heard_lang = await transcribe(audio_bytes)
            timings["local_asr"] = round(time.perf_counter() - t, 3)
            timings["local_asr_steps"] = dict(last_asr_steps)
            lang = {"ar": "ar-LB", "fr": "fr", "en": "en"}.get(heard_lang, lang)
            timings["local_asr_language"] = heard_lang
        if not question.strip():
            raise LocalUnavailable("nothing was understood", lang)
        if current is None:
            raise LocalUnavailable("no live camera view", lang)
        spoken, answer_lang, request = lang, lang, question
        if lang not in LANGS:
            if not (ARABIC_AS_ENGLISH and "en" in LANGS):
                raise LocalUnavailable(f"local model not validated for {lang} (WV_LOCAL_LANGS={sorted(LANGS)})",
                                       lang)
            answer_lang, request = "en", _english_request(question)
            timings["local_note"] = f"{lang} question answered in English (local model not validated for {lang})"
        reading = is_reading_request(question) or request.startswith("Read all the text")
        timings["model"] = "local"
        if reading:
            # APK #6: the 0.8B model echoed the question ("I read everything written on this
            # page word for word.") or ran out the 40-s budget. Live frames are ~352x640 (WebRTC);
            # Windows' built-in OCR is tried (seconds) and its text is used only if it looks
            # like real words; otherwise an honest limitation at once.
            import ocr_local

            t = time.perf_counter()
            text, facts = await ocr_local.read_page(current)
            timings["local_ocr"] = round(time.perf_counter() - t, 3)
            timings["local_ocr_facts"] = facts
            timings["local_total"] = round(time.perf_counter() - t_local, 3)
            if not text:
                raise LocalUnavailable(f"offline reading not reliable ({facts.get('why', '')})", spoken,
                                       say=OFFLINE_CANNOT_READ)
            return answer_model(question_heard=question, spoken_language=spoken, focus="", used=["CURRENT"],
                                answer=text, answer_language=facts.get("language", "en"), evidence="weak")
        past = bool(_PAST.search(question))
        memory_text = ("Earlier (memory, newest first):\n" + "\n".join(index_lines[:6])
                       if index_lines and past else "")
        answer = await describe_image(question, request, answer_lang, spoken, current, memory_text, timings,
                                      t_local)
        # A small offline model is never "strong" evidence: nothing checked its answer (APK #6:
        # "Evidence strong" on a missed person, a wrong count, nonsense Arabic).
        return answer_model(question_heard=question, spoken_language=spoken, focus="", used=["CURRENT"],
                            answer=answer, answer_language=answer_lang, evidence="weak")

    return local_answer


async def describe_image(question: str, request: str, answer_lang: str, spoken: str, jpeg: bytes,
                         memory_text: str, timings: dict, t_start: float) -> str:
    """
    The local model's answer about ONE image (Live view or Photo Mode photo), checked before it
    is shown or spoken. An unusable answer is retried ONCE with a short plain prompt while time
    remains; otherwise LocalUnavailable with an honest message in the user's language.
    """
    counting = bool(_COUNTING.search(question))
    if counting:
        request = LOCAL_COUNT_REQUEST + f" The question: {request}"
    image = _resize(jpeg, ANSWER_SIDE)
    t = time.perf_counter()
    raw, cut = await ask_vlm_text(LOCAL_RULES, request, image, memory_text, max_tokens=ANSWER_MAX_TOKENS)
    timings["local_vlm"] = round(time.perf_counter() - t, 3)
    timings["local_image_side"] = ANSWER_SIDE
    timings["local_memory_text"] = bool(memory_text)
    timings["local_cut"] = cut
    answer = _plain_answer(raw, cut)
    if counting:
        answer = _drop_numbers(answer)
    extra = (request, memory_text) if request != question else (memory_text,)
    problem = check_answer(answer, answer_lang, question, extra) if answer or not counting else ""
    if problem and not counting and time.perf_counter() - t_start < RETRY_IF_UNDER_S:
        # APK #7: the system prompt came back as the answer. One short, plain second try.
        timings["local_first_rejected"] = problem
        simple = "Describe the photo. Answer in French." if answer_lang == "fr" else "Describe the photo."
        t = time.perf_counter()
        raw, cut = await ask_vlm_text(LOCAL_SIMPLE_RULES, simple, image, "", max_tokens=ANSWER_MAX_TOKENS)
        timings["local_vlm_retry"] = round(time.perf_counter() - t, 3)
        answer = _plain_answer(raw, cut)
        problem = check_answer(answer, answer_lang, question, (simple,))
    timings["local_total"] = round(time.perf_counter() - t_start, 3)
    if problem:
        # Never show or speak a broken answer (APK #6 Arabic nonsense, APK #7 the prompt itself).
        timings["local_rejected"] = problem
        raise LocalUnavailable(f"local answer rejected: {problem}", spoken, say=OFFLINE_NO_GOOD_ANSWER)
    if counting:
        answer = (COUNT_OFFLINE.get(answer_lang, COUNT_OFFLINE["en"]) + " " + answer).strip()
    if answer_lang != spoken:
        answer = OFFLINE_NOTICE.get(spoken, OFFLINE_NOTICE["ar-LB"]) + " " + answer
    return answer


def offline_request(question: str, lang: str) -> tuple[str, str]:
    """(answer language, request for the local model): Arabic -> an English request without the
    Arabic text (APK #6); en/fr unchanged."""
    if lang in LANGS:
        return lang, question
    return "en", _english_request(question)


ANALYSIS_RULES = """You index ONE frame from a blind user's phone camera into a visual memory.
Reply ONLY with this JSON (replace the <...> parts):
{"caption": "<one short factual English sentence about the scene>",
 "text": "<every word written in the image, exactly as written, or empty>",
 "objects": ["<object>", "<object>"],
 "hazards": [{"label_en": "<obstacle>", "position": "ahead", "in_path": true}]}
hazards: ONLY obstacles in the walking path (closed door ahead, stairs, object on the floor ahead);
use [] when there is none. Ordinary objects at the side or on a wall are not hazards.
Never identify people. Do not invent text.
"text" is ONLY letters or numbers physically printed or written in the image (a sign, label,
screen, page). Object names are NOT text: a door with nothing written on it has "text": "".
"""

_PLACEHOLDER = re.compile(r"<|>|short english|exactly as written|readable text|nouns|its own script|"
                          r"one short factual|every word written", re.I)


def _clean(value: str) -> str:
    """Drop answers that only repeat the prompt's own instructions."""
    return "" if _PLACEHOLDER.search(value) else value.strip()


_WORD = re.compile(r"[a-z]+")


def _text_not_objects(text: str, caption: str, objects: list[str]) -> str:
    """
    Real phone memory: the small model put object names into "text" ("door", "mirror mirror
    mirror", "laptop sofa terrazzo floor") or copied its caption, so a search for written
    text found them and answers could "read" a word that is not written anywhere. Text made
    ONLY of words already in the objects/caption is dropped - unless it carries a sign of
    real writing (a digit, Arabic script, or an ALL-CAPS word such as EXIT).
    """
    text = text.strip()
    if not text:
        return ""
    if re.search(r"\d|[\u0600-\u06FF]", text) or re.search(r"\b[A-Z]{2,}\b", text):
        return text
    words = set(_WORD.findall(text.lower()))
    known = set(_WORD.findall((caption + " " + " ".join(objects)).lower()))
    if words and words <= known:
        return ""
    if len(words) >= 5 and len(words & known) / len(words) >= 0.6:
        return ""                                   # a description, not copied writing
    return text


async def analyze_frame(jpeg: bytes) -> dict:
    """One frame -> {caption, text, text_languages, objects, hazards} with the local model."""
    if not await available(VLM_URL):
        raise RuntimeError("local vision model not running")
    data = await ask_vlm(ANALYSIS_RULES, "Index this frame.", jpeg, max_tokens=260)
    caption = _clean(str(data.get("caption", "")))[:300]
    objects = ([o for o in (_clean(str(x)) for x in data.get("objects", [])) if o and len(o.split()) <= 3][:10]
               if isinstance(data.get("objects"), list) else [])
    text = _text_not_objects(_clean(str(data.get("text", "")))[:500], caption, objects)
    hazards = []
    for h in data.get("hazards", []) if isinstance(data.get("hazards"), list) else []:
        if isinstance(h, dict) and h.get("label_en"):
            label = str(h["label_en"])
            hazards.append({"label_en": label, "label_fr": label, "label_ar": label, "label_lb": label,
                            "position": h.get("position") if h.get("position") in ("ahead", "left", "right") else "unknown",
                            "in_path": bool(h.get("in_path")), "certain": False})
    return {"caption": caption, "text": text,
            "text_languages": ["ar"] if re.search(r"[\u0600-\u06FF]", text) else ([] if not text else ["en"]),
            "objects": objects, "hazards": hazards}
