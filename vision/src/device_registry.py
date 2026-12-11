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
from typing import Dict, Optional, Tuple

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

TARGET_SCHEMA = "p0016.target/1"

#: Placeholder ids that prove nothing. `esp32-unknown` is what a board reports when it could not
#: read its own MAC; treating it as an identity would let any such board inherit the binding.
UNPROVABLE_IDS = ("esp32-unknown", "", "unknown", "esp32-")


def target_path() -> str:
    """Where the operator's choice of target device lives.

    Separate from `devices.json` on purpose. That file is *observation* - what answered, when,
    where - and has exactly one writer (the discovery service). This file is a *decision*, and
    decisions are made by a person running a command. Mixing them would mean the discovery
    service rewriting the operator's choice, or the operator's tool rewriting observations.
    """
    return os.path.join(repo_root(), "run", "target.json")


def is_provable_id(device_id: str) -> bool:
    return bool(device_id) and device_id not in UNPROVABLE_IDS and len(device_id) >= 8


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


class Target:
    """The device this installation is *about*. Read-only here; `tools/bind.py` writes it.

    Why a binding at all: without one, a resolver answering "which board" from "what is
    currently answering" changes its mind by itself. Board A goes quiet, board B arrives on the
    same network, and the lights start following B - which is a silent change of target that
    the operator cannot see and would never have agreed to. A binding makes that a decision
    somebody has to take.
    """

    def __init__(self, path: Optional[str] = None):
        self.path = path or target_path()

    def document(self) -> dict:
        try:
            with open(self.path, encoding="utf-8") as handle:
                document = json.load(handle)
        except (OSError, ValueError):
            return {}
        if not isinstance(document, dict) or document.get("schema") != TARGET_SCHEMA:
            return {}
        return document

    def device_id(self) -> str:
        device_id = self.document().get("device_id") or ""
        return device_id if is_provable_id(device_id) else ""

    def bound_at(self) -> Optional[float]:
        stamp = self.document().get("bound_at")
        return float(stamp) if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) else None

    def bound_by(self) -> str:
        return self.document().get("bound_by") or ""


# ---------------------------------------------------------------------------
# the resolver every consumer uses
# ---------------------------------------------------------------------------

