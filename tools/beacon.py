#!/usr/bin/env python3
"""Announce this PC to the camera node, and hear the node answer.

The broadcast half has been here since P0006: every couple of seconds, UDP to the broadcast
addresses, payload `PARKINGLOT/1 {json}`. The device reads the *source address* of that
packet as "where the PC is", which is the one piece of information it needs and the one thing
a configured address cannot keep up to date.

What P0016 added, and why each part is here rather than somewhere else:

  * **The PC's address is recomputed every round.** It used to be computed once before the
    loop, so a laptop that changed networks kept announcing the address it used to have.
    The packet's source address was still correct - the kernel picks it - so the failure was
    invisible from the device's side while the payload and the broadcast targets were wrong.

  * **Broadcast targets are recomputed from the current interface**, not typed as `/24`.
    A directed broadcast is derived from the interface's own netmask; the old code assumed
    the last octet was the host part. The board's unicast address is a candidate too,
    because a phone hotspot can filter broadcast while allowing unicast.

  * **Replies are received.** The device answers each beacon with a unicast packet carrying
    its `device_id`. That is what turns "an address answered" into "this board is at that
    address": without it the PC can only learn an address, never an identity, and several
    consumers spent P0016's audit caching the address forever.

  * **This process owns `run/devices.json`.** It is the only component that receives
    replies, so it is the only writer. serve.py, main.py and the tools read it through
    `device_registry.Resolver`.

The protocol is deliberately small and deliberately not secure:

    PC  -> *:9999        "PARKINGLOT/1 {...}"                    (a request)
    dev -> pc:9999       "PARKINGLOT/1 REPLY {device_id,...}"    (an answer)

A reply is never treated as a request, so two devices cannot answer each other into a loop.
The `device_id` is the board's Wi-Fi MAC: an identity, not an authentication. Anyone on this
LAN can forge one, and nothing here pretends otherwise - see docs/p0016-*.md on the trust
boundary.

Usage:
    python3 tools/beacon.py                 # announce, and listen for replies
    python3 tools/beacon.py --quiet         # only log changes
    python3 tools/beacon.py --no-listen     # broadcast only (old behaviour, e.g. for tests)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import struct
import sys
import time

MAGIC = "PARKINGLOT/1"
REPLY_TAG = " REPLY"


def _monotonic() -> float:
    """A clock for validity windows: durations must not move with the wall clock."""
    return time.monotonic()

#: How long a request id stays acceptable. A reply that arrives after this is not evidence that
#: the device is there *now*, and accepting it would let a delayed or replayed packet refresh a
#: record. Two beacon periods plus slack.
REQUEST_TTL_S = 6.0
#: Bounded set of outstanding request ids, so a long-running process cannot grow one.
MAX_PENDING = 16

# The board answers each beacon, but a flood of beacons must not become a flood of work on
# either side. The PC listens at most this often per device.
DEVICE_REFRESH_S = 1.0
MAX_PACKET = 512


def repo_root() -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.dirname(here)


def ports():
    """The PC-side port table. One source: vision/src/service_ports.py."""
    src = os.path.join(repo_root(), "vision", "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    import service_ports                                            # noqa: PLC0415
    return service_ports


def _import_registry():
    """The registry lives in vision/src, which is not on sys.path for a plain script."""
    src = os.path.join(repo_root(), "vision", "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    import device_registry                                          # noqa: PLC0415
    return device_registry


# ---------------------------------------------------------------------------
# this machine's addresses
# ---------------------------------------------------------------------------

def interface_ipv4(interface: str = "en0") -> str:
    """The address of the interface that would carry the traffic.

    `ipconfig getifaddr` first: it names the primary interface explicitly, and the routing
    table can answer with a stale route - measured during P0006, when it returned
    192.168.3.72 on a machine that had long since moved to a 172.20.10.x hotspot.
    """
    import subprocess
    try:
        out = subprocess.run(["ipconfig", "getifaddr", interface], capture_output=True,
                             text=True, timeout=3).stdout.strip()
        if out.count(".") == 3:
            return out
    except (OSError, subprocess.SubprocessError):
        pass
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("192.0.2.1", 9))          # TEST-NET-1, reserved and unroutable
        return sock.getsockname()[0]
    except OSError:
        return ""
    finally:
        sock.close()


def interface_netmask(interface: str = "en0") -> str:
    import subprocess
    try:
        out = subprocess.run(["ipconfig", "getifaddr", interface], capture_output=True,
                             text=True, timeout=3).stdout.strip()
        if out:
            mask = subprocess.run(["ipconfig", "getoption", interface, "subnet_mask"],
                                  capture_output=True, text=True, timeout=3).stdout.strip()
            if mask.count(".") == 3:
                return mask
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def ip_to_int(text: str) -> int:
    parts = text.split(".")
    if len(parts) != 4:
        raise ValueError(f"not an IPv4 address: {text!r}")
    value = 0
    for part in parts:
        octet = int(part)
        if not 0 <= octet <= 255:
            raise ValueError(f"not an IPv4 address: {text!r}")
        value = (value << 8) | octet
    return value


def int_to_ip(value: int) -> str:
    return ".".join(str((value >> shift) & 0xFF) for shift in (24, 16, 8, 0))


def broadcast_for(ip: str, netmask: str) -> str:
    """The directed broadcast of the subnet `ip` is in.

    Derived from the netmask rather than assumed. The old code appended `.255`, which is only
    right for a /24; on a hotspot handing out /28 the broadcast went nowhere and the beacon
    looked healthy while the device heard nothing.
    """
    try:
        ip_int = ip_to_int(ip)
        mask_int = ip_to_int(netmask) if netmask else 0xFFFFFF00
    except ValueError:
        return ""
    if mask_int == 0 or mask_int == 0xFFFFFFFF:
        return ""
    return int_to_ip((ip_int & mask_int) | (~mask_int & 0xFFFFFFFF))


# ---------------------------------------------------------------------------
# the beacon itself
# ---------------------------------------------------------------------------

REPLY_RE = re.compile(r"^PARKINGLOT/1" + re.escape(REPLY_TAG) + r"\s*(\{.*\})\s*$", re.S)


def parse_reply(data: bytes) -> dict | None:
    """Parse a device reply. Returns None for anything that is not one.

    Strict on purpose: the only packets on this port from a device are replies, and a
    malformed one must not be able to inject a device_id.
    """
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    match = REPLY_RE.match(text)
    if not match:
        return None
    try:
        payload = json.loads(match.group(1))
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    device_id = payload.get("device_id")
    if not isinstance(device_id, str) or not device_id:
        return None
    if not re.fullmatch(r"[A-Za-z0-9._:-]{1,63}", device_id):
        return None
    proto = payload.get("proto")
    if not isinstance(proto, int) or isinstance(proto, bool) or proto < 2 or proto > 2:
        # Only proto 2 is defined. A future version must be recognised explicitly rather than
        # read as if it were this one.
        return None
    device_type = payload.get("type")
    if device_type is not None and device_type != "camera":
        # This installation drives one camera node. A reply claiming to be something else is
        # not our device, whatever it says its id is.
        return None
    request_id = payload.get("req")
    if request_id is not None and not isinstance(request_id, str):
        return None
    return {
        "device_id": device_id,
        "proto": proto,
        "type": "camera",
        "firmware": payload.get("firmware") if isinstance(payload.get("firmware"), str) else "",
        "ip": payload.get("ip") if isinstance(payload.get("ip"), str) else "",
        "req": request_id or "",
    }


class Beacon:
    """Sends beacons and records whatever answers.

    Kept as a class so the tests can drive one round at a time without sleeping.
    """

    def __init__(self, port: int = 9999, every: float = 2.0, extra_targets=(),
                 registry=None, listen: bool = True, log=print):
        self.port = port
        self.every = max(every, 0.2)
        self.extra_targets = [t for t in extra_targets if t]
        self.log = log
        self.listen = listen
        self.rounds = 0
        self.sent = 0
        self.send_errors = 0
        self.replies = 0
        self.rejected = 0
        self.last_host = ""
        self.last_targets = []
        self.netmask_unknown = False
        self.unresolved_rounds = 0
        self._devices = {}                     # device_id -> last record, for change logging
        self._last_reply_at = 0.0
        self._pending = {}                     # request id -> when it was sent
        self.last_request_id = ""
        self.uncorrelated = 0                  # replies refused for bad or stale request ids
        self.duplicates = 0
        self._seen_replies = {}                # (device_id, request_id) -> monotonic stamp

        reg = _import_registry()
        self.registry_module = reg
        self.writer = registry or reg.Writer()

        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        if listen:
            try:
                self._sock.bind(("", port))
            except OSError as exc:
                self.log(f"  could not bind UDP {port} for replies: {exc}")
                self.listen = False
        self._sock.settimeout(0)

    # -- one round --------------------------------------------------------

    def current_targets(self) -> list:
        """Where to send this beacon: global broadcast, this subnet's broadcast, unicast.

        Recomputed every round, and the unicast list follows the bound device's *current*
        address - the operator's `--to` is not the only path. A hotspot that filters broadcast
        leaves unicast as the only way through, and a board that moved needs the new address,
        not the one somebody typed at start-up.

        An unknown netmask yields **no** directed broadcast rather than an assumed /24: the
        global broadcast still goes out, so the beacon is not crippled, but we do not pretend to
        know the subnet.
        """
        ip = interface_ipv4()
        mask = interface_netmask()
        targets = ["255.255.255.255"]
        if mask:
            directed = broadcast_for(ip, mask) if ip else ""
            if directed:
                targets.append(directed)
        else:
            self.netmask_unknown = True
        targets.extend(self.extra_targets)
        bound = self.bound_address()
        if bound:
            targets.append(bound)
        # De-duplicate, keep order.
        seen = set()
        unique = []
        for target in targets:
            if target and target not in seen:
                seen.add(target)
                unique.append(target)
        return unique

    def bound_address(self) -> str:
        """The bound device's current address, as a unicast candidate."""
        reg = self.registry_module
        bound = reg.Target().device_id()
        if not bound:
            return ""
        device = reg.Registry().devices().get(bound)
        if not isinstance(device, dict):
            return ""
        return device.get("host") or ""

    def payload(self, request_id: Optional[str] = None) -> bytes:
        """One request packet.

        `req` is a per-round id the device echoes back. It gives the PC a way to say "this
        reply belongs to a request I actually made, recently" - which is *correlation*, not
        authentication. A forged reply can carry a valid id; what the id stops is a stale,
        delayed or unsolicited packet from refreshing a device's record, and it makes duplicate
        replies detectable.
        """
        host = interface_ipv4()
        self.last_host = host
        # No id means no correlation, and an uncorrelatable request is useless: every caller
        # gets one, including the tests that build a payload by hand.
        request_id = request_id or self.last_request_id or (
            f"{int(time.time()*1000):x}-{self.rounds:x}")
        if request_id:
            # Not remembered yet: a request that never leaves the host is not evidence that a
            # reply was solicited. send_round() registers it only after a send succeeds.
            self.last_request_id = request_id
        table = ports()
        return (MAGIC + " " + json.dumps({
            "host": host,                    # for a human reading the log; the source decides
            "vision_port": table.HTTP_PORT,
            "ota_port": table.OTA_PORT,
            "proto": 2,
            "req": request_id,
        }, separators=(",", ":"))).encode("utf-8")

    # -- request correlation ------------------------------------------------

    def _remember_request(self, request_id: str) -> None:
        """Register a request that was actually put on the wire, and reap the expired ones.

        Monotonic time: the validity window is a duration, and a wall-clock jump would either
        extend it (accepting a stale reply) or collapse it (rejecting a live one).
        """
        now = _monotonic()
        self._pending[request_id] = now
        # Both records live and die together: a dedupe entry for a request nobody can send any
        # more is just memory, and a request whose replies were forgotten could be replayed.
        self._seen_replies = {key: stamp for key, stamp in self._seen_replies.items()
                              if (now - stamp) <= REQUEST_TTL_S}
        if len(self._pending) > MAX_PENDING:
            for key in sorted(self._pending, key=lambda k: self._pending[k])[:-MAX_PENDING]:
                del self._pending[key]
                self._seen_replies = {k: v for k, v in self._seen_replies.items() if k[1] != key}

    def request_is_live(self, request_id: str, now: Optional[float] = None) -> bool:
        """Whether this request id is one we sent and have not yet aged out."""
        if not request_id:
            return False
        now = now if now is not None else _monotonic()
        sent_at = self._pending.get(request_id)
        if sent_at is None:
            return False
        return (now - sent_at) <= REQUEST_TTL_S

    def send_to(self, target: str, request_id: Optional[str] = None, port: Optional[int] = None) -> bool:
        """Send one request to one address and register it. The unit the tests drive."""
        request_id = request_id or f"{int(time.time()*1000):x}-{self.rounds:x}"
        data = self.payload(request_id)
        try:
            self._sock.sendto(data, (target, port or self.port))
        except OSError:
            self.send_errors += 1
            return False
        self.sent += 1
        self.rounds += 1
        self.last_targets = [target]
        self._remember_request(request_id)
        return True

    def send_round(self, request_id: Optional[str] = None) -> int:
        request_id = request_id or f"{int(time.time()*1000):x}-{self.rounds:x}"
        data = self.payload(request_id)
        self.last_targets = self.current_targets()
        sent = 0
        for target in self.last_targets:
            try:
                self._sock.sendto(data, (target, self.port))
                sent += 1
                self.sent += 1
            except OSError:
                self.send_errors += 1
        if sent:
            # Registered only now: if nothing was sent, no reply can legitimately correlate.
            self._remember_request(request_id)
        self.rounds += 1
        return sent

    # -- replies ----------------------------------------------------------

    def receive(self, budget: int = 16) -> list:
        """Drain pending replies. At most `budget` packets, so a flood cannot spin here."""
        if not self.listen:
            return []
        recorded = []
        for _ in range(budget):
            try:
                data, addr = self._sock.recvfrom(MAX_PACKET)
            except (BlockingIOError, InterruptedError):
                break
            except OSError:
                break
            host = addr[0]
            reply = parse_reply(data)
            if reply is None:
                self.rejected += 1
                continue
            # Correlation. A reply must name a request we sent recently: an unsolicited one, a
            # replayed one, or one with a mangled id proves nothing about the device's current
            # state, so it does not get to refresh the record.
            if not self.request_is_live(reply.get("req", "")):
                self.uncorrelated += 1
                continue
            # A duplicate reply for the same request id + device is the same evidence twice.
            seen_key = (reply["device_id"], reply.get("req", ""))
            if seen_key in self._seen_replies:
                self.duplicates += 1
                continue
            self._seen_replies[seen_key] = _monotonic()
            self.replies += 1
            self._last_reply_at = time.time()
            record = self.writer.note_device(
                reply["device_id"], host, "beacon-reply",
                device_type=reply["type"], firmware=reply["firmware"],
                proto=reply["proto"], verified=True)
            if record is not None:
                previous = self._devices.get(reply["device_id"])
                self._devices[reply["device_id"]] = record
                recorded.append((reply, previous, record))
        return recorded

    def note_changes(self, recorded) -> None:
        for reply, previous, record in recorded:
            if previous is None:
                self.log(f"  device {reply['device_id']} at {record['host']} "
                         f"(firmware {reply['firmware'] or '?'}, proto {reply['proto']})")
            elif previous.get("host") != record.get("host"):
                self.log(f"  device {reply['device_id']} moved "
                         f"{previous.get('host')} -> {record.get('host')} "
                         f"(generation {record.get('generation')})")

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass


