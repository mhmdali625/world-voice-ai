"""
Warnings without being asked (bonus): obstacles in the user's path.

A hazard found in an analysed frame becomes a spoken warning only if:
  * it is an OBSTACLE in the walking path (ordinary objects at the side,
    pictures on a wall, signs ... are not hazards);
  * the camera STILL shows that scene: the live view is compared with the
    hazard frame by image fingerprint (dHash) when the alert is created
    and again every time the phone asks for warnings;
  * it is recent: an alert expires after ALERT_TTL_S;
  * the same hazard at the same position was not DELIVERED to this phone
    (displayed or spoken) in the last REPEAT_S seconds, and is not already
    waiting to be delivered.

Phone test (APK #4): closed-door warnings were CREATED (dashboard 1:11:10, 1:12:19,
1:13:09) but never heard. The 45-s repetition rule started at creation: a warning
that expired unheard (phone busy - e.g. stuck in "speaking" - for its 10 s) still
blocked the same door for 45 s. Now repetition counts from delivery, and each
warning records its lifecycle (detected -> generated -> delivered -> displayed ->
spoken, or expired / skipped with the reason) for the dashboard.

The message is in the user's language (that of their last question),
says where the obstacle is, says so when the position is uncertain, and
never claims that anything is safe.
"""

import re
import time
from typing import Literal

from pydantic import BaseModel, Field

ALERT_TTL_S = 10.0          # a warning older than this is never spoken
MAX_FRAME_AGE_S = 45.0      # older hazard frames are ignored (local analysis takes ~20 s);
                            # freshness itself is guaranteed by the live-view check below
STILL_VISIBLE_BITS = 14     # dHash distance (of 64): live view still shows the hazard scene
REPEAT_S = 45.0             # same hazard + position not repeated within this time


class Hazard(BaseModel):
    label_en: str = Field(description="Short English noun phrase, e.g. 'closed door', 'stairs going down'.")
    label_fr: str = Field(description="The same in French, e.g. 'porte fermée', 'escalier qui descend'.")
    label_ar: str = Field(description="The same in Modern Standard Arabic, e.g. 'باب مغلق', 'درج نازل'.")
    label_lb: str = Field(description="The same in Lebanese Arabic, e.g. 'باب مسكّر', 'درج نازل'.")
    position: Literal["ahead", "left", "right", "unknown"] = Field(description=(
        "Where it is relative to the walking direction; 'unknown' if it cannot be established."))
    in_path: bool = Field(description=(
        "True only if it blocks or is inside the walking path directly ahead or very close "
        "(a closed door ahead, stairs or a step ahead, an object on the floor ahead, a low "
        "obstacle at head height). False for ordinary objects at the side, on a wall or far away."))
    certain: bool = Field(description="False if it is unclear whether it is really an obstacle or where it is.")


HAZARD_FIELD_DESCRIPTION = (
    "Obstacles for a blind pedestrian walking forward, with position and whether they are in the "
    "walking path. Ordinary objects that do not block the way (furniture at the side, a picture or "
    "sign on a wall, a table far away) are NOT hazards. Empty list if there is no obstacle.")

_POSITION = {
    "en": {"ahead": "ahead of you", "left": "on your left", "right": "on your right"},
    "fr": {"ahead": "devant vous", "left": "à votre gauche", "right": "à votre droite"},
    "ar": {"ahead": "أمامك", "left": "على يسارك", "right": "على يمينك"},
    "ar-LB": {"ahead": "قدّامك", "left": "عشمالك", "right": "عيمينك"},
}


# Phone test APK #5: "Caution: sofa ahead ahead of you." The model sometimes puts the position
# into the label ("sofa ahead"); the message adds the position itself, so it is removed here.
_POSITION_WORDS = re.compile(
    r"\s+(straight ahead|right ahead|ahead( of you)?|in front( of you)?|on (your|the) (left|right)|"
    r"to (your|the) (left|right)|on the (left|right) side|nearby|close by|devant( vous)?|"
    r"à (votre )?(gauche|droite)|à proximité)\s*$"
    r"|\s+(أمامك|قدامك|قدّامك|على يسارك|على يمينك|عشمالك|عيمينك|عاليمين|عالشمال)\s*$",
    re.IGNORECASE)


def label_for(hazard: dict, language: str) -> str:
    key = {"fr": "label_fr", "ar": "label_ar", "ar-LB": "label_lb"}.get(language, "label_en")
    label = (hazard.get(key) or hazard.get("label_en") or "").strip().rstrip(".")
    for _ in range(2):                                   # "sofa ahead of you", "door right ahead"
        label = _POSITION_WORDS.sub("", label).strip()
    return label or (hazard.get("label_en") or "").strip()


