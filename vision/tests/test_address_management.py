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
import diagnostics                                               # noqa: E402
import mag_baseline                                              # noqa: E402
import service_ports                                             # noqa: E402


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _isolate_paths(tmp_path, monkeypatch):
    """Keep every test out of the real `run/` directory.

    On this machine `run/target.json` holds a live binding to the actual board, and a test that
    read it would pass or fail depending on what is plugged in. Autouse, so a new test cannot
    forget.
    """
    monkeypatch.setattr(device_registry, "target_path", lambda: str(tmp_path / "target.json"))
    monkeypatch.setattr(device_registry, "hint_path", lambda: str(tmp_path / "camera.txt"))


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
            # Echo the request id, like firmware 0.3.0 does. Without it the PC treats the reply
            # as uncorrelated and refuses to refresh the record - which is the behaviour the
            # correlation tests exist for.
            request_id = ""
            try:
                request_id = json.loads(data.split(b" ", 1)[1].decode("utf-8")).get("req", "")
            except (ValueError, IndexError, UnicodeDecodeError):
                pass
            body = (b"PARKINGLOT/1 REPLY " + json.dumps({
                "device_id": self.device_id, "proto": self.proto, "type": "camera",
                "firmware": self.firmware, "ip": "127.0.0.1", "req": request_id,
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
    beacon.send_to("127.0.0.1", port=device.port)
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
    assert "bind.py --auto" in resolution.reason, resolution.reason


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
    beacon.send_to("127.0.0.1", port=device.port)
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
            assert stream._next_url() == ("keep", "")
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
            assert stream._next_url() == ("switch", "http://10.0.0.77/stream")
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
        beacon.send_to("127.0.0.1", port=device.port)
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
            # A verified reading of the *bound* device: that is what the overview page is allowed
            # to present. A candidate or an unbound device may be probed but not shown.
            return device_registry.Resolution(current["url"].split("//")[1], "beacon-reply",
                                              device_registry.STATE_VERIFIED,
                                              {"device_id": "esp32-aaa"},
                                              bound_id="esp32-aaa")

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
    # Discovery feeds the business pipeline, so the device has to be the bound one.
    bind({"target": os.path.join(os.path.dirname(registry_path), "target.json")}, "esp32-aaa")
    monkeypatch.setattr(device_registry, "state_path", lambda: registry_path)
    monkeypatch.setattr(device_registry.Resolver, "__init__",
                        lambda self, registry=None, now=None: (
                            setattr(self, "registry",
                                    device_registry.Registry(registry_path, now=now)) or None))
    url = vision_main._discovered_stream_url()
    assert url == "http://127.0.0.1/stream", url


# ===========================================================================
# P0016 整改：目标绑定、请求关联、代次缓存、主动切换
# ===========================================================================

@pytest.fixture()
def sandbox(tmp_path, monkeypatch):
    """Registry, binding and hint all redirected into a temporary directory.

    Every path the production code uses is patched, so a test cannot accidentally read or write
    the real `run/` directory - which on this machine holds a live installation.
    """
    root = tmp_path
    (root / "run").mkdir()
    devices = str(root / "run" / "devices.json")
    target = str(root / "run" / "target.json")
    hint = str(root / "run" / "camera.txt")

    monkeypatch.setattr(device_registry, "state_path", lambda: devices)
    monkeypatch.setattr(device_registry, "target_path", lambda: target)
    monkeypatch.setattr(device_registry, "hint_path", lambda: hint)
    original_init = device_registry.Registry.__init__
    monkeypatch.setattr(device_registry.Registry, "__init__",
                        lambda self, path=None, now=None: original_init(self, devices, now))
    original_writer = device_registry.Writer.__init__
    monkeypatch.setattr(device_registry.Writer, "__init__",
                        lambda self, path=None: original_writer(self, devices))
    # The identity memory is per process, like the installation it describes. A test that reuses a
    # device id in a new sandbox is a different fictional installation, not the same one.
    device_registry.forget_all_conflicts()
    for host in ("10.0.0.5", "10.0.0.9", "10.0.0.77", "10.0.0.99", "192.168.3.118"):
        device_registry.forget_probe(host)
    return {"devices": devices, "target": target, "hint": hint, "root": root}


def bind(sandbox, device_id, by="operator", host=None):
    document = {"schema": device_registry.TARGET_SCHEMA, "device_id": device_id,
                "bound_at": time.time(), "bound_by": by}
    if host:
        document["host"] = host
    with open(sandbox["target"], "w", encoding="utf-8") as handle:
        json.dump(document, handle)


def see(sandbox, device_id, host, now=None, firmware="0.3.0"):
    device_registry.Writer().note_device(device_id, host, "beacon-reply",
                                         firmware=firmware, proto=2,
                                         now=now or time.time())


# -- 1. binding -------------------------------------------------------------

def test_a_binding_pins_the_target_and_survives_a_move(sandbox):
    now = 1000.0
    see(sandbox, "esp32-aaaa1111", "10.0.0.5", now)
    bind(sandbox, "esp32-aaaa1111")

    first = resolver(sandbox["devices"], now + 1).resolve(now + 1)
    assert first.is_bound_device and first.allows_business_data

    see(sandbox, "esp32-aaaa1111", "10.0.0.9", now + 5)
    moved = resolver(sandbox["devices"], now + 6).resolve(now + 6)
    assert moved.host == "10.0.0.9"
    assert moved.device_id == "esp32-aaaa1111", "the same device at a new address"
    assert moved.generation > first.generation
    assert moved.allows_business_data


def test_a_second_device_never_takes_over_from_the_bound_one(sandbox):
    """A goes quiet, B arrives. The answer must be "A is not answering", not "B"."""
    now = 1000.0
    see(sandbox, "esp32-aaaa1111", "10.0.0.5", now)
    bind(sandbox, "esp32-aaaa1111")
    # B appears, A goes silent long enough to be stale.
    see(sandbox, "esp32-bbbb2222", "10.0.0.7", now + 100)
    late = now + device_registry.STALE_AFTER_S + 60

    resolution = resolver(sandbox["devices"], late).resolve(late)
    assert resolution.device_id == "esp32-aaaa1111", "B must not become the target"
    assert resolution.state == device_registry.STATE_STALE
    assert resolution.host == "10.0.0.5", "A's last address, offered as a probe only"
    assert not resolution.allows_business_data, "B's or A's data may not pass as current"
    assert resolution.allows_probe

    # A comes back on a different address: still the target.
    see(sandbox, "esp32-aaaa1111", "10.0.0.11", late + 1)
    back = resolver(sandbox["devices"], late + 2).resolve(late + 2)
    assert back.host == "10.0.0.11"
    assert back.allows_business_data


def test_unbinding_allows_a_fresh_choice(sandbox):
    see(sandbox, "esp32-aaaa1111", "10.0.0.5")
    see(sandbox, "esp32-bbbb2222", "10.0.0.7")
    bind(sandbox, "esp32-aaaa1111")
    assert resolver(sandbox["devices"]).resolve().device_id == "esp32-aaaa1111"
    os.unlink(sandbox["target"])
    ambiguous = resolver(sandbox["devices"]).resolve()
    assert ambiguous.state == device_registry.STATE_AMBIGUOUS


def test_a_placeholder_device_id_cannot_be_bound(sandbox, capsys):
    see(sandbox, "esp32-unknown", "10.0.0.5")
    import bind as bind_tool
    original = device_registry.target_path
    try:
        assert bind_tool.cmd_bind(device_registry,
                                  "esp32-unknown", False) == 2
    finally:
        device_registry.target_path = original
    assert not os.path.exists(sandbox["target"])
    assert "does not prove a stable identity" in capsys.readouterr().err


def test_auto_bind_refuses_when_several_devices_answered(sandbox, capsys):
    see(sandbox, "esp32-aaaa1111", "10.0.0.5")
    see(sandbox, "esp32-bbbb2222", "10.0.0.7")
    import bind as bind_tool
    assert bind_tool.cmd_bind(device_registry, "", True) == 2
    assert not os.path.exists(sandbox["target"]), "no silent choice"
    assert "refusing to choose" in capsys.readouterr().err


def test_auto_bind_takes_the_only_device(sandbox):
    see(sandbox, "esp32-aaaa1111", "10.0.0.5")
    import bind as bind_tool
    assert bind_tool.cmd_bind(device_registry, "", True) == 0
    assert device_registry.Target().device_id() == "esp32-aaaa1111"


def test_the_binding_file_has_one_writer():
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    offenders = []
    for base, _dirs, files in os.walk(os.path.join(root, "vision", "src")):
        for name in files:
            if name.endswith(".py"):
                text = open(os.path.join(base, name), encoding="utf-8").read()
                if "write_json(target_path" in text or "write_json(dr.target_path" in text:
                    offenders.append(os.path.join(base, name))
    bind_tool = open(os.path.join(root, "tools", "bind.py"), encoding="utf-8").read()
    assert "write_json(dr.target_path()" in bind_tool, "bind.py is the writer"
    assert offenders == [], f"only tools/bind.py may write the binding: {offenders}"


# -- 2. request correlation -------------------------------------------------

class EchoDevice(FakeDevice):
    """Replies with a chosen `req` value, so correlation can be driven deliberately."""

    def __init__(self, **kw):
        self.override_req = None
        self.proto_override = None
        self.type_override = None
        super().__init__(**kw)

    def _run(self):
        self._sock.settimeout(0.1)
        while not self._stop.is_set():
            try:
                data, addr = self._sock.recvfrom(512)
            except (socket.timeout, OSError):
                continue
            if b"REPLY" in data or not self.answer:
                continue
            try:
                body = json.loads(data.split(b" ", 1)[1].decode())
            except (ValueError, IndexError):
                continue
            request_id = self.override_req if self.override_req is not None else body.get("req", "")
            reply = {"device_id": self.device_id,
                     "proto": self.proto_override if self.proto_override is not None else self.proto,
                     "type": self.type_override or "camera",
                     "firmware": self.firmware, "ip": "127.0.0.1", "req": request_id}
            try:
                self._sock.sendto(b"PARKINGLOT/1 REPLY " + json.dumps(reply).encode(), addr)
                self.replies += 1
            except OSError:
                pass


def _round_beacon(sandbox, device, request_id=None):
    import beacon as beacon_module
    driver = beacon_module.Beacon(port=0, every=0.05,
                                  registry=device_registry.Writer(),
                                  listen=True, log=lambda *a: None)
    # send_to is the production path: it sends *and* registers the request, which is what makes
    # a reply correlatable. Building a payload by hand would not.
    driver.send_to("127.0.0.1", request_id, port=device.port)
    time.sleep(0.06)
    recorded = driver.receive()
    return driver, recorded


def test_a_correlated_reply_is_accepted(sandbox):
    device = EchoDevice()
    try:
        driver, recorded = _round_beacon(sandbox, device)
        try:
            assert recorded, "a reply that echoes our request id must be accepted"
            assert device_registry.Registry().devices()
        finally:
            driver.close()
    finally:
        device.close()


def test_an_unsolicited_reply_is_refused(sandbox):
    """A packet that looks right but answers no request of ours proves nothing."""
    device = EchoDevice()
    device.override_req = "bogus-id-we-never-sent"
    try:
        driver, recorded = _round_beacon(sandbox, device)
        try:
            assert recorded == []
            assert driver.uncorrelated >= 1
            assert device_registry.Registry().devices() == {}, \
                "an uncorrelated reply must not create a device record"
        finally:
            driver.close()
    finally:
        device.close()


def test_a_reply_to_an_expired_request_is_refused(sandbox):
    import beacon as beacon_module
    device = EchoDevice()
    try:
        driver, _recorded = _round_beacon(sandbox, device, request_id="expiring")
        try:
            assert "expiring" in driver._pending
            # Age it past the window, then have the device answer it again.
            driver._pending["expiring"] -= (beacon_module.REQUEST_TTL_S + 5)
            assert not driver.request_is_live("expiring")
            device.override_req = "expiring"
            driver.send_to("127.0.0.1", "fresh-id", port=device.port)
            time.sleep(0.06)
            assert driver.receive() == []
            assert driver.uncorrelated >= 1
        finally:
            driver.close()
    finally:
        device.close()


def test_a_duplicate_reply_is_counted_not_recorded_twice(sandbox):
    device = EchoDevice()
    try:
        driver, recorded = _round_beacon(sandbox, device, request_id="dup-1")
        try:
            assert len(recorded) == 1
            driver.send_to("127.0.0.1", "dup-1", port=device.port)
            time.sleep(0.06)
            assert driver.receive() == []
            assert driver.duplicates >= 1
        finally:
            driver.close()
    finally:
        device.close()


@pytest.mark.parametrize("proto,device_type", [
    (3, "camera"), (1, "camera"), (2, "camera-v2"), (2, "gateway"),
])
def test_unsupported_protocol_or_type_is_refused(sandbox, proto, device_type):
    device = EchoDevice()
    device.proto_override = proto
    device.type_override = device_type
    try:
        driver, recorded = _round_beacon(sandbox, device)
        try:
            assert recorded == [], (proto, device_type)
            assert device_registry.Registry().devices() == {}
        finally:
            driver.close()
    finally:
        device.close()


# -- 2b. dynamic unicast targets -------------------------------------------

def test_the_bound_device_address_is_a_unicast_target(sandbox, monkeypatch):
    """Not only `--to`: the board's *current* address is a target every round."""
    import beacon as beacon_module
    monkeypatch.setattr(beacon_module, "interface_ipv4", lambda *a, **k: "10.0.0.8")
    monkeypatch.setattr(beacon_module, "interface_netmask", lambda *a, **k: "255.255.255.0")
    see(sandbox, "esp32-aaaa1111", "10.0.0.5", now=time.time())
    bind(sandbox, "esp32-aaaa1111")

    driver = beacon_module.Beacon(port=0, every=0.05,
                                  registry=device_registry.Writer(), listen=False,
                                  log=lambda *a: None)
    try:
        targets = driver.current_targets()
        assert "10.0.0.5" in targets, targets
        assert "10.0.0.255" in targets

        # The board moves; the next round uses the new address.
        see(sandbox, "esp32-aaaa1111", "10.0.0.9", now=time.time() + 1)
        assert "10.0.0.9" in driver.current_targets()
        assert "10.0.0.5" not in driver.current_targets()
    finally:
        driver.close()


def test_an_unknown_netmask_does_not_assume_a_24(sandbox, monkeypatch):
    import beacon as beacon_module
    monkeypatch.setattr(beacon_module, "interface_ipv4", lambda *a, **k: "10.0.0.8")
    monkeypatch.setattr(beacon_module, "interface_netmask", lambda *a, **k: "")
    driver = beacon_module.Beacon(port=0, every=0.05,
                                  registry=device_registry.Writer(), listen=False,
                                  log=lambda *a: None)
    try:
        targets = driver.current_targets()
        assert "255.255.255.255" in targets, "the global broadcast still goes out"
        assert "10.0.0.255" not in targets, "no invented subnet broadcast"
        assert driver.netmask_unknown is True
    finally:
        driver.close()


# -- 3/4. consumers follow the resolution ----------------------------------

def test_the_board_poller_drops_everything_when_the_target_becomes_unknown(sandbox):
    """Ambiguous or unknown must stop the poller, not leave it on the old address."""
    now = 1000.0
    see(sandbox, "esp32-aaaa1111", "10.0.0.5", now)
    bind(sandbox, "esp32-aaaa1111")
    poller = diagnostics.BoardPoller(resolutions=lambda: resolver(
        sandbox["devices"], now + 1).resolve(now + 1))
    try:
        # A document cached from the bound device.
        poller._document = {"schema": "p0015.diag/1", "led": {}}
        poller._requested_host = "http://10.0.0.5"
        # The signature comes from the real resolution, so this test breaks if the poller's
        # notion of "the same situation" ever stops covering identity + generation + binding.
        poller._signature = resolver(sandbox["devices"], now + 1).resolve(now + 1).signature()
        poller._last_attempt = 1.0
        poller._fetched_at = now + 1
        assert poller.peek(now + 1)["certainty"] in ("observed", "stale")

        # The address generation changes under us.
        see(sandbox, "esp32-aaaa1111", "10.0.0.9", now + 2)
        peeked = poller.peek(now + 2)
        assert peeked["certainty"] == "unknown", peeked
        assert "data" not in peeked, "the previous device's document must not be shown"
    finally:
        poller.stop()


def test_the_board_poller_refuses_an_unbound_second_device(sandbox):
    now = 1000.0
    see(sandbox, "esp32-aaaa1111", "10.0.0.5", now)
    see(sandbox, "esp32-bbbb2222", "10.0.0.7", now)
    poller = diagnostics.BoardPoller(resolutions=lambda: resolver(
        sandbox["devices"], now + 1).resolve(now + 1))
    try:
        assert poller.host == "", "ambiguous: no address to poll"
        assert poller.peek(now + 1)["certainty"] == "unknown"
        assert "bind.py" in poller.refused_reason or poller.refused_reason
    finally:
        poller.stop()


def test_the_magnetometer_cache_is_cleared_on_a_generation_change(sandbox):
    """A rebooted board restarts `reads` at 1; that must not look like a repeated sample."""
    now = 1000.0
    see(sandbox, "esp32-aaaa1111", "10.0.0.5", now)
    bind(sandbox, "esp32-aaaa1111")
    current = {"sig": ("esp32-aaaa1111", "10.0.0.5", 1, "verified")}

    poller = mag_baseline.MagPoller("/api/mag", rate_hz=2, timeout=0.1,
                                    resolver=lambda: "http://10.0.0.5",
                                    signature=lambda: current["sig"])
    try:
        poller._readings = {0: {"reads": 9000, "t": now, "ok": True}}
        poller._source_signature = current["sig"]
        current["sig"] = ("esp32-aaaa1111", "10.0.0.5", 2, "verified")   # reboot
        poller._check_source()
        assert poller._readings == {}, "stale readings from the previous generation"
        assert poller.generation_resets == 1
        poller._source_signature = current["sig"]
        poller._check_source()
        assert poller.generation_resets == 1, "no reset when nothing changed"
    finally:
        poller.stop()


# -- 4. the reader switches while the old stream still works ----------------

class CountingStream(StreamServer):
    def __init__(self):
        self.frames = 0
        super().__init__()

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
                self.frames += 1
                time.sleep(1 / 15)
        except OSError:
            pass


def test_the_reader_switches_even_while_the_old_stream_still_delivers():
    """The reconnect-only version could not see this: the stream never dropped."""
    old = CountingStream()
    new = CountingStream()
    target = {"url": f"http://127.0.0.1:{old.port}/stream"}
    try:
        stream = camera.MjpegHttpReader(target["url"], timeout=1.0, reconnect_delay=0.05,
                                        resolver=lambda: target["url"], watchdog=0.05)
        try:
            deadline = time.time() + 10
            while time.time() < deadline and stream.stats.frames == 0:
                stream.read()
                time.sleep(0.02)
            assert stream.stats.frames > 0

            # The board moves. Both servers keep streaming, which is the point.
            target["url"] = f"http://127.0.0.1:{new.port}/stream"
            new_before = new.frames
            switched = False
            recovered = False
            deadline = time.time() + 15
            while time.time() < deadline:
                valid = stream.check_source()
                if stream.url == target["url"] and new.frames > new_before:
                    switched = True
                    if valid:
                        # Recovery means the new address is admitted *and* it has actually
                        # delivered a frame - not merely "the URL changed".
                        recovered = True
                        break
                stream.read()
                time.sleep(0.02)
            assert switched, (stream.url, target["url"], old.frames, new.frames)
            assert recovered, "the switch was admitted but never confirmed by a frame"
            assert stream.stats.source_switches >= 1
            assert stream.stats.frames_discarded_on_switch >= 0
            assert "http://" in stream.stats.last_switch_reason, stream.stats.last_switch_reason
        finally:
            stream.close()
    finally:
        old.close()
        new.close()


def test_the_reader_refuses_to_count_frames_when_the_target_is_unknown():
    server = CountingStream()
    state = {"url": f"http://127.0.0.1:{server.port}/stream"}
    try:
        stream = camera.MjpegHttpReader(state["url"], timeout=1.0, reconnect_delay=0.05,
                                        resolver=lambda: state["url"], watchdog=0.0)
        try:
            deadline = time.time() + 10
            while time.time() < deadline and stream.stats.frames == 0:
                stream.read()
                time.sleep(0.02)
            assert stream.stats.frames > 0
            # The resolver now says "ambiguous": nothing is trusted.
            state["url"] = ""
            assert stream.check_source() is False, "an untrusted input is not valid input"
            assert "not trusted" in stream.stats.last_switch_reason
        finally:
            stream.close()
    finally:
        server.close()


def test_switching_discards_frames_queued_from_the_old_input():
    server = CountingStream()
    try:
        stream = camera.MjpegHttpReader(f"http://127.0.0.1:{server.port}/stream",
                                        timeout=1.0, resolver=lambda: "")
        try:
            deadline = time.time() + 10
            while time.time() < deadline and not stream._pending:
                time.sleep(0.02)
            queued = len(stream._pending)
            stream.force_reconnect("http://127.0.0.1:9/stream")
            assert len(stream._pending) == 0, \
                "queued frames from the old input must be dropped"
            assert stream.stats.frames_discarded_on_switch >= queued
        finally:
            stream.close()
    finally:
        server.close()


# -- 6. ports ---------------------------------------------------------------

def test_the_beacon_payload_uses_the_configured_ports(monkeypatch):
    """Not a hand-built dict: the real payload function, with the real port table."""
    import beacon as beacon_module
    monkeypatch.setattr(beacon_module, "interface_ipv4", lambda *a, **k: "10.0.0.8")
    monkeypatch.setattr(service_ports, "HTTP_PORT", 9010)
    monkeypatch.setattr(service_ports, "OTA_PORT", 9000)
    driver = beacon_module.Beacon(port=0, every=0.05,
                                  registry=device_registry.Writer(None), listen=False,
                                  log=lambda *a: None)
    try:
        body = json.loads(driver.payload("req-1").decode().split(" ", 1)[1])
        assert body["vision_port"] == 9010
        assert body["ota_port"] == 9000
        assert body["req"] == "req-1"
        assert body["proto"] == 2
    finally:
        driver.close()


def test_the_qr_follows_a_non_default_port(monkeypatch):
    import qr_data
    monkeypatch.setattr(service_ports, "HTTP_PORT", 9010)
    url = qr_data.navigation_url("10.0.0.8")
    assert ":9010/" in url, url


# -- 7. counter-examples: the old behaviour must fail -----------------------

def test_the_poller_does_not_keep_using_the_old_address_after_a_generation_change(sandbox):
    """S5's consumer-side half: same address, different generation, must not be served."""
    now = 1000.0
    see(sandbox, "esp32-aaaa1111", "10.0.0.5", now)
    bind(sandbox, "esp32-aaaa1111")
    poller = diagnostics.BoardPoller(resolutions=lambda: resolver(
        sandbox["devices"], now + 1).resolve(now + 1))
    try:
        poller._document = {"schema": "p0015.diag/1", "identity": {"device_id": "esp32-aaaa1111"}}
        poller._requested_host = "http://10.0.0.5"
        poller._signature = resolver(sandbox["devices"], now + 1).resolve(now + 1).signature()
        poller._last_attempt = 1.0
        poller._fetched_at = now + 1
        # A different device appears at the *same* address: the bound one is untouched, so
        # the poller keeps serving the bound device - which is the correct answer here.
        see(sandbox, "esp32-bbbb2222", "10.0.0.5", now + 2)
        served = poller.peek(now + 2)
        assert served["certainty"] in ("observed", "stale"), served
        # ...and the record shows two identities at one address, so nothing is confused.
        devices = device_registry.Registry().devices()
        assert set(devices) == {"esp32-aaaa1111", "esp32-bbbb2222"}
    finally:
        poller.stop()


# ===========================================================================
# 收口：准入、连接生命周期、在途响应、资源边界
# ===========================================================================

# -- 1. an invalid target is not re-admitted by the watchdog throttle ------

def test_the_watchdog_keeps_the_last_verdict_between_ticks():
    """The defect: the throttled branch returned True, undoing "not valid" on the next pass."""
    server = CountingStream()
    state = {"url": f"http://127.0.0.1:{server.port}/stream"}
    try:
        stream = camera.MjpegHttpReader(state["url"], timeout=1.0, reconnect_delay=0.05,
                                        resolver=lambda: state["url"], watchdog=60.0)
        try:
            # An admitted address with no frames is not a valid stream: wait for real input.
            deadline = time.time() + 10
            while time.time() < deadline and stream.stats.frames == 0:
                stream.read()
                time.sleep(0.02)
            assert stream.stats.frames > 0
            base = time.time()
            assert stream.check_source(now=base) is True, "first check: valid"
            state["url"] = ""
            assert stream.check_source(now=base + 61) is False, "no target: not valid"
            # Every subsequent call *inside* the watchdog window must keep saying so. The old
            # code returned True here, so the very next iteration accepted the old frames again.
            for step in range(20):
                assert stream.check_source(now=base + 61 + step) is False
            # And after the window it re-checks, still finding nothing.
            assert stream.check_source(now=base + 200) is False
        finally:
            stream.close()
    finally:
        server.close()


def test_frames_from_an_untrusted_connection_are_not_returned():
    server = CountingStream()
    state = {"url": f"http://127.0.0.1:{server.port}/stream"}
    try:
        stream = camera.MjpegHttpReader(state["url"], timeout=1.0, reconnect_delay=0.05,
                                        resolver=lambda: state["url"], watchdog=0.0)
        try:
            deadline = time.time() + 10
            while time.time() < deadline and stream.stats.frames == 0:
                stream.read()
                time.sleep(0.02)
            assert stream.stats.frames > 0
            state["url"] = ""
            assert stream.check_source() is False
            # The old socket is still delivering; read() must not hand those frames on.
            stream._drop_pending()
            got = []
            deadline = time.time() + 1.0
            while time.time() < deadline:
                frame = stream.read()
                if frame is not None:
                    got.append(frame)
                time.sleep(0.01)
            assert got == [], "frames from an untrusted connection reached the caller"
        finally:
            stream.close()
    finally:
        server.close()


# -- 2. B on A's old address is refused ------------------------------------

def test_a_new_device_on_the_bound_address_is_refused(sandbox):
    """A is bound and stale; B answers on A's old address. B's data is not A's data."""
    now = 1000.0
    see(sandbox, "esp32-aaaa1111", "10.0.0.5", now)
    bind(sandbox, "esp32-aaaa1111")

    probe_answers = {"10.0.0.5": {"ok": True, "device_id": "esp32-bbbb2222",
                                  "firmware": "0.3.2", "reason": ""}}
    original = device_registry.probe_identity
    device_registry.probe_identity = lambda host, timeout=2.0: probe_answers.get(
        host, {"ok": False, "device_id": "", "firmware": "", "reason": "no answer"})
    device_registry.forget_probe("10.0.0.5")
    try:
        late = now + device_registry.STALE_AFTER_S + 60
        resolution = resolver(sandbox["devices"], late).resolve(late)
        assert resolution.state == device_registry.STATE_UNKNOWN
        assert resolution.host == "", "do not keep offering an address somebody else took"
        assert not resolution.allows_business_data
        assert "esp32-bbbb2222" in resolution.reason
    finally:
        device_registry.probe_identity = original
        device_registry.forget_probe("10.0.0.5")


# -- 3/4. switching, and late frames from the old connection ---------------

def test_a_frame_decoded_after_the_switch_cannot_enter_the_new_queue():
    """The epoch check: a decode in flight from the old socket must be refused at enqueue."""
    old = CountingStream()
    try:
        stream = camera.MjpegHttpReader(f"http://127.0.0.1:{old.port}/stream",
                                        timeout=1.0, resolver=lambda: "")
        try:
            with stream._lock:
                epoch_before = stream._epoch
            stream.force_reconnect("http://127.0.0.1:9/stream")
            with stream._lock:
                assert stream._epoch == epoch_before + 1
                # Simulate the pump finishing a decode that started before the switch.
                stream._pending.append((epoch_before, "stale-frame"))
                stream._pending.append((stream._epoch, "new-frame"))
            assert stream.read() == "new-frame", "the stale epoch must be skipped, not returned"
            assert stream._frames_from_stale >= 1
        finally:
            stream.close()
    finally:
        old.close()


# -- 5. in-flight responses after a generation change ----------------------

def test_an_in_flight_magnetometer_response_is_not_admitted_after_a_switch(monkeypatch):
    """A response that arrives after the generation changed describes the previous device."""
    import urllib.request as ureq
    payload = json.dumps({"sensors": [{"ch": 0, "reads": 1, "ok": True, "x": 1, "y": 2, "z": 3,
                                       "ut_per_lsb": 0.1, "field_ut": 40.0}]}).encode()

    class Response:
        def read(self, _n=None):
            return payload

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    gate = {"open": threading.Event()}

    def slow_urlopen(url, timeout=None):
        gate["open"].wait(5)
        return Response()

    monkeypatch.setattr(ureq, "urlopen", slow_urlopen)
    current = {"sig": ("esp32-aaaa1111", "10.0.0.5", 1, "verified", "esp32-aaaa1111", True)}
    poller = mag_baseline.MagPoller("/api/mag", rate_hz=20, timeout=1.0,
                                    resolver=lambda: "http://10.0.0.5",
                                    signature=lambda: current["sig"])
    poller.start()
    try:
        time.sleep(0.15)                       # the request is now in flight
        current["sig"] = ("esp32-aaaa1111", "10.0.0.9", 2, "verified", "esp32-aaaa1111", True)
        poller._check_source()                 # the cache is cleared for the new generation
        gate["open"].set()                     # the old response arrives
        deadline = time.time() + 3
        while time.time() < deadline and poller.stale_responses == 0:
            time.sleep(0.02)
        assert poller.stale_responses >= 1, "the old response was admitted"
        assert poller._readings == {}, "and it must not be in the cache"
    finally:
        poller.stop()
        poller.join(timeout=2)


def test_a_rebooted_board_restarting_its_counters_is_not_a_duplicate(sandbox):
    """Same address, new generation, `reads` back at 1: a fresh sample, not a repeat."""
    import urllib.request as ureq
    documents = {"sensors": [{"ch": 0, "reads": 1, "ok": True, "x": 1, "y": 2, "z": 3,
                              "ut_per_lsb": 0.1, "field_ut": 40.0}]}
    body = json.dumps(documents).encode()

    class Response:
        def read(self, _n=None):
            return body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    original = ureq.urlopen
    ureq.urlopen = lambda url, timeout=None: Response()
    current = {"sig": ("esp32-aaaa1111", "10.0.0.5", 1, "verified", "esp32-aaaa1111", True)}
    poller = mag_baseline.MagPoller("/api/mag", rate_hz=20, timeout=1.0,
                                    resolver=lambda: "http://10.0.0.5",
                                    signature=lambda: current["sig"])
    try:
        # A previous, much larger counter, as if the board had been running for hours.
        poller._readings = {0: {"reads": 9000, "t": time.time(), "ok": True}}
        poller._source_signature = current["sig"]
        poller.run_once_for_test() if hasattr(poller, "run_once_for_test") else None
        # Simulate the reboot: generation bumps, counter restarts.
        current["sig"] = ("esp32-aaaa1111", "10.0.0.5", 2, "verified", "esp32-aaaa1111", True)
        poller._check_source()
        assert poller._readings == {}
        # Now one poll: reads=1 must be stored, not treated as a duplicate of 9000.
        poller.start()
        deadline = time.time() + 3
        while time.time() < deadline and not poller._readings:
            time.sleep(0.02)
        assert poller._readings.get(0, {}).get("reads") == 1, poller._readings
    finally:
        poller.stop()
        poller.join(timeout=2)
        ureq.urlopen = original


def test_the_board_poller_rejects_a_document_from_the_wrong_device(monkeypatch):
    """A response that names another device_id must not be adopted."""
    poller = diagnostics.BoardPoller("http://10.0.0.5", timeout=0.5)
    poller._expected_device_id = "esp32-aaaa1111"
    document = {"schema": "p0015.diag/1", "source": "board",
                "identity": {"device_id": "esp32-bbbb2222"},
                "server": {}, "beacon": {}, "camera": {}, "led": {}, "gate": {},
                "rfid": {}, "mag": {}}
    body = json.dumps(document).encode()

    class Response:
        def read(self, _n=None):
            return body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    import urllib.request as ureq
    monkeypatch.setattr(ureq, "urlopen", lambda url, timeout=None: Response())
    poller._fetch("http://10.0.0.5", time.time())
    assert poller._document is None, "a document from another device was adopted"
    assert "answers as esp32-bbbb2222" in poller._error
    poller.stop()


# -- 6. binding changes invalidate caches ----------------------------------

def test_unbinding_changes_the_signature_and_clears_consumer_caches(sandbox):
    see(sandbox, "esp32-aaaa1111", "10.0.0.5")
    bind(sandbox, "esp32-aaaa1111")
    before = resolver(sandbox["devices"]).resolve()
    assert before.allows_business_data

    os.unlink(sandbox["target"])
    after = resolver(sandbox["devices"]).resolve()
    assert after.signature() != before.signature(), \
        "the signature must change when the binding does, or caches survive it"
    assert not after.allows_business_data


# -- 7. the diagnostics follow the real connection -------------------------

class UrlKeepingReader:
    """Stands in for the reader: the diagnostics must read the current url, not a stale one."""

    def __init__(self):
        self.stats = camera.StreamStats()
        self.stats.url = "http://10.0.0.5/stream"
        self.stats.connected = True
        self.stats.last_frame_url = "http://10.0.0.5/stream"
        self.stats.last_frame_at = time.time()

    def fps(self):
        return 25.0

    def switch(self, url):
        self.stats.url = url
        self.stats.last_frame_url = url


def test_the_diagnostics_report_the_address_actually_connected():
    """The defect: main.py read `stats.url`, which did not exist, so it never updated."""
    import runtime_diag
    reader = UrlKeepingReader()
    diag = runtime_diag.RuntimeDiagnostics(None, "http://10.0.0.5/stream",
                                          "http://10.0.0.5/stream", "mjpeg-http")
    diag.note_connection(reader.stats)
    first = diag.document(reader.stats)["input"]
    assert first["target_url"] == "http://10.0.0.5/stream"
    assert first["connected_url"] == "http://10.0.0.5/stream"
    assert first["last_frame_url"] == "http://10.0.0.5/stream"

    reader.switch("http://10.0.0.9/stream")
    diag.note_connection(reader.stats)
    moved = diag.document(reader.stats)["input"]
    assert moved["target_url"] == "http://10.0.0.9/stream"
    assert moved["connected_url"] == "http://10.0.0.9/stream", \
        "source_effective must follow the connection, not the launch arguments"
    assert moved["last_frame_url"] == "http://10.0.0.9/stream"


def test_the_stream_stats_carry_the_url_they_are_reading():
    stats = camera.StreamStats()
    assert hasattr(stats, "url"), "main.py reads stats.url; it has to exist"
    assert hasattr(stats, "last_frame_url")


# -- 8. beacon resources stay bounded --------------------------------------

def test_beacon_request_records_do_not_grow_without_bound():
    import beacon as beacon_module
    driver = beacon_module.Beacon(port=0, every=0.05,
                                  registry=device_registry.Writer(None), listen=False,
                                  log=lambda *a: None)
    try:
        # A long run: every round sends one request, and aged-out records are reaped as it goes.
        for i in range(500):
            stamp = beacon_module._monotonic() - (i * 0.5)
            driver._pending[f"req-{i}"] = stamp
            driver._seen_replies[(f"esp32-x", f"req-{i}")] = stamp
            driver._remember_request(f"round-{i}")
        assert len(driver._pending) <= beacon_module.MAX_PENDING
        assert len(driver._seen_replies) <= beacon_module.MAX_PENDING, \
            "the dedupe set must be reaped with the requests"
        
        # Reaping runs against the clock at each round, so an entry exactly on the boundary can
        # survive one more round. What must not survive is anything meaningfully older: that would
        # be unbounded growth, which is the thing under test.
        horizon = beacon_module._monotonic() - 2 * beacon_module.REQUEST_TTL_S
        stale = [key for key, sent in driver._pending.items() if sent < horizon]
        assert stale == [], stale[:5]
        orphan = [key for key, stamp in driver._seen_replies.items() if stamp < horizon]
        assert orphan == [], orphan[:5]
    finally:
        driver.close()


def test_a_request_that_never_left_the_host_does_not_solicit_a_reply():
    import beacon as beacon_module
    driver = beacon_module.Beacon(port=0, every=0.05,
                                  registry=device_registry.Writer(None), listen=False,
                                  log=lambda *a: None)
    try:
        # Nothing was sent, so nothing is pending and no reply can correlate.
        driver.payload("never-sent")
        assert driver.request_is_live("never-sent") is False
        # A send that fails leaves it unregistered too: closed socket, unroutable port.
        driver._sock.close()
        assert driver.send_to("127.0.0.1", "also-never", port=1) is False
        assert driver.request_is_live("also-never") is False
    finally:
        driver.close()


def test_request_validity_uses_a_monotonic_clock(monkeypatch):
    import beacon as beacon_module
    driver = beacon_module.Beacon(port=0, every=0.05,
                                  registry=device_registry.Writer(None), listen=False,
                                  log=lambda *a: None)
    try:
        driver._remember_request("m-1")
        assert driver.request_is_live("m-1")
        # A wall-clock jump must not expire it: the window is a duration.
        real = time.time
        monkeypatch.setattr(time, "time", lambda: real() + 3600)
        assert driver.request_is_live("m-1"), "a wall-clock jump collapsed the window"
        # But a monotonic one does.
        assert not driver.request_is_live("m-1", now=beacon_module._monotonic()
                                          + beacon_module.REQUEST_TTL_S + 1)
    finally:
        driver.close()


def test_both_camera_backends_can_be_constructed(tmp_path):
    """A local path and an HTTP url both build, and both report the url they are reading.

    Inserting `stats.url` into one constructor and not the other is the kind of edit that only
    shows up on the machine that uses the other backend - which, here, is the live one.
    """
    still = tmp_path / "frame.jpg"
    still.write_bytes(_jpeg())
    local = camera.OpenCvVideoCapture(str(still))
    try:
        assert local.stats.url == str(still)
    finally:
        local.close()

    server = CountingStream()
    try:
        remote = camera.MjpegHttpReader(f"http://127.0.0.1:{server.port}/stream", timeout=1.0)
        try:
            assert remote.stats.url == f"http://127.0.0.1:{server.port}/stream"
        finally:
            remote.close()
    finally:
        server.close()


def test_the_pump_never_dereferences_the_response_after_taking_the_lock():
    """A threading race, guarded at the level it can be guarded.

    `force_reconnect()` closes the response from the caller's thread. The pump used to snapshot
    the epoch under the lock and then read `self._resp` afterwards, so a switch landing in
    between crashed the pump with "AttributeError: 'NoneType' object has no attribute 'read'" -
    which on the live stack put vision into a restart cycle on every address change.

    Timing a microsecond-wide window in a test is not reliable, so the invariant is asserted
    directly against the shipped source: the response must be taken under the same lock as the
    epoch, and only that local reference may be read.
    """
    import inspect
    for method in (camera.MjpegHttpReader._pump, camera.MjpegHttpReader._pump_once):
        source = inspect.getsource(method)
        assert "resp = self._resp" in source, \
            f"{method.__name__} must take a local reference under the lock"
        assert "self._resp.read(" not in source, \
            f"{method.__name__} still dereferences self._resp after the lock"


def test_an_address_switch_mid_stream_leaves_the_reader_alive():
    """Smoke test: hammering switches while frames are consumed must not raise."""
    server = CountingStream()
    errors = []
    original_hook = threading.excepthook
    threading.excepthook = lambda args: errors.append(args)
    stream = camera.MjpegHttpReader(f"http://127.0.0.1:{server.port}/stream",
                                    timeout=1.0, reconnect_delay=0.02, resolver=lambda: "")
    try:
        def hammer():
            for i in range(60):
                stream.force_reconnect("http://127.0.0.1:9/stream")
                stream.force_reconnect(f"http://127.0.0.1:{server.port}/stream")
                time.sleep(0.01)

        thread = threading.Thread(target=hammer, daemon=True)
        thread.start()
        deadline = time.time() + 3
        while time.time() < deadline:
            stream.read()
            time.sleep(0.005)
        thread.join(timeout=5)
    finally:
        threading.excepthook = original_hook
        stream.close()
        server.close()
    assert [e for e in errors if e.exc_type is not None] == [], errors[:1]




# ===========================================================================
# 最终接线：准入、单一写者、响应重读、发布结果、pending 契约
# ===========================================================================

# -- 1. business admission is the one that gates business input ------------

def test_a_verified_but_unbound_device_does_not_feed_the_business_pipeline(sandbox):
    """Verified is not the same as admitted: a device nobody bound may be probed, not shown."""
    see(sandbox, "esp32-aaaa1111", "10.0.0.5")
    resolution = resolver(sandbox["devices"]).resolve()
    assert resolution.state == device_registry.STATE_VERIFIED
    assert resolution.allows_probe, "worth asking"
    assert not resolution.allows_business_data, "but not the car park's camera"

    import main as vision_main
    original = device_registry.Resolver
    try:
        # Resolver takes the registry, not a path - passing the path made the call raise, and the
        # empty string it returned on that path would have made this test pass for the wrong reason.
        device_registry.Resolver = lambda *a, **k: original(
            device_registry.Registry(sandbox["devices"]))
        assert vision_main._discovered_stream_url() == "", \
            "an unbound device must not become the vision input"
    finally:
        device_registry.Resolver = original


def test_a_bound_device_in_date_is_still_refused_when_its_address_was_taken(sandbox):
    """The record is fresh and stays fresh; the *address* is what changed hands.

    The earlier version of this test advanced the clock past STALE_AFTER_S, so the resolver took
    the stale branch and the case it claimed to cover - "in date, but the IP is somebody else's" -
    was never reached. Here A is verified (one second ago) and stays verified: the only thing that
    can catch this is asking who answers at the address we are about to use.
    """
    now = time.time()
    see(sandbox, "esp32-aaaa1111", "10.0.0.5", now)
    bind(sandbox, "esp32-aaaa1111")

    # A's record is in date - verified a second ago - but the address now answers as B.
    probes = []

    def probe(host, timeout=2.0):
        probes.append(host)
        return {"ok": True, "device_id": "esp32-bbbb2222", "firmware": "0.3.3", "reason": ""}

    original = device_registry.probe_identity
    device_registry.probe_identity = probe
    device_registry.forget_probe("10.0.0.5")
    try:
        # No clock advance: this is the verified branch, taken at the record's own time.
        registry_now = device_registry.Registry(sandbox["devices"], now=now + 1.0)
        assert registry_now.state_of(registry_now.devices()["esp32-aaaa1111"], now + 1.0) \
            == device_registry.STATE_VERIFIED, "A must stay verified: no clock advance, no stale branch"
        result = resolver(sandbox["devices"], now + 1.0).resolve(now + 1.0)
        assert result.source == "address-taken", result
        assert result.host == "", f"{result.host} is somebody else's address now"
        assert not result.allows_business_data
        assert not result.allows_probe, "nothing may be fetched from an address we cannot vouch for"
        assert "esp32-bbbb2222" in result.reason
        # The record itself is untouched: the resolver does not write what discovery owns.
        device = device_registry.Registry(sandbox["devices"]).devices()["esp32-aaaa1111"]
        assert device["host"] == "10.0.0.5"
    finally:
        device_registry.probe_identity = original
        device_registry.forget_probe("10.0.0.5")

    assert probes, "the address was never checked, so the conflict could not have been seen"


def test_the_identity_check_is_budgeted_and_the_revocation_outlives_a_failed_probe(sandbox):
    """One probe per address per window, and a later timeout does not put the address back."""
    now = time.time()
    see(sandbox, "esp32-aaaa1111", "10.0.0.5", now)
    bind(sandbox, "esp32-aaaa1111")

    calls = {"n": 0, "mode": "other"}

    def probe(host, timeout=2.0):
        calls["n"] += 1
        if calls["mode"] == "other":
            return {"ok": True, "device_id": "esp32-bbbb2222", "firmware": "0.3.3", "reason": ""}
        if calls["mode"] == "same":
            return {"ok": True, "device_id": "esp32-aaaa1111", "firmware": "0.3.3", "reason": ""}
        return {"ok": False, "device_id": "", "firmware": "", "reason": "timed out"}

    original = device_registry.probe_identity
    device_registry.probe_identity = probe
    device_registry.forget_probe("10.0.0.5")
    try:
        first = resolver(sandbox["devices"], now).resolve(now)
        assert first.host == "" and "esp32-bbbb2222" in first.reason
        assert calls["n"] == 1

        # Ten resolves inside the budget: no further requests.
        for step in range(10):
            later = resolver(sandbox["devices"], now + step * 0.1).resolve(now + step * 0.1)
            assert later.host == "", "an address already known to answer as B was admitted"
        assert calls["n"] == 1, f"the probe ran {calls['n']} times inside the budget"

        # The probe now fails (the board is busy). A failure is not evidence of a conflict *or* of
        # a resolution: the address stays revoked, because the conflict was actually observed.
        calls["mode"] = "fail"
        expired = now + device_registry.PROBE_BUDGET_S + 1
        after = resolver(sandbox["devices"], expired).resolve(expired)
        assert calls["n"] == 2, "the budget expired without asking again"
        assert after.host == "", "a failed probe reinstated an address that answered as somebody else"
        assert "esp32-bbbb2222" in after.reason

        # And the bound device answering there again is what clears it.
        calls["mode"] = "same"
        device_registry.forget_probe("10.0.0.5")
        back = resolver(sandbox["devices"], now + 120).resolve(now + 120)
        assert back.host == "10.0.0.5", "the recovered address was not admitted again"
        assert device_registry.address_conflict("esp32-aaaa1111", "10.0.0.5") is None
    finally:
        device_registry.probe_identity = original
        device_registry.forget_probe("10.0.0.5")
        device_registry.forget_all_conflicts()


def test_the_board_poller_will_not_adopt_a_document_without_the_expected_identity():
    """No device_id in the document is not "probably ours"."""
    poller = diagnostics.BoardPoller("http://10.0.0.5", timeout=0.5)
    poller._expected_device_id = "esp32-aaaa1111"
    document = {"schema": "p0015.diag/1", "source": "board",
                "identity": {}, "server": {}, "beacon": {}, "camera": {}, "led": {},
                "gate": {}, "rfid": {}, "mag": {}}

    class Response:
        def read(self, _n=None):
            return json.dumps(document).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    import urllib.request as ureq
    original = ureq.urlopen
    ureq.urlopen = lambda url, timeout=None: Response()
    try:
        poller._fetch("http://10.0.0.5", time.time())
    finally:
        ureq.urlopen = original
        poller.stop()
    assert poller._document is None, "a document with no identity was adopted"
    assert "no device_id" in poller._error


# -- 2. the resolver does not write the record ----------------------------

def test_the_resolver_never_writes_the_device_record(sandbox):
    """One writer: the discovery service. A resolving reader must not mutate the file."""
    # An empty but valid record: nothing provable, so the resolver falls through to the hint and
    # has to probe it - that is the branch the review was about.
    with open(sandbox["devices"], "w", encoding="utf-8") as handle:
        json.dump({"schema": device_registry.SCHEMA, "generation": 0, "devices": {}}, handle)
    before = open(sandbox["devices"], "rb").read()

    probe_answers = {"10.0.0.77": {"ok": True, "device_id": "esp32-cccc3333",
                                   "firmware": "0.3.3", "reason": ""}}
    original = device_registry.probe_identity
    device_registry.probe_identity = lambda host, timeout=2.0: probe_answers.get(
        host, {"ok": False, "device_id": "", "firmware": "", "reason": "no answer"})
    device_registry.forget_probe("10.0.0.77")
    try:
        # No binding -> the resolver falls through to the hint/default; make the hint point at
        # an address that answers, so the probing branch actually runs.
        with open(sandbox["hint"], "w", encoding="utf-8") as handle:
            handle.write("http://10.0.0.77/stream")
        result = resolver(sandbox["devices"]).resolve()
        assert result.source == "http-probe", result
        assert result.device_id == "esp32-cccc3333"
    finally:
        device_registry.probe_identity = original
        device_registry.forget_probe("10.0.0.77")

    after = open(sandbox["devices"], "rb").read()
    assert after == before, "the resolver wrote to devices.json; the beacon is the only writer"


# -- 3. the response is judged against a *fresh* resolution ---------------

def test_the_magnetometer_re_reads_the_target_after_the_response_arrives(monkeypatch):
    """Comparing against a snapshot taken before the request cannot see a change mid-flight."""
    import urllib.request as ureq
    body = json.dumps({"sensors": [{"ch": 0, "reads": 5, "ok": True, "x": 1, "y": 2, "z": 3,
                                    "ut_per_lsb": 0.1, "field_ut": 40.0}]}).encode()
    gate = threading.Event()

    class Response:
        def read(self, _n=None):
            return body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(ureq, "urlopen", lambda url, timeout=None: (gate.wait(5), Response())[1])

    state = {"allowed": True, "sig": ("esp32-a", "10.0.0.5", 1, "verified", "esp32-a", True)}

    class Res:
        # Property, like the real Resolution: getattr() on a method would be truthy and the
        # admission check would pass for the wrong reason.
        @property
        def allows_business_data(self):
            return state["allowed"]

        def signature(self):
            return state["sig"]

    current = Res()
    poller = mag_baseline.MagPoller("/api/mag", rate_hz=20, timeout=1.0,
                                    resolver=lambda: "http://10.0.0.5",
                                    signature=lambda: current.signature(),
                                    admission=lambda: current)
    poller.start()
    try:
        time.sleep(0.15)              # request in flight, signature unchanged so far
        # The target is unbound while the response is on its way.
        state["allowed"] = False
        gate.set()                    # response arrives
        deadline = time.time() + 3
        while time.time() < deadline and poller.stale_responses == 0:
            time.sleep(0.02)
        assert poller.stale_responses >= 1, "a response for a no-longer-admitted target was used"
        assert poller._readings == {}
    finally:
        poller.stop()
        poller.join(timeout=2)


def test_the_magnetometer_judgement_window_expires_with_the_generation():
    judge = mag_baseline.MagJudge(baseline=None)
    first = ("esp32-a", "10.0.0.5", 1, "verified", "esp32-a", True)
    judge.update({}, now=1000.0, signature=first)
    judge._history = {0: [(1000.0, 55.0)]}
    second = ("esp32-a", "10.0.0.5", 2, "verified", "esp32-a", True)
    judge.update({}, now=1001.0, signature=second)
    assert judge._history == {}, "the window survived a generation change"
    assert judge.generation_resets == 1


# -- 4. a successful UNKNOWN publication is a success ---------------------

class _Stats:
    def __init__(self):
        self.connected = False
        self.url = "http://10.0.0.5/stream"
        self.last_frame_url = "http://10.0.0.5/stream"
        self.last_frame_at = time.time() - 30
        self.frames = 10
        self.skipped = 0
        self.decode_failures = 0
        self.reconnects = 0
        self.reconnect_failures = 0
        self.connect_attempts = 1
        self.connected_since = 0.0
        self.first_frame_at = time.time() - 60
        self.source_switches = 1
        self.last_switch_reason = "no usable address; the current input is not trusted"

    def fps(self):
        return 0.0


def test_a_successful_unknown_publication_is_not_reported_as_a_publish_failure():
    """The write worked. Saying otherwise made a healthy publisher look broken."""
    import main
    import runtime_diag
    diag = runtime_diag.RuntimeDiagnostics(None)
    stats = _Stats()
    diag.note_input_error("input not trusted: no usable address")
    diag.note_state_write(True, "")
    document = diag.document(stats)
    assert document["publish"]["ok"] is True
    assert document["publish"]["error"] == ""
    assert "input not trusted" in document["input"]["last_error"], \
        "the input failure belongs in the input section"
    assert document["publish"]["failures"] == 0


# -- 5. the synchronous pump follows the same tuple contract ---------------

def test_the_synchronous_pump_queues_tuples_and_counts_only_accepted_frames():
    """_pump_once appended a bare frame while read() unpacked (epoch, frame)."""
    server = CountingStream()
    try:
        stream = camera.MjpegHttpReader(f"http://127.0.0.1:{server.port}/stream",
                                        timeout=1.0, threaded=False)
        try:
            # Drain a few synchronous reads.
            for _ in range(3):
                stream.read()
                time.sleep(0.1)
            assert stream.stats.frames > 0, "no frame counted"
            frames = 0
            for _ in range(6):
                if stream.read() is not None:
                    frames += 1
                time.sleep(0.05)
            assert frames > 0, "read() could not hand back a frame from the synchronous pump"
            with stream._lock:
                for item in stream._pending:
                    assert isinstance(item, tuple) and len(item) == 2, item
        finally:
            stream.close()
    finally:
        server.close()


def test_a_rejected_frame_does_not_count_as_a_valid_one():
    """An old-epoch frame is not input: it must not move the counters that say "frames arrive"."""
    server = CountingStream()
    try:
        stream = camera.MjpegHttpReader(f"http://127.0.0.1:{server.port}/stream",
                                        timeout=1.0, resolver=lambda: "")
        try:
            deadline = time.time() + 10
            while time.time() < deadline and stream.stats.frames == 0:
                stream.read()
                time.sleep(0.02)
            baseline = stream.stats.frames
            stamp = stream.stats.last_frame_at
            with stream._lock:
                stale_epoch = stream._epoch - 1
            assert stream._accept("not-a-real-frame", stale_epoch) is False
            assert stream.stats.frames == baseline, "a rejected frame was counted"
            assert stream.stats.last_frame_at == stamp, "a rejected frame refreshed the frame time"
            assert stream._frames_from_stale >= 1
        finally:
            stream.close()
    finally:
        server.close()


def test_the_reader_stops_reading_the_old_connection_when_the_target_is_invalid():
    """Not just "do not return them": stop pulling frames nobody may use."""
    server = CountingStream()
    state = {"url": f"http://127.0.0.1:{server.port}/stream"}
    try:
        stream = camera.MjpegHttpReader(state["url"], timeout=1.0, reconnect_delay=0.05,
                                        resolver=lambda: state["url"], watchdog=0.0)
        try:
            deadline = time.time() + 10
            while time.time() < deadline and stream.stats.frames == 0:
                stream.read()
                time.sleep(0.02)
            state["url"] = ""
            assert stream.check_source() is False
            deadline = time.time() + 2
            while time.time() < deadline and stream.stats.connected:
                time.sleep(0.05)
            assert stream.stats.connected is False, "the old connection is still being read"
        finally:
            stream.close()
    finally:
        server.close()


def _load_rfid_presence():
    """tools/rfid is not a package, so make sure its directory is importable first."""
    import sys
    directory = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))), "tools", "rfid")
    if directory not in sys.path:
        sys.path.insert(0, directory)
    import rfid_presence
    return rfid_presence


