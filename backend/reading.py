"""
Reading requests: describe vs. READ literally (Live Assistant and Photo Mode).

Phone test (APK #4, Photo Mode):
  A. the beginning of Surah Az-Zumar (after Surah Sad) -> "the end of Al-Baqarah and the
     beginning of Al-Imran";
  B. a handwritten multiplication table of 6, "read it literally" -> "the table of 7",
     and a description of the page instead of a reading.
Both look like the model RECOGNISING a familiar kind of text and answering from what it
knows (a famous passage, the usual table) instead of copying what is visible. Two causes
in our request (confirmed in code; their share of the errors is a hypothesis until the
phone retest):
  - nothing told the model that a reading request means a literal transcription, never an
    identification or a summary;
  - Photo Mode sent the phone's raw JPEG: Android stores the rotation in EXIF, which the
    model may ignore -> a sideways page. Photos are now made upright, kept at high
    resolution for small text, and sent with HIGH media resolution when reading.
"""

from __future__ import annotations

import io
import re

from PIL import Image, ImageOps

# English, French, Arabic (MSA + Lebanese) ways to ask for a reading.
READING_PATTERN = re.compile(
    r"\b(read|reading|written|writing|says?|text|word|words|label|sign|letters?|numbers?|digits?|"
    r"literally|exactly|verbatim|transcribe|spell)\b"
    r"|\b(lis|lire|lisez|écrit|ecrit|texte|étiquette|mot|mots|chiffres?|lettres?|littéralement)\b"
    r"|اقرا|اقرأ|إقرأ|قرالي|قريلي|اقريلي|إقرالي|بتقرالي|بتقريلي|مكتوب|مكتوبة|كتابة|نص|كلمة|كلمات|أرقام|ارقام|رقم|حرف|حرفيا|حرفياً|بالحرف",
    re.IGNORECASE,
)


def is_reading_request(question: str) -> bool:
    return bool(question and READING_PATTERN.search(question))


READING_RULES = """

12. READING TEXT (literal reading is not description)

When the user asks you to READ ("read", "what does it say", "what is written",
"lis", "اقرا", "شو مكتوب", "حرفياً"), the answer IS the visible text itself:
- Copy the words and numbers exactly as they appear, in reading order (right to
  left for Arabic), keeping the original language and script. Do not translate,
  paraphrase, summarise, correct or complete them.
- Never identify a text from memory instead of reading it: for a Qur'an page, a
  prayer, a song, a table, a form or a famous quotation, read what is on the page;
  name a surah, title or source ONLY if that name is itself visibly written.
- Numbers and tables: read every row as written (for example "6 times 1 equals 6,
  6 times 2 equals 12"). Never assume the usual table or fix an apparent mistake.
- Say which parts are unreadable (blurred, cut off, too small, handwritten and
  unclear) instead of guessing them, and if most of it is unreadable ask the user
  to hold the phone closer, steadier or in better light.
- Do not describe the page, paper or layout unless the user asks, or unless the
  text cannot be read at all.
For a description request, describe; quote visible text only when it matters.
"""


def ocr_jpeg(data: bytes, max_side: int = 2048, quality: int = 90) -> bytes:
    """Phone photo -> upright (EXIF applied) RGB JPEG, max_side px: enough for small and
    handwritten text without sending a 12-MP file."""
    with Image.open(io.BytesIO(data)) as im:
        im = ImageOps.exif_transpose(im).convert("RGB")
        if max(im.size) > max_side:
            im.thumbnail((max_side, max_side), Image.LANCZOS)
        out = io.BytesIO()
        im.save(out, format="JPEG", quality=quality)
        return out.getvalue()


# ========================================
# FULL-PAGE READING + DOCUMENT LANGUAGE (phone test APK #5)
# ========================================
#
# A. A Lebanese question "read this English page" -> correct English text, but labelled
#    ar-LB and spoken by the Lebanese voice (English words mispronounced). CONFIRMED in code:
#    the Live schema said answer_language "must equal spoken_language", and the Live language
#    check would even have asked Gemini to redo the answer in Lebanese (= translate the page).
# B. Five paragraphs on the page, only the first one read. CONFIRMED conflicting rules: Live
#    "one to three short spoken sentences"; Photo "read the relevant visible text".
# Now: reading = ALL the text, any length, no introduction; the answer language of a literal
# reading is the language of the TEXT; the voice language is taken from the text itself.

