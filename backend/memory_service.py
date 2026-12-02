"""
Visual memory: the spec's "Remember" step and multimedia database.

  live frames (2/s from stream_service)
     -> select useful frames   : sharp, new, informative     (Pillow)
     -> improve poor frames     : dark / soft frames enhanced (bonus)
     -> store                   : JPEG file + SQLite row (time, metrics)
     -> analyse in batches      : Gemini reads text (OCR), objects,
                                  caption, hazards - up to 4 frames
                                  per request, at most 1 request / 8 s
     -> index                   : multilingual embeddings (meaning)
                                  + SQLite FTS5 (keywords)
     -> retention               : frames older than 30 min deleted

Search: by time (timeline, "what did I just pass") and by meaning.
Devices: every phone (device_id) has its own frame selector, and all
reads can be limited to one device, so phones never see each other's
memory or questions.
Privacy: no face recognition; people are never identified; only a
downscaled copy of useful frames is kept, and only for 30 minutes.
"""

import asyncio
import contextlib
import io
import json
import math
import os
import sqlite3
import struct
import time
import uuid
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from google import genai
from google.genai import errors, types
from PIL import Image, ImageFilter, ImageOps, ImageStat
from pydantic import BaseModel, Field

import config
import hazards as hazard_rules
import groq_vision
import privacy
import diagnostics
import vision
from neterrors import probably_offline
from quota import budget

router = APIRouter(tags=["Visual Memory"])

STORE_DIR = Path(os.getenv("WV_MEMORY_DIR") or Path(__file__).resolve().parent / "storage" / "memory")
FRAMES_DIR = STORE_DIR / "frames"
DB_PATH = STORE_DIR / "memory.db"

RETENTION_S = float(os.getenv("WV_MEMORY_RETENTION_MIN", "30")) * 60
ANALYZE_EVERY_S = float(os.getenv("WV_MEMORY_ANALYZE_EVERY", "8"))
if os.getenv("WV_PRESENTATION_MODE", "0").strip() in {"1", "true", "yes"}:
    ANALYZE_EVERY_S = max(ANALYZE_EVERY_S, 15.0)           # presentation mode: conserve quota
BATCH_SIZE = int(os.getenv("WV_MEMORY_BATCH", "4"))
MAX_FRAMES = int(os.getenv("WV_MEMORY_MAX_FRAMES", "600"))
EMBED_MODEL = os.getenv("WV_EMBED_MODEL", "gemini-embedding-001")
EMBED_DIM = 768
MAX_ANALYSIS_ATTEMPTS = 3
# A "periodic refresh" frame within this many bits of an analysed frame of
# the same scene (last REUSE_WINDOW_S) reuses its analysis: no API request.
REUSE_BITS = int(os.getenv("WV_REUSE_BITS", "6"))
REUSE_WINDOW_S = 180.0
# Book-page memory (1 Dec 2026): two DIFFERENT text pages with the same layout are 1-3 bits apart
# (measured with dhash), so a page's analysis must never be copied to another frame: an analysis
# with more text than this is never reused (a short sign such as "EXIT" still is).
REUSE_MAX_TEXT_CHARS = 40
# A page read aloud (live "read this") is kept as its own memory record with the COMPLETE text.
READ_PAGE_SOURCE = "reading"
# Fast obstacle check on each new view (warnings must be timely; indexing can lag).
HAZARD_PROBE_INTERVAL_S = float(os.getenv("WV_HAZARD_PROBE_EVERY", "10"))
HAZARD_PROBE_DAILY_MAX = int(os.getenv("WV_HAZARD_PROBE_DAILY_MAX", "250"))

# Local-first: frames the local model has not reached after this many seconds
# go to the cloud (memory never falls behind while walking).
LOCAL_OVERFLOW_S = float(os.getenv("WV_LOCAL_OVERFLOW_S", "45"))

# Selection thresholds (calibrated on 320-px grayscale analysis images).
WINDOW_S = 1.5            # pick the sharpest sample in each 1.5 s window
NOVELTY_BITS = 10         # dHash distance (of 64) that counts as a new view
REFRESH_S = 20.0          # keep a frame at least every 20 s if still useful
MIN_SHARPNESS = 12.0      # absolute floor (variance of Laplacian)
SHARP_RATIO = 0.55        # and >= 55 % of the recent median sharpness
MIN_EDGES = 3.0           # mean edge strength: blank wall/ceiling below this
DARK_BELOW = 70.0         # mean brightness (0-255) that triggers enhancement
TOO_DARK = 18.0           # unusable even after enhancement


# ======================================================================
# 1. FRAME QUALITY (pure functions, unit-tested)
# ======================================================================

_LAPLACIAN = ImageFilter.Kernel((3, 3), [0, 1, 0, 1, -4, 1, 0, 1, 0], scale=1, offset=128)


def analysis_image(image: Image.Image) -> Image.Image:
    small = image.convert("L")
    small.thumbnail((320, 320))
    # Trim 2 px so edge filters do not see the image border as detail.
    w, h = small.size
    return small.crop((2, 2, w - 2, h - 2)) if w > 8 and h > 8 else small


def sharpness(gray: Image.Image) -> float:
    return float(ImageStat.Stat(gray.filter(_LAPLACIAN)).var[0])


def edge_density(gray: Image.Image) -> float:
    return float(ImageStat.Stat(gray.filter(ImageFilter.FIND_EDGES)).mean[0])


def brightness(gray: Image.Image) -> float:
    return float(ImageStat.Stat(gray).mean[0])


def dhash(gray: Image.Image) -> int:
    small = gray.resize((9, 8), Image.Resampling.BILINEAR)
    pixels = list(small.getdata())
    value = 0
    for row in range(8):
        for col in range(8):
            value = (value << 1) | (pixels[row * 9 + col] > pixels[row * 9 + col + 1])
    return value


