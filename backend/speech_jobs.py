"""
Continuous speech delivery: one answer = one audio stream.

WHY THIS EXISTS (root cause of the audio cuts)
----------------------------------------------
Real-device tests showed the voice cutting out even on
REPLAY of fully downloaded audio. The audio data was
verified sample-exact (benchmark in BENCHMARK_REPORT.md),
so the cuts came from playback: the app played 9 separate
WAV files through 9 separate native players. At every
boundary expo-audio released Android audio focus (no
player was playing for an instant), then re-requested it
for the next player, which also had to start its own
audio output. Those hand-offs are audible.

The fix is architectural: the phone plays ONE continuous
WAV stream through ONE player, so there are no boundaries.

  POST /tts/jobs              -> starts generation now, returns an id
  GET  /tts/jobs/{id}         -> status (progress, errors, metrics)
  GET  /tts/jobs/{id}/audio   -> one WAV stream (live, or complete for replay)

START POLICY ("smooth", default)
--------------------------------
If audio is generated slower than real time (Gemini free
tier measured 0.63x on the phone), any player WILL run out
of audio unless playback starts with enough reserve. Instead
of a fixed buffer, the server measures the real generation
rate r and starts as soon as

    audio_ready >= estimated_total * (1 - r)

which is the minimum mathematically sufficient for zero
interruptions. With a provider faster than real time
(r >= 1) this is ~1.0 s, i.e. no extra wait at all.
"fast" starts after 1.0 s regardless (may interrupt).

Replay: the same URL serves the cached audio as one
complete WAV, instantly, with no API request.
"""

import asyncio
import os

import httpx
import struct
import time
import uuid

from collections import OrderedDict
from typing import AsyncIterator

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response, StreamingResponse

import config
from neterrors import is_network_error, probably_offline
import tts_providers
import tts_service
from tts_service import (
    BYTES_PER_SECOND,
    CHANNELS,
    SAMPLE_RATE,
    SAMPLE_WIDTH,
    TTSError,
    TTSRequest,
)


router = APIRouter(tags=["Continuous Speech"])

MIN_START_SECONDS = 1.0
# DEVICE TEST ONLY, off by default (0): an Azure ANSWER fails with 504 after this many seconds of
# audio, like the APK #10 S3 internet cut, so the phone's "answer interrupted" path can be tested
# on the phone without cutting the router. Set only in a test backend's own process environment.
FAULT_CUT_AFTER_S = float(os.getenv("WV_FAULT_TTS_CUT_AFTER_S", "0") or 0)

# Obstacle warnings: Azure is used if its complete audio is ready within this time, else Piper.
WARNING_AZURE_WINDOW_S = float(os.getenv("WV_WARNING_AZURE_WINDOW", "3.0"))
# A late Azure warning voice may finish in the background (bounded) to be cached for the next
# identical warning; the cache holds Azure audio only, in memory (lost on restart).
WARNING_AZURE_BACKGROUND_S = float(os.getenv("WV_WARNING_AZURE_BACKGROUND", "20"))
WARNING_CACHE_MAX = 50
_warning_cache: "OrderedDict[tuple, bytes]" = OrderedDict()     # (text, language, azure voice) -> PCM
_warning_inflight: dict = {}                                    # same key -> the Azure task making it
EXO_START_BUFFER = 1.0          # media3 DefaultLoadControl.DEFAULT_BUFFER_FOR_PLAYBACK_MS (1000)
RATE_MEASURE_SECONDS = 1.2      # audio needed before trusting a rate
RECENT_WINDOW_SECONDS = 3.0     # window for the burst-proof rate
SAFETY_FACTOR = 1.12            # margin for rate fluctuation
JOIN_SILENCE_KEEP = 0.25        # max silence kept on each side of a join
MAX_JOBS = 24
JOB_TTL_SECONDS = 60 * 60

# Seconds of speech per character, learned from finished
# jobs (starting values measured on Fola output).
_seconds_per_char: dict[str, float] = {
    "ar-LB": 0.080,
    "ar": 0.080,
    "en": 0.065,
    "fr": 0.065,
    "und": 0.075,
}

# Learned provider behaviour (exponential moving averages),
# used to predict parts that have not produced audio yet.
# Per provider: a fast provider must not inherit Gemini's slow history.
_learned: dict[str, dict[str, float]] = {
    "gemini": {"rate": 0.63, "first_audio": 2.5},
    "elevenlabs": {"rate": 2.0, "first_audio": 0.6},
    "azure": {"rate": 2.0, "first_audio": 0.6},
    "file": {"rate": 1.0, "first_audio": 1.0},
}


def _stats(provider: str) -> dict[str, float]:
    return _learned.setdefault(provider, {"rate": 1.0, "first_audio": 1.5})


def split_into_parts(text: str, parts: int) -> list[str]:
    """
    Sentence-aligned split for parallel generation. The first
    part is short (fast first audio); the rest is balanced.
    Short answers are never split (no extra quota).
    """
    if parts <= 1 or len(text) < 120:
        return [text]

    sentences = [s for s in tts_service._SENTENCE_END.split(text.strip()) if s.strip()]  # noqa: SLF001
    if len(sentences) < 2:
        return [text]

    first, rest = sentences[0].strip(), [s.strip() for s in sentences[1:]]
    while rest and len(first) < 40:
        first = f"{first} {rest.pop(0)}"
    if not rest:
        return [text]

    # Fill parts 2..N in order, each about the same length.
    groups = max(1, min(parts - 1, len(rest)))
    target = sum(len(s) for s in rest) / groups
    out, current = [first], ""
    for sentence in rest:
        if current and len(current) >= target and len(out) < groups:
            out.append(current)
            current = sentence
        else:
            current = f"{current} {sentence}".strip()
    out.append(current)
    return out


