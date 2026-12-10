"""Magnetometer baseline and per-bay occupancy judgement for P0005.

Kept deliberately small: a background poller, a baseline captured over a few seconds, and a
per-bay threshold with hysteresis. No training, no automatic threshold learning, no fusion.

Three things this module refuses to do, because the experiment depends on them:

* It never treats a repeated read counter as a new sample. The board's HTTP interface and its
  sensor loop run at unrelated rates, so several polls legitimately return the same reading.
* It never reports CHANGED without a valid baseline, a mapped channel, and fresh, healthy data -
  those cases are UNKNOWN. An unmapped bay is inert, not occupied.
* It never touches the vision result. It only reports what the field looks like.
"""

import json
import math
import os
import statistics
import threading
import time
import urllib.request


# A reading older than this is not evidence of anything any more.
STALE_S = 2.0
# Roll the delta over about a second, which is the timescale a parked car changes on and where the
# measured per-sample noise (1.0-1.5 uT) falls to well under the signal the big bays produce.
WINDOW_S = 1.0
# Measured with every bay empty, 40 s, 1 s window, at the sensors' own scale: delta in counts has
# median 18, p95 36, p99 47, max 66. A threshold of 70 counts sits above everything the empty sandbox
# produced and far below a magnet, which runs to hundreds and thousands of counts. Expressed in
# counts because that is what comes off the wire; the old 3.8 (uT) is not a count value.
DEFAULT_THRESHOLD_COUNTS = 70.0
DEFAULT_HYSTERESIS_COUNTS = 10.0
# Below this many fresh samples a baseline is not a baseline.
MIN_SAMPLES = 8


def mag_url(source):
    """http://host:port/stream -> http://host:port/api/mag, or None for a still image."""
    if not isinstance(source, str) or not source.lower().startswith(("http://", "https://")):
        return None
    rest = source.split("://", 1)[1]
    host = rest.split("/", 1)[0]
    if not host:
        return None
    scheme = source.split("://", 1)[0]
    return f"{scheme}://{host}/api/mag"