def hamming(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


def enhance(image: Image.Image, light: float, sharp: float, baseline: float) -> tuple[Image.Image, list[str]]:
    """Bonus: improve dark or slightly soft frames before analysis."""
    steps = []
    out = image
    if light < DARK_BELOW:
        out = ImageOps.autocontrast(out, cutoff=1)
        gamma = 0.6 if light < 40 else 0.8
        out = out.point(lambda v: int(255 * ((v / 255) ** gamma)))
        steps.append("brightened")
    if baseline and sharp < 0.8 * baseline:
        out = out.filter(ImageFilter.UnsharpMask(radius=2, percent=90, threshold=3))
        steps.append("sharpened")
    return out, steps


class FrameSelector:
    """Keeps only useful frames: sharp, new and informative."""

    def __init__(self) -> None:
        self.window: list[dict] = []
        self.window_start = 0.0
        self.recent_sharpness: list[float] = []
        self.last_kept_hash: int | None = None
        self.last_kept_at = 0.0
        self.last_rejection: str | None = None
        self.stats = {"seen": 0, "kept": 0, "blurry": 0, "duplicate": 0, "uninformative": 0, "too_dark": 0}

    def baseline(self) -> float:
        if not self.recent_sharpness:
            return 0.0
        values = sorted(self.recent_sharpness)
        return values[len(values) // 2]

    def offer(self, image: Image.Image, at: float) -> dict | None:
        """Feed one sample; returns a chosen candidate (dict) or None."""
        gray = analysis_image(image)
        # Sharpness and edges are measured on a contrast-normalised
        # copy: otherwise a dim but perfectly focused frame scores
        # like a blurry one (Laplacian variance scales with contrast^2).
        normalised = ImageOps.autocontrast(gray, cutoff=1)
        sample = {
            "image": image, "at": at, "sharpness": sharpness(normalised),
            "edges": edge_density(normalised), "brightness": brightness(gray), "hash": dhash(gray),
            "rejected": None,
        }
        self.stats["seen"] += 1
        self.recent_sharpness = (self.recent_sharpness + [sample["sharpness"]])[-40:]

        # Close the previous window BEFORE adding this sample, so a
        # window never mixes samples from different moments (e.g. a
        # leftover sample from an earlier scene after a pause).
        result = None
        if self.window and at - self.window_start >= WINDOW_S:
            best = max(self.window, key=lambda s: s["sharpness"])
            self.window = []
            result = self._judge(best)
        if not self.window:
            self.window_start = at
        self.window.append(sample)
        return result

    def flush(self, judge: bool = True) -> dict | None:
        """Close the pending window (e.g. when the stream stops)."""
        if not self.window:
            return None
        best = max(self.window, key=lambda s: s["sharpness"])
        self.window = []
        return self._judge(best) if judge else None

    def _judge(self, s: dict) -> dict | None:
        floor = max(MIN_SHARPNESS, SHARP_RATIO * self.baseline())
        self.last_rejection = None
        if s["brightness"] < TOO_DARK:
            return self._reject("too_dark")
        if s["edges"] < MIN_EDGES:
            return self._reject("uninformative")
        if s["sharpness"] < floor:
            return self._reject("blurry")
        novelty = 64 if self.last_kept_hash is None else hamming(s["hash"], self.last_kept_hash)
        due_refresh = s["at"] - self.last_kept_at >= REFRESH_S
        if novelty < NOVELTY_BITS and not due_refresh:
            return self._reject("duplicate")
        self.last_kept_hash = s["hash"]
        self.last_kept_at = s["at"]
        self.stats["kept"] += 1
        s["novelty"] = novelty
        s["reason"] = "new view" if novelty >= NOVELTY_BITS else "periodic refresh"
        return s

    def _reject(self, reason: str) -> None:
        self.stats[reason] += 1
        self.last_rejection = reason
        return None


# ======================================================================
# 2. DATABASE
# ======================================================================

SCHEMA = """
CREATE TABLE IF NOT EXISTS frames (
    id TEXT PRIMARY KEY,
    session TEXT,
    device TEXT NOT NULL DEFAULT 'phone',
    captured_at REAL NOT NULL,
    path TEXT NOT NULL,
    width INTEGER, height INTEGER,
    sharpness REAL, brightness REAL, edges REAL, novelty INTEGER,
    enhanced TEXT,
    keep_reason TEXT,
    faces INTEGER,                              -- faces anonymised before storage (NULL = never checked)
    dhash TEXT,                                 -- 64-bit image fingerprint (hex): unchanged-scene detection
    analysis_source TEXT,                       -- gemini model name | 'reused' | local model
    status TEXT NOT NULL DEFAULT 'pending',     -- pending | analyzed | failed
    caption TEXT, ocr_text TEXT, objects TEXT, hazards TEXT, text_languages TEXT,
    embedding BLOB,
    analyzed_at REAL
);
CREATE INDEX IF NOT EXISTS frames_time ON frames(captured_at);
CREATE VIRTUAL TABLE IF NOT EXISTS frames_fts USING fts5(id UNINDEXED, caption, ocr_text, objects);
CREATE TABLE IF NOT EXISTS qa (
    id TEXT PRIMARY KEY,
    device TEXT NOT NULL DEFAULT 'phone',
    asked_at REAL NOT NULL,
    question TEXT, question_heard TEXT, answer TEXT, answer_language TEXT,
    frames_used TEXT, evidence TEXT, latency_s REAL, mode TEXT,
    first_word_s REAL                           -- user stopped speaking -> first audio played (from the phone)
);
CREATE INDEX IF NOT EXISTS qa_time ON qa(asked_at);
"""


class MemoryStore:
    def __init__(self, path: Path = DB_PATH) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        FRAMES_DIR.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        # WAL: readers never wait for the writer; NORMAL sync is crash-safe
        # in WAL mode (a power cut can lose only the last commits).
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)
        self._migrate()
        purged = self._purge_orphan_index()
        if purged:
            print(f"[MEMORY] removed {purged} search entr{'y' if purged == 1 else 'ies'} of deleted frames", flush=True)
        self.lock = asyncio.Lock()

    # ========================================
    # SEARCH INDEX = FRAMES ONLY (APK #10, 30 Nov 2026)
    # ========================================
    # After "clear memory" (0 frames) the keyword index still held a caption and read text of
    # deleted frames ("A blank white image", frame df629bdc: analysed by the slow local model
    # while the frame was deleted). Cause: an analysis that finished AFTER its frame was
    # deleted updated 0 rows but still inserted its index entry. Index entries are now written
    # only when the frame row exists (same locked step), and entries without a frame are removed
    # at start and by every clear: only rows whose frame is gone are touched.

    def _purge_orphan_index(self) -> int:
        cur = self.db.execute("DELETE FROM frames_fts WHERE id NOT IN (SELECT id FROM frames)")
        self.db.commit()
        return cur.rowcount

    def _migrate(self) -> None:
        """Older databases get the device and faces columns."""
        for table in ("frames", "qa"):
            columns = {r["name"] for r in self.db.execute(f"PRAGMA table_info({table})")}
            if "device" not in columns:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN device TEXT NOT NULL DEFAULT 'phone'")
            if table == "qa" and "first_word_s" not in columns:
                self.db.execute("ALTER TABLE qa ADD COLUMN first_word_s REAL")
            if table == "frames" and "dhash" not in columns:
                self.db.execute("ALTER TABLE frames ADD COLUMN dhash TEXT")
                self.db.execute("ALTER TABLE frames ADD COLUMN analysis_source TEXT")
            if table == "frames" and "faces" not in columns:
                self.db.execute("ALTER TABLE frames ADD COLUMN faces INTEGER")   # NULL: frame never checked
        self.db.execute("CREATE INDEX IF NOT EXISTS frames_device_time ON frames(device, captured_at)")
        self.db.execute("CREATE INDEX IF NOT EXISTS qa_device_time ON qa(device, asked_at)")
        self.db.commit()

    async def run(self, fn, *args):
        async with self.lock:
            return await asyncio.to_thread(fn, *args)

    # --- writes ---
    def _insert_frame(self, row: dict) -> None:
        self.db.execute(
            "INSERT INTO frames (id, session, device, captured_at, path, width, height, sharpness, brightness, "
            "edges, novelty, enhanced, keep_reason, faces, dhash) VALUES (:id,:session,:device,:captured_at,:path,"
            ":width,:height,:sharpness,:brightness,:edges,:novelty,:enhanced,:keep_reason,:faces,:dhash)",
            {"device": "phone", "faces": None, "dhash": None, **row})
        self.db.commit()

    def _save_analysis(self, frame_id: str, a: dict, embedding: list[float] | None) -> bool:
        """False (nothing stored or indexed) if the frame was deleted while it was analysed."""
        blob = struct.pack(f"{len(embedding)}f", *embedding) if embedding else None
        cur = self.db.execute(
            "UPDATE frames SET status='analyzed', caption=?, ocr_text=?, objects=?, hazards=?, "
            "text_languages=?, embedding=?, analyzed_at=? WHERE id=?",
            (a["caption"], a["text"], json.dumps(a["objects"], ensure_ascii=False),
             json.dumps(a["hazards"], ensure_ascii=False), json.dumps(a["text_languages"]),
             blob, time.time(), frame_id))
        self.db.execute("DELETE FROM frames_fts WHERE id=?", (frame_id,))
        if cur.rowcount:
            self.db.execute("INSERT INTO frames_fts (id, caption, ocr_text, objects) VALUES (?,?,?,?)",
                            (frame_id, a["caption"], a["text"], " ".join(a["objects"])))
        self.db.commit()
        return bool(cur.rowcount)

    def _insert_read_page(self, row: dict, a: dict) -> None:
        """A page read aloud: frame row + its complete text + keyword index in ONE transaction, already
        'analyzed' (the background analysis never picks it up, so its text is never replaced)."""
        self.db.execute(
            "INSERT INTO frames (id, session, device, captured_at, path, width, height, keep_reason, faces, dhash, "
            "analysis_source, status, caption, ocr_text, objects, hazards, text_languages, analyzed_at) "
            "VALUES (:id,:session,:device,:captured_at,:path,:width,:height,:keep_reason,:faces,:dhash,"
            ":analysis_source,'analyzed',:caption,:ocr_text,'[]','[]',:text_languages,:analyzed_at)",
            {**row, "caption": a["caption"], "ocr_text": a["text"],
             "text_languages": json.dumps(a["text_languages"]), "analyzed_at": time.time()})
        self.db.execute("INSERT INTO frames_fts (id, caption, ocr_text, objects) VALUES (?,?,?,?)",
                        (row["id"], a["caption"], a["text"], ""))
        self.db.commit()

    def _read_pages(self, device: str, since: float) -> list[sqlite3.Row]:
        """This phone's pages read aloud since `since`, newest first (never another phone's)."""
        return self.db.execute(
            "SELECT * FROM frames WHERE device=? AND analysis_source=? AND captured_at >= ? "
            "ORDER BY captured_at DESC", (device, READ_PAGE_SOURCE, since)).fetchall()

    def _qa_row(self, qa_id: str):
        return self.db.execute("SELECT * FROM qa WHERE id=?", (qa_id,)).fetchone()

    def _set_frames_used(self, qa_id: str, value: str) -> None:
        self.db.execute("UPDATE qa SET frames_used=? WHERE id=?", (value, qa_id))
        self.db.commit()

    def _set_first_word(self, qa_id: str, seconds: float) -> int:
        cur = self.db.execute("UPDATE qa SET first_word_s=? WHERE id=?", (seconds, qa_id))
        self.db.commit()
        return cur.rowcount

    def _unchecked(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT id, path FROM frames WHERE faces IS NULL").fetchall()

    def _set_faces(self, frame_id: str, faces: int) -> None:
        self.db.execute("UPDATE frames SET faces=? WHERE id=?", (faces, frame_id))
        self.db.commit()

    def _delete_ids(self, ids: list[str]) -> None:
        rows = [self.db.execute("SELECT id, path FROM frames WHERE id=?", (i,)).fetchone() for i in ids]
        for row in rows:
            if row:
                Path(row["path"]).unlink(missing_ok=True)
        self.db.executemany("DELETE FROM frames WHERE id=?", [(i,) for i in ids])
        self.db.executemany("DELETE FROM frames_fts WHERE id=?", [(i,) for i in ids])
        self.db.commit()

    def _all_paths(self) -> set[str]:
        return {Path(r[0]).name for r in self.db.execute("SELECT path FROM frames")}

    def _set_hazards(self, frame_id: str, hazards: list[dict]) -> None:
        self.db.execute("UPDATE frames SET hazards=? WHERE id=?", (json.dumps(hazards, ensure_ascii=False), frame_id))
        self.db.commit()

    def _set_source(self, frame_id: str, source: str) -> None:
        self.db.execute("UPDATE frames SET analysis_source=? WHERE id=?", (source, frame_id))
        self.db.commit()

    def _reusable(self, device: str, dhash_hex: str, since: float) -> sqlite3.Row | None:
        """The newest analysed frame of this phone showing the same scene (fingerprint)."""
        target = int(dhash_hex, 16)
        for row in self.db.execute(
                "SELECT * FROM frames WHERE device=? AND status='analyzed' AND dhash IS NOT NULL "
                "AND captured_at >= ? ORDER BY captured_at DESC LIMIT 20", (device, since)):
            if bin(int(row["dhash"], 16) ^ target).count("1") <= REUSE_BITS:
                return row
        return None

    def _copy_analysis(self, frame_id: str, src: sqlite3.Row) -> bool:
        """False (nothing stored or indexed) if the frame was deleted meanwhile."""
        cur = self.db.execute(
            "UPDATE frames SET status='analyzed', caption=?, ocr_text=?, objects=?, hazards=?, text_languages=?, "
            "embedding=?, analyzed_at=?, analysis_source='reused' WHERE id=?",
            (src["caption"], src["ocr_text"], src["objects"], src["hazards"], src["text_languages"],
             src["embedding"], time.time(), frame_id))
        self.db.execute("DELETE FROM frames_fts WHERE id=?", (frame_id,))
        if cur.rowcount:
            self.db.execute("INSERT INTO frames_fts (id, caption, ocr_text, objects) VALUES (?,?,?,?)",
                            (frame_id, src["caption"], src["ocr_text"],
                             " ".join(json.loads(src["objects"]) if src["objects"] else [])))
        self.db.commit()
        return bool(cur.rowcount)

    def _mark_failed(self, ids: list[str]) -> None:
        self.db.executemany("UPDATE frames SET status='failed' WHERE id=?", [(i,) for i in ids])
        self.db.commit()

    def _delete_old(self, cutoff: float) -> int:
        rows = self.db.execute("SELECT id, path FROM frames WHERE captured_at < ?", (cutoff,)).fetchall()
        # Storage cap per device: the oldest frames beyond MAX_FRAMES go first.
        for device, count in self.db.execute(
                "SELECT device, COUNT(*) FROM frames WHERE captured_at >= ? GROUP BY device", (cutoff,)).fetchall():
            if count > MAX_FRAMES:
                rows += self.db.execute(
                    "SELECT id, path FROM frames WHERE device=? AND captured_at >= ? ORDER BY captured_at LIMIT ?",
                    (device, cutoff, count - MAX_FRAMES)).fetchall()
        for row in rows:
            try:
                Path(row["path"]).unlink(missing_ok=True)
            except OSError:
                pass
        self.db.executemany("DELETE FROM frames WHERE id=?", [(r["id"],) for r in rows])
        self.db.executemany("DELETE FROM frames_fts WHERE id=?", [(r["id"],) for r in rows])
        self.db.commit()
        return len(rows)

    def _clear(self, device: str | None = None) -> int:
        """Frames, their image files and the questions/answers: all, or one device's."""
        if device is None:
            deleted = self._delete_old(time.time() + 10 ** 9)
            self.db.execute("DELETE FROM qa")
            self.db.commit()
            self._purge_orphan_index()
            return deleted
        rows = self.db.execute("SELECT id, path FROM frames WHERE device=?", (device,)).fetchall()
        for row in rows:
            try:
                Path(row["path"]).unlink(missing_ok=True)
            except OSError:
                pass
        self.db.executemany("DELETE FROM frames WHERE id=?", [(r["id"],) for r in rows])
        self.db.executemany("DELETE FROM frames_fts WHERE id=?", [(r["id"],) for r in rows])
        self.db.execute("DELETE FROM qa WHERE device=?", (device,))
        self.db.commit()
        self._purge_orphan_index()
        return len(rows)

    def _insert_qa(self, row: dict) -> None:
        self.db.execute(
            "INSERT INTO qa (id, device, asked_at, question, question_heard, answer, answer_language, "
            "frames_used, evidence, latency_s, mode) VALUES (:id,:device,:asked_at,:question,:question_heard,"
            ":answer,:answer_language,:frames_used,:evidence,:latency_s,:mode)", {"device": "phone", **row})
        self.db.commit()

    # --- reads ---
    def _pending(self, limit: int, overflow_before: float | None = None) -> list[sqlite3.Row]:
        """Pending frames, newest first. With overflow_before (local-first mode): only frames the
        local model has not reached in time, or that it escalated."""
        if overflow_before is None:
            return self.db.execute(
                "SELECT * FROM frames WHERE status='pending' ORDER BY captured_at DESC LIMIT ?", (limit,)).fetchall()
        return self.db.execute(
            "SELECT * FROM frames WHERE status='pending' AND (captured_at < ? OR analysis_source='escalate') "
            "ORDER BY captured_at DESC LIMIT ?", (overflow_before, limit)).fetchall()

    def _pending_local(self, since: float) -> list[sqlite3.Row]:
        """The newest fresh frame the local model has not tried yet."""
        return self.db.execute(
            "SELECT * FROM frames WHERE status='pending' AND analysis_source IS NULL AND captured_at >= ? "
            "ORDER BY captured_at DESC LIMIT 1", (since,)).fetchall()

    def _frames(self, since: float, until: float, limit: int, device: str | None = None) -> list[sqlite3.Row]:
        if device is None:
            return self.db.execute(
                "SELECT * FROM frames WHERE captured_at BETWEEN ? AND ? ORDER BY captured_at DESC LIMIT ?",
                (since, until, limit)).fetchall()
        return self.db.execute(
            "SELECT * FROM frames WHERE device=? AND captured_at BETWEEN ? AND ? ORDER BY captured_at DESC LIMIT ?",
            (device, since, until, limit)).fetchall()

    def _frame(self, frame_id: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM frames WHERE id=?", (frame_id,)).fetchone()

    def _missing_embeddings(self, limit: int) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM frames WHERE status='analyzed' AND embedding IS NULL ORDER BY captured_at DESC LIMIT ?",
            (limit,)).fetchall()

    def _set_embedding(self, frame_id: str, embedding: list[float]) -> None:
        self.db.execute("UPDATE frames SET embedding=? WHERE id=?",
                        (struct.pack(f"{len(embedding)}f", *embedding), frame_id))
        self.db.commit()

    def _analyzed_with_embeddings(self, device: str | None = None) -> list[sqlite3.Row]:
        if device is None:
            return self.db.execute(
                "SELECT * FROM frames WHERE status='analyzed' AND embedding IS NOT NULL").fetchall()
        return self.db.execute(
            "SELECT * FROM frames WHERE device=? AND status='analyzed' AND embedding IS NOT NULL",
            (device,)).fetchall()

    def _fts(self, query: str, limit: int, device: str | None = None) -> list[sqlite3.Row]:
        terms = [t for t in "".join(ch if ch.isalnum() else " " for ch in query).split() if len(t) > 1]
        if not terms:
            return []
        match = " OR ".join(f'"{t}"' for t in terms)
        return self.db.execute(
            "SELECT f.* FROM frames_fts JOIN frames f ON f.id = frames_fts.id "
            "WHERE frames_fts MATCH ? AND (? IS NULL OR f.device = ?) ORDER BY rank LIMIT ?",
            (match, device, device, limit)).fetchall()

    def _qa(self, limit: int, device: str | None = None) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM qa WHERE (? IS NULL OR device = ?) ORDER BY asked_at DESC LIMIT ?",
            (device, device, limit)).fetchall()

    def _counts(self, device: str | None = None) -> dict:
        c = dict(self.db.execute(
            "SELECT COUNT(*) AS frames, SUM(status='pending') AS pending, SUM(status='analyzed') AS analyzed, "
            "SUM(status='failed') AS failed, MIN(captured_at) AS oldest FROM frames "
            "WHERE (? IS NULL OR device = ?)", (device, device)).fetchone())
        c["questions"] = self.db.execute(
            "SELECT COUNT(*) FROM qa WHERE (? IS NULL OR device = ?)", (device, device)).fetchone()[0]
        c["devices"] = [r[0] for r in self.db.execute("SELECT DISTINCT device FROM frames ORDER BY device")]
        return c


def frame_dict(row: sqlite3.Row, include_text: bool = True) -> dict:
    d = {
        "id": row["id"], "device": row["device"], "captured_at": row["captured_at"],
        "age_s": round(time.time() - row["captured_at"], 1),
        "status": row["status"], "keep_reason": row["keep_reason"],
        "enhanced": row["enhanced"] or "",
        "faces_blurred": row["faces"],
        "dhash": row["dhash"],
        "sharpness": round(row["sharpness"] or 0, 1), "brightness": round(row["brightness"] or 0, 1),
        "image_url": f"/memory/frames/{row['id']}.jpg",
        # Which engine analysed the frame (local / gemini-... / groq:... / reused)
        # and how long after capture: shown per frame on the dashboard.
        "analysis_source": row["analysis_source"],
        "analysis_lag_s": round(row["analyzed_at"] - row["captured_at"], 1) if row["analyzed_at"] else None,
    }
    if include_text:
        d.update({
            "caption": row["caption"] or "", "text": row["ocr_text"] or "",
            "objects": json.loads(row["objects"]) if row["objects"] else [],
            "hazards": _hazard_labels(row["hazards"]),
            "hazard_details": [h for h in (json.loads(row["hazards"]) if row["hazards"] else [])
                               if isinstance(h, dict)],
        })
    return d


def _hazard_labels(raw: str | None) -> list[str]:
    """Hazard labels for the dashboard (old rows stored plain strings)."""
    items = json.loads(raw) if raw else []
    labels = []
    for h in items:
        if isinstance(h, str):
            labels.append(h)
        elif hazard_rules.is_obstacle(h):
            where = "" if h.get("position") in (None, "unknown") else f" ({h['position']})"
            labels.append(f"{h['label_en']}{where}")
    return labels


# ======================================================================
# 3. GEMINI BATCH ANALYSIS + EMBEDDINGS
# ======================================================================

class FrameAnalysis(BaseModel):
    index: int = Field(description="0-based index of the image in this request.")
    caption: str = Field(description="One short English sentence describing the scene. Never identify people.")
    text: str = Field(description="All readable text exactly as written (any language/script); empty if none.")
    text_languages: list[str] = Field(description="ISO codes of languages in the text, e.g. ['ar','en'].")
    objects: list[str] = Field(description="Main visible objects as short English nouns (max 10).")
    hazards: list[hazard_rules.Hazard] = Field(default_factory=list, description=hazard_rules.HAZARD_FIELD_DESCRIPTION)


ANALYSIS_PROMPT = (
    "You index frames from a blind user's phone camera into a visual memory. "
    "For EACH image (in order, index starting at 0) return: a short factual caption, "
    "ALL readable text copied exactly as written (signs, labels, doors, screens; keep Arabic in "
    "Arabic script, French and English as written; write nothing if unreadable), the main objects, "
    "and obstacles in the walking path (hazards: only things that block the way, with their position; "
    "ordinary objects that do not block the way are not hazards). Never identify or describe the identity of people; at most "
    "say 'a person'. Do not guess text you cannot read."
)


class HazardWithBox(hazard_rules.Hazard):
    # The object's box gives it a physical identity for the repetition rule (hazards.SAME_OBJECT_IOU).
    box_2d: list[int] = Field(description="[ymin, xmin, ymax, xmax] of this obstacle in the image, each 0-1000.")


class HazardProbe(BaseModel):
    hazards: list[HazardWithBox] = Field(default_factory=list, description=hazard_rules.HAZARD_FIELD_DESCRIPTION)


class HazardProbeNoBox(BaseModel):
    hazards: list[hazard_rules.Hazard] = Field(default_factory=list)


def parse_probe(text: str) -> list[dict]:
    """The obstacle check's reply. A reply without valid boxes is NEVER dropped: it is read without
    them (the repetition rule then uses the text key only, as before the boxes)."""
    try:
        return HazardProbe.model_validate_json(text).model_dump()["hazards"]
    except ValueError:
        return HazardProbeNoBox.model_validate_json(text).model_dump()["hazards"]


HAZARD_PROMPT = (
    "Frame from a blind pedestrian's phone camera, pointing where they walk. List ONLY obstacles in the "
    "walking path that they could walk into (a closed door ahead, stairs or a step, furniture, boxes, cables "
    "or objects on the floor ahead, low obstacles at head height), with position. Ordinary objects at the "
    "side, on a wall or far away are not obstacles. Return an empty list if there is none. Never say a path "
    "is safe. For each obstacle also give box_2d, its box in the image ([ymin, xmin, ymax, xmax], 0-1000).")


class MemoryService:
    def __init__(self) -> None:
        self.store: MemoryStore | None = None
        self.selector = FrameSelector()                  # default device ("phone")
        self.selectors: dict[str, FrameSelector] = {"phone": self.selector}
        self.client: genai.Client | None = None
        self.tasks: list[asyncio.Task] = []
        self.alert_book = hazard_rules.AlertBook()
        self.analysis_stats = {"requests": 0, "frames": 0, "errors": 0, "last_error": None,
                               "last_batch_s": None}
        self.wake = asyncio.Event()
        self.attempts: dict[str, int] = {}               # frame id -> failed analysis attempts
        self.device_language: dict[str, str] = {}        # phone -> language of its last question
        self.answer_jobs: dict = {}                      # phone -> its last answer speech job (warning hold)
        self.local_analyze = None                         # async (jpeg) -> analysis dict, when a local model runs
        self.local_down_until = 0.0                       # local model failed: cloud analyses everything meanwhile
        self._last_probe = 0.0                            # fast obstacle check on new views

    def start(self, client: genai.Client | None) -> None:
        self.store = MemoryStore()
        self.client = client
        self.questions_active = 0
        self.last_question_end = 0.0
        self._local_inflight: asyncio.Future | None = None
        self._local_preempted = False
        self.privacy_stats = {"skipped_frames": 0, "legacy_protected": 0, "legacy_deleted": 0, "orphans_deleted": 0}
        self._probed_view: dict[str, tuple[int, float]] = {}   # device -> (view fingerprint, when)
        self._probe_skip_logged = 0.0
        self.tasks = [asyncio.create_task(self._protect_existing()), asyncio.create_task(self._analyzer()),
                      asyncio.create_task(self._local_analyzer()), asyncio.create_task(self._retention()),
                      asyncio.create_task(self._live_view_probe())]

    async def _protect_existing(self) -> None:
        """
        Frames stored before face privacy existed (faces IS NULL) are
        anonymised in place, or deleted if that is impossible. Image files
        without a database row are deleted. Runs once at start.
        """
        try:
            for row in await self.store.run(self.store._unchecked):
                try:
                    def fix(path: str = row["path"]) -> int:
                        with Image.open(path) as im:
                            protected, faces = privacy.protect_faces(im.convert("RGB"))
                        protected.save(path, format="JPEG", quality=80)
                        return faces
                    faces = await asyncio.to_thread(fix)
                    await self.store.run(self.store._set_faces, row["id"], faces)
                    self.privacy_stats["legacy_protected"] += 1
                except Exception:
                    await self.store.run(self.store._delete_ids, [row["id"]])
                    self.privacy_stats["legacy_deleted"] += 1
            known = await self.store.run(self.store._all_paths)
            for file in FRAMES_DIR.glob("*.jpg"):
                if file.name not in known:
                    file.unlink(missing_ok=True)
                    self.privacy_stats["orphans_deleted"] += 1
            if any(self.privacy_stats.values()):
                print(f"[MEMORY] privacy sweep of existing frames: {self.privacy_stats}", flush=True)
        except Exception as error:
            print(f"[MEMORY] privacy sweep error: {type(error).__name__}: {error}", flush=True)

    async def stop(self) -> None:
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    # --- frames from the stream ---
    def selector_for(self, device: str) -> FrameSelector:
        if device not in self.selectors:
            self.selectors[device] = FrameSelector()
        return self.selectors[device]

    def selection_stats(self, device: str | None = None) -> dict:
        if device is not None:
            return dict(self.selectors[device].stats) if device in self.selectors else {}
        total: dict[str, int] = {}
        for sel in self.selectors.values():
            for key, value in sel.stats.items():
                total[key] = total.get(key, 0) + value
        return total

    async def on_frame(self, image: Image.Image, at: float, session: str, device: str = "phone") -> None:
        if self.store is None:
            return
        chosen = await asyncio.to_thread(self.selector_for(device).offer, image, at)
        if chosen is None:
            return
        await self._keep(chosen, session, device)

    async def _keep(self, s: dict, session: str, device: str = "phone") -> None:
        baseline = self.selector_for(device).baseline()

        def prepare() -> tuple[bytes, str, tuple[int, int], int]:
            image, steps = enhance(s["image"].convert("RGB"), s["brightness"], s["sharpness"], baseline)
            image.thumbnail((1024, 1024))
            # Privacy: faces anonymised BEFORE anything is written to disk.
            image, faces = privacy.protect_faces(image)
            buffer = io.BytesIO()
            image.save(buffer, format="JPEG", quality=80)
            return buffer.getvalue(), ",".join(steps), image.size, faces

        try:
            data, steps, size, faces = await asyncio.to_thread(prepare)
        except privacy.FacePrivacyError as error:
            # Never store a frame whose faces could not be checked.
            if hasattr(self, "privacy_stats"):
                self.privacy_stats["skipped_frames"] += 1
            print(f"[MEMORY] frame NOT stored (privacy check failed): {error}", flush=True)
            return
        frame_id = uuid.uuid4().hex
        path = FRAMES_DIR / f"{frame_id}.jpg"
        await asyncio.to_thread(path.write_bytes, data)
        await self.store.run(self.store._insert_frame, {
            "id": frame_id, "session": session, "device": device, "captured_at": s["at"], "path": str(path),
            "width": size[0], "height": size[1], "sharpness": s["sharpness"],
            "brightness": s["brightness"], "edges": s["edges"], "novelty": s["novelty"],
            "enhanced": steps, "keep_reason": s["reason"], "faces": faces,
            "dhash": f"{s['hash']:016x}" if "hash" in s else None})
        self.wake.set()
        # Warnings cannot wait for background indexing (measured on the phone: minutes
        # behind). A fast obstacle-only check runs on the fresh frame right away.
        # APK #12 phone test (30 Nov, 20:41:27): the first frame stored after a camera restart was
        # left over from the PREVIOUS camera session (273 s old). Its check used a vision request,
        # was then discarded as stale (hazards.MAX_FRAME_AGE_S) and still took the 10-s check slot:
        # the live view waited ~13 s more. Such a frame is not checked and does not take the slot.
        age = time.time() - s["at"]
        if age > hazard_rules.MAX_FRAME_AGE_S:
            diagnostics.record("warning", "probe_skipped", device, frame=frame_id,
                               why=f"stale frame ({age:.0f} s old): not checked, check slot kept free")
        elif self._probe_allowed():
            self._last_probe = time.time()
            if "hash" in s:
                self._probed_view[device] = (s["hash"], time.time())
            asyncio.create_task(self._hazard_probe(frame_id, data))

    # --- background analysis ---
    async def _analyzer(self) -> None:
        last_request = 0.0
        while True:
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=ANALYZE_EVERY_S)
            except asyncio.TimeoutError:
                pass
            self.wake.clear()
            wait = ANALYZE_EVERY_S - (time.monotonic() - last_request)
            if wait > 0:
                await asyncio.sleep(wait)
            if self.client is None or self.store is None:
                continue
            if probably_offline():
                continue                                   # no internet: only the local analyser works
            # Local-first: the cloud only takes frames the local model could not reach
            # in LOCAL_OVERFLOW_S (or escalated); everything when no local model runs.
            overflow = time.time() - LOCAL_OVERFLOW_S if self.local_active() else None
            rows = await self.store.run(self.store._pending, BATCH_SIZE, overflow)
            if not rows:
                continue
            # User questions have priority over background analysis.
            while not budget.background_allowed():
                await asyncio.sleep(1.0)
            overflow = time.time() - LOCAL_OVERFLOW_S if self.local_active() else None
            rows = await self.store.run(self.store._pending, BATCH_SIZE, overflow)   # refresh after waiting
            rows = await self._reuse_unchanged(rows)
            if not rows:
                continue
            last_request = time.monotonic()
            await self.analyze_batch(rows)

    def local_active(self) -> bool:
        return self.local_analyze is not None and time.time() >= self.local_down_until

    async def _local_analyzer(self) -> None:
        """
        Local-first background analysis: the local model indexes each new frame
        (text, objects, caption), newest first, one at a time, never starting while
        a question is in flight. Obstacles it reports are confirmed by ONE cloud
        request on that frame before any warning; offline they are spoken as
        uncertain. The cloud analyser takes only what the local model cannot reach.
        """
        while True:
            await asyncio.sleep(1.0)
            if self.local_analyze is None or self.store is None or time.time() < self.local_down_until:
                continue
            if self.questions_active or budget.user_inflight or time.monotonic() - budget.last_user_at < 3.0                     or time.monotonic() - self.last_question_end < 2.0:
                continue                                   # questions first; resumes by itself afterwards
            rows = await self.store.run(self.store._pending_local, time.time() - LOCAL_OVERFLOW_S)
            rows = await self._reuse_unchanged(rows)
            if not rows:
                continue
            row = rows[0]
            t = time.perf_counter()
            jpeg = await asyncio.to_thread(Path(row["path"]).read_bytes)
            task = asyncio.ensure_future(self.local_analyze(jpeg))
            self._local_inflight = task
            try:
                data = await asyncio.shield(task)
                a = FrameAnalysis.model_validate({"index": 0, **data}).model_dump()
            except asyncio.CancelledError:
                if not self._local_preempted:
                    raise                                  # the service itself is stopping
                # A question needed the local model: this frame stays pending and is analysed later.
                self._local_preempted = False
                self.analysis_stats["local_preempted"] = self.analysis_stats.get("local_preempted", 0) + 1
                continue
            except Exception as error:  # noqa: BLE001 - local model down: cloud takes over for a while
                print(f"[MEMORY] local analysis unavailable ({type(error).__name__}); cloud takes over 60 s", flush=True)
                self.local_down_until = time.time() + 60
                continue
            finally:
                self._local_inflight = None
            local_hazards = a["hazards"]
            a["hazards"] = []                              # warnings only after confirmation
            vector = (await self.embed([self._index_text(a)]))[0]
            await self.store.run(self.store._save_analysis, row["id"], a, vector)
            await self.store.run(self.store._set_source, row["id"], "local")
            self.analysis_stats["by_local"] = self.analysis_stats.get("by_local", 0) + 1
            self.analysis_stats["local_last_s"] = round(time.perf_counter() - t, 1)
            if local_hazards:
                await self._confirm_hazards(row, local_hazards)

    # --- live questions first (local model: one request at a time) ---
    @contextlib.asynccontextmanager
    async def question_priority(self):
        """Held for the whole /ask: no background local analysis starts meanwhile."""
        self.questions_active += 1
        try:
            yield
        finally:
            self.questions_active -= 1
            self.last_question_end = time.monotonic()

    def preempt_local(self) -> bool:
        """A question needs the local model NOW: stop the background analysis using it.
        Closing its HTTP request makes llama-server drop that generation and serve the question."""
        task = self._local_inflight
        if task is None or task.done():
            return False
        self._local_preempted = True
        task.cancel()
        return True

    def _probe_allowed(self) -> bool:
        if self.client is None and not groq_vision.configured():
            return False
        if probably_offline():
            return False                                   # cloud-only check: skipped offline
        if time.time() - self._last_probe < HAZARD_PROBE_INTERVAL_S:
            return False
        if budget.user_inflight or time.monotonic() - budget.last_user_at < 6.0:
            return False                                   # questions first
        return self.analysis_stats.get("hazard_probes", 0) < HAZARD_PROBE_DAILY_MAX

    def _probe_unavailable(self) -> str:
        """Why no cloud model may take an obstacle check now ("" = one may). The diagnostics
        note is written at most once a minute (the live check runs every 4 s)."""
        reasons = [f"{m}: {r}" for m in vision.chain() if (r := vision.unusable_reason(m, "probe"))]
        if len(reasons) < len(vision.chain()):
            return ""
        if groq_vision.background_allowed():
            return ""
        why = "; ".join(reasons + ["groq: background calls throttled"])[:200]
        now = time.monotonic()
        if now - getattr(self, "_probe_skip_noted", 0.0) < 60.0:
            return "(noted)"
        self._probe_skip_noted = now
        return why

    async def _probe_call(self, jpeg: bytes, backup_after_s: float = 4.0) -> tuple[list | None, str, str]:
        """ONE obstacle check (Gemini, then Groq) -> (hazards or None, source, why it failed).

        Door test (30 Nov 2026, 23:54:24-38): gemini-3.1-flash-lite answered 503 after 4.3 s and
        gemini-3.5-flash gave nothing in 8 s; Groq, tried only after both, found the door in 1.6 s
        (13.9 s in all). 95 % of the day's checks finished within 4.0 s. So when Gemini has no
        result after `backup_after_s`, Groq starts AS WELL (only if its own limits allow it):
          - an answer that FOUND obstacles is used at once (the other request is cancelled);
          - an answer with NO obstacle is used only once the other has also finished or failed,
            so a slower provider that sees the obstacle is never cut off.
        Gemini's order, quotas, cool-downs and 8-s limit are unchanged (vision.generate); a request
        that was sent is counted in the ledger before sending, also when cancelled later.
        """
        why: list[str] = []

        async def gemini() -> tuple[list, str]:
            response, model = await vision.generate(
                self.client, [HAZARD_PROMPT, types.Part.from_bytes(data=jpeg, mime_type="image/jpeg")],
                types.GenerateContentConfig(temperature=0.1, response_mime_type="application/json",
                                            response_schema=HazardProbe,
                                            thinking_config=types.ThinkingConfig(thinking_level="minimal")),
                kind="probe", attempt_timeout=8.0)
            return parse_probe(response.text), model

        async def groq() -> tuple[list, str]:
            return (await groq_vision.analyze_frame(jpeg))["hazards"], "groq"

        gemini_task = asyncio.ensure_future(gemini())
        groq_task = None
        try:
            done, _ = await asyncio.wait({gemini_task}, timeout=backup_after_s)
            if not done and groq_vision.background_allowed():
                groq_task = asyncio.ensure_future(groq())       # backup: Gemini is slow
            pending = {t for t in (gemini_task, groq_task) if t is not None}
            no_obstacle = None                                  # a finished answer that found nothing
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    name = "groq" if task is groq_task else "gemini"
                    try:
                        found, source = task.result()
                    except Exception as error:  # noqa: BLE001 - this provider failed: wait for the other
                        why.append(f"{name}: {type(error).__name__}: {str(error)[:90]}")
                        continue
                    if found:
                        return found, source, ""                # obstacle: at once
                    no_obstacle = no_obstacle or (found, source)
            if no_obstacle is not None:
                return no_obstacle[0], no_obstacle[1], ""      # both finished: nothing found
        finally:
            # The losing request is cancelled and awaited: no task outlives this check.
            losers = [t for t in (gemini_task, groq_task) if t is not None and not t.done()]
            for task in losers:
                task.cancel()
            if losers:
                await asyncio.gather(*losers, return_exceptions=True)
        if groq_task is None:
            # Gemini failed before the backup point: the sequential Groq fallback, as before.
            try:
                if groq_vision.background_allowed():
                    return (await groq_vision.analyze_frame(jpeg))["hazards"], "groq", ""
                why.append("groq: background calls throttled")
            except Exception as error:  # noqa: BLE001
                why.append(f"groq: {type(error).__name__}: {str(error)[:90]}")
        return None, "", " | ".join(why)

    async def _hazard_probe(self, frame_id: str, jpeg: bytes) -> None:
        """Obstacles only, on a fresh frame; result goes straight to the warning rules."""
        # APK #6: many "probe_failed" with s=0.0 and no reason = no model was ALLOWED to take a
        # background call (budget / cool-down). Now that is a skip with its reason, not a failure.
        blocked = self._probe_unavailable()
        if blocked:
            if blocked != "(noted)":
                diagnostics.record("warning", "probe_skipped", "", frame=frame_id,
                                   why=f"no cloud model allowed: {blocked}")
            return
        self.analysis_stats["hazard_probes"] = self.analysis_stats.get("hazard_probes", 0) + 1
        t = time.perf_counter()
        found, _source, why = await self._probe_call(jpeg)
        self.analysis_stats["hazard_probe_last_s"] = round(time.perf_counter() - t, 1)
        if found is None:
            self.analysis_stats["hazard_probe_failed"] = self.analysis_stats.get("hazard_probe_failed", 0) + 1
            diagnostics.record("warning", "probe_failed", "", frame=frame_id, s=round(time.perf_counter() - t, 1),
                               why=why)
            return
        diagnostics.record("warning", "probe", "", frame=frame_id, s=round(time.perf_counter() - t, 1),
                           hazards=[f"{h.get('label_en')} ({h.get('position')}, in path {h.get('in_path')})"
                                    for h in found])
        row = await self.store.run(self.store._frame, frame_id)
        if row is None:
            return
        if found:
            await self.store.run(self.store._set_hazards, frame_id, found)
            await self._consider_hazards(found, row, path="obstacle check (stored frame)")

    async def _confirm_hazards(self, row, local_hazards: list[dict]) -> None:
        """A local obstacle finding is confirmed by one cloud request on that frame."""
        self.analysis_stats["hazard_checks"] = self.analysis_stats.get("hazard_checks", 0) + 1
        jpeg = await asyncio.to_thread(Path(row["path"]).read_bytes)
        confirmed = None
        try:
            response, _ = await vision.generate(
                self.client, [ANALYSIS_PROMPT, "Image 0:", types.Part.from_bytes(data=jpeg, mime_type="image/jpeg")],
                types.GenerateContentConfig(temperature=0.1, response_mime_type="application/json",
                                            response_schema=list[FrameAnalysis],
                                            thinking_config=types.ThinkingConfig(thinking_level="minimal")),
                kind="background", attempt_timeout=20.0)
            confirmed = FrameAnalysis.model_validate(json.loads(response.text)[0]).model_dump()["hazards"]
        except Exception:  # noqa: BLE001
            try:
                if groq_vision.background_allowed():
                    confirmed = (await groq_vision.analyze_frame(jpeg))["hazards"]
            except Exception:  # noqa: BLE001
                confirmed = None
        if confirmed is None:
            confirmed = [dict(h, certain=False) for h in local_hazards]      # offline: spoken as uncertain
            self.analysis_stats["hazards_unconfirmed"] = self.analysis_stats.get("hazards_unconfirmed", 0) + 1
        if confirmed:
            await self.store.run(self.store._set_hazards, row["id"], confirmed)
            await self._consider_hazards(confirmed, row, path="local analysis + cloud confirm")

    async def _reuse_unchanged(self, rows: list) -> list:
        """
        The camera resting on one scene produces a 'periodic refresh' frame
        every 20 s. If it shows the same scene as a frame analysed in the
        last 3 minutes, copy that analysis instead of asking Gemini again.
        Returns the frames that still need a real analysis.
        """
        remaining = []
        for r in rows:
            src = None
            if r["keep_reason"] == "periodic refresh" and r["dhash"]:
                src = await self.store.run(self.store._reusable, r["device"], r["dhash"],
                                           time.time() - REUSE_WINDOW_S)
            if src is not None and (src["analysis_source"] == READ_PAGE_SOURCE
                                    or len(src["ocr_text"] or "") > REUSE_MAX_TEXT_CHARS):
                src = None              # a page of text: its own analysis, never another page's text
            if src is None:
                remaining.append(r)
                continue
            await self.store.run(self.store._copy_analysis, r["id"], src)
            budget.stats["reused_analysis"] += 1
            hazards = json.loads(src["hazards"]) if src["hazards"] else []
            if any(isinstance(h, dict) for h in hazards):
                await self._consider_hazards([h for h in hazards if isinstance(h, dict)], r, path="reused analysis")
        return remaining

    async def analyze_batch(self, rows: list) -> None:
        started = time.perf_counter()
        ids = [r["id"] for r in rows]
        try:
            parts: list = [ANALYSIS_PROMPT]
            for i, r in enumerate(rows):
                parts.append(f"Image {i}:")
                parts.append(types.Part.from_bytes(data=Path(r["path"]).read_bytes(), mime_type="image/jpeg"))
            response, model = await vision.generate(
                self.client, parts, types.GenerateContentConfig(
                    temperature=0.1, response_mime_type="application/json",
                    response_schema=list[FrameAnalysis],
                    thinking_config=types.ThinkingConfig(thinking_level="minimal")),
                kind="background", attempt_timeout=30.0)
            results = [FrameAnalysis.model_validate(x).model_dump() for x in json.loads(response.text)]
            by_index = {a["index"]: a for a in results if 0 <= a["index"] < len(rows)}
            texts = [self._index_text(by_index.get(i)) for i in range(len(rows))]
            vectors = await self.embed(texts) if any(texts) else [None] * len(rows)
            for i, r in enumerate(rows):
                a = by_index.get(i)
                if a is None:                    # missing from the reply: try again later
                    await self._retry_later([r["id"]])
                    continue
                self.attempts.pop(r["id"], None)
                await self.store.run(self.store._save_analysis, r["id"], a, vectors[i])
                await self.store.run(self.store._set_source, r["id"], model)
                if a["hazards"]:
                    await self._consider_hazards(a["hazards"], r, path="cloud memory analysis")
            self.analysis_stats["requests"] += 1
            self.analysis_stats["frames"] += len(rows)
            self.analysis_stats["last_batch_s"] = round(time.perf_counter() - started, 2)
        except vision.NoCloudVision:
            # No Gemini model may be used for background work now (quota kept for
            # questions, exhausted or overloaded): local model, then Groq
            # (throttled), otherwise the frames simply wait for later.
            if not await self._analyze_without_gemini(rows):
                self.analysis_stats["waiting_for_quota"] = self.analysis_stats.get("waiting_for_quota", 0) + 1
        except errors.APIError as error:
            self.analysis_stats["errors"] += 1
            self.analysis_stats["last_error"] = f"{error.code}"
            print(f"[MEMORY] analysis error: HTTP {error.code}", flush=True)
            if error.code == 429:            # rate limit: frames stay pending, retried later
                budget.rate_limited(30)
            else:                            # 5xx "high demand", bad reply: retry, then give up
                await self._retry_later(ids)
        except Exception as error:
            self.analysis_stats["errors"] += 1
            self.analysis_stats["last_error"] = type(error).__name__
            await self._retry_later(ids)
            print(f"[MEMORY] analysis error: {type(error).__name__}: {error}", flush=True)

    async def _analyze_without_gemini(self, rows: list) -> bool:
        """Analyse the newest pending frame with the local model or Groq. True if one was analysed."""
        row = rows[0]                                    # _pending is newest first
        analyzer, source = None, None
        if self.local_analyze is not None:
            analyzer, source = self.local_analyze, "local"
        elif groq_vision.background_allowed():
            analyzer, source = groq_vision.analyze_frame, groq_vision.BUDGET_NAME
        if analyzer is None:
            return False
        try:
            data = await analyzer(await asyncio.to_thread(Path(row["path"]).read_bytes))
            a = FrameAnalysis.model_validate({"index": 0, **data}).model_dump()
        except Exception as error:  # noqa: BLE001
            print(f"[MEMORY] {source} analysis failed: {type(error).__name__}: {error}", flush=True)
            return False
        vector = (await self.embed([self._index_text(a)]))[0]
        await self.store.run(self.store._save_analysis, row["id"], a, vector)
        await self.store.run(self.store._set_source, row["id"], source)
        self.analysis_stats["requests"] += 1
        self.analysis_stats["frames"] += 1
        self.analysis_stats[f"by_{source.split(':')[0]}"] = self.analysis_stats.get(f"by_{source.split(':')[0]}", 0) + 1
        if a["hazards"]:
            await self._consider_hazards(a["hazards"], row, path=f"memory analysis ({source})")
        return True

    async def _retry_later(self, ids: list[str]) -> None:
        """
        A transient failure must not erase a scene from memory: the frame
        stays pending (analysed again in the next batch) up to 3 attempts.
        """
        give_up = []
        for frame_id in ids:
            self.attempts[frame_id] = self.attempts.get(frame_id, 0) + 1
            if self.attempts[frame_id] >= MAX_ANALYSIS_ATTEMPTS:
                give_up.append(frame_id)
                self.attempts.pop(frame_id, None)
        if give_up:
            await self.store.run(self.store._mark_failed, give_up)

    @staticmethod
    def _index_text(a: dict | None) -> str:
        if not a:
            return ""
        return " | ".join(x for x in (a["caption"], a["text"], ", ".join(a["objects"])) if x)

    async def embed(self, texts: list[str]) -> list[list[float] | None]:
        """Multilingual embeddings; None where text is empty or on failure."""
        if self.client is None or probably_offline():
            return [None] * len(texts)                     # offline: added later (_backfill_embeddings)
        idx = [i for i, t in enumerate(texts) if t.strip()]
        out: list[list[float] | None] = [None] * len(texts)
        if not idx:
            return out
        try:
            result = await self.client.aio.models.embed_content(
                model=EMBED_MODEL, contents=[texts[i] for i in idx],
                config=types.EmbedContentConfig(output_dimensionality=EMBED_DIM))
            for i, e in zip(idx, result.embeddings):
                out[i] = list(e.values)
        except Exception as error:
            print(f"[MEMORY] embedding error: {type(error).__name__}", flush=True)
        return out

    async def _consider_hazards(self, found: list[dict], row, path: str = "") -> None:
        """Turn analysed hazards into warnings only if still relevant (hazards.py rules)."""
        def frame_hash() -> int:
            if row["dhash"]:                               # fingerprint of the original camera frame
                return int(row["dhash"], 16)
            with Image.open(row["path"]) as im:
                return dhash(analysis_image(im))
        try:
            fh = await asyncio.to_thread(frame_hash)
            live = await asyncio.to_thread(live_hash, row["device"])
        except Exception:
            return
        raw_light = row["brightness"] if "brightness" in row.keys() else None   # raw, before enhance()
        look, colour, colour_off = await asyncio.to_thread(_colour_vs_live, row["path"], row["device"], raw_light)
        for hazard in found:
            before = dict(self.alert_book.stats)
            alert = self.alert_book.consider(hazard, {"id": row["id"], "device": row["device"],
                                                      "captured_at": row["captured_at"]}, fh, live,
                                             colour=colour, look=look, look_similarity=_look_similarity)
            # Why a detected obstacle did / did not become a warning (dashboard "Phone diagnostics").
            changed = [k for k, v in self.alert_book.stats.items() if v != before.get(k)]
            diagnostics.record("warning", "created" if alert else "not_created", row["device"],
                               hazard=hazard.get("label_en"), position=hazard.get("position"),
                               in_path=hazard.get("in_path"), why=changed,
                               age_s=round(time.time() - row["captured_at"], 1), path=path,
                               colour=None if colour is None else round(colour, 3), colour_off=colour_off,
                               view=f"{fh:016x}")         # C1: which view (identity across records)
            if alert:
                print(f"[MEMORY] warning for {row['device']}: {hazard['label_en']} ({hazard['position']})",
                      flush=True)

    # --- live-view obstacle check (APK #6) ---
    async def _live_view_probe(self) -> None:
        """
        Phone test APK #5: camera held still on an obstacle for a minute, no warning. CONFIRMED in
        code: the obstacle check ran only on a newly STORED frame; a steady view is stored once
        (then every 20 s) and that one check was skipped (silently) when it fell within 6 s of a
        question or 10 s of another check; a plain wall is never stored ("uninformative").
        Now: every 4 s, the LIVE view that has not been checked yet (fingerprint differs from the
        last checked view, or 120 s passed) is checked once - same quota / rate limits, faces
        blurred first. A steady view = one check, not a stream of requests.
        """
        from stream_service import hub
        while True:
            await asyncio.sleep(4.0)
            try:
                for device in list(hub.devices):
                    fresh = hub.fresh(device)
                    if fresh is None or time.time() - fresh[1] > 3.0:
                        continue
                    image = fresh[0]
                    view = await asyncio.to_thread(lambda: dhash(analysis_image(image)))
                    last = self._probed_view.get(device)
                    if last and hamming(view, last[0]) < NOVELTY_BITS and time.time() - last[1] < 120:
                        continue                               # this view was already checked
                    if not self._probe_allowed():
                        if time.time() - self._probe_skip_logged > 30:
                            self._probe_skip_logged = time.time()
                            diagnostics.record("warning", "probe_skipped", device, why=self._probe_block_reason())
                        continue
                    self._last_probe = time.time()
                    self._probed_view[device] = (view, time.time())

                    def blurred() -> bytes:
                        im = image.convert("RGB")
                        im.thumbnail((1024, 1024))
                        im, _ = privacy.protect_faces(im)
                        buf = io.BytesIO()
                        im.save(buf, format="JPEG", quality=80)
                        return buf.getvalue()

                    jpeg = await asyncio.to_thread(blurred)
                    asyncio.create_task(self._probe_live(device, jpeg, view, fresh[1], image))
            except Exception as error:  # noqa: BLE001 - never stops the loop
                print(f"[MEMORY] live-view check error: {type(error).__name__}: {error}", flush=True)

    def _probe_block_reason(self) -> str:
        if self.client is None and not groq_vision.configured():
            return "no cloud model configured"
        if probably_offline():
            return "offline (cloud obstacle check unavailable)"
        if time.time() - self._last_probe < HAZARD_PROBE_INTERVAL_S:
            return "another check less than 10 s ago"
        if budget.user_inflight or time.monotonic() - budget.last_user_at < 6.0:
            return "a question is being answered"
        return "daily limit of obstacle checks reached"

    async def _probe_live(self, device: str, jpeg: bytes, view: int, captured_at: float, image=None) -> None:
        """Obstacle check of a live (not stored) view; same rules as _hazard_probe."""
        blocked = self._probe_unavailable()
        if blocked:
            if blocked != "(noted)":
                diagnostics.record("warning", "probe_skipped", device, source="live view",
                                   why=f"no cloud model allowed: {blocked}")
            return
        self.analysis_stats["hazard_probes"] = self.analysis_stats.get("hazard_probes", 0) + 1
        self.analysis_stats["live_view_probes"] = self.analysis_stats.get("live_view_probes", 0) + 1
        t = time.perf_counter()
        found, _source, why = await self._probe_call(jpeg)
        if found is None:
            self.analysis_stats["hazard_probe_failed"] = self.analysis_stats.get("hazard_probe_failed", 0) + 1
            diagnostics.record("warning", "probe_failed", device, source="live view",
                               s=round(time.perf_counter() - t, 1), why=why)
            return
        diagnostics.record("warning", "probe", device, source="live view", s=round(time.perf_counter() - t, 1),
                           hazards=[f"{h.get('label_en')} ({h.get('position')}, in path {h.get('in_path')})"
                                    for h in found])
        if not found:
            return
        live = await asyncio.to_thread(live_hash, device)
        # D1 on this path too (it had the fingerprint rule only): colour of the probed view vs the
        # live view at creation, and `look` kept on the alert for the re-check before delivery.
        look, colour, colour_off = (await asyncio.to_thread(_live_colour_vs_live, image, device)) \
            if image is not None else (None, None, "")
        for hazard in found:
            before = dict(self.alert_book.stats)
            alert = self.alert_book.consider(hazard, {"id": "live", "device": device, "captured_at": captured_at},
                                             view, live, colour=colour, look=look, look_similarity=_look_similarity)
            changed = [k for k, v in self.alert_book.stats.items() if v != before.get(k)]
            diagnostics.record("warning", "created" if alert else "not_created", device, source="live view",
                               hazard=hazard.get("label_en"), position=hazard.get("position"),
                               in_path=hazard.get("in_path"), why=changed, path="live view check",
                               colour=None if colour is None else round(colour, 3), colour_off=colour_off,
                               view=f"{view:016x}")       # C1: which view (identity across records)
            if alert:
                print(f"[MEMORY] warning for {device} (live view): {hazard['label_en']} ({hazard['position']})",
                      flush=True)

    # --- retention ---
    async def _retention(self) -> None:
        while True:
            try:
                if self.store:
                    await self.store.run(self.store._delete_old, time.time() - RETENTION_S)
                    await self._backfill_embeddings()
            except Exception as error:
                print(f"[MEMORY] retention error: {type(error).__name__}", flush=True)
            await asyncio.sleep(60)

    async def _backfill_embeddings(self) -> None:
        """Frames analysed while the embedding service failed (network) were
        searchable by keyword only: embed them later (one small batch/minute)."""
        rows = await self.store.run(self.store._missing_embeddings, 8)
        if not rows or probably_offline():
            return
        texts = [self._index_text({"caption": r["caption"] or "", "text": r["ocr_text"] or "",
                                   "objects": json.loads(r["objects"] or "[]")}) for r in rows]
        vectors = await self.embed(texts)
        done = 0
        for r, v in zip(rows, vectors):
            if v:
                await self.store.run(self.store._set_embedding, r["id"], v)
                done += 1
        if done:
            self.analysis_stats["embeddings_backfilled"] = self.analysis_stats.get("embeddings_backfilled", 0) + done
            print(f"[MEMORY] {done} frame(s) made searchable by meaning (embedding added later)", flush=True)

    # --- search ---
    async def search(self, query: str, k: int = 5, since: float | None = None,
                     device: str | None = None) -> list[dict]:
        """Meaning (embeddings) first, keywords (FTS5) as fallback/complement."""
        if self.store is None or not query.strip():
            return []
        results: dict[str, dict] = {}
        vector = (await self.embed([query]))[0]
        if vector:
            rows = await self.store.run(self.store._analyzed_with_embeddings, device)
            for score, r in await asyncio.to_thread(rank_by_meaning, vector, rows, k, since):
                d = frame_dict(r)
                d["score"] = round(score, 3)
                d["match"] = "meaning"
                results[r["id"]] = d
        for r in await self.store.run(self.store._fts, query, k, device):
            if r["id"] not in results and (not since or r["captured_at"] >= since):
                d = frame_dict(r)
                d["score"] = None
                d["match"] = "keyword"
                results[r["id"]] = d
        return list(results.values())[:k]

    async def store_read_page(self, device: str, jpeg: bytes, text: str, language: str,
                              at: float | None = None) -> str | None:
        """
        Book-page memory (1 Dec 2026): a page read aloud successfully becomes its OWN memory record
        with the COMPLETE text (no length limit), even when it looks like the previous page. Faces are
        anonymised before the image is written (a frame whose faces cannot be checked is not kept);
        the 30-min deletion and Clear Memory apply as to every frame. Returns the frame id or None.
        """
        if self.store is None or not (text or "").strip() or not jpeg:
            return None
        at = at or time.time()

        def prepare() -> tuple[bytes, tuple[int, int], int, int]:
            image = Image.open(io.BytesIO(jpeg)).convert("RGB")
            image.thumbnail((1024, 1024))
            image, faces = privacy.protect_faces(image)
            buffer = io.BytesIO()
            image.save(buffer, format="JPEG", quality=80)
            return buffer.getvalue(), image.size, faces, dhash(analysis_image(image))

        try:
            data, size, faces, fingerprint = await asyncio.to_thread(prepare)
        except privacy.FacePrivacyError as error:
            print(f"[MEMORY] read page NOT stored (privacy check failed): {error}", flush=True)
            return None
        frame_id = uuid.uuid4().hex
        path = FRAMES_DIR / f"{frame_id}.jpg"
        await asyncio.to_thread(path.write_bytes, data)
        first_line = next((line.strip() for line in text.splitlines() if line.strip()), "")[:80]
        await self.store.run(self.store._insert_read_page, {
            "id": frame_id, "session": "reading", "device": device, "captured_at": at, "path": str(path),
            "width": size[0], "height": size[1], "keep_reason": "read page", "faces": faces,
            "dhash": f"{fingerprint:016x}", "analysis_source": READ_PAGE_SOURCE,
        }, {"caption": f"Page read aloud: {first_line}", "text": text,
            "text_languages": [language] if language else []})
        return frame_id

    async def read_pages(self, device: str, since: float, question: str | None = None) -> list[dict]:
        """
        This phone's pages read aloud since `since`, each with its COMPLETE text. With a question, the
        pages the keyword index (FTS5) finds for it come first (best first), then the others newest
        first; `match` says which. Pages of other phones are never returned.
        """
        if self.store is None:
            return []
        rows = await self.store.run(self.store._read_pages, device, since)
        if not rows:
            return []
        order: list[str] = []
        if question and question.strip():
            ids = {r["id"] for r in rows}
            for r in await self.store.run(self.store._fts, question, 50, device):
                if r["id"] in ids and r["id"] not in order:
                    order.append(r["id"])
        by_id = {r["id"]: r for r in rows}
        ranked = [by_id[i] for i in order] + [r for r in rows if r["id"] not in order]
        out = []
        for r in ranked:
            d = frame_dict(r)
            d["match"] = "keyword" if r["id"] in order else "recent"
            out.append(d)
        return out

    async def recent(self, seconds: float, limit: int = 20, device: str | None = None) -> list[dict]:
        if self.store is None:
            return []
        now = time.time()
        rows = await self.store.run(self.store._frames, now - seconds, now + 1, limit, device)
        return [frame_dict(r) for r in rows]

    async def record_qa(self, row: dict) -> None:
        if self.store:
            await self.store.run(self.store._insert_qa, row)


