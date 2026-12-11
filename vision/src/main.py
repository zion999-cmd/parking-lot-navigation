"""Parking vision PoC - live occupancy of fixed parking bays.

    python src/main.py                                   # window, live stream
    python src/main.py --headless --duration 20 --csv data/cases/case1_all_empty.csv

Window keys
-----------
    r      capture the empty reference from the current frame (writes
           data/reference/reference.jpg and prints frame diagnostics)
    g      toggle the inner detection polygons
    d      toggle the red "changed pixels" overlay
    + / -  raise / lower the changed_ratio threshold by 0.01
    [ / ]  raise / lower the per-pixel threshold by 5
    p      print the current numbers (* marks bays over the threshold)
    t      reference audit: why a bay is stuck OCCUPIED
    s      save an annotated snapshot to data/debug/
    e      edit mode: correct the calibration on the live view
           (same keys as src/calibration.py; s saves, q/ESC returns here)
    q/ESC  quit

Headless mode prints one line per second and, with --csv, records every frame as
    t_seconds, spot_id, changed_ratio, state
so the acceptance cases can be turned into a threshold instead of a guess
(see tests/fit_threshold.py).
"""

from __future__ import annotations

import argparse
import csv
import json
import urllib.parse
import urllib.request
import math
import os
import shutil
import signal
import sys
import threading
import time
from typing import Dict, List, Optional, Tuple

import cv2
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import contract                                                # noqa: E402
import emit_map                                                # noqa: E402
import live_view                                               # noqa: E402
import mag_baseline                                             # noqa: E402
import vehicle                                                 # noqa: E402
from road_network import RoadNetwork                            # noqa: E402
from alignment import Aligner                                    # noqa: E402
from calibration import CalibrationApp                           # noqa: E402
import device_registry                                       # noqa: E402
import events as events_module                              # noqa: E402
import runtime_diag                                          # noqa: E402
from camera import CameraError, open_camera                      # noqa: E402
from detector import DetectorParams                              # noqa: E402
from occupancy import (EMPTY, OCCUPIED, OccupancyDetector,        # noqa: E402
                       OccupancyParams, SpotResult)
import spot_config
from spot_config import Spot, SpotConfigError, load_spots         # noqa: E402
import zoom
from spot_editor import SpotEditor                                # noqa: E402

WINDOW = "ESP32 Camera - parking occupancy"

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))

COL_BAY = (0, 255, 255)
COL_INNER = (0, 180, 0)
COL_EMPTY = (0, 220, 0)
COL_OCCUPIED = (0, 0, 255)


COL_CAR = (255, 120, 0)


def mag_api_url(source):
    """The magnetometer endpoint belonging to the board we are reading frames from.

    A snapshot only correlates what the camera saw with what the sensors saw if both come from the
    same moment, so this is derived from --source instead of being configured a second time. A still
    image has no board behind it and returns None.
    """
    if not isinstance(source, str) or not source.lower().startswith(("http://", "https://")):
        return None
    parsed = urllib.parse.urlsplit(source)
    if not parsed.netloc:
        return None
    return f"{parsed.scheme}://{parsed.netloc}/api/mag"


def fetch_mag(source, timeout=1.5):
    """Read /api/mag once; returns the parsed document or {"error": ...}. Never raises.

    This runs on a key press with the frame loop paused, so a board that has gone away must cost one
    timeout rather than the session.
    """
    url = mag_api_url(source)
    if url is None:
        return {"error": "source is not a board URL; no magnetometers to read"}
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except Exception as exc:                        # noqa: BLE001 - any failure is "no reading"
        return {"error": f"{type(exc).__name__}: {exc}", "url": url}


def load_mag_mapping(path, override=None):
    """Bay -> channel mapping, from the measured config plus an optional CLI override.

    A bay without a channel stays None, which the judge reports as UNKNOWN. That is the whole point
    of P0005 section 3: an unmapped bay must never be guessed into OCCUPIED.
    """
    mapping = {}
    try:
        with open(path, encoding="utf-8") as handle:
            document = json.load(handle)
        for bay, entry in (document.get("bays") or {}).items():
            mapping[bay] = (entry or {}).get("channel")
    except (OSError, ValueError):
        pass
    if override:
        for item in override.split(","):
            bay, _, channel = item.partition("=")
            bay, channel = bay.strip(), channel.strip()
            if bay and channel.isdigit():
                mapping[bay] = int(channel)
    return {bay: channel for bay, channel in mapping.items() if bay}


class MagHelper:
    """P0005: the magnetometer baseline and per-bay judgement beside the vision run.

    Deliberately a bystander. It polls /api/mag in its own thread and reports; it never writes into
    `results`, never changes the detector threshold, and never touches the strip or the route. If the
    magnetometers are missing, unmapped or stale, it says UNKNOWN and the vision run is unaffected.
    """

    BASELINE_PATH = os.path.join(ROOT, "data", "mag_baseline.json")
    MAPPING_PATH = os.path.join(ROOT, "config", "mag_bays.json")

    def __init__(self, source, mapping, log_path=None, threshold=None, hysteresis=None):
        self.url = mag_baseline.mag_url(source)
        self.source = source
        self.mapping = mapping
        self.log_path = log_path
        self.threshold = threshold
        self.hysteresis = hysteresis
        self.poller = None
        self.baseline = None
        self.judge = None
        self._capturing = False
        self._lock = threading.Lock()
        self._last_report = 0.0
        self._log_fh = None
        self._log = None

    @property
    def available(self):
        return self.url is not None

    def start(self):
        if not self.available:
            return False
        self.poller = mag_baseline.MagPoller(self.url)
        self.poller.start()
        self.baseline = mag_baseline.MagBaseline.load(self.BASELINE_PATH)
        if self.baseline is not None:
            if self.threshold is not None:
                self.baseline.threshold_counts = self.threshold
            valid = sum(1 for entry in self.baseline.bays.values() if entry.get("valid"))
            # An old baseline is only safe if you can tell where and when it came from: the two ways
            # to misuse one are a baseline captured with a car already parked, and a baseline from
            # another venue. Neither is refused here - that is the operator's call - but both are
            # visible before a single judgement is printed.
            when = self.baseline.calibrated_at
            stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(when)) if when else "unknown time"
            print(f"  mag: baseline loaded ({valid}/{len(self.baseline.bays)} bay(s) valid), "
                  f"threshold {self.baseline.threshold_counts:.0f} counts")
            print(f"  mag: calibrated {stamp} from {self.baseline.source or 'unknown source'}")
            if self.baseline.source and self.source and self.baseline.source != self.source:
                print(f"  mag: WARNING baseline came from a different source than --source "
                      f"({self.source}) - recapture with r if the sandbox or the PC moved")
            for bay, reason in self.baseline.invalid_bays().items():
                print(f"    {bay}: {reason}")
        else:
            print("  mag: no baseline yet - press r with B1-B4 empty to capture one")
        self.judge = mag_baseline.MagJudge(self.baseline)
        if self.log_path:
            os.makedirs(os.path.dirname(os.path.abspath(self.log_path)), exist_ok=True)
            new = not os.path.exists(self.log_path)
            self._log_fh = open(self.log_path, "a", newline="", encoding="utf-8")
            self._log = csv.writer(self._log_fh)
            if new:
                self._log.writerow(["t", "bay", "vision", "vision_ratio", "mag", "delta_ut",
                                    "channel"])
        unmapped = [bay for bay, channel in self.mapping.items() if channel is None]
        if unmapped:
            print(f"  mag: no channel mapped for {', '.join(unmapped)} - they will read UNKNOWN")
        return True

    def calibrate(self, duration=3.0):
        """Start the magnetometer baseline in a thread; returns immediately.

        The capture is three seconds of polling the poller already does, so nothing here can delay a
        frame. A failed capture leaves the previous baseline in place rather than overwriting it.
        """
        with self._lock:
            if self._capturing:
                print("  mag: already sampling a baseline")
                return False
            self._capturing = True
        threading.Thread(target=self._calibrate_worker, args=(duration,), daemon=True,
                         name="mag-calibrate").start()
        print(f"  mag: sampling {duration:g} s of baseline in the background - "
              f"every bay must be EMPTY")
        return True

    def _calibrate_worker(self, duration):
        try:
            baseline = mag_baseline.MagBaseline.capture(
                self.poller, self.mapping, duration=duration, source=self.source,
                threshold_counts=self.threshold, hysteresis_counts=self.hysteresis)
            valid = sum(1 for entry in baseline.bays.values() if entry.get("valid"))
            if valid == 0:
                print("  mag: baseline failed for every bay - the previous one is untouched")
                for bay, reason in baseline.invalid_bays().items():
                    print(f"    {bay}: {reason}")
                return
            baseline.save(self.BASELINE_PATH)
            self.baseline = baseline
            self.judge = mag_baseline.MagJudge(baseline)
            print(f"  mag: baseline saved ({valid}/{len(baseline.bays)} bay(s) valid, "
                  f"threshold {baseline.threshold_counts:.0f} counts) -> {self.BASELINE_PATH}")
            for bay, reason in baseline.invalid_bays().items():
                print(f"    {bay}: {reason}")
        except Exception as exc:                     # noqa: BLE001 - never take the viewer down
            print(f"  mag: baseline failed: {type(exc).__name__}: {exc}")
        finally:
            with self._lock:
                self._capturing = False

    def report(self, results, every=2.0, now=None):
        """Print and log vision vs magnetometer, throttled. Never raises into the frame loop."""
        now = time.time() if now is None else now
        if self.judge is None or now - self._last_report < every:
            return
        self._last_report = now
        try:
            states = self.judge.update(self.poller.snapshot(), now)
        except Exception as exc:                     # noqa: BLE001
            print(f"  mag: judgement failed: {type(exc).__name__}: {exc}")
            return
        parts = []
        for bay in sorted(self.mapping):
            entry = states.get(bay) or {}
            vision = results.get(bay)
            vision_state = vision.state if vision is not None else "-"
            delta = entry.get("delta_ut")
            text = f"{bay} vis={vision_state} mag={entry.get('state', '?')}"
            if delta is not None:
                text += f" {delta:.1f}uT"
            parts.append(text)
            if self._log is not None:
                self._log.writerow([f"{now:.3f}", bay, vision_state,
                                    f"{vision.changed_ratio:.5f}" if vision is not None else "",
                                    entry.get("state", ""),
                                    "" if delta is None else f"{delta:.3f}",
                                    entry.get("channel")])
        if self._log_fh is not None:
            self._log_fh.flush()
        print("  mag  " + "   ".join(parts))

    def close(self):
        if self.poller is not None:
            self.poller.stop()
        if self._log_fh is not None:
            self._log_fh.close()


