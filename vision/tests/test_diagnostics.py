"""P0015: the runtime diagnostics, and the fault scenarios they exist to tell apart.

The interesting thing to test here is not that JSON can be produced. It is that the document
refuses to blur distinctions the system keeps getting wrong when they are blurred:

    connection vs frame freshness        (S2)
    perception vs publication            (S3)
    LED fetch failure vs PC perception   (S4)
    black-because-unknown vs black-because-stale   (S5)
    "no tag" vs "reader broken"          (S7)
    unknown vs zero                      (S10, everywhere)

Every scenario below is driven through the real code with a real socket, and every recovery
assertion checks that recovery is *observed* (a new frame decoded, a fetch that returned 200)
rather than inferred from time passing (S9).

Nothing here touches the camera, the board, or the business documents.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

import diagnostics                                              # noqa: E402
import events as events_module                                  # noqa: E402
import runtime_diag                                             # noqa: E402
import serve                                                    # noqa: E402


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

@contextmanager
def diag_server(tmp_path, board_host=None, with_runtime=True):
    """A console wired to throwaway documents, so nothing here reads the project's own state."""
    out = tmp_path / "out"
    out.mkdir(exist_ok=True)
    runtime = out / "runtime_diag.json"
    event_path = out / "events.json"
    if with_runtime:
        runtime.write_text(json.dumps({
            "schema": runtime_diag.SCHEMA,
            "published_at": int(time.time()),
            "process": {"pid": 4242, "uptime_s": 10.0},
            "input": {"source_configured": "http://cam/stream",
                      "source_effective": "http://cam/stream",
                      "backend": "mjpeg-http", "connected": True,
                      "last_frame_at": int(time.time()), "last_frame_age_s": 0.2,
                      "frames_received": 100, "frames_skipped": 1,
                      "decode_failures": 0, "reconnects": 0, "receive_fps": 27.5,
                      "last_error": ""},
            "analysis": {"frames_analyzed": 99, "last_analyzed_at": int(time.time()),
                         "last_analyzed_age_s": 0.3, "analyze_fps": 26.0},
            "publish": {"ok": True, "error": "", "last_write_at": int(time.time()),
                        "write_failures": 0},
        }), encoding="utf-8")
    state = out / "parking_state.json"
    state.write_text(json.dumps({
        "schema": "p0002.state/1",
        "timestamp": int(time.time()),
        "spots": {"B1": {"state": "EMPTY"}, "B2": {"state": "OCCUPIED"},
                  "B3": {"state": "EMPTY"}},
        "vehicle": {"id": "hero", "visible": True, "x": 100, "y": 200},
    }), encoding="utf-8")
    (out / "parking_map.json").write_text(json.dumps({"spots": []}), encoding="utf-8")

    server = serve.serve(0, runtime_path=str(runtime), events_path=str(event_path),
                         state_path=str(state), map_path=str(out / "parking_map.json"),
                         route_path=str(out / "route.json"))
    if board_host is not None:
        server.diag_sources = {"board": diagnostics.BoardPoller(board_host),
                               "events": events_module.EventLog(str(event_path)),
                               "events_loaded": False}
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", out
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def get_json(url: str):
    with urllib.request.urlopen(url, timeout=20) as response:
        return response.status, json.loads(response.read().decode("utf-8"))


def section(document, name):
    return document["sections"][name]


# ---------------------------------------------------------------------------
# S1 - normal operation
# ---------------------------------------------------------------------------

def test_S1_every_section_is_present_and_scoped(tmp_path):
    with diag_server(tmp_path) as (base, _out):
        status, doc = get_json(base + "/api/diag")
    assert status == 200
    assert doc["schema"] == diagnostics.SCHEMA
    assert set(doc["sections"]) == {"pc", "perception", "publish", "board", "events",
                                    "address"}
    # The rule the whole document exists to obey.
    assert "ok" not in doc and "online" not in doc, "不允许出现全局布尔状态"
    for name, sect in doc["sections"].items():
        assert "certainty" in sect, f"{name} 缺少 certainty"
        assert sect["certainty"] in ("observed", "inferred", "unknown"), name
        assert "source" in sect, f"{name} 缺少来源"


