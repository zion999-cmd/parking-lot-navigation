#!/usr/bin/env python3
"""The board's diagnostic document must be valid JSON, and say what the contract says.

Why this exists as a separate test from diag_json_test.c.

That one checks brace balance and escaping, which is not the same thing as being parseable.
The P0015 document had a missing comma between the LED and gate objects for a while: the
braces balanced, the string was well escaped, and every check passed. A JQ-or-JSON.parse
round trip would have failed on the first run, and so would the page - which is why the page
was never reviewed against real firmware output.

So this reads what the firmware's own formatter emits, parses it as JSON, and then checks the
semantics the page depends on: stages reported separately, "not reached" not reported as
"failed", no cross-device age, physical output never claimed.

Usage:  python3 tools/tests/diag_document_test.py [path-to-diag_fixture]
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
MAIN = os.path.join(HERE, "..", "..", "firmware", "esp32-s3-cam", "main")

failures = 0


def check(condition, what, detail=""):
    global failures
    if condition:
        print(f"  ok   {what}")
    else:
        print(f"  FAIL {what} {detail}")
        failures += 1


def build(binary: str) -> bool:
    source = os.path.join(MAIN, "diag_json.c")
    fixture = os.path.join(HERE, "diag_fixture.c")
    cc = os.environ.get("CC", "cc")
    result = subprocess.run(
        [cc, "-std=c17", "-Wall", "-Wextra", "-Werror", f"-I{MAIN}", source, fixture, "-o", binary],
        capture_output=True, text=True)
    if result.returncode != 0:
        print(result.stderr)
        return False
    return True


def document(binary: str, mode: str) -> dict:
    out = subprocess.run([binary, mode], capture_output=True, check=True).stdout
    return json.loads(out.decode("utf-8"))


def main() -> int:
    binary = os.environ.get("DIAG_FIXTURE") or os.path.join(tempfile.mkdtemp(), "diag_fixture")
    if not os.environ.get("DIAG_FIXTURE"):
        print(f"compiling {os.path.join(MAIN, 'diag_json.c')} + diag_fixture.c with "
              f"{os.environ.get('CC', 'cc')}")
        if not build(binary):
            return 1

    modes = ("normal", "dark", "unreachable")
    docs = {}
    for mode in modes:
        try:
            docs[mode] = document(binary, mode)
        except json.JSONDecodeError as exc:
            check(False, f"{mode}: the document parses as JSON", str(exc))
            continue
        check(True, f"{mode}: the document parses as JSON")

    if len(docs) != len(modes):
        print(f"\n  {failures} failure(s)\n")
        return 1

    # -- contract ----------------------------------------------------------
    sections = ("identity", "server", "beacon", "camera", "led", "gate", "rfid", "mag")
    for mode, doc in docs.items():
        check(doc.get("schema") == "p0015.diag/1", f"{mode}: schema is declared")
        check(doc.get("source") == "board", f"{mode}: it says it came from the board")
        missing = [s for s in sections if s not in doc]
        check(not missing, f"{mode}: every section present", missing)

    # -- LED: one answer per stage ------------------------------------------
    led = docs["normal"]["led"]
    check(set(led["pipeline"]) == {"http", "json", "spots", "fresh"},
          "the pipeline reports four separate stages", sorted(led["pipeline"]))
    check(all(v == "ok" for v in led["pipeline"].values()),
          "a healthy poll has every stage ok", led["pipeline"])
    check("http" in led["route"] and "parsed" in led["route"],
          "the route document has its own stages", led["route"])
    check(led["rmt"]["ok"] == 1, "a transmit is reported", led["rmt"])
    check(led["output"]["physically_verified"] is False,
          "the strip is never claimed to be physically lit")
    check("no photodiode" in led["output"]["reason"],
          "and the reason says why")

    dark = docs["dark"]["led"]
    check(dark["pipeline"]["http"] == "ok",
          "in the all-unknown case the fetch really did succeed", dark["pipeline"])
    check(dark["mode"] == "dark-unknown",
          "and the mode is dark-unknown, not a fetch failure", dark["mode"])
    check("no navigation target" in dark["blank_reason"],
          "the blank reason distinguishes it from a communication fault")

    stale = docs["unreachable"]["led"]
    check(stale["pipeline"]["http"] == "failed",
          "an unreachable PC is an http failure", stale["pipeline"])
    check(stale["pipeline"]["json"] == "not-reached",
          "and json is 'not reached', not 'failed'", stale["pipeline"])
    check(stale["route"]["http"] == "not-reached",
          "the route stage is independent", stale["route"])

    # -- clocks ------------------------------------------------------------
    for mode, doc in docs.items():
        check(doc["led"]["document_age_ms"] is None,
              f"{mode}: no cross-device age is invented")
        check("not synchronised" in doc["led"]["document_age_reason"],
              f"{mode}: and the reason says why")

    # -- camera ------------------------------------------------------------
    vsync = docs["normal"]["camera"]["vsync"]
    check(vsync["certainty"] == "known", "vsync is measured when the tap is built in")
    for key in ("avg_us", "min_us", "max_us"):
        check(key in vsync, f"vsync reports {key} as its own number")
    check(vsync["min_us"] <= vsync["avg_us"] <= vsync["max_us"],
          "avg sits between min and max, which the old field did not",
          (vsync["min_us"], vsync["avg_us"], vsync["max_us"]))

    # -- readers -----------------------------------------------------------
    rfid = docs["normal"]["rfid"]
    check(rfid["current"] == "ok", "the reader's current state is its own field", rfid)
    check(rfid.get("stale_after_ms", 0) > 0,
          "the staleness threshold is reported, so it can be checked", rfid)
    check(rfid["last_round_ok"] is True, "the rfid round outcome is current", rfid)
    check("history" in rfid, "cumulative counters are labelled history")
    check(rfid["tags"] == 1, "a present tag is reported as a count")
    mag = docs["normal"]["mag"]
    check(mag["ok_channels"] == 4 and mag["failing_channels"] == 0,
          "mag reports per-channel health", mag)
    check("history" in mag, "mag counters are labelled history")

    # -- per-channel magnetometer -----------------------------------------
    mag = docs["normal"]["mag"]
    detail = mag.get("channels_detail")
    check(isinstance(detail, list) and len(detail) == 4,
          "each magnetometer channel is reported separately", detail)
    if isinstance(detail, list) and detail:
        for channel in detail:
            for key in ("channel", "state", "ok", "reads", "errors", "last_ok_age_ms"):
                check(key in channel, f"channel entry carries {key}", channel)
        check(all(c["state"] in ("ok", "stale", "failing", "never") for c in detail),
              "channel states are the firmware's own vocabulary",
              [c["state"] for c in detail])
    check("stale_channels" in mag, "the aggregate counts stale channels too")

    # -- gate --------------------------------------------------------------
    gate = docs["normal"]["gate"]
    check(gate["arm_position"]["confirmed"] is False,
          "the arm position is never claimed as confirmed")
    check(gate["arm_position"]["certainty"] == "inferred",
          "and it is marked as inferred")

    print(f"\n  {failures} failure(s)\n" if failures else "\n  all diag document checks passed\n")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