# APK #10 (30 Nov 2026): "Read this text" at a full page -> only its heading; "read ALL of the
# text" -> the whole page (3 of 3). The rule below was triggered by the NOUNS the user said
# (page / document / book / everything), so "read this text", "read it", "what does it say"
# fell back to the short-answer rule and the model picked the largest text. The scope of a
# reading is now decided by the intent (a request to read) and the camera (what is shown).
FULL_READING_RULES = """
13. FULL READING OVERRIDES THE SHORT-ANSWER RULES

- ANY request to read is a full reading, whatever words are used: "read this", "read this
  text", "read it (to me)", "read the page", "read all of it", "what does it say?", "what is
  written here?", "lis-moi ça", "اقرالي", "شو مكتوب". Read ALL the visible text of the thing
  the camera shows (the whole page, sign, label or screen) from the first line to the last:
  every heading, paragraph, list item and caption, in order - not only the title or the
  largest words. There is NO length limit for a reading: the short-answer rules do not
  apply. Never stop after the first paragraph and never summarise the rest.
- Only when the user names ONE PART ("read the title", "the first line", "what does the
  heading say?", "what is the price?") read just that part.
- A question ABOUT the text ("when does it open?", "is this in French?", "what is this
  letter about?") is not a reading request: answer it briefly, quoting what matters.
- Start directly with the text itself (no introduction such as "the page says"). Keep the
  paragraphs: separate them with a new line.
- answer_language for a literal reading = the language of the TEXT you read (an English
  page read for a Lebanese question -> "en"), never the language of the question, unless
  the user asked for a translation. Never translate unless asked.
- If the page is only partly visible, read what is visible and say which part is cut off.
"""

# ========================================
# TEXT READ EARLIER (book-page memory, 1 Dec 2026)
# ========================================
# Phone test (30 Nov, 20:22-20:24): after a full page was read, "what was written on that page?"
# got only its title (memory images are small), then ANOTHER page's text, then "I don't see that page
# now". Pages read aloud are now kept with their COMPLETE text and given to the model as READ PAGES.
PAGE_MEMORY_RULES = """
14. TEXT READ EARLIER (READ PAGES)

You may receive READ PAGES: the COMPLETE text of pages, signs or screens that were read aloud
earlier on this phone, labelled P1, P2, ... with when each was read.
- A question about text read or seen earlier ("what was written on that page?", "read me the
  previous page again", "what did the first page say about clauses?") is answered ONLY from the
  READ PAGES: give the requested text exactly as recorded - the whole page when the whole page is
  asked for (no summary, no length limit, the short-answer rules do not apply), or quote only the
  part asked about. Put the label(s) you used (e.g. "P2") in 'used'.
- Choose the page by what the user says about it (its content, title or subject) and by when it
  was read. If more than one page could be meant and you cannot tell which, ask which one (say
  their first lines) instead of choosing.
- If the page the user means is not among the READ PAGES (or none are given), or it is listed
  without its text, say that you do not have the text of that page and ask the user to show it to
  the camera again. Never fill in its text from another page, from a memory image you cannot read
  clearly, from the conversation, or from general knowledge.
- A page shown in the CURRENT VIEW now is read from the view (rule 13), not from the records.
"""

_FR_WORDS = re.compile(r"\b(le|la|les|des|est|une|et|du|que|pour|avec|dans|sur|pas|qui|au|aux|ce|cette)\b", re.I)
_EN_WORDS = re.compile(r"\b(the|and|is|of|to|in|that|with|for|on|are|was|it|this|be|as|by)\b", re.I)


def text_language(text: str, fallback: str) -> str:
    """Language of a text by its script / common words: 'ar' | 'en' | 'fr' | fallback."""
    arabic = len(re.findall(r"[؀-ۿ]", text or ""))
    latin = len(re.findall(r"[A-Za-zÀ-ÿ]", text or ""))
    if arabic + latin < 12:
        return fallback
    if arabic >= 0.6 * (arabic + latin):
        return fallback if fallback in ("ar", "ar-LB") else "ar"
    if latin >= 0.6 * (arabic + latin):
        fr, en = len(_FR_WORDS.findall(text)), len(_EN_WORDS.findall(text))
        if fr > en:
            return "fr"
        if en > fr:
            return "en"
        return fallback if fallback in ("en", "fr") else "en"
    return fallback


def speech_language(answer: str, answer_language: str, reading_request: bool) -> str:
    """
    Voice language for an answer. A literal reading is spoken in the language of the TEXT;
    any answer whose script contradicts its label (Latin text labelled Arabic, Arabic text
    labelled English/French) is spoken in the language of its text.
    """
    detected = text_language(answer, answer_language)
    if reading_request:
        return detected
    arabic_label = answer_language in ("ar", "ar-LB")
    if arabic_label != (detected in ("ar", "ar-LB")):
        return detected
    return answer_language