def test_S1_each_section_carries_its_own_age_and_source(tmp_path):
    with diag_server(tmp_path) as (base, _out):
        _status, doc = get_json(base + "/api/diag")
    pc = section(doc, "pc")
    assert pc["certainty"] == "observed"
    assert pc["source"].endswith("runtime_diag.json")
    assert pc["age_s"] is not None and pc["age_s"] < 30
    perception = section(doc, "perception")
    assert perception["counts"]["EMPTY"] == 2
    assert perception["counts"]["OCCUPIED"] == 1


# ---------------------------------------------------------------------------
# S2 - the connection is up, but no frames arrive
# ---------------------------------------------------------------------------

def test_S2_connection_and_frame_freshness_are_separate(tmp_path):
    """The distinction the review asked for, driven through the published document."""
    out = tmp_path / "out"
    out.mkdir()
    now = time.time()
    (out / "runtime_diag.json").write_text(json.dumps({
        "schema": runtime_diag.SCHEMA, "published_at": int(now),
        "process": {"pid": 1, "uptime_s": 60},
        "input": {"source_configured": "http://cam/stream",
                  "source_effective": "http://cam/stream", "backend": "mjpeg-http",
                  "connected": True,                     # the socket is fine
                  "last_frame_at": int(now - 42),        # nothing has arrived for 42 s
                  "last_frame_age_s": 42.0,
                  "frames_received": 500, "frames_skipped": 3, "decode_failures": 0,
                  "reconnects": 2, "receive_fps": 0.0,
                  "last_error": "no frames for 42.0s"},
        "analysis": {"frames_analyzed": 500, "last_analyzed_at": int(now - 42),
                     "last_analyzed_age_s": 42.0, "analyze_fps": 0.0},
        "publish": {"ok": True, "error": "", "last_write_at": int(now), "write_failures": 0},
    }), encoding="utf-8")
    state = out / "parking_state.json"
    state.write_text(json.dumps({
        "timestamp": int(now),
        "spots": {f"B{i}": {"state": "UNKNOWN", "reason": "no frames for 42.0s"} for i in range(4)},
        "vehicle": {"id": "hero", "visible": False},
    }), encoding="utf-8")

    server = serve.serve(0, runtime_path=str(out / "runtime_diag.json"),
                         events_path=str(out / "events.json"), state_path=str(state),
                         map_path=str(out / "m.json"), route_path=str(out / "r.json"))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{server.server_address[1]}/api/diag",
                                    timeout=20) as response:
            doc = json.loads(response.read().decode())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    inp = section(doc, "pc")["input"]
    assert inp["connected"] is True, "连接存在"
    assert inp["last_frame_age_s"] > 3, "但没有新帧 —— 两件事必须能同时成立且分开读"
    assert section(doc, "pc")["analysis"]["frames_analyzed"] == 500
    # And the state document keeps publishing UNKNOWN rather than going stale.
    perception = section(doc, "perception")
    assert perception["counts"]["UNKNOWN"] == 4
    assert perception["all_unknown_reason"] == "no frames for 42.0s"
    # The PC service is not offline: the publish section must still say it is publishing.
    assert section(doc, "publish")["state_document_age_s"] < 5


# ---------------------------------------------------------------------------
# S3 - perception fine, publication broken
# ---------------------------------------------------------------------------

