#!/usr/bin/env python3
"""Choose which board this installation is about - and only this tool writes that choice.

Why a command rather than an automatic rule.

Discovery answers "what is answering now". That is not the same question as "which board am I
driving lights for", and treating them as the same is how a sandbox ends up following somebody
else's board: the one you bound goes quiet for half a minute, another answers, and the strip
starts showing the wrong car park. So the target is a decision, recorded once, changed only by
a person running this command.

What "bound" does, precisely:

  * the resolver answers about *that* device or nothing - a second board answering is not a
    substitute, and does not even get to be ambiguous;
  * if the bound device moves, the record follows it (same `device_id`, new `host`);
  * if it is offline or its record is stale, the state says so and business data is refused,
    while its last address remains probeable;
  * `--auto` is the first-discovery case: it binds when exactly one provable device has
    answered, and refuses when there are more.

Usage:
    ./tools/bind.py                      # show the binding and what has been seen
    ./tools/bind.py --auto               # bind the only device seen (refuses if several)
    ./tools/bind.py esp32-3c71bfa1b2c3   # bind a specific device id
    ./tools/bind.py --unbind             # forget the choice

This tool does not authenticate anything. `device_id` is a MAC address; it says "the same
board", not "a trustworthy one". See docs/p0016-address-management.md §9.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time


def repo_root() -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.dirname(here)


def registry_module():
    src = os.path.join(repo_root(), "vision", "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    import device_registry
    return device_registry


def state_name(device_registry, registry, device, now):
    return registry.state_of(device, now)


def cmd_show(dr) -> int:
    target = dr.Target()
    bound = target.device_id()
    registry = dr.Registry()
    now = time.time()

    print(f"binding   : {bound or '(none)'}"
          + (f"  (by {target.bound_by() or '?'} at {_stamp(target.bound_at())})" if bound else ""))
    print(f"file      : {target.path}")
    print(f"devices   : {registry.path}")

    devices = registry.devices()
    if not devices:
        print("\nno device has answered yet.")
        print("  start the stack, then: ./tools/bind.py --auto")
        return 0

    print("\nseen:")
    for device_id, device in sorted(devices.items()):
        if not isinstance(device, dict):
            continue
        mark = "*" if device_id == bound else " "
        state = state_name(dr, registry, device, now)
        provable = "" if dr.is_provable_id(device_id) else "  (unprovable id)"
        print(f" {mark} {device_id:26s} {str(device.get('host')):16s} {state:11s} "
              f"fw {device.get('firmware') or '?':8s} proto {device.get('proto') or '?'}"
              f"{provable}")

    resolution = dr.Resolver(registry).resolve(now)
    print(f"\nresolves to: {resolution.host or '(nothing)'} [{resolution.state}]"
          f" source={resolution.source}")
    if not resolution.allows_business_data:
        print("  business data from this address will be refused"
              f" ({'not the bound device' if not resolution.is_bound_device else resolution.state})")
    if not bound:
        provable = [d for d in devices.values()
                    if isinstance(d, dict) and dr.is_provable_id(d.get("device_id") or "")]
        if len(provable) == 1:
            print("  one device is visible: ./tools/bind.py --auto")
        elif len(provable) > 1:
            print("  several devices are visible; choose one by id (no auto-selection)")
    return 0


def _stamp(value):
    if not value:
        return "?"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(value))


def cmd_bind(dr, device_id: str, auto: bool) -> int:
    registry = dr.Registry()
    now = time.time()
    devices = registry.devices()
    provable = {k: v for k, v in devices.items()
                if isinstance(v, dict) and dr.is_provable_id(k)}

    if auto:
        if not provable:
            print("nothing to bind: no device has answered. Start the stack, then retry.",
                  file=sys.stderr)
            return 2
        if len(provable) > 1:
            print(f"{len(provable)} devices have answered; refusing to choose between them:",
                  file=sys.stderr)
            for device_id_key, device in sorted(provable.items()):
                print(f"  {device_id_key:26s} {device.get('host')}", file=sys.stderr)
            print("bind one by id: ./tools/bind.py <device_id>", file=sys.stderr)
            return 2
        device_id = next(iter(provable))

    if device_id not in devices:
        print(f"{device_id} has never been seen on this network.", file=sys.stderr)
        print("  ./tools/bind.py            lists what has", file=sys.stderr)
        return 2
    if not dr.is_provable_id(device_id):
        print(f"{device_id!r} does not prove a stable identity "
              f"(placeholder ids such as esp32-unknown are refused).", file=sys.stderr)
        return 2

    document = {
        "schema": dr.TARGET_SCHEMA,
        "device_id": device_id,
        "host": devices[device_id].get("host"),
        "bound_at": now,
        "bound_by": "auto (only device seen)" if auto else "operator",
    }
    dr.contract.write_json(dr.target_path(), document)
    print(f"bound to {device_id} at {devices[device_id].get('host')}")
    print("  this is now the only device the system will follow; a second board answering "
          "will not take over")
    return 0


def cmd_unbind(dr) -> int:
    path = dr.target_path()
    if os.path.exists(path):
        os.unlink(path)
        print(f"unbound ({path} removed)")
    else:
        print("nothing was bound")
    print("  without a binding the resolver falls back to 'the only device seen',")
    print("  and refuses to choose when there are several")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Choose which camera node this installation follows")
    ap.add_argument("device_id", nargs="?", help="device id, e.g. esp32-3c71bfa1b2c3")
    ap.add_argument("--auto", action="store_true", help="bind the only device seen")
    ap.add_argument("--unbind", action="store_true", help="forget the binding")
    args = ap.parse_args()

    dr = registry_module()
    if args.unbind:
        return cmd_unbind(dr)
    if args.auto or args.device_id:
        return cmd_bind(dr, args.device_id or "", args.auto)
    return cmd_show(dr)


if __name__ == "__main__":
    raise SystemExit(main())