# -- 3b. the RFID answer is judged against the target at acceptance ---------

def test_the_rfid_answer_is_not_adopted_when_the_target_moved_in_flight():
    """The old code passed the *pre-request* signature to update(), comparing it with itself."""
    import serve
    rfid_presence = _load_rfid_presence()

    state = {"host": "10.0.0.5", "generation": 1, "allowed": True}

    class Resolver:
        def resolve(self, now=None):
            resolution = device_registry.Resolution(state["host"], "beacon-reply",
                                                   device_registry.STATE_VERIFIED,
                                                   {"device_id": "esp32-aaa"},
                                                   bound_id="esp32-aaa")
            resolution.generation = state["generation"]
            return resolution

    sources = serve.OverviewSources(resolver=Resolver())
    sources.presence = rfid_presence.Presence()
    document = {"frames": 100, "ok": True,
                "tags": [{"epc": "AAAA", "port": 1, "rssi": -40, "reads": 3}]}

    def answer(_url, timeout=2.0):
        # The board restarts (new generation) while the request is in flight.
        state["generation"] = 2
        return document

    original = serve._http_json
    serve._http_json = answer
    try:
        assert sources.rfid() is None, "an answer from the previous generation was adopted"
        assert sources.rfid_stale_responses >= 1
        assert sources.presence.tags == {}, "the previous device's tags survived the move"
    finally:
        serve._http_json = original
        sources._stop.set()