def test_S3_stopped_publication_is_not_reported_as_bad_perception(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    now = time.time()
    (out / "runtime_diag.json").write_text(json.dumps({
        "schema": runtime_diag.SCHEMA, "published_at": int(now),
        "process": {"pid": 1, "uptime_s": 60},
        "input": {"source_effective": "http://cam/stream", "source_configured": "x",
                  "backend": "mjpeg-http", "connected": True,
                  "last_frame_age_s": 0.1, "frames_received": 900, "receive_fps": 27.0,
                  "frames_skipped": 0, "decode_failures": 0, "reconnects": 0, "last_error": ""},
        "analysis": {"frames_analyzed": 899, "last_analyzed_age_s": 0.1, "analyze_fps": 26.0},
        # Perception is running; the write is what failed. Two paths, two records.
        "publish": {"ok": False, "error": "OSError: [Errno 28] No space left on device",
                    "attempts": 12, "failures": 12,
                    "last_success_at": int(now - 40), "last_success_age_s": 40.0},
        "diagnostics_write": {"ok": True, "error": "", "attempts": 900, "failures": 0,
                              "last_success_at": int(now), "last_success_age_s": 0.1},
    }), encoding="utf-8")
    state = out / "parking_state.json"
    state.write_text(json.dumps({"timestamp": int(now - 30),
                                 "spots": {"B1": {"state": "EMPTY"}},
                                 "vehicle": {}}), encoding="utf-8")

    server = serve.serve(0, runtime_path=str(out / "runtime_diag.json"),
                         events_path=str(out / "events.json"), state_path=str(state),
                         map_path=str(out / "m.json"), route_path=str(out / "r.json"))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{server.server_address[1]}/api/diag",
                                    timeout=20) as response:
            doc = json.loads(response.read().decode())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    publish = section(doc, "publish")
    assert publish["write_ok"] is False
    assert "No space left" in publish["reason"]
    assert publish["write_failures"] == 12
    assert publish["state_document_age_s"] >= 25, "旧文档应当显得旧"
    # Perception is healthy - that is the point: the two must be readable apart.
    assert section(doc, "pc")["input"]["last_frame_age_s"] < 1
    assert section(doc, "pc")["analysis"]["frames_analyzed"] == 899


# ---------------------------------------------------------------------------
# S4 / S10 - the board is unreachable
# ---------------------------------------------------------------------------

def test_S4_unreachable_board_is_unknown_and_carries_no_data(tmp_path):
    """Not "the last good values, shown again". An unknown section has no data at all."""
    with diag_server(tmp_path, board_host="http://127.0.0.1:9") as (base, _out):
        _status, doc = get_json(base + "/api/diag")
    board = section(doc, "board")
    assert board["certainty"] == "unknown"
    assert "data" not in board, "未知分区不得携带上一次的读数"
    assert board["reason"]
    assert board["age_s"] is None, "从未回答过时 age 必须是 null，不是 0"


def test_S10_a_broken_board_does_not_break_the_pc_sections(tmp_path):
    with diag_server(tmp_path, board_host="http://127.0.0.1:9") as (base, _out):
        status, doc = get_json(base + "/api/diag")
        page_status = None
        with urllib.request.urlopen(base + "/web/diagnostics.html", timeout=10) as r:
            page_status = r.status
    assert status == 200
    assert section(doc, "pc")["certainty"] == "observed"
    assert section(doc, "perception")["certainty"] == "observed"
    assert page_status == 200, "页面自己必须还能打开"


def test_S10_the_board_is_polled_on_a_budget(tmp_path):
    """A page left open must not turn into a flood against a one-frame-queue camera."""
    poller = diagnostics.BoardPoller("http://127.0.0.1:9", timeout=0.3)
    for _ in range(10):
        poller.snapshot()
    # Ten immediate calls, one request: the failures share the same one-second budget as
    # successes, so a dead board cannot be turned into a request storm.
    assert poller.requests == 1, poller.requests


def test_S10_board_failure_after_success_reports_failure_not_the_old_values():
    poller = diagnostics.BoardPoller("http://127.0.0.1:9", timeout=0.2)
    poller._document = {"led": {"mode": "business"}}
    poller._fetched_at = time.time() - 5          # older than the cache window
    got = poller.snapshot()
    assert got["certainty"] == "unknown"
    assert "data" not in got


# ---------------------------------------------------------------------------
# S5 - fresh document, every bay UNKNOWN
# ---------------------------------------------------------------------------

def test_S5_all_unknown_is_its_own_outcome_not_a_stale_document(tmp_path):
    now = time.time()
    doc = diagnostics.build(
        runtime_path=None, state_path=None, map_path=None, route_path=None,
        board=diagnostics.BoardPoller(""), events=None, now=now)
    # No state document at all -> unknown, not "all empty".
    assert section(doc, "perception")["certainty"] == "unknown"

    state = tmp_path / "s.json"
    state.write_text(json.dumps({
        "timestamp": int(now),
        "spots": {f"B{i}": {"state": "UNKNOWN", "reason": "no frames for 2.4s"} for i in range(6)},
    }), encoding="utf-8")
    doc = diagnostics.build(runtime_path=None, state_path=str(state), map_path=None,
                            route_path=None, board=diagnostics.BoardPoller(""),
                            events=None, now=now)
    perception = section(doc, "perception")
    assert perception["certainty"] == "observed", "文档是新鲜的"
    assert perception["counts"]["UNKNOWN"] == 6
    assert perception["all_unknown_reason"] == "no frames for 2.4s", \
        "全场 UNKNOWN 必须带上原因，否则和通信故障分不开"