def annotate(frame: np.ndarray, spots: List[Spot], results: Dict[str, SpotResult],
             show_inner: bool, show_diff: bool,
             pose: Optional[vehicle.VehiclePose] = None,
             location: Optional[dict] = None) -> np.ndarray:
    canvas = frame.copy()

    if pose is not None:
        # The hero car. The axis is drawn as a line with a small ring at each end, not as
        # arrows: colour and shape know the car's axis and not which end is the front, and two
        # arrowheads read as two competing directions rather than as "no direction".
        x, y, w, h = pose.bbox
        cv2.rectangle(canvas, (x, y), (x + w, y + h), COL_CAR, 2)
        length = max(w, h) * 0.7
        # An axis can only be drawn when there is one. The heading can be None - the arrow is
        # on screen but its direction has never been read - and the old condition did not
        # notice, so math.radians(None) took the whole process down on the first frame.
        has_axis = (pose.heading is not None
                    and (pose.heading_from_arrow
                         or pose.elongation >= vehicle.AXIS_MIN_ELONGATION))
        dx = dy = 0.0
        if has_axis:
            # Only draw an axis when there is one. A line through a square is a claim the mask
            # cannot support, and on screen it reads as confidently as a real one.
            rad = math.radians(pose.heading)
            dx, dy = length * math.cos(rad) / 2, length * math.sin(rad) / 2
            cv2.line(canvas, (int(pose.x - dx), int(pose.y - dy)),
                     (int(pose.x + dx), int(pose.y + dy)), COL_CAR, 2)
        cv2.circle(canvas, (int(pose.x), int(pose.y)), 4, COL_CAR, -1)
        if pose.front_is_known and pose.front_heading is not None:
            # A filled dot at the end the car faces and a hollow one behind it. The picture
            # can say which way is forward now, but only because a person told us which end
            # of this car is the front - nothing in the pixels knows that.
            facing = math.radians(pose.front_heading)
            half = length / 2
            fx = (int(pose.x + half * math.cos(facing)),
                  int(pose.y + half * math.sin(facing)))
            rear = (int(pose.x - half * math.cos(facing)),
                    int(pose.y - half * math.sin(facing)))
            cv2.circle(canvas, fx, 7, COL_CAR, -1)      # filled = the front
            cv2.circle(canvas, rear, 7, COL_CAR, 2)     # hollow = the back
        elif has_axis:
            # No front known: both ends get a ring, so the drawing does not claim a direction it
            # does not have. Which needs an axis to put them on: with no axis there are no ends
            # to mark, and dx/dy above were never computed - wrapping the axis line in the same
            # condition crashed here with UnboundLocalError the moment the car had no axis,
            # which is exactly the situation this code was added for.
            for p in ((int(pose.x - dx), int(pose.y - dy)),
                      (int(pose.x + dx), int(pose.y + dy))):
                cv2.circle(canvas, p, 5, COL_CAR, 2)

        where = ""
        if location:
            if location.get("kind") == "spot":
                where = f"  in {location['id']}"
            elif location.get("kind") == "road":
                where = f"  on road ({location['distance_to_road']:.0f}px)"
            elif location.get("kind") == "floor":
                where = f"  floor ({location['distance_to_road']:.0f}px from road)"
        # The numbers that say whether the reading can be trusted at all: an axis only means
        # something if the shape is elongated, and if the two independent estimates disagree
        # the blob is not car shaped, whatever the angle says.
        #
        # With no heading there is nothing to compare, so the disagreement is undefined rather
        # than zero - saying "they agree" when there is only one reading would be a claim.
        agree = 0.0
        if pose.heading is not None and pose.heading_pca is not None:
            agree = min(abs(pose.heading - pose.heading_pca),
                        180 - abs(pose.heading - pose.heading_pca))
        if pose.front_is_known and pose.front_heading is not None:
            text = (f"car ({pose.x:.0f},{pose.y:.0f}) FRONT {pose.front_heading:.0f}deg"
                    f"  (axis {pose.heading:.0f}){where}")
        else:
            axis_txt = (f"{pose.heading:.0f}deg" if has_axis else "unknown")
            text = (f"car ({pose.x:.0f},{pose.y:.0f}) axis {axis_txt}"
                    f"  front unknown{where}")
        ev = f"{pose.front_evidence:+.2f}" if pose.front_evidence is not None else "  -  "
        pca_txt = (f"{pose.heading_pca:.0f}deg" if pose.heading_pca is not None else "unknown")
        detail = (f"elon {pose.elongation:.2f}  pca {pca_txt}  d{agree:.0f}deg"
                  f"  ends {pose.ends_grey:+.1f}  taper {pose.taper:+.2f}  ev {ev}"
                  f"  turn {pose.observed_turn:+.0f}°")
        if pose.elongation < 1.6:
            detail += "  NO CLEAR AXIS"
        if agree > 10:
            detail += "  SHAPE SUSPECT"
        if not pose.front_is_known:
            detail += "  front UNSET (taper too small)"
        cv2.putText(canvas, text, (max(x - 20, 6), max(y - 8, 14)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 0), 4)
        cv2.putText(canvas, text, (max(x - 20, 6), max(y - 8, 14)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, COL_CAR, 1)
        cv2.putText(canvas, detail, (max(x - 20, 6), max(y + h + 16, 30)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.42, (0, 0, 0), 3)
        cv2.putText(canvas, detail, (max(x - 20, 6), max(y + h + 16, 30)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.42, COL_CAR, 1)

    if show_diff:
        for s in spots:
            res = results.get(s.id)
            if res is None or res.diff_mask is None:
                continue
            x0, y0, x1, y1 = s.roi
            roi = canvas[y0:y1, x0:x1]
            hot = res.diff_mask > 0
            if hot.any():
                tint = np.zeros_like(roi)
                tint[:] = COL_OCCUPIED
                roi[hot] = (roi[hot].astype(np.uint16) * 1 +
                            tint[hot].astype(np.uint16) * 1).astype(np.uint8)

    for s in spots:
        res = results.get(s.id)
        cv2.polylines(canvas, [np.round(s.polygon).astype(np.int32)], True, COL_BAY, 2)
        if show_inner and s.inner_points is not None:
            cv2.polylines(canvas, [np.round(s.inner_points).astype(np.int32)],
                          True, COL_INNER, 1)
        if res is None:
            continue
        colour = COL_OCCUPIED if res.state == OCCUPIED else COL_EMPTY
        x0, y0, x1, y1 = s.roi
        label = f"Spot {s.id}  {res.state}"
        detail = f"{res.changed_ratio:.3f}"
        cv2.putText(canvas, label, (x0, max(y0 - 8, 14)), cv2.FONT_HERSHEY_SIMPLEX,
                    0.55, (0, 0, 0), 3)
        cv2.putText(canvas, label, (x0, max(y0 - 8, 14)), cv2.FONT_HERSHEY_SIMPLEX,
                    0.55, colour, 1)
        cv2.putText(canvas, detail, (x0, min(y1 + 16, canvas.shape[0] - 4)),
                    cv2.FONT_HERSHEY_PLAIN, 1.1, (0, 0, 0), 3)
        cv2.putText(canvas, detail, (x0, min(y1 + 16, canvas.shape[0] - 4)),
                    cv2.FONT_HERSHEY_PLAIN, 1.1, colour, 1)
    return canvas


def _declared_image_size(path: str):
    """The ``image_size`` recorded in the config, as (height, width), or None."""
    try:
        with open(path, encoding="utf-8") as fh:
            size = json.load(fh).get("image_size")
    except Exception:
        return None
    if not size or len(size) != 2:
        return None
    return (int(size[0]), int(size[1]))


def status_line(spots: List[Spot], results: Dict[str, SpotResult],
                threshold: Optional[float] = None) -> str:
    parts = []
    for s in spots:
        r = results.get(s.id)
        if r is None:
            parts.append(f"{s.id}:?")
        else:
            # '*' marks the bays over the threshold, so the odd one out in a wall of
            # 0.000s is impossible to miss.
            parts.append(f"{s.id}:{r.changed_ratio:.3f}{'*' if r.state == OCCUPIED else ''}")
    head = f"threshold {threshold:.2f}  (* = occupied)  " if threshold is not None else ""
    return head + " ".join(parts)


REFERENCE_TRUST_QUIET_PCT = 70.0   # the same number the audit already printed its verdict with


def reference_trust(ref: np.ndarray, live: np.ndarray, spots: List[Spot],
                    detector: OccupancyDetector) -> float:
    """What fraction of bays still read exactly zero against the reference.

    This is the audit's own deciding number, extracted so the running loop can use it instead of only
    printing it at startup. Measured today: with the room darker than when the reference was captured,
    the global brightness was 7.3 grey levels lower and only 62% of bays matched - and the bays whose
    own area had gone darker were published as OCCUPIED all night, turning the strip red.
    """
    p = detector.params.normalized()
    a = detector._prep(ref)
    b = detector._prep(live)
    if a.shape != b.shape:
        return 0.0
    results = detector.evaluate(live, spots)
    if not results:
        return 0.0
    quiet = sum(1 for r in results.values() if r.changed_ratio < 0.01)
    return 100.0 * quiet / len(results)


# The reference check runs on the live loop, not only at startup: the light can change while the
# processor is running, and the startup audit was a one-off print that nothing acted on.
_REFERENCE_HEALTH = {"at": 0.0, "ok": True, "pct": 100.0, "ref": None, "detector": None, "frame": None}


def set_reference_for_health(ref, detector):
    """Give the health check the reference and detector it should compare against."""
    _REFERENCE_HEALTH.update({"ref": ref, "detector": detector, "at": 0.0})


def reference_health(frame=None, force=False):
    """(trusted, quiet_pct): is the reference still a description of this room?

    Re-evaluated every few seconds. Called with no arguments it uses the frame the loop published.
    """
    state = _REFERENCE_HEALTH
    if frame is not None:
        state["frame"] = frame
    now = time.time()
    if not force and now - state["at"] < 3.0:
        return state["ok"], state["pct"]
    state["at"] = now
    ref, det, live = state.get("ref"), state.get("detector"), state.get("frame")
    if ref is None or det is None or live is None:
        return state["ok"], state["pct"]
    try:
        pct = reference_trust(ref, live, _REFERENCE_HEALTH_SPOTS, det)
    except Exception as exc:                       # noqa: BLE001 - never stop the loop for a check
        print(f"  reference check failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return state["ok"], state["pct"]
    # Trust is lost at once but regained only after two consecutive good checks. The match rate sits
    # near the threshold when the light is marginal - measured 62% then 71% within a minute - and
    # flipping the verdict on every 3 s check made the strip blink between dark and coloured. No new
    # percentage: the same 70% twice, which is the same rule the heading gate uses for a reversal.
    good_now = pct >= REFERENCE_TRUST_QUIET_PCT
    if good_now:
        state["good"] = state.get("good", 0) + 1
    else:
        state["good"] = 0
    trusted = good_now and (state["ok"] or state["good"] >= 2)
    if trusted != state["ok"]:
        if trusted:
            print("reference is usable again", file=sys.stderr)
        else:
            print(f"reference no longer matches the room ({pct:.0f}% of bays still match) - the "
                  "bays whose own area changed will read OCCUPIED; press r with every bay empty to "
                  "fix the reference", file=sys.stderr)
    state["ok"], state["pct"] = trusted, pct
    return trusted, pct


_REFERENCE_HEALTH_SPOTS = []


def set_reference_health_spots(spots):
    global _REFERENCE_HEALTH_SPOTS
    _REFERENCE_HEALTH_SPOTS = list(spots)

def reference_audit(ref: np.ndarray, live: np.ndarray, spots: List[Spot],
                    detector: OccupancyDetector) -> str:
    """Say whether the reference frame is still usable, and if not, why.

    The first version of this got it badly wrong in a way worth keeping a note of. It compared
    the reference with the live frame outside the bays, saw 7% of pixels differ, and concluded
    "the reference is stale - re-capture it". But 41 of the 48 bays read exactly 0.000, which
    says the camera had not moved and the light had not changed at all: the 7% was cars parked
    on the roads, and roads are outside the bays. Following that advice would have baked the
    cars into the reference - the exact mistake this project had already spent an evening
    undoing.

    So the bays decide, not the outside pixels. If most bays are untouched the view and the
    light are fine by construction, whatever is happening elsewhere in the frame. The outside
    count is still reported, because it is how you notice a car on a road or something left in
    the scene, but it no longer decides anything on its own. It also ignores a margin around
    every bay, since the painted bay lines sit just outside their own detection areas and
    dominated the count with thin differences.
    """
    p = detector.params.normalized()
    a = detector._prep(ref)
    b = detector._prep(live)
    if a.shape != b.shape:
        print("  audit: the reference and the current frame differ in size - press r")
        return "size-mismatch"

    mask = cv2.threshold(cv2.absdiff(a, b), p.pixel_threshold, 255, cv2.THRESH_BINARY)[1]
    if p.open_ksize > 1:
        k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (p.open_ksize,) * 2)
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, k)
    if p.close_ksize > 1:
        k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (p.close_ksize,) * 2)
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, k)

    # Blank every bay *and a margin around it*: the bay's own painted line lies just outside
    # its detection area, and those thin differences used to make up most of the count.
    outside = mask.copy()
    for s in spots:
        cv2.fillPoly(outside, [np.round(s.polygon).astype(np.int32)], 0)
        cv2.polylines(outside, [np.round(s.polygon).astype(np.int32)], True, 0, 12)
    outside_pct = 100.0 * cv2.countNonZero(outside) / max(outside.size, 1)

    results = detector.evaluate(live, spots)
    ranked = sorted(results.values(), key=lambda r: -r.changed_ratio)
    over = [r for r in ranked if r.changed_ratio >= p.changed_ratio_threshold]
    quiet = [r for r in ranked if r.changed_ratio < 0.01]
    quiet_pct = 100.0 * len(quiet) / max(len(ranked), 1)

    verdict = "ok"
    print("  ---------- reference audit -----------------------------------------")
    print(f"  bays reading exactly 0.000 : {len(quiet)}/{len(ranked)} "
          f"({quiet_pct:.0f}%)   <- this is what decides")
    print(f"  bays over the threshold    : {len(over)}")
    print(f"  pixels changed outside the bays: {outside_pct:.2f}% (a car on a road shows up here)")
    for r in ranked[:6]:
        print(f"    {r.spot_id:>5}  {r.changed_ratio:.3f}  {r.state}")

    if quiet_pct >= 70.0:
        print("  verdict: the camera and the light are unchanged - the reference is still good.")
        if outside_pct >= 0.5:
            print(f"  {outside_pct:.1f}% of pixels outside the bays differ, which is what a car on a")
            print("  road looks like. Do NOT re-capture the reference while it is there: whatever")
            print("  is standing in the scene would become part of the reference.")
            print("  Fix: nothing, if that car is meant to be there. If it is not, remove it and")
            print("  run the audit again.")
            verdict = "ok-with-extra"
        else:
            print("  Nothing outside the bays changed either, so there is nothing to do.")
            verdict = "ok"
        if over:
            who = ", ".join(r.spot_id for r in over[:8])
            print(f"  The {len(over)} bay(s) over the threshold ({who}) differ from the reference")
            print("  while everything else matches, so those bays' contents really did change.")
    else:
        verdict = "stale"
        print(f"  verdict: only {quiet_pct:.0f}% of bays match the reference, so the view itself has")
        print("  moved or the light has changed: the reference is stale.")
        print("  Fix: realign the bays with 'e' if needed, then press r with every bay empty.")
    print("  --------------------------------------------------------------------")
    return verdict


