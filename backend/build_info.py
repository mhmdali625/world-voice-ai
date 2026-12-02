"""
Which backend code is RUNNING (APK #8 audit, M1: the phone talked to a backend started before
the round's changes and nothing showed it).

BUILD_ID = hash of the backend's .py files as loaded at start-up. The same files give the same id,
so `start_all.ps1` (and anyone) can compute the expected id from disk and compare it with the id
the phone-facing LAN endpoint reports (/health). The app shows it in Settings, the dashboard on
System, and every diagnostic event carries it.
"""
import hashlib
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def code_hash(folder: Path = HERE) -> str:
    h = hashlib.sha256()
    for path in sorted(folder.glob("*.py")):
        if path.name.startswith(("test_", "bench_", "e2e_", "check_", "probe_", "integration_")):
            continue                                  # test tools do not change what the server runs
        h.update(path.name.encode())
        h.update(path.read_bytes().replace(b"\r\n", b"\n"))
    return h.hexdigest()[:10]


BUILD_ID = code_hash()
STARTED_AT = time.time()


def info() -> dict:
    return {"build": BUILD_ID, "started_at": round(STARTED_AT),
            "started": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(STARTED_AT))}


if __name__ == "__main__":                            # expected id of the code on disk
    print(code_hash())