def rank_by_meaning(vector: list[float], rows: list, k: int, since: float | None = None) -> list[tuple[float, object]]:
    """Cosine similarity of the query vector with every stored embedding; best k."""
    # math.sumprod is implemented in C (Python 3.12+): ~15x faster than a
    # Python loop, so no numpy dependency is needed (bench_memory_db.py).
    qn = math.sqrt(math.sumprod(vector, vector)) or 1.0
    scored = []
    for r in rows:
        if since and r["captured_at"] < since:
            continue
        emb = struct.unpack(f"{len(r['embedding']) // 4}f", r["embedding"])
        en = math.sqrt(math.sumprod(emb, emb)) or 1.0
        scored.append((math.sumprod(vector, emb) / (qn * en), r))
    return sorted(scored, key=lambda x: -x[0])[:k]


# D1 colour eligibility (D1 phone test 30 Nov, snapshot d1_snapshot_20261130_021720): the colour
# histogram only tells views apart on RAW, BRIGHT images. Below DARK_BELOW (1) a stored frame is
# brightened by enhance(), so its look no longer matches the raw live view (same still image:
# 0.14-0.67 < 0.90), and (2) raw dark views pile into the darkest colour bin, so different scenes
# match (3/9 - 9/9 wrongly kept). Colour is used only when the warning's source image AND the live
# view are both raw-bright; otherwise colour is None and the fingerprint rule decides.
def _look_similarity(a: list, b: list) -> float:
    """Colour similarity of two looks (D1's colour signal) - for the same-object repetition rule."""
    import assistant_service                       # lazy: assistant_service imports this module
    return assistant_service._look_similarity(a, b)


