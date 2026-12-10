"""The vision loop's own runtime facts, published for someone else to read.

Why a second document instead of more fields in parking_state.json.

parking_state.json is a contract: the navigation page, the strip, the overview page and the
planner all read it, and its `timestamp` means "when this document was published". Adding
runtime diagnostics to it would change what its readers have to understand, and the one
thing this project keeps relearning is that a contract is expensive to change and cheap to
add beside. So this is a separate document, and nothing that already existed reads it.

Why the vision loop writes it rather than the web server measuring it.

Frame counts, decode failures, reconnect history and whether the last analysis used a new
frame are facts only this process has. A server asking "are you healthy?" gets an opinion; a
process publishing its own counters gives numbers.

The distinction this document exists to keep, and got wrong first time round:

    connection state      from the socket lifecycle in camera.py - NOT from "have we ever
                          had a frame". A stream that opened and never delivered looks
                          disconnected if you infer it, and a stream that delivered one frame
                          and then wedged looks connected. Both are wrong, and the second is
                          the failure this project actually meets.
    frames arriving       age of the last decoded frame. Separate from the connection.
    analysis running      only advanced when a NEW frame was analysed. A loop that keeps
                          re-analysing the cached frame is not "analysing", it is spinning, and
                          reporting it as analysis hides a stalled camera.
    reconnecting now      `last_reconnect_ok` and the attempt counters, not "reconnects > 0".
                          A counter that has been non-zero since boot says nothing about now.

What it deliberately does not do: derive a single "ok" boolean. The failures this system
actually has - frames arriving but the camera wedged, analysis running but every bay
UNKNOWN, everything fine but the strip cannot reach us - are different, and a boolean is
what makes them look the same.
"""

from __future__ import annotations

import os
import time
from typing import Optional

import contract

SCHEMA = "p0015.runtime/1"

# Written at most this often. A frame-level write would dominate the loop's I/O for no
# information gain: nothing reads this faster than a page refresh.
MIN_INTERVAL_S = 0.5


class _WriteRecord:
    """Outcome of one write path: what happened, when it last worked, how often it failed.

    `ok` starts as None rather than True. "Has not been attempted" is a different answer from
    "worked", and a diagnostic that assumes success before trying is the one thing a
    diagnostic must not do.
    """

    def __init__(self):
        self.ok: Optional[bool] = None
        self.error = ""
        self.last_success_at = 0.0
        self.failures = 0
        self.attempts = 0

    def note(self, ok: bool, error: str = "", now: Optional[float] = None) -> None:
        self.attempts += 1
        self.ok = bool(ok)
        if ok:
            self.error = ""
            self.last_success_at = now if now is not None else time.time()
        else:
            self.error = error or "write failed"
            self.failures += 1

    def as_document(self, now: float) -> dict:
        return {
            "ok": self.ok,
            "error": self.error,
            "attempts": self.attempts,
            "failures": self.failures,
            "last_success_at": int(self.last_success_at) if self.last_success_at else 0,
            "last_success_age_s": _optional_age(now, self.last_success_at),
        }


def _optional_age(now: float, stamp: Optional[float]) -> Optional[float]:
    """Age of a timestamp, or None when it never happened.

    None is not 0. "No frame has ever arrived" and "a frame arrived 0.000 s ago" are opposite
    facts, and a JSON number cannot express the difference unless one of them is null.
    """
    if not stamp:
        return None
    return round(max(now - float(stamp), 0.0), 2)