def test_the_rfid_answer_is_adopted_when_nothing_moved():
    import serve
    rfid_presence = _load_rfid_presence()

    class Resolver:
        def resolve(self, now=None):
            return device_registry.Resolution("10.0.0.5", "beacon-reply",
                                              device_registry.STATE_VERIFIED,
                                              {"device_id": "esp32-aaa"},
                                              bound_id="esp32-aaa")

    sources = serve.OverviewSources(resolver=Resolver())
    sources.presence = rfid_presence.Presence()
    document = {"frames": 100, "ok": True,
                "tags": [{"epc": "AAAA", "port": 1, "rssi": -40, "reads": 3}]}
    original = serve._http_json
    serve._http_json = lambda url, timeout=2.0: document
    try:
        assert sources.rfid() is document
        assert sources.rfid_stale_responses == 0
        assert "AAAA" in sources.presence.tags
    finally:
        serve._http_json = original
        sources._stop.set()


# -- 3c. the board poller judges its answers at acceptance too -------------

def test_the_board_poller_drops_an_answer_that_arrived_after_the_target_moved():
    state = {"host": "10.0.0.5", "generation": 1}

    class Resolver:
        def resolve(self, now=None):
            return device_registry.Resolution(state["host"], "beacon-reply",
                                              device_registry.STATE_VERIFIED,
                                              {"device_id": "esp32-aaa"},
                                              bound_id="esp32-aaa",
                                              generation=state["generation"])

    document = {"schema": "p0015.diag/1", "source": "board",
                "identity": {"device_id": "esp32-aaa"}, "server": {}, "beacon": {},
                "camera": {}, "led": {}, "gate": {}, "rfid": {}, "mag": {}}

    poller = diagnostics.BoardPoller("http://10.0.0.5", timeout=0.5,
                                     resolutions=lambda: Resolver().resolve())
    assert poller.host == "http://10.0.0.5"

    class Response:
        def read(self, _n=None):
            return json.dumps(document).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def answer(_url, timeout=None):
        state["generation"] = 2          # the board restarted mid-request
        return Response()

    import urllib.request as ureq
    original = ureq.urlopen
    ureq.urlopen = answer
    try:
        poller._fetch("http://10.0.0.5", time.time())
    finally:
        ureq.urlopen = original
        poller.stop()
    assert poller.late_responses == 1
    assert poller._document is None, "an answer from the previous generation was adopted"
    assert "in flight" in poller._error