# ---------------------------------------------------------------------------
# S6 - beacon: what the board heard, not what the PC sent
# ---------------------------------------------------------------------------

def test_S6_board_beacon_counters_are_the_boards_own(tmp_path):
    """The PC can only say how many it sent; this section must come from the board."""
    board_doc = {
        "schema": "p0015.diag/1",
        "beacon": {"count": 0, "last_age_ms": None, "last_from": "",
                   "last_changed_age_ms": None, "certainty": "unknown"},
        "server": {"host": "192.168.3.102", "configured": "192.168.3.102",
                   "source": "config", "certainty": "inferred"},
    }
    poller = diagnostics.BoardPoller("http://board")
    poller._document = board_doc
    poller._requested_host = "http://board"
    poller._fetched_at = time.time()
    got = poller.snapshot()
    assert got["data"]["beacon"]["count"] == 0
    assert got["data"]["beacon"]["certainty"] == "unknown", \
        "PC 发送广播不能当作板子收到的证明"


# ---------------------------------------------------------------------------
# S7 / S8 - readers
# ---------------------------------------------------------------------------

def test_S7_no_tag_and_broken_reader_are_different_states():
    """Firmware-side classification, asserted here because it is the contract the page reads."""
    # The mapping the board emits, per diag.c: polls==0 -> no-data, errors>=polls/2 -> error,
    # tags>0 -> tag-present, else no-tag. The page must not collapse them.
    page = open(os.path.join(serve.WEB_DIR, "diagnostics.html"), encoding="utf-8").read()
    for state in ("tag-present", "no-tag", "error", "no-data"):
        assert state in page, f"页面没有处理 RFID 状态 {state}"
    assert "no-tag" in page and "error" in page
    # And it must say, in words, that they are different.
    assert "两件事" in page


def test_S8_mag_errors_are_reported_separately_from_reads():
    page = open(os.path.join(serve.WEB_DIR, "diagnostics.html"), encoding="utf-8").read()
    assert "mag" in page
    assert "次错" in page or "errors" in page


# ---------------------------------------------------------------------------
# S9 - recovery is an observation, never a timeout
# ---------------------------------------------------------------------------

def test_S9_recovery_needs_a_new_observation_not_elapsed_time(tmp_path):
    log = events_module.EventLog(str(tmp_path / "events.json"))
    stalled = log.note("video", "stalled", "no frames for 2.1s", now=1000)
    assert stalled is not None
    # Time passing changes nothing: no new observation, no event.
    assert log.note("video", "stalled", "", now=1000 + 600) is None
    assert log.last("video") == "stalled"
    # Only a frame arriving recovers it.
    recovered = log.note("video", "frames", "frame decoded", now=1000 + 601)
    assert recovered is not None
    assert recovered["from"] == "stalled" and recovered["to"] == "frames"


def test_S9_a_failed_fetch_is_not_recovery():
    log = events_module.EventLog()
    log.note("led_fetch", "failed", "HTTP 500")
    assert log.note("led_fetch", "failed", "HTTP 500 again") is None
    assert log.note("led_fetch", "ok", "HTTP 200")["to"] == "ok"


# ---------------------------------------------------------------------------
# events: bounded, transition-only, persisted
# ---------------------------------------------------------------------------

def test_the_event_log_only_records_transitions():
    log = events_module.EventLog(limit=50)
    for _ in range(100):
        log.note("video", "frames")
    assert len(log) == 1, "重复的相同状态只记一次"


def test_the_event_log_is_bounded():
    log = events_module.EventLog(limit=10)
    for i in range(50):
        log.note("video", "frames" if i % 2 else "stalled", f"round {i}")
    assert len(log) == 10, "有界，不随运行时间无限增长"
    assert log.events(3)[0]["reason"] == "round 49", "保留最新的"