def capture_reference(frame: np.ndarray, path: str) -> bool:
    """Write the empty-bay reference, atomically.

    cv2.imwrite truncates the file it is given and then writes into it, so any process
    reading that path at the wrong moment gets half a JPEG. That is not hypothetical: it
    happened while diagnosing this, and a torn reference frame makes every bay report a
    difference against garbage. Writing beside the target and moving it into place costs
    nothing and removes the window entirely - which matters twice over here, because
    tools that inspect the reference (this viewer in another terminal, tests, an
    experiment script) routinely run while a capture is in progress.

    imwrite also returns False on failure instead of raising, which used to be ignored
    and printed "captured" regardless.
    """
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = os.path.splitext(path)[0] + ".writing.jpg"   # the extension picks the encoder
    if not cv2.imwrite(tmp, frame, [int(cv2.IMWRITE_JPEG_QUALITY), 92]):
        print(f"  ERROR: could not write {tmp}", file=sys.stderr)
        print("  the previous reference is untouched", file=sys.stderr)
        return False
    os.replace(tmp, path)

    print(f"  reference captured -> {path}")
    print("  every bay must be EMPTY in this frame: whatever is parked here now becomes")
    print("  a permanent 'occupied', because its absence is what the detector would see.")
    print(f"  frame diagnostics: {OccupancyDetector.describe(frame)}")
    print("  press t for a reference audit if any bay still reads occupied")
    return True


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _parent_pid(pid: int) -> Optional[int]:
    try:
        import subprocess
        out = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)],
                             capture_output=True, text=True, timeout=3).stdout.strip()
        return int(out) if out else None
    except Exception:                                  # noqa: BLE001
        return None


def _other_main_pids(mine: int):
    """Every live main.py of this project except ours."""
    found = []
    try:
        import subprocess
        out = subprocess.run(["ps", "-eo", "pid,command"], capture_output=True, text=True,
                             timeout=5).stdout
        for line in out.splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) != 2 or not parts[0].isdigit():
                continue
            pid, command = int(parts[0]), parts[1]
            if pid != mine and "vision/src/main.py" in command:
                found.append(pid)
    except Exception:                                  # noqa: BLE001
        pass
    return found


def _parent_command(pid: int) -> str:
    """The command line of `pid`'s parent, or "" - used to tell the stack's vision from a stray."""
    try:
        import subprocess
        ppid = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)],
                              capture_output=True, text=True, timeout=3).stdout.strip()
        if not ppid:
            return ""
        return subprocess.run(["ps", "-o", "command=", "-p", ppid],
                              capture_output=True, text=True, timeout=3).stdout.strip()
    except Exception:                                  # noqa: BLE001
        return ""


def claim_state_ownership(state_path: str) -> Optional[str]:
    """Refuse to run a second copy that would write the same parking_state.json.

    Two main.py processes do not conflict loudly: each writes the document on its own schedule and
    the last one wins, so a page reading it sees the vehicle jump between the two views - measured
    once at a median 190 px between updates, with the position alternating between (449,450) and
    whatever the other instance detected. One of them was a stray launch with default arguments.
    Nothing in the file says who wrote it, so the only reliable cure is not letting the second one
    start.

    Returns an error message when another live instance owns the file, None when this one may run.
    """
    pid_path = os.path.join(os.path.dirname(os.path.abspath(state_path)), "main.pid")
    try:
        with open(pid_path, encoding="utf-8") as handle:
            other = int(handle.read().strip() or "0")
    except (OSError, ValueError):
        other = 0
    if other and other != os.getpid():
        alive = True
        try:
            os.kill(other, 0)
        except OSError:
            alive = False
        if alive:
            command = ""
            try:
                import subprocess
                command = subprocess.run(["ps", "-o", "command=", "-p", str(other)],
                                         capture_output=True, text=True, timeout=3).stdout.strip()
            except Exception:                      # noqa: BLE001
                pass
            if "main.py" in command:
                # If the other copy is the one the stack supervises, step it aside rather than
                # refusing. That is what someone typing `python vision/src/main.py` wants, and it was
                # the only command they kept typing: the refusal was correct and useless, four times
                # in a row. Only this project's own supervised vision is stopped - serve, beacon and
                # the OTA server are untouched, and a foreign or duplicate manual copy still refuses.
                parent = _parent_command(other)
                if "run-vision.sh" in parent:
                    print(f"stopping the background vision (pid {other}) so this instance can own\n"
                          f"  the camera and {state_path}\n"
                          "  serve / beacon / ota are left running; the stack's vision stays down\n"
                          "  until you run ./start.sh again", file=sys.stderr)
                    # Order matters: the supervisor restarts the child within seconds, so killing the
                    # child first lets it spawn a replacement and we end up with the very two writers
                    # this guard exists to prevent, plus one. Supervisor first, then the child.
                    supervis = _parent_pid(other)
                    if supervis:
                        try:
                            os.kill(supervis, signal.SIGTERM)
                        except OSError:
                            pass
                        for _ in range(40):
                            if not _alive(supervis):
                                break
                            time.sleep(0.1)
                    # The supervisor may have spawned a replacement between the two kills, and a
                    # replacement of that may exist too. Keep going until nothing is left, rather
                    # than assuming one kill each was enough.
                    deadline = time.time() + 6.0
                    while time.time() < deadline:
                        remaining = _other_main_pids(os.getpid())
                        if not remaining:
                            break
                        for pid in remaining:
                            try:
                                os.kill(pid, signal.SIGTERM)
                            except OSError:
                                pass
                        time.sleep(0.15)
                    # Post-condition, not hope: any main.py still alive means two writers again.
                    still = _other_main_pids(os.getpid())
                    if still:
                        return ("could not stop the background vision (still running: %s).\n"
                                "  Refusing rather than writing alongside it - two writers make the\n"
                                "  vehicle jump. Stop the stack first: ./start.sh stop --all"
                                % " ".join(str(p) for p in still))
                else:
                    return (f"another main.py is already running (pid {other}) and writing "
                            f"{state_path}.\n  {command}\n"
                            "  Two of them alternate writes, which makes the vehicle jump on every "
                            "page.\n  Stop it first: ./start.sh stop --all")
    try:
        os.makedirs(os.path.dirname(os.path.abspath(pid_path)), exist_ok=True)
        with open(pid_path, "w", encoding="utf-8") as handle:
            handle.write(str(os.getpid()))
    except OSError:
        pass
    return None