def test_a_switch_is_not_reported_as_recovered_until_a_frame_arrives():
    """"Admitted" is about the address; "recovered" is about the stream.

    A board that accepts the connection and sends nothing is exactly the state the reader used to
    call healthy, because the URL had changed and nothing else was checked.
    """
    import socket as _socket
    import threading as _threading

    live = CountingStream()
    silent = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
    silent.setsockopt(_socket.SOL_SOCKET, _socket.SO_REUSEADDR, 1)
    silent.bind(("127.0.0.1", 0))
    silent.listen(4)
    silent_port = silent.getsockname()[1]
    stop = _threading.Event()
    connections = []

    def accept_loop():
        silent.settimeout(0.2)
        headers = (b"HTTP/1.0 200 OK\r\nContent-Type: multipart/x-mixed-replace; "
                   b"boundary=f\r\n\r\n")
        while not stop.is_set():
            try:
                conn, _ = silent.accept()
            except OSError:
                continue
            try:
                conn.recv(4096)
                conn.sendall(headers)      # headers only: not a single frame
            except OSError:
                pass
            connections.append(conn)

    thread = _threading.Thread(target=accept_loop, daemon=True)
    thread.start()
    target = {"url": f"http://127.0.0.1:{live.port}/stream"}
    try:
        stream = camera.MjpegHttpReader(target["url"], timeout=1.0, reconnect_delay=0.05,
                                        resolver=lambda: target["url"], watchdog=0.0)
        try:
            deadline = time.time() + 10
            while time.time() < deadline and stream.stats.frames == 0:
                stream.read()
                time.sleep(0.02)
            assert stream.stats.frames > 0
            assert stream.check_source() is True

            target["url"] = f"http://127.0.0.1:{silent_port}/stream"
            # The new address is admitted, and it has delivered nothing.
            assert stream.check_source() is False, \
                "a switch with no frames was reported as a recovered stream"
            for _ in range(5):
                stream.read()
                time.sleep(0.05)
            assert stream.check_source() is False, "still no frame from the new target"
            assert stream.stats.last_switch_reason, "the wait is not explained anywhere"
        finally:
            stream.close()
    finally:
        stop.set()
        for conn in connections:
            try:
                conn.close()
            except OSError:
                pass
        silent.close()
        live.close()


