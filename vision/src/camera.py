"""Camera input for the parking vision PoC.

Two backends, chosen because the ESP32-S3-CAM's MJPEG stream is not readable by
OpenCV's bundled FFmpeg here:

* :class:`OpenCvVideoCapture` - plain ``cv2.VideoCapture``. Tried first, because
  it is the obvious answer and it does work for files and for some cameras.
* :class:`MjpegHttpReader` - a hand-rolled ``multipart/x-mixed-replace`` reader:
  parse the boundary, read ``Content-Length``, hand the JPEG bytes to
  ``cv2.imdecode``. Nothing but the standard library and OpenCV.

``open_camera()`` tries the first and falls back to the second, so callers do not
need to care which one is in use.

Measured on 2026-10-05 against http://192.168.3.118/stream:
``cv2.VideoCapture`` reports ``isOpened() == False`` ("Couldn't read video stream
from file"), while :class:`MjpegHttpReader` delivers ~13-14 fps at 800x600.

The reader drains the socket on its own thread, because a caller's cadence must not be able to
starve the connection - see :meth:`MjpegHttpReader._pump` for the numbers that made that matter.
"""

from __future__ import annotations

import re
import socket
import threading
import time
from collections import deque
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Deque, Optional, Tuple

import cv2
import numpy as np

# The firmware sends this boundary; used only if the HTTP response does not
# advertise one.
DEFAULT_BOUNDARY = b"parkinglotcamboundary"

# Refuse to buffer more than this while hunting for a frame. A 800x600 JPEG is
# ~25 KB, so 4 MB is several frames of slack before we resynchronise.
MAX_BUFFER = 4 * 1024 * 1024

# How much to take off the socket in one go. The stream is about 282 KB/s in 25 KB frames, so a
# 64 KB read is two or three frames and one syscall each, instead of 8192 bytes and four syscalls
# per frame - which is what used to leave this reader 40% behind the stream.
READ_SIZE = 64 * 1024

# A single chunk cannot contain more than a few frames; a bound keeps a corrupted buffer from
# spinning the reader thread forever.
MAX_FRAMES_PER_READ = 8

# How many decoded frames may wait for the caller. Two: enough that a burst is not thrown away,
# short enough that the caller is never more than a frame or two behind the camera.
MAX_PENDING = 2


@dataclass
class StreamStats:
    """Lightweight counters so the caller can report real fps and stalls.

    The connection fields exist because "is there a connection" was being inferred from
    `last_frame_at > 0`, which is a different question and answers it wrongly in both
    directions: a stream that opened and never delivered a frame looks disconnected, and a
    stream that delivered one frame and then wedged looks connected - which is the case that
    actually happens here. `connected` is maintained by the reader thread from the real
    socket lifecycle; nothing infers it.
    """

    frames: int = 0              # decoded, whether or not the caller was quick enough to take it
    skipped: int = 0             # decoded but replaced by a newer one before the caller asked
    reconnects: int = 0          # reconnect *attempts*, as it always did
    decode_failures: int = 0
    started_at: float = field(default_factory=time.time)
    last_frame_at: float = 0.0

    # -- connection lifecycle, maintained by MJPEGStream ---------------------
    connected: bool = False          # holding an open response right now
    connected_since: float = 0.0     # when the current connection opened
    disconnected_since: float = 0.0  # when it last closed, 0 if never connected
    connect_attempts: int = 0        # including the first one
    reconnect_failures: int = 0      # attempts that did not produce a connection
    last_reconnect_ok: Optional[bool] = None
    last_disconnect_reason: str = ""  # why the socket went away, "" if it has not
    last_reconnect_at: float = 0.0
    first_frame_at: float = 0.0      # 0 = never delivered a frame at all

    # -- address, when it can change under us --------------------------------
    source_switches: int = 0         # times the URL was replaced by a re-resolution
    last_switch_reason: str = ""     # why the URL changed (or why a switch was refused)
    frames_discarded_on_switch: int = 0   # queued frames dropped because they were the old input
    # Where we are asking / where the last decoded frame actually came from. The diagnostics
    # need both, and the first version read a `stats.url` that did not exist, so
    # source_effective silently stayed at whatever the process was launched with.
    url: str = ""
    last_frame_url: str = ""

    def fps(self) -> float:
        dt = max(time.time() - self.started_at, 1e-6)
        return self.frames / dt

    def age_of_last_frame(self) -> Optional[float]:
        """Seconds since the last decoded frame, or None if there has never been one."""
        if not self.last_frame_at:
            return None
        return max(time.time() - self.last_frame_at, 0.0)

    def summary(self) -> str:
        return (f"frames={self.frames} fps={self.fps():.1f} skipped={self.skipped} "
                f"reconnects={self.reconnects} decode_failures={self.decode_failures} "
                f"connected={self.connected}")