def _live_frame(device: str):
    """The raw image the camera shows now (None if not streaming) - the same frame as _live_look."""
    from stream_service import hub
    latest = hub.latest(device)
    if latest is None or time.time() - latest[1] > 3.0:
        return None
    return latest[0]


def _raw_bright(image) -> bool:
    return brightness(analysis_image(image)) >= DARK_BELOW


def _bright_live_look(device: str) -> list | None:
    """Colour histogram of the live view, only if it is bright enough for D1's colour rule."""
    import assistant_service                       # lazy: assistant_service imports this module
    image = _live_frame(device)
    if image is None or not _raw_bright(image):
        return None
    return assistant_service._look_of(image)


def _colour_vs_live(path: str, device: str, raw_light: float | None = None) -> tuple[list | None, float | None, str]:
    """(colour histogram of a stored frame, its similarity to the live view, why colour is off)
    - hazards.still_visible. `raw_light`: the frame's brightness BEFORE enhance() (frames.brightness)."""
    import assistant_service                       # lazy: assistant_service imports this module
    if raw_light is None or raw_light < DARK_BELOW:
        return None, None, "dark source"           # its stored copy was brightened (or unknown)
    try:
        with Image.open(path) as im:
            look = assistant_service._look_of(im)
        live = _bright_live_look(device)
        return look, (assistant_service._look_similarity(look, live) if live else None), \
            ("" if live else "dark or no live view")
    except Exception:  # noqa: BLE001 - no image / no live view: fingerprint rule only
        return None, None, "unavailable"