class RuntimeDiagnostics:
    """Collects the loop's counters and publishes them, rate-limited."""

    def __init__(self, path: Optional[str] = None, source_configured: str = "",
                 source_effective: str = "", backend: str = ""):
        self.path = path
        self.source_configured = source_configured
        self.source_effective = source_effective
        self.backend = backend
        self.started_at = time.time()
        self._last_write = 0.0
        self._write_failures = 0
        self._last_write_error = ""

        # Loop counters. `iterations` counts passes through the loop; `new_frames` counts
        # passes that had a freshly decoded frame; `cached_frames` counts passes that
        # analysed the previous frame again because nothing new had arrived.
        self.iterations = 0
        self.new_frames = 0
        self.cached_frames = 0
        self.analyzed = 0
        self.last_analyzed_at = 0.0
        self.last_new_frame_analyzed_at = 0.0

        self.last_error = ""
        self.connected_url = ""
        self.last_frame_url = ""

        # Two independent write paths, deliberately not sharing a variable.
        #
        # parking_state.json is the business contract and runtime_diag.json is a diagnostic.
        # They failed together once only because they were the same flag: writing the
        # diagnostic file succeeded and that "cleared" the state-document failure, so the
        # page reported publishing healthy while the navigation page was reading a stale
        # file. `None` means "not attempted yet", which is neither success nor failure.
        self.state_write = _WriteRecord()      # parking_state.json
        self.diag_write = _WriteRecord()       # runtime_diag.json

    # -- facts the loop pushes in -------------------------------------------

    def note_iteration(self, is_new_frame: bool) -> None:
        """One pass through the loop.

        `is_new_frame` is what the caller knows: did `read()` hand back a decoded frame, or is
        this pass re-using the previous one? The analysis counters only advance for the first,
        which is the point - a spinner is not an analyser.
        """
        self.iterations += 1
        if is_new_frame:
            self.new_frames += 1
            self.analyzed += 1
            self.last_analyzed_at = time.time()
            self.last_new_frame_analyzed_at = self.last_analyzed_at
        else:
            self.cached_frames += 1

    def note_connection(self, stats) -> None:
        """Record the three addresses separately: asked, connected, last framed.

        They diverge exactly when it matters - a switch has been decided but the new socket is
        not up yet, or the old socket is still delivering while the target has moved. Reporting
        one number for all three hid that.
        """
        if stats is None:
            return
        asked = getattr(stats, "url", "") or ""
        if asked:
            self.source_effective = str(asked)
        self.connected_url = str(getattr(stats, "url", "") or "") if getattr(
            stats, "connected", False) else ""
        framed = getattr(stats, "last_frame_url", "") or ""
        if framed:
            self.last_frame_url = str(framed)

    def note_source(self, url: str) -> None:
        """Keep `source_effective` current.

        It used to be whatever the process started with, which after an address change is a
        lie: the diagnostics page showed the old address while the reader was talking to the new
        one. The reader is the only thing that knows, so it reports it.
        """
        if url and url != self.source_effective:
            self.source_effective = url

    def note_input_error(self, message: str) -> None:
        """Why the last frame could not be used, if it could not. Empty clears it."""
        self.last_error = message or ""

    # -- publishing ---------------------------------------------------------

    def document(self, camera_stats=None, now: Optional[float] = None) -> dict:
        """Build the document from the loop's counters plus the camera's own lifecycle."""
        now = now if now is not None else time.time()
        stats = camera_stats
        connected = bool(getattr(stats, "connected", False)) if stats else False
        last_frame_at = getattr(stats, "last_frame_at", 0.0) if stats else 0.0
        first_frame_at = getattr(stats, "first_frame_at", 0.0) if stats else 0.0
        decode_failures = getattr(stats, "decode_failures", 0) if stats else 0
        reconnects = getattr(stats, "reconnects", 0) if stats else 0
        reconnect_failures = getattr(stats, "reconnect_failures", 0) if stats else 0
        connect_attempts = getattr(stats, "connect_attempts", 0) if stats else 0

        return {
            "schema": SCHEMA,
            "published_at": int(now),
            "process": {
                "pid": os.getpid(),
                "uptime_s": round(now - self.started_at, 1),
            },
            "input": {
                # Which camera is in use, and which one was asked for: after a --source that
                # disagreed with run/camera.txt these differ, and that is worth seeing.
                "source_configured": self.source_configured,
                "source_effective": self.source_effective,
                "backend": self.backend,
                # From the socket, not inferred. See the module docstring.
                "connected": connected,
                "connected_since": int(getattr(stats, "connected_since", 0) or 0) or None,
                "connected_for_s": _optional_age(
                    now, getattr(stats, "connected_since", 0.0)) if connected else None,
                "last_frame_at": int(last_frame_at) if last_frame_at else 0,
                "last_frame_age_s": _optional_age(now, last_frame_at),
                "first_frame_at": int(first_frame_at) if first_frame_at else 0,
                "frames_received": getattr(stats, "frames", 0) if stats else 0,
                "frames_skipped": getattr(stats, "skipped", 0) if stats else 0,
                "decode_failures": decode_failures,
                "connect_attempts": connect_attempts,
                "reconnects": reconnects,
                "reconnect_failures": reconnect_failures,
                # None = no attempt yet, so "never reconnected" is not "not reconnecting".
                "last_reconnect_ok": getattr(stats, "last_reconnect_ok", None) if stats else None,
                "last_reconnect_age_s": _optional_age(
                    now, getattr(stats, "last_reconnect_at", 0.0)) if stats else None,
                "last_disconnect_reason": getattr(stats, "last_disconnect_reason", "") if stats else "",
                "receive_fps": round(stats.fps(), 2) if stats else None,
                # Three different questions, three fields.
                "target_url": self.source_effective,        # what we are asking for
                "connected_url": self.connected_url,        # what the socket is actually on
                "last_frame_url": self.last_frame_url,      # where the last decoded frame came from
                "frames_from_stale_connection": getattr(stats, "source_switches", 0),
                "last_error": self.last_error,
            },
            "analysis": {
                # Deliberately three separate counters. "iterations" is how hard the loop is
                # spinning; "new_frames" is how much is actually being analysed; the
                # difference is the loop re-running on a cached picture.
                "iterations": self.iterations,
                "new_frames": self.new_frames,
                "cached_frames": self.cached_frames,
                "frames_analyzed": self.analyzed,
                "last_analyzed_at": int(self.last_analyzed_at) if self.last_analyzed_at else 0,
                "last_analyzed_age_s": _optional_age(now, self.last_analyzed_at),
                "last_new_frame_age_s": _optional_age(now, self.last_new_frame_analyzed_at),
                "analyze_fps": (round(self.analyzed / max(now - self.started_at, 1e-6), 2)
                                if self.started_at else None),
                "loop_fps": (round(self.iterations / max(now - self.started_at, 1e-6), 2)
                             if self.started_at else None),
            },
            # The business document's write result, and the diagnostic document's, reported
            # separately and never merged.
            "publish": self.state_write.as_document(now),
            "diagnostics_write": self.diag_write.as_document(now),
        }

    def publish(self, camera_stats=None, now: Optional[float] = None) -> bool:
        """Write the diagnostic document if enough time has passed. Never raises.

        The throttle covers failures as well as successes: a full disk or a directory that
        cannot be created would otherwise be retried on every frame, turning a storage fault
        into a busy loop.
        """
        now = now if now is not None else time.time()
        if not self.path:
            return False
        if now - self._last_write < MIN_INTERVAL_S:
            return False
        self._last_write = now          # spent whether or not the write works
        document = self.document(camera_stats, now)
        try:
            contract.write_json(self.path, document)
        except OSError as exc:
            self.diag_write.note(False, f"{type(exc).__name__}: {exc}", now)
            return False
        self.diag_write.note(True, "", now)
        return True

    def note_state_write(self, ok: bool, error: str = "", now: Optional[float] = None) -> None:
        """Record the result of writing parking_state.json. Touches nothing else."""
        self.state_write.note(ok, error, now)
