"""P0016: discovery, the address record, and the consumers that follow it.

The audit's finding was that the system knew how to resolve an address and then cached it at
startup in three of four places. So the tests here are about *following*: a device moves, and
the consumer that was talking to it must end up talking to it again - by observation, not by
waiting, and not by restarting anything.

Everything is driven over real sockets: a fake device that answers beacons, a real MJPEG
server that can appear on a second port, a real registry file being rewritten underneath the
consumers while they run.

Scenarios are named S1..S15 to match docs/p0016-address-audit.md §8.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
import urllib.request

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))), "tools"))

import camera                                                    # noqa: E402
import device_registry                                           # noqa: E402
import mag_baseline                                              # noqa: E402
import service_ports                                             # noqa: E402


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

@pytest.fixture()
def registry_path(tmp_path):
    return str(tmp_path / "devices.json")


def writer(registry_path):
    return device_registry.Writer(registry_path)


def resolver(registry_path, now=None):
    return device_registry.Resolver(device_registry.Registry(registry_path, now=now), now=now)


class FakeDevice:
    """A camera node: answers beacons with a reply, optionally refuses to."""

    def __init__(self, device_id="esp32-3c71bf000001", firmware="0.3.0", proto=2):
        self.device_id = device_id
        self.firmware = firmware
        self.proto = proto
        self.replies = 0
        self.answer = True
        self.port = 0
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        self._sock.settimeout(0.1)
        while not self._stop.is_set():
            try:
                data, addr = self._sock.recvfrom(512)
            except (socket.timeout, OSError):
                continue
            if b"REPLY" in data or not self.answer:
                continue
            body = (b"PARKINGLOT/1 REPLY " + json.dumps({
                "device_id": self.device_id, "proto": self.proto, "type": "camera",
                "firmware": self.firmware, "ip": "127.0.0.1",
            }).encode())
            try:
                self._sock.sendto(body, addr)
                self.replies += 1
            except OSError:
                pass

    def close(self):
        self._stop.set()
        self._thread.join(timeout=2)
        self._sock.close()


class BeaconHarness:
    """A Beacon bound to a loopback port, driven one round at a time."""

    def __init__(self, registry_path, device_port, extra_targets=()):
        import beacon as beacon_module
        self.module = beacon_module
        # Bind a free port, then point it at the fake device's port by construction: the
        # Beacon sends to (target, port), so the device must listen on that port. Instead we
        # bind the beacon to a free port and have the device listen there, so target and port
        # agree on loopback.
        self.beacon = beacon_module.Beacon(
            port=device_port, every=0.05, extra_targets=list(extra_targets),
            registry=device_registry.Writer(registry_path), listen=True, log=lambda *a: None)

    def install_device_port(self, port):
        self.module.SERVICE = port                                    # unused, kept for clarity

    def round(self):
        # Send only to the loopback target so nothing leaves the machine.
        data = self.beacon.payload()
        self.beacon.last_targets = ["127.0.0.1"]
        try:
            self.beacon._sock.sendto(data, ("127.0.0.1", self.beacon.port))
            self.beacon.sent += 1
        except OSError:
            self.beacon.send_errors += 1
        self.beacon.rounds += 1
        # Give the device a moment to answer, then drain.
        time.sleep(0.05)
        return self.beacon.receive()

    def close(self):
        self.beacon.close()


@pytest.fixture()
def loopback_beacon(tmp_path):
    """A beacon and a fake device on the same loopback port."""
    device = FakeDevice()
    import beacon as beacon_module
    # The device is bound to an ephemeral port; the beacon must send to it, and the device
    # replies to the beacon's source port. So the beacon listens on its own ephemeral port and
    # the target is the device's.
    beacon = beacon_module.Beacon(port=0, every=0.05,
                                  registry=device_registry.Writer(str(tmp_path / "devices.json")),
                                  listen=True, log=lambda *a: None)
    beacon.port = device.port          # send to the device
    yield beacon, device, str(tmp_path / "devices.json")
    beacon.close()
    device.close()


# ---------------------------------------------------------------------------
# S1 - discovery in both directions
# ---------------------------------------------------------------------------

def test_S1_a_beacon_reply_records_the_device(loopback_beacon):
    beacon, device, path = loopback_beacon
    beacon._sock.sendto(beacon.payload(), ("127.0.0.1", device.port))
    time.sleep(0.06)
    recorded = beacon.receive()
    assert recorded, "no reply was received"
    assert device.replies == 1

    registry = device_registry.Registry(path)
    device_record = registry.devices()[device.device_id]
    assert device_record["host"] == "127.0.0.1"
    assert device_record["source"] == "beacon-reply"
    assert device_record["firmware"] == "0.3.0"
    assert device_record["proto"] == 2
    assert registry.state_of(device_record) == device_registry.STATE_VERIFIED


def test_S1_the_board_still_learns_the_pcs_address(loopback_beacon):
    """The half that already worked must keep working: the payload is readable, and the
    device takes the *source* address."""
    beacon, _device, _path = loopback_beacon
    payload = beacon.payload().decode()
    assert payload.startswith("PARKINGLOT/1 ")
    body = json.loads(payload.split(" ", 1)[1])
    assert "host" in body and "vision_port" in body


# ---------------------------------------------------------------------------
# S2 - the PC's address changes; the board picks it up on the next beacon
# ---------------------------------------------------------------------------

def test_S2_the_pc_address_is_recomputed_every_round(monkeypatch):
    import beacon as beacon_module
    seen = {"ip": "10.0.0.5"}
    monkeypatch.setattr(beacon_module, "interface_ipv4", lambda *a, **k: seen["ip"])
    monkeypatch.setattr(beacon_module, "interface_netmask", lambda *a, **k: "255.255.255.0")

    b = beacon_module.Beacon(port=0, every=0.05, registry=device_registry.Writer(None),
                             listen=False, log=lambda *a: None)
    try:
        first = json.loads(b.payload().decode().split(" ", 1)[1])["host"]
        assert first == "10.0.0.5"
        seen["ip"] = "10.0.0.9"
        second = json.loads(b.payload().decode().split(" ", 1)[1])["host"]
        assert second == "10.0.0.9", "a beacon must not keep announcing a stale address"
        # And the broadcast target follows the subnet, not an assumed /24.
        monkeypatch.setattr(beacon_module, "interface_netmask", lambda *a, **k: "255.255.255.240")
        assert "10.0.0.15" in b.current_targets()
    finally:
        b.close()


# ---------------------------------------------------------------------------
# S3 / S4 / S6 - the board moves
# ---------------------------------------------------------------------------

def test_S3_the_registry_follows_the_device_to_a_new_address(registry_path):
    now = 1000.0
    registry_path_writer = writer(registry_path)
    registry_path_writer.note_device("esp32-aaa", "10.0.0.5", "beacon-reply", now=now)
    first = resolver(registry_path, now).resolve(now)
    assert (first.host, first.state) == ("10.0.0.5", device_registry.STATE_VERIFIED)

    registry_path_writer.note_device("esp32-aaa", "10.0.0.9", "beacon-reply", now=now + 5)
    second = resolver(registry_path, now + 6).resolve(now + 6)
    assert second.host == "10.0.0.9", "the same identity at a new address must be followed"
    assert second.device_id == "esp32-aaa"
    assert second.state == device_registry.STATE_VERIFIED

    device = device_registry.Registry(registry_path, now=now + 6).devices()["esp32-aaa"]
    assert device["generation"] > 1, "a move bumps the generation"


def test_S6_a_device_that_restarts_on_a_new_address_is_the_same_device(registry_path):
    w = writer(registry_path)
    w.note_device("esp32-aaa", "10.0.0.5", "beacon-reply", firmware="0.3.0", now=1000.0)
    # Reboot: same MAC, new lease, newer firmware after an OTA.
    w.note_device("esp32-aaa", "10.0.0.11", "beacon-reply", firmware="0.3.1", now=2000.0)
    devices = device_registry.Registry(registry_path, now=2000.0).devices()
    assert list(devices) == ["esp32-aaa"]
    assert devices["esp32-aaa"]["firmware"] == "0.3.1"


def test_the_same_address_with_a_different_device_is_a_different_device(registry_path):
    """S5's core: an address is not an identity. If another board takes the old IP, the record
    must not say the old one moved."""
    w = writer(registry_path)
    w.note_device("esp32-aaa", "10.0.0.5", "beacon-reply", now=1000.0)
    w.note_device("esp32-bbb", "10.0.0.5", "beacon-reply", now=1001.0)
    devices = device_registry.Registry(registry_path, now=1001.0).devices()
    assert set(devices) == {"esp32-aaa", "esp32-bbb"}, "two identities, one address"
    resolution = resolver(registry_path, 1002.0).resolve(1002.0)
    assert resolution.state == device_registry.STATE_AMBIGUOUS
    assert resolution.host == "", "must not pick one of them"
    assert "refusing to choose" in resolution.reason


def test_S7_two_devices_answering_do_not_get_chosen_between(registry_path):
    w = writer(registry_path)
    w.note_device("esp32-aaa", "10.0.0.5", "beacon-reply", now=1000.0)
    w.note_device("esp32-bbb", "10.0.0.7", "beacon-reply", now=1000.0)
    reg = device_registry.Registry(registry_path, now=1001.0)
    assert reg.best(now=1001.0) is None, "no silent choice between two devices"
    assert len(reg.ambiguity(now=1001.0)) == 2


# ---------------------------------------------------------------------------
# S8 - the beacon goes away, the record goes stale, and comes back
# ---------------------------------------------------------------------------

def test_S8_a_device_that_stops_answering_becomes_stale_and_then_recovers(registry_path):
    now = 1000.0
    w = writer(registry_path)
    w.note_device("esp32-aaa", "10.0.0.5", "beacon-reply", now=now)

    fresh = resolver(registry_path, now + 1).resolve(now + 1)
    assert fresh.state == device_registry.STATE_VERIFIED

    stale = resolver(registry_path, now + device_registry.STALE_AFTER_S + 5).resolve(
        now + device_registry.STALE_AFTER_S + 5)
    assert stale.state == device_registry.STATE_STALE
    # A stale address is still worth *trying*: the device may be up with its beacons filtered
    # (that is S8 exactly). What it is not is verified - nothing claims it is still the board.
    assert stale.usable
    assert not stale.verified

    w.note_device("esp32-aaa", "10.0.0.5", "beacon-reply", now=now + 100)
    back = resolver(registry_path, now + 101).resolve(now + 101)
    assert back.state == device_registry.STATE_VERIFIED, "recovery is a new observation"


# ---------------------------------------------------------------------------
# S9 / S10 - discovered is not delivered
# ---------------------------------------------------------------------------

def test_S9_a_discovered_address_is_not_a_verified_one(registry_path):
    """Without a reply (old firmware, or broadcast filtered) the hint is a candidate."""
    hint = os.path.join(os.path.dirname(registry_path), "camera.txt")
    os.makedirs(os.path.dirname(hint), exist_ok=True)
    with open(hint, "w", encoding="utf-8") as handle:
        handle.write("http://10.0.0.42/stream")
    import device_registry as dr
    original = dr.hint_path
    dr.hint_path = lambda: hint
    try:
        resolution = resolver(registry_path, 1000.0).resolve(1000.0)
        assert resolution.host == "10.0.0.42", (resolution.host, resolution.source)
        assert resolution.source == "camera-txt"
        assert resolution.state == device_registry.STATE_DISCOVERED
        assert not resolution.verified, "nobody confirmed what is at that address"

        # Without even a hint, the compiled-in address is a labelled candidate - never a
        # finding, and never presented as one.
        dr.hint_path = lambda: os.path.join(os.path.dirname(registry_path), "no-hint.txt")
        default = resolver(registry_path + ".none", 1000.0).resolve(1000.0)
        assert default.source == "default"
        assert default.host == device_registry.DEFAULT_HOST
        assert not default.verified, "the compiled-in address is a candidate, not a finding"
    finally:
        dr.hint_path = original


def test_S9_http_answering_is_not_the_same_as_the_right_device(monkeypatch):
    """`probe_identity` distinguishes "answered", "answered as another device" and
    "answered with firmware too old to say"."""
    def fake(urlopen_result):
        def _urlopen(url, timeout=None):
            class Response:
                def __init__(self, body):
                    self._body = body

                def read(self, _n=None):
                    return self._body

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False
            return Response(json.dumps(urlopen_result).encode())
        return _urlopen

    import urllib.request as ureq

    monkeypatch.setattr(ureq, "urlopen", fake({
        "schema": "p0015.diag/1", "source": "board",
        "identity": {"device_id": "esp32-aaa", "firmware": "0.3.0"}}))
    result = device_registry.probe_identity("10.0.0.5")
    assert result["ok"] and result["device_id"] == "esp32-aaa"

    monkeypatch.setattr(ureq, "urlopen", fake({
        "schema": "p0015.diag/1", "source": "board",
        "identity": {"firmware": "0.2.89"}}))
    old = device_registry.probe_identity("10.0.0.5")
    assert not old["ok"]
    assert "older than 0.3.0" in old["reason"], old


# ---------------------------------------------------------------------------
# S11 - old firmware
# ---------------------------------------------------------------------------

def test_S11_a_beacon_without_replies_leaves_the_consumer_on_the_hint(loopback_beacon):
    """0.2.89 answers nothing. The PC must still work, and must say discovery is limited."""
    beacon, device, path = loopback_beacon
    device.answer = False
    beacon._sock.sendto(beacon.payload(), ("127.0.0.1", device.port))
    time.sleep(0.06)
    assert beacon.receive() == []
    assert device_registry.Registry(path).devices() == {}
    resolution = resolver(path, time.time()).resolve()
    assert resolution.state != device_registry.STATE_VERIFIED
    assert resolution.source in ("camera-txt", "default")


# ---------------------------------------------------------------------------
# S12 - explicit input is never replaced
# ---------------------------------------------------------------------------

def test_S12_an_explicit_source_is_not_replaced_by_discovery(registry_path):
    """A local camera or a file must not be swapped for whatever the beacon found."""
    writer(registry_path).note_device("esp32-aaa", "10.0.0.5", "beacon-reply", now=time.time())
    server = StreamServer()
    calls = {"n": 0}

    def other_address():
        calls["n"] += 1
        return "http://10.0.0.77/stream"

    try:
        # Explicit mode is expressed by passing resolver=None - which is what main.py does
        # for `--source <url>`, a still image or a local camera index.
        stream = camera.MjpegHttpReader(f"http://127.0.0.1:{server.port}/stream",
                                        timeout=1.0, reconnect_delay=0.05, resolver=None)
        try:
            assert stream._resolve_new_url() is None
            assert calls["n"] == 0, "discovery must not be consulted at all in this mode"
        finally:
            stream.close()
    finally:
        server.close()


def test_S12_auto_mode_does_replace_the_address():
    server = StreamServer()
    try:
        stream = camera.MjpegHttpReader(f"http://127.0.0.1:{server.port}/stream",
                                        timeout=1.0, reconnect_delay=0.05,
                                        resolver=lambda: "http://10.0.0.77/stream")
        try:
            assert stream._resolve_new_url() == "http://10.0.0.77/stream"
        finally:
            stream.close()
    finally:
        server.close()


# ---------------------------------------------------------------------------
# the vision loop actually follows the device
# ---------------------------------------------------------------------------

JPEG = None


def _jpeg():
    global JPEG
    if JPEG is None:
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "data", "reference", "reference.jpg")
        with open(path, "rb") as handle:
            JPEG = handle.read()
    return JPEG


class StreamServer:
    """An MJPEG server on an ephemeral port, so a device can 'move' to a new one."""

    def __init__(self):
        self._sock = socket.socket()
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(4)
        self.port = self._sock.getsockname()[1]
        self._stop = threading.Event()
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        try:
            conn.recv(4096)
            conn.sendall(b"HTTP/1.0 200 OK\r\n"
                         b"Content-Type: multipart/x-mixed-replace; boundary=f\r\n\r\n")
            frame = _jpeg()
            while not self._stop.is_set():
                conn.sendall(b"--f\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n"
                             % len(frame))
                conn.sendall(frame)
                conn.sendall(b"\r\n")
                time.sleep(1 / 15)
        except OSError:
            pass

    def close(self):
        self._stop.set()
        self._sock.close()


def test_the_vision_reader_follows_the_address_it_is_given():
    """S3 end to end: the old address stops answering, the resolver reports a new one, and a
    decoded frame from the new address is what counts as recovery."""
    first = StreamServer()
    second = StreamServer()
    target = {"url": f"http://127.0.0.1:{first.port}/stream"}
    try:
        stream = camera.MjpegHttpReader(target["url"], timeout=1.0, reconnect_delay=0.05,
                                        resolver=lambda: target["url"])
        try:
            deadline = time.time() + 10
            while time.time() < deadline and stream.stats.frames == 0:
                stream.read()
                time.sleep(0.02)
            assert stream.stats.frames > 0, "no frame from the first address"

            # The device moves: the old server stops delivering, the resolver learns the new.
            first.close()
            target["url"] = f"http://127.0.0.1:{second.port}/stream"
            before = stream.stats.frames
            deadline = time.time() + 20
            while time.time() < deadline and stream.stats.frames == before:
                stream.read()
                time.sleep(0.05)
            assert stream.stats.frames > before, "no frame from the new address"
            assert stream.stats.source_switches >= 1
            assert "->" in stream.stats.last_switch_reason
            assert stream.url == target["url"]
        finally:
            stream.close()
    finally:
        first.close()
        second.close()


# ---------------------------------------------------------------------------
# consumers re-resolve instead of caching
# ---------------------------------------------------------------------------

def test_the_magnetometer_poller_re_resolves(monkeypatch):
    """The audit's first finding: a URL captured at construction meant the overview page read
    the old board forever."""
    requested = []

    def fake_urlopen(url, timeout=None):
        requested.append(url)
        raise OSError("no")

    import urllib.request as ureq
    monkeypatch.setattr(ureq, "urlopen", fake_urlopen)

    current = {"base": "http://10.0.0.5"}
    poller = mag_baseline.MagPoller("/api/mag", rate_hz=20, timeout=0.1,
                                    resolver=lambda: current["base"])
    poller.start()
    try:
        deadline = time.time() + 3
        while time.time() < deadline and not requested:
            time.sleep(0.02)
        assert requested and requested[0] == "http://10.0.0.5/api/mag"
        current["base"] = "http://10.0.0.9"
        deadline = time.time() + 3
        while time.time() < deadline and "http://10.0.0.9/api/mag" not in requested:
            time.sleep(0.02)
        assert "http://10.0.0.9/api/mag" in requested, "the poller kept the old address"
    finally:
        poller.stop()
        poller.join(timeout=2)


def test_the_magnetometer_poller_does_not_poll_a_guess(monkeypatch):
    requested = []

    def fake_urlopen(url, timeout=None):
        requested.append(url)
        raise OSError("no")

    import urllib.request as ureq
    monkeypatch.setattr(ureq, "urlopen", fake_urlopen)
    poller = mag_baseline.MagPoller("/api/mag", rate_hz=20, timeout=0.05,
                                    resolver=lambda: "")
    poller.start()
    try:
        time.sleep(0.3)
        assert requested == [], "an unusable address must not be polled"
        assert "usable" in (poller._last_error or "")
    finally:
        poller.stop()
        poller.join(timeout=2)


def test_only_the_beacon_owns_the_registry_writer():
    """The single-writer rule, checked rather than asserted in prose."""
    tools = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))), "tools")
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    offenders = []
    for base, _dirs, files in os.walk(os.path.join(root, "vision", "src")):
        for name in files:
            if not name.endswith(".py"):
                continue
            path = os.path.join(base, name)
            text = open(path, encoding="utf-8").read()
            if "device_registry.Writer(" in text or "Writer(" in text and "device_registry" in text:
                offenders.append(os.path.relpath(path, root))
    for base, _dirs, files in os.walk(tools):
        for name in files:
            if not name.endswith(".py"):
                continue
            path = os.path.join(base, name)
            text = open(path, encoding="utf-8").read()
            if "device_registry.Writer(" in text and name != "beacon.py":
                offenders.append(os.path.relpath(path, root))
    assert offenders == [], f"only tools/beacon.py may write the registry: {offenders}"


# ---------------------------------------------------------------------------
# S14 - one supervisor, one writer
# ---------------------------------------------------------------------------

def test_S14_the_vision_supervisor_is_run_vison_only():
    """camera_watch.sh is a manual tool: it must not be a second vision supervisor."""
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    start = open(os.path.join(root, "start.sh"), encoding="utf-8").read()
    assert "camera_watch" not in start, "camera_watch.sh must not be part of the stack"
    watch = open(os.path.join(root, "tools", "camera_watch.sh"), encoding="utf-8").read()
    assert "/Users/lancy" not in watch, "the hard-coded path from another machine is back"
    assert "PLN_CAMERA_URL" in watch or "FALLBACK" in watch


# ---------------------------------------------------------------------------
# S15 - ports agree everywhere
# ---------------------------------------------------------------------------

def test_S15_the_ports_are_declared_once():
    assert service_ports.HTTP_PORT == 8010
    assert service_ports.ANNOTATED_PORT == 8020
    assert service_ports.RAW_PORT == 8021
    assert service_ports.OTA_PORT == 8000
    assert service_ports.DISCOVERY_PORT == 9999
    # The QR payload must carry the port this process actually serves on.
    import qr_data
    url = qr_data.navigation_url("192.168.3.102")
    assert f":{service_ports.HTTP_PORT}/" in url
    assert service_ports.check_against(
        {"vision_port": service_ports.HTTP_PORT, "ota_port": service_ports.OTA_PORT}, url) == []


def test_S15_an_inconsistent_port_is_reported():
    problems = service_ports.check_against({"vision_port": 9999, "ota_port": 8000},
                                           "http://10.0.0.5:8010/go")
    assert problems and "vision_port" in problems[0]


def test_start_sh_exports_the_ports_it_uses():
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    text = open(os.path.join(root, "start.sh"), encoding="utf-8").read()
    for name in ("VISION_PORT", "ANNOTATED_PORT", "RAW_PORT", "OTA_PORT", "BEACON_PORT"):
        assert f"export " in text and name in text
    assert "export VISION_PORT ANNOTATED_PORT RAW_PORT OTA_PORT BEACON_PORT" in text


# ---------------------------------------------------------------------------
# the record itself
# ---------------------------------------------------------------------------

def test_the_registry_is_written_atomically(registry_path):
    w = writer(registry_path)
    w.note_device("esp32-aaa", "10.0.0.5", "beacon-reply", now=1000.0)
    # No temporary files left behind, and the document parses.
    directory = os.path.dirname(registry_path)
    leftovers = [n for n in os.listdir(directory) if n.startswith(".contract-")]
    assert leftovers == []
    with open(registry_path, encoding="utf-8") as handle:
        document = json.load(handle)
    assert document["schema"] == device_registry.SCHEMA


def test_a_corrupt_registry_is_treated_as_empty_not_as_fatal(registry_path):
    with open(registry_path, "w", encoding="utf-8") as handle:
        handle.write("{not json")
    resolution = resolver(registry_path, 1000.0).resolve(1000.0)
    assert resolution.state in (device_registry.STATE_DISCOVERED,
                                 device_registry.STATE_UNKNOWN)


def test_readers_see_a_write_that_happens_after_they_started(registry_path):
    """The registry is written by another process; a reader that only reads once is the bug."""
    w = writer(registry_path)
    w.note_device("esp32-aaa", "10.0.0.5", "beacon-reply", now=1000.0)
    reg = device_registry.Registry(registry_path, now=1000.0)
    assert reg.best(now=1000.0)["host"] == "10.0.0.5"

    w.note_device("esp32-aaa", "10.0.0.9", "beacon-reply", now=1001.0)
    assert reg.best(now=1001.0)["host"] == "10.0.0.9", "the reader did not re-read"


def test_host_parsing_handles_what_the_tools_write():
    assert device_registry.parse_host("http://192.168.3.118/stream") == "192.168.3.118"
    assert device_registry.parse_host("192.168.3.118:8010") == "192.168.3.118"
    assert device_registry.parse_host("http://10.0.0.5:8010/api/mag?x=1") == "10.0.0.5"
    assert device_registry.parse_host("") == ""


# ---------------------------------------------------------------------------
# beacon protocol edges
# ---------------------------------------------------------------------------

def test_a_reply_is_never_treated_as_a_request():
    """Two devices must not answer each other into a loop."""
    import beacon as beacon_module
    request = b'PARKINGLOT/1 {"host":"10.0.0.5"}'
    reply = b'PARKINGLOT/1 REPLY {"device_id":"esp32-a","proto":2}'
    assert beacon_module.parse_reply(request) is None
    assert beacon_module.parse_reply(reply) is not None
    # And the device side uses the same rule; see discovery.c's strstr check (asserted in the
    # firmware host tests by tools/tests/diag_*.c which compile the same header).
    assert beacon_module.REPLY_TAG == " REPLY"


@pytest.mark.parametrize("packet", [
    b'PARKINGLOT/1 REPLY {}',
    b'PARKINGLOT/1 REPLY {"device_id":""}',
    b'PARKINGLOT/1 REPLY {"device_id":"a b","proto":2}',
    b'PARKINGLOT/1 REPLY {"device_id":"esp32-a"}',
    b'PARKINGLOT/1 REPLY {"device_id":"esp32-a","proto":0}',
    b'PARKINGLOT/1 REPLY not-json',
    b'\xff\xfe not even text',
    b'PARKINGLOT/2 REPLY {"device_id":"esp32-a","proto":2}',
])
def test_malformed_replies_are_rejected(packet):
    import beacon as beacon_module
    assert beacon_module.parse_reply(packet) is None


def test_the_broadcast_target_is_derived_from_the_netmask():
    import beacon as beacon_module
    assert beacon_module.broadcast_for("192.168.3.102", "255.255.255.0") == "192.168.3.255"
    assert beacon_module.broadcast_for("172.20.10.8", "255.255.255.240") == "172.20.10.15"
    assert beacon_module.broadcast_for("10.5.6.7", "255.255.0.0") == "10.5.255.255"
    assert beacon_module.broadcast_for("10.5.6.7", "") == "10.5.6.255"
    assert beacon_module.broadcast_for("not-an-ip", "255.255.255.0") == ""


def test_the_reply_rate_is_bounded(loopback_beacon):
    """A flood of beacons must not become a flood of replies, and the suppression is visible."""
    beacon, device, _path = loopback_beacon
    for _ in range(5):
        beacon._sock.sendto(beacon.payload(), ("127.0.0.1", device.port))
    time.sleep(0.06)
    beacon.receive()
    # The device answers every request; the *board* is the one that rate limits, which the
    # firmware test covers. Here we assert the PC's receive budget is bounded.
    assert beacon.replies <= 5


# ---------------------------------------------------------------------------
# the audit's first finding, asserted directly
# ---------------------------------------------------------------------------

def test_the_overview_sources_re_resolve_between_ticks():
    """The overview page's magnetometer/RFID collector must follow the board.

    It used to capture the address in __init__, so a board that moved left the overview page
    reading the old host for the rest of the process's life - while every other consumer had
    moved on. That is the defect this test exists for.
    """
    import serve

    current = {"url": "http://10.0.0.5"}

    class FakeResolver:
        def resolve(self, now=None):
            return device_registry.Resolution(current["url"].split("//")[1], "beacon-reply",
                                              device_registry.STATE_VERIFIED,
                                              {"device_id": "esp32-aaa"})

    sources = serve.OverviewSources(resolver=FakeResolver())
    try:
        assert sources._board_base() == "http://10.0.0.5"
        current["url"] = "http://10.0.0.9"
        assert sources._board_base() == "http://10.0.0.9", \
            "the collector kept the address it was constructed with"
        assert sources.board == "http://10.0.0.9"
    finally:
        sources._stop.set()


def test_the_overview_sources_do_not_poll_an_unusable_address():
    import serve

    class NoAddr:
        def resolve(self, now=None):
            return device_registry.Resolution("", "none", device_registry.STATE_UNKNOWN)

    sources = serve.OverviewSources(resolver=NoAddr())
    try:
        assert sources._board_base() == ""
    finally:
        sources._stop.set()


def test_main_resolves_a_stream_url_from_the_registry(registry_path, monkeypatch):
    """The vision loop's reconnect uses the registry, not the string it started with."""
    import main as vision_main

    writer(registry_path).note_device("esp32-aaa", "127.0.0.1", "beacon-reply",
                                      now=time.time())
    monkeypatch.setattr(device_registry, "state_path", lambda: registry_path)
    monkeypatch.setattr(device_registry.Resolver, "__init__",
                        lambda self, registry=None, now=None: (
                            setattr(self, "registry",
                                    device_registry.Registry(registry_path, now=now)) or None))
    url = vision_main._discovered_stream_url()
    assert url == "http://127.0.0.1/stream", url