def _live_colour_vs_live(image, device: str) -> tuple[list | None, float | None, str]:
    """Same as _colour_vs_live for a LIVE-view obstacle check (the probed view is not stored):
    (colour histogram of the probed view, its similarity to the live view now, why colour is off)."""
    import assistant_service                       # lazy: assistant_service imports this module
    try:
        if not _raw_bright(image):
            return None, None, "dark source"
        look = assistant_service._look_of(image)
        live = _bright_live_look(device)
        return look, (assistant_service._look_similarity(look, live) if live else None), \
            ("" if live else "dark or no live view")
    except Exception:  # noqa: BLE001 - fingerprint rule only
        return None, None, "unavailable"


def live_hash(device: str) -> int | None:
    """Fingerprint of what the phone's camera shows now (None if not streaming)."""
    from stream_service import hub        # lazy: stream_service does not import this module
    latest = hub.latest(device)
    if latest is None or time.time() - latest[1] > 3.0:
        return None
    return dhash(analysis_image(latest[0]))


memory = MemoryService()


# ======================================================================
# 4. API (dashboard timeline, search, Q&A history, alerts)
# ======================================================================

def _local_only(request: Request) -> None:
    if request.client and request.client.host not in {"127.0.0.1", "::1"}:
        raise HTTPException(403, "Local only.")


