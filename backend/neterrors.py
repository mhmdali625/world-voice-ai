"""
Is this exception a network failure (no internet, connection reset, DNS,
TLS)? The cloud SDKs use different HTTP stacks (httpx, and the Gemini SDK
its own copy "httpcore2"/"httpx2"), so the check is by origin, not by class.
"""

NETWORK_MODULES = {"httpx", "httpcore", "httpx2", "httpcore2", "anyio", "ssl", "socket", "h11", "h2"}


def is_network_error(error: BaseException) -> bool:
    if isinstance(error, (OSError, ConnectionError, TimeoutError)):
        return True
    for cls in type(error).__mro__:
        root = (cls.__module__ or "").split(".")[0]
        if root in NETWORK_MODULES:
            return True
    return False


# ---------------- "probably offline" ----------------
# After a network failure, cloud steps that cannot succeed (cloud speech
# recognition, Groq, other Gemini models, cloud voices) are skipped for a
# while and the local services answer at once. Any cloud success clears it.
import time as _time

OFFLINE_HOLD_S = 30.0
_last_failure = 0.0
_last_success = 0.0


_recent_failures: list[float] = []


def note_network_failure() -> None:
    global _last_failure
    _last_failure = _time.time()
    _recent_failures.append(_last_failure)
    del _recent_failures[:-10]


def note_network_success() -> None:
    global _last_success
    _last_success = _time.time()


def probably_offline() -> bool:
    """The connectivity probe says offline, or at least TWO network failures in the last
    30 s and no cloud success since (one dropped connection must not skip Groq)."""
    if NET_STATE["online"] is False:
        return True
    now = _time.time()
    recent = [f for f in _recent_failures if now - f < OFFLINE_HOLD_S and f > _last_success]
    return len(recent) >= 2



# ---------------- active connectivity probe ----------------
# Phone test offline (internet cut, laptop + phone still on the same Wi-Fi): the first
# question still tried Gemini, then cloud Whisper, Groq and Azure, each failing slowly
# (DNS / connect timeouts) -> the local model got 10 s of a 20 s budget and the voice
# lost ~3 s on Azure. A background probe (TCP connect to the cloud API host, no request,
# no quota) now KNOWS the state before a question arrives: 2 failed probes -> offline
# (cloud skipped at once); 1 success -> online again (cloud providers restored).
import asyncio as _asyncio
import os as _os

PROBE_HOSTS = [h.strip() for h in _os.getenv(
    "WV_NET_PROBE_HOSTS", "generativelanguage.googleapis.com,api.groq.com").split(",") if h.strip()]
PROBE_TIMEOUT_S = 2.5
PROBE_ONLINE_EVERY_S = 15.0
PROBE_OFFLINE_EVERY_S = 4.0
NET_STATE = {"online": None, "failed_probes": 0, "changed_at": None, "last_probe_s": None, "probes": 0}


async def _reachable(host: str) -> bool:
    name, _, port = host.partition(":")
    try:
        _, writer = await _asyncio.wait_for(_asyncio.open_connection(name, int(port or 443)), PROBE_TIMEOUT_S)
    except Exception:  # noqa: BLE001 - DNS failure, refused, timeout: not reachable
        return False
    writer.close()
    try:
        await writer.wait_closed()
    except Exception:  # noqa: BLE001
        pass
    return True


async def probe_once() -> bool:
    t = _time.perf_counter()
    results = await _asyncio.gather(*(_reachable(h) for h in PROBE_HOSTS))
    ok = any(results)
    NET_STATE["probes"] += 1
    NET_STATE["last_probe_s"] = round(_time.perf_counter() - t, 2)
    if ok:
        NET_STATE["failed_probes"] = 0
        if NET_STATE["online"] is not True:
            NET_STATE["changed_at"] = _time.time()
            if NET_STATE["online"] is False:
                print("[NET] internet is back: cloud providers restored", flush=True)
        NET_STATE["online"] = True
        note_network_success()
    else:
        NET_STATE["failed_probes"] += 1
        if NET_STATE["failed_probes"] >= 2 and NET_STATE["online"] is not False:
            NET_STATE["online"] = False
            NET_STATE["changed_at"] = _time.time()
            print("[NET] no internet (cloud API hosts unreachable): local AI only, cloud skipped", flush=True)
    return ok


async def monitor_connectivity() -> None:
    while True:
        try:
            await probe_once()
        except Exception as error:  # noqa: BLE001 - never stop the monitor
            print(f"[NET] probe error: {type(error).__name__}", flush=True)
        await _asyncio.sleep(PROBE_OFFLINE_EVERY_S if NET_STATE["online"] is False else PROBE_ONLINE_EVERY_S)


def known_offline() -> bool:
    """The probe established that the internet is unreachable (not just one slow request)."""
    return NET_STATE["online"] is False