class CameraError(RuntimeError):
    pass


class OpenCvVideoCapture:
    """Thin wrapper over ``cv2.VideoCapture``."""

    name = "opencv"

    def __init__(self, source: str):
        self.source = source
        self.stats = StreamStats()
        self.stats.url = str(source)
        self._cap = cv2.VideoCapture(source)
        if not self._cap.isOpened():
            self._cap.release()
            raise CameraError(f"cv2.VideoCapture could not open {source!r}")

    def read(self) -> Optional[np.ndarray]:
        ok, frame = self._cap.read()
        if not ok or frame is None:
            return None
        self.stats.frames += 1
        self.stats.last_frame_at = time.time()
        if not self.stats.first_frame_at:
            self.stats.first_frame_at = self.stats.last_frame_at
        return frame

    def close(self) -> None:
        self._cap.release()

    @property
    def resolution(self) -> Tuple[int, int]:
        return (int(self._cap.get(cv2.CAP_PROP_FRAME_WIDTH)),
                int(self._cap.get(cv2.CAP_PROP_FRAME_HEIGHT)))


class MjpegHttpReader:
    """Read an MJPEG ``multipart/x-mixed-replace`` stream over HTTP.

    The firmware always sends ``Content-Length`` per part, which makes framing
    trivial; if a future server omits it we fall back to scanning for the next
    boundary. The connection is re-established automatically, because a camera
    node rebooting (or an OTA) must not kill the viewer.
    """

    name = "mjpeg-http"

    _HEADER_RE = re.compile(rb"Content-Type:\s*image/jpeg", re.IGNORECASE)
    _LENGTH_RE = re.compile(rb"Content-Length:\s*(\d+)", re.IGNORECASE)

    def __init__(self, url: str, timeout: float = 6.0, reconnect_delay: float = 1.0,
                 threaded: bool = True, resolver=None, watchdog: float = 1.0):
        """`resolver` re-resolves the address on every reconnect attempt.

        Supply it only when the address was *discovered*. An explicit `--source`, a still
        image or a local camera must not be replaced by whatever discovery finds next: the
        operator said which input to use, and a discovery service is not entitled to overrule
        that. `main.py` decides, and leaves this None for those modes.
        """
        self.url = url
        self.resolver = resolver
        self.watchdog = watchdog
        self._last_check = 0.0
        # Remembered between watchdog ticks; see check_source().
        self._last_valid = True
        # "The target is admitted" and "a frame has arrived since it was admitted" are two facts.
        # Recovery is only reported when both hold: an admitted address that has not delivered
        # anything yet is not a recovered stream, and reporting it as one is how the reader used
        # to look healthy on an address it had just switched to and never heard from.
        self._admitted = True
        self._confirmed = False
        # The address a frame was last actually decoded from, as opposed to the one we are
        # asking for. The diagnostics need both.
        self.last_frame_url = ""
        self.timeout = timeout
        self.reconnect_delay = reconnect_delay
        self.stats = StreamStats()
        self._buf = bytearray()
        self._resp = None
        self._boundary = DEFAULT_BOUNDARY
        self._width = 0
        self._height = 0
        self._lock = threading.Lock()
        # (epoch, frame). The epoch is the connection the frame came from: a frame decoded
        # from the old socket can be in flight when the address changes, and appending it to
        # the queue the new connection feeds would present the old picture as the new input.
        self._pending: Deque[Tuple[int, np.ndarray]] = deque()
        self._epoch = 0
        self._frames_from_stale = 0
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._connect()                     # fail here, not in the background, if the URL is bad
        if threaded:
            self._thread = threading.Thread(target=self._pump, name="mjpeg-reader", daemon=True)
            self._thread.start()

    # -- connection handling -------------------------------------------------

    def _connect(self) -> None:
        self._close()
        self._buf.clear()
        req = urllib.request.Request(self.url, headers={"User-Agent": "parking-vision/0.1"})
        try:
            self._resp = urllib.request.urlopen(req, timeout=self.timeout)
        except (urllib.error.URLError, socket.timeout, OSError) as exc:
            raise CameraError(f"could not open {self.url!r}: {exc}") from exc

        ctype = self._resp.headers.get("Content-Type", "")
        m = re.search(r"boundary=([^;]+)", ctype)
        if m:
            self._boundary = m.group(1).strip().strip('"').encode()

        # The socket is open. That is the only thing this says: a connected stream that never
        # sends a byte is the failure this project keeps meeting, and it stays "connected".
        self.stats.connect_attempts += 1
        self.stats.connected = True
        self.stats.connected_since = time.time()
        self.stats.url = self.url

    def _close(self, reason: str = "") -> None:
        if self._resp is not None:
            try:
                self._resp.close()
            except Exception:
                pass
            self._resp = None
        if self.stats.connected:
            self.stats.connected = False
            self.stats.disconnected_since = time.time()
            if reason:
                self.stats.last_disconnect_reason = reason

    # -- frame extraction ---------------------------------------------------

    def _extract(self) -> Optional[bytes]:
        """Pull one JPEG out of the buffer, or None if not enough data yet."""
        start = self._HEADER_RE.search(self._buf)
        if start is None:
            # Nothing that looks like a part header: keep only a small tail.
            if len(self._buf) > MAX_BUFFER:
                del self._buf[:-4096]
            return None

        # Header block ends at the blank line.
        split = self._buf.find(b"\r\n\r\n", start.end())
        sep_len = 4
        if split < 0:
            split = self._buf.find(b"\n\n", start.end())
            sep_len = 2
        if split < 0:
            return None

        header = bytes(self._buf[start.start():split])
        body_start = split + sep_len

        m = self._LENGTH_RE.search(header)
        if m:
            length = int(m.group(1))
            if len(self._buf) - body_start < length:
                return None                      # wait for the rest
            jpeg = bytes(self._buf[body_start:body_start + length])
            del self._buf[:body_start + length]
            return jpeg

        # No Content-Length: take everything up to the next boundary.
        nxt = self._buf.find(b"--" + self._boundary, body_start)
        if nxt < 0:
            return None
        jpeg = bytes(self._buf[body_start:nxt])
        del self._buf[:nxt]
        return jpeg

    def _pump(self) -> None:
        """Drain the socket as fast as it will go, keeping only the newest frame.

        Not an optimization for its own sake. The device stops giving a client its full share when
        that client does not drain the socket, and this reader used to read 8192 bytes per call,
        once per frame of the caller's loop - 8 KB x 22 a second = 178 KB/s against a stream
        offering 282 KB/s, so it fell about 40% behind and the device slowed it down to match.
        Measured, same reader, same camera: pulling as fast as possible, 10.6 fps; pulling once
        every 45 ms, which is main.py's loop cadence, 6.2 fps. main.py was not slow because it
        computed slowly - its whole pipeline is 22 ms a frame - but because it did not read often
        enough, and its cadence should not be able to starve the connection.

        Frames wait in a queue two deep, oldest handed over first and the oldest dropped when it
        overflows. One slot would be simpler, and is what this had first, but it throws away a
        whole burst: measured against the real camera, the reader decoded 9.9 fps while a caller
        polling every 45 ms - main.py's cadence - took only 4.6, with 66 of 121 frames replaced
        before anyone asked for them. Two frames keeps the freshest of a burst and the one before
        it, at the cost of at most one frame of extra delay. `stats.skipped` counts what is lost.
        """
        while not self._stop.is_set():
            if self.resolver is not None and not self._admitted:
                # Stop reading the old connection entirely: it is producing input nobody may use,
                # and keeping the socket busy costs the board its single frame slot.
                self._close("no usable target")
                # Recovery must not depend on a caller that happens to be running: ask the same
                # watchdog the loop asks (its own throttle applies), and resume only if the target
                # is admitted again. The frame that follows is what confirms the recovery.
                self.check_source()
                if not self._admitted:
                    self._stop.wait(0.05)
                    continue
            if self._resp is None and not self._reconnect():
                continue
            with self._lock:
                epoch = self._epoch
                # Take a local reference under the lock. `force_reconnect()` can close the
                # response from another thread; dereferencing `self._resp` afterwards crashed
                # the pump with AttributeError: 'NoneType' has no attribute 'read'.
                resp = self._resp
            if resp is None:
                continue
            try:
                chunk = resp.read(READ_SIZE)
            except (socket.timeout, urllib.error.URLError, OSError, ValueError):
                chunk = b""
            if self._stop.is_set():
                break
            if not chunk:
                self._reconnect()
                continue

            self._buf.extend(chunk)
            if len(self._buf) > MAX_BUFFER:
                del self._buf[:-MAX_BUFFER // 2]

            # A chunk can hold several frames; take them all, but bound the loop so a buffer full
            # of rubbish cannot spin here forever.
            for _ in range(MAX_FRAMES_PER_READ):
                jpeg = self._extract()
                if jpeg is None:
                    break
                frame = self._decode(jpeg)
                if frame is None:
                    continue
                self._accept(frame, epoch)

    def _decode(self, jpeg: bytes) -> Optional[np.ndarray]:
        if len(jpeg) < 4 or jpeg[:2] != b"\xff\xd8":
            self.stats.decode_failures += 1
            return None
        frame = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
        if frame is None:
            self.stats.decode_failures += 1
            return None
        self._height, self._width = frame.shape[:2]
        # Deliberately no counting here: a frame that is decoded and then rejected (old epoch, or
        # an untrusted target) was never input. See _accept().
        return frame

    def read(self) -> Optional[np.ndarray]:
        """The newest frame decoded since the last call, or None if there is not a newer one.

        Returning None rather than repeating the last frame is deliberate: the caller's loop keeps
        the frame it has and works on it, so handing out the same picture twice would only double
        the detection cost for nothing.
        """
        if self._thread is None:                    # threaded=False: read inline, one chunk per call
            self._pump_once()
        if self.resolver is not None and not self._admitted:
            # There is no trustworthy target. The old connection may still be delivering, and
            # its frames must not reach the caller - that is what "not valid input" means for
            # whoever consumes it, not just for the watchdog's return value.
            self._drop_pending()
            return None
        with self._lock:
            while self._pending:
                epoch, frame = self._pending.popleft()
                if epoch == self._epoch:
                    return frame
                self._frames_from_stale += 1
            return None

    def _pump_once(self) -> None:
        """One synchronous read, for threaded=False and for the tests."""
        if self.resolver is not None and not self._admitted:
            self._close("no usable target")
            self.check_source()                 # throttled; may admit the target again
            if not self._admitted:
                return
        if self._resp is None and not self._reconnect():
            return
        with self._lock:
            epoch = self._epoch
            resp = self._resp
        if resp is None:
            return
        try:
            chunk = resp.read(READ_SIZE)
        except (socket.timeout, urllib.error.URLError, OSError, ValueError):
            chunk = b""
        if not chunk:
            self._reconnect()
            return
        self._buf.extend(chunk)
        if len(self._buf) > MAX_BUFFER:
            del self._buf[:-MAX_BUFFER // 2]
        for _ in range(MAX_FRAMES_PER_READ):
            jpeg = self._extract()
            if jpeg is None:
                break
            frame = self._decode(jpeg)
            if frame is not None:
                self._accept(frame, epoch)

    def check_source(self, now: Optional[float] = None) -> bool:
        """Actively verify that the current input is still the one we should be reading.

        Called from the caller's loop, not only from `_reconnect`. A board that changes
        address *while its old connection keeps streaming* was the case the reconnect-only
        version could not see: the stream never dropped, so no reconnect ever happened, and the
        reader stayed on a board that was no longer the target.

        Returns True when the input is still valid.

        The validity is *remembered*: between watchdog ticks this returns the last answer, not
        `True`. Returning True while throttled would undo the previous "not valid" on the very
        next iteration, so a caller sampling faster than the watchdog would see the input flip
        back to valid spuriously - and the frames still arriving from the untrusted connection
        would be accepted again.
        """
        if self.resolver is None:
            return True                                  # explicit input: nothing to check
        now = now if now is not None else time.time()
        if self._last_check and (now - self._last_check) < self.watchdog:
            return self._last_valid
        self._last_check = now

        try:
            candidate = self.resolver()
        except Exception as exc:                          # noqa: BLE001
            self.stats.last_switch_reason = f"resolver raised: {type(exc).__name__}: {exc}"
            # A broken resolver is not evidence either way: keep the previous verdict.
            return self._last_valid
        if not candidate:
            # Ambiguous, unknown or unbound: the old connection is not a valid input any more,
            # whatever it is still sending.
            self._admit(False)
            self._set_valid(False, "no usable address; the current input is not trusted")
            self._drop_pending()
            return False
        if candidate == self.url:
            self._admit(True)
            if not self._confirmed:
                # Admitted, but nothing has arrived from it since: this is "waiting", not
                # "recovered". The next frame turns this into True in _accept().
                self._set_valid(False, f"waiting for a frame from {self.url}")
                return False
            self._set_valid(True, "")
            return True
        self._admit(True, f"{self.url} -> {candidate}")
        self.force_reconnect(candidate)
        # The new address has been admitted and nothing has arrived from it yet.
        self._set_valid(False, f"{self.url} -> {candidate}")
        return False

    def _set_valid(self, valid: bool, reason: str) -> None:
        self._last_valid = valid
        if reason:
            self.stats.last_switch_reason = reason

    def _admit(self, admitted: bool, reason: str = "") -> None:
        """Record whether the *target* may be read. Not the same as the stream working."""
        if admitted != self._admitted:
            # A new admission has to be confirmed by a frame from that target.
            self._confirmed = False
        self._admitted = admitted
        if not admitted:
            self._confirmed = False
        if reason:
            self.stats.last_switch_reason = reason

    def _accept(self, frame, epoch: int) -> bool:
        """Queue a frame if it belongs to the current connection and the target is trusted.

        This is where "a valid frame arrived" is decided, and therefore where the counters that
        describe valid frames move. A rejected frame changes nothing except the rejection count.
        """
        with self._lock:
            if epoch != self._epoch or not self._admitted:
                self._frames_from_stale += 1
                return False
            if not self._confirmed:
                # First real frame from the admitted target *is* the recovery evidence.
                self._confirmed = True
                self._set_valid(True, "")
            if len(self._pending) >= MAX_PENDING:
                self._pending.popleft()
                self.stats.skipped += 1
            self._pending.append((epoch, frame))
            self.last_frame_url = self.url
            self.stats.last_frame_url = self.url
            self.stats.frames += 1
            self.stats.last_frame_at = time.time()
            if not self.stats.first_frame_at:
                self.stats.first_frame_at = self.stats.last_frame_at
            return True

    def _drop_pending(self) -> None:
        """Throw away frames queued from the previous input.

        They were decoded before the switch, so they describe the board we just left. Letting
        them through would present the old picture as the new one for up to a second.
        """
        dropped = 0
        with self._lock:
            dropped = len(self._pending)
            self._pending.clear()
            self.stats.frames_discarded_on_switch += dropped

    def force_reconnect(self, url: str) -> None:
        """Switch input now: replace the URL, drop buffered frames, close the socket.

        The socket is closed *before* the epoch is bumped. The other order leaves a window in which
        the pump reads a frame from the old socket under the new epoch - it captures the epoch and
        the response under one lock - and that old frame would be admitted as the first frame of
        the new target, confirming a recovery that never happened.
        """
        self._close(f"switching to {url}")
        with self._lock:
            self.url = url
            self.stats.url = url
            self._epoch += 1
            # A new connection is a new claim: nothing has arrived from it yet, so the stream is
            # not valid again until a frame from this epoch is accepted.
            self._confirmed = False
        self._last_valid = False
        self._drop_pending()
        self.stats.source_switches += 1
        self.stats.last_disconnect_reason = f"switched to {url}"

    def _next_url(self) -> Tuple[str, str]:
        """What to do about the address: ("keep", "") | ("switch", url) | ("none", "").

        Three outcomes, because two of them used to share `None`. "The address has not changed" and
        "there is no address I may use" are opposite instructions, and the reconnect path read both
        as the first one - so a reader whose target had become untrusted went on reconnecting to the
        very address it had just been told not to use.
        """
        if self.resolver is None:
            return ("keep", "")                              # explicit input: never re-resolved
        try:
            candidate = self.resolver()
        except Exception as exc:                             # noqa: BLE001 - never kill the pump
            self.stats.last_switch_reason = f"resolver raised: {type(exc).__name__}: {exc}"
            return ("keep", "")        # a broken resolver is not evidence that the address is bad
        if not candidate:
            self.stats.last_switch_reason = "the resolver has no usable address"
            return ("none", "")
        if candidate == self.url:
            return ("keep", "")
        self.stats.last_switch_reason = f"{self.url} -> {candidate}"
        return ("switch", candidate)

    def _reconnect(self) -> bool:
        """Try to get the stream back. False means not now (so the pump can stop promptly).

        The retry policy is unchanged - one attempt per call, with the configured delay. What is
        added is the record of it: an attempt that fails is counted separately from one that
        succeeds, because "reconnects is non-zero" is not the same as "it is reconnecting right
        now", and the diagnostics used to say the second when they meant the first.
        """
        self.stats.reconnects += 1
        self.stats.last_reconnect_at = time.time()
        self._close("the stream ended or failed to read")
        if self._stop.is_set():
            return False

        # Ask where the camera is *now* before trying again. A board that took a new DHCP
        # lease will never answer at the old address, so retrying it forever - which is what
        # this used to do - is indistinguishable from a dead board.
        action, candidate = self._next_url()
        if action == "none":
            # There is no address we may use. Reconnecting the old one would mean asking a target
            # that was just declared untrustworthy for frames, and then having to throw every one
            # of them away: the connection would look alive while the input stayed invalid.
            self._admit(False, self.stats.last_switch_reason or "no usable address")
            self._last_valid = False
            self._drop_pending()
            self._close("no usable target")
            self.stats.last_reconnect_ok = False
            # Keep the retry cadence: the reason may go away (a beacon reply, a new binding).
            self._stop.wait(self.reconnect_delay)
            return False
        if action == "switch":
            # A different board at the same epoch would let its predecessor's in-flight
            # frames through.
            with self._lock:
                self.url = candidate
                self.stats.url = candidate
                self._epoch += 1
                self._confirmed = False
            self._last_valid = False
            self._drop_pending()
            self.stats.source_switches += 1
        self._admit(True)

        time.sleep(self.reconnect_delay)
        if self._stop.is_set():
            return False
        try:
            self._connect()
        except CameraError as exc:
            self._resp = None
            self.stats.reconnect_failures += 1
            self.stats.last_reconnect_ok = False
            self.stats.last_disconnect_reason = str(exc)
            return False
        self.stats.last_reconnect_ok = True
        return True

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=max(1.0, self.reconnect_delay + 1.0))
            self._thread = None
        self._close()

    @property
    def resolution(self) -> Tuple[int, int]:
        return (self._width, self._height)


def open_camera(source: str, backend: str = "auto", timeout: float = 6.0, resolver=None):
    """Open ``source``.

    backend:
        ``auto``   - try cv2.VideoCapture, fall back to the HTTP reader
        ``opencv`` - only cv2.VideoCapture
        ``mjpeg``  - only the HTTP multipart reader

    ``resolver`` (HTTP reader only) is handed to ``MjpegHttpReader`` so the address can be
    re-resolved between reconnects. It is ignored for the OpenCV backend, which is the local
    camera / file case: those addresses do not change, and discovery has no business
    replacing them.
    """
    if backend not in ("auto", "opencv", "mjpeg"):
        raise ValueError(f"unknown backend {backend!r}")

    if backend in ("auto", "opencv"):
        try:
            cam = OpenCvVideoCapture(source)
            # An open capture that yields nothing is worse than useless, so
            # require one frame before accepting this backend.
            deadline = time.time() + 5.0
            while time.time() < deadline:
                if cam.read() is not None:
                    return cam
            cam.close()
            if backend == "opencv":
                raise CameraError("cv2.VideoCapture opened but produced no frames")
        except CameraError:
            if backend == "opencv":
                raise

    if not source.lower().startswith(("http://", "https://")):
        raise CameraError(f"{source!r} is not an HTTP URL and cv2.VideoCapture failed")
    return MjpegHttpReader(source, timeout=timeout, resolver=resolver)