# Below this the tracker is guessing. A starting value from one session with an empty sandbox -
# change it with --hero-min-confidence rather than editing here.
HERO_MIN_CONFIDENCE = 0.60


def vehicle_state(pose: Optional[vehicle.VehiclePose],
                  location: Optional[dict] = None,
                  min_confidence: Optional[float] = None) -> Optional[dict]:
    """The car's entry for the contract, or None when it cannot be seen.

    None rather than a stale position: the same rule that makes an unseen bay UNKNOWN. A
    navigator can be told "the car is not visible, look again"; it cannot recover from being
    told where the car was ten seconds ago.
    """
    if pose is None:
        return None
    out = pose.as_dict()
    if location:
        out["location"] = location
    # Publish the tracker's own confidence and state. Without them a consumer cannot tell a firm fix
    # from a guess that happened to clear the threshold, and "is this position trustworthy" becomes a
    # question for guesswork - which is what it was.
    verdict = getattr(vehicle, "last_verdict", None) or {}
    raw = verdict.get("confidence")
    confidence = None
    if raw is not None:
        try:
            candidate = float(raw)
        except (TypeError, ValueError):
            candidate = None
        # Only a finite number is a confidence. NaN compares False against every limit and infinity
        # compares greater than all of them, so an unusable value must be rejected here rather than
        # left to a comparison that cannot fail.
        if candidate is None or candidate != candidate or abs(candidate) == float("inf"):
            return None                     # present but unusable: publish nothing
        confidence = candidate
    if confidence is not None:
        out["confidence"] = round(confidence, 3)
    if "state" in verdict:
        out["state"] = verdict["state"]
    # The appearance profile the tracker has learned, and whether it is locked. A long-running process
    # that has locked onto the wrong look keeps preferring it, which is why a fresh main.py can find a
    # car this one cannot: the restart is not a fix, it is an empty profile.
    profile = getattr(vehicle, "_belief", None)
    if profile is not None:
        out["profile_updates"] = getattr(profile, "profile_updates", None)
        out["profile_locked"] = bool(getattr(profile, "profile_updates", 0)
                                     >= getattr(profile, "lock_after", 10 ** 9))
    # A position the tracker itself does not believe is not a position: the state document says
    # visible=false, the page draws no car, and nothing routes to a colour blob.
    limit = HERO_MIN_CONFIDENCE if min_confidence is None else min_confidence
    if confidence is not None and confidence < limit:
        return None
    return out


# How long without a frame before the contract admits it does not know anything.
STALE_AFTER_S = 2.0


def state_key(document: dict) -> str:
    """What makes the state worth rewriting: everything except when it was written.

    Compared so that a change can reach the page as soon as it happens instead of waiting for the
    next heartbeat - which is half the end-to-end lag the page used to have. The grain matters
    more than the comparison: a parked car's position wanders by tenths of a pixel and its axis by
    a fraction of a degree, and a bay's ratio jitters by more than it moves, so measuring to the
    pixel, the degree and the hundredth keeps a still scene still. All three are finer than
    anything a route can act on, and the heading is rounded the way the overlay prints it.
    """
    def canon(value, path: str = ""):
        if isinstance(value, dict):
            return {k: canon(v, f"{path}.{k}") for k, v in sorted(value.items())
                    if k != "timestamp"}
        if isinstance(value, list):
            return [canon(v, path) for v in value]
        if isinstance(value, float):
            if path.endswith((".x", ".y")):
                return round(value)                     # to the pixel
            if path.endswith(("heading", "front_heading")):
                return round(value)                     # to the degree
            return round(value, 2)
        return value
    return json.dumps(canon(document), sort_keys=True)


# write_state() has several call sites; carrying the last failure out through a module-level
# single-slot keeps its signature - and therefore every caller - unchanged.
publish_failure = [""]


def write_state(args, results, spots, have_reference: bool, stall: float,
                  last_written: float, vehicle_doc: Optional[dict] = None,
                  last_key: Optional[str] = None, frame=None
                  ) -> Optional[Tuple[float, str]]:
    """Write the live half of the P0002 contract. Returns (when, key) if it wrote, else None.

    Written when the state has changed, and otherwise on the heartbeat. A change may go out after
    half the heartbeat interval rather than a whole one, so a car turning into a bay shows up in
    about a quarter of a second rather than up to a second later.

    Two situations produce UNKNOWN for every bay rather than EMPTY, and both matter: no
    reference frame means nothing can be compared at all, and no recent frames means the
    camera or the network has stopped. A navigator can be told to come back and look again.
    It cannot recover from being told a bay is free when nobody knows.
    """
    path = args.state_out
    if not path:
        return None
    now = time.time()

    reason = None
    if stall > STALE_AFTER_S:
        reason = f"no frames for {stall:.1f}s"
    elif not have_reference:
        reason = "no empty-bay reference captured"
    elif not results:
        reason = "nothing evaluated yet"

    if reason is not None:
        document = contract.unknown_state([s.id for s in spots], reason,
                                          vehicle=vehicle_doc)
    else:
        set_reference_health_spots(spots)
        # A reference that no longer matches the room is not evidence about any bay. Publishing
        # OCCUPIED for bays that merely went darker is how the strip turned red with the table empty;
        # publishing EMPTY would be the opposite lie. Say UNKNOWN and name the reason.
        # The reference check is a diagnostic, not a gate. It once substituted UNKNOWN for every bay
        # when the reference stopped matching the room, which turned a covered camera into a fully dark
        # strip - honest, but it hid the one thing the bays were showing and could not be explained at
        # the sandbox. "The bay you covered reads OCCUPIED" is explainable; "everything went black" is
        # not. So the check only logs; the bay states are published as measured.
        reference_health(frame)
        document = contract.build_state(results, vehicle=vehicle_doc)

    every = max(args.state_every, 0.0)
    key = state_key(document)
    # A change is worth a write after half the interval; an unchanged state waits for the whole
    # one, which is what keeps a file being written for a scene that is not moving at all.
    if now - last_written < (every / 2.0 if key != last_key else every):
        return None

    try:
        contract.write_json(path, document)
    except OSError as exc:
        print(f"  could not write {path}: {exc}", file=sys.stderr)
        publish_failure[0] = str(exc)
        return now, key
    publish_failure[0] = ""
    return now, key


def _discovered_stream_url() -> str:
    """The camera stream URL *now*, for the reader's reconnect. "" when nothing is usable.

    Called between reconnect attempts only. Returning "" rather than a guess keeps a stale
    address from being retried; the diagnostics then show "the resolver has no usable
    address", which is the truth, instead of an endless connect timeout.
    """
    try:
        resolution = device_registry.Resolver().resolve()
    except Exception as exc:                              # noqa: BLE001
        print(f"  could not resolve the camera address: {exc}", file=sys.stderr)
        return ""
    if not resolution.allows_business_data:
        # Discovery mode feeds the *business* pipeline, so it needs an admitted target, not just
        # one worth probing. A candidate or an unbound device may be looked at; it may not be
        # presented as this car park's camera.
        print(f"  camera: target not admitted ({resolution.state}: {resolution.reason})",
              file=sys.stderr)
        # What to do about it, not just what is wrong. A board that predates the identity
        # endpoint can never be verified, so it is reachable only as an explicit choice.
        print("  camera: pass --source http://<board>/stream to use this board deliberately",
              file=sys.stderr)
        return ""
    return resolution.url + "/stream"


def record_diagnostics(diag, event_log, *, got_new_frame: bool, stall: float,
                       wrote, publish_error: str, stats, input_error: str = "") -> None:
    """Record this pass's facts. Called once per loop iteration, by the loop and by tests.

    Two rules, both of which the first version broke:

    * **A write that did not happen is not an attempt.** write_state() is throttled - it
      deliberately skips most passes - and reporting every pass as a write attempt inflated
      `attempts`, refreshed `last_success_at` on every frame and made a throttled period look
      like continuous successful writing. `note_state_write` is called only when
      write_state() actually wrote, so "never attempted" stays None and the counters mean
      what they say.
    * **The connection state is the connection, not the counter.** `reconnects` is
      cumulative: one reconnect at boot made every later pass report "reconnecting". The
      current state comes from the reader's socket lifecycle.
    """
    if diag is not None:
        # The reader owns "where we are actually reading from"; the diagnostics must report
        # that, not the string the process was launched with.
        diag.note_connection(stats)
        diag.note_iteration(got_new_frame)
        if input_error:
            # The caller knows *why* there was no frame - an untrusted target, say. That is more
            # useful than the counters' "no frames for N s", and it is what the publish below
            # writes, so it has to be decided here rather than patched in afterwards.
            diag.note_input_error(input_error)
        elif not got_new_frame:
            diag.note_input_error(f"no new frame; re-analysing the cached one "
                                  f"(no frames for {stall:.1f}s)")
        else:
            diag.note_input_error("" if stall <= STALE_AFTER_S
                                  else f"no frames for {stall:.1f}s")
        if wrote is not None:
            diag.note_state_write(not publish_error, publish_error)
        diag.publish(stats)

    if event_log is None:
        return

    observations = []
    if stall > STALE_AFTER_S:
        observations.append(("video", "stalled", f"no frames for {stall:.1f}s"))
    else:
        observations.append(("video", "frames", ""))

    # Only an actual write says anything about publishing. A throttled pass is silence, not
    # a success, and silence must not be able to produce a recovery event.
    if wrote is not None:
        observations.append(("publish", "failed" if publish_error else "ok", publish_error))

    if stats is not None:
        connected = bool(getattr(stats, "connected", False))
        if connected:
            observations.append(("video_link", "connected", ""))
        else:
            reason = getattr(stats, "last_disconnect_reason", "") or "the stream is not open"
            observations.append(("video_link", "reconnecting", reason))

    written = event_log.note_many(observations)
    for event in written:
        print(f"  event {event['source']}: {event['from']} -> {event['to']}"
              f"{'  (' + event['reason'] + ')' if event['reason'] else ''}",
              file=sys.stderr)

    # Persist them. Without this the ring only ever existed in this process's memory: the
    # events were recorded, printed, and lost on exit - and a reader that re-reads the file
    # (which is how the diagnostics page sees them) saw nothing at all.
    #
    # flush() no-ops unless something changed, and on a failed write it leaves the ring dirty,
    # so the next pass retries. Both are properties of flush(); this only has to call it.
    event_log.flush()


def bay_pitch_of(spots: List[Spot]) -> Optional[float]:
    """A bay's shorter side: the natural scale for "is this shift close to one bay?"""
    widths = []
    for sp in spots:
        pts = np.asarray(sp.polygon, dtype=np.float64)
        widths.append(min(np.linalg.norm(pts[1] - pts[0]),
                          np.linalg.norm(pts[3] - pts[0])))
    return float(np.median(widths)) if widths else None


