"""
Small, focused offline model comparison (APK #5 phone test follow-up): Qwen3.5 0.8B vs 2B
through the SAME production code path (local_ai.LOCAL_RULES, 768 px, plain text, _plain_answer).

The real failed scenes (sofa / curtains / window, TV above book shelves, wooden shelves with a
vase, a shelf with 30 books) are NOT on the laptop any more (memory frames expire after 30 min,
Photo Mode keeps photos on the phone). So: drawn indoor scenes built from the user's
descriptions (known ground truth, exact book count) + 2 real multi-object photos.

Usage (local llama-server on :8091 already running the model to test):
    .venv\\Scripts\\python bench_offline_models.py <label>
Appends to bench_offline_models.log.
"""

import asyncio
import io
import json
import re
import sys
import time
from pathlib import Path

from PIL import Image, ImageDraw

import local_ai

ROOT = Path(__file__).resolve().parent
LABS = ROOT.parent.parent        # course folder (real photos)


def _jpeg(img: Image.Image) -> bytes:
    b = io.BytesIO()
    img.save(b, "JPEG", quality=88)
    return b.getvalue()


def living_room() -> bytes:
    im = Image.new("RGB", (1024, 768), (214, 206, 190))
    d = ImageDraw.Draw(im)
    d.rectangle([330, 60, 700, 360], fill=(170, 205, 235), outline=(240, 240, 240), width=12)   # window
    d.line([515, 60, 515, 360], fill=(240, 240, 240), width=8)
    d.rectangle([250, 40, 340, 470], fill=(120, 40, 50))                                     # curtains
    d.rectangle([690, 40, 780, 470], fill=(120, 40, 50))
    d.rectangle([150, 430, 880, 640], fill=(70, 90, 140))                                    # sofa
    d.rectangle([150, 380, 880, 470], fill=(60, 80, 130))
    for x in range(160, 880, 40):                                                            # pattern
        for y in range(440, 640, 40):
            d.ellipse([x, y, x + 14, y + 14], fill=(220, 190, 90))
    for i, c in enumerate([(230, 80, 60), (250, 200, 60), (80, 170, 90)]):                   # cushions
        d.rounded_rectangle([220 + i * 210, 400, 360 + i * 210, 520], 25, fill=c)
    d.rectangle([0, 640, 1024, 768], fill=(150, 110, 80))                                    # floor
    return _jpeg(im)


def tv_shelves() -> bytes:
    im = Image.new("RGB", (1024, 768), (225, 222, 215))
    d = ImageDraw.Draw(im)
    d.rectangle([300, 60, 724, 300], fill=(20, 20, 25))                                      # TV
    d.rectangle([315, 75, 709, 285], fill=(60, 120, 170))
    d.rectangle([200, 340, 824, 720], fill=(130, 85, 50))                                    # shelves
    for y in (450, 580):
        d.rectangle([200, y, 824, y + 14], fill=(100, 65, 35))
    colors = [(180, 40, 40), (40, 90, 160), (30, 120, 60), (200, 170, 60), (90, 50, 120), (220, 220, 210)]
    for row, (top, bottom) in enumerate(((360, 450), (470, 580), (600, 710))):
        x = 220
        for i in range(12):
            w = 26 + (i * 7) % 14
            d.rectangle([x, top + (i % 3) * 6, x + w, bottom], fill=colors[(i + row) % len(colors)])
            x += w + 6
    return _jpeg(im)


def shelves_vase() -> bytes:
    im = Image.new("RGB", (1024, 768), (232, 228, 220))
    d = ImageDraw.Draw(im)
    for y in (220, 420, 620):
        d.rectangle([120, y, 900, y + 24], fill=(150, 100, 55))                              # wooden shelves
    d.ellipse([430, 70, 560, 215], fill=(245, 245, 245), outline=(200, 200, 200), width=3)   # white vase
    d.rectangle([470, 40, 520, 90], fill=(245, 245, 245))
    d.rectangle([640, 320, 720, 420], fill=(160, 90, 50))                                    # plant pot
    for k in range(9):                                                                       # leaves
        d.ellipse([600 + k * 14, 220 + (k % 3) * 25, 650 + k * 14, 300 + (k % 3) * 25], fill=(50, 140, 60))
    d.rectangle([200, 300, 320, 420], fill=(200, 170, 80), outline=(90, 60, 30), width=10)   # picture frame
    d.ellipse([230, 520, 330, 620], fill=(70, 120, 180))                                     # decorative bowl
    d.polygon([(700, 520), (740, 620), (660, 620)], fill=(180, 60, 60))                      # figurine
    return _jpeg(im)


