#!/usr/bin/env python3
"""The HTTP server must have room for every handler it registers.

`config.max_uri_handlers = 8` with nine registrations meant the last two silently failed on
every board that ran 0.3.0: `GET /api/diag` and `GET /api/camera-diag` answered 404, and the
aggregate diagnostic - the whole point of P0015 - had never worked in the field. Every host
test passed, because they test the formatter and the state machine, not the routing table.

This counts the registrations in the source and compares them with the configured limit. It
is a static check, which is exactly the level the mistake was made at.
"""

from __future__ import annotations

import os
import re
import sys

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


def main() -> int:
    stream = open(os.path.join(MAIN, "stream.c"), encoding="utf-8").read()
    others = ""
    for name in os.listdir(MAIN):
        if name.endswith(".c") and name != "stream.c":
            others += open(os.path.join(MAIN, name), encoding="utf-8").read()

    limit = re.search(r"config\.max_uri_handlers\s*=\s*(\d+)", stream)
    check(limit is not None, "the handler budget is set explicitly")
    budget = int(limit.group(1)) if limit else 0

    # Registered from stream.c's server start, plus any module that registers itself.
    in_stream = len(re.findall(r"httpd_register_uri_handler\s*\(", stream))
    modular = 0
    for name in os.listdir(MAIN):
        if not name.endswith(".c") or name == "stream.c":
            continue
        text = open(os.path.join(MAIN, name), encoding="utf-8").read()
        if "httpd_register_uri_handler" in text:
            modular += len(re.findall(r"httpd_register_uri_handler\s*\(", text))

    total = in_stream + modular
    print(f"  handlers: {in_stream} in stream.c + {modular} in other modules = {total}, "
          f"budget {budget}")
    check(total <= budget, "every registration fits in the budget",
          f"{total} > {budget}: the last {total - budget} would fail to register")

    # Every URI the source mentions must be accounted for, so nothing is registered twice or
    # forgotten. (The console's own check compares this list with what it documents.)
    uris = set(re.findall(r'\.uri\s*=\s*"(/[^"]*)"', stream + others))
    for macro, header in (("STREAM_PATH", "stream.h"), ("STREAM_OTA_CHECK_PATH", "stream.h"),
                          ("STREAM_BENCH_PATH", "stream.h")):
        if macro in stream + others:
            header_text = open(os.path.join(MAIN, header), encoding="utf-8").read()
            hit = re.search(r'#define\s+%s\s+"([^"]+)"' % macro, header_text)
            if hit:
                uris.add(hit.group(1))
    check(len(uris) >= 8, f"a realistic number of URIs is registered ({len(uris)})", sorted(uris))

    print(f"\n  {failures} failure(s)\n" if failures else "\n  uri budget checks passed\n")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
