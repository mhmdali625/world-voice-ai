"""
End-to-end OFFLINE Photo Mode on the laptop's real local services (APK #7: stuck on "Whisper is
transcribing" with the internet off). The cloud is declared offline in-process (no internet
change, no quota); photos and memory go to a temporary folder.

  recorded question -> /transcribe (local faster-whisper)
  photo + question  -> /analyze  (local Qwen 0.8B, or Windows OCR for a reading) -> Piper job

Usage (local AI running): .venv\\Scripts\\python e2e_photo_offline.py
"""
import io
import os
import shutil
import sys
import tempfile
import time

TMP = tempfile.mkdtemp(prefix="wv_e2e_photo_")
os.environ["WV_PHOTO_DIR"] = os.path.join(TMP, "blurred")
os.environ["WV_MEMORY_DIR"] = os.path.join(TMP, "memory")

from fastapi.testclient import TestClient  # noqa: E402
from PIL import Image, ImageDraw, ImageFont  # noqa: E402

import main  # noqa: E402
import neterrors  # noqa: E402
import speech_jobs  # noqa: E402

OFF = lambda: True  # noqa: E731
neterrors.probably_offline = OFF
main.probably_offline = OFF
speech_jobs.probably_offline = OFF
H = {"x-wv-token": main.config.ACCESS_TOKEN}
results = []


def check(ok, name, detail=""):
    results.append(bool(ok))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}  -> {detail}", flush=True)


def jpeg(im):
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def room():
    im = Image.new("RGB", (1600, 1200), (225, 215, 195))
    d = ImageDraw.Draw(im)
    d.rectangle((0, 820, 1600, 1200), fill=(120, 80, 50))            # table
    d.ellipse((560, 180, 900, 520), fill=(230, 190, 160))            # a person's head
    d.rectangle((520, 500, 940, 900), fill=(200, 60, 90))            # body, pink shirt
    d.rectangle((1100, 600, 1500, 840), fill=(40, 40, 45))           # laptop
    d.ellipse((150, 560, 420, 820), fill=(250, 150, 30))             # a bowl of oranges
    return jpeg(im)


def page():
    im = Image.new("RGB", (2000, 1500), "white")
    d = ImageDraw.Draw(im)
    font = ImageFont.truetype(r"C:\Windows\Fonts\times.ttf", 56)
    for i, line in enumerate(["First Snow", "Jack and Missy had never seen snow.",
                              "They lived in Florida. The weather there was too warm for snow."]):
        d.text((120, 150 + i * 110), line, fill="black", font=font)
    return jpeg(im)


with TestClient(main.app) as client:
    audio = open("test_audio/questions/q_en_now.wav", "rb").read()
    t = time.perf_counter()
    r = client.post("/transcribe", files={"audio": ("q.wav", audio, "audio/wav")}, headers=H)
    s = time.perf_counter() - t
    d = r.json() if r.status_code == 200 else {}
    check(r.status_code == 200 and d.get("source") == "local" and d.get("transcript"),
          "offline /transcribe -> laptop faster-whisper", f"{r.status_code} {s:.1f} s {d.get('transcript')!r} "
          f"{d.get('detected_language')}")
    question = d.get("transcript") or "What is in front of me?"

    t = time.perf_counter()
    r = client.post("/analyze", data={"question": question, "question_language": d.get("detected_language", "en"),
                                      "speak": "true"},
                    files={"image": ("p.jpg", room(), "image/jpeg")}, headers=H)
    s = time.perf_counter() - t
    a = r.json() if r.status_code == 200 else {}
    import local_ai
    ok_answer = a.get("answer") and not local_ai.check_answer(a["answer"], "en", question)
    check(r.status_code == 200 and ok_answer and a.get("speech"),
          "offline /analyze question -> checked local answer + voice job",
          f"{r.status_code} {s:.1f} s model={a.get('model')} {str(a.get('answer'))[:90]!r}")
    if a.get("speech"):
        job_id = a["speech"].get("job_id") or a["speech"].get("id")
        t = time.perf_counter()
        provider = None
        while time.perf_counter() - t < 30:
            st = client.get(f"/tts/jobs/{job_id}", headers=H).json()
            provider = st.get("provider")
            if st.get("done") or st.get("ready_to_start"):
                break
            time.sleep(0.2)
        check(provider == "piper", "voice offline = Piper", f"{provider} ready after {time.perf_counter() - t:.1f} s")

    for q in ("What is in front of me? Describe it.", "Qu'est-ce qu'il y a devant moi ?"):
        lang = "french" if q.startswith("Qu") else "english"
        t = time.perf_counter()
        r = client.post("/analyze", data={"question": q, "question_language": lang},
                        files={"image": ("p.jpg", room(), "image/jpeg")}, headers=H)
        s = time.perf_counter() - t
        a = r.json() if r.status_code == 200 else {}
        code = "fr" if lang == "french" else "en"
        honest = "Hors ligne" in a.get("answer", "") or "Offline" in a.get("answer", "")
        usable = a.get("answer") and not local_ai.check_answer(a["answer"], code, q)
        check(r.status_code == 200 and (usable or honest) and a.get("answer_language") == code,
              f"offline describe ({code}) -> local model answer in {code} (or honest message)",
              f"{s:.1f} s model={a.get('model')} {str(a.get('answer'))[:100]!r}")

    t = time.perf_counter()
    r = client.post("/analyze", data={"question": "Read this page for me", "question_language": "en"},
                    files={"image": ("p.jpg", page(), "image/jpeg")}, headers=H)
    s = time.perf_counter() - t
    a = r.json() if r.status_code == 200 else {}
    check(r.status_code == 200 and "Missy had never seen snow" in a.get("answer", ""),
          "offline /analyze reading -> Windows OCR", f"{s:.1f} s {a.get('answer', r.text)[:80]!r}")

shutil.rmtree(TMP, ignore_errors=True)
print(f"\n{sum(results)}/{len(results)} offline Photo Mode end-to-end checks passed")
sys.exit(0 if all(results) else 1)