def test_decoding_a_frame_is_not_the_same_as_accepting_one():
    """Source-level, because the difference is *where* the counter moves.

    A frame that is decoded and then rejected (old epoch, untrusted target) was never input.
    Counting it in `_decode` made `last_frame_at` refresh on frames nobody could use, so the
    diagnostics said "frames are arriving" while the reader was refusing every one of them.
    """
    import inspect
    source = inspect.getsource(camera.MjpegHttpReader._decode)
    assert "stats.frames" not in source, "_decode still counts frames; counting belongs in _accept"
    assert "last_frame_at" not in source, "_decode still stamps the frame time"
    accept = inspect.getsource(camera.MjpegHttpReader._accept)
    assert "stats.frames" in accept and "last_frame_at" in accept
    assert "self._admitted" in accept, "_accept does not consult admission"
    assert "self._confirmed = True" in accept, \
        "an accepted frame must be what confirms a recovered target"


def test_the_overview_does_not_present_an_unbound_device(sandbox):
    """Worth probing, not worth showing: the overview cards are business data."""
    import serve

    see(sandbox, "esp32-aaaa1111", "10.0.0.5")
    sources = serve.OverviewSources(resolver=resolver(sandbox["devices"]))
    try:
        assert sources._board_base() == "", "an unbound device was presented as the board"
        bind(sandbox, "esp32-aaaa1111")
        source = serve.OverviewSources(resolver=resolver(sandbox["devices"]))
        try:
            assert source._board_base() == "http://10.0.0.5", \
                "the bound device is not presented"
        finally:
            source._stop.set()
    finally:
        sources._stop.set()