def _leading_silence_bytes(pcm: bytes | bytearray, limit_bytes: int) -> int:
    """Bytes of near-silence at the start (scanned up to limit)."""
    window = int(BYTES_PER_SECOND * 0.02) // SAMPLE_WIDTH * SAMPLE_WIDTH
    offset = 0
    while offset + window <= min(len(pcm), limit_bytes):
        if tts_service._window_energy(pcm, offset) >= 300:  # noqa: SLF001
            break
        offset += window
    return offset


def _trailing_silence_bytes(pcm: bytes | bytearray) -> int:
    window = int(BYTES_PER_SECOND * 0.02) // SAMPLE_WIDTH * SAMPLE_WIDTH
    end = len(pcm) - len(pcm) % SAMPLE_WIDTH
    offset = end
    while offset - window >= 0:
        if tts_service._window_energy(pcm, offset - window) >= 300:  # noqa: SLF001
            break
        offset -= window
    return end - offset


class _TooSlow(Exception):
    """The provider could not start playback before the switch deadline."""


class SpeechPart:

    def __init__(self, index: int, text: str):
        self.index = index
        self.text = text
        self.pcm = bytearray()
        self.started_at: float | None = None
        self.first_audio_at: float | None = None
        self.finished_at: float | None = None
        self.done = False
        self.trimmed_lead = False
        self.arrivals: list[tuple[float, int]] = []

    def audio_seconds(self) -> float:
        return len(self.pcm) / BYTES_PER_SECOND

    def record_arrival(self) -> None:
        now = time.perf_counter()
        self.arrivals.append((now, len(self.pcm)))
        # Keep ~10 s of history.
        while len(self.arrivals) > 2 and now - self.arrivals[0][0] > 10:
            self.arrivals.pop(0)

    def rate(self) -> float | None:
        """
        Conservative generation rate: the SLOWER of the average
        since first audio and the rate over the last 3 s.
        Providers can deliver audio in bursts; an average that
        includes an early burst would start playback too soon
        (a likely cause of the stall at 0.27 s on the phone).
        """
        if self.first_audio_at is None or self.audio_seconds() < RATE_MEASURE_SECONDS:
            return None
        end = self.finished_at if self.done else time.perf_counter()
        elapsed = end - self.first_audio_at
        if elapsed <= 0.2:
            return None
        average = self.audio_seconds() / elapsed
        if self.done:
            return average

        now = time.perf_counter()
        window_start = next(
            ((t, b) for t, b in self.arrivals if now - t <= RECENT_WINDOW_SECONDS),
            None,
        )
        if window_start is None or now - window_start[0] < 1.0:
            return average
        recent = (len(self.pcm) - window_start[1]) / BYTES_PER_SECOND / (now - window_start[0])
        return min(average, recent)


# ========================================
# JOB
# ========================================

def warning_cache_key(text: str, language: str) -> tuple:
    """Exact text + language + the Azure voice that would speak it."""
    locale, voice = tts_providers.AZURE_VOICES.get(language, tts_providers.AZURE_VOICES["und"])
    return (text.strip(), language, config.AZURE_VOICE_OVERRIDES.get(language, voice))


async def _collect_voice(provider: str, text: str, language: str) -> bytes:
    pcm = bytearray()
    async for piece in tts_providers.stream_pcm(text, language, provider=provider):
        pcm += piece
    if not pcm:
        raise TTSError(502, f"{provider} returned no audio.", True)
    return bytes(pcm)


def _warning_azure_task(key: tuple, text: str, language: str) -> "asyncio.Future":
    """ONE Azure generation per warning text at a time (a repeat while it runs shares it), bounded
    by WARNING_AZURE_BACKGROUND_S; on success its audio is saved for identical warnings."""
    running = _warning_inflight.get(key)
    if running is not None and not running.done():
        return running
    task = asyncio.ensure_future(asyncio.wait_for(_collect_voice("azure", text, language),
                                                  WARNING_AZURE_BACKGROUND_S))
    _warning_inflight[key] = task

    def finished(t: "asyncio.Future") -> None:
        if _warning_inflight.get(key) is t:
            del _warning_inflight[key]
        if t.cancelled() or t.exception() is not None:   # failures are never cached
            return
        _warning_cache[key] = t.result()
        _warning_cache.move_to_end(key)
        while len(_warning_cache) > WARNING_CACHE_MAX:
            _warning_cache.popitem(last=False)

    task.add_done_callback(finished)
    return task


VOICE_WARMUP_WAIT_S = 60.0                      # how long to wait for the local voices to be loaded
VOICE_WARMUP_SYNTH_S = 15.0                     # bound per warm-up sentence
_WARMUP_TEXTS = {"ar-LB": "تجربة.", "en": "Test.", "fr": "Essai."}


