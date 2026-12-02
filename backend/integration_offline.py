"""
REAL offline test (run by offline_test.ps1 while a firewall rule blocks the backend's INTERNET
traffic; the LAN keeps working). Unlike e2e_photo_offline.py nothing is simulated: the backend's
own connectivity probe must find the internet gone.

  Photo Mode over the LAN: recorded question -> /transcribe (laptop faster-whisper)
                           photo + question  -> /analyze (local Qwen) -> Piper voice job
                           sideways printed page -> /analyze reading (Windows OCR, turned)
"""
import io
import sys
import time

import httpx
from PIL import Image, ImageDraw, ImageFont

import config
from integration_live import lan_base

H = {"x-wv-token": config.ACCESS_TOKEN} if config.ACCESS_TOKEN else {}
results = []


def check(ok, name, detail=""):
    results.append(bool(ok))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}  -> {detail}", flush=True)


def jpeg(im, q=88):
    b = io.BytesIO()
    im.save(b, format="JPEG", quality=q)
    return b.getvalue()


def room():
    im = Image.new("RGB", (1280, 960), (225, 215, 195))
    d = ImageDraw.Draw(im)
    d.rectangle((0, 650, 1280, 960), fill=(120, 80, 50))
    d.ellipse((450, 150, 720, 420), fill=(230, 190, 160))
    d.rectangle((420, 400, 750, 700), fill=(200, 60, 90))
    d.rectangle((880, 480, 1200, 670), fill=(40, 40, 45))
    return jpeg(im)


def sideways_page():
    im = Image.new("RGB", (1700, 1100), "white")
    d = ImageDraw.Draw(im)
    font = ImageFont.truetype(r"C:\Windows\Fonts\times.ttf", 44)
    for i, line in enumerate(["On that famous night, Benjamin Franklin held a kite",
                              "with a metal rod about a foot long placed on top of it.",
                              "A key was tied to the end of the string near his hand."]):
        d.text((90, 140 + i * 90), line, fill="black", font=font)
    im = im.rotate(90, expand=True, fillcolor="white")
    im.thumbnail((1280, 1280))                      # like the APK #8 upload (no orientation tag)
    return jpeg(im, 85)


def main() -> bool:
    base = lan_base()
    c = httpx.Client(timeout=90)
    print(f"[offline] backend {base}; waiting for its connectivity probe to see the internet gone...")
    t0 = time.time()
    time.sleep(40)                                   # probe: 2 failed checks, 15 s apart (+2.5 s timeout)
    print(f"[offline] waited {time.time() - t0:.0f} s")

    audio = open("test_audio/questions/q_en_now.wav", "rb").read()
    t = time.perf_counter()
    r = c.post(base + "/transcribe", files={"audio": ("q.wav", audio, "audio/wav")}, headers=H)
    d = r.json() if r.status_code == 200 else {}
    check(r.status_code == 200 and d.get("source") == "local",
          "Photo Mode speech, internet blocked -> laptop faster-whisper",
          f"{r.status_code} {time.perf_counter() - t:.1f} s source={d.get('source')} {d.get('transcript')!r} ({d.get('fallback_reason')})")

    t = time.perf_counter()
    r = c.post(base + "/analyze", headers=H, data={"question": "What is in front of me?", "question_language": "english",
                                                   "speak": "true"},
               files={"image": ("p.jpg", room(), "image/jpeg")})
    d = r.json() if r.status_code == 200 else {}
    check(r.status_code == 200 and d.get("model") == "local" and d.get("speech"),
          "Photo Mode question, internet blocked -> local model answer + voice job",
          f"{r.status_code} {time.perf_counter() - t:.1f} s model={d.get('model')} {str(d.get('answer', r.text))[:80]!r}")
    if d.get("speech"):
        st = c.get(base + f"/tts/jobs/{d['speech']['id']}", headers=H).json()
        time.sleep(3)
        st = c.get(base + f"/tts/jobs/{d['speech']['id']}", headers=H).json()
        check(st.get("provider") == "piper", "voice = Piper", str(st.get("provider")))

    t = time.perf_counter()
    r = c.post(base + "/analyze", headers=H, data={"question": "Read this page for me", "question_language": "english"},
               files={"image": ("p.jpg", sideways_page(), "image/jpeg")})
    d = r.json() if r.status_code == 200 else {}
    check(r.status_code == 200 and "Benjamin Franklin" in d.get("answer", ""),
          "sideways printed page, internet blocked -> read by Windows OCR",
          f"{r.status_code} {time.perf_counter() - t:.1f} s {str(d.get('answer', r.text))[:70]!r}")
    print(f"\n{sum(results)}/{len(results)} real offline checks passed")
    return all(results)


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
