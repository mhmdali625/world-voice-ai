"""
Search index privacy (APK #10, 30 Nov 2026) - offline, no cloud, temporary database.

After "clear memory" (0 frames) the keyword index still held captions / read text of deleted
frames (one was "A blank white image", frame df629bdc: analysed by the slow local model while
the frame was deleted). Checks:
  1. the real local-analysis path: the frame is deleted WHILE it is analysed -> no index entry,
     nothing searchable, no frame row resurrected
  2. _save_analysis / _copy_analysis on a deleted frame store nothing and report it
  3. the normal path is unchanged: an existing frame is analysed, indexed and found
  4. index entries left by older versions are removed at start; valid entries are kept
  5. clear (all) leaves an EMPTY index; clear (one phone) keeps the other phone's entries
Usage: .venv\\Scripts\\python test_memory_index_privacy.py
"""
import os as _os, sys as _sys, tempfile as _tempfile
_os.environ["WV_DIAG_DIR"] = _tempfile.mkdtemp(prefix="wv_test_diag_")
_os.environ["WV_QUOTA_STATE"] = _os.path.join(_tempfile.mkdtemp(prefix="wv_test_quota_"), "quota_state.json")
if "--live" not in _sys.argv:
    _os.environ["GEMINI_API_KEY"] = ""
    _os.environ["GROQ_API_KEY"] = ""

import asyncio
import sqlite3
import sys
import tempfile
import time
import uuid
from pathlib import Path

from PIL import Image

import memory_service as m

results: list[tuple[bool, str, str]] = []


def check(ok, name: str, detail: str = "") -> None:
    results.append((bool(ok), name, detail))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}  -> {detail}", flush=True)


TMP = Path(tempfile.mkdtemp(prefix="wv_index_test_"))
m.FRAMES_DIR = TMP / "frames"
m.FRAMES_DIR.mkdir(parents=True, exist_ok=True)


def add_frame(store: m.MemoryStore, device: str = "phone-a", age_s: float = 0.0) -> str:
    frame_id = uuid.uuid4().hex
    path = m.FRAMES_DIR / f"{frame_id}.jpg"
    Image.new("RGB", (64, 64), (200, 200, 200)).save(path)
    store._insert_frame({"id": frame_id, "session": "s", "device": device, "captured_at": time.time() - age_s,
                         "path": str(path), "width": 64, "height": 64, "sharpness": 100.0, "brightness": 200.0,
                         "edges": 1.0, "novelty": 64, "enhanced": "", "keep_reason": "new view"})
    return frame_id


def index_ids(store: m.MemoryStore) -> list[str]:
    return [r[0] for r in store.db.execute("SELECT id FROM frames_fts")]


ANALYSIS = {"caption": "A blank white image with no visible text or objects.", "text": "SEFENA",
            "text_languages": ["en"], "objects": ["paper", "towel"], "hazards": []}


async def main() -> None:
    print("\n[1] Real local-analysis path: frame deleted while it is analysed", flush=True)
    svc = m.MemoryService()
    svc.store = m.MemoryStore(TMP / "race.db")
    fid = add_frame(svc.store)
    started, release = asyncio.Event(), asyncio.Event()

    async def slow_local_model(jpeg: bytes) -> dict:
        started.set()
        await release.wait()                     # the frame is deleted while we "think"
        return dict(ANALYSIS)

    async def no_embedding(texts):
        return [None for _ in texts]

    svc.local_analyze = slow_local_model
    svc.embed = no_embedding
    rows = await svc.store.run(svc.store._pending, 10)
    job = asyncio.create_task(svc._analyze_without_gemini(rows))
    await asyncio.wait_for(started.wait(), 5)
    await svc.store.run(svc.store._delete_ids, [fid])          # retention / discard / clear
    release.set()
    await asyncio.wait_for(job, 5)
    check(index_ids(svc.store) == [], "no index entry for the deleted frame", f"index {index_ids(svc.store)}")
    hits = await svc.search("blank white sefena")
    check(not hits, "nothing searchable", f"{len(hits)} hit(s)")
    frames = svc.store.db.execute("SELECT COUNT(*) FROM frames").fetchone()[0]
    check(frames == 0, "the frame row is not resurrected", f"{frames} frame row(s)")

    print("\n[2] The store helpers on a deleted frame", flush=True)
    store = m.MemoryStore(TMP / "helpers.db")
    gone = add_frame(store)
    source_id = add_frame(store)
    store._save_analysis(source_id, ANALYSIS, None)
    store._delete_ids([gone])
    saved = store._save_analysis(gone, ANALYSIS, None)
    src = store.db.execute("SELECT * FROM frames WHERE id=?", (source_id,)).fetchone()
    copied = store._copy_analysis(gone, src)
    check(saved is False and copied is False, "both report that nothing was stored", f"{saved}, {copied}")
    check(index_ids(store) == [source_id], "only the existing frame is indexed", f"index {index_ids(store)}")

    print("\n[3] Normal path unchanged", flush=True)
    svc2 = m.MemoryService()
    svc2.store = m.MemoryStore(TMP / "normal.db")
    svc2.local_analyze, svc2.embed = slow_local_model, no_embedding
    release.set()
    kept = add_frame(svc2.store)
    rows = await svc2.store.run(svc2.store._pending, 10)
    await svc2._analyze_without_gemini(rows)
    hits = await svc2.search("blank white sefena")
    check(hits and hits[0]["id"] == kept and index_ids(svc2.store) == [kept],
          "an existing frame is analysed, indexed and found", f"{len(hits)} hit(s)")
    copy_target = add_frame(svc2.store)
    src = svc2.store.db.execute("SELECT * FROM frames WHERE id=?", (kept,)).fetchone()
    check(svc2.store._copy_analysis(copy_target, src) is True and copy_target in index_ids(svc2.store),
          "reused analysis still indexed", f"index {len(index_ids(svc2.store))}")

    print("\n[4] Entries left by older versions are removed at start", flush=True)
    path = TMP / "legacy.db"
    old = m.MemoryStore(path)
    valid = add_frame(old)
    old._save_analysis(valid, ANALYSIS, None)
    old.db.execute("INSERT INTO frames_fts (id, caption, ocr_text, objects) VALUES (?,?,?,?)",
                   ("df629bdc870a464ebb4cdf251be39e10", "A blank white image", "", ""))   # as found 30 Nov
    old.db.commit()
    old.db.close()
    reopened = m.MemoryStore(path)
    check(index_ids(reopened) == [valid], "orphan removed, the valid entry kept", f"index {index_ids(reopened)}")

    print("\n[5] Clear memory", flush=True)
    store = m.MemoryStore(TMP / "clear.db")
    a1, b1 = add_frame(store, "phone-a"), add_frame(store, "phone-b")
    store._save_analysis(a1, ANALYSIS, None)
    store._save_analysis(b1, ANALYSIS, None)
    store.db.execute("INSERT INTO frames_fts (id, caption, ocr_text, objects) VALUES ('orphan', 'x', '', '')")
    store.db.commit()
    store._clear("phone-a")
    check(index_ids(store) == [b1], "clear one phone: its entries and orphans gone, the other phone's kept",
          f"index {index_ids(store)}")
    store._clear(None)
    check(index_ids(store) == [], "clear all: the index is empty", f"index {index_ids(store)}")

    failed = [r for r in results if not r[0]]
    print(f"\n{len(results) - len(failed)}/{len(results)} index privacy checks passed", flush=True)
    sys.exit(1 if failed else 0)


asyncio.run(main())