async def warm_up_voices() -> dict:
    """
    Background, after startup: make the EMERGENCY voice (Piper) fast for the first warning.
    Measured (bench_piper_warmup.py / bench_piper_coldstart.py): the voices are already LOADED at
    sidecar start, but the first warning after a restart took 1.61 s (then 0.33-0.37 s) - the
    backend's first local request creates its HTTP client (1.30 s vs 0.49 s) and each voice's first
    synthesis is slower (Arabic 0.76 s vs 0.31 s). So: wait until the voices are loaded, synthesise
    one short throw-away sentence per language through the normal local path (the audio is
    discarded: no speech job, nothing reaches the phone), and create the Azure HTTP client object
    (no request is sent). Bounded; any failure only logs - the backend works exactly as before.
    """
    import local_ai
    from tts_service import _client as azure_http_client

    result: dict = {"azure_client": False, "voices": {}}
    if tts_providers._configured("azure"):          # noqa: SLF001 - object only, no network request
        azure_http_client()
        result["azure_client"] = True
    if not local_ai.SIDECAR_URL:
        result["skipped"] = "no local voice service configured"
        return result
    deadline = time.perf_counter() + VOICE_WARMUP_WAIT_S
    while True:
        try:
            r = await local_ai._client().get(f"{local_ai.SIDECAR_URL}/health", timeout=2.0)   # noqa: SLF001
            if r.status_code == 200 and len(r.json().get("voices_loaded", [])) >= len(_WARMUP_TEXTS):
                break
        except (httpx.HTTPError, ValueError):
            pass
        if time.perf_counter() >= deadline:
            result["skipped"] = f"local voices not ready within {VOICE_WARMUP_WAIT_S:.0f} s"
            print(f"[VOICE WARM-UP] {result['skipped']}", flush=True)
            return result
        await asyncio.sleep(1.0)
    for language, text in _WARMUP_TEXTS.items():
        t = time.perf_counter()
        try:
            await asyncio.wait_for(local_ai.speak_pcm(text, language), VOICE_WARMUP_SYNTH_S)   # audio discarded
            result["voices"][language] = round(time.perf_counter() - t, 2)
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - warm-up is best effort
            result["voices"][language] = f"failed: {type(error).__name__}"
    print(f"[VOICE WARM-UP] {result}", flush=True)
    return result


async def cancel_warning_voices() -> None:
    """Server shutdown: stop background Azure warning voices and wait for them (no orphans)."""
    tasks = [t for t in _warning_inflight.values() if not t.done()]
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    _warning_inflight.clear()


