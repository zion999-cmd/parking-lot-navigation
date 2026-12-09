"""A small, bounded log of state transitions - not of states.

Why this exists, and why it is not just "log more".

The logs already say everything, once per poll, forever. What they cannot answer is the
question people actually ask: "did it recover, and when did it break?". That is a question
about *changes*, and the ones that matter here are transitions:

    video: frames -> stalled -> frames
    led:   ok -> http -> ok
    board: reachable -> unreachable

So this records a transition only when the value differs from the last one recorded, which
means the file grows with the number of incidents rather than the number of seconds. The
longest run we measured had a camera stalling every ~87 s for a day; that is a thousand
events, not two million, and a thousand events in a ring that keeps the newest 200 is
still small.

Two more decisions worth stating:

  - **No timestamps from the other side.** Ages are computed where the observation was
    made. The board's clock is not the PC's clock and neither is synchronised, so an event
    carries the observer's own time and the age it was told, not a merged timeline.
  - **Recovery is an observation, not a wait.** An event is emitted when something is
    *seen* working again - a new frame decoded, a fetch that returned 200 - not when a
    timer expires. Waiting is not evidence.

Storage: one JSON document holding a ring. Rewritten atomically via the same helper the
contracts use, so a reader never sees half a list. Bounded by count, which is bounded by
disk too.
"""

from __future__ import annotations

import json
import os
import time
from typing import Dict, Iterable, List, Optional

import contract

MAX_EVENTS = 200

# Which transitions are worth recording, and what the two ends are called. A whitelist
# rather than "log everything": a ring of 200 that fills with bay-colour changes would push
# the outage out of the window, which is the one thing it must not lose.
WATCHED = {
    "video": ("frames", "stalled"),
    "video_link": ("connected", "reconnecting"),
    "publish": ("ok", "failed"),
    "led_fetch": ("ok", "failed"),
    "led_mode": ("business", "dark"),
    "board_link": ("reachable", "unreachable"),
    "beacon": ("heard", "silent"),
    "rfid": ("ok", "error"),
    "mag": ("ok", "error"),
}


class EventLog:
    """A bounded record of transitions, persisted so it survives a restart of a browser."""

    def __init__(self, path: Optional[str] = None, limit: int = MAX_EVENTS):
        self.path = path
        self.limit = limit
        self._events: List[dict] = []
        self._last: Dict[str, str] = {}
        self._dirty = False
        self._write_failures = 0
        if path:
            self._load()

    # -- persistence -------------------------------------------------------

    def _load(self) -> None:
        try:
            with open(self.path, encoding="utf-8") as handle:
                document = json.load(handle)
        except (OSError, ValueError):
            return
        events = document.get("events")
        if isinstance(events, list):
            self._events = events[-self.limit:]
        # Re-seed "last seen" from the log so a restart does not re-announce everything.
        for event in self._events:
            source = event.get("source")
            if source and source in WATCHED:
                self._last[source] = event.get("to", "")

    def flush(self) -> bool:
        """Write the ring if anything changed. Returns False if the write failed."""
        if not self.path or not self._dirty:
            return True
        document = {
            "schema": "p0015.events/1",
            "generated_at": int(time.time()),
            "limit": self.limit,
            "events": self._events,
            "write_failures": self._write_failures,
        }
        try:
            contract.write_json(self.path, document)
        except OSError:
            self._write_failures += 1
            return False
        self._dirty = False
        return True

    # -- recording ---------------------------------------------------------

    def note(self, source: str, value: str, reason: str = "", detail: Optional[dict] = None,
             now: Optional[float] = None) -> Optional[dict]:
        """Record a transition if `value` differs from the last one for this source.

        Returns the event when one was written, None when nothing changed. Callers can
        ignore the return; the important part is that calling this on every poll is cheap
        and silent unless something actually changed.
        """
        if source not in WATCHED:
            raise KeyError(f"unwatched source {source!r}; add it to WATCHED with its two ends")
        previous = self._last.get(source)
        if previous == value:
            return None
        self._last[source] = value
        event = {
            "at": int(now if now is not None else time.time()),
            "source": source,
            "from": previous,
            "to": value,
            "reason": reason or "",
        }
        if detail:
            # Only primitive values: an event that embeds a whole document turns the ring
            # into a copy of the system.
            event["detail"] = {k: v for k, v in detail.items()
                               if isinstance(v, (str, int, float, bool)) or v is None}
        self._events.append(event)
        if len(self._events) > self.limit:
            del self._events[:len(self._events) - self.limit]
        self._dirty = True
        return event

    def note_many(self, observations: Iterable[tuple]) -> List[dict]:
        """`[(source, value, reason), ...]` in one call. Handy for a poll loop."""
        written = []
        for item in observations:
            source, value, reason = (list(item) + ["", ""])[:3]
            event = self.note(source, value, reason)
            if event:
                written.append(event)
        return written

    # -- reading -----------------------------------------------------------

    def events(self, limit: int = 50) -> List[dict]:
        return self._events[-limit:][::-1]          # newest first, which is how they are read

    def last(self, source: str) -> Optional[str]:
        return self._last.get(source)

    def state(self) -> Dict[str, str]:
        return dict(self._last)

    def __len__(self) -> int:
        return len(self._events)


def classify_transition(source: str, value: str) -> str:
    """Whether this value is the healthy end of its pair, for the page's summary line."""
    pair = WATCHED.get(source)
    if not pair:
        return "unknown"
    healthy = pair[0]
    if value == healthy:
        return "healthy"
    if value in pair:
        return "degraded"
    return "other"