def message(hazard: dict, language: str) -> str:
    """The spoken warning; uncertain position -> says so. Never says 'safe'."""
    language = language if language in _POSITION else "en"
    label = label_for(hazard, language)
    known = hazard.get("position") in ("ahead", "left", "right") and hazard.get("certain", True)
    where = _POSITION[language].get(hazard.get("position", ""), "")
    if language == "fr":
        return (f"Attention : {label} {where}." if known else
                f"Attention : {label} possible à proximité. Je ne sais pas exactement où.")
    if language == "ar":
        return (f"انتبه: يوجد {label} {where}." if known else
                f"انتبه: قد يوجد {label} قريبًا، ولست متأكدًا من مكانه.")
    if language == "ar-LB":
        return (f"انتبه: في {label} {where}." if known else
                f"انتبه: في شي {label} قريب، بس مش متأكد وين بالزبط.")
    return (f"Caution: {label} {where}." if known else
            f"Caution: possible {label} nearby. I can't tell exactly where.")


def is_obstacle(hazard: dict) -> bool:
    return bool(hazard.get("in_path")) and bool(hazard.get("label_en", "").strip())


def hamming(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


# A hand-held phone on the SAME view changes the 64-bit fingerprint by 12-32 bits (real frames), so
# 59 correctly detected obstacles were dropped as "camera moved" (APK #7-#9 diagnostics). Colour
# similarity of the hazard frame and the live view is the second signal: on 120 pairs of REAL stored
# frames, >= 0.90 kept 16/26 same-view pairs (fingerprint alone: 6) and 0/94 different views.
SAME_COLOURS = 0.90


def still_visible(hazard_hash: int, live_hash: int | None, colour: float | None = None) -> bool:
    if live_hash is None:
        return False
    return hamming(hazard_hash, live_hash) <= STILL_VISIBLE_BITS or (colour is not None and colour >= SAME_COLOURS)


# ========================================
# SAME PHYSICAL OBJECT (APK #11 T2b + APK #12, 30 Nov 2026)
# ========================================
# Repetition was keyed by the model's free TEXT (label + position): one stationary power adapter
# was warned 4 times in 90 s as "cable on the floor" / "power adapter on the floor (left)" / "power
# brick and cables" / "power adapter and cable (left)", and one chair "ahead" then "left". The
# obstacle check now also returns the object's box. A detection is the SAME object as a warning
# announced in the last REPEAT_S (or still waiting) only if ALL hold: D1 says it is the same view,
# the boxes overlap (IoU >= SAME_OBJECT_IOU) and the labels share a noun. Measured on 19 real
# frames (bench_hazard_identity.py): same object 76 pairs IoU >= 0.37, different objects 102 pairs
# IoU <= 0.24; with all three conditions 44/50 same-object re-wordings merged, 0/84 different
# objects merged. Two objects of one kind side by side have separate boxes and are never merged.
SAME_OBJECT_IOU = 0.3
_NOT_NOUNS = {"on", "the", "floor", "and", "a", "an", "of", "in", "with", "to", "at", "near", "edge", "small",
              "large", "big", "yellow", "purple", "plastic", "wooden", "black", "white", "closed", "open"}


def valid_box(box) -> tuple[float, float, float, float] | None:
    """[ymin, xmin, ymax, xmax] in 0-1000, non-empty; anything else = no box."""
    try:
        y1, x1, y2, x2 = (float(v) for v in box)
    except (TypeError, ValueError):
        return None
    if not (0 <= y1 < y2 <= 1000 and 0 <= x1 < x2 <= 1000):
        return None
    return y1, x1, y2, x2


def box_iou(a: tuple, b: tuple) -> float:
    y1, x1, y2, x2 = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, y2 - y1) * max(0.0, x2 - x1)
    area = lambda r: (r[2] - r[0]) * (r[3] - r[1])
    union = area(a) + area(b) - inter
    return inter / union if union > 0 else 0.0


# Words for PARTS of one object (the model named one power supply "cable", "power adapter" and
# "power brick" in turn). A noun only guards against merging two OVERLAPPING different objects (a
# bag lying on a chair); merging still needs the same view and overlapping boxes.
_SAME_THING = {w: "power-supply" for w in ("cable", "cord", "wire", "adapter", "charger", "brick", "plug", "power")}


