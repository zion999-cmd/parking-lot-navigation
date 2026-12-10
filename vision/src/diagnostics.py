"""GET /api/diag, and the reasoning behind it.

The rule from P0015: never compress the system into one global "online" boolean. The
failures this sandbox actually has are not variations of one failure -

    frames arriving but the camera wedged        (input stalls, publish continues)
    analysis fine but every bay UNKNOWN          (publish is healthy, the answer is empty)
    everything fine but the strip cannot fetch   (the fault is on the board's side)
    board offline                                (nothing on the board side is knowable)

- and a boolean makes all four look the same. So this document is a set of sections, each
carrying its own source, its own age, its own reason, and its own certainty.

Rules the code enforces rather than documents:

1. **An age is computed where the observation was made.** For the board, the board computes
   its own monotonic ages and this module passes them through. For PC files, the age is
   `now - published_at` on the PC clock. The two clocks are never subtracted from each other
   - an ESP32 wall clock and a PC timestamp have no agreed offset, so their difference is not
   an age, it is a number that looks like one.

2. **A cached board reading is never presented as live.** When the board cannot be reached
   the board section becomes unknown and says when it last answered. It does not keep
   showing the last good values: that is the most convincing kind of wrong.

3. **The address is resolved per request, not once.** The board's IP comes from DHCP and from
   whatever network the sandbox is on; caching it at startup means the console keeps asking
   an address nobody is listening on, and - worse - a board that returns on a different
   address inherits the old one's readings. The host is re-resolved from run/camera.txt every
   time the budget allows, and an address change discards the cache.

4. **Only the board's own contract counts as a board reading.** Any HTTP 200 with a JSON body
   is not a diagnosis. The document must carry the expected schema and the sections this
   module reads; anything else is reported as invalid rather than passed through, because a
   captive portal or a wrong host answering 200 would otherwise look like a healthy board.

5. **One failing section must not take the others down.** Each is built behind its own guard;
   a broken timestamp or a wrong field type becomes that section's problem, not the page's.

Six certainty values are used, because there are six different things to say:

    observed      read this time, or a counter maintained by the observer
    inferred      worked out from another reading
    unknown       not read at all
    stale         read, but too old to call current
    historical    read some time ago, kept for context, explicitly not current
    invalid       something answered but not with the contract we asked for
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
import urllib.error
import urllib.request
from typing import Callable, Optional

SCHEMA = "p0015.diag/1"
BOARD_SCHEMA = "p0015.diag/1"

# Freshness thresholds. These are about *reading the documents*, not about the perception
# rules: the bay states keep whatever policy main.py applies.
RUNTIME_STALE_S = 5.0          # runtime_diag.json older than this is not current
STATE_STALE_S = 5.0            # parking_state.json older than this is not current
BOARD_BUDGET_S = 1.0           # at most one board request per second, success or failure
BOARD_COLLECT_S = 0.5          # background beat; the budget above still governs requests
BOARD_DATA_STALE_S = 3.0       # an answer older than this is no longer called current

# The keys this module actually reads out of the board's document. A response missing any of
# them is not a board diagnosis, whatever else it may be.
BOARD_REQUIRED = ("identity", "server", "beacon", "camera", "led", "gate", "rfid", "mag")


class ContractError(ValueError):
    """The thing we were given answers HTTP 200 but is not the document we asked for."""


def _monotonic() -> float:
    """The clock to budget with.

    `time.monotonic()` cannot go backwards and is unaffected by the user or by NTP moving the
    wall clock, which matters here: the budget is a rate limit, and a rate limit that can be
    reset by a clock jump is not one. Ages of files still use wall time, because the
    timestamps in them are wall time.
    """
    return time.monotonic()


def validate_board_document(document) -> dict:
    """Accept only the board's own contract. Raises ContractError otherwise."""
    if not isinstance(document, dict):
        raise ContractError(f"expected a JSON object, got {type(document).__name__}")
    schema = document.get("schema")
    if schema != BOARD_SCHEMA:
        raise ContractError(f"schema is {schema!r}, expected {BOARD_SCHEMA!r}")
    missing = [key for key in BOARD_REQUIRED if key not in document]
    if missing:
        raise ContractError(f"missing section(s): {', '.join(missing)}")
    if document.get("source") != "board":
        raise ContractError(f"source is {document.get('source')!r}, expected 'board'")
    for key in BOARD_REQUIRED:
        if not isinstance(document[key], dict):
            raise ContractError(f"{key} is {type(document[key]).__name__}, expected an object")
    return document