def run_edit_mode(get_frame, config_path: str, template_path: Optional[str],
                  reference_path: Optional[str],
                  frame_shape, align_motion: str) -> Optional[int]:
    """Hand the window to the calibration editor until the user leaves it.

    spot_editor.SpotEditor holds the state and calibration.CalibrationApp adds the
    window, mouse and key handling, so every key behaves exactly as in
    src/calibration.py: drag a corner or a bay body, 2/4/6/8 nudge, Tab cycle, n add,
    d delete, g/G generate a row, a auto detect, z undo, A align, s save.

    Running it from here is the point: the misalignment is visible on screen, and the
    standalone tool has to be told which frame and which config you mean.

    Returns the number of spots after editing, or None if the editor never started.
    """
    # The editor writes the config with 's', so keep the version before this session.
    if os.path.exists(config_path):
        backup = config_path + ".bak"
        shutil.copyfile(config_path, backup)
        print(f"  backup: {backup}")

    if template_path is None:
        guess = os.path.join(ROOT, "data", "debug", "frame.jpg")
        template_path = guess if os.path.exists(guess) else None
    template = cv2.imread(template_path, cv2.IMREAD_COLOR) if template_path else None

    editor = SpotEditor(frame_shape)
    if not editor.load(config_path):
        print(f"  error: could not load {config_path}", file=sys.stderr)
        return None

    app = CalibrationApp(editor, config_path, template=template,
                         align_motion=align_motion)
    # act() reaches for this the moment 'a' (auto detect) is pressed; calibration.py
    # sets it in its own run().
    app.detector_params = DetectorParams()

    print("  ---------- edit mode ----------------------------------------------")
    print("  left drag a corner or a body to move a bay, right click snaps to an edge")
    print("  2/4/6/8 nudge 5 px    Tab cycle    n add    d delete    z undo    c clear")
    print("  g / G generate a row right / left from the selected bay")
    print("  a auto detect (an assistant - the human's confirmation is the truth)")
    print("  i inner scale    v inner    l line overlay    A align to the template")
    print("  m cycles what 2/4/6/8 move: this bay -> its row -> all bays")
    print("  s save to the config file        q / ESC back to detection")
    print("  r captures the empty reference, exactly as outside edit mode")
    print("  NOTE: renaming a bay is 'R' here, because 'r' keeps its main.py meaning")
    print("  ------------------------------------------------------------------")

    cv2.namedWindow(WINDOW, cv2.WINDOW_AUTOSIZE)
    cv2.setMouseCallback(WINDOW, app.on_mouse)

    frame = None
    # The window's own key hint comes from the editor, which standalone binds 'r' to rename.
    # Here 'r' captures the reference frame, so the window must say 'R' instead - a window that
    # tells you to press a key that does something else is how a rename "did not work".
    # No rename_hint override: 'r' renames here, which is what the editor's hint already says.
    # (The reference capture moved to 'R' so that both agree on 'r'.)
    print("  edit mode:  r = rename a bay (type the new id in this terminal)")
    print("              R = capture the empty reference   s = save now   q = save and leave")

    while True:
        fresh = get_frame()
        if fresh is not None:
            frame = fresh

        if frame is None:
            if (cv2.waitKey(30) & 0xFF) == 27:
                break
            continue
        app._frame = frame

        # Terminal prompts must run with the window gone; same pattern as calibration.py.
        while app._pending_prompt is not None:
            cv2.destroyAllWindows()
            app.prompt()
            cv2.namedWindow(WINDOW, cv2.WINDOW_AUTOSIZE)
            cv2.setMouseCallback(WINDOW, app.on_mouse)

        cv2.imshow(WINDOW, app.render(frame))
        # Same 5 ms as calibration.py's loop, and for the same measured reason: it is the event
        # pump, not the drawing, that decides how closely a dragged bay follows the pointer.
        raw = cv2.waitKey(5)
        # PARKING_LOG_KEYS=1 names every code that arrives. Same as calibration.py's loop.
        if raw != -1 and app.log_keys:
            print(f"  key code {raw}", file=sys.stderr)
        # Arrow keys are numbers, not characters: the raw code is offered to the window before
        # `& 0xFF` keeps only its low byte and throws the direction away. Same order as
        # calibration.py's loop, so the two windows answer the arrow keys the same way.
        if raw != -1 and app.act_code(raw):
            continue
        key = raw & 0xFF
        if key == 255:
            continue
        if key == ord('R'):
            # Uppercase R captures the empty reference *here*, so that lowercase r can mean in
            # this window exactly what the editor's own hint says it means: rename. The two used
            # to disagree, and whichever way round they were, the window told one of the two
            # people to press a key that did the other thing.
            if reference_path:
                capture_reference(frame, reference_path)
                editor._say("empty reference captured from this frame")
            continue
        if not app.act(chr(key)):
            break

    cv2.destroyAllWindows()
    # Same behaviour as the standalone tool: leaving with unsaved edits writes them.
    # The previous version is already sitting next to it as <config>.bak.
    if editor.dirty:
        if editor.save(config_path):
            print(f"  saved {config_path}")
            print(f"  previous version kept at {config_path}.bak")
        else:
            print(f"  error: could not write {config_path}", file=sys.stderr)
    else:
        print("  config unchanged")
    # q and ESC both save on the way out, but this is a second net: the caller reloads the config
    # from disk the moment we return, so an edit that never reached the file would vanish.
    if app.ed.dirty or app.road.dirty:
        app._save_all()

    return len(editor.spots)