class SpeechJob:

    def __init__(self, text: str, language: str, switch_after: float | None = None, warning: bool = False):
        self.warning = warning                # obstacle warning: Azure vs Piper race (_run_warning)
        self.id = uuid.uuid4().hex
        self.text = text
        self.language = language
        # Seconds the preferred voice may take before the answer moves to
        # the next approved voice (live answers use a shorter deadline).
        self.switch_after = config.TTS_SWITCH_AFTER if switch_after is None else switch_after
        # One provider for the WHOLE answer (never mixed).
        self.provider = tts_providers.choose_provider() or tts_providers.provider_name()
        self.created = time.time()
        self.started = time.perf_counter()
        self.pcm = bytearray()                 # contiguous, playable audio
        self.done = False
        self.error: tuple[int, str] | None = None
        self.retry_after_s: float | None = None
        self.model: str | None = None
        self.first_audio_at: float | None = None
        self.finished_at: float | None = None
        self.stream_started_at: float | None = None
        self._ready_at: float | None = None          # first moment a live stream could start
        # Latency diagnosis: every voice tried for this answer, outcome, seconds.
        self.attempts: list[dict] = []
        self._changed = asyncio.Event()

        texts = split_into_parts(text, config.TTS_SPLIT)
        self.parts = [SpeechPart(i, t) for i, t in enumerate(texts)]
        self._assembled_part = 0              # part currently being appended
        self._assembled_offset = 0            # bytes of that part already appended

        self.task = asyncio.create_task(self._run_warning() if warning else self._run())

    # ---------- generation ----------

    async def _run(self) -> None:
        try:
            # Approved providers after the chosen one, in order.
            # A switch is ONLY allowed before any audio of this
            # answer exists, so the user never hears two voices
            # in one answer.
            order = config.TTS_PROVIDERS
            start = order.index(self.provider) if self.provider in order else 0
            candidates = [self.provider] + [
                name for name in order[start + 1:]
                if name != self.provider
                and tts_providers._configured(name)  # noqa: SLF001
                and not tts_providers.provider_blocked_for(name)
            ]

            if probably_offline() and "piper" in candidates:
                # No internet right now: the cloud voices cannot answer; use the local one.
                candidates = ["piper"]
            for attempt, provider in enumerate(candidates):
                self.provider = provider
                # Same model for every part of this answer.
                model = tts_providers.choose_model(provider)
                self.model = model
                has_next = attempt < len(candidates) - 1
                tried_at = time.perf_counter()
                try:
                    await self._generate_with_deadline(model, has_next)
                    self.attempts.append({"provider": provider, "outcome": "spoke",
                                          "start_s": round(tried_at - self.started, 2),
                                          "s": round(time.perf_counter() - tried_at, 2)})
                    _count(provider, "spoke")
                    break
                except Exception as raw_error:  # noqa: BLE001
                    if not isinstance(raw_error, (TTSError, _TooSlow)) and not is_network_error(raw_error):
                        raise
                    # No internet / connection reset: try the next approved voice
                    # (not blocked like a bad key: back as soon as the network is).
                    error = (raw_error if isinstance(raw_error, (TTSError, _TooSlow))
                             else TTSError(599, f"network: {type(raw_error).__name__}", True))
                    nothing_played = self.stream_started_at is None
                    if not nothing_played or not has_next:
                        if isinstance(error, _TooSlow):
                            continue          # cannot happen (no next), keep going
                        raise
                    if isinstance(error, TTSError) and error.status in {401, 403, 503}:
                        # Bad key / access problem: avoid retrying it on every answer.
                        tts_providers.block_provider(provider, 600, f"error {error.status}")
                    self.attempts.append({"provider": provider, "start_s": round(tried_at - self.started, 2),
                                          "outcome": "too slow" if isinstance(error, _TooSlow)
                                          else f"error {error.status}",
                                          "s": round(time.perf_counter() - tried_at, 2)})
                    _count(provider, outcome_kind(error))
                    reason = (
                        f"not ready after {self.switch_after:.1f} s"
                        if isinstance(error, _TooSlow)
                        else f"failed ({error.status} {error.message})"
                    )
                    print(
                        f"[SPEECH JOB {self.id[:6]}] {provider} {reason} before anything "
                        f"was played; using next approved provider {candidates[attempt + 1]}",
                        flush=True,
                    )
                    self._reset_audio()

            if not self.pcm:
                raise TTSError(502, "No speech audio was generated.", True)

        except TTSError as error:
            self.error = (error.status, error.message)
            self.retry_after_s = getattr(error, "retry_after", None)
        except asyncio.CancelledError:
            self.error = (499, "Cancelled.")
            raise
        except Exception as error:  # never crash the server
            print(f"[SPEECH JOB ERROR] {type(error).__name__}: {error}", flush=True)
            self.error = (502, "Natural speech generation failed.")
        finally:
            self.done = True
            self.finished_at = time.perf_counter()
            self._assemble(final=True)
            self._learn()
            self._log_summary()
            self._notify()

    async def _run_warning(self) -> None:
        """
        Obstacle warning (normal answers never come here). Azure is the preferred voice (Rami /
        Andrew / Henri by language); Piper is the emergency fallback.
          - Saved Azure audio for this exact text + language + voice: used at once (no request).
          - Otherwise Azure and Piper are generated together: Azure if its COMPLETE audio is ready
            within WARNING_AZURE_WINDOW_S, else the Piper audio at the deadline (at once if Azure
            fails). A late Azure keeps going in the background (bounded) and is SAVED for the next
            identical warning - it is never played for this one.
        Exactly one voice's audio becomes this job's audio (one finished file).
        """
        key = warning_cache_key(self.text, self.language)
        cached = _warning_cache.get(key)
        piper_task = azure_task = None
        try:
            if cached is not None:
                _warning_cache.move_to_end(key)
                self._deliver_warning("azure", cached, "cached")
                return
            piper_task = asyncio.ensure_future(_collect_voice("piper", self.text, self.language))
            if tts_providers._configured("azure") and not tts_providers.provider_blocked_for("azure"):  # noqa: SLF001
                azure_task = _warning_azure_task(key, self.text, self.language)
            if azure_task is not None:
                wait = max(0.0, WARNING_AZURE_WINDOW_S - (time.perf_counter() - self.started))
                # shield: this job giving up never cancels the shared Azure task (it may fill the cache)
                shielded = asyncio.shield(azure_task)
                # Its result/error is read from azure_task itself; mark the wrapper's as handled.
                shielded.add_done_callback(lambda f: f.cancelled() or f.exception())
                await asyncio.wait({shielded}, timeout=wait)
                if azure_task.done() and not azure_task.cancelled() and azure_task.exception() is None:
                    self._deliver_warning("azure", azure_task.result(), "spoke")
                    return
                error = azure_task.exception() if azure_task.done() and not azure_task.cancelled() else None
                self.attempts.append({"provider": "azure", "start_s": 0.0,
                                      "outcome": (f"error {getattr(error, 'status', type(error).__name__)}" if error
                                                  else "too slow (finishing in background for the cache)"),
                                      "s": round(time.perf_counter() - self.started, 2)})
            self._deliver_warning("piper", await piper_task, "spoke")
        except asyncio.CancelledError:
            self.error = (499, "Cancelled.")
            raise
        except Exception as error:  # noqa: BLE001 - never crash the server
            print(f"[SPEECH JOB {self.id[:6]}] warning voice failed: {type(error).__name__}: {error}", flush=True)
            self.error = (502, "Warning speech could not be generated.")
        finally:
            if piper_task is not None:                 # Piper not used / not needed: stop and wait for it
                if not piper_task.done():
                    piper_task.cancel()
                await asyncio.gather(piper_task, return_exceptions=True)
            self.done = True
            self.finished_at = time.perf_counter()
            self._notify()

    def _deliver_warning(self, provider: str, audio: bytes, outcome: str) -> None:
        self.attempts.append({"provider": provider, "start_s": 0.0, "outcome": outcome,
                              "s": round(time.perf_counter() - self.started, 2)})
        self.provider = provider
        self.first_audio_at = time.perf_counter()
        self.pcm = bytearray(audio)                    # ONE voice, complete -> one finite file

    async def _generate_with_deadline(self, model: str | None, has_next: bool) -> None:
        """
        Generate all parts. If another approved provider exists and
        this one cannot START playback (ready_to_start) within
        WV_TTS_SWITCH_AFTER seconds, give up on it while nothing has
        been played, so the answer moves to the faster provider.
        """
        task = asyncio.ensure_future(
            asyncio.gather(*(self._run_part(part, model) for part in self.parts))
        )
        deadline = (
            time.perf_counter() + self.switch_after
            if has_next and self.switch_after > 0
            else None
        )
        try:
            while not task.done():
                if deadline is not None:
                    if self.stream_started_at is not None or (self.pcm and self.ready_to_start()):
                        deadline = None                 # this provider is fast enough
                    elif time.perf_counter() >= deadline:
                        raise _TooSlow()
                await self.wait_for_change(0.25)
            await task
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    def _reset_audio(self) -> None:
        """Discard all generated audio (only before anything was played)."""
        for part in self.parts:
            part.pcm.clear()
            part.done = False
            part.started_at = part.first_audio_at = part.finished_at = None
            part.trimmed_lead = False
            part.arrivals.clear()
        self.pcm.clear()
        self._assembled_part = 0
        self._assembled_offset = 0
        self.first_audio_at = None

    async def _run_part(self, part: SpeechPart, model: str | None) -> None:
        attempts = 0
        while True:
            attempts += 1
            part.started_at = time.perf_counter()
            try:
                async for piece in tts_providers.stream_pcm(
                    part.text,
                    self.language,
                    on_model=self._set_model,
                    models=[model] if model else None,
                    part=(part.index, len(self.parts)),
                    provider=self.provider,
                ):
                    now = time.perf_counter()
                    if part.first_audio_at is None:
                        part.first_audio_at = now
                    if self.first_audio_at is None:
                        self.first_audio_at = now
                        print(
                            f"[SPEECH JOB {self.id[:6]}] first audio "
                            f"{now - self.started:.2f} s ({self.provider})",
                            flush=True,
                        )
                    part.pcm.extend(piece)
                    part.record_arrival()
                    self._assemble()
                    self._notify()
                    if (FAULT_CUT_AFTER_S > 0 and self.provider == "azure" and not self.warning
                            and self.generated_seconds() >= FAULT_CUT_AFTER_S):
                        # DEVICE TEST ONLY (off unless the test backend sets it): the APK #10 S3 cut.
                        raise TTSError(504, "Azure speech timed out. (test fault)", False)
                part.done = True
                part.finished_at = time.perf_counter()
                if len(part.pcm) % SAMPLE_WIDTH:
                    del part.pcm[-1]
                self._assemble()
                self._notify()
                return
            except TTSError as error:
                # Restart a part only before it produced audio;
                # quota errors are never retried.
                if (
                    part.pcm
                    or not error.retryable
                    or error.status == 429
                    or attempts > config.TTS_RETRIES
                ):
                    raise
                await asyncio.sleep(0.8 * attempts)

    def _assemble(self, final: bool = False) -> None:
        """
        Append newly available audio to the single playable
        stream, strictly in part order. At each join, silence
        is reduced to a natural sentence pause.
        """
        keep = int(BYTES_PER_SECOND * JOIN_SILENCE_KEEP) // SAMPLE_WIDTH * SAMPLE_WIDTH

        while self._assembled_part < len(self.parts):
            part = self.parts[self._assembled_part]

            # Trim excessive leading silence of a following
            # part once enough of it is known.
            if self._assembled_part > 0 and not part.trimmed_lead:
                if not part.done and len(part.pcm) < BYTES_PER_SECOND:
                    return
                lead = _leading_silence_bytes(part.pcm, BYTES_PER_SECOND)
                self._assembled_offset = max(0, lead - keep)
                part.trimmed_lead = True

            usable = len(part.pcm) - len(part.pcm) % SAMPLE_WIDTH
            is_last = self._assembled_part == len(self.parts) - 1

            if part.done and not is_last:
                # Trim excessive trailing silence before the join.
                trail = _trailing_silence_bytes(part.pcm)
                usable = max(self._assembled_offset, usable - max(0, trail - keep))

            if usable > self._assembled_offset:
                self.pcm.extend(part.pcm[self._assembled_offset:usable])
                self._assembled_offset = usable

            if not part.done:
                return

            self._assembled_part += 1
            self._assembled_offset = 0

    def _set_model(self, model: str) -> None:
        self.model = model

    def _notify(self) -> None:
        self._changed.set()
        self._changed = asyncio.Event()

    async def wait_for_change(self, timeout: float) -> None:
        event = self._changed
        try:
            await asyncio.wait_for(event.wait(), timeout)
        except asyncio.TimeoutError:
            pass

    # ---------- measurements ----------

    def audio_seconds(self) -> float:
        return len(self.pcm) / BYTES_PER_SECOND

    def generated_seconds(self) -> float:
        return sum(p.audio_seconds() for p in self.parts)

    def generation_rate(self) -> float | None:
        """Total audio produced per second (all parts together)."""
        if self.first_audio_at is None:
            return None
        end = self.finished_at if self.done else time.perf_counter()
        elapsed = end - self.first_audio_at
        if self.generated_seconds() < RATE_MEASURE_SECONDS or elapsed <= 0.2:
            return None
        return self.generated_seconds() / elapsed

    def _part_estimate(self, part: SpeechPart) -> float:
        if part.done:
            return part.audio_seconds()
        known = tts_providers.expected_duration(
            part.text, (part.index, len(self.parts)), self.provider
        )
        if known:
            return max(part.audio_seconds(), known)
        per_char = _seconds_per_char.get(self.language, 0.075)
        return max(part.audio_seconds(), len(part.text) * per_char)

    def estimated_total_seconds(self) -> float:
        return sum(self._part_estimate(p) for p in self.parts)

    def _measured_rate(self) -> float | None:
        rates = [r for r in (p.rate() for p in self.parts) if r]
        return min(rates) if rates else None

    def ready_to_start(self) -> bool:
        """
        Start now only if a forward simulation predicts that
        playback will never overtake the available audio.
        """
        if self.done:
            return bool(self.pcm)
        if config.TTS_START_POLICY == "fast":
            return self.audio_seconds() >= MIN_START_SECONDS
        if self.audio_seconds() < min(MIN_START_SECONDS, self.estimated_total_seconds()):
            return False

        measured = self._measured_rate()
        if measured is None:
            return False

        now = time.perf_counter()
        rate = measured / SAFETY_FACTOR
        first_latency = _stats(self.provider)["first_audio"]

        # Predicted audio of each part at future time t (seconds from now).
        plans = []
        for part in self.parts:
            estimate = self._part_estimate(part)
            have = part.audio_seconds()
            part_rate = (part.rate() or measured) / SAFETY_FACTOR
            if part.first_audio_at is None:
                begun = part.started_at or now
                wait = max(0.0, first_latency - (now - begun))
            else:
                wait = 0.0
            plans.append((estimate, have, part_rate if part.first_audio_at else rate, wait))

        def contiguous(t: float) -> float:
            total = 0.0
            for estimate, have, part_rate, wait in plans:
                available = min(estimate, have + part_rate * max(0.0, t - wait))
                total += available
                if available < estimate - 1e-6:
                    break
            return total

        total = sum(p[0] for p in plans)
        step = 0.05

        # ExoPlayer itself waits for EXO_START_BUFFER seconds.
        t = 0.0
        while contiguous(t) < min(EXO_START_BUFFER, total) and t < 120:
            t += step
        play_start = t

        while t < play_start + total + 1:
            played = t - play_start
            if played >= total:
                return True
            if contiguous(t) + 1e-6 < min(total, played + 0.2):
                return False
            t += step
        return True

    def start_ok(self) -> bool:
        """
        May the phone's player start now? APK #6 phone test: every answer stuck on
        "Stop Speaking" was a LIVE stream (WAV header "6 hours", no length); finished
        audio (exact header + Content-Length) always ended with didJustFinish (all Piper
        answers, Azure 3b0f4a). So when the complete audio is due within
        TTS_FINITE_WAIT_S of the moment a live stream could start, the phone waits for
        it (measured: short Azure answers +1.1 s, bench_finite_audio.log). Longer
        generations (long readings, Fola) still start live at once; the phone's
        "past_end" rule covers them.
        """
        if self.done:
            return bool(self.pcm)
        if not self.pcm or not self.ready_to_start():
            return False
        now = time.perf_counter()
        if self._ready_at is None:
            self._ready_at = now
        # A fixed wait (the generation-rate estimate is too pessimistic this early:
        # measured, it never waited). Worst case +TTS_FINITE_WAIT_S, then live.
        return now - self._ready_at >= config.TTS_FINITE_WAIT_S

    def _learn(self) -> None:
        if self.error or self.provider == "file":
            return
        for part in self.parts:
            if part.done and part.first_audio_at and part.started_at:
                stats = _stats(self.provider)
                stats["first_audio"] = round(
                    0.7 * stats["first_audio"] + 0.3 * (part.first_audio_at - part.started_at), 3)
            rate = part.rate()
            if rate:
                stats = _stats(self.provider)
                stats["rate"] = round(0.7 * stats["rate"] + 0.3 * rate, 3)
            if len(part.text) >= 40 and part.done:
                observed = part.audio_seconds() / len(part.text)
                old = _seconds_per_char.get(self.language, observed)
                _seconds_per_char[self.language] = round(0.7 * old + 0.3 * observed, 4)

    def status(self) -> dict:
        rate = self.generation_rate()
        return {
            "id": self.id,
            "provider": self.provider,
            "model": self.model,
            "language": self.language,
            "parts": len(self.parts),
            "done": self.done,
            # The phone opens its player only when this is
            # true, so a failed job never triggers player
            # retries against the audio URL.
            "ready_to_start": self.start_ok(),
            # True when the phone will receive a FINITE file (exact length in the header).
            "finite": self.done and bool(self.pcm),
            "error": None if not self.error else {
                "status": self.error[0],
                "message": self.error[1],
                "retry_after_s": None if self.retry_after_s is None
                else round(self.retry_after_s),
            },
            "audio_seconds": round(self.audio_seconds(), 2),
            # APK #10 (S3): Azure timed out at 104 of ~114 s; the stream simply ended and the
            # phone reported a normal end. Audio + error = the answer is NOT complete.
            "incomplete": self.is_incomplete(),
            "estimated_total_seconds": round(self.estimated_total_seconds(), 2),
            "generation_rate": None if rate is None else round(rate, 3),
            "part_rates": [None if p.rate() is None else round(p.rate(), 3) for p in self.parts],
            "first_audio_s": None if self.first_audio_at is None
            else round(self.first_audio_at - self.started, 2),
            "stream_started_s": None if self.stream_started_at is None
            else round(self.stream_started_at - self.started, 2),
            "total_generation_s": None if self.finished_at is None
            else round(self.finished_at - self.started, 2),
            "start_policy": config.TTS_START_POLICY,
        }

    def is_incomplete(self) -> bool:
        """Generation stopped with an error AFTER audio existed: the end of the text is missing."""
        return bool(self.done and self.error and self.pcm and self.error[0] != 499)

    def _log_summary(self) -> None:
        s = self.status()
        print(
            f"[SPEECH JOB {self.id[:6]}] done | parts {s['parts']} | {s['audio_seconds']} s audio | "
            f"first {s['first_audio_s']} s | stream start {s['stream_started_s']} s | "
            f"total {s['total_generation_s']} s | rate x{s['generation_rate']} "
            f"(per part {s['part_rates']}) | error={s['error']}",
            flush=True,
        )
        if s["incomplete"]:
            print(f"[SPEECH JOB {self.id[:6]}] INCOMPLETE: {s['audio_seconds']} s of about "
                  f"{s['estimated_total_seconds']} s generated ({self.provider}); the phone tells the user",
                  flush=True)
            try:
                import diagnostics
                diagnostics.record("speech", "answer_incomplete", "", job=self.id[:6], provider=self.provider,
                                   audio_s=s["audio_seconds"], estimated_s=s["estimated_total_seconds"],
                                   chars=len(self.text), error=s["error"])
            except Exception:  # noqa: BLE001 - diagnostics never break speech
                pass


