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
events, not two million, and a thousand events in a ring that keeps the newest 200 is still
small.

Decisions worth stating:

  - **Only observed transitions.** An event is written by whoever saw the change. Nothing is
    back-filled, so a change that happened while nobody was looking is absent rather than
    invented. What makes that acceptable is that the observers are processes, not pages:
    main.py and serve.py run whether or not a browser is open, so an outage is recorded
    while the tab is closed and is still there when it is opened again.

  - **One writer per file.** Two processes appending to one ring would each rewrite the whole
    document from their own copy and silently drop the other's events. So the files are
    split by observer - `events.json` written by the vision loop, `events_board.json` written
    by the web server, which is the only thing that talks to the board - and readers merge
    them. No lock file, no coordination, no lost events.

  - **No timestamps from the other side.** Ages are computed where the observation was made.
    The board's clock is not the PC's clock and neither is synchronised, so an event carries
    the observer's own time.

  - **Recovery is an observation, not a wait.** An event is emitted when something is *seen*
    working again - a new frame decoded, a fetch that returned 200 - not when a timer
    expires. Waiting is not evidence.

Storage: one JSON document holding a ring, rewritten atomically via the same helper the
contracts use, so a reader never sees half a list. Bounded by count, which bounds disk too.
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
#
# The first name in each pair is the healthy end, which the page uses to colour the event.
WATCHED = {
    "video": ("frames", "stalled"),
    "video_link": ("connected", "reconnecting"),
    "publish": ("ok", "failed"),
    # The LED fetch is reported per stage now, so one "ok/failed" is not enough: a strip
    # that cannot reach the PC, one that gets a bad document and one that is disabled are
    # three different faults, and collapsing them into "dark" loses the diagnosis.
    "led_fetch": ("ok", "http", "json", "spots", "stale", "disabled"),
    "led_mode": ("business", "dark-unknown", "dark-stale", "disabled"),
    "led_route": ("ok", "failed", "not-fetched"),
    "board_link": ("reachable", "unreachable", "invalid"),
    "beacon": ("heard", "silent", "fallback"),
    "server_host": ("",),          # any value; the healthy end is the first one recorded
    "rfid": ("ok", "no-tag", "stale", "error", "no-data"),
    "mag": ("ok", "degraded", "stale", "error"),
}

# Which observer owns which sources. Not enforced at runtime - it is documentation that the
# split in the files matches the split in reality, and a test asserts the two agree.
OWNERS = {
    "events.json": ("video", "video_link", "publish"),
    "events_board.json": ("led_fetch", "led_mode", "led_route", "board_link", "beacon",
                          "server_host", "rfid", "mag"),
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
        self.generated_at: Optional[float] = None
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
            self._events = [e for e in events if isinstance(e, dict)][-self.limit:]
        stamp = document.get("generated_at")
        if isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
            self.generated_at = float(stamp)
        # Re-seed "last seen" from the log so a restart does not re-announce everything.
        for event in self._events:
            source = event.get("source")
            if source and source in WATCHED:
                self._last[source] = event.get("to", "")

    def flush(self) -> bool:
        """Write the ring if anything changed. Returns False if the write failed."""
        if not self.path or not self._dirty:
            return True
        self.generated_at = time.time()
        document = {
            "schema": "p0015.events/1",
            "generated_at": int(self.generated_at),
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
            values = list(item) + ["", ""]
            event = self.note(values[0], values[1], values[2])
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

    def source_counts(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for event in self._events:
            source = event.get("source")
            counts[source] = counts.get(source, 0) + 1
        return counts

    def __len__(self) -> int:
        return len(self._events)


def read_events(path: Optional[str]) -> List[dict]:
    """Read a log without owning it. Used by the reader side of the split."""
    events, _stamp = _read(path)
    return events


def _read(path: Optional[str]) -> tuple:
    if not path:
        return [], None
    try:
        with open(path, encoding="utf-8") as handle:
            document = json.load(handle)
    except (OSError, ValueError):
        return [], None
    if not isinstance(document, dict):
        return [], None
    events = document.get("events")
    if not isinstance(events, list):
        return [], None
    clean = [e for e in events if isinstance(e, dict) and e.get("source") in WATCHED]
    stamp = document.get("generated_at")
    return clean[-MAX_EVENTS:], (float(stamp) if isinstance(stamp, (int, float))
                                 and not isinstance(stamp, bool) else None)


class MergedEvents:
    """Read-only view over the logs several observers each own.

    Deliberately stateless: it reads the files every time it is asked. The first version
    loaded them once and then answered from memory, so events written after the server
    started never appeared - the page showed the state of the world at boot, forever.

    This is the reader side of the one-writer-per-file rule, so it must never write.
    """

    def __init__(self, paths: Iterable[str], limit: int = MAX_EVENTS):
        self.paths = [p for p in paths if p]
        self.limit = limit
        self.path = ", ".join(self.paths)

    def _all(self) -> List[dict]:
        merged: List[dict] = []
        for path in self.paths:
            merged.extend(read_events(path))
        merged.sort(key=lambda e: e.get("at") or 0)
        return merged[-self.limit:]

    def events(self, limit: int = 50) -> List[dict]:
        return self._all()[-limit:][::-1]

    def state(self) -> Dict[str, str]:
        """The newest value seen for each source, across every file."""
        state: Dict[str, str] = {}
        for event in self._all():
            source = event.get("source")
            if source and event.get("to"):
                state[source] = event["to"]
        return state

    def source_counts(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for event in self._all():
            source = event.get("source")
            counts[source] = counts.get(source, 0) + 1
        return counts

    def last(self, source: str) -> Optional[str]:
        return self.state().get(source)

    @property
    def generated_at(self) -> Optional[float]:
        """The newest file's write time: how old the freshest record is."""
        stamps = [_read(path)[1] for path in self.paths]
        usable = [s for s in stamps if s]
        return max(usable) if usable else None

    def __len__(self) -> int:
        return len(self._all())


def classify_transition(source: str, value: str) -> str:
    """Whether this value is the healthy end of its set, for the page's summary line.

    The healthy end is always the first entry. States are no longer pairs: LED has six
    fetch stages and four output modes, and a reader that had to guess which of two it meant
    would be worse than no classification at all.
    """
    states = WATCHED.get(source)
    if states is None:
        return "unknown"
    if states and value == states[0]:
        return "healthy"
    if value in states:
        return "degraded"
    return "other"