class MagPoller(threading.Thread):
    """Polls /api/mag in the background and keeps the newest reading per channel.

    The vision loop must never wait on this: a board on Wi-Fi can stall for a second, and the
    detector already has a frame budget.
    """

    def __init__(self, url, rate_hz=4.0, timeout=1.5, resolver=None, signature=None,
                 admission=None):
        """`url` is either a full URL or a path like "/api/mag".

        With a `resolver` (a callable returning the current base URL, or "" when there is
        nothing trustworthy), the base is asked for on every poll rather than captured here.
        Capturing it is what made the overview page keep reading the old board after the
        address changed - the poller was working perfectly, at an address nobody was on.
        """
        super().__init__(daemon=True, name="mag-poller")
        self.url = url
        self.resolver = resolver
        self.signature = signature
        # Returns the *current* Resolution (or None). Called again after the response arrives:
        # comparing against a snapshot taken before the request cannot see a change that
        # happened while it was in flight - and that is the only case that matters here.
        self.admission = admission
        self.period = 1.0 / max(rate_hz, 0.5)
        self.timeout = timeout
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._readings = {}
        self._last_error = None
        self._polls = 0
        self._duplicates = 0
        self._scales = {}
        self._source_signature = None
        self.generation_resets = 0
        self.stale_responses = 0

    def current_url(self) -> str:
        """The URL for this poll, with the base re-resolved when a resolver was supplied."""
        if self.resolver is None:
            return self.url
        try:
            base = (self.resolver() or "").rstrip("/")
        except Exception:                                # noqa: BLE001 - a resolver must not kill the poller
            base = ""
        if not base:
            return ""
        if self.url.startswith("http://") or self.url.startswith("https://"):
            return self.url
        return base + self.url

    def _check_source(self) -> None:
        """Drop cached readings when the device or its address generation changes.

        A rebooted board starts its counters at 1 again. Without this, the duplicate detector
        (which compares `reads` to the previous sample) would read the fresh counter as a repeat
        of an old one and skip it - so a restarted board would look like it had stopped
        reporting. The *scales* are kept: those come from the sensor's configuration, not from a
        sample.
        """
        if self.signature is None:
            return
        try:
            current = self.signature()
        except Exception:                                # noqa: BLE001
            return
        if self._source_signature is None:
            self._source_signature = current
            return
        if current != self._source_signature:
            self._source_signature = current
            with self._lock:
                self._readings = {}
                self._last_error = None
                self.generation_resets += 1

    # -- thread -------------------------------------------------------------------------
    def run(self):
        while not self._stop.is_set():
            self._check_source()
            started_signature = self._source_signature
            url = self.current_url()
            if not url:
                # Nothing to trust: do not poll a guess. The readings go stale by
                # themselves, which is the honest outcome.
                with self._lock:
                    self._last_error = "no device address is currently usable"
                self._stop.wait(self.period)
                continue
            try:
                with urllib.request.urlopen(url, timeout=self.timeout) as response:
                    document = json.loads(response.read().decode("utf-8"))
            except Exception as exc:                     # noqa: BLE001 - a miss is data too
                with self._lock:
                    self._last_error = f"{type(exc).__name__}: {exc}"
                self._stop.wait(self.period)
                continue
            # Re-read the target *now*. The signature captured before the request is not
            # evidence about what happened while it was in flight.
            if self.admission is not None:
                current = None
                try:
                    current = self.admission()
                except Exception:                     # noqa: BLE001 - admission must not kill the poller
                    current = None
                if current is None or not getattr(current, "allows_business_data", False):
                    self.stale_responses += 1
                    self._stop.wait(self.period)
                    continue
                if started_signature is not None and current.signature() != started_signature:
                    self.stale_responses += 1
                    self._stop.wait(self.period)
                    continue
            elif self.signature is not None and started_signature != self._source_signature:
                self.stale_responses += 1
                self._stop.wait(self.period)
                continue

            now = time.time()
            with self._lock:
                self._last_error = None
                self._polls += 1
                for reading in document.get("sensors") or []:
                    channel = reading.get("ch")
                    if channel is None:
                        continue
                    reads = reading.get("reads")
                    previous = self._readings.get(channel)
                    if reads is not None and previous is not None and previous["reads"] == reads:
                        self._duplicates += 1
                        continue
                    self._scales[channel] = float(reading.get("ut_per_lsb") or 0.0)
                    self._readings[channel] = {
                        "reads": reads,
                        "t": now,
                        "ok": bool(reading.get("ok", True)),
                        "x": float(reading.get("x", 0)),
                        "y": float(reading.get("y", 0)),
                        "z": float(reading.get("z", 0)),
                    }
            self._stop.wait(self.period)

    def stop(self):
        self._stop.set()

    # -- reader side --------------------------------------------------------------------
    def snapshot(self, now=None, signature=None):
        """{(channel): reading} with an 'age' in seconds added, evaluated at `now`.

        `signature` asks for the snapshot *of that target*. Readings collected from a different
        one are not offered at all: the reader side runs on its own beat, so between a generation
        change and the poller's next sweep the cached readings still describe the previous board,
        and handing them to the new target's judgement window is how one board's field history
        decides another's verdict.
        """
        now = time.time() if now is None else now
        with self._lock:
            collected_under = self._source_signature
            same_target = (signature is None or collected_under is None
                           or signature == collected_under)
            copy = {channel: dict(value) for channel, value in self._readings.items()} \
                if same_target else {}
            error = self._last_error
            polls, duplicates = self._polls, self._duplicates
            scales = dict(self._scales)
        for value in copy.values():
            value["age"] = now - value["t"]
        copy["_meta"] = {"error": error, "polls": polls, "duplicates": duplicates, "scales": scales,
                         "same_target": same_target}
        return copy