def _device(value: str | None) -> str | None:
    """Optional device filter (None = all devices)."""
    if not value:
        return None
    from stream_service import device_name
    return device_name(value)


@router.get("/memory/stats")
async def memory_stats(device: str | None = None):
    device = _device(device)
    counts = await memory.store.run(memory.store._counts, device) if memory.store else {}
    return {"device": device, "selection": memory.selection_stats(device), "analysis": memory.analysis_stats,
            "privacy": {**privacy.stats, **getattr(memory, "privacy_stats", {})},
            "warnings": memory.alert_book.stats,
            "vision": vision.status(),
            "store": counts, "retention_min": RETENTION_S / 60, "gemini_budget": budget.status()}


@router.get("/memory/frames")
async def memory_frames(minutes: float = 30, limit: int = 60, device: str | None = None):
    return {"frames": await memory.recent(minutes * 60, min(limit, 200), _device(device))}


@router.get("/memory/frames/{frame_id}.jpg")
async def memory_frame_image(frame_id: str, request: Request):
    _local_only(request)
    if not frame_id.isalnum() or memory.store is None:
        raise HTTPException(404, "Not found.")
    row = await memory.store.run(memory.store._frame, frame_id)
    if row is None or not Path(row["path"]).is_file():
        raise HTTPException(404, "Not found.")
    return FileResponse(row["path"], media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@router.get("/memory/search")
async def memory_search(q: str, k: int = 5, device: str | None = None):
    return {"query": q, "results": await memory.search(q, min(k, 20), device=_device(device))}


@router.get("/memory/qa")
async def memory_qa(limit: int = 50, device: str | None = None):
    if memory.store is None:
        return {"qa": []}
    rows = await memory.store.run(memory.store._qa, min(limit, 200), _device(device))
    return {"qa": [dict(r) for r in rows]}


ANSWER_HOLD_MAX_S = 30.0


def answer_playing(device: str | None) -> bool:
    """The phone is (probably) still playing its last answer: audio streaming started and its
    duration has not elapsed yet (+1 s), or the answer is still being generated (< 15 s old)."""
    job = memory.answer_jobs.get(device or "") if device else None
    if job is None:
        return False
    now = time.perf_counter()
    if now - job.started > ANSWER_HOLD_MAX_S:
        return False
    if not job.done:
        return not job.error and now - job.started < 15.0
    # Complete audio: played from the stream start (or, at the latest, from when it was finished).
    begin = min(t for t in (job.stream_started_at, job.finished_at) if t is not None) \
        if (job.stream_started_at or job.finished_at) else job.started
    return now < begin + job.audio_seconds() + 1.0


@router.get("/memory/alerts")
async def memory_alerts(after: float = 0, device: str | None = None, lang: str | None = None,
                        caps: str = ""):
    """
    Warnings still valid NOW: not expired, and the camera still shows the
    hazard scene (re-checked at every poll). Message in the user's language.
    `caps`: what the phone app can do. "pause_resume" (APK #10, Option D) = it pauses a playing
    answer for a warning and resumes it, so warnings are NOT held back while an answer plays
    (hands-free test 30 Nov: the 30-s hold ran out during an 84-s reading and held warnings
    expired unspoken). Without it (APK #9) the hold below is unchanged.
    """
    device = _device(device)
    hashes: dict[str, int | None] = {}

    def live_for(d: str) -> int | None:
        if d not in hashes:
            hashes[d] = live_hash(d)
        return hashes[d]

    pause_resume = "pause_resume" in {c.strip() for c in caps.split(",")}
    if not pause_resume and answer_playing(device):
        # APK #9 phone test: a cabinet warning cut a spoken answer and the answer never came back
        # (the phone stops the answer for a warning). The laptop knows when it handed out the
        # answer's audio: warnings wait until it has played (at most ANSWER_HOLD_MAX_S), then the
        # live re-check below still decides whether the hazard is in view.
        job = memory.answer_jobs.get(device)
        return {"alerts": [], "held": "answer playing",
                "hold": {"age_s": round(time.perf_counter() - job.started, 1), "done": job.done,
                         "audio_s": round(job.audio_seconds(), 1),
                         "stream_started_s": None if job.stream_started_at is None
                         else round(job.stream_started_at - job.started, 1),
                         "finished_s": None if job.finished_at is None else round(job.finished_at - job.started, 1)}}
    import assistant_service                       # lazy: assistant_service imports this module
    looks: dict[str, list | None] = {}

    def colour_for(alert: dict) -> float | None:
        if not alert.get("look"):                  # no look = dark/brightened source: fingerprint only
            return None
        if alert["device"] not in looks:
            looks[alert["device"]] = _bright_live_look(alert["device"])   # None if the live view is dark
        live = looks[alert["device"]]
        return assistant_service._look_similarity(alert["look"], live) if live else None

    def check_alerts():
        book = memory.alert_book
        return book.active(device, after, live_for, None, colour_for), list(book.ended), list(book.rechecks)

    active, ended, rechecks = await asyncio.to_thread(check_alerts)
    for r in rechecks:                             # D1 evidence: every pre-delivery re-check (numbers only)
        diagnostics.record("warning", "recheck", device or "", **r)
    for e in ended:                                # why a warning ended (diagnostics only, no image)
        x = e["alert"]
        diagnostics.record("warning", e["outcome"], x["device"], id=x["id"], hazard=x["hazard"],
                           position=x["details"].get("position"), delivered=e["delivered"],
                           live_view=e.get("live_view"), bits=e.get("bits"), colour=e.get("colour"),
                           age_s=round(time.time() - x["at"], 1), reason=x.get("reason", ""))
    out = []
    for a in active:
        language = lang or memory.device_language.get(a["device"]) or "en"
        language = language if language in ("en", "fr", "ar", "ar-LB") else "en"
        message = hazard_rules.message(a["details"], language)
        if a.get("sent_message") != message:       # exact outgoing text, once per warning and text
            a["sent_message"] = message
            diagnostics.record("warning", "sent", a["device"], id=a["id"], hazard=a["hazard"],
                               position=a["details"].get("position"), language=language, message=message)
        out.append({"id": a["id"], "at": a["at"], "device": a["device"], "hazard": a["hazard"],
                    "position": a["details"].get("position"), "certain": a["details"].get("certain"),
                    "message": message, "language": language,
                    "expires_in": round(a["expires_at"] - time.time(), 1), "frame_id": a["frame_id"]})
    return {"alerts": out}


@router.get("/memory/alerts/history")
async def memory_alert_history(device: str | None = None, limit: int = 30):
    """Warnings spoken earlier (dashboard), newest first; 'active' = still valid now."""
    device = _device(device)
    now = time.time()
    active_ids = {a["id"] for a in memory.alert_book.alerts}
    rows = [a for a in reversed(memory.alert_book.history) if device is None or a["device"] == device]
    def since(t):
        return round(t - a["at"], 1) if t else None

    out = []
    for a in rows[:min(limit, 100)]:
        out.append({"id": a["id"], "at": a["at"], "device": a["device"], "hazard": a["hazard"],
                    "position": a["details"].get("position"), "certain": a["details"].get("certain"),
                    "message_en": hazard_rules.message(a["details"], "en"), "frame_id": a["frame_id"],
                    "active": a["id"] in active_ids and now <= a["expires_at"],
                    # lifecycle: detected (after capture) -> generated -> delivered -> displayed -> spoken
                    "detected_after_s": a.get("detected_after_s"),
                    "delivered_after_s": since(a.get("delivered_at")),
                    "displayed_after_s": since(a.get("displayed_at")),
                    "spoken_after_s": since(a.get("spoken_at")),
                    "outcome": a.get("outcome", "generated"), "reason": a.get("reason", "")})
    return {"warnings": out}


@router.post("/memory/alerts/{alert_id}/ack")
async def memory_alert_ack(alert_id: str, event: str, reason: str = ""):
    """The phone reports a warning as displayed / spoken / skipped (reason)."""
    alert = memory.alert_book.mark(alert_id, event, reason)
    if alert is None:
        raise HTTPException(404, "Unknown warning or event.")
    return {"ok": True, "outcome": alert["outcome"]}


@router.delete("/memory")
async def memory_clear(request: Request, device: str | None = None):
    _local_only(request)
    device = _device(device)
    deleted = await memory.store.run(memory.store._clear, device) if memory.store else 0
    memory.alert_book.clear(device)
    return {"deleted_frames": deleted}