def label_nouns(label: str) -> set[str]:
    words = (w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w
             for w in re.findall(r"[a-z]+", (label or "").lower()))
    return {_SAME_THING.get(w, w) for w in words if w not in _NOT_NOUNS}


class AlertBook:
    """Active warnings per phone: creation rules, expiry, repetition."""

    def __init__(self) -> None:
        self.alerts: list[dict] = []
        self.history: list[dict] = []            # every warning created (dashboard), newest last
        self.ended: list[dict] = []              # alerts the last active() call ended (diagnostics only)
        # APK #10: a warning was withdrawn on ONE live sample (20 bits, colour 0.867) while the chair
        # was still in view; passing re-checks were never logged, so the live samples around it are
        # unknown. Every re-check of a not-yet-delivered warning is now kept (numbers only, no image)
        # as evidence for a D1 decision; the rule itself is unchanged.
        self.rechecks: list[dict] = []           # re-checks of the last active() call (diagnostics only)
        self.last_announced: dict[tuple[str, str, str], float] = {}
        self.stats = {"hazards_seen": 0, "not_obstacle": 0, "stale_frame": 0, "camera_moved": 0,
                      "repeated": 0, "already_waiting": 0, "created": 0, "delivered": 0, "displayed": 0,
                      "spoken": 0, "skipped": 0, "expired": 0, "expired_undelivered": 0,
                      "expired_unspoken": 0, "withdrawn": 0, "same_object": 0}

    def _same_object(self, device: str, hazard: dict, frame_hash: int, look: list | None, now: float,
                     look_similarity) -> dict | None:
        """A warning about the SAME physical object announced in the last REPEAT_S, or still waiting
        (see SAME_OBJECT_IOU above). None if the detection has no valid box: the text rule decides."""
        box = valid_box(hazard.get("box_2d"))
        nouns = label_nouns(hazard.get("label_en", ""))
        if box is None or not nouns:
            return None
        waiting = {id(a) for a in self.alerts}
        for alert in reversed(self.history):
            if alert["device"] != device:
                continue
            announced = max(alert.get("displayed_at") or 0.0, alert.get("spoken_at") or 0.0)
            pending = id(alert) in waiting and now <= alert["expires_at"]
            if not pending and now - announced >= REPEAT_S:
                continue
            other = valid_box(alert["details"].get("box_2d"))
            if other is None or box_iou(box, other) < SAME_OBJECT_IOU:
                continue
            if not nouns & label_nouns(alert["details"].get("label_en", "")):
                continue
            colour = (look_similarity(alert["look"], look)
                      if look_similarity and alert.get("look") and look else None)
            if still_visible(alert["hash"], frame_hash, colour):
                return alert
        return None

    def consider(self, hazard: dict, frame: dict, frame_hash: int, live_hash: int | None,
                 now: float | None = None, colour: float | None = None, look: list | None = None,
                 look_similarity=None) -> dict | None:
        """Create an alert from an analysed frame's hazard, or explain why not (stats).
        `look_similarity(look_a, look_b)`: colour similarity of two looks (same-object check)."""
        now = now or time.time()
        self.stats["hazards_seen"] += 1
        if not is_obstacle(hazard):
            self.stats["not_obstacle"] += 1
            return None
        if now - frame["captured_at"] > MAX_FRAME_AGE_S:
            self.stats["stale_frame"] += 1
            return None
        if not still_visible(frame_hash, live_hash, colour):
            self.stats["camera_moved"] += 1
            return None
        key = (frame["device"], hazard["label_en"].strip().lower(), hazard.get("position", "unknown"))
        if now - self.last_announced.get(key, 0.0) < REPEAT_S:
            self.stats["repeated"] += 1
            return None
        waiting = next((a for a in self.alerts if a["key"] == key and now <= a["expires_at"]), None)
        if waiting is None and self._same_object(frame["device"], hazard, frame_hash, look, now,
                                                 look_similarity) is not None:
            self.stats["same_object"] += 1         # same physical object, other words / position
            return None
        if waiting is not None:
            # Same obstacle still waiting for the phone: refresh it instead of a duplicate.
            waiting["expires_at"] = now + ALERT_TTL_S
            waiting["hash"] = frame_hash
            waiting["look"] = look                  # colour of the SAME source as the hash (None = fingerprint only)
            self.stats["already_waiting"] += 1
            return None
        alert = {"id": f"{int(now * 1000)}-{len(self.alerts)}", "at": now, "expires_at": now + ALERT_TTL_S,
                 "device": frame["device"], "frame_id": frame["id"], "captured_at": frame["captured_at"],
                 "hazard": hazard["label_en"], "details": hazard, "hash": frame_hash, "look": look, "key": key,
                 "detected_after_s": round(now - frame["captured_at"], 1),
                 "delivered_at": None, "displayed_at": None, "spoken_at": None, "outcome": "generated",
                 "reason": ""}
        self.alerts = (self.alerts + [alert])[-50:]
        self.history = (self.history + [alert])[-100:]
        self.stats["created"] += 1
        return alert

    def active(self, device: str | None, after: float, live_hash_for, now: float | None = None,
               colour_for=None) -> list[dict]:
        """`colour_for(alert)`: colour similarity of the alert's frame and the live view (or None)."""
        """Unexpired alerts whose scene the camera still shows (re-checked now)."""
        now = now or time.time()
        out = []
        self.ended = []
        self.rechecks = []
        for alert in list(self.alerts):
            if now > alert["expires_at"]:
                self.alerts.remove(alert)
                self.stats["expired"] += 1
                if alert["delivered_at"] is None:
                    self.stats["expired_undelivered"] += 1
                    self._end(alert, "expired", "not delivered: the phone did not ask for warnings in time")
                elif alert["spoken_at"] is None and alert["displayed_at"] is None:
                    self.stats["expired_unspoken"] += 1
                    self._end(alert, "expired", "delivered but not shown or spoken (phone busy)")
                elif alert["spoken_at"] is None and alert.get("outcome") != "skipped" and not alert.get("reason"):
                    # Hands-free test 30 Nov: a shown warning that was never spoken ended with no
                    # reason at all. The outcome stays "displayed" (that did happen); the reason says
                    # why it went no further.
                    alert["reason"] = "shown but not spoken before it expired (phone busy, or no longer confirmed)"
                self.ended.append({"alert": alert, "outcome": "expired",
                                   "delivered": alert["delivered_at"] is not None})
                continue
            if alert["at"] <= after or (device is not None and alert["device"] != device):
                continue
            live = live_hash_for(alert["device"])
            colour = colour_for(alert) if colour_for else None
            visible = still_visible(alert["hash"], live, colour)
            if alert["delivered_at"] is None:
                self.rechecks.append({"id": alert["id"], "age_s": round(now - alert["at"], 2),
                                      "bits": None if live is None else hamming(alert["hash"], live),
                                      "colour": None if colour is None else round(colour, 3), "kept": visible})
            if not visible:
                self.alerts.remove(alert)
                self.stats["withdrawn"] += 1
                self._end(alert, "withdrawn", "the camera no longer shows the obstacle")
                self.ended.append({"alert": alert, "outcome": "withdrawn",
                                   "delivered": alert["delivered_at"] is not None, "live_view": live is not None,
                                   "bits": None if live is None else hamming(alert["hash"], live),
                                   "colour": None if colour is None else round(colour, 3)})
                continue
            if alert["delivered_at"] is None:
                alert["delivered_at"] = now
                alert["outcome"] = "delivered"
                self.stats["delivered"] += 1
            out.append(alert)
        return out

    @staticmethod
    def _end(alert: dict, outcome: str, reason: str) -> None:
        if alert.get("outcome") not in ("spoken", "displayed", "skipped"):
            alert["outcome"], alert["reason"] = outcome, reason

    def mark(self, alert_id: str, event: str, reason: str = "", now: float | None = None) -> dict | None:
        """The phone reports what it did with a warning: displayed | spoken | skipped (+ reason)."""
        now = now or time.time()
        alert = next((a for a in reversed(self.history) if a["id"] == alert_id), None)
        if alert is None or event not in ("displayed", "spoken", "skipped"):
            return None
        if event == "skipped":
            alert["outcome"], alert["reason"] = "skipped", reason[:120]
            self.stats["skipped"] += 1
            return alert
        if alert.get(f"{event}_at") is None:
            alert[f"{event}_at"] = now
            self.stats[event] += 1
        if event == "spoken" or alert["outcome"] != "spoken":
            alert["outcome"] = event
            alert["reason"] = reason[:120]
        # Repetition counts from DELIVERY to the user, never from creation.
        self.last_announced[alert["key"]] = now
        return alert

    def clear(self, device: str | None = None) -> None:
        self.alerts = [a for a in self.alerts if device is not None and a["device"] != device]
        self.history = [a for a in self.history if device is not None and a["device"] != device]