class BoardPoller:
    """Asks the board for /api/diag, on a budget, and remembers how that went.

    Single-flight and shared: pages can be left open, and the camera behind this has one
    frame queue, so a diagnostics page must not become load. Concurrency is handled by
    holding the lock across the request - a second caller waits for the first answer and
    reuses it rather than starting its own request - which is the only way "at most once per
    second" survives being asked by two phones at the same moment.

    The budget covers failures too. Retrying a failure immediately is how a poller turns a
    dead board into a request storm; a failed request starts the same one-second clock as a
    successful one.
    """

    def __init__(self, host: str = "", timeout: float = 2.0,
                 resolve: Optional[Callable[[], str]] = None,
                 observer: Optional[Callable[[dict], None]] = None,
                 resolutions: Optional[Callable[[], object]] = None):
        """`resolutions` returns a device_registry.Resolution; preferred over `resolve`.

        A bare host string cannot say "these observations are about a different device now",
        which is the question the cache has to answer. With a Resolution the poller keys its
        cache on the identity and the address generation, so a board that is replaced at the
        same address does not inherit the old one's readings.
        """
        self._host = (host or "").rstrip("/")
        self.timeout = timeout
        self._resolve = resolve
        self._resolutions = resolutions
        self._signature = None             # (device_id, host, generation, state, bound, admitted)
        self._expected_device_id = ""      # who the response must claim to be
        self.late_responses = 0            # answers discarded because the target moved in flight
        self.refused_reason = ""
        self._observer = observer          # told about every attempt, for the event log
        self._lock = threading.Lock()
        self._document: Optional[dict] = None
        self._requested_host = ""          # the host the cached document came from
        self._fetched_at = 0.0             # wall clock, for the reported age
        self._last_attempt = 0.0           # monotonic, for the budget
        self._failed_at = 0.0
        self._error = ""
        self._invalid = ""
        self._requests = 0
        self._budget_skips = 0
        self.address_changes = 0
        self._stop = threading.Event()
        self._task: Optional[threading.Thread] = None

    # -- address lifecycle --------------------------------------------------

    def resolution(self):
        """The current device resolution, or None when nothing else can provide one."""
        if self._resolutions is None:
            return None
        try:
            return self._resolutions()
        except Exception as exc:                          # noqa: BLE001 - resolution must not kill a poll
            self.refused_reason = f"resolution failed: {type(exc).__name__}: {exc}"
            return None

    @property
    def host(self) -> str:
        """The address in use. Re-resolved on every read."""
        if self._resolutions is not None:
            resolution = self.resolution()
            if resolution is None:
                return ""
            self._expected_device_id = resolution.device_id
            signature = resolution.signature()
            if self._signature is not None and signature != self._signature:
                # Identity, address or generation changed: the cached document belongs to the
                # previous situation and must not be presented as this one's.
                self._document = None
                self._requested_host = ""
                self.address_changes += 1
            self._signature = signature
            if not resolution.allows_probe:
                # Ambiguous, unknown or unbound: do not keep talking to an address we cannot
                # vouch for, and do not keep showing what it said.
                self._document = None
                self._requested_host = ""
                self.refused_reason = resolution.reason or resolution.state
                return ""
            return resolution.url or ""
        if self._resolve is not None:
            # A bare host resolver carries no identity, so there is nothing to check the
            # response against. Clear any expectation left over from a previous mode.
            self._expected_device_id = ""
            try:
                fresh = (self._resolve() or "").rstrip("/")
            except Exception:                        # noqa: BLE001 - discovery must not raise here
                fresh = ""
            if fresh and fresh != self._host:
                if self._host:
                    self.address_changes += 1
                    # A different board is a different set of observations: the old readings
                    # describe a device that is no longer the one being asked.
                    self._document = None
                    self._requested_host = ""
                self._host = fresh
        return self._host

    # -- background collection ---------------------------------------------

    def start(self, period: float = BOARD_COLLECT_S) -> None:
        """Poll the board on our own beat, with or without any client.

        The first version fetched only when an HTTP request arrived, which meant the history
        only existed for as long as somebody was looking: an outage at 2 a.m. left no trace,
        and opening the page afterwards showed a system that had never had one. Events are
        supposed to survive the browser being closed, so the collector has to be part of the
        service lifetime, not of a request.
        """
        if self._task is not None and self._task.is_alive():
            return
        self._stop.clear()
        self._task = threading.Thread(target=self._collect, args=(period,),
                                      name="board-collector", daemon=True)
        self._task.start()

    def stop(self, timeout: float = 3.0) -> None:
        """Stop the collector and wait for it. Safe to call more than once."""
        self._stop.set()
        task = self._task
        self._task = None
        if task is not None and task.is_alive():
            task.join(timeout=timeout)

    @property
    def running(self) -> bool:
        return self._task is not None and self._task.is_alive()

    def _collect(self, period: float) -> None:
        while not self._stop.wait(0):
            self.snapshot()                 # budgeted; failures included
            if self._stop.wait(max(period, 0.05)):
                return

    def peek(self, now: Optional[float] = None) -> dict:
        """Describe the current cache without asking the board.

        This is what a reader gets. It must never add a request: the collector owns the
        budget, and a page left open on a phone must not be able to spend it.
        """
        now = now if now is not None else time.time()
        with self._lock:
            # Resolved *inside* the lock. The host property drops the cache when the address
            # moves, so reading it outside meant peek() could mutate the cache - and could
            # interleave with a fetch to produce a document attributed to the wrong device.
            host = self.host
            if not host:
                return self._unknown("no board address is known")
            if self._document is not None and self._requested_host != host:
                # The address moved while we were holding readings from the old device.
                self._document = None
                self._requested_host = ""
            if (self._document is None and not self.running
                    and self._last_attempt == 0.0):
                # No collector, never tried, and nothing cached: say so, rather than pretending
                # the silence is a healthy board that happens to have no data.
                return self._unknown("the background collector has not run yet")
            return self._describe(now)

    def set_host(self, host: str) -> None:
        """Change the address. Same lock as the cache: an address change and a fetch must not
        interleave, or one device's document ends up filed under the other's address."""
        host = (host or "").rstrip("/")
        with self._lock:
            if host != self._host:
                self._document = None
                self._requested_host = ""
                self._host = host

    # -- the request --------------------------------------------------------

    def snapshot(self, now: Optional[float] = None) -> dict:
        """Ask the board if the budget allows. Never raises; every outcome is a state."""
        now = now if now is not None else time.time()

        with self._lock:                             # single flight: the second caller waits
            # Resolved inside the lock: an address change must not land in the middle of a
            # fetch, or a document from the old device gets stored as the new one's reading.
            host = self.host
            if not host:
                return self._unknown("no board address is known")

            if self._document is not None and self._requested_host == host:
                age = now - self._fetched_at
                if age < BOARD_BUDGET_S:
                    return self._describe(now)
            elif self._document is not None and self._requested_host != host:
                self._document = None
                self._requested_host = ""

            if _monotonic() - self._last_attempt < BOARD_BUDGET_S:
                # Budget spent. Answer with what we have - which is the previous state, and
                # after a failure that is "unknown", not the last good reading.
                self._budget_skips += 1
                return self._describe(now)

            self._fetch(host, now)
            return self._describe(now)

    def _fetch(self, host: str, now: float) -> None:
        self._requests += 1
        # What we believed when the request left. The answer is judged against the state *at
        # acceptance* as well, because the target can change while the request is in flight.
        signature_before = self._signature
        self._last_attempt = _monotonic()
        url = f"{host}/api/diag"
        error = ""
        invalid = ""
        document = None
        try:
            with urllib.request.urlopen(url, timeout=self.timeout) as response:
                body = response.read(65536)
            document = validate_board_document(json.loads(body.decode("utf-8")))
        except ContractError as exc:
            invalid = str(exc)
        except json.JSONDecodeError as exc:
            invalid = f"not JSON: {exc}"
        except (urllib.error.URLError, urllib.error.HTTPError, OSError) as exc:
            error = f"{type(exc).__name__}: {exc}"
        except ValueError as exc:                    # decode errors, oversized, etc.
            invalid = f"{type(exc).__name__}: {exc}"

        if document is not None:
            # Whose document is this? A response that names a different device_id than the one
            # we resolved must not be adopted: the address may be reachable and answering, but
            # answering *as somebody else*.
            expected = getattr(self, "_expected_device_id", "")
            actual = ""
            identity = document.get("identity")
            if isinstance(identity, dict):
                actual = identity.get("device_id") or ""
            changed = ""
            if self._resolutions is not None:
                current = self.resolution()
                if current is None:
                    changed = "the target is no longer resolvable"
                elif not current.allows_probe:
                    changed = f"the target is no longer admitted ({current.state})"
                elif self._signature is not None and current.signature() != signature_before:
                    changed = "the target changed while the response was in flight"
            if changed:
                self.late_responses += 1
                self._document = None
                self._requested_host = ""
                self._failed_at = now
                self._error = f"{host}: {changed}"
                self._observe(host, None, self._error, "")
                return
            if expected and actual != expected:
                # This covers both "answers as somebody else" and "answers with no identity at
                # all". A response that cannot name the device cannot be adopted as that device's
                # current observation - being reachable is not being the board we are bound to.
                self._document = None
                self._requested_host = ""
                self._signature = None
                self._invalid = ""
                self._failed_at = now
                self._error = (f"{host} answers as {actual or 'no device_id'}, "
                               f"not the expected {expected}")
                self._observe(host, None, self._error, "")
                return
            self._document = document
            self._requested_host = host
            self._fetched_at = now
            self._error = ""
            self._invalid = ""
        else:
            # Nothing is kept: an unknown board carries no data at all.
            self._document = None
            self._requested_host = ""
            self._failed_at = now
            self._error = error
            self._invalid = invalid

        self._observe(host, document, error, invalid)

    def _observe(self, host, document, error: str, invalid: str) -> None:
        if self._observer is not None:
            try:
                self._observer(self._observation(host, document, error, invalid))
            except Exception:                        # noqa: BLE001 - observation must not break a read
                pass

    def _observation(self, host: str, document, error: str, invalid: str) -> dict:
        """What was just learned, in the shape the event log wants.

        Reads the *current* firmware contract. The first version read `led.last_fetch`, a
        field the LED section no longer has - it was replaced by a per-stage pipeline when
        the fetch and the parse were separated - so every observation carried None and no
        LED event was ever recorded. A consumer that reads a field nobody writes is silent,
        which looks exactly like "nothing ever goes wrong".
        """
        if document is None:
            # Nothing was observed, so nothing may be reported. An absent observation must
            # not become "recovered".
            return {"host": host, "ok": False, "error": error, "invalid": invalid,
                    "led_fetch": None, "led_mode": None, "led_route": None,
                    "beacon": None, "server_host": None, "document": None}

        led = document.get("led") or {}
        pipeline = led.get("pipeline") or {}
        route = led.get("route") or {}
        beacon = document.get("beacon") or {}
        server = document.get("server") or {}

        # The stages, in order. "ok" must be *established*, not assumed: the first version
        # started from "ok" and broke out of the loop on "not-reached", so a pipeline that
        # had not run yet - every stage absent - fell out with fetch still "ok", and the
        # event log recorded a recovery that never happened.
        #
        # Three answers are possible per stage and they are not interchangeable:
        #   "ok"          reached and succeeded
        #   "failed"      reached and failed           -> the fault is this stage
        #   "not-reached" an earlier stage answered    -> say nothing about it
        # and a missing stage means the board did not tell us, which is also nothing to
        # report: no evidence is not evidence of success.
        stages = ("http", "json", "spots", "fresh")
        values = [pipeline.get(stage) for stage in stages]
        if "failed" in values:
            fetch = stages[values.index("failed")]
        elif all(value == "ok" for value in values):
            fetch = "ok"                      # every necessary stage succeeded
        else:
            # Missing, unknown, or never reached: the document does not establish that the
            # LED is working, so no event may claim it is.
            fetch = "unknown"

        route_state = "not-fetched"
        if route.get("http") == "ok" and route.get("parsed") == "ok":
            route_state = "ok"
        elif route.get("http") == "failed" or route.get("parsed") == "failed":
            route_state = "failed"

        # "Heard" means the board is actually using a beacon-supplied address, not merely
        # that it has ever seen a packet. A count of 400 with a stale packet and a fallback
        # to the compiled-in address is not "the beacon is working".
        source = server.get("source")
        beacon_state = "fallback" if source == "config" else (
            "heard" if source == "beacon" else "silent")

        return {
            "host": host,
            "ok": True,
            "error": "",
            "invalid": "",
            "led_fetch": fetch,
            "led_mode": led.get("mode"),
            "led_route": route_state,
            "beacon": beacon_state,
            "beacon_count": beacon.get("count"),
            "server_host": server.get("host") or "",
            "document": document,     # for the reader states, which are reported as-is
        }

    def _describe(self, now: float) -> dict:
        if self._document is None:
            last_answer = round(now - self._fetched_at, 1) if self._fetched_at else None
            failing_for = round(now - self._failed_at, 1) if self._failed_at else None
            if self._invalid:
                return {
                    "certainty": "invalid",
                    "source": f"{self._host}/api/diag",
                    "age_s": last_answer,
                    "reason": f"answered, but not with the diagnostic contract: {self._invalid}",
                }
            reason = self._error or "the board has never answered"
            if failing_for is not None and failing_for >= 1.0:
                reason = f"{reason} (failing for {failing_for:.0f}s)"
            return self._unknown(reason, last_answer)

        age = now - self._fetched_at
        if age > BOARD_DATA_STALE_S:
            # Read, but not recently enough to call current. Keeping it visible as stale is
            # deliberate - unlike a failure, nothing contradicts these numbers; they are just
            # old, and saying so is more useful than discarding them.
            return {
                "certainty": "stale",
                "source": f"{self._requested_host}/api/diag",
                "age_s": round(age, 1),
                "reason": f"last answer is {age:.1f}s old",
                "data": self._document,
            }
        return {
            "certainty": "observed",
            "source": f"{self._requested_host}/api/diag",
            "age_s": round(age, 1),
            "reason": "",
            "data": self._document,
        }

    def _unknown(self, reason: str, age: Optional[float] = None) -> dict:
        return {
            "certainty": "unknown",
            "source": f"{self._host}/api/diag" if self._host else "",
            "age_s": age,
            "reason": reason,
            # No "data": an unknown section carries no numbers, so nothing can be read out of
            # a stale snapshot by accident.
        }

    @property
    def requests(self) -> int:
        return self._requests

    @property
    def budget_skips(self) -> int:
        return self._budget_skips


