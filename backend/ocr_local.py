"""
Offline printed-text reading with the OCR engine built into Windows (Windows.Media.Ocr,
English + Arabic installed on this laptop): no download, no new Python package.

APK #6 phone test, offline "read everything on this page": the 0.8B vision model echoed the
question or ran out the 40-s budget, and the user then heard "the AI services are busy or have
reached their daily limit". Live frames are only ~352x640 (WebRTC scales the camera down), so
even this OCR garbles a full page photographed from a distance (measured on a stored frame of
that test: ~50% of the words wrong). The text is therefore used ONLY when it looks like real
words; otherwise the caller says honestly that offline full-page reading does not work here.
Reading takes ~2 s (PowerShell start + OCR), so the user never waits 40 s for nothing.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

SCRIPT = Path(__file__).with_name("ocr_windows.ps1")
POWERSHELL = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
TIMEOUT_S = 10.0
MIN_WORDS = 6
MIN_CLEAN_SHARE = 0.85
LANGS = ("en-US", "ar-SA")

_EN_WORD = re.compile(r"^[\"'(“‘]*([A-Za-z][A-Za-z'’\-]*|\d[\d.,:/\-]*)[.,;:!?\"'”’)]*$")
_AR_WORD = re.compile(r"^[\"'(«]*[\u0600-\u06FF]+[.,;:!?،؛؟\"')»]*$")


def available() -> bool:
    return os.name == "nt" and SCRIPT.is_file() and POWERSHELL.is_file()


def _prepare(jpeg: bytes, scale: float = 2.0, angle: int = 0) -> bytes:
    """Grayscale, contrast, upscaled so small print has enough pixels for the OCR; turned by `angle`."""
    from PIL import Image, ImageFilter

    with Image.open(io.BytesIO(jpeg)) as im:
        gray = im.convert("L")
        if angle:
            gray = gray.rotate(angle, expand=True, fillcolor=255)
        scale = scale if max(gray.size) < 1600 else scale / 2
        if scale != 1.0:
            gray = gray.resize((int(gray.width * scale), int(gray.height * scale)), Image.LANCZOS)
        # No autocontrast: measured, it washes thin print out on a white page (16 -> 9 words read).
        if scale > 1.0:
            gray = gray.filter(ImageFilter.UnsharpMask(radius=2, percent=120, threshold=2))
        out = io.BytesIO()
        gray.save(out, format="PNG")
        return out.getvalue()


def _run(path: str, lang: str) -> dict:
    r = subprocess.run([str(POWERSHELL), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(SCRIPT),
                        path, lang], capture_output=True, text=True, encoding="utf-8", timeout=TIMEOUT_S)
    if r.returncode != 0 or not r.stdout.strip():
        raise RuntimeError((r.stderr or "no output").strip()[:160])
    data = json.loads(r.stdout)
    lines = data.get("lines") or []
    data["lines"] = lines if isinstance(lines, list) else [lines]
    return data


def paragraphs(lines: list[dict]) -> str:
    """OCR lines (with positions) -> text with paragraph breaks at larger vertical gaps."""
    if not lines:
        return ""
    lines = sorted(lines, key=lambda l: (l["y"], l["x"]))
    heights = sorted(max(1, l["h"]) for l in lines)
    typical = heights[len(heights) // 2]
    # Line pitch (top to top) is steadier than box heights (ascenders/descenders vary).
    pitches = sorted(b["y"] - a["y"] for a, b in zip(lines, lines[1:]) if b["y"] > a["y"])
    pitch = pitches[len(pitches) // 2] if pitches else typical * 1.5
    out, current = [], [lines[0]["text"]]
    for prev, line in zip(lines, lines[1:]):
        indent = line["x"] - prev["x"] > 1.5 * typical
        if line["y"] - prev["y"] > 1.45 * pitch or indent:
            out.append(" ".join(current))
            current = []
        current.append(line["text"])
    out.append(" ".join(current))
    return "\n\n".join(p.strip() for p in out if p.strip())


def quality(text: str, lang: str) -> tuple[int, float]:
    words = text.split()
    pattern = _AR_WORD if lang.startswith("ar") else _EN_WORD
    clean = sum(1 for w in words if pattern.match(w))
    return len(words), (clean / len(words) if words else 0.0)


def agreement(a: str, b: str) -> float:
    """Share of words two readings have in common. Real text reads the same at two scales;
    garbled text (too small / blurred) changes (measured on the APK #6 page frame: ~0.5)."""
    from collections import Counter

    wa = Counter(re.sub(r"[^\w]", "", w).lower() for w in a.split())
    wb = Counter(re.sub(r"[^\w]", "", w).lower() for w in b.split())
    wa.pop("", None)
    wb.pop("", None)
    if not wa or not wb:
        return 0.0
    return sum((wa & wb).values()) / max(sum(wa.values()), sum(wb.values()))


MIN_AGREEMENT = 0.8


def _read_sync(jpeg: bytes, angle: int = 0) -> tuple[str | None, dict]:
    facts: dict = {}
    if not available():
        return None, {"why": "Windows OCR not available"}
    paths = []
    try:
        for scale in (2.0, 3.0):
            fd, path = tempfile.mkstemp(suffix=".png", prefix="wv-ocr-")
            paths.append(path)
            with os.fdopen(fd, "wb") as f:
                f.write(_prepare(jpeg, scale, angle))
        best = None
        for lang in LANGS:
            try:
                data = _run(paths[0], lang)
            except Exception as error:  # noqa: BLE001
                facts[lang] = f"error: {str(error)[:80]}"
                continue
            text = paragraphs(data["lines"])
            n, share = quality(text, lang)
            facts[lang] = {"words": n, "clean": round(share, 2)}
            if n < MIN_WORDS or share < MIN_CLEAN_SHARE:
                continue
            try:
                second = paragraphs(_run(paths[1], lang)["lines"])
            except Exception:  # noqa: BLE001
                second = ""
            agree = agreement(text, second)
            facts[lang]["agree"] = round(agree, 2)
            if agree >= MIN_AGREEMENT and (best is None or n > best[1]):
                best = (text, n, lang)
            if best is not None:
                break                     # a clean English page: no Arabic pass
    finally:
        for path in paths:
            try:
                os.remove(path)           # the images are never kept
            except OSError:
                pass
    if best is None:
        facts["why"] = "text not readable enough (blurred or too small in the live video)"
        return None, facts
    facts["language"] = "ar-LB" if best[2].startswith("ar") else "en"
    return best[0], facts


async def read_page(jpeg: bytes | None, try_sideways: bool = False) -> tuple[str | None, dict]:
    """`try_sideways` (Photo Mode): a page photographed sideways is read too. Measured
    (check_ocr_rotation.py): Windows OCR reads an upright page but NOTHING of the same page turned
    90 or 270 degrees; APK #8 uploads were 1280x960 landscape without an orientation tag."""
    if not jpeg:
        return None, {"why": "no camera view"}
    text, facts = await asyncio.to_thread(_read_sync, jpeg)
    if text or not try_sideways or not available():
        return text, facts
    for angle in (90, 270):
        text, turned = await asyncio.to_thread(_read_sync, jpeg, angle)
        if text:
            turned["rotated"] = angle
            return text, turned
    return None, facts
