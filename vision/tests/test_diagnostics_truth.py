"""P0015 review: the producer-level tests for what the diagnostics claim.

The review's objection to the first round was fair: the tests built the documents they then
checked, so they proved the formatter worked and nothing about whether the *producers* told
the truth. These drive the real producers through the real failure sequences:

    camera.py       connection lifecycle, first-connect failure, never-a-frame, stall, recovery
    main.py         new frame vs cached frame, and that analysis time does not advance on a
                    cached pass
    runtime_diag    the document that results, including the "never happened" cases
    events          transitions, persistence, one-writer-per-file, reader re-reads
    diagnostics     the budget, the address lifecycle, contract validation, freshness
    serve           the real HTTP endpoint, including concurrent clients

Every defect named in the review has at least one test here that would have failed before the
fix; where that is not obvious the test says which behaviour it pins.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

import camera                                                    # noqa: E402
import diagnostics                                               # noqa: E402
import events as events_module                                  # noqa: E402
import runtime_diag                                              # noqa: E402
import serve                                                     # noqa: E402

# A real, decodable JPEG. Hand-built JPEG headers are not, and the reader counts a frame
# only when imdecode succeeds - which is the distinction under test.
_REFERENCE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          "data", "reference", "reference.jpg")
if os.path.exists(_REFERENCE):
    with open(_REFERENCE, "rb") as _handle:
        JPEG = _handle.read()
else:                                                    # pragma: no cover
    import numpy as _np
    _ok, _buf = __import__("cv2").imencode(".jpg", _np.zeros((16, 16, 3), _np.uint8))
    JPEG = bytes(_buf)


# ---------------------------------------------------------------------------
# a controllable MJPEG source
# ---------------------------------------------------------------------------

class Source:
    """A local MJPEG server that can deliver a frame, stop delivering, or refuse to open.

    `frames` counts what it has handed out, so a test can tell "the reader got a frame" from
    "the reader is waiting" without guessing.
    """

    def __init__(self, port: int = 0):
        self.deliver = True
        self.accept = True
        self.frames_sent = 0
        self._server = socket.socket()
        self._server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._server.bind(("127.0.0.1", port))
        self._server.listen(4)
        self.port = self._server.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while True:
            try:
                conn, _ = self._server.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        try:
            conn.recv(4096)
            if not self.accept:
                conn.close()
                return
            conn.sendall(b"HTTP/1.0 200 OK\r\n"
                         b"Content-Type: multipart/x-mixed-replace; boundary=f\r\n\r\n")
            while True:
                if self.accept and self.deliver:
                    conn.sendall(b"--f\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n"
                                 % len(JPEG))
                    conn.sendall(JPEG)
                    conn.sendall(b"\r\n")
                    self.frames_sent += 1
                time.sleep(0.02)
        except OSError:
            pass

    def close(self):
        try:
            self._server.close()
        except OSError:
            pass


@contextmanager
def stream():
    source = Source()
    try:
        yield source
    finally:
        source.close()


# ---------------------------------------------------------------------------
# 1. camera.py: the connection lifecycle is observed, not inferred
# ---------------------------------------------------------------------------

def test_camera_reports_connected_before_any_frame():
    """The defect: `connected` was inferred from last_frame_at > 0."""
    with stream() as source:
        source.deliver = False                  # connected, but nothing arrives
        cam = camera.MjpegHttpReader(f"http://127.0.0.1:{source.port}/stream", timeout=2.0)
        try:
            time.sleep(0.4)
            assert cam.stats.connected is True, "the socket is open"
            assert cam.stats.frames == 0, "and no frame has arrived"
            assert cam.stats.age_of_last_frame() is None, "never had a frame: age is not 0"
            assert cam.stats.first_frame_at == 0
        finally:
            cam.close()


def test_camera_reports_a_first_connect_failure_and_never_a_frame():
    """Nothing listens: the constructor raises, and a stats object still reads honestly."""
    port = 1
    with pytest.raises(camera.CameraError):
        camera.MjpegHttpReader(f"http://127.0.0.1:{port}/stream", timeout=0.5)
    stats = camera.StreamStats()
    assert stats.connected is False
    assert stats.connect_attempts == 0
    assert stats.last_reconnect_ok is None, "no attempt yet is not 'a failed attempt'"
    assert stats.age_of_last_frame() is None


def test_camera_counts_a_reconnect_that_succeeds_and_one_that_fails():
    """`reconnects` counts attempts; a success and a failure must be distinguishable."""
    with stream() as source:
        cam = camera.MjpegHttpReader(f"http://127.0.0.1:{source.port}/stream", timeout=2.0,
                                 reconnect_delay=0.05)
        try:
            time.sleep(0.3)
            assert cam.read() is not None or cam.stats.frames > 0

            # Break the connection: the reader will try to reconnect and fail while the
            # server is refusing.
            source.accept = False
            cam._close("test: forced")
            deadline = time.time() + 3.0
            while time.time() < deadline and cam.stats.reconnect_failures == 0:
                time.sleep(0.05)
            assert cam.stats.reconnect_failures >= 1, "a failed attempt is counted"
            assert cam.stats.last_reconnect_ok is False
            assert cam.stats.connected is False
            assert cam.stats.last_disconnect_reason, "and it says why"
        finally:
            cam.close()


def test_camera_distinguishes_a_stall_from_a_disconnection():
    """Connected and stalled is the case that matters; it must not look disconnected."""
    with stream() as source:
        cam = camera.MjpegHttpReader(f"http://127.0.0.1:{source.port}/stream", timeout=2.0)
        try:
            deadline = time.time() + 3.0
            while time.time() < deadline and cam.stats.frames == 0:
                time.sleep(0.02)
            assert cam.stats.frames > 0
            sent = source.frames_sent
            source.deliver = False                     # connected, silent
            time.sleep(0.5)
            assert cam.stats.connected is True
            assert source.frames_sent == sent, "the source really did stop"
            assert cam.stats.age_of_last_frame() is not None
            assert cam.stats.age_of_last_frame() > 0
            cam.read()
        finally:
            cam.close()


def test_camera_recovers_by_observation():
    """After a stall, frames resume and the age drops - observed, not timed."""
    with stream() as source:
        cam = camera.MjpegHttpReader(f"http://127.0.0.1:{source.port}/stream", timeout=2.0)
        try:
            deadline = time.time() + 3.0
            while time.time() < deadline and cam.stats.frames == 0:
                time.sleep(0.02)
            before = cam.stats.frames
            source.deliver = False
            time.sleep(0.4)
            assert cam.stats.age_of_last_frame() > 0.2
            source.deliver = True
            # Generous: the reader may have to time out and reconnect first, and that path is
            # deliberately slow (timeout + reconnect_delay). What matters is that recovery is
            # *observed* - a decoded frame - not that it happens within some tight bound.
            deadline = time.time() + 8.0
            while time.time() < deadline and cam.stats.frames == before:
                time.sleep(0.05)
            assert cam.stats.frames > before, "a frame was decoded again"
            assert cam.stats.age_of_last_frame() < 0.5, "and the age reflects it"
        finally:
            cam.close()


# ---------------------------------------------------------------------------
# 2. runtime_diag + main.py: a cached pass is not an analysis
# ---------------------------------------------------------------------------

class FakeStats:
    def __init__(self, connected=True, frames=10, last_frame_at=None, first_frame_at=None):
        now = time.time()
        self.connected = connected
        self.frames = frames
        self.skipped = 0
        self.decode_failures = 0
        self.reconnects = 3               # non-zero, to prove it is not read as "reconnecting"
        self.reconnect_failures = 1
        self.connect_attempts = 4
        self.last_frame_at = last_frame_at if last_frame_at is not None else now
        self.first_frame_at = first_frame_at if first_frame_at is not None else self.last_frame_at
        self.connected_since = now
        self.last_reconnect_at = now - 30
        self.last_reconnect_ok = True
        self.last_disconnect_reason = "stream ended"
        self.started_at = now - 60

    def fps(self):
        return 27.5


def test_a_cached_pass_does_not_advance_the_analysis_time():
    """The defect: every loop iteration counted as an analysis, so a stalled loop looked busy."""
    diag = runtime_diag.RuntimeDiagnostics(None)
    diag.note_iteration(is_new_frame=True)
    first = diag.last_analyzed_at
    time.sleep(0.02)
    for _ in range(5):
        diag.note_iteration(is_new_frame=False)
    assert diag.last_analyzed_at == first, "a cached pass must not move the analysis time"
    assert diag.iterations == 6
    assert diag.new_frames == 1
    assert diag.cached_frames == 5
    assert diag.analyzed == 1


def test_reconnects_being_non_zero_does_not_mean_reconnecting_now():
    """The defect: `reconnects > 0` was reported as "reconnecting" forever."""
    diag = runtime_diag.RuntimeDiagnostics(None)
    doc = diag.document(FakeStats(connected=True))
    assert doc["input"]["reconnects"] == 3
    assert doc["input"]["connected"] is True
    assert doc["input"]["last_reconnect_ok"] is True, \
        "the current reconnect state is the last attempt's outcome, not the total"


def test_connected_comes_from_the_socket_not_from_having_a_frame():
    diag = runtime_diag.RuntimeDiagnostics(None)
    never = FakeStats(connected=False, frames=0, last_frame_at=0, first_frame_at=0)
    doc = diag.document(never)
    assert doc["input"]["connected"] is False
    assert doc["input"]["last_frame_age_s"] is None, "never had a frame: null, not 0.0"
    assert doc["input"]["first_frame_at"] == 0

    stalled = FakeStats(connected=True, frames=40, last_frame_at=time.time() - 12)
    doc = diag.document(stalled)
    assert doc["input"]["connected"] is True
    assert doc["input"]["last_frame_age_s"] > 10
    assert doc["input"]["receive_fps"] is not None


def test_a_disconnected_camera_with_a_previous_frame_reports_both():
    diag = runtime_diag.RuntimeDiagnostics(None)
    doc = diag.document(FakeStats(connected=False, frames=40,
                                  last_frame_at=time.time() - 5))
    assert doc["input"]["connected"] is False
    assert doc["input"]["last_frame_age_s"] is not None, "there was a frame, so the age is real"
    assert doc["input"]["last_disconnect_reason"] == "stream ended"


def test_the_runtime_document_carries_every_counter_the_review_asked_for():
    diag = runtime_diag.RuntimeDiagnostics(None)
    diag.note_iteration(True)
    diag.note_iteration(False)
    doc = diag.document(FakeStats())
    for key in ("connected", "connected_since", "last_frame_at", "last_frame_age_s",
                "first_frame_at", "frames_received", "frames_skipped", "decode_failures",
                "connect_attempts", "reconnects", "reconnect_failures", "last_reconnect_ok",
                "last_reconnect_age_s", "last_disconnect_reason", "receive_fps"):
        assert key in doc["input"], key
    for key in ("iterations", "new_frames", "cached_frames", "frames_analyzed",
                "last_analyzed_age_s", "last_new_frame_age_s", "analyze_fps", "loop_fps"):
        assert key in doc["analysis"], key


# ---------------------------------------------------------------------------
# 3. BoardPoller: budget, address lifecycle, contract validation
# ---------------------------------------------------------------------------

VALID_BOARD = {
    "schema": "p0015.diag/1", "source": "board",
    "identity": {"firmware": "0.2.87"}, "server": {"host": "10.0.0.5"},
    "beacon": {"count": 3}, "camera": {"fps": 27.0}, "led": {"mode": "business", "last_fetch": "ok"},
    "gate": {"state": "closed"}, "rfid": {"state": "no-tag"}, "mag": {"state": "ok"},
}


class FakeBoard:
    """A board that can answer properly, badly, not at all, or not at all for a while."""

    def __init__(self):
        self.body = json.dumps(VALID_BOARD).encode()
        self.status = 200
        self.refuse = False
        self.requests = 0
        self.host = "127.0.0.1"
        self._server = socket.socket()
        self._server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._server.bind(("127.0.0.1", 0))
        self._server.listen(8)
        self.port = self._server.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self._server.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        try:
            conn.recv(4096)
            self.requests += 1
            if self.refuse:
                conn.close()
                return
            status_line = {200: b"200 OK", 500: b"500 Server Error"}.get(self.status, b"200 OK")
            conn.sendall(b"HTTP/1.0 " + status_line + b"\r\nContent-Type: application/json\r\n"
                         b"Content-Length: %d\r\n\r\n" % len(self.body) + self.body)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def close(self):
        self._server.close()


def test_the_budget_covers_success_and_failure_alike():
    board = FakeBoard()
    try:
        poller = diagnostics.BoardPoller(board.url, timeout=1.0)
        poller.snapshot()
        first = board.requests
        for _ in range(5):
            poller.snapshot()
        assert board.requests == first, "within the budget: no further requests"

        # Now make it fail, and check the failure is budgeted too.
        board.refuse = True
        time.sleep(diagnostics.BOARD_BUDGET_S + 0.05)
        poller.snapshot()
        after_fail = board.requests
        assert poller.snapshot()["certainty"] == "unknown"
        for _ in range(5):
            poller.snapshot()
        assert board.requests == after_fail, "a failure must not be retried immediately"
    finally:
        board.close()


def test_the_budget_uses_monotonic_time(monkeypatch):
    """A wall-clock jump must not open the budget early: it is a rate limit."""
    board = FakeBoard()
    try:
        poller = diagnostics.BoardPoller(board.url, timeout=1.0)
        poller.snapshot()
        first = board.requests
        real = time.time
        monkeypatch.setattr(time, "time", lambda: real() + 3600)
        poller.snapshot()
        assert board.requests == first, "the wall clock moved, the budget did not"
    finally:
        board.close()


def test_the_address_is_resolved_every_time_and_a_change_discards_the_cache():
    """The defect: the host was resolved once, so a moved board was never asked again."""
    board = FakeBoard()
    try:
        hosts = {"current": board.url}
        poller = diagnostics.BoardPoller("", timeout=1.0, resolve=lambda: hosts["current"])
        first = poller.snapshot()
        assert first["certainty"] == "observed"
        assert first["data"]["identity"]["firmware"] == "0.2.87"

        # The board moves: the resolver now returns a different address that is not listening.
        hosts["current"] = "http://127.0.0.1:9"
        time.sleep(diagnostics.BOARD_BUDGET_S + 0.05)
        moved = poller.snapshot()
        assert moved["certainty"] == "unknown", "the new address has no data to inherit"
        assert "data" not in moved, "and it must not carry the old board's readings"
        assert poller.address_changes == 1
    finally:
        board.close()


def test_an_http_200_that_is_not_the_contract_is_rejected():
    """The defect: any JSON object was accepted as a board diagnosis."""
    board = FakeBoard()
    try:
        poller = diagnostics.BoardPoller(board.url, timeout=1.0)
        for body in ({"hello": "world"}, [], {"schema": "p0015.diag/1"},
                     {**VALID_BOARD, "source": "impostor"},
                     {**VALID_BOARD, "led": "not an object"}):
            board.body = json.dumps(body).encode()
            poller._document = None
            poller._fetched_at = 0.0
            poller._last_attempt = 0.0
            got = poller.snapshot()
            assert got["certainty"] == "invalid", (body, got)
            assert "data" not in got
            assert "not with the diagnostic contract" in got["reason"]
        board.body = b"this is not json at all"
        poller._document = None
        poller._last_attempt = 0.0
        got = poller.snapshot()
        assert got["certainty"] == "invalid"
    finally:
        board.close()


def test_a_success_then_a_failure_reports_the_failure_not_the_last_good_values():
    board = FakeBoard()
    try:
        poller = diagnostics.BoardPoller(board.url, timeout=1.0)
        assert poller.snapshot()["certainty"] == "observed"
        board.refuse = True
        time.sleep(diagnostics.BOARD_BUDGET_S + 0.05)
        got = poller.snapshot()
        assert got["certainty"] == "unknown"
        assert "data" not in got
        assert got["age_s"] is None or got["age_s"] >= 0
    finally:
        board.close()


def test_recovery_after_a_failure_is_observed():
    board = FakeBoard()
    try:
        board.refuse = True
        poller = diagnostics.BoardPoller(board.url, timeout=1.0)
        assert poller.snapshot()["certainty"] == "unknown"
        board.refuse = False
        time.sleep(diagnostics.BOARD_BUDGET_S + 0.05)
        got = poller.snapshot()
        assert got["certainty"] == "observed", "one good answer is the recovery"
    finally:
        board.close()


def test_a_stale_answer_is_marked_stale_rather_than_current():
    board = FakeBoard()
    try:
        poller = diagnostics.BoardPoller(board.url, timeout=1.0)
        now = time.time()
        poller._document = dict(VALID_BOARD)
        poller._requested_host = board.url
        poller._fetched_at = now - (diagnostics.BOARD_DATA_STALE_S + 5)
        # Spend the budget so this call cannot refresh: a stale reading is only reachable when
        # a fresh attempt is not allowed. If a fetch were allowed it would either succeed
        # (observed) or fail (unknown, with the data dropped) - never "stale".
        poller._last_attempt = diagnostics._monotonic()
        got = poller.snapshot(now)
        assert got["certainty"] == "stale", "read, but not current"
        assert got["data"] is not None, "and the numbers are still shown, as history"
    finally:
        board.close()


def test_concurrent_callers_share_one_request():
    """Two phones opening the page at once must not double the load on a one-queue camera."""
    board = FakeBoard()
    try:
        poller = diagnostics.BoardPoller(board.url, timeout=1.0)
        results = []
        barrier = threading.Barrier(6)

        def hit():
            barrier.wait()
            results.append(poller.snapshot())

        threads = [threading.Thread(target=hit) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        assert len(results) == 6
        assert all(r["certainty"] == "observed" for r in results)
        assert board.requests == 1, f"six callers, {board.requests} requests"
    finally:
        board.close()


# ---------------------------------------------------------------------------
# 4. Age semantics
# ---------------------------------------------------------------------------

def test_age_is_null_for_every_impossible_timestamp():
    now = 1_700_000_000.0
    for stamp in (None, "", "not a number", 0, -5, now + 3600, True, [], {}):
        assert diagnostics._age(now, stamp) is None, stamp
    assert diagnostics._age(now, now - 2) == 2.0
    assert diagnostics._age(now, now) == 0.0


def test_a_section_that_fails_does_not_take_the_others_down(monkeypatch):
    state = {"timestamp": 1_700_000_000, "spots": "not an object"}
    path = os.path.join("/tmp", "p0015-broken-state.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(state, handle)
    try:
        doc = diagnostics.build(
            runtime_path="/nonexistent", state_path=path, map_path=None, route_path=None,
            board=diagnostics.BoardPoller(""), events=None, now=1_700_000_001)
    finally:
        os.unlink(path)
    assert doc["sections"]["perception"]["certainty"] == "invalid"
    assert "spots" in doc["sections"]["perception"]["reason"]
    for name in ("pc", "publish", "board", "events"):
        assert name in doc["sections"]
        assert doc["sections"][name]["certainty"] in ("observed", "stale", "unknown", "invalid")


def test_a_broken_timestamp_in_the_runtime_document_is_not_a_current_reading(tmp_path):
    runtime = tmp_path / "rt.json"
    runtime.write_text(json.dumps({
        "schema": runtime_diag.SCHEMA,
        "published_at": "yesterday",          # wrong type on purpose
        "input": {"connected": True},
        "analysis": {},
        "publish": {"ok": True},
    }), encoding="utf-8")
    doc = diagnostics.build(runtime_path=str(runtime), state_path=None, map_path=None,
                            route_path=None, board=diagnostics.BoardPoller(""), events=None)
    assert doc["sections"]["pc"]["certainty"] == "stale", "of unknown age is not current"
    assert doc["sections"]["pc"]["age_s"] is None
    assert doc["sections"]["publish"]["write_ok"] is None, \
        "a stale runtime document may not claim publishing is healthy"


def test_a_stale_state_document_is_historical_and_keeps_its_numbers(tmp_path):
    now = time.time()
    state = tmp_path / "s.json"
    state.write_text(json.dumps({
        "timestamp": int(now - 120),
        "spots": {"B1": {"state": "EMPTY"}, "B2": {"state": "OCCUPIED"}},
    }), encoding="utf-8")
    doc = diagnostics.build(runtime_path=None, state_path=str(state), map_path=None,
                            route_path=None, board=diagnostics.BoardPoller(""), events=None,
                            now=now)
    perception = doc["sections"]["perception"]
    assert perception["certainty"] == "stale"
    assert perception["historical"] is True
    assert perception["counts"]["OCCUPIED"] == 1, "the numbers are kept for context"
    assert perception["age_s"] >= 100


def test_a_missing_state_document_is_unknown_not_empty():
    doc = diagnostics.build(runtime_path=None, state_path="/nonexistent/s.json", map_path=None,
                            route_path=None, board=diagnostics.BoardPoller(""), events=None)
    perception = doc["sections"]["perception"]
    assert perception["certainty"] == "unknown"
    assert perception["counts"] == {}, "no counts at all, rather than zeros"


# ---------------------------------------------------------------------------
# 5. Events: transitions, persistence, one writer per file, readers re-read
# ---------------------------------------------------------------------------

def test_events_record_transitions_only_and_are_bounded(tmp_path):
    log = events_module.EventLog(str(tmp_path / "events.json"), limit=5)
    for i in range(20):
        log.note("video", "frames" if i % 2 else "stalled", f"round {i}")
    assert len(log) == 5
    assert log.events(1)[0]["reason"] == "round 19"
    assert log.note("video", "frames" if 19 % 2 else "stalled", "same again") is None


def test_events_survive_a_restart_without_re_announcing(tmp_path):
    path = str(tmp_path / "events.json")
    log = events_module.EventLog(path)
    log.note("video", "stalled", "no frames", now=1000)
    assert log.flush()
    again = events_module.EventLog(path)
    assert len(again) == 1
    assert again.note("video", "stalled", "", now=2000) is None


def test_the_reader_sees_events_written_after_it_started(tmp_path):
    """The defect: serve.py loaded events.json once and answered from that snapshot forever."""
    path = str(tmp_path / "events.json")
    writer = events_module.EventLog(path)
    writer.note("video", "frames", "")
    writer.flush()

    reader = events_module.MergedEvents([path])
    assert reader.last("video") == "frames"

    writer.note("video", "stalled", "no frames for 2.1s")
    writer.flush()
    assert reader.last("video") == "stalled", "a new event must be visible without a restart"
    assert len(reader) == 2


def test_two_owners_merge_without_overwriting_each_other(tmp_path):
    vision = events_module.EventLog(str(tmp_path / "events.json"))
    board = events_module.EventLog(str(tmp_path / "events_board.json"))
    vision.note("video", "stalled", "no frames", now=1000)
    board.note("board_link", "unreachable", "host is down", now=1001)
    vision.flush()
    board.flush()

    merged = events_module.MergedEvents([str(tmp_path / "events.json"),
                                         str(tmp_path / "events_board.json")])
    state = merged.state()
    assert state["video"] == "stalled"
    assert state["board_link"] == "unreachable", "neither owner's events were lost"
    assert len(merged) == 2


def test_the_event_owners_are_documented_and_complete():
    owned = sum((list(sources) for sources in events_module.OWNERS.values()), [])
    assert sorted(owned) == sorted(events_module.WATCHED), \
        "every watched source has exactly one named owner"


def test_an_unwatched_source_is_rejected_loudly():
    log = events_module.EventLog()
    with pytest.raises(KeyError):
        log.note("something_new", "x")


def test_a_write_failure_is_not_raised(tmp_path):
    # A directory as the target: write_json will fail with IsADirectoryError, which is an
    # OSError, which is what the log must swallow rather than propagate into the poll loop.
    target = tmp_path / "events.json"
    target.mkdir()
    log = events_module.EventLog(str(target))
    log.note("video", "stalled", "")
    assert log.flush() is False


# ---------------------------------------------------------------------------
# 6. serve.py over real HTTP
# ---------------------------------------------------------------------------

@contextmanager
def console(tmp_path, board_host=""):
    out = tmp_path / "out"
    out.mkdir(exist_ok=True)
    runtime = out / "runtime_diag.json"
    diag = runtime_diag.RuntimeDiagnostics(str(runtime), "http://cam/stream",
                                          "http://cam/stream", "mjpeg-http")
    diag.note_iteration(True)
    diag.publish(FakeStats(), now=time.time())
    state = out / "parking_state.json"
    state.write_text(json.dumps({
        "timestamp": int(time.time()),
        "spots": {"B1": {"state": "EMPTY"}, "B2": {"state": "OCCUPIED"}},
        "vehicle": {"visible": True},
    }), encoding="utf-8")

    server = serve.serve(0, runtime_path=str(runtime), state_path=str(state),
                         map_path=str(out / "map.json"), route_path=str(out / "route.json"),
                         events_path=str(out / "events.json"),
                         board_events_path=str(out / "events_board.json"))
    if board_host:
        # Mirror what _diag_sources() builds, including the observer: the recording path is
        # the thing under test, so the poller must be the one that reports to it.
        recorder = events_module.EventLog(str(out / "events_board.json"))
        server.diag_sources = {
            "board": diagnostics.BoardPoller(board_host, timeout=0.6,
                                             resolve=lambda: board_host,
                                             observer=lambda obs: serve.observe_board(server, obs)),
            "events": events_module.MergedEvents([str(out / "events.json"),
                                                  str(out / "events_board.json")]),
            "recorder": recorder,
        }
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", out, server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def fetch(url, timeout=20):
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return response.status, json.loads(response.read().decode("utf-8"))


def test_the_endpoint_reports_the_camera_truth(tmp_path):
    with console(tmp_path) as (base, _out, _server):
        status, doc = fetch(base + "/api/diag")
    assert status == 200
    assert doc["sections"]["pc"]["certainty"] == "observed"
    analysis = doc["sections"]["pc"]["analysis"]
    assert analysis["iterations"] == 1
    assert analysis["new_frames"] == 1
    assert analysis["cached_frames"] == 0


def test_a_failed_board_creates_a_board_link_event_without_a_page(tmp_path):
    """Events must not depend on a browser being open: the server is the observer."""
    with console(tmp_path, board_host="http://127.0.0.1:9") as (base, out, _server):
        fetch(base + "/api/diag")
        log = json.loads((out / "events_board.json").read_text(encoding="utf-8"))
    sources = [e["source"] for e in log["events"]]
    assert "board_link" in sources
    assert log["events"][-1]["to"] == "unreachable"


def test_a_board_on_the_air_creates_reachable_and_led_events(tmp_path):
    board = FakeBoard()
    try:
        with console(tmp_path, board_host=board.url) as (base, out, _server):
            fetch(base + "/api/diag")
            log = json.loads((out / "events_board.json").read_text(encoding="utf-8"))
    finally:
        board.close()
    transitions = {(e["source"], e["to"]) for e in log["events"]}
    assert ("board_link", "reachable") in transitions
    assert ("led_fetch", "ok") in transitions
    assert ("led_mode", "business") in transitions


def test_the_board_events_become_visible_in_the_next_response(tmp_path):
    board = FakeBoard()
    try:
        with console(tmp_path, board_host=board.url) as (base, _out, server):
            _status, first = fetch(base + "/api/diag")
            assert first["sections"]["events"]["count"] >= 1
            # A new event written by the owner must appear without restarting the server.
            recorder = server.diag_sources["recorder"]
            recorder.note("beacon", "silent", "no beacon heard")
            recorder.flush()
            _status, second = fetch(base + "/api/diag")
            assert second["sections"]["events"]["count"] > first["sections"]["events"]["count"]
    finally:
        board.close()


def test_concurrent_clients_do_not_multiply_board_requests(tmp_path):
    board = FakeBoard()
    try:
        with console(tmp_path, board_host=board.url) as (base, _out, _server):
            results = []
            barrier = threading.Barrier(5)

            def hit():
                barrier.wait()
                try:
                    results.append(fetch(base + "/api/diag", timeout=30))
                except Exception as exc:                # noqa: BLE001
                    results.append((0, {"error": str(exc)}))

            threads = [threading.Thread(target=hit) for _ in range(5)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)
            assert len(results) == 5
            assert board.requests == 1, f"five clients, {board.requests} board requests"
            assert all(status == 200 for status, _ in results)
    finally:
        board.close()


def test_the_page_survives_a_dead_board(tmp_path):
    with console(tmp_path, board_host="http://127.0.0.1:9") as (base, _out, _server):
        status, doc = fetch(base + "/api/diag")
        with urllib.request.urlopen(base + "/web/diagnostics.html", timeout=10) as response:
            page_status = response.status
    assert status == 200
    assert doc["sections"]["board"]["certainty"] == "unknown"
    assert page_status == 200


def test_the_address_changes_while_the_server_is_running(tmp_path):
    """The board moves; the console follows, and the new device inherits nothing."""
    first = FakeBoard()
    second = FakeBoard()
    second.body = json.dumps({**VALID_BOARD, "identity": {"firmware": "0.2.99"}}).encode()
    current = {"host": first.url}
    try:
        out = tmp_path / "out"
        out.mkdir(exist_ok=True)
        state = out / "parking_state.json"
        state.write_text(json.dumps({"timestamp": int(time.time()), "spots": {"B1": {"state": "EMPTY"}},
                                     "vehicle": {}}), encoding="utf-8")
        server = serve.serve(0, runtime_path=str(out / "rt.json"), state_path=str(state),
                             map_path=str(out / "map.json"), route_path=str(out / "route.json"),
                             events_path=str(out / "events.json"),
                             board_events_path=str(out / "events_board.json"))
        recorder = events_module.EventLog(str(out / "events_board.json"))
        server.diag_sources = {
            "board": diagnostics.BoardPoller(first.url, timeout=1.0,
                                             resolve=lambda: current["host"],
                                             observer=lambda obs: serve.observe_board(server, obs)),
            "events": events_module.MergedEvents([str(out / "events.json"),
                                                  str(out / "events_board.json")]),
            "recorder": recorder,
        }
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            _status, doc = fetch(base + "/api/diag")
            assert doc["sections"]["board"]["data"]["identity"]["firmware"] == "0.2.87"
            current["host"] = second.url
            time.sleep(diagnostics.BOARD_BUDGET_S + 0.05)
            _status, doc = fetch(base + "/api/diag")
            assert doc["sections"]["board"]["certainty"] == "observed"
            assert doc["sections"]["board"]["data"]["identity"]["firmware"] == "0.2.99", \
                "the new address answers, and nothing of the old one is kept"
            assert second.requests >= 1
            assert server.diag_sources["board"].address_changes == 1
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
    finally:
        first.close()
        second.close()
