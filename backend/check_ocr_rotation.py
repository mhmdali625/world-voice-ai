"""
Offline OCR on a page photographed SIDEWAYS (APK #8: Photo Mode uploads were 1280x960 landscape
without an orientation tag). Windows OCR is run on the page upright, turned 90 and 270 degrees.

Usage: .venv\\Scripts\\python check_ocr_rotation.py
"""
import asyncio
import io
import time

from PIL import Image, ImageDraw, ImageFont

import ocr_local

LINES = ["On that famous night, Benjamin Franklin held a kite",
         "with a metal rod about a foot long placed on top of it.",
         "A key was tied to the end of the string near his hand.",
         "When lightning struck, sparks jumped from the key."]


def page(angle: int) -> bytes:
    im = Image.new("RGB", (1700, 1100), "white")
    d = ImageDraw.Draw(im)
    font = ImageFont.truetype(r"C:\Windows\Fonts\times.ttf", 44)
    for i, line in enumerate(LINES):
        d.text((90, 140 + i * 90), line, fill="black", font=font)
    im = im.rotate(angle, expand=True, fillcolor="white")
    im.thumbnail((1280, 1280))                        # what the phone uploads
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


async def main():
    for angle in (0, 90, 270):
        t = time.perf_counter()
        text, facts = await ocr_local.read_page(page(angle), try_sideways=True)
        ok = bool(text) and "Benjamin Franklin" in text
        print(f"page turned {angle:3d} deg: {'READ' if ok else 'not read'} in {time.perf_counter() - t:.1f} s "
              f"| {facts.get('rotated', '')} {str(text)[:60]!r}")

asyncio.run(main())
