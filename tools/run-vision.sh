#!/usr/bin/env bash
#
# Run the vision loop, and start it again if it exits.
#
#   tools/run-vision.sh http://<camera>/stream
#
# Why this exists: main.py is a *run*, not a daemon. When the MJPEG stream ends - which
# happens every time the board reboots, and the board reboots whenever someone moves a
# wire - it prints a per-bay summary and returns. That is right for a one-off analysis and
# wrong for a demo, where the consequence is that parking_state.json stops being written
# and the strip has no fresh state to show.
#
# So the thing that produces the state is the one thing start.sh keeps alive. Everything
# else there is a service that runs until it is stopped; this is a program that finishes.
#
# The pause between attempts backs off: 2 s, 4, 8, ... up to 60 s, and resets after a run that
# lasted a minute. A fixed 2 s was measured doing real damage - one extra client on the camera
# starved the stream to 3.5 fps, main.py exited on "no frames for 20 s" every ~87 s, and this loop
# restarted it 12,907 times in a day, each restart churning the camera connection that was already
# the problem. The delay is capped so a genuine recovery is still noticed quickly, and the count is
# printed so a restart storm is visible in the log instead of being inferred from its size.

set -uo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY_VISION="${PY_VISION:-/usr/local/Caskroom/miniconda/base/envs/vision-dev/bin/python}"
ANNOTATED_PORT="${ANNOTATED_PORT:-8020}"
# The unannotated picture, refanned-out on this PC so the board keeps its single viewer.
RAW_PORT="${RAW_PORT:-8021}"
# The camera address. `auto` (the default) means "let main.py discover it and follow it";
# an explicit URL is passed through unchanged and never replaced. The old behaviour - one URL
# captured here and reused for every restart - meant a board that took a new DHCP lease was
# retried at the old address until somebody reran start.sh.
SOURCE="${1:-auto}"

child=""
stop() {
    [ -n "$child" ] && kill "$child" 2>/dev/null
    exit 0
}
trap stop TERM INT

delay=2
attempt=0
while true; do
    attempt=$((attempt + 1))
    started=$(date +%s)
    "$PY_VISION" -u "$ROOT/vision/src/main.py" \
        --source "$SOURCE" --annotated-port "$ANNOTATED_PORT" \
        --raw-port "$RAW_PORT" &
    child=$!
    wait "$child"
    rc=$?
    child=""
    ran=$(( $(date +%s) - started ))
    # rc=3 is main.py's "another instance already owns the state file". That is not a transient
    # condition: retrying cannot fix it, and every retry opens the camera, which is what starved the
    # instance that legitimately held it (measured: one extra client took the stream from 12 fps to 3.5,
    # and 55577 "Address already in use" lines accumulated while a manual main.py was running). Stop and
    # say why, instead of fighting over the camera.
    if [ "$rc" = "3" ]; then
        printf -- '--- main.py refused to start (rc=3): another instance owns parking_state.json.\n'
        printf -- '    Stop it first (or stop this stack: ./start.sh stop), then run ./start.sh again.\n'
        printf -- '    Not restarting in a loop: each attempt would take the camera from it.\n'
        exit 0
    fi
    # rc=2 is main.py's "could not open the camera": the board is still booting, or its single
    # stream slot is still held by the connection that just went away. Both are normal for a few
    # seconds and neither is a reason to wait a minute. Measured before this: the loop sat at
    # "after 6s ... restarting in 60 s" for attempts 97..106 while the board had been on the air
    # for nine seconds, which is where the "two minutes before the Wi-Fi settles" came from.
    if [ "$rc" = "2" ]; then
        delay=3
    else
        # A run of a minute or more means the camera was healthy: start the backoff from 2 s again.
        [ "$ran" -ge 60 ] && delay=2
    fi
    printf -- '--- main.py exited (rc=%s) at %s after %ss (attempt %d); restarting in %s s\n' \
           "$rc" "$(date '+%H:%M:%S')" "$ran" "$attempt" "$delay"
    sleep "$delay"
    if [ "$rc" != "2" ]; then
        delay=$(( delay * 2 ))
        [ "$delay" -gt 60 ] && delay=60
    fi
done