def main() -> int:
    ap = argparse.ArgumentParser(description="Fixed-ROI parking occupancy (PoC).")
    ap.add_argument("--source", default=None,
                    help="camera stream. Omitted, or --source auto, means *discover* it: the "
                         "address is re-resolved on every reconnect, so a board that takes a "
                         "new DHCP lease is followed instead of being retried forever. An "
                         "explicit URL, a still image or a local camera is used verbatim and "
                         "is never replaced")
    ap.add_argument("--backend", default="auto", choices=("auto", "opencv", "mjpeg"))
    ap.add_argument("--config", default=os.path.join(ROOT, "config", "parking_spots.json"))
    ap.add_argument("--reference", default=os.path.join(ROOT, "data", "reference", "reference.jpg"))
    ap.add_argument("--template", metavar="IMAGE",
                    help="the frame the bays were drawn on, used by 'A' in edit mode; "
                         "defaults to data/debug/frame.jpg when that file exists")
    ap.add_argument("--no-reference", action="store_true",
                    help="start without a reference (capture one with 'r')")
    # Defaults come from OccupancyParams, not from copies of its numbers. They used to be copies -
    # 0.15 here against 0.15 there - and raising the one in occupancy.py had no effect at all
    # because this default overrode it: measured, the service still called bays at changed_ratio
    # 0.284 occupied with a threshold of 0.40 on the other file. One source of truth, or the change
    # is a rumour.
    _occ = OccupancyParams()
    ap.add_argument("--changed-ratio", type=float, default=_occ.changed_ratio_threshold,
                    help=f"occupancy threshold on changed_ratio "
                         f"(default {_occ.changed_ratio_threshold:g}, from OccupancyParams)")
    ap.add_argument("--pixel-threshold", type=int, default=_occ.pixel_threshold)
    ap.add_argument("--blur", type=int, default=_occ.blur_ksize)
    ap.add_argument("--headless", action="store_true", help="no window; print/CVS only")
    ap.add_argument("--duration", type=float, default=0.0,
                    help="stop after N seconds (0 = run until Ctrl-C)")
    ap.add_argument("--csv", help="write per-frame records to this CSV")
    ap.add_argument("--print-every", type=float, default=0.0,
                    help="seconds between status lines (default 1 headless / 5 window)")
    ap.add_argument("--align", default="off",
                    choices=("off", "translation", "euclidean", "affine"),
                    help="compensate camera drift by warping each frame onto the reference "
                         "frame. Off by default and that is deliberate: measured on this "
                         "board, the reference frame and a live frame correlate at 0.61 "
                         "once cars are parked, below the 0.8 gate, because cars change "
                         "the scene's structure. The camera is bolted to the sandbox "
                         "(two live frames correlate at 0.996), so there is nothing to "
                         "compensate; if it is ever knocked, re-align the bays with 'e' "
                         "in the viewer instead of trusting this")
    ap.add_argument("--align-every", type=int, default=3,
                    help="re-estimate the alignment every N frames (default 3)")
    ap.add_argument("--align-min-corr", type=float, default=0.8,
                    help="accept an alignment only at or above this structure "
                         "correlation (default 0.8; measured 0.95-0.97 for a real "
                         "nudge, 0.54-0.64 for a failed one)")
    ap.add_argument("--no-vehicle", action="store_true",
                    help="do not look for the hero car (the red one); it is located by "
                         "colour and shape, see src/vehicle.py")
    ap.add_argument("--zoom", type=float, default=1.0, metavar="X",
                    help="digital zoom: keep the central 1/X of the frame and scale it "
                         "back to the same size, so the car is X times bigger (default 1.0 "
                         "= off). Bays and roads are moved into the zoomed frame "
                         "automatically, so the calibration stays valid. Costs sharpness, "
                         "not correctness: the camera has already scaled to 800x600.")
    ap.add_argument("--vehicle-min-area", type=int, default=vehicle.DEFAULT_MIN_AREA,
                    help="ignore red blobs smaller than this (default %d)"
                         % vehicle.DEFAULT_MIN_AREA)
    ap.add_argument("--state-out", metavar="JSON",
                    default=os.path.join(ROOT, "out", "parking_state.json"),
                    help="write the live half of the P0002 contract here: every bay's "
                         "state, plus the vehicle when it can be localised (default "
                         "out/parking_state.json)")
    ap.add_argument("--runtime-out", metavar="JSON",
                    default=os.path.join(ROOT, "out", "runtime_diag.json"),
                    help="write this process's runtime facts here (video input, analysis rate, "
                         "publish health). Separate from the P0002 contract on purpose: no "
                         "existing reader of parking_state.json is affected (default "
                         "out/runtime_diag.json)")
    ap.add_argument("--events-out", metavar="JSON",
                    default=os.path.join(ROOT, "out", "events.json"),
                    help="bounded log of state transitions (default out/events.json)")
    ap.add_argument("--no-diagnostics", action="store_true",
                    help="do not write the runtime/event documents; the state document and the "
                         "bay detection are unaffected")
    ap.add_argument("--hero-min-confidence", type=float, default=HERO_MIN_CONFIDENCE,
                        help="below this the tracked car is reported not visible instead of publishing a "
                             "guessed position (default %s)" % HERO_MIN_CONFIDENCE)
    ap.add_argument("--window", action="store_true",
                    help="show the cv2 window even when serving the board. Serving implies no "
                         "window: the board is the window, and the one here is only wanted to "
                         "edit bays and roads, which is a job for src/calibration.py")
    ap.add_argument("--mag-map", metavar="B4=4,B2=1",
                    help="override vision/config/mag_bays.json: bay=channel pairs")
    ap.add_argument("--mag-log", metavar="CSV",
                    help="append vision-vs-magnetometer rows (P0005 comparison table)")
    ap.add_argument("--mag-threshold", type=float, default=None,
                    help="occupied threshold in uT (default: the measured 3.8)")
    ap.add_argument("--capture-reference", action="store_true",
                    help="capture the empty-bay reference from the next frame, then exit. Takes "
                         "the place of pressing r in the window, for runs that have none")
    ap.add_argument("--map-out", default=None,
                    help="where to emit the map. Default: out/parking_map.json for the real "
                         "config, and beside any other config, so a copy cannot overwrite it")
    ap.add_argument("--no-emit-map", dest="emit_map", action="store_false",
                    help="do not re-emit out/parking_map.json at startup. It is emitted by default "
                         "so that the pages, which click the emitted map, cannot end up describing "
                         "a different car park from the picture drawn here")
    ap.add_argument("--raw-port", type=int, default=0,
                    help="also serve the UNANNOTATED picture on this port, so browsers and the "
                         "labeller read from this PC instead of the board. The board has one frame "
                         "queue and therefore allows one viewer; this is how N people look without "
                         "splitting its frames.")
    ap.add_argument("--annotated-port", type=int, default=0,
                    help="serve the analysed picture as an MJPEG stream on this port (0 = off). "
                         "The board page shows this instead of the camera's own /stream, so the "
                         "camera does not split its frames between the analysis and a tab.")
    ap.add_argument("--annotated-quality", type=int, default=80,
                    help="JPEG quality for that stream")
    ap.add_argument("--state-every", type=float, default=0.5,
                    help="seconds between contract writes (default 0.5)")
    ap.add_argument("--save-debug", metavar="PNG",
                    help="save one annotated frame with this path and exit")
    args = ap.parse_args()
    # One writer per state file. Two copies alternate writes and the vehicle jumps between them.
    refusal = claim_state_ownership(args.state_out)
    if refusal:
        print(refusal, file=sys.stderr)
        # 3, not 2: 2 means "could not open the camera", which the supervisor treats as the board still
        # booting and retries every 3 s. Reusing it here made the supervisor retry a copy that can never
        # start - 55577 "Address already in use" lines in one log - and every retry opened the camera,
        # which starved the instance that was legitimately running. Retryable and permanent are different
        # answers and the supervisor needs to be able to tell them apart.
        return 3

    params = OccupancyParams(blur_ksize=args.blur,
                            pixel_threshold=args.pixel_threshold,
                            changed_ratio_threshold=args.changed_ratio)
    detector = OccupancyDetector(params)

    # -- spots ---------------------------------------------------------------
    declared_size = None
    # Every bay and road load goes through these two, so no code path can forget the zoom
    # and end up with polygons in the unzoomed frame while the picture is zoomed - which
    # would read as "every bay is occupied" rather than as a mistake.
    zoom_shape = _declared_image_size(args.config) or (600, 800)
    
    # Restrict hero detection to the parking-lot outline when the calibration defines one. Without
    # it every red object in the room is a candidate: measured 13 blobs passing the area and aspect
    # filters in a single frame, which is what made the tracked car hop between them.
    try:
        _lot = spot_config.load_lot_region(args.config)
    except (OSError, ValueError) as exc:
        # Narrow on purpose. This used to catch Exception and Swallow a NameError from a missing
        # import, so the outline silently never reached the detector and the only symptom was a red
        # box drawn outside it.
        _lot = None
        print(f"  lot_region ignored: {exc}", file=sys.stderr)
    vehicle.set_lot_region(_lot)

    def _spots(path, shape=None, skip_bad=False):
        # No coordinate transform, on purpose.
        #
        # The zoom undoes a lens change: a 5640 sees wider than the 3660 it replaced, so the scene
        # came out smaller, and zooming 1.2x puts the framing back. The zoomed frame is therefore
        # the frame the bays were calibrated on, and they are already in the right place in it.
        # Transforming them - what the first version did - moved every polygon off the object it
        # was drawn around, which looked like "the detection boxes got bigger".
        #
        # If a future change really alters the framing instead of restoring it, this is the single
        # place to add the transform - and then the bays have to be re-calibrated, not rescaled.
        return load_spots(path, shape, skip_bad=skip_bad)
    
    def _roads(path):
        return RoadNetwork.load(path)
    
    try:
        still = (cv2.imread(args.reference, cv2.IMREAD_COLOR)
                 if os.path.exists(args.reference) else None)
        declared_size = _declared_image_size(args.config)
        if still is not None:
            spots = _spots(args.config, still.shape[:2], skip_bad=True)
        else:
            # No reference yet, so the frame geometry is unknown. Do NOT invent one:
            # preparing a polygon against a guessed shape is what produced
            # "spot 16: detection area is empty after clipping" (the guess was also
            # passed height-first). set_reference() prepares the spots with the real
            # frame once the reference has been captured.
            spots = _spots(args.config)
    except SpotConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        print("  hint: the calibration and the frame it was drawn on must be the same "
              "size. See config/parking_spots.json -> image_size.", file=sys.stderr)
        return 2

    print(f"loaded {len(spots)} spot(s) from {args.config}: "
          f"{', '.join(s.id for s in spots)}")

    # The road network, for answering "which bay, or on which road" about the car. Only the
    # geometry is needed here, so it does not matter that the frame size is not known yet.
    road_net = _roads(args.config) if os.path.exists(args.config) else None

    # The picture on screen is drawn from the config; the board page clicks the *emitted* map.
    # Those are two files, and when they disagree the page highlights a bay that is not where the
    # picture shows one - which is exactly what a stale map with two bays in it did. Emitting here
    # means whatever this process draws, the page can click.
    if args.emit_map:
        em = emit_map.emit(args.config, args.map_out, quiet=True)
        if em in (0, 1):
            # Where it actually went: --map-out defaults to None and the path is decided by
            # emit_map.out_for (the real config emits to out/, a copy emits beside itself).
            print(f"emitted   {emit_map.out_for(args.config)}")
        else:
            print(f"warning: could not emit the map from {args.config}; the page may be out of "
                  f"step with this picture", file=sys.stderr)

    # -- reference -----------------------------------------------------------
    have_reference = False
    detector_ref_frame = None
    if not args.no_reference and os.path.exists(args.reference):
        ref = cv2.imread(args.reference, cv2.IMREAD_COLOR)
        if ref is not None:
            detector_ref_frame = ref
            detector.set_reference(ref, spots)
            have_reference = True
            print(f"reference: {args.reference} ({ref.shape[1]}x{ref.shape[0]})")
            print(f"  frame diagnostics: {OccupancyDetector.describe(ref)}")
    aligner = None
    align_result = None
    align_stats = {"ok": 0, "failed": 0}
    if have_reference and args.align != "off":
        # A bay's width is the natural scale for the "is this shift suspiciously
        # close to one bay" check, so it comes from the calibration itself.
        pitch = bay_pitch_of(spots)
        aligner = Aligner(detector_ref_frame, motion=args.align,
                          min_correlation=args.align_min_corr, bay_pitch=pitch)
        print(f"alignment: on, model {args.align}, working at "
              f"{aligner._work_size[0]}px, bay pitch ~{pitch:.0f}px, "
              f"min correlation {args.align_min_corr}")

    mapping = load_mag_mapping(MagHelper.MAPPING_PATH, args.mag_map)
    mag = None
    if mag_baseline.mag_url(args.source) is not None and mapping:
        mag = MagHelper(args.source, mapping, log_path=args.mag_log,
                        threshold=args.mag_threshold)
        mag.start()

    if not have_reference and not args.capture_reference:
        msg = (f"no empty-bay reference yet ({args.reference}).\n"
               f"  With all bays empty, run the windowed mode and press 'r'.")
        if args.headless:
            print(f"error: {msg}", file=sys.stderr)
            # Still emit a well formed state before giving up. The contract says the state
            # document always exists and always says one of EMPTY/OCCUPIED/UNKNOWN, so a
            # consumer never has to cope with a missing file - and "no reference" is
            # exactly the case that must not be reported as EMPTY.
            write_state(args, {}, spots, False, 0.0, 0.0, None, None)
            return 2
        print(f"WARNING: {msg}")

    # -- camera --------------------------------------------------------------
    # A still image is a legitimate source (useful for offline checks and for
    # calibrating from a saved frame), and it must not be opened as a video.
    STILL_EXT = (".jpg", ".jpeg", ".png", ".bmp", ".pgm", ".tif", ".tiff")
    # Three modes, and only the first one follows discovery:
    #
    #   explicit  --source http://... | a file | a camera index  -> used verbatim, frozen
    #   auto      --source auto, or no --source at all            -> re-resolved per reconnect
    #
    # The distinction matters: replacing an operator's explicit input with "whatever the
    # beacon found" would silently switch a laptop-camera test run onto the sandbox board.
    source_is_auto = args.source is None or args.source.strip().lower() in ("auto", "discover")
    if source_is_auto:
        resolution = device_registry.Resolver().resolve()
        args.source = (resolution.url + "/stream") if resolution.url else ""
        if not args.source:
            print("error: no camera address is known yet (no beacon reply, no run/camera.txt)",
                  file=sys.stderr)
            return 2
        print(f"source: {args.source} (discovered: {resolution.source}, {resolution.state}"
              f"{', device ' + resolution.device_id if resolution.device_id else ''})")
    else:
        args.source = args.source.strip()
        print(f"source: {args.source} (explicit; discovery will not replace it)")

    use_still = args.source.lower().endswith(STILL_EXT)
    cam = None
    still_frame: Optional[np.ndarray] = None
    if use_still:
        still_frame = cv2.imread(args.source, cv2.IMREAD_COLOR)
        if still_frame is None:
            print(f"error: could not read {args.source}", file=sys.stderr)
            return 2
        print(f"source: still image {args.source} ({still_frame.shape[1]}x{still_frame.shape[0]})")
    else:
        try:
            # Only in auto mode. Explicit input keeps the URL it was given for its whole
            # life, which is also what makes a local camera or a file work at all.
            resolver = None
            if source_is_auto:
                resolver = _discovered_stream_url
            cam = open_camera(args.source, backend=args.backend, resolver=resolver)
        except CameraError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        print(f"source: {args.source} (backend {cam.name})")

    if args.csv:
        os.makedirs(os.path.dirname(os.path.abspath(args.csv)), exist_ok=True)
    csv_fh = open(args.csv, "w", newline="", encoding="utf-8") if args.csv else None
    csv_w = csv.writer(csv_fh) if csv_fh else None
    if csv_w:
        csv_w.writerow(["t_seconds", "spot_id", "changed_ratio", "state",
                        "align_ok", "align_dx", "align_dy", "align_corr"])

    # Runtime diagnostics. Off with --no-diagnostics so a measurement run can be made
    # without them, which is how the "does this cost anything" question gets answered.
    diag = None
    event_log = None
    if not args.no_diagnostics:
        diag = runtime_diag.RuntimeDiagnostics(
            args.runtime_out,
            source_configured=args.source,
            source_effective=getattr(cam, "url", args.source) if cam is not None else args.source,
            backend=cam.name if cam is not None else "still")
        event_log = events_module.EventLog(args.events_out)
        print(f"  runtime diagnostics -> {args.runtime_out}")
        print(f"  event log           -> {args.events_out}")

    threshold = params.changed_ratio_threshold
    show_inner = True
    show_diff = True
    started = time.time()
    last_print = 0.0
    print_every = args.print_every or (1.0 if args.headless else 5.0)
    frames = 0
    sums = {s.id: [0.0, 0, 0] for s in spots}      # sum, occupied frames, total
    snapshot_done = False
    audit_done = False
    size_warned = False
    frame = zoom.zoom_frame(still_frame, args.zoom)
    last_frame_at = started
    stall_warned = False
    state_written = [0.0, None]      # when it was written, and what was written
    config_mtime = None              # so an edit made in another window is noticed
    look_for_car = not args.no_vehicle
    show_car = True
    live = None
    raw_view = None
    if args.raw_port:
        raw_view = live_view.LiveView(args.raw_port, quality=args.annotated_quality)
        print(f"raw stream   : {raw_view.url}   <- 原始画面（无标注），给标注工具/浏览器用")
    if args.annotated_port:
        live = live_view.LiveView(args.annotated_port, quality=args.annotated_quality)
        print(f"analysed stream: {live.url}")
        print("  board page: http://localhost:8010/web/board.html")
        # Serving the board means the picture is already on screen somewhere else.
        if not args.window:
            args.headless = True
            print("  window: off.  编辑车位/道路请另开一个终端跑：")
            print(f"      {sys.executable} src/calibration.py --frame data/reference/reference.jpg")
            print("  （要这个进程自己开窗，加 --window）")
        live.start()
    if raw_view is not None:
        raw_view.start()
    # Smooths the readings: the car does not turn instantly, and a single frame's shape is
    # noisy enough to make the front appear and disappear. See vehicle.VehicleTracker.
    car_tracker = vehicle.VehicleTracker()

    try:
        while True:
            if frame is not None and args.capture_reference:
                ok = capture_reference(frame, args.reference)
                if ok and mag is not None:
                    mag.calibrate()
                if ok:
                    print(f"captured the empty reference -> {args.reference}")
                    print("  (all bays must have been empty, or the reference contains a car)")
                else:
                    print("could not capture the reference", file=sys.stderr)
                return 0 if ok else 2

            if frame is not None:
                # The map may be edited in another window: the editor runs off a still frame and does not
                # need this process to stop. When the config changes, pick it up - the picture, the ROIs
                # and the page's map must all describe the same car park.
                try:
                    mtime = os.path.getmtime(args.config)
                except OSError:
                    mtime = None
                if config_mtime is None:
                    config_mtime = mtime
                elif mtime is not None and mtime != config_mtime:
                    config_mtime = mtime
                    try:
                        spots = _spots(args.config, frame.shape[:2], skip_bad=True)
                        # Anything keyed by bay id has to be rebuilt with the new ones, or the
                        # next frame's totals raise KeyError on a bay that was just renamed.
                        sums = {s.id: [0.0, 0, 0] for s in spots}
                        road_net = (_roads(args.config)
                                    if os.path.exists(args.config) else None)
                        if detector_ref_frame is not None:
                            detector.set_reference(detector_ref_frame, spots)
                        if args.emit_map:
                            emit_map.emit(args.config, args.map_out, quiet=True)
                        print(f"  reloaded {args.config}: {len(spots)} bay(s), and re-emitted "
                              f"{emit_map.out_for(args.config)}")
                    except Exception as exc:                             # noqa: BLE001
                        print(f"  could not reload {args.config}: {exc}", file=sys.stderr)

            # Ask, before reading, whether the input is still the one we should be reading.
            # A board that changes address while its old stream keeps flowing would otherwise never
            # reconnects, and the loop would keep analysing the old picture.
            if cam is not None and not use_still and hasattr(cam, "check_source"):
                if not cam.check_source():
                    # Nothing trustworthy to read. Publishing must NOT be skipped: the bay states have
                    # to go UNKNOWN, the strip has to learn that, and the navigation lifecycle has to see
                    # it. An earlier version `continue`d here, so the state document simply went stale
                    # and every consumer had to infer the failure from a timestamp.
                    reason_now = cam.stats.last_switch_reason or "no usable camera address"
                    forced = write_state(args, {}, spots, have_reference,
                                         STALE_AFTER_S + 1.0, state_written[0],
                                         vehicle_doc=None, last_key=state_written[1])
                    if forced is not None:
                        state_written[0], state_written[1] = forced
                    # `publish_error` is about the *write*. The write succeeded - it published an
                    # UNKNOWN document on purpose - so reporting the input failure there made a
                    # healthy publisher look broken, and hid the one thing that was wrong.
                    # The input failure goes where input facts go: input.last_error, which
                    # record_diagnostics fills from the reader's own reason.
                    record_diagnostics(
                        diag, event_log,
                        got_new_frame=False,
                        stall=STALE_AFTER_S + 1.0,
                        wrote=forced,
                        publish_error=publish_failure[0],
                        stats=cam.stats,
                        input_error=f"input not trusted: {reason_now}",
                    )
                    # Keep the window alive. This branch used to `continue` straight past cv2.waitKey in
                    # window mode, so the GUI stopped pumping events entirely: the window froze (spinning
                    # beachball on macOS), the keyboard was dead, and the only way out was to kill it. The
                    # branch below has always done this; the one that runs when the input is refused did not.
                    if not args.headless and (cv2.waitKey(30) & 0xFF) in (ord("q"), 27):
                        break
                    if args.headless:
                        time.sleep(0.05)
                    continue

            fresh = still_frame if use_still else cam.read()
            got_new_frame = fresh is not None
            if got_new_frame:
                frame = zoom.zoom_frame(fresh, args.zoom)
                last_frame_at = time.time()
                stall_warned = False

            if frame is None:
                # Nothing to show yet. Keep the window alive and keep polling the keyboard: this
                # used to `continue` straight past cv2.waitKey, so a slow stream froze the window
                # and swallowed every key press.
                if not args.headless and (cv2.waitKey(30) & 0xFF) in (ord("q"), 27):
                    break
                if time.time() - started > 20:
                    print("error: no frames at all", file=sys.stderr)
                    break
                
                # The runtime document is published from here too. Before the first frame,
                # "connected, but no frame yet" is exactly the fact someone needs, and the
                # diagnostic used to stay silent until a picture arrived - which is the one
                # moment it was most useful.
                if diag is not None:
                    diag.publish(cam.stats if cam is not None else None)
                if args.headless:
                    time.sleep(0.01)
                continue

            frames += 1
            elapsed = time.time() - started

            # A drought is measured from the last frame that actually arrived, not
            # from process start. Measuring from process start made the viewer exit by
            # itself: past the 20 s mark the very next read() that returned no complete
            # frame yet - which happens several times per frame - ended the run. In
            # windowed mode it now says so and carries on.
            stall = time.time() - last_frame_at
            if stall > 20.0:
                # Headless used to exit here, and that is what made the hero "jump to the wrong place after
                # a while": the board dropped off the network (measured: "Host is down", then "Connection
                # refused", then "no frames for 20 s"), this process ended, and start.sh's supervised vision
                # took over - a new process with nothing learned, so the hero it found was somewhere else.
                # MJPEGStream already reconnects by itself (that is its documented purpose), so the right
                # thing here is to keep waiting and let the reader thread do its job.
                if not stall_warned:
                    print(f"WARNING: no frames for {stall:.0f} s - the camera or Wi-Fi is not "
                          f"delivering. Still listening (the reader reconnects); Ctrl-C to stop.",
                          file=sys.stderr)
                    stall_warned = True

            if declared_size is not None and frame.shape[:2] != declared_size \
                    and not size_warned:
                print(f"WARNING: the frame is {frame.shape[1]}x{frame.shape[0]} but the "
                      f"calibration was drawn on {declared_size[1]}x{declared_size[0]}. "
                      f"The bays will not line up - re-calibrate, or point --reference at "
                      f"the frame they were drawn on.")
                size_warned = True

            # Align the frame to the reference frame the bays were drawn on, so a
            # camera nudge does not move every ROI off its bay. The ROIs and the
            # reference ROIs never change; only the incoming frame is moved.
            eval_frame = frame
            if aligner is not None and (align_result is None or
                                        frames % max(args.align_every, 1) == 0):
                align_result = aligner.estimate(frame)
                if align_result.ok:
                    align_stats["ok"] += 1
                else:
                    align_stats["failed"] += 1
            if aligner is not None and align_result is not None and align_result.ok:
                eval_frame = aligner.warp_frame(frame, align_result.matrix)

            if have_reference:
                results = detector.evaluate(eval_frame, spots, want_debug=True)
            else:
                results = {}

            # The hero car: found by colour and shape, with no marker and no reference frame.
            pose = None
            location = None
            if look_for_car:
                pose = car_tracker.update(
                    vehicle.locate(frame, min_area=args.vehicle_min_area))
                if pose is not None and any((spots, road_net)):
                    location = vehicle.location_of(pose, spots, road_net)

            if detector_ref_frame is not None and detector.has_reference:
                set_reference_for_health(detector_ref_frame, detector)
            wrote = write_state(args, results, spots, have_reference, stall,
                                state_written[0],
                                vehicle_state(pose, location, args.hero_min_confidence) if pose else None,
                                state_written[1], frame=frame)
            if wrote is not None:
                state_written[0], state_written[1] = wrote

            # -- runtime diagnostics, on this pass's facts -----------------------
            #
            # One call, so the loop and the tests drive exactly the same code. See
            # record_diagnostics(): the two things it must not do are count a throttled write
            # as an attempt, and call a cumulative counter "the current connection state".
            record_diagnostics(
                diag, event_log,
                got_new_frame=got_new_frame,
                stall=stall,
                wrote=wrote,
                publish_error=publish_failure[0],
                stats=cam.stats if cam is not None else None,
            )

            for sid, r in results.items():
                sums[sid][0] += r.changed_ratio
                sums[sid][1] += 1 if r.state == OCCUPIED else 0
                sums[sid][2] += 1
            if csv_w:
                a_ok = 1 if (align_result is not None and align_result.ok) else 0
                a_dx = align_result.dx if align_result else 0.0
                a_dy = align_result.dy if align_result else 0.0
                a_cc = align_result.correlation if align_result else 0.0
                for sid, r in results.items():
                    csv_w.writerow([f"{elapsed:.3f}", sid, f"{r.changed_ratio:.5f}",
                                    r.state, a_ok, f"{a_dx:.2f}", f"{a_dy:.2f}",
                                    f"{a_cc:.4f}"])

            if args.save_debug and not snapshot_done:
                os.makedirs(os.path.dirname(os.path.abspath(args.save_debug)), exist_ok=True)
                out = annotate(frame, spots, results, show_inner, show_diff,
                               pose if show_car else None, location)
                cv2.imwrite(args.save_debug, out)
                print(f"saved annotated snapshot -> {args.save_debug}")
                if have_reference:
                    print(f"  {status_line(spots, results)}")
                snapshot_done = True
                break            # --save-debug is a one-shot diagnostic

            if mag is not None:
                mag.report(results)

            if elapsed - last_print >= print_every:
                last_print = elapsed
                if have_reference:
                    fps = frames / max(elapsed, 1e-6)
                    if align_result is None:
                        a = "align=off"
                    elif align_result.ok:
                        a = (f"align={align_result.dx:+.0f},{align_result.dy:+.0f}"
                             f"@{align_result.correlation:.2f}")
                    else:
                        a = f"align=FAILED"
                    src = f" src={cam.stats.fps():4.1f}" if cam is not None else ""
                    _hm = vehicle.heading_metrics()
                    print(f"t={elapsed:5.1f}s fps={fps:4.1f}{src} thr={threshold:.2f} {a} "
                          f"{status_line(spots, results)} "
                          f"| heading ok={_hm['red_arrow_success_total']} "
                          f"fail={_hm['red_arrow_fail_total']} "
                          f"hold={_hm['heading_hold_last_total']} "
                          f"none={_hm['heading_unavailable_total']}"
                          f"{'  STALE' if _hm['heading_stale'] else ''}")
                else:
                    print(f"t={elapsed:5.1f}s  waiting for a reference (press 'r')")

            if not args.headless or live is not None:
                canvas = annotate(frame, spots, results, show_inner, show_diff,
                                  pose if show_car else None, location)
                if live is not None:
                    live.publish(canvas)      # before the HUD: the board writes its own labels
                    if raw_view is not None:
                        raw_view.publish(frame)   # unannotated: what the labeller traces
            if not args.headless:
                if aligner is None:
                    align_text = "align off"
                elif align_result is None:
                    align_text = "align ..."
                elif align_result.ok:
                    align_text = (f"align dx={align_result.dx:+.0f} "
                                  f"dy={align_result.dy:+.0f} corr={align_result.correlation:.2f}")
                else:
                    align_text = ("align ignored: the scene itself differs from the "
                                  "reference (cars in the bays change the structure)")
                src_fps = cam.stats.fps() if cam is not None else 0.0
                stall_note = f"  NO FRAMES {time.time() - last_frame_at:.0f}s" \
                    if time.time() - last_frame_at > 3 else ""
                header = (f"threshold {threshold:.2f}  pixel {detector.params.pixel_threshold}  "
                          f"ref {'OK' if have_reference else 'MISSING - press r'}  "
                          f"{align_text}  loop {frames / max(elapsed, 1e-6):.1f} fps"
                          f" (source {src_fps:.1f}){stall_note}")
                if not look_for_car:
                    car_text = "off"
                elif pose is None:
                    car_text = "not visible"
                else:
                    if pose.heading is not None:
                        car_text = f"({pose.x:.0f},{pose.y:.0f}) axis {pose.heading:.0f}deg"
                    else:
                        # The arrow is there but its direction has never been read. Saying
                        # "axis 0deg" would be a claim the pixels do not support.
                        car_text = f"({pose.x:.0f},{pose.y:.0f}) axis unknown"
                    if getattr(pose, "heading_stale", False):
                        car_text += " STALE"
                    if location:
                        car_text += f" {location['kind']}" + (f" {location['id']}"
                                                              if location.get("id") else "")
                header += f"   car {car_text}"
                cv2.putText(canvas, header, (10, 24), cv2.FONT_HERSHEY_SIMPLEX, 0.6,
                            (0, 0, 0), 3)
                cv2.putText(canvas, header, (10, 24), cv2.FONT_HERSHEY_SIMPLEX, 0.6,
                            (255, 255, 255), 1)
                if not audit_done and have_reference and detector_ref_frame is not None:
                    # Once, on the first real frame. Turns "why is that bay stuck?" from a
                    # mystery into an answer, for the cost of one diff.
                    audit_done = True
                    reference_audit(detector_ref_frame, frame, spots, detector)

                cv2.imshow(WINDOW, canvas)
                key = cv2.waitKey(1) & 0xFF
                if key in (ord('q'), 27):
                    break
                elif key == ord('r'):
                    capture_reference(frame, args.reference)
                    detector.set_reference(frame, spots)
                    have_reference = True
                    # P0005: the same key starts the magnetometer baseline, in its own thread, so
                    # the picture and the field are captured at the same moment without stalling
                    # the frame loop for three seconds.
                    if mag is not None:
                        mag.calibrate()
                elif key == ord('e'):
                    # Correct the calibration without leaving the viewer: the offset is
                    # plainly visible here, which is the whole point.
                    # The editor and the calibration app take their frames from here, so the
                    # zoom has to be applied at this one point - otherwise edit mode shows the
                    # unzoomed picture and the bays, which are drawn in the zoomed frame, no
                    # longer sit on the objects they were calibrated on.
                    get_frame = (lambda: zoom.zoom_frame(still_frame, args.zoom)) if use_still \
                        else (lambda: zoom.zoom_frame(cam.read(), args.zoom))
                    shape = run_edit_mode(get_frame, args.config, args.template,
                                          args.reference, frame.shape[:2], args.align)
                    if shape is None:
                        continue
                    try:
                        spots = _spots(args.config, frame.shape[:2], skip_bad=True)
                    except SpotConfigError as exc:
                        print(f"  error reloading {args.config}: {exc}", file=sys.stderr)
                        continue
                    # Not gated on the earlier flag: a reference can be captured from
                    # inside edit mode with 'r'.
                    ref_img = (cv2.imread(args.reference, cv2.IMREAD_COLOR)
                               if os.path.exists(args.reference) else None)
                    if ref_img is not None:
                        detector_ref_frame = ref_img
                        detector.set_reference(ref_img, spots)
                        have_reference = True
                        if args.align != "off":
                            aligner = Aligner(detector_ref_frame, motion=args.align,
                                              min_correlation=args.align_min_corr,
                                              bay_pitch=bay_pitch_of(spots))
                    print(f"  edit mode finished: {len(spots)} spot(s) now in use")
                    if have_reference:
                        print("  if the camera itself moved, press r to capture a new "
                              "empty reference - the current one is from the old view")
                elif key == ord('g'):
                    show_inner = not show_inner
                elif key == ord('c'):
                    show_car = not show_car
                elif key == ord('d'):
                    show_diff = not show_diff
                elif key in (ord('+'), ord('=')):
                    threshold = min(threshold + 0.01, 1.0)
                    detector.params.changed_ratio_threshold = threshold
                elif key == ord('-'):
                    threshold = max(threshold - 0.01, 0.0)
                    detector.params.changed_ratio_threshold = threshold
                elif key == ord(']'):
                    detector.params.pixel_threshold = min(detector.params.pixel_threshold + 5, 255)
                    if have_reference:
                        detector.set_reference(cv2.imread(args.reference), spots)
                elif key == ord('['):
                    detector.params.pixel_threshold = max(detector.params.pixel_threshold - 5, 1)
                    if have_reference:
                        detector.set_reference(cv2.imread(args.reference), spots)
                elif key == ord('p'):
                    if have_reference:
                        print(f"  {status_line(spots, results, detector.params.changed_ratio_threshold)}")
                elif key == ord('t'):
                    if have_reference and detector_ref_frame is not None:
                        reference_audit(detector_ref_frame, frame, spots, detector)
                    else:
                        print("  no reference to audit yet - press r with every bay empty")
                elif key == ord('s'):
                    stamp = int(time.time())
                    name = os.path.join(ROOT, "data", "debug", f"snapshot_{stamp}.png")
                    os.makedirs(os.path.dirname(name), exist_ok=True)
                    cv2.imwrite(name, canvas)
                    print(f"  saved {name}")
                    # Keep the magnetometers beside the picture: a snapshot is evidence about one moment,
                    # and half of that moment is what the field looked like. Read them here rather than
                    # reusing a cached copy, so the two cannot drift apart.
                    mag = fetch_mag(args.source)
                    mag_name = os.path.join(os.path.dirname(name), f"snapshot_{stamp}.mag.json")
                    with open(mag_name, "w", encoding="utf-8") as fh:
                        json.dump({"t": stamp, "source": args.source, "mag": mag}, fh, indent=1)
                    sensors = mag.get("sensors") or []
                    if sensors:
                        fields = "  ".join(
                            "ch%d %.2fuT" % (r.get("ch", -1), r.get("field_ut", 0.0)) for r in sensors)
                        print(f"  mag {mag_name}: {fields}")
                    else:
                        print(f"  mag {mag_name}: {mag.get('error', 'no sensors')}")
            else:
                if args.duration and elapsed >= args.duration:
                    break
                if use_still:
                    break            # nothing new will arrive from a still image
                time.sleep(0.001)

            if args.duration and elapsed >= args.duration and (args.headless or snapshot_done):
                break
    except KeyboardInterrupt:
        print("\ninterrupted")
    finally:
        if live is not None:
            if raw_view is not None:
                raw_view.stop()
            live.stop()
        if csv_fh:
            csv_fh.close()
        if cam is not None:
            cam.close()
        if not args.headless:
            cv2.destroyAllWindows()

    # -- summary -------------------------------------------------------------
    if mag is not None:
        mag.close()

    elapsed = time.time() - started
    print(f"\nran {elapsed:.1f}s, {frames} frames ({frames / max(elapsed, 1e-6):.1f} fps)")
    if cam is not None:
        print(f"stream stats: {cam.stats.summary()}")
        if cam.stats.fps() < 4.0:
            print("  NOTE: the source itself is slow. The frame rate above is what the "
                  "camera/Wi-Fi delivered, not a limit of this program.")
    if aligner is not None:
        print(f"alignment: {align_stats['ok']} ok, {align_stats['failed']} failed")
        if align_stats["failed"]:
            print("  WARNING: alignment failed on some frames - the ROIs may not sit on "
                  "the bays.")
            print("    The camera has moved further than a pan/tilt/zoom can explain "
                  "(translation/rotation/affine all scored below the gate), or the view "
                  "itself changed.")
            print("    Check config/parking_spots.json -> image_size against the live "
                  "frame, then re-capture the base frame with 'r' from the current view "
                  "and confirm the bays still land on the bays.")
        if align_result is not None:
            print(f"  last: {align_result.describe()}")

    if have_reference:
        print(f"per-spot changed_ratio over this run:")
        for s in spots:
            total, occ, n = sums[s.id]
            if n:
                print(f"  spot {s.id}: mean={total / n:.4f}  "
                      f"occupied {occ}/{n} frames ({100.0 * occ / n:.1f}%)  "
                      f"final={results[s.id].state}")
        print(f"threshold used: {threshold:.3f} "
              f"(pixel_threshold={detector.params.pixel_threshold})")
    if args.csv:
        print(f"records written to {args.csv}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
