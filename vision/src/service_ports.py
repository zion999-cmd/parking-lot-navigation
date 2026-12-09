"""The PC-side service ports and paths, in one place.

The audit found 8010 hard-coded in `serve.py`, `qr_data.py` and `start.sh`, 8020/8021 in
`live_view.py`'s defaults and again in `start.sh` and the pages, and 8000 in the OTA server and
`beacon.py`. Each was correct; there was simply no single source, so changing one would have
left the others pointing at a port nothing listened on - and the one that would break most
quietly is the QR code, which a phone scans and nobody re-reads.

This module is a registry, not a configuration framework: values come from the environment
(which is how `start.sh` passes its choices down) with the historical defaults as fallbacks.
Nothing here reads a file or talks to the network.

What is *not* here: the ESP32's own port (80). It is not ours to configure, and the firmware
does not negotiate it - the URLs it fetches carry our ports, which is the part that moves when
this table changes. That asymmetry is why the firmware's URLs are compiled in: a port change
on the PC needs a firmware rebuild, and pretending otherwise would be a lie about what
recovers automatically.
"""

from __future__ import annotations

import os

#: PC HTTP service: pages, /api/*, /out/*, /go.
HTTP_PORT = int(os.environ.get("VISION_PORT") or 8010)

#: Annotated MJPEG relay (bay boxes, diffs, the hero).
ANNOTATED_PORT = int(os.environ.get("ANNOTATED_PORT") or 8020)

#: Raw MJPEG relay (the board's picture, unannotated).
RAW_PORT = int(os.environ.get("RAW_PORT") or 8021)

#: OTA server: manifest.json and firmware images.
OTA_PORT = int(os.environ.get("OTA_PORT") or 8000)

#: UDP discovery: beacons out, device replies in.
DISCOVERY_PORT = int(os.environ.get("BEACON_PORT") or 9999)

#: Optional services.
LABEL_PORT = int(os.environ.get("LABEL_PORT") or 8030)
MAG_TEST_PORT = int(os.environ.get("MAG_TEST_PORT") or 8040)

#: Phone-facing paths. `/go` exists so the QR payload stays short enough for a small panel.
GO_PATH = "/go"
NAV_PATH = "/web/navigation.html"

#: Board-facing document paths. These live on *this* PC and are fetched by the device.
STATE_PATH = "/out/parking_state.json"
MAP_PATH = "/out/parking_map.json"
ROUTE_PATH = "/out/route.json"
QR_PATH = "/api/qr"
DIAG_PATH = "/api/diag"


def base_url(host: str = "127.0.0.1", port: int = None) -> str:
    return f"http://{host}:{port or HTTP_PORT}"


def go_url(host: str, port: int = None) -> str:
    """The URL a phone should open. Mirrors qr_data.navigation_url's shape."""
    return f"{base_url(host, port)}{GO_PATH}"


def table() -> list:
    """Everything, for the console and for tests. One list, so nothing is missed."""
    return [
        ("HTTP", HTTP_PORT, "TCP", "pages, /api/*, /out/*, /go"),
        ("annotated", ANNOTATED_PORT, "TCP", "MJPEG relay, bay overlays"),
        ("raw", RAW_PORT, "TCP", "MJPEG relay, board picture"),
        ("OTA", OTA_PORT, "TCP", "manifest.json, firmware images"),
        ("discovery", DISCOVERY_PORT, "UDP", "beacons out, device replies in"),
        ("label", LABEL_PORT, "TCP", "optional labelling page"),
        ("mag test", MAG_TEST_PORT, "TCP", "optional magnetometer page"),
    ]


def check_against(beacon_payload: dict, qr_url: str) -> list:
    """Describe every place a port is restated and whether it agrees.

    Used by the tests and by `/api/diag`: the point is that a port change must be *visible*
    as an inconsistency, not discovered by a phone that scans a dead QR code.
    """
    problems = []
    if beacon_payload is not None:
        if beacon_payload.get("vision_port") not in (None, HTTP_PORT):
            problems.append(f"beacon announces vision_port={beacon_payload.get('vision_port')}, "
                            f"but this process serves {HTTP_PORT}")
        if beacon_payload.get("ota_port") not in (None, OTA_PORT):
            problems.append(f"beacon announces ota_port={beacon_payload.get('ota_port')}, "
                            f"but the OTA server uses {OTA_PORT}")
    if qr_url:
        if f":{HTTP_PORT}/" not in qr_url:
            problems.append(f"the QR payload {qr_url!r} does not carry port {HTTP_PORT}")
    return problems
