"""
Photo mode (/analyze) falls back to Groq when no Gemini model can answer.
Offline: Gemini and Groq are replaced by stubs (no quota used).

Usage: .venv\\Scripts\\python test_photo_fallback.py
"""

import io
import os
import shutil
import sys
import tempfile

TMP = tempfile.mkdtemp(prefix="wv_photo_test_")        # test photos and memory never touch real storage
os.environ["WV_PHOTO_DIR"] = os.path.join(TMP, "blurred")
os.environ["WV_MEMORY_DIR"] = os.path.join(TMP, "memory")

from fastapi.testclient import TestClient  # noqa: E402
from PIL import Image

import groq_vision
import main
import vision

results = []


def check(ok, name, detail=""):
    results.append(bool(ok))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}  -> {detail}", flush=True)


def photo() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (1600, 1200), (200, 180, 150)).save(buf, format="JPEG")
    return buf.getvalue()


async def no_gemini(*args, **kwargs):
    raise vision.NoCloudVision("all Gemini models busy (test)")


seen = {}


async def fake_groq(question, hint, current, memory_image, memory_text, context):
    seen.update(question=question, hint=hint, size=Image.open(io.BytesIO(current)).size)
    return {"answer": "Il y a un mur beige devant vous.", "answer_language": "fr"}


async def groq_down(*args, **kwargs):
    raise groq_vision.GroqUnavailable("test")


def ask(client):
    return client.post("/analyze", data={"question": "Qu'est-ce qu'il y a devant moi ?", "question_language": "fr"},
                       files={"image": ("p.jpg", photo(), "image/jpeg")},
                       headers={"x-wv-token": main.config.ACCESS_TOKEN})


async def gemini_ok(*args, **kwargs):
    from types import SimpleNamespace
    return SimpleNamespace(text=main.VisualAnswer(answer="Il y a une porte.", answer_language="fr",
                                                  question_heard="").model_dump_json(),
                           usage_metadata=None), "gemini-3.5-flash-lite"


groq_vision.usable = lambda: True
with TestClient(main.app) as client:
    vision.generate = gemini_ok
    r = ask(client)
    check(r.status_code == 200 and r.json().get("model") == "gemini-3.5-flash-lite",
          "normal Gemini answer -> 200 (was HTTP 500: model name in Server-Timing)", f"{r.status_code} {r.text[:90]}")
    vision.generate = no_gemini
    groq_vision.answer = fake_groq
    r = ask(client)
    d = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    check(r.status_code == 200 and "mur" in d.get("answer", ""), "Gemini unavailable -> answered by Groq",
          f"{r.status_code} {str(d)[:120]}")
    check(seen.get("hint") == "fr" and max(seen.get("size", (9999,))) <= 1024,
          "Groq got the question language and a photo <= 1024 px", str(seen))
    groq_vision.answer = groq_down
    import local_ai

    async def local_down(url):
        return False
    real_available, real_vlm = local_ai.available, local_ai.ask_vlm_text
    local_ai.available = local_down
    r = ask(client)
    check(r.status_code == 503, "Gemini, Groq and local model unavailable -> clear 503 (no crash)",
          f"{r.status_code} {r.text[:100]}")

    # APK #7: Photo Mode had no offline answer for ordinary questions. The local model answers
    # about the PHOTO (same checks as the Live Assistant).
    async def local_up(url):
        return True
    vlm_calls = []

    async def fake_vlm(system, question, image, extra_text="", max_tokens=200):
        vlm_calls.append((system, question, Image.open(io.BytesIO(image)).size))
        return "Un mur beige est devant vous, avec une fenêtre à droite.", False
    local_ai.available, local_ai.ask_vlm_text = local_up, fake_vlm
    r = ask(client)
    d = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    check(r.status_code == 200 and "fenêtre" in d.get("answer", "") and d.get("answer_language") == "fr",
          "cloud unavailable -> the local model answers about the photo, in French", f"{r.status_code} {str(d)[:110]}")

    # Known offline: no cloud call at all (it cannot succeed), straight to the local model.
    cloud_calls = []

    async def counting_gemini(*args, **kwargs):
        cloud_calls.append(1)
        raise vision.NoCloudVision("test")
    vision.generate = counting_gemini
    main.probably_offline = lambda: True
    r = ask(client)
    check(r.status_code == 200 and not cloud_calls and "fenêtre" in r.json().get("answer", ""),
          "offline -> Gemini/Groq skipped, local answer", f"{r.status_code} cloud calls {len(cloud_calls)}")

    # The local model repeats its instructions twice (APK #7 19:07) -> honest message, never the prompt.
    async def leaking_vlm(system, question, image, extra_text="", max_tokens=200):
        return system, False
    local_ai.ask_vlm_text = leaking_vlm
    r = ask(client)
    answer = r.json().get("answer", "") if r.status_code == 200 else r.text
    check(r.status_code == 200 and "Hors ligne" in answer and "JSON" not in answer,
          "offline, the model returns its own rules -> honest French message", answer[:90])

    # Offline reading of an unreadable photo -> honest reading message (no invented text, no quota talk).
    r = client.post("/analyze", data={"question": "Read this page for me", "question_language": "en"},
                    files={"image": ("p.jpg", photo(), "image/jpeg")},
                    headers={"x-wv-token": main.config.ACCESS_TOKEN})
    answer = r.json().get("answer", "") if r.status_code == 200 else r.text
    check(r.status_code == 200 and "couldn't read this photo" in answer and "quota" not in answer,
          "offline + blank page -> 'couldn't read this photo' (spoken), not 'daily quota'", answer[:90])
    local_ai.available, local_ai.ask_vlm_text = real_available, real_vlm

    # APK #6: offline reading. Cloud unavailable + "read this" on a sharp printed page -> the
    # text, read by the OCR built into Windows (no model, no quota).
    from PIL import ImageDraw, ImageFont
    page = Image.new("RGB", (2000, 1500), "white")
    draw = ImageDraw.Draw(page)
    font = ImageFont.truetype(r"C:\Windows\Fonts\times.ttf", 56)
    for i, line in enumerate(["First Snow", "Jack and Missy had never seen snow.",
                              "They lived in Florida, where it was too warm."]):
        draw.text((120, 150 + i * 110), line, fill="black", font=font)
    buf = io.BytesIO()
    page.save(buf, format="JPEG", quality=90)
    r = client.post("/analyze", data={"question": "Read this page for me", "question_language": "en"},
                    files={"image": ("p.jpg", buf.getvalue(), "image/jpeg")},
                    headers={"x-wv-token": main.config.ACCESS_TOKEN})
    d = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    check(r.status_code == 200 and "Missy had never seen snow" in d.get("answer", ""),
          "offline + reading request -> page read by Windows OCR", f"{r.status_code} {str(d.get('answer', r.text))[:100]}")

shutil.rmtree(TMP, ignore_errors=True)
print(f"\n{sum(results)}/{len(results)} photo fallback checks passed")
sys.exit(0 if all(results) else 1)