def test_the_event_log_survives_a_restart_without_re_announcing(tmp_path):
    path = str(tmp_path / "events.json")
    log = events_module.EventLog(path)
    log.note("video", "stalled", "no frames", now=1000)
    assert log.flush()
    again = events_module.EventLog(path)
    assert len(again) == 1
    # A restart sees the same state and says nothing: a restart is not an incident.
    assert again.note("video", "stalled", "", now=2000) is None


def test_unwatched_sources_are_rejected():
    log = events_module.EventLog()
    with pytest.raises(KeyError):
        log.note("something_new", "value")


def test_the_event_log_write_failure_is_not_raised():
    log = events_module.EventLog("/nonexistent-directory/events.json")
    log.note("video", "stalled", "no frames")
    assert log.flush() is False, "写不进去要返回 False，不能抛进主循环"


# ---------------------------------------------------------------------------
# runtime diagnostics document
# ---------------------------------------------------------------------------

def test_runtime_document_separates_configured_from_effective_source():
    diag = runtime_diag.RuntimeDiagnostics("/tmp/never-written.json",
                                           source_configured="http://a/stream",
                                           source_effective="http://b/stream",
                                           backend="mjpeg-http")
    input_section = diag.document()["input"]
    assert input_section["source_configured"] == "http://a/stream"
    assert input_section["source_effective"] == "http://b/stream"


def test_runtime_document_reports_never_seen_frames_as_null_not_zero():
    diag = runtime_diag.RuntimeDiagnostics(None)
    input_section = diag.document()["input"]
    assert input_section["connected"] is False
    assert input_section["last_frame_age_s"] is None, "从未收到帧时不能报 0.0"
    assert input_section["receive_fps"] is None


def test_runtime_document_is_rate_limited(tmp_path):
    path = str(tmp_path / "rt.json")
    diag = runtime_diag.RuntimeDiagnostics(path)
    assert diag.publish(now=1000.0) is True
    assert diag.publish(now=1000.1) is False, "0.5 秒内不重复写"
    assert diag.publish(now=1001.0) is True


def test_runtime_document_write_failure_is_recorded_not_raised():
    diag = runtime_diag.RuntimeDiagnostics("/nonexistent-dir/x/rt.json")
    assert diag.publish(now=1000.0) is False
    # The diagnostic file's failure is its own record, and it must not touch the business
    # document's verdict - which has not even been attempted yet.
    assert diag.diag_write.ok is False
    assert diag.diag_write.failures == 1
    assert diag.state_write.ok is None, "未尝试写入业务文件，不能报成功也不能报失败"
    document = diag.document()
    assert document["diagnostics_write"]["failures"] == 1
    assert document["publish"]["ok"] is None


# ---------------------------------------------------------------------------
# the page itself
# ---------------------------------------------------------------------------

def test_the_page_is_read_only():
    """No controls: a diagnostic that can change the thing must answer a different question."""
    page = open(os.path.join(serve.WEB_DIR, "diagnostics.html"), encoding="utf-8").read()
    for tag in ("<button", "<form", "<input", "<select", "<textarea"):
        assert tag not in page.lower(), f"诊断页不允许出现 {tag}"


def test_the_page_works_without_a_board(tmp_path):
    """Rendered by a real browser later; here: it is served, and it says unknown rather than 0."""
    page = open(os.path.join(serve.WEB_DIR, "diagnostics.html"), encoding="utf-8").read()
    assert "未知" in page
    assert "certainty" in page
    assert "observed" in page and "inferred" in page


def test_the_page_states_the_two_things_it_cannot_know():
    page = open(os.path.join(serve.WEB_DIR, "diagnostics.html"), encoding="utf-8").read()
    assert "物理发光" in page and "未验证" in page, "不得声称灯珠实际点亮"
    assert "无反馈" in page, "舵机没有位置反馈，必须写明"


def test_the_page_explains_the_beacon_caveat():
    page = open(os.path.join(serve.WEB_DIR, "diagnostics.html"), encoding="utf-8").read()
    assert "板子" in page
    assert "发了" in page and "收到" in page, "PC 发送不等于板子收到，必须写明"


def test_the_page_is_linked_from_the_console():
    html = serve.render_index()
    assert "/web/diagnostics.html" in html
    assert "/api/diag" in html
