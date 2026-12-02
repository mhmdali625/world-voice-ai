# World Voice AI

**An AI that describes the world out loud** - a hands-free visual assistant with memory for blind and visually impaired people.

A phone streams live video to a laptop server. The server keeps the useful frames, reads their text, names their objects and
remembers them for 30 minutes. The user asks out loud - "What is in front of me?", "What did that sign say?",
"شو كان مكتوب عالباب يلي مرقنا حدّو؟" - and hears a short answer in a natural voice, based only on what the camera saw. Obstacles in
the walking path are announced without being asked.

> **Safety disclaimer.** World Voice AI is an assistive prototype, **not a navigation or collision-avoidance system**, and not a
> replacement for a white cane, a guide dog or mobility training. Warnings can be late or missed. It never says that a path is
> "safe".

| Item | Details |
|---|---|
| Course | Multimedia Database and Image Processing - Fall 2026/2027, Université Antonine (Faculty of Engineering and Technology, Department of Computer and Communication) |
| Team | Mohammad Ali Atriss, Adam Shames (see [Team](#team)) |
| Final release | Android app `FINAL-F1-2026-12-01`, backend build `4331353d49` (tag `final-2026-12-01`) - [FINAL_DELIVERY_REPORT.md](FINAL_DELIVERY_REPORT.md) |

## Contents

[Features](#main-features) · [Architecture](#architecture) · [Technology choices](#technology-stack-and-why) ·
[Repository](#repository-structure) · [Installation](#installation) · [Running](#running) · [Phone connection](#connecting-the-phone) ·
[Tests](#tests-and-benchmarks) · [Usage](#usage) · [Database](#multimedia-database-and-search) · [Privacy](#privacy-and-data-retention) ·
[Online/offline](#online-and-offline) · [Performance](#measured-performance) · [Limitations](#known-limitations) · [Team](#team) ·
[Course requirements](#course-requirements) · [Future work](#future-improvements)

## Main features

- **Live video from the phone** (WebRTC), up to 4 phones, each with its own memory.
- **Visual memory:** only sharp, new, informative frames are kept; dark or soft frames are enhanced; faces are blurred before
  storage; text (OCR), objects, obstacles and a meaning vector are stored with the time, for 30 minutes.
- **Hands-free questions** in English, French, Arabic and Lebanese Arabic; answers grounded in the current view and the memory;
  "I'm not sure" when the evidence is weak.
- **Book-page memory:** a complete page read aloud is stored with its exact text and can be read back later.
- **Caution warnings** for obstacles in the walking path, with priority over answers.
- **Natural voices** (Gemini TTS "Fola", Azure "Rami", Piper offline) streamed as one audio stream.
- **Reliability on free tiers:** quota books, provider fallback (Gemini -> Groq -> other Gemini -> local model -> spoken "busy").
- **Web dashboard:** live video, frame timeline, questions and answers, warnings, AI/quota status.
- **Photo mode** and an offline fallback (local Qwen, faster-whisper, Piper, Windows OCR).

## Architecture

![System architecture](docs/images/architecture.png)

![Workflow: Stream, Remember, Ask, Answer](docs/images/workflow.png)

Full description: [backend/ARCHITECTURE.md](backend/ARCHITECTURE.md). Database: [backend/DATABASE.md](backend/DATABASE.md).

## Technology stack and why

| Part | Technology | Why (measured or documented reason) |
|---|---|---|
| Mobile app | React Native 0.88 + Expo SDK 58, TypeScript | one code base and the same React as the dashboard; TalkBack accessibility; Expo EAS builds an APK without Android Studio; type check before each build |
| Live video | WebRTC (react-native-webrtc on the phone, aiortc on the laptop) | real-time video (HLS adds seconds of segment delay); LAN-only connection in about 0.1 s; the laptop receives frames even with no dashboard open and relays them to viewers |
| Backend | Python 3.13 + FastAPI + uvicorn | the image-processing and AI libraries are in Python; one asynchronous process for video, questions and dashboard |
| Image processing | Pillow (Laplacian variance, edges, brightness, dHash, gamma, unsharp mask); OpenCV YuNet for faces | cheap enough for 2 samples/s per phone on a laptop CPU; YuNet runs locally and only detects faces (no recognition) |
| Database | SQLite (WAL) + FTS5 + 768-d embeddings | every database step of a question < 5 ms p95 with 4 phones, while the AI takes seconds; no server to install (PostgreSQL + pgvector would only help above ~10,000 vectors) |
| Vision + answers | Gemini 3.5 Flash Lite (first), Groq Whisper + Qwen 3.8 27B (independent backup), other Gemini models, local Qwen3.5 0.8B | the laptop has no CUDA GPU: local models took 18-42 s per answer; Gemini hears the question audio and reads several images in ~2-3.5 s |
| Voices | Gemini TTS "Fola", Azure Speech "Rami" (ar-LB), Piper (offline) | natural Lebanese voice first; Azure starts fast; Piper when offline |
| Dashboard | React 19 + Vite | fast to build; real backend data only |

## Repository structure

| Path | Content |
|---|---|
| `backend/` | FastAPI server: `main.py`, `stream_service.py` (WebRTC), `memory_service.py` (frame selection, memory, warnings), `privacy.py`, `assistant_service.py`, `vision.py`, `quota.py`, `groq_vision.py`, `local_ai.py`, `speech_gate.py`, `speech_jobs.py`, `tts_*.py`, `hazards.py`, tests (`test_*.py`) and benchmarks (`bench_*.py`) |
| `mobile/` | Android app (React Native / Expo): `App.tsx`, `Components/`, `Services/`, logic tests in `tests/` |
| `dashboard/` | Web dashboard (React / Vite): `src/views/` |
| `docs/images/` | Diagrams used in this README |
| `local-relay/` | Earlier Node.js WebRTC relay (replaced by the backend stream; kept for history) |
| `start_all.ps1`, `offline_test.ps1` | Start everything and verify the running build; real offline test |

Not in the repository: API keys (`backend/.env`), runtime data (`backend/storage/`: memory database, frames, logs), APK files, the
local AI models (`C:\Multimedia Labs\local-ai`).

## Installation

Prerequisites: Windows 10/11, Python 3.13, Node.js (built with Node 24), Git, an Android phone, free API keys for Google Gemini,
Groq and Azure Speech. Optional offline AI: llama.cpp + Qwen3.5-0.8B (GGUF + mmproj) and a Python environment with Piper and
faster-whisper (see [backend/RUNNING.md](backend/RUNNING.md)).

```powershell
git clone https://github.com/mhmdali625/world-voice-ai.git
cd world-voice-ai

cd backend
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
copy .env.example .env          # add your keys to backend\.env (never commit it)
cd ..\dashboard ; npm install
cd ..\mobile ; npm install      # only to run the app from source or build the APK
cd ..
```

Configuration (`backend/.env`, names only; see [backend/.env.example](backend/.env.example)):

| Variable | Purpose |
|---|---|
| `GEMINI_API_KEY` | Gemini vision, analysis, embeddings, Fola voice |
| `GROQ_API_KEY` | Groq Whisper + Qwen (second provider) |
| `AZURE_SPEECH_KEY`, `AZURE_SPEECH_REGION` | Rami voice |
| `WV_TTS_PROVIDERS` | voice order, e.g. `gemini,azure,piper` |
| `WV_ACCESS_TOKEN` (optional) | access code required on every endpoint except `/health` |
| `WV_PRESENTATION_MODE` (optional) | `1` keeps a larger quota reserve for questions |

`mobile/.env` (development builds only): `EXPO_PUBLIC_BACKEND_URL=http://<laptop IP>:8000`.

Android app: install the release APK with `adb install -r <apk>` or build it with Expo EAS:
`cd mobile; npx eas-cli build -p android --profile preview` (free plan, produces an APK).

First time, as Administrator: `powershell -ExecutionPolicy Bypass -File backend\setup_firewall.ps1` (lets the phone reach the
backend on Wi-Fi networks that Windows treats as "Public").

## Running

```powershell
powershell -ExecutionPolicy Bypass -File start_all.ps1          # must end with "OK" and print the phone address
powershell -ExecutionPolicy Bypass -File start_all.ps1 -Stop    # stop everything
```

`start_all.ps1` stops old processes, starts the local AI (if installed, ports 8091/8092), the backend (port 8000) and the
dashboard (`http://127.0.0.1:5173`, laptop only), then checks that the build running on the phone-facing address equals the code
on disk. Manual start: `cd backend; .venv\Scripts\python -m uvicorn main:app --host 0.0.0.0 --port 8000` and
`cd dashboard; npm run dev`.

## Connecting the phone

1. The phone and the laptop must be **Wi-Fi clients of the same router** that allows device-to-device traffic.
2. In the app: **Settings -> Server address** = the address printed by `start_all.ps1` (`:8000` is added), access code if set.
3. **Test** must show *Connected* and the backend build.

Not supported: the laptop on the hotspot of the phone that runs the app (HTTP works, the video never connects); routers with
client isolation. A hotspot from a second device or Tailscale are documented but not verified with the final build.

## Tests and benchmarks

```powershell
cd backend
.venv\Scripts\python test_privacy.py        # an offline suite (most suites need no API keys)
.venv\Scripts\python bench_memory_db.py     # database benchmark
cd ..\mobile
node tests\voiceActivity.harness.cjs        # one of 9 logic suites in mobile\tests
npx tsc --noEmit
```

Suites run with `--live` use real cloud quota. Final results: 30/30 backend suites, 9/9 mobile suites (306/306 checks),
TypeScript clean ([FINAL_DELIVERY_REPORT.md](FINAL_DELIVERY_REPORT.md)).

## Usage

Open **Live Assistant**: the camera starts and the app listens (hands-free). Ask, then wait for the answer; 1.2 s of silence ends
the question. Examples: "What is in front of me?" - "Read this page." - "Read me the page about <topic> again." - "What was
written on the sign I just passed?" - "Qu'est-ce qu'il y a devant moi ?" - "شو في قدامي؟". Other controls: Ask a Question, Repeat
Answer, Stop Speaking (never stops a warning), Stop camera and microphone. **Photo mode** answers about a single photo.

## Multimedia database and search

![Database schema](docs/images/database_schema.png)

- **Storage:** each kept frame is a JPEG file (quality 80, <= 1024 px); SQLite stores its metadata: time, phone, selection metrics,
  faces blurred, caption, OCR text, objects, obstacles, text languages, embedding. Table `qa` stores every question and answer with
  the frames used.
- **Search:** by time (index on phone + time), by keyword (FTS5), by meaning (cosine similarity of `gemini-embedding-001` vectors;
  a French question finds an English sign).
- **Book pages:** complete readings are stored as their own records and read back exactly. Ask for a page by its content (pages are
  listed newest first, so "the first page" can be misread).

![Frame selection](docs/images/frame_selection.png)

## Privacy and data retention

- No face recognition: faces are only detected (YuNet) and pixelated + blurred **before** a frame is stored; if faces cannot be
  checked, the frame is not stored.
- Everything is deleted after **30 minutes** (row, JPEG and index together), with a 600-frame cap per phone; *Clear Memory* on the
  dashboard deletes on demand; recordings are deleted on the phone after use.
- Question audio, the current frame, up to two memory frames and text are sent to cloud AI providers (Gemini, Groq) and the answer
  text to the voice service. Free tiers may use data: **test only with people who agree**.
- Access code on shared networks; the backend is never exposed to the internet.

## Online and offline

| Mode | What works | Limits |
|---|---|---|
| Online (normal) | everything | free-tier quotas: Gemini 500 requests per model per day (reset 10:00 Lebanon time); Fola ~10 answers/day |
| Gemini unavailable | Groq answers (5/5 correct in tests, first word median 9.0 s); Groq checks obstacles | Groq alone can miss obstacles Gemini finds |
| Offline (no internet, same LAN) | local faster-whisper + Qwen3.5 0.8B + Piper; Windows OCR in Photo mode | slow (~15-18 s answers), weak in Arabic; verified 29 Nov (4/4) with an earlier build |

## Measured performance

| Measure | Result |
|---|---|
| End of question -> first spoken word, laptop benchmark (27 Nov, normal Gemini) | median **4.1 s** (n = 6) |
| Same, on the phone during the recorded demos (1-2 Dec) | median **9.7 s**, range 8.0-13.7 s (n = 21) |
| Database step of a question | < 5 ms (p95, 4 phones) |
| Frame selection (1-2 Dec) | 3,286 frames seen -> 269 kept |
| Answer accuracy (live tests) | 8/8, 6/6, 6/6 (3 phones), 10/10 repeated past questions; language benchmark 12/12 |
| Caution, Start camera -> warning heard | 10.2 s (final acceptance); 7.1-10.2 s in 6 trials on 1-2 Dec; also 21.8 s, 55.9 s and 2 missed attempts |

Details and every status: the Final Test Report in the submission package and [FINAL_DELIVERY_REPORT.md](FINAL_DELIVERY_REPORT.md).

## Known limitations

- Warnings can be late or missed: a detection is discarded if the phone moves (strict "still in view" check); frames captured
  before the camera started are still checked; the same obstacle is not repeated within 45 s, even after a camera restart; dark
  scenes use a stricter check; an obstacle behind a nearer one may not be listed by the AI.
- Obstacle checks pause while a question is processed; in noisy rooms hands-free may send side conversations.
- "The first page" may return the newest page; time estimates can be off ("about a minute" for ~2.4 minutes).
- Speed depends on free cloud tiers; phone answers took 8-14 s in our recorded tests.
- Same-router networks only; at most 4 phones; face blurring is slower on a busy CPU.
- No tests with blind or low-vision users; no independent user feedback collected; search quality evaluated qualitatively.

## Team

| Member | Presentation topics (2 Dec 2026) |
|---|---|
| Mohammad Ali Atriss | introduction, workflow, mobile app and accessibility, React Native / TypeScript / Expo / WebRTC, multimedia database, privacy and retention, dashboard, live demonstration |
| Adam Shames | backend architecture, Python / FastAPI, image processing and frame selection, OCR, AI assistant and retrieval, speech, models / fallback / quotas, Caution warnings, benchmark results |

Development contributions are listed separately in the team responsibilities document of the submission package. All commits
were made from one account, the dashboard's WebRTC receiver is recorded as Adam's work, and parts of the code were written with
an AI coding assistant ([CLAUDE_CHANGES.md](CLAUDE_CHANGES.md)). *Individual development ownership: to be confirmed by the team.*

## Course requirements

| Requirement (course PDF) | Implementation | Status |
|---|---|---|
| Stream the phone camera live (WebRTC, RTSP or HLS) | WebRTC phone -> laptop, relayed to the dashboard | verified |
| Listen to the question, speak the answer | hands-free detection, voice check, natural voices | verified |
| Keep only useful frames: sharp, new, informative | Laplacian variance, edges, brightness, dHash novelty | verified |
| OCR and objects in each frame | Gemini analysis (Arabic, French, English text) | verified |
| Store with text, objects, time; find by time or meaning | SQLite + FTS5 + embeddings | verified |
| Speech to text; most relevant frames; VLM answer only from the camera | Gemini hears audio, current view + memory | verified |
| "I'm not sure"; at least two languages | evidence rating; EN, FR, AR, Lebanese | verified |
| Dashboard: live status, frame timeline, Q&A, live stream | React/Vite tabs | verified |
| No face recognition; delete old frames; consent | blur before storage; 30-minute deletion | verified |
| Bonus: warnings without being asked | Caution warnings | partial (late or missed cases) |
| Bonus: improve blurry or dark images | gamma + autocontrast, unsharp mask | verified |
| Deliverables: code + README, presentation, test results, demo, team responsibilities | this repository and the submission package | user feedback not collected |

## Future improvements

- Caution (proposed, not implemented): skip frames captured before the camera start; reset the 45-s repeat rule on camera start;
  re-check the live view at once after a movement rejection; let obstacle checks run during questions.
- Label stored pages in reading order; a higher hands-free threshold in loud rooms.
- Tests with blind and low-vision users; collected feedback; a quantitative search evaluation.
- Shared database and more servers for more phones.

## More documentation

[backend/ARCHITECTURE.md](backend/ARCHITECTURE.md) · [backend/DATABASE.md](backend/DATABASE.md) ·
[backend/RUNNING.md](backend/RUNNING.md) · [backend/BENCHMARK_REPORT.md](backend/BENCHMARK_REPORT.md) ·
[FINAL_DELIVERY_REPORT.md](FINAL_DELIVERY_REPORT.md) · [PRESENTATION.md](PRESENTATION.md)