class MagBaseline:
    """Per-bay empty-field reference: mean X/Y/Z, in microtesla relative to each sensor's scale."""

    def __init__(self, bays=None, calibrated_at=None, source=None, threshold_counts=None,
                 hysteresis_counts=None):
        self.bays = bays or {}
        self.calibrated_at = calibrated_at
        self.source = source
        self.threshold_counts = (DEFAULT_THRESHOLD_COUNTS if threshold_counts is None
                                 else threshold_counts)
        self.hysteresis_counts = (DEFAULT_HYSTERESIS_COUNTS if hysteresis_counts is None
                                  else hysteresis_counts)

    # -- capture ------------------------------------------------------------------------
    @classmethod
    def capture(cls, poller, mapping, duration=3.0, min_samples=MIN_SAMPLES, source=None,
                threshold_counts=None, hysteresis_counts=None, log=print):
        """Average the field over `duration` seconds and build a baseline per mapped bay.

        The windows are collected from the poller the vision loop already feeds, so nothing here
        blocks the camera; the caller runs this in its own thread.
        """
        wanted = {bay: channel for bay, channel in mapping.items() if channel is not None}
        started = time.time()
        series = {bay: {"x": [], "y": [], "z": []} for bay in wanted}
        seen = set()
        while time.time() - started < duration:
            frame = poller.snapshot()
            for bay, channel in wanted.items():
                reading = frame.get(channel)
                if not reading or not reading.get("ok") or reading.get("age", 99) > STALE_S:
                    continue
                # Keyed per bay as well as per reading: two bays mapped to the same channel is a
                # broken mapping, but it must not silently starve the second bay of all samples.
                key = (bay, channel, reading.get("reads"))
                if key in seen:
                    continue
                seen.add(key)
                for axis in ("x", "y", "z"):
                    series[bay][axis].append(reading[axis])
            time.sleep(0.1)

        bays = {}
        for bay, channel in wanted.items():
            axes = series[bay]
            counts = min(len(axes[axis]) for axis in ("x", "y", "z"))
            entry = {"channel": channel, "samples": counts, "valid": False}
            if counts < min_samples:
                entry["reason"] = f"only {counts} fresh samples in {duration:g} s"
                bays[bay] = entry
                continue
            scale = (poller.snapshot()["_meta"]["scales"] or {}).get(channel) or 0.0
            means = {axis: statistics.fmean(axes[axis]) for axis in ("x", "y", "z")}
            sigma = {axis: (statistics.stdev(axes[axis]) if counts > 1 else 0.0)
                     for axis in ("x", "y", "z")}
            # A chip that answers but never changes may be stuck; a chip reading zero may be
            # disturbed. Both are visible here, and both must not become a baseline.
            span = max(max(axes[axis]) - min(axes[axis]) for axis in ("x", "y", "z"))
            if span == 0:
                entry["reason"] = "sensor output never changed (stuck or disturbed)"
                bays[bay] = entry
                continue
            entry.update({
                "valid": True,
                "ut_per_lsb": scale,
                "mean_xyz_ut": {axis: means[axis] * scale for axis in ("x", "y", "z")},
                "noise_ut": {axis: sigma[axis] * scale for axis in ("x", "y", "z")},
                "span_counts": span,
            })
            bays[bay] = entry
        for bay, channel in mapping.items():
            if channel is None:
                bays[bay] = {"channel": None, "samples": 0, "valid": False,
                             "reason": "no channel mapped for this bay"}
        log(f"  mag baseline: {sum(1 for b in bays.values() if b['valid'])}/{len(bays)} bay(s) valid")
        return cls(bays=bays, calibrated_at=time.time(), source=source,
                   threshold_counts=threshold_counts, hysteresis_counts=hysteresis_counts)

    # -- helpers ------------------------------------------------------------------------
    def invalid_bays(self):
        return {bay: entry.get("reason") or "invalid"
                for bay, entry in self.bays.items() if not entry.get("valid")}

    # -- persistence --------------------------------------------------------------------
    def to_dict(self):
        return {
            "schema": "mag_baseline/1",
            "calibrated_at": self.calibrated_at,
            "source": self.source,
            "threshold_counts": self.threshold_counts,
            "hysteresis_counts": self.hysteresis_counts,
            "bays": self.bays,
        }

    def save(self, path):
        """Write atomically: a half-written baseline would be read as a valid one on restart."""
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        tmp = path + ".writing"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(self.to_dict(), handle, indent=1)
        os.replace(tmp, path)
        return path

    @classmethod
    def load(cls, path):
        if not os.path.exists(path):
            return None
        try:
            with open(path, encoding="utf-8") as handle:
                document = json.load(handle)
        except (OSError, ValueError):
            return None
        return cls(bays=document.get("bays") or {}, calibrated_at=document.get("calibrated_at"),
                   source=document.get("source"),
                   threshold_counts=document.get("threshold_counts"),
                   hysteresis_counts=document.get("hysteresis_counts"))