# ---------------------------------------------------------------------------
# PC-side sections
# ---------------------------------------------------------------------------

def _read_json(path: Optional[str]) -> tuple:
    """(document, error). Never raises: a broken file is a fact about the file."""
    if not path:
        return None, "no path"
    try:
        with open(path, encoding="utf-8") as handle:
            document = json.load(handle)
    except FileNotFoundError:
        return None, "not written yet"
    except (OSError, ValueError) as exc:
        return None, f"{type(exc).__name__}: {exc}"
    if not isinstance(document, dict):
        return None, f"expected an object, got {type(document).__name__}"
    return document, ""


def _age(now: float, stamp) -> Optional[float]:
    """Age of a wall-clock timestamp, or None when there is not a usable one.

    None and 0 are different answers and the page renders them differently: None means "no
    usable timestamp" (missing, zero, wrong type, in the future), 0 means "just now". A future
    timestamp is not a negative age; it is a clock or a document that cannot be trusted, so
    it is reported as unusable rather than as -12 seconds.
    """
    if stamp is None or isinstance(stamp, bool):
        return None
    try:
        value = float(stamp)
    except (TypeError, ValueError):
        return None
    # NaN and the infinities are floats, so `value <= 0` does not catch them: NaN compares
    # false against everything and inf is greater than 0, which made `now - inf` an age of
    # minus infinity and `now - nan` a NaN that JSON would happily emit as `NaN`. Both then
    # read as "valid" to anything that does not check. A timestamp must be finite to be used.
    if not math.isfinite(value):
        return None
    if value <= 0:
        return None
    age = now - value
    if age < -1.0:                       # more than a second in the future: not a usable age
        return None
    return round(max(age, 0.0), 2)