# ========================================
# JOB STORE (bounded, in memory)
# ========================================

_jobs: "OrderedDict[str, SpeechJob]" = OrderedDict()


def _prune() -> None:
    now = time.time()
    for job_id in list(_jobs):
        job = _jobs[job_id]
        if now - job.created > JOB_TTL_SECONDS and job.done:
            _jobs.pop(job_id)
    while len(_jobs) > MAX_JOBS:
        _, oldest = _jobs.popitem(last=False)
        if not oldest.done:
            oldest.task.cancel()


def create_job(text: str, language: str, switch_after: float | None = None, warning: bool = False) -> SpeechJob:
    _prune()
    job = SpeechJob(text, language, switch_after, warning=warning)
    _jobs[job.id] = job
    print(
        f"[SPEECH JOB {job.id[:6]}] {job.provider} | {language} | {len(text)} chars | "
        f"policy={config.TTS_START_POLICY}",
        flush=True,
    )
    return job


# Why each voice spoke or handed over, since the server started (System tab):
# distinguishes Fola's DAILY QUOTA from a per-minute RATE LIMIT, TOO SLOW for the
# live deadline, NETWORK problems and other errors.
VOICE_OUTCOMES: dict[str, dict[str, int]] = {}


def outcome_kind(error: Exception) -> str:
    if isinstance(error, _TooSlow):
        return "too_slow"
    status = getattr(error, "status", None)
    message = str(getattr(error, "message", "")).lower()
    if status == 429:
        return "daily_quota" if ("quota" in message and "available again" in message) else "rate_limit"
    if status == 599:
        return "network"
    return f"error_{status}"