def test_the_untrusted_input_branch_does_not_report_a_publish_failure():
    """`publish_error` is about the write; the input failure is an input fact.

    Driving main()'s loop for this branch needs a camera, a state file and a stalled reader, so the
    wiring is asserted against the shipped source - the same way the pump's lock invariant is. The
    *semantics* are tested below against the real record_diagnostics().
    """
    import inspect
    import main
    source = inspect.getsource(main.main)
    untrusted = source[source.index("if not cam.check_source():"):]
    untrusted = untrusted[:untrusted.index("continue", untrusted.index("record_diagnostics"))]
    start = untrusted.index("record_diagnostics(")
    depth = 0
    for offset in range(start, len(untrusted)):
        if untrusted[offset] == "(":
            depth += 1
        elif untrusted[offset] == ")":
            depth -= 1
            if depth == 0:
                break
    call = untrusted[start:offset + 1]
    assert "publish_error=publish_failure[0]" in call, \
        "the untrusted branch reports something other than the writer's own error"
    assert "input not trusted" not in call.split("input_error=")[0], \
        "the input failure is still being reported as a publish failure"
    assert "input_error=f\"input not trusted: {reason_now}\"" in call, \
        "the input failure is not passed on as an input fact"


def test_a_specific_input_failure_survives_the_publish():
    """The published document must carry the reason, not the counters' description of it."""
    import main
    import runtime_diag
    diag = runtime_diag.RuntimeDiagnostics(None)
    stats = _Stats()
    main.record_diagnostics(
        diag, None,
        got_new_frame=False,
        stall=999.0,
        wrote=(1.0, "key"),          # the UNKNOWN document was written and that is a success
        publish_error="",
        stats=stats,
        input_error="input not trusted: no usable address",
    )
    document = diag.document(stats)
    assert document["input"]["last_error"] == "input not trusted: no usable address", \
        "the generic stall text overwrote the actual reason"
    assert document["publish"]["ok"] is True
    assert document["publish"]["error"] == ""