def build(runtime_path: Optional[str], state_path: Optional[str],
          map_path: Optional[str], route_path: Optional[str],
          board: BoardPoller, events=None,
          now: Optional[float] = None) -> dict:
    """Assemble the whole diagnostic document. One broken section stays one broken section."""
    now = now if now is not None else time.time()

    errors = {}
    sections = {}

    def safe(name, builder):
        try:
            sections[name] = builder()
        except Exception as exc:                     # noqa: BLE001 - isolation is the point
            errors[name] = f"{type(exc).__name__}: {exc}"
            sections[name] = {
                "certainty": "unknown",
                "source": "",
                "age_s": None,
                "reason": f"this section failed while being built: {errors[name]}",
            }

    runtime, runtime_error = _read_json(runtime_path)
    state, state_error = _read_json(state_path)
    map_doc, _map_error = _read_json(map_path)
    route_doc, _route_error = _read_json(route_path)

    safe("pc", lambda: _pc_section(runtime, runtime_error, now, runtime_path))
    safe("perception", lambda: _perception_section(state, state_error, now))
    safe("publish", lambda: _publish_section(runtime, state, map_doc, route_doc, now))
    # peek, not snapshot: the collector owns the budget, and building a document is a
    # read of the cache. A page refresh must not add a request to the board.
    safe("board", lambda: board.peek(now))
    safe("events", lambda: _events_section(events, now))
    safe("address", lambda: _address_section(now))

    document = {
        "schema": SCHEMA,
        "generated_at": int(now),
        "sections": sections,
        "notes": [
            "Each section carries its own source, age and certainty; there is deliberately "
            "no combined ok/failed field.",
            "Board ages are computed on the board from its own monotonic clock; PC ages are "
            "computed here. The two clocks are never subtracted from each other.",
            "An unknown or invalid board section carries no data, so a stale reading cannot "
            "be mistaken for a live one.",
            "stale means read but too old to call current; historical means kept for context "
            "and explicitly not evidence about now.",
        ],
    }
    if errors:
        document["section_errors"] = errors
    return document