class Resolution:
    """Where the board is, what we are basing that on, and how sure we are.

    Callers get the identity and the generation as well as the address, because an address
    alone cannot express "these observations are about a different device now" - and that is
    exactly the question every consumer has to answer when it holds a cache.
    """

    def __init__(self, host: str = "", source: str = "none", state: str = STATE_UNKNOWN,
                 device: Optional[dict] = None, reason: str = "",
                 bound_id: str = "", generation: int = 0):
        self.host = host
        self.source = source
        self.state = state
        self.device = device or {}
        self.reason = reason
        self.bound_id = bound_id
        self.generation = generation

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

    @property
    def is_bound_device(self) -> bool:
        """True when this resolution is about the device the operator chose."""
        return bool(self.bound_id) and self.device_id == self.bound_id

    @property
    def allows_business_data(self) -> bool:
        """Whether observations from this address may be shown as *this installation's* data.

        Only a verified reading of the bound device qualifies: anything else - a candidate, a
        stale record, an unbound device, an address with no identity behind it - may be probed
        and displayed as provisional, but must not be presented as the car park's own state.
        """
        return self.state == STATE_VERIFIED and self.is_bound_device

    @property
    def allows_probe(self) -> bool:
        """Whether it is worth sending an HTTP request there at all."""
        return bool(self.host) and self.state in (STATE_VERIFIED, STATE_DISCOVERED, STATE_STALE)

    def signature(self) -> tuple:
        """What a consumer should compare to notice that its cache has gone out of date.

        It carries the admission decision as well as the address, because leaving either out
        lets a cache survive a change that invalidated it: binding or unbinding changes whether
        data from this address may be used at all, and that is not visible in host/generation.
        """
        return (self.device_id, self.host, self.generation, self.state,
                self.bound_id, self.allows_business_data)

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
        target = Target()
        bound_id = target.device_id()
        devices = self.registry.devices()

        if bound_id:
            return self._resolve_bound(bound_id, devices, now)

        # No binding: the installation has never been told which board it is about. Exactly one
        # provable identity is then the only thing that can be meant.
        candidates = [d for d in devices.values()
                      if isinstance(d, dict)
                      and is_provable_id(d.get("device_id") or "")
                      and self.registry.state_of(d, now) in (STATE_VERIFIED, STATE_DISCOVERED)]
        identities = {d.get("device_id") for d in candidates}
        if len(identities) > 1:
            return Resolution("", "ambiguous", STATE_AMBIGUOUS, {},
                              f"{len(identities)} devices answered and none is bound; "
                              f"run ./tools/bind.py --auto to choose one")
        if len(candidates) == 1:
            device = candidates[0]
            state = self.registry.state_of(device, now)
            return Resolution(device.get("host", ""), device.get("source", "registry"), state,
                              device, "", generation=int(device.get("generation") or 0))

        # An address we know nothing provable about. Before offering it, ask who is there: a
        # candidate that turns out to be a *different* device must not be admitted, and the
        # only way to tell is to ask. Budgeted, so several consumers converge on one answer.
        hint = _read_hint()
        if hint:
            return self._probe_candidate(hint, "camera-txt", now)

        # One known device, but it has gone quiet. Say so - falling through to the hint would
        # hide the only interesting fact ("the board we know about is not answering").
        known = [d for d in devices.values()
                 if isinstance(d, dict) and is_provable_id(d.get("device_id") or "")]
        if len(known) == 1 and self.registry.state_of(known[0], now) == STATE_STALE:
            device = known[0]
            return Resolution(device.get("host", ""), "registry-stale", STATE_STALE, device,
                              "the only known device has not answered for a while",
                              generation=int(device.get("generation") or 0))

        # Nothing provable. The hint and the compiled-in default are candidates only.
        hint = _read_hint()
        if hint:
            return Resolution(hint, "camera-txt", STATE_DISCOVERED,
                              {"host": hint, "source": "camera-txt"},
                              "from run/camera.txt; no device has confirmed it")
        return Resolution(DEFAULT_HOST, "default", STATE_DISCOVERED,
                          {"host": DEFAULT_HOST, "source": "default"},
                          "the compiled-in candidate address, never verified")

    def _identity_conflict(self, bound_id: str, host: str, device: dict,
                           now: float) -> Tuple[str, bool]:
        """(the identity occupying `bound_id`'s address or "", whether the bound device answered).

        Two sources of evidence, and the newer one wins:

        * a conflict already observed (remembered, so that a later failed probe cannot quietly
          re-admit an address we know answers as somebody else);
        * a probe right now, budgeted per address by `probe_identity_cached`.

        A probe that does not answer is *not* evidence of a conflict - a board busy with its single
        camera slot is not a different board - so only an answer naming another device revokes. The
        remembered conflict is kept until the bound device itself answers at that address.

        The second element is what makes the probe useful in the other direction: an answer *from*
        the bound device is the same claim the beacon makes, obtained directly and just now, so it
        can stand in for a beacon record that has aged out.
        """
        if not host:
            return ("", False)
        known = address_conflict(bound_id, host)
        # Always ask (budgeted). Returning the remembered conflict without asking would make the
        # revocation permanent: the only thing that can clear it is the bound device answering here.
        probe = probe_identity_cached(host, now=now)
        answered = probe.get("ok") and probe.get("device_id")
        if answered and probe["device_id"] != bound_id:
            note_address_conflict(bound_id, host, probe["device_id"], now)
            return (probe["device_id"], False)
        if answered:
            # The bound device itself answered here: the earlier conflict, if any, is history.
            forget_address_conflict(bound_id, host)
            return ("", True)
        # No answer: not evidence either way, so fall back to what we saw before - unless the
        # record has been verified again since, which is newer evidence than the conflict.
        verified_at = device.get("verified_at")
        newer_record = (isinstance(verified_at, (int, float))
                        and not isinstance(verified_at, bool)
                        and known is not None
                        and verified_at > known[1])
        if known is not None and not newer_record:
            return (known[0], False)
        return ("", False)

    def _probe_candidate(self, host: str, source: str, now: float) -> Resolution:
        """Decide what a candidate address may be used for, by asking who answers there.

        The answer is used for *this* resolution and then forgotten. It is not written to the
        device record: the record is what the discovery service observed, and it has exactly one
        writer. A resolver that wrote would mean every reader mutating the file another process
        owns - the same two-writers problem the record was built to avoid, just quieter.
        """
        probe = probe_identity_cached(host, now=now)
        if probe.get("ok") and probe.get("device_id"):
            device_id = probe["device_id"]
            known = self.registry.devices().get(device_id) or {}
            # Admitted for *this* answer only. Anything that wants to treat it as the device's
            # current state has to wait for the discovery service to record it.
            device = {
                "device_id": device_id,
                "host": host,
                "source": "http-probe",
                "firmware": probe.get("firmware") or known.get("firmware") or "",
                "generation": int(known.get("generation") or 0),
                "verified_at": now,
                "probed_only": True,
            }
            return Resolution(host, "http-probe", STATE_VERIFIED, device,
                              "", generation=int(device.get("generation") or 0))
        return Resolution(host, source, STATE_DISCOVERED,
                          {"host": host, "source": source},
                          f"candidate: {probe.get('reason') or 'no identity confirmed'}")

    def _resolve_bound(self, bound_id: str, devices: dict, now: float) -> Resolution:
        """Resolve *the bound device*, and nothing else.

        This is the whole point of the binding: when A is offline and B answers, the answer is
        "A is not answering" - never "B is the target now". A change of target is an operator
        decision, and `./tools/bind.py` is where it is made.
        """
        device = devices.get(bound_id)
        if not isinstance(device, dict):
            return Resolution("", "bound-missing", STATE_UNKNOWN, {"device_id": bound_id},
                              f"the bound device {bound_id} has never been seen", bound_id=bound_id)
        state = self.registry.state_of(device, now)
        if state in (STATE_VERIFIED, STATE_DISCOVERED):
            host = device.get("host", "")
            # A record being in date says the record is recent; it does not say the address still
            # belongs to this device. For an address about to be handed to a *business* consumer,
            # ask who is there. The probe is budgeted per address (PROBE_BUDGET_S), so this is one
            # request per window, never one per frame.
            other, _ = self._identity_conflict(bound_id, host, device, now)
            if other:
                return Resolution("", "address-taken", STATE_UNKNOWN, device,
                                  f"{host} now answers as {other}, not the bound {bound_id}",
                                  bound_id=bound_id,
                                  generation=int(device.get("generation") or 0))
            return Resolution(host, device.get("source", "registry"), state,
                              device, "", bound_id=bound_id,
                              generation=int(device.get("generation") or 0))
        if state == STATE_STALE:
            host = device.get("host", "")
            # Same question as the verified branch, and the same memory of the answer: a stale record
            # whose address now answers as another device is not this installation's board.
            other, confirmed = self._identity_conflict(bound_id, host, device, now)
            if other:
                return Resolution("", "address-taken", STATE_UNKNOWN, device,
                                  f"{host} now answers as {other}, not the bound {bound_id}",
                                  bound_id=bound_id,
                                  generation=int(device.get("generation") or 0))
            if confirmed:
                # The beacon's record has aged out, but the address answers as the bound device
                # *now*. That is the same claim the beacon makes, obtained directly - refusing it
                # would mean refusing a board that is streaming into our own socket, which is what
                # made `main.py` alone (and `start.sh edit`, which stops the beacon) look hung.
                verified_at = device.get("verified_at")
                age = f"{now - verified_at:.0f} s" if isinstance(verified_at, (int, float)) \
                    else "unknown"
                fresh = dict(device, source="http-probe", verified_at=now)
                return Resolution(host, "http-probe", STATE_VERIFIED, fresh,
                                  f"the bound device {bound_id} answered at {host} just now "
                                  f"(no beacon reply for {age})",
                                  bound_id=bound_id,
                                  generation=int(device.get("generation") or 0))
            return Resolution(host, "registry-stale", STATE_STALE, device,
                              f"the bound device {bound_id} has not answered for a while",
                              bound_id=bound_id,
                              generation=int(device.get("generation") or 0))
        return Resolution("", "bound-unusable", STATE_UNKNOWN, device,
                          f"no usable address for the bound device {bound_id}",
                          bound_id=bound_id,
                          generation=int(device.get("generation") or 0))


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

