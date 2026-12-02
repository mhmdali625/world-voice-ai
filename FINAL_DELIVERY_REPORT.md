# FINAL DELIVERY REPORT - World Voice AI (1 Dec 2026)

## 1. Final project status

**Delivered and phone-accepted.** The final APK was installed and tested on the phone on 1 Dec; one defect found
in that test (F1, Stop camera did not cancel a question already sent) was fixed, re-tested and re-built as
`FINAL-F1-2026-12-01`, installed and accepted on the phone. The final real-world Caution check after the quota
reset passed (11:15). **Development and acceptance testing are complete.** Everything is committed locally (not pushed).

| Part | State |
|---|---|
| Backend | build **`4331353d49`** (unchanged), running (`start_all.ps1` + logged console), 30/30 isolated suites pass |
| Android app | **`FINAL-F1-2026-12-01`** (EAS, free plan), MD5 verified, **installed on the phone** (installed copy identical), F1 accepted on the phone |
| Dashboard | running at http://127.0.0.1:5173, TypeScript check passes |
| Docs / presentation | README, ARCHITECTURE, RUNNING, PRESENTATION updated (section 8) |
| Git | local commits on `feature/ai-backend` (section 6); **not pushed** |

## 2. Build identifiers

| Item | Value |
|---|---|
| Backend build (code hash) | **`4331353d49`** (`python backend/build_info.py`; `/health` reports it) |
| App build label | **`FINAL-F1-2026-12-01`** (`mobile/Services/version.ts`, shown in Settings and in every phone diagnostic) |
| EAS build | `6389478c-5987-4b11-aeaf-bab05476db81`, profile `preview` (APK), finished 1 Dec 09:20, free plan (no charge) |
| Final APK | `WorldVoiceAI_FINAL-F1_2026-12-01.apk` (kept outside the repository), 140,267,891 bytes, **MD5 `684EF0FAF166E00BEA4F5DEA34A17540`**, SHA256 `58206564E22A3AC208FC824B36FF23E41453FDEEAB8A33A1650769BA7F125C34` |
| Rollback APK | `WorldVoiceAI_FINAL_2026-11-30.apk`, MD5 `4BDE38457A7958C455EEB965C17337D3` (EAS `be6de606-…`); older APK #10-#12 in the same folder |

## 3. Test results (final code)

**Backend - 30/30 suites PASS** (isolated: no API keys, temporary ledger and diagnostics, real ledger unchanged;
re-run 1 Dec 09:05-09:11; local evidence, not published):
no_speech_order 5/5, no_speech_rule 17/17, same_object 17/17, alert_delivery 18/18, d3_heavy_load 13/13, groq_plan 5/5,
history_copy 5/5, local_answer 39/39, memory 14/14, memory_index_privacy 10/10, memory_scenes 15/15, orientation 10/10,
**privacy 20/20** (face-blur speed check, at 53 % average CPU), quota 17/17, reading_scope 39/39, speech_gate 60/60,
speech_incomplete 13/13, speech_stream pass, stream 11/11, transcribe_fallback 7/7, vision_cooling 21/21,
voice_warmup 8/8, warnings 17/17, warning_fixes 10/10, warning_live_d1 34/34, warning_voice 14/14, stale_probe 15/15,
probe_race 32/32, page_memory 41/41, photo_fallback 9/9. (The runner's "wait for an idle laptop" step was bypassed -
the laptop never went below 20 % CPU; test thresholds unchanged; CPU logged per suite.)

**Mobile - 9/9 suites, 306/306 checks PASS:** coordinatorWiring 25/25, orientation 11/11, playbackCoordinator 18/18,
repeatControl 22/22, speechPlayer 25/25, streamLifecycle 23/23, **userStop 41/41 (new, F1)**, voiceActivity 31/31,
warningMic 110/110. **TypeScript:** `tsc --noEmit` passes for `mobile/` and `dashboard/`.

**Mutation testing:** the new F1 test run against the pre-fix panel fails 6 checks (35/41); earlier: stale-frame,
Groq backup 6/6, page memory 14/14, warning-microphone + held Ask 23/23 caught.