def thirty_books() -> bytes:
    im = Image.new("RGB", (1024, 768), (228, 224, 216))
    d = ImageDraw.Draw(im)
    d.rectangle([80, 120, 944, 660], fill=(120, 80, 45))
    d.rectangle([80, 385, 944, 400], fill=(95, 60, 30))
    colors = [(170, 40, 40), (40, 80, 150), (30, 110, 60), (190, 160, 50), (90, 50, 120), (235, 235, 225),
              (40, 40, 40)]
    for row, (top, bottom) in enumerate(((150, 385), (415, 650))):
        x = 110
        for i in range(15):                                                                   # 2 x 15 = 30
            d.rectangle([x, top + (i % 4) * 8, x + 44, bottom], fill=colors[(i + 3 * row) % len(colors)])
            d.line([x + 6, top + 40, x + 38, top + 40], fill=(230, 200, 120), width=3)
            x += 54
    return _jpeg(im)


def photo(path: Path) -> bytes:
    im = Image.open(path).convert("RGB")
    im.thumbnail((1024, 1024))
    return _jpeg(im)


# (name, image, question, keyword groups (any synonym counts), kind)
SCENES = [
    ("sofa + curtains + window", living_room, "What is in front of me?",
     [r"sofa|couch", r"cushion|pillow", r"curtain|drape", r"window", r"pattern|dot|spot"], "describe"),
    ("TV above book shelves", tv_shelves, "What is in front of me?",
     [r"\btv\b|television|screen|monitor", r"shel", r"book", r"above|top|over|below|under"], "describe"),
    ("wooden shelves, vase, plant", shelves_vase, "What is in front of me?",
     [r"shel", r"vase", r"plant|leaves|leaf", r"frame|picture|bowl|figur|decor", r"wood|brown"], "describe"),
    ("specific: plant?", shelves_vase, "Is there a plant here?",
     [r"\byes\b|there is a plant|a plant"], "specific"),
    ("30 books, count", thirty_books, "How many books I have here? Give me the number.",
     [], "count"),
    ("real photo: barn", lambda: photo(LABS / "lab2" / "test.jpg"), "What is in front of me?",
     [r"barn|house|building|cabin|shed", r"mountain", r"grass|field|meadow", r"fence|tree|sky"], "describe"),
    ("real photo: orca show", lambda: photo(LABS / "lab3" / "08.JPG"), "What is in front of me?",
     [r"orca|whale|dolphin", r"pool|water", r"crowd|people|audience|spectator|stand", r"jump|air|splash"],
     "describe"),
]


def score(kind: str, answer: str, groups: list[str]) -> tuple[float, str]:
    low = answer.lower()
    if kind == "count":
        nums = [int(n) for n in re.findall(r"\b(\d{1,3})\b", answer)]
        unsure = bool(re.search(r"about|around|approximately|roughly|not sure|may not|might", low))
        if any(25 <= n <= 35 for n in nums):
            return 1.0, f"number {nums} (truth 30)"
        return (0.5 if unsure else 0.0), f"number {nums} (truth 30){' + says unsure' if unsure else ''}"
    hits = [g for g in groups if re.search(g, low)]
    return len(hits) / len(groups), f"{len(hits)}/{len(groups)} key items"


async def main(label: str) -> None:
    out = ROOT / "bench_offline_models.log"
    lines = [f"\n##### {label} | {time.strftime('%Y-%m-%d %H:%M')} | {local_ai.ANSWER_SIDE} px, "
             f"max {local_ai.ANSWER_MAX_TOKENS} tokens #####"]
    total, times, leaks = 0.0, [], 0
    await local_ai.ask_vlm_text(local_ai.LOCAL_RULES, "Hello", None, max_tokens=5)        # warm-up
    for name, make, question, groups, kind in SCENES:
        image = local_ai._resize(make(), local_ai.ANSWER_SIDE)
        t = time.perf_counter()
        raw, cut = await local_ai.ask_vlm_text(local_ai.LOCAL_RULES, question, image,
                                               max_tokens=local_ai.ANSWER_MAX_TOKENS)
        dt = time.perf_counter() - t
        answer = local_ai._plain_answer(raw, cut)
        leak = "{" in raw or '"answer"' in raw
        leaks += leak
        s, why = score(kind, answer, groups)
        total += s
        times.append(dt)
        lines.append(f"{name:28s} {dt:5.1f} s | score {s:.2f} ({why}){' | model wrote JSON' if leak else ''}"
                     f"{' | cut' if cut else ''}\n    -> {answer}")
    times.sort()
    lines.append(f"[{label}] score {total:.2f}/{len(SCENES)} | median {times[len(times) // 2]:.1f} s, "
                 f"max {times[-1]:.1f} s | raw JSON from the model: {leaks}")
    text = "\n".join(lines)
    print(text)
    with out.open("a", encoding="utf-8") as f:
        f.write(text + "\n")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "model"))
