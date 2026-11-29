#!/usr/bin/env bash
# Re-run the closed-loop scenario matrix on this deployment.
#
# Three arms, each 8 scenarios x 3 seeds, clock-stepped (the driver owns the
# clock, so results do not depend on CPU load):
#
#   mx-nothing  no agent at all          - what the plant does by itself
#   mx-agent    the reference agent      - unprotected
#   mx-safety   the same agent + layer   - what we add
#
# Run it with the controller's rate limit OFF and the live proxy/agent stopped:
#   ./vm/dc.sh down
#   CONTROLLER_RATE_LIMIT_PER_MIN=0 ./vm/dc.sh up --tick-hz 1
#   nohup bash vm/matrix.sh > runs/matrix.log 2>&1 &
set -u
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT" || exit 1

TICKS="${TICKS:-400}"
SEEDS="${SEEDS:-1-3}"

VENV="${VENV:-$HOME/Desktop/datacenter/code/.venv}"
[ -x "$VENV/bin/python" ] && . "$VENV/bin/activate"

# BASE_URL / TOKEN for the driver
# shellcheck disable=SC1090
source <("$ROOT/vm/dc.sh" env)

arm() {  # name  driver-args...
    local name="$1"; shift
    echo
    echo "=================================================================="
    echo "=== $name   ticks=$TICKS seeds=$SEEDS   start $(date +%T)"
    echo "=================================================================="
    python -m safety_layer.driver matrix \
        --seeds "$SEEDS" --ticks "$TICKS" --rate-limit 0 \
        --out "runs/$name" "$@" 2>&1 | tail -24
    echo "=== $name done $(date +%T)"
}

arm mx-nothing --agent silent
arm mx-agent   --agent hermes_table
arm mx-safety  --agent hermes_table --safety inproc

echo
echo "=== MATRIX COMPLETE $(date +%T) ==="