class MagJudge:
    """Turns the rolling field into NORMAL / CHANGED / UNKNOWN per bay.

    Two states and one threshold, as the current task asks: the magnetometer is an observation, not a
    business decision - the vision run owns occupancy.
    """

    def __init__(self, baseline, window_s=WINDOW_S, stale_s=STALE_S):
        self.baseline = baseline
        self.window_s = window_s
        self.stale_s = stale_s
        self._history = {}
        self._state = {}
        self._last_reads = {}
        self._last_result = {}
        self._signature = None
        self.generation_resets = 0

    def update(self, frame, now=None, signature=None):
        """frame is MagPoller.snapshot(). Returns {bay: {state, delta_ut, channel, reason}}.

        `signature` is the target identity+generation. When it changes, the rolling window is
        discarded: it is a window over *that* device's samples, and keeping it would let the
        previous board's field history decide the new one's judgement for a full window.
        """
        now = time.time() if now is None else now
        if signature is not None:
            if self._signature is None:
                self._signature = signature
            elif signature != self._signature:
                self._signature = signature
                self._history = {}
                self._last_reads = {}
                self._state = {}
                # Also the held verdicts: "no new sample; holding the last judgement" is a promise
                # that the *same* device is still in the same field. Across a generation it would
                # carry the previous board's judgement into this one's window.
                self._last_result = {}
                self.generation_resets += 1
        if self.baseline is None:
            return {bay: {"state": "UNKNOWN", "delta_ut": None, "delta_counts": None, "channel": None,
                          "reason": "no baseline (press r with the bays empty)"}
                    for bay in ("B1", "B2", "B3", "B4")}
        result = {}
        for bay, entry in self.baseline.bays.items():
            channel = entry.get("channel")
            out = {"channel": channel, "delta_ut": None, "delta_counts": None,
                   "state": "UNKNOWN", "reason": ""}
            if not entry.get("valid"):
                out["reason"] = entry.get("reason") or "baseline invalid"
                result[bay] = out
                continue
            reading = frame.get(channel)
            if reading is None:
                out["reason"] = f"channel {channel} not reported"
                result[bay] = out
                continue
            if not reading.get("ok"):
                out["reason"] = "sensor reports not ok"
                result[bay] = out
                continue
            if reading.get("age", 99) > self.stale_s:
                out["reason"] = f"stale ({reading['age']:.1f} s)"
                result[bay] = out
                continue

            # Only a reading the chip has actually refreshed belongs in the window: two calls that
            # see the same counter are one sample, and adding it twice would shrink the window's
            # noise instead of measuring it.
            reads = reading.get("reads")
            if reads is not None and self._last_reads.get(bay) == reads:
                # But a repeated reading is not a reason to discard the verdict. The poller and the
                # frame loop run at different rates, so consecutive updates legitimately see the
                # same sample, and returning UNKNOWN for those made the bay flicker between a real
                # judgement and no judgement at all. The staleness check above has already run, so
                # reaching here means the data is current: hold the last judgement.
                held = self._last_result.get(bay)
                if held is not None:
                    out.update(held)
                    out["reason"] = "no new sample; holding the last judgement"
                else:
                    out["reason"] = "no fresh sample yet"
                result[bay] = out
                continue
            self._last_reads[bay] = reads

            scale = entry.get("ut_per_lsb") or 0.0
            series = self._history.setdefault(bay, [])
            series.append((reading["t"], reading["x"] * scale, reading["y"] * scale,
                           reading["z"] * scale))
            cutoff = now - self.window_s
            while series and series[0][0] < cutoff:
                series.pop(0)
            if len(series) < 2:
                out["reason"] = "collecting the 1 s window"
                result[bay] = out
                continue

            # series holds (t, x, y, z) in uT; the baseline is keyed by axis name.
            mean = {"x": statistics.fmean(point[1] for point in series),
                    "y": statistics.fmean(point[2] for point in series),
                    "z": statistics.fmean(point[3] for point in series)}
            base = entry["mean_xyz_ut"]
            # Delta in counts, measured on the same axis as the threshold. The baseline is stored in
            # uT with the scale in force when it was captured, and the sensors can come back from a
            # strong field on a different range (measured: ch2/ch4 moved from 0.04 to 0.10 uT/count),
            # so the difference is divided by the capture scale rather than the current one.
            scale_capture = entry.get("ut_per_lsb") or 0.0
            if scale_capture <= 0:
                out["reason"] = "baseline has no scale; recapture"
                result[bay] = out
                continue
            delta_counts = math.sqrt(sum(((mean[axis] - base[axis]) / scale_capture) ** 2
                                         for axis in ("x", "y", "z")))
            delta_ut = math.sqrt(sum((mean[axis] - base[axis]) ** 2 for axis in ("x", "y", "z")))
            out["delta_counts"] = delta_counts
            out["delta_ut"] = delta_ut
            threshold = self.baseline.threshold_counts
            hysteresis = self.baseline.hysteresis_counts
            previous = self._state.get(bay, "NORMAL")
            if previous == "CHANGED":
                state = "CHANGED" if delta_counts > threshold - hysteresis else "NORMAL"
            else:
                state = "CHANGED" if delta_counts >= threshold else "NORMAL"
            self._state[bay] = state
            out["state"] = state
            self._last_result[bay] = dict(out)         # what a repeat-read update holds
            result[bay] = out
        return result