def _pc_section(runtime: Optional[dict], error: str, now: float,
                path: Optional[str]) -> dict:
    if runtime is None:
        return {
            "certainty": "unknown",
            "source": path or "",
            "age_s": None,
            "reason": f"the vision loop has not published its runtime document ({error})",
            "process": {}, "input": {}, "analysis": {}, "publish_detail": {},
        }
    age = _age(now, runtime.get("published_at"))
    stale = age is None or age > RUNTIME_STALE_S
    section = {
        "certainty": "stale" if stale else "observed",
        "source": path or "",
        "age_s": age,
        "reason": (f"the runtime document is {'of unknown age' if age is None else f'{age:.0f}s old'}"
                   if stale else ""),
        "process": runtime.get("process") or {},
        "input": runtime.get("input") or {},
        "analysis": runtime.get("analysis") or {},
        "publish_detail": runtime.get("publish") or {},
    }
    if stale:
        # Keep the numbers but mark them: a reader benefits from seeing what the last value
        # was, and the certainty is what stops them being read as current.
        section["historical"] = True
    return section


def _perception_section(state: Optional[dict], error: str, now: float) -> dict:
    """Bay states, as published. Not a second opinion - the same numbers, summarised."""
    if state is None:
        return {
            "certainty": "unknown",
            "source": "",
            "age_s": None,
            "reason": f"no usable state document ({error})",
            "counts": {}, "all_unknown_reason": "", "historical": False,
        }
    spots = state.get("spots")
    if not isinstance(spots, dict):
        return {
            "certainty": "invalid",
            "source": "out/parking_state.json",
            "age_s": _age(now, state.get("timestamp")),
            "reason": f"the state document has no usable 'spots' object "
                      f"({type(spots).__name__})",
            "counts": {}, "all_unknown_reason": "", "historical": False,
        }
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
            candidate = spot.get("reason")
            if isinstance(candidate, str):
                reason = candidate
    total = sum(counts.values())
    age = _age(now, state.get("timestamp"))
    stale = age is None or age > STATE_STALE_S
    return {
        # Read, but maybe old. `historical` says which, and the chains ignore historical.
        "certainty": "stale" if stale else "observed",
        "source": "out/parking_state.json",
        "age_s": age,
        "reason": (f"the state document is {'of unknown age' if age is None else f'{age:.0f}s old'}"
                   if stale else ""),
        "counts": counts,
        "total": total,
        "historical": bool(stale),
        # "Every bay unknown" is a distinct outcome, never a footnote: it is the case where
        # everything is working and nothing is being perceived.
        "all_unknown_reason": reason if total and counts["UNKNOWN"] == total else "",
        "vehicle": state.get("vehicle") if isinstance(state.get("vehicle"), dict) else {},
    }


