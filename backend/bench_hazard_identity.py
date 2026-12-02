"""
LIVE experiment (Finding #2, 30 Nov 2026): can a box in the image give each obstacle a PHYSICAL
identity, so repetition is suppressed for the same object (changing words / position label) but
NOT for a different object of the same kind? REAL Gemini requests - run only with approval:
    .venv\\Scripts\\python bench_hazard_identity.py --yes
Without --yes: prints the plan and sends nothing.

Request = the production obstacle check (same prompt, model, temperature, thinking) + box_2d.
Frames: APK #11/#12 snapshots (private, git-ignored) + 2 composites (two objects of one kind).
Results -> storage/apk12_T5_correct_snapshot_20261130_172023/analysis/hazard_identity_<time>.json
"""
import asyncio
import io
import json
import sys
import time
from pathlib import Path

from google import genai
from google.genai import types
from PIL import Image
from pydantic import BaseModel, Field

import config
import hazards as hazard_rules
import memory_service as m
import vision

S = Path(__file__).resolve().parent / "storage"
A = S / "apk12_T5_correct_snapshot_20261130_172023" / "frames"
T2 = S / "apk11_T2_snapshot_20261130_155237" / "frames"
T2B = S / "apk11_T2b_snapshot_20261130_160054" / "frames"
T1 = S / "apk11_T1_snapshot_20261130_154456" / "frames"
OUT = S / "apk12_T5_correct_snapshot_20261130_172023" / "analysis"


class HazardWithBox(hazard_rules.Hazard):
    box_2d: list[int] = Field(description="[ymin, xmin, ymax, xmax] of this obstacle in the image, each 0-1000.")


class Probe(BaseModel):
    hazards: list[HazardWithBox] = Field(default_factory=list, description=hazard_rules.HAZARD_FIELD_DESCRIPTION)


PROMPT = m.HAZARD_PROMPT        # production prompt (includes the box_2d sentence since 30 Nov 2026)

PLAN = (
    [("A_same_adapter", A / n) for n in (
        "1ce2994f0a2a4e5b80981844eca94f82.jpg", "bdc801f59b244d85a41bc3f8356af57a.jpg",
        "9f1791e1517c476d97737bf97664f59a.jpg", "6d3e710d26fc41b7bf4680e504a133ee.jpg",
        "020ddbd4d1bf408fb67a0e7107968e8f.jpg", "ac7da07a293e4516b55be590a7871fb6.jpg",
        "9e2409b586154f1291c0f20700d4a3a6.jpg")]
    + [("B_chair_and_backpack", T2 / n) for n in (
        "1e2855b08f874af68824eb01b64db6aa.jpg", "51063ab13bf3479b84e10d69e07883a6.jpg",
        "8349fdcc033f41b7badc3b912a2d70b9.jpg", "bc63633430f44d71916d819f5ccdd5e0.jpg",
        "4b88f9d4732e4fae87e5bce5d1091518.jpg")]
    + [("C_chair_relabelled", T2B / n) for n in (
        "0fa14ba0897945e08a6fdeae0cae7f2f.jpg", "7755946a3938417783faa920dfacc9df.jpg",
        "8e32b10f973b4ff59e12ad06f6dbfd5d.jpg", "10aeecb3d48749668de35a7ae6485cc8.jpg",
        "0c394ae18b61403288c6d9413145fb75.jpg")]
    + [("D_two_chairs_composite", None), ("D_two_adapters_composite", None)]
)


def composite(kind: str) -> bytes:
    """Two DIFFERENT physical scenes side by side = two objects of one kind in one view."""
    if kind == "D_two_chairs_composite":
        left, right = T1 / "6b337309e632439f9f66ffd634afa381.jpg", T2B / "0fa14ba0897945e08a6fdeae0cae7f2f.jpg"
    else:
        left, right = A / "9f1791e1517c476d97737bf97664f59a.jpg", A / "1ce2994f0a2a4e5b80981844eca94f82.jpg"
    a, b = Image.open(left).convert("RGB"), Image.open(right).convert("RGB")
    h = min(a.height, b.height)
    a, b = a.resize((a.width * h // a.height, h)), b.resize((b.width * h // b.height, h))
    img = Image.new("RGB", (a.width + b.width, h))
    img.paste(a, (0, 0))
    img.paste(b, (a.width, 0))
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=88)
    return out.getvalue()


async def run() -> None:
    client = genai.Client(api_key=config.GEMINI_API_KEY)
    cfg = types.GenerateContentConfig(temperature=0.1, response_mime_type="application/json", response_schema=Probe,
                                      thinking_config=types.ThinkingConfig(thinking_level="minimal"))
    rows = []
    skip = {a for a in sys.argv[1:] if not a.startswith("--")}          # frames already measured
    out = OUT / f"hazard_identity_{time.strftime('%H%M%S')}.json"
    first = True
    for case, path in PLAN:
        if (path.name[:8] if path else case) in skip:
            continue
        if not first:
            await asyncio.sleep(5.0)              # stay under the 15/min limit (no retry on a 429)
        first = False
        jpeg = path.read_bytes() if path else composite(case)
        t = time.perf_counter()
        response, model = await vision.generate(client, [PROMPT, types.Part.from_bytes(data=jpeg, mime_type="image/jpeg")],
                                                cfg, kind="user", attempt_timeout=20.0, models=[vision.chain()[0]])
        found = Probe.model_validate_json(response.text).model_dump()["hazards"]
        rows.append({"case": case, "frame": path.name if path else case, "s": round(time.perf_counter() - t, 1),
                     "model": model, "hazards": [{k: h[k] for k in ("label_en", "position", "in_path", "box_2d")} for h in found]})
        print(case, rows[-1]["frame"][:8], [(h["label_en"], h["position"], h["box_2d"]) for h in rows[-1]["hazards"]], flush=True)
        out.write_text(json.dumps(rows, indent=1), encoding="utf-8")      # saved after every request
    print("->", out)


if __name__ == "__main__":
    print(f"{len(PLAN)} REAL requests to {vision.chain()[0]}:")
    for case, path in PLAN:
        assert path is None or path.is_file(), path
        print("  ", case, path.name if path else "(composite)")
    if "--yes" not in sys.argv:
        print("Nothing sent. Run with --yes after approval.")
        sys.exit(0)
    asyncio.run(run())