def main() -> int:
    ap = argparse.ArgumentParser(description="Announce this PC so the camera node can find it")
    ap.add_argument("--port", type=int, default=9999, help="must match DISCOVERY_PORT")
    ap.add_argument("--every", type=float, default=2.0, help="seconds between beacons")
    ap.add_argument("--to", action="append", default=[], metavar="ADDR",
                    help="extra broadcast/unicast address (repeatable); the global and the "
                         "current subnet broadcast are always sent")
    ap.add_argument("--no-listen", action="store_true",
                    help="broadcast only; do not wait for device replies (old behaviour)")
    ap.add_argument("--quiet", action="store_true", help="log only changes")
    args = ap.parse_args()

    say = (lambda *a: None) if args.quiet else print
    beacon = Beacon(port=args.port, every=args.every, extra_targets=args.to,
                    listen=not args.no_listen, log=print)

    print(f"beacon: announcing on UDP {args.port}")
    print(f"  payload  {beacon.payload().decode()}")
    print(f"  device   uses the source address, so the firmware works on any Wi-Fi this PC is on")
    if beacon.listen:
        print(f"  replies  recorded in {beacon.writer.path}")
    else:
        print("  replies  not listened for (--no-listen)")

    last_targets = None
    try:
        while True:
            if not beacon.send_round():
                print("  no target to broadcast to (no address?)", file=sys.stderr)
            if beacon.last_targets != last_targets:
                last_targets = list(beacon.last_targets)
                print(f"  sending  {', '.join(f'{t}:{beacon.port}' for t in last_targets)}")
            beacon.note_changes(beacon.receive())
            if beacon.rounds % 30 == 0:
                say(f"  {beacon.sent} packet(s) sent, {beacon.replies} reply(ies) received")
            time.sleep(beacon.every)
    except KeyboardInterrupt:
        print()
    finally:
        beacon.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