def _publish_section(runtime: Optional[dict], state: Optional[dict],
                     map_doc: Optional[dict], route_doc: Optional[dict],
                     now: float) -> dict:
    detail = (runtime or {}).get("publish") if isinstance((runtime or {}).get("publish"), dict) else {}
    diag_detail = ((runtime or {}).get("diagnostics_write")
                   if isinstance((runtime or {}).get("diagnostics_write"), dict) else {})
    route_ok = bool(route_doc)
    target = (route_doc or {}).get("target_spot") if route_ok else None
    state_age = _age(now, (state or {}).get("timestamp")) if state else None
    runtime_age = _age(now, (runtime or {}).get("published_at")) if runtime else None
    runtime_stale = runtime_age is None or runtime_age > RUNTIME_STALE_S

    # A stale runtime document cannot tell us that publishing is healthy *now*. Its last
    # verdict is kept as history and the section says so, rather than reporting "ok" from a
    # file nobody has updated for a minute.
    write_ok = detail.get("ok")
    if runtime_stale:
        certainty = "stale"
        write_ok = None if write_ok is not None else write_ok
    else:
        certainty = "observed"
    return {
        "certainty": certainty,
        "source": "out/parking_state.json + out/runtime_diag.json",
        "age_s": runtime_age,
        "reason": detail.get("error") if detail.get("error") else
                  (f"the runtime document is {'of unknown age' if runtime_age is None else f'{runtime_age:.0f}s old'}"
                   if runtime_stale else ""),
        "last_state_write_at": (state or {}).get("timestamp"),
        "state_document_age_s": state_age,
        "state_document_current": bool(state_age is not None and state_age <= STATE_STALE_S),
        "map_present": bool(map_doc),
        "route_present": route_ok,
        "route_target": target,
        "route_ok": bool((route_doc or {}).get("ok")) if route_ok else None,
        # Two write paths, two answers. The diagnostic file being writable says nothing
        # about whether the business document is being written.
        "write_ok": write_ok,
        "write_failures": detail.get("failures", 0),
        "write_last_success_age_s": detail.get("last_success_age_s"),
        "write_ok_historical": detail.get("ok") if runtime_stale else None,
        "diagnostics_write_ok": diag_detail.get("ok"),
        "diagnostics_write_failures": diag_detail.get("failures", 0),
        "diagnostics_write_age_s": diag_detail.get("last_success_age_s"),
        "historical": bool(runtime_stale),
    }