def _count(provider: str, kind: str) -> None:
    book = VOICE_OUTCOMES.setdefault(provider, {})
    book[kind] = book.get(kind, 0) + 1


def job_summary(job_id: str) -> dict | None:
    """Voice used, voices skipped (and time lost on them), first audio after the job started."""
    job = _jobs.get(job_id)
    if job is None:
        return None
    return {"tts_provider": job.provider, "tts_attempts": job.attempts,
            "tts_first_audio_s": round(job.first_audio_at - job.started, 2) if job.first_audio_at else None}


def get_job(job_id: str) -> SpeechJob:
    job = _jobs.get(job_id)
    if job is None:
        raise HTTPException(404, "Speech job not found (expired or server restarted).")
    return job


def job_urls(job: SpeechJob) -> dict:
    return {
        "id": job.id,
        "audio_path": f"/tts/jobs/{job.id}/audio",
        "status_path": f"/tts/jobs/{job.id}",
    }


# ========================================
# WAV STREAM
# ========================================

# Placeholder data size for a live stream whose length is
# not known yet (~6 h). The stream simply ends when the
# speech ends. Replays of finished jobs use the exact size.
_LIVE_DATA_SIZE = 0x7FFFFF00


def wav_header(data_size: int) -> bytes:
    byte_rate = SAMPLE_RATE * CHANNELS * SAMPLE_WIDTH
    return b"".join([
        b"RIFF", struct.pack("<I", min(data_size + 36, 0xFFFFFFFF)), b"WAVE",
        b"fmt ", struct.pack("<IHHIIHH", 16, 1, CHANNELS, SAMPLE_RATE,
                             byte_rate, CHANNELS * SAMPLE_WIDTH, SAMPLE_WIDTH * 8),
        b"data", struct.pack("<I", data_size),
    ])