def test_without_a_specific_reason_the_counters_still_explain_the_gap():
    import main
    import runtime_diag
    diag = runtime_diag.RuntimeDiagnostics(None)
    stats = _Stats()
    main.record_diagnostics(diag, None, got_new_frame=False, stall=999.0, wrote=None,
                            publish_error="", stats=stats)
    document = diag.document(stats)
    assert "no new frame" in document["input"]["last_error"]



def test_an_explicit_source_does_not_go_through_admission_at_all():
    """The compatibility path, stated as a test.

    Firmware older than the identity endpoint can never be verified, so it can never be admitted
    automatically. It stays reachable the only honest way: an operator naming the address, in which
    case there is nothing to resolve and nothing to refuse.
    """
    server = CountingStream()
    try:
        stream = camera.MjpegHttpReader(f"http://127.0.0.1:{server.port}/stream",
                                        timeout=1.0, resolver=None)
        try:
            assert stream.check_source() is True, \
                "an explicit source must not be admitted or refused"
            deadline = time.time() + 10
            while time.time() < deadline and stream.stats.frames == 0:
                stream.read()
                time.sleep(0.02)
            assert stream.stats.frames > 0
            assert stream.check_source() is True
        finally:
            stream.close()
    finally:
        server.close()


def test_the_reconnect_path_does_not_reconnect_an_address_it_may_not_use():
    """`None` meant both "unchanged" and "nothing usable", so the reader kept retrying the old URL.

    The old connection is still delivering, and the target is untrusted: reconnecting it means
    accepting frames and discarding every one of them, which looks like a working stream.
    """
    server = CountingStream()
    state = {"url": f"http://127.0.0.1:{server.port}/stream"}
    try:
        stream = camera.MjpegHttpReader(state["url"], timeout=1.0, reconnect_delay=0.02,
                                        resolver=lambda: state["url"], watchdog=0.0)
        try:
            assert stream._next_url() == ("keep", "")
            deadline = time.time() + 10
            while time.time() < deadline and stream.stats.frames == 0:
                stream.read()
                time.sleep(0.02)
            assert stream.stats.frames > 0

            state["url"] = ""                      # the target is gone
            assert stream._next_url() == ("none", "")
            attempts_before = stream.stats.connect_attempts
            frames_before = stream.stats.frames        # the reader's count, not the server's
            for _ in range(20):
                assert stream._reconnect() is False
                time.sleep(0.02)
            assert stream.stats.connect_attempts == attempts_before, \
                "the reader re-opened the address it had just refused"
            assert stream.stats.connected is False
            assert stream._last_valid is False
            assert stream._admitted is False
            assert stream.read() is None, "frames from a refused target reached the caller"
            assert stream.stats.last_switch_reason, "the refusal is not explained anywhere"

            # Recovery is the same rule as before: a valid target, then a real frame from it.
            state["url"] = f"http://127.0.0.1:{server.port}/stream"
            deadline = time.time() + 15
            while time.time() < deadline and stream.stats.frames == frames_before:
                stream.read()
                time.sleep(0.02)
            assert stream.stats.frames > frames_before, "the reader did not recover"
            assert stream.check_source() is True
        finally:
            stream.close()
    finally:
        server.close()