**APK content check** (`assets/index.android.bundle`): label `FINAL-F1-2026-12-01` present, `FINAL-2026-11-30` absent;
markers of every release feature present (`repeat_closed_mic`, `warnings_closed`, `closed_for_warning`, "Please repeat
your question.", the retry and hold messages, `ask_held`, `answer_stopped`, "stream down for 15 s").

## 4. Phone acceptance (Samsung SM-A256E, 1 Dec 2026)

The full record with timings is kept with the team's local test evidence (not published).

| Test | Kind | Result |
|---|---|---|
| Install / builds | real | final APK installed 07:36, identical to the archive; phone reports app and backend builds |
| 1. Repeat while listening | real | **PASS** (07:42:12: `repeat_closed_mic` while listening, replay 0.6 s, listening resumed) |
| 2. Stop camera with a warning speaking | real | **PASS** (07:53:39: warning finished uncut, nothing after, mic stayed closed) |
| 3. Warnings take the microphone (hands-free / button) | **controlled** | **PASS** 11/11 + 8/8: recording discarded and never sent, "Please repeat your question", listening resumed / retry message, mic closed |
| 4. Held Ask, double press, Stop Speaking during a warning | **controlled** | **PASS** 8/8, 7/7, 9/9 |
| 5. Book-page memory | real | **PASS**: page stored; "read the page again" answered from memory, **identical character by character** (774 chars; and 1,908 chars in the first run) |
| F1. Stop camera and microphone (corrected APK) | real | **PASS**: question cancelled 8-9 ms after Stop, nothing played; playing answer stopped 45 ms after Stop; nothing resumed |
| Final real-world Caution check (after the 10:00 quota reset) | real | **PASS** (11:15): chair found by gemini-3.5-flash-lite, warning on screen +7.3 s and heard +10.2 s after Start camera, played complete; nothing after Stop; +2 requests (section 5) |

"Controlled" = the real final APK and real backend warning rules on the phone, with the question spoken by the laptop
speaker, buttons tapped by adb, and a scripted "controlled test obstacle" injected into the real live-view path by a
separate test-only server (no API keys, not part of the product or the APK). The real "obstacle appears exactly while
the user speaks" timing could not be produced by hand (45-s repeat rule, 10-s check spacing, 16-s recording limit).

**Defect found and fixed - F1:** "Stop camera and microphone" closed the warnings but not the question side: a
hands-free question sent 128 ms before Stop was still answered and spoken 9 s later; pressing Stop again did not stop
it. Fix (`LiveAskPanel.tsx` `stopForUser`, explicit Stop only): the question in flight is cancelled (a late answer is
discarded), an open recording is discarded, the answer / a prompt stops, a warning already speaking still finishes;
the 15-s protection for unintended connection losses is unchanged. No other code changed.

**Investigated, no defect:** slower warnings today = provider latency and quota state (no app regression: detection
to speech was faster than on 30 Nov); an open doorway and (later) an armchair gave no warning because the only model
available for background checks (Groq) reported no in-path obstacle while all Gemini models were out of background
quota / paused / at their daily limit; the app closing during tests = the request guard's deliberate force-stop.

**Requests:** every session ran under a guard (cut +17, hard max +20) except one user-run repeat of Test 5 (+6).
Test 5 actually reached **+22** (my error: a test server shared the ledger file and was overwritten by production, so
the guard under-counted by 2; plus +3 background analysis after the app was stopped). gemini-3.5-flash hit its
provider daily limit at 08:43 (handled by the existing rules). The ledger file under-counts 3.5-flash-lite by 2.

## 5. Final real-world Caution check: PASS (1 Dec, 11:15-11:17)

Real world (no test server, no scripted obstacle): plastic chair about 1 m ahead in the walking path, phone still,
hands-free on, silent; production backend and the installed `FINAL-F1-2026-12-01`. Before the test the backend
confirmed the quota reset (new day 2026-12-01, every model 0 used, none exhausted or paused); a fresh request guard
was armed (cut +17, max +20) and disarmed after the test at **+2**.

| Step (from tapping Start camera, 11:15:38.99) | Logged |
|---|---|
| Live video connected | +1.1 s |
| Obstacle check on the live frame: **gemini-3.5-flash-lite**, 1.9 s, "armchair, ahead, in path" | +6.4 s |
| Warning re-checked against the live view and sent | +7.3 s |
| Shown on the phone; hands-free microphone closed for it (nobody speaking, no question lost) | +7.3 s |
| "Caution: armchair ahead of you." heard (Azure voice) | +10.2 s |
| Warning finished complete (2.2 s, not cut); Stop camera and microphone pressed | +12.4 s / +12.5 s |

After Stop nothing was spoken and the camera and microphone stayed off. One background analysis already running
finished 47 s later and its suggestion was correctly rejected (stale frame, no live view). Requests: **+2**, both
gemini-3.5-flash-lite background (the obstacle check and that analysis). The user estimated "about 4 s"; the
logged times above are the measured values (within the documented 5-25 s range). This morning the same kind of
obstacle was missed while only Groq could check; with Gemini available it was found on the first check.
Evidence: the team's local test records (not published).

Install command (already done; for a reinstall): 
`adb install -r WorldVoiceAI_FINAL-F1_2026-12-01.apk`
Rollback: the same with `WorldVoiceAI_FINAL_2026-11-30.apk` (add `-d` if Android refuses).

## 6. Git

- Published on GitHub on 2 Dec 2026 as one release commit on `main` and `feature/ai-backend`, tag `v1.0-final`.
  The application code is identical to the accepted final release (app `FINAL-F1-2026-12-01`, backend `4331353d49`).
- The F1 fix changed `LiveAskPanel.tsx`, `version.ts` and `tests/userStop.harness.cjs`.
- Excluded (git-ignored): `.env` files, API keys, `backend/storage/` (databases, frames, logs, ledgers, test evidence,
  controlled-test scripts), APKs, recordings, caches, `node_modules`.
- Secrets audit of the staged files before each commit: no key values, no access code, no e-mail address.

## 7. APK locations

Kept outside the repository (not published):
FINAL-F1 `WorldVoiceAI_FINAL-F1_2026-12-01.apk` MD5 `684EF0FAF166E00BEA4F5DEA34A17540` (installed);
FINAL `WorldVoiceAI_FINAL_2026-11-30.apk` MD5 `4BDE38457A7958C455EEB965C17337D3` (rollback);
APK #12 `2A60E1150E97D6E0BA93C81F4BDCA992`; APK #11 `D13775439CC1D54714F83ECE555D415E`; APK #10 `AED9A86F7AFEE379413AD9E807C28F72`.

## 8. Documentation changes (1 Dec 2026)

- `README.md`: F1 row in "Additional features"; final build label; test counts (9/9 mobile, 306/306); phone-acceptance
  and Groq-only limitation notes (plus the earlier final-release changes).
- `backend/ARCHITECTURE.md`: Stop Camera now also cancels the question in flight / stops the answer; 15-s rule kept.
- `PRESENTATION.md`: build label; demo step 14 (Stop) expected result.
- `backend/RUNNING.md`, `.env.example`: as in the final release (unchanged today).

## 9. Known limitations

- Not a navigation safety device: warnings can be late (5-25 s measured) or missed; it never says "safe".
- Obstacle checks depend on free cloud quotas: when the Gemini models' background share is used up, paused or at the
  provider's daily limit, Groq alone checks and can miss obstacles Gemini finds (1 Dec: armchair, open doorway).
- Free-tier quotas: 500 Gemini requests per model per day (background work stops using a model at 250 / 150 left);
  gemini-3.5-flash's provider limit is lower and was reached on 1 Dec; Gemini TTS (Fola) ~10 answers per day.
- The camera keeps the backend analysing frames (~5-8 requests/min, more during long readings) and that analysis
  continues briefly after the app is closed.
- Hands-free cannot tell who is being spoken to; side conversation or room noise may be sent (most is rejected
  locally without any AI request).
- A question already sent when Stop is pressed is still processed by the laptop (1 request) - the phone never plays it.
- Two identical obstacles in the same direction give one warning; page memory 30 minutes, complete readings only.
- Face blurring is slower than its 150-ms target when the laptop CPU is heavily loaded.
- Network: phone and laptop must be Wi-Fi clients of a network that allows device-to-device traffic.
- Spoken prompts use Lebanese Arabic until the first answer after the app starts (app default language).
- Course specification PDF: re-checked on 1 Dec (found on the laptop); all requirements and both bonus items are
  covered. Open item: the PDF asks for user **feedback** in the test results; only the team's own phone tests exist.

## 10. Exact remaining actions

1. ~~The final real-world Caution check after 10:00~~ - **done, PASS** (section 5). Nothing remains for the assistant.
2. ~~Fill in the team table in `README.md`~~ - done 1 Dec (Mohammad Ali Atriss, Adam Shames).
3. ~~Publish on GitHub~~ - done 2 Dec (tag `v1.0-final`).
4. **User:** record the backup video and test the exact demo network the day before (`PRESENTATION.md`).

## 11. After the release: recorded demonstrations and investigations (1-2 Dec 2026, no code changed)

Evidence: the team's local test records (git-ignored, not published). Builds unchanged (`FINAL-F1-2026-12-01`, `4331353d49`).

- Recorded demos (23:46-00:53): 21 answered questions; first word median **9.7 s** (8.0-13.7 s) on the phone with the Azure
  voice (laptop benchmark 4.1 s). OCR, scene descriptions, memory answers, page reading and Lebanese passed; Stop camera passed;
  hands-free: 42 recordings, 21 rejected locally, 21 real questions.
- **Failures found:** "Read the first page that I presented" returned the second page (pages are listed newest first - ask by
  content); one time estimate "about a minute" for a 146-s-old scene.
- **Caution:** first warnings 7.1-10.2 s in 6 trials; 21.8 s and 55.9 s when correct detections were discarded after camera
  movement; two door-only attempts missed (frame from before the camera start, 45-s repeat rule, dark scene); a door behind a chair
  was seen but not listed as an obstacle by the AI. Noisy room (1 Dec evening): side conversations answered; obstacle checks
  paused 39 % of camera time while questions were processed.
- **Proposed, NOT implemented:** skip frames captured before the camera start; reset the 45-s rule on camera start; re-check the
  live view at once after a movement rejection; let obstacle checks run during questions; label pages in reading order.
- User feedback from independent testers: **not collected**.
