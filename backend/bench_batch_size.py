"""
Controlled experiment (approved, 6 Gemini requests max): background frame analysis with BATCH 4 vs
BATCH 8 on the SAME 16 real stored frames, same model, prompt, settings and image order, sequential,
no retries. Production code and configuration are NOT changed: the request is built exactly like
memory_service.analyze_batch (ANALYSIS_PROMPT, "Image i:" + JPEG, FrameAnalysis schema).

Usage: .venv\\Scripts\\python bench_batch_size.py   (writes bench_batch_size.json, local only)
"""
import asyncio
import json
import sqlite3
import time
from pathlib import Path

from google import genai
from google.genai import types

import config
import memory_service as ms
import vision
from quota import budget

HERE = Path(__file__).parent


def frames(n: int = 16) -> list[sqlite3.Row]:
    db = sqlite3.connect(HERE / "storage" / "memory" / "memory.db")
    db.row_factory = sqlite3.Row
    rows = db.execute("SELECT id, captured_at, path FROM frames WHERE device NOT LIKE 'itest%' "
                      "ORDER BY captured_at").fetchall()
    rows = [r for r in rows if Path(r["path"]).is_file()]
    return rows[:n]


async def run_batches(client, model: str, rows, size: int) -> tuple[dict, list]:
    out, log = {}, []
    cfg = types.GenerateContentConfig(temperature=0.1, response_mime_type="application/json",
                                      response_schema=list[ms.FrameAnalysis],
                                      thinking_config=types.ThinkingConfig(thinking_level="minimal"))
    for start in range(0, len(rows), size):
        batch = rows[start:start + size]
        parts: list = [ms.ANALYSIS_PROMPT]
        for i, r in enumerate(batch):
            parts.append(f"Image {i}:")
            parts.append(types.Part.from_bytes(data=Path(r["path"]).read_bytes(), mime_type="image/jpeg"))
        budget.record("background", model)                 # counted like production
        t = time.perf_counter()
        try:
            resp = await client.aio.models.generate_content(model=model, contents=parts, config=cfg)
            got = [ms.FrameAnalysis.model_validate(x).model_dump() for x in json.loads(resp.text)]
            by = {a["index"]: a for a in got if 0 <= a["index"] < len(batch)}
            for i, r in enumerate(batch):
                out[r["id"]] = by.get(i)
            log.append({"batch": start // size, "frames": len(batch), "s": round(time.perf_counter() - t, 2),
                        "returned": len(by), "error": None})
        except Exception as error:  # noqa: BLE001 - recorded, no retry
            log.append({"batch": start // size, "frames": len(batch), "s": round(time.perf_counter() - t, 2),
                        "returned": 0, "error": f"{type(error).__name__}: {str(error)[:120]}"})
    return out, log


async def main():
    rows = frames()
    model = vision.chain()[0]
    client = genai.Client(api_key=config.GEMINI_API_KEY)
    print(f"{len(rows)} real frames, model {model}")
    b4, log4 = await run_batches(client, model, rows, 4)
    b8, log8 = await run_batches(client, model, rows, 8)
    print("batch 4:", log4)
    print("batch 8:", log8)
    json.dump({"model": model, "ids": [r["id"] for r in rows], "b4": b4, "b8": b8, "log4": log4, "log8": log8},
              open(HERE / "bench_batch_size.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)

asyncio.run(main())