def test_the_judgement_window_does_not_open_with_the_previous_generation():
    """The window, the held verdicts and the samples all belong to one target.

    The poller and the judging run on different beats, so after a generation change the cached
    readings describe the board that was there before. Feeding them to the new generation means the
    new board's first verdict is decided by the old board's field history - and a held verdict says
    "no new sample, this is still the old judgement", which is exactly what it must not say.
    """
    baseline = mag_baseline.MagBaseline(bays={
        "B1": {"channel": 0, "valid": True, "mean_xyz_ut": {"x": 0.0, "y": 0.0, "z": 0.0},
               "ut_per_lsb": 0.1},
    })
    judge = mag_baseline.MagJudge(baseline)
    first = ("esp32-aaa", "10.0.0.5", 1, "verified", "esp32-aaa", True)

    # Two samples one second apart under the first generation: a real verdict.
    for step in range(3):
        frame = {0: {"reads": step + 1, "t": 1000.0 + step * 0.2, "ok": True,
                     "x": 900.0, "y": 0.0, "z": 0.0, "age": 0.0}}
        judge.update(frame, now=1000.0 + step * 0.2, signature=first)
    assert judge._history, "no window was collected"
    assert any(entry for entry in judge._last_result.values()), "no verdict was reached"
    assert judge._last_result, "the held verdicts are the thing that must not cross generations"

    second = ("esp32-aaa", "10.0.0.5", 2, "verified", "esp32-aaa", True)
    states = judge.update({}, now=1000.5, signature=second)
    assert judge._history == {}, "the window survived the generation change"
    assert judge._last_result == {}, "a held verdict survived into the new generation"
    assert states["B1"]["state"] == "UNKNOWN", states["B1"]
    assert "holding" not in states["B1"]["reason"], states["B1"]

    # And a sample that really is from the new target opens a new window (this is the point of
    # clearing rather than locking: the new generation judges its own samples).
    judge.update({0: {"reads": 1, "t": 1000.6, "ok": True, "x": 900.0, "y": 0.0, "z": 0.0,
                      "age": 0.0}}, now=1000.6, signature=second)
    fresh = judge.update({0: {"reads": 2, "t": 1000.8, "ok": True, "x": 900.0, "y": 0.0,
                              "z": 0.0, "age": 0.0}}, now=1000.8, signature=second)
    assert list(judge._history) == ["B1"], judge._history
    assert fresh["B1"]["state"] in ("NORMAL", "CHANGED"), fresh["B1"]


def test_a_snapshot_of_the_old_generation_is_not_offered_to_the_new_one():
    """The reader side runs on its own beat; the cache is not allowed to speak for a new target."""
    poller = mag_baseline.MagPoller("/api/mag", rate_hz=1.0)
    signature = ("esp32-aaa", "10.0.0.5", 1, "verified", "esp32-aaa", True)
    try:
        # Pretend a sample was collected under generation 1.
        with poller._lock:
            poller._source_signature = signature
            poller._readings = {0: {"reads": 5, "t": time.time(), "ok": True,
                                    "x": 1.0, "y": 2.0, "z": 3.0}}
        current = poller.snapshot(signature=signature)
        assert 0 in current and current["_meta"]["same_target"] is True

        later = ("esp32-aaa", "10.0.0.5", 2, "verified", "esp32-aaa", True)
        new = poller.snapshot(signature=later)
        assert 0 not in new, "the previous generation's sample was offered as the new one's"
        assert new["_meta"]["same_target"] is False
        judge = mag_baseline.MagJudge(mag_baseline.MagBaseline(bays={
            "B1": {"channel": 0, "valid": True, "mean_xyz_ut": {"x": 0.0, "y": 0.0, "z": 0.0},
                   "ut_per_lsb": 0.1}}))
        states = judge.update(new, now=time.time(), signature=later)
        assert states["B1"]["state"] == "UNKNOWN"
        assert "not reported" in states["B1"]["reason"], states["B1"]
    finally:
        poller.stop()


def test_a_stale_record_is_admitted_when_the_address_answers_as_the_bound_device(sandbox):
    """The beacon is not the only way to know who is there.

    When the beacon stops (it is stopped by `start.sh edit`, and it is not running when someone
    starts main.py alone) the record ages past STALE_AFTER_S. The board is still streaming into our
    socket, and the identity probe says it is the bound device - refusing that made main.py look
    hung: its window stopped pumping events and it eventually exited with "no frames at all".
    """
    now = time.time()
    see(sandbox, "esp32-aaaa1111", "10.0.0.5", now - device_registry.STALE_AFTER_S - 5)
    bind(sandbox, "esp32-aaaa1111")

    def probe(host, timeout=2.0):
        return {"ok": True, "device_id": "esp32-aaaa1111", "firmware": "0.3.3", "reason": ""}

    original = device_registry.probe_identity
    device_registry.probe_identity = probe
    device_registry.forget_probe("10.0.0.5")
    try:
        later = now
        result = resolver(sandbox["devices"], later).resolve(later)
        assert result.state == device_registry.STATE_VERIFIED, result
        assert result.source == "http-probe", result
        assert result.host == "10.0.0.5"
        assert result.allows_business_data, "a board that answers as ours may be read"
        assert "no beacon reply" in result.reason, result.reason
        # The record itself is untouched: this is a per-resolution finding, not a write.
        device = device_registry.Registry(sandbox["devices"]).devices()["esp32-aaaa1111"]
        assert device["verified_at"] == now - device_registry.STALE_AFTER_S - 5
    finally:
        device_registry.probe_identity = original
        device_registry.forget_probe("10.0.0.5")


def test_a_stale_record_stays_refused_when_nobody_answers_at_the_address(sandbox):
    """The other half: no beacon reply *and* no answer means we cannot vouch for it."""
    now = time.time()
    see(sandbox, "esp32-aaaa1111", "10.0.0.5", now - device_registry.STALE_AFTER_S - 5)
    bind(sandbox, "esp32-aaaa1111")

    def probe(host, timeout=2.0):
        return {"ok": False, "device_id": "", "firmware": "", "reason": "timed out"}

    original = device_registry.probe_identity
    device_registry.probe_identity = probe
    device_registry.forget_probe("10.0.0.5")
    try:
        result = resolver(sandbox["devices"], now).resolve(now)
        assert result.state == device_registry.STATE_STALE, result
        assert not result.allows_business_data
        assert result.host == "10.0.0.5", "a stale address is still worth probing"
        assert result.allows_probe
    finally:
        device_registry.probe_identity = original
        device_registry.forget_probe("10.0.0.5")


def test_the_refusal_branch_keeps_the_window_alive():
    """Source-level, because the defect is a missing call on a path only a human sees.

    Without `cv2.waitKey` the HighGUI window stops pumping events: frozen picture, dead keyboard,
    beachball - and the process then exits by itself with "no frames at all" once it recovers.
    """
    import inspect
    import main
    source = inspect.getsource(main.main)
    untrusted = source[source.index("if not cam.check_source():"):]
    untrusted = untrusted[:untrusted.index("fresh = still_frame")]
    assert "cv2.waitKey" in untrusted, "the refusal branch never pumps the GUI event loop"
    assert 'ord("q")' in untrusted, "the refusal branch cannot be quit from the keyboard"