#: Identity probes are budgeted per address: several consumers need to know "is the thing at
#: this address who we think", and none of them may ask per frame. One probe per address per
#: window, shared, is enough - the answer changes when the address changes, not faster.
PROBE_BUDGET_S = 30.0
_probe_cache: Dict[str, tuple] = {}
#: (bound_id, host) -> (other_device_id, observed_at). A conflict we have actually seen. It is
#: remembered rather than re-derived because the next probe may fail (a board busy streaming times
#: out), and "the probe failed" must not quietly re-admit an address we know answers as somebody
#: else. Bounded like the probe cache, and cleared by evidence in the other direction: the bound
#: device answering at that address.
_address_conflicts: Dict[tuple, tuple] = {}
_probe_lock = None


def _lock():
    global _probe_lock
    if _probe_lock is None:
        import threading
        _probe_lock = threading.Lock()
    return _probe_lock


def probe_identity_cached(host: str, timeout: float = 2.0,
                          now: Optional[float] = None) -> dict:
    """`probe_identity`, at most once per address per PROBE_BUDGET_S.

    Returns the cached answer (including a cached failure - a board that did not answer one
    second ago is not worth asking again on the next frame, and a burst of consumers all asking
    at once is exactly the load this avoids).

    Use this from consumers. Use the uncached one when the answer must be fresh - an operator
    command, or a test.
    """
    if not host:
        return {"ok": False, "device_id": "", "firmware": "", "reason": "no host"}
    now = now if now is not None else time.time()
    with _lock():
        entry = _probe_cache.get(host)
        if entry is not None and (now - entry[0]) < PROBE_BUDGET_S:
            return dict(entry[1], cached=True)
    result = probe_identity(host, timeout=timeout)
    with _lock():
        if len(_probe_cache) > 64:
            # Bounded: an installation that sees many transient addresses must not grow this.
            for key in sorted(_probe_cache, key=lambda k: _probe_cache[k][0])[:32]:
                del _probe_cache[key]
        _probe_cache[host] = (now, result)
    return dict(result, cached=False)