def _address_section(now: float) -> dict:
    """Where the board is, on what evidence, and how sure - the P0016 addition.

    Deliberately small: it reports the record that already exists rather than measuring
    anything itself. A second source of truth here would be the same mistake the audit found
    in the four copy-pasted resolvers.
    """
    import device_registry                                       # noqa: PLC0415 - optional
    resolution = device_registry.Resolver().resolve(now)
    registry = device_registry.Registry()
    devices = []
    for device in registry.devices().values():
        if not isinstance(device, dict):
            continue
        devices.append({
            "device_id": device.get("device_id"),
            "host": device.get("host"),
            "source": device.get("source"),
            "state": registry.state_of(device, now),
            "generation": device.get("generation"),
            "firmware": device.get("firmware"),
            "proto": device.get("proto"),
            "last_seen_age_s": _age(now, device.get("last_seen")),
            "verified_age_s": _age(now, device.get("verified_at")),
        })
    return {
        "certainty": "observed" if resolution.host else "unknown",
        "source": resolution.source,
        "age_s": None,
        "reason": resolution.reason,
        "current": {
            "host": resolution.host,
            "source": resolution.source,
            "state": resolution.state,
            "device_id": resolution.device_id,
            "usable": resolution.usable,
            # "usable" answers "may we talk to it"; this answers "may its data be shown as ours".
            # Both are reported because they differ exactly when it matters: a verified device
            # nobody bound is fine to poll and wrong to present.
            "business": resolution.allows_business_data,
            "verified": resolution.verified,
        },
        "devices": devices,
        "ambiguous": len(registry.ambiguity(now)) > 1,
        "registry_path": registry.path,
        "stale_after_s": device_registry.STALE_AFTER_S,
    }


def _events_section(events, now: float) -> dict:
    if events is None:
        return {"certainty": "unknown", "source": "", "age_s": None,
                "reason": "no event log", "recent": [], "state": {}, "count": 0}
    state = events.state()
    recent = events.events(20)
    return {
        "certainty": "observed",
        "source": getattr(events, "path", "") or "",
        "age_s": _age(now, getattr(events, "generated_at", None)),
        "reason": "",
        "state": state,
        "recent": recent,
        "count": len(events),
        "sources": getattr(events, "source_counts", lambda: {})(),
    }
