"""The vision loop's own runtime facts, published for someone else to read.

Why a second document instead of more fields in parking_state.json.

parking_state.json is a contract: the navigation page, the strip, the overview page and the
planner all read it, and its `timestamp` means "when this document was published". Adding
runtime diagnostics to it would change what its readers have to understand, and the one
thing this project keeps relearning is that a contract is expensive to change and cheap to
add beside. So this is a separate document, and nothing that already existed reads it.

Why the vision loop writes it rather than the web server measuring it.

Frame counts, decode failures, reconnect reasons and whether the last analysis produced
anything are facts only this process has. A server asking "are you healthy?" gets an
opinion; a process publishing its own counters gives numbers. The cost is one small file
write per update, coalesced to at most twice a second, which is the same trick already used
for the state document (write on change, not on every frame).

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
        # Analysis side, filled by the loop each iteration.
        self.analyzed = 0
        self.last_analyzed_at = 0.0
        self.last_error = ""
        self.publish_ok = True
        self.publish_error = ""

    # -- facts the loop pushes in -------------------------------------------

    def note_analysis(self, now: Optional[float] = None) -> None:
        self.analyzed += 1
        self.last_analyzed_at = now if now is not None else time.time()

    def note_input_error(self, message: str) -> None:
        """Why the last frame could not be used, if it could not. Empty clears it."""
        self.last_error = message or ""

    # -- publishing ---------------------------------------------------------

    def document(self, camera_stats=None, now: Optional[float] = None) -> dict:
        """Build the document from the loop's counters plus whatever the camera reports."""
        now = now if now is not None else time.time()
        stats = camera_stats
        last_frame_at = getattr(stats, "last_frame_at", 0.0) if stats else 0.0
        document = {
            "schema": SCHEMA,
            "published_at": int(now),
            "process": {
                "pid": os.getpid(),
                "uptime_s": round(now - self.started_at, 1),
            },
            "input": {
                # Both, because "which camera is it using" and "which camera was it told to
                # use" are different questions and the answer differs after a --source that
                # disagreed with run/camera.txt.
                "source_configured": self.source_configured,
                "source_effective": self.source_effective,
                "backend": self.backend,
                "connected": bool(stats is not None and last_frame_at > 0),
                "last_frame_at": int(last_frame_at) if last_frame_at else 0,
                "last_frame_age_s": round(now - last_frame_at, 2) if last_frame_at else None,
                "frames_received": getattr(stats, "frames", 0) if stats else 0,
                "frames_skipped": getattr(stats, "skipped", 0) if stats else 0,
                "decode_failures": getattr(stats, "decode_failures", 0) if stats else 0,
                "reconnects": getattr(stats, "reconnects", 0) if stats else 0,
                "receive_fps": round(stats.fps(), 2) if stats else None,
                "last_error": self.last_error,
            },
            "analysis": {
                "frames_analyzed": self.analyzed,
                "last_analyzed_at": int(self.last_analyzed_at) if self.last_analyzed_at else 0,
                "last_analyzed_age_s": (round(now - self.last_analyzed_at, 2)
                                        if self.last_analyzed_at else None),
                "analyze_fps": (round(self.analyzed / max(now - self.started_at, 1e-6), 2)
                                if self.started_at else None),
            },
            "publish": {
                "ok": self.publish_ok,
                "error": self.publish_error,
                "last_write_at": int(self._last_write) if self._last_write else 0,
                "write_failures": self._write_failures,
            },
        }
        return document

    def publish(self, camera_stats=None, now: Optional[float] = None) -> bool:
        """Write the document if enough time has passed. Never raises into the loop."""
        now = now if now is not None else time.time()
        if not self.path:
            return False
        if now - self._last_write < MIN_INTERVAL_S:
            return False
        document = self.document(camera_stats, now)
        try:
            contract.write_json(self.path, document)
        except OSError as exc:
            self._write_failures += 1
            self.publish_ok = False
            self.publish_error = f"{type(exc).__name__}: {exc}"
            return False
        self._last_write = now
        self.publish_ok = True
        self.publish_error = ""
        return True

    def note_state_write(self, ok: bool, error: str = "") -> None:
        self.publish_ok = ok
        self.publish_error = error if not ok else ""