async def _stream_audio(job: SpeechJob) -> AsyncIterator[bytes]:
    # Hold the first byte until playback can run to the end
    # without stalling (see START POLICY above).
    while not job.start_ok():
        if job.done and not job.pcm:
            return          # failed before any audio: nothing to stream
        await job.wait_for_change(0.25)

    if job.stream_started_at is None:
        job.stream_started_at = time.perf_counter()
        log_warning_voice(job)
        print(
            f"[SPEECH JOB {job.id[:6]}] stream starts at "
            f"{job.stream_started_at - job.started:.2f} s with "
            f"{job.audio_seconds():.2f} s ready (rate x{job.generation_rate()})",
            flush=True,
        )

    sent = 0
    yield wav_header(len(job.pcm) if job.done else _LIVE_DATA_SIZE)

    while True:
        available = len(job.pcm) - (len(job.pcm) % SAMPLE_WIDTH)
        if available > sent:
            chunk = bytes(job.pcm[sent:available])
            sent = available
            yield chunk
            continue
        if job.done:
            return
        await job.wait_for_change(1.0)


# ========================================
# ENDPOINTS
# ========================================

# ========================================
# DEVELOPMENT-ONLY TEST CONTROL
# ========================================
#
# Active only when WV_TTS_PROVIDER=file (saved Fola audio,
# zero API quota). Switches between "normal" and "slow"
# generation between answers, without restarting:
#
#   GET  /dev/tts-test                 current settings
#   POST /dev/tts-test?rate=0.63       slow (free-tier speed)
#   POST /dev/tts-test?rate=1.5        normal / fast provider
#   POST /dev/tts-test?policy=fast     compare start policies

