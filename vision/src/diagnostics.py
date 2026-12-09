"""GET /api/diag, and the reasoning behind it.

The rule from P0015: never compress the system into one global "online" boolean. The
failures this sandbox actually has are not variations of one failure -

    frames arriving but the camera wedged        (input stalls, publish continues)
    analysis fine but every bay UNKNOWN          (publish is healthy, the answer is empty)
    everything fine but the strip cannot fetch   (the fault is on the board's side)
    board offline                                (nothing on the board side is knowable)

- and a boolean makes all four look the same. So this document is a set of sections, each
carrying its own source, its own age, its own reason, and its own certainty.

Three rules the code enforces rather than documents:

1. **An age is computed where the observation was made.** For the board's own counters, the
   board computes the age (monotonic clock since boot) and this module passes it through
   untouched. For PC-side files, the age is `now - published_at` on the PC's clock. The two
   clocks are never subtracted from each other.

2. **A cached board reading is never presented as live.** When the board cannot be reached,
   the board section becomes unknown and says when it last answered. It does not keep
   showing the last good values, which would be the most convincing kind of wrong.

3. **Certainty is part of the contract.** `observed` for something read this time,
   `inferred` for something worked out from another reading, `unknown` for something not
   read at all. The page renders those three differently, so "we do not know" cannot be
   mistaken for "it is fine".

Nothing here writes to the business documents, and the board is polled on a budget: at most
once per second, single-flight, and the result is shared by every caller. A diagnostics page
left open on a phone must not add load to a camera that has one frame queue.
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
from typing import Dict, Optional

SCHEMA = "p0015.diag/1"

# Freshness thresholds. These are about *reading the documents*, not about the perception
# rules: the bay states keep whatever policy main.py applies.
RUNTIME_STALE_S = 5.0          # runtime_diag.json older than this is not current
BOARD_CACHE_S = 1.0            # the board is asked at most this often
BOARD_UNKNOWN_AFTER_S = 15.0   # no answer for this long and the board section is unknown


class BoardPoller:
    """Asks the board for /api/diag, on a budget, and remembers how that went.

    Single-flight and cached: pages can be left open, and the camera behind this has one
    frame queue. The poller never blocks a request for longer than the board's own timeout,
    and when it fails the failure - not the last success - is what gets reported.
    """

    def __init__(self, host: str = "", timeout: float = 2.0):
        self.host = host.rstrip("/") if host else ""
        self.timeout = timeout
        self._lock = threading.Lock()
        self._document: Optional[dict] = None
        self._fetched_at = 0.0
        self._failed_at = 0.0
        self._error = ""
        self._requests = 0

    def set_host(self, host: str) -> None:
        self.host = (host or "").rstrip("/")

    def snapshot(self, now: Optional[float] = None) -> dict:
        """The board section. Never raises; a failure is a documented state."""
        now = now if now is not None else time.time()
        if not self.host:
            return self._unknown(now, "no board address is known")

        with self._lock:
            fresh = self._document is not None and (now - self._fetched_at) < BOARD_CACHE_S
            if not fresh:
                self._fetch(now)
            return self._describe(now)

    # -- internals ---------------------------------------------------------

    def _fetch(self, now: float) -> None:
        self._requests += 1
        url = f"{self.host}/api/diag"
        try:
            with urllib.request.urlopen(url, timeout=self.timeout) as response:
                body = response.read(65536)
            document = json.loads(body.decode("utf-8"))
            if not isinstance(document, dict):
                raise ValueError("not a JSON object")
        except (urllib.error.URLError, urllib.error.HTTPError, OSError, ValueError) as exc:
            self._error = f"{type(exc).__name__}: {exc}"
            self._failed_at = now
            # The document is dropped on purpose. Keeping it would let a stale reading be
            # shown as current, which is the failure mode this whole module exists to avoid.
            self._document = None
            return
        self._document = document
        self._fetched_at = now
        self._error = ""

    def _describe(self, now: float) -> dict:
        if self._document is None:
            # age_s means "how old is the last answer", and is null when there never was
            # one. Reporting the time since the *failure* here made a first-ever timeout
            # look like a fresh reading ("age 0.0"), which is the confusion to avoid.
            last_answer = round(now - self._fetched_at, 1) if self._fetched_at else None
            failing_for = round(now - self._failed_at, 1) if self._failed_at else None
            reason = self._error or "the board has never answered"
            if failing_for is not None and failing_for >= 1.0:
                reason = f"{reason} (failing for {failing_for:.0f}s)"
            return self._unknown(now, reason, last_answer)
        age = round(now - self._fetched_at, 1)
        return {
            "certainty": "observed",
            "source": f"{self.host}/api/diag",
            "age_s": age,
            "reason": "",
            "data": self._document,
        }

    def _unknown(self, now: float, reason: str, age: Optional[float] = None) -> dict:
        return {
            "certainty": "unknown",
            "source": f"{self.host}/api/diag" if self.host else "",
            "age_s": age,
            "reason": reason,
            # No "data": an unknown section carries no numbers, so nothing can be read out
            # of a stale snapshot by accident.
        }

    @property
    def requests(self) -> int:
        return self._requests


def _read_json(path: Optional[str]) -> Optional[dict]:
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            document = json.load(handle)
    except (OSError, ValueError):
        return None
    return document if isinstance(document, dict) else None


def _age(now: float, stamp) -> Optional[float]:
    try:
        value = float(stamp)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    return round(now - value, 2)


def build(runtime_path: Optional[str], state_path: Optional[str],
          map_path: Optional[str], route_path: Optional[str],
          board: BoardPoller, events=None,
          now: Optional[float] = None) -> dict:
    """Assemble the whole diagnostic document from what is on disk and what the board said."""
    now = now if now is not None else time.time()

    runtime = _read_json(runtime_path)
    state = _read_json(state_path)
    map_doc = _read_json(map_path)
    route_doc = _read_json(route_path)

    return {
        "schema": SCHEMA,
        "generated_at": int(now),
        "sections": {
            "pc": _pc_section(runtime, now, runtime_path),
            "perception": _perception_section(state, now),
            "publish": _publish_section(runtime, state, map_doc, route_doc, now),
            "board": board.snapshot(now),
            "events": _events_section(events, now),
        },
        "notes": [
            "Each section carries its own source, age and certainty; there is deliberately "
            "no combined ok/failed field.",
            "Board ages are computed on the board from its own monotonic clock; PC ages are "
            "computed here. The two clocks are never subtracted from each other.",
            "A board section of certainty unknown carries no data, so a stale reading "
            "cannot be mistaken for a live one.",
        ],
    }


def _pc_section(runtime: Optional[dict], now: float, path: Optional[str]) -> dict:
    if runtime is None:
        return {
            "certainty": "unknown",
            "source": path or "",
            "age_s": None,
            "reason": "the vision loop has not published its runtime document",
            "process": {}, "input": {}, "analysis": {},
        }
    age = _age(now, runtime.get("published_at"))
    stale = age is None or age > RUNTIME_STALE_S
    section = {
        "certainty": "unknown" if stale else "observed",
        "source": path or "",
        "age_s": age,
        "reason": (f"the runtime document is {age:.0f}s old" if stale else ""),
        "process": runtime.get("process") or {},
        "input": runtime.get("input") or {},
        "analysis": runtime.get("analysis") or {},
    }
    if stale:
        # Keep the numbers but mark them: unlike the board section these are our own files,
        # and a reader benefits from seeing what the last value was. The certainty is what
        # stops them being read as current.
        section["stale_data"] = True
    return section


def _perception_section(state: Optional[dict], now: float) -> dict:
    """Bay states, as published. Not a second opinion - the same numbers, summarised."""
    if state is None:
        return {
            "certainty": "unknown",
            "source": "",
            "age_s": None,
            "reason": "no state document",
            "counts": {}, "all_unknown_reason": "",
        }
    spots = state.get("spots") or {}
    counts = {"EMPTY": 0, "OCCUPIED": 0, "UNKNOWN": 0, "other": 0}
    reason = ""
    for spot in spots.values():
        if not isinstance(spot, dict):
            counts["other"] += 1
            continue
        name = spot.get("state")
        if name in counts:
            counts[name] += 1
        else:
            counts["other"] += 1
        if not reason and name == "UNKNOWN":
            reason = spot.get("reason") or ""
    total = sum(counts.values())
    return {
        "certainty": "observed",
        "source": "out/parking_state.json",
        "age_s": _age(now, state.get("timestamp")),
        "reason": "",
        "counts": counts,
        "total": total,
        # "Every bay unknown" is a distinct outcome, never a footnote: it is the case where
        # everything is working and nothing is being perceived.
        "all_unknown_reason": reason if total and counts["UNKNOWN"] == total else "",
        "vehicle": state.get("vehicle") or {},
    }


def _publish_section(runtime: Optional[dict], state: Optional[dict],
                     map_doc: Optional[dict], route_doc: Optional[dict],
                     now: float) -> dict:
    publish = (runtime or {}).get("publish") or {}
    route_ok = bool(route_doc)
    target = (route_doc or {}).get("target_spot") if route_ok else None
    return {
        "certainty": "observed" if runtime else "unknown",
        "source": "out/parking_state.json + out/runtime_diag.json",
        "age_s": _age(now, (runtime or {}).get("published_at")),
        "reason": publish.get("error") or "",
        "last_state_write_at": (state or {}).get("timestamp"),
        "state_document_age_s": _age(now, (state or {}).get("timestamp")),
        "map_present": bool(map_doc),
        "route_present": route_ok,
        "route_target": target,
        "route_ok": bool((route_doc or {}).get("ok")) if route_ok else None,
        "write_ok": publish.get("ok"),
        "write_failures": publish.get("write_failures", 0),
    }


def _events_section(events, now: float) -> dict:
    if events is None:
        return {"certainty": "unknown", "source": "", "age_s": None,
                "reason": "no event log", "recent": [], "state": {}}
    return {
        "certainty": "observed",
        "source": getattr(events, "path", "") or "",
        "reason": "",
        "state": events.state(),
        "recent": events.events(20),
        "count": len(events),
    }
