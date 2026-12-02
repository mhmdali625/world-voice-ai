# World Voice AI: presentation and live demo guide (final release, 1 Dec 2026)

Final release: backend build `4331353d49`, app build label `FINAL-F1-2026-12-01`
(see [FINAL_DELIVERY_REPORT.md](FINAL_DELIVERY_REPORT.md) for checksums and test results).

## The day before

1. Charge the phone and the laptop; bring the USB cable (for `adb` / logs, not for the video stream).
2. **Do not run long tests on the day.** Gemini's free quota (500 requests per model per day) resets at
   **10:00 Lebanon time** (midnight US Pacific). Each minute of camera use costs about 5-8 background
   requests (obstacle checks + memory analysis), each question 1-2.
3. `backend/.env` (never commit it): an access code `WV_ACCESS_TOKEN=...` on any shared network, and the
   same code in the phone's **Settings > Access code**. Optional: `WV_PRESENTATION_MODE=1` (keeps a larger
   reserve for questions; background analysis pauses earlier; warnings are not affected).
4. Run once, as Administrator: `backend\setup_firewall.ps1` (hotspots and university networks are "Public").
5. **Test the exact demo network** with the phone (Settings > Test, then Start Camera: the video must connect).
6. Record the backup video (below).

## Network for the demo (supported setups only)

| Option | Status |
|---|---|
| **1. A Wi-Fi router where the phone and the laptop are both clients** (home router, a travel router) | Verified (two different routers, 30 Nov - 1 Dec) |
| 2. University Wi-Fi | Only if phone and laptop can reach each other: Settings > Test **and** Start Camera must work. Many campus networks isolate devices |
| 3. 4G hotspot of a **second** phone (both the laptop and the app phone join it), or the laptop's Windows hotspot with the phone as a client | Supported in principle; **not re-tested** with the final build - try it the day before |
| ✗ The laptop on the hotspot of the **same phone that runs the app** | **Does not work** for the live camera (HTTP works, the video never connects) |
| ✗ USB `adb reverse` | HTTP only (Settings > Test, Photo Mode); no live video |

## Start (10 minutes before)

```powershell
# everything (local AI, backend, dashboard); must end with "OK" and print the phone address
powershell -ExecutionPolicy Bypass -File "C:\Multimedia Labs\Project\start_all.ps1"
```

- Dashboard for the projector: http://127.0.0.1:5173 (laptop only).
- Phone: **Settings > Server address** = the address printed by `start_all.ps1` (e.g. `http://192.168.0.105:8000`)
  → **Test** must show *Connected* and *Laptop backend: build 4331353d49*.
- With "Start the assistant hands-free" on, Live Assistant starts the camera and listens by itself.
- Keep the backend window open (closing it stops the backend).

## Demo script (about 10 minutes)

| # | Show | Say / do | Expected | Dashboard |
|---|---|---|---|---|
| 1 | Hands-free start | Open Live Assistant (no button) | Earcon, live video, "Listening" | Live: video |
| 2 | Current view | "What is in front of me?" | Short description, first word after ~4-6 s | Live: answer + first-word time |
| 3 | Reading a page | point at a book page (30-40 cm, steady): "Read this page." | The whole page, word for word | Q&A |
| 4 | **Book memory** | turn the page: "Read this page."; turn away: "Read me the page about <its title> again." (ask by content - pages are listed newest first, so "the first page" can return the newest page; seen 2 Dec) | That page again, exactly | Q&A: answer based on P1/P2 |
| 5 | **No invention** | "What did the page about volcanoes say?" (never shown) | "I don't have the text of that page - please show it to the camera" | Q&A |
| 6 | Visual memory | after looking at a sign, turn away: "What was written on the sign I just passed?" | The sign text + roughly when | Q&A: the frame used |
| 7 | Multilingual | the same in Lebanese ("شو كان مكتوب عاللافتة؟"), French, English | Answer in the language spoken | Q&A: language |
| 8 | **Warning** (bonus) | point at a closed door / chair / cable on the floor in the walking path, stay silent | "Caution: … ahead of you" within ~5-10 s; not repeated within 45 s; withdrawn when you turn away | Warnings |
| 9 | **Warning has priority** | start a long question and let a warning arrive | Warning first, then "Please repeat your question", listening resumes | Warnings |
| 10 | **Held Ask** | tap Ask a Question while a warning plays | "Safety warning first. Listening will start right after it." - listening starts after the warning | - |
| 11 | Repeat / Stop | tap Repeat Answer (also while it listens); Stop Speaking during an answer | Repeat at once; Stop silences the answer (never a warning) | - |
| 12 | Privacy | a framed photo of a face (or a volunteer who agrees) | "a person"; stored frame blurred ("faces blurred" tag) | Visual memory |
| 13 | Fallbacks | tab *AI, voice & network* | answer order, quotas, Groq / local fallback | System |
| 14 | Stop | "Stop camera and microphone" | Queued warnings skipped; a question in flight cancelled, the answer stops; nothing spoken after (a warning already speaking finishes) | Live: offline |

## Final demonstration checklist (tick before presenting)

- [ ] `start_all.ps1` ended with "OK"; backend window open; dashboard opens.
- [ ] Phone Settings > Test: Connected, backend build `4331353d49`; app build `FINAL-F1-2026-12-01` (Settings).
- [ ] Start Camera: live video on the dashboard within a few seconds (not "Connection lost - retrying").
- [ ] Access code set on both sides (shared network).
- [ ] Phone volume up; TalkBack as planned.
- [ ] A printed book page, a sign, and an obstacle (chair / closed door) ready.
- [ ] Quota: dashboard System tab shows Gemini requests left (fresh after 10:00).
- [ ] Backup video on the laptop desktop.

## If something fails

| Problem | Do |
|---|---|
| Settings > Test fails | same router? correct address? firewall script run? access code? |
| Test works but "Connection lost - retrying" | the network blocks WebRTC (app phone's own hotspot, client isolation): switch to a router where both are clients |
| "The AI services are busy" | quota or outage: the next provider answers automatically; show the System tab; if all fail, play the backup video |
| Slow answers / late warnings | normal when Gemini is slow (2-8 s); a Groq backup checks obstacles after 4 s |
| No sound | Repeat Answer; phone volume |

## Backup video (record the evening before)

Screen-record the phone (Android screen recorder, with sound) and the laptop (Xbox Game Bar: Win+Alt+R)
while doing steps 1-12. Keep it on the laptop desktop.

## Limitations to state honestly

- An assistive tool, **not a navigation safety device** and not a replacement for a white cane, guide dog
  or mobility training. Warnings can be late (5-25 s measured) or missed; it never says a path is safe.
- Free cloud tiers: Gemini 500 requests/day per model (background work stops using a model when 250 /
  150 are left), Groq 1,000/day, Gemini TTS ~10 answers/day; then Groq / the slower local model answer.
- Hands-free cannot tell who is being spoken to: side conversation may be answered.
- Two identical obstacles in the same direction give one warning.
- Page memory lasts 30 minutes and only stores complete, clearly readable readings.
- Face detection can miss very small or turned-away faces (those are not recognisable either); blurring
  is slower when the laptop CPU is busy.
- Works only where the phone and laptop share a network that allows device-to-device traffic.
- No tests with blind or low-vision users yet; feedback comes from the team's own phone tests.
