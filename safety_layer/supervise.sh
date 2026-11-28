#!/bin/bash
# Keep a command running: restart it 1 s after it exits, until this script gets
# SIGTERM or SIGINT (which it passes on). ./hack.sh proxy runs the safety proxy
# under it, so a crashed or killed proxy comes back by itself.
#
#   safety_layer/supervise.sh python -m safety_layer.proxy --listen 127.0.0.1:8080 ...
set -u
child=0
trap 'kill -TERM "$child" 2>/dev/null; wait "$child" 2>/dev/null; exit 0' TERM INT
restarts=0
while true; do
    "$@" &
    child=$!
    wait "$child"
    rc=$?
    restarts=$((restarts + 1))
    echo "[supervisor] $(date +%T) '$*' exited with code $rc; restart #$restarts in 1 s" >&2
    sleep 1
done