def _require_test_mode() -> None:
    if tts_providers.provider_name() != "file":
        raise HTTPException(404, "Not available (test mode is off).")


def _test_settings() -> dict:
    return {
        "provider": "file",
        "test_wav": config.TTS_TEST_WAV,
        "audio_seconds": round(tts_providers.expected_duration("") or 0, 2),
        "rate": config.TTS_TEST_RATE,
        "first_audio_s": config.TTS_TEST_FIRST_AUDIO,
        "start_policy": config.TTS_START_POLICY,
        "split": config.TTS_SPLIT,
    }


@router.get("/dev/tts-test")
async def get_test_settings():
    _require_test_mode()
    return _test_settings()


@router.post("/dev/tts-test")
async def set_test_settings(
    rate: float | None = None,
    first_audio: float | None = None,
    policy: str | None = None,
    split: int | None = None,
):
    _require_test_mode()
    if split is not None:
        config.TTS_SPLIT = min(3, max(1, split))
    if rate is not None:
        config.TTS_TEST_RATE = min(20.0, max(0.05, rate))
    if first_audio is not None:
        config.TTS_TEST_FIRST_AUDIO = min(30.0, max(0.0, first_audio))
    if policy in {"smooth", "fast"}:
        config.TTS_START_POLICY = policy
    print(f"[TTS TEST] settings changed: {_test_settings()}", flush=True)
    return _test_settings()


@router.get("/tts/quota")
async def tts_quota():
    """Which Fola models can be used now, and when blocked ones reset."""
    from tts_service import quota_state
    return {
        "next_answer_provider": tts_providers.choose_provider(),
        "providers": tts_providers.providers_state(),
        "gemini_models": quota_state(),
        # Since the server started: why each voice spoke or handed over.
        "outcomes": VOICE_OUTCOMES,
    }


@router.post("/tts/jobs")
async def create_speech_job(request: TTSRequest):
    text = request.text.strip()
    if not text:
        raise HTTPException(400, "Speech text cannot be empty.")
    # Obstacle warning: Azure and Piper generated together, Azure if complete within
    # WARNING_AZURE_WINDOW_S (_run_warning). Normal answers unchanged.
    job = create_job(text, request.language, None, warning=request.urgent)

    job.kind = "warning" if request.urgent else ""          # diagnostics only (log_warning_voice)
    return {**job_urls(job), **job.status()}


def log_warning_voice(job: "SpeechJob") -> None:
    """DIAGNOSTICS ONLY (no behaviour change): a warning's voice timeline, once, when its audio
    stream starts - every provider attempt (start, outcome, seconds), first audio, stream start."""
    if getattr(job, "kind", "") != "warning" or getattr(job, "_voice_logged", False):
        return
    job._voice_logged = True
    import diagnostics
    diagnostics.record("speech", "warning_voice", "", job=job.id[:6], provider=job.provider,
                       attempts=list(job.attempts),
                       first_audio_s=None if job.first_audio_at is None else round(job.first_audio_at - job.started, 2),
                       stream_start_s=None if job.stream_started_at is None
                       else round(job.stream_started_at - job.started, 2),
                       done=job.done)


@router.get("/tts/jobs/{job_id}")
async def speech_job_status(job_id: str):
    return get_job(job_id).status()


@router.get("/tts/jobs/{job_id}/audio")
async def speech_job_audio(job_id: str, request: Request):
    job = get_job(job_id)

    # Finished audio supports HTTP Range requests, so the phone
    # can RESUME at its last position after a network drop
    # instead of restarting the answer.
    range_header = request.headers.get("range", "")
    if job.done and job.pcm and range_header.startswith("bytes="):
        body = wav_header(len(job.pcm)) + bytes(job.pcm)
        try:
            first, _, last = range_header[6:].partition("-")
            start = int(first) if first else 0
            end = min(int(last), len(body) - 1) if last else len(body) - 1
        except ValueError:
            start, end = 0, len(body) - 1
        if start >= len(body) or start > end:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{len(body)}"})
        return Response(
            content=body[start:end + 1],
            status_code=206,
            media_type="audio/wav",
            headers={
                "Content-Range": f"bytes {start}-{end}/{len(body)}",
                "Accept-Ranges": "bytes",
                "Cache-Control": "no-store",
            },
        )

    # Fail fast with a real HTTP error if generation failed
    # before producing anything (e.g. quota reached).
    while not job.done and not job.start_ok():
        await job.wait_for_change(0.25)
    if job.error and not job.pcm:
        raise HTTPException(job.error[0] if job.error[0] >= 400 else 502, job.error[1])
    if job.done and job.pcm:
        # Complete audio: one finite file with its exact length (APK #6: ends reliably).
        if job.stream_started_at is None:
            job.stream_started_at = time.perf_counter()
            log_warning_voice(job)
        usable = len(job.pcm) - len(job.pcm) % SAMPLE_WIDTH
        return Response(content=wav_header(usable) + bytes(job.pcm[:usable]), media_type="audio/wav",
                        headers={"Cache-Control": "no-store", "X-TTS-Provider": job.provider,
                                 "Accept-Ranges": "bytes", "X-Finite": "1"})

    headers = {"Cache-Control": "no-store", "X-TTS-Provider": job.provider}
    if job.done:
        headers["Content-Length"] = str(44 + len(job.pcm) - len(job.pcm) % SAMPLE_WIDTH)
        headers["Accept-Ranges"] = "bytes"

    return StreamingResponse(
        _stream_audio(job),
        media_type="audio/wav",
        headers=headers,
    )