def forget_probe(host: str) -> None:
    with _lock():
        _probe_cache.pop(host, None)


def note_address_conflict(device_id: str, host: str, other_id: str,
                          now: Optional[float] = None) -> None:
    """Remember that `host` answers as `other_id`, not as `device_id`.

    Called by the resolver when a probe says so. Remembering it is the point: the admission
    decision is taken on every resolve, and the evidence that revoked it must not evaporate with
    the probe cache.
    """
    if not device_id or not host or not other_id:
        return
    now = now if now is not None else time.time()
    with _lock():
        if len(_address_conflicts) > 64:
            for key in sorted(_address_conflicts, key=lambda k: _address_conflicts[k][1])[:32]:
                del _address_conflicts[key]
        _address_conflicts[(device_id, host)] = (other_id, now)


def forget_address_conflict(device_id: str, host: str) -> None:
    with _lock():
        _address_conflicts.pop((device_id, host), None)


def forget_all_conflicts() -> None:
    """Forget every remembered conflict.

    The memory is per process, which matches the installation: one vision stack, one board it is
    about. Tests stand up several fictional installations in one process, so they reset it - and so
    does anything that decides the situation has changed underneath it.
    """
    with _lock():
        _address_conflicts.clear()


def address_conflict(device_id: str, host: str) -> Optional[tuple]:
    """(other_device_id, observed_at) if this address is known to answer as somebody else."""
    with _lock():
        return _address_conflicts.get((device_id, host))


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
