"""The one place that knows where the board is, and how sure we are.

The audit (P0016) found four implementations of "where is the other end" and three of them
cached an answer at startup. This module replaces them with a single record plus a single
resolver, and - just as important - a single *writer*.

What it stores, per device
--------------------------

    device_id     stable identity: the board's Wi-Fi MAC as `esp32-xxxxxxxxxxxx`.
                  Not an address, not a firmware version. This is what makes "the same
                  board came back on a new address" distinguishable from "a different
                  board took that address".
    host          where it was last seen. A dynamic network property.
    source        how we came to believe it: `beacon-reply`, `http-probe`, `camera-txt`,
                  `manual`, `default`. The last two are candidates, not findings.
    first_seen / last_seen / verified_at
    generation    bumped whenever `host` changes for that device, so a consumer holding
                  an old reading can tell it is stale even if the address looks the same.
    state         verified / discovered / stale / unknown  (see below)

The states, and why they are not one boolean:

    verified     the address answered *as this device*: either a beacon reply arrived from
                 it, or an HTTP check returned the same device_id. Reachability of an
                 address is not the same as the identity at that address, and this is the
                 only state that claims the former.
    discovered   an address is known but has not been confirmed since it was learned.
    stale        it was verified, but longer ago than `STALE_AFTER_S`.
    unknown      nothing is known.

Single writer
-------------

`run/devices.json` is written by exactly one runtime component: the discovery service
(`tools/beacon.py`). Nothing else writes it. Everything else - serve, main, the tools -
only reads, through `Resolver`. That is the rule the audit asked for, and it is why
`start.sh` no longer writes anything but the manual hint file.

Two other inputs are read, never written here:

    run/camera.txt      the pre-existing compatibility hint. Written by start.sh when a
                        human passes `--source`, and nothing else. Still honoured, second.
    the TCP probe       HTTP checks that confirm an address answers *as a given device*.

Atomic updates
--------------

Writes go through `contract.write_json`, which writes a temporary file in the same
directory and renames it - so a reader never sees half a record.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from typing import Dict, Optional

import contract

SCHEMA = "p0016.devices/1"

DEFAULT_STATE_PATH = None          # set by callers; see state_path()

#: A device verified longer ago than this is `stale`, not `verified`. Chosen from the beacon
#: period (2 s) times a generous factor: several misses is a real absence, one miss is not.
STALE_AFTER_S = 20.0

#: How long a `discovered` (never verified) address is worth trying at all.
DISCOVERED_TRUST_S = 90.0

DISCOVERY_PORT = 9999

STATE_VERIFIED = "verified"
STATE_DISCOVERED = "discovered"
STATE_STALE = "stale"
STATE_UNKNOWN = "unknown"
#: Two devices of the right type both answered. Not a state to guess from - see Registry.best.
STATE_AMBIGUOUS = "ambiguous"


def repo_root() -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.dirname(os.path.dirname(here))


def state_path() -> str:
    return os.path.join(repo_root(), "run", "devices.json")


def hint_path() -> str:
    """The pre-existing compatibility hint, `run/camera.txt`."""
    return os.path.join(repo_root(), "run", "camera.txt")


def parse_host(text: str) -> str:
    """`http://1.2.3.4:80/stream` -> `1.2.3.4`. Returns "" if there is no host in it."""
    value = (text or "").strip()
    if not value:
        return ""
    if "://" in value:
        value = value.split("://", 1)[1]
    value = value.split("/", 1)[0]
    value = value.split("?", 1)[0]
    # A bracketed IPv6 host; this project uses IPv4 but the parse should not lie about it.
    if value.startswith("["):
        return value.split("]", 1)[0][1:]
    if value.count(":") == 1:
        value = value.split(":", 1)[0]
    return value


# ---------------------------------------------------------------------------
# the record
# ---------------------------------------------------------------------------

class Registry:
    """The device record. Read it; the discovery service writes it."""

    def __init__(self, path: Optional[str] = None, now: Optional[float] = None):
        self.path = path or state_path()
        self._now = now
        self._doc: Optional[dict] = None
        self._loaded_at = 0.0

    # -- loading ----------------------------------------------------------

    def document(self, refresh: bool = True) -> dict:
        """The record, re-read from disk unless asked not to.

        Re-read every time on purpose: this file is written by another process, and a
        registry that only reads at startup is exactly the defect the audit found.
        """
        now = self._now or time.time()
        if refresh or self._doc is None:
            try:
                with open(self.path, encoding="utf-8") as handle:
                    document = json.load(handle)
                if not isinstance(document, dict) or document.get("schema") != SCHEMA:
                    document = None
            except (OSError, ValueError):
                document = None
            self._doc = document
            self._loaded_at = now
        return self._doc or {"schema": SCHEMA, "generation": 0, "devices": {}}

    def devices(self) -> Dict[str, dict]:
        doc = self.document()
        devices = doc.get("devices")
        return devices if isinstance(devices, dict) else {}

    def generation(self) -> int:
        try:
            return int(self.document().get("generation") or 0)
        except (TypeError, ValueError):
            return 0

    # -- classification ---------------------------------------------------

    def state_of(self, device: dict, now: Optional[float] = None) -> str:
        now = now if now is not None else time.time()
        if not device or not device.get("host"):
            return STATE_UNKNOWN
        if device.get("source") in ("default", "manual"):
            # A candidate is never "verified": nobody checked what is at that address.
            return STATE_DISCOVERED
        verified = device.get("verified_at")
        if isinstance(verified, (int, float)) and not isinstance(verified, bool):
            if now - verified <= STALE_AFTER_S:
                return STATE_VERIFIED
            return STATE_STALE
        seen = device.get("last_seen")
        if isinstance(seen, (int, float)) and not isinstance(seen, bool):
            if now - seen <= DISCOVERED_TRUST_S:
                return STATE_DISCOVERED
        return STATE_STALE

    def best(self, device_type: str = "camera", now: Optional[float] = None) -> Optional[dict]:
        """The one device to talk to, or None when there is not exactly one.

        Two different `device_id`s are two different boards. Picking the fresher of them
        would be a silent choice, and the failure it causes - driving the wrong car park's
        lights, or reading another device's magnetometers - is not one the operator can
        see. So an ambiguous set returns None and the caller reports it (see
        `ambiguity()`); one device answering from two addresses is the same identity, and
        the newest record wins.
        """
        now = now if now is not None else time.time()
        verified = {}
        discovered = {}
        for device in self.devices().values():
            if not isinstance(device, dict):
                continue
            if device_type and device.get("type") not in (device_type, None):
                continue
            state = self.state_of(device, now)
            if state == STATE_VERIFIED:
                verified[device.get("device_id")] = device
            elif state == STATE_DISCOVERED:
                discovered[device.get("device_id")] = device

        pool = verified or discovered
        if not pool:
            return None
        if len(pool) > 1:
            return None                       # ambiguous, deliberately
        return next(iter(pool.values()))

    def ambiguity(self, now: Optional[float] = None) -> list:
        """Every device that would qualify - the list to show when there is more than one."""
        now = now if now is not None else time.time()
        return [d for d in self.devices().values()
                if isinstance(d, dict)
                and self.state_of(d, now) in (STATE_VERIFIED, STATE_DISCOVERED)]


# ---------------------------------------------------------------------------
# the resolver every consumer uses
# ---------------------------------------------------------------------------

class Resolution:
    """Where the board is, what we are basing that on, and how sure we are."""

    def __init__(self, host: str = "", source: str = "none", state: str = STATE_UNKNOWN,
                 device: Optional[dict] = None, reason: str = ""):
        self.host = host
        self.source = source
        self.state = state
        self.device = device or {}
        self.reason = reason

    @property
    def url(self) -> str:
        return f"http://{self.host}" if self.host else ""

    @property
    def usable(self) -> bool:
        """Whether a consumer should try this address at all."""
        return bool(self.host) and self.state != STATE_UNKNOWN

    @property
    def verified(self) -> bool:
        return self.state == STATE_VERIFIED

    @property
    def device_id(self) -> str:
        return self.device.get("device_id") or ""

    def __repr__(self) -> str:                                  # pragma: no cover - debugging
        return f"Resolution({self.host!r}, {self.source}, {self.state})"


class Resolver:
    """The single entry point for "where is the board".

    Order, and why:

      1. **registry, verified** - a beacon reply arrived from it, or an HTTP check confirmed
         the device_id. This is the only source that carries an identity.
      2. **registry, discovered** - known but unconfirmed. Still better than a guess, and
         marked as such so callers can say so.
      3. **run/camera.txt** - the compatibility hint. Kept because several tools are told
         addresses that way, and because an operator who types `--source` expects it to be
         used.
      4. **the compiled-in default** - a *candidate*, labelled `default`, never `verified`.
    """

    def __init__(self, registry: Optional[Registry] = None, now: Optional[float] = None):
        self.registry = registry or Registry(now=now)

    def resolve(self, now: Optional[float] = None) -> Resolution:
        now = now if now is not None else time.time()
        devices = self.registry.devices()
        best = self.registry.best(now=now)
        if best is not None:
            state = self.registry.state_of(best, now)
            return Resolution(best.get("host", ""), best.get("source", "registry"),
                              state, best)

        ambiguous = self.registry.ambiguity(now)
        if len(ambiguous) > 1:
            # Do not fall through to the hint: an address that happens to be configured is
            # not a resolution of "which board", and pretending otherwise would hide the
            # only fact worth reporting.
            return Resolution("", "ambiguous", STATE_AMBIGUOUS, {},
                              f"{len(ambiguous)} devices answered; refusing to choose")

        # A device we know about but cannot currently trust: say which and why, rather than
        # silently falling through to whatever address happens to be configured.
        stale = [d for d in devices.values()
                 if isinstance(d, dict) and self.registry.state_of(d, now) == STATE_STALE]
        if stale:
            stale.sort(key=lambda d: d.get("verified_at") or 0, reverse=True)
            device = stale[0]
            return Resolution(device.get("host", ""), "registry-stale", STATE_STALE, device,
                              "no device has answered recently")

        hint = _read_hint()
        if hint:
            return Resolution(hint, "camera-txt", STATE_DISCOVERED,
                              {"host": hint, "source": "camera-txt"},
                              "from run/camera.txt; no device has confirmed it")

        return Resolution(DEFAULT_HOST, "default", STATE_DISCOVERED,
                          {"host": DEFAULT_HOST, "source": "default"},
                          "the compiled-in candidate address, never verified")


#: The address this project has always used. A candidate, not a finding.
DEFAULT_HOST = "192.168.3.118"


def _read_hint() -> str:
    try:
        with open(hint_path(), encoding="utf-8") as handle:
            return parse_host(handle.read())
    except OSError:
        return ""


# ---------------------------------------------------------------------------
# writing (discovery service only)
# ---------------------------------------------------------------------------

class Writer:
    """The single writer of `run/devices.json`.

    Used by `tools/beacon.py`, which is the only process that receives discovery replies.
    Nothing else should construct this - `test_only_one_writer` asserts that no other
    module even imports it.
    """

    def __init__(self, path: Optional[str] = None):
        self.path = path or state_path()
        self._lock = None
        try:
            import threading
            self._lock = threading.Lock()
        except Exception:                                       # noqa: BLE001
            pass

    def note_device(self, device_id: str, host: str, source: str, *,
                    device_type: str = "camera", firmware: str = "",
                    proto: int = 0, now: Optional[float] = None,
                    verified: bool = True) -> Optional[dict]:
        """Record that `device_id` was seen at `host`. Returns the record if anything changed.

        `generation` is bumped only when the host for that identity changes: consumers use
        it to know that an address they cached is about a different network position.
        """
        now = now if now is not None else time.time()
        if not device_id or not host:
            return None
        lock = self._lock
        if lock:
            lock.acquire()
        try:
            document = self._load()
            devices = document.setdefault("devices", {})
            record = devices.get(device_id)
            changed = False
            if record is None:
                record = {"device_id": device_id, "first_seen": now, "generation": 1}
                devices[device_id] = record
                changed = True
            if record.get("host") != host:
                record["host"] = host
                record["generation"] = int(document.get("generation", 0)) + 1
                changed = True
            if record.get("firmware") != firmware and firmware:
                record["firmware"] = firmware
                changed = True
            if proto and record.get("proto") != proto:
                record["proto"] = proto
                changed = True
            record["type"] = device_type or record.get("type") or "camera"
            if source and record.get("source") != source:
                record["source"] = source
                changed = True
            record["last_seen"] = now
            if verified:
                record["verified_at"] = now
            if not changed and document.get("schema"):
                # Nothing about the device changed, but last_seen did: that is still a
                # write, so the file's mtime is a heartbeat. Cheap and bounded by the
                # beacon rate.
                pass
            document["schema"] = SCHEMA
            document["updated_at"] = int(now)
            document["generation"] = max(int(record.get("generation", 1)),
                                         int(document.get("generation", 0)))
            self._save(document)
            return record
        finally:
            if lock:
                lock.release()

    def note_candidate(self, host: str, source: str = "camera-txt",
                       now: Optional[float] = None) -> None:
        """Record an address with no identity behind it (the compat hint).

        Stored under a synthetic id so it is visible but never mistaken for a device.
        """
        now = now if now is not None else time.time()
        self.note_device(f"candidate:{host}", host, source, device_type="camera",
                         now=now, verified=False)

    # -- io ---------------------------------------------------------------

    def _load(self) -> dict:
        try:
            with open(self.path, encoding="utf-8") as handle:
                document = json.load(handle)
        except (OSError, ValueError):
            document = None
        if not isinstance(document, dict) or document.get("schema") != SCHEMA:
            document = {"schema": SCHEMA, "generation": 0, "devices": {}}
        if not isinstance(document.get("devices"), dict):
            document["devices"] = {}
        return document

    def _save(self, document: dict) -> None:
        contract.write_json(self.path, document)


# ---------------------------------------------------------------------------
# identity check over HTTP (works against firmware that cannot reply)
# ---------------------------------------------------------------------------

def probe_identity(host: str, timeout: float = 2.0) -> dict:
    """Ask `host` who it is, over the diagnostics endpoint.

    Returns {"ok": bool, "device_id": str, "firmware": str, "reason": str}. Firmware older
    than 0.3.0 has no `/api/diag`, so `ok` is False and the caller must say "reachable but
    identity unknown" rather than inventing one.
    """
    if not host:
        return {"ok": False, "device_id": "", "firmware": "", "reason": "no host"}
    url = f"http://{host}/api/diag"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            document = json.loads(response.read(65536).decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return {"ok": False, "device_id": "", "firmware": "",
                "reason": f"/api/diag returned HTTP {exc.code} (firmware without it?)"}
    except (urllib.error.URLError, OSError) as exc:
        return {"ok": False, "device_id": "", "firmware": "", "reason": str(exc)}
    except ValueError as exc:
        return {"ok": False, "device_id": "", "firmware": "", "reason": f"not JSON: {exc}"}
    identity = document.get("identity") if isinstance(document, dict) else None
    if not isinstance(identity, dict):
        return {"ok": False, "device_id": "", "firmware": "",
                "reason": "the document has no identity section"}
    device_id = identity.get("device_id") or ""
    if not device_id:
        return {"ok": False, "device_id": "", "firmware": identity.get("firmware", ""),
                "reason": "firmware reports no device_id (older than 0.3.0)"}
    return {"ok": True, "device_id": device_id,
            "firmware": identity.get("firmware", ""), "reason": ""}
